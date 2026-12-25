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


@lru_cache(maxsize=1)
def _load_model():
    import torch
    from transformers import AutoModelForSequenceClassification, AutoTokenizer

    device = runtime.preferred_device()
    # 공개 모델은 만료된 환경 토큰이 있어도 익명으로 다운로드한다.
    # 사용자 지정 모델은 토큰 인증이 필요할 수 있으므로 기본 인증 동작을 유지한다.
    public_model = MODEL_ID == "Juanillaberia/articles-pairs-event-detection"
    options = {"cache_dir": str(runtime.MODEL_CACHE_DIR / "huggingface" / "hub")}
    if public_model:
        options["token"] = False
    tokenizer = AutoTokenizer.from_pretrained(MODEL_ID, **options)
    dtype = torch.float16 if device == "cuda" else torch.float32
    model = AutoModelForSequenceClassification.from_pretrained(
        MODEL_ID, **options, torch_dtype=dtype
    ).to(device)
    model.eval()
    return tokenizer, model, device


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
    bundle = _load_model()
    _load_model.cache_clear()
    runtime.release(bundle[1])

