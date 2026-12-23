"""Server-side RunPod Pod controls and backend health probes."""

from dataclasses import dataclass
import json
import os
import re
import socket
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit, urlunsplit
from urllib.request import Request, urlopen


RUNPOD_API_BASE_URL = "https://rest.runpod.io/v1"
RUNPOD_REQUEST_TIMEOUT_SECONDS = 10
BACKEND_HEALTH_TIMEOUT_SECONDS = 3
MAX_RESPONSE_BYTES = 1024 * 1024
POD_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{3,100}$")
ALLOWED_ACTIONS = {"start", "stop", "restart"}


class RunPodControlError(Exception):
    """Safe error that can be returned to an authenticated dashboard user."""

    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class RunPodConfig:
    api_key: str
    pod_id: str

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        api_key = env.get("RUNPOD_API_KEY", "").strip()
        pod_id = env.get("RUNPOD_POD_ID", "").strip()
        if not api_key or not pod_id:
            raise RunPodControlError(
                "RunPod 관리 설정이 없습니다. RUNPOD_API_KEY와 RUNPOD_POD_ID를 설정하세요.",
                503,
            )
        if len(api_key) > 512 or any(char.isspace() for char in api_key):
            raise RunPodControlError("RunPod API 설정을 확인할 수 없습니다.", 503)
        if not POD_ID_PATTERN.fullmatch(pod_id):
            raise RunPodControlError("RUNPOD_POD_ID 형식이 올바르지 않습니다.", 503)
        return cls(api_key=api_key, pod_id=pod_id)


def _response_error(status, body):
    """Map RunPod responses to safe messages; never return provider bodies."""
    text = body.decode("utf-8", "ignore").lower()
    if status in {401, 403}:
        return RunPodControlError("RunPod API 인증에 실패했습니다. 관리자 서버 설정을 확인하세요.", 502)
    if status == 404:
        return RunPodControlError("RunPod Pod를 찾을 수 없습니다. RUNPOD_POD_ID를 확인하세요.", 404)
    if status in {409, 422} or any(
        phrase in text
        for phrase in ("no instances available", "insufficient capacity", "gpu unavailable", "gpu capacity")
    ):
        return RunPodControlError(
            "RunPod에서 요청한 Pod 또는 GPU를 사용할 수 없습니다. GPU 용량과 Pod 상태를 확인하세요.",
            409,
        )
    if status == 429:
        return RunPodControlError("RunPod API 요청 한도에 도달했습니다. 잠시 후 다시 시도하세요.", 503)
    if status >= 500:
        return RunPodControlError("RunPod 서비스에서 오류가 발생했습니다. 잠시 후 다시 시도하세요.", 503)
    return RunPodControlError("RunPod 요청이 거부되었습니다. Pod 설정을 확인하세요.", 502)


def _decode_json(body):
    if len(body) > MAX_RESPONSE_BYTES:
        raise RunPodControlError("RunPod 응답이 허용 크기를 초과했습니다.", 502)
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise RunPodControlError("RunPod 응답 형식을 확인할 수 없습니다.", 502) from None
    if not isinstance(payload, dict):
        raise RunPodControlError("RunPod 응답 형식을 확인할 수 없습니다.", 502)
    return payload


def _request(method, path, *, api_key, body=None, opener=None, timeout=None):
    endpoint = f"{RUNPOD_API_BASE_URL}{path}"
    headers = {
        "Accept": "application/json",
        "Authorization": f"Bearer {api_key}",
    }
    payload = None
    if body is not None:
        payload = json.dumps(body, separators=(",", ":")).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = Request(endpoint, data=payload, headers=headers, method=method)
    send = opener or urlopen
    try:
        response = send(
            request,
            timeout=RUNPOD_REQUEST_TIMEOUT_SECONDS if timeout is None else timeout,
        )
        with response:
            status = response.status
            response_body = response.read(MAX_RESPONSE_BYTES + 1)
    except HTTPError as error:
        try:
            response_body = error.read(8192)
        except OSError:
            response_body = b""
        raise _response_error(error.code, response_body) from None
    except (TimeoutError, socket.timeout):
        raise RunPodControlError("RunPod API 응답 시간이 초과되었습니다.", 504) from None
    except URLError as error:
        if isinstance(error.reason, (TimeoutError, socket.timeout)):
            raise RunPodControlError("RunPod API 응답 시간이 초과되었습니다.", 504) from None
        raise RunPodControlError("RunPod API에 연결할 수 없습니다.", 502) from None
    except OSError:
        raise RunPodControlError("RunPod API에 연결할 수 없습니다.", 502) from None
    if status < 200 or status >= 300:
        raise _response_error(status, response_body)
    if not response_body:
        return {}
    return _decode_json(response_body)


