"""Conservative, bounded reconciliation after initial event verification."""
import json
import os
import time
from collections import Counter, defaultdict

from analysis import event_relationship_verifier as verifier
from analysis.entity_extractor import extract_entities, save_entities
from preprocessing import event_cluster as ec


DECISIONS = ("MERGE", "KEEP_SEPARATE", "UNCERTAIN")
RESULT = verifier.record(
    event_a_id=verifier.STRING, event_b_id=verifier.STRING,
    decision={"type": "string", "enum": list(DECISIONS)},
    reason=verifier.STRING,
    evidence={"type": "array", "items": verifier.record(
        article_id=verifier.STRING, quote=verifier.STRING)},
)


def valid(row, pair):
    return (
        isinstance(row, dict) and row.keys() == RESULT["properties"].keys()
        and verifier.ids(row) == (pair["A"]["event_id"], pair["B"]["event_id"])
        and row["decision"] in DECISIONS
        and isinstance(row["reason"], str) and bool(row["reason"].strip())
        and verifier.valid_evidence(row["evidence"], pair, require_all=row["decision"] == "MERGE")
    )


TASK = verifier.PairTask(
    "cluster_reconciliation",
    (ec.BASE_DIR / "prompts/cluster_reconciliation.txt").read_text(encoding="utf8"),
    verifier.record(results={"type": "array", "items": RESULT}),
    valid,
)


def _read(path):
    return json.loads(path.read_text(encoding="utf8"))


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
        grouped[key].append({k: row.get(k) for k in (
            "event_a_id", "event_b_id", "article_a_id", "article_b_id", "article_a", "article_b",
            "relation", "relationship_type", "direction", "reason", "similarity", "source"
        )})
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


def snapshot(event):
    result = {k: value for k, value in event.items() if k != "articles"}
    result["article_ids"] = [a["article_id"] for a in verifier.context(event)["articles"]]
    return result


def _merge(state, left, right):
    indices = sorted(left + right)
    event = ec.build_event(indices, state.articles, state.embeddings, state.similarities, state.dates)
    event["representative_title"] = event["title"]
    return extract_entities([event])[0]


def _reverify(events, state, mapping, directory, api, workers, size, retries, enabled):
    """Re-aggregate by new owners so direction and conflicts follow the new IDs."""
    path = directory / "event_relationship_verification_audit.json"
    previous = _read(path) if path.exists() else {"comparisons": [], "statistics": {}}
    unchanged = {}
    retired = []
    for item in previous["comparisons"]:
        key = verifier.ids(item["before"])
        if all(mapping.get(k) == k for k in key):
            unchanged[key] = item
        else:
            retired.append(dict(event_a_id=key[0], event_b_id=key[1], after=item["after"],
                                status=item["status"], errors=item["errors"]))
    candidates = state.relationships(events, mapping)
    prior=_read(directory/"event_relationships.json")
    prior.update(relationships=candidates,relationship_count=len(candidates))
    save_entities(prior,directory/"event_relationships.json")
    verifier.verify(events, directory, candidates=candidates, unchanged=unchanged,
                    api=api, workers=workers, size=size, retries=retries, enabled=enabled)
    updated = _read(path)
    affected = [dict(event_a_id=key[0], event_b_id=key[1], status=item["status"],
                     errors=item["errors"])
                for item in updated["comparisons"]
                if (key := verifier.ids(item["before"])) not in unchanged]
    return dict(previous_statistics=previous["statistics"], retired=retired,
                statistics=updated["statistics"], affected=affected)


