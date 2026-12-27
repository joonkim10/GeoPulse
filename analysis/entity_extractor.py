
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

ORG_CANONICAL = {
    "nvidia": "Nvidia",
    "nvidia corporation": "Nvidia",
    "nvidia corp": "Nvidia",
    "openai": "OpenAI",
    "openai inc": "OpenAI",
    "samsung": "Samsung",
    "samsung electronics": "Samsung",
    "anthropic": "Anthropic",
    "anthropic pbc": "Anthropic",
    "pfizer": "Pfizer",
    "pfizer inc": "Pfizer",
    "spacex": "SpaceX",
    "space exploration technologies": "SpaceX",
    "xai": "xAI",
    "google": "Google",
    "alphabet": "Alphabet",
    "microsoft": "Microsoft",
    "apple": "Apple",
    "amazon": "Amazon",
    "meta": "Meta",
    "tesla": "Tesla",
    "uber": "Uber",
    "united nations": "United Nations",
    "un": "United Nations",
    "u n": "United Nations",
    "european union": "European Union",
    "eu": "European Union",
    "e u": "European Union",
}

PERSON_CANONICAL = {
    "donald trump": "Donald Trump",
    "donald j trump": "Donald Trump",
    "president donald trump": "Donald Trump",
    "president trump": "Donald Trump",
    "howard lutnick": "Howard Lutnick",
    "howard w lutnick": "Howard Lutnick",
}

# A single surname is deliberately not an alias for a full person name.
PERSON_SINGLE_NAMES = {"trump", "lutnick"}
GENERIC_CONCEPTS = {
    "ai",
    "artificial intelligence",
    "machine learning",
    "deep learning",
    "technology",
}
AMBIGUOUS_LOCATIONS = {
    "ai",
    "meta",
    "amazon",
    "apple",
    "alphabet",
    "nvidia",
    "openai",
    "samsung",
    "anthropic",
    "pfizer",
    "spacex",
    "tesla",
    "uber",
}

COUNTRY_CANONICAL = {
    "afghanistan": "Afghanistan",
    "albania": "Albania",
    "algeria": "Algeria",
    "argentina": "Argentina",
    "australia": "Australia",
    "austria": "Austria",
    "bangladesh": "Bangladesh",
    "belarus": "Belarus",
    "belgium": "Belgium",
    "brazil": "Brazil",
    "canada": "Canada",
    "chile": "Chile",
    "china": "China",
    "colombia": "Colombia",
    "cuba": "Cuba",
    "czech republic": "Czech Republic",
    "democratic republic of the congo": "Democratic Republic of the Congo",
    "denmark": "Denmark",
    "egypt": "Egypt",
    "ethiopia": "Ethiopia",
    "finland": "Finland",
    "france": "France",
    "georgia": "Georgia",
    "germany": "Germany",
    "ghana": "Ghana",
    "greece": "Greece",
    "hungary": "Hungary",
    "india": "India",
    "indonesia": "Indonesia",
    "iran": "Iran",
    "iraq": "Iraq",
    "ireland": "Ireland",
    "israel": "Israel",
    "italy": "Italy",
    "japan": "Japan",
    "jordan": "Jordan",
    "kenya": "Kenya",
    "lebanon": "Lebanon",
    "libya": "Libya",
    "malaysia": "Malaysia",
    "mexico": "Mexico",
    "morocco": "Morocco",
    "myanmar": "Myanmar",
    "nepal": "Nepal",
    "netherlands": "Netherlands",
    "new zealand": "New Zealand",
    "nigeria": "Nigeria",
    "north korea": "North Korea",
    "norway": "Norway",
    "pakistan": "Pakistan",
    "palestine": "Palestine",
    "peru": "Peru",
    "philippines": "Philippines",
    "poland": "Poland",
    "portugal": "Portugal",
    "qatar": "Qatar",
    "romania": "Romania",
    "russia": "Russia",
    "saudi arabia": "Saudi Arabia",
    "serbia": "Serbia",
    "singapore": "Singapore",
    "somalia": "Somalia",
    "south africa": "South Africa",
    "south korea": "South Korea",
    "spain": "Spain",
    "sri lanka": "Sri Lanka",
    "sudan": "Sudan",
    "sweden": "Sweden",
    "switzerland": "Switzerland",
    "syria": "Syria",
    "taiwan": "Taiwan",
    "thailand": "Thailand",
    "tunisia": "Tunisia",
    "turkey": "Turkey",
    "uganda": "Uganda",
    "ukraine": "Ukraine",
    "united arab emirates": "United Arab Emirates",
    "united kingdom": "United Kingdom",
    "united states": "United States",
    "united states of america": "United States",
    "uruguay": "Uruguay",
    "venezuela": "Venezuela",
    "vietnam": "Vietnam",
    "yemen": "Yemen",
    "zambia": "Zambia",
    "zimbabwe": "Zimbabwe",
}
COUNTRY_CANONICAL.update({
    "burma": "Myanmar",
    "czechia": "Czech Republic",
    "ivory coast": "Côte d'Ivoire",
    "republic of korea": "South Korea",
    "dprk": "North Korea",
    "uk": "United Kingdom",
    "u k": "United Kingdom",
    "us": "United States",
    "u s": "United States",
    "usa": "United States",
})


