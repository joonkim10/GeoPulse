import argparse
import json
import os
from copy import deepcopy

from dotenv import load_dotenv

from pipeline.analysis_progress import AnalysisProgress
from pipeline.integrity import (
    ArtifactIntegrityError,
    build_run_manifest,
    load_collected_news,
    validate_run_artifacts,
    verify_manifest_against_disk,
)
from pipeline.run_context import (
    ARTIFACT_BY_FILENAME,
    BASE_DIR,
    RunContext,
    importance_unresolved,
    resolve_published_run,
)
from run_logging import progress_stage, run_with_file_logging


def _replace_embedded_run_ids(value, run_id):
    if isinstance(value, dict):
        return {
            key: run_id if key == "run_id" else _replace_embedded_run_ids(item, run_id)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_replace_embedded_run_ids(item, run_id) for item in value]
    return value


def _validate_checkpoint_source(ctx, source_run_id):
    if not source_run_id:
        raise ValueError("A published source run is required for checkpoint execution")
    published = resolve_published_run(ctx.runs_dir)
    if published is None or published[0] != source_run_id:
        raise ValueError("Checkpoint source must be the latest published run")
    _, source_dir, manifest = published
    summary = validate_run_artifacts(
        source_dir,
        source_run_id,
        check_manifest=True,
        require_analysis=True,
    )
    if importance_unresolved(summary):
        raise ValueError("Unresolved importance review. Restart from filtering.")
    return source_dir, manifest


def _seed_checkpoint(ctx, source_dir, manifest):
    """Copy manifested JSON artifacts and bind them to this new run."""
    copied = set()
    root = source_dir.resolve(strict=True)
    for entry in manifest.get("files", []):
        filename = entry.get("filename")
        if (
            filename not in ARTIFACT_BY_FILENAME
            or filename in copied
        ):
            raise ValueError("Checkpoint manifest contains an unknown or duplicate artifact")
        source = root / filename
        if source.is_symlink() or source.resolve(strict=True).parent != root:
            raise ValueError(f"Unsafe checkpoint artifact: {filename}")
        payload = json.loads(source.read_text(encoding="utf-8"))
        ctx.write_json(filename, _replace_embedded_run_ids(payload, ctx.run_id))
        copied.add(filename)

    required = {
        "news.json",
        "semantic_filtered_news.json",
        "review_news.json",
        "dropped_news.json",
        "review_decisions.json",
        "clustered_events.json",
        "event_relationships.json",
        "entity_enriched_events.json",
        "cluster_pair_audit.json",
    }
    if not required.issubset(copied):
        raise ValueError("Checkpoint source is missing required pipeline artifacts")


def _checkpoint_candidates(ctx):
    from preprocessing.review_triage import article_review_key

    passed = ctx.read_json("semantic_filtered_news.json")
    review = ctx.read_json("review_news.json")
    decisions = ctx.read_json("review_decisions.json").get("decisions", [])
    decisions_by_id = {
        str(row.get("article_id") or ""): row
        for row in decisions
        if isinstance(row, dict)
    }
    candidates = list(passed)
    for article in review:
        decision = decisions_by_id.get(article_review_key(article), {})
        if decision.get("decision") != "approved":
            continue
        candidates.append({
            **article,
            "review_decision": "approved",
            "review_decision_source": decision.get("decision_source"),
            "review_decision_reason": decision.get("decision_reason"),
        })
    return candidates


