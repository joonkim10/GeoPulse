"""Instruction-aware Qwen3 article embeddings with a versioned SQLite cache."""

import hashlib
import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import numpy as np

from preprocessing import local_model_runtime as runtime


MODEL_ID = os.getenv("GEOPULSE_EMBEDDING_MODEL", "Qwen/Qwen3-Embedding-8B").strip()
REVISION = os.getenv("GEOPULSE_EMBEDDING_REVISION", "main").strip() or "main"
FALLBACK_MODEL_ID = os.getenv(
    "GEOPULSE_EMBEDDING_FALLBACK_MODEL", "BAAI/bge-large-en-v1.5"
).strip()
OUTPUT_DIMENSIONS = max(
    32, min(4096, int(os.getenv("GEOPULSE_EMBEDDING_DIMENSIONS", "4096")))
)
MAX_LENGTH = max(64, min(32768, int(os.getenv("GEOPULSE_EMBEDDING_MAX_LENGTH", "1024"))))
INITIAL_BATCH_SIZE = max(
    1, min(64, int(os.getenv("GEOPULSE_EMBEDDING_BATCH_SIZE", "2")))
)
MAX_AUTO_BATCH_SIZE = max(
    INITIAL_BATCH_SIZE,
    min(64, int(os.getenv("GEOPULSE_EMBEDDING_MAX_BATCH_SIZE", "8"))),
)
CACHE_PATH = Path(
    os.getenv(
        "GEOPULSE_EMBEDDING_CACHE_PATH",
        str(runtime.MODEL_CACHE_DIR / "qwen_embeddings.sqlite3"),
    )
)

TASK_INSTRUCTIONS = {
    "importance_query": (
        "Represent this news headline and lead so it can be matched to geopolitical, "
        "economic, technology, public-safety, or major science news categories."
    ),
    "importance_document": (
        "Represent this news category description as a reference for classifying "
        "the importance and subject of an international news article."
    ),
    "event_retrieval": (
        "Represent this news article for retrieving other reports about the same "
        "specific real-world event, preserving the action, entities, place, and time."
    ),
    "event_title": (
        "Represent this news headline for retrieving reports about the same "
        "specific real-world event."
    ),
    "event_article": (
        "Represent this news article for retrieving reports about the same "
        "specific real-world event, preserving the action, entities, place, and time."
    ),
}

_MODEL = None
_MODEL_ID = None
_MODEL_REVISION = None
_PRECISION = None
_MODEL_LEASE = None
_LOAD_SECONDS = 0.0
_FALLBACK_REASON = None
_FALLBACK_DETAIL = None
_LAST_ENCODE_STATS = {}


def configured_model_id():
    legacy = os.getenv("GEOPULSE_LEGACY_EMBEDDINGS", "0").strip().lower() in {
        "1", "true", "yes", "on",
    }
    return (
        os.getenv("GEOPULSE_LEGACY_EMBEDDING_MODEL", FALLBACK_MODEL_ID).strip()
        if legacy
        else MODEL_ID
    )


def _torch_dtype(torch, device):
    requested = os.getenv("GEOPULSE_EMBEDDING_DTYPE", "bf16").strip().lower()
    if device != "cuda":
        return torch.float32, "fp32"
    if requested == "bf16":
        return torch.bfloat16, "bf16"
    if requested == "fp16":
        return torch.float16, "fp16"
    if requested == "fp32":
        return torch.float32, "fp32"
    raise ValueError("GEOPULSE_EMBEDDING_DTYPE must be bf16, fp16, or fp32")


def _acquire_lease(stage, device):
    if device != "cuda":
        return None
    lease = runtime.gpu_model_lease(stage, device=device)
    lease.__enter__()
    return lease


