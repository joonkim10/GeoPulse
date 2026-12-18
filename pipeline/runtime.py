"""One writer per data root. Stage all raw outputs, then swap directories on Linux."""

import ctypes
import fcntl
import json
import logging
import os
import shutil
import tempfile
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path

ACTIVE = ContextVar("pipeline", default=None)
RUN_ID = ContextVar("run_id", default=None)
DATA = Path(__file__).resolve().parents[1] / "data"


def now():
    return datetime.now(timezone.utc).isoformat()


def output(default):
    run = ACTIVE.get()
    return run.directory if run else default


def metric(**fields):
    run = ACTIVE.get()
    if run:
        run.stage.update(fields)


def write(path, payload):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False),
        encoding="utf8",
    )
    tmp.replace(path)


def publish(directory, raw):
    if not raw.exists():
        directory.rename(raw)
        return
    # RENAME_EXCHANGE leaves the old generation at the temporary path, even
    # if the process stops immediately after the syscall.
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.renameat2(-100, os.fsencode(directory), -100, os.fsencode(raw), 2):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


class Run:
    def __init__(self, root, directory):
        self.directory = directory
        self.progress = root / "logs" / "pipeline_status.json"
        self.progress.parent.mkdir(exist_ok=True)
        self.start = time.monotonic()
        self.meta = dict(
            schema_version=1,
            run_id=RUN_ID.get()
            or os.getenv("GEOPULSE_RUN_ID")
            or uuid.uuid4().hex[:12],
            started_at=now(),
            status="running",
            stages={},
            warnings=0,
            errors=0,
        )
        self.stage = {}

    def begin(self, name, count):
        if self.stage:
            self.finish(count)
        self.meta["current_stage"] = name
        self.stage = self.meta["stages"][name] = dict(input_count=count)
        self.tick = time.monotonic()
        write(self.progress, self.meta)
        print(f"[STAGE] {name} input={count}")

    def finish(self, count):
        self.stage.update(
            output_count=count, duration_seconds=round(time.monotonic() - self.tick, 4)
        )
        self.stage = {}

    def end(self, status):
        self.meta.update(
            status=status,
            finished_at=now(),
            duration_seconds=round(time.monotonic() - self.start, 4),
        )

    def summarize(self):
        from pipeline.integrity import read

        def get(name):
            return read(self.directory, name)

        review = get("review_decisions")
        merge = get("cluster_reconciliation_audit")
        rel = get("event_relationship_verification_audit")["statistics"]
        geo = get("location_extraction_audit")["statistics"]
        cluster = get("cluster_pair_audit")["statistics"]
        llm = review["llm_triage_stats"]
        stages = self.meta["stages"]
        collection = stages["collection"]
        rechecks = merge["relationship_rechecks"]
        usage = [
            cluster,
            llm,
            merge["statistics"],
            rel,
            *[r["previous_statistics"] for r in merge["relationship_rechecks"]],
        ]
        for name, data in (
            ("review", llm),
            ("clustering", cluster),
            ("relationships", rechecks[0]["previous_statistics"] if rechecks else rel),
            ("locations", geo),
            ("reconciliation", merge["statistics"]),
        ):
            stages[name]["statistics"] = data
        stages["reconciliation"]["rechecks"] = [
            r["statistics"] for r in merge["relationship_rechecks"]
        ]
        usage.append(self.meta.get("ner_review", {}))
        usage.append(dict(geo, api_calls=geo["llm_api_calls"]))
        totals = {
            k: sum(d.get(k, 0) for d in usage)
            for k in ("api_calls", "input_tokens", "output_tokens", "cache_hits")
        }
        totals["estimated_cost_usd"] = (
            sum(d.get("estimated_cost_usd", 0) for d in usage)
            if all(d.get("estimated_cost_usd", 0) is not None for d in usage)
            else None
        )
        grok = collection.get("grok", {"api_calls": 0, "estimated_cost_usd": 0})
        stocks = stages["stocks"]["statistics"]
        xai = {
            field: grok.get(field, 0) + stocks[field]
            for field in ("api_calls", "input_tokens", "output_tokens")
        }
        costs = [grok["estimated_cost_usd"], stocks["estimated_cost_usd"]]
        xai["estimated_cost_usd"] = None if None in costs else sum(costs)
        providers = {
            "openai": totals,
            "xai": xai,
            "geonames": {
                "api_calls": geo["geocoding_api_calls"],
                "estimated_cost_usd": 0,
            },
        }
        probes = cluster.get("cache_probes", 0)
        counts = dict(
            collected=collection["output_count"],
            duplicates=collection.get("duplicates", 0),
            filter=stages["filter"]["counts"],
            review=review["counts"],
            events=geo["input_events"],
            entities=stages["entities"]["entities"],
            stock_relations=stocks["extracted_stock_relations"],
        )
        self.meta.update(
            counts=counts,
            relationships=rel,
            providers=providers,
            api_calls=sum(p["api_calls"] for p in providers.values()),
            cache_hit_rates={
                "stocks": stocks["cache_hits"] / stocks["input_events"]
                if stocks["input_events"] and stocks["analyzed_events"]
                else None,
                "article_pairs": cluster.get("cache_hits", 0) / probes
                if probes
                else None,
                "geocoding": geo["geocoding_cache_hits"] / geo["location_candidates"]
                if geo["location_candidates"]
                else None,
            },
        )


