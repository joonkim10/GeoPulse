"""Standalone GeoPulse admin UI server and same-origin backend proxy."""

from http.client import HTTPConnection, HTTPSConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import sys
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request, urlopen

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from geopulse_mcp import admin_auth
from geopulse_mcp.admin_auth import AdminAuthError
from admin_dashboard.runpod_control import (
    RunPodControlError,
    configured_backend_url,
    get_connection_config,
    get_control_status,
    perform_pod_action,
)


MAX_PROXY_BODY_BYTES = 50 * 1024 * 1024
PROXY_TIMEOUT_SECONDS = 15
DEFAULT_ASSETS_DIR = Path(__file__).resolve().parent.parent / "web"
STATIC_ROUTES = {
    "/": "admin.html",
    "/admin": "admin.html",
    "/admin/": "admin.html",
    "/admin-auth/callback": "admin-auth-callback.html",
    "/admin-auth.js": "admin-auth.js",
    "/admin-runpod.js": "admin-runpod.js",
    "/admin.css": "admin.css",
    "/static/admin.css": "admin.css",
    "/admin.js": "admin.js",
    "/static/admin.js": "admin.js",
    "/files": "files.html",
    "/files/": "files.html",
    "/files.css": "files.css",
    "/files.js": "files.js",
    "/runpod-setup": "runpod-setup.html",
    "/runpod-setup/": "runpod-setup.html",
    "/runpod-setup.css": "runpod-setup.css",
    "/runpod-setup.js": "runpod-setup.js",
    "/logs": "logs.html",
    "/logs/": "logs.html",
    "/logs.css": "logs.css",
    "/logs.js": "logs.js",
    "/code": "code.html",
    "/code/": "code.html",
    "/code.css": "code.css",
    "/code.js": "code.js",
}
CONTENT_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
}
_HOP_BY_HOP_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "transfer-encoding", "upgrade",
}
_FORWARDED_RESPONSE_HEADERS = {
    "cache-control", "content-disposition", "content-type",
    "www-authenticate", "x-content-type-options",
}


