# GeoPulse single-GPU model profile

This profile targets one RTX 4090 (24 GB VRAM) on RunPod. Replit remains the
code and mock-test environment; it must not download or run these model
weights. The pipeline loads GPU models sequentially and uses vLLM sleep mode
level 1 by default, offloading the 27B model weights to host memory while local
encoder, reranker, or GLiNER work runs.

Do not use level 2 with the current `Qwen/Qwen3.5-27B-GPTQ-Int4` model on vLLM
0.36.0. Its GPTQ loader removes checkpoint `qzeros` parameters after converting
weights to the runtime representation (`w_zp`), so vLLM's subsequent
`reload_weights` cannot reload the checkpoint in place. Level 1 preserves the
actual weight bytes in host memory and wakes them without checkpoint reload.

## Model flow

1. `Qwen/Qwen3-Embedding-8B` produces normalized 4096-dimensional article
   vectors for importance and event retrieval. The task, prompt role, model,
   revision, dtype, dimension, length, and text digest all distinguish cache
   entries.
2. `Qwen/Qwen3-Reranker-8B` scores only hybrid-retrieval candidate pairs.
   Its score changes candidate order only; it cannot remove a pair or merge
   events. Existing cross-article LLM verification remains the merge gate.
3. `Qwen/Qwen3.5-27B-GPTQ-Int4` runs through an OpenAI-compatible vLLM endpoint
   for same-event judgments, event relationships, reconciliation, location
   Stage 2, uncertain-importance review, and local stock inference.
4. `EmergentMethods/gliner_large_news-v2.1` remains the local location
   candidate extractor. Its ID and existing fallback to
   `EmergentMethods/gliner_medium_news-v2.1` are preserved.

The main pipeline precomputes importance and event-retrieval vectors together,
then releases the encoder before the generation server needs the GPU. Event
retrieval uses a per-task calibrated candidate floor only when a matching
calibration file is available. Without one, top-K retrieval remains
high-recall; no previous BGE similarity cutoff is reused. The Qwen reranker
does not make merge decisions.

Location resolution, stock extraction, and map-copy generation now run
sequentially. This prevents GLiNER from sharing VRAM with local Qwen generation.
The pipeline asks vLLM to sleep after the run, including failed runs. When
`use_grok=False`, the existing location cache-only behavior remains in force.

## RunPod vLLM setup

The Qwen3.5-27B-GPTQ-Int4 model card currently requires vLLM from its main
development line. On the RunPod image, install a build matching its CUDA/PyTorch
stack using the official command below. Do not install vLLM into Replit or add
it to the shared `requirements.txt`.

```bash
uv pip install vllm --torch-backend=auto \
  --extra-index-url https://wheels.vllm.ai/nightly
```

The selected Qwen3-Reranker model card documents the Sentence Transformers
`CrossEncoder` API used here. The project requires `transformers>=4.51` for
Qwen3 model registration; the existing `requirements.txt` already sets this
minimum. These compatibility checks confirm the documented APIs, not successful
weight loading on the target card.

Set these server environment variables in RunPod's server-side configuration:

```text
GEOPULSE_LOCAL_LLM_MODEL=Qwen/Qwen3.5-27B-GPTQ-Int4
GEOPULSE_LOCAL_LLM_PORT=18765
GEOPULSE_LOCAL_LLM_MAX_LENGTH=8192
GEOPULSE_LOCAL_LLM_GPU_MEMORY_UTILIZATION=0.90
GEOPULSE_LOCAL_LLM_MAX_NUM_SEQS=4
GEOPULSE_LOCAL_LLM_API_KEY=<store as a secret; do not put in shell history>
```

Then start the server in a persistent model-cache volume:

```bash
bash runpod/start_local_vllm.sh
```

Configure the GeoPulse backend on that same RunPod:

```text
GEOPULSE_LOCAL_LLM_BASE_URL=http://127.0.0.1:18765/v1
GEOPULSE_LOCAL_LLM_MODEL=Qwen/Qwen3.5-27B-GPTQ-Int4
GEOPULSE_LOCAL_LLM_API_KEY=<same server-side secret>
GEOPULSE_LOCAL_LLM_GPU_MANAGEMENT=1
GEOPULSE_LOCAL_LLM_CLOUD_FALLBACK=1
```

