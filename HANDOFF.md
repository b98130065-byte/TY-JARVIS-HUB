# TY-JARVIS Worker 交接

- PC-01 的 Telegram Git 指令沿用既有群組與發送者白名單。用 `/git_status` 或 `@PC-01 /git_status` 查詢，用 `@PC-01 /sync_push <專案資料夾名稱>` 同步指定專案。
- Antigravity CLI 回報失敗或額度錯誤時由 Codex 接續。專案原先乾淨、符合寫入模式且 Git 目的地可核對時，Worker 可在交接後自動提交並推送。PIPELINE 保留獨立驗收。
- 驗證涵蓋指令權限、Git 盤點、CLI 失敗切換，以及使用暫存本機 Git 遠端模擬推送。正式 Telegram 群組的收發由群組帳號驗證。

## 任務歸屬與 Codex CLI

- Worker 同時核對標題和內容中的目標標記。背景執行前會重新讀取任務，若等待期間已改派其他主機，便不領取。若設定 `MACHINE_ID`，請使它與該主機的 `DEVICE_NAME` 一致。
- PC-01 用唯讀 stdin 請求重現 `gpt-6.2-sol` 的 HTTP 400，伺服器回報 `model_not_in_accessible_catalog`。PC-01 的本機模型改由 `JARVIS_CODEX_CLI_MODEL` 指定為帳號目錄內的 `gpt-5.6-luna`。PC-02 可依自己的登入帳號模型目錄設定。
- Codex 繼續透過 stdin 收到多行提示，子程序採用環境變數允許清單。之後如遇 HTTP 400，經遮罩的完整 JSON 會寫到 `WORKSPACE/codex_http_400.json`。此前進入 REVIEW 的任務保留原狀。
