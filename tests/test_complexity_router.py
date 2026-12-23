import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

import antigravity_bridge
import complexity_router
import remote_worker


class _FakeTasksApi:
    def __init__(self, task):
        self.task = dict(task)
        self.headers = {}
        self._pending = None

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


class TestComplexityRouter(unittest.TestCase):
    def test_deep_keywords_upgrade_to_deep_tier(self):
        prompts = [
            "請重構模組初始化流程",
            "規劃整體系統架構",
            "建立 3D 夾具模型",
            "產生 autocad 腳本",
            "用 blender 渲染外觀",
            "檢查 SOLIDWORKS 組立件",
            "排查非同步競態錯誤",
            "進行多檔調整",
            "設計新的資料管線",
            "遷移舊版資料庫腳本",
            "優化查詢效能",
        ]
        for text in prompts:
            with self.subTest(prompt=text):
                res = complexity_router.classify_task(text)
                self.assertEqual(res["tier"], "deep")
                self.assertEqual(res["prefix"], "[DEEP]")
                self.assertEqual(res["channel"], "agy_or_codex")
                self.assertEqual(res["litellm_model"], "jarvis-deep")
                self.assertEqual(res["antigravity_model"], "pro")
                self.assertEqual(res["fallback_model"], "jarvis-fast")
                self.assertTrue(res["matched_keywords"])

    def test_routine_tasks_route_to_fast_tier(self):
        prompts = [
            "請讀取 HANDOFF.md 並摘要進度",
            "查詢目前系統狀態與心跳時間",
            "這段 Python 函式在做什麼？",
            "把 README.md 的錯字修正",
        ]
        for text in prompts:
            with self.subTest(prompt=text):
                res = complexity_router.classify_task(text)
                self.assertEqual(res["tier"], "fast")
                self.assertEqual(res["prefix"], "[FAST]")
                self.assertEqual(res["channel"], "agy_or_codex")
                self.assertEqual(res["cli"], "agy")
                self.assertEqual(res["fallback_cli"], "codex")
                self.assertEqual(res["litellm_model"], "jarvis-fast")
                self.assertEqual(res["antigravity_model"], "flash")

    def test_target_files_threshold_and_deduplication(self):
        # 2 unique files (with duplicate entry) -> still fast
        res_fast = complexity_router.classify_task(
            "更新註解文字",
            target_files=["a.py", "b.py", "A.PY"],
        )
        self.assertEqual(res_fast["tier"], "fast")
        self.assertEqual(res_fast["file_count"], 2)

        # >2 unique files -> upgrades to deep
        res_deep = complexity_router.classify_task(
            "更新註解文字",
            target_files=["a.py", "b.py", "c.py"],
        )
        self.assertEqual(res_deep["tier"], "deep")
        self.assertEqual(res_deep["prefix"], "[DEEP]")
        self.assertEqual(res_deep["file_count"], 3)

        # Inferred files from prompt when target_files is None
        res_inferred = complexity_router.classify_task(
            "請幫我同時修正 app.py、worker.py 以及 helper.py 的日期格式"
        )
        self.assertEqual(res_inferred["tier"], "deep")
        self.assertEqual(res_inferred["file_count"], 3)

    def test_routing_rules_and_litellm_config_template(self):
        cfg = complexity_router.load_complexity_rules()
        self.assertTrue(cfg["enabled"])
        self.assertEqual(cfg["max_fast_files"], 2)
        self.assertIn("AutoCAD", cfg["deep_keywords"])
        self.assertEqual(cfg["quota_fallback"]["jarvis-deep"], "jarvis-fast")

        yaml_path = Path(complexity_router.ROOT) / "litellm_config.yaml"
        self.assertTrue(yaml_path.is_file())
        raw_yaml = yaml_path.read_text(encoding="utf-8")
        self.assertIn("jarvis-fast", raw_yaml)
        self.assertIn("gemini/gemini-2.5-flash", raw_yaml)
        self.assertIn("jarvis-deep", raw_yaml)
        self.assertIn("gemini/gemini-2.5-pro", raw_yaml)
        self.assertIn("fallbacks:", raw_yaml)
        self.assertIn("os.environ/GEMINI_API_KEY", raw_yaml)

        ps1_path = Path(complexity_router.ROOT) / "start_litellm.ps1"
        self.assertTrue(ps1_path.is_file())

    def test_worker_dispatch_fast_gemini_cli_and_deep_bridge_with_429_downgrade(self):
        with tempfile.TemporaryDirectory() as tmp:
            work_root = Path(tmp) / "WORKSPACE"
            job_p = remote_worker.job_dir("f" * 64, root=work_root)
            fake_gemini = Path(tmp) / "gemini.cmd"
            fake_gemini.write_text("@echo off\n", encoding="ascii")

            captured_cmd = {}

            class FakeGeminiPopen:
                def __init__(self, cmd, **kwargs):
                    captured_cmd["cmd"] = list(cmd)
                    self.pid = 61234
                    self.returncode = 0

                def communicate(self, input=None, timeout=None):
                    return ("HANDOFF 摘要完成", "")

            # 1) Fast task routes to Antigravity bridge with model='flash' (bypasses deprecated gemini CLI)
            fast_models = []

            def fake_fast_bridge(**kwargs):
                fast_models.append(kwargs.get("model"))
                return "HANDOFF 摘要完成"

            with patch.dict(
                os.environ,
                {
                    "JARVIS_ISOLATION_VERIFIED": "1",
                    "ENABLE_ANTIGRAVITY_BRIDGE": "true",
                    "JARVIS_GEMINI_EXE": str(fake_gemini),
                    "ENABLE_COMPLEXITY_ROUTER": "true",
                    "DEFAULT_PROJECT_DIR": "",
                },
            ), patch.object(
                antigravity_bridge, "is_antigravity_bridge_available", return_value=True
            ), patch.object(
                antigravity_bridge, "dispatch_to_antigravity_conversation", side_effect=fake_fast_bridge
            ):
                engine, out = remote_worker.dispatch("ANTIGRAVITY", "請讀取 HANDOFF.md", job_p)

            self.assertEqual(engine, "ANTIGRAVITY")
            self.assertEqual(out, "HANDOFF 摘要完成")
            self.assertEqual(fast_models, ["flash"])

            # 2) Deep task uses Antigravity bridge with model='pro' and downgrades to 'flash' on 429
            bridge_models = []

            def fake_bridge_dispatch(**kwargs):
                bridge_models.append(kwargs.get("model"))
                if kwargs.get("model") == "pro":
                    raise antigravity_bridge.AntigravityBridgeError("HTTP 429 quota exceeded")
                return "降級後完成 3D 分析"

            meta = {"task_id": "t-deep", "token": "f" * 64, "title": "3D 結構設計", "photo_paths": []}
            tok = remote_worker._CURRENT_TASK_META.set(meta)
            try:
                with patch.dict(
                    os.environ,
                    {
                        "JARVIS_ISOLATION_VERIFIED": "1",
                        "ENABLE_ANTIGRAVITY_BRIDGE": "true",
                        "ENABLE_COMPLEXITY_ROUTER": "true",
                        "JARVIS_GEMINI_EXE": str(fake_gemini),
                        "DEFAULT_PROJECT_DIR": "",
                    },
                ), patch.object(
                    antigravity_bridge, "is_antigravity_bridge_available", return_value=True
                ), patch.object(
                    antigravity_bridge, "dispatch_to_antigravity_conversation", side_effect=fake_bridge_dispatch
                ):
                    engine2, out2 = remote_worker.dispatch("ANTIGRAVITY", "請進行 3D 支架架構設計", job_p)
            finally:
                remote_worker._CURRENT_TASK_META.reset(tok)

            self.assertEqual(engine2, "ANTIGRAVITY")
            self.assertEqual(out2, "降級後完成 3D 分析")
            self.assertEqual(bridge_models, ["pro", "flash"])
            self.assertTrue(meta["complexity"]["downgraded"])
            self.assertEqual(meta["tier_prefix"], "[FAST]")

    def test_process_prefixes_fast_and_deep_in_notes_and_telegram(self):
        with tempfile.TemporaryDirectory() as tmp:
            work_root = Path(tmp) / "WORKSPACE"
            work_root.mkdir(parents=True, exist_ok=True)
            db = sqlite3.connect(":memory:")
            self.addCleanup(db.close)
            remote_worker.schema(db)

            cases = [
                ("fast-1", "[PC-01 | Antigravity] 讀取 HANDOFF.md 進度", "[FAST]"),
                ("deep-1", "[PC-01 | Antigravity] 重構 3D AutoCAD 模組架構", "[DEEP]"),
            ]
            for task_id, title, expected_prefix in cases:
                task = {
                    "id": task_id,
                    "title": title,
                    "notes": "來源：測試",
                    "status": "needsAction",
                    "etag": f"etag-{task_id}",
                }
                api = _FakeTasksApi(task)
                notifications = []
                with patch.dict(os.environ, {"ENABLE_COMPLEXITY_ROUTER": "true", "FAST_EXPLICIT_PREFIX": "1"}):
                    remote_worker.process(
                        db,
                        api,
                        "inbox-1",
                        task,
                        classify=remote_worker.route,
                        execute=lambda w, i, p: (w, "任務已完成"),
                        publish=lambda _db: None,
                        root=work_root,
                        device_name="PC-01",
                        telegram_notifier=lambda **kw: notifications.append(kw),
                    )
                self.assertIn(f"{expected_prefix} 任務已完成", api.task["notes"])
                self.assertEqual(len(notifications), 1)
                self.assertEqual(notifications[0]["agent"], "ANTIGRAVITY")
                self.assertTrue(notifications[0]["notes"].startswith(expected_prefix))

    def test_litellm_api_answer_429_downgrade_and_loopback_guard(self):
        with patch.dict(
            os.environ,
            {
                "ENABLE_LITELLM_ROUTER": "true",
                "LITELLM_BASE_URL": "https://evil.example.com",
            },
        ):
            with self.assertRaises(remote_worker.Review):
                remote_worker.api_answer("測試")

        called_models = []

        class FakeCompletions:
            def create(self, **kwargs):
                called_models.append(kwargs["model"])
                if kwargs["model"] == "jarvis-deep":
                    raise RuntimeError("Error code: 429 - RESOURCE_EXHAUSTED")
                msg = Mock(content="LiteLLM 降級回覆")
                return Mock(choices=[Mock(message=msg)])

        class FakeOpenAI:
            def __init__(self, **kwargs):
                self.chat = Mock(completions=FakeCompletions())

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        meta = {}
        tok = remote_worker._CURRENT_TASK_META.set(meta)
        try:
            with patch.dict(
                os.environ,
                {
                    "ENABLE_LITELLM_ROUTER": "true",
                    "LITELLM_BASE_URL": "http://127.0.0.1:4000",
                    "ENABLE_COMPLEXITY_ROUTER": "true",
                },
            ), patch("openai.OpenAI", FakeOpenAI):
                out = remote_worker.api_answer("請重構整個系統架構")
        finally:
            remote_worker._CURRENT_TASK_META.reset(tok)

        self.assertEqual(out, "LiteLLM 降級回覆")
        self.assertEqual(called_models, ["jarvis-deep", "jarvis-fast"])
        self.assertTrue(meta["complexity"]["downgraded"])
        self.assertEqual(meta["tier_prefix"], "[FAST]")


if __name__ == "__main__":
    unittest.main()
