"""No paid requests. Reproduce the production 400 and exercise location-only recovery."""

import io
import json
import os
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from analysis.geocoder import Geocoder
from analysis.location_api import RESULT, SCHEMA, get_client, inference_config
from analysis.location_fallback import geocode, run_fallback, validate
from analysis.location_resolution import previous_responses, resolve, run
from run_logging import run_with_file_logging


class BadRequestError(Exception):
    def __init__(self, status=400, code=None):
        self.status_code = status
        self.request_id = "req_test"
        self.body = {
            "error": {
                "message": "Response input messages must contain the word 'json' in some form to use 'text.format' of type 'json_object'.",
                "code": code,
                "param": "input",
            }
        }


def response(*rows):
    return SimpleNamespace(
        output_text=json.dumps({"results": rows}),
        status="completed",
        _request_id="req_ok",
        usage=SimpleNamespace(input_tokens=100, output_tokens=20),
    )


def result(token="0", **kwargs):
    return {
        "event_id": token,
        "location_name": "France",
        "city": "",
        "region": "",
        "country": "France",
        "country_code": "FR",
        "location_type": "country",
        "confidence": 0.9,
        "evidence": "France changes its approach",
        "reason": "domestic",
        **kwargs,
    }


def event(title="France changes its approach", i=0):
    return {
        "event_id": str(i),
        "title": title,
        "articles": [],
        "map_locations": [],
        "location_status": "UNRESOLVED",
        "primary_location": None,
    }


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(
            patch.dict(
                os.environ,
                # 아래에서 모의 처리하는 location_api.get_client는 기존 Grok 경로에서 사용한다.
                LOCATION_PIPELINE="legacy",
                LOCATION_LLM_BATCH_SIZE="3",
                LOCATION_LLM_LIMIT="10",
                LOCATION_LLM_RETRIES="1",
                LOCATION_LLM_WORKERS="2",
                LOCATION_GROK_MODEL="",
                GEONAMES_USERNAME="",
            )
        )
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
        self.log = self.enterContext(redirect_stdout(io.StringIO()))
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.geo = Geocoder(":memory:")
        self.addCleanup(self.geo.db.close)
        self.create = Mock()
        self.client = SimpleNamespace(responses=SimpleNamespace(create=self.create))
        self.get_client = self.enterContext(
            patch("analysis.location_api.get_client", return_value=self.client)
        )
        self.sleep = self.enterContext(patch("analysis.location_api.time.sleep"))

    def fallback(self, size=1):
        self.events = [event(i=i) for i in range(size)]
        self.audits = [{"initial_candidates": []} for e in self.events]
        return run_fallback(self.events, self.audits, self.geo)

    def test_original_bad_request_no_retry_no_fanout(self):
        self.create.side_effect = BadRequestError()
        calls = self.fallback(12)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.geo.stats["llm_retries"], 0)
        self.assertEqual(self.geo.stats["llm_failed_events"], 3)
        self.assertEqual(self.geo.stats["llm_skipped_events"], 9)
        self.assertEqual(calls[0]["param"], "input")
        self.assertEqual(calls[0]["request_id"], "req_test")
        self.assertEqual(calls[0]["http_status"], 400)
        self.assertIn("json_object", calls[0]["error_message"])
        self.assertEqual(self.audits[0]["unresolved_reason"], "bad_request")
        self.assertEqual(self.audits[-1]["unresolved_reason"], "circuit_open")
        self.assertEqual(
            self.geo.db.execute("SELECT count(*) FROM location_inference").fetchone()[
                0
            ],
            0,
        )

    def test_request_contract_regression(self):
        def api(**kw):
            fmt = kw["text"]["format"]
            if fmt["type"] == "json_object" and "json" not in kw["input"].lower():
                raise BadRequestError()
            self.assertEqual(fmt["type"], "json_schema")
            self.assertTrue(fmt["strict"])
            self.assertEqual(kw["model"], "grok-4.7")
            self.assertNotIn("service_tier", kw)
            self.assertNotIn("tools", kw)
            self.assertEqual(kw["reasoning"], {"effort": "medium"})
            self.assertNotIn("temperature", kw)
            self.assertFalse(kw["store"])
            for obj in (SCHEMA, RESULT):
                self.assertEqual(set(obj["required"]), set(obj["properties"]))
                self.assertFalse(obj["additionalProperties"])
            self.assertEqual(len(json.loads(kw["input"])["events"]), 1)
            return response(result())

        with self.assertRaises(BadRequestError):
            api(
                instructions="Return JSON",
                text={"format": {"type": "json_object"}},
                input="[]",
            )
        self.create.side_effect = api
        self.assertEqual(self.fallback()[0]["success_events"], 1)
        self.assertEqual(self.events[0]["primary_location"]["country_code"], "FR")
        self.assertEqual(self.fallback(), [])
        self.get_client.assert_called_once()

    def test_batch_keeps_good_rows_recovers_only_missing(self):
        self.create.side_effect = [
            response(result("2"), result("0")),
            response(result("1")),
        ]
        calls = self.fallback(3)
        self.assertEqual([c["batch_size"] for c in calls], [3, 1])
        self.assertEqual([c["success_events"] for c in calls], [2, 1])
        self.assertEqual(
            json.loads(self.create.call_args.kwargs["input"])["events"][0]["event_id"],
            "1",
        )
        self.assertTrue(all(e["location_status"] == "RESOLVED" for e in self.events))
        self.assertNotIn("llm_error", self.audits[1])
        self.assertEqual(self.geo.stats["llm_recovery_calls"], 1)
        self.assertEqual(self.geo.stats["input_tokens"], 200)
        self.assertEqual(self.geo.stats["output_tokens"], 40)
        self.assertAlmostEqual(self.geo.stats["estimated_cost_usd"], 0.00064)

    def test_default_batch_size_is_five(self):
        def api(**kwargs):
            events = json.loads(kwargs["input"])["events"]
            return response(*(result(item["event_id"]) for item in events))

        self.create.side_effect = api
        with patch.dict(os.environ):
            os.environ.pop("LOCATION_LLM_BATCH_SIZE", None)
            calls = self.fallback(6)

        self.assertEqual(sorted(call["batch_size"] for call in calls), [1, 5])

    def test_cost_uses_xai_ticks_and_cached_input_discount(self):
        first = response(result())
        first.usage.cost_in_usd_ticks = 12_345_678
        second = response(result("1"))
        second.usage.input_tokens_details = SimpleNamespace(cached_tokens=50)
        self.create.side_effect = [first, second]
        calls = self.fallback(2)
        self.assertAlmostEqual(calls[0]["estimated_cost_usd"], 0.0012345678)
        self.assertAlmostEqual(calls[1]["estimated_cost_usd"], 0.000245)
        self.assertAlmostEqual(self.geo.stats["estimated_cost_usd"], 0.0014795678)

    def test_missing_xai_key_does_not_use_openai_credentials(self):
        with (
            patch.dict(os.environ, OPENAI_API_KEY="unrelated", XAI_API_KEY=" "),
            patch("openai.OpenAI") as sdk,
            self.assertRaisesRegex(RuntimeError, "XAI_API_KEY"),
        ):
            get_client()
        sdk.assert_not_called()

    def test_no_grok_uses_cache_without_sending_unmatched_events(self):
        path = self.tmp / "audit.json"
        db = self.tmp / "geo.db"
        self.create.return_value = response(result())
        run([event()], path, db)
        self.get_client.reset_mock()
        events = [event(), event("No reported venue", 1)]
        self.assertEqual(run(events, path, db, use_grok=False), "success")
        self.get_client.assert_not_called()
        audit = json.loads(path.read_text())
        self.assertEqual(audit["provider"], "xai")
        self.assertEqual(audit["endpoint"], "https://api.x.ai/v1/responses")
        self.assertEqual(audit["stages"]["llm"], "disabled")
        self.assertEqual(
            [r["llm_status"] for r in audit["events"]], ["cached", "disabled"]
        )
        self.assertEqual(events[0]["primary_location"]["country_code"], "FR")

    def test_model_change_does_not_hit_another_models_cache(self):
        self.create.return_value = response(result())
        with patch.dict(os.environ, LOCATION_GROK_MODEL="grok-4.3"):
            call = self.fallback()[0]
            self.assertEqual(call["model"], "grok-4.3")
            self.assertEqual(
                self.create.call_args.kwargs["reasoning"], {"effort": "none"}
            )
            self.assertAlmostEqual(call["estimated_cost_usd"], 0.000175)
        self.fallback()
        self.assertEqual(self.create.call_count, 2)
        self.assertEqual(self.geo.stats["llm_cache_hits"], 0)

    def test_invalid_countries_never_create_coordinates_or_retry_good_event(self):
        # Exercise both rejection paths without guessing the rejected production values.
        rows = {
            "0": result("0"),
            "1": result("1", country_code=""),
            "2": result("2", country_code="DE", country="France"),
        }

        def respond(**kwargs):
            events = json.loads(kwargs["input"])["events"]
            return response(*(rows[event["event_id"]] for event in events))

        self.create.side_effect = respond
        calls = self.fallback(3)
        self.assertEqual([c["http_status"] for c in calls], [200, 200, 200])
        self.assertEqual(self.audits[0]["llm_calls"], [1])
        self.assertEqual(self.events[0]["location_status"], "RESOLVED")
        for audit, event_data in zip(self.audits[1:], self.events[1:], strict=True):
            self.assertEqual(len(audit["llm_calls"]), 2)
            self.assertEqual(audit["validation_error"], "invalid_country")
            self.assertEqual(audit["llm_status"], "failed")
            self.assertEqual(event_data["location_status"], "UNRESOLVED")
            self.assertIsNone(event_data["primary_location"])
            self.assertEqual(event_data["map_locations"], [])

    def test_east_jerusalem_country_alias_resolves_without_retry_and_replays(self):
        quote = "Settlers return to an East Jerusalem neighbourhood."
        e = event("Residents fight to stay")
        e.update(summary=quote, articles=[{"uuid": "source", "incipit": quote}])
        e["map_locations"] = [{"name": "East Jerusalem"}]
        self.create.return_value = response(
            result(
                location_type="city",
                location_name="East Jerusalem",
                city="East Jerusalem",
                country="Palestine",
                country_code="PS",
                evidence=quote,
            )
        )
        path = self.tmp / "audit.json"
        for expected in ("success", "cached"):
            self.assertEqual(run([e], path, self.tmp / "geo.db"), "success")
            audit = json.loads(path.read_text())
            self.assertEqual(audit["events"][0]["llm_status"], expected)
            self.assertEqual(audit["statistics"]["llm_validation_errors"], 0)
            p = e["primary_location"]
            self.assertEqual((p["name"], p["country_code"]), ("East Jerusalem", "PS"))
            self.assertEqual(p["country"], "Palestinian Territory")
            self.assertEqual(p["precision"], "city")
            self.assertEqual(p["evidence_article_ids"], ["source"])
        self.create.assert_called_once()
        entry = json.loads(self.create.call_args.kwargs["input"])["events"][0]
        self.assertEqual(
            entry["gazetteer"]["East Jerusalem"],
            {"type": "city", "country": "Palestinian Territory", "country_code": "PS"},
        )

    def test_country_labels_are_code_specific(self):
        quote = "New laws in Palestine"
        row = result(
            location_name="Palestine",
            country="State of Palestine",
            country_code="ps",
            evidence=quote,
        )
        accepted = validate(row, "0", quote)
        self.assertEqual(accepted["location_name"], "Palestinian Territory")
        self.assertEqual(geocode(accepted, self.geo)["country_code"], "PS")
        for name, code in [
            ("Palestine", "IL"),
            ("Palestine", "ZZ"),
            ("Palestinian", "PS"),
            ("England", "GB"),
            ("Georgia State", "GE"),
        ]:
            with (
                self.subTest(name=name, code=code),
                self.assertRaisesRegex(ValueError, "invalid_country"),
            ):
                validate(dict(row, country=name, country_code=code), "0", quote)
        with self.assertRaisesRegex(ValueError, "inconsistent_place"):
            validate(dict(row, location_name="Israel"), "0", quote)
        with self.assertRaisesRegex(ValueError, "missing_source_quote"):
            validate(row, "0", "News elsewhere")

    def test_palestine_homonym_requires_context_even_with_old_cache(self):
        city = self.geo.lookup("Palestine", "US")[0]
        country = self.geo.lookup("Palestinian Territory", "PS")[0]
        for name, options in [("palestine", city), ("palestinian territory", country)]:
            self.geo.db.execute(
                "INSERT INTO candidates VALUES (?, ?)",
                (json.dumps([1, name, "", None]), json.dumps(options)),
            )
        for suffix, expected in [
            ("", None),
            (", Texas", ("US", "city")),
            (", West Bank", ("PS", "country")),
        ]:
            with self.subTest(suffix=suffix):
                e = event("Rally in Palestine" + suffix)
                resolve(e, self.geo)
                p = e["primary_location"]
                self.assertEqual(p and (p["country_code"], p["precision"]), expected)
        quote = "Rally in Palestine, Texas"
        row = result(
            country_code="PS",
            country="Palestine",
            location_name="Palestine",
            evidence=quote,
        )
        self.assertIsNone(geocode(validate(row, "0", quote), self.geo))

    def test_region_fallback_respects_precision_and_role(self):
        for title, expected in [
            ("Road closures across the West Bank", "RESOLVED"),
            ("Officials send aid to the West Bank", "UNRESOLVED"),
        ]:
            with self.subTest(title=title):
                e = event(title)
                e["map_locations"] = [{"name": "West Bank", "label": "GPE"}]
                audit = resolve(e, self.geo)
                self.create.return_value = response(
                    result(
                        location_type="region",
                        location_name="West Bank",
                        region="West Bank",
                        country="Palestine",
                        country_code="PS",
                        evidence=title,
                    )
                )
                run_fallback([e], [audit], self.geo)
                self.assertEqual(e["location_status"], expected)
                if expected == "RESOLVED":
                    p = e["primary_location"]
                    self.assertEqual(
                        (p["country_code"], p["precision"]), ("PS", "country")
                    )
                    self.assertTrue(p["coordinate_is_approximate"])
                else:
                    self.assertIsNone(e["primary_location"])

    def test_confirmed_region_can_use_its_country_even_when_country_is_speaker(self):
        e = event("Japan warns of possible earthquakes after a tremor off Hokkaido")
        e["map_locations"] = [{"name": "Hokkaido"}, {"name": "Japan"}]
        audit = resolve(e, self.geo)
        self.assertEqual(audit["decisions"][1]["location_role"], "ACTOR_LOCATION")
        self.create.return_value = response(
            result(
                location_type="region",
                location_name="Hokkaido",
                region="Hokkaido",
                country="Japan",
                country_code="JP",
                evidence="a tremor off Hokkaido",
            )
        )
        run_fallback([e], [audit], self.geo)
        self.assertEqual(e["primary_location"]["country_code"], "JP")
        self.assertTrue(e["primary_location"]["coordinate_is_approximate"])

    def test_countryless_region_retries_as_unknown_without_coordinates(self):
        e = event("Data centres deepen water stress in Asia-Pacific")
        region = result(
            location_type="region",
            location_name="Asia-Pacific",
            region="Asia-Pacific",
            country="",
            country_code="",
            evidence=e["title"],
        )
        self.create.side_effect = [
            response(region),
            response(
                dict(
                    region,
                    location_type="unknown",
                    location_name="",
                    region="",
                    evidence="",
                )
            ),
        ]
        path = self.tmp / "audit.json"
        self.assertEqual(run([e], path, self.tmp / "geo.db"), "success")
        audit = json.loads(path.read_text())
        self.assertEqual(audit["statistics"]["llm_failed_events"], 0)
        self.assertEqual(audit["statistics"]["llm_recovery_calls"], 1)
        row = audit["events"][0]
        self.assertEqual(row["unresolved_reason"], "insufficient_evidence")
        self.assertEqual(
            row["country_validation_errors"],
            [{"call": 1, "location_type": "region", "country": "", "country_code": ""}],
        )
        self.assertEqual(e["location_status"], "UNRESOLVED")
        self.assertIsNone(e["primary_location"])
        schema = self.create.call_args.kwargs["text"]["format"]["schema"]
        located, unlocated = schema["properties"]["results"]["items"]["anyOf"]
        self.assertNotIn("", located["properties"]["country_code"]["enum"])
        self.assertIn("PS", located["properties"]["country_code"]["enum"])
        self.assertEqual(unlocated["properties"]["country_code"]["enum"], [""])

    def test_duplicates_and_unrelated_quotes_are_not_cached(self):
        self.create.return_value = response(
            result(), result(), result("1", evidence="France is unrelated")
        )
        with patch.dict(os.environ, LOCATION_LLM_RETRIES="0"):
            self.fallback(2)
        self.assertEqual(
            [a["validation_error"] for a in self.audits],
            ["duplicate_result", "missing_source_quote"],
        )
        self.assertEqual(
            self.geo.db.execute("SELECT count(*) FROM location_inference").fetchone()[
                0
            ],
            0,
        )

    def test_authorization_and_quota_stop(self):
        for status, code, reason in [
            (401, None, "authentication_failed"),
            (403, None, "permission_denied"),
            (429, "insufficient_quota", "insufficient_quota"),
        ]:
            with self.subTest(status=status):
                self.create.side_effect = BadRequestError(status, code)
                calls = self.fallback(7)
                self.assertEqual(len(calls), 1)
                self.assertEqual(self.audits[0]["failure_reason"], reason)
                self.assertEqual(self.audits[-1]["circuit_reason"], reason)
        self.sleep.assert_not_called()

    def test_transient_retry_backoff_and_breaker(self):
        self.create.side_effect = BadRequestError(429, "rate_limit_exceeded")
        with patch.dict(os.environ, LOCATION_LLM_RETRIES="3"):
            calls = self.fallback(12)
        self.assertEqual(len(calls), 3)
        self.assertEqual(self.sleep.call_args_list, [call(1), call(2)])
        self.assertEqual(self.audits[-1]["circuit_reason"], "repeated_request_error")

    def test_network_and_server_errors_retry_then_succeed(self):
        self.create.side_effect = [
            TimeoutError(),
            BadRequestError(503),
            response(result()),
        ]
        with patch.dict(os.environ, LOCATION_LLM_RETRIES="2"):
            calls = self.fallback()
        self.assertEqual([c["http_status"] for c in calls], [None, 503, 200])
        self.assertEqual(self.geo.stats["llm_failed_events"], 0)
        self.assertNotIn("failure_reason", self.audits[0])

    def test_parallel_cap_and_quota(self):
        barrier = threading.Barrier(2, timeout=3)

        def api(**kw):
            token = json.loads(kw["input"])["events"][0]["event_id"]
            if token != "0":
                barrier.wait()
            return response(result(token))

        self.create.side_effect = api
        with patch.dict(
            os.environ, LOCATION_LLM_LIMIT="3", LOCATION_LLM_BATCH_SIZE="1"
        ):
            self.assertEqual(len(self.fallback(6)), 3)
        self.assertEqual(self.geo.stats["llm_skipped_events"], 3)
        self.assertEqual(self.audits[-1]["failure_reason"], "api_call_limit")

    def test_missing_key_and_disabled(self):
        self.get_client.side_effect = RuntimeError("XAI_API_KEY is not configured")
        self.assertEqual(self.fallback(), [])
        self.assertEqual(self.audits[0]["failure_reason"], "client_configuration_error")
        with patch.dict(os.environ, LOCATION_LLM_LIMIT="0"):
            self.assertEqual(self.fallback(), [])
        self.get_client.assert_called_once()
        self.assertEqual(self.audits[0]["failure_reason"], "llm_disabled")

    def test_redaction_and_stage_status(self):
        self.client.base_url = "https://user:secretpass@api.example/v1?token=password"
        exc = BadRequestError()
        exc.body["error"]["message"] = (
            "keyhere xai-test-key sk-test-key Authorization: Bearer privateToken api_key=anotherSecret"
        )
        self.create.side_effect = exc
        path = self.tmp / "audit.json"
        with patch.dict(os.environ, XAI_API_KEY="keyhere"):
            self.assertEqual(
                run([event(), event("Blast in Tokyo", 1)], path, self.tmp / "geo.db"),
                "partial_failure",
            )
        raw = path.read_text() + self.log.getvalue()
        for secret in (
            "keyhere",
            "xai-test-key",
            "sk-test-key",
            "privateToken",
            "anotherSecret",
            "password",
            "secretpass",
        ):
            self.assertNotIn(secret, raw)
        audit = json.loads(path.read_text())
        self.assertEqual(audit["stages"]["llm"], "failed")
        self.assertEqual(audit["statistics"]["llm_errors"], 1)
        self.assertEqual(audit["endpoint"], "https://api.example/v1/responses")
        self.assertEqual(run([event()], path, self.tmp / "geo.db"), "failed")
        self.assertEqual(
            run_with_file_logging(
                lambda: SimpleNamespace(run_status="partial_failure"),
                log_path=self.tmp / "test.log",
            ),
            3,
        )
        self.assertNotIn("Run completed", (self.tmp / "test.log").read_text())

    def test_grounding_and_precision(self):
        row = result(city="Paris", location_name="Paris", location_type="city")
        self.assertEqual(geocode(row, self.geo)["precision"], "country")
        self.assertIsNone(geocode(dict(row, evidence="Blast in Paris"), self.geo))
        self.assertIsNone(geocode(dict(row, evidence="Nothing relevant"), self.geo))
        self.assertEqual(
            geocode(dict(row, evidence="Blast in Paris, France"), self.geo)[
                "precision"
            ],
            "city",
        )
        self.assertIsNone(
            geocode(dict(row, city="Madrid", evidence="Blast in Madrid"), self.geo)
        )
        self.assertIsNone(
            geocode(dict(row, evidence="global", location_type="global"), self.geo)
        )

    def test_actor_cannot_be_promoted_by_model(self):
        e = event("France warns of risks abroad")
        e["map_locations"] = [{"name": "France"}]
        audit = resolve(e, self.geo)
        self.create.return_value = response(result(evidence=e["title"]))
        run_fallback([e], [audit], self.geo)
        self.assertIsNone(e["primary_location"])
        self.assertEqual(audit["unresolved_reason"], "conflicting_role_or_geography")
        self.assertIsNone(e["map_locations"][0]["latitude"])

    def test_parliament_and_global(self):
        e = event("UK PM Burnham says half-size senate to replace House of Lords")
        g = event("Global markets slump in Tokyo", 1)
        audits = [resolve(x, self.geo) for x in (e, g)]
        self.assertEqual(run_fallback([e, g], audits, self.geo), [])
        self.assertEqual(e["primary_location"]["country_code"], "GB")
        self.assertEqual(e["primary_location"]["precision"], "country")
        self.assertEqual(g["location_status"], "GLOBAL")
        self.assertTrue(all(p["longitude"] is None for p in g["map_locations"]))
        self.get_client.assert_not_called()

    def test_replay_uses_no_old_coordinates(self):
        e = event("Developments in Tokyo")
        e["map_locations"] = [
            {"name": "Tokyo", "latitude": 0, "longitude": 0, "is_map_venue": True}
        ]
        resolve(e, self.geo)
        self.assertIsNone(e["primary_location"])
        self.assertIsNone(e["map_locations"][0]["longitude"])

    def test_hypothetical_and_impact_are_not_map_venues(self):
        e = event("China warns Japan about Taiwan")
        e["summary"] = (
            "Officials warned of the dangers a Chinese attack on Taiwan would pose."
        )
        e["map_locations"] = [{"name": name} for name in ("China", "Japan", "Taiwan")]
        resolve(e, self.geo)
        self.assertIsNone(e["primary_location"])
        self.assertEqual(e["map_locations"][2]["location_role"], "CONTEXT_LOCATION")
        e = event("Storm in Tokyo affects Japan")
        e["map_locations"] = [{"name": "Tokyo"}, {"name": "Japan"}]
        resolve(e, self.geo)
        self.assertEqual(e["map_locations"][1]["location_role"], "AFFECTED_LOCATION")
        self.assertIsNone(e["map_locations"][1]["latitude"])

    def test_rate_jurisdiction_not_comparison_or_bank_homonym(self):
        e = event("Interest rates held at 4% in close vote")
        e["map_locations"] = [
            {"name": n} for n in ("United Kingdom", "United States", "Bank")
        ]
        e["articles"] = [
            {
                "body": "Interest rates have been held by the Bank of England. "
                "The European Central Bank raised rates and the Fed increased US interest rates."
            }
        ]
        resolve(e, self.geo)
        self.assertEqual(e["primary_location"]["country_code"], "GB")
        self.assertEqual(len(e["map_locations"]), 2)

    def test_city_confirmed_in_headline_and_body(self):
        e = event("How Tulum's tourism boom went bust")
        resolve(e, self.geo)
        self.assertEqual(e["primary_location"]["name"], "Tulum")
        e = event("Eight people die as floods hit Tanzania's main city")
        e["articles"] = [
            {
                "uuid": "a",
                "body": "The flooding affected several neighbourhoods in Dar es Salaam.",
            }
        ]
        e["map_locations"] = [{"name": "Dar es Salaam"}, {"name": "Tanzania"}]
        resolve(e, self.geo)
        self.assertEqual(e["primary_location"]["name"], "Dar es Salaam")
        self.assertEqual(e["primary_location"]["evidence_article_ids"], ["a"])
        shanghai = result(
            city="Shanghai",
            location_name="Shanghai",
            location_type="city",
            country="China",
            country_code="CN",
            region="Shanghai",
            evidence="Shanghai's luxury malls",
        )
        self.assertEqual(geocode(shanghai, self.geo)["precision"], "city")

    def test_partial_venue_survives_model_response(self):
        e = event("Floods in Tokyo and Paris")
        audit = resolve(e, self.geo)
        self.assertEqual(e["location_status"], "PARTIALLY_RESOLVED")
        self.create.return_value = response(
            result(
                city="Paris",
                location_type="city",
                location_name="Paris",
                evidence=e["title"],
            )
        )
        run_fallback([e], [audit], self.geo)
        self.assertEqual(e["primary_location"]["name"], "Tokyo")
        self.assertEqual(e["location_status"], "PARTIALLY_RESOLVED")

    def test_incomplete_and_invalid_json_retain_usage(self):
        bad = response(result())
        bad.status = "incomplete"
        malformed = response(result())
        malformed.output_text = "[]"
        self.create.side_effect = [bad, malformed]
        calls = self.fallback()
        self.assertEqual([c["error"] for c in calls], ["invalid_response"] * 2)
        self.assertEqual(self.geo.stats["input_tokens"], 200)
        self.assertEqual(self.audits[0]["unresolved_reason"], "invalid_response")
        self.assertEqual(
            self.geo.db.execute("SELECT count(*) FROM location_inference").fetchone()[
                0
            ],
            0,
        )

    def test_geo_provider_no_repeat_on_bad_request(self):
        import requests

        provider = self.geo.provider = Mock(source="mock")
        provider.search.side_effect = requests.HTTPError(
            response=SimpleNamespace(status_code=400)
        )
        self.geo.lookup("UnrecognizedPlace")
        self.geo.lookup("UnrecognizedPlace")
        provider.search.assert_called_once()
        self.assertEqual(self.geo.stats["geocoding_errors"], 1)

    def test_dateline_alone_never_locates_event(self):
        e = event("Officials release forecast")
        quote = "TOKYO: Officials announced a decision."
        e["articles"] = [{"body": quote}]
        e["map_locations"] = [{"name": "Tokyo"}]
        audit = resolve(e, self.geo)
        self.create.return_value = response(
            result(
                location_type="city",
                location_name="Tokyo",
                city="Tokyo",
                country="Japan",
                country_code="JP",
                evidence=quote,
            )
        )
        run_fallback([e], [audit], self.geo)
        self.assertIsNone(e["primary_location"])
        self.assertEqual(audit["decisions"][0]["role_reason"], "dateline")
        self.assertEqual(audit["unresolved_reason"], "conflicting_role_or_geography")

    def test_exact_historical_quote_is_not_current_evidence(self):
        e = event("Bank reconsiders forecasts")
        quote = "The bank introduced the measure back in 2012 in France."
        e["articles"] = [{"body": quote}]
        audit = resolve(e, self.geo)
        self.create.return_value = response(result(evidence=quote))
        run_fallback([e], [audit], self.geo)
        self.assertIsNone(e["primary_location"])
        self.assertEqual(audit["unresolved_reason"], "conflicting_role_or_geography")

    def test_dateline_only_qualifies_independent_region(self):
        e = event("President discusses dispute")
        e["articles"] = [
            {
                "body": "WEST PALM BEACH, Florida: President discusses dispute. "
                "The president's comments, made to reporters at his estate in Florida, concerned the dispute."
            }
        ]
        e["map_locations"] = [{"name": "Florida"}, {"name": "West Palm Beach"}]
        resolve(e, self.geo)
        self.assertEqual(e["primary_location"]["name"], "Florida")
        self.assertEqual(e["primary_location"]["precision"], "region")
        self.assertFalse(e["map_locations"][1]["is_map_venue"])

    def test_forecast_comparison_is_not_a_past_event(self):
        e = event("Central bank raises growth outlook")
        quote = "Growth in France will be stronger than previously forecast."
        e["articles"] = [{"body": quote}]
        audit = resolve(e, self.geo)
        self.create.return_value = response(result(evidence=quote))
        run_fallback([e], [audit], self.geo)
        self.assertEqual(e["primary_location"]["country_code"], "FR")

    def test_single_sentence_recovery_revalidates_without_new_batch(self):
        events = [event(i=0), event("France changes its approach to transport", i=1)]
        audits = [{"initial_candidates": []} for _ in events]
        prior = {
            "0": {
                "llm_status": "success",
                "llm_fallback": result(),
                "initial_candidates": [],
            },
            "1": {"validation_error": "missing_source_quote"},
        }
        self.create.return_value = response(result("1", evidence="0"))
        calls = run_fallback(events, audits, self.geo, previous=prior)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["recovery"], "source_selection")
        self.assertEqual(self.geo.stats["llm_replayed_events"], 1)
        self.assertEqual(audits[1]["llm_fallback"]["evidence"], events[1]["title"])
        self.assertEqual(self.geo.stats["llm_resolved_events"], 2)

    def test_resume_rejects_different_sources(self):
        old = event()
        (self.tmp / "entity_enriched_events.json").write_text(json.dumps([old]))
        (self.tmp / "location_extraction_audit.json").write_text(
            json.dumps(
                {
                    "run_id": "a",
                    **inference_config(),
                    "events": [{"event_id": "0"}],
                }
            )
        )
        self.assertIn("0", previous_responses(self.tmp, "a", [old]))
        with self.assertRaises(ValueError):
            previous_responses(self.tmp, "a", [event("Different input")])
        with self.assertRaises(ValueError):
            previous_responses(self.tmp, "b", [old])
        path = self.tmp / "location_extraction_audit.json"
        audit = json.loads(path.read_text())
        for change in (
            {"provider": "openai"},
            {"model": "gpt-6-luna"},
            {"reasoning_effort": "high"},
        ):
            path.write_text(json.dumps(audit | change))
            with self.assertRaises(ValueError):
                previous_responses(self.tmp, "a", [old])
