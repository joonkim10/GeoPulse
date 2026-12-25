"""OpenAI-compatible local vLLM routing with JSON-schema and GPU coordination."""

import json
import os
import time
from types import SimpleNamespace

from openai import OpenAI

from preprocessing import local_model_runtime as runtime


DEFAULT_MODEL = "Qwen/Qwen3.5-27B-GPTQ-Int4"


def configured():
    return bool(runtime.local_llm_base_url())


def model_id():
    return (
        os.getenv("GEOPULSE_LOCAL_LLM_MODEL", DEFAULT_MODEL).strip()
        or DEFAULT_MODEL
    )


def reasoning_enabled(effort):
    return str(effort or "").strip().lower() in {"low", "medium", "high"}


def identity(effort="none"):
    return {
        "provider": "local_vllm" if configured() else "openai",
        "model": model_id() if configured() else "",
        "reasoning_effort": effort or "none",
        "reasoning_enabled": reasoning_enabled(effort),
    }


def _as_text(value):
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def _request_item_count(value):
    try:
        parsed = json.loads(value) if isinstance(value, str) else value
        if isinstance(parsed, list):
            return max(1, len(parsed))
        if isinstance(parsed, dict):
            for key in ("pairs", "events", "articles", "results"):
                rows = parsed.get(key)
                if isinstance(rows, list):
                    return max(1, len(rows))
    except (TypeError, ValueError):
        pass
    if isinstance(value, str) and "Events:\n" in value:
        try:
            parsed = json.loads(value.split("Events:\n", 1)[1])
            if isinstance(parsed, list):
                return max(1, len(parsed))
            if isinstance(parsed, dict):
                return max(1, len(parsed.get("events", [])))
        except (TypeError, ValueError):
            pass
    return 1


def _usage(response):
    usage = getattr(response, "usage", None)
    details = getattr(usage, "prompt_tokens_details", None)
    return SimpleNamespace(
        input_tokens=getattr(usage, "prompt_tokens", 0) or 0,
        output_tokens=getattr(usage, "completion_tokens", 0) or 0,
        input_tokens_details=SimpleNamespace(
            cached_tokens=getattr(details, "cached_tokens", 0) or 0
        ),
        output_tokens_details=SimpleNamespace(reasoning_tokens=0),
    )


class RoutedResponse:
    def __init__(self, *, response, provider, model, fallback_reason=None):
        self._response = response
        self.status = "completed"
        self.output_text = response.choices[0].message.content or ""
        self.usage = _usage(response)
        self.model = model
        self._request_id = getattr(response, "_request_id", None)
        self.geopulse_provider = provider
        self.geopulse_model = model
        self.geopulse_fallback_reason = fallback_reason

    def model_dump(self, *args, **kwargs):
        return {
            "status": self.status,
            "output_text": self.output_text,
            "usage": {
                "input_tokens": self.usage.input_tokens,
                "output_tokens": self.usage.output_tokens,
            },
            "model": self.model,
            "geopulse_provider": self.geopulse_provider,
            "geopulse_fallback_reason": self.geopulse_fallback_reason,
        }


class RoutedCloudResponse:
    def __init__(self, response, error):
        self._response = response
        self.geopulse_provider = "openai_fallback"
        self.geopulse_model = getattr(response, "model", "")
        self.geopulse_fallback_reason = type(error).__name__

    def __getattr__(self, name):
        return getattr(self._response, name)

    def model_dump(self, *args, **kwargs):
        payload = self._response.model_dump(*args, **kwargs)
        payload["_geopulse_provider"] = self.geopulse_provider
        payload["_geopulse_model"] = self.geopulse_model
        payload["_geopulse_fallback_reason"] = self.geopulse_fallback_reason
        return payload


def _cloud_client(timeout=120):
    key = os.getenv("OPENAI_API_KEY", "").strip()
    if not key:
        raise RuntimeError("OPENAI_API_KEY is not configured for local-model fallback")
    return OpenAI(api_key=key, timeout=timeout, max_retries=0)


def _cloud_fallback_enabled():
    value = os.getenv("GEOPULSE_LOCAL_LLM_CLOUD_FALLBACK", "1").strip().lower()
    return value not in {"0", "false", "no", "off"}


