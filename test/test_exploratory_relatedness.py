import json
import unittest
from analysis import exploratory_relatedness as r
from analysis.run_exploratory_relatedness import report


class RelatednessTests(unittest.TestCase):
    def setUp(self):
        self.data={"A":"a","B":"b","events":{
            "a":{"articles":[{"article_id":"aa","title":"‘Oil’  prices rose","incipit":"","body":""}]},
            "b":{"articles":[{"article_id":"bb","title":"Fuel imports increased","incipit":"","body":""}]}}}
        self.row=dict(verdict="REVIEW",strength="STRONG",direction="UNKNOWN",
            intermediate_event_ids=[],explanation_ko="[약] 사실: 유가 상승. 추론: 수입 비용 영향.",
            mechanism="oil import costs",facts=["oil prices rose"],inferences=["possible costs"],
            alternative_causes=[],common_cause="",evidence=[
                dict(event_id="a",article_id="aa",quote="'Oil' prices rose",occurrence_date="",supports_next=False),
                dict(event_id="b",article_id="bb",quote="Fuel imports increased",occurrence_date="",supports_next=False)])
    def test_strong_review_and_source_quote(self):
        row=r.validate(self.row,self.data)
        self.assertEqual(row["strength"],"STRONG")
        self.assertEqual(row["verdict"],"REVIEW")
        self.assertTrue(row["explanation_ko"].startswith("[강]"))
        self.assertEqual(row["evidence"][0]["quote"],"‘Oil’  prices rose")
    def test_invented_quote_rejected(self):
        self.row["evidence"][0]["quote"]="Oil prices fell"
        self.assertIsNone(r.validate(self.row,self.data))
    def test_missing_endpoint_rejected(self):
        self.row["evidence"].pop()
        self.assertIsNone(r.validate(self.row,self.data))
    def test_none_strength_consistency(self):
        self.row["strength"]="NONE"
        self.assertIsNone(r.validate(self.row,self.data))
    def test_direction(self):
        self.row.update(verdict="CORRELATION",direction="A_TO_B")
        self.assertEqual(r.validate(self.row,self.data)["direction"],"UNKNOWN")
    def test_causal_without_grounding(self):
        self.row.update(verdict="CAUSAL",direction="A_TO_B")
        self.assertIsNone(r.validate(self.row,self.data))
    def test_unicode(self):
        self.assertEqual(r.exact_quote("Café", "Cafe\u0301"),"Cafe\u0301")
    def test_counts(self):
        c={"regions":["AF","AS"]}
        rows=[{"candidate":c,"raw_verdict":"REVIEW","judgment":r.validate(self.row,self.data)}]
        stats=report([c],rows,[c])["totals"]
        self.assertEqual((stats["non_none"],stats["quote_valid"],stats["visible"],stats["STRONG"]),(1,1,1,1))
    def test_candidate_union(self):
        events=[{"event_id":str(i),"title":"oil shipping fuel energy","summary":"trade logistics",
            "articles":[],"entities":[],"primary_location":{"country_code":cc}}
            for i,cc in enumerate(["KR","BR","US","ZA","DE","IN","MX","JP","FR","NG","CA","AU"])]
        candidates,meta=r.discover(events,[],per_event=8,per_region=5)
        ids={r.pair_id(x) for x in candidates}
        self.assertEqual(len(ids),len(candidates))
        self.assertEqual(meta["possible"],66)
        self.assertGreater(len(ids),meta["legacy"])
        self.assertTrue(any("region_top_k" in x["selection"] for x in candidates))
