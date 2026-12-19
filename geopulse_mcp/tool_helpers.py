"""Shared pagination, redaction, artifact, log, and Git helpers."""

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time

import admin_server
from geopulse_mcp.data_access import (
    MCPDataError,
    list_allowlisted_sources,
    read_redacted_log,
    redact_payload,
    redact_text,
    resolve_run_snapshot,
    _manifest_for_run,
    _read_artifact,
    _records,
)
from pipeline.integrity import (
    ArtifactIntegrityError,
    count_records,
    validate_run_artifacts,
)
from pipeline.run_context import ARTIFACT_BY_FILENAME, validate_run_id


PROCESS_STARTED_AT = time.monotonic()
ARTIFACTS_BY_ID = {
    entry["id"]: entry
    for entry in ARTIFACT_BY_FILENAME.values()
}
ALLOWED_SOURCE_PATHS = {
    item["path"] for item in list_allowlisted_sources()
}
ALLOWED_GIT_ARGS = {"status", "log", "diff"}
MAX_GIT_OUTPUT_BYTES = 64 * 1024
MAX_SEARCH_QUERY_CHARS = 200
MAX_STAGE_LOG_CHARS = 200


def _json_size(payload):
    return len(
        json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
    )


def _fit_response(payload, max_bytes):
    """Keep tool output bounded, trimming record arrays before returning errors."""
    safe = redact_payload(payload)
    if _json_size(safe) <= max_bytes:
        return safe

    trimmed = json.loads(json.dumps(safe, ensure_ascii=False, default=str))
    while _json_size(trimmed) > max_bytes:
        arrays = []
        strings = []

        def collect(value, path=()):
            if isinstance(value, dict):
                for key, item in value.items():
                    collect(item, path + (key,))
            elif isinstance(value, list):
                if len(value) > 1:
                    arrays.append((len(value), path))
                for index, item in enumerate(value):
                    collect(item, path + (index,))
            elif isinstance(value, str) and len(value) > 128:
                strings.append((len(value), path))

        collect(trimmed)
        if arrays:
            _, path = max(arrays, key=lambda item: (item[0], -len(item[1])))
            parent = trimmed
            for part in path[:-1]:
                parent = parent[part]
            key = path[-1]
            values = parent[key]
            parent[key] = values[: max(1, len(values) // 2)]
        elif strings:
            _, path = max(strings, key=lambda item: item[0])
            parent = trimmed
            for part in path[:-1]:
                parent = parent[part]
            key = path[-1]
            value = parent[key]
            parent[key] = value[: max(64, len(value) // 2)] + "…[truncated]"
        else:
            break
        if isinstance(trimmed, dict):
            trimmed["response_truncated"] = True
    if _json_size(trimmed) <= max_bytes:
        return trimmed

    return {
        "error": "response_size_limit_exceeded",
        "max_response_bytes": max_bytes,
        "hint": "Request fewer records or a narrower filter.",
    }


def _page(values, limit, offset, max_page_size, *, metadata=None):
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise MCPDataError("limit must be an integer")
    if isinstance(offset, bool) or not isinstance(offset, int):
        raise MCPDataError("offset must be an integer")
    if limit < 1 or limit > max_page_size:
        raise MCPDataError(f"limit must be between 1 and {max_page_size}")
    if offset < 0 or offset > 1_000_000:
        raise MCPDataError("offset must be between 0 and 1000000")
    total = len(values)
    page_items = values[offset:offset + limit]
    result = {
        "items": page_items,
        "pagination": {
            "total": total,
            "offset": offset,
            "limit": limit,
            "has_more": offset + limit < total,
            "next_offset": offset + limit if offset + limit < total else None,
        },
    }
    if metadata:
        result.update(metadata)
    return result


def _matches_text(item, query, keys):
    if not query:
        return True
    lowered = query.casefold()
    values = []
    for key in keys:
        value = item.get(key) if isinstance(item, dict) else None
        if value is not None:
            values.append(str(value))
    return lowered in " ".join(values).casefold()


def _artifact_for_id(artifact_id):
    if not isinstance(artifact_id, str):
        raise MCPDataError("artifact_id is required")
    entry = ARTIFACTS_BY_ID.get(artifact_id)
    if entry is None:
        raise MCPDataError("Artifact ID is not on the read-only allowlist")
    return entry


def _run_id_metadata(snapshot):
    return {
        "run_id": snapshot.run_id,
        "source": snapshot.source_kind,
    }


def _read_named_artifact(snapshot, artifact_id):
    entry = _artifact_for_id(artifact_id)
    payload, manifest_entry, size_bytes = _read_artifact(
        snapshot,
        entry["filename"],
    )
    return entry, payload, manifest_entry, size_bytes


def _artifact_records(payload, filename):
    records, metadata = _records(payload, filename)
    if records is None:
        return [], metadata, False
    return records, metadata, True


def _validate_snapshot(snapshot):
    if not isinstance(snapshot.run_id, str) or not snapshot.run_id:
        raise MCPDataError("Selected run has no verifiable run ID")
    root = snapshot.directory.resolve(strict=True)
    for filename in ARTIFACT_BY_FILENAME:
        path = root / filename
        if not path.exists() and not path.is_symlink():
            continue
        if path.is_symlink() or not path.is_file():
            raise MCPDataError(f"{filename} is not a regular run artifact")
        if path.resolve(strict=True).parent != root:
            raise MCPDataError(f"{filename} escapes the selected run directory")
        if path.stat().st_size > 12 * 1024 * 1024:
            raise MCPDataError(f"{filename} exceeds the artifact read limit")
    return validate_run_artifacts(
        snapshot.directory,
        snapshot.run_id,
        check_manifest=snapshot.source_kind == "published",
    )


def _summarize_artifact(snapshot, entry):
    payload, manifest_entry, size_bytes = _read_artifact(
        snapshot,
        entry["filename"],
    )
    _, _, is_collection = _artifact_records(payload, entry["filename"])
    schema = (
        "array"
        if isinstance(payload, list)
        else "object"
        if isinstance(payload, dict)
        else type(payload).__name__
    )
    top_level_keys = list(payload.keys())[:40] if isinstance(payload, dict) else []
    actual_count = count_records(entry["filename"], payload)
    return {
        **entry,
        "available": True,
        "run_id": snapshot.run_id,
        "source": snapshot.source_kind,
        "schema_version": (
            manifest_entry.get("schema_version")
            if manifest_entry
            else entry.get("schema_version", 1)
        ),
        "record_count": (
            manifest_entry.get("record_count")
            if manifest_entry
            else actual_count
        ),
        "size_bytes": size_bytes,
        "sha256": (
            manifest_entry.get("sha256")
            if manifest_entry
            else hashlib.sha256(
                (snapshot.directory / entry["filename"]).read_bytes()
            ).hexdigest()
        ),
        "data_type": schema,
        "top_level_keys": top_level_keys,
        "has_paged_records": is_collection,
    }


def _safe_stage_time(value):
    if not value:
        return None
    try:
        if value.endswith("Z"):
            value = value[:-1] + "+00:00"
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed
    except (AttributeError, TypeError, ValueError):
        return None


def _log_ids(source):
    if source == "pipeline":
        return [item["id"] for item in admin_server.LOG_FILE_CATALOG]
    if source == "admin":
        return ["admin-server-current"]
    if source == "mcp":
        return [
            "mcp-server-current",
            "mcp-server-backup-1",
            "mcp-server-backup-2",
            "mcp-server-backup-3",
        ]
    if source == "all":
        return [
            item["id"] for item in admin_server.LOG_FILE_CATALOG
        ] + [
            "admin-server-current",
            "mcp-server-current",
            "mcp-server-backup-1",
            "mcp-server-backup-2",
            "mcp-server-backup-3",
        ]
    raise MCPDataError("source must be pipeline, admin, mcp, or all")


def _collect_log_lines(source):
    entries = []
    for log_id in _log_ids(source):
        try:
            record = read_redacted_log(log_id)
        except MCPDataError:
            continue
        entries.extend({
            "source": record["id"],
            "filename": record["filename"],
            "modified_at": record["modified_at"],
            "line_number": index + 1,
            "line": record["lines"][index],
        } for index in range(len(record["lines"]) - 1, -1, -1))
    entries.sort(key=lambda item: item["modified_at"], reverse=True)
    return entries


def _filter_log_lines(
    lines,
    *,
    query=None,
    level=None,
    run_id=None,
    stage=None,
    start_time=None,
    end_time=None,
):
    normalized_level = level.upper() if level else None
    start_dt = _safe_stage_time(start_time)
    end_dt = _safe_stage_time(end_time)
    if start_time and start_dt is None:
        raise MCPDataError("start_time must be an ISO-8601 date or datetime")
    if end_time and end_dt is None:
        raise MCPDataError("end_time must be an ISO-8601 date or datetime")

    result = []
    for item in lines:
        line = item["line"]
        upper = line.upper()
        if query and query.casefold() not in line.casefold():
            continue
        if run_id and run_id not in line:
            continue
        if stage and stage.casefold() not in line.casefold():
            continue
        if normalized_level:
            if normalized_level == "ERROR":
                if not any(marker in upper for marker in (" ERROR ", " CRITICAL ", "TRACEBACK", "EXCEPTION")):
                    continue
            elif f" {normalized_level} " not in f" {upper} ":
                continue

        # Dated filters exclude lines whose log timestamp cannot be parsed.
        if start_dt or end_dt:
            match = re.match(
                r"^\s*(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?)",
                line,
            )
            line_dt = _safe_stage_time(match.group(1)) if match else None
            if line_dt is None:
                continue
            if start_dt and line_dt < start_dt:
                continue
            if end_dt and line_dt > end_dt:
                continue
        result.append(item)
    return result


def _git_run(args, timeout=4):
    if not args or args[0] not in ALLOWED_GIT_ARGS:
        raise MCPDataError("Git operation is not allowlisted")
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=admin_server.ROOT_DIR,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
            env={"PATH": os.environ.get("PATH", ""), "GIT_OPTIONAL_LOCKS": "0"},
        )
    except FileNotFoundError:
        return None, "git is not installed"
    except subprocess.TimeoutExpired:
        return None, "git operation timed out"
    except OSError as error:
        return None, f"git operation failed ({type(error).__name__})"
    output = result.stdout if result.returncode == 0 else result.stderr
    return output[:MAX_GIT_OUTPUT_BYTES], None


def _allowed_git_paths():
    return sorted(
        path for path in ALLOWED_SOURCE_PATHS
        if isinstance(path, str)
        and not path.startswith(".")
        and ".." not in Path(path).parts
    )


def _git_status_rows(raw_status):
    allowed = set(_allowed_git_paths())
    rows = []
    for line in raw_status.splitlines():
        if len(line) < 4:
            continue
        status = line[:2].strip()
        path = line[3:].strip().strip('"')
        if " -> " in path:
            old_path, new_path = path.split(" -> ", 1)
            paths = {old_path.strip('"'), new_path.strip('"')}
            if not paths <= allowed:
                continue
        elif path not in allowed:
            continue
        rows.append({
            "status": status or "modified",
            "path": redact_text(path),
        })
    return rows
