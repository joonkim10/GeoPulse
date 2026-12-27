"""Create Korean copy for final events with a validated map location."""

from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3

from analysis.country_coordinates import assign_country_coordinates
from analysis.geocoder import valid as valid_map_location
from pipeline.run_context import utc_now

MODEL = "gpt-6-luna"
PROMPT_PATH = Path(__file__).resolve().parents[1] / "prompts" / "map_localization.txt"
PROMPT = PROMPT_PATH.read_text(encoding="utf-8")
PROMPT_HASH = hashlib.sha256(PROMPT.encode("utf-8")).hexdigest()
HANGUL = re.compile(r"[가-힣]")
FRONTEND_CATEGORY_MAP = {
    "climate": {"climate", "environment", "disaster", "weather"},
    "infrastructure": {"infrastructure", "technology", "energy", "transport"},
    "community": {"community", "society", "politics", "conflict", "economy"},
}

STRING = {"type": "string"}
ROW_SCHEMA = {
    "type": "object",
    "properties": {
        "event_id": STRING,
        "title_ko": STRING,
        "description_ko": STRING,
    },
    "required": ["event_id", "title_ko", "description_ko"],
    "additionalProperties": False,
}
SCHEMA = {
    "type": "object",
    "properties": {
        "results": {"type": "array", "items": ROW_SCHEMA},
    },
    "required": ["results"],
    "additionalProperties": False,
}


@dataclass(frozen=True)
class Settings:
    enabled: bool = True
    batch_size: int = 8
    max_calls: int = 40

    @classmethod
    def load(cls):
        enabled = os.getenv("GEOPULSE_MAP_LOCALIZATION", "1").strip().lower()
        if enabled not in {"1", "true", "yes", "on", "0", "false", "no", "off"}:
            raise ValueError("GEOPULSE_MAP_LOCALIZATION must be a boolean")

        def number(name, default, minimum, maximum):
            try:
                value = int(os.getenv(name, str(default)))
            except ValueError as error:
                raise ValueError(f"{name} must be an integer") from error
            return min(maximum, max(minimum, value))

        return cls(
            enabled in {"1", "true", "yes", "on"},
            number("GEOPULSE_MAP_LOCALIZATION_BATCH_SIZE", 8, 1, 16),
            number("GEOPULSE_MAP_LOCALIZATION_MAX_CALLS", 40, 0, 500),
        )


def _client():
    api_key = os.getenv("OPENAI_API_KEY", "").strip()
    if not api_key:
        return None
    from openai import OpenAI

    return OpenAI(api_key=api_key, timeout=60.0, max_retries=0)


def _location_record(location):
    return {
        key: location[key]
        for key in (
            "name",
            "city",
            "region",
            "country",
            "country_code",
            "precision",
            "latitude",
            "longitude",
            "coordinate_is_approximate",
        )
        if key in location
    }


def _frontend_category(source_category):
    normalized = str(source_category or "").strip().lower()
    for category, source_categories in FRONTEND_CATEGORY_MAP.items():
        if normalized in source_categories:
            return category
    return "community"


