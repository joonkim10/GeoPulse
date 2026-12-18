import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import admin_server


class AdminLogDownloadTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.log_dir = Path(self.temp_dir.name)
        self.log_patch = patch.object(admin_server, "LOG_DIR", self.log_dir)
        self.log_patch.start()
        self.addCleanup(self.log_patch.stop)
        self.addCleanup(self.temp_dir.cleanup)

    def test_manifest_lists_only_allowlisted_pipeline_logs(self):
        (self.log_dir / "geopulse.log").write_text(
            "run completed\n",
            encoding="utf-8",
        )
        (self.log_dir / "geopulse.log.2").write_text(
            "previous run\n",
            encoding="utf-8",
        )
        (self.log_dir / "admin-server.log").write_text(
            "must not be exposed\n",
            encoding="utf-8",
        )

        payload = admin_server._log_files_payload()
        available = [item for item in payload["files"] if item["available"]]

        self.assertEqual(payload["available_count"], 2)
        self.assertTrue(payload["redacted"])
        self.assertEqual(
            {item["filename"] for item in available},
            {"geopulse.log", "geopulse.log.2"},
        )
        self.assertNotIn(
            "admin-server.log",
            {item["filename"] for item in payload["files"]},
        )

    def test_individual_download_redacts_secret_values(self):
        (self.log_dir / "geopulse.log").write_text(
            "OPENAI_API_KEY=sk-live-example-abcdefghijklmnopqrstuvwxyz\n"
            "Bearer eyJhbGciOiJIUzI1NiJ9.secret-value\n"
            "normal log line\n",
            encoding="utf-8",
        )

        entry, content = admin_server._load_log_download("pipeline-current")
        decoded = content.decode("utf-8")

        self.assertEqual(entry["filename"], "geopulse.log")
        self.assertIn("normal log line", decoded)
        self.assertIn("[REDACTED]", decoded)
        self.assertNotIn("sk-live-example", decoded)
        self.assertNotIn("secret-value", decoded)
        with self.assertRaises(FileNotFoundError):
            admin_server._load_log_download("../admin-server.log")

    def test_zip_contains_all_available_redacted_pipeline_logs_and_manifest(self):
        (self.log_dir / "geopulse.log").write_text(
            "current run\nXAI_API_KEY=xai-live-example-abcdefghijklmnopqrstuvwxyz\n",
            encoding="utf-8",
        )
        (self.log_dir / "geopulse.log.1").write_text(
            "previous run\n",
            encoding="utf-8",
        )
        (self.log_dir / "admin-server.log").write_text(
            "not in the export\n",
            encoding="utf-8",
        )

        archive_bytes = admin_server._build_log_archive()
        with ZipFile(io.BytesIO(archive_bytes)) as archive:
            self.assertEqual(
                set(archive.namelist()),
                {"geopulse.log", "geopulse.log.1", "manifest.json"},
            )
            current = archive.read("geopulse.log").decode("utf-8")
            manifest = json.loads(archive.read("manifest.json"))

        self.assertIn("current run", current)
        self.assertIn("[REDACTED]", current)
        self.assertNotIn("xai-live-example", current)
        self.assertTrue(manifest["redacted"])
        self.assertEqual(len(manifest["files"]), 2)

    def test_zip_rejects_missing_and_oversized_logs(self):
        with self.assertRaises(FileNotFoundError):
            admin_server._build_log_archive()

        (self.log_dir / "geopulse.log").write_text(
            "large",
            encoding="utf-8",
        )
        with patch.object(admin_server, "MAX_LOG_FILE_BYTES", 2):
            with self.assertRaises(OverflowError):
                admin_server._build_log_archive()


if __name__ == "__main__":
    unittest.main()
