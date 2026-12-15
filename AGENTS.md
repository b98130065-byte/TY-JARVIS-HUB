# TY-JARVIS-HUB 專案開發與雙機 Git 自動同步規範

本專案由 **PC-01**（BIPV / CAD / 3D + Telegram 指揮部監聽主機）與 **PC-02**（EMS / 數據收集處理主機）共用同一份 GitHub `main` 分支。凡在本專案進行任何修復、功能開發或設定範本調整時，PC-01 與 PC-02 上的代理（Antigravity / Codex）皆須自動遵循以下定調流程，**無需等待使用者再次下令同步**：

## 1. 修改前先自動拉取最新版
- 開始編輯任何專案程式碼前，先檢查 `git status`。
- 若位於 `main` 分支且已追蹤檔案無未提交變更，先執行 `git fetch origin` 與 `git pull --ff-only origin main`，確保基於雙機最新程式碼作業。

## 2. 驗證通過即自動提交並推送 `origin/main`
- 完成程式碼修復或功能變更後，必須先執行完整離線測試：
  - `python -m unittest discover -s tests -v`
  - `python remote_worker.py --self-test`
- 全部測試通過後，先核對 staged 檔案清單，**嚴禁納入任何敏感憑證或本機狀態檔**：
  - 禁止提交：`.env`、`token.json`、`credentials.json`、`active_tasks.json`、`WORKSPACE/*`（`.gitkeep` 除外）。
  - 禁止於對話、終端輸出或測試檔中印出真實 API Key、Bot Token 或憑證內容。
- 確認安全無虞後，**直接 commit 並執行 `git push origin main`**，不需另行詢問是否推送。

## 3. 雙機自動拉取與重載機制
- **推送方（本機）**：`git push origin main` 完成後，若本機已註冊 `TY-JARVIS-Worker` 背景排程，立即重新啟動該排程，使本機套用最新版程式碼。
- **接收方（另一台主機）**：`remote_worker.py --live` 內建 `ENABLE_AUTO_GIT_SYNC=true` 背景自動同步機制（預設每 120 秒檢查一次 `origin/main`）：
  - 僅在「位於 `main` 分支、已追蹤工作目錄乾淨、目前無背景執行中任務、且可嚴格 fast-forward」時，自動執行 `git pull --ff-only origin main`。
  - 拉取到新 commit 後自動安全重載 `remote_worker.py --live`，並推播同步完成通知至 Telegram「JARVIS 指揮部」群組。

## 4. `.env` 本機設定例外處理
- `.env` 為各機專屬設定（含 `DEVICE_NAME`、`DEFAULT_PROJECT_DIR`、本機執行檔路徑與密鑰），不進 Git。
- 若本次修改新增了環境變數或變更建議模型（例如 `DEFAULT_PROJECT_DIR`、`JARVIS_GEMINI_MODEL`、`ENABLE_AUTO_GIT_SYNC`），須同步更新 `.env.example`，並在最終回報中明確標註另一台主機需要補上的非敏感 `.env` 項目。

## Git 任務交接（HANDOFF.md）

- 完成已授權修改的 Git 任務後，在專案根目錄更新 `HANDOFF.md`，記錄修改摘要、實際執行的驗證、待處理事項與交接位置。Antigravity 轉交 Codex 時，先檢查現有變更並延續原任務範圍。
- 驗證通過且授權範圍包含推送時，核對暫存內容，排除憑證、本機狀態和任務範圍外的檔案，再提交並自動推送到專案既有遠端與分支。同步失敗時記錄錯誤並回報。唯讀、待驗收或未授權推送的任務仍遵守原有界線。
