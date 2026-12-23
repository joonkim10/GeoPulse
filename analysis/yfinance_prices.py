"""Fetch and cache five-session price history for extracted listed companies."""

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import hashlib
import json
import math
import os
from pathlib import Path
import re
import time

from pipeline.run_context import atomic_write_json, utc_now


TICKER_PATTERN = re.compile(r"^[A-Z0-9^][A-Z0-9.^-]{0,19}$")
SCHEMA_VERSION = 1
PRICE_CACHE_VERSION = 1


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


def _ticker_groups(stock_results):
    groups = {}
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
            item = groups.setdefault(
                ticker,
                {
                    "ticker": ticker,
                    "company_name": stock.get("company_name"),
                    "exchange": stock.get("exchange"),
                    "currency": stock.get("currency"),
                    "event_ids": set(),
                    "verification_statuses": set(),
                },
            )
            if event_id:
                item["event_ids"].add(event_id)
            status = str(stock.get("verification_status") or "UNVERIFIED").upper()
            item["verification_statuses"].add(status)
            if not item["company_name"] and stock.get("company_name"):
                item["company_name"] = stock["company_name"]
    return groups


def _date_text(value):
    if hasattr(value, "to_pydatetime"):
        value = value.to_pydatetime()
    if hasattr(value, "date") and not isinstance(value, str):
        value = value.date()
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)[:10]


def _history_rows(frame):
    if frame is None or getattr(frame, "empty", True):
        return []
    try:
        close = frame["Close"]
    except (KeyError, TypeError, IndexError):
        return []
    if hasattr(close, "dropna"):
        close = close.dropna()
    try:
        values = list(close.items())
    except (AttributeError, TypeError):
        return []

    normalized = []
    for date_value, price in values:
        try:
            close_value = float(price)
        except (TypeError, ValueError):
            continue
        if math.isfinite(close_value) and close_value > 0:
            normalized.append((_date_text(date_value), close_value))
    if not normalized:
        return []

    recent = normalized[-5:]
    prior_close = normalized[-6][1] if len(normalized) >= 6 else None
    rows = []
    for index, (date_value, close_value) in enumerate(recent):
        previous = prior_close if index == 0 else recent[index - 1][1]
        rows.append(
            {
                "date": date_value,
                "close": round(close_value, 6),
                "daily_change_percent": round(
                    ((close_value - previous) / previous) * 100, 6
                )
                if previous
                else None,
            }
        )
    first_close = recent[0][1]
    last_close = recent[-1][1]
    return {
        "prices": rows,
        "first_close": round(first_close, 6),
        "latest_close": round(last_close, 6),
        "absolute_change": round(last_close - first_close, 6),
        "percent_change": round((last_close - first_close) / first_close * 100, 6),
        "as_of": recent[-1][0],
    }


def _fetch(ticker, ticker_factory, timeout_seconds):
    frame = ticker_factory(ticker).history(
        period="1mo",
        interval="1d",
        auto_adjust=True,
        actions=False,
        timeout=timeout_seconds,
    )
    data = _history_rows(frame)
    if not data:
        return {"status": "no_data", "prices": []}
    data["status"] = "success" if len(data["prices"]) == 5 else "insufficient_history"
    return data


def _cache_path(cache_dir, ticker):
    digest = hashlib.sha256(
        f"yfinance:{PRICE_CACHE_VERSION}:{ticker}".encode("utf-8")
    ).hexdigest()
    return Path(cache_dir) / "yfinance_prices" / f"{digest}.json"


def _cached(path, ticker, now, ttl_hours):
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
        if data.get("status") not in {"success", "insufficient_history", "no_data"}:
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
        elif "VERIFIED" not in group["verification_statuses"]:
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
        path = _cache_path(cache_root, ticker)
        cached = _cached(path, ticker, current_time, settings.cache_ttl_hours)
        if cached:
            output[ticker] = _stock_record(
                group, status="cached", data=cached
            )
            cache_hits += 1
        else:
            pending.append((ticker, group, path))

    limited = pending[settings.max_tickers :]
    pending = pending[: settings.max_tickers]
    for ticker, group, _ in limited:
        output[ticker] = _stock_record(group, status="skipped_limit")

    def fetch_one(item):
        ticker, group, path = item
        try:
            data = _fetch(ticker, ticker_factory, settings.timeout_seconds)
        except Exception as error:  # noqa: BLE001 - third-party boundary; details can contain request data
            return ticker, group, path, None, type(error).__name__
        return ticker, group, path, data, None

    if pending and settings.enabled:
        factory = ticker_factory
        if factory is None:
            try:
                factory = _ticker_factory()
            except Exception as error:  # noqa: BLE001 - package availability boundary
                config_error = config_error or type(error).__name__

        if factory is None:
            for ticker, group, _ in pending:
                output[ticker] = _stock_record(
                    group, status="failed", error="yfinance_unavailable"
                )
        else:
            api_calls = len(pending)
            with ThreadPoolExecutor(max_workers=settings.workers) as executor:
                futures = [executor.submit(fetch_one, item) for item in pending]
                for future in as_completed(futures):
                    ticker, group, path, data, error = future.result()
                    if error:
                        output[ticker] = _stock_record(
                            group, status="failed", error=error
                        )
                        continue
                    output[ticker] = _stock_record(
                        group, status=data["status"], data=data
                    )
                    if settings.cache_ttl_hours:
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
        f"tickers={len(records)} calls={statistics['api_calls']} "
        f"cached={cache_hits} failed={status_counts.get('failed', 0)}"
    )
    return artifact
