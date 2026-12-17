"""Private Replit admin UI and run-control API for GeoPulse."""

import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from collectors.news import RSS_SOURCES, select_rss_sources


ROOT_DIR = Path(__file__).resolve().parent
WEB_DIR = ROOT_DIR / "web"
RAW_DIR = ROOT_DIR / "data" / "raw"
LOG_DIR = ROOT_DIR / "data" / "logs"
PIPELINE_LOG = LOG_DIR / "geopulse.log"
RUN_STATE_PATH = LOG_DIR / "admin-run-state.json"
HOST = "0.0.0.0"
PORT = 5000
MAX_REQUEST_BYTES = 16 * 1024

LOGGER = logging.getLogger("geopulse.admin")
LOGGER.setLevel(logging.INFO)
LOGGER.propagate = False


def _utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _setup_server_logger():
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    if LOGGER.handlers:
        return

    handler = RotatingFileHandler(
        LOG_DIR / "admin-server.log",
        maxBytes=2 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    handler.setFormatter(
        logging.Formatter(
            "%(asctime)sZ %(levelname)s %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S",
        )
    )
    handler.formatter.converter = time.gmtime
    LOGGER.addHandler(handler)


def _load_run_state():
    try:
        data = json.loads(RUN_STATE_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {
        "id": None,
        "status": "idle",
        "started_at": None,
        "finished_at": None,
        "selected_feed_count": 0,
        "return_code": None,
        "log_path": str(PIPELINE_LOG.relative_to(ROOT_DIR)),
    }


RUN_LOCK = threading.Lock()
RUN_STATE = _load_run_state()
RUN_PROCESS = None

if RUN_STATE.get("status") in {"starting", "running"}:
    RUN_STATE["status"] = "interrupted"
    RUN_STATE["finished_at"] = _utc_now()


def _save_run_state():
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    temporary = RUN_STATE_PATH.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(RUN_STATE, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temporary.replace(RUN_STATE_PATH)


def _safe_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _list_count(filename):
    value = _safe_json(RAW_DIR / filename)
    return len(value) if isinstance(value, list) else None


def _read_metrics():
    statistics = {}
    audit = _safe_json(RAW_DIR / "cluster_pair_audit.json")
    if isinstance(audit, dict) and isinstance(audit.get("statistics"), dict):
        statistics = audit["statistics"]

    passed = _list_count("semantic_filtered_news.json")
    review = _list_count("review_news.json")
    candidates = (
        passed + review
        if passed is not None and review is not None
        else None
    )
    events = _list_count("clustered_events.json")
    merged_articles = statistics.get("merged_articles")
    if merged_articles is None and candidates is not None and events is not None:
        merged_articles = candidates - events

    data_files = [
        RAW_DIR / name
        for name in (
            "news.json",
            "semantic_filtered_news.json",
            "review_news.json",
            "dropped_news.json",
            "clustered_events.json",
            "cluster_pair_audit.json",
        )
    ]
    existing_mtimes = [
        path.stat().st_mtime
        for path in data_files
        if path.exists()
    ]
    updated_at = (
        datetime.fromtimestamp(
            max(existing_mtimes),
            timezone.utc
        ).isoformat(timespec="seconds")
        if existing_mtimes
        else None
    )

    metrics = {
        "articles": _list_count("news.json"),
        "passed": passed,
        "review": review,
        "dropped": _list_count("dropped_news.json"),
        "candidates": candidates,
        "events": events,
        "merged_articles": merged_articles,
        "api_calls": statistics.get("api_calls"),
        "llm_pairs": statistics.get("llm_pairs"),
        "cache_hits": statistics.get("cache_hits"),
        "input_tokens": statistics.get("input_tokens"),
        "cached_input_tokens": statistics.get("cached_input_tokens"),
        "output_tokens": statistics.get("output_tokens"),
        "estimated_cost_usd": statistics.get("estimated_cost_usd"),
        "unverified_candidates": statistics.get("unverified_candidates"),
        "relation_counts": statistics.get("relation_counts", {}),
    }
    has_saved_output = any(path.exists() for path in data_files)
    return (metrics if has_saved_output else None), updated_at


def _read_tail(path, limit):
    try:
        with path.open("r", encoding="utf-8", errors="replace") as file:
            lines = file.readlines()
    except OSError:
        return []
    return [_redact(line.rstrip("\r\n")) for line in lines[-limit:]]


def _redact(line):
    patterns = (
        (r"(?i)(OPENAI_API_KEY|XAI_API_KEY|FREE_NEWS_API_KEY)\s*[:=]\s*\S+", r"\1=[REDACTED]"),
        (r"(?i)Bearer\s+\S+", "Bearer [REDACTED]"),
        (r"\bsk-[A-Za-z0-9_-]{12,}\b", "[REDACTED_API_KEY]"),
        (r"\bxai-[A-Za-z0-9_-]{12,}\b", "[REDACTED_API_KEY]"),
    )
    for pattern, replacement in patterns:
        line = re.sub(pattern, replacement, line)
    return line


def _feed_list():
    return [
        {
            "id": f"{publisher}:{category}",
            "publisher": publisher,
            "category": category,
        }
        for publisher, feeds in RSS_SOURCES.items()
        for category in feeds
    ]


def _live_api_metrics():
    lines = _read_tail(PIPELINE_LOG, 10000)
    start_indexes = [
        index
        for index, line in enumerate(lines)
        if "=== GeoPulse pipeline started ===" in line
    ]
    if start_indexes:
        lines = lines[start_indexes[-1] + 1:]

    api_calls = sum("[API CALL]" in line for line in lines)
    llm_pairs = 0
    for line in lines:
        match = re.search(r"\[API\] Batch \d+ \| (\d+) pairs", line)
        if match:
            llm_pairs += int(match.group(1))
    return api_calls, llm_pairs


def _state_payload():
    with RUN_LOCK:
        run = {
            key: RUN_STATE.get(key)
            for key in (
                "id",
                "status",
                "started_at",
                "finished_at",
                "selected_feed_count",
            )
        }

    metrics, updated_at = _read_metrics()
    metrics_scope = "latest_saved_results"

    if run["status"] in {"starting", "running"}:
        api_calls, llm_pairs = _live_api_metrics()
        if metrics is None:
            metrics = {}
        metrics["api_calls"] = api_calls
        metrics["llm_pairs"] = llm_pairs
        metrics_scope = "current_run_live"

    return {
        "run": run,
        "metrics": metrics,
        "metrics_scope": metrics_scope,
        "updated_at": updated_at,
    }


def _run_pipeline(run_id, feed_ids):
    global RUN_PROCESS

    environment = os.environ.copy()
    environment["GEOPULSE_LOG_PATH"] = str(PIPELINE_LOG)
    command = [
        sys.executable,
        str(ROOT_DIR / "main.py"),
    ]
    for feed_id in feed_ids:
        command.extend(["--feed-id", feed_id])

    try:
        process = subprocess.Popen(
            command,
            cwd=ROOT_DIR,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        with RUN_LOCK:
            RUN_PROCESS = process
            RUN_STATE["status"] = "running"
            _save_run_state()

        output, _ = process.communicate()
        if output:
            with PIPELINE_LOG.open("a", encoding="utf-8") as log_file:
                log_file.write(output)

        with RUN_LOCK:
            RUN_STATE["status"] = (
                "completed" if process.returncode == 0 else "failed"
            )
            RUN_STATE["return_code"] = process.returncode
            RUN_STATE["finished_at"] = _utc_now()
            RUN_PROCESS = None
            _save_run_state()
    except Exception:
        LOGGER.exception("Could not start or monitor pipeline run %s", run_id)
        with RUN_LOCK:
            RUN_STATE["status"] = "failed"
            RUN_STATE["return_code"] = 1
            RUN_STATE["finished_at"] = _utc_now()
            RUN_PROCESS = None
            _save_run_state()


class AdminHandler(BaseHTTPRequestHandler):
    server_version = "GeoPulseAdmin/1.0"

    def log_message(self, message_format, *args):
        LOGGER.info("%s - %s", self.address_string(), message_format % args)

    def _send_bytes(self, body, content_type, status=200):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; "
            "style-src 'self' https://fonts.googleapis.com; "
            "font-src 'self' https://fonts.gstatic.com data:; "
            "connect-src 'self'; img-src 'self' data:; object-src 'none'; "
            "base-uri 'none'; frame-ancestors 'self'",
        )
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, payload, status=200):
        body = json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        self._send_bytes(body, "application/json; charset=utf-8", status)

    def _send_error_json(self, message, status):
        self._send_json({"error": message}, status)

    def do_GET(self):
        parsed = urlsplit(self.path)
        path = parsed.path

        if path in {"/", "/admin", "/admin/"}:
            self._serve_file("admin.html", "text/html; charset=utf-8")
            return

        if path == "/favicon.ico":
            self._send_bytes(b"", "image/x-icon", status=204)
            return

        if path in {"/admin.css", "/static/admin.css"}:
            self._serve_file("admin.css", "text/css; charset=utf-8")
            return

        if path in {"/admin.js", "/static/admin.js"}:
            self._serve_file(
                "admin.js",
                "text/javascript; charset=utf-8",
            )
            return

        if path == "/api/admin/feeds":
            self._send_json({"feeds": _feed_list()})
            return

        if path == "/api/admin/state":
            self._send_json(_state_payload())
            return

        if path == "/api/admin/logs":
            query = parse_qs(parsed.query)
            try:
                limit = int(query.get("limit", ["200"])[0])
            except (TypeError, ValueError):
                limit = 200
            limit = max(1, min(limit, 500))
            self._send_json({
                "lines": _read_tail(PIPELINE_LOG, limit),
                "log_path": str(PIPELINE_LOG.relative_to(ROOT_DIR)),
            })
            return

        self._send_error_json("Not found", 404)

    def do_POST(self):
        if urlsplit(self.path).path != "/api/admin/runs":
            self._send_error_json("Not found", 404)
            return

        origin = self.headers.get("Origin")
        host = self.headers.get("Host", "")
        if not origin or urlsplit(origin).netloc.casefold() != host.casefold():
            self._send_error_json("Request must come from this dashboard", 403)
            return

        if self.headers.get_content_type() != "application/json":
            self._send_error_json("Expected application/json", 415)
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_error_json("Invalid request length", 400)
            return

        if length < 1 or length > MAX_REQUEST_BYTES:
            self._send_error_json("Invalid request size", 413)
            return

        try:
            request = json.loads(self.rfile.read(length))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_error_json("Invalid JSON body", 400)
            return

        if not isinstance(request, dict) or request.get("confirmed") is not True:
            self._send_error_json("Run confirmation is required", 400)
            return

        feed_ids = request.get("feed_ids")
        if (
            not isinstance(feed_ids, list)
            or not feed_ids
            or len(feed_ids) > len(_feed_list())
            or not all(isinstance(feed_id, str) for feed_id in feed_ids)
            or len(set(feed_ids)) != len(feed_ids)
        ):
            self._send_error_json("Select one or more RSS feeds", 400)
            return

        try:
            select_rss_sources(feed_ids)
        except ValueError:
            self._send_error_json("One or more RSS feed IDs are invalid", 400)
            return

        with RUN_LOCK:
            if RUN_STATE.get("status") in {"starting", "running"}:
                self._send_error_json("A pipeline run is already active", 409)
                return

            run_id = uuid.uuid4().hex[:12]
            RUN_STATE.update({
                "id": run_id,
                "status": "starting",
                "started_at": _utc_now(),
                "finished_at": None,
                "selected_feed_count": len(feed_ids),
                "return_code": None,
                "log_path": str(PIPELINE_LOG.relative_to(ROOT_DIR)),
            })
            _save_run_state()

        worker = threading.Thread(
            target=_run_pipeline,
            args=(run_id, feed_ids),
            name=f"geopulse-run-{run_id}",
            daemon=True,
        )
        worker.start()
        self._send_json({
            "run": {
                "id": run_id,
                "status": "starting",
                "selected_feed_count": len(feed_ids),
            }
        }, 202)

    def _serve_file(self, filename, content_type):
        path = WEB_DIR / filename
        try:
            body = path.read_bytes()
        except OSError:
            self._send_error_json("Admin page asset not found", 404)
            return
        self._send_bytes(body, content_type)


def main():
    _setup_server_logger()
    server = ThreadingHTTPServer((HOST, PORT), AdminHandler)
    server.daemon_threads = True
    LOGGER.info("GeoPulse admin server listening on port %s", PORT)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        LOGGER.info("GeoPulse admin server stopped")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
