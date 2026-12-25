"""Offline checks for both analysis branches and their dashboard state."""

import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import admin_server
import main
from pipeline.analysis_progress import AnalysisProgress, read_analysis_progress
from pipeline.run_context import RunContext
from run_logging import _LoggerStream


class ParallelAnalysisTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.ctx = RunContext("parallel-test", root)
        self.ctx.prepare()
        self.logs = root / "logs"
        self.location = self.enterContext(patch("analysis.location_resolution.run"))
        self.stocks = self.enterContext(patch("analysis.stock_extractor.run_stage"))
        self.prices = self.enterContext(patch("analysis.yfinance_prices.run_stage"))
        self.map_copy = self.enterContext(patch("analysis.map_localization.generate_map_display_events"))
        self.events = [{"event_id": "a", "primary_location": "old", "entities": [{"name": "before"}]}]

    def test_gpu_stages_run_sequentially_and_keep_independent_checkpoints(self):
        for checkpoint in ("collection", "clustering", "location"):
            with self.subTest(checkpoint=checkpoint):
                trace = []
                events = [{"event_id": "a", "primary_location": "old", "entities": [{"name": "before"}]}]

                def location(rows, **kwargs):
                    trace.append("location_start")
                    rows[0]["primary_location"] = "new"
                    rows[0]["entities"][0]["name"] = "after"
                    trace.append("location_end")
                    return "partial_failure"

                def stocks(rows, ctx):
                    trace.append("stocks_start")
                    live = read_analysis_progress(self.logs, ctx.run_id, True)
                    self.assertEqual(live["location"]["status"], "warning")
                    self.assertEqual(live["stock_extraction"]["status"], "running")
                    self.assertNotIn("primary_location", rows[0])
                    self.assertEqual(rows[0]["entities"][0]["name"], "after")
                    rows[0]["entities"][0]["name"] = "stock-only mutation"
                    trace.append("stocks_end")
                    return {"analyzed_events": 1}

                def prices(ctx):
                    trace.append("prices")
                    live = read_analysis_progress(self.logs, ctx.run_id, True)
                    self.assertEqual(live["stock_extraction"]["status"], "completed")

                self.location.side_effect = location
                self.stocks.side_effect = stocks
                self.prices.side_effect = prices
                self.map_copy.reset_mock()
                status = main._run_final_analysis(events, self.ctx, use_grok=False, start_from=checkpoint)
                self.assertEqual(status, "partial_failure")
                self.map_copy.assert_called_once_with(events, self.ctx)
                self.assertEqual(
                    trace,
                    ["location_start", "location_end", "stocks_start", "stocks_end", "prices"],
                )
                self.assertEqual(events[0]["entities"][0]["name"], "after")
                self.assertEqual(self.ctx.read_json("entity_enriched_events.json")[0]["primary_location"], "new")
                final = read_analysis_progress(self.logs, self.ctx.run_id, False)
                self.assertEqual(final["location"]["status"], "warning")
                self.assertEqual(final["prices"]["status"], "completed")

    def test_map_generation_runs_after_gpu_stock_stage(self):
        trace = []

        def stocks(rows, ctx):
            trace.append("stock")
            return {"failed_events": 1}

        self.stocks.side_effect = stocks
        self.location.return_value = "success"
        self.map_copy.side_effect = lambda *args: trace.append("map")
        main._run_final_analysis(self.events, self.ctx, use_grok=False)
        self.assertEqual(trace, ["stock", "map"])
        final = read_analysis_progress(self.logs, self.ctx.run_id, False)
        self.assertEqual(final["stock_extraction"]["status"], "warning")
        self.assertEqual(final["map_localization"]["status"], "completed")

    def test_worker_exception_propagates_and_does_not_start_prices(self):
        self.location.return_value = "success"
        self.stocks.side_effect = RuntimeError("stock extraction stopped")
        with self.assertRaisesRegex(RuntimeError, "stock extraction stopped"):
            main._run_final_analysis(self.events, self.ctx, use_grok=False)
        self.prices.assert_not_called()
        final = read_analysis_progress(self.logs, self.ctx.run_id, False)
        self.assertEqual(final["stock_extraction"]["status"], "failed")
        self.assertEqual(final["prices"]["status"], "skipped")

    def test_stock_checkpoint_keeps_saved_location(self):
        main._run_final_analysis(
            self.events, self.ctx, use_grok=False, start_from="stock_extraction",
            location_status="success",
        )
        self.location.assert_not_called()
        self.stocks.assert_called_once_with(self.events, self.ctx)
        self.assertEqual(self.events[0]["primary_location"], "old")
        stages = read_analysis_progress(self.logs, self.ctx.run_id, False)
        self.assertEqual(stages["location"]["status"], "reused")

    def test_dashboard_reads_only_current_run_and_marks_stopped_work(self):
        state = {"id": self.ctx.run_id, "status": "running"}
        progress = AnalysisProgress(self.ctx, "map_localization")
        progress._update("map_localization", "running", started_at=100)
        with (
            patch.object(admin_server, "RUN_STATE", state),
            patch.object(admin_server, "LOG_DIR", self.logs),
            patch.object(admin_server, "resolve_published_run", return_value=None),
            patch.object(admin_server, "_read_metrics", return_value=({}, None)),
            patch.object(admin_server, "_live_api_metrics", return_value=(0, 0)),
            patch("pipeline.analysis_progress.time.time", return_value=125),
        ):
            stages = admin_server._state_payload()["run"]["analysis"]
            self.assertEqual(stages["prices"]["status"], "reused")
            self.assertEqual(stages["map_localization"], {"status": "running", "seconds": 25})
            state["status"] = "stopped"
            stages = admin_server._state_payload()["run"]["analysis"]
            self.assertEqual(stages["map_localization"]["status"], "interrupted")
            state["id"] = "next-run"
            self.assertIsNone(admin_server._state_payload()["run"]["analysis"])

    def test_interleaved_log_writes_keep_lines_separate(self):
        logger = Mock()
        stream = _LoggerStream(logger, 20)
        stream.write("location")
        worker = threading.Thread(target=stream.write, args=("stocks\n",))
        worker.start()
        worker.join()
        stream.write("\n")
        self.assertEqual([c.args[1] for c in logger.log.call_args_list], ["stocks", "location"])
