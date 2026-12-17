import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import admin_server


class AdminDownloadTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.raw_dir = Path(self.temp_dir.name)
        self.state_patch = patch.object(
            admin_server,
            "RUN_STATE",
            {"status": "completed"},
        )
        self.raw_patch = patch.object(admin_server, "RAW_DIR", self.raw_dir)
        self.state_patch.start()
        self.raw_patch.start()
        self.addCleanup(self.state_patch.stop)
        self.addCleanup(self.raw_patch.stop)
        self.addCleanup(self.temp_dir.cleanup)

    def test_manifest_marks_existing_and_missing_files(self):
        (self.raw_dir / "news.json").write_text(
            '[{"title":"Test"}]',
            encoding="utf-8",
        )

        payload = admin_server._files_payload()
        records = {item["id"]: item for item in payload["files"]}

        self.assertTrue(records["news"]["available"])
        self.assertTrue(records["news"]["downloadable"])
        self.assertEqual(
            records["news"]["download_url"],
            "/api/admin/files/news/download",
        )
        self.assertFalse(records["entity_enriched_events"]["available"])
        self.assertFalse(records["entity_enriched_events"]["downloadable"])

    def test_manifest_disables_downloads_while_pipeline_runs(self):
        (self.raw_dir / "news.json").write_text("[]", encoding="utf-8")
        admin_server.RUN_STATE["status"] = "running"

        payload = admin_server._files_payload()
        news = next(item for item in payload["files"] if item["id"] == "news")

        self.assertTrue(news["available"])
        self.assertFalse(news["downloadable"])
        self.assertEqual(payload["run"]["status"], "running")

    def test_download_reads_only_valid_allowlisted_json(self):
        expected = [{"event_id": "test-event"}]
        (self.raw_dir / "clustered_events.json").write_text(
            json.dumps(expected),
            encoding="utf-8",
        )

        entry, content = admin_server._load_download_file("clustered_events")

        self.assertEqual(entry["filename"], "clustered_events.json")
        self.assertEqual(json.loads(content), expected)
        with self.assertRaises(FileNotFoundError):
            admin_server._load_download_file("../outside")

    def test_download_rejects_active_run_and_invalid_json(self):
        path = self.raw_dir / "news.json"
        path.write_text("{ incomplete", encoding="utf-8")
        with self.assertRaises(ValueError):
            admin_server._load_download_file("news")

        path.write_text("[]", encoding="utf-8")
        admin_server.RUN_STATE["status"] = "starting"
        with self.assertRaises(RuntimeError):
            admin_server._load_download_file("news")


if __name__ == "__main__":
    unittest.main()