def _clean_entity_name(text):
    name = unicodedata.normalize("NFKC", str(text or ""))
    name = re.sub(r"\s+", " ", name).strip()
    name = re.sub(r"[’']s$", "", name, flags=re.I).strip()
    return name.strip(" \t\n,;:\"“”‘’")


def _entity_key(text):
    return re.sub(r"[^a-z0-9]+", " ", text.casefold()).strip()


def canonical_entity(text, label):
    """Return a corrected (name, label), or None for a generic concept."""
    name = _clean_entity_name(text)
    if not name or label not in LABELS:
        return None
    key = _entity_key(name)
    if key in GENERIC_CONCEPTS:
        return None
    if key in ORG_CANONICAL:
        return ORG_CANONICAL[key], "ORG"
    if key in PERSON_CANONICAL:
        return PERSON_CANONICAL[key], "PERSON"
    if key in COUNTRY_CANONICAL:
        return COUNTRY_CANONICAL[key], "GPE"
    if key in PERSON_SINGLE_NAMES:
        return name, "PERSON"

    normalized = ALIASES.get(label, {}).get(name.casefold(), name)
    if label == "GPE" and _entity_key(normalized) in COUNTRY_CANONICAL:
        normalized = COUNTRY_CANONICAL[_entity_key(normalized)]
    return normalized, label


# ==========================================
# 1. spaCy 모델 로드
# ==========================================

@lru_cache(maxsize=1)
def load_model():
    print(f"[MODEL] spacy initializing model={MODEL}", flush=True)
    try:
        model = spacy.load(
            MODEL,
            disable=[
                "tagger",
                "parser",
                "attribute_ruler",
                "lemmatizer"
            ]
        )
        print(f"[MODEL] spacy ready model={MODEL}", flush=True)
        return model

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
    canonical = canonical_entity(text, label)
    return canonical[0] if canonical else ""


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
            incipit = str(article.get("incipit") or "").strip()
            body = str(article.get("body") or "").strip()[:4000]
            if body and incipit and incipit in body:
                text = join_text(article.get("title"), body)
            elif body:
                text = join_text(article.get("title"), incipit, body)
            else:
                text = join_text(article.get("title"), incipit)

            if text:

                article_id = str(
                    article.get("uuid")
                    or article.get("original_url")
                    or f"article-{j}"
                )

                yield text, (i, article_id)


def _new_entity_record(name, label):
    return {
        "name": name,
        "normalized": name.casefold(),
        "label": label,
        "aliases": set(),
        "mentions": 0,
        "article_ids": set(),
        "in_event_summary": False,
    }


