#!/usr/bin/env python3
"""
用藥小幫手 — 本地開發伺服器（靜態網頁 + 微軟 Edge-TTS 台灣腔語音 API）
啟動方式：
    python3 server.py
預設監聽：http://localhost:8765/
"""

import asyncio
import base64
from difflib import SequenceMatcher
import hashlib
import json
import os
import re
import shutil
import sys
import unicodedata
from email import policy
from email.parser import BytesParser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from ocr_candidate_parser import parse_prescription_text_fallback

BASE_DIR = Path(__file__).resolve().parent
PYDEPS_DIR = BASE_DIR / ".pydeps"
if PYDEPS_DIR.exists():
    sys.path.insert(0, str(PYDEPS_DIR))

import edge_tts  # noqa: E402

try:
    import cv2
    import numpy as np
    import pytesseract
except ImportError:
    cv2 = None
    np = None
    pytesseract = None

FRONTEND_DIR = BASE_DIR / "frontend"
TTS_CACHE_DIR = BASE_DIR / "tts_cache"
TTS_CACHE_DIR.mkdir(exist_ok=True)

DEFAULT_VOICE = "zh-TW-HsiaoChenNeural"  # 台灣腔溫柔女聲（另有 zh-TW-YunJheNeural 男聲）
DEFAULT_RATE = "-10%"  # 略放慢 10%，方便長者聽清楚
MAX_OCR_UPLOAD_BYTES = 12 * 1024 * 1024


def configure_tesseract():
    """Select an explicit Tesseract path when it is not available on PATH."""
    if pytesseract is None:
        return

    candidates = []
    configured_path = os.environ.get("TESSERACT_CMD")
    if configured_path:
        candidates.append(Path(configured_path))
    path_command = shutil.which("tesseract")
    if path_command:
        candidates.append(Path(path_command))
    candidates.extend([
        Path(r"C:\Program Files\Tesseract-OCR\tesseract.exe"),
        BASE_DIR / ".pydeps" / "Tesseract-OCR" / "tesseract.exe",
    ])

    for candidate in candidates:
        if candidate.is_file():
            pytesseract.pytesseract.tesseract_cmd = str(candidate)
            return


