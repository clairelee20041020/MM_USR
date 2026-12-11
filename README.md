# 用藥小幫手 - 電子化藥單系統

以 Google Material 3 Expressive 風格打造的長者友善電子化藥單網頁系統，支援 HTML5 Canvas 動態視覺化圖卡、語音朗讀、病史管理與定期回診日曆。

## 線上預覽（GitHub Pages）

1. 到 GitHub 倉庫的 **Settings → Pages → Build and deployment**
2. **Source** 選擇 **Deploy from a branch**
3. **Branch** 選擇 **`main`** 與 **`/ (root)`**，按下 **Save**
4. 等待約 1 分鐘即可開啟公開網址：`https://clairelee20041020.github.io/MM_USR/`

## 本地啟動（含微軟 Edge-TTS 台灣腔語音）

```bash
pip install -r requirements.txt
python3 server.py
```

啟動後開啟瀏覽器造訪：`http://localhost:8765/`

> **語音備註**：GitHub Pages 為純靜態網頁，不含 `server.py`，前端會自動退回手機／瀏覽器內建的繁體中文語音；若需微軟 Edge-TTS 台灣腔，請本地執行 `python3 server.py` 或後續將後端部署至 Render。