def _run_final_analysis(events, ctx, *, use_grok, start_from="collection", location_status=None):
    """Run GPU-owning analysis stages sequentially before publishing outputs."""
    from analysis.entity_extractor import save_entities
    from analysis.location_resolution import run as resolve_locations
    from analysis.map_localization import generate_map_display_events
    from analysis.stock_extractor import run_stage as extract_stocks
    from analysis.yfinance_prices import run_stage as extract_stock_prices

    progress = AnalysisProgress(ctx, start_from)

    def stock_branch(stock_events):
        progress.run("stock_extraction", extract_stocks, stock_events, ctx)
        progress.run("prices", extract_stock_prices, ctx)

    if start_from in {"stock_extraction", "map_localization"}:
        if start_from == "stock_extraction":
            stock_branch(events)
        progress.run("map_localization", generate_map_display_events, events, ctx)
        return location_status

    # GLiNER and local Qwen share the single RunPod GPU. Complete and release the
    # location model before the stock stage can wake the local generation server.
    location_status = progress.run(
        "location",
        resolve_locations,
        events,
        audit_path=ctx.artifact_path("location_extraction_audit.json"),
        cache=ctx.cache_dir / "geocoding.sqlite3",
        run_id=ctx.run_id,
        use_grok=use_grok,
    )
    save_entities(events, ctx.artifact_path("entity_enriched_events.json"))

    stock_events = deepcopy(events)
    for event in stock_events:
        event.pop("primary_location", None)
    stock_branch(stock_events)
    progress.run("map_localization", generate_map_display_events, events, ctx)
    return location_status


def _run_checkpoint_pipeline(ctx, start_from, source_run_id, use_grok):
    with progress_stage("checkpoint", start_from=start_from):
        source_dir, manifest = _validate_checkpoint_source(ctx, source_run_id)
        ctx.prepare()
        _seed_checkpoint(ctx, source_dir, manifest)
    ctx.start_from = start_from
    ctx.source_run_id = source_run_id
    print(f"[CHECKPOINT] start_from={start_from} source_run_id={source_run_id}", flush=True)

    if start_from == "clustering":
        enriched_events = _cluster_and_enrich(_checkpoint_candidates(ctx), ctx)
    else:
        enriched_events = ctx.read_json("entity_enriched_events.json")

    location_status = None
    if start_from in {"stock_extraction", "map_localization"}:
        source_summary = manifest.get("summary", {})
        if not isinstance(source_summary, dict):
            source_summary = {}
        location_status = source_summary.get("location_status")
        if location_status not in {"success", "partial_failure", "failed"}:
            location_status = {
                "completed_with_warnings": "partial_failure",
                "partial_failure": "failed",
            }.get(source_summary.get("status"), "success")

    location_status = _run_final_analysis(
        enriched_events, ctx, use_grok=use_grok, start_from=start_from,
        location_status=location_status,
    )
    return _publish_run(ctx, location_status)


def _main_impl(
    selected_feed_ids=None,
    use_grok=True,
    run_id=None,
    data_dir=None,
    *,
    start_from="collection",
    source_run_id=None,
    importance_mode="embedding",
):
    # Load settings before importing collectors or freezing embedding identities.
    load_dotenv(BASE_DIR / ".env")
    if start_from not in {
        "collection", "filtering", "clustering", "location", "stock_extraction", "map_localization",
    }:
        raise ValueError(f"Unsupported pipeline checkpoint: {start_from}")
    if importance_mode not in {"embedding", "direct_llm"}:
        raise ValueError(f"Unsupported news importance mode: {importance_mode}")
    configured_run_id = run_id or os.getenv("GEOPULSE_RUN_ID") or None
    ctx = RunContext(run_id=configured_run_id, data_dir=data_dir)
    ctx.importance_mode = importance_mode
    print(f"[RUN] id={ctx.run_id}", flush=True)
    print(f"[RUN] output_dir={ctx.run_dir}", flush=True)
    if start_from not in {"collection", "filtering"}:
        return _run_checkpoint_pipeline(ctx, start_from, source_run_id, use_grok)

    with progress_stage("collection" if start_from == "collection" else "reuse_collection"):
        from collectors.news import fetch_news, save_news

        if start_from == "filtering":
            if not source_run_id or source_run_id == ctx.run_id or selected_feed_ids:
                raise ValueError("Filtering requires a separate source run and no feed selection")
            articles = load_collected_news(ctx.runs_dir, source_run_id)
            ctx.prepare(require_new=True)
            ctx.start_from = start_from
            ctx.source_run_id = source_run_id
            print(f"[CHECKPOINT] start_from=filtering source_run_id={source_run_id}", flush=True)
            articles = _replace_embedded_run_ids(articles, ctx.run_id)
        else:
            if source_run_id is not None:
                raise ValueError("source_run_id is only valid for checkpoint execution")
            ctx.prepare()
            print("\n===== NEWS COLLECTION =====")
            articles = fetch_news(selected_feed_ids=selected_feed_ids, use_grok=use_grok)
            if not articles:
                raise RuntimeError("선택한 RSS 피드에서 뉴스를 수집하지 못했습니다")
        print(f"[COLLECTED] {len(articles)}개", flush=True)
        save_news(articles, "news.json", output_dir=ctx.run_dir)

    candidates = _filter_articles(articles, ctx, importance_mode=importance_mode)
    enriched_events = _cluster_and_enrich(candidates, ctx)
    location_status = _run_final_analysis(enriched_events, ctx, use_grok=use_grok)
    total_entities = sum(len(event.get("entities", [])) for event in enriched_events)
    events_with_entities = sum(bool(event.get("entities")) for event in enriched_events)
    print(f"[NER] Extracted: {total_entities} event-entity records")
    print(f"[NER] Events with entities: {events_with_entities}/{len(enriched_events)}")
    print(f"[NER] Saved: {ctx.artifact_path('entity_enriched_events.json')}")
    return _publish_run(ctx, location_status)


