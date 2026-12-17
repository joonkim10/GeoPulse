import sys
import json
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

sys.path.insert(0, str(ROOT))

from analysis.entity_extractor import (
    extract_entities,
    save_entities
)
from run_logging import run_with_file_logging

INPUT_PATH = ROOT / "data/raw/clustered_events.json"
OUTPUT_PATH = ROOT / "data/raw/entity_enriched_events.json"

BATCH_SIZE = 32


def main():

    start = time.perf_counter()

    print("=" * 60)
    print("GeoPulse Entity Extraction Test")
    print("=" * 60)

    # 기존 클러스터링 결과 불러오기
    if not INPUT_PATH.exists():
        raise FileNotFoundError(INPUT_PATH)

    with open(INPUT_PATH, "r", encoding="utf-8") as f:
        events = json.load(f)

    print(f"[INPUT] Events: {len(events)}")
    print(f"[INPUT] File: {INPUT_PATH}")

    # 개체 추출 실행
    result = extract_entities(
        events,
        batch_size=BATCH_SIZE
    )

    # 이벤트별 결과 출력
    for i, event in enumerate(result, start=1):

        entities = event.get("entities", [])

        print("\n" + "-" * 60)
        print(f"[EVENT {i:03d}] {event.get('title')}")
        print(f"Entities: {len(entities)}")

        for entity in entities:

            print(
                f"  [{entity['label']:7}] "
                f"{entity['name']:30} "
                f"Mentions: {entity['mentions']:3} | "
                f"Articles: {entity['article_count']}"
            )

    # 결과 저장
    save_entities(result, OUTPUT_PATH)

    # 최종 통계
    total_entities = sum(
        len(event["entities"])
        for event in result
    )

    empty_events = sum(
        not event["entities"]
        for event in result
    )

    elapsed = time.perf_counter() - start

    print("\n" + "=" * 60)
    print("TEST COMPLETE")
    print("=" * 60)

    print(f"Total events    : {len(result)}")
    print(f"Total entities  : {total_entities}")
    print(f"Empty events    : {empty_events}")
    print(f"Average entities: {total_entities / max(len(result), 1):.2f}")
    print(f"Execution time  : {elapsed:.2f}s")
    print(f"Output          : {OUTPUT_PATH}")
    print("API calls       : 0")


if __name__ == "__main__":
    raise SystemExit(
        run_with_file_logging(
            main,
            run_name="Entity extraction test"
        )
    )
