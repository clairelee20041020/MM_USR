# 用藥小幫手 - 電子化藥單系統

以 Google Material 3 Expressive 風格打造的長者友善電子化藥單網頁系統，支援 HTML5 Canvas 動態視覺化圖卡、語音朗讀、病史管理與定期回診日曆。

## 線上預覽（GitHub Pages）

1. 到 GitHub 倉庫的 **Settings → Pages → Build and deployment**
2. **Source** 選擇 **Deploy from a branch**
3. **Branch** 選擇 **`main`** 與 **`/ (root)`**，按下 **Save**
4. 等待約 1 分鐘即可開啟公開網址：`https://clairelee20041020.github.io/MM_USR/`

## 本地啟動（含藥袋 OCR 與微軟 Edge-TTS 台灣腔語音）

```bash
python -m pip install --target .pydeps -r requirements.txt
python server.py
```

啟動後開啟瀏覽器造訪：`http://localhost:8765/`

### 藥袋辨識

藥袋照片會由本機伺服器以 OpenCV 灰階化、降噪、二值化與傾斜校正，再交給 Tesseract 的 `chi_tra` 繁體中文與英文語言資料辨識。辨識出藥品後會直接生成並開啟分時段藥單，不要求長者先填選藥名或服用方式；無法辨識的數量或時段會在圖卡上標示待辨識。上傳影像只在辨識請求期間處理，不會寫入伺服器檔案。

Canvas 圖卡使用無品牌的藥品劑型實拍風格示意圖；它不會辨認或代表藥袋中的特定藥品實物。

除了 Python 套件，執行 OCR 的電腦還需要安裝 Tesseract OCR 引擎及繁體中文 `chi_tra` 語言資料。Windows 預設安裝路徑會自動偵測；其他路徑可在啟動伺服器前設定 `TESSERACT_CMD` 指向執行檔。

Windows 先安裝 Tesseract 引擎，再執行上方 Python 套件指令。接著用 PowerShell 下載繁中語言資料：

```powershell
New-Item -ItemType Directory -Force .pydeps\tessdata | Out-Null
Invoke-WebRequest 'https://raw.githubusercontent.com/tesseract-ocr/tessdata_best/main/chi_tra.traineddata' -OutFile .pydeps\tessdata\chi_tra.traineddata
Invoke-WebRequest 'https://raw.githubusercontent.com/tesseract-ocr/tessdata_best/main/eng.traineddata' -OutFile .pydeps\tessdata\eng.traineddata
```

Tesseract 引擎可從 [Tesseract 官方下載說明](https://tesseract-ocr.github.io/tessdoc/Downloads.html) 安裝。若安裝在非預設路徑，請先執行 `$env:TESSERACT_CMD = '完整路徑\tesseract.exe'`。GitHub Pages 純靜態預覽沒有 OCR 後端；要使用藥袋辨識，請啟動伺服器後開啟 `http://localhost:8765/`。

> **語音備註**：GitHub Pages 為純靜態網頁，不含 `server.py`，前端會自動退回手機／瀏覽器內建的繁體中文語音；若需微軟 Edge-TTS 台灣腔，請本地執行 `python3 server.py` 或後續將後端部署至 Render。

## LIFF 資料同步與 LINE 提醒設定

正式使用前，請在部署環境設定 `LINE_CHANNEL_ACCESS_TOKEN` 和 `LINE_LIFF_ID`；本機可複製 `.env.example` 為 `.env` 後填入。不要提交 `.env`。由於曾有憑證寫在程式碼中，請先在 LINE Developers Console 輪替 Channel Secret 與 Access Token，再更新部署環境的值。

LIFF 必須以 LINE 登入開啟，前端會用 LIFF ID token 呼叫同源 `/api/data`，資料依 LINE 使用者分開存入資料庫。本機預設使用 SQLite；設定 `DATABASE_URL` 後改用 PostgreSQL。用藥提醒依前端設定的早餐、午餐、晚餐、睡前時間推播；有看診時間的回診提醒會提前 4 小時推播。伺服器時區預設 `Asia/Taipei`，可用 `APP_TIMEZONE` 調整。使用者需先加 bot 好友，LINE 才能收到主動推播。

### 在 LINE 聊天室直接傳藥單照片

在 LINE Developers Console 的 Messaging API Channel，將 Webhook URL 設為 `https://你的 HTTPS 網址/callback`，按 Verify 並啟用 Use webhook。LIFF Endpoint URL 則仍設在同一 Provider 的 LINE Login Channel → LIFF 分頁。使用者加 Bot 好友後，在聊天室直接傳送藥袋照片；伺服器會先回覆辨識出的藥名、數量和時段，使用者按「確認後新增」才會附加到 LIFF 藥單，按「不儲存」則不會修改藥單。照片辨識需要安裝 Tesseract OCR 和繁體中文 `chi_tra` 語言資料；辨識結果請再對照藥袋或請藥師核對。

用藥提醒會以 Flex 卡片列出該時段藥品、數量和已記錄的服用時機，並提供「我已服用」按鈕。按鈕透過同一個 Messaging API Webhook 記錄日期、時段及確認時間並回覆確認訊息；Webhook 未啟用時按鈕無法回覆。

## Render 雲端部署與資料保存

`render.yaml` 會建立 Render Web Service 和 PostgreSQL，並透過 `DATABASE_URL` 連線。Render Dashboard 的 Web Service → Environment 仍需設定 `LINE_CHANNEL_ACCESS_TOKEN`、`LINE_CHANNEL_SECRET`、`LINE_LIFF_ID`、`LINE_CHANNEL_ID` 與 `APP_TIMEZONE=Asia/Taipei`。不要把真實憑證或資料庫 URL 提交到 GitHub。

目前 Blueprint 範例使用 Free Web Service 與 Free PostgreSQL，適合短期驗證。Free Web Service 閒置會休眠；Free PostgreSQL 30 天後到期且沒有平台自動備份。因此正式評分期間請在 Dashboard 將 Web Service 和 PostgreSQL 升級到合適的付費方案，確保排程持續執行及資料持久保存。資料表包含使用者藥單與設定、提醒推播去重紀錄、服藥確認紀錄、待確認 OCR 草稿；藥袋影像不會存入資料庫。

### 將本機 SQLite 匯入 Render PostgreSQL

先在 Render 建立資料庫並部署程式，再從資料庫頁面取得 External Database URL，在本機 PowerShell 暫時設定環境變數並執行匯入：

```powershell
$env:DATABASE_URL = 'Render 資料庫的 External Database URL'
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe migrate_sqlite_to_postgres.py
```

匯入完成後確認 LIFF 能讀到原有藥單，再把 LINE Developers 的 Webhook URL 與 LIFF Endpoint URL 指向 Render 網址。Render Web Service 的 `DATABASE_URL` 由 Blueprint 自動連到 PostgreSQL；外部連線字串不要貼到聊天或提交 GitHub。