def get_model(*, allow_fallback=True, require_cuda=False):
    """Lazily load one embedding model and keep its GPU lease until release_model."""
    global _MODEL, _MODEL_ID, _MODEL_REVISION, _PRECISION
    global _MODEL_LEASE, _LOAD_SECONDS, _FALLBACK_REASON, _FALLBACK_DETAIL
    if _MODEL is not None:
        if (
            not allow_fallback
            and _MODEL_ID is not None
            and _MODEL_ID != configured_model_id()
        ):
            raise RuntimeError(
                f"Loaded embedding model {_MODEL_ID!r} does not match "
                f"requested model {configured_model_id()!r}"
            )
        desired_device = runtime.preferred_device()
        if require_cuda and desired_device != "cuda":
            raise RuntimeError("CUDA is required for cache-miss embedding inference")
        if runtime.model_device(_MODEL).startswith("cpu") and desired_device == "cuda":
            lease = _acquire_lease("qwen_embedding_cached", "cuda")
            try:
                runtime.move_model(_MODEL, "cuda")
            except Exception:
                if lease:
                    lease.__exit__(None, None, None)
                raise
            _MODEL_LEASE = lease
        return _MODEL

    print(f"[MODEL] embedding initializing model={configured_model_id()}", flush=True)
    device = runtime.preferred_device()
    if device != "cuda" and (
        require_cuda
        or os.getenv("GEOPULSE_GPU_REQUIRED", "1").strip().lower()
        not in {"0", "false", "no", "off"}
    ):
        raise RuntimeError(
            "CUDA is required for local embedding inference; CPU inference is disabled"
        )
    import torch
    from sentence_transformers import SentenceTransformer

    dtype, precision = _torch_dtype(torch, device)
    legacy = os.getenv("GEOPULSE_LEGACY_EMBEDDINGS", "0").strip().lower() in {
        "1", "true", "yes", "on",
    }
    requested_id = (
        os.getenv("GEOPULSE_LEGACY_EMBEDDING_MODEL", FALLBACK_MODEL_ID).strip()
        if legacy
        else MODEL_ID
    )
    requested_revision = "main" if legacy else REVISION
    lease = _acquire_lease("qwen_embedding", device)
    print(f"[MODEL] embedding loading device={device} precision={precision}", flush=True)
    started = time.perf_counter()
    try:
        model = SentenceTransformer(
            requested_id,
            revision=requested_revision,
            device=device,
            cache_folder=str(runtime.MODEL_CACHE_DIR / "sentence-transformers"),
            model_kwargs={"torch_dtype": dtype},
        )
        selected_id = requested_id
        selected_revision = requested_revision
    except Exception as first_error:
        if not allow_fallback or legacy or requested_id == FALLBACK_MODEL_ID:
            if lease:
                lease.__exit__(None, None, None)
            raise
        _FALLBACK_REASON = type(first_error).__name__
        _FALLBACK_DETAIL = f"{type(first_error).__name__}: {first_error}"[:500]
        print(
            "[MODEL FALLBACK] "
            + json.dumps(
                {
                    "stage": "qwen_embedding",
                    "status": "fallback",
                    "requested_model": requested_id,
                    "fallback_model": FALLBACK_MODEL_ID,
                    "reason": _FALLBACK_REASON,
                    "failure_reason": _FALLBACK_DETAIL,
                },
                ensure_ascii=False,
            )
        )
        try:
            model = SentenceTransformer(
                FALLBACK_MODEL_ID,
                device=device,
                cache_folder=str(runtime.MODEL_CACHE_DIR / "sentence-transformers"),
                model_kwargs={"torch_dtype": dtype},
            )
            selected_id = FALLBACK_MODEL_ID
            selected_revision = "main"
        except Exception:
            if lease:
                lease.__exit__(None, None, None)
            raise

    model.max_seq_length = MAX_LENGTH
    resolved_revision = requested_revision
    try:
        transformer = model[0]
        auto_model = getattr(transformer, "auto_model", None)
        resolved_revision = (
            getattr(getattr(auto_model, "config", None), "_commit_hash", None)
            or selected_revision
        )
    except (IndexError, AttributeError, TypeError):
        pass

    _MODEL = model
    _MODEL_ID = selected_id
    _MODEL_REVISION = selected_revision
    _PRECISION = precision
    _MODEL_LEASE = lease
    _LOAD_SECONDS = time.perf_counter() - started
    print(f"[MODEL] embedding ready model={selected_id} seconds={_LOAD_SECONDS:.2f}", flush=True)
    runtime.log_gpu_stage(
        stage="model_load",
        model=selected_id,
        load_seconds=_LOAD_SECONDS,
        extra={
            "revision": selected_revision,
            "resolved_revision": resolved_revision,
            "precision": precision,
            "dimensions": model.get_embedding_dimension(),
            "fallback_reason": _FALLBACK_REASON,
            "fallback_failure_reason": _FALLBACK_DETAIL,
        },
    )
    return model


def peek_model():
    return _MODEL


def model_identity(task, instruction=None, prompt_role="Query", *, require_cuda=False):
    model = _MODEL
    configured_id = configured_model_id()
    selected_id = _MODEL_ID or configured_id
    revision = _MODEL_REVISION or (
        "main"
        if selected_id != MODEL_ID
        else REVISION
    )
    # A CUDA-only encoder can read its existing cache on a CPU host. The key
    # must describe how the vector was produced, even when no model is loaded.
    precision = _PRECISION or (
        os.getenv("GEOPULSE_EMBEDDING_DTYPE", "bf16").strip().lower()
        if require_cuda or runtime.preferred_device() == "cuda"
        else "fp32"
    )
    dimensions = OUTPUT_DIMENSIONS
    if model is not None:
        dimensions = min(
            int(model.get_embedding_dimension()),
            OUTPUT_DIMENSIONS,
        )
    return {
        "model_id": selected_id,
        "revision": revision,
        "precision": precision,
        "dimensions": dimensions,
        "max_length": int(model.max_seq_length) if model is not None else MAX_LENGTH,
        "task": task,
        "prompt_role": prompt_role,
        "instruction": instruction if instruction is not None else TASK_INSTRUCTIONS.get(task, ""),
    }


