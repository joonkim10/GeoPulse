"""Shared, lazy local-model loading and GPU memory helpers.

Hugging Face artifacts live below the workspace so model downloads survive
process restarts on persistent deployments. Models are loaded only when their
pipeline stage starts and can be explicitly evicted between stages.
"""

import gc
import os
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
MODEL_CACHE_DIR = Path(os.getenv("GEOPULSE_MODEL_CACHE", ROOT / "data" / "models"))
MODEL_CACHE_DIR.mkdir(parents=True, exist_ok=True)
os.environ.setdefault("HF_HOME", str(MODEL_CACHE_DIR / "huggingface"))
os.environ.setdefault("HUGGINGFACE_HUB_CACHE", str(Path(os.environ["HF_HOME"]) / "hub"))
os.environ.setdefault("TRANSFORMERS_CACHE", str(Path(os.environ["HF_HOME"]) / "hub"))


def enabled():
    return os.getenv("GEOPULSE_LOCAL_MODELS", "1").strip().lower() not in {"0", "false", "no", "off"}


def preferred_device():
    try:
        import torch
        if torch.cuda.is_available():
            return "cuda"
    except (ImportError, RuntimeError):
        pass
    return "cpu"


def release(model=None):
    if model is not None:
        del model
    gc.collect()
    try:
        import torch
        if torch.cuda.is_available():
            torch.cuda.synchronize()
            torch.cuda.empty_cache()
            torch.cuda.ipc_collect()
    except (ImportError, RuntimeError):
        pass


def memory_snapshot():
    try:
        import torch
        if torch.cuda.is_available():
            return {
                "allocated_bytes": int(torch.cuda.memory_allocated()),
                "reserved_bytes": int(torch.cuda.memory_reserved()),
                "peak_allocated_bytes": int(torch.cuda.max_memory_allocated()),
            }
    except (ImportError, RuntimeError):
        pass
    return {"allocated_bytes": 0, "reserved_bytes": 0, "peak_allocated_bytes": 0}
