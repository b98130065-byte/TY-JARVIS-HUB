import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import antigravity_bridge
import remote_worker
import status_reporter


class _FakeHttpResponse:
    def __init__(self, payload, status=200):
        self.status = status
        self._bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self):
        return self._bytes

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class TestAntigravityBridgeAndCliResolution(unittest.TestCase):
    def test_session_config_loopback_validation_and_redaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            bridge_file = Path(tmp) / "antigravity_bridge.json"
            with self.assertRaises(antigravity_bridge.AntigravityBridgeError):
                antigravity_bridge.save_session_config(
                    ls_address="example.com:8080",
                    csrf_token="tok-secret-123456",
                    bridge_file=bridge_file,
                )

            saved = antigravity_bridge.save_session_config(
                ls_address="localhost:57289",
                csrf_token="tok-secret-123456",
                project_id="proj-bipv-01",
                model="pro",
                bridge_file=bridge_file,
            )
            self.assertEqual(saved["ls_address"], "localhost:57289")
            self.assertNotIn("csrf_token", saved)

            with patch.dict(
                os.environ,
                {
                    "ANTIGRAVITY_LS_ADDRESS": "localhost:9999",
                    "ANTIGRAVITY_CSRF_TOKEN": "ambient-secret-token",
                    "JARVIS_ANTIGRAVITY_LS_ADDRESS": "",
                    "JARVIS_ANTIGRAVITY_CSRF_TOKEN": "",
                },
            ):
                # Worker mode (allow_ambient_env=False) ignores ambient IDE env and reads the bridge file
                cfg = antigravity_bridge.load_session_config(bridge_file=bridge_file, allow_ambient_env=False)
                self.assertEqual(cfg["ls_address"], "localhost:57289")
                self.assertEqual(cfg["csrf_token"], "tok-secret-123456")
                self.assertEqual(cfg["project_id"], "proj-bipv-01")
                self.assertEqual(cfg["model"], "pro")

                # Secret redaction covers ANTIGRAVITY_CSRF_TOKEN in both modules
                self.assertNotIn("ambient-secret-token", remote_worker.clean("err ambient-secret-token"))
                self.assertNotIn("ambient-secret-token", status_reporter.clean("err ambient-secret-token"))

    def test_dispatch_to_antigravity_conversation_polls_and_reads_full_transcript(self):
        with tempfile.TemporaryDirectory() as tmp:
            work_root = Path(tmp) / "WORKSPACE"
            brain_dir = Path(tmp) / "brain"
            conv_id = "conv-sidebar-1234"
            antigravity_bridge.save_session_config(
                ls_address="127.0.0.1:57289",
                csrf_token="csrf-demo-98765",
                project_id="proj-bipv-01",
                model="flash",
                brain_dir=str(brain_dir),
                work_root=work_root,
            )

            calls = []
            poll_count = {"n": 0}

            def fake_opener(req, timeout=None):
                body = json.loads(req.data.decode("utf-8"))
                method = req.full_url.rsplit("/", 1)[-1]
                calls.append((method, body, dict(req.header_items())))
                if method == "ListConversations":
                    return _FakeHttpResponse({"conversations": []})
                if method == "CreateConversation":
                    return _FakeHttpResponse({
                        "conversation": {
                            "id": conv_id,
                            "state": {"runState": "RUN_STATE_RUNNING", "summary": "處理中"},
                        }
                    })
                if method == "GetConversation":
                    poll_count["n"] += 1
                    if poll_count["n"] == 1:
                        return _FakeHttpResponse({
                            "id": conv_id,
                            "state": {"runState": "RUN_STATE_RUNNING", "summary": "分析中"},
                        })
                    # Write compact + full transcript to test truncated_fields resolution
                    logs_dir = brain_dir / conv_id / ".system_generated" / "logs"
                    logs_dir.mkdir(parents=True, exist_ok=True)
                    compact_entry = {
                        "step_index": 5,
                        "type": "PLANNER_RESPONSE",
                        "content": "截斷版本...",
                        "truncated_fields": ["content"],
                    }
                    full_entry = {
                        "step_index": 5,
                        "type": "PLANNER_RESPONSE",
                        "content": "已完成 BIPV 600x600 壁磚檢查，所有尺寸與 csrf-demo-98765 已驗證。",
                    }
                    (logs_dir / "transcript.jsonl").write_text(
                        json.dumps(compact_entry, ensure_ascii=False) + "\n",
                        encoding="utf-8",
                    )
                    (logs_dir / "transcript_full.jsonl").write_text(
                        json.dumps(full_entry, ensure_ascii=False) + "\n",
                        encoding="utf-8",
                    )
                    return _FakeHttpResponse({
                        "id": conv_id,
                        "state": {"runState": "RUN_STATE_IDLE", "summary": "已完成"},
                    })
                raise AssertionError(f"unexpected method: {method}")

            started = []
            finished = []
            with patch.dict(os.environ, {"ENABLE_ANTIGRAVITY_BRIDGE": "true"}):
                result = antigravity_bridge.dispatch_to_antigravity_conversation(
                    task_prompt="請回報 01 剛剛執行的任務",
                    title="[PC-01 | Antigravity] 01剛剛執行的任務回報",
                    device_name="PC-01",
                    work_root=work_root,
                    opener=fake_opener,
                    sleep_fn=lambda _: None,
                    poll_interval_sec=0.05,
                    on_conversation_started=started.append,
                    on_conversation_finished=finished.append,
                )

            self.assertEqual(started, [conv_id])
            self.assertEqual(finished, [conv_id])
            self.assertIn("【Antigravity 對話】[TY-JARVIS] 01剛剛執行的任務回報 (ID: conv-sid)", result)
            self.assertIn("已完成 BIPV 600x600 壁磚檢查", result)
            self.assertNotIn("csrf-demo-98765", result)
            self.assertIn("[REDACTED]", result)

            create_call = [c for c in calls if c[0] == "CreateConversation"][0]
            self.assertEqual(create_call[1]["projectId"], "proj-bipv-01")
            self.assertEqual(create_call[1]["tags"], ["ty-jarvis", "pc-01"])

    def test_worker_dispatch_prefers_antigravity_bridge_and_respects_fallback_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            work_root = Path(tmp) / "WORKSPACE"
            job_path = remote_worker.job_dir("e" * 64, root=work_root)
            project_dir = Path(tmp) / "BIPV_Wall_600x600"
            project_dir.mkdir(parents=True, exist_ok=True)
            (work_root / "WORKSPACE.md").write_text(
                remote_worker.WORKSPACE_MD_HEADER + "\n- 不可修改正式圖面\n",
                encoding="utf-8",
            )

            captured = {}

            def fake_bridge_dispatch(**kwargs):
                captured.update(kwargs)
                if kwargs.get("on_conversation_started"):
                    kwargs["on_conversation_started"]("conv-live-001")
                # Simulate preview image created inside project_dir
                (project_dir / "render_preview.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
                if kwargs.get("on_conversation_finished"):
                    kwargs["on_conversation_finished"]("conv-live-001")
                return "【Antigravity 對話】[TY-JARVIS] 測試 (ID: conv-liv)\n\n完成"

            meta = {"task_id": "t-1", "token": "e" * 64, "title": "[PC-01 | Antigravity] 繪製夾具", "photo_paths": []}
            tok = remote_worker._CURRENT_TASK_META.set(meta)
            try:
                with patch.dict(
                    os.environ,
                    {
                        "JARVIS_ISOLATION_VERIFIED": "1",
                        "ENABLE_ANTIGRAVITY_BRIDGE": "true",
                        "DEFAULT_PROJECT_DIR": str(project_dir),
                        "JARVIS_AGY_TO_CODEX": "0",
                    },
                ), patch.object(
                    antigravity_bridge, "is_antigravity_bridge_available", return_value=True
                ), patch.object(
                    antigravity_bridge, "dispatch_to_antigravity_conversation", side_effect=fake_bridge_dispatch
                ):
                    engine, out = remote_worker.dispatch("ANTIGRAVITY", "請繪製夾具預覽圖", job_path)
            finally:
                remote_worker._CURRENT_TASK_META.reset(tok)

            self.assertEqual(engine, "ANTIGRAVITY")
            self.assertIn("【Antigravity 對話】", out)
            self.assertIn("不可修改正式圖面", captured["task_prompt"])
            self.assertIn("AGENTS.md", captured["task_prompt"])
            self.assertEqual(len(meta["photo_paths"]), 1)
            self.assertTrue(meta["photo_paths"][0].endswith("render_preview.png"))

            # When bridge is unavailable, JARVIS_AGY_EXE="" and JARVIS_AGY_TO_CODEX=0 -> must NOT fall back to Codex
            with patch.dict(
                os.environ,
                {
                    "JARVIS_ISOLATION_VERIFIED": "1",
                    "ENABLE_ANTIGRAVITY_BRIDGE": "true",
                    "JARVIS_AGY_EXE": "",
                    "JARVIS_AGY_TO_CODEX": "0",
                },
            ), patch.object(
                antigravity_bridge, "is_antigravity_bridge_available", return_value=False
            ):
                with self.assertRaises(remote_worker.Unavailable):
                    remote_worker.dispatch("ANTIGRAVITY", "不該退回 Codex", job_path)

    def test_codex_sandbox_bin_auto_repair_and_cli_discovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            broken_dir = root / ".codex" / ".sandbox-bin"
            broken_dir.mkdir(parents=True)
            broken_codex = broken_dir / "codex.exe"
            broken_codex.write_text("stub", encoding="ascii")

            appdata = root / "AppData" / "Roaming"
            vendor_bin = (
                appdata
                / "npm"
                / "node_modules"
                / "@openai"
                / "codex"
                / "node_modules"
                / "@openai"
                / "codex-win32-x64"
                / "vendor"
                / "x86_64-pc-windows-msvc"
                / "bin"
            )
            vendor_bin.mkdir(parents=True)
            vendor_codex = vendor_bin / "codex.exe"
            vendor_codex.write_text("real", encoding="ascii")
            (vendor_bin / "codex-code-mode-host.exe").write_text("host", encoding="ascii")

            localapp = root / "AppData" / "Local"
            agy_bin = localapp / "agy" / "bin"
            agy_bin.mkdir(parents=True)
            agy_exe = agy_bin / "agy.exe"
            agy_exe.write_text("agy", encoding="ascii")

            # 1) Configured .sandbox-bin\codex.exe missing codex-code-mode-host.exe auto-repairs to vendor binary
            with patch.dict(
                os.environ,
                {
                    "JARVIS_CODEX_EXE": str(broken_codex),
                    "APPDATA": str(appdata),
                },
            ):
                resolved = remote_worker._resolve_cli_exe("CODEX")
                self.assertEqual(Path(resolved), vendor_codex.resolve())

            # 2) Unset env vars auto-discover vendor codex.exe and installed agy.exe
            env_clean = dict(os.environ)
            env_clean.pop("JARVIS_CODEX_EXE", None)
            env_clean.pop("JARVIS_AGY_EXE", None)
            env_clean["APPDATA"] = str(appdata)
            env_clean["LOCALAPPDATA"] = str(localapp)
            with patch.dict(os.environ, env_clean, clear=True):
                self.assertEqual(Path(remote_worker._resolve_cli_exe("CODEX")), vendor_codex.resolve())
                self.assertEqual(Path(remote_worker._resolve_cli_exe("ANTIGRAVITY")), agy_exe.resolve())

            # 3) Explicitly empty JARVIS_AGY_EXE="" still raises Unavailable (preserves test isolation)
            with patch.dict(os.environ, {"JARVIS_AGY_EXE": "", "LOCALAPPDATA": str(localapp)}):
                with self.assertRaises(remote_worker.Unavailable):
                    remote_worker._resolve_cli_exe("ANTIGRAVITY")


if __name__ == "__main__":
    unittest.main()
