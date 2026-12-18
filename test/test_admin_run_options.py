import io
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import admin_server


class FakeHeaders(dict):
    def get_content_type(self):
        return "application/json"


class FakeAdminHandler(admin_server.AdminHandler):
    def __init__(self, payload):
        body = json.dumps(payload).encode("utf-8")
        self.path = "/api/admin/runs"
        self.headers = FakeHeaders({
            "Origin": "http://localhost:5000",
            "Host": "localhost:5000",
            "Content-Length": str(len(body)),
        })
        self.rfile = io.BytesIO(body)
        self.response = None

    def _send_json(self, payload, status=200):
        self.response = (status, payload)

    def _send_error_json(self, message, status):
        self.response = (status, {"error": message})


class AdminRunOptionTests(unittest.TestCase):
    def test_state_payload_exposes_the_saved_grok_setting(self):
        with (
            patch.object(
                admin_server,
                "RUN_STATE",
                {
                    "status": "completed",
                    "use_grok": False,
                    "selected_feed_count": 2,
                },
            ),
            patch.object(admin_server, "RUN_LOCK", threading.Lock()),
            patch.object(admin_server, "_read_metrics", return_value=({}, None)),
        ):
            payload = admin_server._state_payload()

        self.assertFalse(payload["run"]["use_grok"])

    def test_run_api_passes_grok_choice_to_pipeline_worker(self):
        handler = FakeAdminHandler({
            "confirmed": True,
            "feed_ids": ["BBC:world"],
            "use_grok": False,
        })
        run_state = {"status": "completed"}

        with (
            patch.object(admin_server, "RUN_STATE", run_state),
            patch.object(admin_server, "RUN_LOCK", threading.Lock()),
            patch.object(admin_server, "_save_run_state"),
            patch("admin_server.threading.Thread") as worker_class,
        ):
            handler.do_POST()

        self.assertEqual(handler.response[0], 202)
        self.assertFalse(handler.response[1]["run"]["use_grok"])
        self.assertFalse(run_state["use_grok"])
        worker_class.assert_called_once()
        self.assertEqual(worker_class.call_args.kwargs["args"][2], False)

    def test_run_api_rejects_non_boolean_grok_choice(self):
        handler = FakeAdminHandler({
            "confirmed": True,
            "feed_ids": ["BBC:world"],
            "use_grok": "false",
        })
        with (
            patch.object(admin_server, "RUN_STATE", {"status": "completed"}),
            patch.object(admin_server, "RUN_LOCK", threading.Lock()),
            patch("admin_server.threading.Thread") as worker_class,
        ):
            handler.do_POST()

        self.assertEqual(handler.response[0], 400)
        worker_class.assert_not_called()

    def test_disabled_setting_adds_no_grok_cli_flag(self):
        process = Mock()
        process.communicate.return_value = ("", None)
        process.returncode = 0
        run_state = {"status": "starting"}

        with tempfile.TemporaryDirectory() as directory:
            log_path = Path(directory) / "pipeline.log"
            with (
                patch.object(admin_server, "RUN_STATE", run_state),
                patch.object(admin_server, "RUN_LOCK", threading.Lock()),
                patch.object(admin_server, "RUN_PROCESS", None),
                patch.object(admin_server, "PIPELINE_LOG", log_path),
                patch.object(admin_server, "_save_run_state"),
                patch("admin_server.subprocess.Popen", return_value=process) as popen,
            ):
                admin_server._run_pipeline(
                    "test-run",
                    ["BBC:world"],
                    use_grok=False,
                )

        command = popen.call_args.args[0]
        self.assertIn("--no-grok", command)
        self.assertEqual(run_state["status"], "completed")


if __name__ == "__main__":
    unittest.main()
