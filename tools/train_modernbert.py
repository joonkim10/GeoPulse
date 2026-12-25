"""Fine-tune ModernBERT on GeoPulse pair judgments. Run from project root."""
import argparse
import hashlib
import json
from pathlib import Path

import torch
from torch.utils.data import DataLoader
from transformers import AutoTokenizer, AutoModelForSequenceClassification


def bucket(event):
    return int(hashlib.sha256(str(event).encode()).hexdigest()[:8], 16) % 100


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--epochs", type=int, default=5)
    parser.add_argument("--batch-size", type=int, default=16)
    args = parser.parse_args()
    if args.output.exists():
        raise SystemExit("Output already exists")
    articles = {a["uuid"]: a for a in json.loads((args.run / "news.json").read_text())}
    audit = json.loads((args.run / "cluster_pair_audit.json").read_text())["comparisons"]
    splits = [[], [], []]
    seen = set()
    for row in audit:
        relation = row["relation"]
        if relation not in {"SAME_EVENT", "RELATED_EVENT", "DIFFERENT_EVENT"}:
            continue
        a, b = row["article_a_id"], row["article_b_id"]
        pair = tuple(sorted((a, b)))
        if pair in seen or a not in articles or b not in articles:
            continue
        seen.add(pair)
        def split(event):
            n = bucket(event)
            return 0 if n < 70 else 1 if n < 85 else 2
        if not row.get("event_a_id") or not row.get("event_b_id"):
            continue
        left, right = split(row["event_a_id"]), split(row["event_b_id"])
        if left != right:
            continue
        splits[left].append((articles[a]["title"], articles[b]["title"], int(relation == "SAME_EVENT")))
    for s in splits:
        if len({r[2] for r in s}) < 2:
            raise SystemExit("Insufficient examples of both classes in a split")
    print("split sizes / positives", [(len(s), sum(r[2] for r in s)) for s in splits], flush=True)
    torch.manual_seed(42)
    name = "answerdotai/ModernBERT-large"
    tokenizer = AutoTokenizer.from_pretrained(name, token=False)
    model = AutoModelForSequenceClassification.from_pretrained(
        name, num_labels=2, token=False, id2label={0: "DIFFERENT_EVENT", 1: "SAME_EVENT"},
        label2id={"DIFFERENT_EVENT": 0, "SAME_EVENT": 1},
    )
    device = "cuda" if torch.cuda.is_available() else "cpu"
    model.to(device)
    def collate(rows):
        a, b, y = zip(*rows)
        inputs = tokenizer(list(a), list(b), padding=True, truncation=True, max_length=128, return_tensors="pt")
        return {k: v.to(device) for k, v in inputs.items()}, torch.tensor(y, device=device)
    loaders = [DataLoader(s, batch_size=args.batch_size, shuffle=i == 0, collate_fn=collate)
               for i, s in enumerate(splits)]
    optimizer = torch.optim.AdamW(model.parameters(), lr=2e-5)
    positives = sum(r[2] for r in splits[0])
    negatives = len(splits[0]) - positives
    class_weights = torch.tensor([1.0, negatives / positives], device=device)
    def evaluate(loader):
        model.eval()
        probs, labels = [], []
        with torch.inference_mode():
            for x, y in loader:
                probs.extend(model(**x).logits.float().softmax(-1)[:, 1].cpu().tolist())
                labels.extend(y.cpu().tolist())
        return probs, labels
    def metrics(p, y, threshold):
        tp = sum(v >= threshold and l == 1 for v, l in zip(p, y))
        fp = sum(v >= threshold and l == 0 for v, l in zip(p, y))
        fn = sum(v < threshold and l == 1 for v, l in zip(p, y))
        precision, recall = tp / max(1, tp + fp), tp / max(1, tp + fn)
        return {"precision": precision, "recall": recall, "f1": 2*precision*recall/max(1e-9, precision+recall),
                "tp": tp, "fp": fp, "fn": fn}
    best, state, threshold = -1, None, None
    for epoch in range(args.epochs):
        model.train()
        for x, y in loaders[0]:
            optimizer.zero_grad()
            loss = torch.nn.functional.cross_entropy(model(**x).logits.float(), y, weight=class_weights)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            optimizer.step()
        p, y = evaluate(loaders[1])
        candidates = [(metrics(p, y, t), t) for t in [i/100 for i in range(50, 100, 2)]]
        score, t = max(candidates, key=lambda item: (item[0]["f1"], item[1]))
        print("epoch", epoch + 1, score, t, flush=True)
        if score["f1"] > best:
            best, threshold = score["f1"], t
            state = {k: v.detach().cpu().clone() for k, v in model.state_dict().items()}
    model.load_state_dict(state)
    p, y = evaluate(loaders[2])
    report = {"validation_f1": best, "threshold": threshold, "test": metrics(p, y, threshold),
              "split_sizes": [len(s) for s in splits], "source": str(args.run)}
    args.output.mkdir(parents=True)
    model.save_pretrained(args.output)
    tokenizer.save_pretrained(args.output)
    (args.output / "evaluation.json").write_text(json.dumps(report, indent=2))
    print("RESULT", json.dumps(report), flush=True)


if __name__ == "__main__":
    main()