class _Responses:
    def __init__(self, timeout, *, allow_cloud_fallback=None):
        self.timeout = timeout
        self.allow_cloud_fallback = (
            _cloud_fallback_enabled()
            if allow_cloud_fallback is None
            else bool(allow_cloud_fallback)
        )
        self._local = OpenAI(
            api_key=os.getenv("GEOPULSE_LOCAL_LLM_API_KEY", "local"),
            base_url=runtime.local_llm_base_url(),
            timeout=timeout,
            max_retries=0,
        )

    def create(self, **request):
        effort = (request.get("reasoning") or {}).get("effort", "none")
        schema_format = (request.get("text") or {}).get("format") or {}
        if request.get("tools"):
            return self._cloud_or_raise(
                request, RuntimeError("local vLLM route does not provide web tools")
            )

        system_prompt = request.get("instructions") or ""
        user_input = _as_text(request.get("input") or "")
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": user_input})
        kwargs = {
            "model": model_id(),
            "messages": messages,
            "temperature": 0,
            "max_tokens": int(request.get("max_output_tokens") or 4096),
            "extra_body": {
                "chat_template_kwargs": {
                    "enable_thinking": reasoning_enabled(effort),
                }
            },
        }
        if schema_format.get("type") == "json_schema":
            kwargs["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": schema_format.get("name", "geopulse_result"),
                    "strict": bool(schema_format.get("strict", True)),
                    "schema": schema_format.get("schema", {}),
                },
            }
        try:
            started = time.perf_counter()
            with runtime.local_llm_lease():
                response = self._local.chat.completions.create(**kwargs)
            duration = time.perf_counter() - started
            usage = _usage(response)
            runtime.log_gpu_stage(
                stage="local_llm_generation",
                model=model_id(),
                duration_seconds=duration,
                items=_request_item_count(request.get("input") or ""),
                extra={
                    "provider": "local_vllm",
                    "input_tokens": usage.input_tokens,
                    "output_tokens": usage.output_tokens,
                    "reasoning_effort": effort or "none",
                },
            )
            return RoutedResponse(
                response=response,
                provider="local_vllm",
                model=model_id(),
            )
        except Exception as exc:
            return self._cloud_or_raise(request, exc)

    def _cloud_or_raise(self, request, error):
        if not self.allow_cloud_fallback or not os.getenv("OPENAI_API_KEY", "").strip():
            raise error
        try:
            response = _cloud_client(self.timeout).responses.create(**request)
        except Exception:
            raise error
        return RoutedCloudResponse(response, error)


class LocalResponsesClient:
    """A Responses-shaped adapter over vLLM's OpenAI chat-completions endpoint."""

    def __init__(self, timeout=120, *, allow_cloud_fallback=None):
        self.base_url = runtime.local_llm_base_url()
        self.responses = _Responses(
            timeout,
            allow_cloud_fallback=allow_cloud_fallback,
        )


def responses_client(timeout=120, *, allow_cloud_fallback=None):
    if configured():
        return LocalResponsesClient(
            timeout=timeout,
            allow_cloud_fallback=allow_cloud_fallback,
        )
    return _cloud_client(timeout=timeout)


def chat_json(
    system_prompt,
    user_input,
    schema,
    *,
    name="geopulse_result",
    reasoning="none",
    timeout=120,
    allow_cloud_fallback=None,
):
    """Run one strict local JSON-schema chat completion without provider tools."""
    if not configured():
        raise RuntimeError("GEOPULSE_LOCAL_LLM_BASE_URL is not configured")
    response = _Responses(
        timeout,
        allow_cloud_fallback=allow_cloud_fallback,
    ).create(
        instructions=system_prompt,
        input=_as_text(user_input),
        reasoning={"effort": reasoning},
        max_output_tokens=4096,
        store=False,
        text={
            "format": {
                "type": "json_schema",
                "name": name,
                "strict": True,
                "schema": schema,
            }
        },
    )
    text = getattr(response, "output_text", None)
    if not isinstance(text, str) or not text.strip():
        raise ValueError("local model returned empty structured output")
    parsed = json.loads(text)
    return parsed, response
