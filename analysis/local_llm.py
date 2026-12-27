"""OpenAI-compatible local vLLM routing with JSON-schema and GPU coordination."""

import json
import os
import time
import urllib.error
import urllib.request
from types import SimpleNamespace

from openai import OpenAI

from preprocessing import local_model_runtime as runtime


DEFAULT_MODEL = "Qwen/Qwen3.5-27B-GPTQ-Int4"
DEFAULT_MAX_OUTPUT_TOKENS = 8192


def _max_output_tokens(requested=None):
    """Use the configured generation budget, with 8192 tokens as the starting point."""
    value = requested
    if value is None:
        value = os.getenv(
            "GEOPULSE_LOCAL_LLM_MAX_OUTPUT_TOKENS",
            str(DEFAULT_MAX_OUTPUT_TOKENS),
        )
    try:
        value = int(value)
    except (TypeError, ValueError):
        raise ValueError("local LLM max output tokens must be an integer") from None
    if value < 1:
        raise ValueError("local LLM max output tokens must be positive")
    return value


def _message_text(value):
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
            elif isinstance(getattr(item, "text", None), str):
                parts.append(item.text)
        return "".join(parts)
    return str(value)


def _tokenize_messages(messages, timeout, *, enable_thinking):
    """Ask the local vLLM tokenizer to count the exact chat template token budget."""
    root = runtime._control_root()
    if not root:
        raise RuntimeError("local vLLM control URL is not configured")
    body = json.dumps(
        {
            "model": model_id(),
            "messages": messages,
            "chat_template_kwargs": {"enable_thinking": bool(enable_thinking)},
        },
        ensure_ascii=False,
    ).encode("utf-8")
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    token = os.getenv("GEOPULSE_LOCAL_LLM_API_KEY", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(
        root + "/tokenize",
        data=body,
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            result = json.loads(response.read(64 * 1024))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(
            f"local vLLM tokenization returned HTTP {exc.code}"
        ) from None
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            f"local vLLM tokenization failed ({type(exc).__name__})"
        ) from None
    try:
        token_count = int(result["count"])
        context_limit = int(result["max_model_len"])
    except (KeyError, TypeError, ValueError):
        raise RuntimeError("local vLLM tokenizer returned invalid context metadata") from None
    if token_count < 0 or context_limit < 1:
        raise RuntimeError("local vLLM tokenizer returned invalid context metadata")
    return token_count, context_limit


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
    completion_details = getattr(usage, "completion_tokens_details", None)
    return SimpleNamespace(
        input_tokens=getattr(usage, "prompt_tokens", 0) or 0,
        output_tokens=getattr(usage, "completion_tokens", 0) or 0,
        input_tokens_details=SimpleNamespace(
            cached_tokens=getattr(details, "cached_tokens", 0) or 0
        ),
        output_tokens_details=SimpleNamespace(
            reasoning_tokens=getattr(completion_details, "reasoning_tokens", 0) or 0
        ),
        reasoning_tokens=getattr(completion_details, "reasoning_tokens", 0) or 0,
    )


class RoutedResponse:
    def __init__(
        self,
        *,
        response,
        provider,
        model,
        fallback_reason=None,
        context_limit=None,
        input_tokens=None,
        requested_output_tokens=None,
        allowed_output_tokens=None,
    ):
        self._response = response
        choice = response.choices[0]
        message = choice.message
        self.geopulse_finish_reason = getattr(choice, "finish_reason", None)
        self.status = (
            "incomplete"
            if self.geopulse_finish_reason == "length"
            else "completed"
        )
        self.content_text = _message_text(getattr(message, "content", None))
        self.reasoning_text = _message_text(
            getattr(message, "reasoning_content", None)
            or getattr(message, "reasoning", None)
        )
        # Structured JSON parsing always uses content. Reasoning remains a separate field.
        self.output_text = self.content_text
        self.usage = _usage(response)
        self.model = model
        self._request_id = getattr(response, "_request_id", None)
        self.geopulse_provider = provider
        self.geopulse_model = model
        self.geopulse_fallback_reason = fallback_reason
        self.geopulse_context_limit = context_limit
        self.geopulse_input_tokens = input_tokens
        self.geopulse_requested_output_tokens = requested_output_tokens
        self.geopulse_allowed_output_tokens = allowed_output_tokens

    def model_dump(self, *args, **kwargs):
        return {
            "status": self.status,
            "output_text": self.output_text,
            "usage": {
                "input_tokens": self.usage.input_tokens,
                "output_tokens": self.usage.output_tokens,
                "reasoning_tokens": self.usage.reasoning_tokens,
            },
            "model": self.model,
            "geopulse_provider": self.geopulse_provider,
            "geopulse_fallback_reason": self.geopulse_fallback_reason,
            "geopulse_finish_reason": self.geopulse_finish_reason,
            "geopulse_context_limit": self.geopulse_context_limit,
            "geopulse_input_tokens": self.geopulse_input_tokens,
            "geopulse_requested_output_tokens": self.geopulse_requested_output_tokens,
            "geopulse_allowed_output_tokens": self.geopulse_allowed_output_tokens,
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

    def close(self):
        """Close the HTTP transport owned by this Responses adapter."""
        self._local.close()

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
        requested_output_tokens = _max_output_tokens(
            request.get("max_output_tokens")
        )
        context_limit = None
        input_tokens = None
        allowed_output_tokens = requested_output_tokens
        kwargs = {
            "model": model_id(),
            "messages": messages,
            "temperature": 0,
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
            input_tokens, context_limit = _tokenize_messages(
                messages,
                self.timeout,
                enable_thinking=reasoning_enabled(effort),
            )
            allowed_output_tokens = min(
                requested_output_tokens,
                context_limit - input_tokens,
            )
            if allowed_output_tokens < 1:
                raise ValueError(
                    "local LLM input leaves no token budget for a response"
                )
            kwargs["max_tokens"] = allowed_output_tokens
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
                    "reasoning_tokens": usage.reasoning_tokens,
                    "reasoning_effort": effort or "none",
                    "context_limit": context_limit,
                    "tokenized_input_tokens": input_tokens,
                    "requested_output_tokens": requested_output_tokens,
                    "allowed_output_tokens": allowed_output_tokens,
                },
            )
            return RoutedResponse(
                response=response,
                provider="local_vllm",
                model=model_id(),
                context_limit=context_limit,
                input_tokens=input_tokens,
                requested_output_tokens=requested_output_tokens,
                allowed_output_tokens=allowed_output_tokens,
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

    def close(self):
        """Match the OpenAI client lifecycle used by the location dispatcher."""
        self.responses.close()


def responses_client(timeout=120, *, allow_cloud_fallback=None):
    if configured():
        return LocalResponsesClient(
            timeout=timeout,
            allow_cloud_fallback=allow_cloud_fallback,
        )
    return _cloud_client(timeout=timeout)


class StructuredOutputError(ValueError):
    """Expose a safe diagnostic and usage even when generation can't be parsed."""

    def __init__(self, code, response):
        super().__init__(code)
        self.code = code
        self.usage = getattr(response, "usage", None)
        self.finish_reason = getattr(response, "geopulse_finish_reason", None)


def chat_json(
    system_prompt,
    user_input,
    schema,
    *,
    name="geopulse_result",
    reasoning="none",
    max_output_tokens=DEFAULT_MAX_OUTPUT_TOKENS,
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
        max_output_tokens=max_output_tokens,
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
    if getattr(response, "status", "completed") != "completed":
        finish_reason = getattr(response, "geopulse_finish_reason", None)
        if finish_reason == "length":
            raise StructuredOutputError("truncated_output", response)
        raise StructuredOutputError("incomplete_output", response)
    text = getattr(response, "output_text", None)
    if not isinstance(text, str) or not text.strip():
        raise StructuredOutputError("empty_output", response)
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        raise StructuredOutputError("invalid_json", response) from None
    return parsed, response
