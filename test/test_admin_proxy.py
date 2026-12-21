"""Local-only tests for the combined MCP and admin HTTP service."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import unittest

from starlette.testclient import TestClient

from geopulse_mcp.admin_proxy import AdminProxyMiddleware


class EchoHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        payload = json.dumps({
            "path": self.path,
            "host": self.headers.get("Host"),
            "authorization": self.headers.get("Authorization"),
            "origin": self.headers.get("Origin"),
        }).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *_args):
        return


class AdminProxyTests(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), EchoHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.mcp_calls = []

        async def mcp_app(scope, receive, send):
            self.mcp_calls.append(scope["path"])
            await send({"type": "http.response.start", "status": 200, "headers":[]})
            await send({"type": "http.response.body", "body": b"mcp"})

        self.client = TestClient(AdminProxyMiddleware(
            mcp_app,
            host="127.0.0.1",
            port=self.server.server_port,
        ))

    def tearDown(self):
        self.client.close()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def test_admin_proxy_preserves_auth_host_origin_and_query(self):
        response = self.client.get(
            "/api/admin/files?limit=5",
            headers={
                "Host": "geopulse.example",
                "Authorization": "Bearer test-token",
                "Origin": "https://geopulse.example",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "path": "/api/admin/files?limit=5",
            "host": "geopulse.example",
            "authorization": "Bearer test-token",
            "origin": "https://geopulse.example",
        })

    def test_mcp_and_well_known_paths_bypass_admin_proxy(self):
        for path in ("/mcp", "/.well-known/oauth-protected-resource/mcp"):
            response = self.client.get(path)
            self.assertEqual(response.text, "mcp")
        self.assertEqual(self.mcp_calls, [
            "/mcp",
            "/.well-known/oauth-protected-resource/mcp",
        ])


if __name__ == "__main__":
    unittest.main()
