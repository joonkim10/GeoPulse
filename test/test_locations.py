import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from analysis.geocoder import Geocoder, place, valid
from analysis.location_resolution import resolve, run


class Locations(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "cache.db"
        self.geo = Geocoder(self.db)
        self.addCleanup(self.geo.db.close)
        self.enterContext(
            patch(
                "analysis.location_resolution.extract_gliner_candidates",
                side_effect=lambda events: [
                    {
                        "model": "test-model",
                        "status": "success",
                        "chunks_scanned": 0,
                        "failed_chunks": 0,
                        "error_types": [],
                        "candidates": [],
                    }
                    for _ in events
                ],
            )
        )

    def event(self, title, *names, **article):
        e = {
            "event_id": "a",
            "title": title,
            "related_event_ids": ["b"],
            "articles": [{"uuid": "u", "title": title, **article}],
            "map_locations": [
                {
                    "name": n,
                    "label": "GPE",
                    "mentions": 2,
                    "reliability": "high",
                    "article_count": 1,
                }
                for n in names
            ],
        }
        self.audit = resolve(e, self.geo)
        return e

    def test_city_recovery(self):
        e = self.event("Earthquake hits Tokyo")
        self.assertEqual(e["location_status"], "RESOLVED")
        self.assertEqual(e["primary_location"]["country_code"], "JP")
        self.assertEqual(e["primary_location"]["evidence_article_ids"], ["u"])

    def test_many(self):
        e = self.event("Protests in Japan and Germany")
        self.assertEqual(e["location_status"], "MULTI_LOCATION")
        self.assertEqual(len(self.audit["accepted"]), 2)
        self.assertIsNone(e["primary_location"])

    def test_global(self):
        e = self.event("Global markets slump worldwide", "Japan")
        self.assertEqual(e["location_status"], "GLOBAL")
        self.assertIsNone(e["primary_location"])

    def test_names(self):
        for text, cc, precision in [
            ("Washington, D.C.", "US", "city"),
            ("Washington State", "US", "region"),
            ("Georgia near Tbilisi", "GE", "country"),
            ("Georgia near Atlanta", "US", "region"),
            ("London, Ontario", "CA", "city"),
            ("London, England", "GB", "city"),
            ("Paris, Texas", "US", "city"),
            ("Paris, France", "FR", "city"),
        ]:
            with self.subTest(text=text):
                event = self.event("Blast in " + text)
                p = event["map_locations"][0]
                if "near" in text:
                    self.assertEqual(event["primary_location"]["precision"], "city")
                self.assertEqual((p["country_code"], p["precision"]), (cc, precision))
        for text in ["Paris", "London", "Georgia", "Washington"]:
            self.assertIsNone(self.event("Blast in " + text)["primary_location"])

    def test_country_metadata(self):
        self.assertEqual(
            self.event("Blast in London", countries=["CA"])["primary_location"][
                "country_code"
            ],
            "CA",
        )

    def test_roles(self):
        e = self.event(
            "US officials mentioned Berlin. Blast in Tokyo affects Japan",
            "United States",
            "Berlin",
            "Tokyo",
            "Japan",
        )
        self.assertEqual(
            [p["location_role"] for p in e["map_locations"]],
            [
                "ACTOR_LOCATION",
                "CONTEXT_LOCATION",
                "EVENT_LOCATION",
                "AFFECTED_LOCATION",
            ],
        )
        self.assertEqual(e["primary_location"]["name"], "Tokyo")

    def test_body(self):
        self.assertIsNone(
            self.event(
                "Budget approved",
                "Berlin",
                body="The summit was held in Berlin last year.",
            )["primary_location"]
        )
        self.assertEqual(
            self.event(
                "Explosion kills three", body="Explosion in Berlin kills three."
            )["primary_location"]["name"],
            "Berlin",
        )

    def test_precision(self):
        self.assertEqual(
            self.event("Floods in Japan")["primary_location"]["precision"], "country"
        )
        self.assertEqual(
            self.event("Floods in Japan and Tokyo")["primary_location"]["precision"],
            "city",
        )

    def test_partial(self):
        self.assertEqual(
            self.event("Floods in Tokyo and Paris")["location_status"],
            "PARTIALLY_RESOLVED",
        )

    def test_missing(self):
        self.assertEqual(self.event("New information")["location_status"], "UNRESOLVED")

    @patch("analysis.geocoder.time.sleep")
    def test_failure(self, sleep):
        api = Mock(source="mock")
        api.search.side_effect = TimeoutError
        self.geo.provider = api
        self.assertIsNone(self.event("Blast in Noplace", "Noplace")["primary_location"])
        self.assertEqual(self.audit["decisions"][0]["attempts"], ["TimeoutError"] * 2)
        self.geo.lookup("noplace")
        self.assertEqual(api.search.call_count, 2)
        self.assertEqual(api.search.call_args.args[-1], 5)

    def test_cache(self):
        api = Mock(source="mock")
        api.search.return_value = [place("Example", "US", None, 1, 2, "exact", "mock")]
        self.geo.provider = api
        self.geo.lookup("EXAMPLE", "us")
        other = Geocoder(self.db, api, limit=0)
        self.addCleanup(other.db.close)
        self.assertTrue(other.lookup(" Example ", "US")[1]["cache_hit"])
        self.assertFalse(other.lookup("Example", "GB")[0])
        api.search.assert_called_once()

    def test_legacy_and_refs(self):
        e = self.event("Explosion in Tokyo", "Tokyo")
        loc = e["map_locations"][0]
        self.assertEqual(
            (loc["label"], loc["mentions"], loc["reliability"], loc["article_count"]),
            ("GPE", 2, "high", 1),
        )
        self.assertEqual(
            (e["event_id"], e["related_event_ids"], e["articles"][0]["uuid"]),
            ("a", ["b"], "u"),
        )
        self.assertEqual(self.audit["event_id"], "a")
        self.assertEqual(json.loads(json.dumps(e)), e)

    def test_coordinates(self):
        for x, y, ok in [
            (90, 180, True),
            (-90, -180, True),
            (91, 0, False),
            (0, -181, False),
            (float("nan"), 0, False),
        ]:
            self.assertEqual(
                valid(place("Example", "US", None, x, y, "district", "mock")), ok
            )

    @patch.dict(
        "os.environ",
        {
            "XAI_API_KEY": "location-test",
            "OPENAI_API_KEY": "other",
            "LOCATION_GROK_MODEL": "",
        },
    )
    @patch("openai.OpenAI")
    def test_llm(self, api):
        api.return_value.responses.create.return_value = SimpleNamespace(
            output_text='{"0":"EVENT_LOCATION","latitude":2}',
            usage=SimpleNamespace(input_tokens=100, output_tokens=10),
        )
        e = self.event("Tokyo in focus", "Tokyo")
        resolve(e, self.geo, 1)
        self.assertEqual(api.call_args.kwargs["base_url"], "https://api.x.ai/v1")
        self.assertEqual(api.call_args.kwargs["api_key"], "location-test")
        self.assertEqual(api.call_args.kwargs["max_retries"], 0)
        self.assertEqual(
            api.return_value.responses.create.call_args.kwargs["model"], "grok-4.7"
        )
        self.assertNotEqual(e["primary_location"]["latitude"], 2)
        self.assertGreater(self.geo.stats["estimated_cost_usd"], 0)

    @patch.dict("os.environ", {"GEONAMES_USERNAME": "", "LOCATION_LLM_LIMIT": "0"})
    def test_audit_api(self):
        import admin_server as admin

        path = self.db.with_name("location_extraction_audit.json")
        run([self.event("Blast in Tokyo")], path, self.db)
        with (
            patch.object(admin, "RAW_DIR", path.parent),
            patch.object(admin, "RUNS_DIR", path.parent / "runs"),
            patch.object(admin, "RUN_STATE", {"status": "completed"}),
        ):
            audit = admin._load_json_preview("location_extraction_audit")["content"]
            self.assertEqual(audit["statistics"]["resolved_events"], 1)
            self.assertTrue(audit["events"][0]["decisions"][0]["cache_hit"])

    def test_nested_venue(self):
        e = self.event(
            "Flooding in Tanzania’s Dar es Salaam", "Tanzania", "Dar es Salaam"
        )
        self.assertEqual(e["primary_location"]["name"], "Dar es Salaam")
        self.assertEqual(len(e["map_locations"]), 2)

    def test_actor_not_venue(self):
        e = self.event("Ukraine strikes bridge", "Ukraine")
        self.assertIsNone(e["primary_location"])
        self.assertEqual(e["map_locations"][0]["location_role"], "ACTOR_LOCATION")

    def test_provider_quota(self):
        import time

        api = Mock(source="geonames")
        self.geo.provider = api
        self.assertTrue(self.geo.reserve_credit())
        self.geo.db.executemany(
            "INSERT INTO geonames_requests VALUES (?)", [(time.time(),)] * 999
        )
        self.assertEqual(self.geo.lookup("Noplace")[1]["skipped"], "provider quota")
        api.search.assert_not_called()

    def test_global_secondary_venue(self):
        e = self.event("Global markets crash in Tokyo")
        self.assertEqual(e["location_status"], "GLOBAL")
        self.assertIsNone(e["primary_location"])
        self.assertFalse(e["map_locations"][0]["is_map_venue"])

    def test_conflict(self):
        e = self.event("Protests in London, Ontario and London, England")
        self.assertIsNone(e["primary_location"])
        self.assertEqual(
            self.audit["decisions"][0]["disambiguation"], "conflicting context"
        )
