from pathlib import Path
import tempfile
import unittest

import remote_worker


class TestWorkerLog(unittest.TestCase):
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
