import io
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch, MagicMock

import main
from analysis.entity_extractor import (
    DEFAULT_OUTPUT_PATH,
    extract_entities,
)


class FakeEntity:
    def __init__(self, text, label):
        self.text = text
        self.label_ = label


class FakeDocument:
    def __init__(self, entities):
        self.ents = entities


class FakeNLP:
    def pipe(self, documents, as_tuples, batch_size):
        for _, context in documents:
            yield FakeDocument([FakeEntity("Acme Corp", "ORG")]), context


class EntityExtractorTests(unittest.TestCase):
    def test_empty_input_does_not_load_spacy_model(self):
        with patch(
            "analysis.entity_extractor.load_model",
            side_effect=AssertionError("model should not load"),
        ):
            self.assertEqual(extract_entities([]), [])

    def test_entities_preserve_event_and_relation_fields(self):
        event = {
            "event_id": "0123456789abcdef",
            "title": "Acme Corp announces a launch",
            "summary": "The company opened a new site.",
            "related_event_ids": ["fedcba9876543210"],
            "articles": [
                {"uuid": "article-1", "title": "Acme Corp launches"},
                {"uuid": "article-2", "title": "Acme Corp opens site"},
            ],
        }

        enriched = extract_entities([event], nlp=FakeNLP())

        self.assertEqual(enriched[0]["event_id"], event["event_id"])
        self.assertEqual(
            enriched[0]["related_event_ids"],
            event["related_event_ids"],
        )
        self.assertEqual(len(enriched[0]["entities"]), 1)
        entity = enriched[0]["entities"][0]
        self.assertEqual(entity["name"], "Acme Corp")
        self.assertEqual(entity["article_ids"], ["article-1", "article-2"])
        self.assertEqual(entity["article_count"], 2)
        self.assertTrue(entity["in_event_summary"])
        self.assertNotIn("entities", event)


class MainPipelineEntityIntegrationTests(unittest.TestCase):
    def test_main_saves_clustered_and_enriched_outputs_in_order(self):
        trace = []
        article = {
            "title": "Acme Corp announces a launch",
            "incipit": "A new site opened.",
            "category": "technology",
            "relevance_prob": 0.9,
            "semantic_margin": 0.2,
        }
        event = {
            "event_id": "0123456789abcdef",
            "title": article["title"],
            "related_event_ids": [],
            "articles": [article],
        }
        enriched_event = {**event, "entities": []}
        filtered = {
            "passed": [article],
            "review": [],
            "dropped": [],
        }

        def fake_fetch_news(selected_feed_ids=None, use_grok=True):
            trace.append("fetch")
            self.assertTrue(use_grok)
            return [article]

        def fake_save_news(data, filename):
            trace.append(("save_news", filename, data))

        def fake_analyze_news(articles, show_all=False):
            trace.append("filter")
            return filtered

        def fake_cluster_events(articles, **kwargs):
            trace.append("cluster")
            self.assertTrue(kwargs["return_state"])
            return [event], None

        def fake_extract_entities(events):
            trace.append("extract_entities")
            return [enriched_event]

        def fake_save_entities(events, path):
            trace.append(("save_entities", path, events))

        with (
            patch("collectors.news.fetch_news", side_effect=fake_fetch_news),
            patch("collectors.news.fetch_public_article_bodies", return_value={"attempted": 0, "fetched": 0, "skipped": 0, "failed": 0}),
            patch("collectors.news.save_news", side_effect=fake_save_news),
            patch("preprocessing.semantic_filter.analyze_news", side_effect=fake_analyze_news),
            patch("preprocessing.event_cluster.cluster_events", side_effect=fake_cluster_events),
            patch("preprocessing.event_cluster.print_events"),
            patch("analysis.event_relationship_verifier.verify", side_effect=lambda events: trace.append("verify")),
            patch("analysis.cluster_reconciliation.reconcile", side_effect=lambda events, state: trace.append("reconcile") or events),
            patch("analysis.stock_extractor.run_stage", side_effect=lambda events, directory: trace.append("stocks")),
            patch("analysis.location_resolution.run", side_effect=lambda events: trace.append("locations")),
            patch("analysis.entity_extractor.extract_entities", side_effect=fake_extract_entities),
            patch("analysis.entity_extractor.save_entities", side_effect=fake_save_entities),
            redirect_stdout(io.StringIO()),
        ):
            main._process(MagicMock(), selected_feed_ids=["BBC:world"])

        clustered_save_index = trace.index(
            ("save_news", "clustered_events.json", [event])
        )
        extraction_index = trace.index("extract_entities")
        enriched_save_index = next(
            index
            for index, item in enumerate(trace)
            if isinstance(item, tuple) and item[0] == "save_entities"
        )

        self.assertLess(clustered_save_index, extraction_index)
        self.assertLess(extraction_index, enriched_save_index)
        self.assertLess(trace.index("verify"), trace.index("reconcile"))
        self.assertLess(trace.index("reconcile"), trace.index("locations"))
        self.assertLess(trace.index("locations"), enriched_save_index)
        self.assertLess(trace.index("locations"), trace.index("stocks"))
        self.assertEqual(trace[enriched_save_index][1], DEFAULT_OUTPUT_PATH)
        self.assertEqual(trace[enriched_save_index][2], [enriched_event])


if __name__ == "__main__":
    unittest.main()
