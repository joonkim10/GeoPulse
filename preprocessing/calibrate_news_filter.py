"""Calibrate Qwen news-pass thresholds from human-reviewed article labels."""

import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path

import numpy as np

from preprocessing import qwen_embedding
from preprocessing import semantic_filter
from pipeline.run_context import atomic_write_json


def _metrics(labels, predicted):
    true_positive = int(np.logical_and(labels, predicted).sum())
    false_positive = int(np.logical_and(~labels, predicted).sum())
    false_negative = int(np.logical_and(labels, ~predicted).sum())
    precision = true_positive / max(1, true_positive + false_positive)
    recall = true_positive / max(1, true_positive + false_negative)
    f1 = 2 * true_positive / max(1, 2 * true_positive + false_positive + false_negative)
    return {
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "f1": round(f1, 4),
        "true_positive": true_positive,
        "false_positive": false_positive,
        "false_negative": false_negative,
        "predicted_pass": int(predicted.sum()),
    }


def _holdout(article, index, fraction):
    seed = str(
        article.get("uuid")
        or article.get("article_id")
        or article.get("original_url")
        or article.get("title")
        or index
    )
    value = int(hashlib.sha256(seed.encode("utf-8")).hexdigest()[:8], 16) / 0xFFFFFFFF
    return value < fraction


def check_dataset(rows, *, holdout_fraction=0.2, min_examples=30):
    """Check the existing reviewed-article contract before touching the encoder."""
    if not 0 < holdout_fraction < 1:
        raise ValueError("holdout_fraction must be between 0 and 1")
    if not isinstance(rows, list):
        raise ValueError("Expected a JSON list of reviewed articles")
    seen_ids, seen_titles = set(), set()
    sources = Counter()
    for index, row in enumerate(rows, 1):
        if not isinstance(row, dict) or type(row.get("important")) is not bool:
            raise ValueError(f"Row {index} needs a boolean important label")
        article = row.get("article")
        if not isinstance(article, dict) or not isinstance(article.get("title"), str):
            raise ValueError(f"Row {index} needs an article with a title")
        title = " ".join(article["title"].casefold().split())
        key = str(article.get("uuid") or article.get("article_id") or article.get("original_url") or "").strip()
        if not title or not isinstance(article.get("incipit") or "", str):
            raise ValueError(f"Invalid title or incipit in row {index}")
        if title in seen_titles or (key and key in seen_ids):
            raise ValueError(f"Duplicate reviewed article in row {index}")
        seen_titles.add(title)
        seen_ids.add(key)
        # Legacy hand-labeled lists contain just article and important.
        sources[str(row.get("label_source", "unspecified")).strip().lower()] += 1

    labels = np.asarray([row["important"] for row in rows], dtype=bool)
    holdout_mask = np.asarray(
        [_holdout(row["article"], index, holdout_fraction) for index, row in enumerate(rows)],
        dtype=bool,
    )
    train_mask = ~holdout_mask
    issues = []
    if len(rows) < min_examples:
        issues.append(f"Need at least {min_examples} verified labeled articles")
    if set(sources) - {"unspecified", "manual", "human", "human_reviewed"}:
        issues.append("Human review required for non-human or unknown label sources")
    if len(np.unique(labels[holdout_mask])) < 2 or len(np.unique(labels[train_mask])) < 2:
        issues.append("Both labels must be represented in train and holdout sets")
    return {
        "labeled_count": len(rows), "label_sources": dict(sources),
        "positive_count": int(labels.sum()), "negative_count": int((~labels).sum()),
        "train_count": int(train_mask.sum()), "holdout_count": int(holdout_mask.sum()),
        "train_positive": int(labels[train_mask].sum()),
        "holdout_positive": int(labels[holdout_mask].sum()),
        "ready_for_calibration": not issues, "issues": issues,
    }, labels, holdout_mask


def _meets_precision(metrics, target):
    return metrics["predicted_pass"] > 0 and (
        metrics["true_positive"] / metrics["predicted_pass"] >= target
    )


