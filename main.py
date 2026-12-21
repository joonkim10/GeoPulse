import argparse
import os

from pipeline.integrity import (
    ArtifactIntegrityError,
    build_run_manifest,
    validate_run_artifacts,
    verify_manifest_against_disk,
)
from pipeline.run_context import RunContext
from run_logging import run_with_file_logging


def main(selected_feed_ids=None, use_grok=True, run_id=None, data_dir=None):
    from analysis.cluster_reconciliation import reconcile
    from analysis.entity_extractor import (
        extract_entities,
        save_entities,
    )
    from analysis.event_relationship_verifier import CallBudget, synchronize, verify
    from analysis.location_resolution import run as resolve_locations
    from analysis.stock_extractor import run_stage as extract_stocks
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

    configured_run_id = run_id or os.getenv("GEOPULSE_RUN_ID") or None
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

    # 9. 사건 위치 추출 및 LLM 보완
    location_status = resolve_locations(
        enriched_events,
        audit_path=ctx.artifact_path("location_extraction_audit.json"),
        cache=ctx.cache_dir / "geocoding.sqlite3",
        run_id=ctx.run_id,
        use_grok=use_grok,
    )
    enriched_output_path = ctx.artifact_path("entity_enriched_events.json")
    save_entities(enriched_events, enriched_output_path)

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
    print(f"[NER] Saved: {enriched_output_path}")

    # 10. 최종 사건의 관련주 추출
    extract_stocks(enriched_events, ctx, use_grok=use_grok)

    return _publish_run(ctx, location_status)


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
        help="Disable Grok API calls for news, location inference and stocks.",
    )
    parser.add_argument(
        "--run-id",
        dest="run_id",
        default=None,
        help="Optional explicit run ID for the execution-scoped output directory.",
    )
    arguments = parser.parse_args()

    raise SystemExit(
        run_with_file_logging(
            lambda: main(
                arguments.selected_feed_ids,
                arguments.use_grok,
                run_id=arguments.run_id,
            ),
            run_name="GeoPulse pipeline",
        )
    )
