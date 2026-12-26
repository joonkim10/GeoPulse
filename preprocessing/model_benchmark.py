"""Evaluate local event/embedding models against audited historical article pairs.

The audit relation labels are GPT-verified historical judgments. For a stricter
benchmark, pass an independently reviewed JSON file with same_event booleans.
"""

import argparse
import json
import os
import random
import tempfile
import time
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np

from preprocessing import event_cluster as ec
from preprocessing import local_model_runtime as runtime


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


def _log_model_status(model, status, **details):
    event = {"model": model, "status": status, **details}
    print(
        "[MODEL BENCHMARK] "
        + json.dumps(_jsonable(event), ensure_ascii=False),
        flush=True,
    )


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
            lead_a = str(article_a.get("incipit") or article_a.get("body") or "").strip()
            lead_b = str(article_b.get("incipit") or article_b.get("body") or "").strip()
            title_a = str(article_a.get("title") or a).strip()
            title_b = str(article_b.get("title") or b).strip()
            rows.append({
                "article_a": title_a,
                "article_b": title_b,
                "article_a_text": f"{title_a}. {lead_a}".strip(" .") if lead_a else title_a,
                "article_b_text": f"{title_b}. {lead_b}".strip(" .") if lead_b else title_b,
                "article_a_id": a_id,
                "article_b_id": b_id,
                "article_a_key": _article_group_key(title_a),
                "article_b_key": _article_group_key(title_b),
                "article_a_details": {
                    "title": title_a,
                    "body": str(article_a.get("body") or "").strip(),
                    "incipit": lead_a,
                    "published_at": article_a.get("published_at"),
                },
                "article_b_details": {
                    "title": title_b,
                    "body": str(article_b.get("body") or "").strip(),
                    "incipit": lead_b,
                    "published_at": article_b.get("published_at"),
                },
                "relation": item["relation"],
                "same_event": item["relation"] == "SAME_EVENT",
                "run_id": audit.parent.name,
                "run_mtime_ns": audit.stat().st_mtime_ns,
            })
    if limit:
        rows = rows[:limit]
    return rows


def _article_group_key(title):
    return " ".join(str(title or "").casefold().split())


