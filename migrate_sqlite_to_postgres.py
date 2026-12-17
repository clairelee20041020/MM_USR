"""Copy the app's SQLite data to PostgreSQL once before cloud cutover."""
import os
import sqlite3
from pathlib import Path

import psycopg
from psycopg.rows import dict_row


SOURCE_SQLITE = Path(os.environ.get("SOURCE_SQLITE", Path(__file__).with_name("medhelper.sqlite3")))
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS user_data (user_id TEXT PRIMARY KEY, payload TEXT NOT NULL DEFAULT '{}', updated_at TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS pushed_reminders (key TEXT PRIMARY KEY, sent_at TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS medication_confirmations (user_id TEXT NOT NULL, med_date TEXT NOT NULL, slot TEXT NOT NULL, confirmed_at TEXT NOT NULL, PRIMARY KEY(user_id,med_date,slot))",
    "CREATE TABLE IF NOT EXISTS ocr_drafts (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, prescription_json TEXT NOT NULL, created_at TEXT NOT NULL)",
)

COPY_SQL = {
    "user_data": "INSERT INTO user_data(user_id,payload,updated_at) VALUES(%s,%s,%s) ON CONFLICT(user_id) DO UPDATE SET payload=EXCLUDED.payload,updated_at=EXCLUDED.updated_at",
    "pushed_reminders": "INSERT INTO pushed_reminders(key,sent_at) VALUES(%s,%s) ON CONFLICT(key) DO NOTHING",
    "medication_confirmations": "INSERT INTO medication_confirmations(user_id,med_date,slot,confirmed_at) VALUES(%s,%s,%s,%s) ON CONFLICT(user_id,med_date,slot) DO NOTHING",
    "ocr_drafts": "INSERT INTO ocr_drafts(id,user_id,prescription_json,created_at) VALUES(%s,%s,%s,%s) ON CONFLICT(id) DO NOTHING",
}


def main():
    if not DATABASE_URL:
        raise SystemExit("請先設定 DATABASE_URL 為 Render PostgreSQL External Database URL。")
    if not SOURCE_SQLITE.is_file():
        raise SystemExit(f"找不到 SQLite 資料庫：{SOURCE_SQLITE}")

    with sqlite3.connect(SOURCE_SQLITE) as source, psycopg.connect(DATABASE_URL, row_factory=dict_row) as destination:
        for statement in SCHEMA:
            destination.execute(statement)
        copied = {}
        for table, statement in COPY_SQL.items():
            rows = source.execute(f"SELECT * FROM {table}").fetchall()
            if rows:
                destination.cursor().executemany(statement, rows)
            copied[table] = len(rows)
    print("資料匯入完成：" + ", ".join(f"{table}={count}" for table, count in copied.items()))


if __name__ == "__main__":
    main()
