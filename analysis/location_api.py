"""Dedicated xAI Responses client for location inference and role review."""

import json
import os
import re
import time
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv
from openai import APIConnectionError, OpenAIError

from analysis.geocoder import countries

BASE_DIR = Path(__file__).resolve().parents[1]
load_dotenv(BASE_DIR / ".env")
BASE_URL = "https://api.x.ai/v1"
# Standard input, cached input, output in USD per million tokens.
RATES = {
    "grok-4.7": (2.00, 0.50, 6.00),
    "grok-4.3": (1.25, 0.20, 2.50),
}
PROMPT = (BASE_DIR / "prompts/location_extraction.txt").read_text(encoding="utf-8")
TYPES = ("city", "region", "country", "global", "unknown")
PLACE_FIELDS = ("location_name", "city", "region", "country", "country_code")
STRING = {"type": "string"}
CLIENT_ERRORS = (OpenAIError, OSError, RuntimeError, ValueError, TypeError)


def inference_config():
    """Use the same model identity for audits, cache keys and replay checks."""
    model = os.getenv("LOCATION_GROK_MODEL", "").strip() or "grok-4.7"
    if model not in RATES:
        raise ValueError("LOCATION_GROK_MODEL must be grok-4.7 or grok-4.3")
    return {
        "provider": "xai",
        "model": model,
        "tier": "default",
        "reasoning_effort": "none" if model == "grok-4.3" else "medium",
    }


