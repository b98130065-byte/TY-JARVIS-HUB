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
  - 本機專案目錄 `C:\TY_JARVIS`（分支 `main`），已提交並推送至 `origin/main`。
  - 另一台主機同步後如需啟用可選通道，可於本機 `.env` 補上非敏感項目（`ENABLE_COMPLEXITY_ROUTER=true`、`JARVIS_GEMINI_EXE`、`ENABLE_LITELLM_ROUTER`、`LITELLM_BASE_URL`）。

## Orca 架構導入與上游追蹤（Telegram 解耦、Worktree 隔離、統一 CLI Runner）

- 修改摘要：
  - **解耦 Telegram Hub 與 Google Tasks 輪詢（[remote_worker.py](file:///c:/TY_JARVIS/remote_worker.py)）**：
    - `--live` 模式改為先啟動 `TelegramCommandHub` 再連線 Google Tasks；遇到 HTTP 401/403 或 OAuth 失效時不再退出整個 Worker（不再中斷 Telegram 監聽），改以 `GoogleTasksResilienceController` 進入降級待命模式，發送限頻 Telegram 告警（預設冷卻 `TASKS_ALERT_COOLDOWN_SEC=1800` 秒）、維持自動 Git 同步，並定期重試至恢復後主動通知。
    - `connect()` 刷新 OAuth token 後原子寫回 `token.json`，減少重啟反覆刷新。
  - **Orca 式 Git Worktree 任務隔離（[worktree_manager.py](file:///c:/TY_JARVIS/worktree_manager.py)）**：
    - 提供 `create_task_worktree` / `summarize_worktree_changes` / `cleanup_task_worktree` / `list_task_worktrees` / `prune_stale_worktrees`，並整合至 `remote_worker.prepare_workspace()`（由 `ENABLE_WORKTREE_ISOLATION=true` 或 `routing_rules.json` 的 `worktree_isolation.enabled` 控制），避免寫入類任務污染主工作目錄而卡住雙機自動 `git pull`。
  - **統一 CLI Runner 抽象層（[cli_runner.py](file:///c:/TY_JARVIS/cli_runner.py)）**：
    - 集中管理 `ANTIGRAVITY` / `CODEX` / `GEMINI` / `CLAUDE` 的指令建構、環境變數白名單過濾與錯誤分類（`quota_429`、`http_400`、`cli_denial`、`cli_failure`）。
  - **Orca 上游更新解析工具（[orca_upstream_sync.py](file:///c:/TY_JARVIS/orca_upstream_sync.py)）**：
    - 追蹤 `stablyai/orca` 與 `stablyai/orca-community-plugins` 的最新 commit 與 release，比對 `WORKSPACE/orca_upstream_state.json`，自動評分對 `TY-JARVIS-HUB` 各模組的效益（`HIGH`/`MEDIUM`/`LOW`），輸出 `WORKSPACE/orca_upstream_report.md` 並支援 `--notify-telegram` 推播摘要。
  - 同步更新 `.env.example` 與 `routing_rules.json` 非敏感範本項目。
- 實際執行驗證：
  - `python -m unittest tests/test_orca_adoption.py -v`：4/4 全部通過。
  - `python remote_worker.py --self-test`：全部 PASS。
  - `python -m unittest discover -s tests -v`：執行完整 74 項測試確認。
- 另一台主機 `.env` 可選補充項目（非敏感）：
  - `TASKS_ALERT_COOLDOWN_SEC=1800`
  - `ENABLE_WORKTREE_ISOLATION=false`（如需啟用改為 `true`）
  - `ORCA_UPSTREAM_REPOS="stablyai/orca,stablyai/orca-community-plugins"`

## 背景 Worker 診斷日誌 (`WORKSPACE/worker.log`)

- 修改摘要：
  - 於 `remote_worker.py` 新增 `worker_log()`（寫入 `WORKSPACE/worker.log`，經 `clean()` 遮罩任何金鑰／Token，超過 512 KB 自動輪替為 `worker.log.1`），記錄啟動、心跳跳過、Google Tasks 降級、輪詢例外退避、`REVIEW`、自動 Git 同步重載與 `STOP` 原因，避免 `pythonw.exe` 無視窗模式下無法追蹤停滯原因。
  - 新增 `tests/test_worker_logging.py` 驗證遮罩與輪替。
- 實際執行驗證：
  - `E:\TY_JARVIS\.venv\Scripts\python.exe -m unittest discover -s tests -v`：75/75 全部通過。
  - `E:\TY_JARVIS\.venv\Scripts\python.exe remote_worker.py --self-test`：全部 PASS。
- 交接位置：
  - 已提交並推送至 `origin/main`（不需額外設定 `.env` 變數，PC-01 將自動拉取並套用）。

## 輪詢間隔調整為 1 小時 (3600s) 與 OAuth 治本說明

- 修改摘要：
  - `remote_worker.py`：`POLL` 預設值調整為 `3600` 秒，並新增 `poll_interval_sec()` 讀取 `.env` 的 `POLL_INTERVAL_SEC`（預設 `3600`）。
  - 主迴圈改以 `next_poll_ts` 控制 Google Tasks 輪詢與心跳頻率，睡眠改為短週期（最長 30 秒），確保自動 Git 同步（120 秒）與背景任務回收不會因 1 小時輪詢間隔而被阻塞。
  - `.env.example` 同步更新 `HEARTBEAT_INTERVAL_SEC=3600`、`POLL_INTERVAL_SEC=3600`。
- 實際執行驗證：
  - `E:\TY_JARVIS\.venv\Scripts\python.exe -m unittest discover -s tests -v`：76/76 全部通過。
  - `E:\TY_JARVIS\.venv\Scripts\python.exe remote_worker.py --self-test`：全部 PASS。
- 待處理事項：
  - 使用者需於 Google Cloud Console「OAuth 同意畫面」切換為「正式環境（In production）」以根除 7 天過期，並在過期主機執行 `remote_worker.py --authorize` 產生新 `token.json`。

## PC-02 部署腳本同步與備份檔忽略規則（2026-12-23）

- 修改摘要：
  - 納入 PC-02 本機部署腳本 `import_pc02_bundle.ps1`（加密憑證包匯入，無硬編碼金鑰）與 `setup_pc02_autostart.ps1`（Windows 排程註冊腳本）。
  - 更新 `.gitignore` 補上 `remote_worker.py.bak.*`，排除本機備份檔 `remote_worker.py.bak.20261215-132446-962`。
- 實際執行驗證：
  - PowerShell AST 檢查 `import_pc02_bundle.ps1`、`setup_pc02_autostart.ps1`：皆 0 語法錯誤，且無明文憑證／金鑰。
  - `E:\TY_JARVIS\.venv\Scripts\python.exe -m unittest discover -s tests -v`：76/76 全部通過，`remote_worker.py --self-test` 全部 PASS。
- 交接位置：
  - `E:\TY_JARVIS`（分支 `main`，已推送至 `origin/main`）。
