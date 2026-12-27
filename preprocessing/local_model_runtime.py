"""Shared, lazy local-model loading and GPU memory helpers.

Hugging Face artifacts live below the workspace so model downloads survive
process restarts on persistent deployments. Models are loaded only when their
pipeline stage starts and can be explicitly evicted between stages.
"""

import gc
import fcntl
import json
import os
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
MODEL_CACHE_DIR = Path(os.getenv("GEOPULSE_MODEL_CACHE", ROOT / "data" / "models"))
MODEL_CACHE_DIR.mkdir(parents=True, exist_ok=True)
GPU_LOCK_PATH = MODEL_CACHE_DIR / "gpu-inference.lock"
os.environ.setdefault("HF_HOME", str(MODEL_CACHE_DIR / "huggingface"))
os.environ.setdefault("HUGGINGFACE_HUB_CACHE", str(Path(os.environ["HF_HOME"]) / "hub"))
os.environ.setdefault("TRANSFORMERS_CACHE", str(Path(os.environ["HF_HOME"]) / "hub"))
_SERVER_CONTROL_LOCK = threading.RLock()
_LEASE_STATE_LOCK = threading.Lock()
_ACTIVE_LOCAL_MODEL_LEASES = 0


def local_llm_base_url():
    return os.getenv("GEOPULSE_LOCAL_LLM_BASE_URL", "").strip().rstrip("/")


def _gpu_management_enabled():
    value = os.getenv("GEOPULSE_LOCAL_LLM_GPU_MANAGEMENT", "1").strip().lower()
    return value not in {"0", "false", "no", "off"}