def _filter_articles(articles, ctx, *, importance_mode="embedding"):
    with progress_stage("filter_initialization"):
        from preprocessing import qwen_embedding
        from preprocessing.review_triage import select_approved_review_articles
        from collectors.news import save_news

    if importance_mode == "direct_llm":
        from analysis.news_importance_verifier import classify_articles
        from preprocessing import local_model_runtime

        print("\n===== DIRECT LLM IMPORTANCE CLASSIFICATION =====")
        with progress_stage("importance_classification", articles=len(articles)) as set_outcome:
            results, importance_audit = classify_articles(
                articles,
                run_id=ctx.run_id,
                importance_mode="direct_llm",
                stage="news_importance_classification",
            )
            importance_audit["importance_mode"] = "direct_llm"
            set_outcome(importance_audit["status"])
            ctx.write_json("news_importance_audit.json", importance_audit)

        warm = results["passed"] + results["review"]
        local_model_runtime.sleep_local_inference_server()
        try:
            with progress_stage("event_embeddings", articles=len(warm)):
                qwen_embedding.precompute_event_embeddings(warm)
        finally:
            qwen_embedding.release_model()
    else:
        from preprocessing import semantic_filter
        from analysis.news_importance_verifier import verify_uncertain

        print("\n===== SEMANTIC FILTERING =====")
        try:
            with progress_stage("semantic_filter", articles=len(articles)):
                results = semantic_filter.analyze_news(articles, show_all=False)
            warm = results["passed"] + results["review"]
            with progress_stage("event_embeddings", articles=len(warm)):
                qwen_embedding.precompute_event_embeddings(warm)
        finally:
            semantic_filter.load_engine.cache_clear()
            qwen_embedding.release_model()

        with progress_stage("importance_verification", review=len(results["review"])) as set_outcome:
            results, importance_audit = verify_uncertain(results, run_id=ctx.run_id)
            set_outcome(importance_audit["status"])
            importance_audit["importance_mode"] = "embedding"
            ctx.write_json("news_importance_audit.json", importance_audit)

    filenames = {
        "passed": "semantic_filtered_news.json",
        "review": "review_news.json",
        "dropped": "dropped_news.json",
    }

    for status, filename in filenames.items():
        save_news(results[status], filename, output_dir=ctx.run_dir)

    for status in ["passed", "review", "dropped"]:

        print(f"\n===== {status.upper()} =====")

        for article in results[status]:
            if "relevance_prob" in article:
                details = (
                    f"[{article['relevance_prob']:.2f}] "
                    f"[{article['semantic_margin']:+.3f}] "
                    f"[{article['category']}] "
                )
            else:
                details = (
                    f"[{article.get('importance_validation', {}).get('verdict', status.upper())}] "
                )
            print(
                f"{details}{article.get('title', '')}"
                + (f"  ({article.get('reason', '')})" if status == "dropped" else "")
            )

    print("\n===== REVIEW SELECTION =====")
    with progress_stage("review_selection", review=len(results["review"])):
        approved, report = select_approved_review_articles(
            results["review"], approvals_path=ctx.data_dir / "review_approvals.json", run_id=ctx.run_id
        )
        save_news(report, "review_decisions.json", output_dir=ctx.run_dir)
        counts = report["counts"]
        candidates = results["passed"] + approved
        summary = {
            "articles": len(articles), "passed": len(results["passed"]),
            "review": len(results["review"]), "dropped": len(results["dropped"]),
            "approved_review": len(approved), "rejected_review": counts["rejected"],
            "pending_review": counts["pending_review"], "clustering_input": len(candidates),
        }
        print(f"[REVIEW] {json.dumps(summary)}", flush=True)
        unresolved = importance_unresolved(summary)
        importance_audit["selection"] = {
            **summary, "status": "failed" if unresolved else "completed",
            "failure_reason": "all_review_without_approval" if unresolved else None,
        }
        ctx.write_json("news_importance_audit.json", importance_audit)
        if unresolved:
            reason = (
                f"All {len(articles)} articles in REVIEW with no approval "
                f"(verifier={importance_audit['status']}, pending={counts['pending_review']})"
            )
            print(f"[PUBLISH ABORTED] {reason}", flush=True)
            raise RuntimeError(reason)
    return candidates


