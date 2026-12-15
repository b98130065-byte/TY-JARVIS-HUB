import datetime as dt
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import remote_worker
import status_reporter


class _Req:
    def __init__(self, fn):
        self._fn = fn
        self.headers = {}

    def execute(self, num_retries=0):
        return self._fn(self.headers)


class FakeTasksResource:
    def __init__(self, store):
        self.store = store
        self.patch_calls = []
        self.insert_calls = []

    def list(self, tasklist, showCompleted=False, showDeleted=False, showHidden=False, maxResults=100, pageToken=None):
        def _run(_headers):
            items = []
            for t in self.store["tasks"].get(tasklist, []):
                if not showCompleted and t.get("status") == "completed":
                    continue
                if not showDeleted and t.get("deleted"):
                    continue
                items.append(dict(t))
            return {"items": items}
        return _Req(_run)

    def get(self, tasklist, task):
        def _run(_headers):
            for t in self.store["tasks"].get(tasklist, []):
                if t["id"] == task:
                    return dict(t)
            raise KeyError(task)
        return _Req(_run)

    def insert(self, tasklist, body):
        def _run(_headers):
            self.store["seq"] += 1
            item = {
                "id": f"task-{self.store['seq']}",
                "etag": f"etag-{self.store['seq']}",
                "status": body.get("status", "needsAction"),
                **body,
            }
            self.store["tasks"].setdefault(tasklist, []).append(item)
            self.insert_calls.append((tasklist, dict(body)))
            return dict(item)
        return _Req(_run)

    def patch(self, tasklist, task, body):
        def _run(headers):
            for t in self.store["tasks"].get(tasklist, []):
                if t["id"] == task:
                    if "If-Match" in headers and t.get("etag"):
                        assert headers["If-Match"] == t["etag"]
                    t.update(body)
                    self.store["seq"] += 1
                    t["etag"] = f"etag-{self.store['seq']}"
                    self.patch_calls.append((tasklist, task, dict(body)))
                    return dict(t)
            raise KeyError(task)
        return _Req(_run)


class FakeTasklistsResource:
    def __init__(self, store):
        self.store = store

    def list(self, maxResults=100, pageToken=None):
        def _run(_headers):
            return {"items": [dict(x) for x in self.store["lists"]]}
        return _Req(_run)

    def insert(self, body):
        def _run(_headers):
            self.store["seq"] += 1
            item = {"id": f"list-{self.store['seq']}", "title": body["title"]}
            self.store["lists"].append(item)
            self.store["tasks"].setdefault(item["id"], [])
            return dict(item)
        return _Req(_run)


class FakeGoogleTasksService:
    def __init__(self, initial_lists=None):
        self.store = {"seq": 0, "lists": [], "tasks": {}}
        for title in (initial_lists or []):
            self.store["seq"] += 1
            lid = f"list-{self.store['seq']}"
            self.store["lists"].append({"id": lid, "title": title})
            self.store["tasks"][lid] = []
        self._lists = FakeTasklistsResource(self.store)
        self._tasks = FakeTasksResource(self.store)

    def tasklists(self):
        return self._lists

    def tasks(self):
        return self._tasks


