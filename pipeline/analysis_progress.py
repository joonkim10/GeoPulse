"""Run-scoped progress shared by the pipeline process and the admin server."""

import json
import threading
import time

from pipeline.run_context import atomic_write_json, validate_run_id
from run_logging import progress_stage

STAGES = (
    "relationship_verification",
    "reconciliation",
    "location",
    "map_localization",
    "stock_extraction",
    "prices",
)


def _result_status(stage, result):
    if stage == "location":
        return {"failed": "failed", "partial_failure": "warning"}.get(result, "completed")
    if not isinstance(result, dict):
        return "completed"
    if stage == "stock_extraction":
        if result.get("failed_events"):
            return "warning"
        if result.get("input_events") and not result.get("analyzed_events"):
            return "disabled"
    else:
        stats = result.get("statistics", {})
        counts = stats.get("status_counts", {})
        incomplete = ("failed", "no_data", "insufficient_history", "skipped_limit")
        if (
            result.get("configuration_error")
            or stats.get("failed")
            or stats.get("skipped_call_limit")
            or any(counts.get(key) for key in incomplete)
        ):
            return "warning"
        if stats.get("disabled") or counts.get("disabled"):
            return "disabled"
    return "completed"


class AnalysisProgress:
    def __init__(self, ctx, start_from):
        self.run_id = ctx.run_id
        self.path = ctx.data_dir / "logs" / "analysis" / f"{ctx.run_id}.json"
        self.lock = threading.Lock()
        self.stages = {name: {"status": "pending"} for name in STAGES}
        if start_from == "relationship_verification":
            for name in ("location", "map_localization", "stock_extraction", "prices"):
                self.stages[name]["status"] = "reused"
        if start_from in {"stock_extraction", "map_localization"}:
            self.stages["location"]["status"] = "reused"
        if start_from == "map_localization":
            for name in ("stock_extraction", "prices"):
                self.stages[name]["status"] = "reused"

    def _update(self, name, status, **timing):
        with self.lock:
            self.stages[name] = {"status": status, **timing}
            # Keep the existing log stream useful while an older admin process
            # is serving the updated dashboard assets.
            print(f"[ANALYSIS] {self.run_id} {json.dumps(self.stages, separators=(',', ':'))}", flush=True)
            try:
                atomic_write_json(self.path, {"run_id": self.run_id, "stages": self.stages})
            except OSError:
                # A monitoring failure must not invalidate the analysis.
                print("[WARNING] Could not record analysis progress")

    def run(self, name, operation, *args, **kwargs):
        start = time.monotonic()
        self._update(name, "running", started_at=time.time())
        status = "failed"
        try:
            with progress_stage(name, run_id=self.run_id) as set_outcome:
                result = operation(*args, **kwargs)
                status = _result_status(name, result)
                set_outcome(status)
            return result
        finally:
            self._update(name, status, seconds=round(time.monotonic() - start, 2))


def read_analysis_progress(log_dir, run_id, active):
    """Read only this execution's progress, never the latest published run's."""
    if not isinstance(run_id, str):
        return None
    try:
        path = log_dir / "analysis" / f"{validate_run_id(run_id)}.json"
        if path.is_symlink():
            return None
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload["run_id"] != run_id:
            return None
        stages = {}
        for name in STAGES:
            row = payload["stages"][name]
            status = row["status"]
            seconds = row.get("seconds")
            if status == "running":
                if active:
                    seconds = max(0, int(time.time() - row["started_at"]))
                else:
                    status = "interrupted"
            elif status == "pending" and not active:
                status = "skipped"
            stages[name] = {"status": status, "seconds": seconds}
        return stages
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