def get_client():
    from openai import OpenAI

    api_key = os.getenv("XAI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("XAI_API_KEY is not configured.")
    return OpenAI(api_key=api_key, base_url=BASE_URL, timeout=90.0, max_retries=0)


def record(**fields):
    return {
        "type": "object",
        "properties": fields,
        "required": list(fields),
        "additionalProperties": False,
    }


RESULT = record(
    event_id=STRING,
    location_type={**STRING, "enum": list(TYPES)},
    location_name=STRING,
    city=STRING,
    region=STRING,
    country=STRING,
    country_code=STRING,
    confidence={"type": "number", "minimum": 0, "maximum": 1},
    evidence=STRING,
    reason=STRING,
)
SCHEMA = record(results={"type": "array", "items": RESULT})


def endpoint(api=None):
    # Never log URL credentials, query parameters or headers.
    base = getattr(api, "base_url", None) or BASE_URL
    url = urlsplit(str(base))
    if not url.hostname:
        return "/v1/responses"
    port = f":{url.port}" if url.port else ""
    return safe(f"{url.scheme}://{url.hostname}{port}{url.path.rstrip('/')}/responses")


def safe(value):
    if value is None:
        return None
    value = str(value)
    for name in ("XAI_API_KEY", "OPENAI_API_KEY", "GEONAMES_USERNAME"):
        secret = os.getenv(name)
        if secret:
            value = value.replace(secret, "[redacted]")
    value = re.sub(r"(?i)\b(?:sk|xai)-[\w*-]+|\bbearer\s+\S+", "[redacted]", value)
    value = re.sub(
        r"""(?ix)(?:authorization|api[_-]?key|access[_-]?token|token|username)
                   ["']?\s*[:=]\s*["']?[^\s,"']+""",
        "[redacted]",
        value,
    )
    return " ".join(value.split())[:500]


def error_details(exc):
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        body = body.get("error", body)
    if not isinstance(body, dict):
        body = {}
    status = getattr(exc, "status_code", None)
    message = body.get("message") or str(exc)
    if status in (401, 403):
        message = "Check API credentials, project permissions and model access."
    return {
        "http_status": status,
        "error": type(exc).__name__,
        "error_message": safe(message),
        "error_code": safe(body.get("code") or getattr(exc, "code", None)),
        "param": safe(body.get("param") or getattr(exc, "param", None)),
        "request_id": safe(getattr(exc, "request_id", None)),
    }


def cost(usage, counts):
    ticks = getattr(usage, "cost_in_usd_ticks", None)
    if type(ticks) in (int, float) and 0 <= ticks < float("inf"):
        return ticks / 1e10
    # Only estimate from token counts if the response omits the charge.
    input_rate, cache_rate, output_rate = RATES[counts["model"]]
    inputs = counts["input_tokens"]
    cached = (
        getattr(getattr(usage, "input_tokens_details", None), "cached_tokens", 0) or 0
    )
    price = (
        (inputs - cached) * input_rate
        + cached * cache_rate
        + counts["output_tokens"] * output_rate
    )
    return price * (2 if inputs >= 200_000 else 1) / 1e6


def request(
    api, data, size, attempt, *, prompt=PROMPT, schema=SCHEMA, name="event_locations"
):
    """Exactly one SDK call. No SQLite or shared counters in worker threads."""
    start = time.monotonic()
    log = {
        **inference_config(),
        "endpoint": endpoint(api),
        "batch_size": size,
        "retry": attempt,
        "http_status": None,
        "request_id": None,
        "error": None,
        "error_code": None,
        "error_message": None,
        "param": None,
        "input_tokens": 0,
        "output_tokens": 0,
        "success_events": 0,
        "failed_events": size,
    }
    result = None
    usage = None
    try:
        response = api.responses.create(
            model=log["model"],
            store=False,
            reasoning={"effort": log["reasoning_effort"]},
            max_output_tokens=max(1024, size * 384),
            instructions=prompt,
            input=json.dumps(data, ensure_ascii=False),
            text={
                "format": {
                    "type": "json_schema",
                    "name": name,
                    "strict": True,
                    "schema": schema,
                }
            },
        )
        log.update(
            http_status=200, request_id=safe(getattr(response, "_request_id", None))
        )
        usage = getattr(response, "usage", None)
        for field in ("input_tokens", "output_tokens"):
            log[field] = getattr(usage, field, 0) or 0
        if getattr(response, "status", "completed") != "completed":
            detail = getattr(
                getattr(response, "incomplete_details", None), "reason", None
            )
            raise ValueError(f"incomplete response ({detail})")
        result = json.loads(getattr(response, "output_text", "") or "")
        if not isinstance(result, dict):
            raise TypeError("expected JSON object")
    except (ValueError, TypeError) as exc:
        result = None
        log.update(error="invalid_response", error_message=safe(exc))
    except Exception as exc:  # noqa: BLE001 - classify SDK errors at the transport boundary
        log.update(error_details(exc))
        status = log["http_status"]
        if log["error_code"] == "insufficient_quota":
            log["block"] = "insufficient_quota"
        elif status in (401, 403):
            log["block"] = (
                "authentication_failed" if status == 401 else "permission_denied"
            )
        elif (
            status in (408, 429)
            or (status and 500 <= status < 600)
            or isinstance(exc, (APIConnectionError, TimeoutError, ConnectionError))
        ):
            log["transient"] = True
            headers = getattr(getattr(exc, "response", None), "headers", {})
            delay = headers.get("retry-after", "")
            if str(delay).isdigit():
                log["retry_after"] = int(delay)
        else:
            log["block"] = "bad_request" if status == 400 else "api_failure"
    log.update(
        duration_seconds=round(time.monotonic() - start, 3),
        estimated_cost_usd=cost(usage, log),
    )
    return result, log


def record_call(log, stats):
    stats["llm_api_calls"] += 1
    stats["llm_retries"] += int(log["retry"] > 0)
    stats["llm_errors"] += int(bool(log["error"]))
    for field in ("input_tokens", "output_tokens"):
        stats[field] += log[field]
    stats["estimated_cost_usd"] += log["estimated_cost_usd"]
    print("[LOCATION LLM] " + json.dumps(log, ensure_ascii=False))


@dataclass
class Item:
    event: dict
    audit: dict
    data: dict
    digest: str
    row: dict | None = None


def recovery_request(data):
    """Select a source sentence by index so recovery cannot paraphrase a quote."""
    excerpts = {}
    for obj in [data, data["article"], *data["other_articles"]]:
        for field in ("title", "summary", "incipit", "lead", "body", "content"):
            for sentence in re.split(
                r"(?<=[.!?])(?<!\b[A-Z]\.)\s+|\n+", obj.get(field) or ""
            ):
                if sentence.strip():
                    excerpts[sentence.strip()] = None
    sources = {str(i): sentence for i, sentence in enumerate(excerpts)}
    event = {
        k: data[k]
        for k in ("event_id", "location_candidates", "verified_venues", "entities")
    }
    event["sources"] = sources
    event["gazetteer"] = data.get("gazetteer", {})
    # A region without a single supported country cannot produce a map point.
    # Constrain the retry without invalidating previously verified batch responses.
    fields = dict(RESULT["properties"])
    del fields["location_type"]
    fields["evidence"] = {**STRING, "enum": ["", *sources]}
    located = record(
        location_type={**STRING, "enum": ["city", "region", "country"]},
        **dict(
            fields,
            country={**STRING, "minLength": 1},
            country_code={**STRING, "enum": sorted(countries())},
        ),
    )
    unlocated = record(
        location_type={**STRING, "enum": ["unknown", "global"]},
        **(fields | {k: {**STRING, "enum": [""]} for k in PLACE_FIELDS}),
    )
    schema = record(results={"type": "array", "items": {"anyOf": [located, unlocated]}})
    prompt = PROMPT + (
        "\nSingle-event recovery. For evidence, select the string key of ONE supplied source "
        "sentence instead of copying its text. The server will insert that sentence verbatim. "
        "Only use a sentence that explicitly locates the event. A region must be an "
        "administrative subdivision of one country. For a sea, a cross-border region "
        "or a multinational jurisdiction without a single supported country, return "
        "unknown with empty place fields and empty evidence. Never guess a country."
    )
    return event, schema, prompt


def accept_rows(result, batch, validate, log):
    rows = {}
    if (
        result is not None
        and result.keys() == {"results"}
        and isinstance(result["results"], list)
    ):
        for row in result["results"]:
            if isinstance(row, dict) and isinstance(row.get("event_id"), str):
                token = row["event_id"]
                rows[token] = None if token in rows else row
    missing = []
    for item in batch:
        token = item.data["event_id"]
        try:
            if token not in rows:
                raise ValueError("missing_result")
            if rows[token] is None:
                raise ValueError("duplicate_result")
            item.row = validate(rows[token], token, item.data)
        except ValueError as exc:
            item.audit["validation_error"] = safe(exc)
            if str(exc) == "invalid_country":
                item.audit.setdefault("country_validation_errors", []).append(
                    {
                        "call": log["call"],
                        **{
                            k: safe(rows[token][k])[:80]
                            for k in ("location_type", "country", "country_code")
                        },
                    }
                )
            missing.append(item)
        else:
            item.audit.pop("validation_error", None)
            item.audit.pop("llm_error", None)
    log.update(success_events=len(batch) - len(missing), failed_events=len(missing))
    if missing and not log["error"]:
        log.update(
            error="invalid_response", error_message=missing[0].audit["validation_error"]
        )
    return missing


def run_batches(items, stats, validate, calls):
    """Probe once, then issue bounded windows. Only the coordinator spends the budget."""
    if not items:
        return
    size = max(1, min(20, int(os.getenv("LOCATION_LLM_BATCH_SIZE", "5"))))
    workers = max(1, min(4, int(os.getenv("LOCATION_LLM_WORKERS", "2"))))
    limit = max(0, int(os.getenv("LOCATION_LLM_LIMIT", "40")))
    retries = max(0, min(3, int(os.getenv("LOCATION_LLM_RETRIES", "1"))))
    queue = deque(
        ([item], 0, True)
        for item in items
        if item.audit.get("previous_validation_error")
    )
    regular = [
        item for item in items if not item.audit.get("previous_validation_error")
    ]
    queue.extend(
        (regular[i : i + size], 0, False) for i in range(0, len(regular), size)
    )
    blocked = None
    if limit:
        try:
            api = get_client()
        except CLIENT_ERRORS as exc:
            blocked = "client_configuration_error"
            detail = error_details(exc)
            print("[LOCATION LLM] " + json.dumps(detail))
            for item in items:
                item.audit["client_error"] = detail
                item.audit["failure_reason"] = blocked
    failures = Counter()
    delay = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        while queue and not blocked and stats["llm_api_calls"] < limit:
            if delay:
                time.sleep(delay)
                delay = 0
            window = 1 if not calls or failures else workers
            jobs = []
            for _ in range(min(window, len(queue), limit - stats["llm_api_calls"])):
                batch, attempt, recovery = queue.popleft()
                data = {"events": [item.data for item in batch]}
                prompt = PROMPT
                schema = SCHEMA
                sources = None
                if recovery:
                    event, schema, prompt = recovery_request(batch[0].data)
                    data = {"events": [event]}
                    sources = event["sources"]
                    stats["llm_recovery_calls"] += 1
                job = pool.submit(
                    request,
                    api,
                    data,
                    len(batch),
                    attempt,
                    prompt=prompt,
                    schema=schema,
                )
                jobs.append((job, batch, attempt, sources))
            for job, batch, attempt, sources in jobs:
                result, log = job.result()
                if sources is not None:
                    log["recovery"] = "source_selection"
                    if result and isinstance(result.get("results"), list):
                        for row in result["results"]:
                            if isinstance(row, dict) and isinstance(
                                row.get("evidence"), str
                            ):
                                row["evidence"] = sources.get(
                                    row["evidence"], row["evidence"]
                                )
                calls.append(log)
                log["call"] = len(calls)
                for item in batch:
                    item.audit.setdefault("llm_calls", []).append(log["call"])
                missing = batch
                if not log["error"] or log["error"] == "invalid_response":
                    missing = accept_rows(result, batch, validate, log)
                record_call(log, stats)
                if not missing:
                    failures.clear()
                    continue
                signature = (
                    log["http_status"],
                    log["error_code"] or log["error"],
                    log["param"],
                )
                if log["success_events"]:
                    failures.clear()
                else:
                    failures[signature] += 1
                if log.get("block"):
                    blocked = log["block"]
                elif failures[signature] >= 3:
                    blocked = "repeated_request_error"
                for item in missing:
                    item.audit.update(
                        llm_error=log["error"],
                        failure_reason=log.get("block")
                        or (
                            "invalid_response"
                            if log["error"] == "invalid_response"
                            else "api_failure"
                        ),
                    )
                if not blocked and attempt < retries:
                    if log.get("transient"):
                        delay = max(delay, 2**attempt, log.get("retry_after", 0))
                        queue.appendleft((missing, attempt + 1, sources is not None))
                    elif log["error"] == "invalid_response" and sources is None:
                        for item in reversed(missing):
                            queue.appendleft(([item], attempt + 1, True))
    for item in items:
        if item.row is not None:
            item.audit.pop("failure_reason", None)
        elif blocked:
            item.audit.setdefault("failure_reason", "circuit_open")
            item.audit["circuit_reason"] = blocked
        elif "failure_reason" not in item.audit:
            item.audit["failure_reason"] = "api_call_limit" if limit else "llm_disabled"
