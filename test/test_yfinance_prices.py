"""Mocked yfinance responses; tests never make Yahoo Finance requests."""

import json
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pandas as pd

from analysis.yfinance_prices import Settings, _completed_sessions, run_stage
from pipeline.integrity import _validate_stock_price_history
from pipeline.run_context import RunContext


def history_frame():
    dates = pd.date_range("2026-12-15", periods=6, freq="B")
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
                        "company_name": "Unmapped Corp",
                        "yahoo_ticker": "UNKN",
                        "exchange": "LSE",
                        "currency": "UNKNOWN",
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

    def test_fetches_five_sessions_once_per_mapped_ticker_and_writes_json(self):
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

    def test_luna_symbols_use_supported_market_formats_and_keep_verification_status(self):
        factory = Mock(
            return_value=SimpleNamespace(history=Mock(return_value=history_frame()))
        )
        symbols = [
            ("LSE", "EXMP"),
            ("NASDAQ", "EXMP"),
            ("NYSE", "BRK-B"),
            ("KOSPI", "005930.KS"),
            ("KOSDAQ", "000123.KQ"),
            ("KOSPI", "000123.KQ"),
            ("NASDAQ", "BAD/TICKER"),
            ("KOSDAQ", "005930"),
            ("NASDAQ", "EXMP"),
        ]
        rows = [
            {
                "event_id": str(index),
                "related_stocks": [{
                    "exchange": exchange,
                    "yahoo_ticker": symbol,
                    "verification_status": "UNVERIFIED",
                }],
            }
            for index, (exchange, symbol) in enumerate(symbols)
        ]
        artifact = run_stage(
            self.ctx, stock_results=rows, settings=self.settings, ticker_factory=factory, now=self.now
        )
        stocks = {stock["yahoo_ticker"]: stock for stock in artifact["stocks"]}
        self.assertCountEqual(
            [call.args[0] for call in factory.call_args_list],
            ["EXMP", "BRK-B", "005930.KS", "000123.KQ"],
        )
        self.assertEqual(artifact["statistics"]["eligible_tickers"], 4)
        self.assertEqual(stocks["EXMP"]["event_ids"], ["1", "8"])
        self.assertEqual(stocks["EXMP"]["exchange"], "NASDAQ")
        self.assertEqual(stocks["EXMP"]["verification_status"], ["UNVERIFIED"])
        self.assertEqual(stocks["000123.KQ"]["event_ids"], ["4"])
        self.assertEqual(stocks["BAD/TICKER"]["status"], "invalid_ticker")
        self.assertEqual(stocks["005930"]["status"], "unverified_listing")

    def test_nvda_recovers_adjusted_close_without_using_raw_market_quote(self):
        frame = history_frame().tz_localize("America/New_York")
        frame.iloc[-1] = float("nan")
        single = pd.DataFrame({"Close": [105.0]}, index=frame.index[-1:])
        timestamp = pd.Timestamp("2026-12-22 16:00", tz=frame.index.tz)
        instrument = SimpleNamespace(
            history=Mock(side_effect=[frame, single]),
            history_metadata={"regularMarketTime": timestamp, "regularMarketPrice": 110.5},
        )
        self.results[0]["related_stocks"][0]["yahoo_ticker"] = "NVDA"
        self.results.pop()
        factory = Mock(return_value=instrument)
        for status in ("success", "cached"):
            result = run_stage(
                self.ctx, stock_results=self.results, settings=self.settings,
                ticker_factory=factory, now=self.now,
            )["stocks"][0]
            self.assertEqual(result["status"], status)
            self.assertEqual(
                result["regular_market_quote"],
                {"price": 110.5, "as_of": "2026-12-22T16:00:00-05:00"},
            )
            self.assertEqual(result["as_of"], "2026-12-22")
            self.assertEqual(result["as_of"], result["prices"][-1]["date"])
            self.assertEqual(result["prices"][-1]["close"], result["latest_close"])
            self.assertEqual(result["latest_close"], 105)
            self.assertEqual(result["absolute_change"], 4)
            self.assertEqual(result["percent_change"], round(4 / 101 * 100, 6))
            self.assertEqual(len(result["prices"]), 5)
        factory.assert_called_once_with("NVDA")
        self.assertEqual(instrument.history.call_count, 2)
        for call in instrument.history.call_args_list:
            self.assertTrue(call.kwargs["auto_adjust"])
            self.assertEqual(call.kwargs["interval"], "1d")
        self.assertEqual(instrument.history.call_args.kwargs["start"], "2026-12-22")
        self.assertEqual(instrument.history.call_args.kwargs["end"], "2026-12-23")

    def test_isolated_gap_only_accepts_the_requested_adjusted_day(self):
        frame = history_frame()
        missing = frame.index[-2]
        single = pd.DataFrame(
            {"Close": [208, 220], "Adj Close": [104, 110]},
            index=[missing, frame.index[-1]],
        )
        history = Mock(side_effect=[frame.drop(missing), single])
        result = run_stage(
            self.ctx, stock_results=self.results, settings=self.settings,
            ticker_factory=lambda ticker: SimpleNamespace(history=history), now=self.now,
        )
        self.assertEqual(history.call_args.kwargs["start"], "2026-12-21")
        self.assertEqual(result["statistics"]["api_calls"], 2)
        self.assertEqual(
            [p["close"] for p in result["stocks"][0]["prices"]], [101, 102, 103, 104, 105]
        )

    def test_failed_retry_does_not_substitute_quote_or_cache_partial_history(self):
        frame = history_frame()
        frame.iloc[-1] = float("nan")
        instrument = SimpleNamespace(
            history=Mock(side_effect=[frame, TimeoutError(), history_frame()]),
            history_metadata={"regularMarketTime": self.now, "regularMarketPrice": 200},
        )
        factory = Mock(return_value=instrument)
        for status, count, day in [
            ("insufficient_history", 4, "2026-12-21"),
            ("success", 5, "2026-12-22"),
        ]:
            result = run_stage(
                self.ctx, stock_results=self.results, settings=self.settings,
                ticker_factory=factory, now=self.now,
            )["stocks"][0]
            self.assertEqual(result["status"], status)
            self.assertEqual(len(result["prices"]), count)
            self.assertEqual(result["as_of"], day)
            self.assertNotEqual(result["latest_close"], 200)

    def test_samsung_rolls_cache_at_seoul_close_while_us_session_is_unchanged(self):
        frame = history_frame()
        frame.loc[pd.Timestamp("2026-12-23")] = [106]
        frames = {
            "NVDA": frame.tz_localize("America/New_York"),
            "005930.KS": frame.tz_localize("Asia/Seoul").tz_convert("UTC"),
        }
        rows = [{"event_id": "event-a", "related_stocks": [
            {"exchange": exchange, "yahoo_ticker": ticker, "verification_status": "UNVERIFIED"}
            for exchange, ticker in [("NASDAQ", "NVDA"), ("KOSPI", "005930.KS")]
        ]}]
        for minute, day, calls in [(29, "2026-12-22", 2), (30, "2026-12-23", 1)]:
            result = run_stage(
                self.ctx, stock_results=rows, settings=self.settings,
                ticker_factory=lambda symbol: SimpleNamespace(history=Mock(return_value=frames[symbol])),
                now=self.now.replace(hour=6, minute=minute),
            )
            samsung, nvda = result["stocks"]
            self.assertEqual(result["statistics"]["api_calls"], calls)
            self.assertEqual(samsung["as_of"], day)
            self.assertEqual(nvda["as_of"], "2026-12-22")
            self.assertEqual(nvda["latest_close"], 105)
        self.assertEqual(samsung["latest_close"], 106)
        self.assertEqual(samsung["percent_change"], round(4 / 102 * 100, 6))

    def test_exchange_closes_holidays_and_dst(self):
        for now, expected in [
            ("2026-07-01T19:59:00+00:00", "2026-06-30"),
            ("2026-07-01T20:00:00+00:00", "2026-07-01"),
            ("2026-12-24T17:59:00+00:00", "2026-12-23"),
            ("2026-12-24T18:00:00+00:00", "2026-12-24"),
            ("2026-12-27T22:00:00+00:00", "2026-12-24"),
        ]:
            with self.subTest(now=now):
                _, sessions = _completed_sessions("XNYS", datetime.fromisoformat(now))
                self.assertEqual(sessions[-1], expected)

    def test_stale_or_invalid_metadata_does_not_discard_history(self):
        for price, timestamp in [(102, 1), (float("nan"), self.now), (105, None)]:
            instrument = SimpleNamespace(
                history=Mock(return_value=history_frame()),
                history_metadata={"regularMarketTime": timestamp, "regularMarketPrice": price},
            )
            stock = run_stage(
                self.ctx, stock_results=self.results, settings=Settings(cache_ttl_hours=0),
                ticker_factory=Mock(return_value=instrument), now=self.now,
            )["stocks"][0]
            self.assertEqual(stock["status"], "success")
            self.assertNotIn("regular_market_quote", stock)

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
