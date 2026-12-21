"""Evidence-bound, cached location inference. Coordinates only come from Geocoder."""

import hashlib
import json
import re

from analysis.geocoder import (
    ALIASES,
    countries,
    country_labels,
    country_names,
    index,
    key,
    norm,
    region_countries,
    valid,
)
from analysis.location_api import (
    PLACE_FIELDS,
    PROMPT,
    RESULT,
    SCHEMA,
    TYPES,
    Item,
    inference_config,
    run_batches,
)

VERSION = hashlib.sha256(
    (PROMPT + json.dumps(SCHEMA, sort_keys=True)).encode()
).hexdigest()
FIELDS = set(RESULT["properties"])
TEXT_FIELDS = ("title", "summary", "incipit", "lead", "body", "content")


def payload(event, audit, token):
    articles = event.get("articles") or [{}]
    representative = event.get("representative_url")
    article = next(
        (
            a
            for a in articles
            if representative and a.get("original_url") == representative
        ),
        articles[0],
    )

    def excerpt(a, cap):
        return {k: str(a[k])[:cap] for k in TEXT_FIELDS if a.get(k)}

    return {
        "event_id": token,
        "title": event.get("title"),
        "summary": event.get("summary"),
        "article": excerpt(article, 4000),
        "other_articles": [excerpt(a, 1500) for a in articles if a is not article][:4],
        "entities": [
            {"name": ent["name"], "label": ent["label"]}
            for ent in event.get("entities", [])[:40]
        ],
        "location_candidates": audit["initial_candidates"],
        "gazetteer": {
            d["original_name"]: {
                "type": d["precision"],
                "country": countries()[d["country_code"]]["name"],
                "country_code": d["country_code"],
            }
            for d in audit.get("decisions", [])
            if d.get("disambiguation") == "unique"
            and d.get("country_code") in countries()
        },
        "verified_venues": [p["name"] for p in audit.get("accepted", [])],
    }


def texts(data):
    for obj in [data, data["article"], *data["other_articles"]]:
        for field in TEXT_FIELDS:
            if obj.get(field):
                yield obj[field]


def validate(row, token, source):
    if not isinstance(row, dict) or set(row) != FIELDS or row["event_id"] != token:
        raise ValueError("invalid_fields_or_id")
    if any(not isinstance(row[k], str) for k in FIELDS - {"confidence"}):
        raise ValueError("invalid_field_type")
    kind = row["location_type"]
    if (
        kind not in TYPES
        or type(row["confidence"]) not in (int, float)
        or not 0 <= row["confidence"] <= 1
    ):
        raise ValueError("invalid_type_or_confidence")
    if kind in {"unknown", "global"}:
        if any(row[k] for k in PLACE_FIELDS):
            raise ValueError("unexpected_place")
        return row
    cc = row["country_code"].strip().upper()
    if cc not in countries():
        raise ValueError("invalid_country")
    labels = {norm(name) for name in country_labels(cc)}
    if norm(row["country"]) not in labels:
        raise ValueError("invalid_country")
    row = dict(row, country_code=cc, country=countries()[cc]["name"])
    if kind == "country":
        if norm(row["location_name"]) not in labels:
            raise ValueError("inconsistent_place")
        row["location_name"] = row["country"]
    elif not row[kind].strip() or key(row[kind]) != key(row["location_name"]):
        raise ValueError("inconsistent_place")
    quote = row["evidence"].strip()
    sources = [source] if isinstance(source, str) else texts(source)
    if not quote or not any(quote in text for text in sources):
        raise ValueError("missing_source_quote")
    return row


def mentions(name, quote):
    if not name:
        return False
    normalized = norm(name)
    if normalized in {"us", "uk", "usa", "nyc", "drc"}:
        return bool(
            re.search(
                r"(?<!\w)" + normalized.upper() + r"(?!\w)", quote.replace(".", "")
            )
        )
    return bool(re.search(r"(?<!\w)" + re.escape(normalized) + r"(?!\w)", norm(quote)))


