"""Bounded, local-only LLM review for uncertain news-importance decisions."""

import json
import os
import time
from copy import deepcopy

from analysis import local_llm
from preprocessing import local_model_runtime as runtime


SYSTEM_PROMPT = """
You are classifying international-news relevance.
Mark IMPORTANT only when the supplied article describes a concrete, consequential
geopolitical, economic, technology, public-safety, or major scientific event.
Mark NOT_IMPORTANT for routine lifestyle, entertainment, sports, promotions,
and generic opinion without a consequential event. Use UNCERTAIN if the supplied
text does not establish the event. Do not infer from a company/person/topic alone.
Use only the supplied text; do not browse. Keep each reason short and factual.
Return a JSON object with a results array. Return exactly one result per input
article, copying its article_id verbatim. Never omit an article. If evidence is
insufficient, return UNCERTAIN with a non-empty explanation for that article.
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


def _batch_schema(ids):
    schema = deepcopy(SCHEMA)
    results = schema["properties"]["results"]
    results.update(minItems=len(ids), maxItems=len(ids))
    fields = results["items"]["properties"]
    fields["article_id"]["enum"] = ids
    fields["reason"]["minLength"] = 1
    return schema


def _validate_results(parsed, expected, response):
    """Accept the complete batch only, using IDs rather than response order."""
    if not isinstance(parsed, dict) or set(parsed) != {"results"}:
        raise local_llm.StructuredOutputError("invalid_envelope", response)
    rows = parsed["results"]
    if not isinstance(rows, list):
        raise local_llm.StructuredOutputError("invalid_results", response)
    if len(rows) != len(expected):
        raise local_llm.StructuredOutputError(
            f"result_count_mismatch_expected_{len(expected)}_got_{len(rows)}", response
        )
    by_id = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"article_id", "verdict", "reason"}:
            raise local_llm.StructuredOutputError("invalid_result_fields", response)
        if row["article_id"] not in expected:
            raise local_llm.StructuredOutputError("unknown_article_id", response)
        if row["article_id"] in by_id:
            raise local_llm.StructuredOutputError("duplicate_article_id", response)
        if row["verdict"] not in ("IMPORTANT", "NOT_IMPORTANT", "UNCERTAIN"):
            raise local_llm.StructuredOutputError("invalid_verdict", response)
        if not isinstance(row["reason"], str) or not row["reason"].strip():
            raise local_llm.StructuredOutputError("missing_reason", response)
        by_id[row["article_id"]] = row
    return by_id


def _record_usage(audit, response):
    usage = getattr(response, "usage", None)
    for key in ("input_tokens", "output_tokens"):
        audit[key] += getattr(usage, key, 0) or 0


def classify_articles(
    articles,
    *,
    run_id=None,
    importance_mode="direct_llm",
    stage="news_importance_classification",
    initial_results=None,
):
    """Classify every supplied article through the local structured-output path."""
    original = list(articles or [])
    model = local_llm.model_id()
    if importance_mode == "direct_llm" and model != local_llm.DEFAULT_MODEL:
        raise ValueError(
            "direct_llm importance mode requires "
            f"{local_llm.DEFAULT_MODEL}; configured model is {model}"
        )
    if initial_results is None:
        initial_results = {"passed": [], "review": original, "dropped": []}
    else:
        initial_results = {
            key: list(initial_results.get(key) or [])
            for key in ("passed", "review", "dropped")
        }
    settings = {
        "model": model,
        "provider": "local_vllm",
        "batch_size": _integer("GEOPULSE_IMPORTANCE_BATCH_SIZE", 4, 1, 16),
        "max_batch_size": _integer("GEOPULSE_IMPORTANCE_MAX_BATCH_SIZE", 8, 1, 32),
        "max_calls": _integer("GEOPULSE_IMPORTANCE_MAX_CALLS", 40, 0, 200),
        "retries": _integer("GEOPULSE_IMPORTANCE_RETRIES", 1, 0, 2),
    }
    audit = {
        "run_id": run_id,
        "stage": stage,
        "importance_mode": importance_mode,
        "status": "skipped",
        "model": settings["model"],
        "provider": settings["provider"],
        "input_article_count": len(original),
        "input_review_count": len(original),
        "max_calls": settings["max_calls"],
        "processed_count": 0,
        "unprocessed_count": len(original),
        "not_attempted_count": len(original),
        "uncertain_count": 0,
        "failed_batches": [],
        "attempt_errors": [],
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
    print(
        f"[IMPORTANCE] model={settings['model']} articles={len(original)} "
        f"max_calls={settings['max_calls']} batch_size={settings['batch_size']}",
        flush=True,
    )
    if not original:
        audit["status"] = "no_review_items"
        return initial_results, audit
    if not local_llm.configured():
        audit["reason"] = "local inference endpoint is not configured"
    elif settings["max_calls"] <= 0:
        audit["reason"] = "importance validation call limit is zero"
    if audit["reason"]:
        print(f"[IMPORTANCE] skipped reason={audit['reason']}", flush=True)
        return initial_results, audit

    candidates = []
    seen = set()
    for index, article in enumerate(original):
        item_id = _article_id(article, index)
        while item_id in seen:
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
        retry_instruction = ""
        oom_recovery_pending = False
        while attempt <= settings["retries"]:
            if audit["api_calls"] >= settings["max_calls"]:
                break
            ids = [item_id for item_id, _ in batch]
            payload = [_input_row(article, item_id) for item_id, article in batch]
            request_json = json.dumps(payload, ensure_ascii=False)
            audit["api_calls"] += 1
            audit["retries"] += int(attempt > 0)
            print(
                f"[IMPORTANCE] call={audit['api_calls']}/{settings['max_calls']} "
                f"articles={start + 1}-{start + len(batch)}/{len(candidates)} "
                f"attempt={attempt + 1}",
                flush=True,
            )
            request_started = time.perf_counter()
            try:
                parsed, response = local_llm.chat_json(
                    SYSTEM_PROMPT + f"\nReturn exactly {len(ids)} results for this batch."
                    + retry_instruction,
                    request_json,
                    _batch_schema(ids),
                    name=(
                        "news_importance_review"
                        if importance_mode == "embedding_verification"
                        else "news_importance_classification"
                    ),
                    reasoning="none",
                    timeout=_integer(
                        "GEOPULSE_IMPORTANCE_TIMEOUT_SECONDS", 90, 10, 300
                    ),
                    allow_cloud_fallback=False,
                )
                valid = _validate_results(parsed, ids, response)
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
                code = "gpu_oom" if is_oom else "request_failed"
                if isinstance(exc, local_llm.StructuredOutputError):
                    code = exc.code
                    _record_usage(audit, exc)
                    retry_instruction = (
                        f"\nPrevious output failed validation ({code}). "
                        "Follow input order. Use each ID once, including uncertain items."
                    )
                failure = {
                    "call": audit["api_calls"], "attempt": attempt + 1,
                    "article_ids": ids, "error_type": type(exc).__name__, "code": code,
                    "output_tokens": getattr(getattr(exc, "usage", None), "output_tokens", 0),
                    "finish_reason": getattr(exc, "finish_reason", None),
                }
                audit["attempt_errors"].append(failure)
                print(
                    f"[IMPORTANCE] call={audit['api_calls']} failed code={code} "
                    f"type={failure['error_type']} output_tokens={failure['output_tokens']}",
                    flush=True,
                )
                if attempt >= settings["retries"] or audit["api_calls"] >= settings["max_calls"]:
                    audit["failed_batches"].append(failure)
                    break
                if is_oom and len(batch) > 1:
                    batch_size = max(1, len(batch) // 2)
                    batch = candidates[start : start + batch_size]
                    audit["oom_retries"] += 1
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
                time.sleep(min(0.5 * (2 ** attempt), 2))
                attempt += 1
                continue
            _record_usage(audit, response)
            pending_decisions.update(valid)
            elapsed = time.perf_counter() - request_started
            throughput = len(batch) / max(elapsed, 1e-9)
            print(
                f"[IMPORTANCE] validated={len(pending_decisions)}/{len(candidates)} "
                f"seconds={elapsed:.2f}", flush=True,
            )
            if not oom_recovery_pending:
                batch_size = runtime.next_batch_size(
                    len(batch), settings["max_batch_size"],
                    recent_items_per_second=throughput,
                    previous_items_per_second=previous_items_per_second,
                )
            previous_items_per_second = throughput
            break
        start += len(batch)

    updated = {
        "passed": list(initial_results["passed"]),
        "review": [],
        "dropped": list(initial_results["dropped"]),
    }
    failed_ids = {i for batch in audit["failed_batches"] for i in batch["article_ids"]}
    for item_id, article in candidates:
        row = pending_decisions.get(item_id)
        if row is None:
            updated["review"].append(article)
            audit["decisions"].append(
                {"article_id": item_id, "verdict": None,
                 "reason": "batch_failed" if item_id in failed_ids else "call_limit"}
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
                "importance_mode": importance_mode,
                "run_id": run_id,
            },
        }
        updated[status].append(revised)
        audit["decisions"].append(
            {"article_id": item_id, "verdict": verdict, "reason": reason}
        )
        audit["passed"] += int(status == "passed")
        audit["dropped"] += int(status == "dropped")
        audit["uncertain_count"] += int(status == "review")

    audit["still_review"] = len(updated["review"])
    audit["duration_seconds"] = round(time.perf_counter() - started, 3)
    audit["processed_count"] = len(pending_decisions)
    audit["unprocessed_count"] = len(candidates) - len(pending_decisions)
    audit["not_attempted_count"] = audit["unprocessed_count"] - len(failed_ids)
    audit["status"] = "completed"
    if audit["unprocessed_count"]:
        audit["status"] = "partial" if pending_decisions else "failed"
        audit["reason"] = "batch_validation_or_request_failed" if failed_ids else "call_limit"
    print(
        f"[IMPORTANCE] status={audit['status']} passed={audit['passed']} "
        f"dropped={audit['dropped']} uncertain={audit['uncertain_count']} "
        f"unprocessed={audit['unprocessed_count']} calls={audit['api_calls']}",
        flush=True,
    )
    return updated, audit


def verify_uncertain(results, *, run_id=None):
    """Resolve only uncertain embedding decisions; leave valid uncertainty intact."""
    original = list(results.get("review") or [])
    return classify_articles(
        original,
        run_id=run_id,
        importance_mode="embedding_verification",
        stage="news_importance_validation",
        initial_results={
            "passed": results.get("passed") or [],
            "review": original,
            "dropped": results.get("dropped") or [],
        },
    )