def _cluster_and_enrich(candidates, ctx):
    with progress_stage("analysis_initialization"):
        from collectors.news import fetch_public_article_bodies, save_news
        from preprocessing.event_cluster import cluster_events, print_events
        from analysis.cluster_reconciliation import reconcile
        from analysis.entity_extractor import extract_entities
        from analysis.event_relationship_verifier import CallBudget, synchronize, verify

    print("\n===== PUBLIC ARTICLE BODY ENRICHMENT =====")
    with progress_stage("article_bodies", articles=len(candidates)):
        fetch_public_article_bodies(candidates)

    print("\n===== EVENT CLUSTERING =====")
    with progress_stage("clustering", articles=len(candidates)):
        events, cluster_state = cluster_events(
            candidates,
            similarity_threshold=0.65,
            max_time_gap_hours=72,
            output_dir=ctx.run_dir,
            run_id=ctx.run_id,
            return_state=True,
            cache_path=ctx.cache_dir / "event_cluster.sqlite3",
        )
        synchronize(events, [])
        save_news(events, "clustered_events.json", output_dir=ctx.run_dir)
        print_events(events)

    print("\n===== CLUSTER SUMMARY =====")
    print(f"[INPUT] {len(candidates)}개")
    print(f"[EVENTS] {len(events)}개")
    print(f"[MERGED] {len(candidates) - len(events)}개")
    if candidates:
        print(f"[REDUCTION] {(1 - len(events) / len(candidates)) * 100:.1f}%")

    print("\n===== ENTITY EXTRACTION =====")
    with progress_stage("entity_extraction", events=len(events)):
        enriched_events = extract_entities(events)
    with progress_stage("relationship_verification", events=len(events)):
        cluster_audit = ctx.read_report("cluster_pair_audit.json")
        budget = CallBudget.after_clustering(cluster_audit["statistics"])
        verify(enriched_events, ctx, budget=budget)
    with progress_stage("reconciliation", events=len(events)):
        enriched_events = reconcile(
            enriched_events, cluster_state, ctx, budget=budget, cluster_audit=cluster_audit
        )
        events = [
            {k: v for k, v in event.items() if k not in ("entities", "map_locations")}
            for event in enriched_events
        ]
        save_news(events, "clustered_events.json", output_dir=ctx.run_dir)
        print(f"[FINAL EVENTS] {len(events)}개")
    return enriched_events


def main(
    selected_feed_ids=None,
    use_grok=True,
    run_id=None,
    data_dir=None,
    *,
    start_from="collection",
    source_run_id=None,
    importance_mode="embedding",
):
    try:
        return _main_impl(
            selected_feed_ids=selected_feed_ids,
            use_grok=use_grok,
            run_id=run_id,
            data_dir=data_dir,
            start_from=start_from,
            source_run_id=source_run_id,
            importance_mode=importance_mode,
        )
    finally:
        from preprocessing import local_model_runtime
        try:
            local_model_runtime.sleep_local_inference_server()
        except Exception as exc:
            print(
                "[WARNING] Local inference server could not release GPU memory: "
                + type(exc).__name__
            )