def geocode(row, geo, audit=None):
    """Require textual support for each precision, independent of model confidence."""
    from analysis.location_resolution import choose

    kind = row["location_type"]
    if kind in {"unknown", "global"} or row["confidence"] < 0.7:
        return None
    cc, quote = row["country_code"], row["evidence"]
    country_explicit = any(mentions(n, quote) for n in country_names(cc))
    region = row["region"]
    region_explicit = mentions(region, quote)
    parent_supported = region_explicit and region_countries().get(key(region)) == {cc}
    levels = ["city", "region", "country"]
    for field in levels[levels.index(kind) :]:
        name = row[field]
        if not name:
            continue
        if field == "country":
            if not country_explicit and not parent_supported:
                continue
        elif not mentions(name, quote) and not any(
            mentions(alias, quote)
            for alias, target in ALIASES.items()
            if target == key(name)
        ):
            continue
        # A model-supplied country code cannot disambiguate "Paris" on its own.
        local = index().get(key(name), [])
        if len(local) > 1:
            context = norm(quote)
            if mentions("NYC", quote):
                context += " new york city"
            chosen, reason = choose(key(name), local, context, "")
            if reason.startswith("conflicting"):
                continue
            if len(chosen) == 1:
                if (chosen[0]["country_code"], chosen[0]["precision"]) != (cc, field):
                    continue
            elif not any(
                key(d["original_name"]) == key(name)
                and d["country_code"] == cc
                and d["precision"] == field
                and d["disambiguation"]
                in {
                    "nearby entity",
                    "country or region",
                    "explicit qualifier",
                    "city qualifier",
                    "state qualifier",
                }
                for d in (audit or {}).get("decisions", [])
            ) and not (
                field == "country" and country_explicit and key(name) != "georgia"
            ):
                continue
        options, detail = geo.lookup(
            name, cc if country_explicit or parent_supported or local else ""
        )
        if audit is not None:
            audit.setdefault("llm_geocoding", []).append(
                {"field": field, "name": name, **detail}
            )
        options = [
            p
            for p in options
            if valid(p) and p["precision"] == field and key(p["name"]) == key(name)
        ]
        if field == "city" and region_explicit and key(region) != key(name):
            options = [
                p
                for p in options
                if p.get("admin_region") and key(p["admin_region"]) == key(region)
            ]
        if len(options) == 1 and options[0]["country_code"] == cc:
            return options[0]
    return None


def supported_role(item, place):
    """Prevent a model from turning a known actor, impact or comparison into a venue."""
    from analysis.location_resolution import DATELINE, HISTORICAL

    row = item.row
    if HISTORICAL.search(row["evidence"]) and not any(
        row["evidence"] in (item.event.get(k) or "") for k in ("title", "summary")
    ):
        return False
    dateline = DATELINE.match(row["evidence"])
    if dateline and not mentions(place["name"], row["evidence"][dateline.end() :]):
        return False
    decisions = item.audit.get("decisions", [])
    region = row["region"]
    role_names = {key(place["name"])}
    if place["precision"] == "country":
        role_names.update(key(n) for n in country_labels(place["country_code"]))
        # Falling back to country precision must retain exclusions on the region.
        if (
            region
            and mentions(region, row["evidence"])
            and region_countries().get(key(region)) == {place["country_code"]}
        ):
            # A confirmed regional venue stands even if its country also speaks.
            if any(
                key(d["original_name"]) == key(region)
                and d["location_role"] == "EVENT_LOCATION"
                for d in decisions
            ):
                return True
            role_names.add(key(region))
        for name in country_names(place["country_code"]):
            if re.search(
                r"\b"
                + re.escape(name)
                + r" (?:men|women|nationals?|citizens?|soldiers?|companies|businesses|multinationals|attorney)\b",
                row["evidence"],
                re.IGNORECASE,
            ) and not re.search(
                r"\b(?:in|across|within) (?:the )?" + re.escape(place["name"]) + r"\b",
                row["evidence"],
                re.IGNORECASE,
            ):
                return False
    for decision in decisions:
        if key(decision["original_name"]) not in role_names:
            continue
        if decision["location_role"] in (
            "ACTOR_LOCATION",
            "AFFECTED_LOCATION",
        ) or decision["role_reason"] in (
            "reference",
            "dateline",
            "unrelated or historical body reference",
            "conflict reference",
        ):
            return False
        if decision["disambiguation"] in (
            "conflicting context",
            "conflicting qualifiers",
        ):
            return False
    return True


