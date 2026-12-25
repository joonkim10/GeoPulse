import argparse
import json
import os
from copy import deepcopy

from pipeline.analysis_progress import AnalysisProgress
from pipeline.integrity import (
    ArtifactIntegrityError,
    build_run_manifest,
    validate_run_artifacts,
    verify_manifest_against_disk,
)
from pipeline.run_context import (
    ARTIFACT_BY_FILENAME,
    RunContext,
    resolve_published_run,
)
from run_logging import run_with_file_logging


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
    validate_run_artifacts(
        source_dir,
        source_run_id,
        check_manifest=True,
        require_analysis=True,
    )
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


def _run_checkpoint_pipeline(
    ctx, start_from, source_run_id, use_grok
):
    from analysis.entity_extractor import extract_entities
    from analysis.event_relationship_verifier import CallBudget, synchronize, verify
    from collectors.news import fetch_public_article_bodies, save_news
    from preprocessing.event_cluster import cluster_events, print_events

    source_dir, manifest = _validate_checkpoint_source(ctx, source_run_id)
    ctx.prepare()
    _seed_checkpoint(ctx, source_dir, manifest)
    ctx.start_from = start_from
    ctx.source_run_id = source_run_id
    print(f"[RUN] id={ctx.run_id}")
    print(f"[RUN] output_dir={ctx.run_dir}")
    print(f"[CHECKPOINT] start_from={start_from} source_run_id={source_run_id}")

    if start_from == "clustering":
        candidates = _checkpoint_candidates(ctx)
        print(f"[CHECKPOINT] candidates={len(candidates)}")
        print("\n===== PUBLIC ARTICLE BODY ENRICHMENT =====")
        fetch_public_article_bodies(candidates)
        print("\n===== EVENT CLUSTERING =====")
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
        print("\n===== ENTITY EXTRACTION =====")
        enriched_events = extract_entities(events)
        cluster_audit = ctx.read_report("cluster_pair_audit.json")
        budget = CallBudget.after_clustering(cluster_audit["statistics"])
        verify(enriched_events, ctx, budget=budget)
        from analysis.cluster_reconciliation import reconcile

        enriched_events = reconcile(
            enriched_events,
            cluster_state,
            ctx,
            budget=budget,
            cluster_audit=cluster_audit,
        )
        events = [
            {
                key: value
                for key, value in event.items()
                if key not in ("entities", "map_locations")
            }
            for event in enriched_events
        ]
        save_news(events, "clustered_events.json", output_dir=ctx.run_dir)
        print(f"[FINAL EVENTS] {len(events)}개")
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
):
    if start_from not in {
        "collection",
        "clustering",
        "location",
        "stock_extraction",
        "map_localization",
    }:
        raise ValueError(f"Unsupported pipeline checkpoint: {start_from}")
    configured_run_id = run_id or os.getenv("GEOPULSE_RUN_ID") or None
    if start_from != "collection":
        ctx = RunContext(run_id=configured_run_id, data_dir=data_dir)
        return _run_checkpoint_pipeline(ctx, start_from, source_run_id, use_grok)
    if source_run_id is not None:
        raise ValueError("source_run_id is only valid for checkpoint execution")

    from analysis.cluster_reconciliation import reconcile
    from analysis.entity_extractor import extract_entities
    from analysis.event_relationship_verifier import CallBudget, synchronize, verify
    from collectors.news import (
        fetch_news,
        fetch_public_article_bodies,
        save_news,
    )
    from preprocessing.event_cluster import cluster_events, print_events
    from preprocessing.review_triage import (
        select_approved_review_articles,
    )
    from preprocessing.semantic_filter import analyze_news
    from analysis.news_importance_verifier import verify_uncertain
    from preprocessing import qwen_embedding
    from preprocessing import semantic_filter as semantic_filter_module

    ctx = RunContext(run_id=configured_run_id, data_dir=data_dir)
    ctx.prepare()

    print(f"[RUN] id={ctx.run_id}")
    print(f"[RUN] output_dir={ctx.run_dir}")

    # 1. RSS 뉴스 수집
    print("\n===== NEWS COLLECTION =====")

    articles = fetch_news(
        selected_feed_ids=selected_feed_ids,
        use_grok=use_grok,
    )

    if not articles:
        raise RuntimeError("선택한 RSS 피드에서 뉴스를 수집하지 못했습니다")

    print(f"[COLLECTED] {len(articles)}개")

    save_news(articles, "news.json", output_dir=ctx.run_dir)

    # 2. 의미 기반 필터링
    print("\n===== SEMANTIC FILTERING =====")

    results = analyze_news(articles, show_all=False)

    # Warm both importance and event-retrieval vectors before the local
    # generation server needs the GPU, then evict the embedding model.
    qwen_embedding.precompute_event_embeddings(
        results["passed"] + results["review"]
    )
    semantic_filter_module.load_engine.cache_clear()
    qwen_embedding.release_model()
    results, importance_audit = verify_uncertain(results, run_id=ctx.run_id)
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

            print(
                f"[{article['relevance_prob']:.2f}] "
                f"[{article['semantic_margin']:+.3f}] "
                f"[{article['category']}] "
                f"{article['title']}"
                + (
                    f"  ({article['reason']})"
                    if status == "dropped"
                    else ""
                )
            )

    # 3. 검토 기사 선별
    print("\n===== REVIEW SELECTION =====")

    approved_review, review_report = select_approved_review_articles(
        results["review"],
        run_id=ctx.run_id,
    )
    save_news(review_report, "review_decisions.json", output_dir=ctx.run_dir)
    print(
        f"[REVIEW] total={review_report['total_review_articles']} "
        f"approved={review_report['counts']['approved']} "
        f"rejected={review_report['counts']['rejected']} "
        f"pending={review_report['counts']['pending_review']}"
    )

    candidates = results["passed"] + approved_review

    # 4. 기사 본문 수집
    print("\n===== PUBLIC ARTICLE BODY ENRICHMENT =====")
    fetch_public_article_bodies(candidates)

    # 5. 사건 클러스터링
    print("\n===== EVENT CLUSTERING =====")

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

        reduction = (
            1 - len(events) / len(candidates)
        ) * 100

        print(f"[REDUCTION] {reduction:.1f}%")

    # 6. 클러스터된 사건에서 개체 추출
    print("\n===== ENTITY EXTRACTION =====")

    enriched_events = extract_entities(events)

    # 7. 사건 단위 관계 검증
    cluster_audit = ctx.read_report("cluster_pair_audit.json")
    budget = CallBudget.after_clustering(cluster_audit["statistics"])
    verify(enriched_events, ctx, budget=budget)

    # 8. 중복 사건 재통합 및 영향받은 관계 재검증
    enriched_events = reconcile(
        enriched_events, cluster_state, ctx, budget=budget, cluster_audit=cluster_audit
    )
    events = [
        {key: value for key, value in event.items() if key not in ("entities", "map_locations")}
        for event in enriched_events
    ]
    save_news(events, "clustered_events.json", output_dir=ctx.run_dir)
    print(f"[FINAL EVENTS] {len(events)}개")

    # 9. 위치 추출과 관련주 분석을 병렬 실행하고 각 후속 작업을 마친다.
    location_status = _run_final_analysis(enriched_events, ctx, use_grok=use_grok)

    total_entities = sum(
        len(event.get("entities", []))
        for event in enriched_events
    )
    events_with_entities = sum(
        bool(event.get("entities"))
        for event in enriched_events
    )

    print(f"[NER] Extracted: {total_entities} event-entity records")
    print(
        f"[NER] Events with entities: "
        f"{events_with_entities}/{len(enriched_events)}"
    )
    print(f"[NER] Saved: {ctx.artifact_path('entity_enriched_events.json')}")

    return _publish_run(ctx, location_status)