def _publish_run(ctx, location_status):
    """Only a verified, published run can finish with warnings."""
    # 11. 교차 산출물 무결성 및 SHA-256 검사
    print("\n===== INTEGRITY VALIDATION =====")
    try:
        with progress_stage("integrity", run_id=ctx.run_id):
            summary = validate_run_artifacts(ctx.run_dir, ctx.run_id, require_analysis=True)
            if importance_unresolved(summary):
                raise ArtifactIntegrityError(["All articles in REVIEW with no approval"])
            if location_status == "failed":
                ctx.run_status = "partial_failure"
                print(f"[PUBLISH ABORTED] Run {ctx.run_id} failed location analysis", flush=True)
                return ctx
            if location_status in ("success", "partial_failure"):
                status = "success" if location_status == "success" else "completed_with_warnings"
                summary.update(status=status, location_status=location_status)
            if getattr(ctx, "start_from", "collection") != "collection":
                summary.update(start_from=ctx.start_from, source_run_id=ctx.source_run_id)
            if getattr(ctx, "start_from", "collection") in {"collection", "filtering"}:
                summary["importance_mode"] = getattr(
                    ctx, "importance_mode", "embedding"
                )
            manifest = build_run_manifest(ctx.run_dir, ctx.run_id, summary=summary)
            verify_manifest_against_disk(ctx.run_dir, manifest)
    except ArtifactIntegrityError as error:
        for detail in error.errors:
            print(f"[INTEGRITY ERROR] {detail}")
        print(
            f"[PUBLISH ABORTED] Run {ctx.run_id} failed integrity validation; "
            "previous latest pointer was preserved."
        )
        raise

    # 12. 원자적 배포
    print("\n===== ATOMIC PUBLICATION =====")
    with progress_stage("publication", run_id=ctx.run_id):
        pointer = ctx.publish(manifest)
    ctx.run_status = summary.get("status", "success")
    print(f"[INTEGRITY OK] run_id={ctx.run_id} events={summary['events']} articles={summary['articles']}")
    print(f"[PUBLISHED] {ctx.latest_pointer_path} -> {pointer['run_id']}")
    return ctx


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run the GeoPulse news pipeline.")
    parser.add_argument(
        "--feed-id",
        action="append",
        dest="selected_feed_ids",
        help="RSS feed ID in publisher:category form; repeat to select multiple feeds.",
    )
    parser.add_argument(
        "--no-grok",
        action="store_false",
        dest="use_grok",
        default=True,
        help="Disable Grok API calls for news and location inference; OpenAI stock analysis remains separate.",
    )
    parser.add_argument(
        "--run-id",
        dest="run_id",
        default=None,
        help="Optional explicit run ID for the execution-scoped output directory.",
    )
    parser.add_argument(
        "--start-from",
        choices=(
            "collection",
            "filtering",
            "clustering",
            "location",
            "stock_extraction",
            "map_localization",
        ),
        default="collection",
        help=(
            "Start at collection, filtering saved news, event clustering, location extraction, "
            "stock extraction, or map title/description generation."
        ),
    )
    parser.add_argument(
        "--source-run-id",
        default=None,
        help="Source run for filtering saved news. Other checkpoints require the latest published run.",
    )
    parser.add_argument(
        "--importance-mode",
        choices=("embedding", "direct_llm"),
        default="embedding",
        help="News importance classifier: semantic embeddings or direct local Qwen3.5-27B classification.",
    )
    arguments = parser.parse_args()

    raise SystemExit(
        run_with_file_logging(
            lambda: main(
                arguments.selected_feed_ids,
                arguments.use_grok,
                run_id=arguments.run_id,
                start_from=arguments.start_from,
                source_run_id=arguments.source_run_id,
                importance_mode=arguments.importance_mode,
            ),
            run_name="GeoPulse pipeline",
        )
    )
