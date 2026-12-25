"""Bounded, local-only LLM review for uncertain news-importance decisions."""

import json
import os
import time

from analysis import local_llm
from preprocessing import local_model_runtime as runtime


SYSTEM_PROMPT = """
You are reviewing uncertain international-news relevance decisions.
Mark IMPORTANT only when the supplied article describes a concrete, consequential
geopolitical, economic, technology, public-safety, or major scientific event.
Mark NOT_IMPORTANT for routine lifestyle, entertainment, sports, promotions,
and generic opinion without a consequential event. Use UNCERTAIN if the supplied
text does not establish the event. Do not infer from a company/person/topic alone.
Use only the supplied text; do not browse. Keep each reason short and factual.
"""
SCHEMA = {
    "type": "object",
    "properties": {
        "results": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "article_id": {"type": "string"},
                    "verdict": {
                        "type": "string",
                        "enum": ["IMPORTANT", "NOT_IMPORTANT", "UNCERTAIN"],
                    },
                    "reason": {"type": "string"},
                },
                "required": ["article_id", "verdict", "reason"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["results"],
    "additionalProperties": False,
}


def _integer(name, default, minimum, maximum):
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        value = default
    return min(maximum, max(minimum, value))


def _article_id(article, index):
    for key in ("uuid", "article_id", "id"):
        value = article.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()[:160]
    url = str(article.get("original_url") or article.get("url") or "").strip()
    if url:
        return url[:160]
    return f"review-{index}"


def _input_row(article, article_id):
    return {
        "article_id": article_id,
        "title": str(article.get("title") or "")[:400],
        "publisher": str(article.get("publisher") or "")[:100],
        "published_at": str(article.get("published_at") or "")[:40],
        "summary": str(article.get("incipit") or article.get("summary") or "")[:900],
        "body_excerpt": str(article.get("body") or article.get("content") or "")[:900],
    }


def _valid_results(parsed, expected):
    if not isinstance(parsed, dict) or set(parsed) != {"results"}:
        return None
    rows = parsed.get("results")
    if not isinstance(rows, list) or len(rows) != len(expected):
        return None
    by_id = {}
    for row in rows:
        if (
            not isinstance(row, dict)
            or set(row) != {"article_id", "verdict", "reason"}
            or row.get("article_id") not in expected
            or row.get("verdict") not in {"IMPORTANT", "NOT_IMPORTANT", "UNCERTAIN"}
            or not isinstance(row.get("reason"), str)
            or not row["reason"].strip()
            or row["article_id"] in by_id
        ):
            return None
        by_id[row["article_id"]] = row
    return by_id if set(by_id) == set(expected) else None


def verify_uncertain(results, *, run_id=None):
    """Resolve only uncertain embedding decisions; leave valid uncertainty intact."""
    original = list(results.get("review") or [])
    settings = {
        "model": local_llm.model_id(),
        "provider": "local_vllm",
        "batch_size": _integer("GEOPULSE_IMPORTANCE_BATCH_SIZE", 4, 1, 16),
        "max_batch_size": _integer("GEOPULSE_IMPORTANCE_MAX_BATCH_SIZE", 8, 1, 32),
        "max_calls": _integer("GEOPULSE_IMPORTANCE_MAX_CALLS", 40, 0, 200),
        "retries": _integer("GEOPULSE_IMPORTANCE_RETRIES", 1, 0, 2),
    }
    audit = {
        "run_id": run_id,
        "stage": "news_importance_validation",
        "status": "skipped",
        "model": settings["model"],
        "provider": settings["provider"],
        "input_review_count": len(original),
        "api_calls": 0,
        "retries": 0,
        "oom_retries": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "passed": 0,
        "dropped": 0,
        "still_review": len(original),
        "reason": None,
        "decisions": [],
    }
    if not original:
        audit["status"] = "no_review_items"
        return results, audit
    if not local_llm.configured():
        audit["reason"] = "local inference endpoint is not configured"
        return results, audit
    if settings["max_calls"] <= 0:
        audit["reason"] = "importance validation call limit is zero"
        return results, audit

    candidates = []
    seen = set()
    for index, article in enumerate(original):
        item_id = _article_id(article, index)
        if item_id in seen:
            item_id = f"{item_id}:{index}"
        seen.add(item_id)
        candidates.append((item_id, article))

    pending_decisions = {}
    started = time.perf_counter()
    batch_size = min(settings["batch_size"], settings["max_batch_size"])
    previous_items_per_second = None
    start = 0
    while start < len(candidates):
        if audit["api_calls"] >= settings["max_calls"]:
            break
        batch = candidates[start : start + batch_size]
        attempt = 0
        oom_recovery_pending = False
        while attempt <= settings["retries"]:
            if audit["api_calls"] >= settings["max_calls"]:
                break
            ids = [item_id for item_id, _ in batch]
            payload = [_input_row(article, item_id) for item_id, article in batch]
            request_json = json.dumps(payload, ensure_ascii=False)
            audit["api_calls"] += 1
            request_started = time.perf_counter()
            try:
                parsed, response = local_llm.chat_json(
                    SYSTEM_PROMPT,
                    request_json,
                    SCHEMA,
                    name="news_importance_review",
                    reasoning="none",
                    timeout=_integer(
                        "GEOPULSE_IMPORTANCE_TIMEOUT_SECONDS", 90, 10, 300
                    ),
                    allow_cloud_fallback=False,
                )
                valid = _valid_results(parsed, ids)
                if valid is None:
                    raise ValueError("invalid or incomplete importance response")
                usage = getattr(response, "usage", None)
                audit["input_tokens"] += getattr(usage, "input_tokens", 0) or 0
                audit["output_tokens"] += getattr(usage, "output_tokens", 0) or 0
                pending_decisions.update(valid)
                elapsed = time.perf_counter() - request_started
                throughput = len(batch) / max(elapsed, 1e-9)
                if oom_recovery_pending:
                    oom_recovery_pending = False
                else:
                    batch_size = runtime.next_batch_size(
                        len(batch),
                        settings["max_batch_size"],
                        recent_items_per_second=throughput,
                        previous_items_per_second=previous_items_per_second,
                    )
                previous_items_per_second = throughput
                break
            except Exception as exc:
                is_oom = runtime.is_cuda_oom(exc) or (
                    bool(os.getenv("GEOPULSE_LOCAL_LLM_BASE_URL", "").strip())
                    and any(
                        marker in str(getattr(exc, "body", exc)).casefold()
                        for marker in (
                            "out of memory",
                            "cuda oom",
                            "gpu memory exhausted",
                            "no available memory for cache blocks",
                        )
                    )
                )
                if is_oom and len(batch) > 1 and attempt < settings["retries"]:
                    batch_size = max(1, len(batch) // 2)
                    batch = candidates[start : start + batch_size]
                    audit["oom_retries"] += 1
                    audit["retries"] += 1
                    oom_recovery_pending = True
                    attempt += 1
                    runtime.empty_gpu_cache()
                    print(
                        "[GPU OOM RETRY] "
                        + json.dumps(
                            {
                                "stage": "importance_review",
                                "retry": audit["oom_retries"],
                                "next_batch_size": batch_size,
                            },
                            ensure_ascii=False,
                        )
                    )
                    continue
                if attempt >= settings["retries"]:
                    audit.setdefault("failed_batches", []).append(
                        {
                            "article_ids": ids,
                            "error_type": type(exc).__name__,
                        }
                    )
                    break
                audit["retries"] += 1
                time.sleep(min(0.5 * (2 ** attempt), 2))
                attempt += 1
        start += len(batch)

    updated = {"passed": list(results.get("passed") or []), "review": [], "dropped": list(results.get("dropped") or [])}
    for index, (item_id, article) in enumerate(candidates):
        row = pending_decisions.get(item_id)
        if row is None:
            updated["review"].append(article)
            audit["decisions"].append(
                {"article_id": item_id, "verdict": "UNCERTAIN", "reason": "not reviewed"}
            )
            continue
        verdict = row["verdict"]
        reason = row["reason"].strip()
        status = {
            "IMPORTANT": "passed",
            "NOT_IMPORTANT": "dropped",
            "UNCERTAIN": "review",
        }[verdict]
        revised = {
            **article,
            "status": status,
            "reason": reason,
            "importance_validation": {
                "verdict": verdict,
                "reason": reason,
                "model": settings["model"],
                "provider": "local_vllm",
                "run_id": run_id,
            },
        }
        updated[status].append(revised)
        audit["decisions"].append(
            {"article_id": item_id, "verdict": verdict, "reason": reason}
        )
        audit["passed"] += int(status == "passed")
        audit["dropped"] += int(status == "dropped")

    audit["still_review"] = len(updated["review"])
    audit["duration_seconds"] = round(time.perf_counter() - started, 3)
    audit["unprocessed_count"] = max(0, len(candidates) - len(pending_decisions))
    audit["status"] = (
        "skipped"
        if not audit["api_calls"]
        else "partial"
        if audit["unprocessed_count"]
        else "completed"
    )
    return updated, audit
