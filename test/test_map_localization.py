import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from analysis.map_localization import (
    MODEL,
    Settings,
    generate_map_display_events,
)
from pipeline.integrity import _validate_map_display_events
from pipeline.run_context import RunContext


def event(event_id="event-1", *, location=True):
    row = {
        "event_id": event_id,
        "title": "Central bank announces an interest-rate cut",
        "summary": "The central bank announced a quarter-point cut on Tuesday.",
    }
    if location:
        row["primary_location"] = {
            "name": "Seoul",
            "city": "Seoul",
            "country": "South Korea",
            "country_code": "KR",
            "precision": "city",
            "latitude": 37.5665,
            "longitude": 126.978,
            "is_map_venue": True,
        }
    return row


def response(rows, *, input_tokens=32, output_tokens=18, status="completed"):
    return SimpleNamespace(
        status=status,
        output_text=json.dumps({"results": rows}, ensure_ascii=False),
        usage=SimpleNamespace(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        ),
    )


class MapLocalizationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name) / "data"
        self.ctx = RunContext(run_id="map-run-1", data_dir=self.data_dir)
        self.ctx.prepare()
        self.settings = Settings(enabled=True, batch_size=4, max_calls=5)

    def client_with(self, result):
        client = SimpleNamespace(
            responses=SimpleNamespace(create=Mock(return_value=result))
        )
        return client

    def korean_row(self, event_id="event-1"):
        return {
            "event_id": event_id,
            "title_ko": "한국은행, 기준금리 인하 발표",
            "description_ko": "한국은행이 화요일 기준금리를 0.25%포인트 인하한다고 발표했습니다.",
        }

    def test_generates_only_for_events_with_valid_map_venues(self):
        client = self.client_with(response([self.korean_row()]))

        artifact = generate_map_display_events(
            [event(), event("event-no-location", location=False)],
            self.ctx,
            settings=self.settings,
            client_factory=lambda: client,
        )

        self.assertEqual(artifact["model"], MODEL)
        self.assertEqual(artifact["statistics"]["map_eligible_events"], 1)
        self.assertEqual(artifact["statistics"]["generated"], 1)
        self.assertEqual(len(artifact["events"]), 1)
        self.assertEqual(artifact["events"][0]["event_id"], "event-1")
        self.assertEqual(artifact["events"][0]["status"], "generated")
        self.assertEqual(artifact["events"][0]["location"]["country_code"], "KR")
        request = client.responses.create.call_args.kwargs
        self.assertEqual(request["model"], "gpt-6-luna")
        self.assertFalse(request["store"])
        self.assertEqual(request["text"]["format"]["type"], "json_schema")
        self.assertTrue(
            (self.ctx.run_dir / "map_display_events.json").is_file()
        )

    def test_successful_copy_is_cached_across_runs(self):
        client = self.client_with(response([self.korean_row()]))
        first = generate_map_display_events(
            [event()],
            self.ctx,
            settings=self.settings,
            client_factory=lambda: client,
        )
        next_ctx = RunContext(run_id="map-run-2", data_dir=self.data_dir)
        next_ctx.prepare()
        unused_factory = Mock()

        second = generate_map_display_events(
            [event()],
            next_ctx,
            settings=self.settings,
            client_factory=unused_factory,
        )

        self.assertEqual(first["statistics"]["generated"], 1)
        self.assertEqual(second["statistics"]["cache_hits"], 1)
        self.assertEqual(second["statistics"]["api_calls"], 0)
        self.assertEqual(second["events"][0]["status"], "cached")
        self.assertEqual(second["run_id"], "map-run-2")
        unused_factory.assert_not_called()

    def test_unexpected_response_event_id_fails_the_batch(self):
        client = self.client_with(response([self.korean_row("other-event")]))

        artifact = generate_map_display_events(
            [event()],
            self.ctx,
            settings=self.settings,
            client_factory=lambda: client,
        )

        self.assertEqual(artifact["statistics"]["failed"], 1)
        self.assertEqual(artifact["events"][0]["status"], "failed")
        self.assertEqual(artifact["events"][0]["title_ko"], None)
        self.assertEqual(artifact["errors"][0]["kind"], "ValueError")

    def test_duplicate_ids_and_non_korean_copy_fail_the_batch(self):
        duplicate_id = response([self.korean_row(), self.korean_row()])
        english_only = response(
            [
                {
                    "event_id": "event-1",
                    "title_ko": "Central bank cuts rates",
                    "description_ko": "The central bank announced a rate cut.",
                }
            ]
        )
        for invalid_response in (duplicate_id, english_only):
            with self.subTest(response=invalid_response):
                client = self.client_with(invalid_response)
                artifact = generate_map_display_events(
                    [event()],
                    self.ctx,
                    settings=self.settings,
                    client_factory=lambda: client,
                )
                self.assertEqual(artifact["statistics"]["failed"], 1)
                self.assertEqual(artifact["events"][0]["status"], "failed")
                self.assertEqual(artifact["statistics"]["generated"], 0)

    def test_call_limit_zero_allows_cache_only(self):
        factory = Mock()
        artifact = generate_map_display_events(
            [event()],
            self.ctx,
            settings=Settings(enabled=True, batch_size=4, max_calls=0),
            client_factory=factory,
        )

        self.assertEqual(artifact["statistics"]["api_calls"], 0)
        self.assertEqual(artifact["statistics"]["skipped_call_limit"], 1)
        self.assertEqual(artifact["events"][0]["status"], "skipped_call_limit")
        factory.assert_not_called()

    def test_missing_api_key_is_recorded_without_calling_external_api(self):
        with patch.dict("os.environ", {"OPENAI_API_KEY": ""}):
            artifact = generate_map_display_events(
                [event()],
                self.ctx,
                settings=self.settings,
            )

        self.assertEqual(artifact["statistics"]["api_calls"], 0)
        self.assertEqual(artifact["statistics"]["failed"], 1)
        self.assertEqual(artifact["events"][0]["error"], "missing_api_key")

    def test_integrity_rejects_duplicate_ids_and_invalid_map_coordinates(self):
        row = {
            "event_id": "event-1",
            "title_ko": "사건 제목",
            "description_ko": "사건 설명을 한국어로 작성했습니다.",
            "status": "generated",
            "location": {"latitude": 91, "longitude": 126.9},
        }
        payload = {
            "statistics": {
                "map_eligible_events": 2,
                "generated": 1,
                "cache_hits": 0,
                "failed": 1,
                "disabled": 0,
                "skipped_call_limit": 0,
            }
        }
        errors = []

        _validate_map_display_events(payload, [row, dict(row, status="failed")], errors)

        self.assertTrue(any("duplicate event_id" in error for error in errors))
        self.assertTrue(any("invalid map coordinates" in error for error in errors))


if __name__ == "__main__":
    unittest.main()
