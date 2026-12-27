"""Offline regression tests: no live models, network, production cache, or API."""
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from analysis.entity_extractor import canonical_entity, extract_article_entities, extract_entities
from preprocessing import event_cluster as ec
from preprocessing.candidate_search import lexical_neighbors, fuse_rankings


def article(title, summary="", date="2026-12-17T12:00:00+00:00", category="technology"):
    return {"uuid": title, "title": title, "incipit": summary,
            "published_at": date, "category": category, "publisher": "Test"}


class FakeEntity:
    def __init__(self, text, label):
        self.text, self.label_ = text, label


class FakeNLP:
    def pipe(self, docs, as_tuples, batch_size):
        for _, context in docs:
            yield type("Doc", (), {"ents": [FakeEntity("AI", "GPE"),
                  FakeEntity("Nvidia", "GPE"), FakeEntity("NVIDIA", "ORG"),
                  FakeEntity("Trump", "ORG"), FakeEntity("Donald Trump", "PERSON")]})(), context


class FakeModel:
    def encode(self, texts, **kwargs):
        # All different / orthogonal: search can still find lexical/entity candidates.
        return np.eye(len(texts))


def decision(kind="COMPETITION", direction="SYMMETRIC"):
    return {"relation": "RELATED_EVENT", "relationship_type": kind,
            "direction": direction, "reason": "A specific supported relationship."}


