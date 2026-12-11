#!/usr/bin/env python3
"""
用藥小幫手 — 本地開發伺服器（靜態網頁 + 微軟 Edge-TTS 台灣腔語音 API）
啟動方式：
    python3 server.py
預設監聽：http://localhost:8765/
"""

import asyncio
import hashlib
import os
import sys
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

BASE_DIR = Path(__file__).resolve().parent
PYDEPS_DIR = BASE_DIR / ".pydeps"
if PYDEPS_DIR.exists():
    sys.path.insert(0, str(PYDEPS_DIR))

import edge_tts  # noqa: E402

FRONTEND_DIR = BASE_DIR / "frontend"
TTS_CACHE_DIR = BASE_DIR / "tts_cache"
TTS_CACHE_DIR.mkdir(exist_ok=True)

DEFAULT_VOICE = "zh-TW-HsiaoChenNeural"  # 台灣腔溫柔女聲（另有 zh-TW-YunJheNeural 男聲）
DEFAULT_RATE = "-10%"  # 略放慢 10%，方便長者聽清楚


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
