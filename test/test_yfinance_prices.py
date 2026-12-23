"""Mocked yfinance responses; tests never make Yahoo Finance requests."""

from datetime import UTC, datetime
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pandas as pd

from analysis.yfinance_prices import Settings, run_stage
from pipeline.integrity import _validate_stock_price_history
from pipeline.run_context import RunContext


def history_frame():
    dates = pd.date_range("2026-12-14", periods=6, freq="B")
    return pd.DataFrame({"Close": [100, 101, 102, 103, 104, 105]}, index=dates)


class YFinancePriceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name) / "data"
        self.ctx = RunContext("price-run-1", self.data_dir)
        self.ctx.prepare()
        self.settings = Settings(
            enabled=True,
            max_tickers=20,
            workers=1,
            timeout_seconds=8,
            cache_ttl_hours=6,
        )
        self.now = datetime(2026, 12, 23, 12, tzinfo=UTC)
        self.results = [
            {
                "event_id": "event-a",
                "related_stocks": [
                    {
                        "company_name": "Example Corp",
                        "yahoo_ticker": "EXMP",
                        "exchange": "NASDAQ",
                        "currency": "USD",
                        "verification_status": "VERIFIED",
                    },
                    {
                        "company_name": "Unverified Corp",
                        "yahoo_ticker": "UNKN",
                        "exchange": "NYSE",
                        "currency": "USD",
                        "verification_status": "UNVERIFIED",
                    },
                ],
            },
            {
                "event_id": "event-b",
                "related_stocks": [
                    {
                        "company_name": "Example Corp",
                        "yahoo_ticker": "EXMP",
                        "exchange": "NASDAQ",
                        "currency": "USD",
                        "verification_status": "VERIFIED",
                    }
                ],
            },
        ]

    def test_fetches_five_sessions_once_per_verified_ticker_and_writes_json(self):
        calls = []

        def ticker_factory(ticker):
            calls.append(ticker)
            return SimpleNamespace(history=Mock(return_value=history_frame()))

        artifact = run_stage(
            self.ctx,
            stock_results=self.results,
            settings=self.settings,
            ticker_factory=ticker_factory,
            now=self.now,
        )
        data = {item["yahoo_ticker"]: item for item in artifact["stocks"]}
        result = data["EXMP"]

        self.assertEqual(calls, ["EXMP"])
        self.assertEqual(result["status"], "success")
        self.assertEqual(len(result["prices"]), 5)
        self.assertEqual(result["prices"][0]["close"], 101)
        self.assertEqual(result["latest_close"], 105)
        self.assertEqual(result["absolute_change"], 4)
        self.assertAlmostEqual(result["percent_change"], 4 / 101 * 100, places=5)
        self.assertEqual(result["event_ids"], ["event-a", "event-b"])
        self.assertEqual(data["UNKN"]["status"], "unverified_listing")
        self.assertEqual(artifact["statistics"]["api_calls"], 1)
        self.assertEqual(
            json.loads(self.ctx.artifact_path("stock_price_history.json").read_text()),
            artifact,
        )

        errors = []
        _validate_stock_price_history(
            artifact, artifact["stocks"], {"event-a", "event-b"}, errors
        )
        self.assertEqual(errors, [])

    def test_default_ticker_factory_is_used_when_not_injected(self):
        factory = Mock(
            return_value=SimpleNamespace(history=Mock(return_value=history_frame()))
        )
        with patch("analysis.yfinance_prices._ticker_factory", return_value=factory):
            artifact = run_stage(
                self.ctx,
                stock_results=[{
                    "event_id": "event-a",
                    "related_stocks": [{
                        "company_name": "Example Corp",
                        "yahoo_ticker": "EXMP",
                        "exchange": "NASDAQ",
                        "currency": "USD",
                        "verification_status": "VERIFIED",
                    }],
                }],
                settings=self.settings,
                now=self.now,
            )

        factory.assert_called_once_with("EXMP")
        self.assertEqual(artifact["stocks"][0]["status"], "success")
        self.assertEqual(artifact["statistics"]["api_calls"], 1)

    def test_cached_prices_prevent_a_second_market_request(self):
        calls = Mock(return_value=SimpleNamespace(history=Mock(return_value=history_frame())))
        first = run_stage(
            self.ctx,
            stock_results=self.results,
            settings=self.settings,
            ticker_factory=calls,
            now=self.now,
        )
        next_ctx = RunContext("price-run-2", self.data_dir)
        next_ctx.prepare()
        second = run_stage(
            next_ctx,
            stock_results=self.results,
            settings=self.settings,
            ticker_factory=Mock(side_effect=AssertionError("cache should be used")),
            now=self.now,
        )

        self.assertEqual(first["statistics"]["api_calls"], 1)
        self.assertEqual(second["statistics"]["api_calls"], 0)
        self.assertEqual(second["statistics"]["cache_hits"], 1)
        self.assertEqual(
            next(row for row in second["stocks"] if row["yahoo_ticker"] == "EXMP")[
                "status"
            ],
            "cached",
        )
        errors = []
        _validate_stock_price_history(
            second, second["stocks"], {"event-a", "event-b"}, errors
        )
        self.assertEqual(errors, [])
        calls.assert_called_once_with("EXMP")

    def test_disabled_stage_writes_explicit_records_without_market_calls(self):
        factory = Mock(side_effect=AssertionError("disabled stage must not call Yahoo"))
        artifact = run_stage(
            self.ctx,
            stock_results=self.results,
            settings=Settings(enabled=False),
            ticker_factory=factory,
            now=self.now,
        )

        self.assertEqual(artifact["statistics"]["api_calls"], 0)
        self.assertEqual(
            [row["status"] for row in artifact["stocks"]],
            ["disabled", "unverified_listing"],
        )
        factory.assert_not_called()

    def test_partial_history_and_market_errors_are_reported_without_crashing(self):
        def ticker_factory(ticker):
            if ticker == "EXMP":
                return SimpleNamespace(
                    history=Mock(return_value=history_frame().tail(3))
                )
            raise RuntimeError("network unavailable")

        results = [
            {
                "event_id": "event-a",
                "related_stocks": [
                    {
                        "company_name": "Example Corp",
                        "yahoo_ticker": "EXMP",
                        "exchange": "NASDAQ",
                        "currency": "USD",
                        "verification_status": "VERIFIED",
                    },
                    {
                        "company_name": "Other Corp",
                        "yahoo_ticker": "OTHR",
                        "exchange": "NYSE",
                        "currency": "USD",
                        "verification_status": "VERIFIED",
                    },
                ],
            }
        ]
        artifact = run_stage(
            self.ctx,
            stock_results=results,
            settings=self.settings,
            ticker_factory=ticker_factory,
            now=self.now,
        )
        data = {item["yahoo_ticker"]: item for item in artifact["stocks"]}

        self.assertEqual(data["EXMP"]["status"], "insufficient_history")
        self.assertEqual(len(data["EXMP"]["prices"]), 3)
        self.assertEqual(data["OTHR"]["status"], "failed")
        self.assertEqual(data["OTHR"]["error"], "RuntimeError")
        self.assertEqual(artifact["statistics"]["api_calls"], 2)

    def test_validator_rejects_unknown_event_references_and_duplicate_tickers(self):
        stock = {
            "yahoo_ticker": "EXMP",
            "status": "success",
            "event_ids": ["missing-event"],
            "prices": [{"date": "2026-12-18", "close": 100}],
        }
        payload = {
            "provider": "yfinance",
            "window": {"sessions": 5},
            "statistics": {"unique_tickers": 2, "status_counts": {"success": 2}},
        }
        errors = []
        _validate_stock_price_history(
            payload, [stock, dict(stock)], {"event-a"}, errors
        )

        self.assertTrue(any("duplicate ticker" in error for error in errors))
        self.assertTrue(any("event references" in error for error in errors))


if __name__ == "__main__":
    unittest.main()
