"""Search for event-specific equity evidence after the last cluster merge."""

import hashlib
import json
import os
import re
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from openai import OpenAI
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from collectors import news
from pipeline.run_context import RunContext, atomic_write_json, utc_now

try:
    PROMPT = (Path(__file__).resolve().parents[1] / "prompts/stock_extraction.txt").read_text(
        encoding="utf8"
    )
except OSError:
    PROMPT = ""
VERSION = "5"
POLICY_VERSION = "1"
MODEL = "gpt-6-luna"
REASONING_EFFORT = "medium"
WEB_SEARCH_TOOL = {"type": "web_search"}
LOCAL_PROMPT_ADDENDUM = (
    "LOCAL MODE: Do not use web search or make claims not supported by "
    "the supplied event articles. event_urls must be exact URLs from those "
    "articles. Return an empty candidates list when the supplied evidence "
    "does not directly support a public company being affected."
)
WEB_SEARCH_COST_USD = 0.01
INPUT_COST_PER_MILLION_USD = 0.05
CACHED_INPUT_COST_PER_MILLION_USD = 0.005
INPUT_CACHE_WRITE_COST_PER_MILLION_USD = 0.0625
OUTPUT_COST_PER_MILLION_USD = 0.25
RELATIONS = Literal["DIRECT", "SUPPLIER", "CUSTOMER", "COMPETITOR", "INDUSTRY", "INDIRECT"]

@dataclass(frozen=True)
class Market:
    country: str
    currency: str
    suffix: str


MARKETS = {
    "NASDAQ": Market("US", "USD", ""),
    "NYSE": Market("US", "USD", ""),
    "KOSPI": Market("KR", "KRW", ".KS"),
    "KOSDAQ": Market("KR", "KRW", ".KQ"),
    "TSE": Market("JP", "JPY", ".T"),
    "JPX": Market("JP", "JPY", ".T"),
    "SSE": Market("CN", "CNY", ".SS"),
    "SZSE": Market("CN", "CNY", ".SZ"),
    "LSE": Market("GB", "GBP", ".L"),
    "XETRA": Market("DE", "EUR", ".DE"),
    "FWB": Market("DE", "EUR", ".F"),
    "EURONEXT PARIS": Market("FR", "EUR", ".PA"),
    "EURONEXT AMSTERDAM": Market("NL", "EUR", ".AS"),
    "SIX": Market("CH", "CHF", ".SW"),
}


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Candidate(Strict):
    company_name: str = Field(min_length=1)
    ticker: str = Field(min_length=1)
    exchange: str = Field(min_length=1)
    country_code: str = Field(min_length=1)
    relationship_type: RELATIONS
    relevance_grade: Literal["A", "B", "C"] = "C"
    impact_direction: Literal["positive", "negative", "mixed", "uncertain"] = "uncertain"
    confidence: float = Field(default=0.5, ge=0, le=1)
    relevance_score: float = Field(ge=0, le=1)
    reason: str = Field(min_length=1)
    evidence_urls: list[str] = Field(default_factory=list)
    event_urls: list[str]


class SearchRow(Strict):
    event_id: str
    candidates: list[Candidate]


class SearchBatch(Strict):
    results: list[SearchRow]


SCHEMA = SearchBatch.model_json_schema()
for _schema_name in ("Candidate", "SearchRow", "SearchBatch"):
    _schema = SCHEMA.get("$defs", {}).get(_schema_name)
    if _schema and isinstance(_schema.get("properties"), dict):
        _schema["required"] = list(_schema["properties"])
        for _property in _schema["properties"].values():
            _property.pop("default", None)


class LocalGpuOutOfMemory(RuntimeError):
    pass


class Stock(Strict):
    company_name: str
    ticker: str
    exchange: str
    country_code: str
    currency: str
    yahoo_ticker: str
    relationship_type: RELATIONS
    relevance_grade: Literal["A", "B", "C"] = "C"
    impact_direction: Literal["positive", "negative", "mixed", "uncertain"] = "uncertain"
    confidence: float = Field(default=0.5, ge=0, le=1)
    relevance_score: float = Field(ge=0, le=1)
    reason: str
    selection_reason: str = ""
    evidence_urls: list[str]
    verification_status: Literal["VERIFIED", "UNVERIFIED"]


class Result(Strict):
    run_id: str
    event_id: str
    related_stocks: list[Stock]


