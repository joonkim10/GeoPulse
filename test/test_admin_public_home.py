"""Local-only checks for the independent public demo and preserved admin routes."""

from contextlib import contextmanager
from http.server import ThreadingHTTPServer
import json
import threading
import unittest
from urllib.request import urlopen
from unittest.mock import patch

import admin_server


class PublicHomeRouteTests(unittest.TestCase):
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

    def test_root_serves_static_demo_without_pipeline_api_hooks(self):
        with patch.dict("os.environ", {"GEOPULSE_ADMIN_AUTH_REQUIRED": "0"}):
            with self.server() as base:
                with urlopen(base, timeout=3) as response:
                    page = response.read().decode("utf-8")
                    self.assertEqual(response.status, 200)
                    self.assertIn('id="map"', page)
                    self.assertIn("leaflet.css", page)
                    self.assertIn('href="/home.css"', page)
                    self.assertIn('src="/home.js"', page)
                    self.assertNotIn("/api/admin/", page)

                with urlopen(f"{base}/home.js", timeout=3) as response:
                    script = response.read().decode("utf-8")
                    self.assertEqual(response.status, 200)
                    self.assertIn("tile.openstreetmap.org", script)
                    self.assertNotIn("fetch(", script)
                    self.assertNotIn("XMLHttpRequest", script)

                with urlopen(f"{base}/admin", timeout=3) as response:
                    self.assertEqual(response.status, 200)
                    self.assertIn("운영 대시보드", response.read().decode("utf-8"))

    def test_local_preview_auth_config_does_not_block_existing_dashboard(self):
        with patch.dict("os.environ", {"GEOPULSE_ADMIN_AUTH_REQUIRED": "0"}):
            with self.server() as base:
                with urlopen(f"{base}/api/admin/auth/config", timeout=3) as response:
                    self.assertEqual(json.load(response), {"required": False})
