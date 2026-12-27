"""Offline regression coverage for the analysis stages and atomic publication."""

import hashlib
import io
import json
import os
import tempfile
import unittest
from collections import Counter
from contextlib import ExitStack, redirect_stdout
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
import pandas as pd

import main
from analysis import location_fallback
from analysis.yfinance_prices import run_stage as fetch_prices
from pipeline.integrity import ArtifactIntegrityError, validate_run_artifacts
from preprocessing import event_cluster as ec


class Embeddings:
    def encode(self, texts, **kwargs):
        return np.tile([1.0, 0.0], (len(texts), 1))


class Entities:
    def pipe(self, documents, **kwargs):
        for text, key in documents:
            ents = [SimpleNamespace(text="Example Components", label_="ORG")]
            yield SimpleNamespace(ents=ents), key


def event_id(*members):
    return hashlib.sha256("|".join(sorted(members)).encode()).hexdigest()[:16]


class AnalysisPipelineTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.logs = stack.enter_context(redirect_stdout(io.StringIO()))
        stack.enter_context(
            patch.dict(
                os.environ,
                GEOPULSE_VERIFY_EVENT_RELATIONSHIPS="1",
                GEOPULSE_RECONCILIATION_MAX_ROUNDS="3",
                GEOPULSE_STOCK_EXTRACTION="1",
                GEOPULSE_STOCK_BATCH_SIZE="4",
                GEOPULSE_STOCK_MAX_CALLS="2",
                GEOPULSE_STOCK_TTL_HOURS="24",
                GEOPULSE_STOCK_MIN_STOCKS="0",
                GEOPULSE_YFINANCE_ENABLED="1",
                GEOPULSE_YFINANCE_MAX_TICKERS="10",
                GEOPULSE_YFINANCE_CACHE_TTL_HOURS="6",
                GEOPULSE_MAP_LOCALIZATION="0",
                GEOPULSE_LOCAL_MODELS="1",
                GEOPULSE_LOCAL_LLM_BASE_URL="",
                GEOPULSE_USE_LOCAL_EVENT_CLASSIFIER="0",
                GEOPULSE_GPU_REQUIRED="0",
                HF_HUB_OFFLINE="1",
                TRANSFORMERS_OFFLINE="1",
                OPENAI_API_KEY="unit-test-key",
                XAI_API_KEY="mock",
                GEONAMES_USERNAME="",
                LOCATION_LLM_LIMIT="0",
            )
        )
        raw = self.root / "raw"
        raw.mkdir()
        self.legacy = raw / "event_relationships.json"
        self.legacy.write_text("deliberately invalid legacy file")
        stack.enter_context(patch.object(ec, "RAW_DIR", raw))
        stack.enter_context(patch.object(ec, "MAX_API_CALLS", 50))
        stack.enter_context(patch.object(ec, "MAX_LLM_PAIRS", 50))
        stack.enter_context(patch.object(ec, "MODEL_NAME", "BAAI/bge-large-en-v1.5"))
        stack.enter_context(patch.object(ec, "RERANK_ENABLED", False))
        stack.enter_context(patch.object(ec, "USE_LOCAL_EVENT_CLASSIFIER", False))
        stack.enter_context(patch.object(ec, "LEGACY_EVENT_CLASSIFIER", True))
        self.articles = [
            {
                "uuid": key,
                "title": title,
                "incipit": "Example Components port update",
                "body": "Example Components port report",
                "publisher": "Wire " + key,
                "category": "economy",
                "original_url": f"https://paper.example/{key}",
                "published_at": "2026-12-18T10:00:00+00:00",
                "relevance_prob": 0.92,
                "semantic_margin": 0.21,
            }
            for key, title in zip(
                "abcd",
                [
                    "Storm shuts port in Tokyo",
                    "Tokyo port closes after storm",
                    "Ships rerouted after port closure",
                    "Workers moved to alternate port",
                ],
            )
        ]
        stack.enter_context(patch("collectors.news.fetch_news", return_value=self.articles))
        self.filtered = {"passed": self.articles, "review": [], "dropped": []}
        stack.enter_context(
            patch("preprocessing.semantic_filter.analyze_news", return_value=self.filtered)
        )
        stack.enter_context(
            patch("preprocessing.qwen_embedding.precompute_event_embeddings")
        )
        stack.enter_context(patch("collectors.news.fetch_public_article_bodies"))
        stack.enter_context(
            patch("sentence_transformers.SentenceTransformer", return_value=Embeddings())
        )
        stack.enter_context(patch("analysis.entity_extractor.load_model", return_value=Entities()))
        self.fallback = stack.enter_context(
            patch.object(location_fallback, "run_fallback", wraps=location_fallback.run_fallback)
        )
        stack.enter_context(
            patch(
                "analysis.location_resolution.extract_gliner_candidates",
                side_effect=lambda rows, **kwargs: [
                    {"candidates": []} for _ in rows
                ],
            )
        )
        stack.enter_context(patch("time.sleep"))
        self.api = Mock()
        self.api.responses.create.side_effect = self.respond
        stack.enter_context(patch.object(ec, "get_client", return_value=self.api))
        self.stock_api = Mock()
        self.stock_api.responses.create.side_effect = self.search
        stack.enter_context(
            patch("analysis.stock_extractor.OpenAI", return_value=self.stock_api)
        )
        self.ticker = Mock()
        stack.enter_context(
            patch(
                "analysis.yfinance_prices.run_stage",
                partial(fetch_prices, now=datetime(2026, 12, 21, 22, tzinfo=UTC)),
            )
        )
        self.ticker.return_value.history.return_value = pd.DataFrame(
            {"Close": [100, 101, 102, 103, 104, 105]},
            index=pd.date_range("2026-12-14", periods=6, freq="B"),
        )
        stack.enter_context(
            patch("analysis.yfinance_prices._ticker_factory", return_value=self.ticker)
        )
        self.grok = stack.enter_context(
            patch("collectors.news.grok_search", side_effect=self.search)
        )
        self.checked = Counter()
        self.merge_requests = []
        self.incomplete = False
        self.chain = False
        self.article_lead = False

    def respond(self, **kwargs):
        name = kwargs["text"]["format"]["name"]
        results = []
        for pair in json.loads(kwargs["input"])["pairs"]:
            if name == "event_comparison":
                if self.article_lead and pair["id"] == "0:1":
                    results.append(
                        {
                            "id": pair["id"],
                            "relation": "SAME_EVENT",
                            "relationship_type": "SAME_EVENT",
                            "direction": "NONE",
                            "reason": "Two accounts of the port closure",
                        }
                    )
                    continue
                results.append(
                    {
                        "id": pair["id"],
                        "relation": "RELATED_EVENT",
                        "relationship_type": "RESPONSE",
                        "direction": "A_TO_B",
                        "reason": "Reports mention the port closure",
                    }
                )
                continue
            evidence = [
                {"article_id": article["article_id"], "quote": article["title"]}
                for side in "AB"
                for article in pair[side]["articles"]
            ]
            members = "".join(sorted(item["article_id"] for item in evidence))
            row = {
                "event_a_id": pair["A"]["event_id"],
                "event_b_id": pair["B"]["event_id"],
                "reason": "Evidence from the reports",
                "evidence": evidence,
            }
            if name == "cluster_reconciliation":
                self.merge_requests.append(members)
                row["decision"] = "MERGE"
                if self.incomplete:
                    row["evidence"] = evidence[:1]
            else:
                self.checked[members] += 1
                if members == "ab" or (self.chain and members in ("bc", "abc")):
                    relation, kind, direction = "SAME_EVENT", "SAME_EVENT", "SYMMETRIC"
                elif members in ("ad", "bd", "abd"):
                    relation, kind, direction = "DIFFERENT_EVENT", "NONE", "NONE"
                else:
                    relation, kind, direction = "RELATED_EVENT", "RESPONSE", "A_TO_B"
                row.update(
                    event_level_verified=True,
                    verification_level="event_level",
                    confidence=0.95,
                    direction=direction,
                    relationship_type=kind,
                    relation=relation,
                )
            results.append(row)
        return SimpleNamespace(status="completed", output_text=json.dumps({"results": results}))

    def search(self, **kwargs):
        prompt = kwargs["input"]
        self.stock_inputs = json.loads(prompt.split("\nEvents:\n")[1])
        source = "https://wire.example/port"
        stock = {
            "company_name": "Example Components",
            "ticker": "XAMP",
            "exchange": "NASDAQ",
            "country_code": "US",
            "relationship_type": "DIRECT",
            "relevance_score": 0.9,
            "reason": "The company operates the affected port.",
            "event_urls": [source],
        }
        rows = [
            {"event_id": e["event_id"], "candidates": [stock] if i == 0 else []}
            for i, e in enumerate(self.stock_inputs)
        ]
        return {
            "status": "completed",
            "output": [
                {
                    "type": "web_search_call",
                    "status": "completed",
                    "action": {"type": "search", "query": "event listing"},
                },
                {
                    "type": "message",
                    "content": [{
                        "type": "output_text",
                        "text": json.dumps({"results": rows}),
                        "annotations": [
                            {"type": "url_citation", "url": url, "title": "Source"}
                            for url in (source,)
                        ],
                    }],
                }
            ],
            "usage": {"input_tokens": 20, "output_tokens": 10},
        }

    def execute(self, run_id="offline-run", **options):
        return main.main(run_id=run_id, data_dir=self.root, **options)

    def test_order_merge_rechecks_final_references_and_cache(self):
        ctx = self.execute()
        stages = [
            "NEWS COLLECTION",
            "SEMANTIC FILTERING",
            "REVIEW SELECTION",
            "PUBLIC ARTICLE BODY ENRICHMENT",
            "EVENT CLUSTERING",
            "ENTITY EXTRACTION",
            "EVENT RELATIONSHIP VERIFICATION",
            "CLUSTER RECONCILIATION",
            "EVENT RELATIONSHIP VERIFICATION",
            "EVENT LOCATION RESOLUTION",
            "EVENT STOCK EXTRACTION",
            "INTEGRITY VALIDATION",
            "ATOMIC PUBLICATION",
        ]
        log = self.logs.getvalue()
        offset = 0
        for stage in stages:
            offset = log.index(f"===== {stage} =====", offset) + 1
        location_position = log.index("===== EVENT LOCATION RESOLUTION =====")
        stock_position = log.index("===== EVENT STOCK EXTRACTION =====")
        map_position = log.index("[MAP LOCALIZATION]")
        validation_position = log.index("===== INTEGRITY VALIDATION =====")
        self.assertLess(location_position, stock_position)
        self.assertLess(stock_position, map_position)
        self.assertLess(map_position, validation_position)
        self.assertEqual(log.count("[MAP LOCALIZATION]"), 1)
        self.fallback.assert_called_once()
        self.assertEqual(self.merge_requests, ["ab"])
        self.assertEqual(self.checked, Counter(["ab", "ac", "ad", "bc", "bd", "cd", "abc", "abd"]))
        merged, c, d = event_id("a", "b"), event_id("c"), event_id("d")
        events = ctx.read_json("entity_enriched_events.json")
        ids = {merged, c, d}
        self.assertEqual({event["event_id"] for event in events}, ids)
        self.assertEqual(events[0]["representative_url"], self.articles[0]["original_url"])
        self.assertEqual(events[0]["representative_title"], self.articles[0]["title"])
        self.assertEqual(events[0]["entities"][0]["article_ids"], ["a", "b"])
        graph = {merged: [c], c: sorted([merged, d]), d: [c]}
        for filename in ("clustered_events.json", "entity_enriched_events.json"):
            self.assertEqual(
                {e["event_id"]: e["related_event_ids"] for e in ctx.read_json(filename)}, graph
            )
        self.assertEqual(len(ctx.read_report("event_relationships.json")["relationships"]), 2)
        reconciliation = ctx.read_report("cluster_reconciliation_audit.json")
        self.assertEqual(reconciliation["relationship_rechecks"][0]["affected"], 2)
        self.assertEqual(set(reconciliation["event_id_map"].values()), ids)
        self.assertEqual(reconciliation["event_id_map"][event_id("a")], merged)
        for row in ctx.read_report("cluster_pair_audit.json")["comparisons"]:
            for side in "ab":
                key = row[f"article_{side}_id"]
                self.assertEqual(row[f"event_{side}_id"], merged if key in "ab" else event_id(key))
        self.assertEqual({e["event_id"] for e in self.stock_inputs}, ids)
        self.assertTrue(all(e["verified_related_events"] for e in self.stock_inputs))
        self.assertTrue(all(item["primary_location"] is None for item in self.stock_inputs))
        self.assertEqual(
            ctx.read_json("event_stock_relations.json")[0]["related_stocks"][0]["ticker"], "XAMP"
        )
        self.assertEqual(
            ctx.read_json("event_stock_relations.json")[0]["related_stocks"][0][
                "selection_reason"
            ],
            "The company operates the affected port.",
        )
        self.ticker.assert_called_once_with("XAMP")
        prices = ctx.read_report("stock_price_history.json")
        self.assertEqual(prices["statistics"]["api_calls"], 1)
        (quote,) = prices["stocks"]
        self.assertEqual(quote["event_ids"], [events[0]["event_id"]])
        self.assertEqual(quote["status"], "success")
        self.assertEqual(quote["verification_status"], ["UNVERIFIED"])
        self.assertEqual(len(quote["prices"]), 5)
        self.assertEqual(quote["latest_close"], 105)
        self.assertEqual(self.legacy.read_text(), "deliberately invalid legacy file")
        self.assertEqual(list(self.legacy.parent.iterdir()), [self.legacy])

        manifest = ctx.read_report("manifest.json")
        files = {e["filename"]: e for e in manifest["files"]}
        for name, count in {
            "event_relationships": 2,
            "verified_event_relationships": 2,
            "event_merge_review": 0,
            "event_relationship_verification_audit": 3,
            "cluster_reconciliation_audit": 1,
            "event_stock_relations": 3,
            "stock_extraction_audit": 3,
            "location_extraction_audit": 3,
        }.items():
            entry = files[name + ".json"]
            self.assertEqual((entry["record_count"], entry["run_id"]), (count, ctx.run_id))
            self.assertEqual(
                entry["sha256"],
                hashlib.sha256(ctx.artifact_path(entry["filename"]).read_bytes()).hexdigest(),
            )
        self.assertEqual(manifest["summary"]["stock_relations"], 1)
        validate_run_artifacts(ctx.run_dir, ctx.run_id, check_manifest=True)
        before = self.api.responses.create.call_count
        second = self.execute("cached")
        self.assertEqual(self.api.responses.create.call_count, before)
        self.stock_api.responses.create.assert_called_once()
        self.assertEqual(
            second.read_report("stock_extraction_audit.json")["statistics"]["cache_hits"], 3
        )
        self.assertEqual(
            second.read_report("stock_price_history.json")["statistics"]["cache_hits"], 1
        )
        self.ticker.assert_called_once_with("XAMP")
        self.assertEqual(second.read_json("entity_enriched_events.json"), events)
        self.assertEqual(json.loads(ctx.latest_pointer_path.read_text())["run_id"], "cached")

    def test_incomplete_merge_evidence_is_insufficient(self):
        self.incomplete = True
        ctx = self.execute(use_grok=False)
        self.assertEqual(len(ctx.read_json("clustered_events.json")), 4)
        self.assertEqual(
            ctx.read_report("cluster_reconciliation_audit.json")["statistics"]["failed"], 1
        )
        self.grok.assert_not_called()
        self.stock_api.responses.create.assert_called_once()
        self.assertFalse(self.fallback.call_args.kwargs["use_grok"])

    def test_budget_exhaustion_retires_stale_links(self):
        with patch.object(ec, "MAX_API_CALLS", 4):
            ctx = self.execute(use_grok=False)
        self.assertEqual(self.api.responses.create.call_count, 4)
        audit = ctx.read_report("event_relationship_verification_audit.json")
        self.assertEqual((audit["statistics"]["unchanged"], audit["statistics"]["failed"]), (1, 2))
        self.assertEqual(ctx.read_report("event_relationships.json")["relationship_count"], 1)
        self.assertEqual(ctx.read_json("clustered_events.json")[0]["related_event_ids"], [])

    def test_repeated_merges_use_the_full_new_cluster(self):
        self.chain = True
        # The central article of the merged three-article cluster is the second one.
        vectors = np.array([[0.96, 0.28], [1, 0], [0.96, -0.28], [1, 0]])
        with patch.object(Embeddings, "encode", return_value=vectors):
            ctx = self.execute()
        merged = ctx.read_json("entity_enriched_events.json")[0]
        self.assertEqual(merged["representative_url"], self.articles[1]["original_url"])
        self.assertEqual(merged["title"], self.articles[1]["title"])
        fallback = location_fallback.payload(merged, {"initial_candidates": []}, "0")
        self.assertEqual(fallback["article"]["title"], merged["title"])
        self.assertIn("abc", self.merge_requests)
        self.assertEqual(
            ctx.read_report("cluster_reconciliation_audit.json")["statistics"]["merges"], 2
        )
        self.assertEqual(
            {e["event_id"] for e in self.stock_inputs}, {event_id("a", "b", "c"), event_id("d")}
        )
        validate_run_artifacts(ctx.run_dir, ctx.run_id, check_manifest=True)

    def test_all_dropped_has_empty_reports_without_api_calls(self):
        self.filtered.update(passed=[], dropped=[{**a, "reason": "local"} for a in self.articles])
        ctx = self.execute()
        self.api.responses.create.assert_not_called()
        self.grok.assert_not_called()
        self.assertEqual(ctx.read_json("event_stock_relations.json"), [])
        self.assertEqual(ctx.read_report("event_relationships.json")["relationships"], [])
        self.assertEqual(
            ctx.read_report("cluster_reconciliation_audit.json")["statistics"]["output_events"], 0
        )

    def test_missing_stage_or_bad_ids_block_publication(self):
        ctx = self.execute()
        pointer = ctx.latest_pointer_path.read_bytes()
        with patch("analysis.stock_extractor.run_stage"), self.assertRaises(ArtifactIntegrityError):
            self.execute("missing-stock")
        self.assertEqual(ctx.latest_pointer_path.read_bytes(), pointer)
        self.assertFalse((ctx.runs_dir / "missing-stock" / "manifest.json").exists())
        for filename, invalidate in (
            (
                "event_relationships.json",
                lambda r: r["relationships"][0].update(event_level_verified=False),
            ),
            (
                "cluster_pair_audit.json",
                lambda r: r["comparisons"][0].update(event_a_id=event_id("a")),
            ),
            (
                "cluster_reconciliation_audit.json",
                lambda r: r["event_id_map"].update(old="retired"),
            ),
            ("event_stock_relations.json", lambda r: r[0].update(event_id=event_id("b"))),
            ("stock_extraction_audit.json", lambda r: r.update(run_id="stale")),
        ):
            with self.subTest(filename=filename):
                path = ctx.artifact_path(filename)
                original = path.read_bytes()
                payload = json.loads(original)
                invalidate(payload)
                ctx.write_json(filename, payload)
                with self.assertRaises(ArtifactIntegrityError):
                    validate_run_artifacts(ctx.run_dir, ctx.run_id)
                path.write_bytes(original)
        validate_run_artifacts(ctx.run_dir, ctx.run_id, check_manifest=True)

    def test_cross_cluster_article_lead_is_reviewed_without_a_verified_edge(self):
        self.article_lead = True
        with patch.object(ec, "can_merge", return_value=False):
            ctx = self.execute()
        self.assertNotIn("ab", self.checked)
        self.assertEqual(self.merge_requests, ["ab"])
        self.assertEqual(
            ctx.read_report("cluster_reconciliation_audit.json")["statistics"]["merges"], 1
        )
        self.assertEqual(ctx.read_json("clustered_events.json")[0]["event_id"], event_id("a", "b"))

    def test_disabled_verification_drops_all_candidate_links(self):
        with patch.dict(os.environ, GEOPULSE_VERIFY_EVENT_RELATIONSHIPS="0"):
            ctx = self.execute(use_grok=False)
        self.assertEqual(self.api.responses.create.call_count, 1)
        self.assertEqual(ctx.read_report("event_relationships.json")["relationships"], [])
        self.assertTrue(
            all(not event["related_event_ids"] for event in ctx.read_json("clustered_events.json"))
        )
        self.assertEqual(
            ctx.read_report("event_relationship_verification_audit.json")["statistics"]["disabled"],
            6,
        )