def _pod_from_response(payload):
    pod = payload.get("pod")
    return pod if isinstance(pod, dict) else payload


def _clean_text(value, limit=160):
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value[:limit] if value else None


def normalize_pod(payload, pod_id):
    """Return only non-secret Pod metadata needed by the dashboard."""
    pod = _pod_from_response(payload)
    runtime = pod.get("runtime")
    runtime = runtime if isinstance(runtime, dict) else {}
    machine = pod.get("machine")
    machine = machine if isinstance(machine, dict) else {}
    raw_state = (
        pod.get("desiredStatus")
        or pod.get("status")
        or pod.get("desired_status")
        or "UNKNOWN"
    )
    state = _clean_text(raw_state, 40).upper() or "UNKNOWN"
    if runtime and state not in {"EXITED", "STOPPED", "TERMINATED"}:
        state = "RUNNING"

    gpu_names = []
    gpus = runtime.get("gpus")
    if isinstance(gpus, list):
        for gpu in gpus:
            if isinstance(gpu, dict):
                name = (
                    gpu.get("gpuType")
                    or gpu.get("name")
                    or gpu.get("gpu_type")
                    or gpu.get("productName")
                    or gpu.get("gpuTypeId")
                )
                cleaned = _clean_text(name)
                if cleaned and cleaned not in gpu_names:
                    gpu_names.append(cleaned)
    fallback_gpu = (
        pod.get("gpuType")
        or pod.get("gpuTypeId")
        or machine.get("gpuType")
        or machine.get("gpuTypeId")
    )
    fallback_gpu = _clean_text(fallback_gpu)
    if fallback_gpu and fallback_gpu not in gpu_names:
        gpu_names.append(fallback_gpu)
    gpu_type_ids = pod.get("gpuTypeIds")
    if isinstance(gpu_type_ids, list):
        for gpu_type in gpu_type_ids:
            cleaned = _clean_text(gpu_type)
            if cleaned and cleaned not in gpu_names:
                gpu_names.append(cleaned)

    uptime = runtime.get("uptimeInSeconds")
    if type(uptime) is not int or uptime < 0:
        uptime = None
    gpu_count = pod.get("gpuCount")
    if type(gpu_count) is not int or gpu_count < 0:
        gpu_count = len(gpus) if isinstance(gpus, list) else (1 if gpu_names else 0)

    return {
        "id": pod_id,
        "name": _clean_text(pod.get("name")),
        "state": state,
        "desired_status": _clean_text(raw_state, 40),
        "gpu_names": gpu_names,
        "gpu_count": gpu_count,
        "uptime_seconds": uptime,
        "last_status_change": _clean_text(
            pod.get("lastStatusChange") or pod.get("last_status_change")
        ),
    }


def _pod_path(pod_id):
    return f"/pods/{quote(pod_id, safe='')}"


def get_pod(env=None, *, opener=None):
    config = RunPodConfig.from_env(env)
    payload = _request(
        "GET",
        _pod_path(config.pod_id),
        api_key=config.api_key,
        opener=opener,
    )
    return normalize_pod(payload, config.pod_id)


def perform_pod_action(action, *, env=None, opener=None):
    if action not in ALLOWED_ACTIONS:
        raise RunPodControlError("지원하지 않는 Pod 동작입니다.", 404)
    config = RunPodConfig.from_env(env)
    payload = _request(
        "POST",
        f"{_pod_path(config.pod_id)}/{action}",
        api_key=config.api_key,
        body={},
        opener=opener,
    )
    pod = normalize_pod(payload, config.pod_id) if payload else {
        "id": config.pod_id,
        "state": "REQUESTED",
        "name": None,
        "gpu_names": [],
        "gpu_count": 0,
        "uptime_seconds": None,
        "desired_status": None,
        "last_status_change": None,
    }
    return {"action": action, "pod": pod}