def _frontend_date_time(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        parsed = parsed.astimezone(UTC)
    except (TypeError, ValueError):
        return "날짜 미상", "시간 미상"
    return f"{parsed.month}월 {parsed.day}일", parsed.strftime("%H:%M UTC")


def _frontend_location_label(location):
    name = str(location.get("name") or location.get("city") or "").strip()
    country = str(location.get("country") or "").strip()
    if name and country and country.casefold() not in name.casefold():
        return f"{name}, {country}"
    return name or country or "위치 정보 없음"


def _frontend_event(item, record):
    source = item["source"]
    metadata = item["display"]
    location = item["location"]
    date, time = _frontend_date_time(metadata.get("published_at"))
    headlines = []
    seen_headlines = set()
    for headline in metadata.get("article_titles", []):
        normalized = headline.casefold()
        if headline and normalized not in seen_headlines:
            seen_headlines.add(normalized)
            headlines.append(headline[:240])
        if len(headlines) == 3:
            break

    latitude = location.get("latitude")
    longitude = location.get("longitude")
    return {
        "id": item["event_id"],
        "code": f"GP-{item['event_id']}",
        "date": date,
        "time": time,
        "category": _frontend_category(metadata.get("category")),
        "source_category": str(metadata.get("category") or ""),
        "location": _frontend_location_label(location),
        "coords": [latitude, longitude],
        "title": record.get("title_ko") or source["title"],
        "summary": record.get("description_ko") or source["summary"],
        "impact": "",
        "scale": "",
        "highlights": headlines,
        "copy_status": record["status"],
    }


def _frontend_relationships(ctx, event_ids):
    try:
        payload = ctx.read_json("event_relationships.json")
    except (OSError, ValueError):
        return []
    relationships = payload.get("relationships") if isinstance(payload, dict) else None
    if not isinstance(relationships, list):
        return []

    included = []
    directed_types = {"CAUSAL", "IMPACT", "RESPONSE"}
    accepted_types = directed_types | {"COMMON_CAUSE"}
    for row in relationships:
        if not isinstance(row, dict):
            continue
        event_a_id = row.get("event_a_id")
        event_b_id = row.get("event_b_id")
        relationship_type = row.get("relationship_type")
        direction = row.get("direction")
        reason = row.get("reason")
        if (
            row.get("relation") != "RELATED_EVENT"
            or row.get("event_level_verified") is not True
            or row.get("verification_level") != "event_level"
            or not isinstance(relationship_type, str)
            or relationship_type not in accepted_types
            or not isinstance(event_a_id, str)
            or not isinstance(event_b_id, str)
            or event_a_id == event_b_id
            or event_a_id not in event_ids
            or event_b_id not in event_ids
            or not isinstance(reason, str)
            or not reason.strip()
        ):
            continue
        if relationship_type in directed_types:
            if not isinstance(direction, str) or direction not in {
                "A_TO_B",
                "B_TO_A",
                "UNKNOWN",
            }:
                continue
        elif direction != "SYMMETRIC":
            continue

        evidence = []
        seen_article_ids = set()
        for item in row.get("evidence", []):
            if not isinstance(item, dict):
                continue
            article_id = item.get("article_id")
            quote = item.get("quote")
            if (
                not isinstance(article_id, str)
                or not article_id.strip()
                or article_id in seen_article_ids
                or not isinstance(quote, str)
                or not quote.strip()
            ):
                continue
            seen_article_ids.add(article_id)
            evidence.append({"article_id": article_id, "quote": quote})
        if len(evidence) < 2:
            continue

        included.append(
            {
                "event_a_id": event_a_id,
                "event_b_id": event_b_id,
                "relation": "RELATED_EVENT",
                "relationship_type": relationship_type,
                "direction": direction,
                "event_level_verified": True,
                "verification_level": "event_level",
                "reason": reason.strip(),
                "evidence": evidence,
            }
        )
    return included


def _eligible_events(events):
    eligible = []
    seen_ids = set()
    for event in events:
        if not isinstance(event, dict):
            continue
        articles = event.get("articles")
        if not isinstance(articles, list):
            articles = []
        location = event.get("primary_location")
        if (
            not isinstance(location, dict)
            or location.get("is_map_venue") is not True
            or not valid_map_location(location)
        ):
            continue

        event_id = str(event.get("event_id") or "").strip()
        title = str(event.get("title") or "").strip()
        if not event_id or not title:
            continue
        if event_id in seen_ids:
            raise ValueError(f"Duplicate map-eligible event_id: {event_id}")
        seen_ids.add(event_id)

        summary = str(event.get("summary") or "").strip()
        location_record = _location_record(location)
        source = {
            "event_id": event_id,
            "title": title[:500],
            "summary": summary[:1800],
            "location": {
                "name": str(location.get("name") or ""),
                "country": str(location.get("country") or ""),
            },
        }
        cache_material = {
            "model": MODEL,
            "prompt_hash": PROMPT_HASH,
            "source": source,
        }
        cache_key = hashlib.sha256(
            json.dumps(cache_material, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        eligible.append(
            {
                "event_id": event_id,
                "source": source,
                "location": location_record,
                "display": {
                    "category": str(event.get("category") or ""),
                    "published_at": str(event.get("first_published_at") or ""),
                    "article_titles": [
                        str(article.get("title") or "").strip()
                        for article in articles
                        if isinstance(article, dict)
                        and str(article.get("title") or "").strip()
                    ],
                },
                "cache_key": cache_key,
            }
        )
    return eligible


def _valid_copy(title, description):
    return (
        isinstance(title, str)
        and 4 <= len(title.strip()) <= 80
        and bool(HANGUL.search(title))
        and isinstance(description, str)
        and 12 <= len(description.strip()) <= 260
        and bool(HANGUL.search(description))
    )


def _decode_response(response, expected_ids):
    if getattr(response, "status", "completed") != "completed":
        raise ValueError("incomplete_response")
    raw = getattr(response, "output_text", "") or ""
    parsed = json.loads(raw)
    rows = parsed.get("results") if isinstance(parsed, dict) else None
    if not isinstance(rows, list):
        raise ValueError("missing_results")

    by_id = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("invalid_result_row")
        event_id = row.get("event_id")
        if not isinstance(event_id, str) or event_id not in expected_ids:
            raise ValueError("unexpected_event_id")
        if event_id in by_id:
            raise ValueError("duplicate_event_id")
        title = row.get("title_ko")
        description = row.get("description_ko")
        if not _valid_copy(title, description):
            raise ValueError("invalid_korean_copy")
        by_id[event_id] = {
            "title_ko": title.strip(),
            "description_ko": description.strip(),
        }

    if set(by_id) != expected_ids:
        raise ValueError("missing_event_id")
    return by_id


class TranslationCache:
    def __init__(self, path):
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(target, timeout=30)
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS map_localization_cache (
                cache_key TEXT PRIMARY KEY,
                title_ko TEXT NOT NULL,
                description_ko TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        self.connection.commit()

    def get(self, cache_key):
        row = self.connection.execute(
            "SELECT title_ko, description_ko FROM map_localization_cache WHERE cache_key=?",
            (cache_key,),
        ).fetchone()
        if not row or not _valid_copy(row[0], row[1]):
            return None
        return {"title_ko": row[0], "description_ko": row[1]}

    def put(self, cache_key, copy):
        self.connection.execute(
            """
            INSERT OR REPLACE INTO map_localization_cache
                (cache_key, title_ko, description_ko, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (cache_key, copy["title_ko"], copy["description_ko"], utc_now()),
        )
        self.connection.commit()

    def close(self):
        self.connection.close()


def _chunks(items, size):
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _request_batch(client, batch):
    response = client.responses.create(
        model=MODEL,
        store=False,
        max_output_tokens=max(512, 180 * len(batch)),
        instructions=PROMPT,
        input=json.dumps(
            {"events": [item["source"] for item in batch]},
            ensure_ascii=False,
        ),
        text={
            "format": {
                "type": "json_schema",
                "name": "map_event_korean_copy",
                "strict": True,
                "schema": SCHEMA,
            }
        },
    )
    expected_ids = {item["event_id"] for item in batch}
    copies = _decode_response(response, expected_ids)
    usage = getattr(response, "usage", None)
    return copies, {
        "input_tokens": getattr(usage, "input_tokens", 0) or 0,
        "output_tokens": getattr(usage, "output_tokens", 0) or 0,
    }


def generate_map_display_events(
    events,
    ctx,
    *,
    settings=None,
    client_factory=None,
    cache_path=None,
):
    """Write Korean title/description rows for uniquely located map events."""
    config_error = None
    try:
        settings = settings or Settings.load()
    except ValueError:
        settings = Settings(enabled=False)
        config_error = "invalid_configuration"

    eligible = _eligible_events(events)
    coordinate_report = assign_country_coordinates(
        eligible, ctx.run_id, existing_events=events
    )
    records = {
        item["event_id"]: {
            "event_id": item["event_id"],
            "location": item["location"],
            "title_ko": None,
            "description_ko": None,
            "status": "pending",
        }
        for item in eligible
    }
    stats = {
        "input_events": len(events),
        "map_eligible_events": len(eligible),
        "generated": 0,
        "cache_hits": 0,
        "failed": 0,
        "disabled": 0,
        "skipped_call_limit": 0,
        "api_calls": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_write_failures": 0,
        "country_coordinates_generated": coordinate_report["generated"],
        "country_coordinates_unresolved": coordinate_report["unresolved"],
    }
    errors = []
    cache = None
    cache_error = None
    cache_target = cache_path or (ctx.cache_dir / "map_localization.sqlite3")
    try:
        cache = TranslationCache(cache_target)
    except (OSError, sqlite3.Error):
        cache_error = "cache_unavailable"

    pending = []
    try:
        for item in eligible:
            cached = None
            if cache:
                try:
                    cached = cache.get(item["cache_key"])
                except sqlite3.Error:
                    cache_error = "cache_read_failed"
            if cached:
                records[item["event_id"]].update(cached, status="cached")
                stats["cache_hits"] += 1
            else:
                pending.append(item)

        if not settings.enabled:
            for item in pending:
                records[item["event_id"]]["status"] = "disabled"
            stats["disabled"] += len(pending)
        elif pending and settings.max_calls == 0:
            for item in pending:
                records[item["event_id"]]["status"] = "skipped_call_limit"
            stats["skipped_call_limit"] += len(pending)
        elif pending:
            client = None
            if client_factory:
                try:
                    client = client_factory()
                except Exception as error:  # noqa: BLE001 - API boundary; details stay private
                    errors.append({"kind": type(error).__name__, "event_ids": []})
            else:
                try:
                    client = _client()
                except Exception as error:  # noqa: BLE001 - API boundary; details stay private
                    errors.append({"kind": type(error).__name__, "event_ids": []})

            if client is None:
                kind = "missing_api_key" if not os.getenv("OPENAI_API_KEY", "").strip() else "client_unavailable"
                for item in pending:
                    records[item["event_id"]].update(status="failed", error=kind)
                stats["failed"] += len(pending)
            else:
                for batch in _chunks(pending, settings.batch_size):
                    if stats["api_calls"] >= settings.max_calls:
                        for item in batch:
                            records[item["event_id"]]["status"] = "skipped_call_limit"
                        stats["skipped_call_limit"] += len(batch)
                        continue

                    stats["api_calls"] += 1
                    try:
                        copies, usage = _request_batch(client, batch)
                    except Exception as error:  # noqa: BLE001 - keep model text and credentials out of logs
                        kind = type(error).__name__
                        errors.append(
                            {
                                "kind": kind,
                                "event_ids": [item["event_id"] for item in batch],
                            }
                        )
                        for item in batch:
                            records[item["event_id"]].update(
                                status="failed",
                                error=kind,
                            )
                        stats["failed"] += len(batch)
                        continue

                    stats["input_tokens"] += usage["input_tokens"]
                    stats["output_tokens"] += usage["output_tokens"]
                    for item in batch:
                        copy = copies[item["event_id"]]
                        records[item["event_id"]].update(copy, status="generated")
                        stats["generated"] += 1
                        if cache:
                            try:
                                cache.put(item["cache_key"], copy)
                            except sqlite3.Error:
                                stats["cache_write_failures"] += 1
                                cache_error = "cache_write_failed"
    finally:
        if cache:
            cache.close()

    frontend_events = [
        _frontend_event(item, records[item["event_id"]])
        for item in eligible
    ]
    frontend_relationships = _frontend_relationships(
        ctx,
        {item["event_id"] for item in eligible},
    )
    # Virtual coordinates are display-only and never enter location records.
    from analysis.ocean_overlay import build_ocean_overlay
    source_ids = {e["event_id"] for e in events if isinstance(e, dict) and e.get("event_id")}
    verified_links = _frontend_relationships(ctx, source_ids)
    try:
        audit = ctx.read_json("event_relationship_verification_audit.json")
    except (OSError, ValueError):
        audit = {}
    graph = audit.get("causal_graph", {}) if isinstance(audit, dict) else {}
    for edge in graph.get("edges", []):
        if edge.get("verdict") != "CONFIRMED":
            continue
        a, b = edge.get("cause_event_id"), edge.get("effect_event_id")
        if a in source_ids and b in source_ids and a != b:
            verified_links.append({"event_a_id": a, "event_b_id": b,
                                   "relationship_type": "CAUSAL",
                                   "direction": "A_TO_B",
                                   "reason": edge.get("explanation_ko", "")})
    overlay = build_ocean_overlay(frontend_events, events, verified_links)
    displayed_ids = {e["id"] for e in frontend_events} | {n["id"] for n in overlay["nodes"]}
    overlay["relationships"] = [
        row for row in verified_links
        if row["event_a_id"] in displayed_ids and row["event_b_id"] in displayed_ids
        and (row["event_a_id"] not in {e["id"] for e in frontend_events}
             or row["event_b_id"] not in {e["id"] for e in frontend_events})
    ]
    artifact = {
        "run_id": ctx.run_id,
        "schema_version": 1,
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "model": MODEL,
        "prompt_sha256": PROMPT_HASH,
        "statistics": stats,
        "country_coordinate_generation": coordinate_report,
        "virtual_ocean_overlay": overlay,
        "cache_error": cache_error,
        "configuration_error": config_error,
        "errors": errors,
        "events": list(records.values()),
        "frontend_compatibility": {
            "schema_version": 1,
            "events": frontend_events,
            "causalRelationships": frontend_relationships,
        },
    }
    ctx.write_json("map_display_events.json", artifact)
    print(
        "[MAP LOCALIZATION] "
        f"eligible={stats['map_eligible_events']} generated={stats['generated']} "
        f"cached={stats['cache_hits']} failed={stats['failed']} "
        f"calls={stats['api_calls']}"
    )
    return artifact
