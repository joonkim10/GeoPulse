"""Calibrate Qwen news-pass thresholds from human-reviewed article labels."""

import argparse
import hashlib
import json
from pathlib import Path

import numpy as np

from preprocessing import qwen_embedding
from preprocessing import semantic_filter


def _metrics(labels, predicted):
    true_positive = int(np.logical_and(labels, predicted).sum())
    false_positive = int(np.logical_and(~labels, predicted).sum())
    false_negative = int(np.logical_and(labels, ~predicted).sum())
    precision = true_positive / max(1, true_positive + false_positive)
    recall = true_positive / max(1, true_positive + false_negative)
    return {
        "precision": round(precision, 4),
        "recall": round(recall, 4),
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


def calibrate(rows, *, min_precision=0.90, holdout_fraction=0.2, min_examples=30):
    if len(rows) < min_examples:
        raise ValueError(f"Need at least {min_examples} verified labeled articles")
    articles = [row["article"] for row in rows]
    labels = np.asarray([bool(row["important"]) for row in rows], dtype=bool)
    if len(np.unique(labels)) != 2:
        raise ValueError("Labeled data must contain both important and unimportant articles")
    scored = semantic_filter.score_articles(articles)
    holdout_mask = np.asarray(
        [_holdout(article, index, holdout_fraction) for index, article in enumerate(articles)],
        dtype=bool,
    )
    train_mask = ~holdout_mask
    if len(np.unique(labels[holdout_mask])) < 2 or len(np.unique(labels[train_mask])) < 2:
        raise ValueError("Both labels must be represented in train and holdout sets")
    probabilities = np.asarray([row["relevance_prob"] for row in scored])
    margins = np.asarray([row["semantic_margin"] for row in scored])

    candidates = []
    for probability_threshold in np.linspace(0.5, 0.999, 101):
        for margin_threshold in np.linspace(-0.1, 0.2, 61):
            predicted = (probabilities[train_mask] >= probability_threshold) & (
                margins[train_mask] >= margin_threshold
            )
            metrics = _metrics(labels[train_mask], predicted)
            if metrics["predicted_pass"] == 0 or metrics["precision"] < min_precision:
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
        deployment_ready = False
        chosen_prob, chosen_margin = 1.0, 1.0
        train_metrics = _metrics(labels[train_mask], np.zeros(train_mask.sum(), dtype=bool))
    else:
        _, _, chosen_prob, chosen_margin, train_metrics = max(candidates)
        train_prediction = (probabilities[train_mask] >= chosen_prob) & (
            margins[train_mask] >= chosen_margin
        )
        holdout_prediction = (probabilities[holdout_mask] >= chosen_prob) & (
            margins[holdout_mask] >= chosen_margin
        )
        holdout_metrics = _metrics(labels[holdout_mask], holdout_prediction)
        deployment_ready = (
            train_metrics["precision"] >= min_precision
            and holdout_metrics["precision"] >= min_precision
            and holdout_metrics["predicted_pass"] > 0
        )
    if candidates:
        holdout_prediction = (probabilities[holdout_mask] >= chosen_prob) & (
            margins[holdout_mask] >= chosen_margin
        )
        holdout_metrics = _metrics(labels[holdout_mask], holdout_prediction)
    else:
        holdout_metrics = _metrics(
            labels[holdout_mask],
            np.zeros(holdout_mask.sum(), dtype=bool),
        )
    return {
        "schema_version": 1,
        "identity": qwen_embedding.model_identity("importance_query"),
        "deployment_ready": deployment_ready,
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
        "labeled_count": len(rows),
        "train_count": int(train_mask.sum()),
        "holdout_count": int(holdout_mask.sum()),
        "train_metrics": train_metrics,
        "holdout_metrics": holdout_metrics,
        "positive_count": int(labels.sum()),
        "negative_count": int((~labels).sum()),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("labeled_json", type=Path)
    parser.add_argument(
        "--output",
        type=Path,
        default=qwen_embedding.CACHE_PATH.parent / "semantic_filter_calibration.json",
    )
    parser.add_argument("--min-precision", type=float, default=0.90)
    parser.add_argument("--holdout-fraction", type=float, default=0.2)
    args = parser.parse_args()
    rows = json.loads(args.labeled_json.read_text(encoding="utf-8"))
    if not isinstance(rows, list) or any(
        not isinstance(row, dict)
        or not isinstance(row.get("article"), dict)
        or type(row.get("important")) is not bool
        for row in rows
    ):
        raise ValueError(
            "Input must be [{\"article\": {...}, \"important\": true|false}, ...]"
        )
    try:
        result = calibrate(
            rows,
            min_precision=args.min_precision,
            holdout_fraction=args.holdout_fraction,
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
    finally:
        semantic_filter.load_engine.cache_clear()
        qwen_embedding.release_model()


if __name__ == "__main__":
    main()
