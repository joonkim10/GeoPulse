import argparse

from run_logging import run_with_file_logging


def main(selected_feed_ids=None, use_grok=True):
    from collectors.news import (
        fetch_news,
        fetch_public_article_bodies,
        save_news,
    )
    from preprocessing.semantic_filter import analyze_news
    from preprocessing.review_triage import (
        select_approved_review_articles,
    )
    from preprocessing.event_cluster import cluster_events, print_events

    # 1. RSS 뉴스 수집
    print("\n===== NEWS COLLECTION =====")

    articles = fetch_news(
        selected_feed_ids=selected_feed_ids,
        use_grok=use_grok,
    )

    if not articles:
        raise RuntimeError("선택한 RSS 피드에서 뉴스를 수집하지 못했습니다")

    print(f"[COLLECTED] {len(articles)}개")

    # 2. 원본 뉴스 저장
    save_news(articles, "news.json")

    # 3. 의미 기반 필터링
    print("\n===== SEMANTIC FILTERING =====")

    results = analyze_news(articles, show_all=False)

    # 4. 분석 결과 저장
    filenames = {
        "passed": "semantic_filtered_news.json",
        "review": "review_news.json",
        "dropped": "dropped_news.json"
    }

    for status, filename in filenames.items():
        save_news(results[status], filename)

    # 5. 분석 결과 출력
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

    # ======================================
    # REVIEW SELECTION & BODY ENRICHMENT
    # ======================================

    print("\n===== REVIEW SELECTION =====")

    approved_review, review_report = select_approved_review_articles(
        results["review"]
    )
    save_news(review_report, "review_decisions.json")
    print(
        f"[REVIEW] total={review_report['total_review_articles']} "
        f"approved={review_report['counts']['approved']} "
        f"rejected={review_report['counts']['rejected']} "
        f"pending={review_report['counts']['pending_review']}"
    )

    candidates = results["passed"] + approved_review

    print("\n===== PUBLIC ARTICLE BODY ENRICHMENT =====")
    fetch_public_article_bodies(candidates)

    # ======================================
    # EVENT CLUSTERING
    # ======================================

    print("\n===== EVENT CLUSTERING =====")

    events = cluster_events(
        candidates,
        similarity_threshold=0.65,
        max_time_gap_hours=72#,
        #debug_similarity=True
    )

    save_news(events, "clustered_events.json")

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

    from analysis.entity_extractor import (
        DEFAULT_OUTPUT_PATH,
        extract_entities,
        save_entities,
    )

    enriched_events = extract_entities(events)
    save_entities(enriched_events, DEFAULT_OUTPUT_PATH)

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
    print(f"[NER] Saved: {DEFAULT_OUTPUT_PATH}")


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
        help="Disable Grok web search and collect news from RSS feeds only.",
    )
    arguments = parser.parse_args()

    raise SystemExit(
        run_with_file_logging(
            lambda: main(arguments.selected_feed_ids, arguments.use_grok),
            run_name="GeoPulse pipeline"
        )
    )
