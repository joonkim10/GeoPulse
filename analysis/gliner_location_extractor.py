"""로컬 GLiNER 모델로 사건별 위치 후보를 추출한다."""

import math
import json
import os
import re
import time
from functools import lru_cache


MODEL_ID = os.getenv("GEOPULSE_GLINER_MODEL", "EmergentMethods/gliner_large_news-v2.1")
LEGACY_MODEL_ID = "EmergentMethods/gliner_medium_news-v2.1"
LABELS = ("location",)
CHUNK_CHARS = 1200
TEXT_FIELDS = ("title", "summary", "incipit", "lead", "body", "content")
_MODEL_LEASE = None


def _bounded_int(name, default, minimum, maximum):
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        value = default
    return min(maximum, max(minimum, value))


@lru_cache(maxsize=1)
def _load_model():
    global _MODEL_LEASE
    from preprocessing import local_model_runtime as runtime
    selected = MODEL_ID if runtime.enabled() else LEGACY_MODEL_ID
    print(f"[MODEL] gliner initializing model={selected}", flush=True)
    from gliner import GLiNER
    device = runtime.preferred_device()
    if device != "cuda" and os.getenv("GEOPULSE_GPU_REQUIRED", "1").strip().lower() not in {
        "0", "false", "no", "off",
    }:
        raise RuntimeError("CUDA is required for local GLiNER inference")
    lease = runtime.gpu_model_lease("gliner_location", device=device)
    lease.__enter__()
    started = time.perf_counter()
    try:
        model = GLiNER.from_pretrained(selected)
    except Exception:
        if selected == LEGACY_MODEL_ID:
            lease.__exit__(None, None, None)
            raise
        selected = LEGACY_MODEL_ID
        print(f"[MODEL] gliner fallback model={selected}", flush=True)
        try:
            runtime.empty_gpu_cache()
            model = GLiNER.from_pretrained(selected)
        except Exception:
            lease.__exit__(None, None, None)
            raise
    try:
        if hasattr(model, "to"):
            import torch
            model = model.to(
                device=device,
                dtype=torch.bfloat16 if device == "cuda" else torch.float32,
            )
    except Exception:
        lease.__exit__(None, None, None)
        raise
    model._geopulse_model_id = selected
    print(f"[MODEL] gliner ready model={selected} seconds={time.perf_counter() - started:.2f}", flush=True)
    _MODEL_LEASE = lease
    runtime.log_gpu_stage(
        stage="model_load",
        model=selected,
        load_seconds=time.perf_counter() - started,
        extra={"precision": "bf16" if device == "cuda" else "fp32"},
    )
    return model


def _threshold():
    try:
        return min(1.0, max(0.0, float(os.getenv("LOCATION_GLINER_THRESHOLD", "0.5"))))
    except ValueError:
        return 0.5


def _chunks(event):
    max_chunks = _bounded_int("LOCATION_GLINER_MAX_CHUNKS", 12, 1, 64)
    seen = set()
    chunks = []
    documents = [*(event.get("articles") or []), event]
    for document in documents:
        article_id = document.get("uuid") or document.get("article_id")
        text = " ".join(
            str(document[field]).strip()
            for field in TEXT_FIELDS
            if document.get(field)
        )
        text = re.sub(r"\s+", " ", text).strip()
        if not text or text.casefold() in seen:
            continue
        seen.add(text.casefold())

        while text and len(chunks) < max_chunks:
            if len(text) <= CHUNK_CHARS:
                piece, text = text, ""
            else:
                boundary = text.rfind(" ", 0, CHUNK_CHARS + 1)
                if boundary < CHUNK_CHARS // 2:
                    boundary = CHUNK_CHARS
                piece, text = text[:boundary], text[boundary:].lstrip()
            if piece.strip():
                chunks.append((piece.strip(), article_id))
        if len(chunks) >= max_chunks:
            break
    return chunks


