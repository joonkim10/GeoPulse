import unittest
from analysis.virtual_ocean_nodes import distance, inside, place_nodes, ocean_predicate

class OceanTests(unittest.TestCase):
    def test_distance(self):
        self.assertAlmostEqual(distance((0,0),(0,1)),111.195,places=2)
    def test_hole(self):
        outer=[[0,0],[10,0],[10,10],[0,10],[0,0]]
        hole=[[4,4],[6,4],[6,6],[4,6],[4,4]]
        ocean=ocean_predicate({"features":[{"geometry":{"type":"Polygon","coordinates":[outer,hole]}}]})
        self.assertTrue(ocean((2,2)))
        self.assertFalse(ocean((5,5)))
    def test_placement(self):
        real={"a":(0,0)}
        virtual,missing=place_nodes(real,[("a","b"),("x","y")],lambda p:p[0]>0)
        self.assertEqual(real,{"a":(0,0)})
        self.assertGreaterEqual(distance(real["a"],virtual["b"]),75)
        self.assertEqual(missing,["x","y"])
        self.assertEqual((virtual,missing),place_nodes(real,[("a","b"),("x","y")],lambda p:p[0]>0))
