import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

import cli_runner
import orca_upstream_sync
import remote_worker
import worktree_manager


class _DummyResp:
    def __init__(self, status):
        self.status = status


class _DummyHttpError(Exception):
    def __init__(self, status):
        super().__init__(f"HTTP {status}")
        self.resp = _DummyResp(status)


class TestOrcaAdoption(unittest.TestCase):
    def test_google_tasks_resilience_controller_throttles_alerts_and_recovers(self):
        events = []

        def fake_notify(**kwargs):
            events.append(kwargs)

        ctrl = remote_worker.GoogleTasksResilienceController(
            cooldown_sec=600, min_failures_to_alert=2, notifier=fake_notify
        )
        is_err, reason = remote_worker._is_google_tasks_access_error(_DummyHttpError(403))
        self.assertTrue(is_err)
        self.assertIn("403", reason)

        # Single transient failure does NOT spam Telegram; recovery is silent too
        self.assertFalse(ctrl.record_failure(reason, device_name="PC-01", now_ts=900.0))
        self.assertTrue(ctrl.degraded)
        self.assertEqual(len(events), 0)
        self.assertFalse(ctrl.record_recovery(device_name="PC-01"))
        self.assertFalse(ctrl.degraded)
        self.assertEqual(len(events), 0)

        # Two consecutive failures trigger Telegram alert
        self.assertFalse(ctrl.record_failure(reason, device_name="PC-01", now_ts=950.0))
        self.assertTrue(ctrl.record_failure(reason, device_name="PC-01", now_ts=1000.0))
        self.assertTrue(ctrl.degraded)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["status"], "ERROR")
        self.assertEqual(events[0]["agent"], "GOOGLE_TASKS")

        # Repeated failure within cooldown does NOT spam Telegram
        self.assertFalse(ctrl.record_failure(reason, device_name="PC-01", now_ts=1200.0))
        self.assertEqual(len(events), 1)

        # After cooldown elapses, alert fires again
        self.assertTrue(ctrl.record_failure(reason, device_name="PC-01", now_ts=1700.0))
        self.assertEqual(len(events), 2)

        # Recovery sends DONE notification and clears degraded flag, but keeps cooldown
        self.assertTrue(ctrl.record_recovery(device_name="PC-01"))
        self.assertFalse(ctrl.degraded)
        self.assertEqual(len(events), 3)
        self.assertEqual(events[2]["status"], "DONE")

        # Calling recovery when already healthy is a no-op
        self.assertFalse(ctrl.record_recovery(device_name="PC-01"))
        self.assertEqual(len(events), 3)

    def test_google_tasks_resilience_controller_suppresses_repeat_reauth_spam(self):
        events = []

        def fake_notify(**kwargs):
            events.append(kwargs)

        ctrl = remote_worker.GoogleTasksResilienceController(
            cooldown_sec=600, min_failures_to_alert=2, notifier=fake_notify
        )
        reason = "Google OAuth RefreshError"
        self.assertFalse(ctrl.record_failure(reason, device_name="PC-01", now_ts=100.0))
        self.assertTrue(ctrl.record_failure(reason, device_name="PC-01", now_ts=200.0))
        self.assertEqual(len(events), 1)
        self.assertIn("--authorize", events[0]["notes"])

        # Even after cooldown elapses, manual reauth error must NOT spam Telegram again
        self.assertFalse(ctrl.record_failure(reason, device_name="PC-01", now_ts=5000.0))
        self.assertFalse(ctrl.record_failure(reason, device_name="PC-01", now_ts=10000.0))
        self.assertEqual(len(events), 1)

        # Once recovered, DONE is sent and future reauth errors can alert once again
        self.assertTrue(ctrl.record_recovery(device_name="PC-01"))
        self.assertEqual(len(events), 2)
        self.assertEqual(events[1]["status"], "DONE")

    def test_worktree_create_dirty_keep_and_clean_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "demo_repo"
            repo.mkdir()
            wt_base = root / "worktrees"

            def git(*args):
                res = subprocess.run(
                    ["git", *args],
                    cwd=str(repo),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(res.returncode, 0, msg=res.stderr or res.stdout)
                return res

            git("init")
            git("config", "user.email", "test@example.com")
            git("config", "user.name", "Test")
            (repo / "README.md").write_text("hello\n", encoding="utf-8")
            git("add", "README.md")
            git("commit", "-m", "initial")

            handle = worktree_manager.create_task_worktree(repo, "task-42", base_dir=wt_base)
            self.assertTrue(handle.worktree_path.is_dir())
            self.assertTrue(handle.branch_name.startswith(worktree_manager.BRANCH_PREFIX))

            listed = worktree_manager.list_task_worktrees(repo)
            self.assertEqual(len(listed), 1)
            self.assertEqual(listed[0]["branch"], handle.branch_name)

            # Dirty worktree is preserved when keep_if_dirty=True
            (handle.worktree_path / "new_file.txt").write_text("draft\n", encoding="utf-8")
            kept = worktree_manager.cleanup_task_worktree(handle, keep_if_dirty=True)
            self.assertFalse(kept["removed"])
            self.assertTrue(kept["kept_dirty"])
            self.assertEqual(kept["changes"]["count"], 1)

            # Force cleanup removes worktree and temporary branch
            cleaned = worktree_manager.cleanup_task_worktree(
                handle, keep_if_dirty=False, delete_branch=True
            )
            self.assertTrue(cleaned["removed"])
            self.assertTrue(cleaned["branch_deleted"])
            self.assertFalse(handle.worktree_path.exists())

    def test_cli_runner_command_env_sanitization_and_error_classification(self):
        env = cli_runner.build_sanitized_env({
            "PATH": "C:\\Windows",
            "OPENAI_API_KEY": "sk-secret-123",
            "TELEGRAM_BOT_TOKEN": "123456:ABCDEF",
            "USERNAME": "tester",
        })
        self.assertIn("PATH", env)
        self.assertIn("USERNAME", env)
        self.assertNotIn("OPENAI_API_KEY", env)
        self.assertNotIn("TELEGRAM_BOT_TOKEN", env)

        codex_cmd = cli_runner.build_cli_command(
            "CODEX", "codex.exe", mode="write", model="gpt-5.6-luna", output_file="out.txt"
        )
        self.assertEqual(
            codex_cmd,
            ["codex.exe", "exec", "--sandbox", "workspace-write", "--model", "gpt-5.6-luna", "-o", "out.txt", "-"],
        )

        gemini_cmd = cli_runner.build_cli_command(
            "GEMINI", "gemini.exe", prompt="hi", tier_info={"gemini_model": "gemini-2.5-flash"}
        )
        self.assertEqual(gemini_cmd, ["gemini.exe", "-p", "hi", "-m", "gemini-2.5-flash"])

        self.assertEqual(cli_runner.classify_cli_result("CODEX", 0, "ok", ""), "ok")
        self.assertEqual(cli_runner.classify_cli_result("GEMINI", 1, "", "HTTP 429 rate limit"), "quota_429")
        self.assertEqual(
            cli_runner.classify_cli_result("CODEX", 1, "", "HTTP 400 model_not_in_accessible_catalog"),
            "http_400",
        )
        self.assertEqual(cli_runner.classify_cli_result("ANTIGRAVITY", 1, "", "Permission denied"), "cli_denial")

    def test_orca_upstream_sync_delta_and_benefit_analysis(self):
        def fake_fetcher(url):
            if "/commits" in url:
                return [
                    {
                        "sha": "aaaa1111bbbb2222",
                        "commit": {
                            "message": "feat(telegram): improve polling retry backoff for bridge\n\ndetails",
                            "author": {"date": "2026-12-16T01:00:00Z"},
                        },
                        "html_url": "https://github.com/stablyai/orca/commit/aaaa1111",
                    },
                    {
                        "sha": "cccc3333dddd4444",
                        "commit": {
                            "message": "chore: update landing page typo",
                            "author": {"date": "2026-12-15T20:00:00Z"},
                        },
                        "html_url": "https://github.com/stablyai/orca/commit/cccc3333",
                    },
                    {
                        "sha": "eeee5555ffff6666",
                        "commit": {
                            "message": "old already-seen commit",
                            "author": {"date": "2026-12-14T10:00:00Z"},
                        },
                        "html_url": "https://github.com/stablyai/orca/commit/eeee5555",
                    },
                ]
            return {
                "tag_name": "v0.9.0",
                "name": "Orca v0.9.0 - Worktree cleanup",
                "published_at": "2026-12-16T02:00:00Z",
                "body": "Adds automatic git worktree prune and codex runner timeout fixes.",
                "html_url": "https://github.com/stablyai/orca/releases/tag/v0.9.0",
            }

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            report_path = Path(tmp) / "report.md"
            orca_upstream_sync.save_upstream_state(
                {"repos": {"stablyai/orca": {"last_sha": "eeee5555ffff", "last_tag": "v0.8.0"}}},
                state_path=state_path,
            )

            res = orca_upstream_sync.run_sync_check(
                repos=["stablyai/orca"],
                state_path=state_path,
                report_path=report_path,
                dry_run=False,
                notify_telegram=False,
                fetcher=fake_fetcher,
            )
            self.assertEqual(res["errors"], [])
            self.assertEqual(len(res["analyses"]), 1)
            analysis = res["analyses"][0]
            self.assertEqual(analysis["new_commit_count"], 2)
            self.assertEqual(analysis["highest_priority"], "HIGH")
            self.assertGreaterEqual(analysis["beneficial_count"], 2)
            self.assertTrue(report_path.is_file())
            self.assertIn("telegram_hub.py", res["report_md"])
            self.assertIn("Orca 上游更新解析", res["telegram_digest"])

            # Second run with same snapshot should detect 0 new commits and no new release
            res2 = orca_upstream_sync.run_sync_check(
                repos=["stablyai/orca"],
                state_path=state_path,
                report_path=report_path,
                dry_run=False,
                notify_telegram=False,
                fetcher=fake_fetcher,
            )
            self.assertEqual(res2["analyses"][0]["new_commit_count"], 0)
            self.assertIsNone(res2["analyses"][0]["new_release"])


if __name__ == "__main__":
    unittest.main()
