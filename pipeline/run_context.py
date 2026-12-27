"""Execution-scoped artifact storage and atomic publication for GeoPulse."""

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import tempfile
import uuid


BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DATA_DIR = BASE_DIR / "data"
DEFAULT_RUNS_DIR = DEFAULT_DATA_DIR / "runs"
DEFAULT_CACHE_DIR = DEFAULT_DATA_DIR / "cache"
DEFAULT_LATEST_POINTER = DEFAULT_RUNS_DIR / "latest.json"
DEFAULT_LOCK_PATH = DEFAULT_DATA_DIR / ".pipeline.lock"

RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
MANIFEST_SCHEMA_VERSION = 1
POINTER_SCHEMA_VERSION = 1

ARTIFACT_CATALOG = (
    {
        "id": "news",
        "filename": "news.json",
        "label": "수집 원본 기사",
        "description": "선택한 RSS 피드에서 수집한 기사 데이터입니다.",
        "required": True,
        "schema_version": 1,
    },
    {
        "id": "semantic_filtered_news",
        "filename": "semantic_filtered_news.json",
        "label": "필터 통과 기사",
        "description": "의미 기반 필터링을 통과해 사건 분석에 사용된 기사입니다.",
        "required": True,
        "schema_version": 1,
    },
    {
        "id": "review_news",
        "filename": "review_news.json",
        "label": "검토 대상 기사",
        "description": "자동 판정이 확실하지 않아 검토 대상으로 분류된 기사입니다.",
        "required": True,
        "schema_version": 1,
    },
    {
        "id": "dropped_news",
        "filename": "dropped_news.json",
        "label": "필터 제외 기사",
        "description": "의미 기반 필터링에서 제외된 기사입니다.",
        "required": True,
        "schema_version": 1,
    },
    {
        "id": "clustered_events",
        "filename": "clustered_events.json",
        "label": "클러스터링 사건",
        "description": "사건별 기사와 사건 간 연관 ID가 포함된 결과입니다.",
        "required": True,
        "schema_version": 1,
    },
    {
        "id": "event_relationships",
        "filename": "event_relationships.json",
        "label": "사건 간 관계 데이터",
        "description": "사건 단위로 검증한 관계 유형, 방향과 양측 기사의 근거를 담은 결과입니다.",
        "required": True,
        "schema_version": 2,
    },
    {
        "id": "review_decisions",
        "filename": "review_decisions.json",
        "label": "검토 기사 선별 기록",
        "description": "검토 대상 기사의 원본 사유와 승인·제외·보류 선별 결과를 담은 파일입니다.",
        "required": True,
        "schema_version": 1,
    },
    {
        "id": "entity_enriched_events",
        "filename": "entity_enriched_events.json",
        "label": "개체 추출 완료 사건",
        "description": "사건별 인물·기관·지역 개체 추출이 추가된 결과입니다.",
        "required": True,
        "schema_version": 1,
    },
    {
        "id": "cluster_pair_audit",
        "filename": "cluster_pair_audit.json",
        "label": "사건 쌍 판정 감사 로그",
        "description": "사건 쌍의 관계 판정, 근거, API·캐시 통계를 담은 파일입니다.",
        "required": True,
        "schema_version": 1,
    },
)

# Required for new pipeline runs. Previously published snapshots lack these reports.
ANALYSIS_ARTIFACTS = tuple(
    {"id": name, "filename": f"{name}.json", "label": label, "schema_version": version}
    for name, label, version in (
        ("verified_event_relationships", "검증된 사건 관계 판정", 2),
        ("event_merge_review", "사건 재통합 검토 후보", 2),
        ("event_relationship_verification_audit", "사건 관계 검증 감사 기록", 1),
        ("cluster_reconciliation_audit", "사건 재통합 감사 기록", 1),
        ("event_stock_relations", "사건별 관련주", 2),
        ("stock_extraction_audit", "관련주 추출 감사 기록", 2),
    )
)

OPTIONAL_DOWNSTREAM_ARTIFACTS = (
    {
        "id": "location_extraction_audit",
        "filename": "location_extraction_audit.json",
        "label": "위치 추출 감사 로그",
        "schema_version": 1,
    },
    {
        "id": "verified_relationships",
        "filename": "verified_relationships.json",
        "label": "검증된 사건 관계",
        "schema_version": 1,
    },
    {
        "id": "event_locations",
        "filename": "event_locations.json",
        "label": "사건 위치 추출 결과",
        "schema_version": 1,
    },
    {
        "id": "location_enriched_events",
        "filename": "location_enriched_events.json",
        "label": "위치 보강 사건",
        "schema_version": 1,
    },
    {
        "id": "map_display_events",
        "filename": "map_display_events.json",
        "label": "지도 표시용 한국어 사건",
        "schema_version": 1,
    },
    {
        "id": "event_stocks",
        "filename": "event_stocks.json",
        "label": "사건 관련주 추출 결과",
        "schema_version": 1,
    },
    {
        "id": "stock_enriched_events",
        "filename": "stock_enriched_events.json",
        "label": "관련주 보강 사건",
        "schema_version": 1,
    },
    {
        "id": "stock_price_history",
        "filename": "stock_price_history.json",
        "label": "최근 관련주 주가",
        "schema_version": 1,
    },
)

