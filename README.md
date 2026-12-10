# TY JARVIS HUB

Windows 11 的手機任務入口與 AI 分流器。V0.2 允許在隔離的單筆任務目錄內實作，保留外部通訊與正式系統禁令。完成指 Google Tasks 狀態回寫，不是人工驗收。啟動、中控 OAuth、付費 API 與 CLI 各自授權。

```mermaid
flowchart LR
  A[Google Tasks 手機端] --> B[JARVIS_INBOX 每 5 秒輪詢]
  B --> C[輸入檢查與同音詞正規化]
  C --> D[Gemini 結構化路由]
  D --> E[Antigravity CLI 計畫或實作]
  D --> P[PIPELINE 實作與驗收]
  P --> A1[Antigravity 實作或修正]
  A1 --> C1[Codex 唯讀驗收與產出雜湊]
  C1 -->|FAIL 最多修正兩次| A1
  C1 -->|PASS| I
  C1 -->|上限或結果不明| R[REVIEW]
  D --> F[Codex CLI 計畫或實作]
  D --> G[GPT Responses API 草稿]
  E -. 未啟動且允許退回 .-> F
  F -. 未啟動且允許退回 .-> H[OpenAI API 草稿；非本機 Codex]
  E --> I[SQLite 任務狀態]
  F --> I
  G --> I
  H --> I
  I --> J[本機共用 Markdown]
  J --> K[核對 ETag 並回寫摘要與完成狀態]
```

## 啟動與資料邊界

1. Windows 的 Python 執行 `python remote_worker.py --self-test`：不聯網、不啟動代理。實際啟用前以獨立最小權限 Windows 帳戶或隔離 VM、測試 Google 帳號與假資料做驗收。
2. 自行管理 Python 虛擬環境及安裝 `pip install -r requirements.txt`。手動建立專用 Google Tasks 清單 `JARVIS_INBOX`，在 Google Cloud 啟用 Tasks API 並提供桌面 OAuth 用戶端 `credentials.json`；本人明確執行 `python remote_worker.py --authorize` 完成授權。範圍是該 Google 帳戶的 Tasks，不是 Google API 只授權單一清單；程式另限制只能處理同名且唯一的清單。
3. 複製 `.env.example` 為 `.env`，填鑰匙與實際模型 ID（`JARVIS_GEMINI_MODEL`、`JARVIS_OPENAI_MODEL`）。只有確認願意提供任務標題與說明給 Gemini／指定服務並接受 API 費用，才使用 `--once` 或 `--live`。初次請只放一筆假資料並用 `--once`。不把金鑰、內網資料、公司資料或憑證放進任務。遮蔽規則不是資料外洩防護。
4. 本機代理預設停用。先測 OS／VM 最小權限，無正式資料可讀、不能操作機器或網路資源，確認生效後，才設 `JARVIS_ISOLATION_VERIFIED=1` 並設定本機原生執行檔絕對路徑 `JARVIS_AGY_EXE`／`JARVIS_CODEX_EXE`。不直接跑 Windows 的 .cmd / .ps1 包裝。Antigravity 用官方 agy CLI，不假設舊 IDE 自帶新 CLI；MCP 由受控帳戶或 VM 的已審核設定提供，程式不自動裝載、註冊或放行任何 MCP；只允許已核准、受相同隔離邊界限制的本機工具。工作目錄、模型提示、plan 與 read-only 都不是獨立的安全隔離。
5. 可選 `JARVIS_AGY_TO_CODEX=1`、`JARVIS_CODEX_API_FALLBACK=1`，後者另設 `JARVIS_OPENAI_CODEX_FALLBACK_MODEL`。只有明確未啟動的本機後端不可用才退回；登入／權限拒絕、逾時、啟動後輸出不明，一律停該筆、不自動重派。
6. 手機範例：`反重力：請提出測試案例，不改檔`、`CODEX: 請草擬驗收步驟`、`GPT: 整理三點會議摘要`。不寫前綴會由 Gemini 分流；明寫前綴時若分類不一致則進 REVIEW。輪詢正常間隔 5 秒、取頁完整；Google 錯誤退避，寫入／批准不可用時不得當成功。此專案不安裝常駐服務。

## V0.2 執行與驗收

- `JARVIS_EXEC_MODE=workspace-write`（預設）允許隔離目錄內讀寫；Antigravity 使用 `--sandbox --mode accept-edits`，Codex 使用 `workspace-write`。設為 `plan` 時維持規劃／唯讀，不啟動實作 PIPELINE。Codex 驗收一律唯讀。CLI 選項以實機版本驗證，不能代替 OS／VM 限制。
- 每筆產出留在 `WORKSPACE/jobs/<token[:8]>/`。任務識別碰撞、目錄重新導向及可疑輸出會停在 REVIEW；產出不進 Git。PIPELINE 要求 Codex 對同一份產出清單雜湊提出具體證據。FAIL 最多修正 2 次，無法確認或超限進 REVIEW。PASS 指自動檢核，不是人工驗收或工程定案。
- Google Tasks 的完成狀態及備註同一次 PATCH。原備註加上遮罩後的摘要，總長最多 2,500 字；空間不足時不裁掉原備註，改待審。手機顯示相對路徑，檔案仍在 PC，不會自動上傳。摘要會上傳至 Google Tasks，僅適合獲准可同步的內容；遮罩不是資料外洩防護。
- 每輪先按 SQLite 未結清紀錄讀回 Google Tasks，修復 PATCH 成功但本機未記帳的狀況，不重跑代理。舊版已有的 READY_ACK 若缺清單與任務 ID，仍須看到該任務或人工處理；不猜測配對。

## 架構師審查清單

- [ ] 狀態機：SQLite 以清單＋任務 ID 去重，`RUNNING → READY_ACK → DONE`；錯誤或上次中斷進 `REVIEW`，內容變更進 `STALE`。先持久化結果與 Markdown，再核對並 PATCH Google Tasks。回寫中斷不重派；已修改或需重執行的任務建議經人工複核另開新任務。用測試帳號確認服務端是否強制 If-Match；未驗證競態前不部署到共編環境。
- [ ] Antigravity／Codex 退回閉環：將驗收修正與明確未啟動的備援分開，逐一驗證不存在執行檔、CLI 版本、缺登入、拒絕、逾時、重啟及結果為空。OpenAI API 備援是文字草稿，不等同 CLI 代理。
- [ ] 共用記憶：`shared_memory_log.md` 由 SQLite 重建、原子替換，不用作代理指令；請勿直接改這個衍生檔。未來讀取請分區、加 ACL、保留來源及版本與刪除規則，不將原始工作記憶提交 Git。
- [ ] 本機權限：先隔離帳戶／VM，限制程式、目錄、外部連線；憑證與代理配置分離，不給生產、EMS、SQL、SCADA，不開放任意命令與 MCP。每個 API 檢查限額、資料保存政策與成本。執行結果由使用者驗收。
- [ ] 正式放行：在測試清單人工對照一筆成功／一筆待審後，再決定是否開啟持續輪詢。

官方參考：[Google Tasks API](https://developers.google.com/workspace/tasks/reference/rest) · [Gemini 結構化輸出](https://ai.google.dev/gemini-api/docs/structured-output) · [Antigravity CLI headless](https://antigravity.google/docs/cli/headless/) · [Codex CLI](https://developers.openai.com/codex/cli/reference)
