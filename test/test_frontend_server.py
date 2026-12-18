import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import urlopen
from unittest.mock import patch

import frontend_server


class PublicFrontendServerTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        self.frontend_dir = self.root / "frontend"
        self.raw_dir = self.root / "data" / "raw"
        self.frontend_dir.mkdir(parents=True)
        self.raw_dir.mkdir(parents=True)
        (self.frontend_dir / "index.html").write_text(
            "<!doctype html><title>Public GeoPulse</title>",
            encoding="utf-8",
        )
        (self.frontend_dir / "styles.css").write_text("body { color: green; }", encoding="utf-8")
        (self.frontend_dir / "app.js").write_text("console.log('public');", encoding="utf-8")
        self.events = [
            {
                "event_id": "evt-1",
                "title": "Public event",
                "summary": "Public summary",
                "category": "world",
                "article_count": 2,
                "source_count": 1,
                "representative_url": "https://news.example/story",
                "map_locations": [
                    {"name": "Valid place", "latitude": 12.5, "longitude": -30.0},
                    {"name": "No coordinates", "latitude": None, "longitude": None},
                    {"name": "Invalid", "latitude": 150, "longitude": 220},
                ],
                "entities": [{"name": "Public entity", "label": "ORG", "mentions": 2}],
                "articles": [
                    {
                        "title": "Public article",
                        "original_url": "https://news.example/story",
                        "published_at": "2026-12-18T00:00:00Z",
                        "publisher": "Example News",
                        "body": "This body must stay private from the public API.",
                        "semantic_score": 0.9,
                    },
                    {
                        "title": "Invalid URL",
                        "original_url": "javascript:alert(1)",
                    },
                ],
                "internal_trace": {"secret": "not public"},
            }
        ]
        self.relationships = {
            "verification_note": "Article-pair judgments only.",
            "relationships": [
                {
                    "event_a_id": "evt-1",
                    "event_a_title": "Public event",
                    "event_b_id": "evt-2",
                    "event_b_title": "Other event",
                    "relationship_type": "FOLLOW_UP",
                    "relationship_types": ["FOLLOW_UP"],
                    "direction": "A_TO_B",
                    "reason": "A specific later response.",
                    "evidence_count": 1,
                    "verification_level": "article_pair_only",
                    "event_level_verified": False,
                    "claims": [
                        {
                            "relationship_type": "FOLLOW_UP",
                            "direction": "A_TO_B",
                            "evidence_count": 1,
                            "reasons": ["Article pair supports the claim."],
                            "evidence": [
                                {
                                    "article_a_title": "First article",
                                    "article_a_url": "https://news.example/one",
                                    "article_b_title": "Second article",
                                    "article_b_url": "https://news.example/two",
                                    "article_a_id": "private-id",
                                }
                            ],
                        }
                    ],
                    "conflicts": [
                        {
                            "field": "direction",
                            "values": ["A_TO_B", "B_TO_A"],
                            "note": "Contradictory article-pair judgments.",
                        }
                    ],
                    "supporting_articles": [
                        {
                            "title": "Evidence article",
                            "url": "https://news.example/evidence",
                            "article_id": "private-id",
                        }
                    ],
                    "internal_trace": "not public",
                }
            ],
        }
        (self.raw_dir / "entity_enriched_events.json").write_text(
            json.dumps(self.events),
            encoding="utf-8",
        )
        (self.raw_dir / "event_relationships.json").write_text(
            json.dumps(self.relationships),
            encoding="utf-8",
        )
        self.patches = [
            patch.object(frontend_server, "FRONTEND_DIR", self.frontend_dir),
            patch.object(frontend_server, "RAW_DIR", self.raw_dir),
        ]
        for patcher in self.patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), frontend_server.FrontendHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.thread.join, 2)
        self.addCleanup(self.server.shutdown)
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"

    def test_public_data_projects_only_public_fields_and_preserves_conflicts(self):
        payload = frontend_server.public_data_payload()
        self.assertEqual(len(payload["events"]), 1)
        self.assertEqual(len(payload["relationships"]), 1)
        event = payload["events"][0]
        self.assertEqual(event["map_locations"][0]["latitude"], 12.5)
        self.assertNotIn("latitude", event["map_locations"][1])
        self.assertNotIn("latitude", event["map_locations"][2])
        self.assertEqual(len(event["articles"]), 1)
        self.assertNotIn("body", event["articles"][0])
        self.assertNotIn("semantic_score", event["articles"][0])
        self.assertNotIn("internal_trace", event)

        relationship = payload["relationships"][0]
        self.assertFalse(relationship["event_level_verified"])
        self.assertEqual(relationship["verification_level"], "article_pair_only")
        self.assertEqual(relationship["conflicts"][0]["values"], ["A_TO_B", "B_TO_A"])
        pair = relationship["claims"][0]["supporting_articles"][0]
        self.assertEqual(pair["article_b_title"], "Second article")
        self.assertNotIn("article_a_id", pair)
        self.assertNotIn("internal_trace", relationship)

    def test_public_server_serves_frontend_and_not_admin_routes(self):
        with urlopen(self.base_url + "/") as response:
            body = response.read().decode("utf-8")
            self.assertEqual(response.status, 200)
            self.assertIn("Public GeoPulse", body)
            self.assertEqual(response.headers["X-Frame-Options"], "DENY")
            self.assertIn("frame-ancestors 'none'", response.headers["Content-Security-Policy"])

        with urlopen(self.base_url + "/api/public/data") as response:
            payload = json.loads(response.read())
            self.assertEqual(response.status, 200)
            self.assertEqual(payload["events"][0]["event_id"], "evt-1")

        with self.assertRaises(HTTPError) as admin_response:
            urlopen(self.base_url + "/admin")
        self.assertEqual(admin_response.exception.code, 404)

        with self.assertRaises(HTTPError) as source_response:
            urlopen(self.base_url + "/frontend_server.py")
        self.assertEqual(source_response.exception.code, 404)

    def test_missing_or_invalid_data_is_reported_as_unavailable(self):
        (self.raw_dir / "event_relationships.json").write_text("invalid", encoding="utf-8")
        with self.assertRaises(frontend_server.PublicDataUnavailable):
            frontend_server.public_data_payload()


if __name__ == "__main__":
    unittest.main()