def apply_row(item, geo):
    from analysis.location_resolution import EVENT, GLOBAL, finalize

    event, audit, row = item.event, item.audit, item.row
    audit["llm_fallback"] = row
    old_status = event["location_status"]
    if (
        row["location_type"] == "global"
        and old_status == "UNRESOLVED"
        and row["confidence"] >= 0.7
        and any(GLOBAL.search(text) for text in texts(item.data))
    ):
        event.update(location_status="GLOBAL", primary_location=None)
        audit.update(location_status="GLOBAL", accepted=[])
        geo.stats["unresolved_events"] -= 1
        geo.stats["global_events"] += 1
        return True
    if row["location_type"] in ("unknown", "global") or row["confidence"] < 0.7:
        audit["unresolved_reason"] = (
            "insufficient_evidence"
            if row["location_type"] in ("unknown", "global")
            else "low_confidence"
        )
        return row["location_type"] == "unknown"
    place = geocode(row, geo, audit)
    if not place:
        attempts = audit.get("llm_geocoding", [])
        if any(a.get("skipped") in ("budget", "provider quota") for a in attempts):
            reason = "geocoding_limit"
        elif any(
            a.get("attempts") and a["attempts"][-1] != "success" for a in attempts
        ):
            reason = "geocoding_failure"
        else:
            reason = "unverified_geography" if attempts else "insufficient_evidence"
        audit["unresolved_reason"] = reason
        return False
    if not supported_role(item, place):
        audit["unresolved_reason"] = "conflicting_role_or_geography"
        return False
    ids = sorted(
        {
            a.get("uuid") or a.get("article_id")
            for a in event.get("articles", [])
            if any(row["evidence"] in (a.get(k) or "") for k in TEXT_FIELDS)
        }
        - {None}
    )
    locs = event["map_locations"]
    decisions = audit.setdefault("decisions", [])
    name = place["name"]
    existing = next(
        (
            i
            for i, p in enumerate(locs)
            if key(p.get("original_name") or p["name"]) == key(name)
        ),
        None,
    )
    if existing is not None and locs[existing].get("is_map_venue"):
        audit["unresolved_reason"] = "no_additional_evidence"
        return True
    if existing is None:
        locs.append(
            {
                "name": name,
                "original_name": name,
                "inferred": True,
                "label": "GPE",
                "reliability": "high",
                "mentions": 1,
                "article_count": len(ids),
            }
        )
        decisions.append(
            {
                "original_name": name,
                "attempts": [],
                "options": 1,
                "candidates": [],
                "cache_hit": False,
            }
        )
        existing = len(locs) - 1
    locs[existing].update(
        place,
        location_role=EVENT,
        confidence=row["confidence"],
        evidence_article_ids=ids,
        coordinate_is_approximate=place["precision"] == "country",
    )
    decisions[existing].update(
        prior_role=decisions[existing].get("location_role"),
        role_reason="verified model evidence",
        excerpt=row["evidence"],
        field=next(
            (
                field
                for obj in [event, *event.get("articles", [])]
                for field in TEXT_FIELDS
                if row["evidence"] in (obj.get(field) or "")
            ),
            None,
        ),
        article_id=ids[0] if ids else None,
        disambiguation="verified geocode",
    )
    audit["excluded"] = [
        x
        for x in audit.get("excluded", [])
        if "name" in x
        and x["reason"]
        in (
            "normalized duplicate",
            "NER reliability filter",
            "organization or name fragment",
        )
    ]
    finalize(event, audit)
    if old_status != event["location_status"]:
        geo.stats[old_status.lower() + "_events"] -= 1
        geo.stats[event["location_status"].lower() + "_events"] += 1
    if event["location_status"] == "PARTIALLY_RESOLVED":
        audit["unresolved_reason"] = "additional_venue_unverified"
    geo.stats["llm_resolved_events"] += 1
    geo.stats["llm_resolved_" + place["precision"]] += 1
    return True


