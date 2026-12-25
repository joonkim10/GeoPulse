import json
import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile
from io import BytesIO

import admin_server


class AdminDownloadTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.raw_dir = Path(self.temp_dir.name) / "raw"
        self.runs_dir = Path(self.temp_dir.name) / "runs"
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.state_patch = patch.object(
            admin_server,
            "RUN_STATE",
            {"status": "completed"},
        )
        self.raw_patch = patch.object(admin_server, "RAW_DIR", self.raw_dir)
        self.runs_patch = patch.object(admin_server, "RUNS_DIR", self.runs_dir)
        self.state_patch.start()
        self.raw_patch.start()
        self.runs_patch.start()
        self.addCleanup(self.state_patch.stop)
        self.addCleanup(self.raw_patch.stop)
        self.addCleanup(self.runs_patch.stop)
        self.addCleanup(self.temp_dir.cleanup)

    def test_manifest_marks_existing_and_missing_files(self):
        (self.raw_dir / "news.json").write_text(
            '[{"title":"Test"}]',
            encoding="utf-8",
        )
        map_payload = {
            "run_id": "map-test",
            "schema_version": 1,
            "statistics": {"map_eligible_events": 0},
            "events": [],
        }
        (self.raw_dir / "map_display_events.json").write_text(
            json.dumps(map_payload),
            encoding="utf-8",
        )
        stock_payload = [{
            "run_id": "stock-test",
            "event_id": "event-1",
            "related_stocks": [],
        }]
        (self.raw_dir / "event_stock_relations.json").write_text(
            json.dumps(stock_payload),
            encoding="utf-8",
        )
        stock_audit = {
            "schema_version": 1,
            "run_id": "stock-test",
            "enabled": True,
            "statistics": {"api_calls": 0},
            "events": [],
        }
        (self.raw_dir / "stock_extraction_audit.json").write_text(
            json.dumps(stock_audit),
            encoding="utf-8",
        )
        stock_prices = {
            "run_id": "stock-test",
            "schema_version": 1,
            "provider": "yfinance",
            "stocks": [],
        }
        (self.raw_dir / "stock_price_history.json").write_text(
            json.dumps(stock_prices),
            encoding="utf-8",
        )

        payload = admin_server._files_payload()
        records = {item["id"]: item for item in payload["files"]}

        self.assertTrue(records["news"]["available"])
        self.assertTrue(records["news"]["downloadable"])
        self.assertTrue(records["news"]["viewable"])
        self.assertEqual(
            records["news"]["download_url"],
            "/api/admin/files/news/download",
        )
        self.assertFalse(records["entity_enriched_events"]["available"])
        self.assertFalse(records["entity_enriched_events"]["downloadable"])
        self.assertFalse(records["entity_enriched_events"]["viewable"])
        self.assertTrue(records["map_display_events"]["available"])
        self.assertTrue(records["event_stock_relations"]["downloadable"])
        self.assertTrue(records["stock_extraction_audit"]["available"])
        self.assertTrue(records["stock_price_history"]["downloadable"])

    def test_manifest_disables_downloads_while_pipeline_runs(self):
        (self.raw_dir / "news.json").write_text("[]", encoding="utf-8")
        admin_server.RUN_STATE["status"] = "running"

        payload = admin_server._files_payload()
        news = next(item for item in payload["files"] if item["id"] == "news")

        self.assertTrue(news["available"])
        self.assertFalse(news["downloadable"])
        self.assertFalse(news["viewable"])
        self.assertEqual(payload["run"]["status"], "running")

    def test_preview_returns_parsed_json_only_for_allowlisted_ids(self):
        expected = [{"event_id": "preview-event", "title": "Readable"}]
        (self.raw_dir / "news.json").write_text(
            json.dumps(expected),
            encoding="utf-8",
        )

        preview = admin_server._load_json_preview("news")

        self.assertEqual(preview["filename"], "news.json")
        self.assertEqual(preview["content"], expected)
        with self.assertRaises(FileNotFoundError):
            admin_server._load_json_preview("../outside")

    def test_preview_rejects_active_run_invalid_json_and_oversized_files(self):
        path = self.raw_dir / "news.json"
        path.write_text("[]", encoding="utf-8")
        admin_server.RUN_STATE["status"] = "running"
        with self.assertRaises(RuntimeError):
            admin_server._load_json_preview("news")

        admin_server.RUN_STATE["status"] = "completed"
        path.write_text("{ incomplete", encoding="utf-8")
        with self.assertRaises(ValueError):
            admin_server._load_json_preview("news")

        path.write_text('["too large"]', encoding="utf-8")
        with patch.object(admin_server, "MAX_JSON_PREVIEW_BYTES", 2):
            manifest = admin_server._files_payload()
            news = next(item for item in manifest["files"] if item["id"] == "news")
            self.assertFalse(news["viewable"])
            with self.assertRaises(OverflowError):
                admin_server._load_json_preview("news")

    def test_download_reads_only_valid_allowlisted_json(self):
        expected = [{"event_id": "test-event"}]
        (self.raw_dir / "clustered_events.json").write_text(
            json.dumps(expected),
            encoding="utf-8",
        )
        map_payload = {"run_id": "map-test", "events": []}
        (self.raw_dir / "map_display_events.json").write_text(
            json.dumps(map_payload),
            encoding="utf-8",
        )

        entry, content = admin_server._load_download_file("clustered_events")

        self.assertEqual(entry["filename"], "clustered_events.json")
        self.assertEqual(json.loads(content), expected)
        map_entry, map_content = admin_server._load_download_file("map_display_events")
        self.assertEqual(map_entry["filename"], "map_display_events.json")
        self.assertEqual(json.loads(map_content), map_payload)
        stocks = [{
            "run_id": "stock-test",
            "event_id": "event-1",
            "related_stocks": [],
        }]
        (self.raw_dir / "event_stock_relations.json").write_text(
            json.dumps(stocks),
            encoding="utf-8",
        )
        stock_entry, stock_content = admin_server._load_download_file(
            "event_stock_relations"
        )
        self.assertEqual(stock_entry["filename"], "event_stock_relations.json")
        self.assertEqual(json.loads(stock_content), stocks)
        prices = {
            "run_id": "stock-test",
            "schema_version": 1,
            "provider": "yfinance",
            "stocks": [],
        }
        (self.raw_dir / "stock_price_history.json").write_text(
            json.dumps(prices), encoding="utf-8"
        )
        prices_entry, prices_content = admin_server._load_download_file(
            "stock_price_history"
        )
        self.assertEqual(prices_entry["filename"], "stock_price_history.json")
        self.assertEqual(json.loads(prices_content), prices)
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

    def test_json_zip_contains_available_catalog_outputs_and_snapshot_manifest(self):
        expected_news = [{"title": "Current-run news"}]
        expected_events = [{"event_id": "event-1"}]
        expected_stocks = [{
            "run_id": "run-zip",
            "event_id": "event-1",
            "related_stocks": [],
        }]
        expected_prices = {
            "run_id": "run-zip",
            "schema_version": 1,
            "provider": "yfinance",
            "window": {"sessions": 5},
            "statistics": {"unique_tickers": 0},
            "stocks": [],
        }
        expected_map = {
            "run_id": "run-zip",
            "schema_version": 1,
            "events": [{
                "event_id": "event-1",
                "title_ko": "사건 제목",
                "description_ko": "한국어 사건 설명입니다.",
            }],
        }
        (self.raw_dir / "news.json").write_text(
            json.dumps(expected_news),
            encoding="utf-8",
        )
        (self.raw_dir / "clustered_events.json").write_text(
            json.dumps(expected_events),
            encoding="utf-8",
        )
        (self.raw_dir / "event_stock_relations.json").write_text(
            json.dumps(expected_stocks),
            encoding="utf-8",
        )
        (self.raw_dir / "stock_price_history.json").write_text(
            json.dumps(expected_prices),
            encoding="utf-8",
        )
        (self.raw_dir / "map_display_events.json").write_text(
            json.dumps(expected_map, ensure_ascii=False),
            encoding="utf-8",
        )
        # Internal approval state is deliberately outside the export allowlist.
        (self.raw_dir.parent / "review_approvals.json").write_text(
            '{"private":true}',
            encoding="utf-8",
        )

        archive_bytes, manifest = admin_server._build_json_archive()

        with ZipFile(BytesIO(archive_bytes)) as archive:
            names = set(archive.namelist())
            self.assertEqual(
                names,
                {
                    "news.json",
                    "clustered_events.json",
                    "event_stock_relations.json",
                    "stock_price_history.json",
                    "map_display_events.json",
                    "manifest.json",
                },
            )
            self.assertEqual(
                json.loads(archive.read("news.json")),
                expected_news,
            )
            self.assertEqual(
                json.loads(archive.read("clustered_events.json")),
                expected_events,
            )
            self.assertEqual(
                json.loads(archive.read("event_stock_relations.json")),
                expected_stocks,
            )
            self.assertEqual(
                json.loads(archive.read("stock_price_history.json")),
                expected_prices,
            )
            self.assertEqual(
                json.loads(archive.read("map_display_events.json")),
                expected_map,
            )
            zipped_manifest = json.loads(archive.read("manifest.json"))

        self.assertEqual(manifest["snapshot_id"], "latest-available")
        self.assertEqual(len(manifest["files"]), 5)
        self.assertEqual(zipped_manifest["files"], manifest["files"])

    def test_json_zip_rejects_active_runs_invalid_json_and_empty_catalog(self):
        (self.raw_dir / "news.json").write_text("[]", encoding="utf-8")
        admin_server.RUN_STATE["status"] = "running"
        with self.assertRaises(RuntimeError):
            admin_server._build_json_archive()

        admin_server.RUN_STATE["status"] = "completed"
        (self.raw_dir / "news.json").write_text("{ broken", encoding="utf-8")
        with self.assertRaises(ValueError):
            admin_server._build_json_archive()

        (self.raw_dir / "news.json").write_text("[]", encoding="utf-8")
        admin_server.RUN_STATE["status"] = "interrupted"
        with self.assertRaises(RuntimeError):
            admin_server._build_json_archive()

        admin_server.RUN_STATE["status"] = "completed"
        (self.raw_dir / "news.json").unlink()
        with self.assertRaises(FileNotFoundError):
            admin_server._build_json_archive()

    def _write_published_run(self, run_id, articles):
        run_dir = self.runs_dir / run_id
        run_dir.mkdir(parents=True)
        content = json.dumps(articles).encode("utf-8")
        (run_dir / "news.json").write_bytes(content)
        manifest = {
            "schema_version": 1,
            "run_id": run_id,
            "integrity_verified": True,
            "files": [{
                "filename": "news.json",
                "run_id": run_id,
                "size_bytes": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
                "record_count": len(articles),
            }],
        }
        (run_dir / "manifest.json").write_text(
            json.dumps(manifest), encoding="utf-8"
        )

    def test_run_id_selects_only_that_published_run_for_listing_preview_and_zip(self):
        self._write_published_run("run-older", [{"title": "Older execution"}])
        self._write_published_run("run-newer", [{"title": "Newer execution"}])

        listing = admin_server._files_payload(run_id="run-older")
        news = next(item for item in listing["files"] if item["id"] == "news")
        entry, content = admin_server._load_download_file("news", run_id="run-older")
        preview = admin_server._load_json_preview("news", run_id="run-older")
        archive_bytes, manifest = admin_server._build_json_archive(run_id="run-older")

        self.assertEqual(listing["selected_run_id"], "run-older")
        self.assertEqual(news["run_id"], "run-older")
        self.assertEqual(json.loads(content)[0]["title"], "Older execution")
        self.assertEqual(entry["filename"], "news.json")
        self.assertEqual(preview["content"][0]["title"], "Older execution")
        self.assertEqual(manifest["snapshot_id"], "run-older")
        with ZipFile(BytesIO(archive_bytes)) as archive:
            self.assertEqual(
                json.loads(archive.read("news.json"))[0]["title"],
                "Older execution",
            )

    def test_run_id_json_lookup_rejects_unknown_and_modified_runs(self):
        with self.assertRaises(FileNotFoundError):
            admin_server._files_payload(run_id="../outside")

        self._write_published_run("run-tampered", [{"title": "Original"}])
        (self.runs_dir / "run-tampered" / "news.json").write_text(
            '[{"title":"Changed"}]', encoding="utf-8"
        )
        with self.assertRaises(ValueError):
            admin_server._files_payload(run_id="run-tampered")

    def test_dashboard_file_and_log_pages_load_their_page_scripts(self):
        root = Path(__file__).resolve().parents[1]
        for html_path, script_path in (
            (root / "web" / "files.html", '/files.js'),
            (root / "web" / "logs.html", '/logs.js'),
            (root / "vercel-admin-dashboard" / "public" / "files.html", '/files.js'),
            (root / "vercel-admin-dashboard" / "public" / "logs.html", '/logs.js'),
        ):
            with self.subTest(html=html_path):
                self.assertIn(f'<script src="{script_path}" defer></script>', html_path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
