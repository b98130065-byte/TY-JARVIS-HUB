import datetime as dt
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import antigravity_bridge
import jarvis_brain
import remote_worker
import status_reporter
import telegram_hub
from tests.test_telegram_hub import (
    ALLOWED_CHAT,
    ALLOWED_USER,
    FakeGoogleTasksService,
    FakeTelegramClient,
    _make_msg_update,
)


def _make_callback_update(update_id, data, cb_id="cb-1", chat_id=ALLOWED_CHAT, user_id=ALLOWED_USER):
    return {
        "update_id": update_id,
        "callback_query": {
            "id": cb_id,
            "from": {"id": user_id, "is_bot": False, "username": "boss"},
            "message": {"message_id": update_id, "chat": {"id": int(chat_id), "type": "group"}},
            "data": data,
        },
    }


class TestDigestLedgerAndJarvisBrain(unittest.TestCase):
    def test_digest_collect_publish_and_status_snapshot_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            work_root = Path(tmp) / "WORKSPACE"
            work_root.mkdir(parents=True, exist_ok=True)
            db = sqlite3.connect(work_root / "worker.sqlite3")
            try:
                remote_worker.schema(db)
                db.execute(
                    "INSERT INTO jobs(token, rev, state, stamp, engine, result, list_id, task_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        "a" * 64,
                        "rev1",
                        "DONE",
                        "2026-12-13T15:10:00+00:00",
                        "ANTIGRAVITY",
                        "已完成 BIPV 600x600 壁磚夾具 3D 預覽圖並通過核對 sk-secret-1234567890",
                        "inbox",
                        "t1",
                    ),
                )
                db.commit()
            finally:
                db.close()

            remote_worker.register_active_task(
                44444,
                "ANTIGRAVITY",
                intent="繪製壁磚剖面",
                path=work_root / "active_tasks.json",
            )

            fake_convs = [
                {
                    "id": "conv-abc12345",
                    "short_id": "conv-abc",
                    "title": "[TY-JARVIS] BIPV 夾具設計",
                    "project_id": "proj-1",
                    "run_state": "RUN_STATE_IDLE",
                    "update_time": "2026-12-13T15:11:00Z",
                }
            ]
            fake_repo = Path(tmp) / "repo"
            (fake_repo / ".git").mkdir(parents=True)

            class _FakeProc:
                def __init__(self, rc, stdout):
                    self.returncode = rc
                    self.stdout = stdout
                    self.stderr = ""

            def fake_git_runner(cmd, **kwargs):
                if "log" in cmd:
                    return _FakeProc(0, "f834869|2026-12-14 00:02:10 +0800|feat: add Jarvis Master Brain\n")
                return _FakeProc(0, " M remote_worker.py\n")

            svc = FakeGoogleTasksService(["JARVIS_INBOX", "JARVIS_STATUS"])
            with patch.object(antigravity_bridge, "list_recent_conversations", return_value=fake_convs):
                digest = status_reporter.collect_local_digest(
                    device_name="PC-01",
                    work_root=work_root,
                    repo_root=fake_repo,
                    git_runner=fake_git_runner,
                    now=dt.datetime(2026, 12, 13, 23, 15),
                )
                self.assertEqual(digest["device"], "PC-01")
                self.assertEqual(len(digest["active"]), 1)
                self.assertEqual(len(digest["recent_jobs"]), 1)
                self.assertNotIn("sk-secret-1234567890", digest["recent_jobs"][0]["summary"])
                self.assertIn("[REDACTED]", digest["recent_jobs"][0]["summary"])
                self.assertEqual(len(digest["conversations"]), 1)
                self.assertEqual(digest["git"]["rev"], "f834869")
                self.assertTrue(digest["git"]["dirty"])
                formatted = status_reporter.format_digest_notes(digest)
                self.assertIn("[Git 版本]", formatted)
                self.assertIn("f834869 | 2026-12-14 00:02", formatted)
                self.assertIn("[工作區有未提交變更]", formatted)
                expected_conv_ts = status_reporter.format_local_timestamp("2026-12-13T15:11:00Z")
                self.assertIn(f"@ {expected_conv_ts}", formatted)

                # Publish twice -> second call patches in place rather than duplicating
                status_reporter.publish_device_digest(
                    svc,
                    device_name="PC-01",
                    work_root=work_root,
                    now=dt.datetime(2026, 12, 13, 23, 15),
                    digest=digest,
                )
                status_reporter.publish_device_digest(
                    svc,
                    device_name="PC-01",
                    work_root=work_root,
                    now=dt.datetime(2026, 12, 13, 23, 20),
                    digest=digest,
                )
                status_reporter.publish_device_digest(
                    svc,
                    device_name="PC-02",
                    now=dt.datetime(2026, 12, 13, 23, 18),
                    digest={
                        "device": "PC-02",
                        "updated_at": "2026-12-13T23:18:00",
                        "quota": "今日已派發 1 次｜狀態正常",
                        "active": [],
                        "recent_jobs": [
                            {
                                "stamp": "2026-12-13T15:00:00",
                                "state": "DONE",
                                "engine": "CODEX",
                                "summary": "已完成空壓機用電需量分析報表",
                            }
                        ],
                        "conversations": [],
                    },
                )

            status_list_id = svc.store["lists"][1]["id"]
            digest_items = [
                t for t in svc.store["tasks"][status_list_id]
                if (t.get("title") or "").startswith("[DIGEST |")
            ]
            self.assertEqual(len(digest_items), 2)

            # Snapshot parses [DIGEST | PC-01/02] into snapshot["digests"] without polluting devices/running
            snap = telegram_hub.default_collect_status_snapshot(svc=svc, work_root=work_root)
            self.assertIn("PC-01", snap["digests"])
            self.assertIn("PC-02", snap["digests"])
            self.assertNotIn("DIGEST", snap["devices"])
            self.assertNotIn("DIGEST", snap["running"])
            self.assertIn("BIPV 600x600", snap["digests"]["PC-01"]["notes"])
            self.assertIn("空壓機用電需量分析報表", snap["digests"]["PC-02"]["notes"])

    def test_brain_model_selection_and_heuristic_fallback_on_llm_error(self):
        with patch.dict(
            os.environ,
            {
                "ENABLE_JARVIS_BRAIN": "true",
                "JARVIS_BRAIN_MODEL": "",
                "JARVIS_GEMINI_MODEL": "gemini-3.5-flash-lite",
                "GEMINI_API_KEY": "fake-gem-key",
                "OPENAI_API_KEY": "",
            },
        ):
            self.assertEqual(jarvis_brain.get_brain_model(), "gemini-3.5-flash-lite")
            self.assertEqual(jarvis_brain.get_brain_provider(), "gemini")
            self.assertTrue(jarvis_brain.is_brain_configured())

        with patch.dict(
            os.environ,
            {
                "ENABLE_JARVIS_BRAIN": "true",
                "JARVIS_BRAIN_MODEL": "gpt-4o",
                "OPENAI_API_KEY": "fake-openai-key",
            },
        ):
            self.assertEqual(jarvis_brain.get_brain_model(), "gpt-4o")
            self.assertEqual(jarvis_brain.get_brain_provider(), "openai")
            self.assertTrue(jarvis_brain.is_brain_configured())

        # When LLM throws on a clear status query ("01剛剛執行的任務回報"), fallback returns QUERY instead of None
        def failing_llm(payload, model):
            raise RuntimeError("network hiccup")

        local_digest = {
            "device": "PC-01",
            "recent_jobs": [
                {
                    "stamp": "2026-12-13T15:10:00",
                    "state": "DONE",
                    "engine": "ANTIGRAVITY",
                    "summary": "已完成夾具示意圖",
                }
            ],
            "conversations": [],
        }
        res = jarvis_brain.decide_action(
            "01剛剛執行的任務回報",
            status_snapshot={"heartbeats": {"PC-01": "🟢 ONLINE (23:10)"}, "digests": {}, "running": {}},
            local_digest=local_digest,
            local_device="PC-01",
            llm_caller=failing_llm,
        )
        self.assertIsNotNone(res)
        self.assertEqual(res["action"], "QUERY")
        self.assertIn("已完成夾具示意圖", res["reply"])

    def test_telegram_hub_brain_query_chat_confirm_dispatch_control_and_shortcut(self):
        with tempfile.TemporaryDirectory() as tmp:
            work_root = Path(tmp) / "WORKSPACE"
            work_root.mkdir(parents=True, exist_ok=True)
            svc = FakeGoogleTasksService(["JARVIS_INBOX", "JARVIS_STATUS"])
            bot = FakeTelegramClient()
            controls = []

            brain_responses = [
                # 1) QUERY: "01剛剛執行的任務回報" -> answered directly, NOT dispatched
                {
                    "action": "QUERY",
                    "reply": "PC-01 剛剛完成 BIPV 夾具預覽圖（狀態 DONE）。",
                },
                # 2) CHAT: follow-up discussion -> answered directly with memory
                {
                    "action": "CHAT",
                    "reply": "建議先確認鋁框間隙再輸出 DXF。",
                },
                # 3) CONFIRM_DISPATCH: tentative request -> asks confirmation with inline buttons
                {
                    "action": "CONFIRM_DISPATCH",
                    "reply": "需要我派給 PC-02 檢查今天的空壓機耗電數據嗎？",
                    "device": "PC-02",
                    "agent": "Codex",
                    "task_text": "檢查今日空壓機耗電數據異常",
                },
                # 4) CONTROL: natural language stop
                {
                    "action": "CONTROL",
                    "reply": "好的，正在停止 PC-01 任務。",
                    "device": "PC-01",
                    "control_action": "STOP",
                    "control_detail": "",
                },
            ]
            seen_brain_inputs = []

            def fake_brain(text, status_snapshot=None, local_digest=None, memory=None, local_device=None):
                seen_brain_inputs.append((text, len(memory.get_recent_turns()) if memory else 0))
                return brain_responses.pop(0)

            hub = telegram_hub.TelegramCommandHub(
                client=bot,
                allowed_chat_id=ALLOWED_CHAT,
                allowed_user_id=ALLOWED_USER,
                device_name="PC-01",
                work_root=work_root,
                brain_fn=fake_brain,
                enqueue_task_fn=lambda dec, raw, meta: telegram_hub.default_enqueue_to_google_tasks(
                    dec, raw, meta, svc=svc
                ),
                status_provider_fn=lambda: {
                    "devices": ["PC-01", "PC-02"],
                    "heartbeats": {"PC-01": "🟢 ONLINE (23:55)", "PC-02": "🟢 ONLINE (23:54)"},
                    "quotas": {},
                    "digests": {},
                    "running": {"PC-01": [], "PC-02": []},
                    "checked_at": "23:55:00",
                },
                control_action_fn=lambda act, tgt, detail: (controls.append((act, tgt, detail)) or f"{tgt}:{act} OK"),
            )

            inbox_id = svc.store["lists"][0]["id"]

            # 1) QUERY
            r1 = hub.handle_update(_make_msg_update(101, "01剛剛執行的任務回報"))
            self.assertEqual(r1["action"], "query")
            self.assertEqual(len(svc.store["tasks"][inbox_id]), 0)
            self.assertIn("BIPV 夾具預覽圖", bot.sent_messages[-1]["text"])

            # 2) CHAT (should see 2 prior turns in memory)
            r2 = hub.handle_update(_make_msg_update(102, "那下一步建議做什麼？"))
            self.assertEqual(r2["action"], "chat")
            self.assertEqual(seen_brain_inputs[1][1], 2)
            self.assertEqual(len(svc.store["tasks"][inbox_id]), 0)

            # 3) CONFIRM_DISPATCH -> creates pending confirmation, NOT yet enqueued
            r3 = hub.handle_update(_make_msg_update(103, "要不要叫02看一下空壓機數據？"))
            self.assertEqual(r3["action"], "confirm_dispatch")
            self.assertEqual(len(svc.store["tasks"][inbox_id]), 0)
            cid = r3["confirm_id"]

            # Click "✅ 確認派工" -> now enqueued to PC-02 | Codex
            r3_ok = hub.handle_update(_make_callback_update(104, f"confirm_dispatch:{cid}", cb_id="cb-ok"))
            self.assertEqual(r3_ok["action"], "dispatch")
            self.assertEqual(len(svc.store["tasks"][inbox_id]), 1)
            self.assertEqual(
                svc.store["tasks"][inbox_id][0]["title"],
                "[PC-02 | Codex] 檢查今日空壓機耗電數據異常",
            )

            # 4) Natural-language CONTROL
            r4 = hub.handle_update(_make_msg_update(105, "幫我停掉01現在跑的任務"))
            self.assertEqual(r4["action"], "stop")
            self.assertEqual(controls, [("STOP", "PC-01", "")])

            # 5) Explicit bracket shortcut bypasses brain completely
            r5 = hub.handle_update(_make_msg_update(106, "[PC-01 | Antigravity] 立即繪製剖面圖"))
            self.assertEqual(r5["action"], "dispatch")
            self.assertEqual(len(seen_brain_inputs), 4)
            self.assertEqual(len(svc.store["tasks"][inbox_id]), 2)

            # 6) /clear resets short-term memory
            r6 = hub.handle_update(_make_msg_update(107, "/clear"))
            self.assertEqual(r6["action"], "clear")
            self.assertEqual(hub.brain_memory.get_recent_turns(), [])


    def test_local_timestamp_conversion_and_compact_dual_pc_fallback(self):
        tw_tz = dt.timezone(dt.timedelta(hours=8))
        self.assertEqual(
            status_reporter.format_local_timestamp("2026-12-14T01:47:24.356451400Z", tz=tw_tz),
            "2026-12-14 09:47",
        )
        self.assertEqual(
            status_reporter.format_local_timestamp("2026-12-12T11:11:09+00:00", tz=tw_tz),
            "2026-12-12 19:11",
        )
        self.assertEqual(
            status_reporter.format_local_timestamp("2026-12-14 08:59:37 +0800", tz=tw_tz),
            "2026-12-14 08:59",
        )

        remote_notes = (
            "device: PC-02\n"
            "updated_at: 2026-12-14T09:49:08\n"
            "quota: 今日已派發 0 次｜待命中\n"
            "[Git 版本]\n"
            "- ea708de | 2026-12-14 08:59:37 +0800 | feat: include Git HEAD info and conversation timestamps\n"
            "[執行中]\n"
            "- 無（待命中）\n"
            "[近期任務]\n"
            "- 2026-12-11T08:18:06+00:00 | DONE | CODEX | " + ("很長的舊任務說明文字" * 20) + "\n"
            "[Antigravity 對話]\n"
            "- [IDLE] DIAEnergieDCS 資料夾與專案需求分析 (a104b762) @ 2026-12-14T01:47:24Z\n"
        )
        reply = jarvis_brain._format_deterministic_query_reply(
            "01 跟 02 目前最新狀態",
            status_snapshot={
                "heartbeats": {"PC-01": "🟢 ONLINE (14:55)", "PC-02": "🟢 ONLINE (14:54)"},
                "digests": {"PC-02": {"title": "📋 近況摘要 (14:54)", "notes": remote_notes}},
                "running": {"PC-01": [], "PC-02": []},
            },
            local_digest={
                "device": "PC-01",
                "git": {"rev": "ea708de", "committed_at": "2026-12-14 08:59", "subject": "feat: digest", "dirty": False},
                "recent_jobs": [],
                "conversations": [],
            },
            local_device="PC-01",
        )
        self.assertNotIn("device: PC-02", reply)
        self.assertIn("• 版本：ea708de", reply)
        self.assertIn("DIAEnergieDCS", reply)
        self.assertLess(len(reply), 900)


if __name__ == "__main__":
    unittest.main()