Keep the vLLM endpoint on a private network. The server API key is passed
through environment variables, not source code or logs. `--disable-log-requests`
prevents vLLM from printing request bodies. The API key is never returned to
the browser.

The startup profile uses tensor parallelism 1, an 8192-token context, and a
conservative sequence count. The model card's example uses multiple GPUs; the
27B GPTQ model's support and fit on a single 4090 are **not verified** by this
repository. vLLM may reject the model architecture/quantization combination or
fail during startup due to VRAM or runtime overhead. Do not treat a successful
script launch as proof of production capacity.

The 8192-token default is a low-memory smoke-test setting, not the model card's
recommended long-context configuration. Requests beyond the configured context
can fail before inference; increase it only after measuring memory headroom and
checking the largest real prompts.

## VRAM expectations

These are weight-size estimates, not measured peak allocations:

| Model | Approximate raw weights | Expected peak |
| --- | ---: | --- |
| Qwen3-Embedding-8B BF16 | ~16 GB | Higher than 16 GB after activations, CUDA context, and temporary buffers; batch starts at 2 and adapts. |
| Qwen3-Reranker-8B BF16 | ~16 GB | Higher than 16 GB after activations and buffers; batch starts at 1. |
| GLiNER Large 1B BF16 | ~2 GB | Higher than 2 GB after tokenizer/model overhead and input batch. |
| Qwen3.5-27B GPTQ INT4 | ~13.5 GB packed weights before quantization metadata | Actual vLLM allocation and KV-cache use depend on the model/runtime; a single 24 GB card may not fit it at the configured context. |

Every local model stage evicts or sleeps the previous model before loading the
next. The server's 0.90 memory fraction is a cap, not evidence that the 27B
model will fit. The RunPod measurement checklist below must record peak system
VRAM for each stage.

