"""Independent adjudication of existing event edges after entity extraction."""
import hashlib
import json
import os
import sqlite3
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass
from typing import Callable

from preprocessing import event_cluster as ec

PROMPT = (ec.BASE_DIR / "prompts/event_relationship_verifier.txt").read_text(encoding="utf8")
TYPES = set(ec.RELATION_TYPES["RELATED_EVENT"]) | {"COMMON_CAUSE"}
SPECIAL = {"NONE": "DIFFERENT_EVENT", "UNCERTAIN": "UNCERTAIN", "SAME_EVENT": "SAME_EVENT"}
SYMMETRIC = {"SAME_EVENT", "COMMON_CAUSE", "COMPETITION", "SPECIFIC_CONTEXT"}


def record(**fields):
    return {"type": "object", "properties": fields, "required": list(fields),
            "additionalProperties": False}


STRING = {"type": "string"}
RESULT = record(
    event_a_id=STRING, event_b_id=STRING,
    relation={**STRING, "enum": sorted(ec.VALID_RELATIONS)},
    relationship_type={**STRING, "enum": sorted(TYPES | set(SPECIAL))},
    direction={**STRING, "enum": sorted(ec.DIRECTIONS | {"UNKNOWN"})},
    confidence={"type": "number", "minimum": 0, "maximum": 1},
    reason=STRING,
    evidence={"type": "array", "items": record(article_id=STRING, quote=STRING)},
    verification_level={**STRING, "enum": ["event_level"]},
    event_level_verified={"type": "boolean", "enum": [True]},
)
SCHEMA = record(results={"type": "array", "items": RESULT})


@dataclass(frozen=True)
class PairTask:
    name: str
    prompt: str
    schema: dict
    validate: Callable

    @property
    def version(self):
        content = self.prompt + json.dumps(self.schema, sort_keys=True)
        return hashlib.sha256(content.encode()).hexdigest()


def context(event):
    data = {k: event.get(k) for k in ("event_id", "title", "summary", "occurred_at",
                                      "first_published_at", "last_published_at", "entities")}
    data["articles"] = [
        dict(article_id=str(a.get("uuid") or a.get("original_url") or ec.article_hash(a)),
             title=a.get("title"), incipit=a.get("incipit"), body=a.get("body"),
             published_at=a.get("published_at"), publisher=a.get("publisher"))
        for a in event["articles"]
    ]
    return data


def ids(row):
    return row["event_a_id"], row["event_b_id"]


def valid(row, pair):
    if not isinstance(row, dict) or row.keys() != RESULT["properties"].keys():
        return False
    for key, field in RESULT["properties"].items():
        if field["type"] == "string" and (not isinstance(row[key], str) or not row[key].strip()):
            return False
        if "enum" in field and row[key] not in field["enum"]:
            return False
    score = row["confidence"]
    if type(score) not in (float, int) or not 0 <= score <= 1:
        return False
    if row["event_level_verified"] is not True or ids(row) != tuple(pair[s]["event_id"] for s in "AB"):
        return False
    kind = row["relationship_type"]
    if row["relation"] != SPECIAL.get(kind, "RELATED_EVENT"):
        return False
    directions = {"NONE": {"NONE"}, "UNCERTAIN": {"UNKNOWN"}}
    allowed = {"SYMMETRIC"} if kind in SYMMETRIC else directions.get(kind, {"A_TO_B", "B_TO_A", "UNKNOWN"})
    return row["direction"] in allowed and valid_evidence(
        row["evidence"], pair, require_both=kind not in directions
    )


def valid_evidence(evidence, pair, *, require_both=False, require_all=False):
    if not isinstance(evidence, list):
        return False
    cited = set()
    for item in evidence:
        if not isinstance(item, dict) or set(item) != {"article_id", "quote"}:
            return False
        quote = item["quote"]
        if not isinstance(quote, str) or not quote.strip():
            return False
        matches = [(side, i) for side in "AB" for i, a in enumerate(pair[side]["articles"])
                   if a["article_id"] == item["article_id"]
                   and any(quote in (a[k] or "") for k in ("title", "incipit", "body"))]
        if len(matches) != 1:
            return False
        cited.update(matches)
    if require_all:
        return all(pair[s]["articles"] for s in "AB") and len(cited) == sum(
            len(pair[s]["articles"]) for s in "AB"
        )
    return not require_both or {side for side, _ in cited} == {"A", "B"}


RELATIONSHIP = PairTask("event_verification", PROMPT, SCHEMA, valid)
VERSION = RELATIONSHIP.version


