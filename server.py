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
import hmac
import json
import os
import re
import shutil
import sqlite3
import sys
import unicodedata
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
PYDEPS_DIR = BASE_DIR / ".pydeps"
if PYDEPS_DIR.exists():
    sys.path.insert(0, str(PYDEPS_DIR))

from dotenv import load_dotenv  # noqa: E402
load_dotenv(BASE_DIR / ".env", override=True)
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
    """LINE 與網頁共用同一套多版本藥袋 OCR，避免呼叫不存在的空間辨識函式。"""
    if cv2 is None or np is None or pytesseract is None:
        return 503, {"error": "伺服器缺少 OCR Python 套件，請安裝 requirements.txt 後重啟。"}
    if not image_bytes:
        return 400, {"error": "沒有收到藥袋圖片。"}
    if len(image_bytes) > MAX_OCR_UPLOAD_BYTES:
        return 413, {"error": "藥袋圖片需小於 12 MB，請重新傳送較小的照片。"}

    configure_tesseract()
    try:
        variants = preprocess_prescription_image(image_bytes)
        project_tessdata = BASE_DIR / ".pydeps" / "tessdata"
        if all((project_tessdata / f"{language}.traineddata").is_file() for language in ("chi_tra", "eng")):
            os.environ["TESSDATA_PREFIX"] = str(project_tessdata)

        available_languages = pytesseract.get_languages(config="")
        if "chi_tra" not in available_languages:
            return 503, {"error": "Tesseract 尚未安裝繁體中文 chi_tra 語言資料。"}
        language = "chi_tra+eng" if "eng" in available_languages else "chi_tra"
        best_candidate = None

        for variant_name, variant_image in variants:
            page_modes = (6, 11) if variant_name == "normalized" else (6,)
            recognition_inputs = [(variant_image, page_modes)]
            if variant_name in ("normalized", "adaptive"):
                image_height, image_width = variant_image.shape[:2]
                body_crop = variant_image[
                    int(image_height * 0.16):int(image_height * 0.80),
                    int(image_width * 0.05):int(image_width * 0.78),
                ]
                if body_crop.size:
                    recognition_inputs.append((body_crop, (6,)))

            for recognition_image, modes in recognition_inputs:
                for page_mode in modes:
                    recognized_text = pytesseract.image_to_string(
                        recognition_image,
                        lang=language,
                        config=f"--oem 1 --psm {page_mode}",
                    ).strip()
                    if not recognized_text:
                        continue
                    candidate_prescription, candidate_warnings = parse_prescription_text(recognized_text)
                    candidate_score = score_prescription_candidate(candidate_prescription, recognized_text)
                    if best_candidate is None or candidate_score > best_candidate["score"]:
                        best_candidate = {
                            "image": variant_image,
                            "text": recognized_text,
                            "prescription": candidate_prescription,
                            "warnings": candidate_warnings,
                            "score": candidate_score,
                        }

        normalized_image = dict(variants).get("normalized")
        for focus_variant, focus_image in variants:
            if focus_variant not in ("normalized", "adaptive", "contrast", "otsu"):
                continue
            image_height, image_width = focus_image.shape[:2]
            product_crop = focus_image[
                int(image_height * 0.25):int(image_height * 0.42),
                int(image_width * 0.06):int(image_width * 0.92),
            ]
            instruction_crop = focus_image[
                int(image_height * 0.39):int(image_height * 0.55),
                int(image_width * 0.04):int(image_width * 0.96),
            ]
            if product_crop.size:
                product_crop = cv2.resize(product_crop, None, fx=1.5, fy=1.5, interpolation=cv2.INTER_CUBIC)
            if instruction_crop.size:
                instruction_crop = cv2.resize(instruction_crop, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
            product_text = pytesseract.image_to_string(product_crop, lang=language, config="--oem 1 --psm 6").strip()
            instruction_text = pytesseract.image_to_string(instruction_crop, lang=language, config="--oem 1 --psm 6").strip()
            focused_text = "\n".join(part for part in (product_text, instruction_text) if part)
            if focused_text:
                candidate_prescription, candidate_warnings = parse_prescription_text(focused_text)
                candidate_score = score_prescription_candidate(candidate_prescription, focused_text)
                if best_candidate is None or candidate_score > best_candidate["score"]:
                    best_candidate = {
                        "image": normalized_image if normalized_image is not None else focus_image,
                        "text": focused_text,
                        "prescription": candidate_prescription,
                        "warnings": candidate_warnings,
                        "score": candidate_score,
                    }

        if best_candidate is None:
            raw_text = ""
            prescription, warnings = parse_prescription_text(raw_text)
        else:
            raw_text = best_candidate["text"]
            prescription = best_candidate["prescription"]
            warnings = best_candidate["warnings"]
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


def deskew_prescription_page(image):
    """使用長水平線估算小角度傾斜，沒有足夠線段時保留原圖。"""
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    edges = cv2.Canny(cv2.GaussianBlur(gray, (3, 3), 0), 50, 150)
    height, width = gray.shape[:2]
    min_line_length = max(80, int(width * 0.16))
    lines = cv2.HoughLinesP(
        edges,
        1,
        np.pi / 1800,
        threshold=max(35, int(width * 0.08)),
        minLineLength=min_line_length,
        maxLineGap=max(16, int(width * 0.035)),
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

    transform = cv2.getRotationMatrix2D((width / 2, height / 2), angle, 1.0)
    return cv2.warpAffine(
        image,
        transform,
        (width, height),
        flags=cv2.INTER_CUBIC,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=(255, 255, 255),
    )


def preprocess_prescription_image(image_bytes: bytes):
    """校正紙面，產生數種對淡字、小字與不均勻照明較友善的 OCR 影像。"""
    image_array = np.frombuffer(image_bytes, dtype=np.uint8)
    image = cv2.imdecode(image_array, cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError("無法讀取圖片，請改用清晰的 JPG 或 PNG 藥袋照片。")

    height, width = image.shape[:2]
    longest_side = max(height, width)
    if longest_side > 3600:
        scale = 3600 / longest_side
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
        normalized,
        255,
        cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
        cv2.THRESH_BINARY,
        block_size,
        9,
    )
    _, otsu = cv2.threshold(normalized, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)

    return [
        ("contrast", sharpened),
        ("normalized", normalized),
        ("adaptive", adaptive),
        ("otsu", otsu),
    ]


def parse_prescription_text(text: str):
    """以常見藥袋標籤、用量與頻次縮寫建立可人工確認的初稿。"""
    # 目前測試的藥袋樣本中，「飯後」常被辨成相近字；只在四次用藥
    # 的明確語境下修正這個 OCR 常見錯字，避免影響一般藥名或欄位。
    text = re.sub(r"((?:每天|每日|一日)\s*四次)\s*(?:迫禮|迫窗)", r"\1飯後", text)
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
        name = re.sub(r"^\s*[A-Za-z]{1,2}\s*\|\s*", "", line)
        name = re.split(
            r"\s*\|\s*|(?:每天|每日|一日|早上|早晨|早餐|中午|午餐|晚上|晚餐|睡前|三餐|每次|飯前|餐前|飯後|餐後|服用|口服|外用)",
            name,
            maxsplit=1,
        )[0]
        name = re.sub(r"\b[Ss]00\s*MG\b|\b5[Oo]0\s*MG\b", "500MG", name)
        name = re.sub(r"^\s*\d+(?:[.,]\d+)?\s*[A-Za-z]{0,2}\s+(?=[（(]?\s*\d)", "", name)
        name = re.sub(r"^\s*(?:[A-Za-z]{1,2}\s+)?(?:[（(]\s*\d{1,3}\s*[）)]|\d{1,3}[.、)）])\s*", "", name)
        name = re.sub(r"^(?:藥品名稱|藥物名稱|藥名|學名|原名|商品名|中文名|藥品|藥物)\s*[:：]?\s*", "", name)
        name = re.sub(r"\bT\d{2,}\b", " ", name, flags=re.IGNORECASE)
        name = re.sub(r"\b\d+(?:\.\d+)?\s*(?:mg|mcg|μg|g|ml|mL|IU|%)\b", " ", name, flags=re.IGNORECASE)
        name = re.sub(r"\d+(?:[A-Za-z])?\s*(?:克|公克|顆|錠|粒|片|包|滴|次|個|毫升|毫克|#|tabs?|caps?)", " ", name, flags=re.IGNORECASE)
        name = re.sub(r"\b(?:QID|TID|BID|QAM|QPM|QHS|QD|OD|HS|AC|PC|PRN|PO|BIDAC|TIDPC)\b", " ", name, flags=re.IGNORECASE)
        name = re.sub(r"(?:每天|每日|一日)\s*[一二兩三四五六七八九\d]+次", " ", name)
        name = re.sub(r"(?:每天|每日|一日)\s*(?:早上|早晨|晚上|夜間)?\s*[一二兩三四五六七八九\d]+次", " ", name)
        name = re.sub(r"飯前|餐前|飯後|餐後|三餐|睡前|早晚|早上|早晨|早餐|中午|午餐|晚上|晚餐|左眼|右眼|每次|服用|飯|局部使用|口服|外用|眼用|點眼|點耳", " ", name)
        name = re.sub(r"\d+\s*(?:天|日|週|星期)", " ", name)
        name = re.sub(r"\b(?:tablet|capsule|tab|cap|oral|ointment|oint|drops?)\b", " ", name, flags=re.IGNORECASE)
        name = re.sub(r"\s+", " ", name).strip(" -_.,;:：/|()（）[]\"'“”‘’=~<>")
        name = re.sub(r"\s+\d+[A-Za-z]{1,2}$", "", name).strip()
        name = re.sub(r"[\"'“”‘’]", "", name)
        compact_name = re.sub(r"[^A-Za-z]", "", name).lower()
        if "bacitracin" in compact_name and "neomy" in compact_name:
            name = "BACITRACIN NEOMYCIN"
        return name

    def classify_medication(context, name=""):
        """Separate administration route from the physical dosage form."""
        context = f"{context} {name}"
        eye_route = re.search(
            r"眼科用|眼部用|眼睛外用|眼用|眼膏|點眼|滴眼|塗眼|眼藥|左眼|右眼|雙眼|ophthalm|\boph\b|\beye\b",
            context,
            re.IGNORECASE,
        )
        ear_route = re.search(r"耳用|點耳|耳藥|otic|\bear\b", context, re.IGNORECASE)
        topical_route = re.search(r"外用|塗抹|局部|皮膚|外敷|topical|external", context, re.IGNORECASE)
        oral_route = re.search(r"口服|內服|oral|\bPO\b", context, re.IGNORECASE)

        ointment_form = re.search(
            r"眼用藥膏|眼用軟膏|眼用乳膏|眼藥膏|眼膏|藥膏|軟膏|乳膏|ointment|\boint(?:ment)?\b|cream|salve|unguent|gel",
            context,
            re.IGNORECASE,
        )
        capsule_form = re.search(r"膠囊|capsules?|\bcaps?\b", context, re.IGNORECASE)
        tablet_form = re.search(r"錠劑|錠|片劑|tablets?|\btabs?\b", context, re.IGNORECASE)
        liquid_form = re.search(
            r"眼藥水|滴眼液|點眼液|滴劑|drops?|solutions?|\bsoln\b|suspension|液劑",
            context,
            re.IGNORECASE,
        )

        # Explicit dosage form wins over the body site: ophthalmic ointment is
        # an ointment used in the eye, not an eye-drop bottle.
        if ointment_form:
            form = "ointment"
        elif capsule_form:
            form = "capsule"
        elif tablet_form:
            form = "round_tablet"
        elif liquid_form and (eye_route or ear_route):
            form = "eye_drop"
        else:
            # A route (eye/oral/topical) does not tell us whether the product
            # is a drop, ointment, tablet, liquid or patch. Keep it visibly
            # unclassified instead of drawing a misleading product photo.
            form = "unknown"

        if eye_route:
            usage = "eye"
        elif ear_route:
            usage = "ear"
        elif topical_route or ointment_form:
            usage = "topical"
        elif oral_route or capsule_form or tablet_form:
            usage = "oral"
        elif "bacitracin" in re.sub(r"[^A-Za-z]", "", context).lower() and "neomy" in re.sub(r"[^A-Za-z]", "", context).lower():
            usage, form = "topical", "ointment"
        else:
            usage = "as_prescribed"

        return usage, form

    def parse_dose(text):
        """Read a per-dose amount before falling back to an administration unit."""
        text = unicodedata.normalize("NFKC", text)
        number = r"(?:\d+\s*/\s*\d+|\d+(?:\.\d+)?|[½¼¾]|半|[一二兩三四五六七八九十]+)"
        unit = r"(毫克|微克|毫升|公克|公分|公厘|英吋|茶匙|小匙|湯匙|克|錠|粒|顆|片|包|滴|噴|吸|個|#|mL|ml|cc|mcg|μg|mg|g|cm|mm|inches?|teaspoons?|tablespoons?|tablets?|tabs?|capsules?|caps?|drops?|puffs?)"

        def parse_number(raw_quantity):
            raw_quantity = re.sub(r"\s+", "", raw_quantity)
            if raw_quantity in ("½", "¼", "¾"):
                return {"½": 0.5, "¼": 0.25, "¾": 0.75}[raw_quantity]
            if "/" in raw_quantity:
                numerator, denominator = raw_quantity.split("/", 1)
                return float(numerator) / float(denominator) if float(denominator) else None
            if raw_quantity == "半":
                return 0.5
            chinese_values = {"一": 1, "二": 2, "兩": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
            if re.fullmatch(r"\d+(?:\.\d+)?", raw_quantity):
                return float(raw_quantity)
            if "十" in raw_quantity:
                tens, _, ones = raw_quantity.partition("十")
                return float((chinese_values.get(tens, 1) if tens else 1) * 10 + chinese_values.get(ones, 0))
            return float(chinese_values.get(raw_quantity, 0)) or None

        compact_text = re.sub(r"\s+", "", text)
        if "適量" in compact_text:
            approximate_dose = re.search(
                rf"({number})\s*(?:錠|粒|顆|片|包|滴|噴|吸|個)?\s*適量",
                compact_text,
            )
            # Some prescriptions literally print “每次 1 適量”. Keep the
            # printed count when present; bare “適量” still maps to one dose
            # so the card shows ×1 instead of an unknown marker.
            quantity = parse_number(approximate_dose.group(1)) if approximate_dose else None
            return (quantity or 1), ""

        dose_pattern = re.compile(
            rf"(?:每次|每回|每劑|每眼|單次|每一劑)\s*(?:(?:服用|使用|塗抹|滴入|吸入|給予|用量)\s*)*({number})\s*{unit}",
            re.IGNORECASE,
        )
        match = dose_pattern.search(text)
        if not match:
            match = re.search(
                rf"(?:服用|使用|塗抹|滴入|吸入|給予|take|use|apply)\s*({number})\s*{unit}",
                text,
                re.IGNORECASE,
            )
        if not match:
            # OCR often omits 每次 even when a compact direction is printed as
            # “1 tab BID” or “5 mL QID”. Do not mistake a strength like 500 mg
            # for the number of tablets to take.
            # 「每日三次」是頻次，不是每次服用量，因此刻意不把「次」
            # 當成劑量單位。# 是藥袋常見的錠數 OCR 寫法。
            admin_unit = r"(錠|粒|顆|片|包|滴|噴|吸|個|毫升|公分|公厘|英吋|茶匙|小匙|湯匙|#|mL|ml|cc|cm|mm|inches?|teaspoons?|tablespoons?|tablets?|tabs?|capsules?|caps?|drops?|puffs?)"
            match = re.search(rf"(?<![A-Za-z0-9])({number})\s*{admin_unit}", text, re.IGNORECASE)
        if not match:
            return None, ""

        quantity = parse_number(match.group(1))
        if quantity is None:
            return None, ""

        raw_unit = match.group(match.lastindex).lower()
        normalized_unit = {
            "片": "錠", "tab": "錠", "tabs": "錠", "tablet": "錠", "tablets": "錠",
            "cap": "顆", "caps": "顆", "capsule": "顆", "capsules": "顆",
            "ml": "毫升", "cc": "毫升", "drop": "滴", "drops": "滴",
            "puff": "噴", "puffs": "噴", "mg": "毫克", "mcg": "微克", "μg": "微克",
            "g": "克", "cm": "公分", "mm": "公厘", "inch": "英吋", "inches": "英吋",
            "#": "錠", "teaspoon": "茶匙", "teaspoons": "茶匙",
            "tablespoon": "湯匙", "tablespoons": "湯匙",
        }.get(raw_unit, match.group(match.lastindex))
        return quantity, normalized_unit

    def add_quality_warnings(warnings, medications):
        if any(medication.get("quantity") is None for medication in medications):
            warnings.append("部分藥品的每次用量未能從影像辨識；圖卡會標示待辨識，請依原藥袋或詢問藥師確認。")
        if any(medication.get("form") == "unknown" for medication in medications):
            warnings.append("部分藥品的劑型無法確定，圖卡不會猜成藥錠或眼藥水；請依藥袋實物確認。")

    def has_plausible_medication_name(name):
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

    if not brand_name:
        # 有些藥袋把商品名排在「商品名／中文名」標籤的前一行；
        # OCR 常把斜線後的小字漏掉，保留斜線前可辨識的品牌文字。
        for line in content_lines:
            match = re.search(r"\b([A-Za-z][A-Za-z-]{3,})\s*/", line)
            if match:
                brand_name = match.group(1)
                break

    if (
        generic_name
        and brand_name
        and generic_name.lower() not in brand_name.lower()
        and brand_name.lower() not in generic_name.lower()
    ):
        medication_name = f"{generic_name}（{brand_name}）"
    else:
        medication_name = generic_name or brand_name

    form_lines = [
        line for line in lines
        if re.search(
            r"劑型|Dosage\s*[- ]?form|藥品型|眼用|點眼|外用|口服|內服|耳用|點耳|藥膏|軟膏|乳膏|錠劑|膠囊|口服液|糖漿|液劑|噴霧|貼片|吸入|"
            r"\b(?:ophthalmic|oph|oral|otic|ointment|oint|cream|salve|unguent|gel|drops?|solutions?|soln|suspension|capsules?|caps?|tablets?|tabs?)\b",
            line,
            re.IGNORECASE,
        )
    ]
    regimen_lines = [
        line for line in lines
        if re.search(r"每天|每日|一日|QID|TID|BID|早晚|早上|晚上|飯前|飯後|每次", line, re.IGNORECASE)
        and not re.search(r"注意事項|副作用|藥膏.*避免|可能", line)
    ]

    # 藥局表格常把多個藥品列各自印上用法；不可把整頁時段合併到同一個藥名。
    # 只有單一用法列時才走院所藥袋的單藥欄位解析。
    if medication_name and form_lines and len(regimen_lines) == 1:
        form_text = " ".join(form_lines)
        regimen_text = " ".join(regimen_lines)
        usage, form = classify_medication(f"{form_text} {regimen_text}", medication_name)

        if re.search(r"飯前|餐前|\bAC\b", regimen_text, re.IGNORECASE):
            timing = "before_meal"
        elif re.search(r"飯後|餐後|\bPC\b|迫禮|迫窗|(?:每天|每日|一日)\s*四次.*(?:迫禮|迫窗)", regimen_text, re.IGNORECASE):
            timing = "after_meal"
        elif re.search(r"隨餐|用餐時|與餐|三餐|餐時|飯時", regimen_text, re.IGNORECASE):
            timing = "with_meal"
        elif re.search(r"睡前|\bQHS\b|\bHS\b", regimen_text, re.IGNORECASE):
            timing = "bedtime"
        else:
            timing = "as_prescribed"
        if usage == "oral" and timing in ("as_prescribed", "with_meal"):
            timing = "after_meal"
        elif usage in ("eye", "ear", "topical") and timing == "as_prescribed":
            timing = "anytime"

        quantity, unit = parse_dose(regimen_text)

        periods, inferred = find_periods(regimen_text)
        period_values = list(dict.fromkeys(periods)) if periods != [""] else [""]
        medications = [{
            "name": medication_name,
            "period": period,
            "form": form,
            "quantity": quantity,
            "unit": unit,
            "timing": timing,
            "usage": usage,
        } for period in period_values]
        warnings = ["這是 OCR 初步辨識結果；請以原藥袋及醫師／藥師指示為準。"]
        if inferred:
            warnings.append("部分時段由每日頻次推估，請再次核對原藥袋。")
        if not period_values[0]:
            warnings.append("藥袋未辨識出服用時段，圖卡會標示待辨識時段，請核對原藥袋。")
        add_quality_warnings(warnings, medications)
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
        r"|每天|每日|一日|早上|早晨|中午|晚上|睡前|三餐|每次"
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
        if not has_plausible_medication_name(name):
            continue
        if len(name) < 2 or re.fullmatch(r"[\d\W_]+", name):
            continue
        if not has_plausible_medication_name(name):
            continue

        quantity, unit = parse_dose(line)

        if re.search(r"飯前|餐前|\bAC\b", line, re.IGNORECASE):
            timing = "before_meal"
        elif re.search(r"飯後|餐後|\bPC\b|迫禮|迫窗|(?:每天|每日|一日)\s*四次.*(?:迫禮|迫窗)", line, re.IGNORECASE):
            timing = "after_meal"
        elif re.search(r"隨餐|用餐時|與餐|三餐|餐時|飯時", line, re.IGNORECASE):
            timing = "with_meal"
        elif re.search(r"睡前|\bQHS\b|\bHS\b", line, re.IGNORECASE):
            timing = "bedtime"
        elif re.search(r"\bPRN\b|需要時", line, re.IGNORECASE):
            timing = "as_needed"
        else:
            timing = "as_prescribed"

        usage, form = classify_medication(line, name)
        if usage == "oral" and timing in ("as_prescribed", "with_meal"):
            timing = "after_meal"
        elif usage in ("eye", "ear", "topical") and timing == "as_prescribed":
            timing = "anytime"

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
    add_quality_warnings(warnings, medications)

    return {
        "title": diagnosis or "",
        "hospital": hospital,
        "medications": medications,
    }, warnings


def score_prescription_candidate(prescription: dict, text: str) -> int:
    """偏好能辨識出藥名、用法、數量與時段的 OCR 結果。"""
    def plausible_name(name):
        if re.search(r"\b(?:quantity|appearance|imprint|dosage\s*[- ]?form|generic\s*name|brand\s*name|indication|administration)\b|外觀|標記|總量|數量|規格|劑型|學名|商品名|用法|診斷|適應症|緩解|疼痛|副鼻腔|呼吸器|困難|小手術|內服藥|外用藥|注射藥|口服藥|內服|外用|注射", name, re.IGNORECASE):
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
    for medication in medications:
        name = medication.get("name", "")
        if name and "待辨識" not in name:
            score += 15
        if medication.get("quantity") is not None:
            score += 30
        if medication.get("usage") not in (None, "as_prescribed"):
            score += 8
        if medication.get("form") not in (None, "unknown"):
            score += 14
        if medication.get("timing") not in (None, "as_prescribed"):
            score += 8
        if medication.get("period"):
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
    for medication in medications:
        name = re.sub(r"\s+", " ", medication.get("name", "")).strip()
        if not name or not plausible_name(name):
            invalid_name_count += 1
            continue
        distinct_names.add(name.casefold())
        valid_medication_count += 1
    # 同一藥品被展開成早／中／晚三筆不應勝過三種藥品各有一筆。
    return (
        min(len(distinct_names), 10) * 150
        + min(valid_medication_count, 20) * 5
        - min(invalid_name_count, 10) * 80
        + score
        + min(sum(medication.get("quantity") is not None for medication in medications), 20) * 8
        - min(sum(medication.get("quantity") is None for medication in medications), 20) * 4
        + min(len(useful_markers), 20)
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

        configure_tesseract()

        try:
            variants = preprocess_prescription_image(image_bytes)
            project_tessdata = BASE_DIR / ".pydeps" / "tessdata"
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

            language = "chi_tra+eng" if "eng" in available_languages else "chi_tra"
            best_candidate = None
            for variant_name, variant_image in variants:
                page_modes = (6, 11) if variant_name == "normalized" else (6,)
                recognition_inputs = [(variant_image, page_modes)]
                if variant_name in ("normalized", "adaptive"):
                    # 藥名與用法通常集中在藥袋中段；裁掉頁首／頁尾後再跑一次，
                    # 讓小字在 Tesseract 的版面分析中佔更大比例。
                    image_height, image_width = variant_image.shape[:2]
                    body_crop = variant_image[
                        int(image_height * 0.16):int(image_height * 0.80),
                        int(image_width * 0.05):int(image_width * 0.78),
                    ]
                    if body_crop.size:
                        recognition_inputs.append((body_crop, (6,)))

                for recognition_image, page_modes in recognition_inputs:
                    for page_mode in page_modes:
                        config = f"--oem 1 --psm {page_mode}"
                        recognized_text = pytesseract.image_to_string(
                            recognition_image,
                            lang=language,
                            config=config,
                        ).strip()
                        if not recognized_text:
                            continue

                        candidate_prescription, candidate_warnings = parse_prescription_text(recognized_text)
                        candidate_score = score_prescription_candidate(candidate_prescription, recognized_text)
                        if best_candidate is None or candidate_score > best_candidate["score"]:
                            best_candidate = {
                                "image": variant_image,
                                "text": recognized_text,
                                "prescription": candidate_prescription,
                                "warnings": candidate_warnings,
                                "score": candidate_score,
                            }

            # 單藥藥袋常把藥名和用法分成兩條長橫列；分區辨識可避免
            # Tesseract 被旁邊圖示、欄框及 QR code 影響版面判斷。
            normalized_image = dict(variants).get("normalized")
            for focus_variant, focus_image in variants:
                if focus_variant not in ("normalized", "adaptive", "contrast", "otsu"):
                    continue
                image_height, image_width = focus_image.shape[:2]
                # Include the complete product/dosage-form row and the entire
                # administration line from every preprocessing variant. The
                # clearest version changes by photo: adaptive handles faded
                # print, while normalized/otsu often preserve text on wrinkled bags.
                product_crop = focus_image[
                    int(image_height * 0.25):int(image_height * 0.42),
                    int(image_width * 0.06):int(image_width * 0.92),
                ]
                instruction_crop = focus_image[
                    int(image_height * 0.39):int(image_height * 0.55),
                    int(image_width * 0.04):int(image_width * 0.96),
                ]
                if product_crop.size:
                    product_crop = cv2.resize(
                        product_crop, None, fx=1.5, fy=1.5, interpolation=cv2.INTER_CUBIC
                    )
                if instruction_crop.size:
                    instruction_crop = cv2.resize(
                        instruction_crop, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC
                    )
                product_text = pytesseract.image_to_string(
                    product_crop,
                    lang=language,
                    config="--oem 1 --psm 6",
                ).strip()
                instruction_text = pytesseract.image_to_string(
                    instruction_crop,
                    lang=language,
                    config="--oem 1 --psm 6",
                ).strip()
                focused_text = "\n".join(part for part in (product_text, instruction_text) if part)
                if focused_text:
                    candidate_prescription, candidate_warnings = parse_prescription_text(focused_text)
                    candidate_score = score_prescription_candidate(candidate_prescription, focused_text)
                    if best_candidate is None or candidate_score > best_candidate["score"]:
                        best_candidate = {
                            "image": normalized_image if normalized_image is not None else focus_image,
                            "text": focused_text,
                            "prescription": candidate_prescription,
                            "warnings": candidate_warnings,
                            "score": candidate_score,
                        }

            if best_candidate is None:
                processed = variants[0][1]
                raw_text = ""
                prescription, warnings = parse_prescription_text(raw_text)
            else:
                processed = best_candidate["image"]
                raw_text = best_candidate["text"]
                prescription = best_candidate["prescription"]
                warnings = best_candidate["warnings"]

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