def calibrate(rows, *, min_precision=0.90, holdout_fraction=0.2, min_examples=30):
    if not 0 < min_precision <= 1:
        raise ValueError("min_precision must be in (0, 1]")
    dataset, labels, holdout_mask = check_dataset(
        rows, holdout_fraction=holdout_fraction, min_examples=min_examples
    )
    if dataset["issues"]:
        raise ValueError("; ".join(dataset["issues"]))
    expected_model = qwen_embedding.configured_model_id()
    if not expected_model.startswith("Qwen/Qwen3-Embedding"):
        raise ValueError("News calibration requires a Qwen3 embedding model")
    scored = semantic_filter.score_articles([row["article"] for row in rows])
    identity = qwen_embedding.model_identity("importance_query")
    if identity["model_id"] != expected_model:
        raise ValueError("Refusing to calibrate a fallback embedding model")
    train_mask = ~holdout_mask
    probabilities = np.asarray([row["relevance_prob"] for row in scored])
    margins = np.asarray([row["semantic_margin"] for row in scored])
    if len(scored) != len(rows) or not np.isfinite([probabilities, margins]).all():
        raise ValueError("Invalid importance scores")

    candidates = []
    for probability_threshold in np.linspace(0.5, 0.999, 101):
        for margin_threshold in np.linspace(-0.1, 0.2, 61):
            predicted = (probabilities[train_mask] >= probability_threshold) & (
                margins[train_mask] >= margin_threshold
            )
            metrics = _metrics(labels[train_mask], predicted)
            if not _meets_precision(metrics, min_precision):
                continue
            candidates.append(
                (
                    metrics["recall"],
                    metrics["precision"],
                    probability_threshold,
                    margin_threshold,
                    metrics,
                )
            )
    if not candidates:
        raise ValueError("No pass threshold met the training precision target")
    _, _, chosen_prob, chosen_margin, train_metrics = max(candidates)
    holdout_prediction = (probabilities[holdout_mask] >= chosen_prob) & (
        margins[holdout_mask] >= chosen_margin
    )
    holdout_metrics = _metrics(labels[holdout_mask], holdout_prediction)
    return {
        **dataset,
        "schema_version": 1,
        "identity": identity,
        "document_identity": qwen_embedding.model_identity("importance_document", prompt_role="Document"),
        "deployment_ready": _meets_precision(holdout_metrics, min_precision),
        "thresholds": {
            "pass_prob": float(chosen_prob),
            "min_margin": float(chosen_margin),
            # Low-confidence items remain for bounded LLM/human review.
            "drop_prob": -1.0,
            "floor": -1.0,
            "min_peak": 0.0,
            "min_title_words": 0,
        },
        "min_precision_target": float(min_precision),
        "train_metrics": train_metrics,
        "holdout_metrics": holdout_metrics,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("labeled_json", type=Path)
    parser.add_argument(
        "--output",
        type=Path,
        default=semantic_filter.calibration_path(),
    )
    parser.add_argument("--check-only", action="store_true",
                        help="Check labels and split without model inference or writes")
    parser.add_argument("--min-precision", type=float, default=0.90)
    parser.add_argument("--holdout-fraction", type=float, default=0.2)
    args = parser.parse_args()
    rows = json.loads(args.labeled_json.read_text(encoding="utf-8"))
    if args.check_only:
        summary, _, _ = check_dataset(rows, holdout_fraction=args.holdout_fraction)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        if not summary["ready_for_calibration"]:
            raise SystemExit(1)
        return
    target = args.output.resolve()
    if (target == args.labeled_json.resolve() or target == qwen_embedding.CACHE_PATH.resolve()
            or target.name == "event_similarity_calibration.json" or args.output.is_symlink()):
        parser.error("Choose a separate news importance calibration output file")
    try:
        result = calibrate(
            rows,
            min_precision=args.min_precision,
            holdout_fraction=args.holdout_fraction,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if not result["deployment_ready"]:
            parser.error("Holdout precision target not met. No thresholds written.")
        atomic_write_json(args.output, result)
        print(f"[CALIBRATION] importance path={args.output} status=written")
    finally:
        semantic_filter.load_engine.cache_clear()
        if qwen_embedding.peek_model() is not None:
            qwen_embedding.release_model()


if __name__ == "__main__":
    main()
