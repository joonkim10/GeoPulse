"""Offline tests for the single-file GeoPulse staged fallback. No credentials needed."""

import io
import json
import os
import sqlite3
import tempfile
import unittest
from collections import Counter
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import config
from analysis import location_fallback as f
from analysis import location_resolution

ONE = "https://www.bbc.com/news/articles/show"
TWO = "https://apnews.com/article/show"
TITLE = "Winter trade fair attracts visitors"
QUOTE = "The winter trade fair opened in France on Sunday."
OTHER = "Visitors came to the winter trade fair in France this week."


def event(i=0):
    return {
        "event_id": f"evt-{i}",
        "title": TITLE,
        "summary": "",
        "map_locations": [],
        "location_status": "UNRESOLVED",
        "primary_location": None,
        "articles": [
            {
                "uuid": f"article-{i}",
                "title": TITLE,
                "original_url": ONE,
                "publisher": "BBC",
                "published_at": "2026-12-18T09:00:00Z",
                "body": "",
            }
        ],
    }


def result(n, token="0", located=False, **changes):
    r = {
        "event_id": token,
        "location_name": "France" if located else "",
        "city": "",
        "region": "",
        "country": "France" if located else "",
        "country_code": "FR" if located else "",
        "location_type": "country" if located else "unknown",
        "confidence": 0.9,
        "evidence": QUOTE if located else "",
        "reason": "test",
    }
    if n == 2:
        r["stage3_required"] = not located
    else:
        r.update(searchable=True, source_url=ONE if located else "")
    if n >= 4:
        r.update(
            second_url=TWO if located else "", second_evidence=OTHER if located else ""
        )
    return r | changes


def answer(*rows, search=True, citations=(ONE, TWO)):
    text = json.dumps({"results": rows})
    output = [{"type": "web_search_call", "status": "completed"}] if search else []
    output.append(
        {
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": text}],
        }
    )
    return SimpleNamespace(
        output_text=text,
        status="completed",
        output=output,
        citations=citations,
        usage=SimpleNamespace(input_tokens=200, output_tokens=100),
    )


def answer_with_intermediate_search_messages(*final_rows, citations=(ONE, TWO)):
    """Simulate Grok's JSON-bearing messages emitted before and after tool calls."""
    intermediate = json.dumps({"results": [result(4, located=False)]})
    final = json.dumps({"results": final_rows})

    def message(text):
        return {
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": text}],
        }

    output = [
        message(intermediate),
        {"type": "web_search_call", "status": "completed"},
        message(intermediate),
        {"type": "web_search_call", "status": "completed"},
        message(final),
    ]
    return SimpleNamespace(
        output_text=final,
        status="completed",
        output=output,
        citations=citations,
        usage=SimpleNamespace(input_tokens=200, output_tokens=100),
    )


