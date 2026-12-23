"""Fetch and cache five-session price history for extracted listed companies."""

import hashlib
import json
import math
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from itertools import pairwise
from pathlib import Path

from analysis.stock_extractor import MARKETS
from pipeline.run_context import atomic_write_json, utc_now

TICKER_PATTERN = re.compile(r"^[A-Z0-9^][A-Z0-9.^-]{0,19}$")
SCHEMA_VERSION = 1
PRICE_CACHE_VERSION = 3


@dataclass(frozen=True)
class Settings:
    enabled: bool = True
    max_tickers: int = 100
    workers: int = 3
    timeout_seconds: int = 15
    cache_ttl_hours: int = 6

    @classmethod
    def load(cls):
        def integer(name, default, minimum, maximum):
            try:
                value = int(os.getenv(name, str(default)))
            except ValueError as error:
                raise ValueError(f"{name} must be an integer") from error
            return min(maximum, max(minimum, value))

        enabled = os.getenv("GEOPULSE_YFINANCE_ENABLED", "1").strip().lower()
        if enabled not in {"1", "true", "yes", "on", "0", "false", "no", "off"}:
            raise ValueError("GEOPULSE_YFINANCE_ENABLED must be a boolean")
        return cls(
            enabled=enabled in {"1", "true", "yes", "on"},
            max_tickers=integer("GEOPULSE_YFINANCE_MAX_TICKERS", 100, 0, 1000),
            workers=integer("GEOPULSE_YFINANCE_WORKERS", 3, 1, 5),
            timeout_seconds=integer("GEOPULSE_YFINANCE_TIMEOUT_SECONDS", 15, 3, 60),
            cache_ttl_hours=integer("GEOPULSE_YFINANCE_CACHE_TTL_HOURS", 6, 0, 168),
        )


def _ticker_factory():
    import yfinance

    return yfinance.Ticker


def _is_number(value):
    return type(value) in (int, float) and math.isfinite(float(value))


def _can_quote(ticker, exchange, status):
    # A price lookup does not verify that Luna identified the right issuer.
    if status == "VERIFIED":
        return True
    market = MARKETS.get(exchange)
    if status != "UNVERIFIED" or market is None:
        return False
    if market.suffix:
        return ticker.endswith(market.suffix) and bool(
            re.fullmatch(r"[0-9A-Z]{6}", ticker.removesuffix(market.suffix))
        )
    return bool(re.fullmatch(r"[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)?", ticker))


def _ticker_groups(stock_results):
    groups = {}
    skipped = {}
    for event_row in stock_results if isinstance(stock_results, list) else []:
        if not isinstance(event_row, dict):
            continue
        event_id = str(event_row.get("event_id") or "").strip()
        for stock in event_row.get("related_stocks") or []:
            if not isinstance(stock, dict):
                continue
            ticker = str(stock.get("yahoo_ticker") or "").strip().upper()
            if not ticker:
                continue
            exchange = str(stock.get("exchange") or "").strip().upper()
            status = str(stock.get("verification_status") or "").strip().upper()
            can_quote = _can_quote(ticker, exchange, status)
            target = groups if can_quote else skipped
            item = target.setdefault(
                ticker,
                {
                    "ticker": ticker,
                    "company_name": stock.get("company_name"),
                    "exchange": exchange,
                    "can_quote": can_quote,
                    "currency": stock.get("currency"),
                    "event_ids": set(),
                    "verification_statuses": set(),
                },
            )
            if event_id:
                item["event_ids"].add(event_id)
            item["verification_statuses"].add(status or "UNVERIFIED")
            if not item["company_name"] and stock.get("company_name"):
                item["company_name"] = stock["company_name"]
    # A bare symbol on an unmapped exchange can collide with a US listing.
    # Only associate prices with events for the eligible listing.
    return skipped | groups


@lru_cache(maxsize=8)
def _completed_sessions(calendar_name, now):
    """Six exchange dates, including the prior close for the first daily change."""
    import exchange_calendars as xcals

    today = now.astimezone(UTC).date()
    calendar = xcals.get_calendar(
        calendar_name, start=today - timedelta(days=40), end=today + timedelta(days=1)
    )
    # Calendar closes are UTC instants, including DST and shortened sessions.
    schedule = calendar.schedule
    dates = schedule.index[schedule["close"] <= now][-6:]
    return calendar.tz, tuple(day.date().isoformat() for day in dates)


def _adjusted_closes(frame, tz):
    if frame is None or getattr(frame, "empty", True):
        return {}
    # Ticker.history(auto_adjust=True) exposes adjusted prices as Close.
    close = frame.get("Adj Close", frame.get("Close"))
    if close is None:
        return {}
    normalized = {}
    for day, price in close.items():
        try:
            close_value = float(price)
        except (TypeError, ValueError):
            continue
        if math.isfinite(close_value) and close_value > 0:
            if isinstance(day, datetime) and day.tzinfo is not None:
                day = day.astimezone(tz)
            normalized[str(day)[:10]] = round(close_value, 6)
    return normalized


