import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import admin_server


class AdminRunLogsTests(unittest.TestCase):
    def test_overview_log_endpoint_returns_only_the_current_run(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            log_dir = root / "data" / "logs"
            log_dir.mkdir(parents=True)
            log_path = log_dir / "geopulse.log"
            log_path.write_text(
                "\n".join(
                    [
                        "=== GeoPulse pipeline started ===",
                        "[RUN] id=older-run",
                        "old pipeline output",
                        "=== GeoPulse pipeline started ===",
                        "[RUN] id=current-run",
                        "new pipeline output",
                    ]
                ),
                encoding="utf-8",
            )

            handler = object.__new__(admin_server.AdminHandler)
            handler.path = "/api/admin/logs?limit=200"
            handler.headers = {"Authorization": ""}
            handler.response = None
            handler._admin_auth_failure = lambda _header: None
            handler._send_json = lambda payload, status=200: setattr(
                handler, "response", (status, payload)
            )
            handler._send_error_json = lambda message, status: setattr(
                handler, "response", (status, {"error": message})
            )

            with (
                patch.object(admin_server, "ROOT_DIR", root),
                patch.object(admin_server, "PIPELINE_LOG", log_path),
                patch.object(
                    admin_server, "RUN_STATE", {"id": "current-run"}
                ),
                patch.object(admin_server, "RUN_LOCK", threading.Lock()),
            ):
                handler.do_GET()

        self.assertEqual(handler.response[0], 200)
        lines = handler.response[1]["lines"]
        self.assertIn("new pipeline output", lines)
        self.assertNotIn("old pipeline output", lines)

    def test_run_tail_returns_empty_until_its_marker_is_written(self):
        with tempfile.TemporaryDirectory() as directory:
            log_path = Path(directory) / "geopulse.log"
            log_path.write_text(
                "[RUN] id=previous-run\nprevious output\n", encoding="utf-8"
            )

            self.assertEqual(
                admin_server._read_run_tail(log_path, 200, "new-run"),
                [],
            )


if __name__ == "__main__":
    unittest.main()
