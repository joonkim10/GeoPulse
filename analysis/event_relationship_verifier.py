"""Independent adjudication of existing event edges after entity extraction."""

import hashlib
import json
import os
import sqlite3
import time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass

from openai import OpenAIError

from pipeline.run_context import RunContext
from preprocessing import event_cluster as ec

PROMPT = (ec.BASE_DIR / "prompts/event_relationship_verifier.txt").read_text(encoding="utf8")
TYPES = set(ec.RELATION_TYPES["RELATED_EVENT"]) | {"COMMON_CAUSE"}
SPECIAL = {"NONE": "DIFFERENT_EVENT", "UNCERTAIN": "UNCERTAIN", "SAME_EVENT": "SAME_EVENT"}
SYMMETRIC = {"SAME_EVENT", "COMMON_CAUSE", "COMPETITION", "SPECIFIC_CONTEXT"}


def record(**fields):
    return {
        "type": "object",
        "properties": fields,
        "required": list(fields),
        "additionalProperties": False,
    }


STRING = {"type": "string"}
RESULT = record(
    event_a_id=STRING,
    event_b_id=STRING,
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
    data = {
        k: event.get(k)
        for k in (
            "event_id",
            "title",
            "summary",
            "occurred_at",
            "first_published_at",
            "last_published_at",
            "entities",
        )
    }
    data["articles"] = [
        {
            "article_id": str(a.get("uuid") or a.get("original_url") or ec.article_hash(a)),
            "title": a.get("title"),
            "incipit": a.get("incipit"),
            "body": a.get("body"),
            "published_at": a.get("published_at"),
            "publisher": a.get("publisher"),
        }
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
    if row["event_level_verified"] is not True or ids(row) != tuple(
        pair[s]["event_id"] for s in "AB"
    ):
        return False
    kind = row["relationship_type"]
    if row["relation"] != SPECIAL.get(kind, "RELATED_EVENT"):
        return False
    directions = {"NONE": {"NONE"}, "UNCERTAIN": {"UNKNOWN"}}
    allowed = (
        {"SYMMETRIC"}
        if kind in SYMMETRIC
        else directions.get(kind, {"A_TO_B", "B_TO_A", "UNKNOWN"})
    )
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
        if (
            not isinstance(item["article_id"], str)
            or not isinstance(quote, str)
            or not quote.strip()
        ):
            return False
        matches = [
            (side, i)
            for side in "AB"
            for i, a in enumerate(pair[side]["articles"])
            if a["article_id"] == item["article_id"]
            and any(quote in (a[k] or "") for k in ("title", "incipit", "body"))
        ]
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


def _local_pair(pair):
    """Bound the local prompt while retaining the original texts for quote validation."""
    result = {}
    for side in "AB":
        event = pair[side]
        result[side] = {
            **event,
            "entities": [e.get("name") if isinstance(e, dict) else e
                         for e in (event.get("entities") or [])[:8]],
            "articles": [{**a, "body": (a.get("body") or "")[:850],
                          "incipit": (a.get("incipit") or "")[:300]}
                         for a in event["articles"][:3]],
        }
    prior = pair["prior"]
    result["prior"] = {
        **prior, "reasons": [x[:250] for x in (prior.get("reasons") or [])[:2]],
        "claims": [{key: value for key, value in claim.items() if key not in ("evidence", "reasons")}
                   for claim in (prior.get("claims") or [])],
    }
    return result


def request(api, batch, task=RELATIONSHIP):
    stats = Counter(api_calls=1)
    stats["provider_counts"] = Counter()
    stats["model_counts"] = Counter()
    stats["fallback_reasons"] = Counter()
    local_endpoint = bool(os.getenv("GEOPULSE_LOCAL_LLM_BASE_URL", "").strip())
    if local_endpoint and task is RELATIONSHIP:
        batch = [_local_pair(pair) for pair in batch]
    reasoning_effort = (
        os.getenv("GEOPULSE_RELATION_REASONING", "medium").strip()
        if local_endpoint
        else "none"
    )
    try:
        response = api.responses.create(
            model=ec.generation_model(),
            service_tier=ec.SERVICE_TIER,
            store=False,
            reasoning={"effort": reasoning_effort},
            instructions=task.prompt,
            input=json.dumps({"pairs": list(batch)}, ensure_ascii=False),
            text={
                "format": {
                    "type": "json_schema",
                    "name": task.name,
                    "strict": True,
                    "schema": task.schema,
                }
            },
        )
    except (OpenAIError, OSError, ValueError, RuntimeError) as exc:
        status = getattr(exc, "status_code", None)
        local_endpoint = bool(os.getenv("GEOPULSE_LOCAL_LLM_BASE_URL", "").strip())
        error_text = str(getattr(exc, "body", exc)).casefold()
        local_oom = local_endpoint and any(
            marker in error_text
            for marker in (
                "out of memory",
                "cuda oom",
                "gpu memory exhausted",
                "no available memory for cache blocks",
            )
        )
        if local_endpoint:
            stats["provider_counts"]["local_vllm_error"] += 1
            stats["model_counts"][ec.generation_model()] += 1
        permanent = (
            status in (400, 401, 403, 404, 422)
            or getattr(exc, "code", None) == "insufficient_quota"
        )
        return {}, stats, "local_gpu_oom" if local_oom else type(exc).__name__, permanent
    usage = getattr(response, "usage", None)
    provider = getattr(response, "geopulse_provider", "openai")
    model_used = getattr(
        response, "geopulse_model", getattr(response, "model", ec.generation_model())
    )
    stats["provider_counts"][provider] += 1
    stats["model_counts"][str(model_used)] += 1
    fallback_reason = getattr(response, "geopulse_fallback_reason", None)
    if fallback_reason:
        stats["fallback_reasons"][str(fallback_reason)] += 1
    for key in ("input_tokens", "output_tokens"):
        stats[key] = getattr(usage, key, 0) or 0
    stats["reasoning_tokens"] = getattr(usage, "reasoning_tokens", 0) or 0
    if provider != "local_vllm":
        stats["cloud_input_tokens"] = stats["input_tokens"]
        stats["cloud_output_tokens"] = stats["output_tokens"]
    try:
        finish_reason = getattr(response, "geopulse_finish_reason", None)
        if finish_reason == "length":
            return {}, stats, "finish_reason_length", False
        if getattr(response, "status", "completed") != "completed":
            return {}, stats, "incomplete_response", False
        data = json.loads(response.output_text)
        if (
            not isinstance(data, dict)
            or set(data) != {"results"}
            or not isinstance(data["results"], list)
        ):
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        return {}, stats, "invalid_json_or_schema", False
    rows = {}
    for row in data["results"]:
        if isinstance(row, dict) and all(
            isinstance(row.get(k), str) for k in ("event_a_id", "event_b_id")
        ):
            key = ids(row)
            rows[key] = None if key in rows else row
    return rows, stats, None, False


@dataclass
class CallBudget:
    """Shared across clustering, event decisions and every recheck in this run."""

    remaining: int
    blocked_reason: str = ""

    @classmethod
    def after_clustering(cls, statistics):
        return cls(max(0, ec.MAX_API_CALLS - statistics.get("api_calls", 0)))


def adjudicate(pending, audit, db, stats, api, workers, size, retries, task, budget):
    if not pending:
        return
    if not budget.blocked_reason and budget.remaining:
        try:
            api = api or ec.get_generation_client(allow_cloud_fallback=False)
        except (OpenAIError, OSError, ValueError, RuntimeError) as exc:
            budget.blocked_reason = (
                "local Qwen endpoint unavailable" if os.getenv("GEOPULSE_LOCAL_LLM_BASE_URL") else (
                    "OPENAI_API_KEY missing" if not os.getenv("OPENAI_API_KEY") else type(exc).__name__
                )
            )
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for attempt in range(retries + 1):
            if not pending or not budget.remaining or budget.blocked_reason:
                break
            if attempt:
                print(f"[WARNING] {task.name} retry={attempt} unresolved={len(pending)}")
                time.sleep(2 ** (attempt - 1))
            keys = list(pending)
            batches = [keys[i : i + size] for i in range(0, len(keys), size)]
            split_for_oom = False
            # Keep outstanding requests bounded even when credentials are rejected.
            for offset in range(0, len(batches), workers):
                if not budget.remaining or budget.blocked_reason:
                    break
                window = batches[offset : offset + min(workers, budget.remaining)]
                budget.remaining -= len(window)
                if attempt:
                    stats["retry_calls"] += len(window)
                jobs = [
                    pool.submit(request, api, [pending[k] for k in batch], task) for batch in window
                ]
                for batch, job in zip(window, jobs):
                    rows, counts, error, permanent = job.result()
                    for name, value in counts.items():
                        if isinstance(value, Counter):
                            if not isinstance(stats.get(name), Counter):
                                stats[name] = Counter()
                            stats[name].update(value)
                        else:
                            stats[name] += value
                    if permanent:
                        budget.blocked_reason = error
                    for key in batch:
                        entry = audit[key]
                        row = rows.get(key)
                        if task.validate(row, pending[key]):
                            entry.update(after=row, status="verified")
                            db.execute(
                                "INSERT OR REPLACE INTO decisions VALUES (?,?)",
                                (entry["cache_key"], json.dumps(row)),
                            )
                            pending.pop(key)
                        else:
                            entry["errors"].append(
                                error or ("invalid_result_or_quote" if key in rows else "missing")
                            )
                    db.commit()
                    if (
                        error == "local_gpu_oom"
                        and len(batch) > 1
                        and attempt < retries
                    ):
                        size = max(1, len(batch) // 2)
                        stats["oom_retries"] += 1
                        stats["retry_pair_attempts"] += len(batch)
                        print(
                            "[GPU OOM RETRY] "
                            + json.dumps(
                                {
                                    "stage": task.name,
                                    "retry": stats["oom_retries"],
                                    "next_batch_size": size,
                                },
                                ensure_ascii=False,
                            )
                        )
                        split_for_oom = True
                if split_for_oom:
                    break
    if budget.blocked_reason or not budget.remaining:
        for key in pending:
            audit[key]["errors"].append(budget.blocked_reason or "api_call_limit")


def stable_prior(value):
    # Retrieval mode is provenance, not evidence. Keep it in the audit only.
    if isinstance(value, list):
        return [stable_prior(v) for v in value]
    if isinstance(value, dict):
        return {
            k: stable_prior(v)
            for k, v in value.items()
            if not (k in ("source", "decision_source") and v in ("llm", "cache"))
        }
    return value


def evaluate(task, pairs, audit, stats, cache, *, api, workers, size, retries, budget):
    """Share the per-pair cache, batching and failure handling across both stages."""
    if not pairs:
        return
    pending = {}
    version = task.version
    cache.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(cache)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS decisions (key TEXT PRIMARY KEY, result TEXT)")
        for key, pair in pairs.items():
            entry = audit[key]
            pair = {**pair, "prior": stable_prior(pair["prior"])}
            from analysis.local_llm import identity as local_identity
            content = json.dumps(
                [
                    version,
                    local_identity(
                        os.getenv("GEOPULSE_RELATION_REASONING", "medium")
                        if os.getenv("GEOPULSE_LOCAL_LLM_BASE_URL", "").strip()
                        else "none"
                    ),
                    ec.generation_model(),
                    ec.SERVICE_TIER,
                    pair,
                ],
                sort_keys=True,
            )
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
        adjudicate(pending, audit, db, stats, api, workers, size, retries, task, budget)
        errors = Counter(error for item in audit.values() for error in item.get("errors", []))
        if errors:
            print(f"[WARNING] {task.name} API issues {dict(errors)}")


def estimated_cost(stats):
    input_tokens = stats.get("cloud_input_tokens", 0)
    output_tokens = stats.get("cloud_output_tokens", 0)
    return (input_tokens * ec.INPUT_PRICE + output_tokens * ec.OUTPUT_PRICE) / 1e6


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


def final_relationship(row, events_by_id):
    """Build display fields from the verified evidence, never from a rejected claim."""
    a, b = ids(row)
    articles = {
        str(article.get("uuid") or article.get("original_url") or ec.article_hash(article)): article
        for eid in (a, b)
        for article in events_by_id[eid]["articles"]
    }
    supporting = []
    for aid in dict.fromkeys(item["article_id"] for item in row["evidence"]):
        article = articles[aid]
        supporting.append(
            {"article_id": aid, "title": article.get("title"), "url": article.get("original_url")}
        )
    return {
        **row,
        "event_a_title": events_by_id[a].get("title"),
        "event_b_title": events_by_id[b].get("title"),
        "relationship_types": [row["relationship_type"]],
        "reasons": [row["reason"]],
        "evidence_count": len(row["evidence"]),
        "supporting_articles": supporting,
    }


def verify(
    events,
    ctx: RunContext,
    *,
    api=None,
    enabled=None,
    workers=3,
    size=4,
    retries=ec.MAX_RETRIES,
    candidates=None,
    unchanged=None,
    budget=None,
):
    """Replace article-pair leads with only positively adjudicated event links."""
    print("\n===== EVENT RELATIONSHIP VERIFICATION =====")
    start = time.monotonic()
    if enabled is None:
        enabled = os.getenv("GEOPULSE_VERIFY_EVENT_RELATIONSHIPS", "1").strip().lower() not in (
            "0",
            "false",
            "off",
            "no",
        )
    if not enabled:
        print("[VERIFICATION SKIP] GEOPULSE_VERIFY_EVENT_RELATIONSHIPS disabled")
    if candidates is None:
        candidates = ctx.read_report("event_relationships.json")["relationships"]
    if os.getenv("GEOPULSE_LOCAL_LLM_BASE_URL", "").strip():
        size = 1
    synchronize(events, [])
    by_id = {e["event_id"]: e for e in events}
    contexts = {key: context(event) for key, event in by_id.items()}
    stats = Counter(
        candidates=len(candidates),
        api_calls=0,
        cache_hits=0,
        retry_calls=0,
        unchanged=0,
        failed=0,
        disabled=0,
        rejected=0,
        uncertain=0,
        input_tokens=0,
        output_tokens=0,
        reclassified=0,
    )
    audit, pairs = {}, {}
    for before in candidates:
        a, b = key = ids(before)
        if key in audit or (b, a) in audit:
            raise ValueError("Duplicate event pair")
        if a == b or a not in contexts or b not in contexts:
            raise ValueError("Invalid event candidate reference")
        entry = audit[key] = {"before": before, "after": None, "status": "failed", "errors": []}
        if not enabled:
            entry["status"] = "disabled"
            continue
        if unchanged and key in unchanged and unchanged[key]["before"] == before:
            audit[key] = unchanged[key]
            stats["unchanged"] += 1
            continue
        pairs[key] = {
            "A": contexts[a],
            "B": contexts[b],
            "prior": {
                k: before.get(k)
                for k in (
                    "claims",
                    "conflicts",
                    "relation",
                    "relationship_type",
                    "direction",
                    "reasons",
                )
            },
        }
    evaluate(
        RELATIONSHIP,
        pairs,
        audit,
        stats,
        ctx.cache_dir / "event_verification.sqlite3",
        api=api,
        workers=workers,
        size=size,
        retries=retries,
        budget=budget or CallBudget(ec.MAX_API_CALLS),
    )

    links, reviews = [], []
    for entry in audit.values():
        row = entry["after"]
        if row is None:
            stats[entry["status"]] += 1
            continue
        entry["changed_fields"] = [
            k
            for k in ("relation", "relationship_type", "direction")
            if row[k] != entry["before"].get(k)
        ]
        stats["reclassified"] += bool(entry["changed_fields"])
        kind = row["relationship_type"]
        if kind == "SAME_EVENT":
            reviews.append(row)
        elif kind == "NONE":
            stats["rejected"] += 1
        elif kind == "UNCERTAIN":
            stats["uncertain"] += 1
        elif row["relation"] == "RELATED_EVENT" and kind in TYPES:
            links.append(row)
    synchronize(events, links)
    stats.update(verified=len(links), merge_review=len(reviews))
    stats["estimated_cost_usd"] = estimated_cost(stats)
    stats["duration_seconds"] = round(time.monotonic() - start, 3)
    for name, rows in (
        ("verified_event_relationships", links),
        ("event_merge_review", reviews),
        ("event_relationships", [final_relationship(row, by_id) for row in links]),
    ):
        ctx.write_json(
            name + ".json",
            {
                "schema_version": 2,
                "run_id": ctx.run_id,
                "verification_level": "event_level",
                "relationship_count": len(rows),
                "relationships": rows,
            },
        )
    ctx.write_json(
        "event_relationship_verification_audit.json",
        {
            "schema_version": 1,
            "run_id": ctx.run_id,
            "statistics": stats,
            "model": ec.LLM_MODEL,
            "tier": ec.SERVICE_TIER,
            "prompt_version": VERSION,
            "comparisons": list(audit.values()),
        },
    )
    print(
        f"[VERIFICATION] candidates={len(candidates)} verified={len(links)} "
        f"merge_review={len(reviews)} rejected={stats['rejected']} uncertain={stats['uncertain']} "
        f"failed={stats['failed']} unchanged={stats['unchanged']} cached={stats['cache_hits']} "
        f"calls={stats['api_calls']} cost=${stats['estimated_cost_usd']:.6f}"
    )
    return links