def _control_root():
    base = local_llm_base_url()
    if not base:
        return ""
    parsed = urllib.parse.urlsplit(base)
    path = parsed.path.rstrip("/")
    if path.endswith("/v1"):
        path = path[:-3]
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def _control_request(path, method="GET", *, timeout=20, payload=None):
    root = _control_root()
    if not root:
        return None
    headers = {"Accept": "application/json"}
    token = os.getenv("GEOPULSE_LOCAL_LLM_API_KEY", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = b"" if method == "POST" else None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        root + path,
        data=data,
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            content = response.read(64 * 1024)
            return json.loads(content) if content else {}
    except urllib.error.HTTPError as exc:
        # Never include the URL, request headers, or provider body in a log.
        raise RuntimeError(f"local inference server control returned HTTP {exc.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(
            f"local inference server control failed ({type(exc).__name__})"
        ) from None


def _server_is_sleeping():
    result = _control_request("/is_sleeping", timeout=10)
    if not isinstance(result, dict) or type(result.get("is_sleeping")) is not bool:
        raise RuntimeError("invalid local inference server sleep state")
    return result["is_sleeping"]


def _configured_sleep_level():
    value = os.getenv("GEOPULSE_LOCAL_LLM_SLEEP_LEVEL", "1").strip()
    if value not in {"1", "2"}:
        raise ValueError("GEOPULSE_LOCAL_LLM_SLEEP_LEVEL must be 1 or 2")
    return int(value)


def _co_resident_min_free_mb():
    value = os.getenv("GEOPULSE_LOCAL_LLM_CORESIDENT_MIN_FREE_MB", "26000")
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 26000


def _ensure_server_sleeping(*, force=False):
    if not local_llm_base_url() or not _gpu_management_enabled():
        return {"slept": False, "reason": "management_disabled"}
    with _SERVER_CONTROL_LOCK:
        free_memory_mb = free_vram_mb()
        minimum_free_mb = _co_resident_min_free_mb()
        if (
            not force
            and free_memory_mb is not None
            and free_memory_mb >= minimum_free_mb
        ):
            return {
                "slept": False,
                "reason": "vram_headroom",
                "free_vram_before_mb": free_memory_mb,
                "minimum_free_mb": minimum_free_mb,
            }
        already_sleeping = _server_is_sleeping()
        level = _configured_sleep_level()
        if not already_sleeping:
            _control_request(f"/sleep?level={level}", method="POST")
            if not _server_is_sleeping():
                raise RuntimeError("local inference server did not enter sleep mode")
        return {
            "slept": not already_sleeping,
            "reason": "forced" if force else "insufficient_vram_headroom",
            "sleep_level": level,
            "free_vram_before_mb": free_memory_mb,
            "minimum_free_mb": minimum_free_mb,
        }


def _ensure_server_awake():
    if not local_llm_base_url() or not _gpu_management_enabled():
        return False, 0.0
    started = time.perf_counter()
    woke = False
    with _SERVER_CONTROL_LOCK:
        if not _server_is_sleeping():
            return False, 0.0
        # LocalLLMLease is shared across processes. Serialize just the wake
        # sequence and recheck the state after waiting for another process.
        with GPU_LOCK_PATH.with_suffix(".wake.lock").open("a+b") as wake_lock:
            fcntl.flock(wake_lock.fileno(), fcntl.LOCK_EX)
            if not _server_is_sleeping():
                return False, 0.0
            level = _configured_sleep_level()
            print(f"[MODEL] local_llm waking sleep_level={level}", flush=True)
            if level == 2:
                # Level 2 discards parameters. Keep scheduling paused until
                # the checkpoint is loaded, before restoring the KV cache.
                _control_request("/wake_up?tags=weights", method="POST", timeout=120)
                print("[MODEL] local_llm reloading weights", flush=True)
                _control_request(
                    "/collective_rpc", method="POST", timeout=300,
                    payload={"method": "reload_weights"},
                )
            _control_request("/wake_up", method="POST", timeout=120)
            if _server_is_sleeping():
                raise RuntimeError("local inference server remained asleep after wake request")
            woke = True
            print(f"[MODEL] local_llm ready seconds={time.perf_counter() - started:.2f}", flush=True)
    return woke, time.perf_counter() - started


class GPUModelLease:
    """Exclusive local-GPU lease; sleep the optional vLLM server before use."""

    def __init__(self, stage, *, device="cuda", force_sleep=False):
        self.stage = stage
        self.device = device
        self.force_sleep = bool(force_sleep)
        self._lock_file = None
        self._started_at = None
        self._server_state = {}

    def __enter__(self):
        global _ACTIVE_LOCAL_MODEL_LEASES
        if self.device != "cuda":
            return self
        self._lock_file = GPU_LOCK_PATH.open("a+b")
        fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_EX)
        self._started_at = time.perf_counter()
        try:
            self._server_state = _ensure_server_sleeping(force=self.force_sleep)
        except Exception:
            self.__exit__(None, None, None)
            raise
        mode = (
            f"vllm_sleep_level_{self._server_state['sleep_level']}"
            if self._server_state.get("slept")
            or self._server_state.get("reason") == "insufficient_vram_headroom"
            or self._server_state.get("reason") == "forced"
            else "co_resident"
        )
        print(
            "[GPU LEASE] "
            + json.dumps(
                {
                    "stage": self.stage,
                    "mode": mode,
                    "server_sleep_management": bool(
                        local_llm_base_url() and _gpu_management_enabled()
                    ),
                    **self._server_state,
                },
                ensure_ascii=False,
            )
        )
        with _LEASE_STATE_LOCK:
            _ACTIVE_LOCAL_MODEL_LEASES += 1
        return self

    def __exit__(self, exc_type, exc, traceback):
        global _ACTIVE_LOCAL_MODEL_LEASES
        if self._lock_file is not None:
            with _LEASE_STATE_LOCK:
                _ACTIVE_LOCAL_MODEL_LEASES = max(0, _ACTIVE_LOCAL_MODEL_LEASES - 1)
            fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_UN)
            self._lock_file.close()
            self._lock_file = None
        return False


class LocalLLMLease:
    """Shared request lease; concurrent requests are allowed for vLLM batching."""

    def __init__(self):
        self._lock_file = None

    def __enter__(self):
        if not local_llm_base_url():
            return self
        self._lock_file = GPU_LOCK_PATH.open("a+b")
        fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_SH)
        try:
            woke, wake_seconds = _ensure_server_awake()
        except Exception:
            self.__exit__(None, None, None)
            raise
        if woke:
            log_gpu_stage(
                stage="local_llm_wake",
                model=os.getenv(
                    "GEOPULSE_LOCAL_LLM_MODEL",
                    "Qwen/Qwen3.5-27B-GPTQ-Int4",
                ),
                load_seconds=wake_seconds,
                extra={"sleep_mode": f"level_{_configured_sleep_level()}"},
            )
        return self

    def __exit__(self, exc_type, exc, traceback):
        if self._lock_file is not None:
            fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_UN)
            self._lock_file.close()
            self._lock_file = None
        return False


def gpu_model_lease(stage, *, device="cuda", force_sleep=False):
    return GPUModelLease(stage, device=device, force_sleep=force_sleep)


