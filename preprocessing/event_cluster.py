#필터를 거친 기사 중 의미적으로 유사한 기사들을 묶어 이벤트 단위로 클러스터링하는 모듈

import os
import json
import time
import hashlib
import sqlite3

import numpy as np

from pathlib import Path
from collections import Counter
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

MODEL_NAME = "all-MiniLM-L6-v2"

LLM_MODEL = "gpt-6-luna"
SERVICE_TIER = "default"

SIMILARITY_THRESHOLD = 0.65
CANDIDATE_THRESHOLD = 0.30

TOP_K = 8
LEXICAL_TOP_K = 4
ENTITY_TOP_K = 4
MAX_TIME_GAP_HOURS = 72

BATCH_SIZE = 32
PAIR_BATCH_SIZE = 8

MAX_API_CALLS = max(0, int(os.getenv("GEOPULSE_MAX_API_CALLS", "300")))
MAX_LLM_PAIRS = max(0, int(os.getenv("GEOPULSE_MAX_LLM_PAIRS", "2000")))
MAX_RETRIES = 3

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
    (SYSTEM_PROMPT + "|relation_schema_v4").encode("utf-8")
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

    return {
        "title": str(
            article.get("title") or ""
        )[:500],

        "summary": str(
            article.get("incipit") or ""
        )[:1500],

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

    text = "|".join([
        LLM_MODEL,
        PROMPT_VERSION,
        hashes[0],
        hashes[1]
    ])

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

def open_cache():

    CACHE_DIR.mkdir(
        parents=True,
        exist_ok=True
    )

    connection = sqlite3.connect(
        CACHE_PATH
    )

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

def call_llm(pairs, statistics):

    if not pairs:
        return {}

    from openai import APIConnectionError, APIStatusError
    api = get_client()

    for attempt in range(MAX_RETRIES):

        if statistics["api_calls"] >= MAX_API_CALLS:

            print("[LLM] API call limit reached")

            return {}

        statistics["api_calls"] += 1
        print(f"[API CALL] {statistics['api_calls']}")

        try:

            response = api.responses.create(

                model=LLM_MODEL,

                service_tier=SERVICE_TIER,

                reasoning={
                    "effort": "none"
                },

                store=False,

                instructions=SYSTEM_PROMPT,

                input=json.dumps(
                    {"pairs": pairs},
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

        except APIConnectionError as error:

            print(f"[CONNECTION ERROR] {error}")

            if attempt + 1 < MAX_RETRIES:

                time.sleep(2 ** attempt)

                continue

            return {}

        except APIStatusError as error:

            status = error.status_code

            print(
                f"[API ERROR] HTTP {status}"
            )

            print(error.message)

            error_body = error.body

            if isinstance(error_body, dict):

                details = error_body.get(
                    "error", error_body
                )

                if isinstance(details, dict):

                    if details.get("code") == "insufficient_quota":

                        raise RuntimeError(
                            "OpenAI API quota exhausted."
                        ) from error

            retryable = status in (
                408, 409, 429,
                500, 502, 503, 504
            )

            if not retryable:
                raise

            if attempt + 1 < MAX_RETRIES:

                time.sleep(2 ** attempt)

                continue

            return {}

        # 토큰 사용량 기록
        usage = response.usage

        if usage is not None:

            statistics["input_tokens"] += (
                usage.input_tokens or 0
            )

            statistics["output_tokens"] += (
                usage.output_tokens or 0
            )

            details = getattr(
                usage,
                "input_tokens_details",
                None
            )

            statistics["cached_input_tokens"] += (
                getattr(
                    details,
                    "cached_tokens",
                    0
                ) or 0
            )

        # 응답 상태 검증
        if response.status != "completed":

            print(
                "[LLM ERROR] "
                f"Status: {response.status}"
            )

            return {}

        try:

            output = response.output_text

            if not output:

                raise ValueError(
                    "Empty LLM response"
                )

            parsed = json.loads(output)

            expected_ids = {
                pair["id"]
                for pair in pairs
            }

            validated = {}

            for result in parsed["results"]:

                result_id = result["id"]
                relation = result["relation"]

                if result_id not in expected_ids:
                    continue

                if relation not in VALID_RELATIONS:
                    continue

                if result_id in validated:

                    raise ValueError(
                        "Duplicate pair ID"
                    )

                if not valid_decision(result):
                    continue

                validated[result_id] = {
                    name: result[name]
                    for name in ("relation", "reason", "relationship_type", "direction")
                }

            missing = (
                expected_ids - set(validated)
            )

            if missing:

                print(
                    f"[WARNING] "
                    f"Missing results: {len(missing)}"
                )

            return validated

        except (
            ValueError,
            KeyError,
            TypeError
        ) as error:

            print(
                f"[LLM RESPONSE ERROR] {error}"
            )

            return {}

    return {}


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

    print("[EMBEDDING] Encoding titles")

    title_embeddings = model.encode(
        titles,
        batch_size=BATCH_SIZE,
        normalize_embeddings=True,
        convert_to_numpy=True,
        show_progress_bar=True
    )

    print("[EMBEDDING] Encoding articles")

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


# ==========================================
# CANDIDATE SEARCH
# ==========================================

def find_candidate_pairs(
    title_sim, combined_sim, dates, max_hours, articles=None,
    entity_rows=None, details_out=None
):
    count = len(dates)
    def compatible(i, j):
        return time_compatible(dates[i], dates[j], max_hours)
    rankings = {}
    for signal, matrix in (("embedding_title", title_sim), ("embedding_combined", combined_sim)):
        rankings[signal] = {}
        for i in range(count):
            selected = []
            for j in np.argsort(-matrix[i], kind="stable"):
                j = int(j)
                if i == j:
                    continue
                score = float(matrix[i, j])
                if score < CANDIDATE_THRESHOLD:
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

def save_audit(
    articles,
    decisions,
    statistics,
    candidate_details=None
):

    RAW_DIR.mkdir(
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
            "article_a_id": articles[i].get("uuid"),
            "article_b_id": articles[j].get("uuid"),
            "candidate_signals": (candidate_details or {}).get((i, j), {}).get("signals", {}),
            "retrieval_rrf": (candidate_details or {}).get((i, j), {}).get("rrf"),
        })

    path = RAW_DIR / "cluster_pair_audit.json"

    with open(
        path,
        "w",
        encoding="utf-8"
    ) as file:

        json.dump(
            {
                "statistics": statistics,
                "comparisons": comparisons
            },
            file,
            ensure_ascii=False,
            indent=4
        )

    print(f"[SAVE] {path}")


# ==========================================
# MAIN CLUSTERING FUNCTION
# ==========================================

def cluster_events(
    articles,
    similarity_threshold=SIMILARITY_THRESHOLD,
    max_time_gap_hours=MAX_TIME_GAP_HOURS,
    model_name=MODEL_NAME,
    model=None
):

    if not articles:
        return []

    print("\n===== HYBRID EVENT CLUSTERING =====")

    print(f"[CLUSTER] Input: {len(articles)}")

    print(f"[EMBEDDING] Model: {model_name}")

    print(f"[LLM] Model: {LLM_MODEL}")

    print(f"[LLM] Service tier: {SERVICE_TIER}")
    print(f"[LLM] Prompt version: {PROMPT_VERSION}")

    statistics = {
        "api_calls": 0,
        "llm_pairs": 0,
        "cache_hits": 0,
        "input_tokens": 0,
        "cached_input_tokens": 0,
        "output_tokens": 0
    }

    decisions = {}

    # ======================================
    # 1. MODEL LOADING
    # ======================================

    if model is None:

        from sentence_transformers import SentenceTransformer
        model = SentenceTransformer(model_name)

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

    # ======================================
    # 3. COSINE SIMILARITY
    # ======================================

    title_sim = (
        title_embeddings
        @ title_embeddings.T
    )

    combined_sim = (
        combined_embeddings
        @ combined_embeddings.T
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
    candidate_pairs = find_candidate_pairs(
        title_sim, combined_sim, dates, max_time_gap_hours,
        articles=articles, entity_rows=entity_rows, details_out=candidate_details
    )
    statistics["candidate_signal_counts"] = dict(Counter(
        signal for item in candidate_details.values() for signal in item["signals"]
    ))
    statistics["entity_retrieval_available"] = entity_rows is not None

    # 유사도가 높은 후보부터 분석
    candidate_pairs = sorted(
        candidate_pairs,
        key=lambda p: (
            -int(
                similarities[p[0], p[1]]
                >= similarity_threshold
            ),
            -candidate_details[p]["rrf"],
            -float(similarities[p[0], p[1]]),
            p[0],
            p[1]
        )
    )

    statistics["candidate_pairs"] = len(
        candidate_pairs
    )

    print(
        f"[CANDIDATES] "
        f"{len(candidate_pairs)} pairs"
    )

    connection = open_cache()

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
                statistics["input_tokens"]
                * INPUT_PRICE

                + statistics["output_tokens"]
                * OUTPUT_PRICE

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
        # 12. SAVE AUDIT
        # ==================================

        save_audit(
            articles,
            decisions,
            statistics,
            candidate_details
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