## Model configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `GEOPULSE_GPU_REQUIRED` | `1` | Reject local CPU model inference. Set to `0` only for an intentional CPU test. |
| `GEOPULSE_GPU_BATCH_GROW_FREE_MB` | `6000` | Minimum free VRAM before a successful batch can grow. |
| `GEOPULSE_EMBEDDING_MODEL` | `Qwen/Qwen3-Embedding-8B` | Shared importance/event encoder ID. |
| `GEOPULSE_EMBEDDING_REVISION` | `main` | Encoder Hugging Face revision; pin a commit for stable deployments. |
| `GEOPULSE_EMBEDDING_DTYPE` | `bf16` | Encoder precision (`bf16`, `fp16`, or `fp32`). |
| `GEOPULSE_EMBEDDING_DIMENSIONS` | `4096` | Normalized output dimension, capped at 4096. |
| `GEOPULSE_EMBEDDING_MAX_LENGTH` | `1024` | Encoder input length. |
| `GEOPULSE_EMBEDDING_BATCH_SIZE` | `2` | Initial encoder batch; CUDA OOM halves and retries. |
| `GEOPULSE_EMBEDDING_MAX_BATCH_SIZE` | `8` | Free VRAM and recent throughput may grow the encoder batch up to this cap. |
| `GEOPULSE_EMBEDDING_CACHE_PATH` | `data/models/qwen_embeddings.sqlite3` | Versioned embedding cache. |
| `GEOPULSE_EMBEDDING_FALLBACK_MODEL` | `BAAI/bge-large-en-v1.5` | Explicitly logged encoder fallback if Qwen cannot load. |
| `GEOPULSE_RERANKER_MODEL` | `Qwen/Qwen3-Reranker-8B` | Candidate-only cross-encoder. |
| `GEOPULSE_RERANKER_REVISION` | `main` | Reranker Hugging Face revision. |
| `GEOPULSE_RERANKER_MAX_LENGTH` | `1024` | Reranker token limit. |
| `GEOPULSE_RERANKER_BATCH_SIZE` | `1` | Initial reranker batch; CUDA OOM halves and retries. |
| `GEOPULSE_RERANKER_MAX_BATCH_SIZE` | `4` | Free VRAM and recent throughput may grow the reranker batch up to this cap. |
| `GEOPULSE_QWEN_RERANKER` | `1` | Disable only to fall back to retrieval ordering. |
| `GEOPULSE_EVENT_TOP_K` | `8` | Embedding neighbors per article and signal. |
| `GEOPULSE_EVENT_EMBEDDING_BATCH_SIZE` | `2` | Initial event-embedding batch. |
| `GEOPULSE_EVENT_LEXICAL_TOP_K` | `4` | BM25 neighbors per article. |
| `GEOPULSE_EVENT_ENTITY_TOP_K` | `4` | Common-entity neighbors per article. |
| `GEOPULSE_EVENT_MAX_TIME_GAP_HOURS` | `72` | Candidate time compatibility window. |
| `GEOPULSE_EVENT_PAIR_BATCH_SIZE` | `8` | Initial structured event-pair request size; local vLLM OOM splits it, up to two levels. |
| `GEOPULSE_MAX_API_CALLS` | `300` | Shared call ceiling for clustering, relation verification, reconciliation, and rechecks. |
| `GEOPULSE_EVENT_LLM_RETRIES` | `2` | Maximum additional cluster judgment retries. |
| `GEOPULSE_LOCAL_LLM_MAX_LENGTH` | `8192` | vLLM context length; used by the RunPod script. |
| `GEOPULSE_LOCAL_LLM_BASE_URL` | unset | Backend's private local endpoint, e.g. `http://127.0.0.1:18765/v1`. |
| `GEOPULSE_LOCAL_LLM_HOST` | `127.0.0.1` | vLLM listens only on the same Pod by default; expose it only behind an authenticated private network. |
| `GEOPULSE_LOCAL_LLM_API_KEY` | unset | Matching server-side secret for the local endpoint. |
| `GEOPULSE_LOCAL_LLM_GPU_MANAGEMENT` | `1` | Coordinate vLLM sleep/wake with local GPU model leases. |
| `GEOPULSE_LOCAL_LLM_SLEEP_LEVEL` | `1` | Level 1 offloads weights to host memory and wakes the exact saved tensors. Level 2 discards selected weights and reloads the checkpoint; it is incompatible with the current Qwen3.5 GPTQ loader. |
| `GEOPULSE_LOCAL_LLM_CLOUD_FALLBACK` | `1` | Permit budget-checked cloud fallback for cluster judgments. |
| `GEOPULSE_CLUSTER_REASONING` | `none` | Simple pair-judgment reasoning effort. |
| `GEOPULSE_RELATION_REASONING` | `medium` | Local reasoning mode for relationship and reconciliation checks. |
| `GEOPULSE_IMPORTANCE_MAX_CALLS` | `40` | Maximum new local importance-review requests per run. |
| `GEOPULSE_SEMANTIC_CALIBRATION_PATH` | `data/models/semantic_filter_calibration.json` | News importance threshold file used by both the calibrator and filter. The default follows `GEOPULSE_MODEL_CACHE`. |
| `GEOPULSE_IMPORTANCE_BATCH_SIZE` | `4` | Articles per structured importance-review request. |
| `GEOPULSE_IMPORTANCE_MAX_BATCH_SIZE` | `8` | Free VRAM and recent throughput may grow this request size; growth waits until after the first successful OOM-recovery batch. |
| `GEOPULSE_IMPORTANCE_RETRIES` | `1` | Additional retries for failed/malformed batches only. |
| `GEOPULSE_GLINER_MODEL` | `EmergentMethods/gliner_large_news-v2.1` | Preserve the configured GLiNER location model ID; medium model remains fallback. |
| `LOCATION_GLINER_BATCH_SIZE` | `8` | Initial location-extraction batch; OOM halves and retries. |
| `LOCATION_GLINER_MAX_BATCH_SIZE` | `16` | Free VRAM and recent throughput may grow the GLiNER batch up to this cap. |
| `GEOPULSE_STOCK_LOCAL_LLM` | `1` when endpoint is set | Use Qwen without browsing, grounded in the event's supplied articles. |
| `GEOPULSE_STOCK_BATCH_SIZE` | `3` | Initial number of events per stock request. |
| `GEOPULSE_STOCK_LOCAL_MAX_BATCH_SIZE` | `8` | Local stock requests may grow with available VRAM and throughput; OOM halves the batch. |
| `GEOPULSE_STOCK_MAX_CALLS` | `80` | Total stock call cap, including retries and local-to-cloud fallback calls. |
| `GEOPULSE_STOCK_RETRIES` | `1` | Additional bounded stock attempts. |
| `GEOPULSE_STOCK_LOCAL_TIMEOUT_SECONDS` | `120` | Local stock request timeout. |
| `GEOPULSE_STOCK_CLOUD_FALLBACK` | `1` | If local stock inference fails, use the existing bounded web-search request. |

