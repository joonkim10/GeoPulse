"""Run history and API usage history are isolated by run ID."""

import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import admin_server


class AdminRunHistoryTests(unittest.TestCase):
    def test_history_discovers_prior_published_runs_from_integrity_manifests(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runs_dir = root / "runs"
            run_dir = runs_dir / "older-published"
            run_dir.mkdir(parents=True)
            (run_dir / "manifest.json").write_text(
                json.dumps({
                    "run_id": "older-published",
                    "integrity_verified": True,
                    "created_at": "2026-12-20T10:00:00Z",
                    "summary": {"status": "success", "events": 12},
                }),
                encoding="utf-8",
            )
            with (
                patch.object(admin_server, "RUNS_DIR", runs_dir),
                patch.object(admin_server, "LOG_DIR", root / "logs"),
                patch.object(admin_server, "RUN_LOCK", threading.Lock()),
                patch.object(admin_server, "RUN_STATE", {"id": None, "status": "idle"}),
            ):
                payload = admin_server._run_history_payload()

        self.assertEqual(payload["total"], 1)
        self.assertEqual(payload["runs"][0]["id"], "older-published")
        self.assertEqual(payload["runs"][0]["published_at"], "2026-12-20T10:00:00Z")

    def test_usage_and_history_rest_routes_return_distinct_payloads(self):
        state = {
            "run": {"id": "run-cost", "status": "completed"},
            "metrics": {
                "api_calls": 9,
                "estimated_cost_usd": 0.18,
                "input_tokens": 1200,
            },
            "metrics_scope": "latest_saved_results",
            "updated_at": "2026-12-23T11:00:00Z",
        }
        usage_handler = object.__new__(admin_server.AdminHandler)
        usage_handler.path = "/api/admin/usage"
        usage_handler.headers = {"Authorization": ""}
        usage_handler.response = None
        usage_handler._send_json = lambda payload, status=200: setattr(
            usage_handler, "response", (status, payload)
        )
        history_handler = object.__new__(admin_server.AdminHandler)
        history_handler.path = "/api/admin/runs/history?limit=7"
        history_handler.headers = {"Authorization": ""}
        history_handler.response = None
        history_handler._send_json = lambda payload, status=200: setattr(
            history_handler, "response", (status, payload)
        )

        with (
            patch.object(admin_server, "BACKEND_API_ONLY", False),
            patch.object(admin_server.admin_auth, "auth_required", return_value=False),
            patch.object(admin_server, "_state_payload", return_value=state),
            patch.object(
                admin_server,
                "_run_metrics_for_id",
                return_value={
                    "api_calls": 9,
                    "estimated_cost_usd": 0.18,
                    "cost_complete": True,
                    "input_tokens": 1200,
                },
            ),
            patch.object(
                admin_server,
                "_run_history_payload",
                return_value={"runs": [{"id": "run-old"}], "total": 1, "limit": 7},
            ) as history,
        ):
            usage_handler.do_GET()
            history_handler.do_GET()

        self.assertEqual(usage_handler.response[1]["estimated_cost_usd"], 0.18)
        self.assertEqual(usage_handler.response[1]["api_calls"], 9)
        self.assertEqual(history_handler.response[1]["runs"][0]["id"], "run-old")
        history.assert_called_once_with("7")

    def test_terminal_runs_are_persisted_with_their_own_usage_metrics(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runs_dir = root / "runs"
            logs_dir = root / "logs"
            logs_dir.mkdir()
            first_dir = runs_dir / "run-first"
            first_dir.mkdir(parents=True)
            audit_rows = {
                "cluster_pair_audit.json": {
                    "api_calls": 12, "estimated_cost_usd": 0.42, "input_tokens": 1000,
                },
                "event_relationship_verification_audit.json": {
                    "api_calls": 3, "estimated_cost_usd": 0.11, "input_tokens": 300,
                },
                "review_decisions.json": {
                    "llm_triage_stats": {"api_calls": 1, "evaluated": 3},
                },
                "location_extraction_audit.json": {
                    "llm_api_calls": 2, "geocoding_api_calls": 1,
                    "estimated_cost_usd": 0.07, "input_tokens": 200,
                },
                "stock_extraction_audit.json": {
                    "api_calls": 4, "estimated_cost_usd": 0.31,
                    "cached_input_tokens": 40,
                },
                "map_display_events.json": {"api_calls": 1, "input_tokens": 10},
                "stock_price_history.json": {"api_calls": 2},
            }
            for filename, statistics in audit_rows.items():
                payload = (
                    {"run_id": "run-first", **statistics}
                    if filename == "review_decisions.json"
                    else {"run_id": "run-first", "statistics": statistics}
                )
                (first_dir / filename).write_text(
                    json.dumps(payload),
                    encoding="utf-8",
                )
            second_dir = runs_dir / "run-second"
            second_dir.mkdir()

            first = {
                "id": "run-first",
                "status": "completed",
                "started_at": "2026-12-22T12:00:00Z",
                "finished_at": "2026-12-22T12:05:00Z",
                "return_code": 0,
            }
            with (
                patch.object(admin_server, "RUNS_DIR", runs_dir),
                patch.object(admin_server, "LOG_DIR", logs_dir),
                patch.object(admin_server, "RUN_LOCK", threading.Lock()),
                patch.object(admin_server, "RUN_STATE", first),
            ):
                admin_server._record_terminal_run(first)
                admin_server._record_terminal_run(first)
                second = {
                    "id": "run-second",
                    "status": "failed",
                    "started_at": "2026-12-23T12:00:00Z",
                    "finished_at": "2026-12-23T12:01:00Z",
                    "return_code": 1,
                }
                admin_server._record_terminal_run(second)
                payload = admin_server._run_history_payload(1)
                saved = json.loads(
                    (logs_dir / "admin-run-history.json").read_text(encoding="utf-8")
                )

        self.assertEqual(payload["total"], 2)
        self.assertEqual(payload["runs"][0]["id"], "run-second")
        self.assertEqual(len(saved), 2)
        first_record = next(item for item in saved if item["id"] == "run-first")
        self.assertEqual(first_record["metrics"]["api_calls"], 26)
        self.assertEqual(first_record["metrics"]["estimated_cost_usd"], 0.91)
        self.assertFalse(first_record["metrics"]["cost_complete"])
        self.assertIn(
            "News/Grok collection cost is not currently persisted in a run audit.",
            first_record["metrics"]["cost_notes"],
        )


if __name__ == "__main__":
    unittest.main()