def main(
    selected_feed_ids=None,
    use_grok=True,
    run_id=None,
    data_dir=None,
    *,
    start_from="collection",
    source_run_id=None,
):
    try:
        return _main_impl(
            selected_feed_ids=selected_feed_ids,
            use_grok=use_grok,
            run_id=run_id,
            data_dir=data_dir,
            start_from=start_from,
            source_run_id=source_run_id,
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
        summary = validate_run_artifacts(ctx.run_dir, ctx.run_id, require_analysis=True)
        if location_status in ("success", "partial_failure", "failed"):
            status = {
                "success": "success",
                "partial_failure": "completed_with_warnings",
                "failed": "partial_failure",
            }[location_status]
            summary.update(status=status, location_status=location_status)
        if getattr(ctx, "start_from", "collection") != "collection":
            summary.update(
                start_from=ctx.start_from,
                source_run_id=ctx.source_run_id,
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
            "clustering",
            "location",
            "stock_extraction",
            "map_localization",
        ),
        default="collection",
        help=(
            "Start at news collection, event clustering, location extraction, "
            "stock extraction, or map title/description generation."
        ),
    )
    parser.add_argument(
        "--source-run-id",
        default=None,
        help="Latest published run to use as input for checkpoint execution.",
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
            ),
            run_name="GeoPulse pipeline",
        )
    )
