"""Cross-artifact integrity validation and manifest generation for GeoPulse runs."""

from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path

from pipeline.run_context import (
    ANALYSIS_ARTIFACTS,
    ARTIFACT_BY_FILENAME,
    MANIFEST_SCHEMA_VERSION,
    OPTIONAL_DOWNSTREAM_ARTIFACTS,
    utc_now,
    validate_run_id,
)


class ArtifactIntegrityError(ValueError):
    """Raised when a run's JSON artifacts fail cross-file integrity checks."""

    def __init__(self, errors):
        self.errors = list(errors)
        joined = "; ".join(self.errors)
        super().__init__(f"Artifact integrity check failed ({len(self.errors)}): {joined}")


def article_id_of(article):
    if not isinstance(article, dict):
        return ""
    return str(article.get("uuid") or article.get("original_url") or "").strip()


def count_records(filename, payload):
    if isinstance(payload, list):
        return len(payload)
    if isinstance(payload, dict):
        for key in ("relationships", "comparisons"):
            if isinstance(payload.get(key), list):
                return len(payload[key])
        if filename == "review_decisions.json":
            if isinstance(payload.get("decisions"), list):
                return len(payload["decisions"])
            total = payload.get("total_review_articles")
            if isinstance(total, int):
                return total
        for key in ("events", "items", "records", "locations", "stocks"):
            if isinstance(payload.get(key), list):
                return len(payload[key])
    return 0


def _load_json_inside(run_dir, filename, errors):
    root = Path(run_dir).resolve()
    path = root / filename
    if path.is_symlink():
        errors.append(f"{filename}: symlink is not allowed inside a run directory")
        return None
    if not path.is_file():
        errors.append(f"{filename}: required artifact is missing")
        return None
    try:
        resolved = path.resolve(strict=True)
        if resolved.parent != root:
            errors.append(f"{filename}: path escapes run directory")
            return None
        return json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        errors.append(f"{filename}: invalid JSON ({error})")
        return None


def _check_embedded_run_ids(filename, payload, expected_run_id, errors, *, require_top_level=False):
    if isinstance(payload, dict):
        top_run_id = payload.get("run_id")
        if top_run_id is None:
            if require_top_level:
                errors.append(f"{filename}: missing run_id (expected {expected_run_id})")
        elif top_run_id != expected_run_id:
            errors.append(
                f"{filename}: run_id mismatch ({top_run_id!r} != {expected_run_id!r})"
            )
        stats = payload.get("statistics")
        if isinstance(stats, dict):
            stats_run_id = stats.get("run_id")
            if stats_run_id is not None and stats_run_id != expected_run_id:
                errors.append(
                    f"{filename}: statistics.run_id mismatch "
                    f"({stats_run_id!r} != {expected_run_id!r})"
                )
    elif isinstance(payload, list):
        for index, item in enumerate(payload):
            if isinstance(item, dict) and "run_id" in item and item["run_id"] != expected_run_id:
                errors.append(
                    f"{filename}[{index}]: run_id mismatch "
                    f"({item['run_id']!r} != {expected_run_id!r})"
                )


def _extract_article_ids(filename, items, errors):
    seen = set()
    duplicates = set()
    missing = 0
    for item in items:
        aid = article_id_of(item)
        if not aid:
            missing += 1
            continue
        if aid in seen:
            duplicates.add(aid)
        seen.add(aid)
    if missing:
        errors.append(f"{filename}: {missing} article(s) missing uuid/original_url")
    if duplicates:
        errors.append(
            f"{filename}: {len(duplicates)} duplicate article ID(s) detected"
        )
    return seen


def _extract_event_ids(filename, events, errors):
    seen = set()
    duplicates = set()
    missing = 0
    for event in events:
        if not isinstance(event, dict):
            missing += 1
            continue
        eid = str(event.get("event_id") or "").strip()
        if not eid:
            missing += 1
            continue
        if eid in seen:
            duplicates.add(eid)
        seen.add(eid)
    if missing:
        errors.append(f"{filename}: {missing} event(s) missing event_id")
    if duplicates:
        errors.append(
            f"{filename}: {len(duplicates)} duplicate event_id(s) detected"
        )
    return seen


