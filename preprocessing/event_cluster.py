#필터를 거친 기사 중 의미적으로 유사한 기사들을 묶어 이벤트 단위로 클러스터링하는 모듈

import os
import json
import time
import hashlib
import sqlite3

import numpy as np

from pathlib import Path
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from itertools import combinations

from preprocessing.candidate_search import lexical_neighbors, entity_neighbors, fuse_rankings

from dotenv import load_dotenv


# ==========================================
# CONFIG
# ==========================================

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

CACHE_DIR = BASE_DIR / "data" / "cache"
RAW_DIR = BASE_DIR / "data" / "raw"

CACHE_PATH = CACHE_DIR / "event_cluster.sqlite3"

LEGACY_MODEL_NAME = os.getenv(
    "GEOPULSE_LEGACY_EVENT_EMBEDDING_MODEL", "all-MiniLM-L6-v2"
)
BGE_LARGE = "BAAI/bge-large-en-v1.5"
MODEL_NAME = os.getenv("GEOPULSE_EMBEDDING_MODEL", "Qwen/Qwen3-Embedding-8B")
_legacy_classifier_flag = os.getenv("GEOPULSE_LEGACY_EVENT_CLASSIFIER")
USE_LOCAL_EVENT_CLASSIFIER = (
    _legacy_classifier_flag.strip().lower() in {"0", "false", "no", "off"}
    if _legacy_classifier_flag is not None
    else os.getenv("GEOPULSE_USE_LOCAL_EVENT_CLASSIFIER", "0").strip().lower()
    in {"1", "true", "yes", "on"}
)
LEGACY_EVENT_CLASSIFIER = not USE_LOCAL_EVENT_CLASSIFIER

LLM_MODEL = os.getenv("GEOPULSE_CLUSTER_CLOUD_MODEL", "gpt-6-luna")
SERVICE_TIER = os.getenv("GEOPULSE_CLUSTER_SERVICE_TIER", "default")

SIMILARITY_THRESHOLD = 0.65  # 검증 순서에만 사용
CANDIDATE_THRESHOLD = 0.30  # 모든 임베딩 후보에 적용하는 절대 하한
BGE_CANDIDATE_THRESHOLD = 0.55
BGE_MIN_NEIGHBORS = 2
TOP_K = max(1, min(50, int(os.getenv("GEOPULSE_EVENT_TOP_K", "8"))))
LEXICAL_TOP_K = max(1, min(50, int(os.getenv("GEOPULSE_EVENT_LEXICAL_TOP_K", "4"))))
ENTITY_TOP_K = max(1, min(50, int(os.getenv("GEOPULSE_EVENT_ENTITY_TOP_K", "4"))))
MAX_TIME_GAP_HOURS = max(
    1, min(8760, int(os.getenv("GEOPULSE_EVENT_MAX_TIME_GAP_HOURS", "72")))
)

BATCH_SIZE = max(1, min(64, int(os.getenv("GEOPULSE_EVENT_EMBEDDING_BATCH_SIZE", "2"))))
PAIR_BATCH_SIZE = max(1, min(64, int(os.getenv("GEOPULSE_EVENT_PAIR_BATCH_SIZE", "8"))))
RERANK_ENABLED = os.getenv("GEOPULSE_QWEN_RERANKER", "1").strip().lower() not in {
    "0", "false", "no", "off",
}

MAX_API_CALLS = max(0, int(os.getenv("GEOPULSE_MAX_API_CALLS", "300")))
MAX_LLM_PAIRS = max(0, int(os.getenv("GEOPULSE_MAX_LLM_PAIRS", "2000")))
MAX_RETRIES = max(0, min(2, int(os.getenv("GEOPULSE_EVENT_LLM_RETRIES", "2"))))

INPUT_PRICE = 0.10
OUTPUT_PRICE = 0.50

#프롬프트 버전 아래에서 정의
"""PROMPT_VERSION = hashlib.sha256(
    SYSTEM_PROMPT.encode("utf-8")
).hexdigest()[:16]"""

VALID_RELATIONS = {
    "SAME_EVENT",
    "RELATED_EVENT",
    "DIFFERENT_EVENT",
    "UNCERTAIN"
}
RELATION_TYPES = {
    "SAME_EVENT": {"SAME_EVENT"},
    "RELATED_EVENT": {"CAUSAL", "IMPACT", "RESPONSE", "FOLLOW_UP", "COMPETITION", "SPECIFIC_CONTEXT"},
    "DIFFERENT_EVENT": {"TOPIC_ONLY", "NONE"},
    "UNCERTAIN": {"UNKNOWN"},
}
DIRECTIONS = {"A_TO_B", "B_TO_A", "SYMMETRIC", "NONE"}


client = None
ACTIVE_EMBEDDING_IDENTITY = None
_LEGACY_EMBEDDING_LEASE = None


# ==========================================
# SYSTEM PROMPT
# ==========================================

PROMPT_PATH = BASE_DIR / "prompts" / "event_cluster.txt"

PRECISION_PROMPT_PATH = BASE_DIR / "prompts" / "event_cluster_precision.txt"
SYSTEM_PROMPT = (
    (PROMPT_PATH.read_text(encoding="utf-8").strip() + "\n\n"
     if PROMPT_PATH.is_file() else "")
    + PRECISION_PROMPT_PATH.read_text(encoding="utf-8").strip()
)
PROMPT_VERSION = hashlib.sha256(
    (SYSTEM_PROMPT + "|relation_schema_v5_article_evidence").encode("utf-8")
).hexdigest()[:16]

# ==========================================
# STRUCTURED OUTPUT SCHEMA
# ==========================================

RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "results": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {
                        "type": "string"
                    },
                    "relation": {
                        "type": "string",
                        "enum": sorted(VALID_RELATIONS)
                    },
                    "reason": {"type": "string"},
                    "relationship_type": {
                        "type": "string",
                        "enum": sorted(set().union(*RELATION_TYPES.values()))
                    },
                    "direction": {
                        "type": "string",
                        "enum": sorted(DIRECTIONS)
                    }
                },
                "required": [
                    "id",
                    "relation",
                    "reason",
                    "relationship_type",
                    "direction"
                ],
                "additionalProperties": False
            }
        }
    },
    "required": ["results"],
    "additionalProperties": False
}


# ==========================================
# OPENAI CLIENT
# ==========================================

def get_client():

    global client

    if client is None:

        from openai import OpenAI
        api_key = os.getenv("OPENAI_API_KEY")

        if not api_key:
            raise RuntimeError(
                "OPENAI_API_KEY is not configured."
            )

        client = OpenAI(
            api_key=api_key,
            timeout=120.0,
            max_retries=0
        )

    return client


def get_generation_client(*, allow_cloud_fallback=None):
    """Route structured generation through local vLLM when available."""
    if os.getenv("GEOPULSE_LOCAL_LLM_BASE_URL", "").strip():
        from analysis.local_llm import responses_client
        return responses_client(
            timeout=120.0,
            allow_cloud_fallback=allow_cloud_fallback,
        )
    return get_client()


