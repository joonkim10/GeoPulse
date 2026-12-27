"""Calibrate event retrieval on historical audits and diagnose the old holdout.

Only a separate reviewed pair file (--independent-eval) can qualify a policy
for deployment. The candidate gate never authorizes an event merge.
"""

import argparse
import json
import math
import os
import random
import tempfile
import time
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np

from preprocessing import event_cluster as ec
from preprocessing import local_model_runtime as runtime


CONSERVATIVE_TRAINING_RECALL = 1.0
MINIMUM_CANDIDATE_RECALL = 0.95
CANDIDATE_RECALL_TARGETS = (MINIMUM_CANDIDATE_RECALL, 0.97, 0.99, CONSERVATIVE_TRAINING_RECALL)
CANDIDATE_TASKS = ("event_title", "event_article")
QWEN_EMBEDDING_MODEL = "Qwen/Qwen3-Embedding-8B"


def _jsonable(value):
    if isinstance(value, np.ndarray):
        return _jsonable(value.tolist())
    if isinstance(value, np.generic):
        return _jsonable(value.item())
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {
            str(_jsonable(key)): _jsonable(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return value


def _write_json_atomic(path, payload):
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name + ".tmp")
    temporary.write_text(
        json.dumps(_jsonable(payload), indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    temporary.replace(destination)


def install_validated_thresholds(source_path, destination=None):
    """Revalidate a completed independent-recall report and install thresholds only."""
    from preprocessing import qwen_embedding

    source = Path(source_path)
    destination = Path(destination or (
        runtime.MODEL_CACHE_DIR / "event_similarity_calibration.json"
    ))
    if source.resolve() == destination.resolve():
        raise ValueError("The validated report cannot also be the calibration destination")
    try:
        report = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Cannot read validated threshold report: {exc}") from exc
    if not isinstance(report, dict) or report.get("status") != "completed":
        raise ValueError("Threshold source must be a completed benchmark report")

    overall = (report.get("candidate_threshold_summary") or {}).get("overall")
    independent = report.get("independent_evaluation")
    minimum_recall = report.get("minimum_candidate_recall")
    if not isinstance(overall, dict) or overall.get("status") != "success":
        raise ValueError("Overall candidate threshold policy is not successful")
    if overall.get("deployment_ready") is not True:
        raise ValueError("Candidate threshold policy is not deployment-ready")
    if overall.get("deployment_evaluation") != "independent_evaluation":
        raise ValueError("Deployment gate must use independent evaluation")
    if overall.get("training_recall_target") != CONSERVATIVE_TRAINING_RECALL:
        raise ValueError("Report does not use the required full-fit recall target")
    if type(minimum_recall) not in (float, int) or minimum_recall != MINIMUM_CANDIDATE_RECALL:
        raise ValueError("Report minimum recall does not match the active deployment policy")

    def recall_count_met(metrics, floor):
        if not isinstance(metrics, dict):
            return False
        positive_count = metrics.get("positive_count")
        true_positive_count = metrics.get("true_positive_count")
        return (
            type(positive_count) is int and positive_count > 0
            and type(true_positive_count) is int
            and 0 <= true_positive_count <= positive_count
            and true_positive_count / positive_count >= floor
        )

    if not recall_count_met(overall.get("combined_union_fit"), CONSERVATIVE_TRAINING_RECALL):
        raise ValueError("Fit OR recall does not meet the required training target")
    if not recall_count_met(overall.get("combined_union_calibration"), minimum_recall):
        raise ValueError("Calibration OR recall is below the deployment minimum")
    if not isinstance(independent, dict) or independent.get("status") != "passed":
        raise ValueError("Independent evaluation did not pass")
    union = independent.get("union_or")
    if not isinstance(union, dict) or not recall_count_met(union, minimum_recall):
        raise ValueError("Independent evaluation is missing OR recall metrics")
    if overall.get("combined_union_independent") != union:
        raise ValueError("Overall and independent OR metrics do not match")

    if qwen_embedding.configured_model_id() != QWEN_EMBEDDING_MODEL:
        raise ValueError("Configured embedding model is not the deployment Qwen model")
    active_model = qwen_embedding.peek_model()
    if active_model is not None and qwen_embedding._MODEL_ID != QWEN_EMBEDDING_MODEL:
        raise ValueError("A different embedding model is currently loaded")

    records = report.get("candidate_thresholds")
    selected = overall.get("selected_thresholds")
    if not isinstance(records, dict) or not isinstance(selected, dict):
        raise ValueError("Report is missing per-task candidate thresholds")
    models = {}
    for task in CANDIDATE_TASKS:
        record = records.get(task)
        if not isinstance(record, dict) or record.get("status") != "success":
            raise ValueError(f"{task} threshold is not successful")
        if record.get("deployment_ready") is not True:
            raise ValueError(f"{task} threshold is not deployment-ready")
        if record.get("minimum_recall") != minimum_recall:
            raise ValueError(f"{task} threshold has a different recall policy")
        threshold = record.get("candidate_threshold")
        if (
            type(threshold) not in (int, float)
            or not math.isfinite(threshold)
            or not 0 <= threshold <= 1
            or type(selected.get(task)) not in (int, float)
            or not math.isclose(threshold, selected[task], rel_tol=0, abs_tol=1e-12)
        ):
            raise ValueError(f"{task} candidate threshold is invalid or inconsistent")
        expected_identity = qwen_embedding.model_identity(task, require_cuda=True)
        if record.get("identity") != expected_identity:
            raise ValueError(f"{task} model identity differs from the active configuration")
        models[task] = {
            "identity": expected_identity,
            "candidate_threshold": float(threshold),
            "deployment_ready": True,
        }

    # Keep a minimal production artifact. The source report remains untouched.
    payload = {"schema_version": 2, "models": models}
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(payload, indent=2, ensure_ascii=False))
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_name, destination)
        directory_fd = os.open(destination.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except Exception:
        try:
            os.unlink(temporary_name)
        except OSError:
            pass
        raise
    return {"status": "written", "destination": str(destination), "models": models}


def _log_model_status(model, status, **details):
    event = {"model": model, "status": status, **details}
    print(
        "[MODEL BENCHMARK] "
        + json.dumps(_jsonable(event), ensure_ascii=False),
        flush=True,
    )


def _article_fields(field, title, article, article_id):
    lead = str(article.get("incipit") or article.get("body") or "").strip()
    details = {
        "title": title,
        "body": str(article.get("body") or "").strip(),
        "incipit": lead,
        "published_at": article.get("published_at"),
    }
    return {
        field: title,
        # Match the production text exactly, including trailing punctuation
        # that is part of the embedding cache key.
        field + "_text": ec.article_text(details),
        field + "_id": article_id,
        field + "_key": _article_group_key(title),
        field + "_details": details,
    }


def load_rows(path, limit=None):
    """Load event labels together with the title and lead used by production."""
    rows = []
    for audit in sorted(Path(path).glob("*/cluster_pair_audit.json")):
        try:
            payload = json.loads(audit.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        news_path = audit.parent / "news.json"
        try:
            news = json.loads(news_path.read_text(encoding="utf-8")) if news_path.exists() else []
        except (OSError, json.JSONDecodeError):
            news = []
        articles = {
            str(item.get("uuid") or item.get("id") or item.get("article_id")): item
            for item in news
            if isinstance(item, dict)
            and (item.get("uuid") or item.get("id") or item.get("article_id"))
        }
        run_mtime_ns = audit.stat().st_mtime_ns
        for item in payload.get("comparisons", []):
            if item.get("relation") not in {"SAME_EVENT", "RELATED_EVENT", "DIFFERENT_EVENT"}:
                continue
            a, b = item.get("article_a"), item.get("article_b")
            if not isinstance(a, str) or not isinstance(b, str) or not a or not b:
                continue
            a_id = str(item.get("article_a_id") or "")
            b_id = str(item.get("article_b_id") or "")
            article_a = articles.get(a_id, {})
            article_b = articles.get(b_id, {})
            title_a = str(article_a.get("title") or a).strip()
            title_b = str(article_b.get("title") or b).strip()
            rows.append({
                **_article_fields("article_a", title_a, article_a, a_id),
                **_article_fields("article_b", title_b, article_b, b_id),
                "relation": item["relation"],
                "reason": item.get("reason"),
                "same_event": item["relation"] == "SAME_EVENT",
                "run_id": audit.parent.name,
                "run_mtime_ns": run_mtime_ns,
            })
            if limit and len(rows) >= limit:
                return rows
    return rows


def _article_group_key(title):
    return " ".join(str(title or "").casefold().split())


def _pair_key(row):
    return tuple(sorted((
        row.get("article_a_key") or _article_group_key(row.get("article_a")),
        row.get("article_b_key") or _article_group_key(row.get("article_b")),
    )))


def load_independent_rows(path, history):
    """Read a complete reviewed set without sampling, relabeling or silent drops."""
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    items = payload.get("pairs") if isinstance(payload, dict) else payload
    if not isinstance(items, list) or not items:
        raise ValueError("Independent evaluation requires a non-empty JSON array of pairs")

    historical_titles = {title for row in history for title in _pair_key(row)}
    historical_ids = {
        str(row[field]) for row in history
        for field in ("article_a_id", "article_b_id") if row.get(field)
    }
    seen = set()
    seen_ids = set()
    rows = []
    for index, item in enumerate(items, 1):
        prefix = f"Independent evaluation pair {index}"
        if not isinstance(item, dict) or not isinstance(item.get("same_event"), bool):
            raise ValueError(f"{prefix} needs a boolean same_event label")
        same = item["same_event"]
        relation = item.get("relation", "SAME_EVENT" if same else "DIFFERENT_EVENT")
        if relation not in ("SAME_EVENT", "RELATED_EVENT", "DIFFERENT_EVENT") or (
            (relation == "SAME_EVENT") != same
        ):
            raise ValueError(f"{prefix} has inconsistent relation and same_event")
        row = {"same_event": same, "relation": relation, "reason": item.get("reason")}
        for field in ("article_a", "article_b"):
            article = item.get(field)
            if isinstance(article, str):
                article = {"title": article, "incipit": item.get(field + "_lead")}
            if not isinstance(article, dict) or not isinstance(article.get("title"), str):
                raise ValueError(f"{prefix} needs a title for {field}")
            title = article["title"].strip()
            if not title:
                raise ValueError(f"{prefix} has an empty title for {field}")
            article_id = str(
                article.get("uuid") or article.get("id") or article.get("article_id")
                or item.get(field + "_id") or ""
            ).strip()
            if _article_group_key(title) in historical_titles or article_id in historical_ids:
                raise ValueError(f"{prefix} overlaps a historical article")
            row.update(_article_fields(field, title, article, article_id))
        key = _pair_key(row)
        ids = tuple(sorted((row["article_a_id"], row["article_b_id"])))
        if key[0] == key[1] or (all(ids) and ids[0] == ids[1]):
            raise ValueError(f"{prefix} compares an article to itself")
        if key in seen or (all(ids) and ids in seen_ids):
            raise ValueError(f"{prefix} duplicates a pair in the independent set")
        seen.add(key)
        if all(ids):
            seen_ids.add(ids)
        rows.append(row)
    if not any(row["same_event"] for row in rows):
        raise ValueError("Independent evaluation needs a positive pair to measure recall")
    return rows


def _find(parent, item):
    parent.setdefault(item, item)
    if parent[item] != item:
        parent[item] = _find(parent, parent[item])
    return parent[item]


def _union(parent, left, right):
    left_root = _find(parent, left)
    right_root = _find(parent, right)
    if left_root != right_root:
        parent[right_root] = left_root


def latest_run_id(rows):
    """Choose the newest audit run, with a stable name tie break."""
    latest = {}
    for row in rows:
        run_id = row.get("run_id")
        if run_id:
            latest[run_id] = max(latest.get(run_id, 0), row.get("run_mtime_ns", 0))
    if not latest:
        return None
    return max(latest, key=lambda key: (latest[key], key))


def independent_run_split(rows, holdout_run=None):
    """Hold out one complete audit run and remove overlapping event groups from train."""
    if not rows or not any(row.get("run_id") for row in rows):
        raise ValueError("An independent run split requires audit rows with run_id")
    holdout_run = holdout_run or latest_run_id(rows)
    if holdout_run not in {row.get("run_id") for row in rows}:
        raise ValueError(f"Holdout run {holdout_run!r} is not present in the audit data")

    labels_by_pair = defaultdict(set)
    for row in rows:
        labels_by_pair[_pair_key(row)].add(bool(row["same_event"]))
    conflicting = {key for key, labels in labels_by_pair.items() if len(labels) > 1}
    parent = {}
    for row in rows:
        if _pair_key(row) in conflicting or not row["same_event"]:
            continue
        _union(parent, row["article_a_key"], row["article_b_key"])

    holdout_by_pair = {}
    for row in rows:
        key = _pair_key(row)
        if row.get("run_id") == holdout_run and key not in conflicting:
            if _find(parent, row["article_a_key"]) == _find(parent, row["article_b_key"]):
                if not row["same_event"]:
                    continue
            holdout_by_pair.setdefault(key, row)
    holdout = list(holdout_by_pair.values())
    if not holdout:
        raise ValueError("Independent holdout run has no unambiguous labeled pairs")
    holdout_groups = {
        _find(parent, article_key)
        for row in holdout
        for article_key in (row["article_a_key"], row["article_b_key"])
    }
    holdout_pairs = set(holdout_by_pair)

    train_by_pair = {}
    overlap_excluded = 0
    train_inconsistent_excluded = 0
    for row in rows:
        key = _pair_key(row)
        if row.get("run_id") == holdout_run or key in conflicting or key in holdout_pairs:
            continue
        group_a = _find(parent, row["article_a_key"])
        group_b = _find(parent, row["article_b_key"])
        if group_a == group_b and not row["same_event"]:
            train_inconsistent_excluded += 1
            continue
        if group_a in holdout_groups or group_b in holdout_groups:
            overlap_excluded += 1
            continue
        previous = train_by_pair.get(key)
        if previous is None or row.get("run_mtime_ns", 0) > previous.get("run_mtime_ns", 0):
            train_by_pair[key] = row
    train = list(train_by_pair.values())
    if not train:
        raise ValueError("No training rows remain after removing holdout event overlap")

    def relation_counts(items):
        return dict(Counter(row["relation"] for row in items))

    metadata = {
        "strategy": "latest_audit_run_holdout_with_event_group_exclusion",
        "holdout_run": holdout_run,
        "train_pairs_before_sampling": len(train),
        "holdout_pairs_before_sampling": len(holdout),
        "train_relation_counts": relation_counts(train),
        "holdout_relation_counts": relation_counts(holdout),
        "overlapping_training_pairs_excluded": overlap_excluded,
        "same_component_negative_pairs_excluded": train_inconsistent_excluded,
        "ambiguous_pair_labels_excluded": len(conflicting),
        "holdout_event_components": len(holdout_groups),
        "article_group_key": "normalized exact title, joined by SAME_EVENT audit edges",
        "selection_bias_warning": (
            "The holdout run is separate from threshold calibration and event-group disjoint, "
            "but its pairs were still selected by the historical candidate-retrieval pipeline."
        ),
    }
    return train, holdout, metadata


def _sample_training_rows(rows, limit, seed):
    if len(rows) <= limit:
        return list(rows)
    positives = [row for row in rows if row["same_event"]]
    negatives = [row for row in rows if not row["same_event"]]
    rng = random.Random(seed)
    selected = list(positives[:limit]) if len(positives) >= limit else list(positives)
    remaining = max(0, limit - len(selected))
    rng.shuffle(negatives)
    selected.extend(negatives[:remaining])
    rng.shuffle(selected)
    return selected


def _sample_holdout_rows(rows, limit, seed):
    if len(rows) <= limit:
        return list(rows)
    same = [row for row in rows if row["relation"] == "SAME_EVENT"]
    related = [row for row in rows if row["relation"] == "RELATED_EVENT"]
    different = [row for row in rows if row["relation"] == "DIFFERENT_EVENT"]
    rng = random.Random(seed)
    selected = list(same)
    if len(selected) + len(related) <= limit:
        selected.extend(related)
        room = limit - len(selected)
        rng.shuffle(different)
        selected.extend(different[:room])
    else:
        mandatory = max(0, limit - len(same))
        rng.shuffle(related)
        selected.extend(related[:mandatory])
    rng.shuffle(selected)
    return selected


def _sampling_weights(sample, population):
    population_counts = Counter(row["relation"] for row in population)
    sample_counts = Counter(row["relation"] for row in sample)
    return [
        population_counts[row["relation"]] / max(1, sample_counts[row["relation"]])
        for row in sample
    ]


def scores(y_true, y_pred, sample_weight=None):
    weights = sample_weight or [1.0] * len(y_true)
    if len(weights) != len(y_true):
        raise ValueError("sample_weight must match the number of labels")
    tp = sum(weight for a, b, weight in zip(y_true, y_pred, weights) if a and b)
    fp = sum(weight for a, b, weight in zip(y_true, y_pred, weights) if not a and b)
    fn = sum(weight for a, b, weight in zip(y_true, y_pred, weights) if a and not b)
    tn = sum(weight for a, b, weight in zip(y_true, y_pred, weights) if not a and not b)
    precision = tp / max(1, tp + fp)
    recall = tp / max(1, tp + fn)
    accuracy = (tp + tn) / max(1, tp + fp + fn + tn)
    f1 = 2 * precision * recall / max(1e-12, precision + recall)
    return {
        "accuracy": float(round(accuracy, 4)),
        "precision": float(round(precision, 4)),
        "recall": float(round(recall, 4)),
        "f1": float(round(f1, 4)),
        "count": len(y_true),
    }


def confusion_matrix(y_true, y_pred):
    return {
        "true_positive": sum(a and b for a, b in zip(y_true, y_pred)),
        "false_positive": sum((not a) and b for a, b in zip(y_true, y_pred)),
        "false_negative": sum(a and (not b) for a, b in zip(y_true, y_pred)),
        "true_negative": sum((not a) and (not b) for a, b in zip(y_true, y_pred)),
    }


def _wilson_interval(successes, total, z=1.959963984540054):
    """95% Wilson interval for the observed positive-pair recall."""
    if total <= 0:
        return None
    rate = successes / total
    denominator = 1 + z * z / total
    center = (rate + z * z / (2 * total)) / denominator
    half_width = (
        z
        * np.sqrt(rate * (1 - rate) / total + z * z / (4 * total * total))
        / denominator
    )
    return [float(round(max(0.0, center - half_width), 4)),
            float(round(min(1.0, center + half_width), 4))]


def calibrate_threshold(y_true, similarities, minimum_precision=0.9):
    candidates = np.arange(0.45, 0.951, 0.005)
    valid = []
    for threshold in candidates:
        result = scores(y_true, similarities >= threshold)
        if result["precision"] >= minimum_precision:
            valid.append((result["f1"], result["recall"], float(threshold), result))
    if not valid:
        return None, None
    _, _, threshold, metrics = max(valid, key=lambda item: item[:3])
    return threshold, metrics


def calibrate_candidate_threshold(
    y_true,
    similarities,
    minimum_recall=CONSERVATIVE_TRAINING_RECALL,
    sample_weight=None,
):
    """Use the inclusive positive minimum for strict recall, retain legacy comparisons."""
    similarities = np.asarray(similarities, dtype=np.float64)
    if minimum_recall == CONSERVATIVE_TRAINING_RECALL:
        positives = similarities[np.asarray(y_true, dtype=bool)]
        if not positives.size or not np.isfinite(positives).all():
            return None, None
        # A rounded 1.0000 can still hide a miss on a large training set.
        threshold = float(positives.min())
        return threshold, scores(y_true, similarities >= threshold, sample_weight)
    candidates = []
    for threshold in np.unique(similarities):
        result = scores(
            y_true,
            similarities >= threshold,
            sample_weight=sample_weight,
        )
        if result["recall"] >= minimum_recall:
            candidates.append(
                (
                    result["f1"],
                    result["precision"],
                    float(threshold),
                    result["recall"],
                    result,
                )
            )
    if not candidates:
        return None, None
    _, _, threshold, _, metrics = max(
        candidates,
        key=lambda item: (item[0], item[1], item[2]),
    )
    return threshold, metrics


def _similarity_distribution(labels, similarities):
    values = np.asarray(similarities, dtype=np.float64)
    labels = np.asarray(labels, dtype=bool)
    result = {"count": int(values.size)}
    for label, name in ((True, "positive"), (False, "negative")):
        selected = values[labels == label]
        result[name] = {
            "count": int(selected.size),
            "min": float(np.min(selected)) if selected.size else None,
            "p05": float(np.quantile(selected, 0.05)) if selected.size else None,
            "p25": float(np.quantile(selected, 0.25)) if selected.size else None,
            "median": float(np.median(selected)) if selected.size else None,
            "p75": float(np.quantile(selected, 0.75)) if selected.size else None,
            "p95": float(np.quantile(selected, 0.95)) if selected.size else None,
            "max": float(np.max(selected)) if selected.size else None,
        }
    return result


def _candidate_threshold_report(
    train_labels,
    train_similarities,
    holdout_labels,
    holdout_similarities,
    minimum_recall,
    train_weights=None,
    holdout_weights=None,
    train_rows=None,
    holdout_rows=None,
):
    """Single-signal diagnostics. Only the independently evaluated OR can deploy."""
    train_similarities = np.asarray(train_similarities, dtype=np.float64)
    holdout_similarities = np.asarray(holdout_similarities, dtype=np.float64)
    selected_threshold, _ = calibrate_candidate_threshold(
        train_labels,
        train_similarities,
        minimum_recall=minimum_recall,
        sample_weight=train_weights,
    )
    sweep = []
    selected = None
    for threshold in np.unique(train_similarities)[::-1]:
        train_metrics = scores(
            train_labels,
            train_similarities >= threshold,
            sample_weight=train_weights,
        )
        holdout_metrics = scores(
            holdout_labels,
            holdout_similarities >= threshold,
            sample_weight=holdout_weights,
        )
        training_recall_met = (
            selected_threshold is not None and threshold <= selected_threshold
            if minimum_recall == CONSERVATIVE_TRAINING_RECALL
            else train_metrics["recall"] >= minimum_recall
        )
        selected_on_train = (
            selected_threshold is not None
            and float(threshold) == selected_threshold
        )
        holdout_recall_met = holdout_metrics["recall"] >= MINIMUM_CANDIDATE_RECALL
        sweep.append(
            {
                "threshold": float(threshold),
                "train": train_metrics,
                "holdout": holdout_metrics,
                "training_recall_met": training_recall_met,
                "holdout_recall_met": holdout_recall_met,
                "selected_on_train": selected_on_train,
                "deployment_ready": False,
            }
        )
        if selected_on_train:
            selected = sweep[-1]
    failure_reason = None
    if selected is None:
        failure_reason = (
            f"No training threshold met minimum recall {minimum_recall:.2f}"
        )
    return {
        "threshold": selected["threshold"] if selected else None,
        "train": selected["train"] if selected else None,
        "holdout": selected["holdout"] if selected else None,
        "deployment_ready": False,
        "failure_reason": failure_reason,
        "validation_distribution": _similarity_distribution(
            holdout_labels,
            holdout_similarities,
        ),
        "holdout_confusion_matrix": confusion_matrix(
            holdout_labels,
            holdout_similarities >= selected_threshold
            if selected_threshold is not None
            else np.zeros(len(holdout_labels), dtype=bool),
        ),
        "holdout_recall_95_wilson": _wilson_interval(
            confusion_matrix(
                holdout_labels,
                holdout_similarities >= selected_threshold
                if selected_threshold is not None
                else np.zeros(len(holdout_labels), dtype=bool),
            )["true_positive"],
            sum(bool(label) for label in holdout_labels),
        ),
        "false_negative_pairs": {
            "train": (
                _false_negative_pairs(
                    train_rows,
                    train_labels,
                    train_similarities,
                    selected_threshold,
                )
                if train_rows is not None
                else []
            ),
            "holdout": (
                _false_negative_pairs(
                    holdout_rows,
                    holdout_labels,
                    holdout_similarities,
                    selected_threshold,
                )
                if holdout_rows is not None
                else []
            ),
        },
        "threshold_search": {
            "strategy": "all_unique_training_similarity_scores",
            "selection_basis": (
                "minimum_positive_fit_score"
                if minimum_recall == CONSERVATIVE_TRAINING_RECALL
                else "training_f1_then_precision_subject_to_recall"
            ),
            "holdout_use": "diagnostic_only",
            "candidate_count": len(sweep),
            "minimum_threshold": (
                float(np.min(train_similarities))
                if train_similarities.size else None
            ),
            "maximum_threshold": (
                float(np.max(train_similarities))
                if train_similarities.size else None
            ),
        },
        "threshold_metrics": sweep,
    }


def _candidate_prediction_metrics(labels, title_scores, article_scores, thresholds):
    title_threshold = thresholds["event_title"]
    article_threshold = thresholds["event_article"]
    title_predictions = np.asarray(title_scores) >= title_threshold
    article_predictions = np.asarray(article_scores) >= article_threshold
    union_predictions = title_predictions | article_predictions

    def metrics(predictions):
        matrix = confusion_matrix(labels, predictions)
        positives = int(matrix["true_positive"] + matrix["false_negative"])
        return {
            **scores(labels, predictions),
            "positive_count": positives,
            "true_positive_count": int(matrix["true_positive"]),
            "candidate_count": int(np.count_nonzero(predictions)),
            "false_positive_count": int(matrix["false_positive"]),
            "false_negative_count": int(matrix["false_negative"]),
            "recall_95_wilson": _wilson_interval(matrix["true_positive"], positives),
        }

    title_metrics = metrics(title_predictions)
    article_metrics = metrics(article_predictions)
    union_metrics = metrics(union_predictions)
    best_single_count = max(
        title_metrics["candidate_count"],
        article_metrics["candidate_count"],
    )
    growth = (
        (union_metrics["candidate_count"] / best_single_count - 1) * 100
        if best_single_count
        else None
    )
    return {
        "event_title": title_metrics,
        "event_article": article_metrics,
        "union_or": union_metrics,
        "candidate_growth_vs_best_single_percent": (
            float(round(growth, 2)) if growth is not None else None
        ),
    }


def _recall_met(metrics):
    """Apply the deployment floor to raw counts, before display rounding."""
    positives = metrics["positive_count"]
    return positives > 0 and metrics["true_positive_count"] / positives >= MINIMUM_CANDIDATE_RECALL


def _candidate_policy_sweep(
    fit_labels,
    fit_title_scores,
    fit_article_scores,
    calibration_labels,
    calibration_title_scores,
    calibration_article_scores,
    final_labels,
    final_title_scores,
    final_article_scores,
    *,
    holdout_rows=None,
):
    """Require 100% fit recall per signal and validate their OR on calibration."""
    policies = {}
    for target_recall in CANDIDATE_RECALL_TARGETS:
        title_threshold, _ = calibrate_candidate_threshold(
            fit_labels,
            fit_title_scores,
            minimum_recall=target_recall,
        )
        article_threshold, _ = calibrate_candidate_threshold(
            fit_labels,
            fit_article_scores,
            minimum_recall=target_recall,
        )
        if title_threshold is None or article_threshold is None:
            continue
        thresholds = {
            "event_title": float(title_threshold),
            "event_article": float(article_threshold),
        }
        policy = {
            "target_training_recall": target_recall,
            "thresholds": thresholds,
            "fit": _candidate_prediction_metrics(
                fit_labels,
                fit_title_scores,
                fit_article_scores,
                thresholds,
            ),
            "calibration": _candidate_prediction_metrics(
                calibration_labels,
                calibration_title_scores,
                calibration_article_scores,
                thresholds,
            ),
        }
        policy["calibration_recall_met"] = _recall_met(policy["calibration"]["union_or"])
        policy["comparison_only"] = target_recall != CONSERVATIVE_TRAINING_RECALL
        policies[f"{target_recall:.2f}"] = policy

    # Lower targets are comparisons only, even if they have better precision
    # at the same calibration recall. Freeze selection before scoring holdout.
    selected = policies.get(f"{CONSERVATIVE_TRAINING_RECALL:.2f}")
    if selected and not selected["calibration_recall_met"]:
        selected = None
    for policy in policies.values():
        policy["final_evaluation"] = _candidate_prediction_metrics(
            final_labels, final_title_scores, final_article_scores, policy["thresholds"]
        )
        if holdout_rows is not None:
            policy["holdout_union_false_negative_pairs"] = _union_misses(
                holdout_rows, final_title_scores, final_article_scores, policy["thresholds"]
            )
    return {
        "policy": "conservative_recall",
        "selection_basis": "full_fit_recall_per_signal_then_calibration_union_recall",
        "training_recall_target": CONSERVATIVE_TRAINING_RECALL,
        "calibration_minimum_recall": MINIMUM_CANDIDATE_RECALL,
        "holdout_use": "diagnostic_only",
        "final_evaluation_use": "diagnostic_only",
        "targets": list(CANDIDATE_RECALL_TARGETS),
        "policies": policies,
        "selected_target_recall": (
            selected["target_training_recall"] if selected else None
        ),
        "selected_thresholds": selected["thresholds"] if selected else None,
    }


def _split_training_calibration(labels, training_indices, rng, fraction=0.2):
    fit_indices = []
    calibration_indices = []
    for truth in (True, False):
        class_indices = [
            index for index in training_indices if labels[index] is truth
        ]
        rng.shuffle(class_indices)
        if len(class_indices) < 2:
            raise ValueError(
                "Training split needs at least two examples per class for calibration"
            )
        fit_count = min(
            len(class_indices) - 1,
            max(1, int(len(class_indices) * (1 - fraction))),
        )
        fit_indices.extend(class_indices[:fit_count])
        calibration_indices.extend(class_indices[fit_count:])
    return sorted(fit_indices), sorted(calibration_indices)


def _exclude_repeated_pairs(rows, fit_ix, calibration_ix, test_ix):
    """Preserve the diagnostic split, including its seed and original row order."""
    seen = {_pair_key(rows[i]) for i in test_ix}

    def unique(indices):
        kept = []
        for i in indices:
            key = _pair_key(rows[i])
            if key not in seen:
                seen.add(key)
                kept.append(i)
        if len({rows[i]["same_event"] for i in kept}) < 2:
            raise ValueError("Need both classes in fit and calibration after excluding repeated pairs")
        return kept

    calibration_ix = unique(calibration_ix)
    return unique(fit_ix), calibration_ix


def _embedding_pair_texts(rows, task):
    field = "article_a_text" if task == "event_article" else "article_a"
    other_field = "article_b_text" if task == "event_article" else "article_b"
    left = [str(row.get(field) or row["article_a"]) for row in rows]
    right = [str(row.get(other_field) or row["article_b"]) for row in rows]
    return left + right


def _pair_details(row):
    details = {key: row.get(key) for key in ("run_id", "relation", "reason")}
    for field in ("article_a", "article_b"):
        article = row.get(field + "_details", {})
        details[field] = str(row.get(field) or "")[:400]
        details[field + "_id"] = row.get(field + "_id")
        details[field + "_lead"] = str(article.get("incipit") or "")[:500]
        details[field + "_published_at"] = article.get("published_at")
    return details


def _union_misses(rows, title_scores, article_scores, thresholds, limit=100):
    """Keep both signals for the same missed pair, even across repeated headlines."""
    misses = []
    for row, title, article in zip(rows, title_scores, article_scores, strict=True):
        if not row["same_event"] or (
            title >= thresholds["event_title"] or article >= thresholds["event_article"]
        ):
            continue
        scores = {"event_title": float(title), "event_article": float(article)}
        misses.append({
            **_pair_details(row),
            "scores": scores,
            "thresholds": thresholds,
            "score_minus_threshold": {k: scores[k] - thresholds[k] for k in scores},
        })
        if len(misses) == limit:
            break
    return misses


def _false_negative_pairs(rows, labels, similarities, threshold, limit=100):
    if threshold is None:
        return []
    misses = [
        {**_pair_details(rows[index]), "score": float(score)}
        for index, (label, score) in enumerate(zip(labels, similarities))
        if label and score < threshold
    ]
    misses.sort(key=lambda row: row["score"])
    return misses[:limit]


def _qwen_pair_scores(rows, task, *, require_cuda):
    """Read the current cache, encoding only missing Qwen texts without fallback."""
    from preprocessing import qwen_embedding

    vectors = qwen_embedding.encode_texts(
        _embedding_pair_texts(rows, task),
        task=task,
        batch_size=int(os.getenv("GEOPULSE_EMBEDDING_BATCH_SIZE", "2")),
        allow_fallback=False,
        require_cuda=require_cuda,
    )
    identity = qwen_embedding.model_identity(task, require_cuda=require_cuda)
    stats = dict(qwen_embedding._LAST_ENCODE_STATS)
    if (
        identity["model_id"] != QWEN_EMBEDDING_MODEL
        or identity["task"] != task
        or identity["instruction"] != qwen_embedding.TASK_INSTRUCTIONS[task]
        or stats.get("identity") != identity
    ):
        raise RuntimeError(f"{task} embedding cache identity does not match the requested Qwen task")
    count = len(rows)
    if vectors.shape != (2 * count, identity["dimensions"]) or not np.isfinite(vectors).all():
        raise ValueError(f"Invalid {task} embedding matrix")
    stats["inference_device"] = "cache_only"
    if stats["inference_texts"]:
        stats["inference_device"] = "cuda" if require_cuda else runtime.preferred_device()
    return np.sum(vectors[:count] * vectors[count:], axis=1), stats


def _evaluate_independent(rows, thresholds, identities, *, require_cuda):
    """Evaluate the frozen OR once. No independent score enters the policy sweep."""
    result = {"pairs": len(rows), "status": "not_provided", "use": "deployment_gate_only"}
    if not rows:
        return result
    if thresholds is None:
        result["status"] = "skipped"
        return result

    similarities = {}
    result["embedding_cache"] = {}
    for task in CANDIDATE_TASKS:
        similarities[task], stats = _qwen_pair_scores(rows, task, require_cuda=require_cuda)
        if stats["identity"] != identities[task]:
            raise RuntimeError(f"Independent {task} embeddings differ from the calibrated model")
        result["embedding_cache"][task] = stats
    title = similarities["event_title"]
    article = similarities["event_article"]
    metrics = _candidate_prediction_metrics(
        [row["same_event"] for row in rows], title, article, thresholds
    )
    result.update(metrics)
    result["status"] = "passed" if _recall_met(metrics["union_or"]) else "failed"
    result["union_false_negative_pairs"] = _union_misses(rows, title, article, thresholds)
    return result


def _candidate_results(
    rows, fit_ix, calibration_ix, test_ix, task_scores, identities, independent_rows,
    *, calibration_only,
):
    """Shared retrieval decision and reporting for both benchmark modes."""
    def subset(indices):
        return (
            [rows[i]["same_event"] for i in indices],
            task_scores["event_title"][indices],
            task_scores["event_article"][indices],
        )

    fit_rows = [rows[i] for i in fit_ix]
    holdout_rows = [rows[i] for i in test_ix]
    sweep = _candidate_policy_sweep(
        *subset(fit_ix), *subset(calibration_ix), *subset(test_ix),
        holdout_rows=holdout_rows,
    )
    policy = sweep["policies"].get(f"{CONSERVATIVE_TRAINING_RECALL:.2f}")
    independent = _evaluate_independent(
        independent_rows, sweep["selected_thresholds"], identities,
        require_cuda=calibration_only,
    )
    if policy is None:
        status = "failed"
        reason = "No thresholds met 100% training recall"
    elif not policy["calibration_recall_met"]:
        status = "failed"
        union = policy["calibration"]["union_or"]
        reason = (
            f"Calibration OR recall {union['true_positive_count']}/{union['positive_count']} "
            f"below required {MINIMUM_CANDIDATE_RECALL:.4f}"
        )
    elif independent["status"] == "not_provided":
        status = "pending_independent_evaluation"
        reason = "Independent evaluation required for deployment"
    elif independent["status"] == "passed":
        status = "success"
        reason = None
    else:
        status = "failed"
        union = independent["union_or"]
        reason = (
            f"Independent OR recall {union['true_positive_count']}/{union['positive_count']} "
            f"below required {MINIMUM_CANDIDATE_RECALL:.4f}"
        )

    decision = {
        "status": status,
        "deployment_ready": status == "success",
        "failure_reason": reason,
        "minimum_recall": MINIMUM_CANDIDATE_RECALL,
        "training_recall_target": CONSERVATIVE_TRAINING_RECALL,
        "holdout_use": "diagnostic_only",
        "combined_union_fit": policy["fit"]["union_or"] if policy else None,
        "combined_union_calibration": policy["calibration"]["union_or"] if policy else None,
        "combined_union_holdout": policy["final_evaluation"]["union_or"] if policy else None,
        "combined_union_independent": independent.get("union_or"),
    }
    summary = {
        "overall": {
            **decision,
            "selected_target_recall": sweep["selected_target_recall"],
            "selected_thresholds": sweep["selected_thresholds"],
            "deployment_evaluation": "independent_evaluation",
        }
    }
    records = {}
    for task in CANDIDATE_TASKS:
        report = _candidate_threshold_report(
            [row["same_event"] for row in fit_rows], task_scores[task][fit_ix],
            [row["same_event"] for row in holdout_rows], task_scores[task][test_ix],
            minimum_recall=CONSERVATIVE_TRAINING_RECALL,
            train_rows=fit_rows, holdout_rows=holdout_rows,
        )
        threshold = sweep["selected_thresholds"][task] if sweep["selected_thresholds"] else None
        metrics = {
            **decision,
            "train": report["train"],
            "calibration": policy["calibration"][task] if policy else None,
            "holdout": report["holdout"],
            "independent_evaluation": independent.get(task),
        }
        summary[task] = {**metrics, "selected_threshold": threshold}
        records[task] = {
            **metrics,
            "identity": identities[task],
            "candidate_threshold": threshold,
            "validation_distribution": report["validation_distribution"],
            "threshold_search": report["threshold_search"],
            "false_negative_pairs": report["false_negative_pairs"],
            "label_source": "historical GPT-verified cluster_pair_audit.json",
            "selection_bias_warning": "Historical pairs were selected by the previous retrieval pipeline.",
        }
        if not calibration_only:
            records[task]["threshold_metrics"] = report["threshold_metrics"]
    return {
        "candidate_policy_sweep": sweep,
        "independent_evaluation": independent,
        "candidate_thresholds": records,
        "candidate_threshold_summary": summary,
    }


def _calibration_only_benchmark(
    output, rows, fit_ix, calibration_ix, test_ix, independent_rows, *, output_path=None,
):
    from preprocessing import qwen_embedding

    if qwen_embedding.configured_model_id() != QWEN_EMBEDDING_MODEL:
        raise RuntimeError(
            f"--calibration-only requires {QWEN_EMBEDDING_MODEL}, "
            f"configured model is {qwen_embedding.configured_model_id()!r}"
        )
    model_at_start = qwen_embedding.peek_model()
    if model_at_start is not None and qwen_embedding._MODEL_ID != QWEN_EMBEDDING_MODEL:
        raise RuntimeError("--calibration-only cannot use an already-loaded non-Qwen embedding model")

    output.update(
        mode="calibration_only",
        cache_path=str(qwen_embedding.CACHE_PATH),
        embedding_cache={},
        final_evaluation_pairs=len(test_ix),
        qwen_reranker={"status": "skipped", "reason": "calibration_only"},
    )

    def save_progress():
        if output_path is not None:
            _write_json_atomic(output_path, output)

    save_progress()
    task_scores = {}
    identities = {}
    try:
        for task in CANDIDATE_TASKS:
            task_scores[task], stats = _qwen_pair_scores(rows, task, require_cuda=True)
            identities[task] = stats["identity"]
            output["embedding_cache"][task] = stats
            save_progress()

        output.update(_candidate_results(
            rows, fit_ix, calibration_ix, test_ix, task_scores, identities,
            independent_rows, calibration_only=True,
        ))
        output["status"] = "completed"
        save_progress()
        return output
    except Exception as exc:
        output["status"] = "failed"
        output["failure_reason"] = f"{type(exc).__name__}: {exc}"[:500]
        save_progress()
        raise
    finally:
        if model_at_start is None and qwen_embedding.peek_model() is not None:
            qwen_embedding.release_model()


def benchmark(
    rows,
    seed=42,
    minimum_precision=0.9,
    write_threshold=False,
    max_pairs=1200,
    output_path=None,
    calibration_only=False,
    independent_eval=None,
    audit_limit=None,
):
    if calibration_only and write_threshold:
        raise ValueError(
            "--write-threshold cannot be used with --calibration-only"
        )
    destination = runtime.MODEL_CACHE_DIR / "event_similarity_calibration.json"
    if output_path and Path(output_path).resolve() == destination.resolve():
        raise ValueError("The report output cannot be the active calibration file")
    if output_path and independent_eval and Path(output_path).resolve() == Path(independent_eval).resolve():
        raise ValueError("The report output cannot overwrite the independent evaluation file")
    independent_rows = (
        load_independent_rows(independent_eval, rows) if independent_eval is not None else []
    )
    # Preserve the original CLI audit window regardless of any external set.
    if audit_limit:
        rows = rows[:audit_limit]
    if len(rows) < 20:
        raise ValueError(f"Need at least 20 labeled pairs, found {len(rows)}")
    rng = random.Random(seed)
    positives = [row for row in rows if row["same_event"]]
    negatives = [row for row in rows if not row["same_event"]]
    if len(positives) < 10 or len(negatives) < 10:
        raise ValueError(
            "Need at least 10 same-event and 10 different-event pairs for a stratified holdout"
        )
    rng.shuffle(positives)
    rng.shuffle(negatives)
    per_class = max(10, max_pairs // 2)
    rows = positives[:per_class] + negatives[:per_class]
    rng.shuffle(rows)
    labels = [bool(row["same_event"]) for row in rows]
    # Stratified holdout prevents the minority class disappearing from the
    # small CPU-friendly benchmark subset.
    train_ix, test_ix = [], []
    for truth in (True, False):
        indices = [i for i, label in enumerate(labels) if label is truth]
        rng.shuffle(indices)
        cut = max(1, int(len(indices) * 0.8))
        train_ix.extend(indices[:cut])
        test_ix.extend(indices[cut:])
    train_ix.sort()
    test_ix.sort()
    fit_ix, calibration_ix = _split_training_calibration(
        labels,
        train_ix,
        rng,
    )
    fit_ix, calibration_ix = _exclude_repeated_pairs(rows, fit_ix, calibration_ix, test_ix)
    train_ix = sorted(fit_ix + calibration_ix)
    output = {
        "status": "running",
        "dataset_pairs": len(rows),
        "train_pairs": len(train_ix),
        "fit_pairs": len(fit_ix),
        "calibration_pairs": len(calibration_ix),
        "test_pairs": len(test_ix),
        "diagnostic_holdout_pairs": len(test_ix),
        "independent_evaluation_pairs": len(independent_rows),
        "excluded_duplicate_training_pairs": len(rows) - len(train_ix) - len(test_ix),
        "holdout_use": "diagnostic_only",
        "independent_evaluation_source": str(independent_eval) if independent_eval else None,
        "label_source": "historical GPT-verified cluster_pair_audit.json",
        "candidate_thresholds": {},
        "candidate_threshold_summary": {},
        "candidate_policy_sweep": {},
        "minimum_candidate_recall": MINIMUM_CANDIDATE_RECALL,
        "candidate_recall_targets": list(CANDIDATE_RECALL_TARGETS),
        "threshold_write": {"status": "not_requested"},
    }
    if calibration_only:
        return _calibration_only_benchmark(
            output, rows, fit_ix, calibration_ix, test_ix, independent_rows,
            output_path=output_path,
        )
    device = runtime.preferred_device()
    if device != "cuda" and os.getenv("GEOPULSE_GPU_REQUIRED", "1").strip().lower() not in {
        "0", "false", "no", "off",
    }:
        raise RuntimeError(
            "The model benchmark requires the RunPod CUDA GPU by default"
        )
    from sentence_transformers import SentenceTransformer
    import torch
    torch.set_num_threads(max(1, min(9, int(os.getenv("GEOPULSE_CPU_THREADS", "9")))))
    old_name = ec.LEGACY_MODEL_NAME
    model_rows = {}
    all_similarities = {}
    vram_before = runtime.memory_snapshot()
    output.update({
        "current_stage": "baseline_models",
        "device": device,
        "cuda_available": device == "cuda",
        "models": model_rows,
        "thresholds": {},
        "qwen_reranker": {"available": False, "status": "pending"},
        "not_evaluated": {
            "Qwen/Qwen3.5-27B-GPTQ-Int4": "generation and 4090 fit require the deployment-compatible local inference server",
            "GLiNER Large News v2.1": "no independently labeled location extraction set is available in the existing audits",
        },
        "vram_before": vram_before,
    })

    def save_progress():
        if output_path is not None:
            _write_json_atomic(output_path, output)

    save_progress()
    for name in ("BAAI/bge-large-en-v1.5", old_name):
        output["current_stage"] = f"model:{name}"
        _log_model_status(name, "started", fallback_used=False)
        save_progress()
        lease = runtime.gpu_model_lease("model_benchmark_" + name.replace("/", "_"), device=device)
        lease_acquired = False
        model = None
        encoded = None
        load_started = time.perf_counter()
        try:
            lease.__enter__()
            lease_acquired = True
            model = SentenceTransformer(
                name,
                device=device,
                cache_folder=str(runtime.MODEL_CACHE_DIR / "sentence-transformers"),
            )
            load_seconds = time.perf_counter() - load_started
            model.max_seq_length = min(model.max_seq_length, 128)
            start = time.perf_counter()
            encoded = model.encode(
                [r["article_a"] for r in rows] + [r["article_b"] for r in rows],
                batch_size=32,
                normalize_embeddings=True,
                convert_to_numpy=True,
                show_progress_bar=False,
            )
            elapsed = time.perf_counter() - start
            similarities = np.sum(encoded[:len(rows)] * encoded[len(rows):], axis=1)
            all_similarities[name] = similarities
            model_rows[name] = {
                "available": True,
                "status": "success",
                "fallback_used": False,
                "load_seconds": round(load_seconds, 4),
                "elapsed_seconds": round(elapsed, 4),
                "pairs_per_second": round(len(rows) / max(elapsed, 1e-9), 2),
                "vram": runtime.memory_snapshot(),
            }
            _log_model_status(
                name,
                "success",
                fallback_used=False,
                load_seconds=model_rows[name]["load_seconds"],
                pairs_per_second=model_rows[name]["pairs_per_second"],
            )
            save_progress()
        except Exception as exc:
            model_rows[name] = {
                "available": False,
                "status": "failed",
                "fallback_used": False,
                "error": type(exc).__name__,
                "failure_reason": f"{type(exc).__name__}: {exc}"[:500],
                "load_seconds": round(time.perf_counter() - load_started, 4),
                "vram": runtime.memory_snapshot(),
            }
            _log_model_status(
                name,
                "failed",
                fallback_used=False,
                failure_reason=model_rows[name]["failure_reason"],
            )
            save_progress()
        finally:
            model = None
            encoded = None
            runtime.empty_gpu_cache()
            if lease_acquired:
                lease.__exit__(None, None, None)

    qwen_identities = {}
    task_scores = {}
    qwen_embedding_status = {
        "available": False,
        "status": "running",
        "fallback_used": False,
        "tasks": {},
    }
    embedding_model_name = QWEN_EMBEDDING_MODEL
    output["current_stage"] = f"model:{embedding_model_name}"
    model_rows[embedding_model_name] = qwen_embedding_status
    _log_model_status(embedding_model_name, "started", fallback_used=False)
    save_progress()
    try:
        from preprocessing import qwen_embedding
        original_cache_path = qwen_embedding.CACHE_PATH
        try:
            with tempfile.TemporaryDirectory(
                prefix="geopulse-benchmark-embedding-"
            ) as cache_dir:
                qwen_embedding.CACHE_PATH = Path(cache_dir) / "embeddings.sqlite3"
                pair_count = len(rows)
                for task in CANDIDATE_TASKS:
                    task_started = time.perf_counter()
                    _log_model_status(
                        embedding_model_name,
                        "started",
                        task=task,
                        fallback_used=False,
                    )
                    encoded = qwen_embedding.encode_texts(
                        _embedding_pair_texts(rows, task),
                        task=task,
                        batch_size=int(
                            os.getenv("GEOPULSE_EMBEDDING_BATCH_SIZE", "2")
                        ),
                    )
                    identity = qwen_embedding.model_identity(task)
                    qwen_identities[task] = identity
                    model_key = f"{identity['model_id']}:{task}"
                    similarities = np.sum(
                        encoded[:pair_count] * encoded[pair_count:],
                        axis=1,
                    )
                    all_similarities[model_key] = similarities
                    task_scores[task] = similarities
                    fallback_reason = getattr(
                        qwen_embedding,
                        "_FALLBACK_REASON",
                        None,
                    )
                    fallback_failure_reason = getattr(
                        qwen_embedding,
                        "_FALLBACK_DETAIL",
                        None,
                    )
                    fallback_used = bool(fallback_reason)
                    qwen_embedding_status["fallback_used"] = (
                        qwen_embedding_status["fallback_used"] or fallback_used
                    )
                    qwen_embedding_status["tasks"][task] = {
                        "identity": identity,
                        "status": "fallback" if fallback_used else "success",
                        "fallback_used": fallback_used,
                        "fallback_reason": fallback_reason,
                        "fallback_failure_reason": fallback_failure_reason,
                        "elapsed_seconds": round(
                            time.perf_counter() - task_started,
                            4,
                        ),
                        "vram": runtime.memory_snapshot(),
                    }
                    _log_model_status(
                        embedding_model_name,
                        "fallback" if fallback_used else "success",
                        task=task,
                        actual_model=identity["model_id"],
                        fallback_used=fallback_used,
                        **(
                            {
                                "fallback_reason": fallback_reason,
                                "failure_reason": (
                                    fallback_failure_reason or fallback_reason
                                ),
                            }
                            if fallback_reason else {}
                        ),
                    )
                    save_progress()
                    del encoded
                qwen_embedding_status["available"] = all(
                    identity["model_id"] == QWEN_EMBEDDING_MODEL
                    for identity in qwen_identities.values()
                ) and not qwen_embedding_status["fallback_used"]
                qwen_embedding_status["status"] = (
                    "fallback"
                    if qwen_embedding_status["fallback_used"]
                    else "success"
                )
                if qwen_embedding_status["fallback_used"]:
                    first_task = next(iter(qwen_embedding_status["tasks"].values()))
                    qwen_embedding_status["fallback_reason"] = first_task[
                        "fallback_reason"
                    ]
                    qwen_embedding_status["fallback_failure_reason"] = first_task[
                        "fallback_failure_reason"
                    ]
                if qwen_embedding_status["available"]:
                    # Score the independent set only after selection, while the
                    # same encoder is resident. It never reaches other models.
                    output.update(_candidate_results(
                        rows, fit_ix, calibration_ix, test_ix, task_scores,
                        qwen_identities, independent_rows, calibration_only=False,
                    ))
                    for task, record in output["candidate_thresholds"].items():
                        _log_model_status(
                            embedding_model_name, "threshold_sweep", task=task,
                            selected_target_recall=output["candidate_policy_sweep"]["selected_target_recall"],
                            minimum_recall=MINIMUM_CANDIDATE_RECALL,
                            selected_threshold=record["candidate_threshold"],
                            train_false_negative_count=len(record["false_negative_pairs"]["train"]),
                            holdout_false_negative_count=len(record["false_negative_pairs"]["holdout"]),
                        )
                save_progress()
        finally:
            try:
                qwen_embedding.release_model()
            except Exception:
                pass
            qwen_embedding.CACHE_PATH = original_cache_path
    except Exception as exc:
        qwen_embedding_status.update(
            available=False,
            status="failed",
            error=type(exc).__name__,
            failure_reason=f"{type(exc).__name__}: {exc}"[:500],
            fallback_reason=getattr(
                __import__("preprocessing.qwen_embedding", fromlist=["_FALLBACK_REASON"]),
                "_FALLBACK_REASON",
                None,
            ),
            fallback_failure_reason=getattr(
                __import__("preprocessing.qwen_embedding", fromlist=["_FALLBACK_DETAIL"]),
                "_FALLBACK_DETAIL",
                None,
            ),
        )
        _log_model_status(
            embedding_model_name,
            "failed",
            fallback_used=qwen_embedding_status["fallback_used"],
            failure_reason=qwen_embedding_status["failure_reason"],
            **(
                {
                    "fallback_reason": qwen_embedding_status["fallback_reason"],
                    "fallback_failure_reason": qwen_embedding_status[
                        "fallback_failure_reason"
                    ],
                }
                if qwen_embedding_status["fallback_reason"] else {}
            ),
        )
        save_progress()

    reranker_started = time.perf_counter()
    reranker_name = "Qwen/Qwen3-Reranker-8B"
    output["current_stage"] = f"model:{reranker_name}"
    _log_model_status(reranker_name, "started", fallback_used=False)
    save_progress()
    try:
        from preprocessing import qwen_reranker
        qwen_reranker._LAST_RUN_STATS = {}
        pair_count = len(rows)
        pair_articles = [
            {"title": row["article_a"]} for row in rows
        ] + [{"title": row["article_b"]} for row in rows]
        pair_indices = [(i, i + pair_count) for i in range(pair_count)]
        reranker_scores = np.asarray(
            qwen_reranker.rerank_pairs(pair_articles, pair_indices),
            dtype=np.float32,
        )
        wall_seconds = time.perf_counter() - reranker_started
        reranker_stats = qwen_reranker._LAST_RUN_STATS
        inference_seconds = reranker_stats.get("inference_seconds")
        pairs_per_second = reranker_stats.get("items_per_second")
        if not pairs_per_second:
            inference_seconds = wall_seconds
            pairs_per_second = pair_count / max(wall_seconds, 1e-9)
        qwen_reranker_metrics = {
            "available": True,
            "status": "success",
            "fallback_used": False,
            "identity": qwen_reranker.identity(),
            "elapsed_seconds": round(wall_seconds, 4),
            "model_load_seconds": reranker_stats.get("model_load_seconds"),
            "inference_seconds": inference_seconds,
            "pairs_per_second": round(pairs_per_second, 2),
            "wall_pairs_per_second": round(
                pair_count / max(wall_seconds, 1e-9),
                2,
            ),
            "batch_size_counts": reranker_stats.get("batch_size_counts", {}),
            "max_batch_size": reranker_stats.get("max_batch_size"),
            "oom_retries": reranker_stats.get("oom_retries", 0),
            "vram": runtime.memory_snapshot(),
            "holdout_positive_mean": float(
                reranker_scores[test_ix][np.asarray([labels[i] for i in test_ix])].mean()
            ),
            "holdout_negative_mean": float(
                reranker_scores[test_ix][~np.asarray([labels[i] for i in test_ix])].mean()
            ),
            "threshold_use": "ranking_only; no automatic merge threshold",
        }
        _log_model_status(
            reranker_name,
            "success",
            fallback_used=False,
            pairs_per_second=qwen_reranker_metrics["pairs_per_second"],
            model_load_seconds=qwen_reranker_metrics["model_load_seconds"],
            inference_seconds=qwen_reranker_metrics["inference_seconds"],
            batch_size_counts=qwen_reranker_metrics["batch_size_counts"],
            identity=qwen_reranker_metrics["identity"],
        )
    except Exception as exc:
        qwen_reranker_metrics = {
            "available": False,
            "status": "failed",
            "fallback_used": False,
            "error": type(exc).__name__,
            "failure_reason": f"{type(exc).__name__}: {exc}"[:500],
            "elapsed_seconds": round(time.perf_counter() - reranker_started, 4),
            "vram": runtime.memory_snapshot(),
        }
        _log_model_status(
            reranker_name,
            "failed",
            fallback_used=False,
            failure_reason=qwen_reranker_metrics["failure_reason"],
        )
    finally:
        try:
            from preprocessing import qwen_reranker
            qwen_reranker.release_model()
        except Exception:
            pass
    output["qwen_reranker"] = qwen_reranker_metrics
    save_progress()

    output["current_stage"] = "threshold_calibration"
    save_progress()
    for name, sims in all_similarities.items():
        threshold, train_metrics = calibrate_threshold([labels[i] for i in train_ix], sims[train_ix], minimum_precision)
        if threshold is None:
            output["thresholds"][name] = {"error": "no threshold met precision target"}
            save_progress()
            continue
        test_metrics = scores([labels[i] for i in test_ix], sims[test_ix] >= threshold)
        output["thresholds"][name] = {"threshold": round(threshold, 4),
                                     "minimum_precision": minimum_precision,
                                     "train": train_metrics, "holdout": test_metrics}
        save_progress()
    if not qwen_embedding_status["available"]:
        reason = qwen_embedding_status.get("failure_reason") or "Qwen embedding model was unavailable"
        if qwen_embedding_status["fallback_used"]:
            reason = "Qwen embedding fallback was used. No Qwen thresholds were calibrated."
        skipped = {"status": "skipped", "deployment_ready": False, "failure_reason": reason}
        for task in CANDIDATE_TASKS:
            output["candidate_thresholds"][task] = {**skipped, "error": reason}
            output["candidate_threshold_summary"][task] = {
                **skipped,
                "selected_threshold": None,
                "minimum_recall": MINIMUM_CANDIDATE_RECALL,
                "train": None,
                "calibration": None,
                "holdout": None,
            }
        output["candidate_threshold_summary"]["overall"] = skipped
        output["independent_evaluation"] = {"status": "skipped", "pairs": len(independent_rows)}
    _log_model_status(
        embedding_model_name,
        "threshold_summary",
        threshold_summary=output["candidate_threshold_summary"],
    )
    save_progress()

    if write_threshold:
        output["current_stage"] = "write_threshold"
        save_progress()
        if not output["candidate_threshold_summary"]["overall"]["deployment_ready"]:
            task_statuses = ", ".join(
                f"{task}={record['status']}"
                for task, record in output["candidate_thresholds"].items()
            )
            output["threshold_write"] = {
                "status": "skipped",
                "reason": (
                    "No Qwen embedding candidate threshold was deployment-ready "
                    f"({task_statuses}); "
                    "no threshold file written"
                ),
            }
            _log_model_status(
                "benchmark",
                "threshold_write_skipped",
                failure_reason=output["threshold_write"]["reason"],
            )
            save_progress()
        else:
            # Keep historical holdout diagnostics and article content in the report only.
            export_fields = (
                "identity", "candidate_threshold", "minimum_recall", "training_recall_target",
                "deployment_ready", "train", "calibration", "independent_evaluation",
                "combined_union_calibration", "combined_union_independent",
                "label_source", "selection_bias_warning",
            )
            qwen_candidate_thresholds = {
                task: {key: output["candidate_thresholds"][task][key] for key in export_fields}
                for task in CANDIDATE_TASKS
            }
            _write_json_atomic(
                destination,
                {
                    "schema_version": 2,
                    "minimum_candidate_recall": MINIMUM_CANDIDATE_RECALL,
                    "policy": output["candidate_policy_sweep"]["policy"],
                    "independent_evaluation_source": output["independent_evaluation_source"],
                    "dataset_pairs": len(rows),
                    "models": qwen_candidate_thresholds,
                },
            )
            output["written_threshold_file"] = str(destination)
            output["threshold_write"] = {"status": "written"}
    output["status"] = "completed"
    output.pop("current_stage", None)
    save_progress()
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", default="data/runs")
    parser.add_argument("--output")
    parser.add_argument("--minimum-precision", type=float, default=0.9)
    parser.add_argument("--write-threshold", action="store_true",
                        help="Explicitly install thresholds only after independent recall passes")
    parser.add_argument(
        "--install-validated-thresholds", type=Path, metavar="REPORT.json",
        help="Recheck a completed independent-recall report and install only its thresholds",
    )
    parser.add_argument(
        "--threshold-destination", type=Path,
        help="Override the active event similarity calibration file destination",
    )
    parser.add_argument("--limit", type=int, default=1200, help="historical audit window only")
    parser.add_argument(
        "--independent-eval", type=Path, metavar="PAIRS.json",
        help="Reviewed, disjoint pairs with boolean same_event for the deployment gate only",
    )
    parser.add_argument(
        "--calibration-only",
        action="store_true",
        help=(
            "Reuse cached Qwen3 embeddings, encode only missing texts on CUDA, "
            "and skip baseline models and reranking"
        ),
    )
    args = parser.parse_args()
    if args.install_validated_thresholds:
        if args.write_threshold or args.calibration_only or args.independent_eval:
            parser.error(
                "--install-validated-thresholds cannot be combined with benchmark write/evaluation options"
            )
        result = install_validated_thresholds(
            args.install_validated_thresholds, destination=args.threshold_destination
        )
        print(json.dumps(_jsonable(result), indent=2, ensure_ascii=False), flush=True)
        return
    if args.threshold_destination is not None:
        parser.error("--threshold-destination requires --install-validated-thresholds")
    if args.calibration_only and args.write_threshold:
        parser.error("--write-threshold cannot be used with --calibration-only")
    output_path = args.output
    if output_path is None:
        output_path = (
            f"data/model_benchmark_calibration_"
            f"{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}_"
            f"{time.time_ns() % 1_000_000_000:09d}.json"
            if args.calibration_only
            else "data/model_benchmark.json"
        )
    # Only overlap validation needs articles outside the original audit window.
    rows = load_rows(args.runs, None if args.independent_eval else args.limit)
    result = benchmark(
        rows, minimum_precision=args.minimum_precision,
        audit_limit=args.limit, independent_eval=args.independent_eval,
        write_threshold=args.write_threshold, output_path=output_path,
        calibration_only=args.calibration_only,
    )
    print(
        json.dumps(_jsonable(result), indent=2, ensure_ascii=False),
        flush=True,
    )


if __name__ == "__main__":
    main()
