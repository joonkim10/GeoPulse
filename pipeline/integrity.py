"""Cross-file invariants for the *published* generation, excluding historical audits."""

import hashlib
import json
from collections import Counter
from analysis import event_relationship_verifier as verifier
from analysis.geocoder import valid

FILES = """news semantic_filtered_news review_news dropped_news review_decisions
clustered_events entity_enriched_events cluster_pair_audit event_relationships
verified_event_relationships event_relationship_verification_audit event_merge_review
cluster_reconciliation_audit location_extraction_audit event_stock_relations stock_extraction_audit""".split()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read(directory, stem):
    return json.loads((directory / (stem + ".json")).read_text(encoding="utf8"))


def hashes(directory):
    return {
        name + ".json": hashlib.sha256(
            (directory / (name + ".json")).read_bytes()
        ).hexdigest()
        for name in FILES
    }


def verify_manifest(directory):
    meta = read(directory, "run_manifest")
    require(
        meta["schema_version"] == 1
        and meta["run_id"]
        and meta["status"] == "completed",
        "invalid manifest",
    )
    require(meta["sha256"] == hashes(directory), "manifest hash mismatch")
    require(
        meta["counts"]["events"] == len(read(directory, "entity_enriched_events"))
        and meta["counts"]["collected"] == len(read(directory, "news")),
        "manifest counts mismatch",
    )


def articles(rows):
    require(isinstance(rows, list), "expected article array")
    ids = []
    for a in rows:
        require(
            all(
                isinstance(a.get(k), str) and a[k].strip()
                for k in ("uuid", "title", "publisher", "original_url", "published_at")
            ),
            "missing article data",
        )
        ids.append(a["uuid"])
    require(len(set(ids)) == len(ids), "duplicate article UUID")
    return set(ids)