def generation_model():
    if os.getenv("GEOPULSE_LOCAL_LLM_BASE_URL", "").strip():
        from analysis.local_llm import model_id
        return model_id()
    return LLM_MODEL


# ==========================================
# UTILITIES
# ==========================================

def parse_date(value):

    if not value:
        return None

    try:

        date = datetime.fromisoformat(
            str(value).replace("Z", "+00:00")
        )

        if date.tzinfo is None:

            date = date.replace(
                tzinfo=timezone.utc
            )

        return date.astimezone(timezone.utc)

    except (ValueError, TypeError):

        return None


def time_compatible(date_a, date_b, max_hours):

    if date_a is None or date_b is None:
        return False

    difference = abs(
        (date_a - date_b).total_seconds()
    )

    return difference / 3600 <= max_hours


def article_text(article):

    title = article.get("title") or ""
    summary = article.get("incipit") or ""

    return f"{title}. {summary}".strip()


def article_payload(article):
    body = str(article.get("body") or "").strip()
    summary = str(article.get("incipit") or "").strip()

    return {
        "title": str(
            article.get("title") or ""
        )[:500],

        "evidence_excerpt": (body or summary)[:1500],

        "published_at": article.get(
            "published_at"
        )
    }


def article_hash(article):

    text = json.dumps(
        article_payload(article),
        ensure_ascii=False,
        sort_keys=True
    )

    return hashlib.sha256(
        text.encode("utf-8")
    ).hexdigest()


def pair_key(i, j):

    return min(i, j), max(i, j)


def cache_key(article_a, article_b):

    hashes = sorted([
        article_hash(article_a),
        article_hash(article_b)
    ])

    from analysis.local_llm import identity as llm_identity
    from preprocessing import qwen_embedding, qwen_reranker
    identity = {
        "prompt_version": PROMPT_VERSION,
        "llm": llm_identity(os.getenv("GEOPULSE_CLUSTER_REASONING", "none")),
        "legacy_cloud_model": LLM_MODEL,
        "service_tier": SERVICE_TIER,
        "embedding": ACTIVE_EMBEDDING_IDENTITY
        or qwen_embedding.model_identity("event_retrieval"),
        "reranker": qwen_reranker.identity() if RERANK_ENABLED else None,
        "local_classifier": USE_LOCAL_EVENT_CLASSIFIER,
        "max_time_gap_hours": MAX_TIME_GAP_HOURS,
    }
    text = json.dumps(
        [identity, hashes[0], hashes[1]],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )

    return hashlib.sha256(
        text.encode("utf-8")
    ).hexdigest()


def valid_decision(result):
    if not isinstance(result, dict):
        return False
    relation = result.get("relation")
    kind = result.get("relationship_type")
    direction = result.get("direction")
    reason = result.get("reason")
    if (not isinstance(reason, str) or not reason.strip()
            or not all(isinstance(x, str) for x in (relation, kind, direction))
            or kind not in RELATION_TYPES.get(relation, set())):
        return False
    if relation != "RELATED_EVENT":
        return direction == "NONE"
    if kind in {"COMPETITION", "SPECIFIC_CONTEXT"}:
        return direction == "SYMMETRIC"
    return direction in {"A_TO_B", "B_TO_A"}


def reverse_decision(result):
    return {
        **result,
        "direction": {"A_TO_B": "B_TO_A", "B_TO_A": "A_TO_B"}.get(
            result["direction"], result["direction"]
        ),
    }


def canonical_order(article_a, article_b):
    """Stable order used in cache and model request, independent of list order."""
    return article_hash(article_a) <= article_hash(article_b)


# ==========================================
# SQLITE CACHE
# ==========================================

def open_cache(path=None):
    path = Path(path) if path is not None else CACHE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)

    connection.execute("""
        CREATE TABLE IF NOT EXISTS pair_cache_v4 (
            cache_key TEXT PRIMARY KEY,
            relation TEXT NOT NULL,
            reason TEXT NOT NULL,
            relationship_type TEXT NOT NULL,
            direction TEXT NOT NULL
        )
    """)

    connection.commit()

    return connection


def read_cache(connection, key):

    row = connection.execute("""
        SELECT relation, reason, relationship_type, direction
        FROM pair_cache_v4
        WHERE cache_key = ?
    """, (key,)).fetchone()

    if row is None:
        return None

    if row[0] not in VALID_RELATIONS:
        return None

    result = dict(zip(("relation", "reason", "relationship_type", "direction"), row))
    return result if valid_decision(result) else None


def write_cache(connection, key, result):

    # 불확실한 결과는 저장하지 않음
    if result["relation"] == "UNCERTAIN" or not valid_decision(result):
        return

    connection.execute("""
        INSERT OR REPLACE INTO pair_cache_v4
        (cache_key, relation, reason, relationship_type, direction)
        VALUES (?, ?, ?, ?, ?)
    """, (
        key,
        result["relation"],
        result["reason"],
        result["relationship_type"],
        result["direction"]
    ))

    connection.commit()


# ==========================================
# OPENAI API
# ==========================================

