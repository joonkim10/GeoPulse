"""저장된 점수와 작은 행렬로 모델별 경계값을 확인한다. GPU·API 호출 없음."""
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import numpy as np

from preprocessing import event_cluster as ec
from preprocessing import semantic_filter as sf


class RetrievalTests(unittest.TestCase):
    def setUp(self):
        self.dates = [datetime(2026, 12, 25, tzinfo=timezone.utc)] * 4
        # (0, 3)은 양쪽에서 모두 3위다. (0, 2)는 0번 기사에서만 2위다.
        self.sim = np.array([
            [1, .51, .48, .45],
            [.51, 1, .53, .52],
            [.48, .53, 1, .50],
            [.45, .52, .50, 1],
        ])

    def pairs(self, model=ec.BGE_LARGE, **kwargs):
        return ec.find_candidate_pairs(
            self.sim, self.sim, self.dates, 72, model_name=model, **kwargs
        )

    def test_bge_preserves_two_neighbors_from_either_direction(self):
        self.assertNotIn((0, 3), self.pairs())
        self.assertIn((0, 2), self.pairs())
        self.assertIn((0, 3), self.pairs(ec.LEGACY_MODEL_NAME))
        self.assertIn((0, 3), self.pairs("another-model"))

    def test_cutoff_is_inclusive_and_applies_per_signal(self):
        combined = np.full((4, 4), .60)
        combined[0, 3] = combined[3, 0] = .55
        details = {}
        ec.find_candidate_pairs(
            self.sim, combined, self.dates, 72, details_out=details,
            model_name=ec.BGE_LARGE,
        )
        self.assertEqual(set(details[0, 3]["signals"]), {"embedding_combined"})

    def test_dates_and_absolute_floor_still_apply(self):
        self.dates[1] -= timedelta(hours=73)
        self.assertNotIn((0, 1), self.pairs())
        self.assertIn((0, 3), self.pairs())
        self.sim[0, 3] = self.sim[3, 0] = .29
        self.assertNotIn((0, 3), self.pairs())

    def test_lexical_and_entity_candidates_survive(self):
        titles = ["Acme solar", "rain", "snow", "Acme wind"]
        entity = [{"normalized": "acme", "label": "ORG"}]
        details = {}
        self.pairs(
            articles=[{"title": title} for title in titles],
            entity_rows=[entity, [], [], entity], details_out=details,
        )
        self.assertEqual(set(details[0, 3]["signals"]), {"bm25", "entity"})


class SemanticTests(unittest.TestCase):
    def passed(self, margin, model=sf.BGE_BASE, **kwargs):
        score = dict(
            has_title=True, max_any_score=.7, title_words=6, kw_hit=False,
            relevance_prob=.68, semantic_margin=margin, peak=.07,
            category="tech", secondary_category="economy", category_margin=.03,
            best_relevant_category="tech", semantic_score=.7,
            irrelevant_category="other", irrelevant_score=.7 - margin,
            category_scores={}, irrelevant_scores={},
        )
        with patch.object(sf, "MODEL_NAME", model), patch.object(
            sf, "score_articles", return_value=[score]
        ):
            return bool(sf.semantic_filter([{"title": "Sample"}], show_all=False, **kwargs))

    def test_only_bge_base_gets_lower_margin(self):
        self.assertTrue(self.passed(.015))
        self.assertFalse(self.passed(.0149))
        self.assertFalse(self.passed(.015, model="another-model"))
        self.assertTrue(self.passed(.020, model="another-model"))

    def test_explicit_thresholds_take_precedence(self):
        self.assertFalse(self.passed(.015, min_margin=.02))
        self.assertTrue(self.passed(.012, min_margin=0))
        self.assertFalse(self.passed(.015, pass_prob=.70))
