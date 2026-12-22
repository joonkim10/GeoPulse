from io import BytesIO
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import admin_server


class AdminCodeViewerTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root_dir = Path(self.temp_dir.name)
        self.root_patch = patch.object(admin_server, "ROOT_DIR", self.root_dir)
        self.root_patch.start()
        self.addCleanup(self.root_patch.stop)
        self.addCleanup(self.temp_dir.cleanup)

    def test_catalog_is_read_only_and_lists_only_curated_source_paths(self):
        (self.root_dir / "main.py").write_text(
            "print('GeoPulse')\n",
            encoding="utf-8",
        )

        payload = admin_server._code_files_payload()
        files = {item["id"]: item for item in payload["files"]}

        self.assertTrue(payload["read_only"])
        self.assertTrue(files["main"]["available"])
        self.assertEqual(files["main"]["path"], "main.py")
        self.assertFalse(files["entity_extractor"]["available"])
        allowed_paths = {item["path"] for item in payload["files"]}
        self.assertNotIn(".env", allowed_paths)
        self.assertFalse(any(path.startswith(("data/", "logs/")) for path in allowed_paths))

    def test_detail_returns_utf8_source_text_and_line_count(self):
        expected = "print('<tag>')\n# GeoPulse\n"
        (self.root_dir / "main.py").write_text(expected, encoding="utf-8")

        result = admin_server._load_code_file("main")

        self.assertEqual(result["content"], expected)
        self.assertEqual(result["line_count"], 2)
        self.assertEqual(result["language"], "python")

    def test_detail_rejects_unknown_ids_and_symlinked_files(self):
        (self.root_dir / "main.py").write_text("print('safe')\n", encoding="utf-8")
        with self.assertRaises(FileNotFoundError):
            admin_server._load_code_file("../.env")

        outside = self.root_dir / "outside.py"
        outside.write_text("private = True\n", encoding="utf-8")
        (self.root_dir / "main.py").unlink()
        (self.root_dir / "main.py").symlink_to(outside)
        with self.assertRaises(FileNotFoundError):
            admin_server._load_code_file("main")

    def test_detail_redacts_key_assignments_and_oversized_files_are_unavailable(self):
        (self.root_dir / "main.py").write_text(
            'SESSION_SECRET = "' + ("a" * 40) + '"\n',
            encoding="utf-8",
        )

        result = admin_server._load_code_file("main")
        self.assertNotIn("a" * 40, result["content"])
        self.assertIn("[REDACTED]", result["content"])

        with patch.object(admin_server, "MAX_CODE_FILE_BYTES", 4):
            payload = admin_server._code_files_payload()
            main = next(item for item in payload["files"] if item["id"] == "main")
            self.assertFalse(main["available"])
            with self.assertRaises(OverflowError):
                admin_server._load_code_file("main")

    def test_source_zip_preserves_allowlisted_folders_and_redacts_content(self):
        (self.root_dir / "src").mkdir()
        (self.root_dir / "tests").mkdir()
        (self.root_dir / ".env").write_text("not included\n", encoding="utf-8")
        (self.root_dir / "src" / "main.py").write_text(
            'SESSION_SECRET = "' + ("x" * 40) + '"\n',
            encoding="utf-8",
        )
        (self.root_dir / "tests" / "test_main.py").write_text(
            "assert True\n",
            encoding="utf-8",
        )
        catalog = (
            {"id": "main", "path": "src/main.py", "label": "Pipeline", "language": "python", "category": "source"},
            {"id": "test_main", "path": "tests/test_main.py", "label": "Tests", "language": "python", "category": "test"},
        )

        with (
            patch.object(admin_server, "CODE_FILE_CATALOG", catalog),
            patch.object(admin_server, "CODE_FILES_BY_ID", {item["id"]: item for item in catalog}),
        ):
            archive_bytes = admin_server._build_source_archive()

        with ZipFile(BytesIO(archive_bytes)) as archive:
            self.assertEqual(set(archive.namelist()), {"src/main.py", "tests/test_main.py"})
            source = archive.read("src/main.py").decode("utf-8")
            self.assertIn("[REDACTED]", source)
            self.assertNotIn("x" * 40, source)

    def test_source_zip_includes_core_analysis_modules(self):
        expected_paths = {
            "analysis/location_resolution.py",
            "analysis/location_fallback.py",
            "analysis/location_api.py",
            "analysis/geocoder.py",
            "analysis/cluster_reconciliation.py",
            "analysis/event_relationship_verifier.py",
            "analysis/stock_extractor.py",
            "analysis/map_localization.py",
        }
        catalog_paths = {entry["path"] for entry in admin_server.CODE_FILE_CATALOG}
        self.assertTrue(expected_paths <= catalog_paths)

        for entry in admin_server.CODE_FILE_CATALOG:
            path = self.root_dir / entry["path"]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("# source fixture\n", encoding="utf-8")

        with ZipFile(BytesIO(admin_server._build_source_archive())) as archive:
            archive_paths = set(archive.namelist())

        self.assertTrue(expected_paths <= archive_paths)
        self.assertNotIn(".env", archive_paths)
        self.assertFalse(any(path.startswith("data/") for path in archive_paths))

    def test_source_zip_enforces_total_size_limit(self):
        (self.root_dir / "main.py").write_text("print('source')\n", encoding="utf-8")
        catalog = ({
            "id": "main",
            "path": "main.py",
            "label": "Pipeline",
            "language": "python",
            "category": "source",
        },)
        with (
            patch.object(admin_server, "CODE_FILE_CATALOG", catalog),
            patch.object(admin_server, "CODE_FILES_BY_ID", {item["id"]: item for item in catalog}),
            patch.object(admin_server, "MAX_CODE_ARCHIVE_BYTES", 2),
            self.assertRaises(OverflowError),
        ):
            admin_server._build_source_archive()


if __name__ == "__main__":
    unittest.main()