def extract_candidates(events, *, model=None):
    """모든 사건의 뉴스 텍스트를 묶어 한 번에 로컬 추론하고 사건별 결과를 반환한다."""
    from preprocessing import local_model_runtime as runtime

    results = [
        {
            "model": MODEL_ID,
            "status": "no_input",
            "chunks_scanned": 0,
            "failed_chunks": 0,
            "error_types": [],
            "candidates": [],
        }
        for _ in events
    ]
    work = []
    for event_index, event in enumerate(events):
        for text, article_id in _chunks(event):
            work.append((event_index, text, article_id))
    if not work:
        return results

    own_model = model is None
    try:
        model = model or _load_model()
    except Exception as exc:
        error_type = type(exc).__name__
        for event_index, _, _ in work:
            row = results[event_index]
            row["failed_chunks"] += 1
            row["error_types"].append(error_type)
            row["status"] = "failed"
        return results
    model_id = getattr(model, "_geopulse_model_id", MODEL_ID)
    for row in results:
        row["model"] = model_id

    batch_size = _bounded_int("LOCATION_GLINER_BATCH_SIZE", 8, 1, 32)
    max_batch_size = _bounded_int("LOCATION_GLINER_MAX_BATCH_SIZE", 16, batch_size, 64)
    threshold = _threshold()
    retries = 0
    failed_batch_count = 0
    inference_started = time.perf_counter()
    current_batch_size = min(batch_size, max_batch_size)
    previous_items_per_second = None
    try:
        offset = 0
        while offset < len(work):
            batch = work[offset : offset + current_batch_size]
            event_indices = {item[0] for item in batch}
            batch_started = time.perf_counter()
            try:
                predictions = model.inference(
                    [item[1] for item in batch], list(LABELS),
                    batch_size=len(batch), threshold=threshold,
                )
                if not isinstance(predictions, list) or len(predictions) != len(batch):
                    raise ValueError("invalid_prediction_count")
            except Exception as exc:
                if runtime.is_cuda_oom(exc) and len(batch) > 1:
                    retries += 1
                    current_batch_size = max(1, len(batch) // 2)
                    runtime.empty_gpu_cache()
                    print(
                        "[GPU OOM RETRY] "
                        + json.dumps(
                            {
                                "stage": "gliner_location",
                                "retry": retries,
                                "next_batch_size": current_batch_size,
                            },
                            ensure_ascii=False,
                        )
                    )
                    continue
                error_type = type(exc).__name__
                failed_batch_count += 1
                for event_index in event_indices:
                    row = results[event_index]
                    row["failed_chunks"] += sum(item[0] == event_index for item in batch)
                    row["error_types"].append(error_type)
                offset += len(batch)
                continue

            for (event_index, _, article_id), entities in zip(batch, predictions):
                row = results[event_index]
                row["chunks_scanned"] += 1
                row["status"] = "success"
                if not isinstance(entities, list):
                    continue
                by_name = {item["name"].casefold(): item for item in row["candidates"]}
                for entity in entities:
                    if not isinstance(entity, dict) or str(entity.get("label", "")).casefold() != "location":
                        continue
                    name = re.sub(r"\s+", " ", str(entity.get("text") or "")).strip()
                    try:
                        score = float(entity.get("score", 0))
                    except (TypeError, ValueError):
                        continue
                    if not name or len(name) > 120 or not math.isfinite(score) or score < threshold:
                        continue
                    key = name.casefold()
                    candidate = by_name.get(key)
                    if candidate is None:
                        candidate = {"name": name, "score": score, "article_ids": []}
                        by_name[key] = candidate
                        row["candidates"].append(candidate)
                    else:
                        candidate["score"] = max(candidate["score"], score)
                    if article_id and article_id not in candidate["article_ids"]:
                        candidate["article_ids"].append(article_id)
            offset += len(batch)
            elapsed = time.perf_counter() - batch_started
            throughput = len(batch) / max(elapsed, 1e-9)
            current_batch_size = runtime.next_batch_size(
                len(batch),
                max_batch_size,
                recent_items_per_second=throughput,
                previous_items_per_second=previous_items_per_second,
            )
            previous_items_per_second = throughput
    finally:
        if own_model and model is not None:
            model = None
            _load_model.cache_clear()
            runtime.empty_gpu_cache()
            lease = globals().get("_MODEL_LEASE")
            globals()["_MODEL_LEASE"] = None
            if lease is not None:
                lease.__exit__(None, None, None)

    runtime.log_gpu_stage(
        stage="gliner_location",
        model=model_id,
        duration_seconds=time.perf_counter() - inference_started,
        items=len(work),
        retries=retries,
        batch_size=current_batch_size,
        extra={"failed_batches": failed_batch_count},
    )
    for row in results:
        row["error_types"] = sorted(set(row["error_types"]))
        if row["failed_chunks"] and row["chunks_scanned"]:
            row["status"] = "partial_failure"
        elif row["failed_chunks"]:
            row["status"] = "failed"
    return results