@dataclass(frozen=True)
class Settings:
    enabled: bool = True
    batch_size: int = 3
    workers: int = 2
    limit: int = 80
    retries: int = 1
    ttl_hours: int = 24
    model_provider: str = "luna"
    web_search: bool = True
    min_stocks: int = 3
    target_stocks: int = 5
    max_stocks: int = 10

    @classmethod
    def load(cls):
        def number(key, default, minimum, maximum):
            return min(maximum, max(minimum, int(os.getenv("GEOPULSE_STOCK_" + key, default))))

        provider = os.getenv("GEOPULSE_STOCK_MODEL", "luna").strip().lower()
        if provider not in {"qwen", "luna"}:
            raise ValueError("GEOPULSE_STOCK_MODEL must be qwen or luna")
        settings = cls(
            os.getenv("GEOPULSE_STOCK_EXTRACTION", "1").strip().lower()
            in ("1", "true", "yes", "on"),
            number("BATCH_SIZE", 3, 1, 8),
            number("WORKERS", 2, 1, 4),
            number("MAX_CALLS", 80, 0, 1000),
            number("RETRIES", 1, 0, 2),
            number("TTL_HOURS", 24, 0, 168),
            provider,
            os.getenv("GEOPULSE_STOCK_WEB_SEARCH", "1").strip().lower() in ("1", "true", "yes", "on"),
            number("MIN_STOCKS", 3, 0, 10),
            number("TARGET_STOCKS", 5, 1, 10),
            number("MAX_STOCKS", 10, 1, 10),
        )
        if not (settings.min_stocks <= settings.target_stocks <= settings.max_stocks):
            raise ValueError("Stock counts must satisfy minimum <= target <= maximum")
        return settings


def _client():
    api_key = os.getenv("OPENAI_API_KEY", "").strip()
    if not api_key:
        return None
    return OpenAI(api_key=api_key, timeout=120.0, max_retries=0)


def _integer_env(name, default, minimum, maximum):
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        value = default
    return min(maximum, max(minimum, value))


def contexts(events, links):
    by_id = {e["event_id"]: e for e in events}
    if len(by_id) != len(events) or not all(by_id):
        raise ValueError("Invalid event IDs")
    nearby = defaultdict(list)
    for link in links:
        if (
            link.get("event_level_verified") is not True
            or link.get("verification_level") != "event_level"
            or link.get("relation") != "RELATED_EVENT"
        ):
            continue
        a, b = link["event_a_id"], link["event_b_id"]
        if a == b or a not in by_id or b not in by_id:
            continue
        for current, other in ((a, b), (b, a)):
            nearby[current].append(
                {
                    k: link.get(k)
                    for k in (
                        "event_a_id",
                        "event_b_id",
                        "relationship_type",
                        "direction",
                        "reason",
                    )
                }
                | {
                    "title": by_id[other]["title"],
                    "summary": by_id[other].get("summary"),
                }
            )
    for e in events:
        article_rows = []
        for a in e["articles"]:
            article_rows.append(
                {
                    k: a.get(k)
                    for k in (
                        "uuid",
                        "title",
                        "published_at",
                        "publisher",
                        "original_url",
                        "incipit",
                    )
                }
                | {"body": str(a.get("body") or "")[:4000]}
            )
        yield {
            k: e.get(k)
            for k in (
                "event_id",
                "title",
                "summary",
                "occurred_at",
                "first_published_at",
                "last_published_at",
                "primary_location",
            )
        } | {
            "articles": article_rows,
            "entities": [
                {"name": r["name"], "label": r["label"]}
                for r in e.get("entities", [])
                if r.get("salience", "core") == "core"
            ],
            "verified_related_events": nearby[e["event_id"]],
        }


def normalized(url):
    try:
        parts = urlsplit(url)
        if (
            parts.scheme not in ("http", "https")
            or not parts.hostname
            or "." not in parts.hostname
            or parts.username is not None
            or parts.password is not None
            or re.search(r"[\s\\]", url)
        ):
            return ""
        return news.normalize_url(url)
    except (ValueError, AttributeError, TypeError):
        return ""


def to_stock(c):
    """Convert GPT's selected company directly; do not independently vet its listing."""
    exchange = c.exchange.strip().upper()
    market = MARKETS.get(exchange)
    ticker = c.ticker.strip()
    if market and market.country == "US":
        ticker = ticker.replace("-", ".")
    yahoo_ticker = ticker.replace(".", "-") + market.suffix if market else ticker
    reason = c.reason.strip()
    return Stock(
        company_name=c.company_name.strip(),
        ticker=ticker,
        exchange=exchange,
        country_code=market.country if market else c.country_code.strip().upper(),
        currency=market.currency if market else "UNKNOWN",
        yahoo_ticker=yahoo_ticker,
        relationship_type=c.relationship_type,
        relevance_grade=c.relevance_grade,
        impact_direction=c.impact_direction,
        confidence=c.confidence,
        relevance_score=c.relevance_score,
        reason=reason,
        selection_reason=reason,
        evidence_urls=sorted({normalized(url) for url in c.evidence_urls if normalized(url)}
                             | {normalized(url) for url in c.event_urls if normalized(url)}),
        # This status is deliberately not VERIFIED: listing research is no longer
        # independently checked by GeoPulse after GPT selects the candidate.
        verification_status="UNVERIFIED",
    )