def reconcile(events, state, directory=None, *, max_rounds=None, api=None,
              workers=3, size=4, retries=ec.MAX_RETRIES, verification_enabled=None):
    """Return enriched events. Only disjoint merges may share a round's results."""
    from pipeline.runtime import output
    directory = directory or output(ec.RAW_DIR)
    start = time.monotonic()
    if max_rounds is None:
        max_rounds = int(os.getenv("GEOPULSE_RECONCILIATION_MAX_ROUNDS", "3"))
    if max_rounds < 0:
        raise ValueError("Reconciliation round limit cannot be negative")
    live = {event["event_id"]: event for event in events}
    if len(live) != len(events) or not all(live):
        raise ValueError("Missing or duplicate event ID")
    mapping = {key: key for key in live}
    members = defaultdict(list)
    if events:
        for index, owner in state.article_to_event.items():
            members[owner].append(index)
        if set(members) != set(live) or any(
            len(members[key]) != len(event["articles"]) for key, event in live.items()
        ):
            raise ValueError("Cluster membership mismatch")

    comparisons = _read(directory / "cluster_pair_audit.json")["comparisons"] if events else []
    review_path = directory / "event_merge_review.json"
    reviews = _read(review_path)["relationships"] if events and review_path.exists() else []
    groups = group_candidates(comparisons, reviews, mapping)
    stats = Counter(input_events=len(events), candidates=len(groups), rounds=0, merges=0,
                    same_event_article_pairs=sum(r["relation"] == "SAME_EVENT" and
                                                 _key(r, mapping) is not None for r in comparisons))
    history, rechecks, seen = [], [], set()
    cache = directory.parent / "cache/event_verification.sqlite3"
    print("\n===== CLUSTER RECONCILIATION =====")
    print(f"[CANDIDATES] {len(groups)}")
    for number in range(1, max_rounds + 1):
        if not groups:
            break
        stats["rounds"] = number
        entries, pairs = {}, {}
        for key, prior in groups.items():
            a, b = key
            entry = entries[key] = dict(
                round=number, event_a_id=a, event_b_id=b, prior=prior,
                before=[snapshot(live[a]), snapshot(live[b])],
                after=None, status="failed", errors=[], applied=False,
            )
            if not all(ec.time_compatible(state.dates[i], state.dates[j], state.max_hours)
                       for i in members[a] for j in members[b]):
                entry.update(status="blocked", reason="incompatible_or_missing_time")
                continue
            pairs[key] = {"A": verifier.context(live[a]), "B": verifier.context(live[b]),
                          "prior": prior}
        verifier.evaluate(TASK, pairs, entries, stats, cache, api=api, workers=workers,
                          size=size, retries=retries)
        history.extend(entries.values())
        seen.update(entries)
        merged = {}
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
            merged[new] = entry
            stats["merges"] += 1
        print(f"[ROUND {number}] pairs={len(entries)} merged={len(merged)}")
        if not merged:
            groups = {}
            break

        events = sorted(live.values(), key=lambda e: (-e["article_count"], e["event_id"]))
        rechecks.append(_reverify(events, state, mapping, directory, api, workers, size,
                                  retries, verification_enabled))
        for key, entry in merged.items():
            entry["merged_event"] = snapshot(live[key])
        # Carry forward original leads and include new SAME_EVENT results.
        reviews.extend(r for r in _read(review_path)["relationships"] if r not in reviews)
        groups = {key: prior for key, prior in group_candidates(comparisons, reviews, mapping).items()
                  if key not in seen}

    stats.update(output_events=len(events), pending=len(groups), comparisons=len(history))
    stats["estimated_cost_usd"] = verifier.estimated_cost(stats)
    stats["duration_seconds"] = round(time.monotonic() - start, 3)
    for name in ("merges", "keep_separate", "uncertain", "failed", "blocked", "pending",
                 "cache_hits", "api_calls", "retry_calls", "input_tokens", "output_tokens"):
        stats.setdefault(name, 0)
        print(f"[{name.upper().replace('_', ' ')}] {stats[name]}")
    print(f"[ESTIMATED COST] ${stats['estimated_cost_usd']:.6f}")
    print(f"[DURATION] {stats['duration_seconds']}s")
    save_entities(dict(
        schema_version=1, model=ec.LLM_MODEL, tier=ec.SERVICE_TIER, prompt_version=TASK.version,
        max_rounds=max_rounds, statistics=stats, event_id_map=mapping,
        comparisons=history, relationship_rechecks=rechecks,
        pending=[dict(event_a_id=a, event_b_id=b) for a, b in groups],
    ), directory / "cluster_reconciliation_audit.json")
    return events
