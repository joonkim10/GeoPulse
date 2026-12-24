"""Mock-only tests for RunPod Pod controls and health protection."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import socket
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import admin_server
from admin_dashboard import runpod_control
from admin_dashboard.server import AdminDashboardHTTPServer, DEFAULT_ASSETS_DIR


TEST_ENV = {
    "RUNPOD_API_KEY": "fake-runpod-test-key",
    "RUNPOD_POD_ID": "pod-test-123",
    "AUTH0_ISSUER_URL": "https://geopulse-admin-test.us.auth0.com/",
    "GEOPULSE_ADMIN_AUDIENCE": "https://geopulse.example/admin-api",
    "GEOPULSE_ADMIN_CLIENT_ID": "admin-client-test",
    "GEOPULSE_ADMIN_SUBJECTS": "auth0|admin-test",
}


class MockRunPodHandler(BaseHTTPRequestHandler):
    def _send(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.server.requests.append((
            "GET",
            self.path,
            self.headers.get("Authorization"),
        ))
        self._send(200, self.server.pod)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length) if length else b""
        self.server.requests.append((
            "POST",
            self.path,
            self.headers.get("Authorization"),
            body,
        ))
        if self.server.response_status != 200:
            self._send(
                self.server.response_status,
                {"error": self.server.error_message},
            )
            return
        self._send(200, self.server.pod)

    def log_message(self, *_args):
        return


class DashboardAuthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.requests.append((self.path, self.headers.get("Authorization")))
        if self.path == "/healthz":
            payload = {"status": "ok", "service": "geopulse-backend"}
        else:
            payload = {"run": {"status": "running"}}
        body = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        return


class RunPodControlTests(unittest.TestCase):
    def setUp(self):
        self.pod_server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            MockRunPodHandler,
        )
        self.pod_server.requests = []
        self.pod_server.response_status = 200
        self.pod_server.error_message = ""
        self.pod_server.pod = {
            "id": "pod-test-123",
            "name": "geopulse-backend",
            "desiredStatus": "RUNNING",
            "gpuCount": 1,
            "machine": {"gpuType": "NVIDIA A100"},
            "runtime": {
                "uptimeInSeconds": 7201,
                "gpus": [{"gpuType": "NVIDIA A100"}],
            },
        }
        self.thread = threading.Thread(
            target=self.pod_server.serve_forever,
            daemon=True,
        )
        self.thread.start()
        self.env = patch.dict(os.environ, TEST_ENV, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.api_base = f"http://127.0.0.1:{self.pod_server.server_port}/v1"
        self.api_patch = patch.object(
            runpod_control,
            "RUNPOD_API_BASE_URL",
            self.api_base,
        )
        self.api_patch.start()
        self.addCleanup(self.api_patch.stop)
        self.addCleanup(self._stop_server)

    def _stop_server(self):
        self.pod_server.shutdown()
        self.pod_server.server_close()
        self.thread.join(timeout=2)

    def test_get_status_uses_runpod_api_and_returns_only_safe_pod_fields(self):
        pod = runpod_control.get_pod()
        request = self.pod_server.requests[0]
        self.assertEqual(request[:2], ("GET", "/v1/pods/pod-test-123"))
        self.assertEqual(request[2], "Bearer fake-runpod-test-key")
        self.assertEqual(pod["state"], "RUNNING")
        self.assertEqual(pod["gpu_names"], ["NVIDIA A100"])
        self.assertEqual(pod["uptime_seconds"], 7201)
        self.assertNotIn("env", pod)
        self.assertNotIn("api_key", pod)

    def test_start_stop_and_restart_call_only_the_existing_pod_action_routes(self):
        for action in ("start", "stop", "restart"):
            result = runpod_control.perform_pod_action(action)
            self.assertEqual(result["action"], action)
        self.assertEqual(
            [request[1] for request in self.pod_server.requests],
            [
                "/v1/pods/pod-test-123/start",
                "/v1/pods/pod-test-123/stop",
                "/v1/pods/pod-test-123/restart",
            ],
        )
        self.assertTrue(all(request[0] == "POST" for request in self.pod_server.requests))
        self.assertFalse(any("terminate" in request[1] for request in self.pod_server.requests))

    def test_missing_credentials_fail_closed_without_external_request(self):
        with self.assertRaises(runpod_control.RunPodControlError) as error:
            runpod_control.get_pod(env={})
        self.assertEqual(error.exception.status, 503)
        self.assertEqual(self.pod_server.requests, [])

    def test_gpu_allocation_error_is_safe_and_does_not_echo_provider_body(self):
        self.pod_server.response_status = 422
        self.pod_server.error_message = "no instances available; key=fake-runpod-test-key"
        with self.assertRaises(runpod_control.RunPodControlError) as error:
            runpod_control.perform_pod_action("start")
        self.assertEqual(error.exception.status, 409)
        self.assertIn("GPU", str(error.exception))
        self.assertNotIn("fake-runpod-test-key", str(error.exception))
        self.assertNotIn("no instances available", str(error.exception))

    def test_timeout_is_reported_as_gateway_timeout(self):
        def timeout(*_args, **_kwargs):
            raise socket.timeout()

        with self.assertRaises(runpod_control.RunPodControlError) as error:
            runpod_control.get_pod(opener=timeout)
        self.assertEqual(error.exception.status, 504)
        self.assertNotIn("fake-runpod-test-key", str(error.exception))

    def test_backend_health_requires_geopulse_health_signature(self):
        local = ThreadingHTTPServer(("127.0.0.1", 0), DashboardAuthHandler)
        local.requests = []
        local_thread = threading.Thread(target=local.serve_forever, daemon=True)
        local_thread.start()
        self.addCleanup(local.shutdown)
        self.addCleanup(local.server_close)
        self.addCleanup(local_thread.join, 2)
        status = runpod_control.get_control_status(
            env=TEST_ENV,
            backend_url=f"http://127.0.0.1:{local.server_port}",
        )
        self.assertTrue(status["backend"]["healthy"])
        self.assertEqual(status["api_status"], "connected")

    def test_backend_url_uses_runpod_proxy_port_and_allows_explicit_override(self):
        self.assertEqual(
            runpod_control.configured_backend_url(TEST_ENV),
            "https://pod-test-123-8000.proxy.runpod.net",
        )
        self.assertEqual(
            runpod_control.configured_backend_url(
                TEST_ENV | {"RUNPOD_BACKEND_PORT": "9000"}
            ),
            "https://pod-test-123-9000.proxy.runpod.net",
        )
        self.assertEqual(
            runpod_control.configured_backend_url(
                TEST_ENV | {"RUNPOD_BACKEND_URL": "https://api.example.net"}
            ),
            "https://api.example.net",
        )

    def test_connection_config_reports_presence_without_returning_secret_values(self):
        config = runpod_control.get_connection_config(
            env=TEST_ENV | {"RUNPOD_BACKEND_PORT": "9000"},
            auth_configured=True,
        )
        self.assertEqual(config, {
            "configured": True,
            "api_key_configured": True,
            "pod_id_configured": True,
            "backend_route": "runpod_proxy",
            "backend_port": 9000,
            "auth_configured": True,
        })
        serialized = json.dumps(config)
        self.assertNotIn(TEST_ENV["RUNPOD_API_KEY"], serialized)
        self.assertNotIn(TEST_ENV["RUNPOD_POD_ID"], serialized)

    def test_connection_config_marks_invalid_or_missing_configuration(self):
        config = runpod_control.get_connection_config(
            env={"RUNPOD_API_KEY": " ", "RUNPOD_POD_ID": "bad/id"}
        )
        self.assertFalse(config["configured"])
        self.assertFalse(config["api_key_configured"])
        self.assertFalse(config["pod_id_configured"])
        self.assertEqual(config["backend_route"], "unavailable")
        self.assertIsNone(config["backend_port"])


class RunPodDashboardRouteTests(unittest.TestCase):
    def setUp(self):
        self.server = AdminDashboardHTTPServer(
            ("127.0.0.1", 0),
            DEFAULT_ASSETS_DIR,
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.env = patch.dict(os.environ, TEST_ENV, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(self._stop_server)

    def _stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def test_local_auth_config_is_available_without_backend(self):
        with patch.dict(os.environ, {"GEOPULSE_BACKEND_URL": ""}):
            with urlopen(f"{self.base}/api/admin/auth/config", timeout=3) as response:
                config = json.load(response)
        self.assertTrue(config["required"])
        self.assertEqual(config["audience"], TEST_ENV["GEOPULSE_ADMIN_AUDIENCE"])
        self.assertNotIn("RUNPOD_API_KEY", json.dumps(config))

    def test_runpod_status_and_action_require_local_admin_auth(self):
        with self.assertRaises(HTTPError) as denied:
            urlopen(f"{self.base}/api/admin/runpod/status", timeout=3)
        self.assertEqual(denied.exception.code, 401)

        with patch(
            "admin_dashboard.server.admin_auth.verify_admin_token",
            return_value={"sub": "auth0|admin-test"},
        ) as verify, patch(
            "admin_dashboard.server.get_control_status",
            return_value={
                "configured": True,
                "api_status": "connected",
                "pod": {"id": "pod-test-123", "state": "STOPPED"},
                "backend": {"healthy": False, "status": "pod_stopped"},
                "pipeline_active": False,
                "error": None,
            },
        ):
            request = Request(
                f"{self.base}/api/admin/runpod/status",
                headers={"Authorization": "Bearer mock-admin-token"},
            )
            with urlopen(request, timeout=3) as response:
                status = json.load(response)
            verify.assert_called_once_with("mock-admin-token")
        self.assertIn("backend", status)

    def test_runpod_config_requires_auth_and_returns_only_safe_presence_flags(self):
        with self.assertRaises(HTTPError) as denied:
            urlopen(f"{self.base}/api/admin/runpod/config", timeout=3)
        self.assertEqual(denied.exception.code, 401)

        with patch(
            "admin_dashboard.server.admin_auth.verify_admin_token",
            return_value={"sub": "auth0|admin-test"},
        ):
            request = Request(
                f"{self.base}/api/admin/runpod/config",
                headers={"Authorization": "Bearer mock-admin-token"},
            )
            with urlopen(request, timeout=3) as response:
                config = json.load(response)
        self.assertTrue(config["configured"])
        self.assertTrue(config["auth_configured"])
        serialized = json.dumps(config)
        self.assertNotIn(TEST_ENV["RUNPOD_API_KEY"], serialized)
        self.assertNotIn(TEST_ENV["RUNPOD_POD_ID"], serialized)

    def test_stop_requires_exact_confirmation_and_same_origin(self):
        headers = {
            "Authorization": "Bearer mock-admin-token",
            "Origin": self.base,
            "Content-Type": "application/json",
        }
        with (
            patch(
                "admin_dashboard.server.admin_auth.verify_admin_token",
                return_value={"sub": "auth0|admin-test"},
            ),
            patch(
                "admin_dashboard.server.perform_pod_action",
                side_effect=lambda action: {
                    "action": action,
                    "pod": {"id": "pod-test-123"},
                },
            ) as action,
        ):
            for operation in ("stop", "restart"):
                call_count = action.call_count
                denied_request = Request(
                    f"{self.base}/api/admin/runpod/{operation}",
                    data=json.dumps({"confirmation": "stop"}).encode(),
                    headers=headers,
                    method="POST",
                )
                with self.assertRaises(HTTPError) as denied:
                    urlopen(denied_request, timeout=3)
                self.assertEqual(denied.exception.code, 400)
                self.assertEqual(action.call_count, call_count)

                accepted = Request(
                    f"{self.base}/api/admin/runpod/{operation}",
                    data=json.dumps({"confirmation": "STOP"}).encode(),
                    headers=headers,
                    method="POST",
                )
                with urlopen(accepted, timeout=3) as response:
                    result = json.load(response)
                self.assertEqual(response.status, 202)
                self.assertEqual(result["action"], operation)
            self.assertEqual(action.call_count, 2)


class CombinedAdminRunPodRouteTests(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), admin_server.AdminHandler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.env = patch.dict(os.environ, {
            "GEOPULSE_ADMIN_AUTH_REQUIRED": "1",
            **TEST_ENV,
        }, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(self._stop_server)

    def _stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def test_existing_admin_server_exposes_authenticated_runpod_status(self):
        with (
            patch(
                "admin_server.admin_auth.verify_admin_token",
                return_value={"sub": "auth0|admin-test"},
            ),
            patch.object(
                admin_server,
                "get_control_status",
                return_value={
                    "configured": True,
                    "api_status": "connected",
                    "pod": {"id": "pod-test-123", "state": "RUNNING"},
                    "backend": {"healthy": True, "status": "healthy"},
                    "pipeline_active": False,
                    "error": None,
                },
            ),
        ):
            request = Request(
                f"{self.base}/api/admin/runpod/status",
                headers={"Authorization": "Bearer mock-admin-token"},
            )
            with urlopen(request, timeout=3) as response:
                status = json.load(response)
        self.assertEqual(status["pod"]["state"], "RUNNING")
        self.assertTrue(status["backend"]["healthy"])

    def test_existing_admin_server_serves_runpod_setup_page_and_config_api(self):
        with urlopen(f"{self.base}/runpod-setup", timeout=3) as response:
            page = response.read().decode("utf-8")
        self.assertIn("RunPod 연결 설정", page)
        self.assertIn('href="/runpod-setup.css"', page)
        self.assertNotIn('src="/runpod-setup.js"', page)
        with urlopen(f"{self.base}/admin-auth.js", timeout=3) as response:
            auth_script = response.read().decode("utf-8")
        self.assertIn('"/runpod-setup": ["/runpod-setup.js"]', auth_script)

        with patch(
            "admin_server.admin_auth.verify_admin_token",
            return_value={"sub": "auth0|admin-test"},
        ):
            request = Request(
                f"{self.base}/api/admin/runpod/config",
                headers={"Authorization": "Bearer mock-admin-token"},
            )
            with urlopen(request, timeout=3) as response:
                config = json.load(response)
        self.assertTrue(config["configured"])
        self.assertNotIn(TEST_ENV["RUNPOD_API_KEY"], json.dumps(config))

    def test_existing_admin_server_requires_stop_confirmation(self):
        headers = {
            "Authorization": "Bearer mock-admin-token",
            "Origin": self.base,
            "Content-Type": "application/json",
        }
        with (
            patch(
                "admin_server.admin_auth.verify_admin_token",
                return_value={"sub": "auth0|admin-test"},
            ),
            patch("admin_server.perform_pod_action") as action,
        ):
            request = Request(
                f"{self.base}/api/admin/runpod/stop",
                data=json.dumps({"confirmation": "Stop"}).encode(),
                headers=headers,
                method="POST",
            )
            with self.assertRaises(HTTPError) as denied:
                urlopen(request, timeout=3)
            self.assertEqual(denied.exception.code, 400)
            action.assert_not_called()

if __name__ == "__main__":
    unittest.main()
