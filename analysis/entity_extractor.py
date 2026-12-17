
"""GeoPulse: extract named entities from clustered English news events."""

import argparse
import json
import re
import unicodedata
from functools import lru_cache
from pathlib import Path

import spacy


MODEL = "en_core_web_sm"
BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_INPUT_PATH = BASE_DIR / "data" / "raw" / "clustered_events.json"
DEFAULT_OUTPUT_PATH = BASE_DIR / "data" / "raw" / "entity_enriched_events.json"

LABELS = {
    "PERSON",
    "ORG",
    "GPE",
    "LOC",
    "NORP",
    "PRODUCT",
    "FAC",
    "EVENT"
}

ALIASES = {
    "GPE": {
        "us": "United States",
        "u.s.": "United States",
        "u.s": "United States",
        "usa": "United States",
        "u.s.a.": "United States",
        "united states of america": "United States",
        "uk": "United Kingdom",
        "u.k.": "United Kingdom",
        "u.k": "United Kingdom",
        "republic of korea": "South Korea",
        "dprk": "North Korea",
    },
    "ORG": {
        "un": "United Nations",
        "u.n.": "United Nations",
        "eu": "European Union",
        "e.u.": "European Union",
    },
}


# ==========================================
# 1. spaCy 모델 로드
# ==========================================

@lru_cache(maxsize=1)
def load_model():
    try:
        return spacy.load(
            MODEL,
            disable=[
                "tagger",
                "parser",
                "attribute_ruler",
                "lemmatizer"
            ]
        )

    except OSError as exc:
        raise RuntimeError(
            f"Install the model: "
            f"python -m spacy download {MODEL}"
        ) from exc


# ==========================================
# 2. 개체 이름 정규화
# ==========================================

def extract_article_entities(articles, batch_size=32, nlp=None):
    events = [
        {"articles": [article]}
        for article in articles
    ]

    return [
        item["entities"]
        for item in extract_entities(
            events,
            batch_size=batch_size,
            nlp=nlp
        )
    ]

def normalize_entity(text, label):
    name = unicodedata.normalize("NFKC", text)

    name = re.sub(r"\s+", " ", name).strip()

    name = re.sub(
        r"[’']s$",
        "",
        name,
        flags=re.I
    ).strip()

    name = name.strip(" \t\n,;:\"“”‘’")

    return ALIASES.get(label, {}).get(
        name.casefold(),
        name
    )


# ==========================================
# 3. 텍스트 결합
# ==========================================

def join_text(*values):
    return "\n".join(
        v.strip()
        for v in values
        if isinstance(v, str) and v.strip()
    )


# ==========================================
# 4. 이벤트 및 기사 텍스트 추출
# ==========================================

def event_documents(events):

    for i, event in enumerate(events):

        text = join_text(
            event.get("title"),
            event.get("summary")
        )

        if text:
            yield text, (i, None)

        for j, article in enumerate(
            event.get("articles") or []
        ):

            text = join_text(
                article.get("title"),
                article.get("incipit")
            )

            if text:

                article_id = str(
                    article.get("uuid")
                    or f"article-{j}"
                )

                yield text, (i, article_id)


# ==========================================
# 5. 개체명 인식 (NER)
# ==========================================

def extract_entities(
    events,
    batch_size=32,
    nlp=None
):

    if not isinstance(events, list):
        raise ValueError(
            "Expected a list of event objects"
        )

    if not all(
        isinstance(event, dict)
        for event in events
    ):
        raise ValueError(
            "Each event must be an object"
        )

    if batch_size < 1:
        raise ValueError(
            "batch_size must be positive"
        )

    if not events:
        return []

    if nlp is None:
        nlp = load_model()

    records = [{} for _ in events]

    for doc, (i, article_id) in nlp.pipe(
        event_documents(events),
        as_tuples=True,
        batch_size=batch_size
    ):

        for ent in doc.ents:

            label = ent.label_

            if label not in LABELS:
                continue

            name = normalize_entity(
                ent.text,
                label
            )

            if not name:
                continue

            key = (
                label,
                name.casefold()
            )

            record = records[i].setdefault(
                key,
                {
                    "name": name,
                    "normalized": name.casefold(),
                    "label": label,
                    "aliases": set(),
                    "mentions": 0,
                    "article_ids": set(),
                    "in_event_summary": False,
                }
            )

            record["aliases"].add(ent.text)

            record["mentions"] += 1

            if article_id is None:

                record["in_event_summary"] = True

            else:

                record["article_ids"].add(
                    article_id
                )

    # ======================================
    # 6. 결과 정리 및 중복 제거
    # ======================================

    enriched = []

    for event, entities in zip(events, records):

        output = []

        for record in entities.values():

            record["aliases"] = sorted(
                record["aliases"],
                key=str.casefold
            )

            record["article_ids"] = sorted(
                record["article_ids"]
            )

            record["article_count"] = len(
                record["article_ids"]
            )

            output.append(record)

        output.sort(
            key=lambda e: (
                -e["article_count"],
                -e["mentions"],
                e["normalized"],
                e["label"]
            )
        )

        enriched.append({
            **event,
            "entities": output
        })

    return enriched


# ==========================================
# 7. JSON 저장
# ==========================================

def save_entities(events, output_path):

    output_path = Path(output_path)

    output_path.parent.mkdir(
        parents=True,
        exist_ok=True
    )

    temporary = output_path.with_suffix(
        output_path.suffix + ".tmp"
    )

    temporary.write_text(
        json.dumps(
            events,
            ensure_ascii=False,
            indent=2
        ),
        encoding="utf-8"
    )

    temporary.replace(output_path)


# ==========================================
# 8. 독립 실행
# ==========================================

def main():

    parser = argparse.ArgumentParser(
        description=__doc__
    )

    parser.add_argument(
        "--input",
        type=Path,
        default=DEFAULT_INPUT_PATH
    )

    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT_PATH
    )

    parser.add_argument(
        "--batch-size",
        type=int,
        default=32
    )

    args = parser.parse_args()

    if args.input.resolve() == args.output.resolve():
        parser.error(
            "Input and output must be different files"
        )

    events = json.loads(
        args.input.read_text(encoding="utf-8")
    )

    print(
        f"[NER] Input: {len(events)} events",
        flush=True
    )

    result = extract_entities(
        events,
        batch_size=args.batch_size
    )

    save_entities(
        result,
        args.output
    )

    total_entities = sum(
        len(e["entities"])
        for e in result
    )

    events_with_entities = sum(
        bool(e["entities"])
        for e in result
    )

    print(
        f"[NER] Extracted: "
        f"{total_entities} event-entity records"
    )

    print(
        f"[NER] Events with entities: "
        f"{events_with_entities}/{len(result)}"
    )

    print(
        f"[NER] Saved: {args.output}"
    )


if __name__ == "__main__":
    import sys

    sys.path.insert(
        0,
        str(Path(__file__).resolve().parent.parent)
    )

    from run_logging import run_with_file_logging

    raise SystemExit(
        run_with_file_logging(
            main,
            run_name="Entity extraction"
        )
    )