def _validate_map_display_events(payload, records, errors):
    filename = "map_display_events.json"
    if not isinstance(records, list):
        errors.append(f"{filename}: missing events list")
        return

    allowed_statuses = {
        "generated",
        "cached",
        "failed",
        "disabled",
        "skipped_call_limit",
    }
    seen = set()
    status_counts = {status: 0 for status in allowed_statuses}
    for index, row in enumerate(records):
        if not isinstance(row, dict):
            errors.append(f"{filename}.events[{index}]: expected object")
            continue
        event_id = str(row.get("event_id") or "").strip()
        if not event_id:
            errors.append(f"{filename}.events[{index}]: missing event_id")
        elif event_id in seen:
            errors.append(f"{filename}: duplicate event_id {event_id!r}")
        seen.add(event_id)

        status = row.get("status")
        if not isinstance(status, str) or status not in allowed_statuses:
            errors.append(f"{filename}.events[{index}]: invalid status")
        else:
            status_counts[status] += 1

        location = row.get("location")
        if not isinstance(location, dict):
            errors.append(f"{filename}.events[{index}]: missing location")
        else:
            latitude = location.get("latitude")
            longitude = location.get("longitude")
            if (
                type(latitude) not in (int, float)
                or not -90 <= latitude <= 90
                or type(longitude) not in (int, float)
                or not -180 <= longitude <= 180
            ):
                errors.append(f"{filename}.events[{index}]: invalid map coordinates")

        if status in {"generated", "cached"}:
            for field in ("title_ko", "description_ko"):
                value = row.get(field)
                if (
                    not isinstance(value, str)
                    or not value.strip()
                    or not any("\uac00" <= char <= "\ud7a3" for char in value)
                ):
                    errors.append(
                        f"{filename}.events[{index}]: invalid Korean {field}"
                    )

    statistics = payload.get("statistics") if isinstance(payload, dict) else None
    if not isinstance(statistics, dict):
        errors.append(f"{filename}: missing statistics")
        return
    if statistics.get("map_eligible_events") != len(records):
        errors.append(f"{filename}: map-eligible count does not match events")
    if sum(status_counts.values()) != len(records):
        errors.append(f"{filename}: event statuses do not cover every event")
    for status, count in status_counts.items():
        if statistics.get(status if status != "cached" else "cache_hits") != count:
            errors.append(f"{filename}: statistics mismatch for {status}")


def _validate_stock_price_history(payload, records, valid_event_ids, errors):
    filename = "stock_price_history.json"
    if not isinstance(payload.get("statistics"), dict):
        errors.append(f"{filename}: missing statistics")
        return
    statistics = payload["statistics"]
    if not isinstance(payload.get("window"), dict) or payload["window"].get("sessions") != 5:
        errors.append(f"{filename}: unsupported price window")
    if payload.get("provider") != "yfinance":
        errors.append(f"{filename}: invalid provider")
    seen = set()
    counts = {}
    allowed_statuses = {
        "success",
        "cached",
        "insufficient_history",
        "no_data",
        "failed",
        "disabled",
        "unverified_listing",
        "invalid_ticker",
        "skipped_limit",
    }
    for index, row in enumerate(records):
        if not isinstance(row, dict):
            errors.append(f"{filename}.stocks[{index}]: expected object")
            continue
        ticker = row.get("yahoo_ticker")
        if not isinstance(ticker, str) or not ticker or ticker in seen:
            errors.append(f"{filename}.stocks[{index}]: invalid or duplicate ticker")
        elif isinstance(ticker, str):
            seen.add(ticker)
        status = row.get("status")
        if status not in allowed_statuses:
            errors.append(f"{filename}.stocks[{index}]: invalid status")
        else:
            counts[status] = counts.get(status, 0) + 1
        event_ids = row.get("event_ids")
        if not isinstance(event_ids, list) or any(
            not isinstance(event_id, str) or event_id not in valid_event_ids
            for event_id in event_ids
        ):
            errors.append(f"{filename}.stocks[{index}]: invalid event references")
        prices = row.get("prices", [])
        if not isinstance(prices, list) or len(prices) > 5:
            errors.append(f"{filename}.stocks[{index}]: invalid prices")
            continue
        market_status = row.get("market_status") if status == "cached" else status
        if market_status == "success" and len(prices) != 5:
            errors.append(f"{filename}.stocks[{index}]: success requires five sessions")
        if market_status == "insufficient_history" and not 1 <= len(prices) < 5:
            errors.append(f"{filename}.stocks[{index}]: invalid partial history")
        if market_status == "no_data" and prices:
            errors.append(f"{filename}.stocks[{index}]: no_data must not contain prices")
        dates = []
        for price in prices:
            if not isinstance(price, dict) or not isinstance(price.get("date"), str):
                errors.append(f"{filename}.stocks[{index}]: malformed price row")
                continue
            close = price.get("close")
            if not isinstance(close, (int, float)) or not math.isfinite(close) or close <= 0:
                errors.append(f"{filename}.stocks[{index}]: invalid close")
            dates.append(price["date"])
        if dates != sorted(set(dates)):
            errors.append(f"{filename}.stocks[{index}]: duplicate or unordered price dates")
    if statistics.get("unique_tickers") != len(records):
        errors.append(f"{filename}: unique ticker count mismatch")
    if statistics.get("status_counts") != counts:
        errors.append(f"{filename}: status count mismatch")


