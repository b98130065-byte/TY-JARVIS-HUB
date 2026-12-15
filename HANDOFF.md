# TY-JARVIS Worker 交接

- PC-01 的 Telegram Git 指令沿用既有群組與發送者白名單。用 `/git_status` 或 `@PC-01 /git_status` 查詢，用 `@PC-01 /sync_push <專案資料夾名稱>` 同步指定專案。
- Antigravity CLI 回報失敗或額度錯誤時由 Codex 接續。專案原先乾淨、符合寫入模式且 Git 目的地可核對時，Worker 可在交接後自動提交並推送。PIPELINE 保留獨立驗收。
- 驗證涵蓋指令權限、Git 盤點、CLI 失敗切換，以及使用暫存本機 Git 遠端模擬推送。正式 Telegram 群組的收發由群組帳號驗證。
