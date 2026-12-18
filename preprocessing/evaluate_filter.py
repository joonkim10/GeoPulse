"""Score PASS vs other decisions separately for reviewed and provisional labels."""

import json
from pathlib import Path
from collections import Counter


def evaluate(rows, predictions, source="human"):
    counts = Counter()
    categories = {}
    for row in rows:
        if row["label_source"] != source:
            continue
        if type(row["relevant"]) is not bool:
            raise ValueError("Boolean relevance label required")
        actual = predictions[row["article"]["uuid"]]
        positive = actual["status"] == "passed"
        counts[
            ("t" if positive == row["relevant"] else "f") + ("p" if positive else "n")
        ] += 1
        categories.setdefault(row["category"], Counter())[actual["category"]] += 1
    tp, tn, fp, fn = (counts[k] for k in ("tp", "tn", "fp", "fn"))

    def ratio(x, n):
        return x / n if n else None

    return dict(
        label_source=source,
        n=sum(counts.values()),
        precision=ratio(tp, tp + fp),
        recall=ratio(tp, tp + fn),
        f1=ratio(2 * tp, 2 * tp + fp + fn),
        false_positive_rate=ratio(fp, fp + tn),
        false_negative_rate=ratio(fn, fn + tp),
        confusion_matrix=[[tn, fp], [fn, tp]],
        category_matrix=categories,
    )


if __name__ == "__main__":
    from preprocessing.semantic_filter import analyze_news

    rows = json.loads(Path("test/fixtures/classification.json").read_text())
    groups = analyze_news([r["article"] for r in rows], show_all=False)
    predictions = {a["uuid"]: a for group in groups.values() for a in group}
    for source in ("human", "automatic"):
        print(json.dumps(evaluate(rows, predictions, source), ensure_ascii=False))
