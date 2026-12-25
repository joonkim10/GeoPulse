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
        if start_from != "collection":
            raise AssertionError("checkpoint execution must not repeat filtering")
        if fail_stage == "filter":
            raise RuntimeError("Simulated filter failure")
        return {"passed": list(passed), "review": list(review), "dropped": list(dropped)}

    def fake_cluster(candidates, **kwargs):
        if start_from not in {"collection", "clustering"}:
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
    approvals_path = Path(data_dir) / "review_approvals.json"
    with (
        patch("collectors.news.fetch_news", side_effect=fake_fetch),
        patch("collectors.news.fetch_public_article_bodies", return_value={"attempted": 0, "fetched": 0, "skipped": 0, "failed": 0}),
        patch("preprocessing.semantic_filter.analyze_news", side_effect=fake_analyze),
        patch("preprocessing.qwen_embedding.precompute_event_embeddings"),
        patch("preprocessing.review_triage.DEFAULT_APPROVALS_PATH", approvals_path),
        patch("preprocessing.event_cluster.cluster_events", side_effect=fake_cluster),
        patch("preprocessing.event_cluster.get_client", return_value=api),
        patch("preprocessing.event_cluster.MAX_API_CALLS", 50),
        patch.dict(
            "os.environ",
            GEOPULSE_VERIFY_EVENT_RELATIONSHIPS="1",
            GEOPULSE_REVIEW_LLM_TRIAGE="0",
            GEOPULSE_MAP_LOCALIZATION="0",
            OPENAI_API_KEY="",
        ),
        patch("preprocessing.event_cluster.print_events"),
        patch("analysis.entity_extractor.extract_entities", side_effect=fake_extract_entities),
        patch("analysis.location_resolution.run", new=location_runner or Mock()),
        redirect_stdout(io.StringIO()),
    ):
        return pipeline_main.main(
            selected_feed_ids=["BBC:world"],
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
