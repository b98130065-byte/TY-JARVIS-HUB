import tempfile
import unittest
import os
from pathlib import Path
from unittest.mock import Mock, patch

import remote_worker as worker
import telegram_hub as telegram


class GitCommandTests(unittest.TestCase):
    def test_telegram_commands_respect_target_and_whitelist(self):
        client = Mock()
        git = Mock(return_value="inventory")
        hub = telegram.TelegramCommandHub(
            client=client, allowed_chat_id="-100", allowed_user_id="42",
            device_name="PC-01", git_command_fn=git,
        )

        def send(text, user=42):
            return hub.handle_update({"message": {
                "chat": {"id": -100}, "from": {"id": user}, "text": text,
            }})

        self.assertEqual(send("/git_status")["action"], "git_status")
        self.assertEqual(send("@PC-01 /git_status")["action"], "git_status")
        send("@PC-02 /git_status")
        send("/sync_push demo")
        send("@PC-01 /sync_push demo", user=43)
        self.assertEqual(git.call_count, 2)
        self.assertEqual(send("@PC-01 /sync_push demo")["action"], "sync_push")
        git.assert_called_with("sync_push", "demo")

    def test_inventory_shows_branch_origin_changes_and_ahead(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "nested" / "demo"
            (repo / ".git").mkdir(parents=True)
            outputs = ["main\n", " M demo.py\n", "aabbcc1 work\n",
                       "https://user:nonpublic@example.com/owner/demo.git\n"]
            with patch.object(worker, "_run_git_cmd", side_effect=[
                Mock(returncode=0, stdout=out) for out in outputs
            ]):
                report = worker.git_inventory([root])
            for expected in ("main", "owner/demo", " M demo.py", "aabbcc1 work"):
                self.assertIn(expected, report)
            self.assertNotIn("nonpublic", report)

    def test_antigravity_cli_failure_classification(self):
        for code, output in ((1, "generic failure"), (0, "Individual quota reached"),
                             (0, "quota exceeded"), (0, "HTTP 429")):
            self.assertTrue(worker.agy_cli_should_fallback(code, output, ""))
        self.assertFalse(worker.agy_cli_should_fallback(1, "", "Permission denied"))
        self.assertFalse(worker.agy_cli_should_fallback(0, "completed 4290 items", ""))

    def test_cli_failure_continues_in_same_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp)
            with (
                patch.dict(os.environ, {"JARVIS_ISOLATION_VERIFIED": "1"}),
                patch.object(worker, "PROJECTS_ROOT", project.parent),
                patch.object(worker, "get_default_project_dir", return_value=project),
                patch.object(worker, "job_manifest", return_value={}),
                patch.object(worker, "prepare_workspace", return_value=project),
                patch.object(worker, "git_checked", return_value=""),
                patch.object(worker, "check_handoff_repo", return_value=("main", "origin")),
                patch.object(worker, "publish_handoff", return_value="abc1234") as publish,
                patch.object(worker, "run_headless_agent", side_effect=[
                    worker.AntigravityCliFailure("quota"), "completed"
                ]) as run,
            ):
                (project / ".git").mkdir()
                result = worker.local_reply("ANTIGRAVITY", "finish task", project, mode="workspace-write")
            self.assertEqual([call.kwargs["engine"] for call in run.call_args_list],
                             ["ANTIGRAVITY", "CODEX"])
            self.assertEqual(run.call_args.kwargs["work_dir"], project)
            self.assertIn("HANDOFF.md", run.call_args.kwargs["prompt"])
            self.assertIn("abc1234", result)
            publish.assert_called_once_with(project)

    def test_publish_handoff_to_local_bare_repo_and_reject_private_file(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            remote = root / "remote.git"
            local = root / "project"
            worker.git_checked(root, "init", "--bare", str(remote))
            worker.git_checked(root, "init", "--initial-branch=main", str(local))
            worker.git_checked(local, "config", "user.name", "TY-JARVIS Test")
            worker.git_checked(local, "config", "user.email", "jarvis-test@example.invalid")
            worker.git_checked(local, "remote", "add", "origin", str(remote))
            (local / "HANDOFF.md").write_text("# Test handoff\n", encoding="utf-8")
            revision = worker.publish_handoff(local)
            actual = worker.git_checked(remote, "rev-parse", "--short", "refs/heads/main")
            self.assertEqual(actual.strip(), revision)
            self.assertEqual(worker.publish_handoff(local), revision)
            (local / "token.json").write_text("test artifact", encoding="utf-8")
            with self.assertRaises(worker.Review):
                worker.publish_handoff(local)
            self.assertEqual(worker.git_checked(local, "diff", "--cached", "--name-only"), "")
