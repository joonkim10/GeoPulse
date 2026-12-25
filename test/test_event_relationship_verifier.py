import json
import os
import sqlite3
import tempfile
import unittest
from collections import Counter
from types import SimpleNamespace
from unittest.mock import Mock, patch

from analysis import event_relationship_verifier as v
from pipeline.run_context import RunContext


def answer(b="b", kind="RESPONSE", direction="A_TO_B"):
    return {
        "event_a_id": "a",
        "event_b_id": b,
        "relation": v.SPECIAL.get(kind, "RELATED_EVENT"),
        "relationship_type": kind,
        "direction": direction,
        "confidence": 0.8,
        "reason": "Evidence across both events resolves the conflicting claims.",
        "evidence": [{"article_id": k, "quote": "port"} for k in ("a", b)],
        "verification_level": "event_level",
        "event_level_verified": True,
    }


def response(*rows):
    return SimpleNamespace(
        output_text=json.dumps({"results": rows}),
        usage=SimpleNamespace(input_tokens=100, output_tokens=30),
    )


class Verification(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ctx = RunContext("verify", tmp.name)
        self.ctx.prepare()
        env = patch.dict(os.environ, GEOPULSE_VERIFY_EVENT_RELATIONSHIPS="1")
        env.start()
        self.addCleanup(env.stop)
        limit = patch.object(v.ec, "MAX_API_CALLS", 50)
        limit.start()
        self.addCleanup(limit.stop)
        self.api = Mock()
        self.events = [
            {
                "event_id": k,
                "title": t,
                "entities": ["Port"],
                "related_event_ids": ["old"],
                "articles": [{"uuid": k, "title": t, "incipit": "port news", "body": t}],
            }
            for k, t in zip(
                "abc",
                ["Flood shuts port", "Ships reroute after port closure", "New port opens overseas"],
            )
        ]
        self.candidates = [
            {
                "event_a_id": "a",
                "event_b_id": b,
                "relation": "MIXED",
                "conflicts": ["relation"],
                "claims": [{"reason": "shared topic"}],
            }
            for b in "bc"
        ]

    def run_mock(self, *responses, **kwargs):
        self.api.responses.create.side_effect = responses
        with patch.object(v.time, "sleep"):
            links = v.verify(
                self.events, self.ctx, candidates=self.candidates, api=self.api, workers=1, **kwargs
            )
        final = self.read("event_relationships")
        self.assertEqual(final["relationship_count"], len(links))
        self.assertTrue(
            all(
                item["event_level_verified"] is True and item["relation"] == "RELATED_EVENT"
                for item in final["relationships"]
            )
        )
        self.assertEqual(links, self.read("verified_event_relationships")["relationships"])
        self.audit = self.read("event_relationship_verification_audit")
        return links

    def read(self, name):
        return self.ctx.read_report(name + ".json")

    def test_context_conflict_topic_and_graph(self):
        links = self.run_mock(response(answer(), answer("c", "NONE", "NONE")))
        self.assertEqual(links, [answer()])
        self.assertEqual([e["related_event_ids"] for e in self.events], [["b"], ["a"], []])
        pair = json.loads(self.api.responses.create.call_args.kwargs["input"])["pairs"][0]
        self.assertTrue(pair["prior"]["conflicts"])
        self.assertEqual(pair["A"]["articles"][0]["body"], "Flood shuts port")
        self.assertEqual(self.audit["statistics"]["rejected"], 1)

    def test_partial_retry_direction_cache_and_invalidation(self):
        first = answer("b", "CAUSAL", "B_TO_A")
        second = answer("c", "COMMON_CAUSE", "SYMMETRIC")
        self.assertEqual(self.run_mock(response(first), response(second)), [first, second])
        self.assertEqual(
            len(json.loads(self.api.responses.create.call_args.kwargs["input"])["pairs"]), 1
        )
        self.assertEqual(self.audit["statistics"]["retry_calls"], 1)
        self.assertEqual(self.audit["statistics"]["input_tokens"], 200)
        self.assertEqual(self.run_mock(), [first, second])
        self.assertEqual(self.audit["statistics"]["cache_hits"], 2)
        self.events[1]["articles"][0]["body"] = "changed"
        self.run_mock(response(first))
        self.assertEqual(self.audit["statistics"]["cache_hits"], 1)
        self.assertEqual(self.run_mock(enabled=False), [])

    def test_bad_json_unknown_article_invented_quote(self):
        bad, fake = answer(), answer("c")
        bad["evidence"][0]["article_id"] = "unknown"
        fake["evidence"][1]["quote"] = "invented"
        self.assertFalse(
            self.run_mock(SimpleNamespace(output_text="{"), response(bad, fake), TimeoutError())
        )
        for item in self.audit["comparisons"]:
            self.assertIsNone(item["after"])
            self.assertEqual(len(item["errors"]), 3)
        self.assertEqual(self.audit["statistics"]["failed"], 2)

    def test_review_and_uncertain(self):
        same = answer("b", "SAME_EVENT", "SYMMETRIC")
        self.assertFalse(self.run_mock(response(same, answer("c", "UNCERTAIN", "UNKNOWN"))))
        self.assertEqual(self.read("event_merge_review")["relationships"], [same])
        self.assertEqual(len(self.events), 3)
        self.assertEqual(self.audit["statistics"]["uncertain"], 1)
        self.assertTrue(all(not e["related_event_ids"] for e in self.events))

    def test_invalid_graph(self):
        with self.assertRaises(ValueError):
            v.synchronize(self.events, [answer("missing")])
        with self.assertRaises(ValueError):
            v.synchronize(self.events, [answer("a")])

    def test_local_gpu_oom_halves_relationship_batch(self):
        pairs = []
        for left, right in (("a", "b"), ("a", "c")):
            pairs.append(
                {
                    "A": {
                        "event_id": left,
                        "articles": [{"article_id": left, "title": "port report"}],
                    },
                    "B": {
                        "event_id": right,
                        "articles": [{"article_id": right, "title": "port response"}],
                    },
                }
            )
        pending = {(pair["A"]["event_id"], pair["B"]["event_id"]): pair for pair in pairs}
        audit = {key: {"cache_key": str(key), "errors": [], "after": None} for key in pending}
        db = sqlite3.connect(":memory:")
        db.execute("CREATE TABLE decisions (key TEXT PRIMARY KEY, payload TEXT)")
        stats = Counter(
            api_calls=0,
            retry_calls=0,
            provider_counts=Counter(),
            model_counts=Counter(),
            fallback_reasons=Counter(),
            oom_retries=0,
            retry_pair_attempts=0,
        )
        batch_sizes = []

        def mock_request(_api, batch, _task):
            batch_sizes.append(len(batch))
            counts = Counter(
                api_calls=1,
                provider_counts=Counter(local_vllm=1),
                model_counts=Counter(mock=1),
                fallback_reasons=Counter(),
            )
            if len(batch) > 1:
                counts["provider_counts"] = Counter(local_vllm_error=1)
                return {}, counts, "local_gpu_oom", False
            item = answer(batch[0]["B"]["event_id"])
            return {v.ids(item): item}, counts, None, False

        with patch.object(v, "request", side_effect=mock_request), patch.object(v.time, "sleep"):
            v.adjudicate(
                pending,
                audit,
                db,
                stats,
                api=object(),
                workers=1,
                size=2,
                retries=1,
                task=v.RELATIONSHIP,
                budget=v.CallBudget(10),
            )

        self.assertEqual(batch_sizes, [2, 1, 1])
        self.assertEqual(
            [item["status"] for item in audit.values()], ["verified", "verified"]
        )
        self.assertEqual(stats["oom_retries"], 1)
        db.close()
