"""Offline tests for durable Stage 3 response capture before location parsing."""

import json
import os
import sqlite3
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from analysis import location_fallback as fallback
from analysis import location_resolution


def output_text(event_id, location):
    return json.dumps(
        {
            "results": [
                {
                    "event_id": event_id,
                    "location_type": location,
                    "location_name": "",
                    "city": "",
                    "region": "",
                    "country": "",
                    "country_code": "",
                    "confidence": 0,
                    "evidence": "",
                    "reason": "",
                    "searchable": True,
                    "source_url": "",
                }
            ]
        }
    )


class Stage3ResponseCaptureTests(unittest.TestCase):
    def test_location_run_scopes_capture_to_run_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            audit_path = Path(temporary) / "runs" / "run-scoped" / "location_extraction_audit.json"
            geo = SimpleNamespace(stats=Counter(), db=sqlite3.connect(":memory:"))
            with (
                patch.object(location_resolution, "Geocoder", return_value=geo),
                patch.object(fallback, "run_fallback", return_value=[]) as run,
            ):
                location_resolution.run([], audit_path=audit_path, run_id="run-scoped")

            self.assertEqual(
                run.call_args.kwargs["debug_dir"],
                audit_path.parent / "debug" / "openai",
            )
            self.assertEqual(
                run.call_args.kwargs["debug_dir"].parents[1].name,
                "run-scoped",
            )

    def test_full_response_is_saved_before_only_final_message_is_parsed(self):
        first = output_text("97", "region")
        second = output_text("97", "unknown")
        response = SimpleNamespace(
            id="resp_test_123",
            _request_id="request_test_456",
            status="completed",
            output=[
                {
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": first}],
                },
                {
                    "type": "web_search_call",
                    "status": "completed",
                    "action": {"sources": []},
                },
                {
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": second}],
                },
            ],
            usage=SimpleNamespace(input_tokens=40, output_tokens=20),
        )
        client = SimpleNamespace(
            responses=SimpleNamespace(create=Mock(return_value=response))
        )
        stage = fallback.Stage(3, "openai", "gpt-6.1-terra", "medium", 3, 1, 180, 40)
        batch = [SimpleNamespace(data={"event_id": "97"})]

        with tempfile.TemporaryDirectory() as temporary:
            debug_dir = (
                Path(temporary) / "data" / "runs" / "run-1" / "debug" / "openai"
            )
            with patch.dict(os.environ, {"OPENAI_API_KEY": "do-not-persist-this"}):
                parsed, log, _ = fallback._request(
                    client, stage, batch, 0, debug_dir
                )

            self.assertEqual(parsed[0]["location_type"], "unknown")
            self.assertIsNone(log["error_code"])
            self.assertEqual(log["response_id"], "resp_test_123")
            self.assertEqual(log["intermediate_message_count"], 1)
            self.assertEqual(log["final_message_count"], 1)
            self.assertEqual(log["adopted_output_index"], 2)
            self.assertEqual(
                log["excluded_output_items"],
                [{"output_index": 0, "reason": "message_before_last_web_search"}],
            )
            response_path = debug_dir / log["raw_response_path"]
            settings_path = debug_dir / log["debug_settings_path"]
            input_path = debug_dir / "stage3" / "inputs" / settings_path.name
            # Input and settings share the request key; only their folders differ.
            self.assertTrue(response_path.is_file())
            self.assertTrue(settings_path.is_file())
            self.assertTrue(input_path.is_file())

            saved = json.loads(response_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["response_id"], "resp_test_123")
            self.assertEqual(saved["response"]["output"][0]["content"][0]["text"], first)
            self.assertEqual(saved["response"]["output"][2]["content"][0]["text"], second)
            self.assertTrue((debug_dir / "stage3" / "prompt.txt").is_file())
            self.assertTrue((debug_dir / "stage3" / "schema.json").is_file())
            settings = json.loads(settings_path.read_text(encoding="utf-8"))
            self.assertEqual(settings["stage"]["provider"], "openai")
            self.assertEqual(settings["stage"]["model"], "gpt-6.1-terra")
            self.assertEqual(settings["stage"]["reasoning_effort"], "medium")
            self.assertEqual(settings["request"]["tools"], [{"type": "web_search"}])
            self.assertEqual(
                settings["endpoint"], "https://api.openai.com/v1/responses"
            )

            for path in debug_dir.rglob("*"):
                if path.is_file():
                    self.assertNotIn(
                        "do-not-persist-this",
                        path.read_text(encoding="utf-8"),
                    )


if __name__ == "__main__":
    unittest.main()