`GEOPULSE_LEGACY_EMBEDDINGS=1` selects the existing MiniLM event embedding
fallback. `GEOPULSE_LEGACY_EVENT_CLASSIFIER=0` or
`GEOPULSE_USE_LOCAL_EVENT_CLASSIFIER=1` opts into the previous ModernBERT
same-event classifier. Both remain optional rollback paths; the defaults use
the Qwen retrieval/reranking plus structured generation flow.

## Threshold calibration

Do not reuse the prior BGE cutoffs. Importance and event-retrieval calibration
must use labeled data and the matching model/task identity.

For importance labels, provide at least 30 human-reviewed records in this shape:

```json
[
  {"article": {"uuid": "sample-1", "title": "Example event", "incipit": "..."}, "important": true},
  {"article": {"uuid": "sample-2", "title": "Routine item", "incipit": "..."}, "important": false}
]
```

Check the reviewed articles before allocating a GPU. The check reports label
sources and both split sizes. It exits nonzero for insufficient labels, an
invalid split or machine-only review. Records marked `ai_reviewed` need a
human decision for each article. Keep those decisions in a separate file
with `label_source` set to `human_reviewed`. Older hand-labeled lists with
just `article` and `important` are also supported.

```bash
python -m preprocessing.calibrate_news_filter reviewed_news.json --check-only
```

On the GPU host, use the production embedding configuration. Run the second
command after the check succeeds.

```bash
python -m preprocessing.calibrate_news_filter reviewed_news_human.json --check-only
python -m preprocessing.calibrate_news_filter reviewed_news_human.json --min-precision 0.90
```

The split uses a deterministic hash of the article key with a 20% holdout
fraction. Both splits must contain both labels. Threshold selection uses
training scores only. The script replaces the importance file atomically
only if both splits have predicted passes and meet the requested precision
before rounding. A fallback encoder, a failed gate or an invalid input leaves
the existing file intact. The event similarity calibration file is protected.

The filter logs the importance file path and rejection reason. A matching
query identity and deployment flag are required. New calibrations also
record and check the category document identity. Without usable thresholds,
Qwen sends articles to REVIEW. The local verifier requires one result for
each requested ID. IMPORTANT moves to PASS, NOT_IMPORTANT to DROP and
UNCERTAIN stays in REVIEW. The audit records failed attempts and their token
usage separately from valid uncertainty. Unprocessed items have no verdict.

The pipeline keeps the embedding filter as its default. Select
`--importance-mode direct_llm` to classify every collected article directly
with the configured local vLLM model; this mode does not read or require
`semantic_filter_calibration.json`. It reuses the verifier's batched JSON
Schema requests: IMPORTANT becomes PASS, NOT_IMPORTANT becomes DROP, and
UNCERTAIN remains REVIEW. The dashboard exposes the same choice for new
collection runs. Qwen event embeddings are still computed for PASS/REVIEW
articles because downstream event clustering uses them; vLLM level 1 sleep
releases its GPU weights before that embedding stage and wakes it on later
local LLM requests.

### Replay a saved collection

The filtering checkpoint reads only `news.json` from the named run. It checks
article IDs and, when present, the manifest size, count and SHA-256 digest.
It creates a new run and repeats filtering through publication. It also works
for runs stopped after collection. Omit feed selection. The admin server uses
port 8000; the local vLLM endpoint uses port 18765. It clears paid provider keys
for this command and disables cloud fallback and optional cloud review.
At eight articles per batch, 207 reviews need 26 successful calls within the
default limit of 40. Retries and smaller batches also consume that limit.

