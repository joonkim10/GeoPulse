"""Synthetic securities and mocked OpenAI Responses. No external API calls."""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

from analysis import stock_extractor as sx
from pipeline.run_context import RunContext

A = "https://paper.example/story"
B = "https://wire.example/event"
L = "https://www.nasdaq.com/example/company"
K = "https://kind.krx.co.kr/example/issuer"


def candidate(**overrides):
    return {
        "company_name": "Example Components",
        "ticker": "XAMP",
        "exchange": "NASDAQ",
        "country_code": "US",
        "relationship_type": "DIRECT",
        "relevance_score": 0.91,
        "reason": "The issuer owns the plant damaged by this event.",
        "event_urls": [A],
    } | overrides


def row(key, *companies):
    return {"event_id": key, "candidates": list(companies)}


def response(*rows):
    return {
        "status": "completed",
        "usage": {
            "input_tokens": 120,
            "output_tokens": 30,
            "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
            "output_tokens_details": {"reasoning_tokens": 12},
        },
        "output": [
            {
                "type": "web_search_call",
                "status": "completed",
                "action": {"type": "search", "query": "event and issuer"},
            },
            {
                "type": "message",
                "content": [{
                    "type": "output_text",
                    "text": json.dumps({"results": rows}),
                    "annotations": [
                        {"type": "url_citation", "url": url, "title": "Evidence"}
                        for url in (A, B, L, K)
                    ],
                }],
            },
        ],
    }


class StockTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ctx = RunContext("stock-test", tmp.name)
        self.ctx.prepare()
        self.events = [
            {
                "event_id": "a",
                "category": "disaster",
                "title": "Plant damage",
                "summary": "Storm",
                "first_published_at": "2026-01-02",
                "entities": [{"name": "Example", "label": "ORG", "salience": "core"}],
                "articles": [{"title": "Plant report", "body": "Original body"}],
            }
        ]
        self.links = []
        for p in (
            patch.dict(os.environ, OPENAI_API_KEY="unit-key", GEOPULSE_STOCK_EXTRACTION="1"),
            patch("analysis.stock_extractor.time.sleep"),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.client = Mock()
        self.api = self.client.responses.create
        patcher = patch("analysis.stock_extractor.OpenAI", return_value=self.client)
        patcher.start()
        self.addCleanup(patcher.stop)

    def execute(self, *responses, **kw):
        self.api.side_effect = responses
        kw.setdefault("min_stocks", 0)
        stats = sx.extract(self.events, self.links, self.ctx, sx.Settings(enabled=True, **kw))
        self.data = self.ctx.read_json("event_stock_relations.json")
        self.audit = self.ctx.read_report("stock_extraction_audit.json")
        sx.validate_results(self.data, self.audit, self.events)
        self.stocks = self.data[0]["related_stocks"]
        self.entry = self.audit["events"][0]
        return stats

    def test_direct_and_context(self):
        self.events.append({"event_id": "b", "title": "Port shutdown", "articles": []})
        self.links = [
            {
                "event_a_id": "a",
                "event_b_id": "b",
                "event_level_verified": True,
                "verification_level": "event_level",
                "relation": "RELATED_EVENT",
                "direction": "A_TO_B",
                "relationship_type": "IMPACT",
            },
            {"event_level_verified": False, "reason": "do not send"},
        ]
        stats = self.execute(response(row("a", candidate()), row("b")))
        self.assertEqual(self.stocks[0]["verification_status"], "UNVERIFIED")
        self.assertEqual(
            self.stocks[0]["selection_reason"],
            "The issuer owns the plant damaged by this event.",
        )
        self.assertEqual(self.stocks[0]["reason"], self.stocks[0]["selection_reason"])
        self.assertEqual(stats["events_without_stocks"], 1)
        self.assertAlmostEqual(stats["estimated_cost_usd"], 0.0100135)
        req = self.api.call_args.kwargs
        self.assertEqual(req["tools"], [{"type": "web_search"}])
        self.assertEqual(req["model"], "gpt-6-luna")
        self.assertEqual(req["reasoning"], {"effort": "medium"})
        self.assertEqual(req["tool_choice"], "required")
        self.assertEqual(req["max_tool_calls"], 12)
        self.assertTrue(req["text"]["format"]["strict"])
        text = req["input"]
        for part in [
            "2026-01-02",
            "Original body",
            "Plant report",
            "Example",
            "IMPACT",
            "Storm",
        ]:
            self.assertIn(part, text)
        self.assertNotIn("do not send", text)
        self.assertNotIn("unit-key", json.dumps(self.audit))
        self.assertEqual(self.data[1]["related_stocks"], [])

    def test_indirect_evidence(self):
        candidates = [
            candidate(
                relationship_type=r,
                ticker="X" + chr(65 + i),
                event_urls=[A, B],
            )
            for i, r in enumerate(["SUPPLIER", "CUSTOMER", "COMPETITOR", "INDUSTRY", "INDIRECT"])
        ]
        self.execute(
            response(
                row(
                    "a",
                    *candidates,
                    candidate(relationship_type="SUPPLIER"),
                    candidate(
                        relationship_type="INDIRECT",
                        event_urls=[A, B],
                        reason="Only in the same industry as the plant.",
                    ),
                )
            )
        )
        self.assertEqual(len(self.stocks), 6)
        self.assertEqual(len(self.entry["excluded"]), 1)

    def test_candidates_are_not_rejected_by_listing_or_evidence_checks(self):
        self.execute(
            response(
                row(
                    "a",
                    candidate(),
                    candidate(ticker="123"),
                    candidate(ticker="XAMK", country_code="KR"),
                    candidate(exchange="LSE", ticker="XLSE"),
                    candidate(event_urls=["https://invented.example/item"]),
                )
            )
        )
        self.assertEqual(len(self.stocks), 4)
        self.assertEqual(len(self.entry["excluded"]), 1)
        self.assertTrue(all(stock["verification_status"] == "UNVERIFIED" for stock in self.stocks))
        self.assertEqual(
            next(stock for stock in self.stocks if stock["exchange"] == "LSE")["currency"],
            "GBP",
        )

    def test_multimarket_kr_and_duplicate(self):
        kr = candidate(
            ticker="000123",
            exchange="KOSDAQ",
            country_code="KR",
        )
        kp = kr | {
            "exchange": "KOSPI",
            "ticker": "001234",
        }
        us = candidate(exchange="NYSE", ticker="X.B")
        stats = self.execute(
            response(row("a", kr, kp, us, candidate(), candidate(relevance_score=0.21)))
        )
        self.assertEqual(stats["unique_stocks"], 4)
        self.assertEqual(stats["verified_stocks"], 0)
        self.assertEqual(
            {p["yahoo_ticker"] for p in self.stocks},
            {"000123.KQ", "001234.KS", "X-B", "XAMP"},
        )
        self.assertEqual(self.entry["excluded"][0]["reason"], "duplicate listing")
        self.assertTrue(all(type(p["ticker"]) is str for p in self.stocks))

    def test_candidate_is_kept_without_citation_validation(self):
        self.execute(response(row("a", candidate(event_urls=[]))))
        self.assertEqual(len(self.stocks), 1)
        self.assertEqual(self.stocks[0]["verification_status"], "UNVERIFIED")

    def test_failed_retry(self):
        stats = self.execute(requests.Timeout("secret"), requests.Timeout("secret"))
        self.assertEqual((stats["failed_events"], stats["retry_calls"]), (1, 1))
        self.assertEqual(stats["events_without_stocks"], 0)
        self.assertEqual(len(self.entry["failures"]), 2)
        self.assertNotIn("secret", json.dumps(self.audit))
        self.assertEqual(self.execute(response(row("a")))["cache_hits"], 0)

    def test_malformed(self):
        bad = response()
        bad["output"][1]["content"][0]["text"] = "{"
        stats = self.execute(bad, response(row("a", candidate(ticker=123))))
        self.assertEqual(stats["failed_events"], 1)
        self.assertFalse(self.stocks)
        self.assertEqual(stats["input_tokens"], 240)

    def test_partial_retry_cache_and_invalidation(self):
        self.events.append({"event_id": "b", "title": "Second", "articles": []})
        stats = self.execute(response(row("a"), row("wrong")), response(row("b")))
        self.assertEqual(stats["retry_calls"], 1)
        self.assertEqual(self.audit["calls"][1]["event_ids"], ["b"])
        self.assertEqual(self.execute()["cache_hits"], 2)
        self.events[0]["articles"][0]["body"] = "Updated"
        stats = self.execute(response(row("a")))
        self.assertEqual(stats["cache_hits"], 1)
        with patch.object(sx, "PROMPT", "new prompt"):
            self.assertEqual(self.execute(response(row("a"), row("b")))["cache_hits"], 0)

    def test_id_integrity(self):
        self.execute(response(row("unknown")), retries=0)
        self.assertEqual(self.entry["status"], "failed")
        self.data[0]["event_id"] = "old"
        with self.assertRaises(ValueError):
            sx.validate_results(self.data, self.audit, self.events)

    def test_legacy_stock_artifacts_remain_readable(self):
        self.execute(response(row("a", candidate())))
        stock = self.data[0]["related_stocks"][0]
        stock.pop("selection_reason")
        stock["verification_status"] = "VERIFIED"
        self.audit["events"][0]["extracted"] = self.data[0]["related_stocks"]
        self.audit["prompt_version"] = "2"
        sx.validate_results(self.data, self.audit, self.events)

    def test_disabled_and_budget(self):
        self.assertEqual(self.execute(limit=0)["api_calls"], 0)
        sx.extract(self.events, [], self.ctx, sx.Settings(enabled=False))
        self.assertEqual(
            self.ctx.read_report("stock_extraction_audit.json")["events"][0]["status"],
            "disabled",
        )
        self.api.assert_not_called()

    def test_settings_default_enabled_and_opt_out(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertTrue(sx.Settings.load().enabled)
            self.assertTrue(sx.Settings().enabled)
        with patch.dict(os.environ, {"GEOPULSE_STOCK_EXTRACTION": "0"}, clear=True):
            self.assertFalse(sx.Settings.load().enabled)

    def test_cache_key_isolated_by_policy_model_and_search(self):
        context = next(sx.contexts(self.events, self.links))
        with patch.dict(os.environ, {}, clear=True):
            luna = sx.Settings(model_provider="luna", web_search=True)
            no_search = sx.Settings(model_provider="luna", web_search=False)
            qwen = sx.Settings(model_provider="qwen", web_search=True)
            keys = {
                sx.cache_path(self.ctx.cache_dir, context, luna),
                sx.cache_path(self.ctx.cache_dir, context, no_search),
                sx.cache_path(self.ctx.cache_dir, context, qwen),
                sx.cache_path(self.ctx.cache_dir, context, sx.Settings(min_stocks=4)),
            }
        self.assertEqual(len(keys), 4)

    def test_first_pass_below_minimum_triggers_expansion_and_caps_output(self):
        first = response(row("a", candidate()))
        expanded = response(row(
            "a",
            candidate(ticker="X2", relationship_type="SUPPLIER", relevance_grade="B"),
            candidate(ticker="X3", relationship_type="INDUSTRY", relevance_grade="C"),
            candidate(ticker="X4", relationship_type="CUSTOMER", relevance_grade="B"),
        ))
        self.api.side_effect = [first, expanded]
        settings = sx.Settings(enabled=True, min_stocks=3, target_stocks=5, max_stocks=3)
        sx.extract(self.events, self.links, self.ctx, settings)
        self.data = self.ctx.read_json("event_stock_relations.json")
        self.audit = self.ctx.read_report("stock_extraction_audit.json")
        self.assertEqual(len(self.data[0]["related_stocks"]), 3)
        self.assertEqual(self.audit["statistics"]["api_calls"], 2)
        self.assertEqual(self.audit["extraction_policy"]["minimum"], 3)
        self.assertEqual(self.api.call_args_list[1].kwargs["model"], "gpt-6-luna")

    def test_failed_expansion_keeps_successful_first_pass_analysis(self):
        response_row = response(row("a", candidate()))
        error = RuntimeError("expansion request failed")
        self.api.side_effect = [response_row, error]
        settings = sx.Settings(
            enabled=True, min_stocks=3, target_stocks=5, max_stocks=10,
            retries=0,
        )

        stats = sx.extract(self.events, self.links, self.ctx, settings)
        self.data = self.ctx.read_json("event_stock_relations.json")
        self.audit = self.ctx.read_report("stock_extraction_audit.json")
        event_audit = self.audit["events"][0]

        self.assertEqual(stats["failed_events"], 0)
        self.assertEqual(event_audit["status"], "analyzed")
        self.assertEqual(event_audit["expansion_failure"], "RuntimeError")
        self.assertEqual(len(self.data[0]["related_stocks"]), 1)
        sx.validate_results(self.data, self.audit, self.events)

    def test_invalid_configuration_does_not_call_openai(self):
        with patch.dict(
            os.environ,
            {
                "OPENAI_API_KEY": "unit-key",
                "GEOPULSE_STOCK_EXTRACTION": "1",
                "GEOPULSE_STOCK_BATCH_SIZE": "invalid",
            },
        ):
            stats = sx.extract(self.events, self.links, self.ctx)
        self.assertEqual(stats["api_calls"], 0)
        self.assertIn(
            "invalid GEOPULSE_STOCK_*",
            self.ctx.read_report("stock_extraction_audit.json")["skip_reason"],
        )
        self.api.assert_not_called()

    def test_no_web_search(self):
        bad = response(row("a", candidate()))
        bad["output"].pop(0)
        bad["citations"] = []
        self.assertEqual(self.execute(bad, retries=0)["failed_events"], 1)

    def test_http_limits(self):
        http = requests.Response()
        http.status_code = 429
        http.headers["Retry-After"] = "120"
        error = requests.HTTPError(response=http)
        stats = self.execute(error)
        self.assertEqual(stats["api_calls"], 1)
        self.assertEqual(self.audit["calls"][0]["http_status"], 429)
        http.status_code = 401
        self.assertEqual(self.execute(error)["retry_calls"], 0)

    def test_missing_credentials(self):
        with patch.dict(os.environ, OPENAI_API_KEY=""):
            self.assertEqual(self.execute()["failed_events"], 1)
            self.assertEqual(self.entry["failure"], "missing_credentials")
            self.api.assert_not_called()

    def test_event_source_is_not_an_eligibility_check(self):
        url = "https://nasdaq.com.example.org/issuer"
        data = response(row("a", candidate(event_urls=[url])))
        data["output"][1]["content"][0]["annotations"].append(
            {"type": "url_citation", "url": url, "title": "Event source"}
        )
        self.execute(data)
        self.assertEqual(len(self.stocks), 1)
        self.assertEqual(self.stocks[0]["verification_status"], "UNVERIFIED")

    def test_strict_event_and_stock_schema(self):
        self.execute(response(row("a", candidate())))
        self.data[0]["related_stocks"][0]["ticker"] = 123
        with self.assertRaises(ValueError):
            sx.validate_results(self.data, self.audit, self.events)
        with self.assertRaises(ValueError):
            sx.extract(self.events * 2, [], self.ctx)

    def test_inactive_api_is_explained_in_audit_and_log(self):
        for settings, reason in (
            (sx.Settings(enabled=False), "GEOPULSE_STOCK_EXTRACTION"),
            (sx.Settings(enabled=True, limit=0), "GEOPULSE_STOCK_MAX_CALLS=0"),
            (sx.Settings(enabled=True), "OPENAI_API_KEY"),
        ):
            with (
                self.subTest(reason=reason),
                patch.dict(os.environ, OPENAI_API_KEY=""),
                redirect_stdout(io.StringIO()) as logs,
            ):
                sx.extract(self.events, [], self.ctx, settings)
                self.assertIn(reason, logs.getvalue())
                self.assertIn(
                    reason, self.ctx.read_report("stock_extraction_audit.json")["skip_reason"]
                )
        self.api.assert_not_called()

    def test_grok_opt_out_does_not_disable_openai_stock_analysis(self):
        self.api.side_effect = [response(row("a"))]

        stats = sx.extract(
            self.events,
            self.links,
            self.ctx,
            sx.Settings(enabled=True, min_stocks=0),
            use_grok=False,
        )

        self.assertEqual(stats["api_calls"], 1)
        self.assertEqual(self.ctx.read_report("stock_extraction_audit.json")["provider"], "openai")
        self.assertEqual(self.ctx.read_report("stock_extraction_audit.json")["model"], "gpt-6-luna")
        self.assertTrue(self.ctx.read_report("stock_extraction_audit.json")["enabled"])

    def test_auth_error_stops_future_batches(self):
        self.events.extend({"event_id": key, "articles": []} for key in "bcd")
        http = requests.Response()
        http.status_code = 401
        stats = self.execute(requests.HTTPError(response=http), workers=1, batch_size=1)
        self.assertEqual(stats["failed_events"], 4)
        self.assertEqual(stats["api_calls"], 1)
        self.api.assert_called_once()

    def test_local_gpu_oom_splits_stock_batches_without_cloud_fallback(self):
        class MockGpuOom(Exception):
            body = {"error": "CUDA out of memory"}

        requested_sizes = []

        def local_response(**request_kwargs):
            rows = json.loads(request_kwargs["input"].split("\nEvents:\n", 1)[1])
            requested_sizes.append(len(rows))
            if len(rows) > 1:
                raise MockGpuOom()
            return SimpleNamespace(
                status="completed",
                output_text=json.dumps(
                    {"results": [row(rows[0]["event_id"], candidate(event_urls=[A]))]}
                ),
                usage=SimpleNamespace(
                    input_tokens=5,
                    output_tokens=4,
                    input_tokens_details=SimpleNamespace(cached_tokens=0),
                ),
                geopulse_provider="local_vllm",
                geopulse_model="mock-local",
            )

        local_client = SimpleNamespace(
            responses=SimpleNamespace(create=local_response)
        )
        inputs = [
            {
                "event_id": key,
                "title": f"Event {key}",
                "articles": [{"original_url": A}],
            }
            for key in ("a", "b")
        ]
        audit = {
            item["event_id"]: {
                "event_id": item["event_id"],
                "status": "pending",
                "call_ids": [],
                "failures": [],
            }
            for item in inputs
        }
        calls = []
        with (
            patch.dict(
                os.environ,
                {
                    "GEOPULSE_LOCAL_LLM_BASE_URL": "http://mock/v1",
                    "GEOPULSE_STOCK_LOCAL_LLM": "1",
                    "GEOPULSE_STOCK_LOCAL_MAX_BATCH_SIZE": "4",
                },
                clear=False,
            ),
            patch("analysis.local_llm.LocalResponsesClient", return_value=local_client),
            patch.object(sx, "_client", return_value=self.client),
            redirect_stdout(io.StringIO()),
        ):
            sx._search(
                inputs,
                audit,
                sx.Settings(batch_size=2, workers=1, limit=10, retries=1, ttl_hours=0, model_provider="qwen"),
                self.ctx.run_dir / "local-stock-cache",
                calls,
            )

        self.assertEqual(requested_sizes, [2, 1, 1])
        self.assertEqual([audit[key]["status"] for key in ("a", "b")], ["analyzed", "analyzed"])
        self.assertTrue(all(call["provider"] == "local_vllm" for call in calls))
        self.api.assert_not_called()
