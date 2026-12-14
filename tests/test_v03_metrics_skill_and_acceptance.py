import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import remote_worker
import telegram_hub
from tests.test_telegram_hub import (
    ALLOWED_CHAT,
    ALLOWED_USER,
    FakeTelegramClient,
    _make_msg_update,
)


class _FakeTasksApi:
    def __init__(self, task):
        self.task = dict(task)
        self.headers = {}

    def get(self, **kwargs):
        self._pending = None
        return self

    def patch(self, **kwargs):
        self._pending = kwargs["body"]
        return self

    def execute(self, **kwargs):
        if self._pending is not None:
            self.task.update(self._pending)
            self._pending = None
        return dict(self.task)


class TestV03MetricsSkillAndAcceptance(unittest.TestCase):
    def test_skill_prefix_bypasses_classifier_records_metrics_and_stats(self):
        with tempfile.TemporaryDirectory() as tmp:
            work_root = Path(tmp) / "WORKSPACE"
            work_root.mkdir(parents=True, exist_ok=True)
            db_path = work_root / "worker.sqlite3"
            db = remote_worker._open_worker_db(db_path)
            try:
                remote_worker.schema(db)
                task = {
                    "id": "skill-task-1",
                    "title": "[skill:cad-auto-modeling] 繪製 BIPV 支架預覽",
                    "notes": "來源：測試",
                    "status": "needsAction",
                    "etag": "etag-1",
                }
                api = _FakeTasksApi(task)
                captured = {}

                def fake_exec(which, intent, path):
                    captured["which"] = which
                    captured["intent"] = intent
                    return which, "已完成支架渲染示意圖"

                with patch.dict(os.environ, {"ENABLE_TELEGRAM_HUB": "false", "FAST_EXPLICIT_PREFIX": "1"}):
                    remote_worker.process(
                        db,
                        api,
                        "list-1",
                        task,
                        classify=remote_worker.route,
                        execute=fake_exec,
                        publish=lambda conn: None,
                        root=work_root,
                        device_name="PC-01",
                    )

                self.assertEqual(captured["which"], "ANTIGRAVITY")
                self.assertIn("cad-auto-modeling", captured["intent"])
                self.assertIn("驗收：回覆 [PASS] 結案或 [退回] 說明原因", api.task["notes"])

                stats = remote_worker.collect_worker_stats(db_path=db_path)
                self.assertEqual(stats["total"], 1)
                self.assertEqual(stats["by_state"].get("DONE"), 1)
                self.assertEqual(stats["by_engine"].get("ANTIGRAVITY"), 1)
                self.assertIsNotNone(stats["avg_duration_sec"])
                self.assertEqual(stats["success_rate_pct"], 100.0)
                self.assertEqual(stats["recent"][0]["skill"], "cad-auto-modeling")
            finally:
                db.close()

    def test_acceptance_loop_pass_closes_and_reject_returns_to_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            work_root = Path(tmp) / "WORKSPACE"
            work_root.mkdir(parents=True, exist_ok=True)
            db_path = work_root / "worker.sqlite3"
            db = remote_worker._open_worker_db(db_path)
            try:
                remote_worker.schema(db)
                db.execute(
                    "INSERT INTO jobs(token, rev, state, stamp, engine, result, list_id, task_id) VALUES (?, ?, 'DONE', ?, 'ANTIGRAVITY', 'ok1', 'l', 't1')",
                    ("a" * 64, "r1", "2026-12-14T10:00:00+00:00"),
                )
                db.execute(
                    "INSERT INTO jobs(token, rev, state, stamp, engine, result, list_id, task_id) VALUES (?, ?, 'DONE', ?, 'CODEX', 'ok2', 'l', 't2')",
                    ("b" * 64, "r2", "2026-12-14T11:00:00+00:00"),
                )
                db.commit()
            finally:
                db.close()

            # 1) APPROVE closes the latest DONE job (b*64) to CLOSED
            summary_pass = remote_worker.execute_cmd_action(
                {"target": "PC-01", "action": "APPROVE", "arg": "", "tail": "", "notes": "", "payload": "驗收通過"},
                task={"id": "cmd-pass"},
                device_name="PC-01",
                root=work_root,
            )
            self.assertIn("已結案 CLOSED (bbbbbbbb)", summary_pass)

            # 2) REJECT moves the remaining DONE job (a*64) back to REVIEW
            summary_rej = remote_worker.execute_cmd_action(
                {"target": "PC-01", "action": "REJECT", "arg": "", "tail": "", "notes": "", "payload": "尺寸需加厚 2mm"},
                task={"id": "cmd-rej"},
                device_name="PC-01",
                root=work_root,
            )
            self.assertIn("已退回重審 REVIEW (aaaaaaaa)", summary_rej)

            stats = remote_worker.collect_worker_stats(db_path=db_path)
            self.assertEqual(stats["by_state"].get("CLOSED"), 1)
            self.assertEqual(stats["by_state"].get("REVIEW"), 1)

    def test_telegram_pass_and_reject_shorthand_commands(self):
        bot = FakeTelegramClient()
        actions = []
        hub = telegram_hub.TelegramCommandHub(
            client=bot,
            allowed_chat_id=ALLOWED_CHAT,
            allowed_user_id=ALLOWED_USER,
            device_name="PC-01",
            enable_brain=False,
            control_action_fn=lambda act, tgt, detail: (actions.append((act, tgt, detail)) or f"{tgt}:{act}"),
        )
        r_pass = hub.handle_update(_make_msg_update(201, "[PASS] 結構圖沒問題"))
        r_rej = hub.handle_update(_make_msg_update(202, "[退回] 補標註尺寸"))
        self.assertEqual(r_pass["action"], "approve")
        self.assertEqual(r_rej["action"], "reject")
        self.assertEqual(actions[0][0], "APPROVE")
        self.assertEqual(actions[1], ("REJECT", "PC-01", "補標註尺寸"))


if __name__ == "__main__":
    unittest.main()