def stats():
    return {"api_calls": 0, "llm_pairs": 0, "cache_hits": 0,
            "input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0}


class HybridTests(unittest.TestCase):
    def setUp(self):
        self.articles = [
            article("Tesla seeks robotaxi permit", "Tesla seeks driverless permit", category="technology"),
            article("Uber faces robotaxi competition", "Analysts cite Tesla competition", category="economy"),
            article("Tesla vehicle announcement", "Tesla announces separate event", date="2026-12-01T12:00:00+00:00"),
            article("Other unrelated event", "No connection", category="politics"),
        ]
        self.dates = [ec.parse_date(a["published_at"]) for a in self.articles]

    def test_bm25_cross_category_and_time_filter(self):
        ranks = lexical_neighbors(self.articles, lambda i,j: ec.time_compatible(self.dates[i],self.dates[j],72))
        self.assertEqual(ranks[0][0][0], 1)
        self.assertNotIn(2, [i for i,_ in ranks[0]])

    def test_fusion_pair_dedup_and_rank(self):
        details = fuse_rankings({"a": {0: [(1, 4)], 1: [(0, 5)]}, "b": {1: [(0, 2)]}})
        self.assertEqual(set(details), {(0,1)})
        self.assertEqual(set(details[0,1]["signals"]), {"a","b"})
        self.assertAlmostEqual(details[0,1]["rrf"], 2/21)

    def test_hybrid_retrieves_without_embedding(self):
        sim = np.eye(4)
        ent = [[{"normalized":"tesla","label":"ORG"}]] * 3 + [[]]
        details = {}
        pairs = ec.find_candidate_pairs(
            sim,
            sim,
            self.dates,
            72,
            self.articles,
            ent,
            details,
            candidate_thresholds={"event_title": 0.5, "event_article": 0.5},
        )
        self.assertIn((0,1), pairs)
        self.assertNotIn((0,2), pairs)
        self.assertEqual(set(details[0,1]["signals"]), {"bm25","entity"})

    def test_entity_corrections_and_alias_dedup(self):
        self.assertEqual(canonical_entity("Nvidia", "GPE"), ("Nvidia","ORG"))
        self.assertEqual(canonical_entity("SpaceX", "PERSON"), ("SpaceX","ORG"))
        self.assertIsNone(canonical_entity("AI", "GPE"))
        entities = extract_article_entities(self.articles[:1], nlp=FakeNLP())[0]
        self.assertEqual({(e["name"],e["label"]) for e in entities},
                         {("Nvidia","ORG"),("Donald Trump","PERSON")})
        self.assertEqual(len(entities),2)
        event = {"event_id":"1", "related_event_ids":["2"], "title":"Tesla", "articles":[self.articles[0]]}
        enriched = extract_entities([event], nlp=FakeNLP())[0]
        self.assertEqual(enriched["related_event_ids"],["2"])
        self.assertNotIn("entities",event)

    def test_relation_type_validation(self):
        self.assertTrue(ec.valid_decision(decision()))
        self.assertFalse(ec.valid_decision(decision("TOPIC_ONLY","NONE")))
        self.assertFalse(ec.valid_decision(decision("CAUSAL","SYMMETRIC")))
        self.assertFalse(ec.valid_decision({"relation":[],"reason":"x","direction":"NONE","relationship_type":"NONE"}))
        self.assertTrue(ec.valid_decision({"relation":"DIFFERENT_EVENT","relationship_type":"TOPIC_ONLY",
                                           "direction":"NONE","reason":"Same broad topic only."}))

    def test_cache_orientation_and_no_duplicate_api(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(ec,"CACHE_DIR",Path(tmp)), patch.object(ec,"CACHE_PATH",Path(tmp)/"cache.sqlite3"):
            conn = ec.open_cache()
            try:
                conn.execute("CREATE TABLE pair_cache_v3 (old TEXT)")
                conn.commit()
                first = self.articles[:2]
                sim = np.eye(2)
                out = {}
                def mock_llm(requests, _stats):
                    self.assertEqual(len(requests),1)
                    return {requests[0]["id"]:decision("IMPACT","A_TO_B")}
                with patch.object(ec,"call_llm",side_effect=mock_llm):
                    ec.classify_pairs([(0,1),(1,0)], first,sim,out,conn,stats())
                reversed_output = {}
                second_stats = stats()
                with patch.object(ec,"call_llm",side_effect=AssertionError("cache should hit")):
                    ec.classify_pairs([(0,1)], list(reversed(first)),sim,reversed_output,conn,second_stats)
                self.assertEqual(second_stats["cache_hits"],1)
                self.assertNotEqual(out[0,1]["direction"],reversed_output[0,1]["direction"])
                self.assertEqual(conn.execute("SELECT count(*) FROM pair_cache_v4").fetchone()[0],1)
                self.assertTrue(conn.execute("SELECT name FROM sqlite_master WHERE name='pair_cache_v3'").fetchone())
            finally:
                conn.close()

    def test_budget_and_missing_output_not_cached(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(ec,"CACHE_DIR",Path(tmp)), patch.object(ec,"CACHE_PATH",Path(tmp)/"cache.sqlite3"), patch.object(ec,"MAX_LLM_PAIRS",1):
            conn = ec.open_cache()
            try:
                out = {}; stat = stats()
                with patch.object(ec,"call_llm",return_value={}):
                    ec.classify_pairs([(0,1),(0,2)],self.articles,np.eye(4),out,conn,stat)
                self.assertEqual(stat["llm_pairs"],1)
                self.assertEqual(out[0,1]["relation"],"UNCERTAIN")
                self.assertNotIn((0,2),out)
                self.assertEqual(conn.execute("SELECT count(*) FROM pair_cache_v4").fetchone()[0],0)
            finally:
                conn.close()

    def test_batch_max_eight(self):
        a=[article("Unique "+str(i)) for i in range(12)]
        pairs=[(0,i) for i in range(1,12)]
        sizes=[]
        with tempfile.TemporaryDirectory() as tmp, patch.object(ec,"CACHE_DIR",Path(tmp)), patch.object(ec,"CACHE_PATH",Path(tmp)/"cache.sqlite3"):
            conn=ec.open_cache()
            try:
                def fake(requests,_stats):
                    sizes.append(len(requests))
                    return {r["id"]:decision() for r in requests}
                with patch.object(ec,"call_llm",side_effect=fake):
                    ec.classify_pairs(pairs,a,np.eye(12),{},conn,stats())
                self.assertEqual(sizes,[8,3])
            finally:
                conn.close()

    def test_complete_mock_pipeline_and_audit(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(ec,"RAW_DIR",Path(tmp)), patch.object(ec,"CACHE_DIR",Path(tmp)), patch.object(ec,"CACHE_PATH",Path(tmp)/"cache.sqlite3"), patch("analysis.entity_extractor.extract_article_entities",return_value=[[],[]]), redirect_stdout(io.StringIO()):
            def mock_llm(requests, usage):
                usage["api_calls"]+=1
                return {r["id"]:decision() for r in requests}
            with patch.object(ec,"call_llm",side_effect=mock_llm):
                with patch.object(ec, "RERANK_ENABLED", False):
                    events=ec.cluster_events(self.articles[:2], model=FakeModel())
            self.assertEqual(len(events),2)
            self.assertEqual(events[0]["related_event_ids"],[events[1]["event_id"]])
            self.assertEqual(events[1]["related_event_ids"],[events[0]["event_id"]])
            audit=json.loads((Path(tmp)/"cluster_pair_audit.json").read_text())
            self.assertEqual(audit["statistics"]["api_calls"],1)
            self.assertIn("bm25",audit["comparisons"][0]["candidate_signals"])
            self.assertEqual(audit["comparisons"][0]["relationship_type"],"COMPETITION")

    def test_local_vllm_oom_splits_batches_without_repeating_successful_pairs(self):
        class MockGpuOom(Exception):
            status_code = 503
            body = {"error": "CUDA out of memory"}

        calls = []

        def respond(**request):
            rows = json.loads(request["input"])["pairs"]
            calls.append([row["id"] for row in rows])
            if len(rows) > 1:
                raise MockGpuOom()
            return SimpleNamespace(
                status="completed",
                output_text=json.dumps(
                    {"results": [{"id": rows[0]["id"], **decision()}]}
                ),
                usage=SimpleNamespace(
                    input_tokens=5,
                    output_tokens=3,
                    input_tokens_details=None,
                ),
                model="mock-local",
            )

        api = SimpleNamespace(responses=SimpleNamespace(create=respond))
        pairs = [
            {"id": f"0:{index}", "article_a": {}, "article_b": {}}
            for index in range(1, 5)
        ]
        statistics = stats()
        with (
            patch.dict(
                "os.environ",
                {"GEOPULSE_LOCAL_LLM_BASE_URL": "http://mock/v1"},
                clear=False,
            ),
            patch.object(ec, "MAX_API_CALLS", 20),
            patch.object(ec, "MAX_RETRIES", 0),
            patch.object(ec, "get_generation_client", return_value=api),
            patch("openai.APIStatusError", MockGpuOom),
            redirect_stdout(io.StringIO()),
        ):
            resolved = ec.call_llm(pairs, statistics)

        self.assertEqual(set(resolved), {row["id"] for row in pairs})
        self.assertEqual(statistics["api_calls"], 7)
        self.assertEqual(statistics["oom_retries"], 3)
        successful_ids = [batch[0] for batch in calls if len(batch) == 1]
        self.assertEqual(sorted(successful_ids), sorted(row["id"] for row in pairs))
        self.assertEqual(len(successful_ids), len(set(successful_ids)))


if __name__ == "__main__":
    unittest.main()
