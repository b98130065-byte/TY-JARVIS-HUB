import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import remote_worker


class TestWorkerLog(unittest.TestCase):
    def test_poll_interval_sec_defaults_to_3600_and_supports_override(self):
        env_clean = {k: v for k, v in os.environ.items() if k != "POLL_INTERVAL_SEC"}
        with patch.dict(os.environ, env_clean, clear=True):
            self.assertEqual(remote_worker.POLL, 3600)
            self.assertEqual(remote_worker.poll_interval_sec(), 3600)
        with patch.dict(os.environ, {"POLL_INTERVAL_SEC": "1800"}):
            self.assertEqual(remote_worker.poll_interval_sec(), 1800)
        with patch.dict(os.environ, {"POLL_INTERVAL_SEC": "invalid"}):
            self.assertEqual(remote_worker.poll_interval_sec(), 3600)

    def test_worker_log_redacts_secrets_and_rotates(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "WORKSPACE" / "worker.log"
            remote_worker.worker_log(
                "poll paused 10s token=sk-secretvalue1234567890",
                log_path=log_path,
                max_bytes=512,
            )
            content = log_path.read_text(encoding="utf-8")
            self.assertIn("poll paused 10s", content)
            self.assertIn("[REDACTED]", content)
            self.assertNotIn("sk-secretvalue1234567890", content)

            # Force rotation when size exceeds max_bytes
            remote_worker.worker_log("x" * 600, log_path=log_path, max_bytes=200)
            remote_worker.worker_log("after-rotate", log_path=log_path, max_bytes=200)
            backup = log_path.with_name("worker.log.1")
            self.assertTrue(backup.is_file())
            self.assertIn("after-rotate", log_path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
