import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile
from io import BytesIO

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
            handler._admin_auth_failure = lambda *_args: None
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

    def test_run_log_query_filters_across_rotated_files_and_stops_at_next_run(self):
        with tempfile.TemporaryDirectory() as directory:
            log_dir = Path(directory)
            (log_dir / "geopulse.log.1").write_text(
                "before old run\n[RUN] id=older-run\nold output one\n",
                encoding="utf-8",
            )
            (log_dir / "geopulse.log").write_text(
                "old output two\n[RUN] id=newer-run\nnew output\n",
                encoding="utf-8",
            )

            handler = object.__new__(admin_server.AdminHandler)
            handler.path = "/api/admin/logs?run_id=older-run&limit=50"
            handler.headers = {"Authorization": ""}
            handler.response = None
            handler._admin_auth_failure = lambda *_args: None
            handler._send_json = lambda payload, status=200: setattr(
                handler, "response", (status, payload)
            )
            handler._send_error_json = lambda message, status: setattr(
                handler, "response", (status, {"error": message})
            )

            with (
                patch.object(admin_server, "LOG_DIR", log_dir),
                patch.object(admin_server, "PIPELINE_LOG", log_dir / "geopulse.log"),
                patch.object(admin_server, "RUN_STATE", {"id": "newer-run", "status": "completed"}),
                patch.object(admin_server, "RUN_LOCK", threading.Lock()),
            ):
                handler.do_GET()
                archive = admin_server._build_run_log_archive("older-run")

            self.assertEqual(handler.response[0], 200)
            self.assertEqual(handler.response[1]["run_id"], "older-run")
            self.assertIn("old output one", handler.response[1]["lines"])
            self.assertIn("old output two", handler.response[1]["lines"])
            self.assertNotIn("new output", handler.response[1]["lines"])
            with ZipFile(BytesIO(archive)) as zipped:
                text = zipped.read("geopulse-older-run.log").decode("utf-8")
                self.assertIn("old output two", text)
                self.assertNotIn("new output", text)

    def test_run_log_zip_includes_run_scoped_progress_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            log_dir = Path(directory)
            (log_dir / "analysis").mkdir()
            (log_dir / "analysis" / "with-progress.json").write_text(
                '{"run_id":"with-progress","stages":{"location":{"status":"completed"}}}',
                encoding="utf-8",
            )
            with patch.object(admin_server, "LOG_DIR", log_dir):
                archive = admin_server._build_run_log_archive("with-progress")
            with ZipFile(BytesIO(archive)) as zipped:
                self.assertIn("analysis-progress.json", zipped.namelist())
                progress = zipped.read("analysis-progress.json").decode("utf-8")
                self.assertIn('"run_id":"with-progress"', progress)


if __name__ == "__main__":
    unittest.main()