def _backend_url():
    value = configured_backend_url()
    if not value:
        return None
    parsed = urlsplit(value)
    local_http = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    if (
        parsed.scheme not in ({"https", "http"} if local_http else {"https"})
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Backend URL must use HTTPS and contain no credentials or query.")
    return parsed


class AdminDashboardHandler(BaseHTTPRequestHandler):
    server_version = "GeoPulseDashboard/1.0"

    def log_message(self, message_format, *args):
        # Avoid logging Authorization headers or other request contents.
        request_parts = self.requestline.split()
        method = request_parts[0] if request_parts else "UNKNOWN"
        path = urlsplit(request_parts[1]).path if len(request_parts) > 1 else "/"
        print(f"admin-dashboard {self.address_string()} {method} {path}")

    def _send(self, status, body, content_type="application/json; charset=utf-8",
              headers=()):
        forwarded = {}
        for name, value in headers:
            if name.lower() in _FORWARDED_RESPONSE_HEADERS:
                forwarded[name.lower()] = (name, value)
        content_type = forwarded.pop("content-type", ("", content_type))[1]
        cache_control = forwarded.pop("cache-control", ("", "no-store"))[1]
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self' https://cdn.auth0.com; "
            "style-src 'self' https://fonts.googleapis.com; "
            "font-src 'self' https://fonts.gstatic.com data:; "
            "connect-src 'self' https://*.auth0.com; frame-src https://*.auth0.com; "
            "img-src 'self' data:; object-src 'none'; base-uri 'none'; "
            "frame-ancestors 'self'",
        )
        for name, value in forwarded.values():
            self.send_header(name, value)
        self.end_headers()
        if body:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return

    def _send_json_error(self, status, message):
        self._send(
            status,
            json.dumps({"error": message}, separators=(",", ":")).encode("utf-8"),
        )

    def _admin_auth_failure(self):
        try:
            token = admin_auth.bearer_token(self.headers.get("Authorization"))
            if token is None:
                raise AdminAuthError("Sign in to access the administrator.", 401)
            admin_auth.verify_admin_token(token)
        except AdminAuthError as error:
            headers = (
                [("WWW-Authenticate", 'Bearer realm="GeoPulse admin"')]
                if error.status == 401 else []
            )
            self._send(
                error.status,
                json.dumps({"error": str(error)}, ensure_ascii=False).encode("utf-8"),
                headers=headers,
            )
            return error.status
        return None

    def _backend_pipeline_active(self, token):
        backend = _backend_url()
        if backend is None:
            return None
        path = backend.path.rstrip("/") + "/api/admin/state"
        request_path = path or "/api/admin/state"
        request = Request(
            urlunsplit((
                backend.scheme,
                backend.netloc,
                request_path,
                "",
                "",
            )),
            headers={
                "Accept": "application/json",
                "Authorization": f"Bearer {token}",
            },
            method="GET",
        )
        try:
            with urlopen(request, timeout=5) as response:
                payload = json.loads(response.read(1024 * 1024).decode("utf-8"))
        except Exception:
            return None
        run = payload.get("run") if isinstance(payload, dict) else None
        status = run.get("status") if isinstance(run, dict) else None
        return status in {"starting", "running", "stopping"} if isinstance(status, str) else None

    def _runpod_status(self, *, pipeline_active=None):
        try:
            backend = _backend_url()
            status = get_control_status(
                backend_url=(
                    urlunsplit((backend.scheme, backend.netloc, backend.path, "", ""))
                    if backend else None
                ),
                pipeline_active=pipeline_active,
            )
            if (
                pipeline_active is None
                and status.get("backend", {}).get("healthy")
            ):
                token = admin_auth.bearer_token(self.headers.get("Authorization"))
                if token:
                    status["pipeline_active"] = self._backend_pipeline_active(token)
            self._send(
                200,
                json.dumps(status, ensure_ascii=False).encode("utf-8"),
            )
        except (RunPodControlError, ValueError) as error:
            self._send_json_error(
                error.status if isinstance(error, RunPodControlError) else 503,
                str(error),
            )

    def _local_auth_config(self):
        try:
            config = admin_auth.AdminAuthConfig.from_env()
        except AdminAuthError as error:
            self._send_json_error(error.status, str(error))
            return
        self._send(
            200,
            json.dumps(
                {"required": True, **config.public_client_config()},
                ensure_ascii=False,
            ).encode("utf-8"),
        )

    def do_GET(self):
        parsed = urlsplit(self.path)
        if parsed.path == "/healthz":
            self._send(200, json.dumps({
                "status": "ok",
                "service": "geopulse-admin-dashboard",
                "backend_configured": bool(configured_backend_url()),
            }).encode("utf-8"))
            return
        if parsed.path == "/api/admin/auth/config":
            self._local_auth_config()
            return
        if parsed.path == "/api/admin/auth/session":
            if self._admin_auth_failure():
                return
            self._send(200, b'{"authenticated":true}')
            return
        if parsed.path == "/api/admin/runpod/status":
            if self._admin_auth_failure():
                return
            self._runpod_status()
            return
        if parsed.path == "/api/admin/runpod/config":
            if self._admin_auth_failure():
                return
            try:
                admin_auth.AdminAuthConfig.from_env()
                auth_configured = True
            except AdminAuthError:
                auth_configured = False
            payload = get_connection_config(auth_configured=auth_configured)
            self._send(
                200,
                json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            )
            return
        if parsed.path == "/favicon.ico":
            self._send(204, b"", "image/x-icon")
            return
        if parsed.path.startswith("/api/admin/"):
            self._proxy_api("GET", parsed)
            return
        filename = STATIC_ROUTES.get(parsed.path)
        if filename is None:
            self._send_json_error(404, "Not found")
            return
        self._serve_static(filename)

    def do_POST(self):
        parsed = urlsplit(self.path)
        if not parsed.path.startswith("/api/admin/"):
            self._send_json_error(404, "Not found")
            return
        if parsed.path in {
            "/api/admin/runpod/start",
            "/api/admin/runpod/stop",
            "/api/admin/runpod/restart",
        }:
            if self._admin_auth_failure():
                return
            self._handle_runpod_action(parsed.path.rsplit("/", 1)[-1])
            return
        self._proxy_api("POST", parsed)

    def _handle_runpod_action(self, action):
        origin = self.headers.get("Origin", "")
        host = self.headers.get("Host", "")
        try:
            parsed_origin = urlsplit(origin)
            same_origin = (
                parsed_origin.scheme in {"http", "https"}
                and parsed_origin.netloc.casefold() == host.casefold()
                and not parsed_origin.username
                and not parsed_origin.password
                and not parsed_origin.query
                and not parsed_origin.fragment
            )
        except ValueError:
            same_origin = False
        if not same_origin:
            self._send_json_error(403, "Request must come from this dashboard")
            return
        if self.headers.get_content_type() != "application/json":
            self._send_json_error(415, "Expected application/json")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length < 1 or length > 4096:
                raise ValueError
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
            self._send_json_error(400, "Invalid RunPod action request")
            return
        if not isinstance(payload, dict):
            self._send_json_error(400, "Invalid RunPod action request")
            return
        if action in {"stop", "restart"} and payload.get("confirmation") != "STOP":
            self._send_json_error(
                400,
                "Type STOP exactly to confirm stopping or restarting the Pod",
            )
            return
        try:
            result = perform_pod_action(action)
        except RunPodControlError as error:
            self._send_json_error(error.status, str(error))
            return
        self._send(
            202,
            json.dumps(result, ensure_ascii=False).encode("utf-8"),
        )

    def _serve_static(self, filename):
        root = Path(self.server.assets_dir).resolve()
        path = root / filename
        try:
            resolved = path.resolve(strict=True)
            resolved.relative_to(root)
            if not resolved.is_file() or path.is_symlink():
                raise OSError
            body = resolved.read_bytes()
        except (OSError, ValueError):
            self._send_json_error(404, "Admin page asset not found")
            return
        self._send(
            200,
            body,
            CONTENT_TYPES.get(resolved.suffix, "application/octet-stream"),
        )

    def _proxy_api(self, method, request_url):
        if method == "POST":
            origin = self.headers.get("Origin", "")
            host = self.headers.get("Host", "")
            try:
                origin_url = urlsplit(origin)
                same_origin = (
                    origin_url.scheme in {"http", "https"}
                    and origin_url.netloc.casefold() == host.casefold()
                    and not origin_url.username
                    and not origin_url.password
                    and origin_url.path in ("", "/")
                    and not origin_url.query
                    and not origin_url.fragment
                )
            except ValueError:
                same_origin = False
            if not same_origin:
                self._send_json_error(403, "Request must come from this dashboard")
                return
            if self.headers.get_content_type() != "application/json":
                self._send_json_error(415, "Expected application/json")
                return

        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json_error(400, "Invalid request length")
            return
        if length < 0 or length > MAX_PROXY_BODY_BYTES:
            self._send_json_error(413, "Request body is too large")
            return
        try:
            body = self.rfile.read(length) if length else b""
        except OSError:
            self._send_json_error(400, "Could not read request body")
            return

        try:
            backend = _backend_url()
            if backend is None:
                self._send_json_error(503, "GeoPulse backend is not configured")
                return
            scheme = backend.scheme
            connection_type = HTTPSConnection if scheme == "https" else HTTPConnection
            connection = connection_type(
                backend.hostname,
                backend.port or (443 if scheme == "https" else 80),
                timeout=PROXY_TIMEOUT_SECONDS,
            )
            path = backend.path.rstrip("/") + request_url.path
            if request_url.query:
                path += "?" + request_url.query
            headers = {
                "Accept": self.headers.get("Accept", "application/json"),
                "Host": self.headers.get("Host", ""),
                "X-Forwarded-Proto": self.headers.get("X-Forwarded-Proto", "https"),
            }
            for name in ("Authorization", "Content-Type", "Origin", "Range"):
                value = self.headers.get(name)
                if value:
                    headers[name] = value
            if length:
                headers["Content-Length"] = str(length)
            try:
                connection.request(method, path, body=body or None, headers=headers)
                response = connection.getresponse()
                response_body = response.read(MAX_PROXY_BODY_BYTES + 1)
                if len(response_body) > MAX_PROXY_BODY_BYTES:
                    self._send_json_error(502, "Backend response exceeds the transfer limit")
                    return
                response_headers = [
                    (name, value)
                    for name, value in response.getheaders()
                    if name.lower() not in _HOP_BY_HOP_HEADERS
                ]
                self._send(response.status, response_body, headers=response_headers)
            finally:
                connection.close()
        except (OSError, TimeoutError, HTTPException, socket.gaierror):
            self._send_json_error(502, "GeoPulse backend is temporarily unavailable")
        except ValueError:
            self._send_json_error(503, "GeoPulse backend URL is invalid")


class AdminDashboardHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, assets_dir):
        super().__init__(address, AdminDashboardHandler)
        self.assets_dir = assets_dir


def main():
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8080"))
    configured_assets = os.environ.get("GEOPULSE_ADMIN_ASSETS_DIR")
    assets_dir = Path(configured_assets).expanduser() if configured_assets else DEFAULT_ASSETS_DIR
    server = AdminDashboardHTTPServer((host, port), assets_dir)
    print(f"GeoPulse admin dashboard listening on {host}:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
