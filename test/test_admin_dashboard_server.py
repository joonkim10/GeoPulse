"""Offline tests for the standalone dashboard and backend proxy."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest.mock import patch

from admin_dashboard.server import (
    AdminDashboardHandler,
    AdminDashboardHTTPServer,
    DEFAULT_ASSETS_DIR,
    _backend_url,
)


class BackendHandler(BaseHTTPRequestHandler):
    def _respond(self, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.server.requests.append(("GET", self.path))
        self._respond({
            "path": self.path,
            "authorization": self.headers.get("Authorization"),
            "origin": self.headers.get("Origin"),
            "host": self.headers.get("Host"),
        })

    def do_POST(self):
        self.server.requests.append(("POST", self.path))
        length = int(self.headers.get("Content-Length", "0"))
        self._respond({
            "path": self.path,
            "authorization": self.headers.get("Authorization"),
            "origin": self.headers.get("Origin"),
            "body": self.rfile.read(length).decode("utf-8"),
        })

    def log_message(self, *_args):
        return


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.backend, self.backend_thread = self._start_backend()
        self.dashboard, self.dashboard_thread = self._start_dashboard()
        self.base = f"http://127.0.0.1:{self.dashboard.server_port}"
        self.env = patch.dict(os.environ, {
            "GEOPULSE_BACKEND_URL": f"http://127.0.0.1:{self.backend.server_port}",
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def tearDown(self):
        for server, thread in (
            (self.dashboard, self.dashboard_thread),
            (self.backend, self.backend_thread),
        ):
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    @staticmethod
    def _serve(server):
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, thread

    @classmethod
    def _start_backend(cls):
        server = ThreadingHTTPServer(("127.0.0.1", 0), BackendHandler)
        server.requests = []
        return cls._serve(server)

    @classmethod
    def _start_dashboard(cls):
        server = AdminDashboardHTTPServer(
            ("127.0.0.1", 0),
            DEFAULT_ASSETS_DIR,
        )
        return cls._serve(server)

    def test_admin_ui_is_served_without_a_backend(self):
        with patch.dict(os.environ, {"GEOPULSE_BACKEND_URL": ""}):
            with urlopen(f"{self.base}/admin", timeout=3) as response:
                page = response.read().decode("utf-8")
        self.assertEqual(response.status, 200)
        self.assertIn("운영 대시보드", page)
        self.assertNotIn('src="/admin.js"', page)
        with urlopen(f"{self.base}/admin-auth.js", timeout=3) as response:
            auth_script = response.read().decode("utf-8")
        self.assertIn('"/admin": ["/admin-runpod.js", "/admin.js"]', auth_script)

    def test_runpod_controls_script_is_served_with_the_dashboard(self):
        with urlopen(f"{self.base}/admin-runpod.js", timeout=3) as response:
            script = response.read().decode("utf-8")
        self.assertEqual(response.status, 200)
        self.assertIn("/api/admin/runpod/status", script)
        self.assertIn('value !== "STOP"', script)

    def test_runpod_setup_page_assets_are_served_without_secret_inputs(self):
        with urlopen(f"{self.base}/runpod-setup", timeout=3) as response:
            page = response.read().decode("utf-8")
        self.assertEqual(response.status, 200)
        self.assertIn("RunPod 연결 설정", page)
        self.assertIn('href="/runpod-setup.css"', page)
        self.assertNotIn('src="/runpod-setup.js"', page)
        self.assertNotIn('type="password"', page)
        self.assertNotIn('name="api_key"', page)

        with urlopen(f"{self.base}/admin-auth.js", timeout=3) as response:
            auth_script = response.read().decode("utf-8")
        self.assertIn('"/runpod-setup": ["/runpod-setup.js"]', auth_script)

        with urlopen(f"{self.base}/runpod-setup.js", timeout=3) as response:
            script = response.read().decode("utf-8")
        self.assertEqual(response.status, 200)
        self.assertIn("/api/admin/runpod/config", script)
        self.assertIn("/api/admin/runpod/status", script)
        self.assertNotIn("/api/admin/runpod/start", script)
        self.assertNotIn("/api/admin/runpod/stop", script)
        self.assertNotIn("/api/admin/runpod/restart", script)

    def test_offline_backend_returns_service_error_without_breaking_health(self):
        with patch.dict(os.environ, {
            "GEOPULSE_BACKEND_URL": "",
            "RUNPOD_BACKEND_URL": "",
            "RUNPOD_POD_ID": "",
        }):
            health = json.load(urlopen(f"{self.base}/healthz", timeout=3))
            with self.assertRaises(HTTPError) as error:
                urlopen(f"{self.base}/api/admin/state", timeout=3)
        self.assertEqual(health["status"], "ok")
        self.assertFalse(health["backend_configured"])
        self.assertEqual(error.exception.code, 503)

    def test_proxy_preserves_admin_token_origin_path_and_query(self):
        with urlopen(Request(
            f"{self.base}/api/admin/state?detail=1",
            headers={
                "Authorization": "Bearer test-admin-token",
                "Origin": self.base,
            },
        ), timeout=3) as response:
            result = json.load(response)
        self.assertEqual(result, {
            "path": "/api/admin/state?detail=1",
            "authorization": "Bearer test-admin-token",
            "origin": self.base,
            "host": self.base.removeprefix("http://"),
        })

    def test_post_requires_same_origin_and_forwards_confirmed_run(self):
        body = json.dumps({"confirmed": True, "feed_ids": ["BBC:world"]}).encode()
        request = Request(
            f"{self.base}/api/admin/runs",
            data=body,
            headers={
                "Authorization": "Bearer test-admin-token",
                "Origin": self.base,
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urlopen(request, timeout=3) as response:
            result = json.load(response)
        self.assertEqual(result["path"], "/api/admin/runs")
        self.assertEqual(result["authorization"], "Bearer test-admin-token")
        self.assertEqual(json.loads(result["body"])["confirmed"], True)

        request.add_header("Origin", "https://attacker.example")
        with self.assertRaises(HTTPError) as error:
            urlopen(request, timeout=3)
        self.assertEqual(error.exception.code, 403)

    def test_dashboard_rejects_non_tls_remote_backend_urls(self):
        with patch.dict(os.environ, {"GEOPULSE_BACKEND_URL": "http://api.example.test"}):
            with self.assertRaises(ValueError):
                _backend_url()
        with patch.dict(os.environ, {
            "GEOPULSE_BACKEND_URL": "https://user:password@api.example.test",
        }):
            with self.assertRaises(ValueError):
                _backend_url()


if __name__ == "__main__":
    unittest.main()
