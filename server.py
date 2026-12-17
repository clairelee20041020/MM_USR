#!/usr/bin/env python3
"""
用藥小幫手 — 本地開發伺服器（靜態網頁 + 微軟 Edge-TTS 台灣腔語音 API）
啟動方式：
    python3 server.py
預設監聽：http://localhost:8765/
"""

import asyncio
from dotenv import load_dotenv
import base64
from difflib import SequenceMatcher
import hashlib
import hmac
import json
import os
import re
import shutil
import sqlite3
import sys
import threading
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from email import policy
from email.parser import BytesParser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env", override=True)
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

try:
    import psycopg
    from psycopg.rows import dict_row
except ImportError:
    psycopg = None
    dict_row = None

FRONTEND_DIR = BASE_DIR / "frontend"
TTS_CACHE_DIR = BASE_DIR / "tts_cache"
TTS_CACHE_DIR.mkdir(exist_ok=True)

DEFAULT_VOICE = "zh-TW-HsiaoChenNeural"  # 台灣腔溫柔女聲（另有 zh-TW-YunJheNeural 男聲）
DEFAULT_RATE = "-10%"  # 略放慢 10%，方便長者聽清楚
MAX_OCR_UPLOAD_BYTES = 12 * 1024 * 1024
DATA_DB = Path(os.environ.get("MEDHELPER_DB", BASE_DIR / "medhelper.sqlite3"))
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
LINE_CHANNEL_ACCESS_TOKEN = os.environ.get("LINE_CHANNEL_ACCESS_TOKEN", "")
LINE_CHANNEL_SECRET = os.environ.get("LINE_CHANNEL_SECRET", "")
LINE_LIFF_ID = os.environ.get("LINE_LIFF_ID", "")
LINE_CHANNEL_ID = os.environ.get("LINE_CHANNEL_ID", LINE_LIFF_ID.split("-", 1)[0])
APP_TIMEZONE = ZoneInfo(os.environ.get("APP_TIMEZONE", "Asia/Taipei"))