def local_llm_lease():
    return LocalLLMLease()


def sleep_local_inference_server():
    """Wait for local requests to finish and release vLLM weights from the GPU."""
    if not local_llm_base_url() or not _gpu_management_enabled():
        return
    lease = gpu_model_lease(
        "local_llm_release",
        device="cuda",
        force_sleep=True,
    )
    lease.__enter__()
    lease.__exit__(None, None, None)


def _current_process_has_model_lease():
    with _LEASE_STATE_LOCK:
        return _ACTIVE_LOCAL_MODEL_LEASES > 0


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


def model_device(model):
    """Best-effort device lookup for a torch module or SentenceTransformer."""
    device = getattr(model, "device", None)
    if device is not None:
        return str(device)
    try:
        return str(next(model.parameters()).device)
    except (AttributeError, StopIteration, TypeError):
        return "unknown"


def available_host_memory_bytes():
    """Use the tighter cgroup or host RAM limit when estimating safe headroom."""
    available = None
    try:
        values = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, raw = line.split(":", 1)
            if key in {"MemAvailable"}:
                values[key] = int(raw.split()[0]) * 1024
        available = values.get("MemAvailable")
    except (OSError, ValueError):
        pass
    try:
        limit = int(Path("/sys/fs/cgroup/memory.max").read_text().strip())
        current = int(Path("/sys/fs/cgroup/memory.current").read_text().strip())
        if limit > 0:
            cgroup_available = max(0, limit - current)
            available = cgroup_available if available is None else min(available, cgroup_available)
    except (OSError, ValueError):
        pass
    return available


def model_size_bytes(model):
    """Estimate parameter storage for a model before moving it into host RAM."""
    try:
        return sum(int(parameter.numel()) * int(parameter.element_size()) for parameter in model.parameters())
    except (AttributeError, TypeError, RuntimeError):
        return 0


def move_model(model, device):
    """Move a resident model safely and return its resulting device label."""
    if model is None:
        return "none"
    if device == "cpu" and model_device(model).startswith("cpu"):
        return "cpu"
    if device == "cpu":
        required = int(model_size_bytes(model) * 1.25)
        available = available_host_memory_bytes()
        if required and available is not None and available < required:
            raise MemoryError(
                f"insufficient host RAM for model offload: need {required} bytes, "
                f"available {available} bytes"
            )
    mover = getattr(model, "to", None)
    if not callable(mover):
        raise TypeError("resident model does not support device transfer")
    if device == "cpu":
        try:
            import torch
            if torch.cuda.is_available():
                torch.cuda.synchronize()
        except (ImportError, RuntimeError):
            pass
    mover(device)
    if device == "cpu":
        empty_gpu_cache()
    return model_device(model)


def release(model=None):
    if model is not None:
        del model
    empty_gpu_cache()


def empty_gpu_cache():
    gc.collect()
    try:
        import torch
        if torch.cuda.is_available():
            torch.cuda.synchronize()
            torch.cuda.empty_cache()
            torch.cuda.ipc_collect()
    except (ImportError, RuntimeError):
        pass


def is_cuda_oom(error):
    try:
        import torch

        if isinstance(error, torch.cuda.OutOfMemoryError):
            return True
    except (ImportError, AttributeError):
        pass
    message = str(error).casefold()
    return "out of memory" in message and ("cuda" in message or "gpu" in message)


def log_gpu_stage(
    *,
    stage,
    model,
    load_seconds=0,
    duration_seconds=0,
    items=0,
    retries=0,
    batch_size=None,
    extra=None,
):
    snapshot = memory_snapshot()
    utilization = None
    system_vram = {"used_mb": None, "total_mb": None}
    try:
        result = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=utilization.gpu,memory.used,memory.total",
                "--format=csv,noheader,nounits",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=1.5,
        )
        if result.returncode == 0:
            fields = [field.strip() for field in result.stdout.strip().splitlines()[0].split(",")]
            utilization = int(fields[0])
            system_vram = {
                "used_mb": int(fields[1]),
                "total_mb": int(fields[2]),
            }
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        pass
    payload = {
        "stage": stage,
        "model": model,
        "device": preferred_device(),
        "load_seconds": round(float(load_seconds or 0), 4),
        "duration_seconds": round(float(duration_seconds or 0), 4),
        "items": int(items or 0),
        "items_per_second": round(
            int(items or 0) / max(float(duration_seconds or 0), 1e-9), 2
        ),
        "batch_size": batch_size,
        "oom_retries": int(retries or 0),
        "gpu_utilization_percent": utilization,
        "system_vram": system_vram,
        "memory": snapshot,
    }
    if isinstance(extra, dict):
        payload.update(extra)
    print("[GPU STAGE] " + json.dumps(payload, ensure_ascii=False), flush=True)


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


