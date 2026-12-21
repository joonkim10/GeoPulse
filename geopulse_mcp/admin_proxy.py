"""Proxy the public web/admin surface beside the deployed MCP route."""

import asyncio
import http.client
import json
import logging


LOGGER = logging.getLogger("geopulse.mcp.admin_proxy")
_HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}
_MAX_BODY_BYTES = 50 * 1024 * 1024


class AdminProxyMiddleware:
    """Send non-MCP HTTP requests to the loopback-only admin HTTP server."""

    def __init__(self, app, *, host="127.0.0.1", port=5001, timeout=120):
        self.app = app
        self.host = host
        self.port = port
        self.timeout = timeout

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or self._belongs_to_mcp(scope.get("path", "")):
            await self.app(scope, receive, send)
            return

        body = bytearray()
        more_body = True
        while more_body:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body.extend(message.get("body", b""))
            if len(body) > _MAX_BODY_BYTES:
                await self._respond(
                    send,
                    413,
                    b'{"error":"Request body is too large"}',
                    [(b"content-type", b"application/json; charset=utf-8")],
                )
                return
            more_body = message.get("more_body", False)

        try:
            status, response_headers, response_body = await asyncio.to_thread(
                self._request, scope, bytes(body)
            )
        except (OSError, TimeoutError, http.client.HTTPException) as error:
            LOGGER.warning("Admin proxy request failed (%s)", type(error).__name__)
            await self._respond(
                send,
                502,
                b'{"error":"Admin service is temporarily unavailable"}',
                [(b"content-type", b"application/json; charset=utf-8")],
            )
            return

        await self._respond(send, status, response_body, response_headers)

    @staticmethod
    def _belongs_to_mcp(path):
        return path == "/mcp" or path.startswith("/mcp/") or path.startswith(
            "/.well-known/"
        )

    def _request(self, scope, body):
        path = scope.get("raw_path") or scope.get("path", "/").encode("ascii")
        query = scope.get("query_string", b"")
        if query:
            path += b"?" + query
        headers = {}
        host_header = None
        for name, value in scope.get("headers", []):
            key = name.decode("latin-1")
            lowered = key.lower()
            if lowered in _HOP_BY_HOP or lowered == "content-length":
                continue
            if lowered == "host":
                host_header = value.decode("latin-1")
            else:
                headers[key] = value.decode("latin-1")
        if host_header:
            headers["Host"] = host_header

        connection = http.client.HTTPConnection(
            self.host, self.port, timeout=self.timeout
        )
        try:
            connection.request(
                scope.get("method", "GET"),
                path.decode("latin-1"),
                body=body or None,
                headers=headers,
            )
            response = connection.getresponse()
            response_body = response.read(_MAX_BODY_BYTES + 1)
            if len(response_body) > _MAX_BODY_BYTES:
                return (
                    502,
                    [(b"content-type", b"application/json; charset=utf-8")],
                    b'{"error":"Admin response is too large"}',
                )
            response_headers = [
                (name.lower().encode("latin-1"), value.encode("latin-1"))
                for name, value in response.getheaders()
                if name.lower() not in _HOP_BY_HOP
            ]
            return response.status, response_headers, response_body
        finally:
            connection.close()

    @staticmethod
    async def _respond(send, status, body, headers):
        response_headers = list(headers)
        if not any(name == b"content-length" for name, _ in response_headers):
            response_headers.append((b"content-length", str(len(body)).encode("ascii")))
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": response_headers,
            }
        )
        await send({"type": "http.response.body", "body": body})