def validate(directory):
    raw = articles(read(directory, "news"))
    require(raw, "empty collection")
    groups = [read(directory, k) for k in FILES[1:4]]
    require(articles(sum(groups, [])) == raw, "filter partition mismatch")
    decisions = read(directory, "review_decisions")["decisions"]
    require(
        Counter(d["article_id"] for d in decisions)
        == Counter(a["uuid"] for a in groups[1]),
        "review partition mismatch",
    )
    selected = articles(groups[0]) | {
        r["article_id"] for r in decisions if r["decision"] == "approved"
    }
    events = read(directory, "entity_enriched_events")
    from analysis.stock_extractor import validate_files

    validate_files(directory, events)
    base = read(directory, "clustered_events")
    require(isinstance(events, list) and len(base) == len(events), "event schema")
    ids = {e["event_id"] for e in events}
    require(
        len(ids) == len(events) and all(isinstance(k, str) and k for k in ids),
        "duplicate or missing event ID",
    )
    require(
        articles([a for e in events for a in e["articles"]]) == selected,
        "cluster membership mismatch",
    )
    mapping = read(directory, "cluster_reconciliation_audit")["event_id_map"]
    require(all(mapping.get(k) == k for k in ids), "missing live event ID")
    owner = {
        a["uuid"]: event["event_id"] for event in events for a in event["articles"]
    }
    for comparison in read(directory, "cluster_pair_audit")["comparisons"]:
        for side in ("a", "b"):
            aid = comparison[f"article_{side}_id"]
            require(
                aid in owner
                and mapping.get(comparison[f"event_{side}_id"]) == owner[aid],
                "stale article ownership",
            )
    graph = {k: set() for k in ids}
    contexts = {}
    for e, b in zip(events, base):
        require(
            all(e[k] == v for k, v in b.items())
            and {
                "event_id",
                "articles",
                "related_event_ids",
                "article_count",
                "source_count",
                "title",
                "category",
                "summary",
                "sources",
            }
            <= b.keys(),
            "incompatible cluster schema",
        )
        members = articles(e["articles"])
        require(
            members and e["article_count"] == len(members), "article_count mismatch"
        )
        sources = {a["publisher"] for a in e["articles"]}
        require(
            e["source_count"] == len(sources) and e["sources"] == sorted(sources),
            "source_count mismatch",
        )
        require(
            e["location_schema_version"] == 2
            and isinstance(e["entities"], list)
            and isinstance(e["map_locations"], list),
            "enriched schema",
        )
        for trace in e["entity_extraction_trace"]:
            require(
                trace["article_id"] is None or trace["article_id"] in members,
                "invalid NER trace",
            )
        for entity in e["entities"]:
            require(
                entity["name"]
                and entity["label"]
                and set(entity["article_ids"]) <= members,
                "entity evidence",
            )
        for loc in e["map_locations"]:
            require(
                set(loc["evidence_article_ids"]) <= members
                and loc["location_role"]
                in {
                    "EVENT_LOCATION",
                    "CONTEXT_LOCATION",
                    "ACTOR_LOCATION",
                    "AFFECTED_LOCATION",
                    "UNKNOWN",
                },
                "location evidence",
            )
            require(
                valid(loc)
                or (
                    loc["latitude"] is None
                    and loc["longitude"] is None
                    and loc["precision"] == "unknown"
                ),
                "invalid coordinates",
            )
            if loc["is_map_venue"]:
                require(
                    valid(loc) and loc["location_role"] == "EVENT_LOCATION",
                    "invalid venue",
                )
        venues = [p for p in e["map_locations"] if p["is_map_venue"]]
        require(
            e["primary_location"] == (venues[0] if len(venues) == 1 else None),
            "invalid primary",
        )
        allowed = (
            {"GLOBAL", "UNRESOLVED"}
            if not venues
            else {"MULTI_LOCATION"}
            if len(venues) > 1
            else {"RESOLVED", "PARTIALLY_RESOLVED"}
        )
        require(e["location_status"] in allowed, "location status")
        contexts[e["event_id"]] = verifier.context(e)
    require(
        [
            row["event_id"]
            for row in read(directory, "location_extraction_audit")["events"]
        ]
        == [e["event_id"] for e in events],
        "location audit IDs",
    )
    require(
        set(read(directory, "cluster_reconciliation_audit")["event_id_map"].values())
        == ids,
        "retired event ID",
    )
    audit = read(directory, "event_relationship_verification_audit")
    judgments = {verifier.ids(r["before"]): r for r in audit["comparisons"]}
    candidates = set()
    for name in (
        "event_relationships",
        "verified_event_relationships",
        "event_merge_review",
    ):
        payload = read(directory, name)
        links = payload["relationships"]
        require(
            payload["schema_version"] == 1
            and payload["relationship_count"] == len(links),
            "relationship schema",
        )
        seen = set()
        for row in links:
            a, b = verifier.ids(row)
            pair = frozenset((a, b))
            require(
                a in ids and b in ids and a != b and pair not in seen,
                "dangling/self/duplicate relationship",
            )
            seen.add(pair)
            if name == "event_relationships":
                candidates.add((a, b))
                continue
            decision = judgments.get((a, b), {})
            require(
                decision.get("status") in ("verified", "cached")
                and decision.get("after") == row
                and verifier.valid(row, {"A": contexts[a], "B": contexts[b]}),
                "unverified relationship or invalid direction",
            )
            if name == "verified_event_relationships":
                require(
                    row["relationship_type"] in verifier.TYPES, "non-final relationship"
                )
                graph[a].add(b)
                graph[b].add(a)
            else:
                require(
                    row["relationship_type"] == "SAME_EVENT", "invalid merge review"
                )
    require(
        set(judgments) == candidates and len(judgments) == len(audit["comparisons"]),
        "candidate/audit mismatch",
    )
    require(
        audit["statistics"]["verified"] == sum(map(len, graph.values())) // 2,
        "verified count mismatch",
    )
    for e in events:
        require(
            e["related_event_ids"] == sorted(graph[e["event_id"]]),
            "unverified adjacency",
        )
    return {
        "passed": True,
        "articles": len(selected),
        "events": len(events),
        "verified": sum(map(len, graph.values())) // 2,
    }
