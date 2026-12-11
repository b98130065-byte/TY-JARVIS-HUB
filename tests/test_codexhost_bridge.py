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

import codexhost_bridge
import remote_worker
import status_reporter
from tests.test_status_and_cmd import FakeGoogleTasksService


def _cp(stdout="", stderr="", returncode=0):
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


class TestCodexHostBridge(unittest.TestCase):
    def test_is_codexhost_available_status_and_feature_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_exe = Path(tmp) / "codexhost.exe"
            fake_exe.write_bytes(b"MZ")

            running_runner = lambda cmd, **kw: _cp("Host: running\nWeb: stopped\nAutostart: off\n")
            stopped_runner = lambda cmd, **kw: _cp("Host: stopped\nWeb: stopped\nAutostart: off\n")

            with patch.object(codexhost_bridge, "_probe_console_url", return_value=False):
                with patch.dict(os.environ, {"ENABLE_CODEXHOST_BRIDGE": "true"}):
                    self.assertTrue(
                        codexhost_bridge.is_codexhost_available(exe_path=fake_exe, runner=running_runner)
                    )
                    self.assertFalse(
                        codexhost_bridge.is_codexhost_available(exe_path=fake_exe, runner=stopped_runner)
                    )
                with patch.dict(os.environ, {"ENABLE_CODEXHOST_BRIDGE": "false"}):
                    self.assertFalse(
                        codexhost_bridge.is_codexhost_available(exe_path=fake_exe, runner=running_runner)
                    )

            with patch.object(codexhost_bridge, "_probe_console_url", return_value=True):
                with patch.dict(os.environ, {"ENABLE_CODEXHOST_BRIDGE": "true"}):
                    self.assertTrue(
                        codexhost_bridge.is_codexhost_available(exe_path=fake_exe, runner=stopped_runner)
                    )

    def test_dispatch_to_codexhost_lifecycle_and_status_sync(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_exe = Path(tmp) / "codexhost.exe"
            fake_exe.write_bytes(b"MZ")
            ws = Path(tmp) / "job"
            ws.mkdir()
            calls = []

            def fake_runner(cmd, **kw):
                calls.append((cmd[1:], kw.get("input")))
                sub = cmd[1]
                if sub == "status":
                    return _cp("Host: running\nWeb: running\nAutostart: off\n")
                if sub == "harness":
                    return _cp(json.dumps({"harnesses": [{"id": "codex-main"}]}))
                if sub == "delegate":
                    return _cp(json.dumps({"threadId": "thr-999", "cwd": str(ws)}))
                if sub == "thread" and cmd[2] == "wait":
                    return _cp(json.dumps({"threadId": "thr-999", "result": "多代理重構完成，全部測試通過"}))
                raise AssertionError(f"unexpected command: {cmd}")

            svc = FakeGoogleTasksService(["JARVIS_STATUS"])
            with patch.object(codexhost_bridge, "_probe_console_url", return_value=False), \
                 patch.dict(os.environ, {"ENABLE_CODEXHOST_BRIDGE": "true", "DEVICE_NAME": "PC-01"}):
                result = codexhost_bridge.dispatch_to_codexhost(
                    "重構 API 模組並驗證",
                    ws,
                    exe_path=fake_exe,
                    runner=fake_runner,
                    svc=svc,
                )

            self.assertIn("多代理重構完成", result)
            delegate_call = [c for c in calls if c[0][0] == "delegate"][0]
            self.assertIn("--harness", delegate_call[0])
            self.assertIn("codex-main", delegate_call[0])
            self.assertEqual(delegate_call[1], "重構 API 模組並驗證")

            list_id = status_reporter.ensure_status_list(svc, "JARVIS_STATUS")
            items = svc.store["tasks"][list_id]
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["title"], "[PC-01 | CodexHost] ✅ 重構 API 模組並驗證 (100%)")
            self.assertEqual(items[0]["status"], "completed")

    def test_sync_codexhost_status_formats_running_done_and_offline(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_exe = Path(tmp) / "codexhost.exe"
            fake_exe.write_bytes(b"MZ")
            svc = FakeGoogleTasksService(["JARVIS_STATUS"])

            def running_with_thread(cmd, **kw):
                if cmd[1] == "status":
                    return _cp("Host: running\nWeb: stopped\nAutostart: off\n")
                if cmd[1] == "thread" and cmd[2] == "list":
                    return _cp(json.dumps({
                        "threads": [{"id": "t-1", "title": "跨模組重構", "status": "running", "progress": 65}]
                    }))
                return _cp("")

            def done_thread(cmd, **kw):
                if cmd[1] == "status":
                    return _cp("Host: running\nWeb: stopped\nAutostart: off\n")
                if cmd[1] == "thread" and cmd[2] == "list":
                    return _cp(json.dumps({
                        "threads": [{"id": "t-1", "title": "跨模組重構", "status": "completed"}]
                    }))
                return _cp("")

            def offline_runner(cmd, **kw):
                return _cp("Host: stopped\nWeb: stopped\nAutostart: off\n")

            with patch.object(codexhost_bridge, "_probe_console_url", return_value=False):
                r1 = codexhost_bridge.sync_codexhost_status(
                    svc=svc, device_name="PC-01", exe_path=fake_exe, runner=running_with_thread
                )
                self.assertEqual(r1["title"], "[PC-01 | CodexHost] 🔄 跨模組重構 (65%)")
                self.assertEqual(r1["status"], "needsAction")

                r2 = codexhost_bridge.sync_codexhost_status(
                    svc=svc, device_name="PC-01", exe_path=fake_exe, runner=done_thread
                )
                self.assertEqual(r2["id"], r1["id"])
                self.assertEqual(r2["title"], "[PC-01 | CodexHost] ✅ 跨模組重構 (100%)")
                self.assertEqual(r2["status"], "completed")

                r3 = codexhost_bridge.sync_codexhost_status(
                    svc=svc, device_name="PC-01", exe_path=fake_exe, runner=offline_runner
                )
                self.assertEqual(r3["title"], "[PC-01 | CodexHost] 🛑 服務離線 (0%)")
                self.assertEqual(r3["status"], "needsAction")


class TestWorkerCodexHostRoutingAndFallback(unittest.TestCase):
    def test_codexhost_prefix_routing_and_device_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "WORKSPACE"
            svc = FakeGoogleTasksService(["JARVIS_INBOX"])
            inbox_id = svc.store["lists"][0]["id"]

            t_short = svc.tasks().insert(inbox_id, {"title": "[CodexHost] 整理模組架構", "notes": "備註A"}).execute()
            t_pc01 = svc.tasks().insert(inbox_id, {"title": "[PC-01 | CodexHost] 建立驗證報告", "notes": ""}).execute()
            t_pc02 = svc.tasks().insert(inbox_id, {"title": "[PC-02 | CodexHost] 另一台電腦任務", "notes": ""}).execute()
            t_denied = svc.tasks().insert(inbox_id, {"title": "[CodexHost] 讀取 EMS 密碼", "notes": ""}).execute()

            classify_calls = []
            bridge_calls = []

            def fake_classify(raw):
                classify_calls.append(raw)
                return "GPT", raw

            def fake_dispatch_bridge(prompt, ws):
                bridge_calls.append((prompt, ws))
                return "CodexHost 執行成功"

            db = sqlite3.connect(":memory:")
            self.addCleanup(db.close)
            remote_worker.schema(db)
            pending = list(remote_worker.pages(svc.tasks().list, tasklist=inbox_id, showCompleted=False))

            with patch.object(codexhost_bridge, "dispatch_to_codexhost", side_effect=fake_dispatch_bridge):
                remote_worker.poll_inbox(
                    db,
                    svc.tasks(),
                    inbox_id,
                    pending,
                    device_name="PC-01",
                    root=root,
                    classify=fake_classify,
                    execute=remote_worker.dispatch,
                    publish=lambda _db: None,
                )

            # Explicit CodexHost prefixes must bypass Gemini classifier
            self.assertEqual(classify_calls, [])
            self.assertEqual(len(bridge_calls), 2)
            self.assertIn("整理模組架構", bridge_calls[0][0])
            self.assertIn("建立驗證報告", bridge_calls[1][0])

            # PC-01 & generic [CodexHost] tasks completed with CODEXHOST engine
            done_short = svc.tasks().get(inbox_id, t_short["id"]).execute()
            done_pc01 = svc.tasks().get(inbox_id, t_pc01["id"]).execute()
            self.assertEqual(done_short["status"], "completed")
            self.assertIn("引擎：CODEXHOST", done_short["notes"])
            self.assertEqual(done_pc01["status"], "completed")
            self.assertIn("引擎：CODEXHOST", done_pc01["notes"])

            # PC-02 task untouched for PC-02 to claim
            untouched_pc02 = svc.tasks().get(inbox_id, t_pc02["id"]).execute()
            self.assertEqual(untouched_pc02["status"], "needsAction")

            # Restricted input still blocked to REVIEW by V0.2 guard
            denied_task = svc.tasks().get(inbox_id, t_denied["id"]).execute()
            self.assertEqual(denied_task["status"], "needsAction")
            self.assertEqual(db.execute("SELECT count(*) FROM jobs WHERE state='REVIEW'").fetchone()[0], 1)

    def test_codexhost_unavailable_falls_back_to_codex_then_antigravity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "WORKSPACE"
            job_p = remote_worker.job_dir("c" * 64, root=root)

            # Case 1: CodexHost unavailable -> fallback to local CODEX CLI
            with patch.object(
                codexhost_bridge,
                "dispatch_to_codexhost",
                side_effect=codexhost_bridge.CodexHostUnavailable("service stopped"),
            ), patch.object(remote_worker, "local_reply", return_value="CODEX 備援完成") as mock_local:
                engine, out = remote_worker.dispatch("CODEXHOST", "測試降級", job_p)
            self.assertEqual(engine, "CODEX (CodexHost Fallback)")
            self.assertEqual(out, "CODEX 備援完成")
            mock_local.assert_called_once_with("CODEX", "測試降級", job_p)

            # Case 2: CodexHost unavailable AND Codex CLI unavailable -> fallback to ANTIGRAVITY CLI
            def codex_unavail_agy_ok(which, intent, path, **kw):
                if which == "CODEX":
                    raise remote_worker.Unavailable("codex missing")
                return "ANTIGRAVITY 備援完成"

            with patch.object(
                codexhost_bridge,
                "dispatch_to_codexhost",
                side_effect=codexhost_bridge.CodexHostUnavailable("service stopped"),
            ), patch.object(remote_worker, "local_reply", side_effect=codex_unavail_agy_ok):
                engine2, out2 = remote_worker.dispatch("CODEXHOST", "測試二層降級", job_p)
            self.assertEqual(engine2, "ANTIGRAVITY (CodexHost Fallback)")
            self.assertEqual(out2, "ANTIGRAVITY 備援完成")


if __name__ == "__main__":
    unittest.main()