def _history_rows(closes, sessions):
    rows = []
    for prior, day in pairwise(sessions):
        if day not in closes:
            continue
        previous = closes.get(prior)
        close_value = closes[day]
        rows.append(
            {
                "date": day,
                "close": close_value,
                "daily_change_percent": round(
                    ((close_value - previous) / previous) * 100, 6
                )
                if previous
                else None,
            }
        )
    if not rows:
        return {"status": "no_data", "prices": []}
    first_close = rows[0]["close"]
    last_close = rows[-1]["close"]
    return {
        "status": "success" if len(rows) == 5 else "insufficient_history",
        "prices": rows,
        "first_close": first_close,
        "latest_close": last_close,
        "absolute_change": round(last_close - first_close, 6),
        "percent_change": round((last_close - first_close) / first_close * 100, 6),
        "as_of": rows[-1]["date"],
    }


def _regular_market_quote(instrument, tz, now, latest_session):
    """Keep the timestamped market price separate from adjusted daily closes."""
    try:
        metadata = instrument.history_metadata
        price = metadata.get("regularMarketPrice")
        timestamp = metadata.get("regularMarketTime")
        if not _is_number(price) or price <= 0:
            return None
        if _is_number(timestamp):
            timestamp = datetime.fromtimestamp(timestamp, tz=tz)
        if not isinstance(timestamp, datetime) or timestamp.tzinfo is None:
            return None
        timestamp = timestamp.astimezone(tz)
        if timestamp > now or timestamp.date().isoformat() < latest_session:
            return None
        return {"price": round(price, 6), "as_of": timestamp.isoformat()}
    except Exception:  # noqa: BLE001 - optional provider metadata must not discard valid history
        return None


def _fetch(ticker, ticker_factory, timeout_seconds, tz, sessions, now):
    instrument = ticker_factory(ticker)
    options = {"interval": "1d", "auto_adjust": True, "actions": False, "timeout": timeout_seconds}
    frame = instrument.history(period="1mo", **options)
    closes = _adjusted_closes(frame, tz)
    latest = sessions[-1]
    quote = _regular_market_quote(instrument, tz, now, latest)
    calls = 1
    missing = [day for day in sessions[-5:] if day not in closes]
    if latest in missing or len(missing) == 1:
        # Yahoo can return a NaN final close for a month but a valid adjusted
        # close for that same day in isolation. The end date is exclusive.
        target = missing[-1]
        end = (date.fromisoformat(target) + timedelta(days=1)).isoformat()
        calls += 1
        try:
            single = instrument.history(start=target, end=end, **options)
            recovered = _adjusted_closes(single, tz)
        except Exception:  # noqa: BLE001 - preserve partial history if the retry fails
            recovered = {}
        if target in recovered:
            closes[target] = recovered[target]
    data = _history_rows(closes, sessions)
    if quote:
        data["regular_market_quote"] = quote
    return data, calls


def _cache_path(cache_dir, ticker):
    digest = hashlib.sha256(
        f"yfinance:{PRICE_CACHE_VERSION}:{ticker}".encode()
    ).hexdigest()
    return Path(cache_dir) / "yfinance_prices" / f"{digest}.json"


def _cached(path, ticker, now, ttl_hours, sessions):
    if not ttl_hours or not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        saved_at = datetime.fromisoformat(payload["saved_at"])
        if saved_at.tzinfo is None:
            saved_at = saved_at.replace(tzinfo=UTC)
        age = now - saved_at
        if (
            payload.get("schema_version") != PRICE_CACHE_VERSION
            or payload.get("ticker") != ticker
            or age < timedelta(0)
            or age > timedelta(hours=ttl_hours)
            or not isinstance(payload.get("data"), dict)
        ):
            return None
        data = payload["data"]
        if data.get("status") != "success" or data.get("as_of") != sessions[-1]:
            return None
        if tuple(row["date"] for row in data["prices"]) != sessions[-5:]:
            return None
        return data
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
        return None


def _stock_record(group, *, status, data=None, error=None):
    record = {
        "company_name": group["company_name"],
        "yahoo_ticker": group["ticker"],
        "exchange": group["exchange"],
        "currency": group["currency"],
        "event_ids": sorted(group["event_ids"]),
        "verification_status": sorted(group["verification_statuses"]),
        "status": status,
    }
    if data:
        for key in (
            "prices",
            "first_close",
            "latest_close",
            "regular_market_quote",
            "absolute_change",
            "percent_change",
            "as_of",
        ):
            if key in data:
                record[key] = data[key]
        if status == "cached":
            record["market_status"] = data.get("status")
    if error:
        record["error"] = error
    return record