def _validate_optional_downstream(run_dir, expected_run_id, valid_event_ids, errors):
    root = Path(run_dir).resolve()
    for entry in OPTIONAL_DOWNSTREAM_ARTIFACTS:
        filename = entry["filename"]
        path = root / filename
        if not path.exists() and not path.is_symlink():
            continue
        payload = _load_json_inside(root, filename, errors)
        if payload is None:
            continue
        _check_embedded_run_ids(
            filename,
            payload,
            expected_run_id,
            errors,
            require_top_level=isinstance(payload, dict),
        )
        if isinstance(payload, list):
            if filename in {"location_enriched_events.json", "stock_enriched_events.json"}:
                downstream_ids = _extract_event_ids(filename, payload, errors)
                if len(payload) != len(valid_event_ids) or downstream_ids != valid_event_ids:
                    errors.append(
                        f"{filename}: event set/count mismatch with clustered_events.json "
                        f"({len(payload)} vs {len(valid_event_ids)})"
                    )
            else:
                for item in payload:
                    if not isinstance(item, dict):
                        continue
                    for key in ("event_id", "event_a_id", "event_b_id"):
                        val = item.get(key)
                        if val is not None and str(val) not in valid_event_ids:
                            errors.append(
                                f"{filename}: references unknown {key}={val!r}"
                            )
        elif isinstance(payload, dict):
            records = None
            for key in ("relationships", "events", "locations", "stocks", "items", "records"):
                if isinstance(payload.get(key), list):
                    records = payload[key]
                    break
            if records is not None:
                if filename == "stock_price_history.json":
                    _validate_stock_price_history(
                        payload, records, valid_event_ids, errors
                    )
                    continue
                if filename == "map_display_events.json":
                    _validate_map_display_events(payload, records, errors)
                if filename in {"event_locations.json", "event_stocks.json"}:
                    ref_ids = {
                        str(item.get("event_id") or "").strip()
                        for item in records
                        if isinstance(item, dict) and item.get("event_id")
                    }
                    unknown = ref_ids - valid_event_ids
                    if unknown:
                        errors.append(
                            f"{filename}: references {len(unknown)} unknown event_id(s)"
                        )
                else:
                    for item in records:
                        if not isinstance(item, dict):
                            continue
                        for key in ("event_id", "event_a_id", "event_b_id"):
                            val = item.get(key)
                            if val is not None and str(val) not in valid_event_ids:
                                errors.append(
                                    f"{filename}: references unknown {key}={val!r}"
                                )