def _country_mentions(text):
    matches = []
    for alias, canonical in COUNTRY_CANONICAL.items():
        # Short forms such as "US" are too ambiguous for fallback matching.
        if len(_entity_key(alias).replace(" ", "")) < 4:
            continue
        pattern = re.compile(
            rf"(?<![A-Za-z]){re.escape(alias)}(?![A-Za-z])",
            flags=re.I,
        )
        for match in pattern.finditer(text):
            matches.append((match.start(), match.group(0), canonical))
    matches.sort(key=lambda item: (item[0], -len(item[1])))
    unique = []
    seen = set()
    for _, surface, canonical in matches:
        key = (canonical.casefold(), surface.casefold())
        if key not in seen:
            seen.add(key)
            unique.append((surface, canonical))
    return unique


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
    documents = list(event_documents(events))

    for doc, (i, article_id) in nlp.pipe(
        documents,
        as_tuples=True,
        batch_size=batch_size
    ):

        for ent in doc.ents:

            label = ent.label_

            if label not in LABELS:
                continue

            canonical = canonical_entity(ent.text, label)
            if canonical is None:
                continue
            name, label = canonical

            key = (
                label,
                name.casefold()
            )

            record = records[i].setdefault(
                key,
                _new_entity_record(name, label)
            )

            record["aliases"].add(ent.text)

            record["mentions"] += 1

            if article_id is None:

                record["in_event_summary"] = True

            else:

                record["article_ids"].add(
                    article_id
                )

    # Supplement spaCy when a clearly named country is missed, without adding
    # a second mention when spaCy already found it in the same document.
    for text, (i, article_id) in documents:
        for surface, country in _country_mentions(text):
            key = ("GPE", country.casefold())
            record = records[i].setdefault(
                key,
                _new_entity_record(country, "GPE")
            )
            record["aliases"].add(surface)
            if article_id is None:
                if not record["in_event_summary"]:
                    record["mentions"] += 1
                record["in_event_summary"] = True
            else:
                if article_id not in record["article_ids"]:
                    record["mentions"] += 1
                record["article_ids"].add(article_id)

    # ======================================
    # 6. 결과 정리 및 중복 제거
    # ======================================

    enriched = []

    for event, entities in zip(events, records):
        _merge_unambiguous_person_surnames(entities)

        non_location_names = {
            record["normalized"]
            for record in entities.values()
            if record["label"] not in {"GPE", "LOC"}
        }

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

        map_locations = _reliable_map_locations(output, non_location_names)

        enriched.append({
            **event,
            "entities": output,
            "map_locations": map_locations,
        })

    return enriched


def _merge_unambiguous_person_surnames(entities):
    """Merge a single-token PERSON surname into a full name only when unambiguous in the event."""
    full_persons_by_surname = {}
    for key, record in list(entities.items()):
        label, _ = key
        if label != "PERSON":
            continue
        tokens = [tok for tok in re.split(r"\s+", record["name"].strip()) if tok]
        if len(tokens) >= 2:
            surname = _entity_key(tokens[-1])
            if surname:
                full_persons_by_surname.setdefault(surname, []).append(key)

    for key in list(entities.keys()):
        label, _ = key
        if label != "PERSON":
            continue
        record = entities.get(key)
        if record is None:
            continue
        tokens = [tok for tok in re.split(r"\s+", record["name"].strip()) if tok]
        if len(tokens) != 1:
            continue
        surname = _entity_key(tokens[0])
        candidates = full_persons_by_surname.get(surname, [])
        if len(candidates) != 1:
            continue
        target_key = candidates[0]
        if target_key == key or target_key not in entities:
            continue
        target = entities[target_key]
        target["aliases"].update(record["aliases"])
        target["mentions"] += record["mentions"]
        target["article_ids"].update(record["article_ids"])
        target["in_event_summary"] = (
            target["in_event_summary"] or record["in_event_summary"]
        )
        del entities[key]


def _reliable_map_locations(entities, non_location_names):
    """Select only reliable GPE/LOC entities suitable for map placement."""
    locations = []
    seen = set()
    for record in entities:
        if record["label"] not in {"GPE", "LOC"}:
            continue
        key = _entity_key(record["name"])
        if not key or key in seen:
            continue
        if (
            key in ORG_CANONICAL
            or key in PERSON_CANONICAL
            or key in GENERIC_CONCEPTS
            or key in AMBIGUOUS_LOCATIONS
            or record["normalized"] in non_location_names
        ):
            continue
        is_country = key in COUNTRY_CANONICAL
        locations.append({
            "name": record["name"],
            "label": record["label"],
            "reliability": "high" if is_country else "medium",
            "mentions": record["mentions"],
            "article_count": record["article_count"],
        })
        seen.add(key)
    return locations


# ==========================================
# 7. JSON 저장
# ==========================================

def save_entities(events, output_path):

    output_path = Path(output_path)

    output_path.parent.mkdir(
        parents=True,
        exist_ok=True
    )

    from pipeline.run_context import atomic_write_json

    atomic_write_json(output_path, events, indent=2)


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
