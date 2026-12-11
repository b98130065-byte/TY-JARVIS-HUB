import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import codexhost_bridge
import remote_worker
from tests.test_status_and_cmd import FakeGoogleTasksService


class TestAsyncWorkerAndDualPcOptimizations(unittest.TestCase):
    def test_non_blocking_poll_executes_stop_while_task_in_flight(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "WORKSPACE"
            root.mkdir(parents=True, exist_ok=True)
            active_file = root / "active_tasks.json"
            svc = FakeGoogleTasksService(["JARVIS_INBOX"])
            inbox_id = svc.store["lists"][0]["id"]

            t_slow = svc.tasks().insert(inbox_id, {"title": "GPT: 長時間任務", "notes": ""}).execute()
            started = threading.Event()
            release = threading.Event()
            run_count = []
            killed_pids = []
            cancelled_threads = []

            def slow_worker(task):
                run_count.append(task["id"])
                remote_worker.register_active_task(
                    77777, "CODEX", intent="slow", path=active_file, thread_id="thr-live-1"
                )
                started.set()
                release.wait(timeout=5)

            bg = remote_worker.BackgroundTaskManager(max_workers=2)
            self.addCleanup(lambda: bg.shutdown(wait=True))

            db = sqlite3.connect(":memory:")
            self.addCleanup(db.close)
            remote_worker.schema(db)

            # First poll submits slow task non-blockingly and returns immediately
            pending1 = list(remote_worker.pages(svc.tasks().list, tasklist=inbox_id, showCompleted=False))
            remote_worker.poll_inbox(
                db,
                svc.tasks(),
                inbox_id,
                pending1,
                device_name="PC-01",
                root=root,
                executor=bg,
                worker_runner=slow_worker,
            )
            self.assertTrue(started.wait(timeout=3), "background task did not start promptly")
            self.assertEqual(bg.active_count(), 1)

            # Second poll while slow task is STILL running:
            # 1) Must NOT double-submit t_slow
            # 2) Must immediately intercept and execute [CMD | PC-01 | STOP]
            t_stop = svc.tasks().insert(inbox_id, {"title": "[CMD | PC-01 | STOP]", "notes": ""}).execute()
            pending2 = list(remote_worker.pages(svc.tasks().list, tasklist=inbox_id, showCompleted=False))
            remote_worker.poll_inbox(
                db,
                svc.tasks(),
                inbox_id,
                pending2,
                device_name="PC-01",
                root=root,
                killer=lambda pid: (killed_pids.append(pid) or True, "ok"),
                thread_canceller=lambda tid: (cancelled_threads.append(tid) or True, "ok"),
                executor=bg,
                worker_runner=slow_worker,
            )

            self.assertEqual(run_count, [t_slow["id"]])
            self.assertEqual(killed_pids, [77777])
            self.assertEqual(cancelled_threads, ["thr-live-1"])
            stop_done = svc.tasks().get(inbox_id, t_stop["id"]).execute()
            self.assertEqual(stop_done["status"], "completed")
            self.assertEqual(remote_worker.load_active_tasks(active_file)["tasks"], [])

            release.set()
            bg.wait_all(timeout=5)
            self.assertEqual(bg.active_count(), 0)

    def test_workspace_md_constraints_injected_into_local_and_codexhost_prompts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "WORKSPACE"
            root.mkdir(parents=True, exist_ok=True)
            svc = FakeGoogleTasksService(["JARVIS_INBOX"])
            inbox_id = svc.store["lists"][0]["id"]

            t_upd = svc.tasks().insert(
                inbox_id,
                {"title": "[CMD | ALL | UPDATE]", "notes": "一律使用 SUS304\n禁止硬編碼密鑰\n不可碰 SCADA 系統"},
            ).execute()
            remote_worker.handle_cmd_task(svc.tasks(), inbox_id, t_upd, device_name="PC-01", root=root)

            constraints = remote_worker.load_workspace_constraints(root=root)
            self.assertIn("一律使用 SUS304", constraints)
            self.assertIn("禁止硬編碼密鑰", constraints)
            # DENIED keyword lines are filtered out from prompt injection
            self.assertNotIn("SCADA", constraints)

            # Verify dispatch("CODEXHOST", ...) injects constraints and registers/cleans thread_id
            job_p = remote_worker.job_dir("d" * 64, root=root)
            captured = {}

            def fake_ch_dispatch(prompt, ws, on_thread_started=None, on_thread_finished=None, **kw):
                captured["prompt"] = prompt
                if on_thread_started:
                    on_thread_started("thr-inject-1")
                    captured["active_during"] = remote_worker.load_active_tasks(root / "active_tasks.json")["tasks"]
                if on_thread_finished:
                    on_thread_finished("thr-inject-1")
                return "完成"

            with patch.object(codexhost_bridge, "dispatch_to_codexhost", side_effect=fake_ch_dispatch):
                engine, out = remote_worker.dispatch("CODEXHOST", "建立管線圖說", job_p)

            self.assertEqual(engine, "CODEXHOST")
            self.assertEqual(out, "完成")
            self.assertIn("一律使用 SUS304", captured["prompt"])
            self.assertIn("建立管線圖說", captured["prompt"])
            self.assertEqual(captured["active_during"][0]["thread_id"], "thr-inject-1")
            self.assertEqual(remote_worker.load_active_tasks(root / "active_tasks.json")["tasks"], [])

    def test_dual_pc_accept_unassigned_tasks_prevents_race(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "WORKSPACE"
            svc = FakeGoogleTasksService(["JARVIS_INBOX"])
            inbox_id = svc.store["lists"][0]["id"]

            t_unassigned = svc.tasks().insert(inbox_id, {"title": "GPT: 未指定裝置任務", "notes": ""}).execute()
            t_pc02_only = svc.tasks().insert(inbox_id, {"title": "[PC-02] GPT: 備援主機專屬任務", "notes": ""}).execute()
            t_ch_unassigned = svc.tasks().insert(inbox_id, {"title": "[CodexHost] 未指定多代理", "notes": ""}).execute()

            db_pc02 = sqlite3.connect(":memory:")
            self.addCleanup(db_pc02.close)
            remote_worker.schema(db_pc02)
            executed_pc02 = []

            pending = list(remote_worker.pages(svc.tasks().list, tasklist=inbox_id, showCompleted=False))
            with patch.dict(os.environ, {"DEVICE_NAME": "PC-02", "ACCEPT_UNASSIGNED_TASKS": "false"}):
                remote_worker.poll_inbox(
                    db_pc02,
                    svc.tasks(),
                    inbox_id,
                    pending,
                    device_name="PC-02",
                    root=root,
                    classify=lambda raw: ("GPT", raw),
                    execute=lambda w, i, p: (executed_pc02.append(i) or w, "備援主機完成"),
                    publish=lambda _db: None,
                )

            # PC-02 with ACCEPT_UNASSIGNED_TASKS=false MUST only execute [PC-02] task
            self.assertEqual(len(executed_pc02), 1)
            self.assertIn("備援主機專屬任務", executed_pc02[0])
            self.assertEqual(svc.tasks().get(inbox_id, t_unassigned["id"]).execute()["status"], "needsAction")
            self.assertEqual(svc.tasks().get(inbox_id, t_ch_unassigned["id"]).execute()["status"], "needsAction")
            self.assertEqual(svc.tasks().get(inbox_id, t_pc02_only["id"]).execute()["status"], "completed")

    def test_fast_explicit_prefix_bypasses_gemini_when_enabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "WORKSPACE"
            svc = FakeGoogleTasksService(["JARVIS_INBOX"])
            inbox_id = svc.store["lists"][0]["id"]
            t1 = svc.tasks().insert(inbox_id, {"title": "GPT: 整理三點摘要", "notes": ""}).execute()
            t2 = svc.tasks().insert(inbox_id, {"title": "反重力：規劃測試步驟", "notes": ""}).execute()

            db = sqlite3.connect(":memory:")
            self.addCleanup(db.close)
            remote_worker.schema(db)
            seen_routes = []

            def fail_if_called(_raw):
                raise AssertionError("Gemini route() should be bypassed for explicit prefix")

            with patch.dict(os.environ, {"FAST_EXPLICIT_PREFIX": "1", "ACCEPT_UNASSIGNED_TASKS": "true"}):
                with patch.object(remote_worker, "route", side_effect=fail_if_called):
                    remote_worker.process(
                        db,
                        svc.tasks(),
                        inbox_id,
                        t1,
                        classify=remote_worker.route,
                        execute=lambda w, i, p: (seen_routes.append((w, i)) or w, "OK1"),
                        publish=lambda _db: None,
                        root=root,
                    )
                    remote_worker.process(
                        db,
                        svc.tasks(),
                        inbox_id,
                        t2,
                        classify=remote_worker.route,
                        execute=lambda w, i, p: (seen_routes.append((w, i)) or w, "OK2"),
                        publish=lambda _db: None,
                        root=root,
                    )

            self.assertEqual(seen_routes, [("GPT", "整理三點摘要"), ("ANTIGRAVITY", "規劃測試步驟")])

    def test_approve_forwards_codexhost_interaction_when_specified(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "WORKSPACE"
            svc = FakeGoogleTasksService(["JARVIS_INBOX"])
            inbox_id = svc.store["lists"][0]["id"]
            t_app = svc.tasks().insert(
                inbox_id,
                {"title": "[CMD | PC-01 | APPROVE]", "notes": "thread=thr-42 interaction=int-99 同意執行"},
            ).execute()
            forwarded = []

            res = remote_worker.handle_cmd_task(
                svc.tasks(),
                inbox_id,
                t_app,
                device_name="PC-01",
                root=root,
                interaction_answerer=lambda tid, iid, txt: (forwarded.append((tid, iid, txt)) or True, "ok"),
            )
            self.assertTrue(res["handled"])
            self.assertEqual(len(forwarded), 1)
            self.assertEqual(forwarded[0][0], "thr-42")
            self.assertEqual(forwarded[0][1], "int-99")
            self.assertIn("CodexHost互動回覆=OK", res["summary"])
            self.assertTrue(remote_worker.has_approval("thr-42", root=root))

    def test_auto_git_sync_safety_guards_and_fast_forward(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            (repo / ".git").mkdir(parents=True)

            def _cp(stdout="", returncode=0):
                return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr="")

            # 1) Disabled flag skips immediately
            with patch.dict(os.environ, {"ENABLE_AUTO_GIT_SYNC": "false"}):
                ts, res = remote_worker.maybe_auto_git_sync(0.0, 60, repo_root=repo, now_ts=100.0)
            self.assertFalse(res["updated"])
            self.assertEqual(res["reason"], "disabled")
            self.assertEqual(ts, 0.0)

            with patch.dict(os.environ, {"ENABLE_AUTO_GIT_SYNC": "true"}):
                # 2) Interval gating
                ts, res = remote_worker.maybe_auto_git_sync(100.0, 120, repo_root=repo, now_ts=150.0)
                self.assertEqual(res["reason"], "interval")
                self.assertEqual(ts, 100.0)

                # 3) Defers while background tasks are in flight (preserves last_sync_ts)
                ts, res = remote_worker.maybe_auto_git_sync(
                    100.0, 120, repo_root=repo, active_task_count=1, now_ts=250.0
                )
                self.assertEqual(res["reason"], "tasks_in_flight")
                self.assertEqual(ts, 100.0)

                # 4) Skips when dirty tracked files exist
                def dirty_runner(cmd, **kw):
                    if cmd[1:3] == ["rev-parse", "--abbrev-ref"]:
                        return _cp("main\n")
                    if cmd[1] == "status":
                        return _cp(" M remote_worker.py\n")
                    raise AssertionError(f"should not run {cmd}")

                ts, res = remote_worker.maybe_auto_git_sync(
                    100.0, 120, repo_root=repo, now_ts=250.0, runner=dirty_runner
                )
                self.assertFalse(res["updated"])
                self.assertEqual(res["reason"], "dirty_worktree")

                # 5) Skips when diverged (not ancestor)
                def diverged_runner(cmd, **kw):
                    if cmd[1:3] == ["rev-parse", "--abbrev-ref"]:
                        return _cp("main\n")
                    if cmd[1] == "status":
                        return _cp("")
                    if cmd[1] == "fetch":
                        return _cp("")
                    if cmd[1:3] == ["rev-parse", "HEAD"]:
                        return _cp("1111111aaaaaaa\n")
                    if cmd[1:3] == ["rev-parse", "origin/main"]:
                        return _cp("2222222bbbbbbb\n")
                    if cmd[1] == "merge-base":
                        return _cp("", returncode=1)
                    raise AssertionError(f"should not pull diverged: {cmd}")

                ts, res = remote_worker.maybe_auto_git_sync(
                    100.0, 120, repo_root=repo, now_ts=250.0, runner=diverged_runner
                )
                self.assertFalse(res["updated"])
                self.assertEqual(res["reason"], "diverged")

                # 6) Fast-forward pull succeeds cleanly and reports updated=True
                state = {"head": "aaaaaaa1111111"}

                def ff_runner(cmd, **kw):
                    if cmd[1:3] == ["rev-parse", "--abbrev-ref"]:
                        return _cp("main\n")
                    if cmd[1] == "status":
                        return _cp("")
                    if cmd[1] == "fetch":
                        return _cp("")
                    if cmd[1:3] == ["rev-parse", "HEAD"]:
                        return _cp(state["head"] + "\n")
                    if cmd[1:3] == ["rev-parse", "origin/main"]:
                        return _cp("bbbbbbb2222222\n")
                    if cmd[1] == "merge-base":
                        return _cp("", returncode=0)
                    if cmd[1] == "pull":
                        state["head"] = "bbbbbbb2222222"
                        return _cp("Fast-forward\n")
                    raise AssertionError(f"unexpected {cmd}")

                ts, res = remote_worker.maybe_auto_git_sync(
                    100.0, 120, repo_root=repo, now_ts=250.0, runner=ff_runner
                )
                self.assertTrue(res["updated"])
                self.assertEqual(res["reason"], "updated")
                self.assertEqual(res["old_rev"], "aaaaaaa")
                self.assertEqual(res["new_rev"], "bbbbbbb")
                self.assertEqual(ts, 250.0)


if __name__ == "__main__":
    unittest.main()
