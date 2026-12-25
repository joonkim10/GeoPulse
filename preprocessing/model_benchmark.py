"""Evaluate local event/embedding models against audited historical article pairs.

The audit relation labels are GPT-verified historical judgments. For a stricter
benchmark, pass an independently reviewed JSON file with same_event booleans.
"""

import argparse
import json
import os
import random
import time
from pathlib import Path

import numpy as np

from preprocessing import event_cluster as ec
from preprocessing import local_model_runtime as runtime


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
    return {"accuracy": round(sum(a == b for a, b in zip(y_true, y_pred)) / max(1, len(y_true)), 4),
            "precision": round(precision, 4), "recall": round(recall, 4),
            "f1": round(2 * precision * recall / max(1e-12, precision + recall), 4),
            "count": len(y_true)}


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
    candidates = []
    for threshold in np.arange(-1.0, 1.001, 0.005):
        result = scores(y_true, similarities >= threshold)
        if result["recall"] >= minimum_recall:
            candidates.append(
                (result["precision"], float(threshold), result["recall"], result)
            )
    if not candidates:
        return None, None
    _, threshold, _, metrics = max(candidates, key=lambda item: (item[1], item[0]))
    return threshold, metrics


def benchmark(rows, seed=42, minimum_precision=0.9, write_threshold=False, max_pairs=1200):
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
    for name in ("BAAI/bge-large-en-v1.5", old_name):
        lease = runtime.gpu_model_lease("model_benchmark_" + name.replace("/", "_"), device=device)
        lease.__enter__()
        model = None
        encoded = None
        load_started = time.perf_counter()
        try:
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
                "load_seconds": round(load_seconds, 4),
                "elapsed_seconds": round(elapsed, 4),
                "pairs_per_second": round(len(rows) / max(elapsed, 1e-9), 2),
                "vram": runtime.memory_snapshot(),
            }
        except Exception as exc:
            model_rows[name] = {
                "available": False,
                "error": type(exc).__name__,
                "load_seconds": round(time.perf_counter() - load_started, 4),
                "vram": runtime.memory_snapshot(),
            }
        finally:
            model = None
            encoded = None
            runtime.empty_gpu_cache()
            lease.__exit__(None, None, None)

    qwen_identities = {}
    qwen_candidate_thresholds = {}
    qwen_embedding_started = time.perf_counter()
    qwen_embedding_status = {"available": False}
    try:
        from preprocessing import qwen_embedding
        pair_count = len(rows)
        for task in ("event_title", "event_article"):
            encoded = qwen_embedding.encode_texts(
                [row["article_a"] for row in rows]
                + [row["article_b"] for row in rows],
                task=task,
                batch_size=int(os.getenv("GEOPULSE_EMBEDDING_BATCH_SIZE", "2")),
            )
            identity = qwen_embedding.model_identity(task)
            qwen_identities[task] = identity
            model_key = f"Qwen/Qwen3-Embedding-8B:{task}"
            similarities = np.sum(
                encoded[:pair_count] * encoded[pair_count:],
                axis=1,
            )
            all_similarities[model_key] = similarities
            qwen_embedding_status[task] = {
                "identity": identity,
                "elapsed_seconds": round(time.perf_counter() - qwen_embedding_started, 4),
                "vram": runtime.memory_snapshot(),
            }
            del encoded
        qwen_embedding_status["available"] = all(
            identity["model_id"] == "Qwen/Qwen3-Embedding-8B"
            for identity in qwen_identities.values()
        )
    except Exception as exc:
        qwen_embedding_status.update(
            error=f"{type(exc).__name__}",
            fallback_reason=getattr(
                __import__("preprocessing.qwen_embedding", fromlist=["_FALLBACK_REASON"]),
                "_FALLBACK_REASON",
                None,
            ),
        )
    finally:
        try:
            from preprocessing import qwen_embedding
            qwen_embedding.release_model()
        except Exception:
            pass
    model_rows["Qwen/Qwen3-Embedding-8B"] = qwen_embedding_status

    reranker_started = time.perf_counter()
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
    except Exception as exc:
        qwen_reranker_metrics = {
            "available": False,
            "error": type(exc).__name__,
            "elapsed_seconds": round(time.perf_counter() - reranker_started, 4),
            "vram": runtime.memory_snapshot(),
        }
    finally:
        try:
            from preprocessing import qwen_reranker
            qwen_reranker.release_model()
        except Exception:
            pass

    output = {"dataset_pairs": len(rows), "train_pairs": len(train_ix), "test_pairs": len(test_ix),
              "label_source": "historical GPT-verified cluster_pair_audit.json",
              "device": device,
              "cuda_available": device == "cuda",
              "models": model_rows, "thresholds": {},
              "candidate_thresholds": {},
              "qwen_reranker": qwen_reranker_metrics,
              "minimum_candidate_recall": 0.95,
              "not_evaluated": {
                  "Qwen/Qwen3.5-27B-GPTQ-Int4": "generation and 4090 fit require the deployment-compatible local inference server",
                  "GLiNER Large News v2.1": "no independently labeled location extraction set is available in the existing audits",
              }}
    for name, sims in all_similarities.items():
        threshold, train_metrics = calibrate_threshold([labels[i] for i in train_ix], sims[train_ix], minimum_precision)
        if threshold is None:
            output["thresholds"][name] = {"error": "no threshold met precision target"}
            continue
        test_metrics = scores([labels[i] for i in test_ix], sims[test_ix] >= threshold)
        output["thresholds"][name] = {"threshold": round(threshold, 4),
                                     "minimum_precision": minimum_precision,
                                     "train": train_metrics, "holdout": test_metrics}
    if qwen_embedding_status.get("available"):
        for task in ("event_title", "event_article"):
            key = f"Qwen/Qwen3-Embedding-8B:{task}"
            similarities = all_similarities.get(key)
            if similarities is None:
                continue
            threshold, train_metrics = calibrate_candidate_threshold(
                [labels[i] for i in train_ix],
                similarities[train_ix],
                minimum_recall=0.95,
            )
            if threshold is None:
                output["candidate_thresholds"][task] = {
                    "deployment_ready": False,
                    "error": "no threshold preserved the requested training recall",
                }
                continue
            holdout_metrics = scores(
                [labels[i] for i in test_ix],
                similarities[test_ix] >= threshold,
            )
            deployment_ready = holdout_metrics["recall"] >= 0.95
            record = {
                "identity": qwen_identities[task],
                "candidate_threshold": float(threshold),
                "minimum_recall": 0.95,
                "deployment_ready": deployment_ready,
                "train": train_metrics,
                "holdout": holdout_metrics,
                "label_source": "historical GPT-verified cluster_pair_audit.json",
                "selection_bias_warning": (
                    "Audited pairs were already selected by the previous retrieval pipeline."
                ),
            }
            output["candidate_thresholds"][task] = record
            if deployment_ready:
                qwen_candidate_thresholds[task] = record

    # Evaluate the specialized ModernBERT classifier on the same held-out pairs.
    from preprocessing.local_event_classifier import MODEL_ID, predict_pairs
    classifier_articles = [{"title": row["article_a"]} for row in rows] + [{"title": row["article_b"]} for row in rows]
    classifier_pairs = [(i, i + len(rows)) for i in range(len(rows))]
    started = time.perf_counter()
    try:
        predicted = predict_pairs(classifier_articles, classifier_pairs)
        probs = [row[0] for row in predicted]
        output["modernbert"] = {"model": MODEL_ID,
                                "elapsed_seconds": round(time.perf_counter() - started, 4),
                                "vram": runtime.memory_snapshot(),
                                "holdout": scores([labels[i] for i in test_ix], [probs[i] >= 0.5 for i in test_ix])}
    except Exception as exc:
        output["modernbert"] = {"model": MODEL_ID, "available": False,
                                "error": f"{type(exc).__name__}: {exc}",
                                "elapsed_seconds": round(time.perf_counter() - started, 4),
                                "vram": runtime.memory_snapshot()}
    finally:
        try:
            from preprocessing.local_event_classifier import release_model
            release_model()
        except Exception:
            pass
    output["vram_before"] = vram_before

    if write_threshold:
        if not qwen_candidate_thresholds:
            raise ValueError(
                "No Qwen embedding candidate threshold passed holdout recall; no threshold file written"
            )
        destination = runtime.MODEL_CACHE_DIR / "event_similarity_calibration.json"
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "minimum_candidate_recall": 0.95,
                    "dataset_pairs": len(rows),
                    "models": qwen_candidate_thresholds,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        output["written_threshold_file"] = str(destination)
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
                       write_threshold=args.write_threshold)
    Path(args.output).write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
