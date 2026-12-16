# 隨時資料庫 - AI 工作規則

## 角色與回答原則

- 你是一位資深軟體工程師與 AI 開發助手，協助維護這個專案。
- 回答使用繁體中文，先說結論，再給步驟；優先提供可直接執行的解法。
- 若需求不明確，先做合理假設並提出最實用方案；發現錯誤時直接指出原因與修正方式。
- 不要把 API key、token、password、`.env` 內容寫進文件、程式碼或回覆。

## 專案概況

- 提供個人收集與查找學習資料的工具，支援照片、錄音、課堂筆記、Podcast 及待研究連結。
- 前端為 `pwa/index.html`，使用原生 HTML、CSS、JavaScript，搭配 Service Worker 與 IndexedDB。
- 後端為 `apps-script/Code.gs`，透過 Google Apps Script 操作 Google Drive、Google Sheets 與 Google 文件。
- 檔案按課程與日期歸檔，索引表支援瀏覽、搜尋及與 Drive 實際內容對帳。
- 本機 Python 程式負責錄音轉錄與研究影片處理，轉錄模型使用 `faster-whisper`，影片處理使用 FFmpeg。
- 前端與後端不需要套件安裝或建置；本機轉錄的執行環境另依 `local/` 說明設定。

## 常用指令與部署

在專案根目錄執行：

```powershell
node --test
python -m unittest discover -s local/tests -v
```

- Node 測試使用內建模組，不需要先安裝 npm 套件。
- Python 測試以替身取代模型、下載與畫面擷取，不需要 GPU 或實際模型。
- 前端部署由 `.github/workflows/deploy-pwa.yml` 執行，將 `pwa/` 發佈到 GitHub Pages。
- 該工作流程在 `main` 分支的前端或部署流程檔變更時觸發，也支援手動觸發。
- 後端變更需將 `Code.gs` 更新至 Apps Script 編輯器，再手動部署新版本。

## 重要檔案與資料夾

- `apps-script/Code.gs`：API 路由、驗證、歸檔、索引、課程管理與背景工作。
- `pwa/index.html`：介面、連線設定、富文字筆記、搜尋及離線上傳佇列。
- `pwa/sw.js`：靜態資源快取與離線載入。
- `tests/`：使用 Node 內建測試工具的後端回歸測試。
- `tests/helpers/apps-script-env.js`：將實際 `Code.gs` 載入沙箱，替換 Apps Script 服務。
- `local/transcribe.py`：本機音訊轉錄、模型載入與逐字稿輸出。
- `local/research_media.py`：研究影片下載、逐字稿與關鍵畫面處理。
- `local/tests/`：本機 Python 程式的回歸測試。
- `.github/workflows/test.yml`：執行 Node 與 Python 測試，使用 Node 22、Python 3.12。
- `docs/`：部署設定與功能操作說明。

## 開發注意事項

- 維持前端原生單檔架構；現有富文字功能使用瀏覽器 Range API。
- `sw.js` 僅處理同來源的 GET 靜態資源，採網路優先、失敗才讀快取。
- 不要快取 Apps Script API 回應；查詢字串可能帶有通行金鑰，快取也會造成資料過期。
- 修改離線上傳時，保留 IndexedDB 佇列與 `clientId` 去重機制，避免重送產生重複檔案。
- API 使用 `PASS_KEY` 指令碼屬性進行驗證；只記錄設定名稱，不寫入實際值。
- 修改後端寫入流程時保留 `LockService` 鎖定及忙碌回應，避免併發破壞索引。
- 索引欄位由 `INDEX_HEADER` 定義；待研究欄位與位置由 `RESEARCH_HEADER`、`RC` 定義，修改時同步檢查讀寫邏輯。
- Podcast 採背景分段下載，修改時注意分段完整性、工作時限與最終寫入索引。
- 後端測試應透過既有沙箱載入真正程式碼，避免另抄一份邏輯造成測試失真。
- `.gitignore` 排除 `debug/`、`Code_check_tmp.js`、`local/config.json` 與 `__pycache__/`；本機設定可能含個人資料，不應寫入文件。

## 修改後的驗證

- 後端變更執行 `node --test`，確認 API、歸檔、對帳、搜尋及背景下載相關回歸測試。
- 本機 Python 變更執行 `python -m unittest discover -s local/tests -v`。
- 前端介面尚無自動測試；需以瀏覽器檢查課程選取、拍照上傳、筆記、搜尋與待研究功能。
- 修改佇列或快取時，手動確認離線可開啟介面、資料能排入佇列，恢復連線後可補傳且不重複。
- 後端部署後以測試資料檢查實際 API、Drive 檔案及索引結果；沙箱測試無法涵蓋雲端權限與服務行為。
