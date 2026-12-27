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
    def __init__(self, payload, path="/api/admin/runs"):
        body = json.dumps(payload).encode("utf-8")
        self.path = path
        self.headers = FakeHeaders({
            "Origin": "http://localhost:5000",
            "Host": "localhost:5000",
            "Content-Length": str(len(body)),
        })
        self.rfile = io.BytesIO(body)
        self.response = None
        self._admin_auth_failure = lambda *_args: None

    def _send_json(self, payload, status=200):
        self.response = (status, payload)

    def _send_error_json(self, message, status):
        self.response = (status, {"error": message})


class AdminRunOptionTests(unittest.TestCase):
    def test_state_payload_exposes_saved_run_settings(self):
        with (
            patch.object(
                admin_server,
                "RUN_STATE",
                {
                    "status": "completed",
                    "use_grok": False,
                    "map_localization_enabled": False,
                    "selected_feed_count": 2,
                },
            ),
            patch.object(admin_server, "RUN_LOCK", threading.Lock()),
            patch.object(admin_server, "_read_metrics", return_value=({}, None)),
        ):
            payload = admin_server._state_payload()

        self.assertFalse(payload["run"]["use_grok"])
        self.assertFalse(payload["run"]["map_localization_enabled"])
        self.assertEqual(payload["run"]["importance_mode"], "embedding")

    def test_run_api_passes_grok_choice_to_pipeline_worker(self):
        handler = FakeAdminHandler({
            "confirmed": True,
            "feed_ids": ["BBC:world"],
            "use_grok": False,
            "map_localization_enabled": False,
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
        self.assertFalse(handler.response[1]["run"]["map_localization_enabled"])
        self.assertFalse(run_state["use_grok"])
        self.assertFalse(run_state["map_localization_enabled"])
        worker_class.assert_called_once()
        self.assertEqual(worker_class.call_args.kwargs["args"][2], False)
        self.assertFalse(worker_class.call_args.kwargs["args"][5])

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

    def test_run_api_rejects_non_boolean_map_localization_choice(self):
        handler = FakeAdminHandler({
            "confirmed": True,
            "feed_ids": ["BBC:world"],
            "use_grok": True,
            "map_localization_enabled": "false",
        })
        with (
            patch.object(admin_server, "RUN_STATE", {"status": "completed"}),
            patch.object(admin_server, "RUN_LOCK", threading.Lock()),
            patch("admin_server.threading.Thread") as worker_class,
        ):
            handler.do_POST()

        self.assertEqual(handler.response[0], 400)
        worker_class.assert_not_called()

    def test_run_api_accepts_checkpoint_without_rss_and_pins_source_run(self):
        handler = FakeAdminHandler({
            "confirmed": True,
            "feed_ids": [],
            "use_grok": False,
            "checkpoint": "location",
            "source_run_id": "published-source",
        })
        with (
            patch.object(admin_server, "RUN_STATE", {"status": "completed"}),
            patch.object(admin_server, "RUN_LOCK", threading.Lock()),
            patch.object(admin_server, "_save_run_state"),
            patch(
                "admin_server.resolve_published_run",
                return_value=("published-source", Path("/published-source"), {}),
            ),
            patch("admin_server.threading.Thread") as worker_class,
        ):
            handler.do_POST()

        self.assertEqual(handler.response[0], 202)
        self.assertEqual(handler.response[1]["run"]["checkpoint"], "location")
        self.assertEqual(handler.response[1]["run"]["importance_mode"], "embedding")
        self.assertEqual(
            handler.response[1]["run"]["source_run_id"], "published-source"
        )
        self.assertEqual(worker_class.call_args.kwargs["args"][1], [])
        self.assertEqual(
            worker_class.call_args.kwargs["args"][3:],
            ("location", "published-source", True, "embedding",
             {"model": "luna", "web_search": True, "min": 3, "target": 5, "max": 10}),
        )

    def test_run_api_accepts_direct_importance_mode_and_passes_it_to_worker(self):
        handler = FakeAdminHandler({
            "confirmed": True,
            "feed_ids": ["BBC:world"],
            "importance_mode": "direct_llm",
        })
        with (
            patch.object(admin_server, "RUN_STATE", {"status": "completed"}),
            patch.object(admin_server, "RUN_LOCK", threading.Lock()),
            patch.object(admin_server, "_save_run_state"),
            patch("admin_server.threading.Thread") as worker_class,
        ):
            handler.do_POST()

        self.assertEqual(handler.response[0], 202)
        self.assertEqual(handler.response[1]["run"]["importance_mode"], "direct_llm")
        self.assertEqual(
            worker_class.call_args.kwargs["args"][-2],
            "direct_llm",
        )
        self.assertEqual(
            worker_class.call_args.kwargs["args"][-1],
            {"model": "luna", "web_search": True, "min": 3, "target": 5, "max": 10},
        )

    def test_run_api_passes_custom_stock_extraction_settings(self):
        stock_settings = {
            "model": "qwen", "web_search": False,
            "min": 2, "target": 4, "max": 8,
        }
        handler = FakeAdminHandler({
            "confirmed": True,
            "feed_ids": ["BBC:world"],
            "stock_settings": stock_settings,
        })
        with (
            patch.object(admin_server, "RUN_STATE", {"status": "completed"}),
            patch.object(admin_server, "RUN_LOCK", threading.Lock()),
            patch.object(admin_server, "_save_run_state"),
            patch("admin_server.threading.Thread") as worker_class,
        ):
            handler.do_POST()

        self.assertEqual(handler.response[0], 202)
        self.assertEqual(handler.response[1]["run"]["stock_settings"], stock_settings)
        self.assertEqual(worker_class.call_args.kwargs["args"][-1], stock_settings)

    def test_run_api_rejects_unknown_importance_mode(self):
        handler = FakeAdminHandler({
            "confirmed": True,
            "feed_ids": ["BBC:world"],
            "importance_mode": "cloud",
        })
        with (
            patch.object(admin_server, "RUN_STATE", {"status": "completed"}),
            patch.object(admin_server, "RUN_LOCK", threading.Lock()),
            patch("admin_server.threading.Thread") as worker_class,
        ):
            handler.do_POST()

        self.assertEqual(handler.response[0], 400)
        worker_class.assert_not_called()

    def test_direct_importance_mode_is_rejected_for_post_filter_checkpoints(self):
        handler = FakeAdminHandler({
            "confirmed": True,
            "feed_ids": [],
            "checkpoint": "clustering",
            "importance_mode": "direct_llm",
        })
        with (
            patch.object(admin_server, "RUN_STATE", {"status": "completed"}),
            patch.object(admin_server, "RUN_LOCK", threading.Lock()),
            patch("admin_server.threading.Thread") as worker_class,
        ):
            handler.do_POST()

        self.assertEqual(handler.response[0], 400)
        worker_class.assert_not_called()

    def test_run_api_accepts_relationship_stock_and_map_checkpoints(self):
        for checkpoint in (
            "relationship_verification", "stock_extraction", "map_localization"
        ):
            with self.subTest(checkpoint=checkpoint):
                handler = FakeAdminHandler({
                    "confirmed": True,
                    "feed_ids": [],
                    "use_grok": False,
                    "checkpoint": checkpoint,
                    "source_run_id": "published-source",
                })
                with (
                    patch.object(admin_server, "RUN_STATE", {"status": "completed"}),
                    patch.object(admin_server, "RUN_LOCK", threading.Lock()),
                    patch.object(admin_server, "_save_run_state"),
                    patch(
                        "admin_server.resolve_published_run",
                        return_value=("published-source", Path("/published-source"), {}),
                    ),
                    patch("admin_server.threading.Thread") as worker_class,
                ):
                    handler.do_POST()

                self.assertEqual(handler.response[0], 202)
                self.assertEqual(handler.response[1]["run"]["checkpoint"], checkpoint)
                self.assertEqual(
                    worker_class.call_args.kwargs["args"][3:],
                    (checkpoint, "published-source", True, "embedding",
                     {"model": "luna", "web_search": True, "min": 3, "target": 5, "max": 10}),
                )

    def test_relationship_checkpoint_accepts_valid_recovered_nonlatest_source(self):
        handler = FakeAdminHandler({
            "confirmed": True,
            "feed_ids": [],
            "use_grok": False,
            "checkpoint": "relationship_verification",
            "source_run_id": "recovered-source",
        })
        with (
            patch.object(admin_server, "RUN_STATE", {"status": "completed"}),
            patch.object(admin_server, "RUN_LOCK", threading.Lock()),
            patch.object(admin_server, "_save_run_state"),
            patch(
                "admin_server.resolve_published_run",
                return_value=("latest-source", Path("/latest-source"), {}),
            ),
            patch(
                "admin_server.validate_run_artifacts",
                return_value={"pending_review": 0},
            ) as validate_source,
            patch("admin_server.threading.Thread") as worker_class,
        ):
            handler.do_POST()

        self.assertEqual(handler.response[0], 202)
        self.assertEqual(handler.response[1]["run"]["source_run_id"], "recovered-source")
        validate_source.assert_called_once_with(
            admin_server.RUNS_DIR / "recovered-source",
            "recovered-source",
            check_manifest=True,
            require_analysis=True,
        )
        self.assertEqual(
            worker_class.call_args.kwargs["args"][3:5],
            ("relationship_verification", "recovered-source"),
        )

    def test_run_api_rejects_checkpoint_if_published_source_changed(self):
        handler = FakeAdminHandler({
            "confirmed": True,
            "feed_ids": [],
            "use_grok": True,
            "checkpoint": "clustering",
            "source_run_id": "stale-source",
        })
        with (
            patch.object(admin_server, "RUN_STATE", {"status": "completed"}),
            patch.object(admin_server, "RUN_LOCK", threading.Lock()),
            patch(
                "admin_server.resolve_published_run",
                return_value=("current-source", Path("/current-source"), {}),
            ),
            patch("admin_server.threading.Thread") as worker_class,
        ):
            handler.do_POST()

        self.assertEqual(handler.response[0], 409)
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
                    map_localization_enabled=False,
                )

        command = popen.call_args.args[0]
        self.assertIn("--no-grok", command)
        self.assertIn("--importance-mode", command)
        self.assertEqual(command[command.index("--importance-mode") + 1], "embedding")
        self.assertEqual(
            popen.call_args.kwargs["env"]["GEOPULSE_MAP_LOCALIZATION"],
            "0",
        )
        self.assertEqual(run_state["status"], "completed")

    def test_checkpoint_worker_passes_source_and_does_not_pass_feed_ids(self):
        process = Mock()
        process.communicate.return_value = ("", None)
        process.returncode = 1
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
                    "checkpoint-run",
                    [],
                    checkpoint="clustering",
                    source_run_id="published-source",
                    importance_mode="direct_llm",
                )

        command = popen.call_args.args[0]
        self.assertIn("--start-from", command)
        self.assertIn("clustering", command)
        self.assertIn("--source-run-id", command)
        self.assertIn("published-source", command)
        self.assertEqual(command[command.index("--importance-mode") + 1], "direct_llm")
        self.assertNotIn("--feed-id", command)
        self.assertEqual(
            popen.call_args.kwargs["env"]["GEOPULSE_MAP_LOCALIZATION"],
            "1",
        )

    def test_force_stop_requires_exact_confirmation_and_matching_active_run(self):
        run_state = {"id": "run-active-1", "status": "running", "stop_requested": False}
        process = Mock()
        handler = FakeAdminHandler(
            {"confirmation": "stop", "run_id": "run-active-1"},
            path="/api/admin/runs/stop",
        )
        with (
            patch.object(admin_server, "RUN_STATE", run_state),
            patch.object(admin_server, "RUN_PROCESS", process),
            patch.object(admin_server, "RUN_LOCK", threading.Lock()),
            patch.object(admin_server, "_save_run_state"),
            patch("admin_server.threading.Thread") as worker_class,
        ):
            handler.do_POST()
        self.assertEqual(handler.response[0], 400)
        self.assertEqual(run_state["status"], "running")
        worker_class.assert_not_called()

        handler = FakeAdminHandler(
            {"confirmation": "STOP", "run_id": "stale-run-id"},
            path="/api/admin/runs/stop",
        )
        with (
            patch.object(admin_server, "RUN_STATE", run_state),
            patch.object(admin_server, "RUN_PROCESS", process),
            patch.object(admin_server, "RUN_LOCK", threading.Lock()),
            patch.object(admin_server, "_save_run_state"),
            patch("admin_server.threading.Thread") as worker_class,
        ):
            handler.do_POST()
        self.assertEqual(handler.response[0], 409)
        self.assertEqual(run_state["status"], "running")
        worker_class.assert_not_called()

    def test_force_stop_marks_only_matching_run_as_stopping(self):
        run_state = {"id": "run-active-2", "status": "running", "stop_requested": False}
        process = Mock()
        handler = FakeAdminHandler(
            {"confirmation": "STOP", "run_id": "run-active-2"},
            path="/api/admin/runs/stop",
        )
        with (
            patch.object(admin_server, "RUN_STATE", run_state),
            patch.object(admin_server, "RUN_PROCESS", process),
            patch.object(admin_server, "RUN_LOCK", threading.Lock()),
            patch.object(admin_server, "_save_run_state"),
            patch("admin_server.threading.Thread") as worker_class,
        ):
            handler.do_POST()

        self.assertEqual(handler.response[0], 202)
        self.assertEqual(handler.response[1]["run"]["status"], "stopping")
        self.assertEqual(run_state["status"], "stopping")
        self.assertTrue(run_state["stop_requested"])
        worker_class.assert_called_once()
        worker_class.return_value.start.assert_called_once()

    def test_force_stop_sends_sigterm_then_sigkill_after_timeout(self):
        import subprocess

        run_state = {"id": "run-kill-1", "status": "stopping"}
        process = Mock(
            returncode=-9,
            poll=Mock(side_effect=[None, -9]),
            wait=Mock(side_effect=[
                subprocess.TimeoutExpired(cmd="pipeline", timeout=2),
                -9,
            ]),
        )
        with (
            patch.object(admin_server, "RUN_STATE", run_state),
            patch.object(admin_server, "RUN_PROCESS", process),
            patch.object(admin_server, "RUN_LOCK", threading.Lock()),
            patch.object(admin_server, "_save_run_state"),
        ):
            admin_server._terminate_pipeline_process("run-kill-1", process)

        process.terminate.assert_called_once()
        process.kill.assert_called_once()
        self.assertEqual(run_state["status"], "stopped")


if __name__ == "__main__":
    unittest.main()
