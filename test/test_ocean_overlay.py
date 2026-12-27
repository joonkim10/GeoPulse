import unittest
from unittest.mock import patch
from analysis.ocean_overlay import build_ocean_overlay

class OceanOverlayTests(unittest.TestCase):
    def test_overlay_keeps_real_coordinates_separate(self):
        events=[{"event_id":"a","title":"A"},{"event_id":"b","title":"B"}]
        shown=[{"id":"a","coords":[1,2]}]
        with patch("analysis.ocean_overlay.place_nodes", return_value=({"b":(3,4)}, [])) as place:
            result=build_ocean_overlay(shown,events,[{"event_a_id":"a","event_b_id":"b"}],ocean=lambda p: True)
        self.assertEqual(shown[0]["coords"],[1,2])
        self.assertEqual(result["nodes"][0]["coords"],[3,4])
        self.assertFalse(result["nodes"][0]["is_actual_location"])
        place.assert_called_once()

    def test_no_links_no_virtual_nodes(self):
        result=build_ocean_overlay([{"id":"a","coords":[1,2]}],[{"event_id":"a"}],[])
        self.assertEqual(result["nodes"],[])

    def test_disconnected_nodes_reported(self):
        with patch("analysis.ocean_overlay.place_nodes",return_value=({},["b"])):
            result=build_ocean_overlay([], [{"event_id":"a"},{"event_id":"b"}],
                [{"event_a_id":"a","event_b_id":"b"}],ocean=lambda p: True)
        self.assertEqual(result["unplaced_event_ids"],["b"])

    def test_map_artifact_includes_overlay(self):
        from analysis.map_localization import generate_map_display_events, Settings
        from types import SimpleNamespace
        import tempfile
        from pipeline.run_context import RunContext
        with tempfile.TemporaryDirectory() as tmp:
            ctx=RunContext(run_id="overlay-test",data_dir=tmp)
            ctx.prepare()
            with patch("analysis.map_localization._frontend_relationships",return_value=[]):
                artifact=generate_map_display_events([],ctx,settings=Settings(enabled=False))
            self.assertEqual(artifact["virtual_ocean_overlay"]["nodes"],[])
            self.assertEqual(ctx.read_json("map_display_events.json")["virtual_ocean_overlay"]["schema_version"],1)
