import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import remote_worker as worker


class WorkerOwnershipAndCodexTests(unittest.TestCase):
    def test_explicit_foreign_targets_never_submit_or_claim(self):
        tasks = [
            {"title": "CODEX: test", "notes": "內容\n[PC-02] assigned"},
            {"title": "CODEX: [PC-02 | CODEX] test"},
            {"title": "[PC-01] test", "notes": "MACHINE_ID=PC02"},
            {"title": "[PC-01 | CODEX] test", "notes": "target_device: MY-OTHER-HOST"},
        ]
        db, executor = Mock(), Mock()
        for index, task in enumerate(tasks):
            task.update(id=str(index), status="needsAction")
            worker.process(db, Mock(), "inbox", task, device_name="PC-01")
        worker.poll_inbox(db, Mock(), "inbox", tasks, device_name="PC-01", executor=executor)
        db.execute.assert_not_called()
        executor.submit.assert_not_called()
        executor.is_in_flight.assert_not_called()

    def test_machine_id_and_matching_note_tag(self):
        with patch.dict(os.environ, {"MACHINE_ID": "pc02", "DEVICE_NAME": "PC-01", "ACCEPT_UNASSIGNED_TASKS": "0"}):
            task = {"title": "CODEX: test", "notes": "目標主機：PC-02"}
            self.assertTrue(worker.resolve_task_ownership(task)["owned"])
            self.assertFalse(worker.resolve_task_ownership(task, device_name="PC-01")["owned"])
            self.assertTrue(worker.resolve_task_ownership({"title": "[ALL] test"})["owned"])
            complete = {"title": "[PC-02] test", "status": "completed",
                        "notes": f"User notes\n\n{worker.RESULT_MARKER} [receipt]\nCompare with [PC-01]."}
            self.assertTrue(worker.resolve_task_ownership(complete)["owned"])

    def test_background_refetch_skips_task_reassigned_while_waiting(self):
        tasks_api = Mock()
        tasks_api.get.return_value.execute.return_value = {
            "id": "queued", "status": "needsAction", "title": "[PC-02] reassigned",
        }
        with (
            patch.object(worker, "connect", return_value=Mock(tasks=Mock(return_value=tasks_api))),
            patch.object(worker, "_open_worker_db") as open_db,
        ):
            worker._run_task_in_background(
                Path("unused.sqlite3"), "inbox", {"id": "queued", "title": "[PC-01] old"}, "PC-01",
            )
        tasks_api.get.assert_called_once_with(tasklist="inbox", task="queued")
        open_db.assert_not_called()

    def test_cli_passes_stdin_model_and_excludes_api_credentials(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {
            "JARVIS_ISOLATION_VERIFIED": "1", "JARVIS_CODEX_CLI_MODEL": "test-model",
            "OPENAI_API_KEY": "never-in-child", "CODEX_API_KEY": "never-in-child",
        }), patch.object(worker, "_resolve_cli_exe", return_value="codex.exe"):
            cmd_args = {}
            proc = Mock(pid=43210, returncode=0)

            def launch(cmd, **options):
                cmd_args.update(cmd=cmd, options=options)
                Path(cmd[cmd.index("--output-last-message") + 1]).write_text("PASS", encoding="utf-8")
                proc.communicate.return_value = ("", "")
                return proc

            prompt = "多行\n%USERPROFILE%\\test"
            with patch.object(worker.subprocess, "Popen", side_effect=launch):
                result = worker.run_headless_agent("CODEX", prompt, folder, work_root=folder,
                                                   active_file=Path(folder) / "active.json")
            self.assertEqual(result, "PASS")
            self.assertEqual(cmd_args["cmd"][-1], "-")
            self.assertIn("--json", cmd_args["cmd"])
            self.assertEqual(cmd_args["cmd"][cmd_args["cmd"].index("--model") + 1], "test-model")
            self.assertNotIn(prompt, cmd_args["cmd"])
            self.assertIn(prompt, proc.communicate.call_args.kwargs["input"])
            for key in ("OPENAI_API_KEY", "CODEX_API_KEY"):
                self.assertNotIn(key, cmd_args["options"]["env"])

    def test_complete_400_json_is_extracted_and_redacted(self):
        body = {"type": "error", "status": 400, "error": {
            "message": "first\nlast", "code": "model_not_found", "subreason": "not_accessible",
            "api_key": "private value with spaces", "details": {"prompt": "private prompt"},
        }}
        event = {"type": "turn.failed", "error": {"message": json.dumps(body, indent=2)}}
        result = worker.codex_http_400(json.dumps(event), "")
        self.assertEqual(result["error"]["message"], "first\nlast")
        self.assertEqual(result["error"]["subreason"], "not_accessible")
        self.assertEqual(result["error"]["api_key"], "[REDACTED]")
        self.assertEqual(result["error"]["details"]["prompt"], "[REDACTED]")
        server_body = {"error": {"message": "server error", "code": "model_not_found"}}
        wrapped = "unexpected status 400 Bad Request: " + json.dumps(server_body, indent=2)
        self.assertEqual(worker.codex_http_400("", wrapped + ", url: https://example.org"), server_body)
        event = {"type": "turn.failed", "error": {"message": wrapped}}
        self.assertEqual(worker.codex_http_400(json.dumps(event), ""), server_body)