ARTIFACT_BY_FILENAME = {
    entry["filename"]: entry
    for entry in (*ARTIFACT_CATALOG, *ANALYSIS_ARTIFACTS, *OPTIONAL_DOWNSTREAM_ARTIFACTS)
}


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def validate_run_id(run_id):
    if not isinstance(run_id, str) or not RUN_ID_PATTERN.match(run_id):
        raise ValueError(f"Invalid run_id: {run_id!r}")
    return run_id


def generate_run_id():
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{uuid.uuid4().hex[:12]}"


def importance_unresolved(summary):
    """All articles await review, without any accepted item or a full rejection."""
    count = summary.get("articles", 0)
    return (
        count > 0 and summary.get("review") == count
        and not summary.get("approved_review")
        and summary.get("rejected_review") != count
    )


def atomic_write_bytes(path, data):
    """Write bytes atomically using a same-directory temp file and os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def atomic_write_json(path, payload, indent=2):
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        indent=indent,
    ).encode("utf-8")
    return atomic_write_bytes(path, encoded)


@contextmanager
def publication_lock(lock_path=None):
    """Acquire an exclusive cross-process lock for atomic pointer publication."""
    target = Path(lock_path) if lock_path else DEFAULT_LOCK_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


class RunContext:
    """Shared execution context ensuring every module writes to one run directory."""

    def __init__(self, run_id=None, data_dir=None):
        self.run_id = validate_run_id(run_id) if run_id else generate_run_id()
        self.data_dir = Path(data_dir).resolve() if data_dir else DEFAULT_DATA_DIR.resolve()
        self.runs_dir = self.data_dir / "runs"
        self.run_dir = self.runs_dir / self.run_id
        self.cache_dir = self.data_dir / "cache"
        self.latest_pointer_path = self.runs_dir / "latest.json"
        self.lock_path = self.data_dir / ".pipeline.lock"
        self.created_at = utc_now()

    def prepare(self, *, require_new=False):
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        if self.run_dir.exists() and (self.run_dir / "manifest.json").exists():
            raise RuntimeError(
                f"Run directory already contains a published run: {self.run_id}"
            )
        self.run_dir.mkdir(parents=True, exist_ok=not require_new)
        return self.run_dir

    def artifact_path(self, filename):
        name = Path(filename).name
        if name != str(filename):
            raise ValueError(f"Artifact filename must not contain directory traversal: {filename!r}")
        return self.run_dir / name

    def write_json(self, filename, payload, indent=2):
        self.run_dir.mkdir(parents=True, exist_ok=True)
        return atomic_write_json(self.artifact_path(filename), payload, indent=indent)

    def read_json(self, filename):
        path = self.artifact_path(filename)
        return json.loads(path.read_text(encoding="utf-8"))

    def read_report(self, filename):
        """Only consume intermediate reports produced by this execution."""
        path = self.artifact_path(filename)
        if path.is_symlink():
            raise ValueError(f"{filename}: expected a local run artifact")
        report = self.read_json(filename)
        if not isinstance(report, dict) or report.get("run_id") != self.run_id:
            raise ValueError(f"{filename}: run_id mismatch for {self.run_id}")
        return report

    def publish(self, manifest):
        """Atomically persist manifest.json and update latest.json under lock."""
        if not isinstance(manifest, dict) or manifest.get("run_id") != self.run_id:
            raise ValueError("Manifest run_id does not match RunContext.run_id")
        summary = manifest.get("summary", {})
        if (importance_unresolved(summary) or summary.get("status") in {"failed", "review_required"}
                or summary.get("location_status") == "failed"):
            raise ValueError("Refusing to publish a failed or unresolved analysis")

        with publication_lock(self.lock_path):
            manifest_path = self.run_dir / "manifest.json"
            atomic_write_json(manifest_path, manifest, indent=2)

            pointer = {
                "schema_version": POINTER_SCHEMA_VERSION,
                "run_id": self.run_id,
                "run_dir": self.run_id,
                "manifest": "manifest.json",
                "published_at": utc_now(),
                "summary": manifest.get("summary", {}),
            }
            atomic_write_json(self.latest_pointer_path, pointer, indent=2)
            return pointer


def load_latest_pointer(runs_dir=None):
    base = Path(runs_dir).resolve() if runs_dir else DEFAULT_RUNS_DIR.resolve()
    pointer_path = base / "latest.json"
    if not pointer_path.is_file() or pointer_path.is_symlink():
        return None
    try:
        pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(pointer, dict):
        return None
    run_id = pointer.get("run_id")
    if not isinstance(run_id, str) or not RUN_ID_PATTERN.match(run_id):
        return None
    return pointer


def resolve_published_run(runs_dir=None):
    """Return (run_id, run_dir, manifest) for latest valid published run, or None."""
    base = Path(runs_dir).resolve() if runs_dir else DEFAULT_RUNS_DIR.resolve()
    pointer = load_latest_pointer(base)
    if pointer is None:
        return None

    run_id = pointer["run_id"]
    rel_dir = str(pointer.get("run_dir") or run_id)
    if "/" in rel_dir or "\\" in rel_dir or rel_dir in {".", ".."}:
        return None

    run_dir = base / rel_dir
    try:
        resolved_dir = run_dir.resolve(strict=True)
        resolved_dir.relative_to(base)
    except (OSError, ValueError):
        return None
    if run_dir.is_symlink() or not resolved_dir.is_dir() or resolved_dir.parent != base:
        return None

    manifest_path = resolved_dir / "manifest.json"
    if not manifest_path.is_file() or manifest_path.is_symlink():
        return None
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(manifest, dict) or manifest.get("run_id") != run_id:
        return None

    return run_id, resolved_dir, manifest
