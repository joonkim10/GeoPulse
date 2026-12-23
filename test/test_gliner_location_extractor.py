import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from analysis import gliner_location_extractor as gliner
from analysis.geocoder import Geocoder
from analysis.gliner_location_extractor import MODEL_ID, extract_candidates
from analysis.location_resolution import resolve


class FakeModel:
    def __init__(self):
        self.calls = []

    def inference(self, texts, labels, *, batch_size, threshold):
        self.calls.append((texts, labels, batch_size, threshold))
        return [
            [
                {"text": "Tokyo", "label": "location", "score": 0.91},
                {"text": "Japan", "label": "location", "score": 0.84},
                {"text": "Nvidia", "label": "organization", "score": 0.99},
            ]
            if "Tokyo" in text
            else []
            for text in texts
        ]


class GLiNERLocationTests(unittest.TestCase):
    def test_long_news_text_is_split_into_bounded_chunks(self):
        event = {
            "event_id": "event-long",
            "title": "Long report",
            "articles": [{"uuid": "article-long", "body": "A " * 1500}],
        }

        chunks = gliner._chunks(event)

        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(text) <= gliner.CHUNK_CHARS for text, _ in chunks))
        self.assertEqual(
            {article_id for _, article_id in chunks}, {"article-long", None}
        )

    def test_extracts_and_deduplicates_local_location_candidates(self):
        model = FakeModel()
        event = {
            "event_id": "event-1",
            "title": "Explosion in Tokyo",
            "articles": [
                {"uuid": "article-1", "title": "Explosion in Tokyo"},
                {"uuid": "article-2", "summary": "Reports confirm an explosion in Tokyo."},
            ],
        }

        result = extract_candidates([event], model=model)[0]

        self.assertEqual(result["model"], MODEL_ID)
        self.assertEqual(result["status"], "success")
        self.assertEqual(
            [candidate["name"] for candidate in result["candidates"]],
            ["Tokyo", "Japan"],
        )
        self.assertEqual(
            result["candidates"][0]["article_ids"], ["article-1", "article-2"]
        )
        self.assertEqual(model.calls[0][1], ["location"])

    def test_gliner_candidate_uses_existing_local_evidence_and_geocoder(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            geo = Geocoder(Path(temp_dir) / "cache.sqlite3")
            self.addCleanup(geo.db.close)
            event = {
                "event_id": "event-2",
                "title": "Explosion in Tokyo",
                "articles": [{"uuid": "article-2", "title": "Explosion in Tokyo"}],
                "entities": [],
                "map_locations": [],
            }
            gliner_result = {
                "model": MODEL_ID,
                "status": "success",
                "chunks_scanned": 1,
                "failed_chunks": 0,
                "error_types": [],
                "candidates": [
                    {"name": "Tokyo", "score": 0.91, "article_ids": ["article-2"]}
                ],
            }

            audit = resolve(event, geo, gliner_result=gliner_result)

        self.assertEqual(event["location_status"], "RESOLVED")
        self.assertEqual(event["primary_location"]["name"], "Tokyo")
        self.assertEqual(audit["gliner"]["status"], "success")
        self.assertEqual(audit["initial_candidates"], ["Tokyo"])

    def test_model_load_failure_is_recorded_without_network_calls(self):
        event = {"event_id": "event-3", "title": "No place in this headline"}
        with patch(
            "analysis.gliner_location_extractor._load_model",
            side_effect=RuntimeError("model unavailable"),
        ):
            result = extract_candidates([event])[0]

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error_types"], ["RuntimeError"])
        self.assertEqual(result["candidates"], [])


if __name__ == "__main__":
    unittest.main()