def _pair_key(row):
    return tuple(sorted((
        row.get("article_a_key") or _article_group_key(row.get("article_a")),
        row.get("article_b_key") or _article_group_key(row.get("article_b")),
    )))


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
    minimum_recall=0.95,
    sample_weight=None,
):
    """Choose the most selective retrieval floor that preserves target recall."""
    similarities = np.asarray(similarities, dtype=np.float64)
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
):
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
        training_recall_met = train_metrics["recall"] >= minimum_recall
        selected_on_train = (
            selected_threshold is not None
            and float(threshold) == selected_threshold
        )
        holdout_recall_met = holdout_metrics["recall"] >= minimum_recall
        sweep.append(
            {
                "threshold": float(threshold),
                "train": train_metrics,
                "holdout": holdout_metrics,
                "training_recall_met": training_recall_met,
                "holdout_recall_met": holdout_recall_met,
                "selected_on_train": selected_on_train,
                "deployment_ready": (
                    selected_on_train and holdout_recall_met
                ),
            }
        )
        if selected_on_train:
            selected = sweep[-1]
    failure_reason = None
    if selected is None:
        failure_reason = (
            f"No training threshold met minimum recall {minimum_recall:.2f}"
        )
    elif not selected["deployment_ready"]:
        failure_reason = (
            f"Selected training threshold achieved holdout recall "
            f"{selected['holdout']['recall']:.4f}, below required "
            f"{minimum_recall:.4f}"
        )
    return {
        "threshold": selected["threshold"] if selected else None,
        "train": selected["train"] if selected else None,
        "holdout": selected["holdout"] if selected else None,
        "deployment_ready": bool(selected and selected["deployment_ready"]),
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
        "threshold_search": {
            "strategy": "all_unique_training_similarity_scores",
            "selection_basis": "training_f1_then_precision_subject_to_recall",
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


def _false_negative_pairs(rows, labels, similarities, threshold, limit=100):
    if threshold is None:
        return []
    misses = [
        {
            "score": float(similarities[index]),
            "relation": rows[index].get("relation"),
            "article_a": str(rows[index].get("article_a") or "")[:400],
            "article_b": str(rows[index].get("article_b") or "")[:400],
            "article_a_lead": str(
                rows[index].get("article_a_details", {}).get("incipit") or ""
            )[:500],
            "article_b_lead": str(
                rows[index].get("article_b_details", {}).get("incipit") or ""
            )[:500],
        }
        for index, (label, score) in enumerate(zip(labels, similarities))
        if label and score < threshold
    ]
    misses.sort(key=lambda row: row["score"])
    return misses[:limit]


def benchmark(
    rows,
    seed=42,
    minimum_precision=0.9,
    write_threshold=False,
    max_pairs=1200,
    output_path=None,
):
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
    output = {
        "status": "running",
        "current_stage": "baseline_models",
        "dataset_pairs": len(rows),
        "train_pairs": len(train_ix),
        "test_pairs": len(test_ix),
        "label_source": "historical GPT-verified cluster_pair_audit.json",
        "device": device,
        "cuda_available": device == "cuda",
        "models": model_rows,
        "thresholds": {},
        "candidate_thresholds": {},
        "candidate_threshold_summary": {},
        "qwen_reranker": {"available": False, "status": "pending"},
        "minimum_candidate_recall": 0.95,
        "not_evaluated": {
            "Qwen/Qwen3.5-27B-GPTQ-Int4": "generation and 4090 fit require the deployment-compatible local inference server",
            "GLiNER Large News v2.1": "no independently labeled location extraction set is available in the existing audits",
        },
        "vram_before": vram_before,
    }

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
    qwen_candidate_thresholds = {}
    qwen_embedding_status = {
        "available": False,
        "status": "running",
        "fallback_used": False,
        "tasks": {},
    }
    embedding_model_name = "Qwen/Qwen3-Embedding-8B"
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
                for task in ("event_title", "event_article"):
                    task_started = time.perf_counter()
                    _log_model_status(
                        embedding_model_name,
                        "started",
                        task=task,
                        fallback_used=False,
                    )
                    encoded = qwen_embedding.encode_texts(
                        [row["article_a"] for row in rows]
                        + [row["article_b"] for row in rows],
                        task=task,
                        batch_size=int(
                            os.getenv("GEOPULSE_EMBEDDING_BATCH_SIZE", "2")
                        ),
                    )
                    identity = qwen_embedding.model_identity(task)
                    qwen_identities[task] = identity
                    model_key = (
                        f"Qwen/Qwen3-Embedding-8B:{task}"
                        if identity["model_id"] == qwen_embedding.MODEL_ID
                        else f"{identity['model_id']}:{task}"
                    )
                    similarities = np.sum(
                        encoded[:pair_count] * encoded[pair_count:],
                        axis=1,
                    )
                    all_similarities[model_key] = similarities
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
                    identity["model_id"] == "Qwen/Qwen3-Embedding-8B"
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
                save_progress()
        finally:
            try:
                qwen_embedding.release_model()
            except Exception:
                pass
            qwen_embedding.CACHE_PATH = original_cache_path
    except Exception as exc:
        qwen_embedding_status.update(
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
        pair_count = len(rows)
        pair_articles = [
            {"title": row["article_a"]} for row in rows
        ] + [{"title": row["article_b"]} for row in rows]
        pair_indices = [(i, i + pair_count) for i in range(pair_count)]
        reranker_scores = np.asarray(
            qwen_reranker.rerank_pairs(pair_articles, pair_indices),
            dtype=np.float32,
        )
        qwen_reranker_metrics = {
            "available": True,
            "status": "success",
            "fallback_used": False,
            "identity": qwen_reranker.identity(),
            "elapsed_seconds": round(time.perf_counter() - reranker_started, 4),
            "pairs_per_second": round(pair_count / max(time.perf_counter() - reranker_started, 1e-9), 2),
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
    if qwen_embedding_status.get("available"):
        for task in ("event_title", "event_article"):
            key = f"Qwen/Qwen3-Embedding-8B:{task}"
            similarities = all_similarities.get(key)
            if similarities is None:
                reason = "Qwen embedding similarities were not produced"
                output["candidate_thresholds"][task] = {
                    "deployment_ready": False,
                    "status": "failed",
                    "failure_reason": reason,
                }
                output["candidate_threshold_summary"][task] = {
                    "status": "failed",
                    "selected_threshold": None,
                    "train": None,
                    "holdout": None,
                    "failure_reason": reason,
                }
                continue
            report = _candidate_threshold_report(
                [labels[i] for i in train_ix],
                similarities[train_ix],
                [labels[i] for i in test_ix],
                similarities[test_ix],
                minimum_recall=0.95,
            )
            record = {
                "identity": qwen_identities[task],
                "status": "success" if report["deployment_ready"] else "failed",
                "candidate_threshold": report["threshold"],
                "minimum_recall": 0.95,
                "deployment_ready": report["deployment_ready"],
                "failure_reason": report["failure_reason"],
                "train": report["train"],
                "holdout": report["holdout"],
                "validation_distribution": report["validation_distribution"],
                "threshold_search": report["threshold_search"],
                "threshold_metrics": report["threshold_metrics"],
                "label_source": "historical GPT-verified cluster_pair_audit.json",
                "selection_bias_warning": (
                    "Audited pairs were already selected by the previous retrieval pipeline."
                ),
            }
            output["candidate_thresholds"][task] = record
            output["candidate_threshold_summary"][task] = {
                "status": record["status"],
                "selected_threshold": report["threshold"],
                "minimum_recall": 0.95,
                "train": report["train"],
                "holdout": report["holdout"],
                "failure_reason": report["failure_reason"],
            }
            _log_model_status(
                embedding_model_name,
                "threshold_sweep",
                task=task,
                minimum_recall=0.95,
                selected_threshold=report["threshold"],
                validation_distribution=report["validation_distribution"],
                threshold_metrics=report["threshold_metrics"],
            )
            if report["deployment_ready"]:
                qwen_candidate_thresholds[task] = {
                    key: record[key]
                    for key in (
                        "identity",
                        "candidate_threshold",
                        "minimum_recall",
                        "deployment_ready",
                        "train",
                        "holdout",
                        "label_source",
                        "selection_bias_warning",
                    )
                }
            save_progress()
    else:
        reason = (
            "Qwen embedding model was unavailable"
            if qwen_embedding_status["status"] == "failed"
            else "Qwen embedding fallback was used; candidate thresholds are not calibrated for Qwen"
        )
        for task in ("event_title", "event_article"):
            output["candidate_thresholds"][task] = {
                "status": "skipped",
                "deployment_ready": False,
                "error": reason,
            }
            output["candidate_threshold_summary"][task] = {
                "status": "skipped",
                "selected_threshold": None,
                "minimum_recall": 0.95,
                "train": None,
                "holdout": None,
                "failure_reason": reason,
            }
        save_progress()

    task_summaries = output["candidate_threshold_summary"]
    failed_summaries = [
        f"{task}: {summary['failure_reason']}"
        for task, summary in task_summaries.items()
        if summary["status"] != "success"
    ]
    output["candidate_threshold_summary"]["overall"] = {
        "deployment_ready": not failed_summaries,
        "failure_reason": "; ".join(failed_summaries) if failed_summaries else None,
    }
    _log_model_status(
        embedding_model_name,
        "threshold_summary",
        threshold_summary=output["candidate_threshold_summary"],
    )
    save_progress()

    if write_threshold:
        output["current_stage"] = "write_threshold"
        save_progress()
        if not qwen_candidate_thresholds:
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
            destination = runtime.MODEL_CACHE_DIR / "event_similarity_calibration.json"
            destination.parent.mkdir(parents=True, exist_ok=True)
            _write_json_atomic(
                destination,
                {
                    "schema_version": 2,
                    "minimum_candidate_recall": 0.95,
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
    parser.add_argument("--output", default="data/model_benchmark.json")
    parser.add_argument("--minimum-precision", type=float, default=0.9)
    parser.add_argument("--write-threshold", action="store_true")
    parser.add_argument("--limit", type=int, default=1200, help="maximum balanced pairs evaluated")
    args = parser.parse_args()
    rows = load_rows(args.runs, args.limit)
    result = benchmark(rows, minimum_precision=args.minimum_precision,
                       write_threshold=args.write_threshold,
                       output_path=args.output)
    print(
        json.dumps(_jsonable(result), indent=2, ensure_ascii=False),
        flush=True,
    )


if __name__ == "__main__":
    main()