def _validate_analysis(reports, clustered, enriched, final, cluster_audit):
    """Validate the final graph against the decisions and the articles that support it."""
    from analysis import event_relationship_verifier as verifier
    from analysis.stock_extractor import validate_results

    by_id = {event["event_id"]: event for event in enriched}
    contexts = {key: verifier.context(event) for key, event in by_id.items()}
    owners = {}
    for base in clustered:
        eid = base["event_id"]
        event = by_id[eid]
        if any(event.get(key) != value for key, value in base.items()):
            raise ValueError(f"entity_enriched_events.json: inconsistent cluster {eid}")
        articles = event["articles"]
        members = {article_id_of(article) for article in articles}
        owners.update(dict.fromkeys(members, eid))
        if any(not set(entity.get("article_ids", [])) <= members for entity in event["entities"]):
            raise ValueError(f"entity_enriched_events.json: stale entity evidence in {eid}")
        if "representative_url" in base and not any(
            article.get("original_url") == event["representative_url"]
            and article.get("title") == event["title"]
            and article.get("incipit") == event["summary"] for article in articles
        ):
            raise ValueError(f"clustered_events.json: invalid representative article in {eid}")

    reconciliation = reports["cluster_reconciliation_audit"]
    mapping = reconciliation["event_id_map"]
    stats = reconciliation["statistics"]
    if (set(mapping.values()) != set(by_id) or any(mapping.get(k) != k for k in by_id)
            or stats["output_events"] != len(by_id)
            or stats["input_events"] - stats["merges"] != len(by_id)):
        raise ValueError("cluster_reconciliation_audit.json: invalid final event mapping or counts")
    for item in reconciliation["comparisons"]:
        targets = {mapping[key] for key in item["source_cluster_ids"]}
        if targets != set(item["final_event_ids"]) or (item["applied"] and len(targets) != 1):
            raise ValueError("cluster_reconciliation_audit.json: stale merge target")
    for item in reconciliation["pending"]:
        a, b = verifier.ids(item)
        if a == b or a not in by_id or b not in by_id:
            raise ValueError("cluster_reconciliation_audit.json: invalid pending event pair")

    candidates = set()
    for comparison in cluster_audit["comparisons"]:
        a, b = verifier.ids(comparison)
        if (owners[comparison["article_a_id"]] != a or owners[comparison["article_b_id"]] != b):
            raise ValueError("cluster_pair_audit.json: stale article ownership")
        if a != b and comparison["relation"] == "RELATED_EVENT":
            candidates.add(tuple(sorted((a, b))))

    audit = reports["event_relationship_verification_audit"]
    accepted, reviews = [], []
    graph = {eid: set() for eid in by_id}
    for item in audit["comparisons"]:
        a, b = verifier.ids(item["before"])
        if (a, b) not in candidates:
            raise ValueError("event_relationship_verification_audit.json: unknown or duplicate pair")
        candidates.remove((a, b))
        row = item["after"]
        if row is None and item["status"] in ("disabled", "failed"):
            continue
        if item["status"] not in ("verified", "cached") or not verifier.valid(
            row, {"A": contexts[a], "B": contexts[b]}
        ):
            raise ValueError("event_relationship_verification_audit.json: invalid decision or evidence")
        if row["relation"] == "RELATED_EVENT":
            graph[a].add(b)
            graph[b].add(a)
            accepted.append(row)
        elif row["relation"] == "SAME_EVENT":
            reviews.append(row)
    if candidates or audit["statistics"]["verified"] != len(accepted):
        raise ValueError("event_relationship_verification_audit.json: missing candidates or invalid count")
    if cluster_audit["statistics"]["event_relationship_count"] != len(accepted):
        raise ValueError("cluster_pair_audit.json: incorrect final relationship count")
    for name, report, expected in (
        ("event_relationships", final, [verifier.final_relationship(row, by_id) for row in accepted]),
        ("verified_event_relationships", reports["verified_event_relationships"], accepted),
        ("event_merge_review", reports["event_merge_review"], reviews),
    ):
        if (report.get("verification_level") != "event_level"
                or report.get("relationship_count") != len(expected)
                or report.get("relationships") != expected
                or any(row.get("event_level_verified") is not True for row in report["relationships"])):
            raise ValueError(f"{name}.json: unverified or inconsistent relationships")
    if any(event["related_event_ids"] != sorted(graph[eid]) for eid, event in by_id.items()):
        raise ValueError("related_event_ids mismatch with verified event relationships")

    stock_audit = reports["stock_extraction_audit"]
    validate_results(reports["event_stock_relations"], stock_audit, enriched)
    return {
        "reconciliation_merges": stats["merges"],
        "verified_relationships": len(accepted),
        "stock_relations": stock_audit["statistics"]["extracted_stock_relations"],
    }