def select(row, citations=None):
    """Keep GPT-selected candidates and collapse duplicate exchange/ticker pairs."""
    selected = {}
    excluded = []

    def priority(p):
        return (
            p.relationship_type == "DIRECT",
            p.relevance_score,
        )

    for c in row.candidates:
        stock = to_stock(c)
        if citations:
            stock.evidence_urls = sorted(set(stock.evidence_urls) | {
                normalized(url) for url in citations if normalized(url)
            })
        key = stock.exchange, stock.ticker
        if key in selected:
            old = selected[key]
            if priority(old) > priority(stock):
                old, stock = stock, old
            excluded.append({"candidate": old.model_dump(), "reason": "duplicate listing"})
        selected[key] = stock
    return sorted(
        selected.values(),
        key=lambda p: (p.relationship_type == "DIRECT", priority(p)),
        reverse=True,
    ), excluded


def request(batch, client, *, model=MODEL, web_search=True, expansion=False):
    prompt = (
        PROMPT
        + "\nMarkets (exchange: country): "
        + json.dumps({k: v.country for k, v in MARKETS.items()})
        + "\nEvents:\n"
        + json.dumps(batch, ensure_ascii=False)
    )
    if expansion:
        prompt += "\nEXPANSION PASS: Actively find additional supported listed companies until the event approaches its target count. Search suppliers, customers, competitors, industry participants, commodities, macroeconomic transmission and global markets. Do not repeat candidates already found."
    options = {}
    if web_search:
        options = {"tools": [WEB_SEARCH_TOOL], "tool_choice": "required", "max_tool_calls": 12}
    response = client.responses.create(
        model=model,
        reasoning={"effort": REASONING_EFFORT},
        **options,
        max_output_tokens=max(4096, 2048 * len(batch)),
        store=False,
        input=prompt,
        text={
            "format": {
                "type": "json_schema",
                "name": "event_stocks",
                "strict": True,
                "schema": SCHEMA,
            }
        },
    )
    if isinstance(response, dict):
        return response
    if hasattr(response, "model_dump"):
        return response.model_dump(mode="json")
    raise TypeError("Invalid OpenAI Responses API response")


def local_request(batch, client):
    from analysis.local_llm import model_id

    local_prompt = (
        PROMPT
        + "\n"
        + LOCAL_PROMPT_ADDENDUM
        + "\nMarkets (exchange: country): "
        + json.dumps({k: v.country for k, v in MARKETS.items()})
        + "\nEvents:\n"
        + json.dumps(batch, ensure_ascii=False)
    )
    response = client.responses.create(
        model=model_id(),
        reasoning={"effort": os.getenv("GEOPULSE_STOCK_LOCAL_REASONING", "none")},
        max_output_tokens=max(4096, 2048 * len(batch)),
        store=False,
        instructions="Use only the supplied event evidence. Do not browse.",
        input=local_prompt,
        text={
            "format": {
                "type": "json_schema",
                "name": "event_stocks",
                "strict": True,
                "schema": SCHEMA,
            }
        },
    )
    text = getattr(response, "output_text", "")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("local stock model returned empty output")
    usage = getattr(response, "usage", None)
    payload = {
        "status": "completed",
        "output_text": text,
        "output": [
            {
                "type": "message",
                "content": [{"type": "output_text", "text": text}],
            }
        ],
        "usage": {
            "input_tokens": getattr(usage, "input_tokens", 0) or 0,
            "output_tokens": getattr(usage, "output_tokens", 0) or 0,
            "input_tokens_details": {
                "cached_tokens": getattr(
                    getattr(usage, "input_tokens_details", None),
                    "cached_tokens",
                    0,
                )
                or 0
            },
        },
        "_geopulse_provider": getattr(response, "geopulse_provider", "local_vllm"),
        "_geopulse_model": getattr(response, "geopulse_model", model_id()),
        "_geopulse_fallback_reason": getattr(
            response, "geopulse_fallback_reason", None
        ),
    }
    return payload


def request_with_local_fallback(
    batch,
    local_client,
    cloud_client,
    *,
    allow_cloud_fallback,
):
    try:
        return local_request(batch, local_client)
    except Exception as local_error:
        if _is_local_gpu_oom(local_error):
            raise LocalGpuOutOfMemory() from None
        if cloud_client is None or not allow_cloud_fallback:
            raise
        payload = request(batch, cloud_client)
        payload["_geopulse_provider"] = "openai_fallback"
        payload["_geopulse_model"] = MODEL
        payload["_geopulse_fallback_reason"] = type(local_error).__name__
        payload["_geopulse_calls"] = 2
        return payload


def _is_local_gpu_oom(error):
    from preprocessing import local_model_runtime

    if local_model_runtime.is_cuda_oom(error):
        return True
    text = str(getattr(error, "body", error)).casefold()
    return any(
        marker in text
        for marker in (
            "out of memory",
            "cuda oom",
            "gpu memory exhausted",
            "no available memory for cache blocks",
        )
    )