def _vector_key(identity, text):
    canonical = json.dumps(
        identity | {"text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _open_cache():
    CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(CACHE_PATH, timeout=30)
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS embeddings (
            cache_key TEXT PRIMARY KEY,
            dimensions INTEGER NOT NULL,
            vector BLOB NOT NULL,
            last_used REAL NOT NULL
        )
        """
    )
    return db


def _read_cached(db, cache_key, dimensions):
    row = db.execute(
        "SELECT dimensions, vector FROM embeddings WHERE cache_key = ?",
        (cache_key,),
    ).fetchone()
    if row is None or row[0] != dimensions:
        return None
    vector = np.frombuffer(row[1], dtype="<f4")
    if vector.size != dimensions or not np.isfinite(vector).all():
        db.execute("DELETE FROM embeddings WHERE cache_key = ?", (cache_key,))
        return None
    db.execute(
        "UPDATE embeddings SET last_used = ? WHERE cache_key = ?",
        (time.time(), cache_key),
    )
    return vector.copy()


def _encode_batch(
    texts,
    instruction,
    prompt_role,
    *,
    batch_size,
    allow_fallback=True,
    require_cuda=False,
):
    model = get_model(
        allow_fallback=allow_fallback,
        require_cuda=require_cuda,
    )
    start = time.perf_counter()
    retries = 0
    size = max(1, batch_size)
    size = min(size, MAX_AUTO_BATCH_SIZE)
    chunks = []
    offset = 0
    current_batch = size
    previous_items_per_second = None
    while offset < len(texts):
        current_size = min(current_batch, len(texts) - offset)
        while True:
            rows = texts[offset : offset + current_size]
            batch_started = time.perf_counter()
            try:
                truncate_dim = min(
                    OUTPUT_DIMENSIONS,
                    int(model.get_embedding_dimension()),
                )
                vectors = model.encode(
                    rows,
                    prompt=f"Instruct: {instruction}\n{prompt_role}: ",
                    batch_size=current_size,
                    normalize_embeddings=True,
                    convert_to_numpy=True,
                    show_progress_bar=False,
                    truncate_dim=truncate_dim,
                )
                vectors = np.asarray(vectors, dtype=np.float32)
                if vectors.ndim != 2 or vectors.shape[0] != len(rows):
                    raise ValueError("embedding model returned an invalid matrix")
                if not np.isfinite(vectors).all():
                    raise ValueError("embedding model returned non-finite values")
                norms = np.linalg.norm(vectors, axis=1)
                if not np.allclose(norms, 1.0, atol=2e-3):
                    vectors = vectors / np.clip(norms[:, None], 1e-12, None)
                chunks.append(vectors)
                offset += len(rows)
                elapsed = time.perf_counter() - batch_started
                throughput = len(rows) / max(elapsed, 1e-9)
                current_batch = runtime.next_batch_size(
                    current_size,
                    MAX_AUTO_BATCH_SIZE,
                    recent_items_per_second=throughput,
                    previous_items_per_second=previous_items_per_second,
                )
                previous_items_per_second = throughput
                break
            except Exception as exc:
                if not runtime.is_cuda_oom(exc) or current_size <= 1:
                    raise
                retries += 1
                current_size = max(1, current_size // 2)
                current_batch = current_size
                runtime.empty_gpu_cache()
                print(
                    "[GPU OOM RETRY] "
                    + json.dumps(
                        {
                            "stage": "qwen_embedding",
                            "model": _MODEL_ID,
                            "retry": retries,
                            "next_batch_size": current_size,
                        },
                        ensure_ascii=False,
                    )
                )
    output = np.concatenate(chunks, axis=0) if chunks else np.empty((0, OUTPUT_DIMENSIONS), dtype=np.float32)
    runtime.log_gpu_stage(
        stage="embedding",
        model=_MODEL_ID,
        duration_seconds=time.perf_counter() - start,
        items=len(texts),
        retries=retries,
        batch_size=current_batch,
        extra={"dimensions": output.shape[1] if output.ndim == 2 else 0},
    )
    return output


def encode_texts(
    texts,
    *,
    task,
    instruction=None,
    prompt_role="Query",
    batch_size=None,
    allow_fallback=True,
    require_cuda=False,
):
    """Encode and cache texts with model/revision/precision/task-specific keys."""
    global _LAST_ENCODE_STATS
    clean = [str(value or "").strip() for value in texts]
    if not clean:
        dimensions = OUTPUT_DIMENSIONS
        _LAST_ENCODE_STATS = {
            "input_texts": 0,
            "cache_hits": 0,
            "cache_miss_texts": 0,
            "cache_miss_unique_texts": 0,
            "inference_texts": 0,
            "identity": model_identity(task, instruction, prompt_role, require_cuda=require_cuda),
        }
        return np.empty((0, dimensions), dtype=np.float32)
    instruction = instruction or TASK_INSTRUCTIONS.get(task, "")
    identity = model_identity(task, instruction, prompt_role, require_cuda=require_cuda)
    keys = [_vector_key(identity, text) for text in clean]
    output = [None] * len(clean)
    missing_positions = []
    cache_hits = 0
    missing_occurrences = 0
    with closing(_open_cache()) as db:
        for index, cache_key in enumerate(keys):
            vector = _read_cached(db, cache_key, identity["dimensions"])
            if vector is None:
                missing_positions.append(index)
            else:
                cache_hits += 1
                output[index] = vector

        if missing_positions:
            get_model(
                allow_fallback=allow_fallback,
                require_cuda=require_cuda,
            )
            identity = model_identity(task, instruction, prompt_role, require_cuda=require_cuda)
            keys = [_vector_key(identity, text) for text in clean]
            output = [None] * len(clean)
            missing_positions = []
            cache_hits = 0
            missing_occurrences = 0
            positions_by_key = {}
            for index, cache_key in enumerate(keys):
                vector = _read_cached(db, cache_key, identity["dimensions"])
                if vector is None:
                    missing_occurrences += 1
                    if cache_key not in positions_by_key:
                        missing_positions.append(index)
                        positions_by_key[cache_key] = []
                    positions_by_key[cache_key].append(index)
                else:
                    cache_hits += 1
                    output[index] = vector
        dimensions = identity["dimensions"]
        selected_batch = batch_size or INITIAL_BATCH_SIZE
        if len(clean) >= 32:
            print(
                f"[MODEL] embedding task={task} inputs={len(clean)} cache_hits={cache_hits} "
                f"to_encode={len(missing_positions)}", flush=True,
            )
        start = 0
        while start < len(missing_positions):
            positions = missing_positions[start : start + selected_batch]
            vectors = _encode_batch(
                [clean[index] for index in positions],
                instruction,
                prompt_role,
                batch_size=len(positions),
                allow_fallback=allow_fallback,
                require_cuda=require_cuda,
            )
            for index, vector in zip(positions, vectors, strict=True):
                cache_key = keys[index]
                for duplicate_index in positions_by_key[cache_key]:
                    output[duplicate_index] = vector
                db.execute(
                    """
                    INSERT OR REPLACE INTO embeddings
                    (cache_key, dimensions, vector, last_used)
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        cache_key,
                        dimensions,
                        np.asarray(vector, dtype="<f4").tobytes(),
                        time.time(),
                    ),
                )
            start += len(positions)
        max_entries = max(
            0, int(os.getenv("GEOPULSE_EMBEDDING_CACHE_MAX_ENTRIES", "200000"))
        )
        if max_entries:
            db.execute(
                """
                DELETE FROM embeddings
                WHERE cache_key IN (
                    SELECT cache_key FROM embeddings
                    ORDER BY last_used DESC
                    LIMIT -1 OFFSET ?
                )
                """,
                (max_entries,),
            )
        db.commit()
    _LAST_ENCODE_STATS = {
        "input_texts": len(clean),
        "cache_hits": cache_hits,
        "cache_miss_texts": missing_occurrences,
        "cache_miss_unique_texts": len(missing_positions),
        "inference_texts": len(missing_positions),
        "identity": identity,
    }
    return np.stack(output).astype(np.float32, copy=False)


def precompute_event_embeddings(articles):
    """Warm event-retrieval vectors before any LLM stage takes the GPU."""
    titles = [str(article.get("title") or "") for article in articles]
    combined = [
        f"{article.get('title') or ''}. {article.get('incipit') or ''}".strip()
        for article in articles
    ]
    encode_texts(titles, task="event_title")
    encode_texts(combined, task="event_article")


def release_model():
    """Keep model weights in CPU RAM while releasing the GPU lease."""
    global _MODEL_LEASE
    model = _MODEL
    lease = _MODEL_LEASE
    if model is not None and runtime.model_device(model).startswith("cuda"):
        runtime.move_model(model, "cpu")
    _MODEL_LEASE = None
    if lease is not None:
        lease.__exit__(None, None, None)
