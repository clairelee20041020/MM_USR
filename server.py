#!/usr/bin/env python3
"""
用藥小幫手 — 本地開發伺服器（靜態網頁 + 微軟 Edge-TTS 台灣腔語音 API）
啟動方式：
    python3 server.py
預設監聽：http://localhost:8765/
"""

import asyncio
import base64
import hashlib
import json
import os
import re
import shutil
import sys
from email import policy
from email.parser import BytesParser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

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


def preprocess_prescription_image(image_bytes: bytes):
    """校正藥袋紙面並保留灰階細節，避免強二值化抹掉淺色文字。"""
    image_array = np.frombuffer(image_bytes, dtype=np.uint8)
    image = cv2.imdecode(image_array, cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError("無法讀取圖片，請改用清晰的 JPG 或 PNG 藥袋照片。")

    height, width = image.shape[:2]
    longest_side = max(height, width)
    if longest_side > 2800:
        scale = 2800 / longest_side
        image = cv2.resize(image, (int(width * scale), int(height * scale)), interpolation=cv2.INTER_AREA)

    image = rectify_prescription_page(image)
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    return cv2.GaussianBlur(gray, (3, 3), 0)


def parse_prescription_text(text: str):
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

    hospital = labeled_value(r"醫療院所|醫院名稱|診所名稱|院所|醫院|診所")
    diagnosis = labeled_value(r"診斷名稱|診斷|病名|疾病")
    if not hospital:
        hospital = next((line for line in lines if re.search(r"醫院|診所", line) and not re.search(r"(病人|姓名|地址)", line)), "")

    frequency_patterns = [
        (r"\bQID\b|(?:每天|每日|一日)\s*(?:四|4)次|4\s*次(?:/日|每日)?", ["morning", "noon", "evening", "bedtime"]),
        (r"\bTID\b|(?:每天|每日|一日)\s*(?:三|3)次|3\s*次(?:/日|每日)?", ["morning", "noon", "evening"]),
        (r"\bBID\b|(?:每天|每日|一日)\s*(?:兩|二|2)次|2\s*次(?:/日|每日)?", ["morning", "evening"]),
        (r"\bQAM\b|\bQD\b|\bOD\b|(?:每天|每日|一日)\s*(?:一|1)次|1\s*次(?:/日|每日)?", ["morning"]),
        (r"\bQPM\b", ["evening"]),
        (r"\bQHS\b|\bHS\b|睡前", ["bedtime"]),
    ]

    def find_periods(line):
        explicit = []
        period_tokens = [
            ("morning", r"早上|早晨|早餐|早晚|\bQAM\b"),
            ("noon", r"中午|午餐|午飯"),
            ("evening", r"晚上|晚餐|晚飯|早晚|\bQPM\b"),
            ("bedtime", r"睡前|\bQHS\b|\bHS\b"),
        ]
        for period, pattern in period_tokens:
            if re.search(pattern, line, re.IGNORECASE):
                explicit.append(period)
        if explicit:
            return explicit, False
        for pattern, periods in frequency_patterns:
            if re.search(pattern, line, re.IGNORECASE):
                return periods, True
        return [""], False

    def clean_medication_name(line):
        name = re.sub(r"^\s*(?:\d+[.、)）]|[-*])\s*", "", line)
        name = re.sub(r"^(?:藥品名稱|藥物名稱|藥名|學名|原名|商品名|中文名|藥品|藥物)\s*[:：]?\s*", "", name)
        name = re.sub(r"\bT\d{2,}\b", " ", name, flags=re.IGNORECASE)
        name = re.sub(r"\b\d+(?:\.\d+)?\s*(?:mg|mcg|μg|g|ml|mL|IU|%)\b", " ", name, flags=re.IGNORECASE)
        name = re.sub(r"\d+(?:\.\d+)?\s*(?:克|公克|顆|錠|粒|片|包|滴|次|毫升|毫克|#|tabs?|caps?)", " ", name, flags=re.IGNORECASE)
        name = re.sub(r"\b(?:QID|TID|BID|QAM|QPM|QHS|QD|OD|HS|AC|PC|PRN|PO|BIDAC|TIDPC)\b", " ", name, flags=re.IGNORECASE)
        name = re.sub(r"(?:每天|每日|一日)\s*[一二兩三四五六七八九\d]+次", " ", name)
        name = re.sub(r"飯前|餐前|飯後|餐後|睡前|早晚|早上|早晨|早餐|中午|午餐|晚上|晚餐|左眼|右眼|每次|局部使用|口服|外用|眼用|點眼|點耳", " ", name)
        name = re.sub(r"\d+\s*(?:天|日|週|星期)", " ", name)
        name = re.sub(r"\b(?:tablet|capsule|tab|cap|oral|ointment|drops?)\b", " ", name, flags=re.IGNORECASE)
        name = re.sub(r"\s+", " ", name).strip(" -_.,;:：/|()（）[]")
        return name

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
    generic_label = re.compile(r"(?:藥名|學名|原名|Generic\s*Name|GenericName|Drug\s*Name)\s*[:：]?\s*(.*)$", re.IGNORECASE)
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
            if re.search(r"[A-Za-z\u4e00-\u9fff]{3,}", candidate) and not re.search(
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
        if re.search(r"每天|每日|一日|QID|TID|BID|早晚|早上|晚上|飯前|飯後|每次", line, re.IGNORECASE)
        and not re.search(r"注意事項|副作用|藥膏.*避免|可能", line)
    ]

    if medication_name and form_lines and regimen_lines:
        form_text = " ".join(form_lines)
        regimen_text = " ".join(regimen_lines)
        if re.search(r"眼用|點眼|眼藥|ophthalmic|\beye\b", form_text, re.IGNORECASE):
            usage, form = "eye", "eye_drop"
        elif re.search(r"耳用|點耳|otic|\bear\b", form_text, re.IGNORECASE):
            usage, form = "ear", "ointment"
        elif re.search(r"外用|局部|軟膏|軟齊|ointment", form_text + " " + regimen_text, re.IGNORECASE):
            usage, form = "topical", "ointment"
        elif re.search(r"口服|oral", form_text, re.IGNORECASE):
            usage, form = "oral", "round_tablet"
        else:
            usage, form = "as_prescribed", "round_tablet"

        if re.search(r"飯前|餐前|\bAC\b", regimen_text, re.IGNORECASE):
            timing = "before_meal"
        elif re.search(r"飯後|餐後|\bPC\b", regimen_text, re.IGNORECASE):
            timing = "after_meal"
        elif re.search(r"睡前|\bQHS\b|\bHS\b", regimen_text, re.IGNORECASE):
            timing = "bedtime"
        else:
            timing = "as_prescribed"

        amount_match = re.search(
            r"(\d+(?:\.\d+)?)\s*(適量|顆|錠|粒|片|包|滴|次|毫升|ml|mL|#|tabs?|caps?)",
            regimen_text, re.IGNORECASE,
        )
        quantity = float(amount_match.group(1)) if amount_match else None
        unit = amount_match.group(2) if amount_match else ""
        if unit.lower() in ("ml", "#", "tab", "tabs", "cap", "caps"):
            unit = {"ml": "毫升", "#": "顆", "tab": "錠", "tabs": "錠", "cap": "顆", "caps": "顆"}[unit.lower()]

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
        r"\b(?:\d+(?:\.\d+)?\s*(?:mg|mcg|μg|g|ml|mL)|QID|TID|BID|QAM|QPM|QHS|QD|OD|HS|PRN|AC|PC)\b"
        r"|\d+(?:\.\d+)?\s*(?:顆|錠|粒|片|包|滴|次|毫升|#|tabs?|caps?)"
        r"|飯前|餐前|飯後|餐後|口服|外用|點眼|點耳|藥膏|軟膏|膠囊|錠劑"
        r"|藥品名稱|藥物名稱|藥名|學名|商品名|品牌名|Generic\s*Name|Brand\s*Name",
        re.IGNORECASE,
    )

    for line in lines:
        if re.search(r"^(?:醫療院所|醫院|診所|診斷|病名|姓名|病歷|地址|電話|日期|領藥|總量|醫師|藥師)\s*[:：]", line):
            continue
        if re.search(r"注意事項|副作用|避免|不可口服|Please verify|核對藥袋", line, re.IGNORECASE):
            continue
        if not candidate_pattern.search(line):
            continue

        name = clean_medication_name(line)
        if len(name) < 2 or re.fullmatch(r"[\d\W_]+", name):
            continue
        has_name_label = re.search(
            r"藥品名稱|藥物名稱|藥名|學名|商品名|品牌名|Generic\s*Name|Brand\s*Name",
            line,
            re.IGNORECASE,
        )
        has_latin_name = re.search(r"[A-Za-z]{4,}", name)
        has_chinese_form_name = re.search(r"[\u4e00-\u9fff]{2,}(?:錠|丸|散|膠囊|藥水|滴劑|藥膏|軟膏|錠劑)", name)
        if not (has_name_label or has_latin_name or has_chinese_form_name):
            continue

        amount_match = re.search(
            r"(\d+(?:\.\d+)?)\s*(顆|錠|粒|片|包|滴|次|毫升|ml|mL|#|tabs?|caps?)",
            line, re.IGNORECASE,
        )
        quantity = float(amount_match.group(1)) if amount_match else None
        raw_unit = amount_match.group(2).lower() if amount_match else ""
        unit = {
            "片": "錠", "tab": "錠", "tabs": "錠", "cap": "顆", "caps": "顆",
            "ml": "毫升", "mL": "毫升", "#": "顆",
        }.get(raw_unit, raw_unit)

        if re.search(r"飯前|餐前|\bAC\b", line, re.IGNORECASE):
            timing = "before_meal"
        elif re.search(r"飯後|餐後|\bPC\b", line, re.IGNORECASE):
            timing = "after_meal"
        elif re.search(r"睡前|\bQHS\b|\bHS\b", line, re.IGNORECASE):
            timing = "bedtime"
        elif re.search(r"\bPRN\b|需要時", line, re.IGNORECASE):
            timing = "as_needed"
        else:
            timing = "as_prescribed"

        if re.search(r"點眼|眼藥|eye|滴眼", line, re.IGNORECASE):
            usage, form = "eye", "eye_drop"
        elif re.search(r"點耳|耳藥|ear", line, re.IGNORECASE):
            usage, form = "ear", "ointment"
        elif re.search(r"外用|塗抹|藥膏|ointment", line, re.IGNORECASE):
            usage, form = "topical", "ointment"
        elif re.search(r"口服|\bPO\b|capsule|膠囊", line, re.IGNORECASE):
            usage = "oral"
            form = "capsule" if re.search(r"capsule|膠囊", line, re.IGNORECASE) else "round_tablet"
        else:
            usage, form = "as_prescribed", "round_tablet"

        periods, inferred = find_periods(line)
        inferred_frequency = inferred_frequency or inferred
        for period in periods:
            medications.append({
                "name": name,
                "period": period,
                "form": form,
                "quantity": quantity,
                "unit": unit,
                "timing": timing,
                "usage": usage,
            })

    warnings = ["這是 OCR 初步辨識結果；請以原藥袋及醫師／藥師指示為準。"]
    if not medications:
        warnings.append("目前無法可靠辨識藥名與用法；請重新拍攝，或先由藥師協助確認。")
    if any(not med["period"] for med in medications):
        warnings.append("部分藥品未辨識出服用時段，請依原藥袋選擇時段。")
    if inferred_frequency:
        warnings.append("部分時段由每日頻次縮寫推估，請再次核對原藥袋。")

    return {
        "title": diagnosis or "",
        "hospital": hospital,
        "medications": medications,
    }, warnings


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
            processed = preprocess_prescription_image(image_bytes)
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

            recognition_passes = [
                pytesseract.image_to_string(processed, lang="chi_tra", config="--oem 1 --psm 6"),
                pytesseract.image_to_string(processed, lang="chi_tra", config="--oem 1 --psm 11"),
            ]
            if "eng" in available_languages:
                recognition_passes.append(
                    pytesseract.image_to_string(processed, lang="chi_tra+eng", config="--oem 1 --psm 11")
                )
            raw_text = "\n".join(text.strip() for text in recognition_passes if text.strip())
            prescription, warnings = parse_prescription_text(raw_text)
            encoded_ok, processed_png = cv2.imencode(".png", processed)
            if not encoded_ok:
                raise RuntimeError("無法建立前處理影像預覽。")

            self.send_json(200, {
                "status": "ok",
                "rawText": raw_text,
                "processedImage": base64.b64encode(processed_png.tobytes()).decode("ascii"),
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
