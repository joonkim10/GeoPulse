"""Offline model regression on the latest local news snapshot. Run from project root."""

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.update(
    HF_HOME=str(ROOT / ".cache/huggingface"),
    HF_HUB_OFFLINE="1",
    GEOPULSE_MAX_API_CALLS="0",
    GEOPULSE_STOCK_EXTRACTION="0",
    GEOPULSE_REVIEW_LLM_TRIAGE="0",
    LOCATION_LLM_LIMIT="0",
    GEONAMES_USERNAME="",
    GEOPULSE_NER_LLM_LIMIT="0",
)

import main
from preprocessing import event_cluster as ec
from pipeline.integrity import read, verify_manifest
from run_logging import run_with_file_logging


def replay():
    articles = read(ROOT / "data/raw", "news")
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp)
        cache = target / "cache"
        cache.mkdir()
        if ec.CACHE_PATH.exists():
            shutil.copyfile(ec.CACHE_PATH, cache / "pairs.db")
        with (
            patch("collectors.news.fetch_news", return_value=articles),
            patch("collectors.news.fetch_public_article_bodies", return_value={}),
            patch.object(ec, "CACHE_PATH", cache / "pairs.db"),
            patch.object(ec, "get_client", side_effect=AssertionError("offline")),
            patch("openai.OpenAI", side_effect=AssertionError("offline")),
        ):
            results = []
            code = run_with_file_logging(
                lambda: results.append(main.main(use_grok=False, data_dir=target)),
                log_path=target / "run.log",
            )
        if code:
            print((target / "run.log").read_text()[-1800:])
            raise RuntimeError("replay failed")
        verify_manifest(target / "raw")
        meta = results[0]
        assert meta["api_calls"] == 0
        print(
            "Stage time and warnings",
            {
                k: (v["duration_seconds"], v.get("warnings", 0))
                for k, v in meta["stages"].items()
            },
        )
        print("Local locations", meta["stages"]["locations"]["statistics"])
        print(
            json.dumps(
                {
                    k: meta[k]
                    for k in (
                        "counts",
                        "integrity",
                        "duration_seconds",
                        "cache_hit_rates",
                        "warnings",
                        "api_calls",
                    )
                }
            )
        )
        for group in ("semantic_filtered_news", "review_news", "dropped_news"):
            for a in read(target / "raw", group):
                if any(
                    word in a["title"]
                    for word in (
                        "capital raise",
                        "Cocaine consumption",
                        "CD sales",
                        "TikTok fined",
                    )
                ):
                    print(a["status"], a["category"], a["title"])


if __name__ == "__main__":
    replay()
