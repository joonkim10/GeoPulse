"""Offline mocked regression tests for the six GeoPulse audit fixes."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

import admin_server
from analysis.entity_extractor import (
    canonical_entity,
    extract_article_entities,
    extract_entities,
)
from collectors import news as news_collector
from preprocessing import event_cluster as ec
from preprocessing import review_triage as rt
from preprocessing import semantic_filter as sf
from preprocessing.candidate_search import entity_neighbors


class FakeEntity:
    def __init__(self, text, label):
        self.text = text
        self.label_ = label


class ScriptedNLP:
    def __init__(self, ents_per_doc):
        self.ents_per_doc = ents_per_doc

    def pipe(self, docs, as_tuples, batch_size):
        for idx, (_, context) in enumerate(docs):
            ents = self.ents_per_doc[idx] if idx < len(self.ents_per_doc) else []
            yield SimpleNamespace(ents=ents), context


def make_article(
    uuid_val,
    title,
    summary="Summary text",
    body="",
    date="2026-12-17T12:00:00+00:00",
    url=None,
):
    return {
        "uuid": uuid_val,
        "title": title,
        "incipit": summary,
        "body": body,
        "published_at": date,
        "publisher": "BBC",
        "category": "politics",
        "original_url": url or f"https://www.bbc.com/news/{uuid_val}",
    }


class EventRelationshipTests(unittest.TestCase):
    def test_event_relationships_preserve_conflicts_deduplicate_and_mark_verification(self):
        articles = [
            make_article("a1", "Central bank raises rates"),
            make_article("a2", "Central bank hike details"),
            make_article("b1", "Markets drop after hike"),
            make_article("b2", "Stocks react to rate decision"),
            make_article("c1", "Unrelated storm warning"),
        ]
        events = [
            {"event_id": "evt_a", "title": "Central bank raises rates", "articles": articles[:2]},
            {"event_id": "evt_b", "title": "Markets drop after hike", "articles": articles[2:4]},
            {"event_id": "evt_c", "title": "Unrelated storm warning", "articles": articles[4:]},
        ]
        article_to_event = {0: "evt_a", 1: "evt_a", 2: "evt_b", 3: "evt_b", 4: "evt_c"}
        decisions = {
            (0, 2): {
                "relation": "RELATED_EVENT",
                "relationship_type": "IMPACT",
                "direction": "A_TO_B",
                "reason": "Rate hike explicitly cited as trigger for market drop.",
                "source": "llm",
                "similarity": 0.62,
            },
            # Contradictory direction from another article pair between the same two events
            (3, 1): {
                "relation": "RELATED_EVENT",
                "relationship_type": "IMPACT",
                "direction": "A_TO_B",
                "reason": "Opposite direction claim between the same events.",
                "source": "llm",
                "similarity": 0.58,
            },
            # Contradictory DIFFERENT_EVENT judgment on another article pair between evt_a and evt_b
            (0, 3): {
                "relation": "DIFFERENT_EVENT",
                "relationship_type": "TOPIC_ONLY",
                "direction": "NONE",
                "reason": "Separate commentary without direct link.",
                "source": "llm",
                "similarity": 0.50,
            },
            # Purely unrelated event pair should not appear in event_relationships.json
            (0, 4): {
                "relation": "DIFFERENT_EVENT",
                "relationship_type": "NONE",
                "direction": "NONE",
                "reason": "Completely unrelated.",
                "source": "llm",
                "similarity": 0.20,
            },
        }

        records = ec.build_event_relationships(articles, decisions, article_to_event, events)
        self.assertEqual(len(records), 1)
        rel = records[0]
        self.assertEqual((rel["event_a_id"], rel["event_b_id"]), ("evt_a", "evt_b"))
        self.assertEqual(rel["verification_level"], "article_pair_only")
        self.assertFalse(rel["event_level_verified"])
        self.assertEqual(rel["evidence_count"], 3)
        self.assertEqual(rel["relation"], "MIXED")
        self.assertEqual(len(rel["claims"]), 3)
        conflict_fields = {c["field"] for c in rel["conflicts"]}
        self.assertEqual(conflict_fields, {"relation", "direction"})

    def test_duplicate_article_pair_evidence_is_not_double_counted(self):
        a1 = make_article("dup-a", "Event A")
        a1_copy = make_article("dup-a", "Event A")
        b1 = make_article("dup-b", "Event B")
        events = [
            {"event_id": "evt_1", "title": "Event A", "articles": [a1, a1_copy]},
            {"event_id": "evt_2", "title": "Event B", "articles": [b1]},
        ]
        article_to_event = {0: "evt_1", 1: "evt_1", 2: "evt_2"}
        decisions = {
            (0, 2): {
                "relation": "RELATED_EVENT",
                "relationship_type": "RESPONSE",
                "direction": "A_TO_B",
                "reason": "Official response to Event A.",
                "source": "llm",
                "similarity": 0.70,
            },
            (1, 2): {
                "relation": "RELATED_EVENT",
                "relationship_type": "RESPONSE",
                "direction": "A_TO_B",
                "reason": "Official response to Event A.",
                "source": "llm",
                "similarity": 0.70,
            },
        }
        records = ec.build_event_relationships([a1, a1_copy, b1], decisions, article_to_event, events)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["evidence_count"], 1)


class EntityCanonicalizationTests(unittest.TestCase):
    def test_company_person_concept_and_country_fixes(self):
        for company in ("Nvidia", "OpenAI", "Samsung", "Anthropic", "Pfizer"):
            self.assertEqual(canonical_entity(company, "GPE"), (company, "ORG"))
            self.assertEqual(canonical_entity(company, "PERSON"), (company, "ORG"))
        self.assertEqual(canonical_entity("Howard Lutnick", "ORG"), ("Howard Lutnick", "PERSON"))
        self.assertEqual(canonical_entity("Trump", "ORG"), ("Trump", "PERSON"))
        self.assertIsNone(canonical_entity("AI", "GPE"))
        self.assertEqual(canonical_entity("Nigeria", "GPE"), ("Nigeria", "GPE"))

    def test_surname_never_merges_two_different_people_and_nigeria_recovered(self):
        event = {
            "event_id": "evt-1",
            "title": "Nigeria hosts tech forum with Donald Trump and Eric Trump",
            "summary": "Nvidia and OpenAI discuss policy in Nigeria.",
            "articles": [
                make_article(
                    "a1",
                    "Nigeria hosts tech forum with Donald Trump and Eric Trump",
                    summary="Nvidia and OpenAI discuss policy in Nigeria.",
                )
            ],
        }
        nlp = ScriptedNLP([
            [
                FakeEntity("Donald Trump", "PERSON"),
                FakeEntity("Eric Trump", "PERSON"),
                FakeEntity("Trump", "ORG"),
                FakeEntity("Nvidia", "GPE"),
                FakeEntity("AI", "GPE"),
            ],
            [
                FakeEntity("OpenAI", "PERSON"),
                FakeEntity("Howard Lutnick", "ORG"),
            ],
        ])
        enriched = extract_entities([event], nlp=nlp)[0]
        by_name_label = {(e["name"], e["label"]) for e in enriched["entities"]}
        # Two different Trumps must remain distinct and standalone "Trump" is not merged into either
        self.assertIn(("Donald Trump", "PERSON"), by_name_label)
        self.assertIn(("Eric Trump", "PERSON"), by_name_label)
        self.assertIn(("Trump", "PERSON"), by_name_label)
        self.assertIn(("Howard Lutnick", "PERSON"), by_name_label)
        self.assertIn(("Nvidia", "ORG"), by_name_label)
        self.assertIn(("OpenAI", "ORG"), by_name_label)
        self.assertIn(("Nigeria", "GPE"), by_name_label)
        self.assertNotIn(("AI", "GPE"), by_name_label)

        # Map locations must only include reliable locations (Nigeria), never Nvidia or AI
        map_names = {loc["name"] for loc in enriched["map_locations"]}
        self.assertEqual(map_names, {"Nigeria"})

        # Local entity candidate search remains compatible
        rows = extract_article_entities(event["articles"], nlp=ScriptedNLP([[FakeEntity("OpenAI", "GPE")]]))
        neighbors = entity_neighbors(rows + rows, lambda i, j: True, top_k=2)
        self.assertEqual(neighbors[0][0][0], 1)


class BoundedRetryAndPromptTests(unittest.TestCase):
    def test_retry_only_missing_or_malformed_not_uncertain_or_succeeded(self):
        self.assertEqual(ec.MAX_RETRIES, 2)
        pairs = [
            {"id": "0:1", "article_a": {"title": "A"}, "article_b": {"title": "B"}},
            {"id": "0:2", "article_a": {"title": "A"}, "article_b": {"title": "C"}},
            {"id": "0:3", "article_a": {"title": "A"}, "article_b": {"title": "D"}},
        ]
        seen_ids_per_call = []

        def fake_create(**kwargs):
            payload = json.loads(kwargs["input"])
            ids = [p["id"] for p in payload["pairs"]]
            seen_ids_per_call.append(ids)
            call_num = len(seen_ids_per_call)
            usage = SimpleNamespace(
                input_tokens=100,
                output_tokens=50,
                input_tokens_details=SimpleNamespace(cached_tokens=0),
            )
            if call_num == 1:
                # 0:1 succeeds, 0:2 returns valid UNCERTAIN (must NOT retry), 0:3 is missing
                results = [
                    {
                        "id": "0:1",
                        "relation": "SAME_EVENT",
                        "relationship_type": "SAME_EVENT",
                        "direction": "NONE",
                        "reason": "Same concrete announcement.",
                    },
                    {
                        "id": "0:2",
                        "relation": "UNCERTAIN",
                        "relationship_type": "UNKNOWN",
                        "direction": "NONE",
                        "reason": "Insufficient detail in excerpts.",
                    },
                ]
            else:
                # Retry resolves 0:3
                results = [
                    {
                        "id": "0:3",
                        "relation": "DIFFERENT_EVENT",
                        "relationship_type": "TOPIC_ONLY",
                        "direction": "NONE",
                        "reason": "Shared actor only.",
                    }
                ]
            return SimpleNamespace(
                status="completed",
                output_text=json.dumps({"results": results}),
                usage=usage,
            )

        fake_client = SimpleNamespace(
            responses=SimpleNamespace(create=fake_create)
        )
        statistics = {
            "api_calls": 0,
            "llm_pairs": 0,
            "cache_hits": 0,
            "input_tokens": 0,
            "cached_input_tokens": 0,
            "output_tokens": 0,
        }
        with (
            patch.object(ec, "get_client", return_value=fake_client),
            patch.object(ec.time, "sleep"),
            redirect_stdout(io.StringIO()),
        ):
            resolved = ec.call_llm(pairs, statistics)

        self.assertEqual(seen_ids_per_call, [["0:1", "0:2", "0:3"], ["0:3"]])
        self.assertEqual(set(resolved.keys()), {"0:1", "0:2", "0:3"})
        self.assertEqual(statistics["api_calls"], 2)
        self.assertEqual(statistics["retry_api_calls"], 1)
        self.assertEqual(statistics["retry_pairs"], 1)
        self.assertGreater(statistics["retry_estimated_cost_usd"], 0)

    def test_prompt_rules_and_payload_excerpt_dedup(self):
        self.assertIn("chronology", ec.SYSTEM_PROMPT.casefold())
        self.assertIn("same concrete", ec.SYSTEM_PROMPT.casefold())
        art = make_article("p1", "Title", summary="Short summary", body="Full article body text")
        payload = ec.article_payload(art)
        self.assertEqual(payload["evidence_excerpt"], "Full article body text")
        self.assertNotIn("summary", payload)
        art_no_body = make_article("p2", "Title", summary="Fallback summary", body="")
        self.assertEqual(ec.article_payload(art_no_body)["evidence_excerpt"], "Fallback summary")


class BodyEnrichmentTests(unittest.TestCase):
    def test_rss_body_preserved_and_not_duplicated_when_identical(self):
        from datetime import datetime, timezone
        now_tuple = datetime.now(timezone.utc).timetuple()
        entry_with_body = {
            "title": "EU announces semiconductor grant",
            "link": "https://www.bbc.com/news/world-123",
            "summary": "Short RSS summary.",
            "published_parsed": now_tuple,
            "content": [{"value": "<p>Full RSS body text with details about the grant.</p>"}],
        }
        article = news_collector.build_article(entry_with_body, "BBC", "world")
        self.assertIsNotNone(article)
        self.assertEqual(article["incipit"], "Short RSS summary.")
        self.assertIn("Full RSS body text", article["body"])

        entry_duplicate = {
            "title": "EU announces semiconductor grant",
            "link": "https://www.bbc.com/news/world-124",
            "summary": "Identical text.",
            "published_parsed": now_tuple,
            "content": [{"value": "<p>Identical text.</p>"}],
        }
        article_dup = news_collector.build_article(entry_duplicate, "BBC", "world")
        self.assertIsNotNone(article_dup)
        self.assertEqual(article_dup["incipit"], "Identical text.")
        self.assertEqual(article_dup["body"], "")

    def test_public_body_fetcher_respects_allowlist_paywall_and_limit(self):
        articles = [
            make_article("ok", "Trusted public", url="https://www.bbc.com/news/world-1"),
            make_article("untrusted", "Untrusted", url="https://example.com/article-2"),
            make_article("paywall", "Paywalled", url="https://www.cnbc.com/2026/12/17/story.html"),
            make_article("has-body", "Already filled", body="Existing RSS body", url="https://www.bbc.com/news/world-2"),
        ]

        class FakeResponse:
            def __init__(self, status_code, html):
                self.status_code = status_code
                self.headers = {"Content-Type": "text/html; charset=utf-8"}
                self._html = html.encode("utf-8")

            def iter_content(self, chunk_size=65536):
                yield self._html

            def close(self):
                pass

        class FakeSession:
            def __init__(self):
                self.headers = {}
                self.requested = []

            def get(self, url, **kwargs):
                self.requested.append(url)
                if "cnbc.com" in url:
                    return FakeResponse(
                        200,
                        "<html><body><p>Subscribe to continue reading this article " + ("x" * 300) + "</p></body></html>",
                    )
                return FakeResponse(
                    200,
                    "<html><body><article><p>" + ("Detailed public reporting sentence. " * 15) + "</p></article></body></html>",
                )

        session = FakeSession()
        with (
            patch("trafilatura.extract", side_effect=lambda raw, **kw: raw.decode("utf-8")),
            redirect_stdout(io.StringIO()),
        ):
            stats = news_collector.fetch_public_article_bodies(articles, max_requests=5, session=session)

        self.assertEqual(len(session.requested), 2)
        self.assertTrue(articles[0]["body"])
        self.assertEqual(articles[1]["body"], "")
        self.assertEqual(articles[2]["body"], "")
        self.assertEqual(articles[3]["body"], "Existing RSS body")
        self.assertEqual(stats["fetched"], 1)


class ReviewTriageAndAdminTests(unittest.TestCase):
    def test_borderline_category_conflict_routed_to_review_instead_of_drop(self):
        scored = {
            "has_title": True,
            "title_words": 9,
            "kw_hit": False,
            "relevance_prob": 0.3991,
            "peak": 0.08,
            "category": "misc_noise",
            "best_relevant_category": "politics",
            "irrelevant_category": "misc_noise",
            "semantic_score": 0.50,
            "semantic_margin": -0.0082,
            "max_any_score": 0.5082,
        }
        status, reason = sf.decide(scored, 0.60, 0.40, 0.02, 0.35, 0.05)
        self.assertEqual(status, "review")
        self.assertIn("Borderline category conflict", reason)

    def test_review_articles_not_auto_passed_and_manual_approval_persists(self):
        review_articles = [
            {**make_article("rev-1", "EU fines platform"), "reason": "Borderline category conflict", "relevance_prob": 0.45},
            {**make_article("rev-2", "Local cafe closes"), "reason": "Uncertain relevance", "relevance_prob": 0.42},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            approvals_path = Path(tmp) / "review_approvals.json"

            # Without explicit approval, nothing is auto-passed
            approved, report = rt.select_approved_review_articles(
                review_articles,
                approvals_path=approvals_path,
                enable_llm_triage=False,
            )
            self.assertEqual(approved, [])
            self.assertFalse(report["auto_pass_enabled"])
            self.assertEqual(report["counts"]["pending_review"], 2)

            # Approve rev-1 and reject rev-2
            rt.set_review_approval("rev-1", "approve", "Major regulatory event", path=approvals_path)
            rt.set_review_approval("rev-2", "reject", "Local story", path=approvals_path)

            approved2, report2 = rt.select_approved_review_articles(
                review_articles,
                approvals_path=approvals_path,
                enable_llm_triage=False,
            )
            self.assertEqual([a["uuid"] for a in approved2], ["rev-1"])
            self.assertEqual(report2["counts"], {"approved": 1, "rejected": 1, "pending_review": 0})

    def test_admin_exposes_event_relationships_and_review_queue(self):
        with tempfile.TemporaryDirectory() as tmp:
            raw_dir = Path(tmp) / "raw"
            raw_dir.mkdir()
            approvals_path = Path(tmp) / "review_approvals.json"
            (raw_dir / "event_relationships.json").write_text(
                json.dumps({
                    "schema_version": 1,
                    "verification_note": "Article-pair aggregation only.",
                    "relationship_count": 1,
                    "relationships": [{
                        "event_a_id": "e1",
                        "event_b_id": "e2",
                        "relationship_type": "RESPONSE",
                        "direction": "A_TO_B",
                        "evidence_count": 2,
                        "verification_level": "article_pair_only",
                        "event_level_verified": False,
                        "conflicts": [],
                    }],
                }),
                encoding="utf-8",
            )
            (raw_dir / "review_news.json").write_text(
                json.dumps([make_article("rev-1", "Review article")]),
                encoding="utf-8",
            )
            with (
                patch.object(admin_server, "RAW_DIR", raw_dir),
                patch.object(admin_server, "RUNS_DIR", Path(tmp) / "runs"),
                patch.object(admin_server, "DEFAULT_APPROVALS_PATH", approvals_path),
            ):
                rel_payload = admin_server._relationships_payload()
                self.assertTrue(rel_payload["available"])
                self.assertEqual(rel_payload["relationship_count"], 1)
                self.assertFalse(rel_payload["event_level_verified"])

                rev_payload = admin_server._review_queue_payload()
                self.assertEqual(rev_payload["total"], 1)
                self.assertEqual(rev_payload["counts"]["pending"], 1)

                self.assertIn("event_relationships", admin_server.JSON_FILES_BY_ID)
                self.assertIn("review_decisions", admin_server.JSON_FILES_BY_ID)


if __name__ == "__main__":
    unittest.main()
