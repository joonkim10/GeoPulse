"""Local lexical and entity candidate retrieval. No paid API calls."""
from collections import Counter, defaultdict
import math
import re

WORD = re.compile(r"[a-z0-9]+(?:[-'][a-z0-9]+)*", re.I)
STOP = set("""
a an the to of in on at for from by as and or but is are was were be been
being has have had will would could should can may might it its this that
these those with without over under after before about more most new
says said say report reports news what how why when where who which
""".split())
LABEL_WEIGHT = {"ORG": 1.0, "PERSON": 1.0, "EVENT": 1.0, "PRODUCT": .8,
                "FAC": .7, "GPE": .2, "LOC": .2, "NORP": .1}
NOISE_ENTITIES = {"ai", "artificial intelligence", "bill", "house", "senate",
                  "congress", "bbc", "cnbc", "reuters", "news"}


def tokens(text):
    # Split hyphenated terms as well so robotaxi-related matches robotaxi.
    return [v for v in re.findall(r"[a-z0-9]+", (text or "").casefold())
            if len(v) >= 2 and v not in STOP and not v.isdigit()]


def bm25_index(articles):
    docs = [Counter(tokens((a.get("title") or "") + " " + (a.get("incipit") or ""))) for a in articles]
    lengths = [sum(d.values()) for d in docs]
    avg = sum(lengths) / max(len(docs), 1) or 1
    postings = defaultdict(list)
    for i, doc in enumerate(docs):
        for term, tf in doc.items():
            postings[term].append((i, tf))
    n = len(docs)
    idf = {term: math.log(1 + (n - len(rows) + .5) / (len(rows) + .5))
           for term, rows in postings.items()}
    return docs, lengths, avg, postings, idf


def lexical_neighbors(articles, compatible, top_k=4):
    """Return directed ranked BM25 results; use a confidence-independent retrieval cutoff."""
    docs, lengths, avg, postings, idf = bm25_index(articles)
    ranked = {}
    for i, doc in enumerate(docs):
        scores = defaultdict(float)
        for term in doc:
            for j, tf in postings[term]:
                if i == j or not compatible(i, j):
                    continue
                scores[j] += idf[term] * tf * 2.5 / (tf + 1.5 * (.25 + .75 * lengths[j] / avg))
        ranked[i] = sorted(scores.items(), key=lambda x: (-x[1], x[0]))[:top_k]
    return ranked


def entity_neighbors(entity_rows, compatible, top_k=4):
    """Weighted shared normalized entities, with IDF and small geographic weight."""
    n = len(entity_rows)
    entries = []
    postings = defaultdict(list)
    for i, rows in enumerate(entity_rows):
        current = {}
        for item in rows:
            name = str(item.get("normalized", "")).strip().casefold()
            weight = LABEL_WEIGHT.get(item.get("label"), 0)
            if not name or name in NOISE_ENTITIES or not weight:
                continue
            current[name] = max(current.get(name, 0), weight)
        entries.append(current)
        for name, weight in current.items():
            postings[name].append((i, weight))
    ranked = {}
    for i, doc in enumerate(entries):
        scores = defaultdict(float)
        for name, weight in doc.items():
            rows = postings[name]
            rarity = math.log(1 + (n - len(rows) + .5) / (len(rows) + .5))
            for j, other_weight in rows:
                if i != j and compatible(i, j):
                    scores[j] += rarity * min(weight, other_weight)
        # Geographic-only overlap is weak and should not swamp useful ones.
        ranked[i] = sorted(((j, s) for j, s in scores.items() if s >= .20),
                           key=lambda x: (-x[1], x[0]))[:top_k]
    return ranked


def fuse_rankings(rankings, k=20):
    """Union reciprocal ranks. Keep the best rank per undirected pair per signal."""
    details = defaultdict(dict)
    for signal, rankings_by_article in rankings.items():
        for i, rows in rankings_by_article.items():
            for rank, (j, score) in enumerate(rows, 1):
                if i == j:
                    continue
                pair = (min(i, j), max(i, j))
                old = details[pair].get(signal)
                if old is None or rank < old["rank"] or (rank == old["rank"] and score > old["score"]):
                    details[pair][signal] = {"rank": rank, "score": round(float(score), 6)}
    return {pair: {"signals": signals,
                   "rrf": sum(1 / (k + s["rank"]) for s in signals.values())}
            for pair, signals in details.items()}
