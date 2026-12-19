"""Conservative, bounded reconciliation after initial event verification."""

import os
import time
from collections import Counter, defaultdict

from analysis import entity_extractor
from analysis import event_relationship_verifier as verifier
from pipeline.run_context import RunContext
from preprocessing import event_cluster as ec

DECISIONS = ("MERGE", "KEEP_SEPARATE", "UNCERTAIN")
RESULT = verifier.record(
    event_a_id=verifier.STRING,
    event_b_id=verifier.STRING,
    decision={"type": "string", "enum": list(DECISIONS)},
    reason=verifier.STRING,
    evidence={
        "type": "array",
        "items": verifier.record(article_id=verifier.STRING, quote=verifier.STRING),
    },
)


def valid(row, pair):
    return (
        isinstance(row, dict)
        and row.keys() == RESULT["properties"].keys()
        and verifier.ids(row) == (pair["A"]["event_id"], pair["B"]["event_id"])
        and row["decision"] in DECISIONS
        and isinstance(row["reason"], str)
        and bool(row["reason"].strip())
        and verifier.valid_evidence(row["evidence"], pair, require_all=row["decision"] == "MERGE")
    )


TASK = verifier.PairTask(
    "cluster_reconciliation",
    (ec.BASE_DIR / "prompts/cluster_reconciliation.txt").read_text(encoding="utf8"),
    verifier.record(results={"type": "array", "items": RESULT}),
    valid,
)


def _key(row, mapping):
    a, b = verifier.ids(row)
    a, b = mapping.get(a), mapping.get(b)
    if a and b and a != b:
        return tuple(sorted((a, b)))
    return None


def group_candidates(comparisons, reviews, mapping):
    """Retain all cross-cluster counterevidence, including non-SAME judgments."""
    grouped = defaultdict(list)
    selected = set()
    for row in comparisons:
        key = _key(row, mapping)
        if key is None:
            continue
        grouped[key].append(
            {
                k: row.get(k)
                for k in (
                    "event_a_id",
                    "event_b_id",
                    "article_a_id",
                    "article_b_id",
                    "article_a",
                    "article_b",
                    "relation",
                    "relationship_type",
                    "direction",
                    "reason",
                    "similarity",
                    "source",
                )
            }
        )
        if row["relation"] == "SAME_EVENT":
            selected.add(key)
    by_pair = defaultdict(list)
    for review in reviews:
        key = _key(review, mapping)
        if key and review["relationship_type"] == "SAME_EVENT":
            selected.add(key)
            by_pair[key].append(review)
    result = {}
    for key in sorted(selected):
        judgments = grouped[key]
        prior_relations = {j["relation"] for j in judgments}
        if by_pair[key]:
            prior_relations.add("SAME_EVENT")
        result[key] = {
            "article_judgments": judgments,
            "merge_reviews": by_pair[key],
            "conflicts": sorted(prior_relations) if len(prior_relations) > 1 else [],
        }
    return result


def _merge(state, left, right):
    indices = sorted(left + right)
    event = ec.build_event(
        indices, state.articles, state.embeddings, state.similarities, state.dates
    )
    event["representative_title"] = event["title"]
    return entity_extractor.extract_entities([event])[0]


def _reverify(events, state, mapping, ctx, **options):
    """Rebuild directions and conflicts from original judgments under their new owners."""
    name = "event_relationship_verification_audit.json"
    previous = ctx.read_report(name)
    unchanged = {
        verifier.ids(entry["before"]): entry
        for entry in previous["comparisons"]
        if all(mapping[eid] == eid for eid in verifier.ids(entry["before"]))
    }
    candidates = state.relationships(events, mapping)
    verifier.verify(events, ctx, candidates=candidates, unchanged=unchanged, **options)
    current = ctx.read_report(name)["statistics"]
    return {
        "previous_statistics": previous["statistics"],
        "statistics": current,
        "affected": len(candidates) - current["unchanged"],
    }


def _update_cluster_audit(ctx, audit, mapping, events):
    """Article comparisons remain historical, but their ownership is always current."""
    for row in audit["comparisons"]:
        for field in ("event_a_id", "event_b_id"):
            row[field] = mapping[row[field]]
    stats = audit["statistics"]
    checks = ctx.read_report("event_relationship_verification_audit.json")["comparisons"]
    verified = [
        item["before"]
        for item in checks
        if item["after"] and item["after"]["relation"] == "RELATED_EVENT"
    ]
    stats.update(
        initial_output_events=stats["output_events"],
        initial_event_relationship_count=stats.get("event_relationship_count", 0),
        initial_event_relationship_conflict_count=stats.get("event_relationship_conflict_count", 0),
        output_events=len(events),
        merged_articles=stats["input_articles"] - len(events),
        event_relationship_count=len(verified),
        event_relationship_conflict_count=sum(bool(row.get("conflicts")) for row in verified),
    )
    ctx.write_json("cluster_pair_audit.json", audit)