def run_stage(
    ctx,
    *,
    stock_results=None,
    settings=None,
    ticker_factory=None,
    cache_dir=None,
    now=None,
):
    """Write one run-scoped JSON artifact with recent prices and ticker status."""
    started = time.monotonic()
    if stock_results is None:
        try:
            stock_results = ctx.read_json("event_stock_relations.json")
        except FileNotFoundError:
            # Publication validation reports the missing required stock artifact.
            stock_results = []
    groups = _ticker_groups(stock_results)
    current_time = now or datetime.now(UTC)
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=UTC)

    config_error = None
    if settings is None:
        try:
            settings = Settings.load()
        except ValueError as error:
            settings = Settings(enabled=False)
            config_error = str(error)

    output = {}
    eligible = []
    for ticker, group in sorted(groups.items()):
        if not TICKER_PATTERN.fullmatch(ticker):
            output[ticker] = _stock_record(
                group, status="invalid_ticker", error="ticker_format_rejected"
            )
        elif not group["can_quote"]:
            output[ticker] = _stock_record(group, status="unverified_listing")
        else:
            eligible.append((ticker, group))

    cache_root = Path(cache_dir or ctx.cache_dir)
    pending = []
    cache_hits = 0
    api_calls = 0
    for ticker, group in eligible:
        if not settings.enabled:
            output[ticker] = _stock_record(group, status="disabled")
            continue
        market = MARKETS.get(group["exchange"])
        korean = market.country == "KR" if market else ticker.endswith((".KS", ".KQ"))
        try:
            tz, sessions = _completed_sessions("XKRX" if korean else "XNYS", current_time)
        except (ImportError, ValueError, KeyError) as error:
            config_error = type(error).__name__
            output[ticker] = _stock_record(group, status="failed", error="calendar_unavailable")
            continue
        path = _cache_path(cache_root, ticker)
        cached = _cached(path, ticker, current_time, settings.cache_ttl_hours, sessions)
        if cached:
            output[ticker] = _stock_record(
                group, status="cached", data=cached
            )
            cache_hits += 1
        else:
            pending.append((ticker, group, path, tz, sessions))

    limited = pending[settings.max_tickers :]
    pending = pending[: settings.max_tickers]
    for ticker, group, *_ in limited:
        output[ticker] = _stock_record(group, status="skipped_limit")

    def fetch_one(item):
        ticker, group, path, tz, sessions = item
        try:
            data, calls = _fetch(ticker, factory, settings.timeout_seconds, tz, sessions, current_time)
        except Exception as error:  # noqa: BLE001 - third-party boundary; details can contain request data
            return ticker, group, path, None, type(error).__name__, 1
        return ticker, group, path, data, None, calls

    if pending and settings.enabled:
        factory = ticker_factory
        if factory is None:
            try:
                factory = _ticker_factory()
            except Exception as error:  # noqa: BLE001 - package availability boundary
                config_error = config_error or type(error).__name__

        if factory is None:
            for ticker, group, *_ in pending:
                output[ticker] = _stock_record(
                    group, status="failed", error="yfinance_unavailable"
                )
        else:
            with ThreadPoolExecutor(max_workers=settings.workers) as executor:
                futures = [executor.submit(fetch_one, item) for item in pending]
                for future in as_completed(futures):
                    ticker, group, path, data, error, calls = future.result()
                    api_calls += calls
                    if error:
                        output[ticker] = _stock_record(
                            group, status="failed", error=error
                        )
                        continue
                    output[ticker] = _stock_record(
                        group, status=data["status"], data=data
                    )
                    if settings.cache_ttl_hours and data["status"] == "success":
                        try:
                            atomic_write_json(
                                path,
                                {
                                    "schema_version": PRICE_CACHE_VERSION,
                                    "ticker": ticker,
                                    "saved_at": current_time.isoformat(),
                                    "data": data,
                                },
                            )
                        except OSError:
                            pass

    records = [output[ticker] for ticker in sorted(output)]
    status_counts = {}
    for record in records:
        status_counts[record["status"]] = status_counts.get(record["status"], 0) + 1
    statistics = {
        "input_event_rows": len(stock_results) if isinstance(stock_results, list) else 0,
        "unique_tickers": len(groups),
        "eligible_tickers": len(eligible),
        "api_calls": api_calls,
        "cache_hits": cache_hits,
        "status_counts": status_counts,
        "duration_seconds": round(time.monotonic() - started, 4),
    }
    artifact = {
        "run_id": ctx.run_id,
        "schema_version": SCHEMA_VERSION,
        "generated_at": utc_now(),
        "provider": "yfinance",
        "window": {
            "period": "1mo",
            "interval": "1d",
            "sessions": 5,
            "price_basis": "auto_adjusted_close",
        },
        "configuration_error": config_error,
        "statistics": statistics,
        "stocks": records,
    }
    ctx.write_json("stock_price_history.json", artifact)
    print(
        "[YFINANCE] "
        f"tickers={len(records)} eligible={len(eligible)} calls={statistics['api_calls']} "
        f"cached={cache_hits} failed={status_counts.get('failed', 0)}"
    )
    return artifact