def free_vram_mb():
    """Return free system VRAM without assuming the caller owns the CUDA process."""
    try:
        result = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=memory.free",
                "--format=csv,noheader,nounits",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=1.5,
        )
        if result.returncode == 0:
            return int(result.stdout.strip().splitlines()[0].strip())
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        pass
    return None


def next_batch_size(
    current,
    maximum,
    *,
    free_memory_mb=None,
    recent_items_per_second=None,
    previous_items_per_second=None,
):
    """Increase one step only when VRAM headroom and recent throughput allow it."""
    current = max(1, int(current))
    maximum = max(current, int(maximum))
    if current >= maximum:
        return current
    free_memory_mb = (
        free_vram_mb() if free_memory_mb is None else free_memory_mb
    )
    required_headroom = max(
        1024, int(os.getenv("GEOPULSE_GPU_BATCH_GROW_FREE_MB", "6000"))
    )
    if free_memory_mb is None or free_memory_mb < required_headroom:
        return current
    if (
        recent_items_per_second is not None
        and previous_items_per_second
        and recent_items_per_second < previous_items_per_second * 0.8
    ):
        return current
    return min(maximum, current + 1)


def cosine_matrix(left, right=None, *, stage="cosine_similarity"):
    """Compute normalized cosine matrices on CUDA when worthwhile, else NumPy."""
    import numpy as np

    left = np.asarray(left, dtype=np.float32)
    right = left if right is None else np.asarray(right, dtype=np.float32)
    if left.ndim != 2 or right.ndim != 2 or left.shape[1] != right.shape[1]:
        raise ValueError("Cosine matrices require compatible rank-2 arrays")
    if not len(left) or not len(right):
        return np.empty((len(left), len(right)), dtype=np.float32)

    operations = len(left) * len(right) * left.shape[1]
    gpu_minimum = max(
        0, int(os.getenv("GEOPULSE_SIMILARITY_GPU_MIN_OPERATIONS", "100000000"))
    )
    try:
        import torch
        if not torch.cuda.is_available():
            raise RuntimeError("CUDA unavailable")
    except (ImportError, RuntimeError):
        started = time.perf_counter()
        result = left @ right.T
        log_gpu_stage(
            stage=stage,
            model="none",
            duration_seconds=time.perf_counter() - started,
            items=len(left),
            extra={"matrix_device": "cpu", "operation_count": operations},
        )
        return result

    def gpu_compute():
        a = torch.from_numpy(np.ascontiguousarray(left)).to("cuda")
        b = a if right is left else torch.from_numpy(np.ascontiguousarray(right)).to("cuda")
        torch.cuda.synchronize()
        started = time.perf_counter()
        result = (a @ b.T).float().cpu().numpy()
        torch.cuda.synchronize()
        elapsed = time.perf_counter() - started
        del a, b
        empty_gpu_cache()
        return result, elapsed

    lease = None
    if not _current_process_has_model_lease():
        lease = gpu_model_lease(stage, device="cuda")
        lease.__enter__()
    try:
        if operations < gpu_minimum:
            cpu_start = time.perf_counter()
            cpu_result = left @ right.T
            cpu_seconds = time.perf_counter() - cpu_start
            gpu_result, gpu_seconds = gpu_compute()
            use_gpu = gpu_seconds < cpu_seconds
            result = gpu_result if use_gpu else cpu_result
            elapsed = gpu_seconds if use_gpu else cpu_seconds
            selected = "cuda" if use_gpu else "cpu"
            comparison = {
                "cpu_seconds": round(cpu_seconds, 6),
                "gpu_seconds": round(gpu_seconds, 6),
            }
        else:
            result, elapsed = gpu_compute()
            selected = "cuda"
            comparison = None
        log_gpu_stage(
            stage=stage,
            model="none",
            duration_seconds=elapsed,
            items=len(left),
            extra={
                "matrix_device": selected,
                "operation_count": operations,
                "cpu_gpu_comparison": comparison,
            },
        )
        return result
    finally:
        if lease is not None:
            lease.__exit__(None, None, None)
