"""Redirect command output into a rotating GeoPulse log file."""

import logging
import re
import uuid
from pipeline.runtime import ACTIVE, RUN_ID
import os
from contextlib import redirect_stderr, redirect_stdout
from logging.handlers import RotatingFileHandler
from pathlib import Path
import time


ROOT_DIR = Path(__file__).resolve().parent
DEFAULT_LOG_PATH = ROOT_DIR / "data" / "logs" / "geopulse.log"
MAX_LOG_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 5


def redact(line):
    patterns = (
        (
            r"(?i)\b([A-Z0-9_]*(?:API_KEY|ACCESS_TOKEN|AUTH_TOKEN|"
            r"SESSION_SECRET|SECRET_KEY|PRIVATE_KEY|TOKEN)\s*[:=]\s*)"
            r"[^\s,;]+",
            r"\1[REDACTED]",
        ),
        (r"(?i)Bearer\s+\S+", "Bearer [REDACTED]"),
        (
            r"\b(?:sk-[A-Za-z0-9_-]{12,}|xai-[A-Za-z0-9_-]{12,}|"
            r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
            r"xox[baprs]-[A-Za-z0-9-]{16,}|AKIA[A-Z0-9]{16}|"
            r"AIza[0-9A-Za-z\-_]{35})\b",
            "[REDACTED_API_KEY]",
        ),
    )
    for pattern, replacement in patterns:
        line = re.sub(pattern, replacement, line)
    line = re.sub(
        r"""(?i)(["']?(?:[a-z0-9_]*(?:api[_-]?key|token|secret|password)|authorization|cookie)["']?\s*[:=]\s*["']?)(?:Bearer\s+)?[^\s,;"']+""",
        r"\1[REDACTED]",
        line,
    )
    for k, v in os.environ.items():
        if len(v) >= 8 and re.search(r"(?:_TOKEN|_API_KEY|PASSWORD|SECRET)$", k, re.I):
            line = line.replace(v, "[REDACTED]")
    return line


class LogFormatter(logging.Formatter):
    def format(self, record):
        run = ACTIVE.get()
        record.run_id = RUN_ID.get()
        record.stage = run.meta.get("current_stage", "startup") if run else "pipeline"
        if (
            run
            and record.levelno == logging.WARNING
            and not getattr(record, "counted", False)
        ):
            # RotatingFileHandler can format twice while checking the size.
            record.counted = True
            run.meta["warnings"] += 1
            run.stage["warnings"] = run.stage.get("warnings", 0) + 1
        return redact(super().format(record))


class _LoggerStream:
    """Write print output one line at a time through the Python logger."""

    def __init__(self, logger, level):
        self.logger = logger
        self.level = level
        self.buffer = ""
        self.encoding = "utf-8"

    def emit(self, line):
        if not line.strip():
            return
        level = self.level
        if re.search(r"Loading weights|[0-9]+%\||it/s\]|^Batches:", line, re.I):
            level = logging.DEBUG
        elif re.match(
            r"\[[^]]*(?:WARNING|ERROR|RETRY|FAILED)\]", line
        ) and not re.search(r"\] 0$", line):
            level = logging.WARNING
        self.logger.log(level, line)

    def write(self, message):
        if not message:
            return 0

        self.buffer += str(message).replace("\r", "\n")

        while "\n" in self.buffer:
            line, self.buffer = self.buffer.split("\n", 1)
            self.emit(line)

        return len(message)

    def flush(self):
        if self.buffer:
            self.emit(self.buffer)
            self.buffer = ""

    def isatty(self):
        return False


def run_with_file_logging(operation, run_name="GeoPulse", log_path=None):
    """Run an operation with stdout/stderr captured to a rotating log."""
    configured_log_path = log_path or os.getenv("GEOPULSE_LOG_PATH")
    destination = Path(configured_log_path) if configured_log_path else DEFAULT_LOG_PATH
    destination.parent.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger("geopulse.run")
    token = RUN_ID.set(os.getenv("GEOPULSE_RUN_ID") or uuid.uuid4().hex[:12])
    logger.setLevel(
        logging.DEBUG if os.getenv("GEOPULSE_DEBUG") == "1" else logging.INFO
    )
    logger.propagate = False

    for old_handler in list(logger.handlers):
        logger.removeHandler(old_handler)
        old_handler.close()

    handler = RotatingFileHandler(
        destination,
        maxBytes=MAX_LOG_BYTES,
        backupCount=LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    formatter = LogFormatter(
        "%(asctime)sZ %(levelname)s [%(run_id)s/%(stage)s] %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )
    formatter.converter = time.gmtime
    handler.setFormatter(formatter)
    logger.addHandler(handler)

    logger.info("=== %s started ===", run_name)
    stdout_stream = _LoggerStream(logger, logging.INFO)
    stderr_stream = _LoggerStream(logger, logging.WARNING)
    status = 0

    try:
        with redirect_stdout(stdout_stream), redirect_stderr(stderr_stream):
            operation()
    except KeyboardInterrupt:
        logger.warning("Run interrupted by user")
        status = 130
    except Exception:
        logger.critical("Run failed", exc_info=True)
        status = 1
    else:
        logger.info("Run completed")
    finally:
        stdout_stream.flush()
        stderr_stream.flush()
        handler.flush()
        logger.removeHandler(handler)
        handler.close()
        RUN_ID.reset(token)

    print(f"[LOG] {destination}")
    return status
