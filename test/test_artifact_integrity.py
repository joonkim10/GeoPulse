"""Tests for execution-scoped storage, atomic publication, integrity checks, and ZIP export."""

from contextlib import redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zipfile import ZipFile

import admin_server
import main as pipeline_main
from pipeline.integrity import (
    ArtifactIntegrityError,
    build_run_manifest,
    validate_run_artifacts,
)
from pipeline.run_context import (
    RunContext,
    load_latest_pointer,
    resolve_published_run,
)


def _article(uid, title, category="politics"):
    return {
        "uuid": uid,
        "original_url": f"https://example.com/articles/{uid}",
        "title": title,
        "incipit": f"Summary of {title}",
        "body": "",
        "published_at": "2026-12-18T10:00:00+00:00",
        "publisher": "BBC",
        "category": category,
        "relevance_prob": 0.91,
        "semantic_margin": 0.25,
        "reason": "relevant",
    }


def _run_mocked_pipeline(
    data_dir,
    run_id,
    articles,
    *,
    start_from="collection",
    source_run_id=None,
    passed_slice=None,
    review_slice=None,
    dropped_slice=None,
    fail_stage=None,
    cluster_delay=0.0,
    location_runner=None,
):
    passed = list(passed_slice if passed_slice is not None else articles[:2])
    review = list(review_slice if review_slice is not None else articles[2:3])
    dropped = list(dropped_slice if dropped_slice is not None else articles[3:])

    def fake_fetch(selected_feed_ids=None, use_grok=True):
        if start_from != "collection":
            raise AssertionError("checkpoint execution must not fetch RSS news")
        return list(articles)

    def fake_analyze(items, show_all=False):
        if start_from not in {"collection", "filtering"}:
            raise AssertionError("checkpoint execution must not repeat filtering")
        if items != articles:
            raise AssertionError("Unexpected article collection")
        if fail_stage == "filter":
            raise RuntimeError("Simulated filter failure")
        return {"passed": list(passed), "review": list(review), "dropped": list(dropped)}

    def fake_cluster(candidates, **kwargs):
        if start_from not in {"collection", "filtering", "clustering"}:
            raise AssertionError("downstream checkpoint must not recluster events")
        if cluster_delay:
            time.sleep(cluster_delay)
        if fail_stage == "cluster":
            raise RuntimeError("Simulated clustering failure")
        output_dir = Path(kwargs["output_dir"])
        rid = kwargs["run_id"]
        events = []
        for idx, art in enumerate(candidates):
            eid = f"{rid}-evt-{idx}"
            events.append({
                "event_id": eid,
                "title": art["title"],
                "category": art["category"],
                "article_count": 1,
                "source_count": 1,
                "related_event_ids": [],
                "cohesion": None,
                "articles": [art],
            })
        if len(events) >= 2:
            events[0]["related_event_ids"] = [events[1]["event_id"]]
            events[1]["related_event_ids"] = [events[0]["event_id"]]
            relationships = [{
                "event_a_id": events[0]["event_id"],
                "event_b_id": events[1]["event_id"],
                "relation": "RELATED_EVENT",
                "relationship_type": "RESPONSE",
                "direction": "A_TO_B",
                "evidence_count": 1,
                "supporting_articles": [{"uuid": candidates[0]["uuid"], "title": candidates[0]["title"]}],
                "claims": [],
                "conflicts": [],
                "verification_level": "article_pair_only",
                "event_level_verified": False,
            }]
            comparisons = [{
                "article_a": candidates[0]["title"],
                "article_b": candidates[1]["title"],
                "article_a_id": candidates[0]["uuid"],
                "article_b_id": candidates[1]["uuid"],
                "event_a_id": events[0]["event_id"],
                "event_b_id": events[1]["event_id"],
                "similarity": 0.72,
                "relation": "RELATED_EVENT",
                "relationship_type": "RESPONSE",
                "direction": "A_TO_B",
                "reason": "Direct response",
                "source": "llm",
            }]
        else:
            relationships = []
            comparisons = []

        (output_dir / "event_relationships.json").write_text(
            json.dumps({
                "schema_version": 1,
                "run_id": rid,
                "verification_note": "Article-pair aggregation only.",
                "relationship_count": len(relationships),
                "relationships": relationships,
            }, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        (output_dir / "cluster_pair_audit.json").write_text(
            json.dumps({
                "run_id": rid,
                "statistics": {
                    "run_id": rid,
                    "input_articles": len(candidates),
                    "output_events": len(events),
                    "merged_articles": len(candidates) - len(events),
                    "event_relationship_count": len(relationships),
                    "event_relationship_conflict_count": 0,
                    "api_calls": 1,
                    "llm_pairs": len(comparisons),
                    "cache_hits": 0,
                },
                "comparisons": comparisons,
            }, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return events, None

    def fake_extract_entities(events):
        if fail_stage == "entities":
            raise RuntimeError("Simulated entity extraction failure")
        return [{**ev, "entities": [{"name": "United States", "label": "GPE"}]} for ev in events]

    def respond(**kwargs):
        decisions = []
        for pair in json.loads(kwargs["input"])["pairs"]:
            decisions.append({
                "event_a_id": pair["A"]["event_id"], "event_b_id": pair["B"]["event_id"],
                "relation": "RELATED_EVENT", "relationship_type": "RESPONSE", "direction": "A_TO_B",
                "event_level_verified": True, "verification_level": "event_level",
                "confidence": 0.9, "reason": "Direct response",
                "evidence": [
                    {"article_id": a["article_id"], "quote": a["title"]}
                    for side in "AB" for a in pair[side]["articles"]
                ],
            })
        return SimpleNamespace(output_text=json.dumps({"results": decisions}))

    api = Mock()
    api.responses.create.side_effect = respond
    with (
        patch("collectors.news.fetch_news", side_effect=fake_fetch),
        patch("collectors.news.fetch_public_article_bodies", return_value={"attempted": 0, "fetched": 0, "skipped": 0, "failed": 0}),
        patch("preprocessing.semantic_filter.analyze_news", side_effect=fake_analyze),
        patch("preprocessing.qwen_embedding.precompute_event_embeddings"),
        patch("preprocessing.event_cluster.cluster_events", side_effect=fake_cluster),
        patch("preprocessing.event_cluster.get_client", return_value=api),
        patch("preprocessing.event_cluster.MAX_API_CALLS", 50),
        patch.dict(
            "os.environ",
            GEOPULSE_VERIFY_EVENT_RELATIONSHIPS="1",
            GEOPULSE_REVIEW_LLM_TRIAGE="0",
            GEOPULSE_LOCAL_LLM_BASE_URL="",
            GEOPULSE_MAP_LOCALIZATION="0",
            OPENAI_API_KEY="",
        ),
        patch("preprocessing.event_cluster.print_events"),
        patch("analysis.entity_extractor.extract_entities", side_effect=fake_extract_entities),
        patch("analysis.location_resolution.run", new=location_runner or Mock()),
        redirect_stdout(io.StringIO()),
    ):
        return pipeline_main.main(
            selected_feed_ids=None if start_from == "filtering" else ["BBC:world"],
            use_grok=False,
            run_id=run_id,
            data_dir=data_dir,
            start_from=start_from,
            source_run_id=source_run_id,
        )


class ArtifactConsistencyAndIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temp_dir.name)
        self.runs_dir = self.data_dir / "runs"
        self.raw_dir = self.data_dir / "raw"
        self.addCleanup(self.temp_dir.cleanup)

    def test_normal_run_publishes_consistent_artifacts_and_latest_pointer(self):
        articles = [
            _article("a1", "Rate hike announced"),
            _article("a2", "Markets react to rate hike"),
            _article("a3", "Borderline regional summit"),
            _article("a4", "Local food festival"),
        ]
        ctx = _run_mocked_pipeline(self.data_dir, "run-normal-001", articles)

        pointer = load_latest_pointer(self.runs_dir)
        self.assertIsNotNone(pointer)
        self.assertEqual(pointer["run_id"], "run-normal-001")

        resolved = resolve_published_run(self.runs_dir)
        self.assertIsNotNone(resolved)
        run_id, run_dir, manifest = resolved
        self.assertEqual(run_id, "run-normal-001")
        self.assertEqual(run_dir, ctx.run_dir)
        self.assertTrue(manifest["integrity_verified"])
        self.assertEqual(manifest["run_id"], "run-normal-001")
        map_copy = ctx.read_json("map_display_events.json")
        self.assertEqual(map_copy["run_id"], run_id)
        self.assertEqual(map_copy["model"], "gpt-6-luna")
        prices = ctx.read_json("stock_price_history.json")
        self.assertEqual(prices["run_id"], run_id)
        self.assertEqual(prices["provider"], "yfinance")
        self.assertIn(
            "map_display_events.json",
            {entry["filename"] for entry in manifest["files"]},
        )
        self.assertIn(
            "stock_price_history.json",
            {entry["filename"] for entry in manifest["files"]},
        )
        summary = validate_run_artifacts(run_dir, run_id, check_manifest=True)
        self.assertEqual(summary["articles"], 4)
        self.assertEqual(summary["passed"], 2)
        self.assertEqual(summary["review"], 1)
        self.assertEqual(summary["dropped"], 1)
        self.assertEqual(summary["events"], 2)
        self.assertEqual(summary["relationships"], 1)
        # Shared data/raw was never touched by the execution-scoped pipeline
        self.assertFalse((self.raw_dir / "news.json").exists())

    def test_all_review_stops_before_clustering_and_preserves_latest_then_replays_raw(self):
        articles = [_article(f"a-{i}", f"Story {i}") for i in range(207)]
        previous = _run_mocked_pipeline(self.data_dir, "previous", articles[:2])
        before = previous.latest_pointer_path.read_bytes()
        with self.assertRaisesRegex(RuntimeError, "All 207 articles in REVIEW"):
            _run_mocked_pipeline(
                self.data_dir, "unresolved", articles,
                passed_slice=[], review_slice=articles, dropped_slice=[],
                fail_stage="cluster",
            )
        failed = self.runs_dir / "unresolved"
        self.assertEqual(previous.latest_pointer_path.read_bytes(), before)
        self.assertFalse((failed / "manifest.json").exists())
        self.assertFalse((failed / "clustered_events.json").exists())
        audit = json.loads((failed / "news_importance_audit.json").read_text())
        self.assertEqual(audit["status"], "skipped")
        self.assertEqual(audit["selection"]["failure_reason"], "all_review_without_approval")
        self.assertEqual(audit["selection"]["pending_review"], 207)
        original = {p.name: p.read_bytes() for p in failed.iterdir()}
        rerun = _run_mocked_pipeline(
            self.data_dir, "refiltered", articles, start_from="filtering", source_run_id="unresolved"
        )
        self.assertEqual(original, {p.name: p.read_bytes() for p in failed.iterdir()})
        self.assertEqual(rerun.read_json("news.json"), articles)
        summary = rerun.read_json("manifest.json")["summary"]
        self.assertEqual(summary["start_from"], "filtering")
        self.assertEqual(summary["source_run_id"], "unresolved")
        self.assertEqual(summary["clustering_input"], 2)
        self.assertEqual(load_latest_pointer(self.runs_dir)["run_id"], "refiltered")

    def test_no_important_news_can_publish_after_all_drop_or_explicit_rejections(self):
        articles = [_article("a", "Sports roundup"), _article("b", "Film review")]
        (self.data_dir / "review_approvals.json").write_text(json.dumps({
            "approvals": {key: {"decision": "reject", "source": "manual", "reason": "Reviewed"}
                          for key in ("a", "b")},
        }))
        for name, review, dropped in (("drop", [], articles), ("reject", articles, [])):
            ctx = _run_mocked_pipeline(
                self.data_dir, name, articles, passed_slice=[], review_slice=review,
                dropped_slice=dropped, location_runner=Mock(return_value="success"),
            )
            pointer = load_latest_pointer(ctx.runs_dir)
            self.assertEqual(pointer["run_id"], name)
            self.assertEqual(pointer["summary"]["status"], "success")
            self.assertEqual(pointer["summary"]["events"], 0)

    def test_manual_approval_resolves_review_only_collection(self):
        articles = [_article("a", "Policy announced"), _article("b", "Other story")]
        (self.data_dir / "review_approvals.json").write_text(json.dumps({
            "approvals": {"a": {"decision": "approve", "source": "manual", "reason": "Verified"}}
        }))
        ctx = _run_mocked_pipeline(
            self.data_dir, "approved", articles, passed_slice=[], review_slice=articles,
            dropped_slice=[],
        )
        self.assertEqual(ctx.read_json("manifest.json")["summary"]["approved_review"], 1)
        self.assertEqual(len(ctx.read_json("clustered_events.json")), 1)
        decisions = ctx.read_json("review_decisions.json")
        decisions["counts"].update(pending_review=0, rejected=1)
        ctx.write_json("review_decisions.json", decisions)
        with self.assertRaisesRegex(ArtifactIntegrityError, "disagree with review counts"):
            validate_run_artifacts(ctx.run_dir, ctx.run_id)

    def test_filtering_replays_non_latest_news_and_rejects_changed_source_or_reused_run_id(self):
        articles = [_article("a", "First story"), _article("b", "Second story")]
        source = _run_mocked_pipeline(self.data_dir, "source", articles)
        _run_mocked_pipeline(self.data_dir, "newer", articles[:1])
        old_news = source.artifact_path("news.json").read_bytes()
        result = _run_mocked_pipeline(
            self.data_dir, "replayed", articles, start_from="filtering", source_run_id="source"
        )
        self.assertEqual(result.read_json("news.json"), articles)
        self.assertEqual(source.artifact_path("news.json").read_bytes(), old_news)
        with self.assertRaisesRegex(ValueError, "separate source run"):
            _run_mocked_pipeline(
                self.data_dir, "source", articles, start_from="filtering", source_run_id="source"
            )
        source.write_json("news.json", articles[:1])
        with self.assertRaisesRegex(ArtifactIntegrityError, "source manifest mismatch"):
            _run_mocked_pipeline(
                self.data_dir, "invalid", articles, start_from="filtering", source_run_id="source"
            )
        self.assertFalse((self.runs_dir / "invalid").exists())
        self.assertEqual(load_latest_pointer(self.runs_dir)["run_id"], "replayed")

    def test_clustering_checkpoint_uses_latest_validated_run_and_publishes_new_run(self):
        articles = [
            _article("checkpoint-a", "A new policy was announced"),
            _article("checkpoint-b", "Markets react to the policy"),
            _article("checkpoint-c", "A review article"),
        ]
        source = _run_mocked_pipeline(self.data_dir, "checkpoint-source", articles)
        resumed = _run_mocked_pipeline(
            self.data_dir,
            "checkpoint-clustering",
            articles,
            start_from="clustering",
            source_run_id=source.run_id,
        )

        self.assertEqual(load_latest_pointer(self.runs_dir)["run_id"], resumed.run_id)
        self.assertEqual(resumed.read_json("news.json"), source.read_json("news.json"))
        self.assertEqual(
            resumed.read_json("review_decisions.json")["run_id"], resumed.run_id
        )
        self.assertEqual(
            resumed.read_json("cluster_pair_audit.json")["run_id"], resumed.run_id
        )
        manifest = resumed.read_json("manifest.json")
        self.assertEqual(manifest["summary"]["start_from"], "clustering")
        self.assertEqual(manifest["summary"]["source_run_id"], source.run_id)
        validate_run_artifacts(
            resumed.run_dir,
            resumed.run_id,
            check_manifest=True,
            require_analysis=True,
        )

    def test_location_checkpoint_reuses_analysis_without_reclustering(self):
        articles = [
            _article("location-a", "The ministry changed its national policy"),
            _article("location-b", "The policy affected local markets"),
            _article("location-c", "A review article"),
        ]
        source = _run_mocked_pipeline(self.data_dir, "location-source", articles)
        resumed = _run_mocked_pipeline(
            self.data_dir,
            "location-resumed",
            articles,
            start_from="location",
            source_run_id=source.run_id,
        )

        self.assertEqual(load_latest_pointer(self.runs_dir)["run_id"], resumed.run_id)
        self.assertEqual(
            resumed.read_json("clustered_events.json"),
            source.read_json("clustered_events.json"),
        )
        self.assertEqual(
            resumed.read_json("event_relationships.json")["run_id"], resumed.run_id
        )
        self.assertEqual(
            resumed.read_json("stock_extraction_audit.json")["run_id"], resumed.run_id
        )
        manifest = resumed.read_json("manifest.json")
        self.assertEqual(manifest["summary"]["start_from"], "location")
        self.assertEqual(manifest["summary"]["source_run_id"], source.run_id)
        validate_run_artifacts(
            resumed.run_dir,
            resumed.run_id,
            check_manifest=True,
            require_analysis=True,
        )

    def test_stock_checkpoint_skips_location_and_runs_map_copy(self):
        from analysis.map_localization import generate_map_display_events
        from analysis.stock_extractor import run_stage as extract_stocks

        articles = [
            _article("stock-checkpoint-a", "A central bank announced a rate cut"),
            _article("stock-checkpoint-b", "Markets reacted to the rate cut"),
        ]
        source = _run_mocked_pipeline(self.data_dir, "stock-checkpoint-source", articles)
        location_runner = Mock()
        stock_runner = Mock(wraps=extract_stocks)
        map_runner = Mock(wraps=generate_map_display_events)
        with (
            patch.dict(
                "os.environ",
                OPENAI_API_KEY="",
                GEOPULSE_STOCK_EXTRACTION="1",
                GEOPULSE_MAP_LOCALIZATION="0",
            ),
            patch("analysis.location_resolution.run", new=location_runner),
            patch("analysis.stock_extractor.run_stage", new=stock_runner),
            patch("analysis.map_localization.generate_map_display_events", new=map_runner),
        ):
            resumed = pipeline_main.main(
                run_id="stock-checkpoint-resumed",
                data_dir=self.data_dir,
                start_from="stock_extraction",
                source_run_id=source.run_id,
            )

        location_runner.assert_not_called()
        stock_runner.assert_called_once()
        map_runner.assert_called_once()
        self.assertTrue(resumed.artifact_path("map_display_events.json").is_file())
        self.assertEqual(
            resumed.read_json("manifest.json")["summary"]["start_from"],
            "stock_extraction",
        )
        validate_run_artifacts(resumed.run_dir, resumed.run_id, check_manifest=True)

    def test_map_localization_checkpoint_runs_only_map_copy(self):
        from analysis.map_localization import generate_map_display_events
        from analysis.stock_extractor import run_stage as extract_stocks

        articles = [
            _article("map-checkpoint-a", "A parliament approved a budget"),
            _article("map-checkpoint-b", "The new budget changes energy spending"),
        ]
        source = _run_mocked_pipeline(self.data_dir, "map-checkpoint-source", articles)
        location_runner = Mock()
        stock_runner = Mock(wraps=extract_stocks)
        map_runner = Mock(wraps=generate_map_display_events)
        with (
            patch.dict(
                "os.environ",
                OPENAI_API_KEY="",
                GEOPULSE_STOCK_EXTRACTION="1",
                GEOPULSE_MAP_LOCALIZATION="0",
            ),
            patch("analysis.location_resolution.run", new=location_runner),
            patch("analysis.stock_extractor.run_stage", new=stock_runner),
            patch("analysis.map_localization.generate_map_display_events", new=map_runner),
        ):
            resumed = pipeline_main.main(
                run_id="map-checkpoint-resumed",
                data_dir=self.data_dir,
                start_from="map_localization",
                source_run_id=source.run_id,
            )

        location_runner.assert_not_called()
        stock_runner.assert_not_called()
        map_runner.assert_called_once()
        self.assertTrue(resumed.artifact_path("map_display_events.json").is_file())
        self.assertEqual(
            resumed.read_json("manifest.json")["summary"]["start_from"],
            "map_localization",
        )
        validate_run_artifacts(resumed.run_dir, resumed.run_id, check_manifest=True)

    def test_relationship_checkpoint_reuses_downstream_artifacts_and_skips_other_stages(self):
        from analysis import event_relationship_verifier
        from analysis.cluster_reconciliation import reconcile

        articles = [
            _article("relationship-a", "A central bank announced a rate cut"),
            _article("relationship-b", "Markets reacted to the rate cut"),
        ]

        def write_location_audit(events, *, audit_path, run_id, **kwargs):
            Path(audit_path).write_text(json.dumps({"run_id": run_id}), encoding="utf-8")
            return "success"

        source = _run_mocked_pipeline(
            self.data_dir,
            "relationship-source",
            articles,
            location_runner=write_location_audit,
        )
        _run_mocked_pipeline(self.data_dir, "relationship-newer-run", articles)
        preserved_names = (
            "event_stock_relations.json",
            "stock_extraction_audit.json",
            "stock_price_history.json",
            "location_extraction_audit.json",
            "map_display_events.json",
        )
        preserved = {
            name: pipeline_main._replace_embedded_run_ids(
                source.read_json(name), "relationship-resumed"
            )
            for name in preserved_names
        }
        verifier = Mock(wraps=event_relationship_verifier.verify)
        reconciler = Mock(wraps=reconcile)
        causal_client = Mock()
        judgment = SimpleNamespace(output_text=json.dumps({
            "verdict": "REVIEW", "direction": "UNKNOWN", "intermediate_event_ids": [],
            "explanation_ko": "발생일 확인 필요", "mechanism": "", "facts": [],
            "inferences": [], "alternative_causes": [], "common_cause": "", "evidence": [],
        }))
        causal_client.responses.create.side_effect = [
            judgment, judgment, SimpleNamespace(output_text=json.dumps({"explanation_ko": "추가 검토 필요"}))
        ]
        with (
            patch.dict("os.environ", GEOPULSE_LOCAL_LLM_BASE_URL="http://mock/v1"),
            patch("analysis.local_llm.configured", return_value=True),
            patch("analysis.local_llm.responses_client", return_value=causal_client),
            patch("preprocessing.event_cluster.get_client", return_value=causal_client),
            patch("preprocessing.event_cluster.cluster_events") as cluster_runner,
            patch("analysis.event_relationship_verifier.verify", new=verifier),
            patch("analysis.cluster_reconciliation.reconcile", new=reconciler),
            patch("analysis.location_resolution.run") as location_runner,
            patch("analysis.stock_extractor.run_stage") as stock_runner,
            patch("analysis.yfinance_prices.run_stage") as prices_runner,
            patch("analysis.map_localization.generate_map_display_events") as map_runner,
            patch(
                "preprocessing.event_cluster.get_generation_client",
                side_effect=AssertionError("checkpoint should reuse verified decisions"),
            ),
            redirect_stdout(io.StringIO()),
        ):
            resumed = pipeline_main.main(
                run_id="relationship-resumed",
                data_dir=self.data_dir,
                start_from="relationship_verification",
                source_run_id=source.run_id,
                use_grok=False,
            )

        cluster_runner.assert_not_called()
        verifier.assert_called_once()
        reconciler.assert_called_once()
        self.assertEqual(causal_client.responses.create.call_count, 3)
        audit = resumed.read_report("event_relationship_verification_audit.json")
        self.assertEqual(audit["causal_graph"]["edges"][0]["verdict"], "REVIEW")
        self.assertEqual(audit["previous_verification"]["comparisons"], source.read_report(
            "event_relationship_verification_audit.json")["comparisons"])
        location_runner.assert_not_called()
        stock_runner.assert_not_called()
        prices_runner.assert_not_called()
        map_runner.assert_not_called()
        for name in preserved_names:
            self.assertEqual(resumed.read_json(name), preserved[name])
        self.assertEqual(
            resumed.read_json("clustered_events.json"),
            pipeline_main._replace_embedded_run_ids(
                source.read_json("clustered_events.json"), resumed.run_id
            ),
        )
        self.assertEqual(
            resumed.read_json("entity_enriched_events.json"),
            pipeline_main._replace_embedded_run_ids(
                source.read_json("entity_enriched_events.json"), resumed.run_id
            ),
        )
        self.assertEqual(
            resumed.read_json("event_relationship_verification_audit.json")["run_id"],
            resumed.run_id,
        )
        self.assertTrue(resumed.artifact_path("cluster_reconciliation_audit.json").is_file())
        self.assertEqual(load_latest_pointer(self.runs_dir)["run_id"], "relationship-newer-run")
        self.assertEqual(resumed.read_json("manifest.json")["summary"]["status"], "review_required")
        with patch.object(RunContext, "publish") as publish:
            pipeline_main.publish_reviewed_run(resumed.run_id, data_dir=self.data_dir)
            publish.assert_called_once()
            self.assertEqual(publish.call_args.args[0]["summary"]["status"], "success")
            publish.reset_mock()
            resumed.write_json("map_display_events.json", {**preserved["map_display_events.json"], "tampered": True})
            with self.assertRaises(ArtifactIntegrityError):
                pipeline_main.publish_reviewed_run(resumed.run_id, data_dir=self.data_dir)
            publish.assert_not_called()
            resumed.write_json("map_display_events.json", preserved["map_display_events.json"])
        self.assertEqual(source.read_json("stock_extraction_audit.json")["run_id"], source.run_id)
        validate_run_artifacts(
            resumed.run_dir,
            resumed.run_id,
            check_manifest=True,
            require_analysis=True,
        )

    def test_relationship_checkpoint_failure_keeps_latest_pointer(self):
        articles = [
            _article("relationship-fail-a", "A central bank announced a rate cut"),
            _article("relationship-fail-b", "Markets reacted to the rate cut"),
        ]
        source = _run_mocked_pipeline(self.data_dir, "relationship-fail-source", articles)
        with patch(
            "analysis.event_relationship_verifier.verify",
            side_effect=RuntimeError("relationship verification failed"),
        ), patch.dict("os.environ", GEOPULSE_LOCAL_LLM_BASE_URL="http://mock/v1"), redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "relationship verification failed"):
                pipeline_main.main(
                    run_id="relationship-failed",
                    data_dir=self.data_dir,
                    start_from="relationship_verification",
                    source_run_id=source.run_id,
                    use_grok=False,
                )
        self.assertEqual(load_latest_pointer(self.runs_dir)["run_id"], source.run_id)

    def test_checkpoint_rejects_non_latest_source_before_creating_output(self):
        articles = [
            _article("stale-a", "A new policy was announced"),
            _article("stale-b", "Markets react to the policy"),
        ]
        source = _run_mocked_pipeline(self.data_dir, "stale-source", articles)
        _run_mocked_pipeline(self.data_dir, "newer-source", articles)

        with self.assertRaisesRegex(ValueError, "latest published run"):
            pipeline_main.main(
                run_id="rejected-checkpoint",
                data_dir=self.data_dir,
                start_from="location",
                source_run_id=source.run_id,
            )
        self.assertFalse(
            (self.runs_dir / "rejected-checkpoint").exists()
        )

    def test_failed_checkpoint_keeps_previous_published_run(self):
        articles = [
            _article("checkpoint-fail-a", "A new policy was announced"),
            _article("checkpoint-fail-b", "Markets react to the policy"),
        ]
        source = _run_mocked_pipeline(self.data_dir, "checkpoint-good", articles)

        with self.assertRaisesRegex(RuntimeError, "Simulated clustering failure"):
            _run_mocked_pipeline(
                self.data_dir,
                "checkpoint-failed",
                articles,
                start_from="clustering",
                source_run_id=source.run_id,
                fail_stage="cluster",
            )

        self.assertEqual(load_latest_pointer(self.runs_dir)["run_id"], source.run_id)
        self.assertTrue((source.run_dir / "manifest.json").is_file())
        self.assertFalse(
            (self.runs_dir / "checkpoint-failed" / "manifest.json").exists()
        )

    def test_mid_run_failure_preserves_previous_published_run(self):
        articles_v1 = [
            _article("v1-a1", "First run headline 1"),
            _article("v1-a2", "First run headline 2"),
            _article("v1-a3", "First run review"),
            _article("v1-a4", "First run dropped"),
        ]
        _run_mocked_pipeline(self.data_dir, "run-good-v1", articles_v1)

        articles_v2 = [
            _article("v2-a1", "Second run headline 1"),
            _article("v2-a2", "Second run headline 2"),
            _article("v2-a3", "Second run headline 3"),
            _article("v2-a4", "Second run review"),
            _article("v2-a5", "Second run dropped"),
        ]
        with self.assertRaises(RuntimeError):
            _run_mocked_pipeline(
                self.data_dir,
                "run-failed-v2",
                articles_v2,
                passed_slice=articles_v2[:3],
                review_slice=articles_v2[3:4],
                dropped_slice=articles_v2[4:],
                fail_stage="cluster",
            )

        # Latest pointer must still point cleanly to run-good-v1
        resolved = resolve_published_run(self.runs_dir)
        self.assertIsNotNone(resolved)
        run_id, run_dir, manifest = resolved
        self.assertEqual(run_id, "run-good-v1")
        self.assertEqual(manifest["summary"]["articles"], 4)
        self.assertFalse((self.runs_dir / "run-failed-v2" / "manifest.json").exists())

        # Admin download APIs continue serving run-good-v1 even when RUN_STATE is failed
        with (
            patch.object(admin_server, "RUNS_DIR", self.runs_dir),
            patch.object(admin_server, "RAW_DIR", self.raw_dir),
            patch.object(admin_server, "RUN_STATE", {"id": "run-failed-v2", "status": "failed"}),
        ):
            _, content = admin_server._load_download_file("news")
            self.assertEqual(len(json.loads(content)), 4)
            archive_bytes, zip_manifest = admin_server._build_json_archive()
            self.assertEqual(zip_manifest["run_id"], "run-good-v1")
            with ZipFile(io.BytesIO(archive_bytes)) as archive:
                self.assertEqual(len(json.loads(archive.read("news.json"))), 4)

    def test_stale_or_foreign_run_artifact_and_integrity_violations_blocked(self):
        articles = [
            _article("s1", "Article 1"),
            _article("s2", "Article 2"),
            _article("s3", "Article 3"),
            _article("s4", "Article 4"),
        ]
        ctx = _run_mocked_pipeline(self.data_dir, "run-clean", articles)
        run_dir = ctx.run_dir

        # Case A: Mismatched run_id from an older run
        audit_path = run_dir / "cluster_pair_audit.json"
        original_audit = audit_path.read_text(encoding="utf-8")
        tampered_audit = json.loads(original_audit)
        tampered_audit["run_id"] = "run-older-stale"
        audit_path.write_text(json.dumps(tampered_audit), encoding="utf-8")
        with self.assertRaises(ArtifactIntegrityError) as err:
            validate_run_artifacts(run_dir, "run-clean")
        self.assertTrue(any("run_id mismatch" in msg for msg in err.exception.errors))
        audit_path.write_text(original_audit, encoding="utf-8")

        # Case B: Article count mismatch (news != passed + review + dropped)
        news_path = run_dir / "news.json"
        original_news = news_path.read_text(encoding="utf-8")
        news_path.write_text(json.dumps(articles + [_article("s5", "Extra")]), encoding="utf-8")
        with self.assertRaises(ArtifactIntegrityError) as err:
            validate_run_artifacts(run_dir, "run-clean")
        self.assertTrue(any("Article count mismatch" in msg for msg in err.exception.errors))
        news_path.write_text(original_news, encoding="utf-8")

        # Case C: Re-merged/deleted event ID referenced by event_relationships.json
        rel_path = run_dir / "event_relationships.json"
        original_rel = rel_path.read_text(encoding="utf-8")
        bad_rel = json.loads(original_rel)
        bad_rel["relationships"][0]["event_b_id"] = "deleted-after-remerge-evt"
        rel_path.write_text(json.dumps(bad_rel), encoding="utf-8")
        with self.assertRaises(ArtifactIntegrityError) as err:
            validate_run_artifacts(run_dir, "run-clean")
        self.assertTrue(any("missing/merged event_b_id" in msg for msg in err.exception.errors))
        rel_path.write_text(original_rel, encoding="utf-8")

        # Case D: Entity-enriched events count/ID mismatch
        enriched_path = run_dir / "entity_enriched_events.json"
        original_enriched = enriched_path.read_text(encoding="utf-8")
        enriched_path.write_text(json.dumps(json.loads(original_enriched)[:1]), encoding="utf-8")
        with self.assertRaises(ArtifactIntegrityError) as err:
            validate_run_artifacts(run_dir, "run-clean")
        self.assertTrue(any("entity_enriched_events.json" in msg for msg in err.exception.errors))
        enriched_path.write_text(original_enriched, encoding="utf-8")

        # Case E: Optional downstream (location / stock) referencing unknown event_id
        loc_path = run_dir / "event_locations.json"
        loc_path.write_text(
            json.dumps({
                "run_id": "run-clean",
                "locations": [{"event_id": "nonexistent-evt-999", "country": "US"}],
            }),
            encoding="utf-8",
        )
        with self.assertRaises(ArtifactIntegrityError) as err:
            validate_run_artifacts(run_dir, "run-clean")
        self.assertTrue(any("event_locations.json" in msg for msg in err.exception.errors))
        loc_path.unlink()

        # Restored directory validates cleanly again
        validate_run_artifacts(run_dir, "run-clean", check_manifest=True)

    def test_concurrent_pipeline_runs_isolate_artifacts_and_publish_atomically(self):
        """Two concurrent runs write to separate run directories and never mix outputs."""
        errors = []
        results = {}

        def worker(run_id, count, delay):
            try:
                arts = [_article(f"{run_id}-a{i}", f"{run_id} title {i}") for i in range(count)]
                ctx = RunContext(run_id=run_id, data_dir=self.data_dir)
                ctx.prepare()
                passed = arts[: count - 2]
                review = arts[count - 2 : count - 1]
                dropped = arts[count - 1 :]

                ctx.write_json("news.json", arts)
                time.sleep(delay)
                ctx.write_json("semantic_filtered_news.json", passed)
                ctx.write_json("review_news.json", review)
                ctx.write_json("dropped_news.json", dropped)
                ctx.write_json("review_decisions.json", {
                    "schema_version": 1,
                    "run_id": run_id,
                    "counts": {"approved": 0, "rejected": 0, "pending_review": len(review)},
                    "total_review_articles": len(review),
                    "decisions": [{"article_id": review[0]["uuid"], "decision": "pending_review"}],
                })
                events = [
                    {
                        "event_id": f"{run_id}-evt-{i}",
                        "title": art["title"],
                        "article_count": 1,
                        "related_event_ids": [],
                        "articles": [art],
                    }
                    for i, art in enumerate(passed)
                ]
                ctx.write_json("clustered_events.json", events)
                ctx.write_json("event_relationships.json", {
                    "schema_version": 1,
                    "run_id": run_id,
                    "relationship_count": 0,
                    "relationships": [],
                })
                ctx.write_json("cluster_pair_audit.json", {
                    "run_id": run_id,
                    "statistics": {
                        "run_id": run_id,
                        "input_articles": len(passed),
                        "output_events": len(events),
                    },
                    "comparisons": [],
                })
                ctx.write_json("entity_enriched_events.json", [{**e, "entities": []} for e in events])

                summary = validate_run_artifacts(ctx.run_dir, run_id)
                manifest = build_run_manifest(ctx.run_dir, run_id, summary=summary)
                ctx.publish(manifest)
                results[run_id] = summary
            except BaseException as exc:
                errors.append(exc)

        t1 = threading.Thread(target=worker, args=("run-concurrent-A", 5, 0.05))
        t2 = threading.Thread(target=worker, args=("run-concurrent-B", 7, 0.02))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        self.assertEqual(errors, [])
        self.assertEqual(results["run-concurrent-A"]["articles"], 5)
        self.assertEqual(results["run-concurrent-B"]["articles"], 7)

        # Both run directories remain 100% isolated and internally valid
        validate_run_artifacts(self.runs_dir / "run-concurrent-A", "run-concurrent-A", check_manifest=True)
        validate_run_artifacts(self.runs_dir / "run-concurrent-B", "run-concurrent-B", check_manifest=True)

        # latest.json points atomically to one of the two complete runs, never mixed
        resolved = resolve_published_run(self.runs_dir)
        self.assertIsNotNone(resolved)
        latest_id, latest_dir, latest_manifest = resolved
        self.assertIn(latest_id, {"run-concurrent-A", "run-concurrent-B"})
        validate_run_artifacts(latest_dir, latest_id, check_manifest=True)
        expected_count = 5 if latest_id == "run-concurrent-A" else 7
        self.assertEqual(latest_manifest["summary"]["articles"], expected_count)

    def test_manifest_and_zip_export_verify_hashes_counts_and_single_run_isolation(self):
        articles = [
            _article("z1", "ZIP headline 1"),
            _article("z2", "ZIP headline 2"),
            _article("z3", "ZIP review"),
            _article("z4", "ZIP dropped"),
        ]
        ctx = _run_mocked_pipeline(self.data_dir, "run-zip-001", articles)

        # Put stale different files in legacy data/raw to prove ZIP never pulls from RAW_DIR
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        (self.raw_dir / "news.json").write_text(json.dumps([_article("stale", "Stale")]), encoding="utf-8")

        with (
            patch.object(admin_server, "RUNS_DIR", self.runs_dir),
            patch.object(admin_server, "RAW_DIR", self.raw_dir),
            patch.object(admin_server, "RUN_STATE", {"id": "run-zip-001", "status": "completed"}),
        ):
            archive_bytes, manifest = admin_server._build_json_archive()
            files_payload = admin_server._files_payload()
            self.assertEqual(files_payload["published_run_id"], "run-zip-001")

            with ZipFile(io.BytesIO(archive_bytes)) as archive:
                names = set(archive.namelist())
                self.assertIn("manifest.json", names)
                zipped_manifest = json.loads(archive.read("manifest.json"))
                self.assertEqual(zipped_manifest["run_id"], "run-zip-001")

                # The published manifest covers every backend artifact. ZIP exports
                # are intentionally limited to the existing admin download allowlist.
                allowed = {item["filename"] for item in admin_server.JSON_FILE_CATALOG}
                published = {item["filename"] for item in zipped_manifest["files"]}
                self.assertEqual(names, (allowed & published) | {"manifest.json"})
                self.assertIn("event_stock_relations.json", names)
                self.assertIn("map_display_events.json", names)
                self.assertEqual(zipped_manifest, ctx.read_json("manifest.json"))
                for entry in zipped_manifest["files"]:
                    self.assertEqual(entry["run_id"], "run-zip-001")
                    self.assertIn("sha256", entry)
                    self.assertIn("record_count", entry)
                    self.assertIn("schema_version", entry)
                    self.assertIn("created_at", entry)
                    raw_bytes = ctx.artifact_path(entry["filename"]).read_bytes()
                    if entry["filename"] in allowed:
                        self.assertEqual(archive.read(entry["filename"]), raw_bytes)
                    self.assertEqual(hashlib.sha256(raw_bytes).hexdigest(), entry["sha256"])
                    self.assertEqual(len(raw_bytes), entry["size_bytes"])

                self.assertEqual(len(json.loads(archive.read("news.json"))), 4)

            # Tampering with a file inside the published run causes ZIP export to fail loudly
            (ctx.run_dir / "news.json").write_text("[]", encoding="utf-8")
            with self.assertRaises(ValueError):
                admin_server._build_json_archive()


if __name__ == "__main__":
    unittest.main()
