"""Redirect command output into a rotating GeoPulse log file."""

# ── 표준 라이브러리 임포트 ──────────────────────────────────────────────
import logging  # 로깅 프레임워크
import os  # 환경변수 읽기용
import re
import sys
import threading
import time  # UTC 타임스탬프 변환용
import warnings
from contextlib import (
    contextmanager,
    redirect_stderr,
    redirect_stdout,
)  # stdout/stderr 리다이렉션 컨텍스트 매니저
from logging.handlers import RotatingFileHandler  # 크기 기반 로그 로테이션 핸들러
from pathlib import Path  # 파일 경로 조작용

# ── 모듈 상수 ───────────────────────────────────────────────────────────
# 이 파일이 위치한 디렉토리를 기준으로 프로젝트 루트 결정
ROOT_DIR = Path(__file__).resolve().parent
# 기본 로그 파일 경로: <루트>/data/logs/geopulse.log
DEFAULT_LOG_PATH = ROOT_DIR / "data" / "logs" / "geopulse.log"
# 로그 파일 최대 크기: 5MB (초과 시 로테이션)
MAX_LOG_BYTES = 5 * 1024 * 1024
# 로테이션 시 보관할 백업 파일 수 (geopulse.log.1 ~ .5)
LOG_BACKUP_COUNT = 5

_WARNING_CATEGORY = re.compile(
    r"\b(?:User|Future|Deprecation|PendingDeprecation|Runtime|Syntax|"
    r"Import|Resource)Warning:"
)
_EXPLICIT_WARNING = re.compile(r"^\s*\[?WARNING(?:\]|\b)(?:\s|:|$)", re.IGNORECASE)
_EXPLICIT_ERROR = re.compile(
    r"^\s*\[?(?:ERROR|CRITICAL)(?:\]|\b)(?:\s|:|$)", re.IGNORECASE
)
_PROGRESS_PREFIXES = (
    "[RUN]", "[STAGE]", "[MODEL]", "[CALIBRATION]", "[SEMANTIC]", "[IMPORTANCE]",
    "[REVIEW]", "[COLLECTED]", "[CHECKPOINT]", "[PUBLISHED]", "[PUBLISH ABORTED]",
)


@contextmanager
def progress_stage(name, **details):
    """Keep long model loads and pipeline operations visible while they run."""
    start = time.monotonic()
    fields = " ".join(f"{k}={v}" for k, v in details.items())
    prefix = f"[STAGE] name={name} {fields}".rstrip()
    done = threading.Event()
    outcome = "completed"

    def set_outcome(value):
        nonlocal outcome
        outcome = value

    def report(status):
        print(f"{prefix} status={status} seconds={time.monotonic() - start:.2f}", flush=True)

    def heartbeat():
        while not done.wait(15):
            report("running")

    report("started")
    worker = threading.Thread(target=heartbeat, daemon=True)
    worker.start()
    status = "failed"
    try:
        yield set_outcome
        status = outcome
    finally:
        done.set()
        worker.join()
        report(status)


class _LoggerStream:
    """Write print output one line at a time through the Python logger."""

    def __init__(self, logger, level):
        # 실제 로깅에 사용할 로거 인스턴스
        self.logger = logger
        # 이 스트림이 사용할 로그 레벨 (INFO 또는 ERROR)
        self.level = level
        # print() can send the text and newline in separate writes.
        self.buffers = {}
        self.warning_continuations = set()
        self.lock = threading.Lock()
        # 파일 객체처럼 동작하기 위한 인코딩 속성 (일부 라이브러리가 참조)
        self.encoding = "utf-8"

    def write(self, message):
        """print() 등이 호출하는 write 메서드. 개행 단위로 로거에 전달한다."""
        # 빈 메시지는 무시하고 0 반환 (파일 객체 규약)
        if not message:
            return 0

        thread = threading.get_ident()
        with self.lock:
            buffer = self.buffers.get(thread, "") + str(message)
            lines = buffer.split("\n")
            self.buffers[thread] = lines.pop()
        for line in lines:
            self._log_line(thread, line)

        # write()는 쓴 문자 수를 반환해야 함 (파일 객체 규약)
        return len(message)

    def flush(self):
        """버퍼에 남은 내용(개행 없는 마지막 줄)을 로거에 기록한다."""
        with self.lock:
            buffer = self.buffers.pop(threading.get_ident(), "")
        if buffer:
            self._log_line(threading.get_ident(), buffer)

    def flush_all(self):
        with self.lock:
            buffers, self.buffers = self.buffers, {}
        for thread, buffer in buffers.items():
            if buffer:
                self._log_line(thread, buffer)

    def _log_line(self, thread, line):
        """Keep warning text on stderr at WARNING instead of promoting it."""
        normalized = line.strip("\r")
        if normalized.startswith("Loading weights:"):
            level = logging.INFO
        elif _WARNING_CATEGORY.search(normalized):
            level = logging.WARNING
            self.warning_continuations.add(thread)
        elif thread in self.warning_continuations and (
            not normalized.strip() or normalized[:1].isspace()
        ):
            # Python's warnings module writes the source line on the next
            # indented line; keep that continuation at the warning level too.
            level = logging.WARNING
            if not normalized.strip():
                self.warning_continuations.discard(thread)
        else:
            self.warning_continuations.discard(thread)
            if _EXPLICIT_WARNING.match(normalized):
                level = logging.WARNING
            elif _EXPLICIT_ERROR.match(normalized):
                level = logging.ERROR
            else:
                level = self.level
        self.logger.log(level, normalized)

    def isatty(self):
        """TTY 여부를 항상 False로 반환 (파일 스트림처럼 동작)."""
        return False


