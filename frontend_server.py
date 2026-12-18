"""Serve the public GeoPulse frontend and a read-only public data projection."""

import json
import mimetypes
import os
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit


ROOT_DIR = Path(__file__).resolve().parent
FRONTEND_DIR = ROOT_DIR / "frontend"
RAW_DIR = ROOT_DIR / "data" / "raw"
HOST = "0.0.0.0"
PORT = int(os.getenv("PORT", "5000"))
MAX_DATA_FILE_BYTES = 30 * 1024 * 1024
PUBLIC_DATA_FILES = {
    "events": "entity_enriched_events.json",
    "relationships": "event_relationships.json",
}
PUBLIC_ASSETS = {"index.html", "styles.css", "app.js"}
EVENT_FIELDS = (
    "event_id",
    "title",
    "summary",
    "category",
    "article_count",
    "source_count",
    "first_published_at",
    "last_published_at",
    "representative_url",
)
RELATIONSHIP_FIELDS = (
    "event_a_id",
    "event_a_title",
    "event_b_id",
    "event_b_title",
    "relationship_type",
    "direction",
    "reason",
    "evidence_count",
    "verification_level",
    "event_level_verified",
)
CLAIM_FIELDS = ("relationship_type", "direction", "relation", "evidence_count")


class PublicDataUnavailable(Exception):
    """Raised when the public dataset is missing, oversized, or invalid."""


