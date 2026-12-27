import sys
import io
from contextlib import redirect_stdout
import tempfile
import unittest
import warnings
from pathlib import Path

from run_logging import progress_stage, run_with_file_logging


class RunLoggingTests(unittest.TestCase):
    def test_stage_progress_is_visible_before_return_and_loading_is_not_an_error(self):
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()) as console:
            path = Path(directory) / "pipeline.log"

            def operation():
                with progress_stage("semantic_filter", articles=207):
                    self.assertIn("status=started", console.getvalue())
                    print("\rLoading weights: 100%", file=sys.stderr)
                    print("article details")
                with progress_stage("review_selection"):
                    raise RuntimeError("failed")

            self.assertEqual(run_with_file_logging(operation, log_path=path), 1)
            for status in ("started", "completed", "failed"):
                self.assertIn("status=" + status, console.getvalue())
            self.assertNotIn("article details", console.getvalue())
            self.assertIn(" INFO Loading weights: 100%", path.read_text())
            self.assertIn("article details", path.read_text())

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