def verify_manifest_against_disk(run_dir, manifest):
    """Verify manifest.json entries against actual files on disk inside run_dir."""
    errors = []
    root = Path(run_dir).resolve()
    if not isinstance(manifest, dict):
        raise ArtifactIntegrityError(["manifest.json: invalid manifest object"])

    run_id = manifest.get("run_id")
    try:
        validate_run_id(run_id)
    except ValueError as error:
        errors.append(f"manifest.json: {error}")
        raise ArtifactIntegrityError(errors)

    files = manifest.get("files")
    if not isinstance(files, list) or not files:
        errors.append("manifest.json: files list is missing or empty")
        raise ArtifactIntegrityError(errors)

    seen_filenames = set()
    for entry in files:
        if not isinstance(entry, dict):
            errors.append("manifest.json: non-object file entry")
            continue
        filename = entry.get("filename")
        if not isinstance(filename, str) or Path(filename).name != filename:
            errors.append(f"manifest.json: invalid filename {filename!r}")
            continue
        if filename in seen_filenames:
            errors.append(f"manifest.json: duplicate filename {filename}")
            continue
        seen_filenames.add(filename)

        if entry.get("run_id") != run_id:
            errors.append(
                f"manifest.json: {filename} run_id mismatch "
                f"({entry.get('run_id')!r} != {run_id!r})"
            )

        path = root / filename
        if path.is_symlink() or not path.is_file() or path.resolve().parent != root:
            errors.append(f"manifest.json: {filename} is missing from run directory")
            continue

        content = path.read_bytes()
        actual_size = len(content)
        actual_sha = hashlib.sha256(content).hexdigest()
        if entry.get("size_bytes") != actual_size:
            errors.append(
                f"manifest.json: {filename} size mismatch "
                f"(manifest={entry.get('size_bytes')}, actual={actual_size})"
            )
        if entry.get("sha256") != actual_sha:
            errors.append(
                f"manifest.json: {filename} sha256 mismatch"
            )
        try:
            parsed = json.loads(content)
        except (UnicodeDecodeError, json.JSONDecodeError):
            errors.append(f"manifest.json: {filename} is not valid JSON")
            continue
        actual_count = count_records(filename, parsed)
        if entry.get("record_count") != actual_count:
            errors.append(
                f"manifest.json: {filename} record_count mismatch "
                f"(manifest={entry.get('record_count')}, actual={actual_count})"
            )

    for name in ARTIFACT_BY_FILENAME:
        if (root / name).is_file() and name not in seen_filenames:
            errors.append(f"manifest.json: missing artifact entry for {name}")
    if errors:
        raise ArtifactIntegrityError(errors)
    return True