def _safe_http_url(value):
    if not isinstance(value, str):
        return ""
    parsed = urlsplit(value.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return ""
    if parsed.username or parsed.password:
        return ""
    return value.strip()


def _load_json_file(filename):
    path = RAW_DIR / filename
    try:
        root = RAW_DIR.resolve(strict=True)
        resolved = path.resolve(strict=True)
        resolved.relative_to(root)
        if path.is_symlink() or resolved.parent != root or not resolved.is_file():
            raise PublicDataUnavailable
        if resolved.stat().st_size > MAX_DATA_FILE_BYTES:
            raise PublicDataUnavailable
        return json.loads(resolved.read_text(encoding="utf-8"))
    except PublicDataUnavailable:
        raise
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise PublicDataUnavailable from exc


def _project_article(article):
    if not isinstance(article, dict):
        return None
    url = _safe_http_url(article.get("url") or article.get("original_url"))
    title = article.get("title")
    if not url or not isinstance(title, str):
        return None
    publisher = article.get("source") or article.get("publisher")
    if not isinstance(publisher, str):
        publisher = ""
    published_at = article.get("published_at")
    return {
        "title": title[:500],
        "url": url,
        "published_at": published_at if isinstance(published_at, str) else "",
        "source": publisher[:200],
    }


def _project_location(location):
    if not isinstance(location, dict):
        return None
    name = location.get("name")
    label = location.get("label")
    result = {
        "name": name[:200] if isinstance(name, str) else "",
        "label": label[:200] if isinstance(label, str) else "",
        "reliability": (
            location["reliability"][:80]
            if isinstance(location.get("reliability"), str)
            else ""
        ),
    }
    latitude = location.get("latitude")
    longitude = location.get("longitude")
    if (
        isinstance(latitude, (int, float))
        and not isinstance(latitude, bool)
        and isinstance(longitude, (int, float))
        and not isinstance(longitude, bool)
        and -90 <= latitude <= 90
        and -180 <= longitude <= 180
    ):
        result["latitude"] = latitude
        result["longitude"] = longitude
    return result


def _project_entity(entity):
    if not isinstance(entity, dict):
        return None
    name = entity.get("name")
    label = entity.get("label")
    if not isinstance(name, str) and not isinstance(label, str):
        return None
    return {
        "name": name[:200] if isinstance(name, str) else "",
        "label": label[:200] if isinstance(label, str) else "",
        "mentions": _nonnegative_int(entity.get("mentions")),
        "article_count": _nonnegative_int(entity.get("article_count")),
    }


def _nonnegative_int(value):
    if isinstance(value, bool):
        return 0
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(0, number)


def _as_list(value):
    return value if isinstance(value, list) else []


def _project_event(event):
    if not isinstance(event, dict):
        return None
    projected = {key: event.get(key) for key in EVENT_FIELDS}
    for key in ("event_id", "title", "summary", "category", "first_published_at", "last_published_at"):
        if not isinstance(projected.get(key), str):
            projected[key] = ""
    for key in ("title", "summary", "category"):
        projected[key] = projected[key][:12000 if key == "summary" else 500]
    projected["representative_url"] = _safe_http_url(projected.get("representative_url"))
    projected["article_count"] = _nonnegative_int(projected.get("article_count"))
    projected["source_count"] = _nonnegative_int(projected.get("source_count"))
    projected["map_locations"] = [
        item
        for item in (
            _project_location(value)
            for value in _as_list(event.get("map_locations"))
        )
        if item is not None
    ][:30]
    projected["entities"] = [
        item
        for item in (_project_entity(value) for value in _as_list(event.get("entities")))
        if item is not None
    ][:60]
    projected["articles"] = [
        item
        for item in (_project_article(value) for value in _as_list(event.get("articles")))
        if item is not None
    ][:20]
    return projected


def _project_evidence_pair(pair):
    if not isinstance(pair, dict):
        return None
    result = {}
    for suffix in ("a", "b"):
        title = pair.get(f"article_{suffix}_title")
        url = _safe_http_url(pair.get(f"article_{suffix}_url"))
        if isinstance(title, str):
            result[f"article_{suffix}_title"] = title[:500]
        if url:
            result[f"article_{suffix}_url"] = url
    return result or None


def _project_claim(claim):
    if not isinstance(claim, dict):
        return None
    projected = {key: claim.get(key) for key in CLAIM_FIELDS}
    for key in ("relationship_type", "direction", "relation"):
        if not isinstance(projected.get(key), str):
            projected[key] = ""
    projected["evidence_count"] = _nonnegative_int(projected.get("evidence_count"))
    reasons = claim.get("reasons")
    if not isinstance(reasons, list):
        reasons = [reasons] if isinstance(reasons, str) else []
    projected["reasons"] = [
        reason[:2000] for reason in reasons[:20] if isinstance(reason, str)
    ]
    projected["supporting_articles"] = [
        item
        for item in (
            _project_evidence_pair(pair)
            for pair in _as_list(claim.get("evidence"))
        )
        if item is not None
    ][:20]
    return projected


def _project_relationship(relationship):
    if not isinstance(relationship, dict):
        return None
    projected = {key: relationship.get(key) for key in RELATIONSHIP_FIELDS}
    for key in (
        "event_a_id",
        "event_a_title",
        "event_b_id",
        "event_b_title",
        "relationship_type",
        "direction",
        "reason",
        "verification_level",
    ):
        if not isinstance(projected.get(key), str):
            projected[key] = ""
    for key in ("event_a_title", "event_b_title"):
        projected[key] = projected[key][:500]
    projected["reason"] = projected["reason"][:4000]
    projected["evidence_count"] = _nonnegative_int(projected.get("evidence_count"))
    projected["relationship_types"] = [
        value[:100]
        for value in _as_list(relationship.get("relationship_types"))[:10]
        if isinstance(value, str)
    ]
    projected["claims"] = [
        item
        for item in (
            _project_claim(value)
            for value in _as_list(relationship.get("claims"))
        )
        if item is not None
    ][:20]
    projected["conflicts"] = [
        {
            "field": value.get("field", "")[:200]
            if isinstance(value.get("field"), str)
            else "",
            "note": value.get("note", "")[:2000]
            if isinstance(value.get("note"), str)
            else "",
            "values": [
                item[:1000] if isinstance(item, str) else item
                for item in _as_list(value.get("values"))[:10]
            ],
        }
        for value in _as_list(relationship.get("conflicts"))[:20]
        if isinstance(value, dict)
    ]
    projected["supporting_articles"] = [
        item
        for item in (
            _project_article(value)
            for value in _as_list(relationship.get("supporting_articles"))
        )
        if item is not None
    ][:20]
    return projected


def public_data_payload():
    """Return only fields intended for the read-only public event atlas."""
    events_data = _load_json_file(PUBLIC_DATA_FILES["events"])
    relationships_data = _load_json_file(PUBLIC_DATA_FILES["relationships"])
    if not isinstance(events_data, list) or not isinstance(relationships_data, dict):
        raise PublicDataUnavailable
    raw_relationships = relationships_data.get("relationships")
    if not isinstance(raw_relationships, list):
        raise PublicDataUnavailable

    events = [
        projected
        for projected in (_project_event(item) for item in events_data[:5000])
        if projected is not None
    ]
    relationships = [
        projected
        for projected in (_project_relationship(item) for item in raw_relationships[:10000])
        if projected is not None
    ]
    mtimes = [
        (RAW_DIR / filename).stat().st_mtime
        for filename in PUBLIC_DATA_FILES.values()
    ]
    generated_at = datetime.fromtimestamp(max(mtimes), timezone.utc).isoformat(
        timespec="seconds"
    )
    verification_note = relationships_data.get("verification_note")
    if not isinstance(verification_note, str):
        verification_note = (
            "Relationship records aggregate article-pair judgments; "
            "they are not independently verified event-level conclusions."
        )
    return {
        "generated_at": generated_at,
        "events": events,
        "relationships": relationships,
        "verification_note": verification_note[:1000],
    }


class FrontendHandler(BaseHTTPRequestHandler):
    server_version = "GeoPulsePublic"

    def _security_headers(self):
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; base-uri 'self'; form-action 'self'; "
            "frame-ancestors 'none'; object-src 'none'; connect-src 'self'; "
            "img-src 'self' data:; style-src 'self'; script-src 'self'; "
            "font-src 'self' data:",
        )
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")

    def _send_bytes(self, status, content_type, body, cache_control="no-store"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        self._security_headers()
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status, data):
        body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send_bytes(status, "application/json; charset=utf-8", body)

    def _serve_frontend_asset(self, path):
        name = path.lstrip("/") or "index.html"
        if name not in PUBLIC_ASSETS:
            self._send_json(404, {"error": "Not found"})
            return
        try:
            root = FRONTEND_DIR.resolve(strict=True)
            asset = FRONTEND_DIR / name
            resolved = asset.resolve(strict=True)
            resolved.relative_to(root)
            if asset.is_symlink() or resolved.parent != root or not resolved.is_file():
                raise FileNotFoundError
            body = resolved.read_bytes()
        except (OSError, ValueError):
            self._send_json(404, {"error": "Not found"})
            return
        content_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
        if content_type in {"text/html", "text/css", "text/javascript"}:
            content_type += "; charset=utf-8"
        self._send_bytes(200, content_type, body, cache_control="no-cache")

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/favicon.ico":
            self.send_response(204)
            self.send_header("Cache-Control", "public, max-age=3600")
            self._security_headers()
            self.end_headers()
            return
        if path == "/healthz":
            self._send_json(200, {"status": "ok"})
            return
        if path == "/api/public/data":
            try:
                self._send_json(200, public_data_payload())
            except PublicDataUnavailable:
                self._send_json(
                    503,
                    {
                        "error": (
                            "Public event data is not available yet. "
                            "Run the GeoPulse pipeline first."
                        )
                    },
                )
            return
        if path in {"/", "/index.html", "/styles.css", "/app.js"}:
            self._serve_frontend_asset(path)
            return
        self._send_json(404, {"error": "Not found"})

    def log_message(self, format_string, *args):
        print("frontend", self.address_string(), format_string % args)


def run():
    server = ThreadingHTTPServer((HOST, PORT), FrontendHandler)
    print(f"GeoPulse public frontend listening on {HOST}:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    run()