def decode(payload, expected):
    if payload.get("status") != "completed":
        raise ValueError("incomplete")
    parsed = json.loads(news._response_text(payload))
    if (
        not isinstance(parsed, dict)
        or set(parsed) != {"results"}
        or not isinstance(parsed["results"], list)
    ):
        raise ValueError("bad batch")
    sources = {normalized(u) for u in news._response_citation_urls(payload)} - {""}
    rows = defaultdict(list)
    for item in parsed["results"]:
        if (
            isinstance(item, dict)
            and isinstance(item.get("event_id"), str)
            and item["event_id"] in expected
        ):
            rows[item["event_id"]].append(item)
    return rows, sources


def cache_path(directory, context, settings=None, *, expansion=False):
    from analysis import local_llm
    settings = settings or Settings.load()
    local_mode = settings.model_provider == "qwen" and _local_stock_enabled()
    selected_model = local_llm.model_id() if local_mode else MODEL
    key = json.dumps(
        [
            VERSION,
            POLICY_VERSION,
            PROMPT,
            SCHEMA,
            "local_vllm" if local_mode else "openai_responses",
            settings.model_provider,
            selected_model,
            (
                os.getenv("GEOPULSE_STOCK_LOCAL_REASONING", "none")
                if local_mode
                else REASONING_EFFORT
            ),
            LOCAL_PROMPT_ADDENDUM if local_mode else WEB_SEARCH_TOOL,
            settings.web_search,
            settings.min_stocks,
            settings.target_stocks,
            settings.max_stocks,
            "expansion" if expansion else "initial",
            sorted(MARKETS),
            context,
        ],
        sort_keys=True,
        ensure_ascii=False,
    )
    return directory / (hashlib.sha256(key.encode()).hexdigest() + ".json")


def restore(path, key, ttl):
    if not ttl or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf8"))
        age = datetime.now(UTC) - datetime.fromisoformat(data["searched_at"])
        row = SearchRow.model_validate(data["row"])
        if (
            set(data) == {"row", "sources", "searched_at"}
            and row.event_id == key
            and 0 <= age.total_seconds() < 3600 * ttl
            and isinstance(data["sources"], list)
            and all(isinstance(u, str) and normalized(u) == u for u in data["sources"])
        ):
            return data
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _usage(payload):
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        usage = {}
    input_tokens = usage.get("input_tokens")
    output_tokens = usage.get("output_tokens")
    input_tokens = input_tokens if type(input_tokens) is int and input_tokens >= 0 else 0
    output_tokens = output_tokens if type(output_tokens) is int and output_tokens >= 0 else 0
    input_details = usage.get("input_tokens_details")
    input_details = input_details if isinstance(input_details, dict) else {}
    cached_tokens = input_details.get("cached_tokens")
    cache_write_tokens = input_details.get("cache_write_tokens")
    cached_tokens = cached_tokens if type(cached_tokens) is int and cached_tokens >= 0 else 0
    cache_write_tokens = (
        cache_write_tokens
        if type(cache_write_tokens) is int and cache_write_tokens >= 0
        else 0
    )
    cached_tokens = min(cached_tokens, input_tokens)
    cache_write_tokens = min(cache_write_tokens, input_tokens - cached_tokens)
    uncached_tokens = input_tokens - cached_tokens - cache_write_tokens
    search_calls = sum(
        item.get("type") == "web_search_call"
        and item.get("status") == "completed"
        and isinstance(item.get("action"), dict)
        and item["action"].get("type") == "search"
        for item in payload.get("output", [])
        if isinstance(item, dict)
    )
    provider = payload.get("_geopulse_provider")
    estimate = 0.0 if provider == "local_vllm" else (
        uncached_tokens * INPUT_COST_PER_MILLION_USD
        + cached_tokens * CACHED_INPUT_COST_PER_MILLION_USD
        + cache_write_tokens * INPUT_CACHE_WRITE_COST_PER_MILLION_USD
        + output_tokens * OUTPUT_COST_PER_MILLION_USD
    ) / 1_000_000 + search_calls * WEB_SEARCH_COST_USD
    output_details = usage.get("output_tokens_details")
    output_details = output_details if isinstance(output_details, dict) else {}
    reasoning_tokens = output_details.get("reasoning_tokens")
    if type(reasoning_tokens) is not int or reasoning_tokens < 0:
        reasoning_tokens = 0
    return {
        "input_tokens": input_tokens,
        "cached_input_tokens": cached_tokens,
        "cache_write_tokens": cache_write_tokens,
        "output_tokens": output_tokens,
        "reasoning_tokens": reasoning_tokens,
        "web_search_calls": search_calls,
        "estimated_cost_usd": estimate,
        "cost_basis": (
            "local_inference_no_provider_charge"
            if provider == "local_vllm"
            else "estimated_openai_tokens_and_web_search"
        ),
    }


def _local_stock_enabled():
    from analysis import local_llm
    return (
        local_llm.configured()
        and os.getenv("GEOPULSE_STOCK_LOCAL_LLM", "1").strip().lower()
        not in {"0", "false", "no", "off"}
    )


