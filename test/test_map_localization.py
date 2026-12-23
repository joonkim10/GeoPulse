import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from analysis.country_coordinates import (
    MIN_DISTANCE_METERS,
    _features_by_country,
    _geometry_contains,
    _haversine_meters,
    assign_country_coordinates,
)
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
        "category": "technology",
        "first_published_at": "2026-12-20T15:40:00+00:00",
        "articles": [
            {"title": "Central bank announces a rate cut"},
            {"title": "Central bank announces a rate cut"},
            {"title": "Markets respond to the central bank decision"},
        ],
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
        frontend = artifact["frontend_compatibility"]
        self.assertEqual(frontend["schema_version"], 1)
        self.assertEqual(len(frontend["events"]), 1)
        display_event = frontend["events"][0]
        self.assertEqual(display_event["id"], "event-1")
        self.assertEqual(display_event["code"], "GP-event-1")
        self.assertEqual(display_event["date"], "12월 20일")
        self.assertEqual(display_event["time"], "15:40 UTC")
        self.assertEqual(display_event["category"], "infrastructure")
        self.assertEqual(display_event["source_category"], "technology")
        self.assertEqual(display_event["location"], "Seoul, South Korea")
        self.assertEqual(display_event["coords"], [37.5665, 126.978])
        self.assertEqual(display_event["title"], "한국은행, 기준금리 인하 발표")
        self.assertEqual(
            display_event["summary"],
            "한국은행이 화요일 기준금리를 0.25%포인트 인하한다고 발표했습니다.",
        )
        self.assertEqual(
            display_event["highlights"],
            [
                "Central bank announces a rate cut",
                "Markets respond to the central bank decision",
            ],
        )
        self.assertEqual(display_event["impact"], "")
        self.assertEqual(display_event["scale"], "")
        self.assertEqual(frontend["causalRelationships"], [])
        request = client.responses.create.call_args.kwargs
        self.assertEqual(request["model"], "gpt-6-luna")
        self.assertFalse(request["store"])
        self.assertEqual(request["text"]["format"]["type"], "json_schema")
        self.assertTrue(
            (self.ctx.run_dir / "map_display_events.json").is_file()
        )

    def test_frontend_relationships_include_only_verified_causal_links(self):
        second_event = event("event-2")
        second_event["primary_location"].update(
            name="Tokyo",
            city="Tokyo",
            latitude=35.6762,
            longitude=139.6503,
        )
        self.ctx.write_json(
            "event_relationships.json",
            {
                "relationships": [
                    {
                        "event_a_id": "event-1",
                        "event_b_id": "event-2",
                        "relation": "RELATED_EVENT",
                        "relationship_type": "RESPONSE",
                        "direction": "A_TO_B",
                        "event_level_verified": True,
                        "verification_level": "event_level",
                        "reason": "사건 B가 사건 A에 대한 대응으로 확인됐습니다.",
                        "evidence": [
                            {"article_id": "article-a", "quote": "첫 번째 근거 문장"},
                            {"article_id": "article-b", "quote": "두 번째 근거 문장"},
                        ],
                    },
                    {
                        "event_a_id": "event-1",
                        "event_b_id": "event-2",
                        "relation": "RELATED_EVENT",
                        "relationship_type": "SPECIFIC_CONTEXT",
                        "direction": "SYMMETRIC",
                        "event_level_verified": True,
                        "verification_level": "event_level",
                        "reason": "주제 맥락만 공유합니다.",
                        "evidence": [
                            {"article_id": "article-c", "quote": "세 번째 근거 문장"},
                            {"article_id": "article-d", "quote": "네 번째 근거 문장"},
                        ],
                    },
                ]
            },
        )
        client = self.client_with(
            response([self.korean_row("event-1"), self.korean_row("event-2")])
        )

        artifact = generate_map_display_events(
            [event("event-1"), second_event],
            self.ctx,
            settings=self.settings,
            client_factory=lambda: client,
        )

        relationships = artifact["frontend_compatibility"]["causalRelationships"]
        self.assertEqual(len(relationships), 1)
        self.assertEqual(relationships[0]["relationship_type"], "RESPONSE")
        self.assertEqual(relationships[0]["direction"], "A_TO_B")
        self.assertEqual(len(relationships[0]["evidence"]), 2)

    def test_country_location_uses_polygon_and_stays_clear_of_existing_points(self):
        geojson = Path(self.temp.name) / "countries.geojson"
        feature = {
            "type": "Feature",
            "properties": {"admin": "Testland", "iso_a2": "TL"},
            "geometry": {
                "type": "Polygon",
                "coordinates": [[
                    [-1.0, -1.0],
                    [1.0, -1.0],
                    [1.0, 1.0],
                    [-1.0, 1.0],
                    [-1.0, -1.0],
                ]],
            },
        }
        geojson.write_text(
            json.dumps({"type": "FeatureCollection", "features": [feature]}),
            encoding="utf-8",
        )
        existing = {
            "latitude": 0.0,
            "longitude": 0.0,
            "precision": "city",
        }
        rows = [
            {
                "event_id": "country-event",
                "location": {
                    "country": "Testland",
                    "country_code": "TL",
                    "precision": "country",
                    "latitude": 0.0,
                    "longitude": 0.0,
                },
            },
            {"event_id": "city-event", "location": existing},
        ]

        report = assign_country_coordinates(
            rows, "test-run", geojson_path=geojson
        )
        location = rows[0]["location"]
        by_code, _ = _features_by_country(geojson)
        geometry = by_code["TL"][0]
        point = (location["longitude"], location["latitude"])

        self.assertEqual(report["generated"], 1)
        self.assertEqual(report["unresolved"], 0)
        self.assertTrue(_geometry_contains(point, geometry))
        self.assertGreaterEqual(
            _haversine_meters(
                (location["latitude"], location["longitude"]),
                (existing["latitude"], existing["longitude"]),
            ),
            MIN_DISTANCE_METERS,
        )
        self.assertEqual(existing["latitude"], 0.0)
        self.assertEqual(existing["longitude"], 0.0)

    def test_country_points_are_separated_and_non_country_locations_unchanged(self):
        geojson = Path(self.temp.name) / "countries.geojson"
        feature = {
            "type": "Feature",
            "properties": {"admin": "Testland", "iso_a2": "TL"},
            "geometry": {
                "type": "Polygon",
                "coordinates": [[
                    [-2.0, -2.0],
                    [2.0, -2.0],
                    [2.0, 2.0],
                    [-2.0, 2.0],
                    [-2.0, -2.0],
                ]],
            },
        }
        geojson.write_text(
            json.dumps({"type": "FeatureCollection", "features": [feature]}),
            encoding="utf-8",
        )
        rows = [
            {
                "event_id": event_id,
                "location": {
                    "country": "Testland",
                    "country_code": "TL",
                    "precision": "country",
                    "latitude": 0.0,
                    "longitude": 0.0,
                },
            }
            for event_id in ("country-a", "country-b")
        ]
        rows.append(
            {
                "event_id": "city",
                "location": {"precision": "city", "latitude": 4.0, "longitude": 4.0},
            }
        )
        city_before = dict(rows[-1]["location"])

        report = assign_country_coordinates(rows, "test-run", geojson_path=geojson)

        first, second = rows[0]["location"], rows[1]["location"]
        self.assertEqual(report["generated"], 2)
        self.assertGreaterEqual(
            _haversine_meters(
                (first["latitude"], first["longitude"]),
                (second["latitude"], second["longitude"]),
            ),
            MIN_DISTANCE_METERS,
        )
        self.assertEqual(rows[-1]["location"], city_before)

    def test_generated_map_json_uses_country_point_without_mutating_source_events(self):
        geojson = Path(self.temp.name) / "india.geojson"
        feature = {
            "type": "Feature",
            "properties": {"admin": "India", "iso_a2": "IN"},
            "geometry": {
                "type": "Polygon",
                "coordinates": [[
                    [70.0, 5.0],
                    [90.0, 5.0],
                    [90.0, 30.0],
                    [70.0, 30.0],
                    [70.0, 5.0],
                ]],
            },
        }
        geojson.write_text(
            json.dumps({"type": "FeatureCollection", "features": [feature]}),
            encoding="utf-8",
        )
        source_event = event("country-event")
        source_event["primary_location"] = {
            "name": "India",
            "country": "India",
            "country_code": "IN",
            "precision": "country",
            "latitude": 20.0,
            "longitude": 77.0,
            "coordinate_is_approximate": True,
            "is_map_venue": True,
        }
        original_location = dict(source_event["primary_location"])
        client = self.client_with(response([self.korean_row("country-event")]))

        with patch.dict("os.environ", {"GEOPULSE_COUNTRY_GEOJSON": str(geojson)}):
            artifact = generate_map_display_events(
                [source_event],
                self.ctx,
                settings=self.settings,
                client_factory=lambda: client,
            )

        generated_location = artifact["events"][0]["location"]
        self.assertEqual(artifact["statistics"]["country_coordinates_generated"], 1)
        self.assertEqual(source_event["primary_location"], original_location)
        self.assertTrue(
            _geometry_contains(
                (generated_location["longitude"], generated_location["latitude"]),
                feature["geometry"],
            )
        )
        self.assertGreaterEqual(
            _haversine_meters(
                (generated_location["latitude"], generated_location["longitude"]),
                (20.0, 77.0),
            ),
            MIN_DISTANCE_METERS,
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