def call_llm(pairs, statistics, _oom_retries=0):

    if not pairs:
        return {}

    from openai import APIConnectionError, APIStatusError
    api = get_generation_client(
        allow_cloud_fallback=statistics["api_calls"] + 1 < MAX_API_CALLS
    )
    pending = {pair["id"]: pair for pair in pairs}
    resolved = {}
    retried_ids = set()
    statistics.setdefault("retry_api_calls", 0)
    statistics.setdefault("retry_pairs", 0)
    statistics.setdefault("retry_pair_attempts", 0)
    statistics.setdefault("retry_input_tokens", 0)
    statistics.setdefault("retry_output_tokens", 0)
    statistics.setdefault("provider_counts", {})
    statistics.setdefault("model_counts", {})
    statistics.setdefault("fallback_reasons", {})
    statistics.setdefault("cloud_input_tokens", 0)
    statistics.setdefault("cloud_output_tokens", 0)
    statistics.setdefault("retry_cloud_input_tokens", 0)
    statistics.setdefault("retry_cloud_output_tokens", 0)

    for attempt in range(MAX_RETRIES + 1):
        if not pending:
            break
        if statistics["api_calls"] >= MAX_API_CALLS:
            print("[LLM] API call limit reached")
            break

        request_pairs = list(pending.values())
        is_retry = attempt > 0
        if is_retry:
            retried_ids.update(pending)
            statistics["retry_api_calls"] += 1
            statistics["retry_pair_attempts"] += len(pending)
            print(
                f"[LLM RETRY] {attempt}/{MAX_RETRIES}: "
                f"{len(pending)} unresolved pairs"
            )

        statistics["api_calls"] += 1
        selected_model = generation_model()
        print(
            f"[API CALL] {statistics['api_calls']} "
            f"provider={'local_vllm' if os.getenv('GEOPULSE_LOCAL_LLM_BASE_URL') else 'openai'} "
            f"model={selected_model}"
        )
        response = None
        retryable_error = False
        gpu_oom = False

        try:
            response = api.responses.create(
                model=selected_model,
                service_tier=SERVICE_TIER,
                reasoning={
                    "effort": os.getenv("GEOPULSE_CLUSTER_REASONING", "none")
                },
                store=False,
                instructions=SYSTEM_PROMPT,
                input=json.dumps(
                    {"pairs": request_pairs},
                    ensure_ascii=False
                ),
                max_output_tokens=4096,
                text={
                    "format": {
                        "type": "json_schema",
                        "name": "event_comparison",
                        "strict": True,
                        "schema": RESPONSE_SCHEMA
                    }
                }
            )
        except (APIConnectionError, TimeoutError) as error:
            print(f"[CONNECTION ERROR] {error}")
            retryable_error = True
        except APIStatusError as error:
            status = error.status_code
            print(f"[API ERROR] HTTP {status}")
            error_body = error.body
            if os.getenv("GEOPULSE_LOCAL_LLM_BASE_URL", "").strip():
                error_text = str(error_body or "").casefold()
                gpu_oom = any(
                    marker in error_text
                    for marker in (
                        "out of memory",
                        "cuda oom",
                        "gpu memory exhausted",
                        "no available memory for cache blocks",
                    )
                )
            if isinstance(error_body, dict):
                details = error_body.get("error", error_body)
                if (
                    isinstance(details, dict)
                    and details.get("code") == "insufficient_quota"
                ):
                    raise RuntimeError(
                        "OpenAI API quota exhausted."
                    ) from error
            retryable_error = status in (
                408, 409, 429, 500, 502, 503, 504
            )
            if gpu_oom:
                retryable_error = False
            if not retryable_error:
                if not gpu_oom:
                    raise

        if gpu_oom:
            if len(request_pairs) > 1 and _oom_retries < 2:
                split_at = max(1, len(request_pairs) // 2)
                statistics["oom_retries"] = statistics.get("oom_retries", 0) + 1
                statistics["retry_api_calls"] += 1
                statistics["retry_pair_attempts"] += len(request_pairs)
                print(
                    "[GPU OOM RETRY] "
                    + json.dumps(
                        {
                            "stage": "event_pair_judgment",
                            "retry": _oom_retries + 1,
                            "previous_batch_size": len(request_pairs),
                            "next_batch_size": max(split_at, len(request_pairs) - split_at),
                        },
                        ensure_ascii=False,
                    )
                )
                left = call_llm(
                    request_pairs[:split_at],
                    statistics,
                    _oom_retries + 1,
                )
                right = call_llm(
                    request_pairs[split_at:],
                    statistics,
                    _oom_retries + 1,
                )
                return {**left, **right}
            break

        if response is not None:
            provider = getattr(response, "geopulse_provider", "openai")
            model_used = getattr(
                response, "geopulse_model", getattr(response, "model", selected_model)
            )
            statistics["provider_counts"][provider] = (
                statistics["provider_counts"].get(provider, 0) + 1
            )
            statistics["model_counts"][str(model_used)] = (
                statistics["model_counts"].get(str(model_used), 0) + 1
            )
            fallback_reason = getattr(response, "geopulse_fallback_reason", None)
            if fallback_reason:
                statistics["fallback_reasons"][str(fallback_reason)] = (
                    statistics["fallback_reasons"].get(str(fallback_reason), 0) + 1
                )
            if provider == "openai_fallback":
                statistics["api_calls"] += 1
            usage = getattr(response, "usage", None)
            if usage is not None:
                input_tokens = getattr(usage, "input_tokens", 0) or 0
                output_tokens = getattr(usage, "output_tokens", 0) or 0
                statistics["input_tokens"] += input_tokens
                statistics["output_tokens"] += output_tokens
                if provider != "local_vllm":
                    statistics["cloud_input_tokens"] += input_tokens
                    statistics["cloud_output_tokens"] += output_tokens
                    if is_retry:
                        statistics["retry_cloud_input_tokens"] += input_tokens
                        statistics["retry_cloud_output_tokens"] += output_tokens
                if is_retry:
                    statistics["retry_input_tokens"] += input_tokens
                    statistics["retry_output_tokens"] += output_tokens
                details = getattr(usage, "input_tokens_details", None)
                statistics["cached_input_tokens"] += (
                    getattr(details, "cached_tokens", 0) or 0
                )

            if getattr(response, "status", None) != "completed":
                print(
                    "[LLM ERROR] "
                    f"Status: {getattr(response, 'status', 'unknown')}"
                )
                retryable_error = True
            else:
                try:
                    output = getattr(response, "output_text", None)
                    if not output:
                        raise ValueError("Empty LLM response")
                    parsed = json.loads(output)
                    rows = (
                        parsed.get("results")
                        if isinstance(parsed, dict)
                        else None
                    )
                    if not isinstance(rows, list):
                        raise ValueError("Missing results array")

                    grouped = {}
                    for row in rows:
                        if not isinstance(row, dict):
                            continue
                        result_id = row.get("id")
                        if result_id in pending:
                            grouped.setdefault(result_id, []).append(row)

                    for result_id, result_rows in grouped.items():
                        if len(result_rows) != 1:
                            continue
                        result = result_rows[0]
                        if not valid_decision(result):
                            continue
                        resolved[result_id] = {
                            name: result[name]
                            for name in (
                                "relation",
                                "reason",
                                "relationship_type",
                                "direction",
                            )
                        }
                        pending.pop(result_id, None)

                    if pending:
                        print(
                            f"[WARNING] Missing or invalid results: "
                            f"{len(pending)}"
                        )
                        retryable_error = True
                except (ValueError, KeyError, TypeError, AttributeError) as error:
                    print(f"[LLM RESPONSE ERROR] {error}")
                    retryable_error = True

        if pending and retryable_error and attempt < MAX_RETRIES:
            if statistics["api_calls"] < MAX_API_CALLS:
                time.sleep(min(2 ** attempt, 2))
                continue
        break

    statistics["retry_pairs"] += len(retried_ids)
    statistics["retry_estimated_cost_usd"] = round(
        (
            statistics.get("retry_cloud_input_tokens", 0) * INPUT_PRICE
            + statistics.get("retry_cloud_output_tokens", 0) * OUTPUT_PRICE
        ) / 1_000_000,
        8
    )
    return resolved


# ==========================================
# EMBEDDING
# ==========================================

def create_embeddings(articles, model):

    titles = [
        article.get("title") or ""
        for article in articles
    ]

    combined = [
        article_text(article)
        for article in articles
    ]

    if model is None:
        from preprocessing import qwen_embedding
        title_embeddings = qwen_embedding.encode_texts(
            titles,
            task="event_title",
            batch_size=BATCH_SIZE,
        )
        combined_embeddings = qwen_embedding.encode_texts(
            combined,
            task="event_article",
            batch_size=BATCH_SIZE,
        )
    else:
        title_embeddings = model.encode(
            titles,
            batch_size=BATCH_SIZE,
            normalize_embeddings=True,
            convert_to_numpy=True,
            show_progress_bar=True
        )
        combined_embeddings = model.encode(
            combined,
            batch_size=BATCH_SIZE,
            normalize_embeddings=True,
            convert_to_numpy=True,
            show_progress_bar=True
        )

    return (
        title_embeddings,
        combined_embeddings
    )


def _load_embedding_model(model_name):
    """Prefer the configured local model and retain a legacy fallback switch."""
    global _LEGACY_EMBEDDING_LEASE
    from preprocessing import local_model_runtime as runtime
    from sentence_transformers import SentenceTransformer

    legacy_requested = os.getenv("GEOPULSE_LEGACY_EMBEDDINGS", "0").lower() in {
        "1", "true", "yes",
    }
    if model_name.startswith("Qwen/Qwen3-Embedding") and runtime.enabled() and not legacy_requested:
        return None, model_name
    if not runtime.enabled() or legacy_requested:
        model_name = LEGACY_MODEL_NAME
    device = runtime.preferred_device()
    if device != "cuda" and os.getenv("GEOPULSE_GPU_REQUIRED", "1").strip().lower() not in {
        "0", "false", "no", "off",
    }:
        raise RuntimeError(
            "CUDA is required for local event embeddings; CPU inference is disabled"
        )
    lease = runtime.gpu_model_lease("legacy_event_embedding", device=device)
    lease.__enter__()
    try:
        model = SentenceTransformer(
            model_name,
            device=device,
            cache_folder=str(runtime.MODEL_CACHE_DIR / "sentence-transformers"),
        )
        _LEGACY_EMBEDDING_LEASE = lease
        return model, model_name
    except Exception as exc:
        if model_name == LEGACY_MODEL_NAME:
            lease.__exit__(None, None, None)
            raise
        print(f"[WARNING] Embedding model {model_name} unavailable, using legacy model: {exc}")
        try:
            runtime.empty_gpu_cache()
            model = SentenceTransformer(
                LEGACY_MODEL_NAME,
                device=device,
                cache_folder=str(runtime.MODEL_CACHE_DIR / "sentence-transformers"),
            )
            _LEGACY_EMBEDDING_LEASE = lease
            return model, LEGACY_MODEL_NAME
        except Exception:
            lease.__exit__(None, None, None)
            raise


def _release_legacy_embedding_model():
    global _LEGACY_EMBEDDING_LEASE
    from preprocessing import local_model_runtime as runtime
    runtime.empty_gpu_cache()
    lease = _LEGACY_EMBEDDING_LEASE
    _LEGACY_EMBEDDING_LEASE = None
    if lease is not None:
        lease.__exit__(None, None, None)


# ==========================================
# CANDIDATE SEARCH
# ==========================================

def candidate_policy(model_name):
    """실제로 로드된 모델에 맞춰 검색 하한과 신호별 보존 순위를 선택한다."""
    if model_name == BGE_LARGE:
        return BGE_CANDIDATE_THRESHOLD, BGE_MIN_NEIGHBORS
    return None, 0


def find_candidate_pairs(
    title_sim, combined_sim, dates, max_hours, articles=None,
    entity_rows=None, details_out=None, *, model_name=None, candidate_thresholds=None
):
    count = len(dates)
    model_threshold, min_neighbors = candidate_policy(model_name)
    def compatible(i, j):
        return time_compatible(dates[i], dates[j], max_hours)
    rankings = {}
    for signal, matrix in (("embedding_title", title_sim), ("embedding_combined", combined_sim)):
        rankings[signal] = {}
        threshold_key = (
            "event_title" if signal == "embedding_title" else "event_article"
        )
        calibrated_threshold = (candidate_thresholds or {}).get(threshold_key)
        threshold = (
            calibrated_threshold
            if calibrated_threshold is not None
            else model_threshold
        )
        absolute_floor = (
            CANDIDATE_THRESHOLD
            if model_name == BGE_LARGE and calibrated_threshold is None
            else None
        )
        for i in range(count):
            selected = []
            for j in np.argsort(-matrix[i], kind="stable"):
                j = int(j)
                if i == j:
                    continue
                score = float(matrix[i, j])
                # BGE 전용 하한은 다른 임베딩의 점수에 재사용하지 않는다.
                if absolute_floor is not None and score < absolute_floor:
                    break
                if threshold is not None and score < threshold and (
                    calibrated_threshold is not None
                    or len(selected) >= min_neighbors
                ):
                    break
                if not compatible(i, j):
                    continue
                selected.append((j, score))
                if len(selected) >= TOP_K:
                    break
            rankings[signal][i] = selected
    if articles is not None:
        rankings["bm25"] = lexical_neighbors(articles, compatible, LEXICAL_TOP_K)
    if entity_rows is not None:
        rankings["entity"] = entity_neighbors(entity_rows, compatible, ENTITY_TOP_K)
    fused = fuse_rankings(rankings)
    if details_out is not None:
        details_out.update(fused)
    return set(fused)


def _calibrated_candidate_thresholds():
    """Load only thresholds matching the active embedding model/instruction."""
    if not isinstance(ACTIVE_EMBEDDING_IDENTITY, dict):
        return {}
    from preprocessing import local_model_runtime as runtime
    path = runtime.MODEL_CACHE_DIR / "event_similarity_calibration.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return {}
    models = payload.get("models")
    if not isinstance(models, dict):
        return {}
    output = {}
    for task in ("event_title", "event_article"):
        current = ACTIVE_EMBEDDING_IDENTITY.get(
            "model" if task == "event_title" else "article"
        )
        record = models.get(task)
        if not isinstance(current, dict) or not isinstance(record, dict):
            continue
        if record.get("identity") != current:
            continue
        if record.get("deployment_ready") is not True:
            continue
        threshold = record.get("candidate_threshold")
        if type(threshold) in (float, int) and np.isfinite(threshold):
            output[task] = float(threshold)
    return output


# ==========================================
# LLM PAIR CLASSIFICATION
# ==========================================

def classify_pairs(
    pairs,
    articles,
    similarities,
    decisions,
    connection,
    statistics
):

    pending = []

    # 중복 비교 제거
    pairs = list(dict.fromkeys(
        pair_key(i, j)
        for i, j in pairs
    ))

    # 캐시 우선 검사
    for i, j in pairs:

        key = pair_key(i, j)

        if key in decisions:
            continue

        stored_key = cache_key(
            articles[i],
            articles[j]
        )

        cached = read_cache(
            connection,
            stored_key
        )

        if cached is not None:
            if not canonical_order(articles[i], articles[j]):
                cached = reverse_decision(cached)

            decisions[key] = {
                **cached,
                "source": "cache",
                "similarity": float(
                    similarities[i, j]
                )
            }

            statistics["cache_hits"] += 1

        else:

            pending.append((i, j))

    # 실행당 신규 기사 비교량 제한
    remaining = max(
        0,
        MAX_LLM_PAIRS
        - statistics["llm_pairs"]
    )

    pending = pending[:remaining]

    if not pending:
        return

    # 기사 쌍 일괄 처리
    for start in range(
        0,
        len(pending),
        PAIR_BATCH_SIZE
    ):

        if (
            statistics["api_calls"]
            >= MAX_API_CALLS
        ):
            break

        batch = pending[
            start:start + PAIR_BATCH_SIZE
        ]

        request_pairs = []

        for i, j in batch:

            a, b = articles[i], articles[j]
            if not canonical_order(a, b):
                a, b = b, a
            request_pairs.append({
                "id": f"{i}:{j}",
                "article_a": article_payload(a),
                "article_b": article_payload(b),
            })

        print(
            f"[API] Batch "
            f"{start // PAIR_BATCH_SIZE + 1} | "
            f"{len(batch)} pairs"
        )

        results = call_llm(
            request_pairs,
            statistics
        )

        statistics["llm_pairs"] += len(batch)

        for i, j in batch:

            result_id = f"{i}:{j}"

            result = results.get(result_id)

            if result is None or not valid_decision(result):

                result = {
                    "relation": "UNCERTAIN",
                    "relationship_type": "UNKNOWN",
                    "direction": "NONE",
                    "reason": "Missing or invalid API result"
                }

                source = "api_error"

            else:

                source = "llm"

            key = pair_key(i, j)

            display_result = (
                result if canonical_order(articles[i], articles[j])
                else reverse_decision(result)
            )
            decisions[key] = {
                **display_result,

                "source": source,

                "similarity": float(
                    similarities[i, j]
                )
            }

            stored_key = cache_key(
                articles[i],
                articles[j]
            )

            write_cache(
                connection,
                stored_key,
                result
            )

            print(
                f"[LLM] "
                f"{i}:{j} | "
                f"{similarities[i, j]:.3f} | "
                f"{result['relation']}"
            )


# ==========================================
# SAFE CLUSTER MERGING
# ==========================================

def can_merge(
    group_a,
    group_b,
    articles,
    similarities,
    dates,
    decisions,
    connection,
    statistics,
    max_hours
):

    required_pairs = []

    # 클러스터 내부 교차 검증
    for i in group_a:

        for j in group_b:

            if not time_compatible(
                dates[i],
                dates[j],
                max_hours
            ):
                return False

            key = pair_key(i, j)

            result = decisions.get(key)

            if result is None:

                required_pairs.append(key)

            elif result["relation"] != "SAME_EVENT":

                return False

    # 아직 검증되지 않은 기사 쌍
    if required_pairs:

        classify_pairs(
            required_pairs,
            articles,
            similarities,
            decisions,
            connection,
            statistics
        )

    # 모든 기사 쌍이 동일 사건이어야 병합
    for i in group_a:

        for j in group_b:

            result = decisions.get(
                pair_key(i, j)
            )

            if result is None:
                return False

            if result["relation"] != "SAME_EVENT":
                return False

    return True


# ==========================================
# EVENT STRUCTURING
# ==========================================

def build_event(
    members,
    articles,
    embeddings,
    similarities,
    dates
):

    cluster_articles = [
        articles[i]
        for i in members
    ]

    # 클러스터 중심 벡터
    centroid = embeddings[members].mean(
        axis=0
    )

    norm = np.linalg.norm(centroid)

    if norm > 0:

        centroid = centroid / norm

    scores = (
        embeddings[members] @ centroid
    )

    representative_index = members[
        int(np.argmax(scores))
    ]

    representative = articles[
        representative_index
    ]

    # 카테고리 결정
    categories = Counter(
        article.get("category") or "unknown"
        for article in cluster_articles
    )

    category = categories.most_common(
        1
    )[0][0]

    # 출처 집계
    sources = sorted({
        article.get("publisher") or "Unknown"
        for article in cluster_articles
    })

    # 발행일 집계
    published_dates = [
        dates[i]
        for i in members
        if dates[i] is not None
    ]

    # 클러스터 평균 유사도
    pair_scores = [
        float(similarities[i, j])
        for i, j in combinations(members, 2)
    ]

    cohesion = (
        round(float(np.mean(pair_scores)), 4)
        if pair_scores else None
    )

    # 사건 ID 생성
    article_ids = sorted([
        str(
            article.get("uuid")
            or article.get("original_url")
            or article_hash(article)
        )
        for article in cluster_articles
    ])

    event_id = hashlib.sha256(
        "|".join(article_ids).encode("utf-8")
    ).hexdigest()[:16]

    # 기존 JSON 구조 유지
    return {

        "event_id": event_id,

        "title": representative.get("title"),

        "summary": representative.get("incipit"),

        "category": category,

        "category_distribution": dict(
            categories
        ),

        "article_count": len(
            cluster_articles
        ),

        "source_count": len(sources),

        "sources": sources,

        "first_published_at": (
            min(published_dates).isoformat()
            if published_dates else None
        ),

        "last_published_at": (
            max(published_dates).isoformat()
            if published_dates else None
        ),

        "cohesion": cohesion,

        "representative_url": representative.get(
            "original_url"
        ),

        "related_event_ids": [],

        "articles": cluster_articles
    }


# ==========================================
# AUDIT LOG
# ==========================================

def _event_pair_direction(direction, article_event_a, article_event_b, event_a_id):
    if direction not in {"A_TO_B", "B_TO_A"}:
        return direction
    if article_event_a == event_a_id:
        return direction
    return {"A_TO_B": "B_TO_A", "B_TO_A": "A_TO_B"}[direction]


def build_event_relationships(articles, decisions, article_to_event, events):
    """Aggregate article-pair judgments without implying event-level validation."""
    event_by_id = {event["event_id"]: event for event in events}
    grouped = {}

    for (i, j), result in decisions.items():
        article_event_a = article_to_event.get(i)
        article_event_b = article_to_event.get(j)
        if (
            not article_event_a
            or not article_event_b
            or article_event_a == article_event_b
        ):
            continue

        event_a_id, event_b_id = sorted((article_event_a, article_event_b))
        direction = _event_pair_direction(
            result.get("direction", "NONE"),
            article_event_a,
            article_event_b,
            event_a_id,
        )
        relation = result.get("relation", "UNCERTAIN")
        relationship_type = result.get("relationship_type", "UNKNOWN")
        article_a_id = str(
            articles[i].get("uuid")
            or articles[i].get("original_url")
            or article_hash(articles[i])
        )
        article_b_id = str(
            articles[j].get("uuid")
            or articles[j].get("original_url")
            or article_hash(articles[j])
        )
        evidence_key = tuple(sorted((article_a_id, article_b_id)))
        edge_key = (event_a_id, event_b_id)
        edge = grouped.setdefault(edge_key, {
            "evidence": {},
            "claims": {},
        })

        evidence = {
            "article_a_id": article_a_id,
            "article_b_id": article_b_id,
            "article_a_title": articles[i].get("title"),
            "article_b_title": articles[j].get("title"),
            "article_a_url": articles[i].get("original_url"),
            "article_b_url": articles[j].get("original_url"),
            "relation": relation,
            "relationship_type": relationship_type,
            "direction": direction,
            "reason": result.get("reason", ""),
            "decision_source": result.get("source", "unknown"),
            "verification_level": "article_pair_only",
        }
        edge["evidence"].setdefault(evidence_key, evidence)

        claim_key = (relation, relationship_type, direction)
        claim = edge["claims"].setdefault(claim_key, {
            "relation": relation,
            "relationship_type": relationship_type,
            "direction": direction,
            "evidence": {},
        })
        claim["evidence"].setdefault(evidence_key, evidence)

    records = []
    for (event_a_id, event_b_id), edge in grouped.items():
        evidence = list(edge["evidence"].values())
        if not any(item["relation"] == "RELATED_EVENT" for item in evidence):
            continue
        claims = []
        for claim_key, claim_data in edge["claims"].items():
            claim_evidence = list(claim_data["evidence"].values())
            claims.append({
                "relation": claim_data["relation"],
                "relationship_type": claim_data["relationship_type"],
                "direction": claim_data["direction"],
                "evidence_count": len(claim_evidence),
                "reasons": sorted({
                    item["reason"] for item in claim_evidence
                    if item.get("reason")
                }),
                "evidence": claim_evidence,
            })
        claims.sort(key=lambda claim: (
            claim["relation"],
            claim["relationship_type"],
            claim["direction"],
        ))

        relations = sorted({item["relation"] for item in evidence})
        types = sorted({item["relationship_type"] for item in evidence})
        directions = sorted({item["direction"] for item in evidence})
        conflicts = []
        if len(relations) > 1:
            conflicts.append({
                "field": "relation",
                "values": relations,
                "note": "Article-pair judgments disagree at the event-pair level.",
            })
        directional_by_type = {}
        for item in evidence:
            if item["relation"] == "RELATED_EVENT":
                directional_by_type.setdefault(
                    item["relationship_type"], set()
                ).add(item["direction"])
        for kind, values in sorted(directional_by_type.items()):
            directed_values = values - {"SYMMETRIC", "NONE"}
            if len(directed_values) > 1:
                conflicts.append({
                    "field": "direction",
                    "relationship_type": kind,
                    "values": sorted(directed_values),
                    "note": "Article-pair judgments point in opposite directions.",
                })

        supporting_articles = {}
        for item in evidence:
            for prefix in ("article_a", "article_b"):
                article_id = item[f"{prefix}_id"]
                supporting_articles.setdefault(article_id, {
                    "article_id": article_id,
                    "title": item.get(f"{prefix}_title"),
                    "url": item.get(f"{prefix}_url"),
                })

        all_reasons = sorted({
            item["reason"] for item in evidence if item.get("reason")
        })
        records.append({
            "event_a_id": event_a_id,
            "event_a_title": event_by_id.get(event_a_id, {}).get("title"),
            "event_b_id": event_b_id,
            "event_b_title": event_by_id.get(event_b_id, {}).get("title"),
            "relation": relations[0] if len(relations) == 1 else "MIXED",
            "relationship_type": types[0] if len(types) == 1 else "MULTIPLE",
            "relationship_types": types,
            "direction": directions[0] if len(directions) == 1 else "MIXED",
            "reason": (
                all_reasons[0]
                if len(all_reasons) == 1
                else "Multiple article-pair judgments; inspect reasons and evidence."
            ),
            "reasons": all_reasons,
            "evidence_count": len(edge["evidence"]),
            "supporting_articles": list(supporting_articles.values()),
            "claims": claims,
            "conflicts": conflicts,
            "verification_level": "article_pair_only",
            "event_level_verified": False,
        })

    records.sort(key=lambda item: (item["event_a_id"], item["event_b_id"]))
    return records


def save_event_relationships(
    articles,
    decisions,
    article_to_event,
    events,
    output_dir=None,
    run_id=None,
):
    from pipeline.run_context import atomic_write_json

    target_dir = Path(output_dir) if output_dir is not None else RAW_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    relationships = build_event_relationships(
        articles, decisions, article_to_event, events
    )
    payload = {
        "schema_version": 1,
        "verification_note": (
            "These records aggregate article-pair judgments. "
            "They are not independently verified event-level conclusions."
        ),
        "relationship_count": len(relationships),
        "relationships": relationships,
    }
    if run_id is not None:
        payload["run_id"] = run_id
    path = target_dir / "event_relationships.json"
    atomic_write_json(path, payload, indent=2)
    print(f"[SAVE] {path}")
    return relationships


def save_audit(
    articles,
    decisions,
    statistics,
    candidate_details=None,
    article_to_event=None,
    output_dir=None,
    run_id=None,
):
    from pipeline.run_context import atomic_write_json

    target_dir = Path(output_dir) if output_dir is not None else RAW_DIR
    target_dir.mkdir(
        parents=True,
        exist_ok=True
    )

    comparisons = []

    for (i, j), result in decisions.items():

        comparisons.append({

            "article_a": articles[i].get(
                "title"
            ),

            "article_b": articles[j].get(
                "title"
            ),

            "similarity": round(
                result["similarity"],
                4
            ),

            "relation": result["relation"],

            "reason": result["reason"],

            "source": result["source"],
            "relationship_type": result["relationship_type"],
            "direction": result["direction"],
            "article_a_id": articles[i].get("uuid") or articles[i].get("original_url"),
            "article_b_id": articles[j].get("uuid") or articles[j].get("original_url"),
            "event_a_id": (article_to_event or {}).get(i),
            "event_b_id": (article_to_event or {}).get(j),
            "candidate_signals": (candidate_details or {}).get((i, j), {}).get("signals", {}),
            "retrieval_rrf": (candidate_details or {}).get((i, j), {}).get("rrf"),
        })

    stats_payload = dict(statistics)
    if run_id is not None:
        stats_payload["run_id"] = run_id

    payload = {
        "statistics": stats_payload,
        "comparisons": comparisons,
    }
    if run_id is not None:
        payload["run_id"] = run_id

    path = target_dir / "cluster_pair_audit.json"
    atomic_write_json(path, payload, indent=4)

    print(f"[SAVE] {path}")


# ==========================================
# MAIN CLUSTERING FUNCTION
# ==========================================

@dataclass
class ClusterState:
    """Original article indices and features retained only for reconciliation."""
    articles: list
    embeddings: np.ndarray
    similarities: np.ndarray
    dates: list
    decisions: dict
    article_to_event: dict
    max_hours: float
    features_available: bool = True

    def relationships(self, events, mapping):
        owners = {i: mapping[old] for i, old in self.article_to_event.items()}
        return build_event_relationships(self.articles, self.decisions, owners, events)


def cluster_events(
    articles,
    similarity_threshold=None,
    max_time_gap_hours=MAX_TIME_GAP_HOURS,
    model_name=None,
    model=None,
    output_dir=None,
    run_id=None,
    *,
    return_state=False,
    cache_path=None,
):
    model_name = model_name or MODEL_NAME

    if not articles:
        if output_dir is not None:
            empty_stats = {
                "api_calls": 0,
                "llm_pairs": 0,
                "cache_hits": 0,
                "input_tokens": 0,
                "cached_input_tokens": 0,
                "output_tokens": 0,
                "retry_api_calls": 0,
                "retry_pairs": 0,
                "retry_pair_attempts": 0,
                "retry_input_tokens": 0,
                "retry_output_tokens": 0,
                "estimated_cost_usd": 0.0,
                "retry_estimated_cost_usd": 0.0,
                "unverified_candidates": 0,
                "relation_counts": {},
                "input_articles": 0,
                "output_events": 0,
                "merged_articles": 0,
                "event_relationship_count": 0,
                "event_relationship_conflict_count": 0,
                "reranker_pairs": 0,
                "reranker_fallback_reason": None,
            }
            save_event_relationships(
                [],
                {},
                {},
                [],
                output_dir=output_dir,
                run_id=run_id,
            )
            save_audit(
                [],
                {},
                empty_stats,
                {},
                {},
                output_dir=output_dir,
                run_id=run_id,
            )
        return ([], None) if return_state else []

    print("\n===== HYBRID EVENT CLUSTERING =====")

    print(f"[CLUSTER] Input: {len(articles)}")

    print(f"[EMBEDDING] Model: {model_name}")

    print(f"[LLM] Model: {generation_model()}")

    print(f"[LLM] Service tier: {SERVICE_TIER}")
    print(f"[LLM] Prompt version: {PROMPT_VERSION}")

    statistics = {
        "api_calls": 0,
        "llm_pairs": 0,
        "cache_hits": 0,
        "input_tokens": 0,
        "cached_input_tokens": 0,
        "output_tokens": 0,
        "retry_api_calls": 0,
        "retry_pairs": 0,
        "retry_pair_attempts": 0,
        "retry_input_tokens": 0,
        "retry_output_tokens": 0,
        "cloud_input_tokens": 0,
        "cloud_output_tokens": 0,
        "retry_cloud_input_tokens": 0,
        "retry_cloud_output_tokens": 0,
        "provider_counts": {},
        "model_counts": {},
        "fallback_reasons": {},
        "reranker_pairs": 0,
        "reranker_fallback_reason": None,
    }

    decisions = {}

    # ======================================
    # 1. MODEL LOADING
    # ======================================

    global ACTIVE_EMBEDDING_IDENTITY
    ACTIVE_EMBEDDING_IDENTITY = None
    selected_model_name = model_name
    if model is None:
        model, selected_model_name = _load_embedding_model(model_name)
    model_name = selected_model_name
    threshold, min_neighbors = candidate_policy(model_name)
    statistics.update(
        embedding_model=model_name,
        candidate_threshold=threshold,
        candidate_min_neighbors=min_neighbors,
        priority_threshold=similarity_threshold,
    )
    print(
        f"[RETRIEVAL] model={model_name} threshold={threshold} "
        f"min_neighbors={min_neighbors} priority={similarity_threshold}"
    )

    dates = [
        parse_date(
            article.get("published_at")
        )
        for article in articles
    ]

    # ======================================
    # 2. EMBEDDING
    # ======================================

    (
        title_embeddings,
        combined_embeddings
    ) = create_embeddings(
        articles,
        model
    )
    if model is None and model_name.startswith("Qwen/Qwen3-Embedding"):
        from preprocessing import qwen_embedding
        ACTIVE_EMBEDDING_IDENTITY = {
            "model": qwen_embedding.model_identity("event_title"),
            "article": qwen_embedding.model_identity("event_article"),
        }
        qwen_embedding.release_model()
    else:
        ACTIVE_EMBEDDING_IDENTITY = {
            "model_id": model_name,
            "revision": os.getenv("GEOPULSE_EVENT_EMBEDDING_REVISION", "main"),
            "precision": "model_native",
            "dimensions": int(title_embeddings.shape[1]),
            "prompt_version": PROMPT_VERSION,
        }
    if model is not None:
        from preprocessing import local_model_runtime as runtime
        model = None
        runtime.empty_gpu_cache()
        _release_legacy_embedding_model()

    # ======================================
    # 3. COSINE SIMILARITY
    # ======================================

    from preprocessing import local_model_runtime as runtime
    title_sim = runtime.cosine_matrix(
        title_embeddings,
        stage="event_title_cosine",
    )
    combined_sim = runtime.cosine_matrix(
        combined_embeddings,
        stage="event_article_cosine",
    )

    title_sim = np.clip(
        title_sim,
        -1.0,
        1.0
    )

    combined_sim = np.clip(
        combined_sim,
        -1.0,
        1.0
    )

    similarities = np.maximum(
        title_sim,
        combined_sim
    )

    # ======================================
    # 4. TOP-K CANDIDATE SEARCH
    # ======================================

    # NER is local; the final decision remains API-only.
    from analysis.entity_extractor import extract_article_entities
    entity_rows = None
    try:
        entity_rows = extract_article_entities(articles)
    except (RuntimeError, ImportError) as exc:
        print(f"[WARNING] Entity retrieval unavailable; using lexical + embedding: {exc}")
    candidate_details = {}
    candidate_thresholds = _calibrated_candidate_thresholds()
    statistics["candidate_thresholds"] = candidate_thresholds
    candidate_pairs = find_candidate_pairs(
        title_sim, combined_sim, dates, max_time_gap_hours,
        articles=articles,
        entity_rows=entity_rows,
        details_out=candidate_details,
        model_name=model_name,
        candidate_thresholds=candidate_thresholds,
    )
    statistics["candidate_signal_counts"] = dict(Counter(
        signal for item in candidate_details.values() for signal in item["signals"]
    ))
    statistics["entity_retrieval_available"] = entity_rows is not None

    # Qwen reranker prioritizes retrieved candidates only; it never removes a
    # pair or independently authorizes a merge.
    if candidate_pairs and RERANK_ENABLED:
        from preprocessing import qwen_reranker
        rerank_started = time.perf_counter()
        try:
            probe = open_cache(cache_path)
            try:
                uncached_pairs = [
                    pair
                    for pair in candidate_pairs
                    if read_cache(
                        probe,
                        cache_key(articles[pair[0]], articles[pair[1]]),
                    ) is None
                ]
            finally:
                probe.close()
            rerank_scores = qwen_reranker.rerank_pairs(articles, uncached_pairs)
            for pair, score in zip(uncached_pairs, rerank_scores, strict=True):
                candidate_details[pair]["reranker_score"] = float(score)
            candidate_pairs = sorted(
                candidate_pairs,
                key=lambda pair: (
                    -candidate_details[pair].get("reranker_score", float("-inf")),
                    -candidate_details[pair]["rrf"],
                    -float(similarities[pair[0], pair[1]]),
                    pair[0],
                    pair[1],
                ),
            )
            statistics["reranker_pairs"] = len(rerank_scores)
            statistics["reranker_model"] = qwen_reranker.identity()
            statistics["reranker_duration_seconds"] = round(
                time.perf_counter() - rerank_started, 4
            )
        except Exception as exc:
            statistics["reranker_fallback_reason"] = type(exc).__name__
            print(
                "[MODEL FALLBACK] "
                + json.dumps(
                    {
                        "stage": "event_reranker",
                        "reason": type(exc).__name__,
                    },
                    ensure_ascii=False,
                )
            )
            candidate_pairs = sorted(
                candidate_pairs,
                key=lambda pair: (
                    -candidate_details[pair]["rrf"],
                    -float(similarities[pair[0], pair[1]]),
                    pair[0],
                    pair[1],
                ),
            )
    else:
        candidate_pairs = sorted(
            candidate_pairs,
            key=lambda pair: (
                -candidate_details[pair]["rrf"],
                -float(similarities[pair[0], pair[1]]),
                pair[0],
                pair[1],
            ),
        )

    statistics["candidate_pairs"] = len(
        candidate_pairs
    )

    print(
        f"[CANDIDATES] "
        f"{len(candidate_pairs)} pairs"
    )

    connection = open_cache(cache_path)

    try:

        # ==================================
        # 5. LLM VERIFICATION
        # ==================================

        classify_pairs(
            candidate_pairs,
            articles,
            similarities,
            decisions,
            connection,
            statistics
        )

        # ==================================
        # 6. INITIAL CLUSTERS
        # ==================================

        clusters = {
            i: [i]
            for i in range(len(articles))
        }

        owners = {
            i: i
            for i in range(len(articles))
        }

        same_pairs = [
            (i, j)

            for (i, j), result
            in decisions.items()

            if result["relation"] == "SAME_EVENT"
        ]

        same_pairs.sort(
            key=lambda p: (
                -float(
                    similarities[p[0], p[1]]
                ),
                p[0],
                p[1]
            )
        )

        # ==================================
        # 7. SAFE CLUSTER MERGING
        # ==================================

        for i, j in same_pairs:

            cluster_a = owners[i]
            cluster_b = owners[j]

            if cluster_a == cluster_b:
                continue

            group_a = clusters[cluster_a]
            group_b = clusters[cluster_b]

            allowed = can_merge(
                group_a,
                group_b,
                articles,
                similarities,
                dates,
                decisions,
                connection,
                statistics,
                max_time_gap_hours
            )

            if not allowed:
                continue

            group_a.extend(group_b)

            for member in group_b:

                owners[member] = cluster_a

            del clusters[cluster_b]

            print(
                f"[MERGE] "
                f"Cluster {cluster_a} "
                f"+ Cluster {cluster_b}"
            )

        # ==================================
        # 8. BUILD EVENTS
        # ==================================

        events = []

        article_to_event = {}

        for members in clusters.values():

            event = build_event(
                members,
                articles,
                combined_embeddings,
                similarities,
                dates
            )

            events.append(event)

            for member in members:

                article_to_event[member] = (
                    event["event_id"]
                )

        # ==================================
        # 9. RELATED EVENTS
        # ==================================

        related = {
            event["event_id"]: set()
            for event in events
        }

        for (i, j), result in decisions.items():

            if result["relation"] != "RELATED_EVENT":
                continue

            event_a = article_to_event[i]
            event_b = article_to_event[j]

            if event_a == event_b:
                continue

            related[event_a].add(event_b)
            related[event_b].add(event_a)

        for event in events:

            event["related_event_ids"] = sorted(
                related[event["event_id"]]
            )

        # ==================================
        # 10. SORT EVENTS
        # ==================================

        events.sort(
            key=lambda event: (
                -event["article_count"],
                event["event_id"]
            )
        )

        # ==================================
        # 11. TOKEN COST ESTIMATION
        # ==================================

        statistics["estimated_cost_usd"] = round(
            (
                statistics.get("cloud_input_tokens", statistics["input_tokens"])
                * INPUT_PRICE

                + statistics.get("cloud_output_tokens", statistics["output_tokens"])
                * OUTPUT_PRICE

            ) / 1_000_000,
            8
        )
        statistics["retry_estimated_cost_usd"] = round(
            (
                statistics.get("retry_cloud_input_tokens", 0) * INPUT_PRICE
                + statistics.get("retry_cloud_output_tokens", 0) * OUTPUT_PRICE
            ) / 1_000_000,
            8
        )

        statistics["unverified_candidates"] = sum(

            pair not in decisions

            or decisions[pair]["relation"]
            == "UNCERTAIN"

            for pair in candidate_pairs
        )

        statistics["relation_counts"] = dict(
            Counter(
                result["relation"]
                for result in decisions.values()
            )
        )

        statistics["input_articles"] = len(
            articles
        )

        statistics["output_events"] = len(
            events
        )

        statistics["merged_articles"] = (
            len(articles) - len(events)
        )

        # ==================================
        # 12. SAVE EVENT RELATIONSHIPS AND AUDIT
        # ==================================

        relationship_records = save_event_relationships(
            articles,
            decisions,
            article_to_event,
            events,
            output_dir=output_dir,
            run_id=run_id,
        )
        statistics["event_relationship_count"] = len(relationship_records)
        statistics["event_relationship_conflict_count"] = sum(
            bool(record["conflicts"]) for record in relationship_records
        )

        save_audit(
            articles,
            decisions,
            statistics,
            candidate_details,
            article_to_event,
            output_dir=output_dir,
            run_id=run_id,
        )

        # ==================================
        # 13. PRINT STATISTICS
        # ==================================

        print("\n===== CLUSTER STATISTICS =====")

        print(
            f"[INPUT] {len(articles)}"
        )

        print(
            f"[EVENTS] {len(events)}"
        )

        print(
            f"[MERGED] "
            f"{len(articles) - len(events)}"
        )

        print(
            f"[CACHE HITS] "
            f"{statistics['cache_hits']}"
        )

        print(
            f"[API CALLS] "
            f"{statistics['api_calls']}"
        )

        print(
            f"[RETRY API CALLS] "
            f"{statistics['retry_api_calls']}"
        )

        print(
            f"[RETRIED PAIRS] "
            f"{statistics['retry_pairs']}"
        )

        print(
            f"[RETRY COST] "
            f"${statistics['retry_estimated_cost_usd']:.6f}"
        )

        print(
            f"[LLM PAIRS] "
            f"{statistics['llm_pairs']}"
        )

        print(
            f"[UNVERIFIED] "
            f"{statistics['unverified_candidates']}"
        )

        print(
            f"[INPUT TOKENS] "
            f"{statistics['input_tokens']}"
        )

        print(
            f"[CACHED TOKENS] "
            f"{statistics['cached_input_tokens']}"
        )

        print(
            f"[OUTPUT TOKENS] "
            f"{statistics['output_tokens']}"
        )

        print(
            f"[ESTIMATED COST] "
            f"${statistics['estimated_cost_usd']:.6f}"
        )

        reduction = (
            1 - len(events) / len(articles)
        ) * 100

        print(
            f"[REDUCTION] {reduction:.1f}%"
        )

        if statistics["unverified_candidates"] > 0:

            print(
                "[WARNING] Some candidates "
                "could not be verified."
            )

        if return_state:
            return events, ClusterState(
                articles, combined_embeddings, similarities, dates,
                decisions, article_to_event, max_time_gap_hours,
            )
        return events

    finally:

        connection.close()


# ==========================================
# PRINT EVENTS
# ==========================================

def print_events(events):

    print("\n===== EVENT CLUSTERS =====")

    for i, event in enumerate(events, 1):

        print(
            f"\n[EVENT {i:03d}] "
            f"[{event['category']}] "
            f"{event['title']}"
        )

        print(
            f"    Articles: "
            f"{event['article_count']}"
        )

        print(
            f"    Sources: "
            f"{event['source_count']}"
        )

        print(
            f"    Related events: "
            f"{len(event['related_event_ids'])}"
        )

        if event["cohesion"] is not None:

            print(
                f"    Cohesion: "
                f"{event['cohesion']:.3f}"
            )

        for article in event["articles"]:

            print(
                f"    - {article['title']}"
            )
