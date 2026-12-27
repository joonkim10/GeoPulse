"""Local-only checks for the independent public demo and preserved admin routes."""

from contextlib import contextmanager
from http.server import ThreadingHTTPServer
import json
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import urlopen
from unittest.mock import Mock, patch

import admin_server


class PublicHomeRouteTests(unittest.TestCase):
    def test_public_projection_excludes_review_and_private_audit(self):
        from pathlib import Path
        events = [{"id": "a"}, {"id": "b"}]
        edge = {"cause_event_id": "b", "effect_event_id": "a", "verdict": "CONFIRMED",
                "relationship_type": "DIRECT", "intermediate_event_ids": [],
                "explanation_ko": "원인 설명", "calls": ["private"],
                "evidence": [{"article_id": key, "quote": key, "role": "qwen"} for key in "ab"]}
        display = {"run_id": "test", "frontend_compatibility": {"events": events}}
        audit = {"run_id": "test", "causal_graph": {"edges": [edge, {**edge, "verdict": "REVIEW"}]}}
        with (
            patch.object(admin_server, "resolve_published_run", return_value=("test", Path("."), {})),
            patch.object(admin_server, "verify_manifest_against_disk"),
            patch.object(admin_server, "_safe_json", side_effect=[display, audit]),
        ):
            result = admin_server._public_events()
        self.assertEqual(len(result["causalRelationships"]), 1)
        link = result["causalRelationships"][0]
        self.assertEqual((link["event_a_id"], link["event_b_id"]), ("b", "a"))
        self.assertNotIn("private", json.dumps(result))

    def test_client_disconnect_during_response_does_not_raise_server_traceback(self):
        handler = object.__new__(admin_server.AdminHandler)
        handler.path = "/api/admin/state"
        handler.send_response = Mock()
        handler.send_header = Mock()
        handler.end_headers = Mock()
        handler.wfile = Mock()
        handler.wfile.write.side_effect = BrokenPipeError()

        handler._send_bytes(b"{}", "application/json; charset=utf-8")

    @contextmanager
    def server(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), admin_server.AdminHandler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_landing_and_explorer_are_static_and_do_not_call_admin_api(self):
        with patch.dict("os.environ", {"GEOPULSE_ADMIN_AUTH_REQUIRED": "0"}):
            with self.server() as base:
                with urlopen(base, timeout=3) as response:
                    landing = response.read().decode("utf-8")
                    self.assertEqual(response.status, 200)
                    self.assertIn("GeoPulse", landing)
                    self.assertIn('href="/explore"', landing)
                    self.assertIn('href="/home.css"', landing)
                    self.assertIn('src="/home.js"', landing)
                    self.assertNotIn("/api/admin/", landing)

                with urlopen(f"{base}/home.css", timeout=3) as response:
                    self.assertEqual(response.status, 200)
                    self.assertIn("hero", response.read().decode("utf-8"))

                with urlopen(f"{base}/home.js", timeout=3) as response:
                    landing_script = response.read().decode("utf-8")
                    self.assertEqual(response.status, 200)
                    self.assertIn("getContext", landing_script)
                    self.assertNotIn("fetch(", landing_script)
                    self.assertNotIn("XMLHttpRequest", landing_script)

                with urlopen(f"{base}/explore", timeout=3) as response:
                    explorer = response.read().decode("utf-8")
                    self.assertEqual(response.status, 200)
                    self.assertIn(
                        "https://*.tile.openstreetmap.org",
                        response.headers["Content-Security-Policy"],
                    )
                    self.assertIn('id="map"', explorer)
                    self.assertIn("leaflet.css", explorer)
                    self.assertIn("인과로 연결된 사건", explorer)
                    self.assertNotIn("protomaps-leaflet", explorer)
                    self.assertNotIn("map-config.js", explorer)
                    self.assertIn('href="/styles.css"', explorer)
                    self.assertIn('src="/app.js"', explorer)

                with urlopen(f"{base}/app.js", timeout=3) as response:
                    explorer_script = response.read().decode("utf-8")
                    self.assertIn("tile.openstreetmap.org/{z}/{x}/{y}.png", explorer_script)
                    self.assertIn("OpenStreetMap</a>", explorer_script)
                    self.assertIn("event_level_verified === true", explorer_script)
                    self.assertIn("relationship.evidence.length >= 2", explorer_script)
                    self.assertIn('relationship_type: "RESPONSE"', explorer_script)
                    self.assertNotIn("event.related", explorer_script)
                    self.assertIn('fetch("/api/public/events.json"', explorer_script)
                    self.assertNotIn("XMLHttpRequest", explorer_script)

                with urlopen(f"{base}/admin", timeout=3) as response:
                    self.assertEqual(response.status, 200)
                    self.assertIn("운영 대시보드", response.read().decode("utf-8"))

    def test_local_preview_auth_config_does_not_block_existing_dashboard(self):
        with patch.dict("os.environ", {"GEOPULSE_ADMIN_AUTH_REQUIRED": "0"}):
            with self.server() as base:
                with urlopen(f"{base}/api/admin/auth/config", timeout=3) as response:
                    self.assertEqual(json.load(response), {"required": False})

    def test_backend_api_only_mode_hides_admin_and_user_pages(self):
        with patch.object(admin_server, "BACKEND_API_ONLY", True):
            with self.server() as base:
                for route in ("/", "/admin", "/explore"):
                    with self.subTest(route=route), self.assertRaises(HTTPError) as error:
                        urlopen(f"{base}{route}", timeout=3)
                    self.assertEqual(error.exception.code, 404)
                with urlopen(f"{base}/healthz", timeout=3) as response:
                    self.assertEqual(json.load(response)["status"], "ok")