def db_connect():
    if DATABASE_URL:
        if psycopg is None:
            raise RuntimeError("已設定 DATABASE_URL，但未安裝 psycopg[binary]。")
        return PostgresCompatConnection(psycopg.connect(DATABASE_URL, row_factory=dict_row))
    conn = sqlite3.connect(DATA_DB, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


class PostgresCompatConnection:
    """Small adapter for the SQLite-style execute calls used by this app."""
    def __init__(self, connection):
        self.connection = connection

    def __enter__(self):
        self.connection.__enter__()
        return self

    def __exit__(self, exc_type, exc, traceback):
        return self.connection.__exit__(exc_type, exc, traceback)

    def execute(self, query, params=()):
        query = query.strip()
        ignore_insert = query.upper().startswith("INSERT OR IGNORE INTO ")
        if ignore_insert:
            query = re.sub(r"^INSERT OR IGNORE INTO", "INSERT INTO", query, flags=re.IGNORECASE)
            query = query.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"
        query = query.replace("?", "%s")
        return self.connection.execute(query, params)


def init_data_db():
    with db_connect() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS user_data (user_id TEXT PRIMARY KEY, payload TEXT NOT NULL DEFAULT '{}', updated_at TEXT NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS pushed_reminders (key TEXT PRIMARY KEY, sent_at TEXT NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS medication_confirmations (user_id TEXT NOT NULL, med_date TEXT NOT NULL, slot TEXT NOT NULL, confirmed_at TEXT NOT NULL, PRIMARY KEY(user_id,med_date,slot))")
        conn.execute("CREATE TABLE IF NOT EXISTS ocr_drafts (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, prescription_json TEXT NOT NULL, created_at TEXT NOT NULL)")


def authorized_user(handler):
    auth = handler.headers.get("Authorization", "")
    if not auth.lower().startswith("bearer ") or not LINE_CHANNEL_ID:
        return None
    body = urlencode({"id_token": auth.split(" ", 1)[1], "client_id": LINE_CHANNEL_ID}).encode()
    request = Request("https://api.line.me/oauth2/v2.1/verify", data=body, headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urlopen(request, timeout=8) as response:
            return json.loads(response.read()).get("sub")
    except (URLError, HTTPError, TimeoutError, ValueError):
        return None


def push_line_message(user_id, text):
    if not LINE_CHANNEL_ACCESS_TOKEN:
        print("LINE 推播未送出：缺少 LINE_CHANNEL_ACCESS_TOKEN", flush=True)
        return False
    body = json.dumps({"to": user_id, "messages": [{"type": "text", "text": text}]}, ensure_ascii=False).encode()
    request = Request("https://api.line.me/v2/bot/message/push", data=body, headers={"Content-Type": "application/json", "Authorization": f"Bearer {LINE_CHANNEL_ACCESS_TOKEN}"})
    try:
        with urlopen(request, timeout=8):
            print(f"LINE 推播成功：user={user_id[:8]}…", flush=True)
            return True
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        print(f"LINE 推播遭拒：HTTP {exc.code} {detail}", flush=True)
        return False
    except (URLError, TimeoutError) as exc:
        print(f"LINE 推播連線失敗：{exc}", flush=True)
        return False


def push_medication_card(user_id, med_date, slot, label, medications):
    if not LINE_CHANNEL_ACCESS_TOKEN:
        print("LINE 推播未送出：缺少 LINE_CHANNEL_ACCESS_TOKEN", flush=True)
        return False
    timing_labels = {"before_meal": "飯前", "after_meal": "飯後", "anytime": "不限時間", "bedtime": "睡前", "as_prescribed": "依藥袋指示"}
    lines = []
    for med in medications[:12]:
        qty = med.get("quantity")
        amount = f" {qty}{med.get('unit', '')}" if qty else ""
        timing = timing_labels.get(med.get("timing", ""), "")
        suffix = f"（{timing}）" if timing else ""
        lines.append(f"• {med.get('name', '藥品')}{amount}{suffix}")
    if not lines:
        lines = ["請開啟用藥小幫手查看藥單"]
    contents = {
        "type": "bubble", "size": "mega",
        "header": {"type": "box", "layout": "vertical", "backgroundColor": "#155E75", "contents": [
            {"type": "text", "text": f"⏰ {label}用藥時間到了", "color": "#FFFFFF", "weight": "bold", "size": "xl", "wrap": True}
        ]},
        "body": {"type": "box", "layout": "vertical", "spacing": "md", "contents": [
            {"type": "text", "text": "請依藥袋或藥師指示服用：", "size": "md", "color": "#4B5563", "wrap": True},
            {"type": "text", "text": "\n".join(lines), "size": "lg", "weight": "bold", "color": "#111827", "wrap": True}
        ]},
        "footer": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": [
            {"type": "button", "style": "primary", "color": "#059669", "height": "md", "action": {
                "type": "postback", "label": "✅ 我已服用", "data": urlencode({"action": "med_taken", "date": med_date, "slot": slot})
            }}
        ]}
    }
    payload = {"to": user_id, "messages": [{"type": "flex", "altText": f"⏰ {label}用藥提醒", "contents": contents}]}
    try:
        line_request("https://api.line.me/v2/bot/message/push", "POST", payload)
        print(f"LINE 用藥卡片推播成功：user={user_id[:8]}… slot={slot}", flush=True)
        return True
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        print(f"LINE 用藥卡片遭拒：HTTP {exc.code} {detail}", flush=True)
        return False
    except (URLError, TimeoutError) as exc:
        print(f"LINE 用藥卡片連線失敗：{exc}", flush=True)
        return False


def push_followup_card(user_id, title, appointment_date, appointment_time):
    if not LINE_CHANNEL_ACCESS_TOKEN:
        print("LINE 回診圖卡未送出：缺少 LINE_CHANNEL_ACCESS_TOKEN", flush=True)
        return False
    time_label = appointment_time or "時間未定"
    contents = {
        "type": "bubble",
        "size": "mega",
        "header": {
            "type": "box", "layout": "vertical", "backgroundColor": "#4F46A5",
            "contents": [{
                "type": "text", "text": "📅 回診提醒", "color": "#FFFFFF",
                "weight": "bold", "size": "xl", "wrap": True,
            }],
        },
        "body": {
            "type": "box", "layout": "vertical", "spacing": "lg",
            "contents": [
                {"type": "text", "text": title[:100] or "回診", "size": "xxl", "weight": "bold", "color": "#111827", "wrap": True},
                {"type": "separator"},
                {"type": "text", "text": f"看診日期：{appointment_date}", "size": "lg", "color": "#374151", "wrap": True},
                {"type": "text", "text": f"看診時間：{time_label}", "size": "lg", "color": "#374151", "wrap": True},
                {"type": "text", "text": "本提醒於看診前 4 小時送出", "size": "md", "weight": "bold", "color": "#4F46A5", "wrap": True},
                {"type": "text", "text": "出門前請確認看診資訊，並記得攜帶健保卡及相關資料。", "size": "md", "color": "#4B5563", "wrap": True},
            ],
        },
    }
    payload = {
        "to": user_id,
        "messages": [{"type": "flex", "altText": f"回診提醒：{appointment_date} {time_label}", "contents": contents}],
    }
    try:
        line_request("https://api.line.me/v2/bot/message/push", "POST", payload)
        print(f"LINE 回診圖卡推播成功：user={user_id[:8]}… date={appointment_date} time={time_label}", flush=True)
        return True
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        print(f"LINE 回診圖卡遭拒：HTTP {exc.code} {detail}", flush=True)
        return False
    except (URLError, TimeoutError) as exc:
        print(f"LINE 回診圖卡連線失敗：{exc}", flush=True)
        return False


def verify_line_access_token():
    """Check the configured token without ever logging or returning its value."""
    if not LINE_CHANNEL_ACCESS_TOKEN:
        print("LINE token 檢查失敗：MM_USR/.env 未設定 LINE_CHANNEL_ACCESS_TOKEN", flush=True)
        return
    request = Request(
        "https://api.line.me/v2/oauth/verify",
        data=urlencode({"access_token": LINE_CHANNEL_ACCESS_TOKEN}).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=10) as response:
            result = json.loads(response.read())
        print(f"LINE token 有效；Messaging API Channel ID={result.get('client_id', '未知')}", flush=True)
    except HTTPError as exc:
        print(f"LINE token 檢查失敗：HTTP {exc.code}（請核對 Messaging API Channel 的 token）", flush=True)
    except (URLError, TimeoutError, ValueError) as exc:
        print(f"LINE token 檢查無法完成：{type(exc).__name__}", flush=True)


def reminder_scheduler():
    while True:
        try:
            now = datetime.now(APP_TIMEZONE)
            with db_connect() as conn:
                users = conn.execute("SELECT user_id,payload FROM user_data").fetchall()
                for row in users:
                    payload = json.loads(row["payload"])
                    reminder_times = payload.get("mm_usr_med_reminders_v1", {})
                    today = now.strftime("%Y-%m-%d")
                    for slot, label in (("breakfast", "早餐"), ("lunch", "午餐"), ("dinner", "晚餐"), ("bedtime", "睡前")):
                        if reminder_times.get(slot) != now.strftime("%H:%M"):
                            continue
                        print(f"提醒時間符合：user={row['user_id'][:8]}… slot={slot}", flush=True)
                        # Include the configured time in the dedupe key so a
                        # user can change a reminder and test it again on the
                        # same day; retries for the same slot/time stay deduped.
                        key = f"med:{row['user_id']}:{today}:{slot}:{reminder_times.get(slot)}"
                        if conn.execute("SELECT 1 FROM pushed_reminders WHERE key=?", (key,)).fetchone():
                            continue
                        period = {"breakfast": "morning", "lunch": "noon", "dinner": "evening", "bedtime": "bedtime"}[slot]
                        medication_items = []
                        for prescription in payload.get("mm_usr_prescriptions_v1", []):
                            for schedule in prescription.get("schedules", []):
                                if schedule.get("period") == period:
                                    medication_items.extend(schedule.get("medications", []))
                        if push_medication_card(row["user_id"], today, slot, label, medication_items):
                            conn.execute("INSERT OR IGNORE INTO pushed_reminders VALUES(?,?)", (key, now.isoformat()))
                    for appointment in payload.get("mm_usr_followups_v1", []):
                        appointment_date = appointment.get("date", "")
                        appointment_time = appointment.get("time", "")
                        if appointment_time:
                            try:
                                appointment_at = datetime.strptime(
                                    f"{appointment_date} {appointment_time}", "%Y-%m-%d %H:%M"
                                ).replace(tzinfo=APP_TIMEZONE)
                            except ValueError:
                                print(f"回診提醒時間格式錯誤：id={appointment.get('id')}", flush=True)
                                continue
                            remind_at = appointment_at - timedelta(hours=4)
                            if not (remind_at <= now < appointment_at):
                                continue
                        elif appointment_date != (now + timedelta(days=1)).strftime("%Y-%m-%d"):
                            # Existing reminders without a time keep their original
                            # day-before notification behavior.
                            continue
                        print(f"回診提醒日期符合：user={row['user_id'][:8]}… id={appointment.get('id')}", flush=True)
                        key = f"appt:{row['user_id']}:{appointment.get('id')}"
                        if conn.execute("SELECT 1 FROM pushed_reminders WHERE key=?", (key,)).fetchone():
                            continue
                        title = appointment.get("prescriptionTitle", "回診")
                        if push_followup_card(row["user_id"], title, appointment_date, appointment_time):
                            conn.execute("INSERT OR IGNORE INTO pushed_reminders VALUES(?,?)", (key, now.isoformat()))
        except Exception as exc:
            print(f"提醒排程錯誤：{exc}", flush=True)
        time.sleep(30)


def line_request(url: str, method: str, payload=None):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Authorization": f"Bearer {LINE_CHANNEL_ACCESS_TOKEN}"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    request = Request(url, data=body, headers=headers, method=method)
    with urlopen(request, timeout=20) as response:
        return response.read()


def reply_line(reply_token: str, text: str):
    line_request("https://api.line.me/v2/bot/message/reply", "POST", {
        "replyToken": reply_token,
        "messages": [{"type": "text", "text": text[:4900]}],
    })


def build_today_medication_card(user_id: str) -> dict:
    now = datetime.now(APP_TIMEZONE)
    today = now.strftime("%Y-%m-%d")
    slot_info = [
        ("breakfast", "morning", "早餐"),
        ("lunch", "noon", "午餐"),
        ("dinner", "evening", "晚餐"),
        ("bedtime", "bedtime", "睡前"),
    ]
    with db_connect() as conn:
        row = conn.execute("SELECT payload FROM user_data WHERE user_id=?", (user_id,)).fetchone()
        confirmed = {
            r["slot"] for r in conn.execute(
                "SELECT slot FROM medication_confirmations WHERE user_id=? AND med_date=?",
                (user_id, today),
            ).fetchall()
        }
    payload = json.loads(row["payload"]) if row else {}
    prescriptions = payload.get("mm_usr_prescriptions_v1", [])
    slot_contents = []
    has_any = False
    for slot, period, label in slot_info:
        meds = []
        for prescription in prescriptions:
            for schedule in prescription.get("schedules", []):
                if schedule.get("period") == period:
                    meds.extend(schedule.get("medications", []))
        if not meds and slot not in confirmed:
            continue
        has_any = True
        names = "、".join((med.get("name") or "藥名待核對") for med in meds[:6])
        if len(meds) > 6:
            names += f"等共 {len(meds)} 項"
        is_confirmed = slot in confirmed
        slot_contents.append({
            "type": "box", "layout": "vertical", "spacing": "xs",
            "backgroundColor": "#F3F7F4" if is_confirmed else "#FFF8E7",
            "cornerRadius": "12px", "paddingAll": "14px",
            "contents": [
                {"type": "text", "text": f"{'✅' if is_confirmed else '⬜'} {label}", "size": "xl", "weight": "bold", "color": "#155E45" if is_confirmed else "#765514", "wrap": True},
                {"type": "text", "text": names or "藥單尚未列出藥品", "size": "md", "color": "#374151", "wrap": True},
                {"type": "text", "text": "已確認服用" if is_confirmed else "尚未收到服用確認", "size": "md", "weight": "bold", "color": "#155E45" if is_confirmed else "#765514", "wrap": True},
            ],
        })
    if not has_any:
        slot_contents.append({"type": "text", "text": "目前沒有今天的藥單項目或服用確認紀錄。", "size": "lg", "wrap": True, "color": "#374151"})
    slot_contents.append({"type": "text", "text": "未收到確認不代表一定沒服用，請以實際情況為準。", "size": "sm", "wrap": True, "color": "#6B7280"})
    return {
        "type": "flex",
        "altText": f"今天 {today} 的服藥確認狀況",
        "contents": {
            "type": "bubble", "size": "mega",
            "header": {"type": "box", "layout": "vertical", "backgroundColor": "#155E75", "contents": [
                {"type": "text", "text": "今天吃藥了嗎？", "size": "xxl", "weight": "bold", "color": "#FFFFFF", "wrap": True},
                {"type": "text", "text": today, "size": "md", "color": "#D1FAE5", "margin": "sm"},
            ]},
            "body": {"type": "box", "layout": "vertical", "spacing": "md", "contents": slot_contents},
        },
    }


def line_image_bytes(message_id: str) -> bytes:
    request = Request(
        f"https://api-data.line.me/v2/bot/message/{message_id}/content",
        headers={"Authorization": f"Bearer {LINE_CHANNEL_ACCESS_TOKEN}"},
    )
    with urlopen(request, timeout=25) as response:
        data = response.read(MAX_OCR_UPLOAD_BYTES + 1)
    if not data or len(data) > MAX_OCR_UPLOAD_BYTES:
        raise ValueError("照片為空或超過 12 MB，請重新傳送較小的照片。")
    return data


def create_line_ocr_draft(user_id: str, parsed: dict, warnings: list[str]) -> tuple[str, dict, int]:
    period_labels = {"morning": "早上", "noon": "中午", "evening": "晚上", "bedtime": "睡前", "pending": "時段待辨識"}
    schedules = []
    meds = parsed.get("medications", [])
    for period in ("morning", "noon", "evening", "bedtime", "pending"):
        items = [
            {
                "name": med.get("name") or "藥名待辨識",
                "form": med.get("form") or "round_tablet",
                "quantity": med.get("quantity"),
                "unit": med.get("unit") or "",
                "timing": med.get("timing") or "as_prescribed",
                "usage": med.get("usage") or "as_prescribed",
            }
            for med in meds if med.get("period") == period
        ]
        if items:
            schedules.append({"period": period, "periodLabel": period_labels[period], "medications": items})
    prescription = {
        "id": f"rx-line-{int(time.time() * 1000)}",
        "title": parsed.get("title") or "LINE 上傳藥單",
        "hospital": parsed.get("hospital") or "",
        "schedules": schedules,
        "ocrWarnings": warnings,
    }
    draft_id = os.urandom(12).hex()
    with db_connect() as conn:
        conn.execute("INSERT INTO ocr_drafts(id,user_id,prescription_json,created_at) VALUES(?,?,?,?)", (draft_id,user_id,json.dumps(prescription, ensure_ascii=False),datetime.now(APP_TIMEZONE).isoformat()))
    return draft_id, prescription, len(meds)


def reply_line_messages(reply_token: str, messages: list[dict]):
    line_request("https://api.line.me/v2/bot/message/reply", "POST", {"replyToken": reply_token, "messages": messages[:5]})


def handle_line_image_event(event: dict):
    reply_token = event.get("replyToken")
    user_id = (event.get("source") or {}).get("userId")
    try:
        image = line_image_bytes(event["message"]["id"])
        status, result = recognize_prescription_image(image)
        if status != 200:
            reply_line(reply_token, result.get("error", "照片辨識暫時失敗，請稍後再試。"))
            return
        parsed = result.get("prescription") or {}
        meds = parsed.get("medications", [])
        if not user_id:
            reply_line(reply_token, "收到照片，但無法辨識 LINE 使用者。請直接在 LINE 官方帳號聊天室傳送照片。")
            return
        if not meds:
            reply_line(reply_token, "收到藥單照片，但目前無法可靠辨識藥品。請換清晰、正面、光線充足的照片，並由藥師協助核對藥名與用法。")
            return
        draft_id, prescription, count = create_line_ocr_draft(user_id, parsed, result.get("warnings", []))
        period_labels = {"morning": "早上", "noon": "中午", "evening": "晚上", "bedtime": "睡前", "pending": "時段待辨識"}
        timing_labels = {"before_meal": "飯前", "after_meal": "飯後", "anytime": "不限時間", "bedtime": "睡前", "as_prescribed": "依藥袋指示"}
        med_lines = []
        for schedule in prescription["schedules"]:
            med_lines.append(f"【{schedule['periodLabel']}】")
            for med in schedule["medications"]:
                qty = med.get("quantity")
                amount = f" {qty}{med.get('unit', '')}" if qty else "（數量待確認）"
                timing = timing_labels.get(med.get("timing", "as_prescribed"), "請核對用法")
                med_lines.append(f"• {med['name']}{amount}｜{timing}")
        display_text = "\n".join(med_lines[:35]) or "沒有辨識到藥品項目。"
        has_warnings = bool(result.get("warnings")) or any(m.get("name") == "藥名待辨識" or not m.get("quantity") for s in prescription["schedules"] for m in s["medications"])
        warning_text = "\n\n⚠️ 有欄位不確定，請先對照藥袋核對。" if has_warnings else "\n\n請仍以藥袋／藥師指示為準。"
        bubble = {
            "type": "bubble", "size": "mega",
            "header": {"type": "box", "layout": "vertical", "backgroundColor": "#155E75", "contents": [
                {"type": "text", "text": f"藥單辨識結果：{prescription['title']}", "color": "#FFFFFF", "weight": "bold", "size": "lg", "wrap": True}
            ]},
            "body": {"type": "box", "layout": "vertical", "spacing": "md", "contents": [
                {"type": "text", "text": display_text + warning_text, "size": "md", "color": "#111827", "wrap": True}
            ]},
            "footer": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": [
                {"type": "button", "style": "primary", "color": "#059669", "action": {"type": "postback", "label": "確認後新增到我的藥單", "data": urlencode({"action": "confirm_ocr", "draft_id": draft_id})}},
                {"type": "button", "style": "secondary", "action": {"type": "postback", "label": "不儲存", "data": urlencode({"action": "discard_ocr", "draft_id": draft_id})}}
            ]}
        }
        reply_line_messages(reply_token, [{"type": "flex", "altText": f"藥單辨識結果：{prescription['title']}", "contents": bubble}])
        print(f"LINE 藥單辨識結果已回覆，等待使用者核對：項目數={count}", flush=True)
    except Exception as exc:
        print(f"LINE 藥單照片處理失敗：{exc}", flush=True)
        try:
            reply_line(reply_token, "藥單照片處理失敗，請稍後重試；若持續失敗，請改用 LIFF 上傳。")
        except Exception as reply_exc:
            print(f"LINE 錯誤回覆失敗：{reply_exc}", flush=True)