def request(api, batch, task=RELATIONSHIP):
    stats = Counter(api_calls=1)
    try:
        response = api.responses.create(
            model=ec.LLM_MODEL, service_tier=ec.SERVICE_TIER, store=False,
            reasoning={"effort": "none"}, instructions=task.prompt,
            input=json.dumps({"pairs": list(batch)}, ensure_ascii=False),
            text={"format": {"type": "json_schema", "name": task.name,
                             "strict": True, "schema": task.schema}})
    except Exception as exc:
        status = getattr(exc, "status_code", None)
        permanent = status in (400, 401, 403, 404, 422) or getattr(exc, "code", None) == "insufficient_quota"
        return {}, stats, type(exc).__name__, permanent
    usage = getattr(response, "usage", None)
    for key in ("input_tokens", "output_tokens"):
        stats[key] = getattr(usage, key, 0) or 0
    try:
        if getattr(response,"status","completed")!="completed":
            raise ValueError
        data = json.loads(response.output_text)
        if not isinstance(data, dict) or set(data) != {"results"} or not isinstance(data["results"], list):
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        return {}, stats, "invalid_json_or_schema", False
    rows = {}
    for row in data["results"]:
        if isinstance(row, dict) and all(isinstance(row.get(k), str) for k in ("event_a_id", "event_b_id")):
            key = ids(row)
            rows[key] = None if key in rows else row
    return rows, stats, None, False


def adjudicate(pending, audit, db, stats, api, workers, size, retries, task):
    if not pending:
        return
    if ec.MAX_API_CALLS<=stats["api_calls"]:
        for key in pending:
            audit[key]["errors"].append("api_call_limit")
        return
    try:
        api = api or ec.get_client()
    except Exception as exc:
        for key in pending:
            audit[key]["errors"].append(type(exc).__name__)
        return
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for attempt in range(retries + 1):
            if not pending:
                break
            if attempt:
                print(f"[WARNING] {task.name} retry={attempt} unresolved={len(pending)}")
                time.sleep(2 ** (attempt - 1))
            keys = list(pending)
            batches = [keys[i:i+size] for i in range(0, len(keys), size)]
            budget = max(0, ec.MAX_API_CALLS - stats["api_calls"])
            for batch in batches[budget:]:
                for key in batch:
                    audit[key]["errors"].append("api_call_limit")
                    pending.pop(key)
            batches = batches[:budget]
            if attempt:
                stats["retry_calls"] += len(batches)
            jobs = [pool.submit(request, api, [pending[k] for k in batch], task) for batch in batches]
            for batch, job in zip(batches, jobs):
                rows, counts, error, permanent = job.result()
                stats.update(counts)
                for key in batch:
                    entry = audit[key]
                    row = rows.get(key)
                    if task.validate(row, pending[key]):
                        entry.update(after=row, status="verified")
                        db.execute("INSERT OR REPLACE INTO decisions VALUES (?,?)",
                                   (entry["cache_key"], json.dumps(row)))
                        pending.pop(key)
                    else:
                        entry["errors"].append(error or ("invalid_result_or_quote" if key in rows else "missing"))
                        if permanent:
                            pending.pop(key)
                db.commit()


def stable_prior(value):
    # Retrieval mode is provenance, not evidence. Keep it in the audit only.
    if isinstance(value,list):
        return [stable_prior(v) for v in value]
    if isinstance(value,dict):
        return {k:stable_prior(v) for k,v in value.items()
                if not (k in ("source","decision_source") and v in ("llm","cache"))}
    return value


def evaluate(task, pairs, audit, stats, cache, *, api, workers, size, retries):
    """Share the per-pair cache, batching and failure handling across both stages."""
    pending = {}
    version = task.version
    cache.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(cache)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS decisions (key TEXT PRIMARY KEY, result TEXT)")
        for key, pair in pairs.items():
            entry = audit[key]
            pair={**pair,"prior":stable_prior(pair["prior"])}
            content = json.dumps([version, ec.LLM_MODEL, ec.SERVICE_TIER, pair], sort_keys=True)
            digest = entry["cache_key"] = hashlib.sha256(content.encode()).hexdigest()
            hit = db.execute("SELECT result FROM decisions WHERE key=?", (digest,)).fetchone()
            try:
                row = json.loads(hit[0]) if hit else None
            except ValueError:
                row = None
            if task.validate(row, pair):
                entry.update(after=row, status="cached")
                stats["cache_hits"] += 1
            else:
                pending[key] = pair
        adjudicate(pending, audit, db, stats, api, workers, size, retries, task)
        errors=Counter(error for item in audit.values() for error in item.get("errors",[]))
        if errors:
            print(f"[WARNING] {task.name} API issues {dict(errors)}")