def rectify_prescription_page(image):
    """偵測藥袋紙面並透視校正；找不到可信紙面時保留原圖。"""
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    detection_image = cv2.GaussianBlur(gray, (5, 5), 0)
    _, paper_mask = cv2.threshold(detection_image, 120, 255, cv2.THRESH_BINARY)
    contours, _ = cv2.findContours(paper_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return image

    contour = max(contours, key=cv2.contourArea)
    if cv2.contourArea(contour) < image.shape[0] * image.shape[1] * 0.3:
        return image

    perimeter = cv2.arcLength(contour, True)
    corners = None
    for epsilon in (0.01, 0.015, 0.02, 0.025):
        approximation = cv2.approxPolyDP(contour, epsilon * perimeter, True)
        if len(approximation) == 4 and cv2.isContourConvex(approximation):
            corners = approximation.reshape(4, 2).astype(np.float32)
            break
    if corners is None:
        return image

    sums = corners.sum(axis=1)
    differences = np.diff(corners, axis=1).reshape(-1)
    top_left = corners[np.argmin(sums)]
    top_right = corners[np.argmin(differences)]
    bottom_right = corners[np.argmax(sums)]
    bottom_left = corners[np.argmax(differences)]

    width = int(max(np.linalg.norm(bottom_right - bottom_left), np.linalg.norm(top_right - top_left)))
    height = int(max(np.linalg.norm(top_right - bottom_right), np.linalg.norm(top_left - bottom_left)))
    if width < 200 or height < 200 or not 0.25 < width / height < 4:
        return image

    destination = np.array([
        [0, 0], [width - 1, 0], [width - 1, height - 1], [0, height - 1],
    ], dtype=np.float32)
    transform = cv2.getPerspectiveTransform(
        np.array([top_left, top_right, bottom_right, bottom_left], dtype=np.float32),
        destination,
    )
    return cv2.warpPerspective(image, transform, (width, height), borderValue=(255, 255, 255))


def deskew_prescription_page(image):
    """利用藥袋橫線估算小角度傾斜；線段不足時保留原圖。"""
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    edges = cv2.Canny(cv2.GaussianBlur(gray, (3, 3), 0), 50, 150)
    height, width = gray.shape
    lines = cv2.HoughLinesP(
        edges, 1, np.pi / 1800, threshold=max(35, int(width * 0.08)),
        minLineLength=max(80, int(width * 0.16)), maxLineGap=max(16, int(width * 0.035)),
    )
    if lines is None:
        return image
    angles = []
    for x1, y1, x2, y2 in lines.reshape(-1, 4):
        angle = np.degrees(np.arctan2(y2 - y1, x2 - x1))
        if 0.3 < abs(angle) < 15:
            angles.append(angle)
    if len(angles) < 2:
        return image
    angle = float(np.median(angles))
    if abs(angle) < 0.5 or abs(angle) > 12:
        return image
    matrix = cv2.getRotationMatrix2D((width / 2, height / 2), angle, 1.0)
    return cv2.warpAffine(
        image, matrix, (width, height), flags=cv2.INTER_CUBIC,
        borderMode=cv2.BORDER_CONSTANT, borderValue=(255, 255, 255),
    )


def preprocess_prescription_variants(image_bytes: bytes):
    """校正紙面並建立多種影像，讓淡字、皺摺與不同印表品質可分別辨識。"""
    image_array = np.frombuffer(image_bytes, dtype=np.uint8)
    image = cv2.imdecode(image_array, cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError("無法讀取圖片，請改用清晰的 JPG 或 PNG 藥袋照片。")

    height, width = image.shape[:2]
    longest_side = max(height, width)
    if longest_side > 3200:
        scale = 3200 / longest_side
        image = cv2.resize(image, (int(width * scale), int(height * scale)), interpolation=cv2.INTER_AREA)
    elif longest_side < 2200:
        scale = min(2.4, 2600 / longest_side)
        image = cv2.resize(image, (int(width * scale), int(height * scale)), interpolation=cv2.INTER_CUBIC)

    image = rectify_prescription_page(image)
    image = deskew_prescription_page(image)
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    gray = cv2.medianBlur(gray, 3)
    clahe = cv2.createCLAHE(clipLimit=2.2, tileGridSize=(8, 8))
    contrast = clahe.apply(gray)
    blurred = cv2.GaussianBlur(contrast, (0, 0), 1.1)
    sharpened = cv2.addWeighted(contrast, 1.45, blurred, -0.45, 0)

    background_sigma = max(15, min(gray.shape) * 0.025)
    background = cv2.GaussianBlur(gray, (0, 0), background_sigma)
    normalized = cv2.divide(gray, np.maximum(background, 1), scale=255)
    normalized = clahe.apply(normalized)
    block_size = max(31, min(71, (min(gray.shape) // 30) | 1))
    if block_size % 2 == 0:
        block_size += 1
    adaptive = cv2.adaptiveThreshold(
        normalized, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, block_size, 9,
    )
    _, otsu = cv2.threshold(normalized, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    return [("contrast", sharpened), ("normalized", normalized), ("adaptive", adaptive), ("otsu", otsu)]


def preprocess_prescription_image(image_bytes: bytes):
    """保留既有單張影像介面，預設使用增強對比版本。"""
    return preprocess_prescription_variants(image_bytes)[0][1]


def join_row_tokens(words):
    """由左到右串接同行文字；相鄰中文字之間不插入多餘空白。"""
    result = []
    for word in words:
        token = word["text"]
        if not result:
            result.append(token)
            continue
        prev = result[-1]
        if re.search(r"[\u4e00-\u9fff]$", prev) and re.match(r"^[\u4e00-\u9fff]", token):
            result.append(token)
        else:
            result.append(" " + token)
    return "".join(result).strip()


def extract_spatial_rows(processed, lang: str, config: str = "--oem 1 --psm 6"):
    """使用 Tesseract 2D 座標，嚴格由上到下分列、再由左到右排序每個文字區塊。"""
    data = pytesseract.image_to_data(processed, lang=lang, config=config, output_type=pytesseract.Output.DICT)
    img_h = processed.shape[0]
    words = []
    for i, raw_text in enumerate(data["text"]):
        text = raw_text.strip()
        if not text:
            continue
        x = int(data["left"][i])
        y = int(data["top"][i])
        w = int(data["width"][i])
        h = int(data["height"][i])
        # 過濾掉跨越多列的垂直表格框線雜訊
        if w <= 0 or h <= 0 or h > img_h * 0.08:
            continue
        words.append({
            "text": text,
            "x": x,
            "y": y,
            "w": w,
            "h": h,
            "cy": y + h / 2.0,
        })

    # 1. 由上到下依垂直中心點（cy）群組為視覺列
    words.sort(key=lambda item: item["cy"])
    rows = []
    for word in words:
        if not rows or abs(word["cy"] - rows[-1]["cy"]) > max(18.0, word["h"] * 0.72):
            rows.append({
                "cy": word["cy"],
                "top": word["y"],
                "bottom": word["y"] + word["h"],
                "words": [word],
            })
        else:
            row = rows[-1]
            row["words"].append(word)
            row["top"] = min(row["top"], word["y"])
            row["bottom"] = max(row["bottom"], word["y"] + word["h"])
            row["cy"] = sum(item["cy"] for item in row["words"]) / len(row["words"])

    # 2. 每一列內嚴格由左到右（x 由小到大）排序
    for row in rows:
        row["words"].sort(key=lambda item: item["x"])
        row["text"] = join_row_tokens(row["words"])
    return rows


def extract_table_medications_from_layout(processed, rows_zh, rows_en, has_eng: bool):
    """
    偵測常見「左：藥品名稱 ｜ 中：服用方法與每次數量 ｜ 右：總量」橫向表格藥袋：
    依 2D 座標由上到下逐列讀取，切開左右欄位並對單一儲存格做高解析單行辨識。
    """
    img_h, img_w = processed.shape[:2]
    all_rows = (rows_zh or []) + (rows_en or [])

    header_row = None
    regimen_col_x = None
    total_col_x = None

    for row in all_rows:
        reg_word = next((w for w in row["words"] if re.search(r"服用|用法", w["text"])), None)
        if not reg_word or reg_word["x"] < img_w * 0.25:
            continue
        header_row = row
        regimen_col_x = reg_word["x"]
        right_header = next(
            (w for w in row["words"] if w["x"] > regimen_col_x + int(img_w * 0.12) and re.search(r"總量|數量|ot:|Qty|\|", w["text"], re.IGNORECASE)),
            None,
        )
        total_col_x = right_header["x"] if right_header else int(img_w * 0.78)
        break

    if header_row is None or regimen_col_x is None:
        return None

    header_cy = header_row["cy"]
    row_gap = max(14, int(img_h * 0.012))
    candidate_rows = [r for r in (rows_en or rows_zh) if r["cy"] > header_cy + row_gap and r["cy"] < img_h * 0.88]
    candidate_rows.sort(key=lambda r: r["cy"])

    margin_x = max(14, int(img_w * 0.015))
    left_x1 = max(0, int(img_w * 0.08))
    left_x2 = max(left_x1 + 80, regimen_col_x - margin_x)
    mid_x1 = max(left_x2, regimen_col_x - margin_x)
    mid_x2 = min(img_w, max(mid_x1 + 100, total_col_x - 6))

    table_lines = []
    for row in candidate_rows:
        left_words = [w for w in row["words"] if left_x1 <= w["x"] < left_x2]
        mid_words = [w for w in row["words"] if mid_x1 <= w["x"] < mid_x2]
        if not left_words or not mid_words:
            continue

        left_text_raw = join_row_tokens(left_words)
        mid_text_raw = join_row_tokens(mid_words)

        has_med_hint = bool(
            re.search(r"[A-Za-z]{4,}|[\u4e00-\u9fff]{2,}(?:錠|丸|散|膠囊|藥水|滴劑|藥膏|軟膏)", left_text_raw)
        )
        if not has_med_hint:
            continue

        cy = int(row["cy"])
        half_h = max(18, min(int(img_h * 0.024), int((row["bottom"] - row["top"]) * 0.9)))
        y1 = max(0, cy - half_h)
        y2 = min(img_h, cy + half_h)

        name_crop = processed[y1:y2, left_x1:left_x2]
        reg_crop = processed[y1:y2, mid_x1:mid_x2]

        name_texts = [left_text_raw]
        reg_texts = [mid_text_raw]

        matching_zh = next((r for r in (rows_zh or []) if abs(r["cy"] - row["cy"]) <= max(16, int(img_h * 0.014))), None)
        if matching_zh:
            zh_mid = join_row_tokens([w for w in matching_zh["words"] if mid_x1 <= w["x"] < mid_x2])
            if zh_mid:
                reg_texts.insert(0, zh_mid)

        if name_crop.size > 0:
            is_latin_dominant = (
                bool(re.search(r"[A-Za-z]{4,}", left_text_raw))
                and not re.search(r"[\u4e00-\u9fff]{2,}(?:錠|丸|散|膠囊|藥水|滴劑|藥膏|軟膏)", left_text_raw)
            )
            scale_f = 2.0 if is_latin_dominant else 1.5
            name_up = cv2.resize(name_crop, None, fx=scale_f, fy=scale_f, interpolation=cv2.INTER_CUBIC)
            name_lang = "eng" if (has_eng and is_latin_dominant) else ("eng+chi_tra" if has_eng else "chi_tra")
            cropped_name = pytesseract.image_to_string(name_up, lang=name_lang, config="--oem 1 --psm 7").strip()
            if cropped_name:
                name_texts.insert(0, cropped_name)

        if reg_crop.size > 0:
            reg_up = cv2.resize(reg_crop, None, fx=1.5, fy=1.5, interpolation=cv2.INTER_CUBIC)
            reg_lang = "chi_tra+eng" if has_eng else "chi_tra"
            cropped_reg = pytesseract.image_to_string(reg_up, lang=reg_lang, config="--oem 1 --psm 7").strip()
            if cropped_reg:
                reg_texts.append(cropped_reg)

            # 通用每次劑量補強：表格中欄最右側通常是每次數量（如 1 粒、2 顆），以純 eng 單行再讀一次避免與前面中文字黏連
            if has_eng and not re.search(r"\d+(?:\.\d+)?\s*(?:顆|錠|粒|片|包|滴|個|次)", " ".join(reg_texts)):
                rc_w = reg_crop.shape[1]
                tail_crop = reg_crop[:, int(rc_w * 0.70):]
                if tail_crop.size > 0:
                    tail_up = cv2.resize(tail_crop, None, fx=2.0, fy=2.0, interpolation=cv2.INTER_CUBIC)
                    tail_en = pytesseract.image_to_string(tail_up, lang="eng", config="--oem 1 --psm 7").strip()
                    if tail_en:
                        reg_texts.append(f"__QTY_TAIL__ {tail_en}")

        combined_reg = " ".join(reg_texts)
        # 嚴格過濾適應症／副作用說明列（中間欄必須有服用方法、時段或每次數量特徵）
        has_regimen_hint = bool(
            re.search(
                r"每日|每天|一日|三餐|每次|服用|版用|飯|早上|中午|晚上|睡前|\b(?:QID|TID|BID|QD|QHS|AC|PC)\b",
                combined_reg,
                re.IGNORECASE,
            )
        )
        if not has_regimen_hint:
            continue

        table_lines.append((name_texts[0], combined_reg))

    return table_lines or None


def parse_prescription_text(text: str, table_rows=None):
    """以常見藥袋標籤、用量與頻次縮寫建立可人工確認的初稿。"""
    lines = [re.sub(r"\s+", " ", line).strip(" \t:：|") for line in text.splitlines()]
    lines = [line for line in lines if line]

    def labeled_value(patterns):
        pattern = re.compile(rf"(?:{patterns})\s*[:：]?\s*(.+)$", re.IGNORECASE)
        for line in lines:
            match = pattern.search(line)
            if match and match.group(1).strip():
                return match.group(1).strip()
        return ""

    hospital = labeled_value(r"處方醫院|醫療院所|醫院名稱|診所名稱|院所|醫院|診所")
    diagnosis = labeled_value(r"診斷名稱|診斷|病名|疾病")
    department = labeled_value(r"就醫科別|科別")
    if hospital:
        h_match = re.search(r"([\u4e00-\u9fff]{2,16}(?:醫院|診所|藥局))", hospital)
        if h_match:
            hospital = h_match.group(1)
    if not hospital:
        for line in lines:
            if re.search(r"(病人|姓名|地址)", line):
                continue
            h_match = re.search(r"([\u4e00-\u9fff]{2,16}(?:醫院|診所))", line)
            if h_match:
                hospital = h_match.group(1)
                break
    if department:
        # 通用收斂為台灣常見「XX科」（如 外科、心臟內科、耳鼻喉科），避免吃進同行右側雜訊字
        d_match = re.search(r"([\u4e00-\u9fff]{1,5}科)", department)
        if not d_match:
            d_match = re.match(r"([\u4e00-\u9fff]{2,6})", department.strip())
        department = d_match.group(1) if d_match else ""

    frequency_patterns = [
        (r"\bQID\b|(?:每天|每日|一日|一天)\s*(?:四|4)\s*(?:次|回|餐)|4\s*次(?:/日|每日)?", ["morning", "noon", "evening", "bedtime"]),
        (r"\bTID\b|(?:每天|每日|一日|一天)\s*(?:三|3)\s*(?:次|回|餐)|3\s*次(?:/日|每日)?|三餐", ["morning", "noon", "evening"]),
        (r"\bBID\b|(?:每天|每日|一日|一天)\s*(?:兩|二|2)\s*(?:次|回)|2\s*次(?:/日|每日)?", ["morning", "evening"]),
        (r"\bQAM\b|\bQD\b|\bOD\b|(?:每天|每日|一日|一天)\s*(?:一|1)\s*(?:次|回)|1\s*次(?:/日|每日)?", ["morning"]),
        (r"\bQPM\b", ["evening"]),
        (r"\bQHS\b|\bHS\b|睡前", ["bedtime"]),
    ]

    def strip_side_column_noise(line):
        # 藥袋右側常有「早上/中午/晚上/睡前」圖示欄，會被垂直線 | 或 「] 分隔，切掉避免污染該行時段
        cleaned = re.split(r"\s*(?:\|「|「\]|\|\s*(?:早上|中午|由午|晚上|睡前))", line)[0]
        return cleaned.strip()

    def find_periods(line):
        target = strip_side_column_noise(line)
        # 若有明確「每日早上一次」等複合敘述，優先尊重其明確時段
        explicit = []
        period_tokens = [
            ("morning", r"早上|早晨|早餐|早晚|\bQAM\b"),
            ("noon", r"中午|午餐|午飯"),
            ("evening", r"晚上|晚餐|晚飯|早晚|\bQPM\b"),
            ("bedtime", r"睡前|\bQHS\b|\bHS\b"),
        ]
        for period, pattern in period_tokens:
            if re.search(pattern, target, re.IGNORECASE):
                explicit.append(period)
        inferred_periods = next(
            (periods for pattern, periods in frequency_patterns if re.search(pattern, target, re.IGNORECASE)),
            None,
        )
        if explicit:
            # OCR 偶爾會把藥袋右側勾選欄的「晚上」併進用法列，
            # 令「每日三次」只剩晚上。若頻次與已辨識時段相符，補回頻次應有的時段。
            if inferred_periods and len(inferred_periods) > 1 and set(explicit).intersection(inferred_periods):
                ordered = [period for period in ("morning", "noon", "evening", "bedtime")
                           if period in set(explicit).union(inferred_periods)]
                return ordered, any(period not in explicit for period in ordered)
            if inferred_periods and len(inferred_periods) == 1 and len(explicit) > 1:
                matching = [period for period in ("morning", "noon", "evening", "bedtime")
                            if period in explicit and period in inferred_periods]
                return matching or [explicit[0]], False
            return explicit, False
        if inferred_periods:
            return inferred_periods, True
        return [""], False

    def clean_medication_name(line):
        name = strip_side_column_noise(line)
        # 去掉右側欄位分隔線前的雜訊與開頭藥局碼，例如 燃(75)Yd6"、依 數| (45)S-b4、2 洋|
        if "|" in name:
            parts = [p.strip() for p in name.split("|") if p.strip()]
            med_part = next((p for p in parts if re.search(r"[A-Za-z]{4,}|[\u4e00-\u9fff]{2,}(?:錠|丸|散|膠囊|藥水|滴劑|藥膏|軟膏)", p)), parts[0])
            name = med_part
        name = re.sub(r"^[^\u4e00-\u9fffA-Za-z(（]*", "", name)
        name = re.sub(r"^[\u4e00-\u9fff\s]{0,3}[(（]\s*\d{1,3}\s*[)）]\s*[A-Za-z0-9_-]{1,6}[\"”']?\s*", "", name)
        name = re.sub(r"^\s*(?:\d+[.、)）]|[-*])\s*", "", name)
        name = re.sub(r"^(?:藥品名稱|樂品名稱|藥物名稱|藥名|學名|原名|商品名|中文名|藥品|藥物)\s*[:：]?\s*", "", name)
        name = re.sub(r"\bT\d{2,}\b", " ", name, flags=re.IGNORECASE)
        name = re.sub(r"\b\d+(?:\.\d+)?\s*(?:mg|mcg|μg|g|ml|mL|IU|%)\b", " ", name, flags=re.IGNORECASE)
        name = re.sub(r"\d+(?:\.\d+)?\s*(?:克|公克|顆|錠|粒|片|包|滴|個|次|毫升|毫克|#|tabs?|caps?)", " ", name, flags=re.IGNORECASE)
        name = re.sub(r"\b(?:QID|TID|BID|QAM|QPM|QHS|QD|OD|HS|AC|PC|PRN|PO|BIDAC|TIDPC)\b", " ", name, flags=re.IGNORECASE)
        name = re.sub(r"(?:每天|每日|一日|一天)\s*[^\s]{1,12}", " ", name)
        name = re.sub(r"飯前|餐前|飯後|餐後|睡前|早晚|早上|早晨|早餐|中午|午餐|晚上|晚餐|左眼|右眼|每次(?:服用|版用)?|局部使用|口服|外用|眼用|點眼|點耳|服用|三餐", " ", name)
        name = re.sub(r"\d+\s*(?:天|日|週|星期)", " ", name)
        name = re.sub(r"\b(?:tablets?|capsules?|tab|cap|oral|ointment|drops?)\b", " ", name, flags=re.IGNORECASE)
        # 若為純英文藥名行（如 REASON TABLETS / ACETAL TABLET / BACITRACIN NEOMYCIN），移除尾端殘留 OCR 中文雜訊
        if re.search(r"[A-Za-z]{4,}", name) and not re.search(r"[\u4e00-\u9fff]{2,}(?:錠|丸|散|膠囊|藥水|滴劑|藥膏|軟膏)", name):
            eng_tokens = re.findall(r"[A-Za-z][A-Za-z-]{2,}", name)
            if eng_tokens:
                name = " ".join(eng_tokens)
        name = re.sub(r"\s+", " ", name).strip(" -_.,;:：/|()（）[]\"”'")
        return name

    def classify_medication(hint: str, fallback_name: str = ""):
        """辨識施用部位與實際劑型；眼用藥膏仍是藥膏，不會誤標成眼藥水。"""
        combined = f"{hint} {fallback_name}"
        has_ointment = bool(re.search(
            r"眼膏|藥膏|軟膏|乳膏|凝膠|ointment|\boint\b|\bcream\b|\bgel\b",
            combined, re.IGNORECASE,
        ))
        has_drops = bool(re.search(
            r"眼藥水|滴眼液|藥水|滴劑|ophthalmic\s*(?:solution|soln)|\bsoln\b|\bdrops?\b|\d+(?:\.\d+)?\s*滴",
            combined, re.IGNORECASE,
        ))
        if re.search(r"點耳|耳用|耳藥|\botic\b|\bear\b", combined, re.IGNORECASE):
            return "ear", "ointment" if has_ointment else ("eye_drop" if has_drops else "unknown")
        if re.search(r"眼用|點眼|眼藥|ophthalmic|\beye\b", combined, re.IGNORECASE):
            return "eye", "ointment" if has_ointment else ("eye_drop" if has_drops else "unknown")
        if has_ointment or re.search(r"外用|局部|塗抹|擦藥|\btopical\b|\bexternal\b", combined, re.IGNORECASE):
            return "topical", "ointment" if has_ointment or re.search(r"外用|局部|塗抹|擦藥", combined) else "unknown"
        if re.search(r"膠囊|capsule|\bcap\b", combined, re.IGNORECASE):
            return "oral", "capsule"
        if re.search(r"口服|服用|吞服|\boral\b|\bpo\b|錠|粒|顆|片|丸|tablet", combined, re.IGNORECASE):
            return "oral", "round_tablet"
        return "as_prescribed", "unknown"

    def infer_timing(text_value: str, usage: str):
        if re.search(r"飯前|餐前|\bAC\b", text_value, re.IGNORECASE):
            return "before_meal"
        if re.search(r"飯後|餐後|\bPC\b", text_value, re.IGNORECASE):
            return "after_meal"
        if re.search(r"睡前|\bQHS\b|\bHS\b", text_value, re.IGNORECASE):
            return "bedtime"
        if re.search(r"\bPRN\b|需要時", text_value, re.IGNORECASE):
            return "as_needed"
        # 口服藥袋常只列「每日三次／三餐」；依專案約定預設飯後。
        if usage == "oral" and re.search(r"每日|每天|一日|一天|三餐|飯", text_value):
            return "after_meal"
        # 非口服藥若沒有明確餐前、餐後或睡前指示，圖卡用叉叉表示無餐時限制。
        if usage in ("eye", "ear", "topical"):
            return "anytime"
        return "as_prescribed"

    def extract_quantity_and_unit(regimen_str: str):
        regimen_str = unicodedata.normalize("NFKC", regimen_str)
        compact = re.sub(r"\s+", "", regimen_str)
        number_pattern = r"(?:\d+(?:\.\d+)?|\d+\s*/\s*\d+|[½¼¾]|半|[一二兩三四五六七八九十]+)"

        def parse_dose_number(raw_num):
            raw_num = re.sub(r"\s+", "", raw_num)
            if raw_num in ("½", "¼", "¾"):
                return {"½": 0.5, "¼": 0.25, "¾": 0.75}[raw_num]
            if raw_num == "半":
                return 0.5
            if "/" in raw_num:
                numerator, denominator = raw_num.split("/", 1)
                return float(numerator) / float(denominator) if float(denominator) else None
            if re.fullmatch(r"\d+(?:\.\d+)?", raw_num):
                return float(raw_num)
            chinese_values = {"一": 1, "二": 2, "兩": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
            if "十" in raw_num:
                tens, _, ones = raw_num.partition("十")
                return float((chinese_values.get(tens, 1) if tens else 1) * 10 + chinese_values.get(ones, 0))
            return float(chinese_values.get(raw_num, 0)) or None
        # 藥膏常寫「每次 1 適量」；依需求統一顯示 ×1，不把「適量」印在小藥單上。
        if "適量" in compact:
            approximate = re.search(rf"(?:每次|每回|用量)?({number_pattern})適量", compact)
            return (parse_dose_number(approximate.group(1)) if approximate else None) or 1.0, ""

        dose_units = r"顆|錠|粒|片|包|滴|噴|吸|個|支|條|瓶|毫升|ml|#|tabs?|caps?"
        # 優先讀「每次」後的實際劑量，避免把「每日三次」錯當成服用數量。
        after_each = re.search(
            rf"(?:每次|每回|每劑|單次)(?:(?:服用|使用|塗抹|滴入|點眼|口服|外用|用量))*\s*({number_pattern}|[|\[\]Il工])\s*({dose_units})?",
            regimen_str, re.IGNORECASE,
        )
        if after_each:
            raw_num, raw_unit = after_each.groups()
            if raw_num in ("|", "[", "]", "I", "l", "工"):
                return 1.0, raw_unit or ""
            qty = parse_dose_number(raw_num)
            if qty is None:
                return None, ""
            if 0 < qty <= 10:
                unit = (raw_unit or "").lower()
                return qty, {"片": "錠", "tab": "錠", "tabs": "錠", "cap": "顆", "caps": "顆", "ml": "毫升", "#": "顆"}.get(unit, unit)

        # 一般每次劑量；不把「次」視為數量單位，避免把每日頻率讀成 ×3。
        amount_match = re.search(rf"({number_pattern})\s*({dose_units})", regimen_str, re.IGNORECASE)
        if amount_match:
            qty = parse_dose_number(amount_match.group(1))
            if qty is None:
                return None, ""
            raw_unit = amount_match.group(2).lower()
            unit = {"片": "錠", "tab": "錠", "tabs": "錠", "cap": "顆", "caps": "顆", "ml": "毫升", "#": "顆"}.get(raw_unit, raw_unit)
            return qty, unit

        # 通用尾端純英文數字補強（來自 __QTY_TAIL__ 或中欄尾端 1H / 1KY / 單獨數字）
        qty_tail_match = re.search(r"__QTY_TAIL__\s*(.+)$", regimen_str)
        if qty_tail_match:
            tail_str = qty_tail_match.group(1)
            num_in_tail = re.search(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)(?![0-9.])", tail_str)
            if num_in_tail:
                val = float(num_in_tail.group(1))
                if 0.25 <= val <= 10:
                    unit_hint = re.search(r"(顆|錠|粒|片|包|滴|個)", regimen_str)
                    return val, (unit_hint.group(1) if unit_hint else "顆")

        tail_num = re.search(r"(?:^|\s)(\d+(?:\.\d+)?)(?:H|KY|h|ky)\b|(?:^|\s)(\d+(?:\.\d+)?)\s*$", regimen_str)
        if tail_num:
            val = float(tail_num.group(1) or tail_num.group(2))
            if 0 < val <= 10:
                unit_hint = re.search(r"(顆|錠|粒|片|包|滴|個)", regimen_str)
                return val, (unit_hint.group(1) if unit_hint else "顆")

        # 單獨出現「[粒 / |粒」（點陣列印 1 常被辨識成 [ 或 |）
        bracket_one = re.search(r"[|\[\]Il]\s*(顆|錠|粒|片|包|滴|個|支|條)", regimen_str)
        if bracket_one:
            return 1.0, bracket_one.group(1)

        return None, ""

    # 若 2D 座標已成功切出「左：藥品名稱 ｜ 中：服用方法與數量」表格，優先按由上到下、左到右精準解析
    if table_rows:
        medications = []
        inferred_frequency = False
        for raw_name_cell, raw_reg_cell in table_rows:
            name = clean_medication_name(raw_name_cell)
            if len(name) < 2 or re.fullmatch(r"[\d\W_]+", name):
                continue

            quantity, unit = extract_quantity_and_unit(raw_reg_cell)

            single_med_document_context = " ".join(lines) if len(table_rows) == 1 else ""
            combined_hint = f"{raw_name_cell} {raw_reg_cell} {single_med_document_context}"
            usage, form = classify_medication(combined_hint, name)
            # 列欄 OCR 有時會漏掉「眼膏」標示；仍以藥名劑型字樣優先。
            if usage == "as_prescribed" and unit in ("支", "條"):
                usage, form = "topical", "ointment"
            elif usage == "as_prescribed" and unit == "個" and not re.search(
                r"口服|服用|吞服|\boral\b|\bpo\b|capsule|tablets?|膠囊|錠|粒|顆",
                combined_hint, re.IGNORECASE,
            ):
                usage, form = "topical", "ointment"
            timing = infer_timing(raw_reg_cell, usage)

            periods, inferred = find_periods(raw_reg_cell)
            inferred_frequency = inferred_frequency or inferred
            for period in dict.fromkeys(periods):
                medications.append({
                    "name": name,
                    "period": period,
                    "form": form,
                    "quantity": quantity,
                    "unit": unit,
                    "timing": timing,
                    "usage": usage,
                })

        if medications:
            warnings = ["這是 OCR 初步辨識結果；請以原藥袋及醫師／藥師指示為準。"]
            if any(not med["period"] for med in medications):
                warnings.append("部分藥品未辨識出服用時段，請依原藥袋選擇時段。")
            if inferred_frequency:
                warnings.append("部分時段由每日頻次推估，請再次核對原藥袋。")
            return {
                "title": diagnosis or department or "",
                "hospital": hospital,
                "medications": medications,
            }, warnings

    content_lines = []
    for line in lines:
        if re.search(
            r"注意事項|副作用|Instructions?\(s\)|Please verify|核對藥袋|verify patient|appearance and quantity",
            line,
            re.IGNORECASE,
        ):
            continue
        content_lines.append(line)

    generic_name = ""
    generic_label = re.compile(r"(?:藥品名稱|樂品名稱|藥物名稱|藥名|學名|原名|Generic\s*Name|GenericName|Drug\s*Name)\s*[:：]?\s*(.*)$", re.IGNORECASE)
    code_name = re.compile(r"\b[A-Z]\d{2,}\s+([A-Za-z][A-Za-z-]{3,})\b", re.IGNORECASE)
    for line in content_lines:
        match = code_name.search(line)
        if match:
            generic_name = clean_medication_name(match.group(1))
            break
    for line in content_lines if not generic_name else []:
        match = generic_label.search(line)
        if match and match.group(1).strip():
            candidate = clean_medication_name(match.group(1))
            if re.search(r"[A-Za-z\u4e00-\u9fff]{2,}", candidate) and not re.search(
                r"appearance|quantity|generic\s*name|drug\s*name|外觀|總量", candidate, re.IGNORECASE
            ):
                generic_name = candidate
                break

    brand_name = ""
    brand_label = re.compile(r"(?:商品名|品牌名|中文名|Brand\s*Name|Chinese\s*Name)", re.IGNORECASE)
    for index, line in enumerate(content_lines):
        match = brand_label.search(line)
        if not match:
            continue
        value = line[match.end():]
        value = re.sub(r"^[\s\d/／]*(?:中文名|Chinese\s*Name)?\s*[:：]?\s*", "", value, flags=re.IGNORECASE)
        candidate = clean_medication_name(value)
        if not re.search(r"[A-Za-z]{4,}|^[\u4e00-\u9fff]{3,}$", candidate):
            for following_line in content_lines[index + 1:index + 9]:
                if brand_label.search(following_line):
                    continue
                candidate = clean_medication_name(following_line)
                if re.search(r"[A-Za-z]{4,}|^[\u4e00-\u9fff]{3,}$", candidate):
                    break
        if re.search(r"[A-Za-z]{4,}|^[\u4e00-\u9fff]{3,}$", candidate):
            brand_name = candidate
            break

    if generic_name and brand_name and brand_name.lower() not in generic_name.lower():
        medication_name = f"{generic_name}（{brand_name}）"
    else:
        medication_name = generic_name or brand_name

    form_lines = [
        line for line in lines
        if re.search(r"劑型|Dosage\s*[- ]?form|藥品型", line, re.IGNORECASE)
    ]
    regimen_lines = [
        line for line in lines
        if re.search(
            r"用法用量|每天|每日|一日|一天|QID|TID|BID|QD|QHS|早晚|早上|早餐|中午|午餐|晚上|晚餐|睡前|飯前|餐前|飯後|餐後|每次",
            line,
            re.IGNORECASE,
        )
        and not re.search(r"注意事項|副作用|藥膏.*避免|可能", line)
    ]

    if medication_name and regimen_lines:
        form_text = " ".join(form_lines)
        regimen_text = " ".join(regimen_lines)
        combined_form_hint = f"{form_text} {medication_name} {regimen_text}"
        usage, form = classify_medication(combined_form_hint, medication_name)
        timing = infer_timing(regimen_text, usage)
        quantity, unit = extract_quantity_and_unit(regimen_text)

        periods, inferred = find_periods(regimen_text)
        if periods != [""]:
            medications = [{
                "name": medication_name,
                "period": period,
                "form": form,
                "quantity": quantity,
                "unit": unit,
                "timing": timing,
                "usage": usage,
            } for period in dict.fromkeys(periods)]
            warnings = ["這是 OCR 初步辨識結果；請以原藥袋及醫師／藥師指示為準。"]
            if inferred:
                warnings.append("部分時段由每日頻次推估，請再次核對原藥袋。")
            return {
                "title": diagnosis or "",
                "hospital": hospital,
                "medications": medications,
            }, warnings

    medications = []
    inferred_frequency = False
    candidate_pattern = re.compile(
        r"\b(?:\d+(?:\.\d+)?\s*(?:mg|mcg|μg|g|ml|mL)|QID|TID|BID|QAM|QPM|QHS|QD|OD|HS|PRN|AC|PC|TABLETS?|CAPSULES?)\b"
        r"|\d+(?:\.\d+)?\s*(?:顆|錠|粒|片|包|滴|個|次|毫升|#|tabs?|caps?)"
        r"|每日|每天|一日|一天|三餐|每次|飯前|餐前|飯後|餐後|口服|外用|點眼|點耳|藥膏|軟膏|膠囊|錠劑"
        r"|藥品名稱|藥物名稱|藥名|學名|商品名|品牌名|Generic\s*Name|Brand\s*Name",
        re.IGNORECASE,
    )

    dose_context_pattern = re.compile(
        r"每次|每回|每劑|單次|用量|QID|TID|BID|QAM|QPM|QHS|QD|OD|HS|PRN|"
        r"飯前|餐前|飯後|餐後|隨餐|早上|早晨|中午|晚上|睡前|"
        r"\d+(?:\.\d+)?\s*(?:顆|錠|粒|片|包|滴|噴|吸|個|支|條|瓶|毫升|ml|#|tabs?|caps?)",
        re.IGNORECASE,
    )

    for line_index, line in enumerate(lines):
        if re.search(r"^(?:醫療院所|處方醫院|醫院|診所|診斷|病名|就醫科別|科別|姓名|病歷|地址|電話|日期|領藥|總量|醫師|藥師)\s*[:：]", line):
            continue
        if re.search(r"注意事項|副作用|避免|不可口服|Please verify|核對藥袋", line, re.IGNORECASE):
            continue
        if not candidate_pattern.search(line):
            continue

        core_line = strip_side_column_noise(line)
        name = clean_medication_name(core_line)
        if len(name) < 2 or re.fullmatch(r"[\d\W_]+", name):
            continue
        has_name_label = re.search(
            r"藥品名稱|藥物名稱|藥名|學名|商品名|品牌名|Generic\s*Name|Brand\s*Name",
            core_line,
            re.IGNORECASE,
        )
        has_latin_name = re.search(r"[A-Za-z]{4,}", name)
        has_chinese_form_name = re.search(r"[\u4e00-\u9fff]{2,}(?:錠|丸|散|膠囊|藥水|滴劑|藥膏|軟膏|錠劑)", name)
        if not (has_name_label or has_latin_name or has_chinese_form_name):
            continue
        # 排除表頭欄位或雜訊（如 Sex(M.F)、Quantity、Dispense Date）
        if re.search(r"\b(?:Sex|Birthday|Quantity|Dispense|Morning|Noon|Night|Bedtime|Before|After|meals|Oral|External|Injection)\b", name, re.IGNORECASE):
            continue

        regimen_context = core_line
        if not dose_context_pattern.search(core_line):
            for neighbor_index in (line_index + 1, line_index - 1):
                if not 0 <= neighbor_index < len(lines):
                    continue
                neighbor = strip_side_column_noise(lines[neighbor_index])
                if not dose_context_pattern.search(neighbor):
                    continue
                neighbor_name = clean_medication_name(neighbor)
                if has_plausible_medication_name(neighbor_name):
                    continue
                regimen_context = f"{regimen_context} {neighbor}"
                break

        quantity, unit = extract_quantity_and_unit(regimen_context)
        usage, form = classify_medication(regimen_context, name)
        timing = infer_timing(regimen_context, usage)

        periods, inferred = find_periods(regimen_context)
        inferred_frequency = inferred_frequency or inferred
        for period in dict.fromkeys(periods):
            medications.append({
                "name": name,
                "period": period,
                "form": form,
                "quantity": quantity,
                "unit": unit,
                "timing": timing,
                "usage": usage,
            })

    # 多輪 OCR 模糊去重：合併不同 pass 造成的 1~2 字元 OCR 差異與雜訊重複項
    def normalize_drug_key(drug_name: str) -> str:
        return re.sub(r"[^a-z0-9\u4e00-\u9fff]", "", drug_name.lower())

    def is_same_drug(key_a: str, key_b: str) -> bool:
        if not key_a or not key_b:
            return False
        if key_a == key_b:
            return True
        shorter, longer = (key_a, key_b) if len(key_a) <= len(key_b) else (key_b, key_a)
        if len(shorter) >= 4 and shorter in longer:
            return True
        return SequenceMatcher(None, key_a, key_b).ratio() >= 0.72

    def med_quality_score(med: dict) -> tuple:
        return (
            1 if med["period"] else 0,
            1 if med["quantity"] is not None else 0,
            1 if med["timing"] != "as_prescribed" else 0,
            1 if med["usage"] != "as_prescribed" else 0,
            -len(med["name"]),  # 同品質時優先選較乾淨、沒有多餘雜訊的短藥名
        )

    # 先將所有項目依藥品相似度分群，每群選出最乾淨的代表藥名
    groups = []  # list of {"key": str, "items": list[dict]}
    for med in medications:
        key = normalize_drug_key(med["name"])
        matched_group = next((g for g in groups if is_same_drug(g["key"], key)), None)
        if matched_group is None:
            groups.append({"key": key, "items": [med]})
        else:
            matched_group["items"].append(med)

    cleaned_medications = []
    for group in groups:
        items = group["items"]
        has_any_period = any(item["period"] for item in items)
        if has_any_period:
            items = [item for item in items if item["period"]]

        # 群組內挑出最乾淨的代表藥名（優先有明確時段且名稱較簡潔者）
        canonical_name = max(items, key=med_quality_score)["name"]

        by_period = {}
        for item in items:
            p = item["period"]
            candidate = {**item, "name": canonical_name}
            if p not in by_period or med_quality_score(candidate) > med_quality_score(by_period[p]):
                by_period[p] = candidate
        cleaned_medications.extend(by_period.values())

    medications = cleaned_medications

    warnings = ["這是 OCR 初步辨識結果；請以原藥袋及醫師／藥師指示為準。"]
    if not medications:
        warnings.append("目前無法可靠辨識藥名與用法；請重新拍攝，或先由藥師協助確認。")
    if any(not med["period"] for med in medications):
        warnings.append("部分藥品未辨識出服用時段，請依原藥袋選擇時段。")
    if inferred_frequency:
        warnings.append("部分時段由每日頻次縮寫推估，請再次核對原藥袋。")

    return {
        "title": diagnosis or department or "",
        "hospital": hospital,
        "medications": medications,
    }, warnings


def score_prescription_candidate(prescription: dict, text: str) -> int:
    """依藥名、每次用量、劑型、施用方式與時段品質選出 OCR 候選。"""
    def plausible_name(name):
        if re.search(
            r"\b(?:quantity|appearance|imprint|dosage\s*[- ]?form|generic\s*name|brand\s*name|indication|administration)\b"
            r"|外觀|標記|總量|數量|規格|劑型|學名|商品名|用法|診斷|適應症|緩解|疼痛|副鼻腔|呼吸器|困難|小手術|內服藥|外用藥|注射藥|口服藥|內服|外用|注射",
            name,
            re.IGNORECASE,
        ):
            return False
        if re.search(r"[\u4e00-\u9fff]{2,}", name) and not re.search(r"[A-Za-z]{4,}", name):
            return True
        words = re.findall(r"[A-Za-z0-9]+", name)
        if not words or len(words) > 5:
            return False
        allowed = sum(1 for char in name if char.isalnum() or "\u4e00" <= char <= "\u9fff" or char in " -")
        if allowed / max(len(name), 1) < 0.72:
            return False
        long_words = [word for word in words if len(re.sub(r"\d", "", word)) >= 6]
        short_words = [word for word in words if len(re.sub(r"\d", "", word)) < 4]
        return bool(long_words) and len(short_words) <= 2

    medications = prescription.get("medications") or []
    score = 0
    for med in medications:
        name = med.get("name", "")
        if name and "待辨識" not in name:
            score += 15
        if med.get("quantity") is not None:
            score += 40
        else:
            score -= 35
        if med.get("usage") not in (None, "as_prescribed"):
            score += 8
        if med.get("form") not in (None, "unknown"):
            score += 14
        if med.get("timing") not in (None, "as_prescribed"):
            score += 8
        if med.get("period"):
            score += 12

    if prescription.get("title"):
        score += 10
    if prescription.get("hospital"):
        score += 5
    useful_markers = re.findall(
        r"藥品|藥名|診斷|診所|醫院|每天|每日|口服|外用|飯前|飯後|毫克|\bmg\b|\bQID\b|\bBID\b",
        text,
        re.IGNORECASE,
    )
    distinct_names = set()
    invalid_name_count = 0
    valid_medication_count = 0
    for med in medications:
        name = re.sub(r"\s+", " ", med.get("name", "")).strip()
        if not name or not plausible_name(name):
            invalid_name_count += 1
            continue
        distinct_names.add(name.casefold())
        valid_medication_count += 1
    return (
        min(len(distinct_names), 10) * 150
        + min(valid_medication_count, 20) * 5
        - min(invalid_name_count, 10) * 80
        + score
        + min(sum(med.get("quantity") is not None for med in medications), 20) * 10
        - min(sum(med.get("quantity") is None for med in medications), 20) * 15
        + min(len(useful_markers), 20)
    )


def refine_detected_forms(prescription: dict) -> dict:
    """用已辨識的施用部位與劑量單位補齊劑型，不以未知劑型猜成藥錠。"""
    for med in prescription.get("medications") or []:
        unit = str(med.get("unit") or "").strip().lower()
        if med.get("usage") == "eye" and unit in ("滴", "drop", "drops"):
            med["form"] = "eye_drop"
        elif med.get("usage") == "topical" and unit in ("支", "條", "個"):
            med["form"] = "ointment"
    return prescription


def normalize_ocr_candidate(prescription: dict, warnings: list, context_text: str = ""):
    refine_detected_forms(prescription)
    name_aliases = {
        "sinomnin": "Sinomin",
        "bacjtracin": "BACITRACIN",
        "tetracycjine": "Tetracycline",
        "ttracyeline": "Tetracycline",
    }
    for med in prescription.get("medications") or []:
        name = str(med.get("name") or "")
        med["name"] = re.sub(
            r"\bSinomnin\b|\bBacjtracin\b|\bTetracycJine\b|\bTtracyeline\b",
            lambda match: name_aliases[match.group(0).lower()],
            name,
            flags=re.IGNORECASE,
        )
        if med.get("form") == "ointment" and med.get("usage") == "topical":
            name_tokens = re.findall(r"[A-Za-z][A-Za-z0-9-]{3,}", med["name"])
            for context_line in context_text.splitlines():
                has_matching_name = any(
                    SequenceMatcher(None, token.casefold(), observed.casefold()).ratio() >= 0.70
                    for token in name_tokens
                    for observed in re.findall(r"[A-Za-z][A-Za-z0-9-]{3,}", context_line)
                )
                if has_matching_name and re.search(r"\beye\b|\boph\b|眼用|眼膏|點眼|眼藥", context_line, re.IGNORECASE):
                    med["usage"] = "eye"
                    break
        med["name"] = re.sub(
            r"^Tetracycline\s*[（(]\s*Tetracycline\s*[）)]$",
            "Tetracycline",
            med["name"],
            flags=re.IGNORECASE,
        )
    if all(med.get("form") not in (None, "unknown") for med in prescription.get("medications") or []):
        warnings = [warning for warning in warnings if "劑型無法確定" not in warning]
    return prescription, warnings


def needs_ocr_retry(prescription: dict) -> bool:
    medications = prescription.get("medications") or []
    return not medications or any(
        med.get("quantity") is None
        or med.get("form") in (None, "unknown")
        or med.get("usage") in (None, "as_prescribed")
        or not med.get("period")
        for med in medications
    )


async def synthesize_mp3(text: str, voice: str, rate: str, output_path: Path) -> None:
    communicate = edge_tts.Communicate(text=text, voice=voice, rate=rate)
    await communicate.save(str(output_path))


def get_or_create_tts_mp3(text: str, voice: str = DEFAULT_VOICE, rate: str = DEFAULT_RATE) -> Path:
    cache_key = hashlib.sha256(f"{voice}|{rate}|{text}".encode("utf-8")).hexdigest()[:24]
    mp3_path = TTS_CACHE_DIR / f"{cache_key}.mp3"
    if mp3_path.exists() and mp3_path.stat().st_size > 0:
        return mp3_path

    tmp_path = TTS_CACHE_DIR / f"{cache_key}.tmp.mp3"
    asyncio.run(synthesize_mp3(text, voice, rate, tmp_path))
    os.replace(tmp_path, mp3_path)
    return mp3_path


class MedHelperHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(FRONTEND_DIR), **kwargs)

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/health":
            self.send_json(200, {"status": "ok"})
            return
        if parsed.path == "/api/tts":
            self.handle_tts(parsed.query)
            return
        super().do_GET()

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path != "/api/ocr":
            self.send_error(404)
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.send_json(400, {"error": "無效的上傳內容長度。"})
            return
        if length <= 0 or length > MAX_OCR_UPLOAD_BYTES:
            self.send_json(413, {"error": "圖片不可為空，且檔案需小於 12 MB。"})
            return

        self.handle_ocr(self.rfile.read(length))

    def send_json(self, status: int, payload: dict):
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(encoded)

    def handle_ocr(self, request_body: bytes):
        if cv2 is None or np is None or pytesseract is None:
            self.send_json(503, {
                "error": "伺服器缺少 OCR Python 套件；請安裝 requirements.txt 後重新啟動。"
            })
            return

        content_type = self.headers.get("Content-Type", "")
        mime_message = BytesParser(policy=policy.default).parsebytes(
            f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8") + request_body
        )
        if not mime_message.is_multipart():
            self.send_json(400, {"error": "請以圖片檔案上傳藥袋。"})
            return

        image_bytes = None
        for part in mime_message.iter_parts():
            if part.get_param("name", header="content-disposition") == "image":
                image_bytes = part.get_payload(decode=True)
                break
        if not image_bytes:
            self.send_json(400, {"error": "沒有收到藥袋圖片。"})
            return

        configure_tesseract()

        try:
            variants = preprocess_prescription_variants(image_bytes)
            processed = variants[0][1]
            project_tessdata = BASE_DIR / ".pydeps" / "tessdata"
            tessdata_config = ""
            has_project_languages = all(
                (project_tessdata / f"{language}.traineddata").is_file()
                for language in ("chi_tra", "eng")
            )
            if has_project_languages:
                os.environ["TESSDATA_PREFIX"] = str(project_tessdata)

            available_languages = pytesseract.get_languages(config="")
            if "chi_tra" not in available_languages:
                self.send_json(503, {
                    "error": "Tesseract 尚未安裝繁體中文 chi_tra 語言資料。請安裝 Tesseract OCR 與繁體中文語言包後重試。"
                })
                return

            has_eng = "eng" in available_languages

            # 快速路徑：沿用原本的 2D 表格欄位辨識，清楚藥袋不必付出額外 OCR 成本。
            rows_primary = extract_spatial_rows(processed, lang="chi_tra", config="--oem 1 --psm 6")
            table_rows = extract_table_medications_from_layout(processed, rows_primary, rows_primary, has_eng=has_eng)

            raw_text = "\n".join(r["text"] for r in rows_primary if r["text"].strip())
            prescription, warnings = parse_prescription_text(raw_text, table_rows=table_rows)
            prescription, warnings = normalize_ocr_candidate(prescription, warnings, raw_text)

            best = {
                "text": raw_text,
                "prescription": prescription,
                "warnings": warnings,
                "score": score_prescription_candidate(prescription, raw_text),
            }
            generic_prescription, generic_warnings = parse_prescription_text_fallback(raw_text)
            generic_prescription, generic_warnings = normalize_ocr_candidate(
                generic_prescription, generic_warnings, raw_text,
            )
            generic_score = score_prescription_candidate(generic_prescription, raw_text)
            if generic_score > best["score"]:
                best = {
                    "text": raw_text,
                    "prescription": generic_prescription,
                    "warnings": generic_warnings,
                    "score": generic_score,
                }

            # 只有欄位缺漏時才升級辨識：換用亮度正規化、局部二值化、Otsu，
            # 並加跑稀疏版面與藥名／用法焦點裁切，讓清楚與皺淡藥袋使用不同影像候選。
            if needs_ocr_retry(best["prescription"]):
                fallback_lang = "chi_tra+eng" if has_eng else "chi_tra"

                def consider_candidate(candidate_text, candidate_prescription, candidate_warnings):
                    nonlocal best
                    candidate_prescription, candidate_warnings = normalize_ocr_candidate(
                        candidate_prescription, candidate_warnings, candidate_text,
                    )
                    candidates = [(candidate_prescription, candidate_warnings)]
                    fallback_prescription, fallback_warnings = parse_prescription_text_fallback(candidate_text)
                    fallback_prescription, fallback_warnings = normalize_ocr_candidate(
                        fallback_prescription, fallback_warnings, candidate_text,
                    )
                    candidates.append((fallback_prescription, fallback_warnings))
                    for parsed, parsed_warnings in candidates:
                        score = score_prescription_candidate(parsed, candidate_text)
                        if score > best["score"]:
                            best = {
                                "text": candidate_text,
                                "prescription": parsed,
                                "warnings": parsed_warnings,
                                "score": score,
                            }

                for variant_name, variant_image in variants[1:]:
                    full_text = pytesseract.image_to_string(
                        variant_image, lang=fallback_lang, config="--oem 1 --psm 6",
                    ).strip()
                    if full_text:
                        candidate, candidate_warnings = parse_prescription_text(full_text)
                        consider_candidate(full_text, candidate, candidate_warnings)
                        if not needs_ocr_retry(best["prescription"]):
                            break

                    if variant_name in ("normalized", "adaptive"):
                        rows_alt = extract_spatial_rows(variant_image, lang="chi_tra", config="--oem 1 --psm 6")
                        table_alt = extract_table_medications_from_layout(
                            variant_image, rows_alt, rows_alt, has_eng=has_eng,
                        )
                        rows_text = "\n".join(row["text"] for row in rows_alt if row["text"].strip())
                        if rows_text:
                            candidate, candidate_warnings = parse_prescription_text(rows_text, table_rows=table_alt)
                            consider_candidate(rows_text, candidate, candidate_warnings)

                        image_height, image_width = variant_image.shape[:2]
                        product_crop = variant_image[
                            int(image_height * 0.24):int(image_height * 0.43),
                            int(image_width * 0.05):int(image_width * 0.94),
                        ]
                        instruction_crop = variant_image[
                            int(image_height * 0.38):int(image_height * 0.58),
                            int(image_width * 0.04):int(image_width * 0.97),
                        ]
                        focused_parts = []
                        for crop, scale in ((product_crop, 1.5), (instruction_crop, 2.0)):
                            if crop.size == 0:
                                continue
                            enlarged = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
                            recognized = pytesseract.image_to_string(
                                enlarged, lang=fallback_lang, config="--oem 1 --psm 6",
                            ).strip()
                            if recognized:
                                focused_parts.append(recognized)
                        focused_text = "\n".join(focused_parts)
                        if focused_text:
                            candidate, candidate_warnings = parse_prescription_text(focused_text)
                            consider_candidate(focused_text, candidate, candidate_warnings)
                            if not needs_ocr_retry(best["prescription"]):
                                break

                    if variant_name == "normalized":
                        sparse_text = pytesseract.image_to_string(
                            variant_image, lang=fallback_lang, config="--oem 1 --psm 11",
                        ).strip()
                        if sparse_text:
                            candidate, candidate_warnings = parse_prescription_text(sparse_text)
                            consider_candidate(sparse_text, candidate, candidate_warnings)

            raw_text = best["text"]
            prescription = best["prescription"]
            warnings = best["warnings"]

            self.send_json(200, {
                "status": "ok",
                "rawText": raw_text,
                "prescription": prescription,
                "warnings": warnings,
            })
        except ValueError as exc:
            self.send_json(400, {"error": str(exc)})
        except Exception as exc:
            message = str(exc)
            if "Tesseract" in type(exc).__name__ or "tessdata" in message.lower():
                message = "找不到 Tesseract 執行檔或繁體中文語言包。請依 README 安裝 OCR 元件後重試。"
            self.send_json(503, {"error": f"藥袋辨識失敗：{message}"})

    def handle_tts(self, query_string: str):
        params = parse_qs(query_string)
        text = (params.get("text") or [""])[0].strip()
        voice = (params.get("voice") or [DEFAULT_VOICE])[0].strip() or DEFAULT_VOICE
        rate = (params.get("rate") or [DEFAULT_RATE])[0].strip() or DEFAULT_RATE

        if not text:
            self.send_response(400)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(b'{"error":"missing text parameter"}')
            return

        try:
            mp3_path = get_or_create_tts_mp3(text, voice=voice, rate=rate)
            audio_bytes = mp3_path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Content-Length", str(len(audio_bytes)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            self.wfile.write(audio_bytes)
        except Exception as exc:
            self.send_response(500)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            msg = f'{{"error":"TTS generation failed: {str(exc)}"}}'.encode("utf-8")
            self.wfile.write(msg)


def main():
    port = int(os.environ.get("PORT", "8765"))
    server = ThreadingHTTPServer(("0.0.0.0", port), MedHelperHandler)
    print(f"用藥小幫手伺服器已啟動：http://localhost:{port}/ (微軟 Edge-TTS: {DEFAULT_VOICE})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n伺服器已停止。")
        server.server_close()


if __name__ == "__main__":
    main()