def _filter_local_rows(rows, contexts_by_id):
    rejected = 0
    for event_id, matches in rows.items():
        context = contexts_by_id.get(event_id, {})
        allowed = {
            normalized(article.get("original_url") or "")
            for article in context.get("articles", [])
        } - {""}
        for row in matches:
            candidates = []
            for candidate in row.get("candidates", []):
                urls = candidate.get("event_urls")
                normalized_urls = (
                    [normalized(url) for url in urls]
                    if isinstance(urls, list)
                    else []
                )
                if (
                    normalized_urls
                    and all(normalized_urls)
                    and set(normalized_urls).issubset(allowed)
                ):
                    candidate["event_urls"] = sorted(set(normalized_urls))
                    candidates.append(candidate)
                else:
                    rejected += 1
            row["candidates"] = candidates
    return rejected


def _mark_search_failure(record, failure):
    """Keep a successful first-pass row when an optional expansion pass fails."""
    if "row" in record:
        record["status"] = "analyzed"
        record["expansion_failure"] = failure
        record.pop("failure", None)
    else:
        record.update(status="failed", failure=failure)


def _search(inputs, audit, settings, cache, calls, client_factory=None, *, expansion=False):
    pending = {}
    paths = {}
    for context in inputs:
        key = context["event_id"]
        path = paths[key] = cache_path(cache, context, settings, expansion=expansion)
        hit = restore(path, key, settings.ttl_hours)
        if hit:
            audit[key].update(hit, status="cached")
        else:
            pending[key] = context
    if not pending:
        return
    local_mode = settings.model_provider == "qwen" and _local_stock_enabled()
    try:
        if local_mode:
            from analysis.local_llm import LocalResponsesClient
            client = (client_factory or (
                lambda: LocalResponsesClient(
                    timeout=_integer_env("GEOPULSE_STOCK_LOCAL_TIMEOUT_SECONDS", 120, 10, 600),
                    allow_cloud_fallback=False,
                )
            ))()
            cloud_client = None
            fallback_enabled = os.getenv(
                "GEOPULSE_STOCK_CLOUD_FALLBACK", "1"
            ).strip().lower() not in {"0", "false", "no", "off"}
            if fallback_enabled and os.getenv("OPENAI_API_KEY", "").strip():
                cloud_client = _client()
        else:
            if settings.model_provider == "qwen":
                for key in pending:
                    _mark_search_failure(audit[key], "local_qwen_unavailable")
                return
            if not os.getenv("OPENAI_API_KEY", "").strip():
                for key in pending:
                    _mark_search_failure(audit[key], "missing_credentials")
                return
            client = (client_factory or _client)()
            cloud_client = None
    except Exception as exc:  # noqa: BLE001 - keep provider details out of the audit
        for key in pending:
            _mark_search_failure(audit[key], type(exc).__name__)
        return
    if client is None:
        for key in pending:
            _mark_search_failure(audit[key], "client_unavailable")
        return
    retry_after = 0
    worker_count = 1 if local_mode else settings.workers
    batch_size = settings.batch_size
    max_local_batch_size = (
        _integer_env("GEOPULSE_STOCK_LOCAL_MAX_BATCH_SIZE", 8, 1, 32)
        if local_mode
        else batch_size
    )
    batch_size = min(batch_size, max_local_batch_size)
    previous_items_per_second = None
    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        for attempt in range(settings.retries + 1):
            if not pending:
                break
            if attempt and len(calls) < settings.limit:
                time.sleep(max(2 ** (attempt - 1), retry_after))
            retry_after = 0
            keys = list(pending)
            batches = [
                keys[i : i + batch_size] for i in range(0, len(keys), batch_size)
            ]
            for group in batches[max(0, settings.limit - len(calls)) :]:
                for key in group:
                    _mark_search_failure(audit[key], "call_limit")
                    del pending[key]
            batches = batches[: max(0, settings.limit - len(calls))]
            stop_reason = None
            for offset in range(0, len(batches), worker_count):
                if len(calls) >= settings.limit:
                    for remaining_group in batches[offset:]:
                        for key in remaining_group:
                            _mark_search_failure(audit[key], "call_limit")
                            pending.pop(key, None)
                    break
                # Do not queue the entire run before we know if the key is valid.
                window = batches[offset : offset + worker_count]
                jobs = []
                for group in window:
                    group_contexts = [pending[k] for k in group]
                    if local_mode:
                        allow_fallback = (
                            cloud_client is not None
                            and len(calls) + 1 < settings.limit
                        )
                        jobs.append(
                            pool.submit(
                                request_with_local_fallback,
                                group_contexts,
                                client,
                                cloud_client,
                                allow_cloud_fallback=allow_fallback,
                            )
                        )
                    else:
                        jobs.append(pool.submit(
                            request, group_contexts, client, model=MODEL,
                            web_search=settings.web_search, expansion=expansion,
                        ))
                for group, job in zip(window, jobs):
                    provider = "local_vllm" if local_mode else "openai"
                    entry = {
                        "call_id": len(calls) + 1,
                        "provider": provider,
                        "model": (
                            os.getenv(
                                "GEOPULSE_LOCAL_LLM_MODEL",
                                "Qwen/Qwen3.5-27B-GPTQ-Int4",
                            )
                            if local_mode
                            else MODEL
                        ),
                        "reasoning_effort": (
                            os.getenv("GEOPULSE_STOCK_LOCAL_REASONING", "none")
                            if local_mode
                            else REASONING_EFFORT
                        ),
                        "web_search_enabled": settings.web_search and not local_mode,
                        "event_ids": group,
                        "batch_size": len(group),
                        "attempt": attempt + 1,
                        "input_tokens": 0,
                        "output_tokens": 0,
                        "estimated_cost_usd": None,
                    }
                    calls.append(entry)
                    print(
                        f"[API CALL] stock batch={entry['call_id']} "
                        f"provider={entry['provider']} events={len(group)} "
                        f"attempt={attempt + 1}"
                    )
                    retry = True
                    split_retry = False
                    rows = {}
                    sources = set()
                    entry_call_ids = [entry["call_id"]]
                    group_started = time.monotonic()
                    try:
                        payload = job.result()
                        fallback_used = payload.get("_geopulse_calls") == 2
                        usage_entry = entry
                        if fallback_used:
                            entry.update(
                                error="local_inference_failed",
                                fallback_reason=payload.get(
                                    "_geopulse_fallback_reason"
                                ),
                            )
                            fallback_entry = {
                                "call_id": len(calls) + 1,
                                "provider": "openai_fallback",
                                "model": payload.get("_geopulse_model", MODEL),
                                "reasoning_effort": REASONING_EFFORT,
                                "web_search_enabled": True,
                                "event_ids": group,
                                "attempt": attempt + 1,
                                "input_tokens": 0,
                                "output_tokens": 0,
                                "estimated_cost_usd": None,
                                "fallback_reason": payload.get(
                                    "_geopulse_fallback_reason"
                                ),
                            }
                            calls.append(fallback_entry)
                            entry_call_ids.append(fallback_entry["call_id"])
                            usage_entry = fallback_entry
                        usage_entry.update(_usage(payload))
                        rows, sources = decode(payload, group)
                        usage_entry["sources"] = sorted(sources)
                        if local_mode and not fallback_used:
                            usage_entry["unsupported_source_candidates"] = (
                                _filter_local_rows(
                                    rows,
                                    {k: pending[k] for k in group if k in pending},
                                )
                            )
                            usage_entry["web_search"] = False
                        else:
                            usage_entry["web_search"] = (
                                usage_entry["web_search_calls"] > 0
                            )
                        if (
                            settings.web_search and (not local_mode or fallback_used)
                            and not usage_entry["web_search"]
                        ):
                            rows = {}
                            usage_entry["error"] = "missing_web_search"
                        elif local_mode and not fallback_used:
                            from preprocessing import local_model_runtime
                            elapsed = max(time.monotonic() - group_started, 1e-9)
                            throughput = len(group) / elapsed
                            batch_size = local_model_runtime.next_batch_size(
                                len(group),
                                max_local_batch_size,
                                recent_items_per_second=throughput,
                                previous_items_per_second=previous_items_per_second,
                            )
                            previous_items_per_second = throughput
                    except Exception as exc:  # noqa: BLE001 - isolate provider and parsing failures
                        response = getattr(exc, "response", None)
                        code = getattr(exc, "status_code", None)
                        if code is None:
                            code = getattr(response, "status_code", None)
                        local_oom = isinstance(exc, LocalGpuOutOfMemory)
                        entry.update(
                            error="local_gpu_oom" if local_oom else type(exc).__name__,
                            http_status=code,
                        )
                        retry = (
                            not local_oom
                            and (not code or code in (408, 409, 429) or code >= 500)
                        )
                        if local_oom and len(group) > 1 and attempt < settings.retries:
                            batch_size = max(1, len(group) // 2)
                            split_retry = True
                            retry = True
                            entry["next_batch_size"] = batch_size
                        if code in (401, 403):
                            stop_reason = f"HTTP {code} authorization failed"
                        if code in (429, 503):
                            headers = getattr(response, "headers", {}) or {}
                            delay = headers.get("Retry-After", "")
                            if delay:
                                # Do not retry before a long or date-based cooldown.
                                if delay.isdigit() and len(delay) <= 2 and int(delay) <= 30:
                                    retry_after = max(retry_after, int(delay))
                                else:
                                    retry = False
                                    stop_reason = f"HTTP {code} Retry-After cooldown"
                    for key in group:
                        record = audit[key]
                        record["call_ids"].extend(entry_call_ids)
                        matches = rows.get(key, [])
                        error = entry.get("error", "missing_or_duplicate_result")
                        if len(matches) == 1:
                            try:
                                row = SearchRow.model_validate(matches[0])
                                if expansion and "row" in record:
                                    old_row = SearchRow.model_validate(record["row"])
                                    row = SearchRow(
                                        event_id=row.event_id,
                                        candidates=old_row.candidates + row.candidates,
                                    )
                                data = {
                                    "row": row.model_dump(),
                                    "sources": sorted(sources),
                                    "searched_at": utc_now(),
                                }
                                record.update(data, status="analyzed")
                                record.pop("failure", None)
                                del pending[key]
                                if settings.ttl_hours:
                                    try:
                                        cache.mkdir(parents=True, exist_ok=True)
                                        atomic_write_json(paths[key], data)
                                    except OSError:
                                        print("[WARNING] Stock cache write failed")
                                continue
                            except ValidationError:
                                error = "invalid_schema"
                        _mark_search_failure(record, error)
                        record["failures"].append({"call_id": entry["call_id"], "error": error})
                        if not retry:
                            del pending[key]
                    if any(audit[k]["status"] == "failed" for k in group):
                        print(f"[WARNING] Stock batch {entry['call_id']} incomplete")
                    if split_retry:
                        break
                if split_retry:
                    continue
                if stop_reason:
                    print(f"[STOCK SKIP] {stop_reason}")
                    for key in pending:
                        _mark_search_failure(audit[key], stop_reason)
                    return


def run_stage(events, ctx: RunContext, *, use_grok=None, client_factory=None):
    links = ctx.read_report("event_relationships.json")["relationships"]
    return extract(
        events,
        links,
        ctx,
        use_grok=use_grok,
        client_factory=client_factory,
    )


def extract(
    events,
    links,
    ctx: RunContext,
    settings=None,
    *,
    use_grok=None,
    client_factory=None,
):
    """Extract stock candidates; use_grok is kept as a compatibility-only keyword."""
    print("\n===== EVENT STOCK EXTRACTION =====")
    start = time.monotonic()
    ids = [e["event_id"] for e in events]
    if len(ids) != len(set(ids)) or not all(isinstance(k, str) and k.strip() for k in ids):
        raise ValueError("Duplicate or invalid final event IDs")
    calls = []
    audit = {
        e["event_id"]: {
            "event_id": e["event_id"],
            "status": "disabled",
            "call_ids": [],
            "failures": [],
            "sources": [],
        }
        for e in events
    }
    skip_reason = None
    try:
        settings = settings or Settings.load()
    except ValueError:
        skip_reason = "invalid GEOPULSE_STOCK_* numeric configuration"
        settings = Settings(enabled=False)
    if not settings.enabled:
        skip_reason = skip_reason or "GEOPULSE_STOCK_EXTRACTION is disabled (set to 0 to disable)"
    elif not events:
        skip_reason = "no final events"
    elif not PROMPT.strip():
        skip_reason = "missing prompts/stock_extraction.txt"
    elif not settings.limit:
        skip_reason = "GEOPULSE_STOCK_MAX_CALLS=0"
    elif not os.getenv("OPENAI_API_KEY", "").strip():
        skip_reason = "OPENAI_API_KEY is not configured"

    enabled = settings.enabled and bool(PROMPT.strip())
    if enabled and events:
        # Valid, recent results can still be reused when no API calls are allowed.
        _search(
            contexts(events, links),
            audit,
            settings,
            ctx.cache_dir / "stock_extraction",
            calls,
            client_factory=client_factory,
        )
        expansion_inputs = []
        for context in contexts(events, links):
            record = audit[context["event_id"]]
            if record.get("row"):
                try:
                    selected, _ = select(SearchRow.model_validate(record["row"]))
                    if len(selected) < settings.min_stocks:
                        expansion_inputs.append(context)
                except ValidationError:
                    pass
        if expansion_inputs and settings.limit > len(calls):
            _search(
                expansion_inputs, audit, settings,
                ctx.cache_dir / "stock_extraction", calls,
                client_factory=client_factory, expansion=True,
            )
        if not calls and not skip_reason:
            skip_reason = "all events served from cache"
    if skip_reason:
        print(f"[STOCK SKIP] {skip_reason}")
    return save_results(events, ctx, enabled, skip_reason, audit, calls, start, settings)


def save_results(events, ctx, enabled, skip_reason, audit, calls, start, settings=None):
    results = []
    unique = set()
    verified = set()
    for key, record in audit.items():
        stocks, excluded = [], []
        if "row" in record:
            row = SearchRow.model_validate(record.pop("row"))
            record["candidates"] = [c.model_dump() for c in row.candidates]
            stocks, excluded = select(row, set(record["sources"]))
            stocks = stocks[: (settings.max_stocks if settings else 10)]
            if len(stocks) < (settings.min_stocks if settings else 3):
                record["minimum_exception"] = (
                    "insufficient_supported_candidates_after_expansion"
                    if stocks else "no_supported_public_company_connection"
                )
        for stock in stocks:
            pair = (stock.exchange, stock.ticker)
            unique.add(pair)
            if stock.verification_status == "VERIFIED":
                verified.add(pair)
        result = Result(run_id=ctx.run_id, event_id=key, related_stocks=stocks).model_dump()
        results.append(result)
        record.update(extracted=result["related_stocks"], excluded=excluded)
    hits = sum(r["status"] == "cached" for r in audit.values())
    analyzed = hits + sum(r["status"] == "analyzed" for r in audit.values())
    found = sum(bool(r["related_stocks"]) for r in results)
    stats = {
        "input_events": len(events),
        "analyzed_events": analyzed,
        "events_with_stocks": found,
        "events_without_stocks": analyzed - found,
        "failed_events": sum(r["status"] == "failed" for r in audit.values()),
        "extracted_stock_relations": sum(len(r["related_stocks"]) for r in results),
        "unique_stocks": len(unique),
        "verified_stocks": len(verified),
        "unverified_stocks": len(unique - verified),
        "cache_hits": hits,
        "api_calls": len(calls),
        "retry_calls": sum(c["attempt"] > 1 for c in calls),
        "input_tokens": sum(c["input_tokens"] for c in calls),
        "cached_input_tokens": sum(c.get("cached_input_tokens", 0) for c in calls),
        "output_tokens": sum(c["output_tokens"] for c in calls),
        "reasoning_tokens": sum(c.get("reasoning_tokens", 0) for c in calls),
        "web_search_calls": sum(c.get("web_search_calls", 0) for c in calls),
        "estimated_cost_usd": sum(c["estimated_cost_usd"] for c in calls)
        if all(c["estimated_cost_usd"] is not None for c in calls)
        else None,
        "duration_seconds": round(time.monotonic() - start, 4),
    }
    if stats["failed_events"]:
        print(f"[WARNING] Stock analysis incomplete for {stats['failed_events']} events")
    for k, v in stats.items():
        print(
            f"[{k.upper().replace('_', ' ').removesuffix(' USD').removesuffix(' SECONDS')}] {v if v is not None else 'unknown'}"
        )
    ctx.write_json("event_stock_relations.json", results)
    ctx.write_json(
        "stock_extraction_audit.json",
        {
            "schema_version": 1,
            "run_id": ctx.run_id,
            "enabled": enabled,
            "skip_reason": skip_reason,
            "provider": "local_vllm" if settings and settings.model_provider == "qwen" else "openai",
            "model": (os.getenv("GEOPULSE_LOCAL_LLM_MODEL", "Qwen/Qwen3.5-27B-GPTQ-Int4")
                      if settings and settings.model_provider == "qwen" else MODEL),
            "reasoning_effort": REASONING_EFFORT,
            "web_search": bool(settings and settings.web_search and settings.model_provider == "luna"),
            "prompt_version": VERSION,
            "policy_version": POLICY_VERSION,
            "extraction_policy": {
                "minimum": settings.min_stocks if settings else 3,
                "target": settings.target_stocks if settings else 5,
                "maximum": settings.max_stocks if settings else 10,
                "model_provider": settings.model_provider if settings else "luna",
                "web_search_enabled": bool(settings and settings.web_search and settings.model_provider == "luna"),
            },
            "prompt_sha256": hashlib.sha256(PROMPT.encode()).hexdigest(),
            "statistics": stats,
            "calls": calls,
            "events": list(audit.values()),
        },
    )
    return stats


def validate_results(data, audit, events):
    """Validate artifact shape and IDs without rechecking GPT's company selection."""

    def require(condition, reason):
        if not condition:
            raise ValueError(reason)

    expected = [e["event_id"] for e in events]
    current_schema = audit.get("prompt_version") == VERSION
    require(
        [r["event_id"] for r in data] == expected
        and [r["event_id"] for r in audit["events"]] == expected,
        "stock event references",
    )
    valid_ids = set(expected)
    for call in audit["calls"]:
        require(set(call["event_ids"]) <= valid_ids, "unknown event in stock API audit")
    for result, record in zip(data, audit["events"]):
        row = Result.model_validate(result)
        require(row.run_id == audit["run_id"], "stock run_id mismatch")
        require(
            record["status"] in ("cached", "analyzed", "failed", "disabled"),
            "invalid stock status",
        )
        require(record["extracted"] == result["related_stocks"], "stock audit mismatch")
        require(
            all(isinstance(u, str) and u and normalized(u) == u for u in record["sources"]),
            "invalid stock source",
        )
        if current_schema:
            require(
                all(
                    stock.selection_reason.strip()
                    and stock.reason == stock.selection_reason
                    and stock.verification_status == "UNVERIFIED"
                    for stock in row.related_stocks
                ),
                "invalid stock rationale or verification status",
            )
        if record["status"] in ("failed", "disabled"):
            require(not row.related_stocks, "stocks without analysis")
        elif current_schema:
            SearchRow(event_id=row.event_id, candidates=record["candidates"])
    require(
        audit["statistics"]["input_events"] == len(expected)
        and audit["statistics"]["extracted_stock_relations"]
        == sum(len(row["related_stocks"]) for row in data),
        "stock counts",
    )