def process_line_events(events: list[dict]):
    for event in events:
        event_type = event.get("type")
        if event_type == "message" and (event.get("message") or {}).get("type") == "image":
            handle_line_image_event(event)
        elif event_type == "message" and (event.get("message") or {}).get("type") == "text":
            message = (event.get("message") or {}).get("text", "").strip()
            reply_token = event.get("replyToken")
            user_id = (event.get("source") or {}).get("userId")
            if user_id and reply_token and re.search(r"吃過藥|吃藥了嗎|吃藥了沒|服藥紀錄|用藥紀錄|今天.*(藥|服用)|我.*(吃|服用).*(藥|了嗎)", message):
                try:
                    reply_line_messages(reply_token, [build_today_medication_card(user_id)])
                except Exception as exc:
                    print(f"今日用藥狀態回覆失敗：{exc}", flush=True)
            elif reply_token:
                try:
                    reply_line(reply_token, "可以問我「我今天吃過藥了嗎？」查看今天各時段的藥物與確認狀態。")
                except Exception as exc:
                    print(f"LINE 文字訊息回覆失敗：{exc}", flush=True)
        elif event_type == "postback":
            reply_token = event.get("replyToken")
            user_id = (event.get("source") or {}).get("userId")
            params = parse_qs((event.get("postback") or {}).get("data", ""))
            if params.get("action", [""])[0] == "med_taken" and user_id and reply_token:
                med_date = params.get("date", [""])[0]
                slot = params.get("slot", [""])[0]
                if med_date and slot in ("breakfast", "lunch", "dinner", "bedtime"):
                    with db_connect() as conn:
                        result = conn.execute(
                            "INSERT OR IGNORE INTO medication_confirmations(user_id,med_date,slot,confirmed_at) VALUES(?,?,?,?)",
                            (user_id, med_date, slot, datetime.now(APP_TIMEZONE).isoformat()),
                        )
                    label = {"breakfast": "早餐", "lunch": "午餐", "dinner": "晚餐", "bedtime": "睡前"}[slot]
                    try:
                        reply_line(reply_token, f"✅ 已記錄{med_date}「{label}」用藥確認。請依藥袋或藥師指示服用。")
                        print(f"用藥確認已記錄：slot={slot} {'新增' if result.rowcount else '已存在'}", flush=True)
                    except Exception as exc:
                        print(f"用藥確認回覆失敗：{exc}", flush=True)
            elif params.get("action", [""])[0] in ("confirm_ocr", "discard_ocr") and user_id and reply_token:
                action = params["action"][0]
                draft_id = params.get("draft_id", [""])[0]
                with db_connect() as conn:
                    draft = conn.execute("SELECT prescription_json FROM ocr_drafts WHERE id=? AND user_id=?", (draft_id,user_id)).fetchone()
                    if draft and action == "confirm_ocr":
                        row = conn.execute("SELECT payload FROM user_data WHERE user_id=?", (user_id,)).fetchone()
                        payload = json.loads(row["payload"]) if row else {}
                        prescriptions = payload.get("mm_usr_prescriptions_v1", [])
                        prescriptions.append(json.loads(draft["prescription_json"]))
                        payload["mm_usr_prescriptions_v1"] = prescriptions[-100:]
                        conn.execute("INSERT INTO user_data(user_id,payload,updated_at) VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET payload=excluded.payload,updated_at=excluded.updated_at", (user_id,json.dumps(payload,ensure_ascii=False),datetime.now(APP_TIMEZONE).isoformat()))
                    if draft:
                        conn.execute("DELETE FROM ocr_drafts WHERE id=? AND user_id=?", (draft_id,user_id))
                if not draft:
                    reply_line(reply_token, "這份辨識草稿已不存在，請重新傳送照片。")
                elif action == "confirm_ocr":
                    reply_line(reply_token, "✅ 已將確認過的藥單新增到 LIFF「我的藥單」；原有藥單已保留。")
                    print("使用者確認 OCR 草稿並新增藥單", flush=True)
                else:
                    reply_line(reply_token, "已取消儲存，原有藥單沒有變更。")
        elif event_type in ("follow", "message"):
            reply_token = event.get("replyToken")
            if reply_token:
                try:
                    reply_line(reply_token, "歡迎使用用藥小幫手！可直接在聊天室傳送藥袋照片；我會先顯示辨識內容，經您確認後才新增到藥單。")
                except Exception as exc:
                    print(f"LINE 歡迎訊息失敗：{exc}", flush=True)


