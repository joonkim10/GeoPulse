# Running GeoPulse on Replit

This project collects RSS news, filters articles, groups related events, and
extracts named entities from the resulting event clusters.

## Run

Start the **Run GeoPulse** workflow to open the public GeoPulse demo in the Replit preview.
The map uses local illustrative events and OpenStreetMap tiles; it does not read
pipeline data or call admin APIs. Use `/admin` to open the existing operations
dashboard in the development preview.
Select one or more RSS feeds and choose whether to use Grok, then
choose whether to generate Korean map titles and descriptions before confirming
the pipeline run. Disabling map localization prevents new GPT calls and allows
cached copy only. A run calls RSS sources, optionally Grok, and OpenAI. Each run
writes to `data/runs/{run_id}/`. After cross-file validation
and SHA-256 checks, the pipeline publishes `manifest.json` and atomically
updates `data/runs/latest.json`. The previous pointer survives a failed run.
The admin download allowlist covers a subset of the files in the run manifest.
Open **JSON 다운로드** in the admin navigation to download completed files.
Only the generated JSON outputs are exposed. Files can also be previewed in the
browser up to 2 MB; preview and download pause while a run is active.
The **소스 코드** page is read-only and exposes a curated source-file allowlist;
it does not expose `.env` files, generated data, or logs, and masks common
credential-like strings before returning source content. Its ZIP download keeps
the allowed directory structure and applies the same masking.

To run the pipeline from the shell instead:

```bash
python main.py
```

Select specific feeds from the shell by repeating `--feed-id`:

```bash
python main.py --feed-id BBC:world --feed-id CNA:business
```

Use `--no-grok` to collect only from RSS feeds and use local rules and cached
results for locations. It does not disable the separate GPT-6 Luna stock analysis.
Other analysis stages still use OpenAI.

You can restart analysis from a checkpoint using the latest published run as input:

```bash
python main.py --start-from clustering --source-run-id <latest_run_id>
python main.py --start-from location --source-run-id <latest_run_id>
python main.py --start-from stock_extraction --source-run-id <latest_run_id>
python main.py --start-from map_localization --source-run-id <latest_run_id>
```

`clustering` reuses that run's collected and filtered articles, then reruns
clustering and every downstream stage. `location` reuses its final enriched
events and reruns location, stock extraction, and Korean map-copy generation.
`stock_extraction` reuses location-enriched events and reruns stock extraction,
recent stock prices, and map-copy generation. `map_localization` reruns only Korean map-copy
generation. Checkpoint inputs must be the latest published run and pass manifest
and artifact-integrity checks. Each checkpoint creates a new run directory; the
source run stays unchanged, and the latest pointer changes only after the new
run passes validation. The admin page offers all four checkpoints and displays
the source run ID before execution.

The combined development server serves the public demo and operations dashboard.
It reads the deployment port from `PORT` and keeps the Replit preview on port
5000 by default. The `/admin` screen uses the shared-password login; configure
`GEOPULSE_ADMIN_PASSWORD_HASH` and
`GEOPULSE_ADMIN_PASSWORD_SESSION_SECRET` in Replit Secrets. Authentication is
required by default; set `GEOPULSE_ADMIN_AUTH_REQUIRED=0` only for a trusted
local development environment. The independent Vercel dashboard uses the same
password hash in Vercel and the same session secret in Vercel and the analysis
backend. The separate `admin_dashboard/server.py` service continues to use
Auth0. For independent dashboard and RunPod deployment, follow the
service-specific instructions in `README.md` and `docs_admin_auth.md`.
Independent dashboard hosts may also set `RUNPOD_API_KEY` and `RUNPOD_POD_ID`
to manage an existing Pod; never put the API key in client code or logs. Pod
stop and restart require typing `STOP`, and pipeline execution remains disabled
until the backend Health Check succeeds. Open `/runpod-setup` for server-side
configuration presence and a read-only RunPod/backend connection check;
credentials are never entered there.

## Event analysis

After clustering and entity extraction, the pipeline verifies candidate links,
reviews duplicate events, and rechecks links affected by each merge. Location
resolution and optional stock extraction use the final event IDs. For full,
clustering and location runs, location resolution and GPT-6 Luna stock
extraction start together. Luna receives an isolated copy of the final events
and verified links without a resolved `primary_location`. A stock-only
checkpoint still uses the saved location. Map copy runs once after location
resolution. Price history starts as soon as stock extraction finishes.
Both branches must finish before validation and publication.

