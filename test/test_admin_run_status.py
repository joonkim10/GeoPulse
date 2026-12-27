"""Exercise publication and admin status without running extraction or calling APIs."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import admin_server as admin
import main
from pipeline.integrity import ArtifactIntegrityError, build_run_manifest
from pipeline.run_context import RunContext
from run_logging import run_with_file_logging


class AdminRunStatusTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.ctx = RunContext(run_id="test-warning", data_dir=root)
        self.ctx.prepare()
        self.ctx.write_json("news.json", [{"title": "test"}])
        self.log = root / "pipeline.log"
        self.state_file = root / "admin-run-state.json"
        self.enterContext(patch.object(admin, "RUNS_DIR", self.ctx.runs_dir))
        self.enterContext(patch.object(admin, "RUN_STATE_PATH", self.state_file))
        self.enterContext(patch.object(admin, "LOG_DIR", root))
        self.enterContext(patch.object(admin, "PIPELINE_LOG", self.log))
        self.enterContext(patch.object(admin, "RUN_PROCESS", None))
        self.state = {"id": self.ctx.run_id, "status": "starting"}
        self.enterContext(patch.object(admin, "RUN_STATE", self.state))
        self.summary = {"run_id": self.ctx.run_id, "articles": 1, "events": 1}

    def publish(self, location_status="partial_failure"):
        with patch.object(main, "validate_run_artifacts", return_value=self.summary.copy()):
            return run_with_file_logging(
                lambda: main._publish_run(self.ctx, location_status), log_path=self.log
            )

    def monitor(self, code, stop=False):
        process = Mock(returncode=code)

        def finish():
            self.state["stop_requested"] = stop
            return "", None

        process.communicate.side_effect = finish
        with patch.object(admin.subprocess, "Popen", return_value=process):
            admin._run_pipeline(self.ctx.run_id, [])
        self.assertEqual(self.state["return_code"], code)
        return self.state["status"]

    def publish_legacy(self):
        summary = dict(self.summary, status="partial_failure", location_status="partial_failure")
        manifest = build_run_manifest(self.ctx.run_dir, self.ctx.run_id, summary=summary)
        self.ctx.publish(manifest)

    def test_published_warning_exits_zero_and_reaches_admin(self):
        code = self.publish()
        self.assertEqual(code, 0)
        self.assertIn("WARNING Run completed with warnings", self.log.read_text())
        summary = self.ctx.read_json("manifest.json")["summary"]
        self.assertEqual(summary["status"], "completed_with_warnings")
        self.assertEqual(summary["location_status"], "partial_failure")
        self.assertEqual(self.monitor(code), "completed_with_warnings")
        self.assertEqual(admin._state_payload()["run"]["status"], "completed_with_warnings")
        self.assertEqual(admin._load_run_state()["status"], "completed_with_warnings")

    def test_legacy_warning_recovers_only_matching_terminal_state(self):
        self.publish_legacy()
        self.assertEqual(self.monitor(3), "completed_with_warnings")
        for prior in ("failed", "partial_failure"):
            old = dict(self.state, status=prior)
            self.state_file.write_text(json.dumps(old))
            self.assertEqual(admin._load_run_state(), dict(old, status="completed_with_warnings"))
            self.assertEqual(json.loads(self.state_file.read_text()), old)
        for changes in ({"id": "another-run"}, {"return_code": 1}, {"stop_requested": True},
                        {"status": "stopped"}, {"status": "interrupted"}):
            old = dict(self.state, status="failed")
            old.update(changes)
            self.state_file.write_text(json.dumps(old))
            self.assertEqual(admin._load_run_state(), old)

    def test_no_warning_without_verified_publication(self):
        self.assertEqual(self.monitor(3), "failed")
        self.publish_legacy()
        manifest = self.ctx.read_json("manifest.json")
        self.ctx.write_json("manifest.json", dict(manifest, integrity_verified=False))
        self.assertEqual(self.monitor(3), "failed")
        self.ctx.write_json("manifest.json", manifest)
        self.ctx.write_json("news.json", [])
        with self.assertLogs(admin.LOGGER, level="ERROR"):
            for code in (0, 3):
                self.assertEqual(self.monitor(code), "failed")

    def test_errors_and_stop_override_published_warning(self):
        self.publish_legacy()
        for code in (1, 2, 130, -9):
            self.assertEqual(self.monitor(code), "failed")
        self.assertEqual(self.monitor(3, stop=True), "stopped")

    def test_integrity_failure_is_fatal(self):
        with patch.object(main, "verify_manifest_against_disk",
                          side_effect=ArtifactIntegrityError(["invalid data"])):
            self.assertEqual(self.publish(), 1)
        self.assertFalse(self.ctx.latest_pointer_path.exists())
        self.assertNotIn("Run completed", self.log.read_text())

    def test_publication_error_is_fatal(self):
        with patch.object(self.ctx, "publish", side_effect=OSError("publication failed")):
            self.assertEqual(self.publish(), 1)
        self.assertFalse(self.ctx.latest_pointer_path.exists())
        self.assertNotIn("Run completed", self.log.read_text())

    def test_full_location_failure_stays_nonzero(self):
        self.ctx.latest_pointer_path.write_bytes(b'{"run_id":"previous"}')
        self.assertEqual(self.publish("failed"), 3)
        self.assertEqual(self.ctx.latest_pointer_path.read_bytes(), b'{"run_id":"previous"}')
        self.assertFalse((self.ctx.run_dir / "manifest.json").exists())
        self.assertEqual(self.monitor(3), "failed")

    def test_unresolved_review_cannot_be_published_by_checkpoint_or_directly(self):
        self.summary.update(articles=207, review=207, approved_review=0, passed=0, dropped=0, events=0)
        self.assertEqual(self.publish("success"), 1)
        with self.assertRaisesRegex(ValueError, "unresolved"):
            self.ctx.publish(build_run_manifest(self.ctx.run_dir, self.ctx.run_id, summary=self.summary))
        self.assertFalse(self.ctx.latest_pointer_path.exists())

    def test_clean_success_is_completed(self):
        self.assertEqual(self.publish("success"), 0)
        self.assertEqual(self.monitor(0), "completed")
        self.assertEqual(self.monitor(3), "failed")


if __name__ == "__main__":
    unittest.main()