```bash
OPENAI_API_KEY='' XAI_API_KEY='' GEOPULSE_LOCAL_LLM_CLOUD_FALLBACK=0 \
  GEOPULSE_STOCK_CLOUD_FALLBACK=0 GEOPULSE_REVIEW_LLM_TRIAGE=0 \
  GEOPULSE_MAP_LOCALIZATION=0 \
  GEOPULSE_LOCAL_LLM_MODEL=Qwen/Qwen3.5-27B-GPTQ-Int4 \
  GEOPULSE_LOCAL_LLM_BASE_URL=http://127.0.0.1:18765/v1 GEOPULSE_IMPORTANCE_BATCH_SIZE=8 \
  python main.py --no-grok --start-from filtering \
  --importance-mode direct_llm \
  --source-run-id 20261226T150833Z-beda144a1173
```

Monitor `[STAGE]`, `[MODEL]`, `[CALIBRATION]` and `[IMPORTANCE]` in
`data/logs/geopulse.log`. Long stages report elapsed time every 15 seconds.
If all articles remain in REVIEW with no approval and pending decisions,
the pipeline saves `news_importance_audit.json` and `review_decisions.json`
in the new run, exits nonzero before clustering and preserves `latest.json`.
Fully rejected or dropped collections may publish zero events. A total
location analysis failure also prevents publication.

### Event retrieval calibration

Run the candidate stage alone with the existing Qwen embedding cache.

```bash
python -m preprocessing.model_benchmark --runs data/runs --calibration-only
```

The default report is a new `data/model_benchmark_calibration_*.json` file.
`GEOPULSE_EMBEDDING_CACHE_PATH` selects the SQLite cache. Use the revision,
dtype, dimensions and token limit that produced the vectors. A complete cache
works without a GPU. A miss requires CUDA and encodes only missing unique
texts with Qwen3-Embedding-8B. The command skips BGE, MiniLM, the reranker and
generation. It rejects `--write-threshold`. A full benchmark uses a temporary
cache for timing, so its JSON results alone cannot populate this cache.

The `conservative_recall` policy works in three steps.

1. Keep the seeded historical holdout for diagnostics. Remove duplicate pairs
   across the splits, including reversed pairs, giving the holdout precedence.
   For each signal take the lowest positive fit score as its inclusive floor.
   This gives 100% fit recall for both title and title plus lead.
2. Select those floors only if the **OR** reaches at least 95% recall on
   calibration. The 95%, 97% and 99% training targets remain comparisons.
   Precision, F1 and candidate counts describe the downstream workload.
   The historical holdout (`final_evaluation` in the original sweep) cannot
   select thresholds, grant deployment readiness or veto a policy.
3. Evaluate only the frozen policy on fresh reviewed pairs. The required
   independent OR recall is **at least 95%**, computed before rounding.
   Without this set the report says `pending_independent_evaluation` and
   `deployment_ready=false`. Only a full run with an explicit
   `--write-threshold` and a passing independent evaluation can install the
   two thresholds in `event_similarity_calibration.json`.

The metrics measure the embedding OR on labeled pairs. The production time
window, top-K, BM25 and entity retrieval also affect which pairs reach the
reranker. Qwen3-Reranker-8B orders candidates. In the local pipeline Qwen3.5-27B
judges whether a pair describes the same event. Neither embedding similarity
nor a reranker score can approve a merge.

#### Independent reviewed pairs

Use a separate JSON array of pairs sampled independently of the previous
retrieval pipeline. Include hard positives, related events and negatives.
Choose new events and sources of pairs before inspecting their scores.
Supply each article as an object with a title and optional `uuid`, `incipit`,
`body` and `published_at`, or as a title string with optional
`article_a_lead` and `article_b_lead` fields. The example illustrates the
format using fictional articles.

```json
[
  {
    "article_a": {"title": "Northport closes East Bridge", "incipit": "Inspectors found a cracked support."},
    "article_b": {"title": "Cracked pillar shuts East Bridge", "incipit": "Northport diverted traffic."},
    "same_event": true
  },
  {
    "article_a": "Westport approves rail link",
    "article_b": "Westport opens new ferry pier",
    "same_event": false
  }
]
```

```bash
python -m preprocessing.model_benchmark --runs data/runs --calibration-only \
  --independent-eval reviewed_pairs.json --output data/independent_recall.json
```

`--limit` applies only to historical audits. The independent file must contain
at least one positive pair and boolean labels. Validation rejects self-pairs,
duplicate pairs, conflicting labels and article IDs or normalized titles seen
in the historical audits. Reviewers must still check for the same event under
unrelated headlines. Inspect `independent_evaluation.union_or` for the counts
and Wilson interval, and `candidate_threshold_summary.overall` for the gate.
After using an evaluation set to change the policy, reserve a fresh set for
the next deployment decision.

