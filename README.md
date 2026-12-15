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
Invoke-WebRequest 'https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/main/chi_tra.traineddata' -OutFile .pydeps\tessdata\chi_tra.traineddata
Copy-Item "$env:ProgramFiles\Tesseract-OCR\tessdata\eng.traineddata" .pydeps\tessdata\eng.traineddata
```

Tesseract 引擎可從 [Tesseract 官方下載說明](https://tesseract-ocr.github.io/tessdoc/Downloads.html) 安裝。若安裝在非預設路徑，請先執行 `$env:TESSERACT_CMD = '完整路徑\tesseract.exe'`。GitHub Pages 純靜態預覽沒有 OCR 後端；要使用藥袋辨識，請啟動伺服器後開啟 `http://localhost:8765/`。

> **語音備註**：GitHub Pages 為純靜態網頁，不含 `server.py`，前端會自動退回手機／瀏覽器內建的繁體中文語音；若需微軟 Edge-TTS 台灣腔，請本地執行 `python3 server.py` 或後續將後端部署至 Render。
