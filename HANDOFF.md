# TY-JARVIS Worker 交接

- PC-01 的 Telegram Git 指令沿用既有群組與發送者白名單。用 `/git_status` 或 `@PC-01 /git_status` 查詢，用 `@PC-01 /sync_push <專案資料夾名稱>` 同步指定專案。
- Antigravity CLI 回報失敗或額度錯誤時由 Codex 接續。專案原先乾淨、符合寫入模式且 Git 目的地可核對時，Worker 可在交接後自動提交並推送。PIPELINE 保留獨立驗收。
- 驗證涵蓋指令權限、Git 盤點、CLI 失敗切換，以及使用暫存本機 Git 遠端模擬推送。正式 Telegram 群組的收發由群組帳號驗證。

## 任務歸屬與 Codex CLI

- Worker 同時核對標題和內容中的目標標記。背景執行前會重新讀取任務，若等待期間已改派其他主機，便不領取。若設定 `MACHINE_ID`，請使它與該主機的 `DEVICE_NAME` 一致。
- PC-01 用唯讀 stdin 請求重現 `gpt-6.2-sol` 的 HTTP 400，伺服器回報 `model_not_in_accessible_catalog`。PC-01 的本機模型改由 `JARVIS_CODEX_CLI_MODEL` 指定為帳號目錄內的 `gpt-5.6-luna`。PC-02 可依自己的登入帳號模型目錄設定。
- Codex 繼續透過 stdin 收到多行提示，子程序採用環境變數允許清單。之後如遇 HTTP 400，經遮罩的完整 JSON 會寫到 `WORKSPACE/codex_http_400.json`。此前進入 REVIEW 的任務保留原狀。

## 自動任務複雜度分流與 429 降級

- 修改摘要：
  - 新增 `complexity_router.py`：實作 `classify_task(prompt, target_files=None)` 依關鍵字（`重構`/`架構`/`3D`/`AutoCAD`/`Blender`/`SolidWorks`/`排查`/`多檔`/`設計`/`遷移`/`優化`）或檔案數 `> 2` 判為 `deep`（`[DEEP]`、`agy -p`/`codex exec`、`jarvis-deep`），其餘判為 `fast`（`[FAST]`、`gemini -p` Flash、`jarvis-fast`），並提供 `is_quota_error()`、`downgrade_on_quota()` 與 `format_tier_prefix()`。
  - 新增 `litellm_config.yaml`（`jarvis-fast` → `gemini/gemini-2.5-flash`、`jarvis-deep` → `gemini/gemini-2.5-pro`，含 `fallbacks: [{"jarvis-deep": ["jarvis-fast"]}]`）與 Windows 背景啟動腳本 `start_litellm.ps1`（限定 loopback `127.0.0.1:4000`，從 `.env` 載入 `GEMINI_API_KEY` 且不輸出密鑰）。
  - 整合至 `routing_rules.json`（新增 `complexity_routing` 區塊）、`.env.example`（補上非敏感分流設定項目）與 `remote_worker.py`（派發前自動呼叫 `classify_task()` 決定通道與模型參數、支援 `GEMINI` CLI 與 loopback LiteLLM、429 額度耗盡時自動降級至 `fast`、回報內容自動帶 `[FAST]` / `[DEEP]` 前綴；既有 Telegram 指令與 `/git_status`、`/sync_push` 未更動）。
- 實際執行驗證：
  - `C:\TY_JARVIS\.venv\Scripts\python.exe -m unittest discover -s tests -v`：70/70 全部通過（含新增 `tests/test_complexity_router.py` 7 項測試）。
  - `C:\TY_JARVIS\.venv\Scripts\python.exe remote_worker.py --self-test`：全部 PASS。
  - PowerShell AST 檢查 `start_litellm.ps1`：0 語法錯誤。
- 待處理事項與交接位置：
  - 本機專案目錄 `C:\TY_JARVIS`（分支 `main`，基於 `bacf5b5`），尚未執行 `git commit` / `git push`，待使用者確認摘要後提交並推送至 `origin/main`。
  - 另一台主機同步後如需啟用可選通道，可於本機 `.env` 補上非敏感項目（`ENABLE_COMPLEXITY_ROUTER=true`、`JARVIS_GEMINI_EXE`、`ENABLE_LITELLM_ROUTER`、`LITELLM_BASE_URL`）。
