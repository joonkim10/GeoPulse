# Running GeoPulse on Replit

This project collects RSS news, filters articles, groups related events, and
extracts named entities from the resulting event clusters.

## Run

Start the **Run GeoPulse** workflow to open the admin page in the Replit preview.
Select one or more RSS feeds and choose whether to use Grok web search, then
confirm to start a pipeline run. A run calls RSS sources, optionally Grok, and
OpenAI, and overwrites generated JSON files under `data/raw/`.
The pipeline writes clustered events to `clustered_events.json` and the
entity-enriched result to `entity_enriched_events.json`.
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

Use `--no-grok` to collect only from RSS feeds.

The admin server is intended for the Replit development preview. It has no login;
do not expose it through a public deployment without adding authentication.

## Public frontend

The public GeoPulse event atlas lives in `frontend/` and reads a safe, read-only
projection of the current `entity_enriched_events.json` and
`event_relationships.json` files from `GET /api/public/data`. It excludes article
bodies and internal scoring fields. Relationship records retain their article-pair
verification level and any recorded conflicting claims; they are not presented as
fully verified event-level conclusions. Locations are plotted only when numeric
coordinates are present.

The development workflow continues to open the admin page. Publishing is
configured to run `python frontend_server.py`, so the published root serves only
the public frontend and does not expose the unauthenticated admin routes.

## Logs

Intermediate output and errors are written to `data/logs/geopulse.log`. The file
rotates at 5 MB and keeps up to five backup files. The command prints only the
log file path when it finishes. The admin page displays the latest log lines,
pipeline counts, API calls, token usage, and the estimated cost recorded by the
latest audit output.

## Configuration

Event clustering requires the `OPENAI_API_KEY` secret. Add it in Replit's Secrets before running the pipeline. OpenAI usage may incur charges.

News collection supplements the selected RSS feeds with Grok web search by default. The admin page can turn it off per run, or use `--no-grok` from the shell. When enabled, Grok results are kept only when their article URLs appear in search citations and their publication dates are recent. If the `XAI_API_KEY` secret is missing or the request fails, collection continues with RSS results. Grok usage may incur charges.

The first run may take time while the sentence-transformers models download.
