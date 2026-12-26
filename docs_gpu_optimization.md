# GeoPulse single-GPU model profile

This profile targets one RTX 4090 (24 GB VRAM) on RunPod. Replit remains the
code and mock-test environment; it must not download or run these model
weights. The pipeline loads GPU models sequentially and uses vLLM sleep mode
level 2 to discard the 27B model weights from VRAM while local encoder,
reranker, or GLiNER work runs.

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
GEOPULSE_LOCAL_LLM_PORT=8000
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
GEOPULSE_LOCAL_LLM_BASE_URL=http://127.0.0.1:8000/v1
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
| `GEOPULSE_LOCAL_LLM_BASE_URL` | unset | Backend's private local endpoint, e.g. `http://127.0.0.1:8000/v1`. |
| `GEOPULSE_LOCAL_LLM_HOST` | `127.0.0.1` | vLLM listens only on the same Pod by default; expose it only behind an authenticated private network. |
| `GEOPULSE_LOCAL_LLM_API_KEY` | unset | Matching server-side secret for the local endpoint. |
| `GEOPULSE_LOCAL_LLM_GPU_MANAGEMENT` | `1` | Coordinate vLLM sleep/wake with local GPU model leases. |
| `GEOPULSE_LOCAL_LLM_CLOUD_FALLBACK` | `1` | Permit budget-checked cloud fallback for cluster judgments. |
| `GEOPULSE_CLUSTER_REASONING` | `none` | Simple pair-judgment reasoning effort. |
| `GEOPULSE_RELATION_REASONING` | `medium` | Local reasoning mode for relationship and reconciliation checks. |
| `GEOPULSE_IMPORTANCE_MAX_CALLS` | `40` | Maximum new local importance-review requests per run. |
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

On the RunPod GPU only:

```bash
python -m preprocessing.calibrate_news_filter reviewed_news.json \
  --output data/models/semantic_filter_calibration.json \
  --min-precision 0.90
```

The script uses a deterministic holdout stratified by the human-reviewed
importance label. It writes
`deployment_ready=true` only when the holdout passes the requested precision
target. Until that file matches the loaded model/task identity, all embedding
decisions remain `REVIEW`; the bounded local verifier can accept or drop
decisive cases. Valid `UNCERTAIN` outcomes stay in review and are not retried.

For event retrieval, evaluate historical article-pair audits and write a
model-specific high-recall threshold:

```bash
python -m preprocessing.model_benchmark \
  --runs data/runs \
  --output data/model_benchmark.json \
  --write-threshold
```

The benchmark separately reports Qwen embedding and reranker results. It writes
per-task candidate thresholds only if the held-out candidate recall reaches
0.95. Candidate thresholds are tested at every distinct training similarity
score instead of a fixed grid; `data/model_benchmark.json` records per-threshold
precision/recall/F1 and the positive/negative holdout similarity distributions.
If holdout recall fails, the benchmark still completes and saves its report,
but marks threshold writing as skipped and does not change the active
calibration file. The historical judgments came from the previous pipeline and its
retrieval set, so they are not an independent gold set and can be selection
biased. Use a manually adjudicated article-pair set before treating the
threshold as a production-quality estimate. The reranker is evaluated as a
ranker; it never receives an automatic merge cutoff.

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
6. Calibrate thresholds on reviewed data and compare holdout metrics before
   enabling those threshold files.

Do not start a full production pipeline as the first GPU test. The vLLM model
card's multi-GPU example means single-4090 fit and performance remain an
explicit RunPod validation item.

Official model references:

- [Qwen3-Embedding-8B](https://huggingface.co/Qwen/Qwen3-Embedding-8B)
- [Qwen3-Reranker-8B](https://huggingface.co/Qwen/Qwen3-Reranker-8B)
- [Qwen3.5-27B-GPTQ-Int4](https://huggingface.co/Qwen/Qwen3.5-27B-GPTQ-Int4)
