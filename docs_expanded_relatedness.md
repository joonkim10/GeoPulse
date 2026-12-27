# Expanded Luna relatedness (exploratory)

This independent workflow preserves the original same-event clustering and strict
causal verification. It does not use GPU/vLLM. Model: gpt-6-luna only.

Dry-run (no API requests), choose a new output directory:

```bash
python -m analysis.run_exploratory_relatedness \
  --source data/runs/20261227T065758Z-dff55f105414 \
  --out data/experiments/expanded-preview
```

To actually analyze and produce an FTP-ready events.json using an existing snapshot
from the same source run (including stocks), select a new output directory:

```bash
GEOPULSE_CAUSAL_MAX_COST_USD=0.25 python -m analysis.run_exploratory_relatedness \
  --source data/runs/20261227T065758Z-dff55f105414 \
  --snapshot data/public_exports/20261227T105050Z-luna-relatedness-stocks/events.json \
  --out data/experiments/expanded-luna --execute
```

The default candidate union uses legacy pairs + per-event top 8 + top 5 per known
continent pair. Candidate scores combine entities, specific topical signals,
cross-channel bridges and inverse-frequency lexical overlap; this is not an
embedding threshold change. Unknown locations remain unknown. Candidate scoring
is exhaustive quadratic over events; intended for bounded current-news runs.
No geographic quota forces a positive link. The original 71-event dataset yields
467 candidates versus 117 previously, out of 2485 possible pairs.

The prompt and schema separate significance (STRONG/MEDIUM/WEAK) from verdict.
Quote validation only normalizes typography and whitespace, restores the exact
source substring and requires correct endpoint article IDs. Status records
candidate, processed, non-NONE, validated and exported counts and regional
breakdowns. Every output link is marked experimental and not event-level verified;
REVIEW is dashed independently of strength. The exporter preserves stock data,
recomputes virtual nodes, and does not replace production events.json. A partial
analysis will not export. No automatic retries or resume are implemented: retain
judgments.jsonl for inspection and use a fresh output directory for a rerun.
