"""Redirect command output into a rotating GeoPulse log file."""

import logging
import os
import sys
from contextlib import redirect_stderr, redirect_stdout
from logging.handlers import RotatingFileHandler
from pathlib import Path
import time


ROOT_DIR = Path(__file__).resolve().parent
DEFAULT_LOG_PATH = ROOT_DIR / "data" / "logs" / "geopulse.log"
MAX_LOG_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 5


class _LoggerStream:
    """Write print output one line at a time through the Python logger."""

    def __init__(self, logger, level):
        self.logger = logger
        self.level = level
        self.buffer = ""
        self.encoding = "utf-8"

    def write(self, message):
        if not message:
            return 0

        self.buffer += str(message)

        while "\n" in self.buffer:
            line, self.buffer = self.buffer.split("\n", 1)
            self.logger.log(self.level, line.rstrip("\r"))

        return len(message)

    def flush(self):
        if self.buffer:
            self.logger.log(self.level, self.buffer.rstrip("\r"))
            self.buffer = ""

    def isatty(self):
        return False


def run_with_file_logging(operation, run_name="GeoPulse", log_path=None):
    """Run an operation with stdout/stderr captured to a rotating log."""
    configured_log_path = log_path or os.getenv("GEOPULSE_LOG_PATH")
    destination = Path(configured_log_path) if configured_log_path else DEFAULT_LOG_PATH
    destination.parent.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger("geopulse.run")
    logger.setLevel(logging.INFO)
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
    formatter = logging.Formatter(
        "%(asctime)sZ %(levelname)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )
    formatter.converter = time.gmtime
    handler.setFormatter(formatter)
    logger.addHandler(handler)

    logger.info("=== %s started ===", run_name)
    stdout_stream = _LoggerStream(logger, logging.INFO)
    stderr_stream = _LoggerStream(logger, logging.ERROR)
    status = 0

    try:
        with redirect_stdout(stdout_stream), redirect_stderr(stderr_stream):
            result = operation()
    except KeyboardInterrupt:
        logger.warning("Run interrupted by user")
        status = 130
    except Exception:
        logger.exception("Run failed")
        status = 1
    else:
        run_status = getattr(result, "run_status", None)
        if run_status == "completed_with_warnings":
            logger.warning("Run completed with warnings: published with partial failure in location extraction")
        elif run_status == "partial_failure":
            logger.warning("Run ended with partial failure")
            status = 3
        else:
            logger.info("Run completed")
    finally:
        stdout_stream.flush()
        stderr_stream.flush()
        handler.flush()
        logger.removeHandler(handler)
        handler.close()

    print(f"[LOG] {destination}")
    return status
