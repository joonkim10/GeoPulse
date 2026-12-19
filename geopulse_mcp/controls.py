"""HTTP rate, timeout, and access-log controls for the MCP endpoint."""

import asyncio
from collections import defaultdict, deque
import hashlib
import hmac
import json
import logging
import secrets
import time


LOGGER = logging.getLogger("geopulse.mcp.http")
WINDOW_SECONDS = 60
MAX_TRACKED_CLIENTS = 10_000
OUTCOME_WINDOW_SECONDS = 5 * 60
ALERT_WINDOW_SECONDS = 60
ALERT_THRESHOLD = 5
MAX_OUTCOME_EVENTS = 10_000
OUTCOME_CATEGORIES = ("2xx", "3xx", "4xx", "401", "403", "5xx")
ALERT_CATEGORIES = ("401", "403", "5xx")
LOGGABLE_PATHS = {
    "/mcp",
    "/.well-known/oauth-protected-resource",
    "/.well-known/oauth-protected-resource/mcp",
}


def _safe_log_path(path):
    """Never copy arbitrary path segments into logs."""
    return path if path in LOGGABLE_PATHS else "[other]"


class RequestGuardMiddleware:
    """Apply bounded per-process request limits without logging credentials."""

    def __init__(
        self,
        app,
        *,
        rate_limit_per_minute=120,
        timeout_seconds=30,
    ):
        self.app = app
        self.rate_limit_per_minute = rate_limit_per_minute
        self.timeout_seconds = timeout_seconds
        self._requests = defaultdict(deque)
        self._client_key_secret = secrets.token_bytes(32)
        self._lock = asyncio.Lock()
        self._outcomes = deque(maxlen=MAX_OUTCOME_EVENTS)
        self._outcome_lock = asyncio.Lock()
        self._alerted_categories = set()

    def _client_key(self, client):
        """Return an opaque per-process key without retaining the client's IP."""
        if not client:
            return "unknown"
        address = str(client[0]).encode("utf-8", errors="replace")
        return hmac.new(
            self._client_key_secret,
            address,
            hashlib.sha256,
        ).hexdigest()

    @staticmethod
    def _outcome_category(status):
        if status in (401, 403):
            return str(status)
        if 500 <= status < 600:
            return "5xx"
        if 200 <= status < 300:
            return "2xx"
        if 300 <= status < 400:
            return "3xx"
        return "4xx"

    async def _record_outcome(self, status, now=None):
        """Keep bounded, non-identifying response outcomes and alert on bursts."""
        now = time.monotonic() if now is None else now
        category = self._outcome_category(status)
        async with self._outcome_lock:
            while (
                self._outcomes
                and now - self._outcomes[0][0] >= OUTCOME_WINDOW_SECONDS
            ):
                self._outcomes.popleft()
            self._outcomes.append((now, category))

            counts = {
                item: sum(
                    event_category == item
                    and now - occurred_at < ALERT_WINDOW_SECONDS
                    for occurred_at, event_category in self._outcomes
                )
                for item in ALERT_CATEGORIES
            }
            for item in ALERT_CATEGORIES:
                if counts[item] >= ALERT_THRESHOLD:
                    if item not in self._alerted_categories:
                        LOGGER.warning(
                            "MCP repeated request failures category=%s count=%s "
                            "window_seconds=%s",
                            item,
                            counts[item],
                            ALERT_WINDOW_SECONDS,
                        )
                        self._alerted_categories.add(item)
                else:
                    self._alerted_categories.discard(item)

    async def health_summary(self):
        """Return fixed-category counts from the bounded in-memory window."""
        now = time.monotonic()
        async with self._outcome_lock:
            while (
                self._outcomes
                and now - self._outcomes[0][0] >= OUTCOME_WINDOW_SECONDS
            ):
                self._outcomes.popleft()
            counts = dict.fromkeys(OUTCOME_CATEGORIES, 0)
            recent_failures = dict.fromkeys(ALERT_CATEGORIES, 0)
            for occurred_at, category in self._outcomes:
                if now - occurred_at < OUTCOME_WINDOW_SECONDS:
                    counts[category] += 1
                if (
                    category in recent_failures
                    and now - occurred_at < ALERT_WINDOW_SECONDS
                ):
                    recent_failures[category] += 1
            return {
                "window_seconds": OUTCOME_WINDOW_SECONDS,
                "alert_window_seconds": ALERT_WINDOW_SECONDS,
                "alert_threshold": ALERT_THRESHOLD,
                "counts": counts,
                "alerts": {
                    category: recent_failures[category] >= ALERT_THRESHOLD
                    for category in ALERT_CATEGORIES
                },
            }

    async def _allowed(self, key, now):
        async with self._lock:
            if len(self._requests) >= MAX_TRACKED_CLIENTS and key not in self._requests:
                # Evict the client with the oldest last request to bound memory.
                oldest_key = min(
                    self._requests,
                    key=lambda item: self._requests[item][-1]
                    if self._requests[item]
                    else now,
                )
                self._requests.pop(oldest_key, None)

            records = self._requests[key]
            while records and now - records[0] >= WINDOW_SECONDS:
                records.popleft()
            if len(records) >= self.rate_limit_per_minute:
                return False
            records.append(now)
            return True

    @staticmethod
    async def _send_json(send, status, payload, extra_headers=()):
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        headers = [
            (b"content-type", b"application/json; charset=utf-8"),
            (b"content-length", str(len(body)).encode("ascii")),
            (b"cache-control", b"no-store"),
            (b"x-content-type-options", b"nosniff"),
        ]
        headers.extend(extra_headers)
        await send({
            "type": "http.response.start",
            "status": status,
            "headers": headers,
        })
        await send({
            "type": "http.response.body",
            "body": body,
        })

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        client_key = self._client_key(scope.get("client"))
        now = time.monotonic()
        if not await self._allowed(client_key, now):
            await self._send_json(
                send,
                429,
                {"error": "rate_limit_exceeded", "retry_after_seconds": 60},
                extra_headers=((b"retry-after", b"60"),),
            )
            await self._record_outcome(429)
            LOGGER.warning(
                "Rejected MCP HTTP request due to rate limit method=%s path=%s",
                scope.get("method", ""),
                _safe_log_path(scope.get("path", "")),
            )
            return

        if (
            scope.get("method") == "GET"
            and scope.get("path") == "/mcp"
        ):
            # This stateless service has no server-initiated event stream.
            # Streamable HTTP permits a server to reject GET with 405.
            await self._send_json(
                send,
                405,
                {"error": "server_initiated_stream_not_supported"},
                extra_headers=((b"allow", b"POST"),),
            )
            await self._record_outcome(405)
            LOGGER.info(
                "MCP HTTP request method=GET path=/mcp status=405"
            )
            return

        status_code = 500
        response_started = False

        async def tracked_send(message):
            nonlocal status_code, response_started
            if message.get("type") == "http.response.start":
                status_code = message.get("status", status_code)
                response_started = True
            await send(message)

        try:
            async with asyncio.timeout(self.timeout_seconds):
                await self.app(scope, receive, tracked_send)
        except TimeoutError:
            if not response_started:
                await self._send_json(
                    send,
                    504,
                    {"error": "request_timeout"},
                )
            status_code = 504
        except Exception as error:
            LOGGER.error(
                "MCP HTTP request failed (%s) method=%s path=%s",
                type(error).__name__,
                scope.get("method", ""),
                _safe_log_path(scope.get("path", "")),
            )
            if not response_started:
                await self._send_json(
                    send,
                    500,
                    {"error": "internal_server_error"},
                )
            status_code = 500
        finally:
            await self._record_outcome(status_code)
            LOGGER.info(
                "MCP HTTP request method=%s path=%s status=%s",
                scope.get("method", ""),
                _safe_log_path(scope.get("path", "")),
                status_code,
            )