To install a completed report later, recheck it against the current Qwen
embedding configuration and independent recall gate, then write the minimal
calibration artifact atomically:

```bash
python -m preprocessing.model_benchmark \
  --install-validated-thresholds data/independent_recall.json
```

This rejects incomplete reports, changed model identity or instructions,
non-passing independent recall, and inconsistent task thresholds. The active
`event_similarity_calibration.json` contains only each task's identity,
deployment flag, and numeric threshold; benchmark metrics stay in the source
report. `--threshold-destination` can write the generated artifact to another
path.

#### Historical miss in the 2026-12-26 v2 report

The saved `model_benchmark_rtxpro6000_v2_20261226_135114.json` report records
one OR miss among 11 positives in 131 holdout pairs. In audit run
`09cfa3cab42a`, “Watch: Why thousands of protesters have taken to streets of
Tel Aviv” focuses on the crowd and location. “Israel: Eisenkot 'won't
surrender' after violent far-right protests” leads with the prime minister's
response. The first lead describes Netanyahu calling for protests to remove
Eisenkot. The second describes his supporters making that demand in Tel Aviv.
The audit labeled this pair `SAME_EVENT`. The two leads share the actors and
demand despite the different headline angles. Neither record has a full body.

| Recorded signal | Score | Old floor | Score minus floor | 100% fit floor |
| --- | ---: | ---: | ---: | ---: |
| `event_title` | 0.545579 | 0.573875 | −0.028296 | 0.451526 |
| `event_article` | 0.547921 | 0.572378 | −0.024457 | 0.449255 |

Both old floors rejected the pair. The lower floors came from a different
positive **fit** pair about Burnham's ten-year plan. The recorded 100% fit
policy retrieved the Tel Aviv pair on both signals. In the saved sweep both
policies retrieved all 9 calibration positives. The old F1 rule preferred
10 calibration candidates over 18. On the diagnostic holdout, retrieval rose
from 10/11 to 11/11, candidates from 14 to 26 and false positives from 4 to
15. Precision fell from 71.43% to 42.31%. These are historical observations
from a repeatedly inspected set. They do not establish independent recall.
The v2 file records the task scores and leads but does not preserve the exact
encoder input strings. New runs use the production title-plus-lead formatting
and report both scores and margins for every sampled OR miss under
`candidate_policy_sweep.policies.<target>.holdout_union_false_negative_pairs`.

## Verification plan

Replit-safe tests use fake encoders/rerankers and a local mock OpenAI-compatible
server. They check cache identity separation, OOM batch reduction without
skipping inputs, JSON-schema routing, vLLM sleep/wake coordination, local stock
URL grounding, and uncertain-importance handling. They do not download model
weights, call paid APIs, launch a pipeline, or contact RunPod.

RunPod GPU validation is a separate required gate:

1. Confirm `nvidia-smi` reports exactly one RTX 4090 and the driver/CUDA runtime.
2. Start vLLM; verify `/v1/models`, a small JSON-schema request, and
   `/is_sleeping`/`/wake_up`/`/sleep?level=2`.
3. Measure model-load time, peak allocated/reserved VRAM, utilization, and
   throughput for encoder, reranker, GLiNER, and vLLM independently.
4. Confirm encoder and reranker run BF16, use adaptive batching after a
   controlled low-memory test, and release GPU allocations before the next
   stage.
5. Validate the 27B model's single-4090 startup, structured output, reasoning
   template, and level-2 sleep/wake cycle before running any full pipeline.
6. Verify the news filter on its reviewed holdout and event retrieval on a
   fresh independent set before enabling the corresponding thresholds.

Do not start a full production pipeline as the first GPU test. The vLLM model
card's multi-GPU example means single-4090 fit and performance remain an
explicit RunPod validation item.

Official model references:

- [Qwen3-Embedding-8B](https://huggingface.co/Qwen/Qwen3-Embedding-8B)
- [Qwen3-Reranker-8B](https://huggingface.co/Qwen/Qwen3-Reranker-8B)
- [Qwen3.5-27B-GPTQ-Int4](https://huggingface.co/Qwen/Qwen3.5-27B-GPTQ-Int4)
