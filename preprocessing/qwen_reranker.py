"""Qwen3 cross-encoder reranking for hybrid event-candidate pairs."""

import hashlib
import json
import os
import time

import numpy as np

from preprocessing import local_model_runtime as runtime


MODEL_ID = os.getenv("GEOPULSE_RERANKER_MODEL", "Qwen/Qwen3-Reranker-8B").strip()
REVISION = os.getenv("GEOPULSE_RERANKER_REVISION", "main").strip() or "main"
MAX_LENGTH = max(128, min(8192, int(os.getenv("GEOPULSE_RERANKER_MAX_LENGTH", "1024"))))
INITIAL_BATCH_SIZE = max(
    1, min(32, int(os.getenv("GEOPULSE_RERANKER_BATCH_SIZE", "4")))
)
MAX_AUTO_BATCH_SIZE = max(
    INITIAL_BATCH_SIZE,
    min(32, int(os.getenv("GEOPULSE_RERANKER_MAX_BATCH_SIZE", "32"))),
)
INSTRUCTION = os.getenv(
    "GEOPULSE_RERANKER_INSTRUCTION",
    "Given two news reports, judge whether they describe the same specific "
    "real-world event. Shared topics, people, or organizations alone are not "
    "enough; focus on the concrete action, announcement, location, and time.",
)

_MODEL = None
_MODEL_LEASE = None
_LOAD_SECONDS = 0.0
_ACTUAL_MODEL_ID = MODEL_ID
_ACTUAL_REVISION = REVISION
_LAST_RUN_STATS = {}


def identity():
    return {
        "model_id": _ACTUAL_MODEL_ID,
        "revision": _ACTUAL_REVISION,
        "precision": "bf16",
        "max_length": MAX_LENGTH,
        "instruction": INSTRUCTION,
        "instruction_sha256": hashlib.sha256(INSTRUCTION.encode()).hexdigest(),
    }


def _load_model():
    global _MODEL, _MODEL_LEASE, _LOAD_SECONDS, _ACTUAL_MODEL_ID, _ACTUAL_REVISION
    if _MODEL is not None:
        if runtime.model_device(_MODEL).startswith("cpu"):
            lease = runtime.gpu_model_lease("qwen_reranker_cached", device="cuda")
            lease.__enter__()
            try:
                runtime.move_model(_MODEL, "cuda")
            except Exception:
                lease.__exit__(None, None, None)
                raise
            _MODEL_LEASE = lease
        return _MODEL
    print(f"[MODEL] reranker initializing model={MODEL_ID}", flush=True)
    import torch
    from sentence_transformers import CrossEncoder

    device = runtime.preferred_device()
    if device != "cuda":
        raise RuntimeError("Qwen3 reranker requires a CUDA device")
    lease = runtime.gpu_model_lease("qwen_reranker", device=device)
    lease.__enter__()
    started = time.perf_counter()
    try:
        model = CrossEncoder(
            MODEL_ID,
            max_length=MAX_LENGTH,
            device=device,
            model_kwargs={
                "torch_dtype": torch.bfloat16,
            },
            revision=REVISION,
            prompts={"query": INSTRUCTION},
        )
    except Exception:
        lease.__exit__(None, None, None)
        raise
    _MODEL = model
    _MODEL_LEASE = lease
    _LOAD_SECONDS = time.perf_counter() - started
    print(f"[MODEL] reranker ready model={MODEL_ID} seconds={_LOAD_SECONDS:.2f}", flush=True)
    _ACTUAL_MODEL_ID = MODEL_ID
    try:
        config = getattr(getattr(model, "model", None), "config", None)
        _ACTUAL_REVISION = getattr(config, "_commit_hash", None) or REVISION
    except (AttributeError, TypeError):
        _ACTUAL_REVISION = REVISION
    runtime.log_gpu_stage(
        stage="model_load",
        model=_ACTUAL_MODEL_ID,
        load_seconds=_LOAD_SECONDS,
        extra={"revision": _ACTUAL_REVISION, "precision": "bf16"},
    )
    return model


def _text(article):
    title = str(article.get("title") or "").strip()
    body = str(
        article.get("body")
        or article.get("incipit")
        or article.get("summary")
        or article.get("lead")
        or ""
    ).strip()
    body_limit = max(120, min(6000, int(os.getenv("GEOPULSE_RERANKER_BODY_CHARS", "1200"))))
    return " ".join(part for part in (title[:500], body[:body_limit]) if part)