class TestStatusReporter(unittest.TestCase):
    def test_heartbeat_create_and_in_place_overwrite(self):
        svc = FakeGoogleTasksService(["JARVIS_STATUS"])
        t1 = dt.datetime(2026, 12, 11, 9, 15)
        t2 = dt.datetime(2026, 12, 11, 9, 20)
        t3 = dt.datetime(2026, 12, 11, 9, 21)

        first = status_reporter.send_heartbeat(svc, device_name="PC-01", list_name="JARVIS_STATUS", now=t1)
        self.assertEqual(first["title"], "[HB | PC-01] 🟢 ONLINE (09:15)")
        self.assertEqual(first["status"], "needsAction")

        second = status_reporter.send_heartbeat(svc, device_name="PC-01", list_name="JARVIS_STATUS", now=t2)
        self.assertEqual(second["id"], first["id"])
        self.assertEqual(second["title"], "[HB | PC-01] 🟢 ONLINE (09:20)")

        other = status_reporter.send_heartbeat(svc, device_name="PC-02", list_name="JARVIS_STATUS", now=t3)
        self.assertNotEqual(other["id"], first["id"])
        self.assertEqual(other["title"], "[HB | PC-02] 🟢 ONLINE (09:21)")

        list_id = status_reporter.ensure_status_list(svc, "JARVIS_STATUS")
        all_tasks = svc.store["tasks"][list_id]
        self.assertEqual(len(all_tasks), 2)

    def test_status_list_auto_created_when_missing(self):
        svc = FakeGoogleTasksService([])
        lid1 = status_reporter.ensure_status_list(svc, "JARVIS_STATUS_TEST", create_if_missing=True)
        lid2 = status_reporter.ensure_status_list(svc, "JARVIS_STATUS_TEST", create_if_missing=True)
        self.assertEqual(lid1, lid2)
        self.assertEqual(len(svc.store["lists"]), 1)

    def test_report_status_progress_update_and_done_completes(self):
        svc = FakeGoogleTasksService(["JARVIS_STATUS"])

        r1 = status_reporter.report_status(
            svc, agent="CODEX", task_name="實作雙機看板", pct=30, status="RUNNING", device_name="PC-01"
        )
        self.assertEqual(r1["title"], "[PC-01 | CODEX] 🔄 實作雙機看板 (30%)")
        self.assertEqual(r1["status"], "needsAction")

        r2 = status_reporter.report_status(
            svc, agent="CODEX", task_name="實作雙機看板", pct=75, status="RUNNING", device_name="PC-01"
        )
        self.assertEqual(r2["id"], r1["id"])
        self.assertEqual(r2["title"], "[PC-01 | CODEX] 🔄 實作雙機看板 (75%)")
        self.assertEqual(r2["status"], "needsAction")

        r3 = status_reporter.report_status(
            svc, agent="CODEX", task_name="實作雙機看板", status="DONE", device_name="PC-01"
        )
        self.assertEqual(r3["id"], r1["id"])
        self.assertEqual(r3["title"], "[PC-01 | CODEX] ✅ 實作雙機看板 (100%)")
        self.assertEqual(r3["status"], "completed")

        list_id = status_reporter.ensure_status_list(svc, "JARVIS_STATUS")
        self.assertEqual(len(svc.store["tasks"][list_id]), 1)

    def test_report_notes_redaction_and_length_cap(self):
        svc = FakeGoogleTasksService(["JARVIS_STATUS"])
        with patch.dict(os.environ, {"OPENAI_API_KEY": "sk-secret-value-123456"}):
            res = status_reporter.report_status(
                svc,
                agent="GPT",
                task_name="安全測試",
                pct=50,
                status="RUNNING",
                device_name="PC-01",
                notes="key=sk-secret-value-123456 " + "字" * 3000,
            )
        self.assertNotIn("sk-secret-value-123456", res["notes"])
        self.assertIn("[REDACTED]", res["notes"])
        self.assertLessEqual(len(res["notes"]), status_reporter.NOTE_LIMIT)

    def test_daemon_and_cli_modes(self):
        svc = FakeGoogleTasksService(["JARVIS_STATUS"])
        sleeps = []
        with patch.dict(os.environ, {"ENABLE_TELEGRAM_HUB": "false"}), \
             patch.object(status_reporter, "connect", return_value=svc), \
             patch.object(status_reporter.time, "sleep", side_effect=sleeps.append):
            status_reporter.main(["ping", "--device", "PC-01", "--list", "JARVIS_STATUS"])
            status_reporter.main([
                "report", "--device", "PC-01", "--list", "JARVIS_STATUS",
                "--agent", "ANTIGRAVITY", "--task", "單元測試", "--pct", "100", "--status", "DONE",
            ])
            status_reporter.main([
                "daemon", "--device", "PC-01", "--list", "JARVIS_STATUS",
                "--interval", "12", "--max-cycles", "2",
            ])
        self.assertEqual(sleeps, [12])
        list_id = status_reporter.ensure_status_list(svc, "JARVIS_STATUS")
        titles = [t["title"] for t in svc.store["tasks"][list_id]]
        self.assertEqual(len(titles), 2)
        self.assertTrue(any(t.startswith("[HB | PC-01] 🟢 ONLINE (") for t in titles))
        self.assertTrue(any(t == "[PC-01 | ANTIGRAVITY] ✅ 單元測試 (100%)" for t in titles))


