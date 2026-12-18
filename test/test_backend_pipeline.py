"""Isolated integration with real orchestration, matching, persistence and graph checks."""

import io
import json
import os
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import numpy as np
import main
import admin_server
from analysis import entity_extractor as ner
from pipeline import integrity
from pipeline.runtime import write
from preprocessing import (
    event_cluster as ec,
    review_triage as review,
    semantic_filter as sf,
)
from preprocessing.evaluate_filter import evaluate
from run_logging import run_with_file_logging


class Model:
    def encode(self, texts, **kwargs):
        return np.tile([1.0, 0.0], (len(texts), 1))


class NLP:
    def pipe(self, documents, **kwargs):
        for text, key in documents:
            yield NS(ents=[NS(text="Tokyo", label_="GPE")]), key


def response(rows):
    return NS(
        output_text=json.dumps({"results": rows}),
        status="completed",
        usage=NS(input_tokens=50, output_tokens=12),
    )


class Pipeline(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.raw = self.root / "raw"
        self.raw.mkdir()
        self.sentinel = self.raw / "news.json"
        self.sentinel.write_text("[]")
        stack.enter_context(redirect_stdout(io.StringIO()))
        stack.enter_context(
            patch.dict(
                os.environ,
                GEOPULSE_STOCK_EXTRACTION="0",
                GEOPULSE_REVIEW_LLM_TRIAGE="0",
                GEOPULSE_VERIFY_EVENT_RELATIONSHIPS="1",
                GEOPULSE_RECONCILIATION_MAX_ROUNDS="2",
                GEONAMES_USERNAME="",
                LOCATION_LLM_LIMIT="0",
                GEOPULSE_NER_LLM_LIMIT="0",
            )
        )
        self.rows = [
            dict(
                uuid=str(i),
                title=f"Blast in Tokyo shuts port {i}",
                publisher="BBC",
                published_at="2026-12-17T02:00:00+00:00",
                topics=["world"],
                original_url=f"https://bbc.com/{i}",
                incipit="Tokyo port closes",
                body="",
            )
            for i in range(3)
        ]
        self.feed = stack.enter_context(
            patch("collectors.news.fetch_rss", return_value=self.rows)
        )
        stack.enter_context(
            patch("collectors.news.fetch_public_article_bodies", return_value={})
        )
        stack.enter_context(patch("collectors.news.fetch_grok_news", return_value=[]))
        stack.enter_context(patch.object(ner, "load_model", return_value=NLP()))
        names = list(sf.CATEGORIES) + list(sf.IRRELEVANT)
        engine = (
            Model(),
            names,
            np.array([n in sf.CATEGORIES for n in names]),
            [np.array([[1.0, 0.0] if n == "disaster" else [0.0, 1.0]]) for n in names],
        )
        stack.enter_context(patch.object(sf, "load_engine", return_value=engine))
        stack.enter_context(patch.object(ec, "_embedding_model", return_value=Model()))
        stack.enter_context(patch.object(ec, "CACHE_PATH", self.root / "pairs.db"))
        stack.enter_context(patch.object(ec, "MAX_API_CALLS", 50))
        stack.enter_context(patch("time.sleep"))
        self.api = Mock()
        self.api.responses.create.side_effect = self.respond
        stack.enter_context(patch.object(ec, "get_client", return_value=self.api))
        stack.enter_context(
            patch("analysis.location_resolution.CACHE", self.root / "geo.db")
        )
        self.bad = False

    def respond(self, **kwargs):
        pairs = json.loads(kwargs["input"])["pairs"]
        results = []
        for pair in pairs:
            if "id" in pair:
                results.append(
                    dict(
                        id=pair["id"],
                        relation="RELATED_EVENT",
                        relationship_type="RESPONSE",
                        direction="A_TO_B",
                        reason="port closure",
                    )
                )
                continue
            if self.bad:
                raise TimeoutError
            a, b = pair["A"], pair["B"]
            evidence = [
                dict(article_id=art["article_id"], quote="port")
                for art in a["articles"] + b["articles"]
            ]
            row = dict(
                event_a_id=a["event_id"],
                event_b_id=b["event_id"],
                reason="port closure",
                evidence=evidence,
            )
            if kwargs["text"]["format"]["name"] == "cluster_reconciliation":
                row.update(decision="MERGE")
            else:
                same = {r["article_id"] for r in evidence} == {"0", "1"}
                row.update(
                    event_level_verified=True,
                    verification_level="event_level",
                    confidence=0.9,
                    relation="SAME_EVENT" if same else "RELATED_EVENT",
                    relationship_type="SAME_EVENT" if same else "RESPONSE",
                    direction="SYMMETRIC" if same else "A_TO_B",
                )
            results.append(row)
        return response(results)

    def execute(self):
        return main.main(["BBC:world"], data_dir=self.root)

    def test_merge_and_replay(self):
        meta = self.execute()
        self.assertEqual(meta["counts"]["events"], 2)
        self.assertEqual(meta["integrity"]["verified"], 1)
        self.assertEqual(meta["stages"]["reconciliation"]["statistics"]["merges"], 1)
        integrity.verify_manifest(self.raw)
        first = integrity.read(self.raw, "entity_enriched_events")
        calls = self.api.responses.create.call_count
        again = self.execute()
        self.assertEqual(first, integrity.read(self.raw, "entity_enriched_events"))
        self.assertNotEqual(meta["run_id"], again["run_id"])
        self.assertEqual(calls, self.api.responses.create.call_count)
        with (
            patch.object(admin_server, "RAW_DIR", self.raw),
            patch.object(admin_server, "RUN_STATE", {"status": "completed"}),
        ):
            self.assertEqual(
                admin_server._build_json_archive()[1]["snapshot_id"], again["run_id"]
            )
        self.rows[0]["incipit"] = "Tokyo port reopens after inspection"
        self.execute()
        self.assertGreater(self.api.responses.create.call_count, calls)

    def test_stock_failure_isolated_after_merge(self):
        with patch("analysis.stock_extractor.extract", side_effect=RuntimeError):
            result = self.execute()
        self.assertEqual(result["stages"]["stocks"]["statistics"]["failed_events"], 2)
        self.assertTrue(result["integrity"]["passed"])
        integrity.verify_manifest(self.raw)

    def test_stock_postmerge_payload_and_usage(self):
        def search(prompt, name, schema):
            contexts = json.loads(prompt.split("\nEvents:\n")[1])
            self.assertEqual(len(contexts), 2)
            self.assertTrue(all(e["verified_related_events"] for e in contexts))
            return dict(
                status="completed",
                usage=dict(
                    input_tokens=100, output_tokens=10, cost_in_usd_ticks=10000000
                ),
                output=[
                    dict(type="web_search_call", status="completed"),
                    dict(
                        type="message",
                        content=[
                            dict(
                                type="output_text",
                                text=json.dumps(
                                    dict(
                                        results=[
                                            dict(event_id=e["event_id"], candidates=[])
                                            for e in contexts
                                        ]
                                    )
                                ),
                            )
                        ],
                    ),
                ],
            )

        with (
            patch.dict(os.environ, GEOPULSE_STOCK_EXTRACTION="1", XAI_API_KEY="mock"),
            patch("collectors.news.grok_search", side_effect=search),
        ):
            result = self.execute()
        self.assertEqual(result["providers"]["xai"]["api_calls"], 1)
        self.assertEqual(result["providers"]["xai"]["estimated_cost_usd"], 0.001)
        self.assertEqual(result["stages"]["stocks"]["statistics"]["analyzed_events"], 2)
        rows = integrity.read(self.raw, "event_stock_relations")
        events = integrity.read(self.raw, "entity_enriched_events")
        self.assertEqual([e["event_id"] for e in events], [r["event_id"] for r in rows])

    def test_failures_keep_last_good(self):
        self.execute()
        before = integrity.hashes(self.raw)
        for target, error in [
            ("collectors.news.fetch_rss", RuntimeError),
            ("analysis.entity_extractor.extract_entities", RuntimeError),
            ("analysis.location_resolution.run", KeyboardInterrupt),
            ("analysis.event_relationship_verifier.verify", RuntimeError),
            ("pipeline.runtime.publish", OSError),
        ]:
            with self.subTest(target=target), patch(target, side_effect=error):
                with self.assertRaises(error):
                    self.execute()
                self.assertEqual(before, integrity.hashes(self.raw))
                self.assertEqual(
                    integrity.read(self.root / "logs", "pipeline_status")["status"],
                    "failed",
                )
        self.feed.return_value = []
        with self.assertRaises(RuntimeError):
            self.execute()
        self.assertEqual(before, integrity.hashes(self.raw))

    def test_all_dropped(self):
        with patch.object(
            sf,
            "analyze_news",
            return_value=dict(
                passed=[],
                review=[],
                dropped=[
                    dict(
                        a,
                        category="sports",
                        relevance_prob=0.01,
                        semantic_margin=-0.2,
                        reason="sports",
                    )
                    for a in self.rows
                ],
            ),
        ):
            self.assertEqual(self.execute()["counts"]["events"], 0)

    def test_dedup(self):
        self.feed.return_value = self.rows * 500
        result = self.execute()
        self.assertEqual(result["counts"]["duplicates"], 1497)
        self.assertEqual(result["counts"]["collected"], 3)

    def test_relationship_timeout(self):
        self.bad = True
        result = self.execute()
        self.assertGreater(result["relationships"]["failed"], 0)
        self.assertEqual(result["integrity"]["verified"], 0)

    def test_geocoder_timeout_retains_events(self):
        with (
            patch.dict(os.environ, GEONAMES_USERNAME="test-only"),
            patch("analysis.geocoder.GeoNames.search", side_effect=TimeoutError),
            patch("analysis.geocoder.index", return_value={}),
        ):
            result = self.execute()
        geo = result["stages"]["locations"]["statistics"]
        self.assertEqual(geo["api_failures"], 2)
        self.assertEqual(geo["unresolved_events"], 2)
        self.assertTrue(result["integrity"]["passed"])

    def test_invalid_integrity_never_published(self):
        self.execute()
        before = integrity.hashes(self.raw)
        from analysis import location_resolution as loc

        original = loc.run

        def corrupt(events):
            original(events)
            events[0]["related_event_ids"].append("retired")
            # Corrupt both copies so the graph-specific check is exercised.
            from pipeline.runtime import ACTIVE

            directory = ACTIVE.get().directory
            base = integrity.read(directory, "clustered_events")
            base[0]["related_event_ids"].append("retired")
            write(directory / "clustered_events.json", base)

        with (
            patch.object(loc, "run", side_effect=corrupt),
            self.assertRaisesRegex(ValueError, "adjacency"),
        ):
            self.execute()
        self.assertEqual(integrity.hashes(self.raw), before)
        self.assertFalse(
            integrity.read(self.root / "logs", "pipeline_status")["integrity"]["passed"]
        )

    def test_no_budget(self):
        with patch.object(ec, "MAX_API_CALLS", 0):
            result = self.execute()
        self.assertEqual(result["api_calls"], 0)
        self.api.responses.create.assert_not_called()

    def test_review_cache_and_override(self):
        from pipeline.runtime import Run, ACTIVE

        run = Run(self.root, self.root / "staging")
        token = ACTIVE.set(run)
        try:
            path = self.root / "manual.json"
            api = Mock()
            api.responses.create.return_value = response(
                [
                    dict(
                        id="0",
                        decision="APPROVE",
                        category="economy",
                        secondary_category="none",
                        importance="high",
                        reason="trade",
                    )
                ]
            )
            for _ in range(2):
                approved, _ = review.select_approved_review_articles(
                    self.rows[:1], path, True, api
                )
                self.assertEqual(len(approved), 1)
            review.set_review_approval("0", "reject", path=path)
            approved, _ = review.select_approved_review_articles(
                self.rows[:1], path, True, api
            )
            self.assertFalse(approved)
            api.responses.create.assert_called_once()
        finally:
            ACTIVE.reset(token)

    def test_tamper(self):
        self.execute()
        for name in (
            "news",
            "clustered_events",
            "entity_enriched_events",
            "verified_event_relationships",
        ):
            path = self.raw / (name + ".json")
            previous = path.read_bytes()
            data = integrity.read(self.raw, name)
            if name == "news":
                data.append(data[0])
            if name == "clustered_events":
                data[0]["article_count"] = 99
            if name == "entity_enriched_events":
                data[0]["map_locations"][0]["latitude"] = 100
            if name == "verified_event_relationships":
                data["relationships"][0]["direction"] = "NONE"
            write(path, data)
            with self.assertRaises(ValueError):
                integrity.validate(self.raw)
            with self.assertRaises(ValueError):
                integrity.verify_manifest(self.raw)
            path.write_bytes(previous)


class Corrections(unittest.TestCase):
    def test_contextual(self):
        for name, label, context, expected in [
            ("Megaspeed", "PERSON", "chip company", ("Megaspeed", "ORG")),
            ("Epstein", "PRODUCT", "Epstein files", ("Epstein", "PERSON")),
            ("Gen Z", "PERSON", "album purchases", None),
            (
                "Charles Schwab",
                "PERSON",
                "brokerage earnings",
                ("Charles Schwab", "ORG"),
            ),
            (
                "Charles Schwab",
                "ORG",
                "founder Charles Schwab",
                ("Charles Schwab", "PERSON"),
            ),
            ("BBC", "ORG", "according to BBC", None),
            ("BBC", "ORG", "BBC announces job cuts", ("BBC", "ORG")),
        ]:
            self.assertEqual(
                ner.contextual_entity(name, label, context, "BBC")[0], expected
            )

    def test_invalid_review_and_manual(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "approval.json"
            review.set_review_approval("m", "reject", path=path)
            api = Mock()
            articles = [{"uuid": k, "title": "story"} for k in ["m", "r"]]
            good = dict(
                id="r",
                decision="APPROVE",
                reason="binding regulation",
                category="politics",
                secondary_category="technology",
                importance="high",
            )
            for result in (
                response([]),
                response([good, good]),
                NS(status="completed", output_text="{"),
                None,
                TimeoutError(),
            ):
                api.responses.create.side_effect = [result]
                approved, report = review.select_approved_review_articles(
                    articles, path, True, api
                )
                self.assertFalse(approved)
                self.assertEqual(report["counts"]["pending_review"], 1)
            api.responses.create.side_effect = [response([good])]
            approved, report = review.select_approved_review_articles(
                articles, path, True, api
            )
            self.assertEqual(approved[0]["category"], "politics")
            self.assertEqual(report["counts"]["rejected"], 1)
            self.assertEqual(
                len(
                    json.loads(api.responses.create.call_args.kwargs["input"])[
                        "articles"
                    ]
                ),
                1,
            )

    def test_schwab_and_trace(self):
        class Ambiguous:
            def pipe(self, documents, **kw):
                for text, key in documents:
                    yield NS(ents=[NS(text="Schwab", label_="PERSON")]), key

        event = {"title": "Schwab restores Thinkorswim trading", "articles": []}
        result = ner.extract_entities([event], nlp=Ambiguous())[0]
        self.assertEqual(result["entities"][0]["salience"], "core")
        self.assertEqual(
            result["entity_extraction_trace"][0]["final_name"], "Charles Schwab"
        )
        self.assertEqual(
            result["entity_extraction_trace"][0]["original_label"], "PERSON"
        )
        self.assertEqual(result["entities"][0]["label"], "ORG")

    def test_ner_review_bounded(self):
        from analysis.entity_review import resolve_conflicts
        from pipeline.runtime import Run, ACTIVE

        with (
            tempfile.TemporaryDirectory() as root,
            patch.dict(os.environ, GEOPULSE_NER_LLM_LIMIT="1"),
            patch.object(ec, "get_client") as client,
        ):
            trace = [
                dict(
                    reason="model",
                    label=k,
                    name="Foo",
                    surface="Foo",
                    offset=0,
                    article_id=None,
                )
                for k in ["ORG", "PRODUCT"]
            ]
            run = Run(Path(root), Path(root) / "stage")
            token = ACTIVE.set(run)
            try:
                client.return_value.responses.create.return_value = NS(
                    output_text='{"0":"ORG","1":"ORG"}',
                    status="completed",
                    usage=NS(input_tokens=40, output_tokens=10),
                )
                for _ in range(2):
                    copy = [r.copy() for r in trace]
                    resolve_conflicts(copy, {(0, None): "Foo earnings"}, 0)
                    self.assertEqual(copy[1]["label"], "ORG")
                self.assertEqual(run.meta["ner_review"]["cache_hits"], 1)
                self.assertEqual(run.meta["ner_review"]["api_calls"], 1)
            finally:
                ACTIVE.reset(token)

    def test_metrics(self):
        rows = json.loads(Path("test/fixtures/classification.json").read_text())
        self.assertEqual(evaluate(rows, {})["n"], 0)
        preds = {
            r["article"]["uuid"]: dict(
                category=r["original_category"], status=r["original_status"]
            )
            for r in rows
        }
        result = evaluate(rows, preds, "automatic")
        self.assertEqual(result["confusion_matrix"], [[2, 1], [1, 3]])

    def test_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "test.log"

            def operation():
                import sys

                print("Loading weights: 50%|", file=sys.stderr)
                print("[WARNING] retry token=private-demo")
                raise ValueError("Authorization: Bearer private-demo")

            self.assertEqual(run_with_file_logging(operation, log_path=log), 1)
            text = log.read_text()
            self.assertNotIn("private-demo", text)
            self.assertNotIn("Loading weights", text)
            self.assertIn("WARNING", text)
            self.assertIn("CRITICAL", text)