def _score_output(values):
    scores = np.asarray(values, dtype=np.float32)
    if scores.ndim == 2:
        if scores.shape[1] == 2:
            scores = scores[:, 1] - scores[:, 0]
        elif scores.shape[1] == 1:
            scores = scores[:, 0]
        else:
            raise ValueError("Qwen reranker returned an unsupported score shape")
    if scores.ndim != 1 or not np.isfinite(scores).all():
        raise ValueError("Qwen reranker returned invalid scores")
    return scores


def rerank_pairs(articles, pairs, *, model=None):
    """Return same-event relevance scores without making a merge decision."""
    global _LAST_RUN_STATS
    if not pairs:
        _LAST_RUN_STATS = {
            "items": 0,
            "inference_seconds": 0.0,
            "items_per_second": 0.0,
            "batch_size_counts": {},
            "oom_retries": 0,
            "model_load_seconds": _LOAD_SECONDS,
        }
        return []
    own_model = model is None
    model = model or _load_model()
    started = time.perf_counter()
    prepared = [
        (_text(articles[a]), _text(articles[b]))
        for a, b in pairs
    ]
    batch_size = min(INITIAL_BATCH_SIZE, MAX_AUTO_BATCH_SIZE)
    effective_max_batch_size = MAX_AUTO_BATCH_SIZE
    scores = []
    retries = 0
    previous_items_per_second = None
    batch_sizes = []
    try:
        offset = 0
        while offset < len(prepared):
            current_size = min(batch_size, len(prepared) - offset)
            rows = prepared[offset : offset + current_size]
            while True:
                batch_started = time.perf_counter()
                try:
                    output = model.predict(
                        rows,
                        batch_size=current_size,
                        show_progress_bar=False,
                        prompt_name="query",
                    )
                    values = _score_output(output)
                    if len(values) != len(rows):
                        raise ValueError("Qwen reranker returned the wrong number of scores")
                    scores.extend(float(value) for value in values)
                    batch_sizes.append(len(rows))
                    offset += len(rows)
                    elapsed = time.perf_counter() - batch_started
                    throughput = len(rows) / max(elapsed, 1e-9)
                    batch_size = runtime.next_batch_size(
                        current_size,
                        effective_max_batch_size,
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
                    effective_max_batch_size = min(
                        effective_max_batch_size,
                        current_size,
                    )
                    batch_size = min(batch_size, effective_max_batch_size)
                    rows = prepared[offset : offset + current_size]
                    runtime.empty_gpu_cache()
                    print(
                        "[GPU OOM RETRY] "
                        + json.dumps(
                            {
                                "stage": "qwen_reranker",
                                "model": _ACTUAL_MODEL_ID,
                                "retry": retries,
                                "next_batch_size": current_size,
                            },
                            ensure_ascii=False,
                        )
                    )
    finally:
        inference_seconds = time.perf_counter() - started
        batch_size_counts = {
            str(size): batch_sizes.count(size)
            for size in sorted(set(batch_sizes))
        }
        _LAST_RUN_STATS = {
            "items": len(scores),
            "inference_seconds": round(inference_seconds, 4),
            "items_per_second": round(
                len(scores) / max(inference_seconds, 1e-9),
                2,
            ),
            "batch_size_counts": batch_size_counts,
            "max_batch_size": max(batch_sizes, default=0),
            "oom_retries": retries,
            "model_load_seconds": _LOAD_SECONDS,
        }
        if own_model:
            runtime.log_gpu_stage(
                stage="rerank",
                model=_ACTUAL_MODEL_ID,
                load_seconds=_LOAD_SECONDS,
                duration_seconds=inference_seconds,
                items=len(pairs),
                retries=retries,
                batch_size=_LAST_RUN_STATS["max_batch_size"],
                extra={
                    "revision": _ACTUAL_REVISION,
                    "batch_size_counts": batch_size_counts,
                    "items_per_second": _LAST_RUN_STATS["items_per_second"],
                },
            )
            release_model()
    return scores


def release_model():
    """Keep reranker weights in CPU RAM while releasing GPU memory."""
    global _MODEL_LEASE
    model = _MODEL
    lease = _MODEL_LEASE
    if model is not None and runtime.model_device(model).startswith("cuda"):
        runtime.move_model(model, "cpu")
    _MODEL_LEASE = None
    if lease is not None:
        lease.__exit__(None, None, None)
