# Running GeoPulse on Replit

This project is a command-line news collection and analysis pipeline.

## Run

Start the **Run GeoPulse** workflow, or run:

```bash
python main.py
```

The pipeline fetches news RSS feeds, runs semantic filtering and event clustering, and writes JSON output under `data/raw/`.

## Logs

Intermediate output and errors are written to `data/logs/geopulse.log`. The file
rotates at 5 MB and keeps up to five backup files. The command prints only the
log file path when it finishes.

## Configuration

Event clustering requires the `OPENAI_API_KEY` secret. Add it in Replit's Secrets before running the pipeline. OpenAI usage may incur charges.

The first run may take time while the sentence-transformers models download.
