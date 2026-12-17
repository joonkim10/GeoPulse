
import json

from pathlib import Path
from collectors.news import fetch_news, save_news
from preprocessing.semantic_filter import analyze_news
from preprocessing.event_cluster import (
    cluster_events,
    print_events
)
from run_logging import run_with_file_logging



def main():

    root = Path(__file__).resolve().parent

    # 1. BBC RSS 뉴스 수집
    print("\n===== NEWS COLLECTION =====")

    articles = fetch_news()

    if not articles:
        raise RuntimeError("BBC 뉴스 수집 실패")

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
    # EVENT CLUSTERING
    # ======================================

    print("\n===== EVENT CLUSTERING =====")

    candidates = (
        results["passed"] + results["review"]
    )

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


if __name__ == "__main__":
    raise SystemExit(
        run_with_file_logging(
            main,
            run_name="GeoPulse pipeline"
        )
    )