@contextmanager
def transaction(root=DATA):
    from pipeline import integrity

    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    raw = root / "raw"
    with (root / ".pipeline.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with tempfile.TemporaryDirectory(
            prefix=".stage-", dir=root, ignore_cleanup_errors=True
        ) as tmp:
            run = Run(root, Path(tmp))
            active = ACTIVE.set(run)
            token = RUN_ID.set(run.meta["run_id"])
            try:
                yield run
                run.begin("integrity", run.meta["stages"]["locations"]["input_count"])
                run.meta["integrity"] = {"passed": False}
                run.meta["integrity"] = integrity.validate(run.directory)
                run.summarize()
                run.finish(run.meta["integrity"]["events"])
                run.begin("publication", len(integrity.FILES))
                if raw.is_symlink():
                    raise ValueError("unexpected raw symlink")
                if raw.exists():
                    for item in raw.iterdir():
                        if (
                            item.name != "run_manifest.json"
                            and not (run.directory / item.name).exists()
                        ):
                            if item.is_dir() and not item.is_symlink():
                                shutil.copytree(
                                    item, run.directory / item.name, symlinks=True
                                )
                            else:
                                shutil.copy2(
                                    item,
                                    run.directory / item.name,
                                    follow_symlinks=False,
                                )
                run.meta["sha256"] = integrity.hashes(run.directory)
                run.finish(len(integrity.FILES))
                run.end("completed")
                write(run.directory / "run_manifest.json", run.meta)
                integrity.verify_manifest(run.directory)
                publish(run.directory, raw)
            except BaseException as exc:
                if run.stage:
                    run.finish(None)
                run.end("failed")
                if run.meta.get("current_stage") == "publication":
                    run.meta["integrity"] = {"passed": False}
                run.meta.update(
                    failure=type(exc).__name__, errors=run.meta["errors"] + 1
                )
                logging.getLogger("geopulse.run").error(
                    "Stage failed %s (%s)",
                    run.meta.get("current_stage"),
                    type(exc).__name__,
                )
                raise
            finally:
                ACTIVE.reset(active)
                RUN_ID.reset(token)
                try:
                    write(run.progress, run.meta)
                    name = uuid.uuid5(uuid.NAMESPACE_URL, run.meta["run_id"]).hex
                    history = run.progress.parent / "runs"
                    history.mkdir(exist_ok=True)
                    write(history / (name + ".json"), run.meta)
                except OSError:
                    logging.getLogger("geopulse.run").warning("Cannot persist progress")
