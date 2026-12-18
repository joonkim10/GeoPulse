import os
import unittest

from analysis.geocoder import GeoNames, valid


@unittest.skipUnless(os.getenv("GEONAMES_USERNAME"), "requires GeoNames credentials")
class LiveGeoNames(unittest.TestCase):
    def test_tokyo(self):
        results = GeoNames(os.environ["GEONAMES_USERNAME"]).search("Tokyo", "JP", 5)
        self.assertTrue(any(valid(p) and p["precision"] == "city" for p in results))
