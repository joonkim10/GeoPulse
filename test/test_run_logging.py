import sys
import tempfile
import unittest
import warnings
from pathlib import Path

from run_logging import run_with_file_logging


class RunLoggingTests(unittest.TestCase):
    def test_python_warnings_on_stderr_remain_warnings(self):
        with tempfile.TemporaryDirectory() as directory:
            log_path = Path(directory) / "pipeline.log"

            def emit_messages():
                warnings.warn("model download deprecation", FutureWarning)
                print("[ERROR] actual failure", file=sys.stderr)

            with warnings.catch_warnings():
                warnings.simplefilter("ignore", FutureWarning)
                status = run_with_file_logging(emit_messages, log_path=log_path)
            lines = log_path.read_text(encoding="utf-8").splitlines()

        self.assertEqual(status, 0)
        warning_lines = [line for line in lines if "FutureWarning:" in line]
        self.assertEqual(len(warning_lines), 1)
        self.assertIn(" WARNING ", warning_lines[0])
        self.assertTrue(any(" WARNING   warnings.warn(" in line for line in lines))
        self.assertTrue(any(" ERROR [ERROR] actual failure" in line for line in lines))

    def test_explicit_warning_prefix_on_stdout_is_logged_as_warning(self):
        with tempfile.TemporaryDirectory() as directory:
            log_path = Path(directory) / "pipeline.log"
            status = run_with_file_logging(
                lambda: print("[WARNING] model files already cached"),
                log_path=log_path,
            )
            lines = log_path.read_text(encoding="utf-8").splitlines()

        self.assertEqual(status, 0)
        self.assertTrue(
            any(" WARNING [WARNING] model files already cached" in line for line in lines)
        )


if __name__ == "__main__":
    unittest.main()