The admin dashboard reads per-stage status and elapsed time from the current
run via `/api/admin/state`. Progress snapshots in `data/logs/analysis/` are
separate from the published artifacts. Runs without a snapshot show a preview
of the selected checkpoint's stages when idle.

- `event_relationships.json` contains confirmed links with evidence from both
  events. `verified_event_relationships.json` contains the corresponding model
  decisions. Candidate judgments and failures are in
  `event_relationship_verification_audit.json`.
- `event_merge_review.json` lists remaining same-event judgments. In
  `cluster_reconciliation_audit.json`, historical `source_cluster_ids` resolve
  through `event_id_map` to current event IDs. `clustered_events.json` and
  `entity_enriched_events.json` use the final graph.
- `GEOPULSE_VERIFY_EVENT_RELATIONSHIPS` defaults to 1. Disabling verification
  leaves the final graph empty. `GEOPULSE_RECONCILIATION_MAX_ROUNDS` defaults
  to 3, with 0 disabling merges. Clustering, verification, reconciliation
  and rechecks share `GEOPULSE_MAX_API_CALLS` (default 300). Location fallback
  keeps its [separate limits](docs_location_resolution.md).
- Location extraction first finds candidates locally with
  `EmergentMethods/gliner_medium_news-v2.1`, then applies the local gazetteer,
  evidence, and geocoding checks. Only unresolved candidates continue to the
  existing external LLM fallback stages. The first model download comes from
  Hugging Face and is cached locally. `LOCATION_LLM_LIMIT=0` disables new
  location API requests independently of news and stock searches.
- Stock extraction runs by default after final event clustering using OpenAI
  `gpt-6-luna` with medium reasoning and required web search. It uses
  `OPENAI_API_KEY`; the admin Grok toggle does not disable this stage.
  `GEOPULSE_STOCK_EXTRACTION=0` disables it. `GEOPULSE_STOCK_MAX_CALLS`
  defaults to 80 including retries. A limit of 0 permits only cache hits.
  `GEOPULSE_STOCK_TTL_HOURS` defaults to 24. GPT returns each selected company's
  rationale in both `reason` (compatibility) and `selection_reason` fields.
  GeoPulse no longer independently verifies listing or citation evidence, so
  these new results remain `UNVERIFIED` even when a price lookup succeeds.
- Immediately after related-stock extraction, `stock_price_history.json` records
  adjusted closes for the five most recently completed sessions and the
  change from the first to the last chart point. `exchange-calendars` supplies
  XNYS (NASDAQ/NYSE) and XKRX (KOSPI/KOSDAQ) session dates and close times.
  The sixth session supplies the prior close for the first daily change.
  When the last close or an isolated close is missing, the stage makes
  one additional adjusted daily request for that exchange date. Missing
  sessions remain gaps, and incomplete results are not cached.
  When Yahoo supplies a timestamped regular-session price for the latest
  session, `regular_market_quote` stores its `price` and `as_of` separately.
  This price can be newer than the last available adjusted close and is
  excluded from all daily and period change calculations.
  It deduplicates Yahoo symbols across events. Luna selections
  qualify when the symbol matches a supported exchange (NASDAQ, NYSE, KOSPI
  `.KS` or KOSDAQ `.KQ`). Legacy `VERIFIED` symbols remain eligible. Successful
  results are cached for six hours or until the next exchange close, whichever
  comes first. Set `GEOPULSE_YFINANCE_ENABLED=0` to disable lookups,
  `GEOPULSE_YFINANCE_MAX_TICKERS` to cap distinct uncached tickers (default 100),
  `GEOPULSE_YFINANCE_WORKERS` to control parallel requests (default 3), or
  `GEOPULSE_YFINANCE_CACHE_TTL_HOURS` to change the cache lifetime (default 6).
  `GEOPULSE_YFINANCE_TIMEOUT_SECONDS` defaults to 15. The JSON is available from
  the admin download catalog. Quotes come from Yahoo Finance via yfinance and may
  be missing for delisted, unsupported, or recently listed symbols.