def reconcile(
    events,
    state,
    ctx: RunContext,
    *,
    max_rounds=None,
    api=None,
    workers=3,
    size=4,
    retries=ec.MAX_RETRIES,
    verification_enabled=None,
    budget=None,
    cluster_audit=None,
):
    """Only disjoint merges may share a round's results."""
    cluster_audit = cluster_audit or ctx.read_report("cluster_pair_audit.json")
    budget = budget or verifier.CallBudget.after_clustering(cluster_audit["statistics"])
    start = time.monotonic()
    if max_rounds is None:
        max_rounds = int(os.getenv("GEOPULSE_RECONCILIATION_MAX_ROUNDS", "3"))
    if max_rounds < 0:
        raise ValueError("Reconciliation round limit cannot be negative")
    live = {event["event_id"]: event for event in events}
    if len(live) != len(events) or not all(live):
        raise ValueError("Missing or duplicate event ID")
    mapping = {key: key for key in live}
    comparisons = cluster_audit["comparisons"]
    reviews = ctx.read_report("event_merge_review.json")["relationships"]
    groups = group_candidates(comparisons, reviews, mapping)
    members = defaultdict(list)
    if groups and max_rounds:
        for index, owner in state.article_to_event.items():
            members[owner].append(index)
        if set(members) != set(live) or any(
            len(members[key]) != len(event["articles"]) for key, event in live.items()
        ):
            raise ValueError("Cluster membership mismatch")
    stats = Counter(
        input_events=len(events),
        candidates=len(groups),
        rounds=0,
        merges=0,
        same_event_article_pairs=sum(
            r["relation"] == "SAME_EVENT" and _key(r, mapping) is not None for r in comparisons
        ),
    )
    history, rechecks, seen = [], [], set()
    cache = ctx.cache_dir / "event_verification.sqlite3"
    print("\n===== CLUSTER RECONCILIATION =====")
    print(f"[CANDIDATES] {len(groups)}")
    if not max_rounds:
        print("[RECONCILIATION SKIP] GEOPULSE_RECONCILIATION_MAX_ROUNDS=0")
    for number in range(1, max_rounds + 1):
        if not groups:
            break
        stats["rounds"] = number
        entries, pairs = {}, {}
        for key, prior in groups.items():
            a, b = key
            entry = entries[key] = {
                "round": number,
                "source_cluster_ids": [a, b],
                "conflicts": prior["conflicts"],
                "after": None,
                "status": "failed",
                "errors": [],
                "applied": False,
            }
            if not all(
                ec.time_compatible(state.dates[i], state.dates[j], state.max_hours)
                for i in members[a]
                for j in members[b]
            ):
                entry.update(status="blocked", reason="incompatible_or_missing_time")
                continue
            pairs[key] = {
                "A": verifier.context(live[a]),
                "B": verifier.context(live[b]),
                "prior": prior,
            }
        verifier.evaluate(
            TASK,
            pairs,
            entries,
            stats,
            cache,
            api=api,
            workers=workers,
            size=size,
            retries=retries,
            budget=budget,
        )
        history.extend(entries.values())
        seen.update(entries)
        merged = 0
        for (a, b), entry in entries.items():
            row = entry["after"]
            if row is None:
                stats[entry["status"]] += 1
                continue
            stats[row["decision"].lower()] += 1
            if a not in live or b not in live:
                # A result about a former subset must never authorize the next merge.
                entry["superseded"] = True
                continue
            if row["decision"] != "MERGE":
                continue
            event = _merge(state, members[a], members[b])
            new = event["event_id"]
            if new in mapping:
                raise ValueError("Merged event ID collision")
            members[new] = sorted(members.pop(a) + members.pop(b))
            del live[a], live[b]
            live[new] = event
            mapping = {old: new if target in (a, b) else target for old, target in mapping.items()}
            mapping[new] = new
            entry["applied"] = True
            merged += 1
            stats["merges"] += 1
        print(f"[ROUND {number}] pairs={len(entries)} merged={merged}")
        if not merged:
            groups = {}
            break

        events = sorted(live.values(), key=lambda e: (-e["article_count"], e["event_id"]))
        rechecks.append(
            _reverify(
                events,
                state,
                mapping,
                ctx,
                api=api,
                workers=workers,
                size=size,
                retries=retries,
                enabled=verification_enabled,
                budget=budget,
            )
        )
        # A verdict about a former subset cannot authorize another merge.
        for row in ctx.read_report("event_merge_review.json")["relationships"]:
            if row not in reviews:
                reviews.append(row)
        groups = {
            key: prior
            for key, prior in group_candidates(comparisons, reviews, mapping).items()
            if key not in seen
        }

    _update_cluster_audit(ctx, cluster_audit, mapping, events)
    # Keep the historical source IDs only as keys into the explicit lineage map.
    for entry in history:
        entry["final_event_ids"] = sorted({mapping[key] for key in entry["source_cluster_ids"]})
        if entry["after"]:
            entry["after"] = {
                key: entry["after"][key] for key in ("decision", "reason", "evidence")
            }
    stats.update(output_events=len(events), pending=len(groups), comparisons=len(history))
    stats["estimated_cost_usd"] = verifier.estimated_cost(stats)
    stats["duration_seconds"] = round(time.monotonic() - start, 3)
    for name in (
        "keep_separate",
        "uncertain",
        "failed",
        "blocked",
        "cache_hits",
        "api_calls",
        "retry_calls",
        "input_tokens",
        "output_tokens",
    ):
        stats.setdefault(name, 0)
    print(
        f"[RECONCILIATION] merges={stats['merges']} final={len(events)} "
        f"failed={stats['failed']} pending={len(groups)} cached={stats['cache_hits']} "
        f"calls={stats['api_calls']} rechecked={sum(r['affected'] for r in rechecks)}"
    )
    ctx.write_json(
        "cluster_reconciliation_audit.json",
        {
            "schema_version": 1,
            "run_id": ctx.run_id,
            "model": ec.LLM_MODEL,
            "tier": ec.SERVICE_TIER,
            "prompt_version": TASK.version,
            "max_rounds": max_rounds,
            "statistics": stats,
            "event_id_map": mapping,
            "comparisons": history,
            "relationship_rechecks": rechecks,
            "pending": [{"event_a_id": a, "event_b_id": b} for a, b in groups],
        },
    )
    return events
