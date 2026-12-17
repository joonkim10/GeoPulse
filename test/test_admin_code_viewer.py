import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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


if __name__ == "__main__":
    unittest.main()