def recognize_prescription_image(image_bytes: bytes) -> tuple[int, dict]:
    if cv2 is None or np is None or pytesseract is None:
        return 503, {"error": "伺服器缺少 OCR Python 套件，請安裝 requirements.txt 後重啟。"}
    configure_tesseract()
    try:
        processed = preprocess_prescription_image(image_bytes)
        project_tessdata = BASE_DIR / ".pydeps" / "tessdata"
        if all((project_tessdata / f"{language}.traineddata").is_file() for language in ("chi_tra", "eng")):
            os.environ["TESSDATA_PREFIX"] = str(project_tessdata)
        available_languages = pytesseract.get_languages(config="")
        if "chi_tra" not in available_languages:
            return 503, {"error": "Tesseract 尚未安裝繁體中文 chi_tra 語言資料。"}
        has_eng = "eng" in available_languages
        rows_primary = extract_spatial_rows(processed, lang="chi_tra", config="--oem 1 --psm 6")
        table_rows = extract_table_medications_from_layout(processed, rows_primary, rows_primary, has_eng=has_eng)
        raw_text = "\n".join(r["text"] for r in rows_primary if r["text"].strip())
        prescription, warnings = parse_prescription_text(raw_text, table_rows=table_rows)
        if not prescription.get("medications"):
            fallback_lang = "chi_tra+eng" if has_eng else "chi_tra"
            sparse_text = pytesseract.image_to_string(processed, lang=fallback_lang, config="--oem 1 --psm 11")
            if sparse_text.strip():
                raw_text = f"{raw_text}\n{sparse_text.strip()}"
                prescription, warnings = parse_prescription_text(raw_text, table_rows=None)
        return 200, {"status": "ok", "rawText": raw_text, "prescription": prescription, "warnings": warnings}
    except ValueError as exc:
        return 400, {"error": str(exc)}
    except Exception as exc:
        message = str(exc)
        if "Tesseract" in type(exc).__name__ or "tessdata" in message.lower():
            message = "找不到 Tesseract 執行檔或繁體中文語言包。請依 README 安裝 OCR 元件後重試。"
        return 503, {"error": f"藥袋辨識失敗：{message}"}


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
    """校正藥袋紙面並標準化至 1280px 最佳辨識解析度，確保免費雲端 0.1 vCPU 也能秒級完成。"""
    image_array = np.frombuffer(image_bytes, dtype=np.uint8)
    image = cv2.imdecode(image_array, cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError("無法讀取圖片，請改用清晰的 JPG 或 PNG 藥袋照片。")

    height, width = image.shape[:2]
    longest_side = max(height, width)
    if longest_side > 1600:
        scale = 1600 / longest_side
        image = cv2.resize(image, (int(width * scale), int(height * scale)), interpolation=cv2.INTER_AREA)

    image = rectify_prescription_page(image)

    # 統一縮放到長邊約 1500px：兼顧小字中文清晰度與免費雲端 0.1 vCPU 速度
    rect_h, rect_w = image.shape[:2]
    rect_longest = max(rect_h, rect_w)
    if rect_longest > 1550:
        scale = 1500.0 / rect_longest
        image = cv2.resize(image, (int(rect_w * scale), int(rect_h * scale)), interpolation=cv2.INTER_AREA)
    elif rect_longest < 1400:
        up_scale = 1500.0 / rect_longest
        image = cv2.resize(image, (int(rect_w * up_scale), int(rect_h * up_scale)), interpolation=cv2.INTER_CUBIC)

    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
    enhanced = clahe.apply(gray)
    blurred = cv2.GaussianBlur(enhanced, (0, 0), 1.0)
    return cv2.addWeighted(enhanced, 1.35, blurred, -0.35, 0)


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
        (r"\bQID\b|(?:每天|每日|一日)\s*(?:四|4)\s*次|4\s*次(?:/日|每日)?", ["morning", "noon", "evening", "bedtime"]),
        (r"\bTID\b|(?:每天|每日|一日)\s*(?:三|3)\s*[^\s]{0,1}|3\s*次(?:/日|每日)?|三餐", ["morning", "noon", "evening"]),
        (r"\bBID\b|(?:每天|每日|一日)\s*(?:兩|二|2)\s*次|2\s*次(?:/日|每日)?", ["morning", "evening"]),
        (r"\bQAM\b|\bQD\b|\bOD\b|(?:每天|每日|一日)\s*(?:一|1)\s*次|1\s*次(?:/日|每日)?", ["morning"]),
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
        if explicit:
            return explicit, False
        for pattern, periods in frequency_patterns:
            if re.search(pattern, target, re.IGNORECASE):
                return periods, True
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
        name = re.sub(r"(?:每天|每日|一日)\s*[^\s]{1,12}", " ", name)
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

    def extract_quantity_and_unit(regimen_str: str):
        # 1. 標準「數字 + 單位」
        amount_match = re.search(
            r"(\d+(?:\.\d+)?)\s*(顆|錠|粒|片|包|滴|個|次|毫升|ml|mL|#|tabs?|caps?)",
            regimen_str,
            re.IGNORECASE,
        )
        if amount_match:
            qty = float(amount_match.group(1))
            raw_unit = amount_match.group(2).lower()
            unit = {
                "片": "錠", "tab": "錠", "tabs": "錠", "cap": "顆", "caps": "顆",
                "ml": "毫升", "mL": "毫升", "#": "顆",
            }.get(raw_unit, raw_unit)
            return qty, unit

        # 2. 點陣列印常見「每次服用 1H / 1KY / 1」或「每次 [個 / |粒」（1 被誤認為 [ | I l）
        after_each = re.search(
            r"(?:每次(?:服用|版用)?|服用)\s*([0-9]+(?:\.[0-9]+)?|[|\[\]Il工])\s*(顆|錠|粒|片|包|滴|個|次)?",
            regimen_str,
        )
        if after_each:
            raw_num = after_each.group(1)
            unit = after_each.group(2) or ""
            if raw_num in ("|", "[", "]", "I", "l", "工"):
                return 1.0, unit or "顆"
            val = float(raw_num)
            if 0 < val <= 10:
                return val, unit or "顆"

        # 3. 通用尾端純英文數字補強（來自 __QTY_TAIL__ 或中欄尾端 1H / 1KY / 單獨數字）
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

        # 4. 單獨出現「[個 / |粒 / [粒」（點陣列印 1 常被辨識成 [ 或 |）
        bracket_one = re.search(r"[|\[\]Il]\s*(顆|錠|粒|片|包|滴|個)", regimen_str)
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

            if re.search(r"飯前|餐前|\bAC\b", raw_reg_cell, re.IGNORECASE):
                timing = "before_meal"
            elif re.search(r"飯後|餐後|\bPC\b", raw_reg_cell, re.IGNORECASE):
                timing = "after_meal"
            elif re.search(r"睡前|\bQHS\b|\bHS\b", raw_reg_cell, re.IGNORECASE):
                timing = "bedtime"
            elif re.search(r"\bPRN\b|需要時", raw_reg_cell, re.IGNORECASE):
                timing = "as_needed"
            else:
                timing = "as_prescribed"

            combined_hint = f"{raw_name_cell} {raw_reg_cell}"
            has_oral_cue = bool(re.search(r"口服|服用|版用|\bPO\b|capsule|tablets?|膠囊|錠|粒|顆", combined_hint, re.IGNORECASE))
            if re.search(r"點眼|眼藥|eye|滴眼", combined_hint, re.IGNORECASE):
                usage, form = "eye", "eye_drop"
            elif re.search(r"點耳|耳藥|ear", combined_hint, re.IGNORECASE):
                usage, form = "ear", "ointment"
            elif re.search(r"外用|塗抹|擦|藥膏|軟膏|乳膏|凝膠|ointment|cream|gel|條|支", combined_hint, re.IGNORECASE):
                usage, form = "topical", "ointment"
            elif unit == "個" and not has_oral_cue:
                usage, form = "topical", "ointment"
            elif has_oral_cue:
                usage = "oral"
                form = "capsule" if re.search(r"capsule|膠囊", combined_hint, re.IGNORECASE) else "round_tablet"
            else:
                usage, form = "as_prescribed", "round_tablet"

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
            r"用法用量|每天|每日|一日|QID|TID|BID|QD|QHS|早晚|早上|早餐|中午|午餐|晚上|晚餐|睡前|飯前|餐前|飯後|餐後|每次",
            line,
            re.IGNORECASE,
        )
        and not re.search(r"注意事項|副作用|藥膏.*避免|可能", line)
    ]

    if medication_name and regimen_lines:
        form_text = " ".join(form_lines)
        regimen_text = " ".join(regimen_lines)
        combined_form_hint = f"{form_text} {medication_name} {regimen_text}"
        if re.search(r"眼用|點眼|眼藥|ophthalmic|\beye\b", combined_form_hint, re.IGNORECASE):
            usage, form = "eye", "eye_drop"
        elif re.search(r"耳用|點耳|otic|\bear\b", combined_form_hint, re.IGNORECASE):
            usage, form = "ear", "ointment"
        elif re.search(r"外用|局部|塗抹|軟膏|藥膏|軟齊|ointment", combined_form_hint, re.IGNORECASE):
            usage, form = "topical", "ointment"
        elif re.search(r"膠囊|capsule", combined_form_hint, re.IGNORECASE):
            usage, form = "oral", "capsule"
        elif re.search(r"口服|服用|吞服|oral|錠|粒|顆|片|丸|tablet", combined_form_hint, re.IGNORECASE):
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
        r"\b(?:\d+(?:\.\d+)?\s*(?:mg|mcg|μg|g|ml|mL)|QID|TID|BID|QAM|QPM|QHS|QD|OD|HS|PRN|AC|PC|TABLETS?|CAPSULES?)\b"
        r"|\d+(?:\.\d+)?\s*(?:顆|錠|粒|片|包|滴|個|次|毫升|#|tabs?|caps?)"
        r"|每日|每天|一日|三餐|每次|飯前|餐前|飯後|餐後|口服|外用|點眼|點耳|藥膏|軟膏|膠囊|錠劑"
        r"|藥品名稱|藥物名稱|藥名|學名|商品名|品牌名|Generic\s*Name|Brand\s*Name",
        re.IGNORECASE,
    )

    for line in lines:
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

        amount_match = re.search(
            r"(\d+(?:\.\d+)?)\s*(顆|錠|粒|片|包|滴|個|次|毫升|ml|mL|#|tabs?|caps?)",
            core_line, re.IGNORECASE,
        )
        quantity = float(amount_match.group(1)) if amount_match else None
        raw_unit = amount_match.group(2).lower() if amount_match else ""
        unit = {
            "片": "錠", "tab": "錠", "tabs": "錠", "cap": "顆", "caps": "顆",
            "ml": "毫升", "mL": "毫升", "#": "顆",
        }.get(raw_unit, raw_unit)

        if re.search(r"飯前|餐前|\bAC\b", core_line, re.IGNORECASE):
            timing = "before_meal"
        elif re.search(r"飯後|餐後|\bPC\b", core_line, re.IGNORECASE):
            timing = "after_meal"
        elif re.search(r"睡前|\bQHS\b|\bHS\b", core_line, re.IGNORECASE):
            timing = "bedtime"
        elif re.search(r"\bPRN\b|需要時", core_line, re.IGNORECASE):
            timing = "as_needed"
        else:
            timing = "as_prescribed"

        if re.search(r"點眼|眼藥|eye|滴眼", core_line, re.IGNORECASE):
            usage, form = "eye", "eye_drop"
        elif re.search(r"點耳|耳藥|ear", core_line, re.IGNORECASE):
            usage, form = "ear", "ointment"
        elif re.search(r"外用|塗抹|擦|藥膏|軟膏|乳膏|凝膠|ointment|cream|gel", core_line, re.IGNORECASE):
            usage, form = "topical", "ointment"
        elif re.search(r"口服|服用|版用|\bPO\b|capsule|tablets?|膠囊|錠|粒|顆", core_line, re.IGNORECASE):
            usage = "oral"
            form = "capsule" if re.search(r"capsule|膠囊", core_line, re.IGNORECASE) else "round_tablet"
        else:
            usage, form = "as_prescribed", "round_tablet"

        periods, inferred = find_periods(core_line)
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

    def do_HEAD(self):
        parsed = urlparse(self.path)
        if parsed.path == "/health":
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return
        super().do_HEAD()

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/health":
            self.send_json(200, {"status": "ok"})
            return
        if parsed.path == "/api/data":
            user_id = authorized_user(self)
            if not user_id:
                print("LIFF 資料讀取驗證失敗；請檢查 LIFF openid scope 與 LINE_CHANNEL_ID", flush=True)
                self.send_json(401, {"error": "LIFF 登入驗證失敗，請重新開啟頁面。"})
                return
            with db_connect() as conn:
                row = conn.execute("SELECT payload FROM user_data WHERE user_id=?", (user_id,)).fetchone()
            print(f"LIFF 資料讀取成功：{'已有資料' if row else '尚無雲端資料'}", flush=True)
            self.send_json(200, json.loads(row["payload"]) if row else {})
            return
        if parsed.path == "/api/medication-confirmations":
            user_id = authorized_user(self)
            if not user_id:
                self.send_json(401, {"error": "LIFF 登入驗證失敗，請重新開啟頁面。"})
                return
            with db_connect() as conn:
                rows = conn.execute(
                    "SELECT med_date,slot,confirmed_at FROM medication_confirmations WHERE user_id=? ORDER BY med_date DESC, confirmed_at DESC LIMIT 100",
                    (user_id,),
                ).fetchall()
            self.send_json(200, {"records": [dict(row) for row in rows]})
            return
        if parsed.path == "/api/tts":
            self.handle_tts(parsed.query)
            return
        super().do_GET()

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path == "/callback":
            if not LINE_CHANNEL_SECRET or not LINE_CHANNEL_ACCESS_TOKEN:
                self.send_json(503, {"error": "尚未設定 LINE Channel credentials。"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length <= 0 or length > 1_000_000:
                    self.send_json(400, {"error": "Webhook body 大小無效。"})
                    return
                body = self.rfile.read(length)
                signature = self.headers.get("X-Line-Signature", "")
                expected = base64.b64encode(hmac.new(LINE_CHANNEL_SECRET.encode(), body, hashlib.sha256).digest()).decode()
                if not hmac.compare_digest(signature, expected):
                    self.send_json(400, {"error": "Invalid LINE signature"})
                    return
                events = json.loads(body).get("events", [])
                threading.Thread(target=process_line_events, args=(events,), daemon=True, name="line-webhook-events").start()
                self.send_json(200, {"status": "ok"})
            except (ValueError, json.JSONDecodeError) as exc:
                self.send_json(400, {"error": f"Webhook JSON 無效：{exc}"})
            return
        if parsed.path == "/api/data":
            user_id = authorized_user(self)
            if not user_id:
                print("LIFF 資料儲存驗證失敗；請檢查 LIFF openid scope 與 LINE_CHANNEL_ID", flush=True)
                self.send_json(401, {"error": "LIFF 登入驗證失敗，請重新開啟頁面。"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length <= 0 or length > 2_000_000:
                    raise ValueError("資料大小不正確")
                payload = json.loads(self.rfile.read(length))
                if not isinstance(payload, dict):
                    raise ValueError("資料格式不正確")
                with db_connect() as conn:
                    conn.execute("INSERT INTO user_data(user_id,payload,updated_at) VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET payload=excluded.payload,updated_at=excluded.updated_at", (user_id, json.dumps(payload, ensure_ascii=False), datetime.utcnow().isoformat()))
                print(f"LIFF 資料已儲存；欄位：{', '.join(payload.keys()) or '空'}", flush=True)
                self.send_json(200, {"status": "saved"})
            except (ValueError, json.JSONDecodeError) as exc:
                self.send_json(400, {"error": f"無法儲存資料：{exc}"})
            return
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

        status, result = recognize_prescription_image(image_bytes)
        self.send_json(status, result)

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
    init_data_db()
    verify_line_access_token()
    threading.Thread(target=reminder_scheduler, daemon=True, name="reminder-scheduler").start()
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