def validate_run_artifacts(run_dir, expected_run_id, *, check_manifest=False, require_analysis=False):
    """Validate all JSON artifacts inside a run directory before publication."""
    validate_run_id(expected_run_id)
    root = Path(run_dir).resolve()
    errors = []

    news = _load_json_inside(root, "news.json", errors)
    passed = _load_json_inside(root, "semantic_filtered_news.json", errors)
    review = _load_json_inside(root, "review_news.json", errors)
    dropped = _load_json_inside(root, "dropped_news.json", errors)
    review_decisions = _load_json_inside(root, "review_decisions.json", errors)
    clustered_events = _load_json_inside(root, "clustered_events.json", errors)
    event_relationships = _load_json_inside(root, "event_relationships.json", errors)
    enriched_events = _load_json_inside(root, "entity_enriched_events.json", errors)
    audit = _load_json_inside(root, "cluster_pair_audit.json", errors)

    # Type checks
    list_artifacts = (
        ("news.json", news),
        ("semantic_filtered_news.json", passed),
        ("review_news.json", review),
        ("dropped_news.json", dropped),
        ("clustered_events.json", clustered_events),
        ("entity_enriched_events.json", enriched_events),
    )
    for filename, payload in list_artifacts:
        if payload is not None and not isinstance(payload, list):
            errors.append(f"{filename}: expected a JSON list")

    dict_artifacts = (
        ("review_decisions.json", review_decisions),
        ("event_relationships.json", event_relationships),
        ("cluster_pair_audit.json", audit),
    )
    for filename, payload in dict_artifacts:
        if payload is not None and not isinstance(payload, dict):
            errors.append(f"{filename}: expected a JSON object")

    if errors:
        raise ArtifactIntegrityError(errors)

    # 1. Run ID consistency across all artifacts
    for filename, payload in list_artifacts:
        _check_embedded_run_ids(filename, payload, expected_run_id, errors)
    for filename, payload in dict_artifacts:
        _check_embedded_run_ids(
            filename,
            payload,
            expected_run_id,
            errors,
            require_top_level=True,
        )

    # 2. Collected article count == PASS + REVIEW + DROP and partition consistency
    if len(news) != len(passed) + len(review) + len(dropped):
        errors.append(
            f"Article count mismatch: news.json={len(news)} != "
            f"passed({len(passed)}) + review({len(review)}) + dropped({len(dropped)})"
        )

    news_ids = _extract_article_ids("news.json", news, errors)
    passed_ids = _extract_article_ids("semantic_filtered_news.json", passed, errors)
    review_ids = _extract_article_ids("review_news.json", review, errors)
    dropped_ids = _extract_article_ids("dropped_news.json", dropped, errors)

    overlap_pr = passed_ids & review_ids
    overlap_pd = passed_ids & dropped_ids
    overlap_rd = review_ids & dropped_ids
    if overlap_pr or overlap_pd or overlap_rd:
        errors.append(
            "Duplicate article IDs across filter buckets: "
            f"passed∩review={len(overlap_pr)}, "
            f"passed∩dropped={len(overlap_pd)}, "
            f"review∩dropped={len(overlap_rd)}"
        )

    partition_ids = passed_ids | review_ids | dropped_ids
    if partition_ids != news_ids:
        missing_from_partition = len(news_ids - partition_ids)
        extra_in_partition = len(partition_ids - news_ids)
        errors.append(
            f"Filter partition article IDs do not match news.json "
            f"(missing={missing_from_partition}, extra={extra_in_partition})"
        )

    # Review decisions consistency
    total_review_reported = review_decisions.get("total_review_articles")
    if total_review_reported != len(review):
        errors.append(
            f"review_decisions.json: total_review_articles={total_review_reported} "
            f"!= review_news.json({len(review)})"
        )
    review_counts = review_decisions.get("counts") or {}
    approved_count = int(review_counts.get("approved", 0))
    rejected_count = int(review_counts.get("rejected", 0))
    pending_count = int(review_counts.get("pending_review", 0))
    if approved_count + rejected_count + pending_count != len(review):
        errors.append(
            f"review_decisions.json: counts sum "
            f"({approved_count}+{rejected_count}+{pending_count}) != {len(review)}"
        )

    approved_review_ids = set()
    decision_rows = review_decisions.get("decisions") or []
    if isinstance(decision_rows, list):
        if len(decision_rows) != len(review):
            errors.append(
                f"review_decisions.json: decisions length ({len(decision_rows)}) "
                f"!= review_news.json ({len(review)})"
            )
        for row in decision_rows:
            if not isinstance(row, dict):
                continue
            aid = str(row.get("article_id") or "").strip()
            if aid and aid not in review_ids:
                errors.append(
                    f"review_decisions.json: decision references unknown review article_id {aid!r}"
                )
            if row.get("decision") == "approved" and aid:
                approved_review_ids.add(aid)

    clustering_input_ids = passed_ids | approved_review_ids
    expected_input_count = len(passed) + approved_count

    # 3. Clustering events: article IDs, duplicates, event IDs
    event_ids = _extract_event_ids("clustered_events.json", clustered_events, errors)
    clustered_article_ids = set()
    duplicate_clustered_articles = set()
    unknown_clustered_articles = set()
    total_clustered_articles = 0

    for event in clustered_events:
        if not isinstance(event, dict):
            continue
        ev_articles = event.get("articles")
        if not isinstance(ev_articles, list):
            errors.append(
                f"clustered_events.json: event {event.get('event_id')!r} missing articles list"
            )
            continue
        declared_count = event.get("article_count")
        if declared_count is not None and declared_count != len(ev_articles):
            errors.append(
                f"clustered_events.json: event {event.get('event_id')!r} "
                f"article_count={declared_count} != len(articles)={len(ev_articles)}"
            )
        total_clustered_articles += len(ev_articles)
        for article in ev_articles:
            aid = article_id_of(article)
            if not aid:
                errors.append(
                    f"clustered_events.json: article in event {event.get('event_id')!r} missing ID"
                )
                continue
            if aid in clustered_article_ids:
                duplicate_clustered_articles.add(aid)
            clustered_article_ids.add(aid)
            if aid not in clustering_input_ids:
                unknown_clustered_articles.add(aid)

    if duplicate_clustered_articles:
        errors.append(
            f"clustered_events.json: {len(duplicate_clustered_articles)} "
            "duplicate article ID(s) across events"
        )
    if unknown_clustered_articles:
        errors.append(
            f"clustered_events.json: {len(unknown_clustered_articles)} "
            "article ID(s) not present in this run's clustering input"
        )
    if total_clustered_articles != expected_input_count or clustered_article_ids != clustering_input_ids:
        errors.append(
            f"clustered_events.json: clustered article count/set mismatch "
            f"(clustered={total_clustered_articles}, expected_input={expected_input_count})"
        )

    # 4. Event reference integrity in clustered_events.json (no dangling/merged event IDs)
    for event in clustered_events:
        if not isinstance(event, dict):
            continue
        eid = str(event.get("event_id") or "")
        for rel_id in event.get("related_event_ids") or []:
            rel_str = str(rel_id)
            if rel_str == eid:
                errors.append(
                    f"clustered_events.json: event {eid!r} self-references in related_event_ids"
                )
            elif rel_str not in event_ids:
                errors.append(
                    f"clustered_events.json: event {eid!r} references missing/merged event_id {rel_str!r}"
                )

    # 5. Entity-enriched events consistency with clustered_events
    enriched_ids = _extract_event_ids("entity_enriched_events.json", enriched_events, errors)
    if len(enriched_events) != len(clustered_events) or enriched_ids != event_ids:
        errors.append(
            f"entity_enriched_events.json: event count/IDs mismatch with clustered_events.json "
            f"({len(enriched_events)} vs {len(clustered_events)})"
        )
    for event in enriched_events:
        if not isinstance(event, dict):
            continue
        eid = str(event.get("event_id") or "")
        for rel_id in event.get("related_event_ids") or []:
            if str(rel_id) not in event_ids:
                errors.append(
                    f"entity_enriched_events.json: event {eid!r} references missing event_id {rel_id!r}"
                )

    # 6. Event relationships consistency (no references to deleted/merged event IDs)
    relationships = event_relationships.get("relationships")
    if not isinstance(relationships, list):
        errors.append("event_relationships.json: missing relationships list")
        relationships = []
    else:
        declared_rel_count = event_relationships.get("relationship_count")
        if declared_rel_count is not None and declared_rel_count != len(relationships):
            errors.append(
                f"event_relationships.json: relationship_count={declared_rel_count} "
                f"!= len(relationships)={len(relationships)}"
            )
        for idx, rel in enumerate(relationships):
            if not isinstance(rel, dict):
                errors.append(f"event_relationships.json[{idx}]: non-object record")
                continue
            ea = str(rel.get("event_a_id") or "")
            eb = str(rel.get("event_b_id") or "")
            if ea not in event_ids:
                errors.append(
                    f"event_relationships.json[{idx}]: references missing/merged event_a_id {ea!r}"
                )
            if eb not in event_ids:
                errors.append(
                    f"event_relationships.json[{idx}]: references missing/merged event_b_id {eb!r}"
                )
            if ea and ea == eb:
                errors.append(
                    f"event_relationships.json[{idx}]: self-referential relationship {ea!r}"
                )
            for sup in rel.get("supporting_articles") or []:
                if isinstance(sup, dict):
                    sup_id = str(sup.get("uuid") or "").strip()
                    if sup_id and sup_id not in clustering_input_ids:
                        errors.append(
                            f"event_relationships.json[{idx}]: supporting article {sup_id!r} "
                            "not in run's clustering input"
                        )

    # 7. Cluster pair audit consistency
    statistics = audit.get("statistics")
    comparisons = audit.get("comparisons")
    if not isinstance(statistics, dict):
        errors.append("cluster_pair_audit.json: missing statistics object")
        statistics = {}
    if not isinstance(comparisons, list):
        errors.append("cluster_pair_audit.json: missing comparisons list")
        comparisons = []

    if statistics.get("input_articles") != expected_input_count:
        errors.append(
            f"cluster_pair_audit.json: statistics.input_articles={statistics.get('input_articles')} "
            f"!= expected clustering input ({expected_input_count})"
        )
    if statistics.get("output_events") != len(clustered_events):
        errors.append(
            f"cluster_pair_audit.json: statistics.output_events={statistics.get('output_events')} "
            f"!= clustered_events.json ({len(clustered_events)})"
        )
    for idx, comp in enumerate(comparisons):
        if not isinstance(comp, dict):
            continue
        for key in ("event_a_id", "event_b_id"):
            val = comp.get(key)
            if val is not None and str(val) not in event_ids:
                errors.append(
                    f"cluster_pair_audit.json: comparisons[{idx}] references missing/merged {key}={val!r}"
                )
        for key in ("article_a_id", "article_b_id"):
            val = comp.get(key)
            if val is not None and str(val) not in clustering_input_ids:
                errors.append(
                    f"cluster_pair_audit.json: comparisons[{idx}] references unknown {key}={val!r}"
                )

    # Legacy snapshots predate event-level verification. All new runs require the full set.
    analysis_summary = {}
    if require_analysis or event_relationships.get("schema_version") == 2 or any(
        (root / entry["filename"]).exists() for entry in ANALYSIS_ARTIFACTS
    ):
        reports = {}
        for entry in ANALYSIS_ARTIFACTS:
            name = entry["filename"]
            payload = _load_json_inside(root, name, errors)
            expected_type = list if entry["id"] == "event_stock_relations" else dict
            if not isinstance(payload, expected_type):
                errors.append(f"{name}: expected {expected_type.__name__}")
                continue
            _check_embedded_run_ids(name, payload, expected_run_id, errors, require_top_level=True)
            reports[entry["id"]] = payload
        if not errors:
            try:
                analysis_summary = _validate_analysis(
                    reports, clustered_events, enriched_events, event_relationships, audit
                )
            except (ValueError, KeyError, TypeError, AttributeError) as error:
                errors.append(f"Analysis integrity: {error}")

    # 8. Optional downstream artifacts (location / stock / relationship verification)
    _validate_optional_downstream(root, expected_run_id, event_ids, errors)

    if errors:
        raise ArtifactIntegrityError(errors)

    # 9. Optional manifest verification
    if check_manifest:
        manifest_path = root / "manifest.json"
        if not manifest_path.is_file() or manifest_path.is_symlink():
            raise ArtifactIntegrityError(["manifest.json: missing from published run directory"])
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest.get("run_id") != expected_run_id:
            raise ArtifactIntegrityError(["manifest.json: run_id mismatch"])
        verify_manifest_against_disk(root, manifest)

    return {
        "run_id": expected_run_id,
        "articles": len(news),
        "passed": len(passed),
        "review": len(review),
        "dropped": len(dropped),
        "approved_review": approved_count,
        "clustering_input": expected_input_count,
        "events": len(clustered_events),
        "enriched_events": len(enriched_events),
        "relationships": len(relationships),
        "audit_comparisons": len(comparisons),
        **analysis_summary,
    }


