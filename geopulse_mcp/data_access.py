"""Read-only, allowlisted access to GeoPulse run data and source files."""

from dataclasses import dataclass
import json
from pathlib import Path
import re
import threading
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import admin_server
from pipeline.integrity import (
    ArtifactIntegrityError,
    verify_manifest_against_disk,
)
from pipeline.run_context import (
    ARTIFACT_BY_FILENAME,
    resolve_published_run,
    validate_run_id,
)


MAX_ARTIFACT_BYTES = 12 * 1024 * 1024
MAX_LOG_BYTES = admin_server.MAX_LOG_FILE_BYTES
MAX_SOURCE_BYTES = admin_server.MAX_CODE_FILE_BYTES
MAX_ARTICLE_TEXT_CHARS = 1_000
_VERIFIED_RUN_SIGNATURES = {}
_VERIFIED_RUN_LOCK = threading.Lock()
BODY_FIELDS = {"body", "full_body", "full_text", "article_body", "content"}
SENSITIVE_KEY_RE = re.compile(
    r"(?:api.?key|access.?token|auth.?token|client.?secret|"
    r"password|private.?key|secret|authorization|credential|"
    r"e.?mail|phone|mobile|telephone|database.?url|db.?url|"
    r"mongodb.?(?:uri|url)|connection.?string|dsn)",
    re.IGNORECASE,
)
SENSITIVE_TEXT_PATTERNS = (
    (
        re.compile(
            r"(?i)\b([A-Z0-9_.-]*(?:API[_-]?KEY|ACCESS[_-]?TOKEN|"
            r"AUTH[_-]?TOKEN|CLIENT[_-]?SECRET|SESSION[_-]?SECRET|"
            r"SECRET|PASSWORD|PRIVATE[_-]?KEY|CREDENTIAL|"
            r"DATABASE[_-]?URL|POSTGRES(?:QL)?[_-]?URL|"
            r"MONGODB[_-]?(?:URI|URL)|DB[_-]?URL|"
            r"CONNECTION[_-]?STRING|DSN)\s*[:=]\s*)"
            r"(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)"
        ),
        r"\1[REDACTED]",
    ),
    (re.compile(r"(?i)\bBearer\s+\S+"), "Bearer [REDACTED]"),
    (
        re.compile(
            r"\b(?:sk-[A-Za-z0-9_-]{12,}|xai-[A-Za-z0-9_-]{12,}|"
            r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
            r"xox[baprs]-[A-Za-z0-9-]{16,}|AKIA[A-Z0-9]{16}|"
            r"AIza[0-9A-Za-z\-_]{35}|eyJ[A-Za-z0-9_-]{30,}\."
            r"[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,})\b"
        ),
        "[REDACTED_CREDENTIAL]",
    ),
    (
        re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE),
        "[REDACTED_EMAIL]",
    ),
    (
        re.compile(
            r"(?<!\w)(?:\+\d{1,3}[ .-]?)?(?:\(?\d{2,4}\)?[ .-]?)"
            r"\d{3,4}[ .-]?\d{4}(?!\w)"
        ),
        "[REDACTED_PHONE]",
    ),
    (
        re.compile(
            r"\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis)://"
            r"[^/\s:@]+:[^@\s/]+@",
            re.IGNORECASE,
        ),
        "[REDACTED_DATABASE_URL]://",
    ),
    (
        re.compile(
            r"-----BEGIN ([A-Z0-9 ]*(?:PRIVATE KEY|SECRET KEY))-----"
            r".*?-----END \1-----",
            re.DOTALL,
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
)


class MCPDataError(ValueError):
    """Raised for unavailable, incomplete, or disallowed MCP data requests."""


@dataclass(frozen=True)
class RunSnapshot:
    run_id: str | None
    directory: Path
    manifest: dict | None
    source_kind: str

    @property
    def manifest_files(self):
        if not isinstance(self.manifest, dict):
            return {}
        return {
            item["filename"]: item
            for item in self.manifest.get("files", [])
            if isinstance(item, dict)
            and isinstance(item.get("filename"), str)
        }


def _is_within(path, root):
    try:
        resolved = path.resolve(strict=True)
        resolved.relative_to(root.resolve(strict=True))
        return resolved
    except (OSError, ValueError):
        raise MCPDataError("Requested path is not available") from None


def _has_symlink_component(path, root):
    try:
        relative = path.relative_to(root)
    except ValueError:
        return True
    current = root
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            return True
    return False


def _run_file_signature(run_dir, manifest):
    root = run_dir.resolve(strict=True)
    signature = []
    manifest_path = root / "manifest.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise MCPDataError("Run manifest is unavailable")
    manifest_stat = manifest_path.stat()
    signature.append((
        "manifest.json",
        manifest_stat.st_size,
        manifest_stat.st_mtime_ns,
    ))
    for item in manifest.get("files", []):
        if not isinstance(item, dict):
            raise MCPDataError("Run manifest has an invalid file entry")
        filename = item.get("filename")
        if not isinstance(filename, str) or Path(filename).name != filename:
            raise MCPDataError("Run manifest has an invalid artifact path")
        path = root / filename
        if path.is_symlink() or not path.is_file():
            raise MCPDataError("Run artifact is missing or is a symlink")
        resolved = _is_within(path, root)
        if resolved.parent != root:
            raise MCPDataError("Run artifact escapes the run directory")
        stat = resolved.stat()
        if stat.st_size > MAX_ARTIFACT_BYTES:
            raise MCPDataError("Run artifact exceeds the read limit")
        signature.append((filename, stat.st_size, stat.st_mtime_ns))
    return tuple(signature)


def _manifest_for_run(run_dir, expected_run_id, *, verify=True):
    if run_dir.is_symlink() or not run_dir.is_dir():
        raise MCPDataError("Requested run is not available")
    try:
        root = admin_server.RUNS_DIR.resolve(strict=True)
    except OSError:
        raise MCPDataError("No completed run directory is available") from None
    resolved_dir = _is_within(run_dir, root)
    if resolved_dir.parent != root:
        raise MCPDataError("Requested run is not available")

    manifest_path = resolved_dir / "manifest.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise MCPDataError("Requested run has no completed manifest")
    if manifest_path.stat().st_size > 1024 * 1024:
        raise MCPDataError("Requested run manifest exceeds the read limit")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise MCPDataError("Requested run manifest is invalid") from None
    if not isinstance(manifest, dict) or manifest.get("run_id") != expected_run_id:
        raise MCPDataError("Requested run manifest does not match its ID")
    if verify:
        cache_key = str(resolved_dir)
        signature = _run_file_signature(resolved_dir, manifest)
        with _VERIFIED_RUN_LOCK:
            cached_signature = _VERIFIED_RUN_SIGNATURES.get(cache_key)
        if cached_signature != signature:
            try:
                verify_manifest_against_disk(resolved_dir, manifest)
            except ArtifactIntegrityError as error:
                raise MCPDataError(
                    "Run manifest integrity check failed: "
                    + "; ".join(error.errors[:12])
                ) from None
            final_signature = _run_file_signature(resolved_dir, manifest)
            if final_signature != signature:
                raise MCPDataError("Run artifacts changed during integrity verification")
            with _VERIFIED_RUN_LOCK:
                if len(_VERIFIED_RUN_SIGNATURES) >= 256:
                    _VERIFIED_RUN_SIGNATURES.pop(next(iter(_VERIFIED_RUN_SIGNATURES)))
                _VERIFIED_RUN_SIGNATURES[cache_key] = signature
    return resolved_dir, manifest


def resolve_run_snapshot(run_id=None):
    """Resolve only a completed, manifest-backed run; never mix legacy files."""
    if run_id is not None:
        try:
            validate_run_id(run_id)
        except ValueError:
            raise MCPDataError("run_id has an invalid format") from None
        run_dir = admin_server.RUNS_DIR / run_id
        resolved_dir, manifest = _manifest_for_run(run_dir, run_id)
        return RunSnapshot(run_id, resolved_dir, manifest, "published")

    published = resolve_published_run(admin_server.RUNS_DIR)
    if published is not None:
        published_id, run_dir, _manifest = published
        resolved_dir, manifest = _manifest_for_run(run_dir, published_id)
        return RunSnapshot(published_id, resolved_dir, manifest, "published")

    state = admin_server._load_run_state()
    if state.get("status") in admin_server.ACTIVE_RUN_STATUSES:
        raise MCPDataError(
            "No completed published run is available while a pipeline run is active"
        )
    raise MCPDataError(
        "No completed run with a verified manifest is available"
    )


def _read_artifact(snapshot, filename):
    if filename not in ARTIFACT_BY_FILENAME:
        raise MCPDataError("Artifact is not on the read-only allowlist")
    path = snapshot.directory / filename
    if snapshot.source_kind == "published":
        entry = snapshot.manifest_files.get(filename)
        if entry is None:
            raise MCPDataError("Artifact is not present in this completed run")
    else:
        entry = None

    if path.is_symlink() or not path.is_file():
        raise MCPDataError("Artifact is not available")
    try:
        resolved = _is_within(path, snapshot.directory)
    except MCPDataError:
        raise MCPDataError("Artifact is not available") from None
    if resolved.parent != snapshot.directory.resolve():
        raise MCPDataError("Artifact is not available")
    size = resolved.stat().st_size
    if size > MAX_ARTIFACT_BYTES:
        raise MCPDataError("Artifact exceeds the read limit")
    try:
        payload = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise MCPDataError("Artifact is incomplete or invalid JSON") from None
    return payload, entry, size


def _records(payload, filename):
    if isinstance(payload, list):
        return payload, None
    list_keys = {
        "event_relationships.json": "relationships",
        "verified_relationships.json": "relationships",
        "cluster_pair_audit.json": "comparisons",
        "location_extraction_audit.json": "events",
        "review_decisions.json": "decisions",
        "event_locations.json": "locations",
        "event_stocks.json": "stocks",
    }
    key = list_keys.get(filename)
    if key and isinstance(payload, dict) and isinstance(payload.get(key), list):
        metadata = {name: value for name, value in payload.items() if name != key}
        return payload[key], metadata
    return None, payload


def _safe_url(value):
    if not isinstance(value, str):
        return value
    try:
        parsed = urlsplit(value)
    except ValueError:
        return "[INVALID_URL]"
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return "[INVALID_URL]"
    safe_query = []
    for key, item in parse_qsl(parsed.query, keep_blank_values=True):
        if SENSITIVE_KEY_RE.search(key):
            safe_query.append((key, "[REDACTED]"))
        else:
            safe_query.append((key, item))
    hostname = parsed.hostname or ""
    if ":" in hostname and not hostname.startswith("["):
        hostname = f"[{hostname}]"
    try:
        port = parsed.port
    except ValueError:
        return "[INVALID_URL]"
    if port is not None:
        hostname = f"{hostname}:{port}"
    return urlunsplit((
        parsed.scheme,
        hostname,
        parsed.path,
        urlencode(safe_query, doseq=True),
        "",
    ))


def redact_text(value):
    text = str(value)
    for pattern, replacement in SENSITIVE_TEXT_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def redact_payload(value, *, include_body=False, body_chars=MAX_ARTICLE_TEXT_CHARS):
    if isinstance(value, dict):
        output = {}
        for key, item in value.items():
            key_string = str(key)
            if SENSITIVE_KEY_RE.search(key_string):
                output[key_string] = "[REDACTED]"
            elif key_string.casefold() in BODY_FIELDS and not include_body:
                continue
            elif key_string in {"original_url", "representative_url", "url"}:
                output[key_string] = _safe_url(item)
            else:
                output[key_string] = redact_payload(
                    item,
                    include_body=include_body,
                    body_chars=body_chars,
                )
        return output
    if isinstance(value, list):
        return [
            redact_payload(
                item,
                include_body=include_body,
                body_chars=body_chars,
            )
            for item in value
        ]
    if isinstance(value, str):
        if len(value) > body_chars:
            value = value[:body_chars] + "…[truncated]"
        return redact_text(value)
    return value


def compact_article(article, *, include_body=False):
    if not isinstance(article, dict):
        return redact_payload(article)
    keys = (
        "uuid",
        "title",
        "published_at",
        "publisher",
        "topics",
        "countries",
        "languages",
        "original_url",
        "incipit",
        "category",
        "relevance_prob",
        "semantic_margin",
        "reason",
    )
    item = {key: article[key] for key in keys if key in article}
    if include_body and isinstance(article.get("body"), str):
        item["body_excerpt"] = article["body"][:MAX_ARTICLE_TEXT_CHARS]
    return redact_payload(item)


def compact_event(event, *, include_articles=False, include_body=False):
    if not isinstance(event, dict):
        return redact_payload(event)
    result = {
        key: event[key]
        for key in (
            "event_id",
            "title",
            "summary",
            "category",
            "category_distribution",
            "article_count",
            "source_count",
            "sources",
            "first_published_at",
            "last_published_at",
            "cohesion",
            "representative_url",
            "related_event_ids",
            "entities",
            "location",
            "locations",
            "stocks",
        )
        if key in event
    }
    if include_articles:
        result["articles"] = [
            compact_article(article, include_body=include_body)
            for article in event.get("articles", [])
            if isinstance(article, dict)
        ]
    return redact_payload(result)


def read_allowlisted_source(file_id):
    try:
        payload = admin_server._load_code_file(file_id)
    except FileNotFoundError:
        raise MCPDataError("Source file is not on the allowlist") from None
    except OverflowError:
        raise MCPDataError("Source file exceeds the read limit") from None
    except (OSError, ValueError):
        raise MCPDataError("Source file is not available") from None
    if payload["size_bytes"] > MAX_SOURCE_BYTES:
        raise MCPDataError("Source file exceeds the read limit")
    payload["content"] = redact_text(payload["content"])
    return payload


def list_allowlisted_sources():
    result = []
    for entry in admin_server.CODE_FILE_CATALOG:
        try:
            path = admin_server._safe_code_path(entry)
        except (FileNotFoundError, OSError):
            continue
        result.append({
            "id": entry["id"],
            "path": entry["path"],
            "label": entry["label"],
            "language": entry["language"],
            "category": entry["category"],
            "size_bytes": min(path.stat().st_size, MAX_SOURCE_BYTES),
        })
    # MCP implementation source is also explicitly allowlisted.
    root = admin_server.ROOT_DIR.resolve()
    for relative_path, label, language in (
        ("geopulse_mcp/__init__.py", "MCP package metadata", "python"),
        ("mcp_server.py", "MCP server entry point", "python"),
        ("geopulse_mcp/auth.py", "Auth0 token verification", "python"),
        ("geopulse_mcp/config.py", "MCP configuration", "python"),
        ("geopulse_mcp/data_access.py", "Read-only data access", "python"),
        ("geopulse_mcp/controls.py", "MCP request limits", "python"),
        ("geopulse_mcp/tool_common.py", "Shared MCP tool metadata", "python"),
        ("geopulse_mcp/tool_helpers.py", "Shared MCP read-only helpers", "python"),
        ("geopulse_mcp/tools.py", "MCP tool registration", "python"),
        ("geopulse_mcp/tools_runtime.py", "Pipeline, status, and log tools", "python"),
        ("geopulse_mcp/tools_artifacts.py", "Artifact and integrity tools", "python"),
        ("geopulse_mcp/tools_data.py", "GeoPulse data tools", "python"),
        ("geopulse_mcp/tools_source.py", "Source and Git tools", "python"),
        ("MCP_README.md", "MCP operations guide", "markdown"),
        ("test/test_mcp_server.py", "MCP server security tests", "python"),
    ):
        path = root / relative_path
        if _has_symlink_component(path, root):
            continue
        try:
            resolved = _is_within(path, root)
            if resolved.is_file() and resolved.stat().st_size <= MAX_SOURCE_BYTES:
                result.append({
                    "id": f"mcp:{relative_path}",
                    "path": relative_path,
                    "label": label,
                    "language": language,
                    "category": "MCP",
                    "size_bytes": resolved.stat().st_size,
                })
        except MCPDataError:
            continue
    return result


def read_allowlisted_path(file_id):
    if file_id.startswith("mcp:"):
        relative_path = file_id[4:]
        allowed = {
            item["path"] for item in list_allowlisted_sources()
            if item["id"].startswith("mcp:")
        }
        if relative_path not in allowed:
            raise MCPDataError("Source file is not on the allowlist")
        root = admin_server.ROOT_DIR.resolve()
        path = root / relative_path
        if _has_symlink_component(path, root):
            raise MCPDataError("Source file is not on the allowlist")
        resolved = _is_within(path, root)
        if resolved.is_symlink() or resolved.stat().st_size > MAX_SOURCE_BYTES:
            raise MCPDataError("Source file exceeds the read limit")
        try:
            content = resolved.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            raise MCPDataError("Source file cannot be read as UTF-8") from None
        return {
            "id": file_id,
            "path": relative_path,
            "content": redact_text(content),
            "size_bytes": resolved.stat().st_size,
            "line_count": len(content.splitlines()) or 1,
        }
    return read_allowlisted_source(file_id)


def read_redacted_log(log_id):
    entry = next(
        (
            item for item in admin_server.LOG_FILE_CATALOG
            if item["id"] == log_id
        ),
        None,
    )
    if entry is None:
        if log_id == "admin-server-current":
            entry = {
                "id": "admin-server-current",
                "filename": "admin-server.log",
                "label": "관리 서버 로그",
            }
        elif log_id == "mcp-server-current":
            entry = {
                "id": "mcp-server-current",
                "filename": "mcp-server.log",
                "label": "MCP server log",
            }
        elif isinstance(log_id, str) and re.fullmatch(r"mcp-server-backup-[1-3]", log_id):
            suffix = log_id.rsplit("-", 1)[-1]
            entry = {
                "id": log_id,
                "filename": f"mcp-server.log.{suffix}",
                "label": f"MCP server log backup {suffix}",
            }
    if entry is None:
        raise MCPDataError("Log file is not on the allowlist")
    try:
        path = admin_server.LOG_DIR / entry["filename"]
        root = admin_server.LOG_DIR.resolve(strict=True)
        resolved = _is_within(path, root)
        if path.is_symlink() or resolved.parent != root:
            raise MCPDataError("Log file is not available")
        size = resolved.stat().st_size
        if size > MAX_LOG_BYTES:
            raise MCPDataError("Log file exceeds the read limit")
        content = resolved.read_text(encoding="utf-8", errors="replace")
    except OSError:
        raise MCPDataError("Log file is not available") from None
    return {
        "id": entry["id"],
        "filename": entry["filename"],
        "modified_at": resolved.stat().st_mtime,
        "size_bytes": size,
        "lines": [
            redact_text(admin_server._redact(line))
            for line in content.splitlines()
        ],
    }