def run_with_file_logging(operation, run_name="GeoPulse", log_path=None):
    """Run an operation with stdout/stderr captured to a rotating log."""
    # 로그 경로 결정: 인자 > 환경변수 > 기본 경로
    configured_log_path = log_path or os.getenv("GEOPULSE_LOG_PATH")
    destination = Path(configured_log_path) if configured_log_path else DEFAULT_LOG_PATH
    # 로그 디렉토리가 없으면 생성 (중간 디렉토리 포함)
    destination.parent.mkdir(parents=True, exist_ok=True)

    # ── 로거 설정 ───────────────────────────────────────────────────────
    # 전용 로거 획득 (다른 로거와 격리)
    logger = logging.getLogger("geopulse.run")
    # INFO 레벨 이상 기록
    logger.setLevel(logging.INFO)
    # 루트 로거로 전파하지 않음 (중복 출력 방지)
    logger.propagate = False

    # 기존 핸들러 정리 (재실행 시 중복 핸들러 방지)
    for old_handler in list(logger.handlers):
        logger.removeHandler(old_handler)
        old_handler.close()

    # 크기 기반 로테이션 핸들러 생성
    handler = RotatingFileHandler(
        destination,  # 로그 파일 경로
        maxBytes=MAX_LOG_BYTES,  # 최대 크기 (5MB)
        backupCount=LOG_BACKUP_COUNT,  # 백업 개수 (5개)
        encoding="utf-8",  # UTF-8 인코딩
    )
    # 로그 포맷 정의: ISO 타임스탬프 + 레벨 + 메시지
    formatter = logging.Formatter(
        "%(asctime)sZ %(levelname)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )
    # 타임스탬프 변환기를 UTC로 설정 (접미사 'Z'와 일관)
    formatter.converter = time.gmtime
    # 핸들러에 포맷터 적용
    handler.setFormatter(formatter)
    # 로거에 핸들러 추가
    logger.addHandler(handler)
    # Echo progress before stdout is redirected. Detailed article and provider
    # logs stay in the rotating file.
    # Admin captures stdout and appends it to this same file on exit.
    console = logging.StreamHandler(sys.stdout)
    if not (os.getenv("GEOPULSE_RUN_ID") and os.getenv("GEOPULSE_LOG_PATH")):
        console.addFilter(lambda record: record.getMessage().startswith(_PROGRESS_PREFIXES))
        logger.addHandler(console)

    # 실행 시작 로그 기록
    logger.info("=== %s started ===", run_name)
    # stdout용 스트림 (INFO 레벨)
    stdout_stream = _LoggerStream(logger, logging.INFO)
    # stderr용 스트림 (ERROR 레벨)
    stderr_stream = _LoggerStream(logger, logging.ERROR)
    # 기본 종료 상태 코드 (성공 = 0)
    status = 0

    with warnings.catch_warnings(record=True) as caught_warnings:
        warnings.simplefilter("always", FutureWarning)
        try:
            # stdout/stderr를 로거 스트림으로 리다이렉션하고 작업 실행
            with redirect_stdout(stdout_stream), redirect_stderr(stderr_stream):
                result = operation()
        except KeyboardInterrupt:
            # 사용자 중단 시 경고 로그 + 종료 코드 130 (SIGINT 관례)
            logger.warning("Run interrupted by user")
            status = 130
        except Exception:
            # 예외 발생 시 트레이스백 포함 오류 로그 + 종료 코드 1
            logger.exception("Run failed")
            status = 1
        else:
            # 정상 반환 시 결과 객체의 run_status 확인
            run_status = getattr(result, "run_status", None)
            if run_status == "completed_with_warnings":
                # 경고 포함 완료: 경고 로그 (부분 실패 허용)
                logger.warning(
                    "Run completed with warnings: published with partial failure in location extraction"
                )
            elif run_status == "partial_failure":
                # 부분 실패: 경고 로그 + 종료 코드 3
                logger.warning("Run ended with partial failure")
                status = 3
            else:
                # 정상 완료
                logger.info("Run completed")
        finally:
            for warning in caught_warnings:
                stderr_stream.write(
                    warnings.formatwarning(
                        warning.message,
                        warning.category,
                        warning.filename,
                        warning.lineno,
                        line=warning.line,
                    )
                )
            # 남은 버퍼 내용 flush
            stdout_stream.flush_all()
            stderr_stream.flush_all()
            # 핸들러 버퍼 flush
            handler.flush()
            # 핸들러 정리 (리소스 누수 방지)
            logger.removeHandler(handler)
            handler.close()
            logger.removeHandler(console)
            console.close()

    # 로그 파일 경로를 콘솔에 출력 (리다이렉션 종료 후)
    print(f"[LOG] {destination}")
    # 종료 상태 코드 반환
    return status
