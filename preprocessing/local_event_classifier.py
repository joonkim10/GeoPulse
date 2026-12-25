"""Batched ModernBERT inference for same-event news pair classification."""

import os
from functools import lru_cache

from preprocessing import local_model_runtime as runtime


MODEL_ID = os.getenv(
    "GEOPULSE_EVENT_MODEL",
    "Juanillaberia/articles-pairs-event-detection",
)
SAME_THRESHOLD = float(os.getenv("GEOPULSE_EVENT_SAME_THRESHOLD", "0.80"))
DIFFERENT_THRESHOLD = float(os.getenv("GEOPULSE_EVENT_DIFFERENT_THRESHOLD", "0.20"))
BATCH_SIZE = max(1, min(128, int(os.getenv("GEOPULSE_EVENT_BATCH_SIZE", "32"))))
MAX_LENGTH = max(32, min(512, int(os.getenv("GEOPULSE_EVENT_MAX_LENGTH", "128"))))
_MODEL_LEASE = None


@lru_cache(maxsize=1)
def _load_model():
    global _MODEL_LEASE
    import torch
    from transformers import AutoModelForSequenceClassification, AutoTokenizer

    device = runtime.preferred_device()
    if device != "cuda" and os.getenv("GEOPULSE_GPU_REQUIRED", "1").strip().lower() not in {
        "0", "false", "no", "off",
    }:
        raise RuntimeError("CUDA is required for local event classification")
    lease = runtime.gpu_model_lease("legacy_event_classifier", device=device)
    lease.__enter__()
    try:
        tokenizer = AutoTokenizer.from_pretrained(
            MODEL_ID, cache_dir=runtime.MODEL_CACHE_DIR / "huggingface"
        )
        dtype = torch.bfloat16 if device == "cuda" else torch.float32
        model = AutoModelForSequenceClassification.from_pretrained(
            MODEL_ID,
            cache_dir=runtime.MODEL_CACHE_DIR / "huggingface",
            torch_dtype=dtype,
        ).to(device)
        model.eval()
        _MODEL_LEASE = lease
        return tokenizer, model, device
    except Exception:
        lease.__exit__(None, None, None)
        raise


def _article_text(article):
    title = str(article.get("title") or "").strip()
    body = str(article.get("summary") or article.get("incipit") or article.get("lead") or "").strip()
    # The upstream model was trained on headline pairs. A short lead supplies
    # useful context while respecting its 128-token recommended input length.
    return " ".join(part for part in (title, body[:500]) if part)


def predict_pairs(articles, pairs, *, model_bundle=None):
    """Return (same-event probability, uncertainty) for each article index pair."""
    if not pairs:
        return []
    import torch

    tokenizer, model, device = model_bundle or _load_model()
    probabilities = []
    for start in range(0, len(pairs), BATCH_SIZE):
        batch = pairs[start : start + BATCH_SIZE]
        left = [_article_text(articles[i]) for i, _ in batch]
        right = [_article_text(articles[j]) for _, j in batch]
        tokens = tokenizer(
            left, right, padding=True, truncation=True,
            max_length=MAX_LENGTH, return_tensors="pt",
        ).to(device)
        with torch.inference_mode():
            logits = model(**tokens).logits
            probs = torch.softmax(logits.float(), dim=-1)[:, 1].cpu().tolist()
        probabilities.extend(float(p) for p in probs)
    return [
        (p, DIFFERENT_THRESHOLD < p < SAME_THRESHOLD)
        for p in probabilities
    ]


def release_model():
    """Evict the stage model so the next GPU stage can claim its VRAM."""
    from preprocessing import local_model_runtime as runtime

    if not _load_model.cache_info().currsize:
        return
    global _MODEL_LEASE
    bundle = _load_model()
    _load_model.cache_clear()
    tokenizer, model, _ = bundle
    bundle = None
    tokenizer = None
    model = None
    runtime.empty_gpu_cache()
    lease = _MODEL_LEASE
    _MODEL_LEASE = None
    if lease is not None:
        lease.__exit__(None, None, None)