class StagedTests(unittest.TestCase):
    def setUp(self):
        # 기존 4단계 검증 테스트는 Grok 검색을 명시적으로 켠 상태에서 실행한다.
        self.enterContext(
            patch.object(config, "LOCATION_STAGE4_GROK_SEARCH_ENABLED", True)
        )
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "LOCATION_PIPELINE": "staged",
                    "LOCATION_LLM_LIMIT": "40",
                    "LOCATION_LLM_RETRIES": "0",
                    "LOCATION_WEB_PAGE_LIMIT": "8",
                    "LOCATION_GPT_BATCH_SIZE": "8",
                    "LOCATION_SEARCH_BATCH_SIZE": "3",
                    "LOCATION_GPT_MODEL": "gpt-6-luna",
                    "LOCATION_GPT_EFFORT": "none",
                    "LOCATION_SEARCH_MODEL": "gpt-6.1-terra",
                    "LOCATION_SEARCH_EFFORT": "medium",
                    "LOCATION_GPT_LIMIT": "40",
                    "LOCATION_SEARCH_LIMIT": "40",
                    "LOCATION_VERIFY_LIMIT": "40",
                    "LOCATION_GPT_WORKERS": "1",
                    "LOCATION_SEARCH_WORKERS": "1",
                    "LOCATION_VERIFY_WORKERS": "1",
                },
            )
        )
        self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(
            patch(
                "socket.socket.connect",
                side_effect=AssertionError("No network in tests"),
            )
        )
        self.enterContext(patch.object(f.time, "sleep"))
        self.enterContext(patch.object(f, "index", return_value={}))
        self.enterContext(
            patch.object(f, "countries", return_value={"FR": {"name": "France"}})
        )
        self.enterContext(
            patch.object(f, "country_names", return_value={"France", "French"})
        )
        self.enterContext(patch.object(f, "country_labels", return_value={"France"}))
        self.enterContext(
            patch.object(
                f, "valid", side_effect=lambda p: p.get("latitude") is not None
            )
        )
        self.http = self.enterContext(
            patch.object(
                f,
                "_download",
                side_effect=lambda u: {ONE: QUOTE, TWO: OTHER}.get(u, ""),
            )
        )
        self.send = Mock()
        self.client = self.enterContext(
            patch.object(
                f,
                "_client",
                side_effect=lambda stage: SimpleNamespace(
                    responses=SimpleNamespace(create=self.send),
                    close=Mock(),
                    base_url="https://api.openai.com/v1"
                    if stage.provider == "openai"
                    else "https://api.x.ai/v1",
                ),
            )
        )
        self.geo = SimpleNamespace(
            db=sqlite3.connect(":memory:"),
            stats=Counter(),
            lookup=lambda n, cc: (
                [
                    {
                        "name": "France",
                        "latitude": 46.0,
                        "longitude": 2.0,
                        "country_code": "FR",
                        "country": "France",
                        "precision": "country",
                        "geocoding_source": "fixture",
                        "admin_region": None,
                    }
                ],
                {},
            ),
        )
        self.addCleanup(self.geo.db.close)

    def process(self, *events, **kw):
        self.events = list(events) or [event()]
        self.audit = [{"initial_candidates": []} for _ in self.events]
        return f.run_fallback(self.events, self.audit, self.geo, **kw)

    def test_gpt_only_and_cache(self):
        e = event()
        e["articles"][0]["body"] = QUOTE
        self.send.return_value = answer(result(2, located=True), search=False)
        calls = self.process(e)
        self.assertEqual([c["stage"] for c in calls], [2])
        self.assertNotIn("tools", self.send.call_args.kwargs)
        self.assertEqual(self.events[0]["primary_location"]["country_code"], "FR")
        self.assertIs(self.audit[0]["stage3_required"], False)
        e2 = event()
        e2["articles"][0]["body"] = QUOTE
        self.assertEqual(self.process(e2, use_grok=False), [])
        self.assertEqual(self.audit[0]["llm_status"], "cached")
        self.assertIs(self.audit[0]["stage3_required"], False)
        self.assertEqual(self.send.call_count, 1)

    def test_local_stage2_closes_transport_after_success(self):
        # Use the real local adapter, not the generic fake with close() in setUp.
        from analysis import local_llm

        with (
            patch.dict(os.environ, GEOPULSE_LOCAL_LLM_BASE_URL="http://localhost:18765/v1"),
            patch.object(local_llm, "OpenAI") as sdk_factory,
            patch.object(local_llm._Responses, "create") as create,
        ):
            adapter = local_llm.LocalResponsesClient(allow_cloud_fallback=False)
            self.client.side_effect = None
            self.client.return_value = adapter
            create.return_value = answer(result(2, located=True), search=False)
            e = event()
            e["articles"][0]["body"] = QUOTE
            calls = self.process(e)
            self.assertEqual([c["stage"] for c in calls], [2])
            self.assertEqual(calls[0]["success_events"], 1)
            self.assertEqual(e["primary_location"]["country_code"], "FR")
            sdk_factory.return_value.close.assert_called_once_with()

    def test_local_stage2_closes_transport_on_processing_error(self):
        from analysis import local_llm

        with (
            patch.dict(os.environ, GEOPULSE_LOCAL_LLM_BASE_URL="http://localhost:18765/v1"),
            patch.object(local_llm, "OpenAI") as sdk_factory,
            patch.object(local_llm._Responses, "create", return_value=answer(result(2), search=False)),
            patch.object(f, "_accept_batch", side_effect=RuntimeError("processing failed")),
        ):
            adapter = local_llm.LocalResponsesClient(allow_cloud_fallback=False)
            self.client.side_effect = None
            self.client.return_value = adapter
            with self.assertRaisesRegex(RuntimeError, "processing failed"):
                self.process()
            sdk_factory.return_value.close.assert_called_once_with()

    @patch.object(config, "LOCATION_SEARCH_SOURCE_VALIDATION_ENABLED", True)
    def test_search_when_gpt_cannot_locate(self):
        self.send.side_effect = [answer(result(2)), answer(result(3, located=True))]
        calls = self.process()
        self.assertEqual([c["provider"] for c in calls], ["openai", "openai"])
        self.assertEqual(calls[-1]["model"], "gpt-6.1-terra")
        self.assertEqual(self.send.call_args.kwargs["reasoning"], {"effort": "medium"})
        self.assertEqual(self.send.call_args.kwargs["tools"], [{"type": "web_search"}])
        self.assertNotIn("include", self.send.call_args.kwargs)
        self.assertEqual(self.events[0]["primary_location"]["evidence_urls"], [ONE])
        self.assertEqual(self.events[0]["primary_location"]["evidence_article_ids"], [])
        self.assertEqual(self.process(), [])
        self.assertEqual(self.http.call_count, 1)
        self.assertEqual(self.audit[0]["resolved_stage"], 3)
        self.assertIs(self.audit[0]["stage3_required"], True)

    def test_stage3_uses_openai_and_stage4_remains_xai(self):
        stage2, stage3, stage4 = tuple(f._stages(40))
        self.assertEqual((stage2.provider, stage2.model), ("openai", "gpt-6-luna"))
        self.assertEqual(
            (stage3.provider, stage3.model, stage3.effort, stage3.batch),
            ("openai", "gpt-6.1-terra", "medium", 3),
        )
        self.assertEqual((stage4.provider, stage4.model), ("xai", "grok-4.7"))
        with patch.dict(
            os.environ,
            {"OPENAI_API_KEY": "test-openai-key", "XAI_API_KEY": "test-xai-key"},
        ):
            openai_client = f._client(stage3)
            xai_client = f._client(stage4)
        self.assertEqual(
            str(openai_client.base_url).rstrip("/"), "https://api.openai.com/v1"
        )
        self.assertEqual(str(xai_client.base_url).rstrip("/"), "https://api.x.ai/v1")
        openai_client.close()
        xai_client.close()

    @patch.object(config, "LOCATION_SEARCH_SOURCE_VALIDATION_ENABLED", True)
    def test_two_source_verification(self):
        self.send.side_effect = [
            answer(result(2)),
            answer(result(3)),
            answer(result(4, located=True)),
        ]
        calls = self.process()
        self.assertEqual([c["stage"] for c in calls], [2, 3, 4])
        self.assertEqual(calls[-1]["batch_size"], 1)
        self.assertEqual(
            self.events[0]["primary_location"]["evidence_urls"], [ONE, TWO]
        )
        self.assertEqual(self.geo.stats["llm_success_events"], 1)
        self.assertEqual(self.geo.stats["llm_api_calls"], 3)

    @patch.object(config, "LOCATION_SEARCH_SOURCE_VALIDATION_ENABLED", True)
    def test_stage4_uses_only_final_message_after_last_search(self):
        self.send.side_effect = [
            answer(result(2), search=False),
            answer(result(3)),
            answer_with_intermediate_search_messages(result(4, located=True)),
        ]

        calls = self.process()

        self.assertEqual([call["stage"] for call in calls], [2, 3, 4])
        self.assertEqual(self.events[0]["location_status"], "RESOLVED")
        self.assertEqual(self.audit[0]["resolved_stage"], 4)
        self.assertEqual(self.geo.stats["llm_api_errors"], 0)

    @patch.object(config, "LOCATION_SEARCH_SOURCE_VALIDATION_ENABLED", True)
    def test_one_publisher_twice(self):
        self.http.side_effect = None
        self.http.return_value = QUOTE + " " + OTHER
        self.send.side_effect = [
            answer(result(2)),
            answer(result(3)),
            answer(result(4, located=True, second_url=ONE)),
        ]
        self.process()
        self.assertEqual(self.audit[0]["failure_reason"], "not_independent")
        self.assertIsNone(self.events[0]["primary_location"])

    def test_unknown_not_cached(self):
        self.send.return_value = answer(result(2, stage3_required=False))
        self.process()
        self.process()
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(
            self.geo.db.execute("select count(*) from location_inference").fetchone()[
                0
            ],
            0,
        )

    def test_only_approved_unresolved_events_get_stage3_coordinates(self):
        e = event()
        e["articles"][0]["body"] = QUOTE
        denied = event(2)
        denied["articles"][0]["body"] = QUOTE
        self.send.side_effect = [
            answer(
                result(2, located=True, stage3_required=True),
                result(2, "1"),
                result(2, "2", located=True, confidence=0.4),
                result(2, "3", stage3_required=False),
            ),
            answer(result(3, "1", True)),
        ]
        calls = self.process(e, event(1), denied, event(3))
        self.assertEqual([c["stage"] for c in calls], [2, 3])
        self.assertEqual([c["batch_size"] for c in calls], [4, 1])
        inputs = json.loads(self.send.call_args.kwargs["input"])["events"]
        self.assertEqual([item["event_id"] for item in inputs], ["1"])
        self.assertEqual(
            [a.get("resolved_stage") for a in self.audit], [2, 3, None, None]
        )
        self.assertEqual(self.events[1]["primary_location"]["latitude"], 46.0)
        self.assertEqual(self.events[1]["primary_location"]["longitude"], 2.0)
        self.assertIsNone(self.events[2]["primary_location"])
        self.assertIsNone(self.events[3]["primary_location"])

    def test_missing_or_non_boolean_stage3_decision_cannot_trigger_search(self):
        missing = result(2)
        del missing["stage3_required"]
        for row in (missing, result(2, stage3_required="true")):
            with self.subTest(row=row):
                self.send.return_value = answer(row)
                calls = self.process()
                self.assertEqual([c["stage"] for c in calls], [2])
                self.assertEqual(calls[0]["error_code"], "schema_validation_error")
                self.assertNotIn("stage3_required", self.audit[0])
                self.assertIsNone(self.events[0]["primary_location"])

    def test_search_disabled(self):
        self.assertEqual(self.process(use_grok=False), [])
        self.assertEqual(self.audit[0]["llm_status"], "disabled")
        with patch.dict(os.environ, LOCATION_LLM_LIMIT="0"):
            self.assertEqual(self.process(), [])
        self.client.assert_not_called()
        self.http.assert_not_called()

    def test_positive_cache_ignores_changed_input(self):
        e = event()
        e["articles"][0]["body"] = QUOTE
        self.send.return_value = answer(result(2, located=True))
        self.process(e)
        self.process(event(), use_grok=False)
        self.assertEqual(self.audit[0]["llm_status"], "disabled")

    def test_unsupported_quotes_rejected(self):
        self.send.return_value = answer(result(2, located=True))
        self.process()
        self.assertEqual(self.audit[0]["failure_reason"], "missing_source_quote")
        self.http.assert_not_called()

    @patch.object(config, "LOCATION_SEARCH_SOURCE_VALIDATION_ENABLED", True)
    def test_citation_required(self):
        self.send.side_effect = [
            answer(result(2)),
            answer(result(3, located=True), citations=[]),
            answer(result(4, located=True), citations=[]),
        ]
        self.process()
        self.http.assert_not_called()
        self.assertEqual(self.audit[0]["failure_reason"], "uncited_source")

    def test_search_not_executed(self):
        self.send.side_effect = [
            answer(result(2)),
            answer(result(3, located=True), search=False),
            answer(result(4, located=True), search=False),
        ]
        self.process()
        self.http.assert_not_called()
        self.assertIsNone(self.events[0]["primary_location"])
        self.assertEqual(self.audit[0]["failure_reason"], "web_search_not_executed")

    @patch.object(config, "LOCATION_SEARCH_SOURCE_VALIDATION_ENABLED", True)
    def test_reject_wrong_web_quote(self):
        self.http.side_effect = None
        self.http.return_value = "Another article"
        self.send.side_effect = [
            answer(result(2)),
            answer(result(3, located=True)),
            answer(result(4, located=True)),
        ]
        self.process()
        self.assertEqual(self.audit[0]["failure_reason"], "unverified_source_quote")
        self.assertIsNone(self.events[0]["primary_location"])

    def test_search_validation_setting_in_log_and_audit(self):
        self.enterContext(patch.object(location_resolution, "extract_gliner_candidates", return_value=[{}]))
        directory = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(directory) / "location_extraction_audit.json"
        for enabled, status in ((False, "skipped_by_config"), (True, "verified")):
            with (
                self.subTest(enabled=enabled),
                patch.object(
                    config, "LOCATION_SEARCH_SOURCE_VALIDATION_ENABLED", enabled
                ),
                patch.dict(os.environ, GEONAMES_USERNAME=""),
                redirect_stdout(io.StringIO()) as log,
            ):
                self.http.reset_mock()
                self.send.side_effect = [
                    answer(result(2)),
                    answer(result(3, located=True)),
                ]
                location_resolution.run([event()], path, cache=":memory:")
                audit = json.loads(path.read_text(encoding="utf-8"))
                self.assertIn(
                    f"LOCATION_SEARCH_SOURCE_VALIDATION_ENABLED={enabled}",
                    log.getvalue(),
                )
                self.assertIs(audit["search_source_validation_enabled"], enabled)
                stages = audit["events"][0]["location_stages"]
                self.assertNotIn("source_validation", stages["2"])
                self.assertEqual(stages["3"]["source_validation"], status)
                self.assertTrue(stages["3"]["accepted"])
                self.assertEqual(self.http.call_count, int(enabled))

    @patch.object(config, "LOCATION_SEARCH_SOURCE_VALIDATION_ENABLED", False)
    def test_uncited_search_result_is_recorded_and_cache_is_isolated(self):
        self.send.side_effect = [
            answer(result(2)),
            answer(result(3, located=True), citations=[]),
        ]
        calls = self.process()
        self.assertEqual([c["stage"] for c in calls], [2, 3])
        self.assertEqual(self.events[0]["primary_location"]["evidence_urls"], [ONE])
        stage = self.audit[0]["location_stages"]["3"]
        self.assertEqual(stage["source_validation"], "skipped_by_config")
        self.assertEqual(stage["sources"], [{"url": ONE, "quote": QUOTE}])
        decision = self.audit[0]["decisions"][0]
        self.assertEqual(decision["web_evidence"], stage["sources"])
        self.assertNotIn("verified", decision["role_reason"])

        self.process(use_grok=False)
        self.assertEqual(self.audit[0]["llm_status"], "cached")
        self.assertEqual(
            self.audit[0]["location_stages"]["3"]["source_validation"],
            "skipped_by_config",
        )
        with patch.object(config, "LOCATION_SEARCH_SOURCE_VALIDATION_ENABLED", True):
            self.process(use_grok=False)
            self.assertIsNone(self.events[0]["primary_location"])
        self.http.assert_not_called()

    @patch.object(config, "LOCATION_SEARCH_SOURCE_VALIDATION_ENABLED", False)
    def test_grok_preserves_unverified_passages_without_page_checks(self):
        self.http.side_effect = AssertionError(
            "출처 확인을 위해 페이지를 요청하면 안 됨"
        )
        self.send.side_effect = [
            answer(result(2)),
            answer(result(3)),
            answer(
                result(4, located=True, second_url=ONE, second_evidence="Other text")
            ),
        ]
        self.process()
        self.assertEqual(self.audit[0]["resolved_stage"], 4)
        stage = self.audit[0]["location_stages"]["4"]
        self.assertEqual(stage["source_validation"], "skipped_by_config")
        self.assertEqual(
            stage["sources"],
            [{"url": ONE, "quote": QUOTE}, {"url": ONE, "quote": "Other text"}],
        )
        self.process(use_grok=False)
        self.assertEqual(self.audit[0]["llm_status"], "cached")
        self.http.assert_not_called()

    @patch.object(config, "LOCATION_SEARCH_SOURCE_VALIDATION_ENABLED", False)
    def test_partial_source_metadata_does_not_block_grok_or_cache(self):
        self.send.side_effect = [
            answer(result(2)),
            answer(result(3, source_url=ONE), citations=[]),
            answer(
                result(
                    4, located=True, source_url="", second_url="", second_evidence=""
                ),
                citations=[],
            ),
        ]
        self.process()
        stages = self.audit[0]["location_stages"]
        self.assertEqual(stages["3"]["sources"], [{"url": ONE, "quote": ""}])
        self.assertEqual(stages["4"]["sources"], [{"url": "", "quote": QUOTE}])
        self.assertTrue(stages["4"]["accepted"])
        self.assertEqual(self.events[0]["primary_location"]["evidence_urls"], [])
        self.process(use_grok=False)
        self.assertEqual(self.audit[0]["llm_status"], "cached")
        self.http.assert_not_called()

    @patch.object(config, "LOCATION_SEARCH_SOURCE_VALIDATION_ENABLED", False)
    def test_grok_city_must_match_geocoded_region(self):
        city = result(
            4,
            located=True,
            location_type="city",
            location_name="Paris",
            city="Paris",
            region="Texas",
            evidence="The fair opened in Paris, Texas.",
        )
        self.send.side_effect = [
            answer(result(2)),
            answer(result(3)),
            answer(city, citations=[]),
        ]
        # 국가 코드는 FR이지만 문구에 나온 Texas와 조회된 프랑스 도시의 행정구역이 다르다.
        self.geo.lookup = Mock(
            return_value=(
                [
                    {
                        "name": "Paris",
                        "precision": "city",
                        "country_code": "FR",
                        "admin_region": "Île-de-France",
                        "latitude": 48.86,
                        "longitude": 2.35,
                    }
                ],
                {},
            )
        )
        self.process()
        self.assertIsNone(self.events[0]["primary_location"])
        self.assertEqual(self.audit[0]["unresolved_reason"], "unverified_geography")
        self.http.assert_not_called()

    @patch.object(config, "LOCATION_SEARCH_SOURCE_VALIDATION_ENABLED", False)
    @patch.dict(os.environ, LOCATION_VERIFY_LIMIT="0")
    def test_skipping_sources_keeps_location_and_confidence_checks(self):
        for changes, reason in (
            ({"country_code": "ZZ"}, "invalid_country"),
            ({"country": "Germany"}, "invalid_country"),
            ({"location_name": "Germany"}, "inconsistent_place"),
            (
                {
                    "location_type": "city",
                    "city": "Nowhere",
                    "location_name": "Nowhere",
                    "evidence": "The fair opened in Nowhere.",
                },
                "unverified_geography",
            ),
            ({"confidence": 0.69}, "low_confidence"),
            (
                {"evidence": "The fair opened in France last year."},
                "conflicting_role_or_geography",
            ),
            ({"evidence": ""}, "insufficient_evidence"),
        ):
            with self.subTest(changes=changes):
                self.send.side_effect = [
                    answer(result(2)),
                    answer(result(3, located=True, **changes), citations=[]),
                ]
                self.process()
                self.assertIsNone(self.events[0]["primary_location"])
                stage = self.audit[0]["location_stages"]["3"]
                self.assertEqual(stage["reason"], reason)
                self.assertEqual(stage["source_validation"], "skipped_by_config")
                self.assertEqual(stage["sources"][0]["url"], ONE)
        self.http.assert_not_called()

    @patch.object(config, "LOCATION_SEARCH_SOURCE_VALIDATION_ENABLED", False)
    def test_skipping_sources_keeps_web_json_schema_and_id_checks(self):
        broken = answer(result(3, located=True))
        broken.output[-1]["content"][0]["text"] = '{"results": ['
        for response, code in (
            (broken, "truncated_json"),
            (
                answer(result(3, located=True, source_url=None)),
                "schema_validation_error",
            ),
            (answer(result(3, "wrong", located=True)), "invalid_event_ids"),
        ):
            with self.subTest(code=code):
                self.send.side_effect = [answer(result(2)), response]
                calls = self.process()
                self.assertEqual(calls[-1]["error_code"], code)
                self.assertIsNone(self.events[0]["primary_location"])
        self.http.assert_not_called()

    @patch.object(config, "LOCATION_SEARCH_SOURCE_VALIDATION_ENABLED", True)
    def test_quote_must_match_event(self):
        self.http.side_effect = None
        self.http.return_value = "A hockey game in France was cancelled."
        self.send.side_effect = [
            answer(result(2)),
            answer(
                result(3, located=True, source_url=TWO, evidence=self.http.return_value)
            ),
        ]
        with patch.dict(os.environ, LOCATION_VERIFY_LIMIT="0"):
            self.process()
        self.assertEqual(self.audit[0]["failure_reason"], "unrelated_search_result")

    def test_url_restrictions(self):
        for u in (
            "https://user@bbc.com/news",
            "file:///tmp/x",
            "https://bbc.com.example/x",
            "https://127.0.0.1/x",
            "http://bbc.com/x",
            "https://bbc.com:22/a",
        ):
            self.assertEqual(f._url(u), "")
        self.assertEqual(f._url(ONE + "?id=3#abc"), ONE)

    def test_budget_applies_across_providers(self):
        self.send.side_effect = [answer(result(2)), answer(result(3))]
        with patch.dict(os.environ, LOCATION_LLM_LIMIT="2"):
            self.assertEqual(len(self.process()), 2)
        self.assertEqual(self.audit[0]["llm_status"], "skipped")
        self.assertEqual(self.audit[0]["failure_reason"], "api_call_limit")

    def test_timeout_splits_batch(self):
        self.send.side_effect = [
            TimeoutError(),
            answer(result(2, stage3_required=False)),
            answer(result(2, "1", stage3_required=False)),
        ]
        with patch.dict(os.environ, LOCATION_LLM_RETRIES="1"):
            calls = self.process(event(), event(1))
        self.assertEqual([c["batch_size"] for c in calls], [2, 1, 1])
        self.assertEqual([c["retry"] for c in calls], [0, 1, 1])

    def test_retries_missing_rows_only(self):
        self.send.side_effect = [
            answer(result(2, stage3_required=False)),
            answer(result(2, "1", stage3_required=False)),
        ]
        with patch.dict(os.environ, LOCATION_LLM_RETRIES="1"):
            calls = self.process(event(), event(1))
        self.assertEqual([c["batch_size"] for c in calls], [2, 1])
        self.assertEqual(self.geo.stats["llm_success_events"], 2)

    def test_high_confidence_and_global_skipped(self):
        e = event()
        e.update(
            location_status="RESOLVED",
            map_locations=[{"is_map_venue": True, "latitude": 44, "confidence": 0.9}],
        )
        other = event(1)
        other["location_status"] = "GLOBAL"
        self.assertEqual(self.process(e, other), [])
        self.client.assert_not_called()

    def test_bad_key_blocks_calls(self):
        self.client.side_effect = RuntimeError("key missing")
        self.assertEqual(self.process(), [])
        self.assertEqual(self.audit[0]["failure_reason"], "client_configuration_error")
        self.send.assert_not_called()

    def test_reject_duplicate(self):
        self.send.return_value = answer(result(2), result(2))
        self.process()
        self.assertEqual(self.audit[0]["failure_reason"], "duplicate_result")

    def test_annotated_search(self):
        count, urls = f._search_info(
            {
                "output": [
                    {"type": "web_search_call", "status": "completed"},
                    {
                        "type": "message",
                        "content": [
                            {"annotations": [{"type": "url_citation", "url": ONE}]}
                        ],
                    },
                ]
            }
        )
        self.assertEqual((count, urls), (1, {ONE}))

    def test_weak_gpt_answer_escalates(self):
        e = event()
        e["articles"][0]["body"] = QUOTE
        self.send.side_effect = [
            answer(result(2, located=True, confidence=0.4, stage3_required=True)),
            answer(result(3, located=True)),
        ]
        self.process(e)
        self.assertEqual(
            self.audit[0]["location_stages"]["2"]["reason"], "low_confidence"
        )
        self.assertEqual(self.audit[0]["resolved_stage"], 3)
        self.assertNotIn("unresolved_reason", self.audit[0])

    @patch.object(config, "LOCATION_SEARCH_SOURCE_VALIDATION_ENABLED", True)
    def test_stage_four_requires_same_location(self):
        different = "The winter trade fair opened in Germany on Sunday."
        self.http.side_effect = lambda url: QUOTE if url == ONE else different
        self.send.side_effect = [
            answer(result(2)),
            answer(result(3)),
            answer(result(4, located=True, second_evidence=different)),
        ]
        self.process()
        self.assertIsNone(self.events[0]["primary_location"])
        self.assertEqual(
            self.audit[0]["unresolved_reason"], "unsupported_search_location"
        )

    @patch.object(config, "LOCATION_SEARCH_SOURCE_VALIDATION_ENABLED", True)
    def test_actor_needs_corroboration(self):
        e = event()
        e["map_locations"] = [
            {
                "name": "France",
                "location_role": "ACTOR_LOCATION",
                "confidence": 0.6,
                "geocoding_source": "fixture",
                "country_code": "FR",
                "precision": "country",
                "is_map_venue": False,
            }
        ]
        a = {
            "initial_candidates": ["France"],
            "decisions": [
                {
                    "original_name": "France",
                    "location_role": "ACTOR_LOCATION",
                    "role_reason": "actor affiliation",
                    "disambiguation": "unconfirmed",
                }
            ],
        }
        responses = [
            answer(result(2)),
            answer(result(3, located=True)),
            answer(result(4, located=True)),
        ]
        # 원문 확인을 생략한 두 문구로는 행위자를 사건 발생지로 바꿀 수 없다.
        with patch.object(config, "LOCATION_SEARCH_SOURCE_VALIDATION_ENABLED", False):
            self.send.side_effect = responses
            f.run_fallback([e], [a], self.geo)
            self.assertIsNone(e["primary_location"])
            self.assertEqual(
                a["location_stages"]["4"]["reason"], "conflicting_role_or_geography"
            )
            self.http.assert_not_called()
        self.send.side_effect = responses
        f.run_fallback([e], [a], self.geo)
        self.assertEqual(
            a["location_stages"]["3"]["reason"], "conflicting_role_or_geography"
        )
        self.assertEqual(a["resolved_stage"], 4)
        self.assertEqual(e["primary_location"]["country_code"], "FR")

    @patch.object(config, "LOCATION_SEARCH_SOURCE_VALIDATION_ENABLED", True)
    def test_no_web_pages_without_budget(self):
        self.send.side_effect = [answer(result(2)), answer(result(3, located=True))]
        with patch.dict(os.environ, LOCATION_WEB_PAGE_LIMIT="0"):
            self.process()
        self.http.assert_not_called()
        self.assertIsNone(self.events[0]["primary_location"])
        self.assertEqual(self.audit[0]["failure_reason"], "source_page_limit")

    def test_expired_web_cache_needs_new_evidence(self):
        self.send.side_effect = [answer(result(2)), answer(result(3, located=True))]
        with patch.object(f.time, "time", return_value=100000):
            self.process()
        with patch.object(f.time, "time", return_value=200000):
            self.process(use_grok=False)
        self.assertIsNone(self.events[0]["primary_location"])
        self.assertEqual(self.audit[0]["llm_status"], "disabled")

    def test_web_cache_requires_approval_for_current_stage2_settings(self):
        self.send.side_effect = [answer(result(2)), answer(result(3, located=True))]
        self.process()
        self.assertEqual(self.process(use_grok=False), [])
        self.assertEqual(self.audit[0]["resolved_stage"], 3)
        self.assertIs(self.audit[0]["stage3_required"], True)

        self.send.side_effect = None
        self.send.return_value = answer(result(2, stage3_required=False))
        with patch.dict(os.environ, LOCATION_GPT_EFFORT="low"):
            self.assertEqual([c["stage"] for c in self.process()], [2])
        self.assertIs(self.audit[0]["stage3_required"], False)
        self.assertIsNone(self.events[0]["primary_location"])

    def test_only_positive_gpt_matches_can_be_replayed(self):
        e = event()
        e["articles"][0]["body"] = QUOTE
        self.send.return_value = answer(result(2, located=True))
        self.process(e)
        prior = {e["event_id"]: self.audit[0]}
        self.geo.db.execute("DELETE FROM location_inference")
        e2 = event()
        e2["articles"][0]["body"] = QUOTE
        self.process(e2, previous=prior, use_grok=False)
        self.assertEqual(self.audit[0]["llm_status"], "replayed")
        self.assertEqual(self.send.call_count, 1)
        self.process(event(), previous=prior, use_grok=False)
        self.assertIsNone(self.events[0]["primary_location"])

    def test_disabled_grok_skips_cached_result_and_stops_after_openai(self):
        self.send.side_effect = [
            answer(result(2)),
            answer(result(3)),
            answer(result(4, located=True)),
        ]
        self.process()
        self.assertEqual(self.audit[0]["resolved_stage"], 4)
        self.client.reset_mock()
        self.send.side_effect = [answer(result(2)), answer(result(3))]
        with patch.object(config, "LOCATION_STAGE4_GROK_SEARCH_ENABLED", False):
            calls = self.process()
        self.assertEqual([c["stage"] for c in calls], [2, 3])
        self.assertEqual(
            [c.args[0].provider for c in self.client.call_args_list],
            ["openai", "openai"],
        )
        self.assertNotIn("4", self.audit[0]["location_stages"])
        self.assertEqual(self.events[0]["location_status"], "UNRESOLVED")

    @patch.object(config, "LOCATION_STAGE4_GROK_SEARCH_ENABLED", False)
    @patch.dict(os.environ, LOCATION_LLM_LIMIT="6", LOCATION_SEARCH_BATCH_SIZE="1")
    def test_disabled_grok_leaves_remaining_budget_for_openai(self):
        self.send.side_effect = [
            answer(*(result(2, str(i)) for i in range(5))),
            *(answer(result(3, str(i))) for i in range(5)),
        ]
        calls = self.process(*(event(i) for i in range(5)))
        self.assertEqual([c["stage"] for c in calls], [2, 3, 3, 3, 3, 3])
        self.assertEqual(self.geo.stats["llm_api_calls"], 6)

    def test_large_inference_budget_reserves_verification(self):
        def reply(**kwargs):
            n = int(kwargs["text"]["format"]["name"][-1])
            inputs = json.loads(kwargs["input"])["events"]
            return answer(*(result(n, x["event_id"]) for x in inputs))

        self.send.side_effect = reply
        with patch.dict(
            os.environ, LOCATION_LLM_LIMIT="8", LOCATION_SEARCH_BATCH_SIZE="1"
        ):
            calls = self.process(*[event(i) for i in range(10)])
        self.assertEqual([c["stage"] for c in calls], [2, 2, 3, 3, 3, 3, 3, 4])
        self.assertEqual(self.geo.stats["llm_api_calls"], 8)
        self.assertEqual(self.geo.stats["final_unresolved_events"], 10)


if __name__ == "__main__":
    unittest.main()