def build_run_manifest(run_dir, run_id, summary=None, created_at=None):
    """Build manifest.json strictly from the actual artifact files in run_dir."""
    validate_run_id(run_id)
    root = Path(run_dir).resolve()
    stamp = created_at or utc_now()
    files = []

    for entry in ARTIFACT_BY_FILENAME.values():
        filename = entry["filename"]
        path = root / filename
        if not path.is_file() or path.is_symlink():
            continue
        if path.resolve().parent != root:
            continue
        content = path.read_bytes()
        parsed = json.loads(content)
        modified_at = datetime.fromtimestamp(
            path.stat().st_mtime,
            timezone.utc,
        ).isoformat(timespec="seconds")
        files.append({
            "id": entry["id"],
            "filename": filename,
            "label": entry["label"],
            "run_id": run_id,
            "sha256": hashlib.sha256(content).hexdigest(),
            "size_bytes": len(content),
            "record_count": count_records(filename, parsed),
            "schema_version": (parsed.get("schema_version", 1) if isinstance(parsed, dict)
                               else entry.get("schema_version", 1)),
            "created_at": stamp,
            "modified_at": modified_at,
        })

    if not files:
        raise FileNotFoundError(f"No artifacts found in run directory: {root}")

    return {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "run_id": run_id,
        "snapshot_id": run_id,
        "created_at": stamp,
        "integrity_verified": True,
        "summary": summary or {},
        "files": files,
    }