def run_fallback(events, audits, geo, previous=None, *, use_grok=True):
    stats = geo.stats
    pending, calls = [], []
    geo.db.execute(
        "CREATE TABLE IF NOT EXISTS location_inference (key TEXT PRIMARY KEY, payload TEXT)"
    )
    for i, (event, audit) in enumerate(zip(events, audits, strict=True)):
        venues = [p for p in event.get("map_locations", []) if p.get("is_map_venue")]
        if event["location_status"] == "GLOBAL" or (
            event["location_status"] in ("RESOLVED", "MULTI_LOCATION")
            and venues
            and all(p.get("confidence", 0) >= 0.7 for p in venues)
        ):
            audit["llm_status"] = "not_required"
            continue
        stats["llm_fallback_targets"] += 1
        data = payload(event, audit, str(i))
        content = json.dumps(
            [VERSION, inference_config(), dict(data, event_id="")],
            sort_keys=True,
            ensure_ascii=False,
        )
        digest = hashlib.sha256(content.encode()).hexdigest()
        audit["inference_key"] = digest
        item = Item(event, audit, data, digest)
        cached = geo.db.execute(
            "SELECT payload FROM location_inference WHERE key=?", (digest,)
        ).fetchone()
        if cached:
            try:
                row = json.loads(cached[0])
                row["event_id"] = str(i)
                item.row = validate(row, str(i), data)
            except (TypeError, ValueError):
                audit["invalid_cache"] = True
            else:
                stats["llm_cache_hits"] += 1
                audit["llm_status"] = "cached"
        if previous and item.row is None:
            prior = previous.get(event["event_id"], {})
            if prior.get("validation_error"):
                audit["previous_validation_error"] = prior["validation_error"]
            if (
                prior.get("llm_status") in {"success", "cached", "replayed"}
                and prior.get("inference_key", digest) == digest
                and prior.get("initial_candidates") == audit["initial_candidates"]
                and isinstance(prior.get("llm_fallback"), dict)
            ):
                row = dict(prior["llm_fallback"], event_id=str(i))
                try:
                    item.row = validate(row, str(i), data)
                except ValueError as exc:
                    audit["previous_validation_error"] = str(exc)
                else:
                    stats["llm_replayed_events"] += 1
                    audit["llm_status"] = "replayed"
        pending.append(item)
    missing = [item for item in pending if item.row is None]
    if use_grok:
        run_batches(missing, stats, validate, calls)
    else:
        for item in missing:
            item.audit["failure_reason"] = "llm_disabled"
    for item in pending:
        audit = item.audit
        if item.row is None:
            reason = audit["failure_reason"]
            state = (
                "disabled"
                if reason == "llm_disabled"
                else "skipped"
                if reason in ("api_call_limit", "circuit_open")
                else "failed"
            )
            audit.update(llm_status=state, unresolved_reason=reason)
            stats[f"llm_{state}_events"] += 1
            continue
        stats["llm_success_events"] += 1
        audit.setdefault("llm_status", "success")
        if apply_row(item, geo) and audit["llm_status"] != "cached":
            with geo.db:
                geo.db.execute(
                    "INSERT OR REPLACE INTO location_inference VALUES (?,?)",
                    (item.digest, json.dumps(item.row, ensure_ascii=False)),
                )
    stats["final_unresolved_events"] = sum(
        e["location_status"] == "UNRESOLVED" for e in events
    )
    return calls