def configured_backend_url(env=None):
    env = os.environ if env is None else env
    explicit = (
        env.get("RUNPOD_BACKEND_URL", "").strip()
        or env.get("GEOPULSE_BACKEND_URL", "").strip()
    )
    if explicit:
        return explicit
    pod_id = env.get("RUNPOD_POD_ID", "").strip()
    if not POD_ID_PATTERN.fullmatch(pod_id):
        return None
    try:
        port = int(env.get("RUNPOD_BACKEND_PORT", "8000"))
    except (TypeError, ValueError):
        return None
    if not 1 <= port <= 65535:
        return None
    return f"https://{pod_id}-{port}.proxy.runpod.net"


def get_connection_config(*, env=None, auth_configured=False):
    """Expose configuration presence and routing mode, never credential values."""
    env = os.environ if env is None else env
    api_key_configured = bool(env.get("RUNPOD_API_KEY", "").strip())
    pod_id = env.get("RUNPOD_POD_ID", "").strip()
    pod_id_configured = bool(POD_ID_PATTERN.fullmatch(pod_id))
    override = (
        env.get("RUNPOD_BACKEND_URL", "").strip()
        or env.get("GEOPULSE_BACKEND_URL", "").strip()
    )
    if override:
        backend_route = "custom"
        backend_port = None
    else:
        backend_route = (
            "runpod_proxy"
            if pod_id_configured and configured_backend_url(env)
            else "unavailable"
        )
        try:
            backend_port = (
                int(env.get("RUNPOD_BACKEND_PORT", "8000"))
                if backend_route == "runpod_proxy"
                else None
            )
        except (TypeError, ValueError):
            backend_port = None
            backend_route = "unavailable"
    return {
        "configured": api_key_configured and pod_id_configured,
        "api_key_configured": api_key_configured,
        "pod_id_configured": pod_id_configured,
        "backend_route": backend_route,
        "backend_port": backend_port,
        "auth_configured": auth_configured is True,
    }


def _health_url(backend_url):
    try:
        parsed = urlsplit(backend_url)
        local_http = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        if (
            parsed.scheme not in ({"http", "https"} if local_http else {"https"})
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            return None
        base_path = parsed.path.rstrip("/")
        return urlunsplit((
            parsed.scheme,
            parsed.netloc,
            f"{base_path}/healthz",
            "",
            "",
        ))
    except ValueError:
        return None


def probe_backend(backend_url, *, opener=None):
    if not backend_url:
        return {"healthy": False, "status": "not_configured"}
    health_url = _health_url(backend_url)
    if not health_url:
        return {"healthy": False, "status": "invalid_url"}
    request = Request(health_url, headers={"Accept": "application/json"}, method="GET")
    send = opener or urlopen
    try:
        response = send(request, timeout=BACKEND_HEALTH_TIMEOUT_SECONDS)
        with response:
            if response.status != 200:
                return {"healthy": False, "status": "unavailable"}
            payload = _decode_json(response.read(MAX_RESPONSE_BYTES + 1))
    except (HTTPError, TimeoutError, socket.timeout):
        return {"healthy": False, "status": "unavailable"}
    except (URLError, OSError):
        return {"healthy": False, "status": "unavailable"}
    if payload.get("status") == "ok" and payload.get("service") == "geopulse-backend":
        return {"healthy": True, "status": "healthy"}
    return {"healthy": False, "status": "not_ready"}


def get_control_status(
    *,
    env=None,
    backend_url=None,
    pipeline_active=None,
    opener=None,
):
    env = os.environ if env is None else env
    configured = bool(
        env.get("RUNPOD_API_KEY", "").strip()
        and env.get("RUNPOD_POD_ID", "").strip()
    )
    pod = None
    api_status = "not_configured"
    error = None
    if configured:
        try:
            pod = get_pod(env, opener=opener)
            api_status = "connected"
        except RunPodControlError as exception:
            api_status = "error"
            error = str(exception)

    backend_url = backend_url or configured_backend_url(env)
    if pod and pod.get("state") in {"STOPPED", "EXITED", "TERMINATED"}:
        backend = {"healthy": False, "status": "pod_stopped"}
    else:
        backend = probe_backend(backend_url, opener=opener)
    return {
        "configured": configured,
        "api_status": api_status,
        "pod": pod,
        "backend": backend,
        "pipeline_active": pipeline_active,
        "error": error,
    }