class TestWorkerHeartbeatPidAndCmd(unittest.TestCase):
    def test_maybe_send_heartbeat_interval_gating(self):
        svc = FakeGoogleTasksService(["JARVIS_STATUS"])
        lid, ts, sent = remote_worker.maybe_send_heartbeat(
            svc, None, None, 300, device_name="PC-01", status_list_name="JARVIS_STATUS", now_ts=1000.0
        )
        self.assertTrue(sent)
        self.assertIsNotNone(lid)
        self.assertEqual(ts, 1000.0)

        lid2, ts2, sent2 = remote_worker.maybe_send_heartbeat(
            svc, lid, ts, 300, device_name="PC-01", status_list_name="JARVIS_STATUS", now_ts=1100.0
        )
        self.assertFalse(sent2)
        self.assertEqual(ts2, 1000.0)

        lid3, ts3, sent3 = remote_worker.maybe_send_heartbeat(
            svc, lid2, ts2, 300, device_name="PC-01", status_list_name="JARVIS_STATUS", now_ts=1305.0
        )
        self.assertTrue(sent3)
        self.assertEqual(ts3, 1305.0)
        self.assertEqual(len(svc.store["tasks"][lid3]), 1)

    def test_local_reply_records_pid_for_codex_and_antigravity_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "WORKSPACE"
            fake_exe = Path(tmp) / "fake_agent.exe"
            fake_exe.write_bytes(b"MZ")
            job_p = remote_worker.job_dir("a" * 64, root=root)
            active_file = root / "active_tasks.json"
            observed_snapshots = []

            class FakePopen:
                def __init__(self, cmd, **kwargs):
                    self.cmd = cmd
                    self.pid = 42424 if "exec" in cmd else 53535
                    self.returncode = 0

                def communicate(self, input=None, timeout=None):
                    # Verify active_tasks.json contains the live PID while subprocess is running.
                    snapshot = json.loads(active_file.read_text(encoding="utf-8"))
                    observed_snapshots.append(snapshot)
                    if "--output-last-message" in self.cmd:
                        out_idx = self.cmd.index("--output-last-message") + 1
                        Path(self.cmd[out_idx]).write_text("CODEX OK", encoding="utf-8")
                        return ("", "")
                    return (json.dumps({"response": "AGY OK"}), "")

                def kill(self):
                    self.returncode = -9

            env = {
                "JARVIS_ISOLATION_VERIFIED": "1",
                "JARVIS_EXEC_MODE": "workspace-write",
                "JARVIS_CODEX_EXE": str(fake_exe),
                "JARVIS_AGY_EXE": str(fake_exe),
                "DEVICE_NAME": "PC-01",
            }
            with (
                patch.dict(os.environ, env),
                patch.object(subprocess, "Popen", FakePopen),
                patch.object(remote_worker, "get_default_project_dir", return_value=None),
            ):
                out_codex = remote_worker.local_reply(
                    "CODEX",
                    "建立測試腳本",
                    job_p,
                    task_meta={"task_id": "t-codex", "token": "a" * 64, "title": "CODEX: test"},
                )
                out_agy = remote_worker.local_reply(
                    "ANTIGRAVITY",
                    "規劃任務步驟",
                    job_p,
                    task_meta={"task_id": "t-agy", "token": "a" * 64, "title": "ANTIGRAVITY: test"},
                )

            self.assertEqual(out_codex, "CODEX OK")
            self.assertEqual(out_agy, "AGY OK")
            self.assertEqual(len(observed_snapshots), 2)
            self.assertEqual(observed_snapshots[0]["tasks"][0]["pid"], 42424)
            self.assertEqual(observed_snapshots[0]["tasks"][0]["agent"], "CODEX")
            self.assertEqual(observed_snapshots[0]["tasks"][0]["task_id"], "t-codex")
            self.assertEqual(observed_snapshots[1]["tasks"][0]["pid"], 53535)
            self.assertEqual(observed_snapshots[1]["tasks"][0]["agent"], "ANTIGRAVITY")
            self.assertEqual(observed_snapshots[1]["tasks"][0]["task_id"], "t-agy")

            # Cleaned up after completion
            final_state = json.loads(active_file.read_text(encoding="utf-8"))
            self.assertEqual(final_state["tasks"], [])

    def test_local_reply_cleans_pid_on_timeout_and_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "WORKSPACE"
            fake_exe = Path(tmp) / "fake_agent.exe"
            fake_exe.write_bytes(b"MZ")
            job_p = remote_worker.job_dir("b" * 64, root=root)
            active_file = root / "active_tasks.json"
            killed = []

            class TimeoutPopen:
                def __init__(self, cmd, **kwargs):
                    self.pid = 64646
                    self.returncode = -9
                    self.calls = 0

                def communicate(self, input=None, timeout=None):
                    self.calls += 1
                    if self.calls == 1:
                        snapshot = json.loads(active_file.read_text(encoding="utf-8"))
                        assert snapshot["tasks"][0]["pid"] == 64646
                        raise subprocess.TimeoutExpired(cmd="fake", timeout=100)
                    return ("", "")

                def kill(self):
                    killed.append(self.pid)

            env = {
                "JARVIS_ISOLATION_VERIFIED": "1",
                "JARVIS_EXEC_MODE": "workspace-write",
                "JARVIS_CODEX_EXE": str(fake_exe),
                "DEVICE_NAME": "PC-01",
            }
            with patch.dict(os.environ, env), patch.object(subprocess, "Popen", TimeoutPopen):
                with self.assertRaises(remote_worker.Review):
                    remote_worker.local_reply("CODEX", "超時測試", job_p)

            self.assertEqual(killed, [64646])
            self.assertEqual(remote_worker.load_active_tasks(active_file)["tasks"], [])

    def test_cmd_priority_interception_stop_approve_update_and_device_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "WORKSPACE"
            root.mkdir(parents=True, exist_ok=True)
            active_file = root / "active_tasks.json"
            remote_worker.register_active_task(11111, "CODEX", intent="task-1", path=active_file)
            remote_worker.register_active_task(22222, "ANTIGRAVITY", intent="task-2", path=active_file)

            svc = FakeGoogleTasksService(["JARVIS_INBOX"])
            inbox_id = svc.store["lists"][0]["id"]

            # Place normal task FIRST, followed by CMD tasks to verify CMD priority interception!
            t_normal = svc.tasks().insert(inbox_id, {"title": "GPT: 一般任務", "notes": "原備註"}).execute()
            t_other_pc = svc.tasks().insert(inbox_id, {"title": "[CMD | PC-02 | STOP]", "notes": ""}).execute()
            t_stop_one = svc.tasks().insert(inbox_id, {"title": "[CMD | PC-01 | STOP] 11111", "notes": ""}).execute()
            t_approve = svc.tasks().insert(
                inbox_id, {"title": "[CMD | PC-01 | APPROVE]", "notes": "放行 V0.3 方案"}
            ).execute()
            t_update = svc.tasks().insert(
                inbox_id, {"title": "[CMD | ALL | UPDATE]", "notes": "改用 304 不鏽鋼\n厚度 3mm"}
            ).execute()
            t_stop_all = svc.tasks().insert(inbox_id, {"title": "[CMD | ALL | STOP]", "notes": ""}).execute()

            events = []
            killed_pids = []

            def fake_killer(pid):
                killed_pids.append(pid)
                events.append(("KILL", pid))
                return True, f"killed {pid}"

            def fake_classify(raw):
                events.append(("CLASSIFY", raw))
                return "GPT", raw

            def fake_execute(which, intent, path):
                events.append(("EXECUTE", which))
                return which, "一般任務完成結果"

            db = sqlite3.connect(":memory:")
            remote_worker.schema(db)
            pending = list(remote_worker.pages(svc.tasks().list, tasklist=inbox_id, showCompleted=False))

            cmd_results = remote_worker.poll_inbox(
                db,
                svc.tasks(),
                inbox_id,
                pending,
                device_name="PC-01",
                root=root,
                killer=fake_killer,
                classify=fake_classify,
                execute=fake_execute,
                publish=lambda _db: None,
            )

            # 1) Verify priority order: all KILL events happened BEFORE CLASSIFY/EXECUTE of normal task
            kill_indices = [i for i, e in enumerate(events) if e[0] == "KILL"]
            classify_indices = [i for i, e in enumerate(events) if e[0] == "CLASSIFY"]
            self.assertEqual(killed_pids, [11111, 22222])
            self.assertTrue(kill_indices and classify_indices)
            self.assertLess(max(kill_indices), min(classify_indices))
            self.assertEqual(len(classify_indices), 1)

            # 2) Verify PC-02 CMD was skipped and remains needsAction
            other_task = svc.tasks().get(inbox_id, t_other_pc["id"]).execute()
            self.assertEqual(other_task["status"], "needsAction")
            self.assertTrue(any(r.get("skipped_other_device") and r["target"] == "PC-02" for r in cmd_results))

            # 3) Verify PC-01 and ALL CMDs were marked completed immediately
            for tid in (t_stop_one["id"], t_approve["id"], t_update["id"], t_stop_all["id"]):
                done_task = svc.tasks().get(inbox_id, tid).execute()
                self.assertEqual(done_task["status"], "completed")
                self.assertIn(remote_worker.CMD_RECEIPT_MARKER, done_task["notes"])

            # 4) Verify active_tasks.json is now empty
            self.assertEqual(remote_worker.load_active_tasks(active_file)["tasks"], [])

            # 5) Verify APPROVE wrote approval flag
            self.assertTrue(remote_worker.has_approval("V0.3", root=root))
            ap_data = json.loads((root / "approvals.json").read_text(encoding="utf-8"))
            self.assertEqual(ap_data["approvals"][0]["device"], "PC-01")
            self.assertTrue(ap_data["approvals"][0]["approved"])

            # 6) Verify UPDATE appended constraints to WORKSPACE.md
            ws_md = (root / "WORKSPACE.md").read_text(encoding="utf-8")
            self.assertIn("## [UPDATE]", ws_md)
            self.assertIn("改用 304 不鏽鋼", ws_md)
            self.assertIn("厚度 3mm", ws_md)

            # 7) Verify normal task was also processed and completed normally
            normal_done = svc.tasks().get(inbox_id, t_normal["id"]).execute()
            self.assertEqual(normal_done["status"], "completed")
            self.assertIn(remote_worker.RESULT_MARKER, normal_done["notes"])

    def test_cmd_notes_redaction_and_limit_protection(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": "sk-top-secret-99999999"}):
            notes = remote_worker.cmd_notes_with_receipt(
                "原始內容 " + "A" * 2600,
                "PC-01",
                "UPDATE",
                "含密鑰 sk-top-secret-99999999 的更新",
            )
        self.assertNotIn("sk-top-secret-99999999", notes)
        self.assertIn("[REDACTED]", notes)
        self.assertLessEqual(len(notes), remote_worker.NOTE_LIMIT)

    def test_v02_self_test_compatibility(self):
        remote_worker.self_test()


if __name__ == "__main__":
    unittest.main()