- `event_stock_relations.json` lists company, ticker, exchange, relevance,
  rationale and sources by event. A price match does not confirm that the
  symbol belongs to the company selected by Luna.
  `stock_extraction_audit.json` distinguishes disabled or failed searches
  from completed searches with no matches. Both files are available in the
  admin JSON downloads.
- After location resolution, the pipeline creates `map_display_events.json`
  with Korean titles and descriptions for events with one validated map venue.
  It uses OpenAI `gpt-6-luna`, reuses successful translations from the shared
  cache, and defaults to at most 40 API calls per run. Set
  `GEOPULSE_MAP_LOCALIZATION=0` to skip new generation or
  `GEOPULSE_MAP_LOCALIZATION_MAX_CALLS=0` to allow cache hits only. This artifact
  is downloadable in the admin JSON page; the public demo map remains separate.
  The admin run controls expose a per-run toggle; turning it off still permits
  cache hits but sends no new localization calls.

## Logs

Intermediate output and errors are written to `data/logs/geopulse.log`. The file
rotates at 5 MB and keeps up to five backup files. The command prints only the
log file path when it finishes. The admin page displays the latest log lines,
pipeline counts, API calls, token usage, and the estimated cost recorded by the
latest audit output.

## Configuration

Event clustering requires the `OPENAI_API_KEY` secret. Add it in Replit's Secrets before running the pipeline. OpenAI usage may incur charges.

News collection supplements the selected RSS feeds with Grok web search by default. The admin page can turn off Grok calls per run, or use `--no-grok` from the shell. When enabled, Grok results are kept only when their article URLs appear in search citations and their publication dates are recent. If the `XAI_API_KEY` secret is missing, collection continues with RSS results and any location requests requiring Grok report a configuration error. Grok usage may incur charges.

The first run may take time while the sentence-transformers models download.

### Local GPU models

On the planned 24 GB CUDA host, the clustering and location stages lazily load
`BAAI/bge-large-en-v1.5`, `Juanillaberia/articles-pairs-event-detection`, and
`EmergentMethods/gliner_large_news-v2.1`. Hugging Face downloads are cached in
`data/models/huggingface` by default and survive process restarts on persistent
storage. Each stage releases its CUDA allocations when finished. Set
`GEOPULSE_MODEL_CACHE` to another persistent disk path if desired.

The embedding stage regenerates article embeddings on every clustering run,
so changing to BGE does not reuse old MiniLM vectors. Existing behavior can be
restored with `GEOPULSE_LEGACY_EMBEDDINGS=1` and
`GEOPULSE_LEGACY_EVENT_CLASSIFIER=1`. Set `GEOPULSE_LOCAL_MODELS=0` to use
legacy embedding and GLiNER models. ModernBERT is the first pair classifier.
Pairs with probabilities between `GEOPULSE_EVENT_DIFFERENT_THRESHOLD` (0.20)
and `GEOPULSE_EVENT_SAME_THRESHOLD` (0.80) are sent to the existing GPT-6 Luna
verifier. Batch size and max length can be set with `GEOPULSE_EVENT_BATCH_SIZE`
and `GEOPULSE_EVENT_MAX_LENGTH`.

Qwen3.5-9B is available to the event relationship verification stage through an
OpenAI-compatible local endpoint. Configure `GEOPULSE_LOCAL_LLM_BASE_URL`
(for example `http://127.0.0.1:8000/v1`) and `GEOPULSE_LOCAL_LLM_MODEL` to the
served model name. When no local endpoint is configured, the existing GPT-6
Luna client is used. Event-pair gray-zone verification continues to use GPT-6
Luna.

Run the local model benchmark on the GPU host with:

```bash
python -m preprocessing.model_benchmark --runs data/runs --output data/model_benchmark.json --write-threshold
```

The benchmark compares the BGE and legacy embedding models and ModernBERT
against historical GPT-verified cluster pair audits. It tunes the similarity
threshold on a training split at a 0.90 minimum precision target, reports
holdout metrics, elapsed time, and peak VRAM, then writes a model-specific
threshold to the persistent model cache. The historical GPT judgments are
useful labels but are not an independently adjudicated gold set. A stricter
comparison can use a separately reviewed pair set before writing the deployed
threshold.
