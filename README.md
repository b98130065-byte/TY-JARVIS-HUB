# TY-JARVIS-HUB (V0.3)

Windows 11 雙機（**PC-01** BIPV／CAD／3D + **PC-02** EMS／數據分析）遠端 AI 總管與任務分流中樞。保留工廠安全紅線（禁止存取 SCADA、正式生產系統與憑證），並支援雙機 Git 自動同步、Telegram 總管大腦、Antigravity 桌面對話欄橋接與人工驗收結案回路。

```mermaid
flowchart LR
  TG[Telegram JARVIS 指揮部] --> BR[jarvis_brain 總管大腦<br/>QUERY / CHAT / DISPATCH / CONTROL]
  BR -->|查詢與彙報| DG[雙機近況帳本<br/>DIGEST + 本地紀錄]
  BR -->|派工 / 確認派工| INBOX[Google Tasks JARVIS_INBOX]
  INBOX --> W1[PC-01 Worker<br/>BIPV / CAD / 3D]
  INBOX --> W2[PC-02 Worker<br/>EMS / 數據分析]
  W1 --> AGY[Antigravity 對話欄橋接 / CLI]
  W2 --> CDX[Codex CLI / CodexHost]
  W1 --> DB[SQLite 狀態機 + 耗時指標<br/>RUNNING → READY_ACK → DONE → CLOSED]
  W2 --> DB
  DB --> TG
```

## V0.3 核心能力

- **總管大腦（[jarvis_brain.py](file:///c:/TY_JARVIS/jarvis_brain.py)）**：掛於 Telegram 長輪詢入口前段，支援 `QUERY`（查狀態／回報不誤派）、`CHAT`（短期對話記憶與追問）、`DISPATCH`（明確派工）、`CONFIRM_DISPATCH`（附按鈕確認防誤派）與 `CONTROL`（自然語言停止／核准）。預設使用 `JARVIS_GEMINI_MODEL`，可由 `JARVIS_BRAIN_MODEL` 一鍵切換模型。
- **雙機專職分工與自動同步**：PC-01 專責建模／BIPV、PC-02 專責 EMS／分析，透過 `ENABLE_AUTO_GIT_SYNC=true` 每 120 秒於閒置時自動 `git pull --ff-only origin main` 並安全重載。
- **雙機近況摘要帳本（[status_reporter.py](file:///c:/TY_JARVIS/status_reporter.py)）**：各機心跳與任務完成時原地覆寫 `[HB | PC-XX]` 與 `[DIGEST | PC-XX]`（含 Git 版本、執行中任務、近期派工摘要、Antigravity 近期對話與本機時區時間戳）。
- **Antigravity 對話欄橋接（[antigravity_bridge.py](file:///c:/TY_JARVIS/antigravity_bridge.py)）**：透過本機 loopback `ConversationService` 直接在 Antigravity 左側對話欄建立與追蹤任務；離線時退回 Headless `agy.exe` CLI。
- **`[skill:名稱]` 快速通道**：支援 `[skill:cad-auto-modeling] ...` 直接跳過分類模型並注入指定技能提示；明確前綴（`[PC-01 | Antigravity]`、`CODEX:` 等）維持零延遲直派。
- **人工驗收回路與指標統計**：
  - 狀態機：`RUNNING → READY_ACK → DONE → CLOSED`（或 `REVIEW` / `STALE`）。
  - 在 Telegram 回覆 `[PASS]` 或點擊核准按鈕可將最新 `DONE` 任務結案為 `CLOSED`；回覆 `[退回] 原因` 則退回 `REVIEW` 並記錄原因。
  - SQLite 紀錄每筆任務 `finished_at`、`duration_sec`、`skill_name`、`review_verdict`，可用 `python remote_worker.py --stats` 查看統計摘要。
- **Telegram 推圖與預覽閘門（[telegram_hub.py](file:///c:/TY_JARVIS/telegram_hub.py)）**：支援 `--send-photo <圖檔> --caption <說明>`（預設 90 秒上傳逾時）及自動偵測新建 `.png`/`.jpg` 預覽圖推播。

## 常用指令

```powershell
# 完整離線單元測試與內建自檢
python -m unittest discover -s tests -v
python remote_worker.py --self-test

# 查看本機 SQLite 任務指標與近期紀錄統計
python remote_worker.py --stats

# 註冊目前 Antigravity 桌面工作階段供背景排程橋接對話欄
python antigravity_bridge.py --register
python antigravity_bridge.py --status

# 透過既有 Tele 總管推播渲染預覽圖或純文字通知
python telegram_hub.py --send-photo "C:\Projects\BIPV_Wall_600x600\output_3d\preview_render.png" --caption "預覽圖"
python telegram_hub.py --notify "進度回報"
```

## 安全與資料邊界

- `.env`、`token.json`、`credentials.json`、`WORKSPACE/*`（含 `active_tasks.json`、`antigravity_bridge.json`、`brain_memory.json`、`worker.sqlite3`、`shared_memory_log.md`）皆列於 `.gitignore`，**嚴禁提交 Git**。
- 所有對外回報（Telegram、Google Tasks、`shared_memory_log.md`）皆經 `clean()` 遮罩 API Key、Bot Token 與 `ANTIGRAVITY_CSRF_TOKEN`。
- `JARVIS_ISOLATION_VERIFIED=1` 須於確認本機隔離邊界後始可啟用本機代理；`SCADA`、`HONYEMS`、`SQL` 與憑證檔案維持預設封鎖。

官方參考：[Google Tasks API](https://developers.google.com/workspace/tasks/reference/rest) · [Gemini 結構化輸出](https://ai.google.dev/gemini-api/docs/structured-output) · [Antigravity CLI headless](https://antigravity.google/docs/cli/headless/) · [Codex CLI](https://developers.openai.com/codex/cli/reference)