def estimated_cost(stats):
    return (stats["input_tokens"] * ec.INPUT_PRICE + stats["output_tokens"] * ec.OUTPUT_PRICE) / 1e6


def synchronize(events, links):
    graph = {e["event_id"]: set() for e in events}
    if len(graph) != len(events) or not all(graph):
        raise ValueError("Missing or duplicate event ID")
    for link in links:
        a, b = ids(link)
        if a == b or a not in graph or b not in graph:
            raise ValueError("Invalid event reference")
        graph[a].add(b)
        graph[b].add(a)
    for event in events:
        event["related_event_ids"] = sorted(graph[event["event_id"]])
    if any(a not in graph[b] for a in graph for b in graph[a]):
        raise ValueError("Asymmetric adjacency")


def verify(events, directory=None, *, api=None, enabled=None, workers=3,
           size=4, retries=ec.MAX_RETRIES, cache=None, candidates=None, unchanged=None):
    from analysis.entity_extractor import save_entities

    from pipeline.runtime import output
    directory = directory or output(ec.RAW_DIR)
    start = time.monotonic()
    if enabled is None:
        enabled = os.getenv("GEOPULSE_VERIFY_EVENT_RELATIONSHIPS", "1").lower() not in ("0", "false", "off")
    if candidates is None:
        candidates = json.loads((directory / "event_relationships.json").read_text(encoding="utf8"))["relationships"] if events else []
    synchronize(events, [])
    contexts = {e["event_id"]: context(e) for e in events}
    stats = Counter(candidates=len(candidates))
    audit, pairs = {}, {}
    cache = cache or directory.parent / "cache/event_verification.sqlite3"
    for before in candidates:
        a, b = key = ids(before)
        if key in audit or (b, a) in audit:
            raise ValueError("Duplicate event pair")
        entry = audit[key] = dict(before=before, after=None, status="failed", errors=[])
        if not enabled:
            entry["status"] = "disabled"
            continue
        if a == b or a not in contexts or b not in contexts:
            entry["errors"].append("invalid_reference")
            continue
        if unchanged and key in unchanged and unchanged[key]["before"] == before:
            audit[key] = unchanged[key]
            stats["unchanged"] += 1
            continue
        pairs[key] = {"A": contexts[a], "B": contexts[b], "prior": {
            k: before.get(k) for k in ("claims", "conflicts", "relation", "relationship_type", "direction", "reasons")}}
    evaluate(RELATIONSHIP, pairs, audit, stats, cache, api=api, workers=workers, size=size, retries=retries)

    links, reviews = [], []
    for entry in audit.values():
        row = entry["after"]
        if row is None:
            stats[entry["status"]] += 1
            continue
        entry["changed_fields"] = [k for k in ("relation", "relationship_type", "direction")
                                   if row[k] != entry["before"].get(k)]
        stats["reclassified"] += bool(entry["changed_fields"])
        kind = row["relationship_type"]
        if kind == "SAME_EVENT":
            reviews.append(row)
        elif kind == "NONE":
            stats["rejected"] += 1
        elif kind == "UNCERTAIN":
            stats["uncertain"] += 1
        else:
            links.append(row)
    synchronize(events, links)
    stats.update(verified=len(links), merge_review=len(reviews))
    stats["estimated_cost_usd"] = estimated_cost(stats)
    stats["duration_seconds"] = round(time.monotonic() - start, 3)
    for name, rows in (("verified_event_relationships", links), ("event_merge_review", reviews)):
        save_entities(dict(schema_version=1, relationship_count=len(rows), relationships=rows),
                      directory / (name + ".json"))
    print("\n===== EVENT RELATIONSHIP VERIFICATION =====")
    for key in ("candidates", "verified", "rejected", "uncertain", "reclassified", "merge_review",
                "failed", "disabled", "cache_hits", "api_calls", "retry_calls", "input_tokens", "output_tokens"):
        stats.setdefault(key, 0)
        print(f"[{key.upper() if key == 'merge_review' else key.upper().replace('_', ' ')}] {stats[key]}")
    print(f"[ESTIMATED COST] ${stats['estimated_cost_usd']:.6f}")
    print(f"[DURATION] {stats['duration_seconds']}s")
    save_entities(dict(schema_version=1, statistics=stats, model=ec.LLM_MODEL, tier=ec.SERVICE_TIER,
                       prompt_version=VERSION, comparisons=list(audit.values())),
                  directory / "event_relationship_verification_audit.json")
    return links
