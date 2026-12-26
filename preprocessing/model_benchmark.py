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
    rows = []
    for audit in sorted(Path(path).glob("*/cluster_pair_audit.json")):
        try:
            payload = json.loads(audit.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        for item in payload.get("comparisons", []):
            if item.get("relation") not in {"SAME_EVENT", "RELATED_EVENT", "DIFFERENT_EVENT"}:
                continue
            a, b = item.get("article_a"), item.get("article_b")
            if not isinstance(a, str) or not isinstance(b, str) or not a or not b:
                continue
            rows.append({"article_a": a, "article_b": b,
                         "same_event": item["relation"] == "SAME_EVENT"})
    rows = list({(row["article_a"], row["article_b"]): row for row in rows}.values())
    if limit:
        rows = rows[:limit]
    return rows


def scores(y_true, y_pred):
    tp = sum(a and b for a, b in zip(y_true, y_pred))
    fp = sum((not a) and b for a, b in zip(y_true, y_pred))
    fn = sum(a and (not b) for a, b in zip(y_true, y_pred))
    precision = tp / max(1, tp + fp)
    recall = tp / max(1, tp + fn)
    accuracy = sum(a == b for a, b in zip(y_true, y_pred)) / max(1, len(y_true))
    f1 = 2 * precision * recall / max(1e-12, precision + recall)
    return {
        "accuracy": float(round(accuracy, 4)),
        "precision": float(round(precision, 4)),
        "recall": float(round(recall, 4)),
        "f1": float(round(f1, 4)),
        "count": len(y_true),
    }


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


def calibrate_candidate_threshold(y_true, similarities, minimum_recall=0.95):
    """Choose the most selective retrieval floor that preserves target recall."""
    similarities = np.asarray(similarities, dtype=np.float64)
    candidates = []
    for threshold in np.unique(similarities):
        result = scores(y_true, similarities >= threshold)
        if result["recall"] >= minimum_recall:
            candidates.append(
                (result["precision"], float(threshold), result["recall"], result)
            )
    if not candidates:
        return None, None
    _, threshold, _, metrics = max(candidates, key=lambda item: (item[1], item[0]))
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
):
    train_similarities = np.asarray(train_similarities, dtype=np.float64)
    holdout_similarities = np.asarray(holdout_similarities, dtype=np.float64)
    selected_threshold, _ = calibrate_candidate_threshold(
        train_labels,
        train_similarities,
        minimum_recall=minimum_recall,
    )
    sweep = []
    selected = None
    for threshold in np.unique(train_similarities)[::-1]:
        train_metrics = scores(train_labels, train_similarities >= threshold)
        holdout_metrics = scores(
            holdout_labels,
            holdout_similarities >= threshold,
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
        "threshold_search": {
            "strategy": "all_unique_training_similarity_scores",
            "selection_basis": "training_recall_only",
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
