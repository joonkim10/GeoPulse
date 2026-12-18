"""Opt-in paid smoke test: python -m unittest test.integration_event_relationship_verifier."""
import os
import unittest

from analysis import event_relationship_verifier as v


@unittest.skipUnless(os.getenv("GEOPULSE_LIVE_TEST") == "1", "explicit opt-in required")
class LiveVerification(unittest.TestCase):
    def test_response_schema_and_quotes(self):
        pair = {"prior": {}}
        for key, title in zip("AB", ("Flood closes Harbor Road on Friday",
                                     "City reroutes buses in response to Friday's Harbor Road flood closure")):
            pair[key] = v.context(dict(event_id=key, title=title, articles=[dict(uuid=key, title=title)]))
        rows, _, error, _ = v.request(v.ec.get_client(), [pair])
        self.assertIsNone(error)
        self.assertTrue(v.valid(rows.get(("A", "B")), pair))
        self.assertEqual(rows["A", "B"]["relation"], "RELATED_EVENT")
