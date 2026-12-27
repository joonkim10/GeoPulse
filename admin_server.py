"""GeoPulse analysis backend and authenticated operations API."""

import io
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from datetime import datetime, timezone
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from collectors.news import RSS_SOURCES, select_rss_sources
from admin_dashboard.runpod_control import (
    RunPodControlError,
    get_connection_config,
    get_control_status,
    perform_pod_action,
)
from pipeline.analysis_progress import read_analysis_progress
from pipeline.integrity import (
    ArtifactIntegrityError,
    count_records,
    validate_run_artifacts,
    verify_manifest_against_disk,
)
from pipeline.run_context import (
    ARTIFACT_CATALOG,
    importance_unresolved,
    resolve_published_run,
    validate_run_id,
)
from preprocessing.review_triage import (
    DEFAULT_APPROVALS_PATH,
    article_review_key,
    load_review_approvals,
    set_review_approval,
)
from geopulse_mcp import admin_auth


ROOT_DIR = Path(__file__).resolve().parent
WEB_DIR = ROOT_DIR / "web"
RAW_DIR = ROOT_DIR / "data" / "raw"
RUNS_DIR = ROOT_DIR / "data" / "runs"
LOG_DIR = ROOT_DIR / "data" / "logs"
PIPELINE_LOG = LOG_DIR / "geopulse.log"
LOG_FILE_CATALOG = tuple(
    {
        "id": "pipeline-current" if index == 0 else f"pipeline-backup-{index}",
        "filename": "geopulse.log" if index == 0 else f"geopulse.log.{index}",
        "label": "현재 파이프라인 로그" if index == 0 else f"파이프라인 로그 백업 {index}",
        "description": (
            "최근 GeoPulse 파이프라인 실행의 로그입니다."
            if index == 0
            else "로그 회전으로 보관된 이전 파이프라인 기록입니다."
        ),
    }
    for index in range(6)
)
LOG_FILES_BY_ID = {entry["id"]: entry for entry in LOG_FILE_CATALOG}
RUN_STATE_PATH = LOG_DIR / "admin-run-state.json"
HOST = "0.0.0.0"
PORT = int(os.environ.get("PORT", "5000"))
BACKEND_API_ONLY = os.environ.get("GEOPULSE_BACKEND_API_ONLY", "").strip().lower() in {
    "1", "true", "yes", "on",
}
MAX_REQUEST_BYTES = 16 * 1024
MAX_PASSWORD_LOGIN_BYTES = 4 * 1024
MAX_DOWNLOAD_SIZE_BYTES = 50 * 1024 * 1024
MAX_JSON_ARCHIVE_BYTES = 50 * 1024 * 1024
PASSWORD_LOGIN_RATE_WINDOW_SECONDS = 15 * 60
PASSWORD_LOGIN_RATE_LIMIT = 5
PASSWORD_LOGIN_FAILURES = {}
PASSWORD_LOGIN_LOCK = threading.Lock()
MAX_LOG_FILE_BYTES = 6 * 1024 * 1024
MAX_LOG_ARCHIVE_BYTES = 35 * 1024 * 1024
MAX_JSON_PREVIEW_BYTES = 2 * 1024 * 1024
MAX_CODE_FILE_BYTES = 1024 * 1024
MAX_CODE_ARCHIVE_BYTES = 10 * 1024 * 1024
ACTIVE_RUN_STATUSES = {"starting", "running", "stopping"}

JSON_FILE_CATALOG = (
    {
        "id": "news",
        "filename": "news.json",
        "label": "수집 원본 기사",
        "description": "선택한 RSS 피드에서 수집한 기사 데이터입니다.",
    },
    {
        "id": "semantic_filtered_news",
        "filename": "semantic_filtered_news.json",
        "label": "필터 통과 기사",
        "description": "의미 기반 필터링을 통과해 사건 분석에 사용된 기사입니다.",
    },
    {
        "id": "review_news",
        "filename": "review_news.json",
        "label": "검토 대상 기사",
        "description": "자동 판정이 확실하지 않아 검토 대상으로 분류된 기사입니다.",
    },
    {
        "id": "dropped_news",
        "filename": "dropped_news.json",
        "label": "필터 제외 기사",
        "description": "의미 기반 필터링에서 제외된 기사입니다.",
    },
    {
        "id": "clustered_events",
        "filename": "clustered_events.json",
        "label": "클러스터링 사건",
        "description": "사건별 기사와 사건 간 연관 ID가 포함된 결과입니다.",
    },
    {
        "id": "event_relationships",
        "filename": "event_relationships.json",
        "label": "사건 간 관계 데이터",
        "description": "사건 쌍별 관계 유형, 방향, 판단 근거, 근거 기사 수와 기사 쌍 검증 수준을 담은 결과입니다.",
    },
    {
        "id": "review_decisions",
        "filename": "review_decisions.json",
        "label": "검토 기사 선별 기록",
        "description": "검토 대상 기사의 원본 사유와 승인·제외·보류 선별 결과를 담은 파일입니다.",
    },
    {
        "id": "entity_enriched_events",
        "filename": "entity_enriched_events.json",
        "label": "개체 추출 사건",
        "description": "클러스터링 사건에 spaCy 개체 정보를 추가한 결과입니다.",
    },
    {
        "id": "map_display_events",
        "filename": "map_display_events.json",
        "label": "지도 표시용 한국어 사건",
        "description": "유효한 지도 위치가 확인된 사건의 한국어 제목과 설명입니다.",
    },
    {
        "id": "event_stock_relations",
        "filename": "event_stock_relations.json",
        "label": "사건별 관련주",
        "description": "최종 사건별 관련 회사, 티커, 관계 유형, 근거와 검증 상태입니다.",
    },
    {
        "id": "stock_price_history",
        "filename": "stock_price_history.json",
        "label": "관련주 최근 5거래일 주가",
        "description": "관련주별 최근 5거래일 종가와 기간 등락률을 담은 파일입니다.",
    },
    {
        "id": "stock_extraction_audit",
        "filename": "stock_extraction_audit.json",
        "label": "관련주 추출 감사 자료",
        "description": "사건별 분석 상태와 관련주 API 호출·캐시·비용 통계입니다.",
    },
    {
        "id": "location_extraction_audit",
        "filename": "location_extraction_audit.json",
        "label": "사건 위치 판정 감사 자료",
        "description": "위치 후보와 판정 및 호출 통계입니다.",
    },
    {
        "id": "cluster_pair_audit",
        "filename": "cluster_pair_audit.json",
        "label": "사건 쌍 판정 감사 자료",
        "description": "사건 쌍의 관계 판정, 근거, API·캐시 통계를 담은 파일입니다.",
    },
)
JSON_FILES_BY_ID = {entry["id"]: entry for entry in JSON_FILE_CATALOG}

CODE_FILE_CATALOG = (
    {"id": "main", "path": "main.py", "label": "메인 파이프라인", "language": "python", "category": "파이프라인"},
    {"id": "run_context", "path": "pipeline/run_context.py", "label": "실행 컨텍스트·원자적 배포", "language": "python", "category": "파이프라인"},
    {"id": "analysis_progress", "path": "pipeline/analysis_progress.py", "label": "병렬 분석 진행 상태", "language": "python", "category": "파이프라인"},
    {"id": "integrity", "path": "pipeline/integrity.py", "label": "산출물 무결성 검증", "language": "python", "category": "파이프라인"},
    {"id": "admin_server", "path": "admin_server.py", "label": "관리 백엔드 API", "language": "python", "category": "관리 도구"},
    {"id": "admin_dashboard_server", "path": "admin_dashboard/server.py", "label": "독립 관리자 웹 서버", "language": "python", "category": "관리 도구"},
    {"id": "runpod_control", "path": "admin_dashboard/runpod_control.py", "label": "RunPod Pod 관리 API", "language": "python", "category": "관리 도구"},
    {"id": "admin_auth", "path": "geopulse_mcp/admin_auth.py", "label": "관리자 Auth0 권한 검증", "language": "python", "category": "보안"},
    {"id": "admin_proxy", "path": "geopulse_mcp/admin_proxy.py", "label": "MCP·관리 웹 통합 라우팅", "language": "python", "category": "웹 서버"},
    {"id": "public_home_html", "path": "web/public-home/index.html", "label": "공개 랜딩 페이지 HTML", "language": "html", "category": "웹 화면"},
    {"id": "public_home_css", "path": "web/public-home/home.css", "label": "공개 랜딩 페이지 스타일", "language": "css", "category": "웹 화면"},
    {"id": "public_home_js", "path": "web/public-home/home.js", "label": "공개 랜딩 페이지 지구본 동작", "language": "javascript", "category": "웹 화면"},
    {"id": "public_explorer_html", "path": "web/public-home/explore.html", "label": "사건 지도 탐색 화면", "language": "html", "category": "웹 화면"},
    {"id": "public_explorer_css", "path": "web/public-home/styles.css", "label": "사건 지도 스타일", "language": "css", "category": "웹 화면"},
    {"id": "public_explorer_js", "path": "web/public-home/app.js", "label": "사건 지도 상호작용", "language": "javascript", "category": "웹 화면"},
    {"id": "admin_auth_js", "path": "web/admin-auth.js", "label": "관리자 로그인 동작", "language": "javascript", "category": "보안"},
    {"id": "admin_runpod_js", "path": "web/admin-runpod.js", "label": "RunPod 서버 제어 화면", "language": "javascript", "category": "웹 화면"},
    {"id": "runpod_setup_html", "path": "web/runpod-setup.html", "label": "RunPod 연결 설정 HTML", "language": "html", "category": "웹 화면"},
    {"id": "runpod_setup_css", "path": "web/runpod-setup.css", "label": "RunPod 연결 설정 스타일", "language": "css", "category": "웹 화면"},
    {"id": "runpod_setup_js", "path": "web/runpod-setup.js", "label": "RunPod 연결 설정 동작", "language": "javascript", "category": "웹 화면"},
    {"id": "runpod_start_script", "path": "deploy/runpod/start_backend.sh", "label": "RunPod 백엔드 시작 스크립트", "language": "shell", "category": "배포"},
    {"id": "admin_auth_callback", "path": "web/admin-auth-callback.html", "label": "관리자 로그인 콜백", "language": "html", "category": "보안"},
    {"id": "config", "path": "config.py", "label": "프로젝트 설정", "language": "python", "category": "설정"},
    {"id": "run_logging", "path": "run_logging.py", "label": "실행 로그", "language": "python", "category": "공통"},
    {"id": "requirements", "path": "requirements.txt", "label": "Python 의존성", "language": "text", "category": "설정"},
    {"id": "news_collector", "path": "collectors/news.py", "label": "뉴스 수집", "language": "python", "category": "수집"},
    {"id": "semantic_filter", "path": "preprocessing/semantic_filter.py", "label": "의미 기반 필터", "language": "python", "category": "분석"},
    {"id": "review_triage", "path": "preprocessing/review_triage.py", "label": "검토 기사 선별", "language": "python", "category": "분석"},
    {"id": "candidate_search", "path": "preprocessing/candidate_search.py", "label": "후보 쌍 검색", "language": "python", "category": "분석"},
    {"id": "event_cluster", "path": "preprocessing/event_cluster.py", "label": "사건 클러스터링", "language": "python", "category": "분석"},
    {"id": "entity_extractor", "path": "analysis/entity_extractor.py", "label": "개체 추출", "language": "python", "category": "분석"},
    {"id": "location_resolution", "path": "analysis/location_resolution.py", "label": "사건 위치 판정", "language": "python", "category": "분석"},
    {"id": "map_localization", "path": "analysis/map_localization.py", "label": "지도 사건 한국어 문구 생성", "language": "python", "category": "분석"},
    {"id": "location_fallback", "path": "analysis/location_fallback.py", "label": "위치 LLM 보완·검증", "language": "python", "category": "분석"},
    {"id": "location_api", "path": "analysis/location_api.py", "label": "위치 분석 API", "language": "python", "category": "분석"},
    {"id": "geocoder", "path": "analysis/geocoder.py", "label": "지오코딩·장소 색인", "language": "python", "category": "분석"},
    {"id": "cluster_reconciliation", "path": "analysis/cluster_reconciliation.py", "label": "사건 클러스터 재통합", "language": "python", "category": "분석"},
    {"id": "event_relationship_verifier", "path": "analysis/event_relationship_verifier.py", "label": "사건 간 관계 검증", "language": "python", "category": "분석"},
    {"id": "stock_extractor", "path": "analysis/stock_extractor.py", "label": "사건 관련주 추출", "language": "python", "category": "분석"},
    {"id": "yfinance_prices", "path": "analysis/yfinance_prices.py", "label": "관련주 최근 주가 조회", "language": "python", "category": "분석"},
    {"id": "prompt_event_cluster", "path": "prompts/event_cluster.txt", "label": "사건 관계 기본 프롬프트", "language": "text", "category": "프롬프트"},
    {"id": "prompt_event_cluster_precision", "path": "prompts/event_cluster_precision.txt", "label": "사건 관계 정밀 프롬프트", "language": "text", "category": "프롬프트"},
    {"id": "prompt_relationship_verifier", "path": "prompts/event_relationship_verifier.txt", "label": "사건 관계 검증 프롬프트", "language": "text", "category": "프롬프트"},
    {"id": "prompt_cluster_reconciliation", "path": "prompts/cluster_reconciliation.txt", "label": "사건 재통합 프롬프트", "language": "text", "category": "프롬프트"},
    {"id": "prompt_location_extraction", "path": "prompts/location_extraction.txt", "label": "위치 추출 프롬프트", "language": "text", "category": "프롬프트"},
    {"id": "prompt_map_localization", "path": "prompts/map_localization.txt", "label": "지도 사건 한국어 문구 프롬프트", "language": "text", "category": "프롬프트"},
    {"id": "prompt_stock_extraction", "path": "prompts/stock_extraction.txt", "label": "관련주 추출 프롬프트", "language": "text", "category": "프롬프트"},
    {"id": "admin_html", "path": "web/admin.html", "label": "관리 대시보드 HTML", "language": "html", "category": "웹 화면"},
    {"id": "admin_js", "path": "web/admin.js", "label": "관리 대시보드 동작", "language": "javascript", "category": "웹 화면"},
    {"id": "admin_css", "path": "web/admin.css", "label": "관리 대시보드 스타일", "language": "css", "category": "웹 화면"},
    {"id": "files_html", "path": "web/files.html", "label": "JSON 다운로드 HTML", "language": "html", "category": "웹 화면"},
    {"id": "files_js", "path": "web/files.js", "label": "JSON 다운로드 동작", "language": "javascript", "category": "웹 화면"},
    {"id": "files_css", "path": "web/files.css", "label": "JSON 다운로드 스타일", "language": "css", "category": "웹 화면"},
    {"id": "logs_html", "path": "web/logs.html", "label": "로그 다운로드 HTML", "language": "html", "category": "웹 화면"},
    {"id": "logs_js", "path": "web/logs.js", "label": "로그 다운로드 동작", "language": "javascript", "category": "웹 화면"},
    {"id": "logs_css", "path": "web/logs.css", "label": "로그 다운로드 스타일", "language": "css", "category": "웹 화면"},
    {"id": "code_html", "path": "web/code.html", "label": "소스 코드 화면 HTML", "language": "html", "category": "웹 화면"},
    {"id": "code_js", "path": "web/code.js", "label": "소스 코드 화면 동작", "language": "javascript", "category": "웹 화면"},
    {"id": "code_css", "path": "web/code.css", "label": "소스 코드 화면 스타일", "language": "css", "category": "웹 화면"},
    {"id": "test_admin_downloads", "path": "test/test_admin_downloads.py", "label": "다운로드 테스트", "language": "python", "category": "테스트"},
    {"id": "test_admin_logs", "path": "test/test_admin_logs_downloads.py", "label": "로그 다운로드 테스트", "language": "python", "category": "테스트"},
    {"id": "test_admin_code_viewer", "path": "test/test_admin_code_viewer.py", "label": "코드 뷰어 테스트", "language": "python", "category": "테스트"},
    {"id": "test_entity_pipeline", "path": "test/test_entity_pipeline.py", "label": "개체 파이프라인 테스트", "language": "python", "category": "테스트"},
    {"id": "test_entity", "path": "test/test_entity.py", "label": "개체 추출 테스트", "language": "python", "category": "테스트"},
    {"id": "test_location_fallback", "path": "test/test_location_fallback.py", "label": "위치 보완 테스트", "language": "python", "category": "테스트"},
    {"id": "test_location_recovery", "path": "test/test_location_recovery.py", "label": "위치 재시도·복구 테스트", "language": "python", "category": "테스트"},
    {"id": "test_event_relationship_verifier", "path": "test/test_event_relationship_verifier.py", "label": "사건 관계 검증 테스트", "language": "python", "category": "테스트"},
    {"id": "test_stock_extractor", "path": "test/test_stock_extractor.py", "label": "관련주 추출 테스트", "language": "python", "category": "테스트"},
    {"id": "test_yfinance_prices", "path": "test/test_yfinance_prices.py", "label": "관련주 주가 조회 테스트", "language": "python", "category": "테스트"},
    {"id": "test_map_localization", "path": "test/test_map_localization.py", "label": "지도 사건 한국어 문구 테스트", "language": "python", "category": "테스트"},
    {"id": "test_rss_selection", "path": "test/test_rss_selection.py", "label": "RSS 선택 테스트", "language": "python", "category": "테스트"},
)
CODE_FILES_BY_ID = {entry["id"]: entry for entry in CODE_FILE_CATALOG}

LOGGER = logging.getLogger("geopulse.admin")
LOGGER.setLevel(logging.INFO)
LOGGER.propagate = False


def _utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _setup_server_logger():
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    if LOGGER.handlers:
        return

    handler = RotatingFileHandler(
        LOG_DIR / "admin-server.log",
        maxBytes=2 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    handler.setFormatter(
        logging.Formatter(
            "%(asctime)sZ %(levelname)s %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S",
        )
    )
    handler.formatter.converter = time.gmtime
    LOGGER.addHandler(handler)


def _public_events():
    """Expose only published map events and confirmed links between visible endpoints."""
    published = resolve_published_run(RUNS_DIR)
    if not published:
        return None
    run_id, directory, manifest = published
    if manifest.get("summary", {}).get("status") == "review_required":
        return None
    verify_manifest_against_disk(directory, manifest)
    display = _safe_json(directory / "map_display_events.json") or {}
    audit = _safe_json(directory / "event_relationship_verification_audit.json") or {}
    graph = audit.get("causal_graph")
    if not graph or display.get("run_id") != run_id or audit.get("run_id") != run_id:
        return None
    events = display.get("frontend_compatibility", {}).get("events", [])
    visible = {event["id"] for event in events}
    links = []
    for edge in graph["edges"]:
        a, b = edge["cause_event_id"], edge["effect_event_id"]
        if edge["verdict"] != "CONFIRMED" or a not in visible or b not in visible:
            continue
        evidence = [{"article_id": item["article_id"], "quote": item["quote"],
                     "publisher": item.get("publisher"), "url": item.get("url")}
                    for item in edge["evidence"] if item["role"] == "qwen"]
        links.append({
            "event_a_id": a, "event_b_id": b, "direction": "A_TO_B",
            "relation": "RELATED_EVENT", "relationship_type": "CAUSAL",
            "verification_level": "event_level", "event_level_verified": True,
            "reason": edge["explanation_ko"], "evidence": evidence,
            "causal_type": edge["relationship_type"],
            "intermediate_event_ids": edge["intermediate_event_ids"],
        })
    return {"schema_version": 1, "run_id": run_id, "events": events, "causalRelationships": links}


def _pipeline_status(run_id, return_code):
    """Recognize a published location warning, including the legacy exit code 3."""
    if return_code not in (0, 3):
        return "failed"

    default = "completed" if return_code == 0 else "failed"
    published = resolve_published_run(RUNS_DIR)
    if published is None or published[0] != run_id:
        return default

    _, run_dir, manifest = published
    summary = manifest.get("summary")
    if not isinstance(summary, dict) or manifest.get("integrity_verified") is not True:
        return "failed"
    if summary.get("status") not in ("partial_failure", "completed_with_warnings"):
        return default
    if summary.get("run_id") != run_id or summary.get("location_status") != "partial_failure":
        return "failed"
    try:
        verify_manifest_against_disk(run_dir, manifest)
    except (ArtifactIntegrityError, OSError) as error:
        LOGGER.error("Cannot verify published run %s: %s", run_id, error)
        return "failed"
    return "completed_with_warnings"


def _load_run_state():
    try:
        data = json.loads(RUN_STATE_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            # Older servers stored exit 3 as failed even after successful publication.
            if (
                data.get("status") in ("failed", "partial_failure")
                and data.get("return_code") == 3
                and not data.get("stop_requested")
            ):
                data["status"] = _pipeline_status(data.get("id"), data["return_code"])
            return data
    except (OSError, ValueError):
        pass
    return {
        "id": None,
        "status": "idle",
        "started_at": None,
        "finished_at": None,
        "selected_feed_count": 0,
        "use_grok": None,
        "map_localization_enabled": None,
        "importance_mode": "embedding",
        "stock_settings": {"model": "luna", "web_search": True, "min": 3, "target": 5, "max": 10},
        "checkpoint": "collection",
        "source_run_id": None,
        "return_code": None,
        "stop_requested": False,
        "log_path": str(PIPELINE_LOG.relative_to(ROOT_DIR)),
    }


RUN_LOCK = threading.Lock()
RUN_STATE = _load_run_state()
RUN_STATE.setdefault("stop_requested", False)
RUN_STATE.setdefault("map_localization_enabled", None)
RUN_STATE.setdefault("importance_mode", "embedding")
RUN_STATE.setdefault("stock_settings", {"model": "luna", "web_search": True, "min": 3, "target": 5, "max": 10})
RUN_PROCESS = None

if RUN_STATE.get("status") in {"starting", "running", "stopping"}:
    RUN_STATE["status"] = "interrupted"
    RUN_STATE["finished_at"] = _utc_now()
    RUN_STATE["stop_requested"] = False


def _save_run_state():
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    temporary = RUN_STATE_PATH.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(RUN_STATE, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temporary.replace(RUN_STATE_PATH)
    try:
        _record_terminal_run(RUN_STATE)
    except OSError:
        LOGGER.warning("Could not save pipeline history")


def _usage_metrics_for_dir(run_dir, expected_run_id=None):
    """Aggregate available usage audits without mixing data from other runs."""
    sources = (
        ("clustering", "cluster_pair_audit.json", "api_calls"),
        ("relationship_verification", "event_relationship_verification_audit.json", "api_calls"),
        ("reconciliation", "cluster_reconciliation_audit.json", "api_calls"),
        ("review_triage", "review_decisions.json", "api_calls"),
        ("location", "location_extraction_audit.json", "llm_api_calls"),
        ("stocks", "stock_extraction_audit.json", "api_calls"),
        ("map_localization", "map_display_events.json", "api_calls"),
        ("stock_prices", "stock_price_history.json", "api_calls"),
    )
    totals = {
        "api_calls": 0,
        "cache_hits": 0,
        "input_tokens": 0,
        "cached_input_tokens": 0,
        "output_tokens": 0,
        "reasoning_tokens": 0,
        "retry_api_calls": 0,
        "estimated_cost_usd": 0.0,
    }
    costs_available = False
    cost_incomplete = False
    stages = {}
    for stage, filename, call_field in sources:
        payload = _safe_json(run_dir / filename)
        if not isinstance(payload, dict):
            continue
        run_id = payload.get("run_id")
        if expected_run_id and run_id and run_id != expected_run_id:
            continue
        stats = (
            payload.get("llm_triage_stats")
            if stage == "review_triage"
            else payload.get("statistics")
        )
        if not isinstance(stats, dict):
            continue
        calls = stats.get(call_field)
        if call_field == "llm_api_calls":
            calls = (calls or 0) + (stats.get("geocoding_api_calls") or 0)
        calls = calls if type(calls) is int and calls >= 0 else 0
        retry_calls = stats.get("retry_api_calls", stats.get("retry_calls", 0))
        retry_calls = retry_calls if type(retry_calls) is int and retry_calls >= 0 else 0
        stage_row = {
            "api_calls": calls,
            "cache_hits": stats.get("cache_hits", 0) or 0,
            "input_tokens": stats.get("input_tokens", 0) or 0,
            "cached_input_tokens": stats.get("cached_input_tokens", 0) or 0,
            "output_tokens": stats.get("output_tokens", 0) or 0,
            "reasoning_tokens": stats.get("reasoning_tokens", 0) or 0,
            "retry_api_calls": retry_calls,
        }
        for key in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_tokens"):
            if type(stage_row[key]) is not int or stage_row[key] < 0:
                stage_row[key] = 0
        if type(stage_row["cache_hits"]) is not int or stage_row["cache_hits"] < 0:
            stage_row["cache_hits"] = 0
        estimate = stats.get("estimated_cost_usd")
        if type(estimate) in (int, float) and estimate >= 0:
            stage_row["estimated_cost_usd"] = float(estimate)
            totals["estimated_cost_usd"] += float(estimate)
            costs_available = True
        elif calls and stage in {"map_localization", "review_triage"}:
            # These stages record usage but do not persist a cost estimate.
            cost_incomplete = True
        for key in (
            "api_calls", "input_tokens", "cached_input_tokens", "output_tokens",
            "cache_hits", "reasoning_tokens", "retry_api_calls",
        ):
            totals[key] += stage_row[key]
        stages[stage] = stage_row
    totals["estimated_cost_usd"] = (
        round(totals["estimated_cost_usd"], 8) if costs_available else None
    )
    # News collection does not currently persist its Grok usage in a run audit.
    # Keep totals explicitly partial rather than implying a full invoice total.
    totals["cost_complete"] = (
        costs_available and not cost_incomplete and "news_collection" in stages
    )
    totals["cost_notes"] = [
        "News/Grok collection cost is not currently persisted in a run audit."
    ]
    if cost_incomplete:
        totals["cost_notes"].append(
            "At least one API-using stage has no saved cost estimate."
        )
    totals["stages"] = stages
    return totals


def _run_metrics_for_id(run_id):
    """Read usage only from this run's own artifacts."""
    run_dir = RUNS_DIR / str(run_id)
    try:
        run_dir.resolve(strict=True).relative_to(RUNS_DIR.resolve(strict=True))
    except (OSError, ValueError):
        return {}
    manifest = _safe_json(run_dir / "manifest.json")
    summary = manifest.get("summary") if isinstance(manifest, dict) else None
    summary = summary if isinstance(summary, dict) else {}
    return {
        **{
            key: summary[key]
            for key in ("articles", "passed", "review", "dropped", "events")
            if summary.get(key) is not None
        },
        **_usage_metrics_for_dir(run_dir, expected_run_id=str(run_id)),
    }


def _record_terminal_run(run):
    """Keep bounded, per-run records so dashboard history survives new runs."""
    if (
        not isinstance(run, dict)
        or not run.get("id")
        or run.get("status") not in {
            "completed", "completed_with_warnings", "stopped", "failed", "interrupted",
        }
        or not run.get("finished_at")
    ):
        return

    history_path = LOG_DIR / "admin-run-history.json"
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    try:
        saved = json.loads(history_path.read_text(encoding="utf-8"))
        history = [item for item in saved if isinstance(item, dict)] if isinstance(saved, list) else []
    except (OSError, ValueError):
        history = []

    record = {
        key: run.get(key)
        for key in (
            "id", "status", "started_at", "finished_at", "return_code",
            "selected_feed_count", "use_grok", "map_localization_enabled",
            "importance_mode", "checkpoint", "source_run_id",
            "stock_settings",
        )
    }
    record["metrics"] = _run_metrics_for_id(run["id"])
    for index, existing in enumerate(history):
        if isinstance(existing, dict) and existing.get("id") == run["id"]:
            history[index] = record
            break
    else:
        history.append(record)
    history = history[-250:]
    temporary = history_path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(history, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temporary.replace(history_path)


def _run_history_payload(limit=50):
    try:
        limit = max(1, min(int(limit), 100))
    except (TypeError, ValueError):
        limit = 50
    try:
        history = json.loads(
            (LOG_DIR / "admin-run-history.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        history = []
    if not isinstance(history, list):
        history = []
    history = [item for item in history if isinstance(item, dict)]
    by_id = {}
    published_run_ids = set()
    try:
        run_dirs = list(RUNS_DIR.iterdir())
    except OSError:
        run_dirs = []
    for run_dir in run_dirs:
        if not run_dir.is_dir() or run_dir.is_symlink():
            continue
        manifest = _safe_json(run_dir / "manifest.json")
        if (
            not isinstance(manifest, dict)
            or manifest.get("run_id") != run_dir.name
            or manifest.get("integrity_verified") is not True
        ):
            continue
        published_run_ids.add(run_dir.name)
        summary = manifest.get("summary")
        summary = summary if isinstance(summary, dict) else {}
        published_at = manifest.get("created_at")
        by_id[run_dir.name] = {
            "id": run_dir.name,
            "status": summary.get("status", "completed"),
            "started_at": None,
            "finished_at": published_at,
            "published_at": published_at,
            "return_code": None,
            "metrics": _run_metrics_for_id(run_dir.name),
        }
    for item in history:
        if item.get("id"):
            by_id[item["id"]] = item
    with RUN_LOCK:
        current = {
            key: RUN_STATE.get(key)
            for key in (
                "id", "status", "started_at", "finished_at", "return_code",
                "selected_feed_count", "use_grok", "map_localization_enabled",
                "importance_mode", "checkpoint", "source_run_id",
                "stock_settings",
            )
        }
    if current.get("id") and current["id"] not in by_id:
        current["metrics"] = _run_metrics_for_id(current["id"])
        by_id[current["id"]] = current
    if current.get("id") and current["id"] in by_id:
        by_id[current["id"]].update(current)
    for run_id, item in by_id.items():
        item["artifacts_available"] = run_id in published_run_ids
    history = list(by_id.values())
    history.sort(
        key=lambda item: str(
            item.get("started_at")
            or item.get("published_at")
            or item.get("finished_at")
            or ""
        ),
        reverse=True,
    )
    return {
        "runs": history[:limit],
        "total": len(history),
        "limit": limit,
    }


def _safe_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _resolve_artifact_source(run_id=None):
    """Resolve one verified published run, or the latest/legacy artifact source."""
    if run_id is not None:
        try:
            validate_run_id(run_id)
        except ValueError:
            raise FileNotFoundError from None

        run_dir = RUNS_DIR / run_id
        try:
            resolved_runs = RUNS_DIR.resolve(strict=True)
            resolved_dir = run_dir.resolve(strict=True)
            resolved_dir.relative_to(resolved_runs)
        except (OSError, ValueError):
            raise FileNotFoundError from None
        if (
            run_dir.is_symlink()
            or not resolved_dir.is_dir()
            or resolved_dir.parent != resolved_runs
        ):
            raise FileNotFoundError

        manifest_path = resolved_dir / "manifest.json"
        if not manifest_path.is_file() or manifest_path.is_symlink():
            raise FileNotFoundError
        manifest = _safe_json(manifest_path)
        if (
            not isinstance(manifest, dict)
            or manifest.get("run_id") != run_id
            or manifest.get("integrity_verified") is not True
        ):
            raise FileNotFoundError
        try:
            verify_manifest_against_disk(resolved_dir, manifest)
        except ArtifactIntegrityError as error:
            raise ValueError(f"Run {run_id} failed manifest verification") from error
        return "published", run_id, resolved_dir, manifest

    published = resolve_published_run(RUNS_DIR)
    if published is not None:
        run_id, run_dir, manifest = published
        return "published", run_id, run_dir, manifest
    return "legacy", None, RAW_DIR, None


def _list_count(filename, base_dir=None):
    target_dir = base_dir if base_dir is not None else _resolve_artifact_source()[2]
    value = _safe_json(target_dir / filename)
    return len(value) if isinstance(value, list) else None


def _read_metrics():
    source_kind, source_run_id, artifact_dir, _ = _resolve_artifact_source()
    statistics = {}
    audit = _safe_json(artifact_dir / "cluster_pair_audit.json")
    if isinstance(audit, dict) and isinstance(audit.get("statistics"), dict):
        statistics = audit["statistics"]
    usage = _usage_metrics_for_dir(
        artifact_dir,
        expected_run_id=source_run_id if source_kind == "published" else None,
    )

    passed = _list_count("semantic_filtered_news.json", artifact_dir)
    review = _list_count("review_news.json", artifact_dir)
    review_decisions = _safe_json(artifact_dir / "review_decisions.json")
    approved_review = (
        review_decisions.get("counts", {}).get("approved")
        if isinstance(review_decisions, dict)
        and isinstance(review_decisions.get("counts"), dict)
        else None
    )
    candidates = statistics.get("input_articles")
    if candidates is None and passed is not None:
        if approved_review is not None:
            candidates = passed + approved_review
        elif review is not None:
            candidates = passed + review
    events = _list_count("clustered_events.json", artifact_dir)
    merged_articles = statistics.get("merged_articles")
    if merged_articles is None and candidates is not None and events is not None:
        merged_articles = candidates - events

    relationships_data = _safe_json(artifact_dir / "event_relationships.json")
    relationship_count = statistics.get("event_relationship_count")
    relationship_conflicts = statistics.get("event_relationship_conflict_count")
    if isinstance(relationships_data, dict):
        rels = relationships_data.get("relationships")
        if isinstance(rels, list):
            if relationship_count is None:
                relationship_count = len(rels)
            if relationship_conflicts is None:
                relationship_conflicts = sum(bool(item.get("conflicts")) for item in rels)

    data_files = [
        artifact_dir / name
        for name in (
            "news.json",
            "semantic_filtered_news.json",
            "review_news.json",
            "review_decisions.json",
            "dropped_news.json",
            "clustered_events.json",
            "event_relationships.json",
            "cluster_pair_audit.json",
        )
    ]
    existing_mtimes = [
        path.stat().st_mtime
        for path in data_files
        if path.exists()
    ]
    updated_at = (
        datetime.fromtimestamp(
            max(existing_mtimes),
            timezone.utc
        ).isoformat(timespec="seconds")
        if existing_mtimes
        else None
    )

    metrics = {
        "articles": _list_count("news.json", artifact_dir),
        "passed": passed,
        "review": review,
        "dropped": _list_count("dropped_news.json", artifact_dir),
        "candidates": candidates,
        "events": events,
        "merged_articles": merged_articles,
        "api_calls": usage.get("api_calls"),
        "llm_pairs": statistics.get("llm_pairs"),
        "cache_hits": usage.get("cache_hits"),
        "input_tokens": usage.get("input_tokens"),
        "cached_input_tokens": usage.get("cached_input_tokens"),
        "output_tokens": usage.get("output_tokens"),
        "estimated_cost_usd": usage.get("estimated_cost_usd"),
        "cost_complete": usage.get("cost_complete"),
        "retry_api_calls": usage.get("retry_api_calls"),
        "retry_pairs": statistics.get("retry_pairs"),
        "retry_estimated_cost_usd": statistics.get("retry_estimated_cost_usd"),
        "event_relationship_count": relationship_count,
        "event_relationship_conflict_count": relationship_conflicts,
        "unverified_candidates": statistics.get("unverified_candidates"),
        "relation_counts": statistics.get("relation_counts", {}),
    }
    has_saved_output = any(path.exists() for path in data_files)
    return (metrics if has_saved_output else None), updated_at


def _read_tail(path, limit):
    try:
        with path.open("r", encoding="utf-8", errors="replace") as file:
            lines = file.readlines()
    except OSError:
        return []
    return [_redact(line.rstrip("\r\n")) for line in lines[-limit:]]


def _read_run_tail(path, limit, run_id):
    """Return only lines written after the requested run's ID marker."""
    marker = f"[RUN] id={run_id}"
    newer_lines = []

    try:
        with path.open("r", encoding="utf-8", errors="replace") as file:
            current_lines = file.readlines()
    except OSError:
        current_lines = []

    for index, line in enumerate(current_lines):
        if marker in line:
            selected = current_lines[index:]
            return [_redact(item.rstrip("\r\n")) for item in selected[-limit:]]
    newer_lines = current_lines

    # A long run can rotate the start marker into a backup. Walk from newest
    # to oldest, then append newer files in chronological order once found.
    for backup_index in range(1, 6):
        backup = path.with_name(f"{path.name}.{backup_index}")
        try:
            with backup.open("r", encoding="utf-8", errors="replace") as file:
                lines = file.readlines()
        except OSError:
            continue
        for index, line in enumerate(lines):
            if marker in line:
                selected = lines[index:] + newer_lines
                return [_redact(item.rstrip("\r\n")) for item in selected[-limit:]]
        newer_lines = lines + newer_lines
    return []


def _redact(line):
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
    return line


def _safe_log_path(entry):
    path = LOG_DIR / entry["filename"]
    try:
        root = LOG_DIR.resolve(strict=True)
        resolved = path.resolve(strict=True)
        resolved.relative_to(root)
    except (OSError, ValueError):
        raise FileNotFoundError from None
    if path.is_symlink() or not resolved.is_file() or resolved.parent != root:
        raise FileNotFoundError
    return resolved


def _read_redacted_log(entry):
    path = _safe_log_path(entry)
    if path.stat().st_size > MAX_LOG_FILE_BYTES:
        raise OverflowError
    raw = path.read_bytes()
    if len(raw) > MAX_LOG_FILE_BYTES:
        raise OverflowError
    text = raw.decode("utf-8", errors="replace")
    redacted = "\n".join(_redact(line) for line in text.splitlines())
    if text.endswith(("\n", "\r")):
        redacted += "\n"
    return path, redacted.encode("utf-8")


def _log_files_payload():
    files = []
    for entry in LOG_FILE_CATALOG:
        item = {
            **entry,
            "available": False,
            "size_bytes": None,
            "modified_at": None,
            "download_url": None,
        }
        try:
            path = _safe_log_path(entry)
            stat = path.stat()
            item["available"] = stat.st_size <= MAX_LOG_FILE_BYTES
            item["size_bytes"] = stat.st_size
            item["modified_at"] = datetime.fromtimestamp(
                stat.st_mtime,
                timezone.utc,
            ).isoformat(timespec="seconds")
            if item["available"]:
                item["download_url"] = (
                    f"/api/admin/log-files/{entry['id']}/download"
                )
        except OSError:
            pass
        files.append(item)
    return {
        "files": files,
        "available_count": sum(item["available"] for item in files),
        "redacted": True,
    }


def _load_log_download(log_id):
    entry = LOG_FILES_BY_ID.get(log_id)
    if entry is None:
        raise FileNotFoundError
    _, content = _read_redacted_log(entry)
    return entry, content


def _build_log_archive():
    log_files = []
    total_size = 0
    for entry in LOG_FILE_CATALOG:
        try:
            path, content = _read_redacted_log(entry)
        except FileNotFoundError:
            continue
        total_size += len(content)
        if total_size > MAX_LOG_ARCHIVE_BYTES:
            raise OverflowError
        log_files.append({
            "id": entry["id"],
            "filename": entry["filename"],
            "label": entry["label"],
            "size_bytes": len(content),
            "modified_at": datetime.fromtimestamp(
                path.stat().st_mtime,
                timezone.utc,
            ).isoformat(timespec="seconds"),
            "sha256": hashlib.sha256(content).hexdigest(),
            "content": content,
        })
    if not log_files:
        raise FileNotFoundError

    manifest = {
        "schema_version": 1,
        "created_at": _utc_now(),
        "redacted": True,
        "files": [
            {
                key: item[key]
                for key in (
                    "id",
                    "filename",
                    "label",
                    "size_bytes",
                    "modified_at",
                    "sha256",
                )
            }
            for item in log_files
        ],
    }
    output = io.BytesIO()
    with zipfile.ZipFile(
        output,
        mode="w",
        compression=zipfile.ZIP_DEFLATED,
        compresslevel=6,
    ) as archive:
        for item in log_files:
            archive.writestr(item["filename"], item["content"])
        archive.writestr(
            "manifest.json",
            json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"),
        )
    compressed = output.getvalue()
    if len(compressed) > MAX_LOG_ARCHIVE_BYTES:
        raise OverflowError
    return compressed


def _read_run_log_lines(run_id):
    """Return one run's redacted log section across the current log and backups."""
    try:
        validate_run_id(run_id)
    except ValueError:
        raise FileNotFoundError from None

    lines = []
    capturing = False
    selected_bytes = 0
    marker_pattern = re.compile(r"\[RUN\]\s+id=([A-Za-z0-9][A-Za-z0-9._-]{0,127})")

    # Backup index increases toward older data, so reverse the catalog to read
    # chronologically and stop at the next execution marker.
    for entry in reversed(LOG_FILE_CATALOG):
        try:
            _, content = _read_redacted_log(entry)
        except FileNotFoundError:
            continue
        for line in content.decode("utf-8", errors="replace").splitlines():
            match = marker_pattern.search(line)
            if match:
                marker_run_id = match.group(1)
                if capturing and marker_run_id != run_id:
                    return lines
                if marker_run_id == run_id:
                    capturing = True
            if capturing:
                lines.append(line)
                selected_bytes += len(line.encode("utf-8")) + 1
                if selected_bytes > MAX_LOG_ARCHIVE_BYTES:
                    raise OverflowError
    return lines


def _run_analysis_snapshot(run_id):
    try:
        validate_run_id(run_id)
    except ValueError:
        raise FileNotFoundError from None
    path = LOG_DIR / "analysis" / f"{run_id}.json"
    try:
        root = LOG_DIR.resolve(strict=True)
        resolved = path.resolve(strict=True)
        resolved.relative_to(root)
    except (OSError, ValueError):
        return None
    if path.is_symlink() or not resolved.is_file() or resolved.parent != (root / "analysis"):
        return None
    if resolved.stat().st_size > MAX_LOG_FILE_BYTES:
        raise OverflowError
    content = resolved.read_bytes()
    try:
        payload = json.loads(content)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or payload.get("run_id") != run_id:
        return None
    return content


def _run_log_payload(run_id, limit=500):
    try:
        limit = max(1, min(int(limit), 5000))
    except (TypeError, ValueError):
        limit = 500
    lines = _read_run_log_lines(run_id)
    with RUN_LOCK:
        active = (
            RUN_STATE.get("id") == run_id
            and RUN_STATE.get("status") in ACTIVE_RUN_STATUSES
        )
    progress = read_analysis_progress(LOG_DIR, run_id, active)
    return {
        "run_id": run_id,
        "lines": lines[-limit:],
        "total_lines": len(lines),
        "analysis": progress,
        "available": bool(lines) or progress is not None,
    }


def _build_run_log_archive(run_id):
    lines = _read_run_log_lines(run_id)
    log_content = ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8")
    progress_content = _run_analysis_snapshot(run_id)
    archive_files = []
    if log_content:
        archive_files.append({
            "filename": f"geopulse-{run_id}.log",
            "content": log_content,
        })
    if progress_content is not None:
        archive_files.append({
            "filename": "analysis-progress.json",
            "content": progress_content,
        })
    if not archive_files:
        raise FileNotFoundError
    if sum(len(item["content"]) for item in archive_files) > MAX_LOG_ARCHIVE_BYTES:
        raise OverflowError

    manifest_files = [
        {
            "filename": item["filename"],
            "size_bytes": len(item["content"]),
            "sha256": hashlib.sha256(item["content"]).hexdigest(),
        }
        for item in archive_files
    ]
    manifest = {
        "schema_version": 1,
        "run_id": run_id,
        "redacted": True,
        "files": manifest_files,
    }
    output = io.BytesIO()
    with zipfile.ZipFile(
        output,
        mode="w",
        compression=zipfile.ZIP_DEFLATED,
        compresslevel=6,
    ) as archive:
        for item in archive_files:
            archive.writestr(item["filename"], item["content"])
        archive.writestr(
            "manifest.json",
            json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"),
        )
    compressed = output.getvalue()
    if len(compressed) > MAX_LOG_ARCHIVE_BYTES:
        raise OverflowError
    return compressed


def _relationships_payload(limit=50):
    _, _, artifact_dir, _ = _resolve_artifact_source()
    data = _safe_json(artifact_dir / "event_relationships.json")
    if not isinstance(data, dict) or not isinstance(data.get("relationships"), list):
        return {
            "available": False,
            "relationship_count": 0,
            "conflict_count": 0,
            "verification_level": "article_pair_only",
            "event_level_verified": False,
            "verification_note": "사건 간 관계 파일이 아직 생성되지 않았습니다.",
            "relationships": [],
        }
    relationships = data["relationships"]
    conflict_count = sum(bool(item.get("conflicts")) for item in relationships)
    return {
        "available": True,
        "relationship_count": len(relationships),
        "conflict_count": conflict_count,
        "verification_level": "article_pair_only",
        "event_level_verified": False,
        "verification_note": data.get("verification_note", ""),
        "relationships": relationships[:limit],
    }


def _review_queue_payload():
    _, _, artifact_dir, _ = _resolve_artifact_source()
    review_articles = _safe_json(artifact_dir / "review_news.json")
    if not isinstance(review_articles, list):
        review_articles = []
    approvals = load_review_approvals(DEFAULT_APPROVALS_PATH)
    items = []
    counts = {"approve": 0, "reject": 0, "pending": 0}
    for article in review_articles:
        if not isinstance(article, dict):
            continue
        key = article_review_key(article)
        saved = approvals.get(key)
        decision = saved["decision"] if saved else "pending"
        counts[decision] += 1
        items.append({
            "article_id": key,
            "title": article.get("title"),
            "publisher": article.get("publisher"),
            "original_url": article.get("original_url"),
            "published_at": article.get("published_at"),
            "category": article.get("category"),
            "best_relevant_category": article.get("best_relevant_category"),
            "irrelevant_category": article.get("irrelevant_category"),
            "relevance_prob": article.get("relevance_prob"),
            "semantic_margin": article.get("semantic_margin"),
            "filter_reason": article.get("reason"),
            "decision": decision,
            "decision_reason": saved["reason"] if saved else "",
            "decided_at": saved.get("decided_at") if saved else None,
        })
    return {
        "total": len(items),
        "counts": counts,
        "items": items,
    }


def _feed_list():
    return [
        {
            "id": f"{publisher}:{category}",
            "publisher": publisher,
            "category": category,
        }
        for publisher, feeds in RSS_SOURCES.items()
        for category in feeds
    ]


def _files_payload(run_id=None):
    with RUN_LOCK:
        run = {
            key: RUN_STATE.get(key)
            for key in (
                "id",
                "status",
                "started_at",
                "finished_at",
                "selected_feed_count",
            )
        }

    source_kind, selected_run_id, artifact_dir, manifest = _resolve_artifact_source(run_id)
    run_active = run["status"] in ACTIVE_RUN_STATUSES
    manifest_by_filename = {}
    if isinstance(manifest, dict) and isinstance(manifest.get("files"), list):
        manifest_by_filename = {
            item["filename"]: item
            for item in manifest["files"]
            if isinstance(item, dict) and "filename" in item
        }

    files = []
    for entry in JSON_FILE_CATALOG:
        path = artifact_dir / entry["filename"]
        available = path.is_file() and not path.is_symlink()
        if source_kind == "published":
            available = available and entry["filename"] in manifest_by_filename
        size_bytes = None
        modified_at = None

        if available:
            try:
                stat = path.stat()
                size_bytes = stat.st_size
                modified_at = datetime.fromtimestamp(
                    stat.st_mtime,
                    timezone.utc,
                ).isoformat(timespec="seconds")
            except OSError:
                available = False

        record = {
            **entry,
            "available": available,
            "downloadable": (
                available
                and not run_active
                and size_bytes <= MAX_DOWNLOAD_SIZE_BYTES
            ),
            "viewable": (
                available
                and not run_active
                and size_bytes <= MAX_JSON_PREVIEW_BYTES
            ),
            "size_bytes": size_bytes,
            "modified_at": modified_at,
            "download_url": (
                f"/api/admin/files/{entry['id']}/download"
                + (f"?run_id={selected_run_id}" if selected_run_id else "")
                if available
                else None
            ),
        }
        if selected_run_id is not None:
            record["run_id"] = selected_run_id
        if selected_run_id is not None and entry["filename"] in manifest_by_filename:
            m_entry = manifest_by_filename[entry["filename"]]
            record["record_count"] = m_entry.get("record_count")
            record["sha256"] = m_entry.get("sha256")
        files.append(record)

    payload = {"run": run, "files": files}
    if selected_run_id is not None:
        payload["selected_run_id"] = selected_run_id
        payload["published_run_id"] = selected_run_id
    latest = resolve_published_run(RUNS_DIR)
    payload["latest_published_run_id"] = latest[0] if latest else None
    return payload


def _safe_code_path(entry):
    relative_path = Path(entry["path"])
    if relative_path.is_absolute() or ".." in relative_path.parts:
        raise FileNotFoundError

    path = ROOT_DIR
    for part in relative_path.parts:
        path = path / part
        if path.is_symlink():
            raise FileNotFoundError

    try:
        resolved = path.resolve(strict=True)
        resolved.relative_to(ROOT_DIR.resolve())
    except (OSError, ValueError):
        raise FileNotFoundError from None
    if not resolved.is_file():
        raise FileNotFoundError
    return resolved


def _redact_source(content):
    content = re.sub(
        r"(?im)^(\s*(?:export\s+)?(?:OPENAI_API_KEY|XAI_API_KEY|"
        r"FREE_NEWS_API_KEY|SESSION_SECRET|SECRET_KEY|API_KEY)\s*=\s*)"
        r"(?!os\.environ\b|os\.getenv\b|environ\.get\b|None\b)"
        r"[^\r\n]+$",
        r"\1[REDACTED]",
        content,
    )
    content = re.sub(
        r"(?i)([\"']?(?:OPENAI_API_KEY|XAI_API_KEY|FREE_NEWS_API_KEY|"
        r"SESSION_SECRET|SECRET_KEY|API_KEY|ACCESS_TOKEN|PRIVATE_KEY)"
        r"[\"']?\s*:\s*)([\"'])([^\"']{8,})\2",
        r"\1\2[REDACTED]\2",
        content,
    )
    content = re.sub(
        r"(?i)\b(Bearer\s+)\S+",
        r"\1[REDACTED]",
        content,
    )
    content = re.sub(
        r"\b(?:sk-[A-Za-z0-9_-]{12,}|xai-[A-Za-z0-9_-]{12,}|"
        r"AKIA[A-Z0-9]{16}|AIza[0-9A-Za-z\-_]{35})\b",
        "[REDACTED_SECRET]",
        content,
    )
    content = re.sub(
        r"-----BEGIN ([A-Z0-9 ]*(?:PRIVATE KEY|SECRET KEY))-----"
        r".*?-----END \1-----",
        "[REDACTED_PRIVATE_KEY]",
        content,
        flags=re.DOTALL,
    )
    return content


def _code_files_payload():
    files = []
    for entry in CODE_FILE_CATALOG:
        record = {**entry, "available": False, "size_bytes": None, "modified_at": None}
        try:
            path = _safe_code_path(entry)
            stat = path.stat()
            record["size_bytes"] = stat.st_size
            record["modified_at"] = datetime.fromtimestamp(
                stat.st_mtime,
                timezone.utc,
            ).isoformat(timespec="seconds")
            record["available"] = stat.st_size <= MAX_CODE_FILE_BYTES
        except OSError:
            pass
        files.append(record)
    return {"read_only": True, "files": files}


def _load_code_file(file_id):
    entry = CODE_FILES_BY_ID.get(file_id)
    if entry is None:
        raise FileNotFoundError

    path = _safe_code_path(entry)
    content_bytes = path.read_bytes()
    if len(content_bytes) > MAX_CODE_FILE_BYTES:
        raise OverflowError
    try:
        content = content_bytes.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("Source file is not valid UTF-8") from None

    content = _redact_source(content)
    return {
        **entry,
        "content": content,
        "line_count": len(content.splitlines()) or 1,
        "size_bytes": len(content_bytes),
        "modified_at": datetime.fromtimestamp(
            path.stat().st_mtime,
            timezone.utc,
        ).isoformat(timespec="seconds"),
    }


def _build_source_archive():
    source_files = []
    total_size = 0
    for entry in CODE_FILE_CATALOG:
        file_data = _load_code_file(entry["id"])
        relative_path = Path(entry["path"])
        if relative_path.is_absolute() or ".." in relative_path.parts:
            raise FileNotFoundError
        content = file_data["content"].encode("utf-8")
        total_size += len(content)
        if total_size > MAX_CODE_ARCHIVE_BYTES:
            raise OverflowError
        source_files.append((relative_path.as_posix(), content))

    output = io.BytesIO()
    with zipfile.ZipFile(
        output,
        mode="w",
        compression=zipfile.ZIP_DEFLATED,
        compresslevel=6,
    ) as archive:
        for relative_path, content in source_files:
            archive.writestr(relative_path, content)

    compressed = output.getvalue()
    if len(compressed) > MAX_CODE_ARCHIVE_BYTES:
        raise OverflowError
    return compressed


def _load_allowlisted_json(file_id, max_bytes, run_id=None):
    entry = JSON_FILES_BY_ID.get(file_id)
    if entry is None:
        raise FileNotFoundError

    with RUN_LOCK:
        if RUN_STATE.get("status") in ACTIVE_RUN_STATUSES:
            raise RuntimeError("Pipeline is active")

        source_kind, _, artifact_dir, manifest = _resolve_artifact_source(run_id)
        if source_kind == "published":
            allowed_names = {
                item["filename"]
                for item in (manifest.get("files") or [])
                if isinstance(item, dict) and "filename" in item
            }
            if entry["filename"] not in allowed_names:
                raise FileNotFoundError

        resolved_root = artifact_dir.resolve()
        path = artifact_dir / entry["filename"]
        if (
            not path.is_file()
            or path.is_symlink()
            or path.resolve().parent != resolved_root
        ):
            raise FileNotFoundError

        if path.stat().st_size > max_bytes:
            raise OverflowError

        content = path.read_bytes()

    try:
        parsed = json.loads(content)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError("Stored JSON is incomplete or invalid") from error

    return entry, content, parsed


def _load_download_file(file_id, run_id=None):
    entry, content, _ = _load_allowlisted_json(
        file_id,
        MAX_DOWNLOAD_SIZE_BYTES,
        run_id=run_id,
    )
    return entry, content


def _build_json_archive(run_id=None):
    """Create one consistent ZIP strictly from one completed published run."""
    archive_files = []
    total_size = 0
    snapshot_run = None

    with RUN_LOCK:
        run_status = RUN_STATE.get("status")
        if run_status in ACTIVE_RUN_STATUSES:
            raise RuntimeError("Pipeline is active")

        source_kind, selected_run_id, artifact_dir, published_manifest = (
            _resolve_artifact_source(run_id)
        )
        if source_kind == "published":
            try:
                verify_manifest_against_disk(artifact_dir, published_manifest)
            except ArtifactIntegrityError as error:
                raise ValueError(str(error)) from error

            resolved_root = artifact_dir.resolve()
            allowed_archive_names = {
                item["filename"] for item in JSON_FILE_CATALOG
            }
            for m_entry in published_manifest["files"]:
                filename = m_entry["filename"]
                if filename not in allowed_archive_names:
                    continue
                path = artifact_dir / filename
                if (
                    not path.is_file()
                    or path.is_symlink()
                    or path.resolve().parent != resolved_root
                ):
                    raise ValueError(f"Missing published artifact: {filename}")
                size = path.stat().st_size
                if size > MAX_DOWNLOAD_SIZE_BYTES:
                    raise OverflowError
                content = path.read_bytes()
                total_size += len(content)
                if total_size > MAX_JSON_ARCHIVE_BYTES:
                    raise OverflowError
                archive_files.append({
                    "filename": filename,
                    "content": content,
                })

            if not archive_files:
                raise FileNotFoundError

            manifest = dict(published_manifest)
            manifest.setdefault("snapshot_id", selected_run_id)
        else:
            if run_status in {"interrupted", "failed"}:
                raise RuntimeError("Latest pipeline run did not complete")
            snapshot_run = {
                key: RUN_STATE.get(key)
                for key in (
                    "id",
                    "status",
                    "started_at",
                    "finished_at",
                )
            }
            resolved_root = artifact_dir.resolve()
            created_at = _utc_now()
            snapshot_id = snapshot_run.get("id") or "latest-available"
            if run_id is not None:
                snapshot_id = run_id
            manifest_files = []
            for entry in JSON_FILE_CATALOG:
                path = artifact_dir / entry["filename"]
                if (
                    not path.is_file()
                    or path.is_symlink()
                    or path.resolve().parent != resolved_root
                ):
                    continue
                size = path.stat().st_size
                if size > MAX_DOWNLOAD_SIZE_BYTES:
                    raise OverflowError
                content = path.read_bytes()
                try:
                    parsed = json.loads(content)
                except (UnicodeDecodeError, json.JSONDecodeError) as error:
                    raise ValueError(
                        f"Stored JSON is incomplete or invalid: {entry['filename']}"
                    ) from error
                total_size += len(content)
                if total_size > MAX_JSON_ARCHIVE_BYTES:
                    raise OverflowError
                modified_at = datetime.fromtimestamp(
                    path.stat().st_mtime,
                    timezone.utc,
                ).isoformat(timespec="seconds")
                archive_files.append({
                    "filename": entry["filename"],
                    "content": content,
                })
                manifest_files.append({
                    "id": entry["id"],
                    "filename": entry["filename"],
                    "label": entry["label"],
                    "run_id": snapshot_id,
                    "size_bytes": len(content),
                    "sha256": hashlib.sha256(content).hexdigest(),
                    "record_count": count_records(entry["filename"], parsed),
                    "schema_version": 1,
                    "created_at": created_at,
                    "modified_at": modified_at,
                })

            if not archive_files:
                raise FileNotFoundError

            manifest = {
                "schema_version": 1,
                "run_id": snapshot_id,
                "snapshot_id": snapshot_id,
                "created_at": created_at,
                "run": snapshot_run,
                "files": manifest_files,
            }

    output = io.BytesIO()
    with zipfile.ZipFile(
        output,
        mode="w",
        compression=zipfile.ZIP_DEFLATED,
        compresslevel=6,
    ) as archive:
        for item in archive_files:
            archive.writestr(item["filename"], item["content"])
        archive.writestr(
            "manifest.json",
            json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"),
        )

    compressed = output.getvalue()
    if len(compressed) > MAX_JSON_ARCHIVE_BYTES:
        raise OverflowError
    return compressed, manifest


def _load_json_preview(file_id, run_id=None):
    entry, _, content = _load_allowlisted_json(
        file_id,
        MAX_JSON_PREVIEW_BYTES,
        run_id=run_id,
    )
    return {
        "id": entry["id"],
        "filename": entry["filename"],
        "label": entry["label"],
        "content": content,
    }


def _live_api_metrics():
    lines = _read_tail(PIPELINE_LOG, 10000)
    start_indexes = [
        index
        for index, line in enumerate(lines)
        if "=== GeoPulse pipeline started ===" in line
    ]
    if start_indexes:
        lines = lines[start_indexes[-1] + 1:]

    api_calls = sum("[API CALL]" in line for line in lines)
    llm_pairs = 0
    for line in lines:
        match = re.search(r"\[API\] Batch \d+ \| (\d+) pairs", line)
        if match:
            llm_pairs += int(match.group(1))
    return api_calls, llm_pairs


def _state_payload():
    with RUN_LOCK:
        run = {
            key: RUN_STATE.get(key)
            for key in (
                "id",
                "status",
                "started_at",
                "finished_at",
                "return_code",
                "selected_feed_count",
                "use_grok",
                "map_localization_enabled",
                "importance_mode",
                "stock_settings",
                "checkpoint",
                "source_run_id",
            )
        }
    if run.get("importance_mode") not in ("embedding", "direct_llm"):
        run["importance_mode"] = "embedding"

    run["analysis"] = read_analysis_progress(
        LOG_DIR, run["id"], run["status"] in ACTIVE_RUN_STATUSES
    )
    published = resolve_published_run(RUNS_DIR)
    metrics, updated_at = _read_metrics()
    metrics_scope = "latest_saved_results"

    if run["status"] in {"starting", "running", "stopping"}:
        api_calls, llm_pairs = _live_api_metrics()
        live_usage = _run_metrics_for_id(run.get("id")) if run.get("id") else {}
        metrics = metrics or {}
        for key in (
            "cache_hits", "input_tokens", "cached_input_tokens", "output_tokens",
            "estimated_cost_usd", "cost_complete", "retry_api_calls",
        ):
            metrics[key] = live_usage.get(key)
        metrics["api_calls"] = max(api_calls, live_usage.get("api_calls") or 0)
        metrics["llm_pairs"] = llm_pairs
        metrics_scope = "current_run_live"

    return {
        "run": run,
        "metrics": metrics,
        "metrics_scope": metrics_scope,
        "updated_at": updated_at,
        "latest_published_run_id": published[0] if published else None,
        "capabilities": {
            "force_stop": True,
        },
    }


def _run_pipeline(
    run_id,
    feed_ids,
    use_grok=True,
    checkpoint="collection",
    source_run_id=None,
    map_localization_enabled=True,
    importance_mode="embedding",
    stock_settings=None,
):
    global RUN_PROCESS

    environment = os.environ.copy()
    environment["GEOPULSE_LOG_PATH"] = str(PIPELINE_LOG)
    environment["GEOPULSE_RUN_ID"] = str(run_id)
    environment["GEOPULSE_MAP_LOCALIZATION"] = (
        "1" if map_localization_enabled else "0"
    )
    stock_settings = stock_settings or {}
    environment["GEOPULSE_STOCK_MODEL"] = stock_settings.get("model", "luna")
    environment["GEOPULSE_STOCK_LOCAL_LLM"] = "1" if stock_settings.get("model") == "qwen" else "0"
    environment["GEOPULSE_STOCK_WEB_SEARCH"] = "1" if stock_settings.get("web_search", True) else "0"
    for name in ("min", "target", "max"):
        environment[f"GEOPULSE_STOCK_{name.upper()}_STOCKS"] = str(stock_settings.get(name, {"min": 3, "target": 5, "max": 10}[name]))
    command = [
        sys.executable,
        str(ROOT_DIR / "main.py"),
        "--run-id",
        str(run_id),
        "--start-from",
        checkpoint,
        "--importance-mode",
        importance_mode,
    ]
    if checkpoint != "collection":
        command.extend(["--source-run-id", str(source_run_id)])
    else:
        for feed_id in feed_ids:
            command.extend(["--feed-id", feed_id])
    if not use_grok:
        command.append("--no-grok")

    try:
        process = subprocess.Popen(
            command,
            cwd=ROOT_DIR,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        with RUN_LOCK:
            RUN_PROCESS = process
            stop_requested = (
                RUN_STATE.get("id") == run_id
                and RUN_STATE.get("stop_requested") is True
            )
            RUN_STATE["status"] = "stopping" if stop_requested else "running"
            _save_run_state()

        if stop_requested:
            stop_worker = threading.Thread(
                target=_terminate_pipeline_process,
                args=(run_id, process),
                name=f"geopulse-stop-{run_id}",
                daemon=True,
            )
            stop_worker.start()

        output, _ = process.communicate()
        if output:
            with PIPELINE_LOG.open("a", encoding="utf-8") as log_file:
                log_file.write(output)

        with RUN_LOCK:
            was_stop_requested = (
                RUN_STATE.get("id") == run_id
                and RUN_STATE.get("stop_requested") is True
            )
            RUN_STATE["status"] = (
                "stopped"
                if was_stop_requested
                else _pipeline_status(run_id, process.returncode)
            )
            RUN_STATE["return_code"] = process.returncode
            RUN_STATE["finished_at"] = _utc_now()
            RUN_PROCESS = None
            _save_run_state()
    except Exception:
        LOGGER.exception("Could not start or monitor pipeline run %s", run_id)
        with RUN_LOCK:
            was_stop_requested = (
                RUN_STATE.get("id") == run_id
                and RUN_STATE.get("stop_requested") is True
            )
            RUN_STATE["status"] = "stopped" if was_stop_requested else "failed"
            RUN_STATE["return_code"] = 1
            RUN_STATE["finished_at"] = _utc_now()
            RUN_PROCESS = None
            _save_run_state()


def _terminate_pipeline_process(run_id, process):
    """Send SIGTERM to only this pipeline process, then SIGKILL if needed."""
    global RUN_PROCESS

    try:
        if process.poll() is None:
            process.terminate()

            try:
                process.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                LOGGER.warning(
                    "Pipeline run %s did not stop after SIGTERM; sending SIGKILL",
                    run_id,
                )
                process.kill()
                process.wait(timeout=2.0)
    except Exception:
        LOGGER.exception("Could not force-stop pipeline run %s", run_id)
        with RUN_LOCK:
            if RUN_STATE.get("id") == run_id and RUN_STATE.get("status") == "stopping":
                RUN_STATE["status"] = "failed"
                RUN_STATE["return_code"] = 1
                RUN_STATE["finished_at"] = _utc_now()
                RUN_PROCESS = None
                _save_run_state()
        return

    with RUN_LOCK:
        if RUN_STATE.get("id") != run_id:
            return
        if RUN_STATE.get("status") != "stopping":
            return
        if process.poll() is None:
            RUN_STATE["status"] = "failed"
            RUN_STATE["return_code"] = 1
            LOGGER.error("Pipeline run %s remained alive after forced-stop signals", run_id)
        else:
            RUN_STATE["status"] = "stopped"
            RUN_STATE["return_code"] = process.returncode
        RUN_STATE["finished_at"] = _utc_now()
        RUN_PROCESS = None
        _save_run_state()


class AdminHandler(BaseHTTPRequestHandler):
    server_version = "GeoPulseAdmin/1.0"

    def log_message(self, message_format, *args):
        LOGGER.info("%s - %s", self.address_string(), message_format % args)

    def _send_bytes(self, body, content_type, status=200, extra_headers=None):
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            for header_name, header_value in extra_headers or ():
                self.send_header(header_name, header_value)
            path = urlsplit(self.path).path
            if path in {
                "/", "/home.css", "/home.js", "/explore", "/explore/",
                "/styles.css", "/app.js",
            }:
                csp = (
                    "default-src 'self'; script-src 'self' https://unpkg.com https://cdn.jsdelivr.net; "
                    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://unpkg.com; "
                    "font-src 'self' https://fonts.gstatic.com data:; "
                    "connect-src 'self' https://*.tile.openstreetmap.org; "
                    "img-src 'self' data: https://*.tile.openstreetmap.org; "
                    "object-src 'none'; base-uri 'self'; frame-ancestors 'self'"
                )
            else:
                csp = (
                    "default-src 'self'; script-src 'self' https://cdn.auth0.com; "
                    "style-src 'self' https://fonts.googleapis.com; "
                    "font-src 'self' https://fonts.gstatic.com data:; "
                    "connect-src 'self' https://*.auth0.com; "
                    "frame-src https://*.auth0.com; "
                    "img-src 'self' data:; object-src 'none'; "
                    "base-uri 'none'; frame-ancestors 'self'"
                )
            self.send_header("Content-Security-Policy", csp)
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            # The browser can leave a page while a polling response is in flight.
            return

    def _send_json(self, payload, status=200, extra_headers=None):
        body = json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        self._send_bytes(
            body,
            "application/json; charset=utf-8",
            status,
            extra_headers=extra_headers,
        )

    def _send_error_json(self, message, status):
        self._send_json({"error": message}, status)

    def _password_session_cookie(self):
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
        except Exception:
            return None
        morsel = cookie.get(admin_auth.PASSWORD_DASHBOARD_COOKIE)
        return morsel.value if morsel else None

    def _admin_auth_failure(
        self,
        header,
        password_assertion=None,
        password_cookie=None,
    ):
        if not admin_auth.auth_required():
            self._admin_auth_method = "disabled"
            return None
        try:
            if password_assertion is not None:
                admin_auth.verify_password_proxy_assertion(password_assertion)
                self._admin_auth_method = "password-proxy"
            else:
                token = admin_auth.bearer_token(header)
                if token is not None:
                    admin_auth.verify_admin_token(token)
                    self._admin_auth_method = "auth0"
                elif password_cookie is not None:
                    admin_auth.verify_password_dashboard_cookie(password_cookie)
                    self._admin_auth_method = "password"
                else:
                    raise admin_auth.AdminAuthError(
                        "Sign in to access the administrator.", 401
                    )
        except admin_auth.AdminAuthError as error:
            self.send_response(error.status)
            if error.status == 401:
                self.send_header("WWW-Authenticate", 'Bearer realm="GeoPulse admin"')
            body = json.dumps({"error": str(error)}, ensure_ascii=False).encode("utf-8")
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)
            return error.status
        return None

    def _send_attachment(self, entry, content):
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header(
            "Content-Disposition",
            f'attachment; filename="{entry["filename"]}"',
        )
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(content)

    def _send_text_attachment(self, entry, content):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header(
            "Content-Disposition",
            f'attachment; filename="{entry["filename"]}"',
        )
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(content)

    def _send_zip_attachment(self, content, filename="geopulse-source.zip"):
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header(
            "Content-Disposition",
            f'attachment; filename="{filename}"',
        )
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(content)

    def do_GET(self):
        parsed = urlsplit(self.path)
        path = parsed.path

        if path == "/healthz":
            self._send_json({"status": "ok", "service": "geopulse-backend"})
            return

        if BACKEND_API_ONLY and not path.startswith("/api/admin/"):
            self._send_error_json("Not found", 404)
            return

        if path == "/api/public/events.json":
            try:
                data = _public_events()
            except (ArtifactIntegrityError, OSError, KeyError, ValueError, TypeError):
                self._send_error_json("Published data unavailable", 503)
                return
            if data is None:
                self._send_error_json("No published causal graph", 404)
                return
            self._send_json(data, extra_headers=(("Cache-Control", "no-store"),))
            return

        if path == "/api/admin/auth/config":
            if not admin_auth.auth_required():
                self._send_json({"required": False})
                return
            self._send_json({
                "required": True,
                "password_only": True,
                "password_enabled": admin_auth.password_auth_configured(),
            })
            return

        if path.startswith("/api/admin/") and self._admin_auth_failure(
            self.headers.get("Authorization"),
            self.headers.get("X-GeoPulse-Admin-Session"),
            self._password_session_cookie(),
        ):
            return

        if path == "/api/admin/auth/session":
            self._send_json({
                "authenticated": True,
                "auth_method": getattr(self, "_admin_auth_method", "unknown"),
            })
            return

        if path == "/api/admin/runpod/status":
            with RUN_LOCK:
                pipeline_active = RUN_STATE.get("status") in ACTIVE_RUN_STATUSES
            try:
                self._send_json(get_control_status(
                    backend_url=f"http://127.0.0.1:{PORT}",
                    pipeline_active=pipeline_active,
                ))
            except RunPodControlError as error:
                self._send_error_json(str(error), error.status)
            return

        if path == "/api/admin/runpod/config":
            try:
                admin_auth.AdminAuthConfig.from_env()
                auth_configured = True
            except admin_auth.AdminAuthError:
                auth_configured = False
            self._send_json(get_connection_config(auth_configured=auth_configured))
            return

        if path == "/":
            self._serve_file("public-home/index.html", "text/html; charset=utf-8")
            return

        if path in {"/explore", "/explore/"}:
            self._serve_file("public-home/explore.html", "text/html; charset=utf-8")
            return

        if path in {"/admin", "/admin/"}:
            self._serve_file("admin.html", "text/html; charset=utf-8")
            return

        if path in {"/runpod-setup", "/runpod-setup/"}:
            self._serve_file("runpod-setup.html", "text/html; charset=utf-8")
            return

        if path == "/admin-auth/callback":
            self._serve_file("admin-auth-callback.html", "text/html; charset=utf-8")
            return

        if path == "/admin-auth.js":
            self._serve_file("admin-auth.js", "text/javascript; charset=utf-8")
            return

        if path == "/admin-runpod.js":
            self._serve_file("admin-runpod.js", "text/javascript; charset=utf-8")
            return

        if path == "/home.css":
            self._serve_file("public-home/home.css", "text/css; charset=utf-8")
            return

        if path == "/home.js":
            self._serve_file("public-home/home.js", "text/javascript; charset=utf-8")
            return

        if path == "/styles.css":
            self._serve_file("public-home/styles.css", "text/css; charset=utf-8")
            return

        if path == "/app.js":
            self._serve_file("public-home/app.js", "text/javascript; charset=utf-8")
            return

        if path in {"/files", "/files/"}:
            self._serve_file("files.html", "text/html; charset=utf-8")
            return

        if path in {"/logs", "/logs/"}:
            self._serve_file("logs.html", "text/html; charset=utf-8")
            return

        if path in {"/code", "/code/"}:
            self._serve_file("code.html", "text/html; charset=utf-8")
            return

        if path == "/favicon.ico":
            self._send_bytes(b"", "image/x-icon", status=204)
            return

        if path in {"/admin.css", "/static/admin.css"}:
            self._serve_file("admin.css", "text/css; charset=utf-8")
            return

        if path == "/files.css":
            self._serve_file("files.css", "text/css; charset=utf-8")
            return

        if path == "/logs.css":
            self._serve_file("logs.css", "text/css; charset=utf-8")
            return

        if path == "/code.css":
            self._serve_file("code.css", "text/css; charset=utf-8")
            return

        if path == "/runpod-setup.css":
            self._serve_file("runpod-setup.css", "text/css; charset=utf-8")
            return

        if path in {"/admin.js", "/static/admin.js"}:
            self._serve_file(
                "admin.js",
                "text/javascript; charset=utf-8",
            )
            return

        if path == "/files.js":
            self._serve_file(
                "files.js",
                "text/javascript; charset=utf-8",
            )
            return

        if path == "/logs.js":
            self._serve_file(
                "logs.js",
                "text/javascript; charset=utf-8",
            )
            return

        if path == "/code.js":
            self._serve_file(
                "code.js",
                "text/javascript; charset=utf-8",
            )
            return

        if path == "/runpod-setup.js":
            self._serve_file(
                "runpod-setup.js",
                "text/javascript; charset=utf-8",
            )
            return

        if path == "/api/admin/files":
            query = parse_qs(parsed.query, keep_blank_values=True)
            requested_run_id = query.get("run_id", [None])[0]
            try:
                self._send_json(_files_payload(run_id=requested_run_id))
            except FileNotFoundError:
                self._send_error_json("Published run is not available", 404)
            except ValueError:
                self._send_error_json("Published run failed integrity verification", 422)
            return

        if path == "/api/admin/log-files":
            self._send_json(_log_files_payload())
            return

        run_log_route = path.strip("/").split("/")
        if (
            len(run_log_route) == 5
            and run_log_route[:3] == ["api", "admin", "runs"]
            and run_log_route[4] == "logs"
        ):
            run_id = unquote(run_log_route[3])
            query = parse_qs(parsed.query, keep_blank_values=True)
            try:
                self._send_json(
                    _run_log_payload(
                        run_id,
                        limit=query.get("limit", ["500"])[0],
                    )
                )
            except FileNotFoundError:
                self._send_error_json("Run logs are not available", 404)
            except OverflowError:
                self._send_error_json("Run log exceeds the download limit", 413)
            return

        if (
            len(run_log_route) == 6
            and run_log_route[:3] == ["api", "admin", "runs"]
            and run_log_route[4] == "logs"
            and run_log_route[5] == "download"
        ):
            run_id = unquote(run_log_route[3])
            try:
                lines = _read_run_log_lines(run_id)
                if not lines:
                    raise FileNotFoundError
                content = ("\n".join(lines) + "\n").encode("utf-8")
                if len(content) > MAX_LOG_ARCHIVE_BYTES:
                    raise OverflowError
                self._send_text_attachment(
                    {"filename": f"geopulse-{run_id}.log"},
                    content,
                )
            except FileNotFoundError:
                self._send_error_json("Run log is not available", 404)
            except OverflowError:
                self._send_error_json("Run log exceeds the download limit", 413)
            return

        if (
            len(run_log_route) == 6
            and run_log_route[:3] == ["api", "admin", "runs"]
            and run_log_route[4] == "logs"
            and run_log_route[5] == "download.zip"
        ):
            run_id = unquote(run_log_route[3])
            try:
                archive = _build_run_log_archive(run_id)
            except FileNotFoundError:
                self._send_error_json("Run logs are not available", 404)
                return
            except OverflowError:
                self._send_error_json("Run log archive exceeds the download limit", 413)
                return
            except ValueError:
                self._send_error_json("Run log archive could not be created", 422)
                return
            self._send_zip_attachment(
                archive,
                filename=f"geopulse-run-{run_id}-logs.zip",
            )
            return

        if path == "/api/admin/log-files/download.zip":
            try:
                archive = _build_log_archive()
            except FileNotFoundError:
                self._send_error_json("No pipeline logs are available", 404)
                return
            except OverflowError:
                self._send_error_json("Log archive exceeds the download limit", 413)
                return
            self._send_zip_attachment(
                archive,
                filename="geopulse-logs.zip",
            )
            return

        log_route = path.strip("/").split("/")
        if (
            len(log_route) == 5
            and log_route[:3] == ["api", "admin", "log-files"]
            and log_route[4] == "download"
        ):
            log_id = unquote(log_route[3])
            try:
                entry, content = _load_log_download(log_id)
            except FileNotFoundError:
                self._send_error_json("Log file is not available", 404)
                return
            except OverflowError:
                self._send_error_json("Log file exceeds the download limit", 413)
                return
            self._send_text_attachment(entry, content)
            return

        if path == "/api/admin/files/download.zip":
            query = parse_qs(parsed.query, keep_blank_values=True)
            requested_run_id = query.get("run_id", [None])[0]
            try:
                archive, manifest = _build_json_archive(run_id=requested_run_id)
            except FileNotFoundError:
                self._send_error_json("No JSON results are available", 404)
                return
            except RuntimeError:
                self._send_error_json(
                    "ZIP export requires a completed pipeline run",
                    409,
                )
                return
            except OverflowError:
                self._send_error_json("JSON archive exceeds the download limit", 413)
                return
            except ValueError:
                self._send_error_json("A JSON result is incomplete or invalid", 422)
                return
            snapshot_id = re.sub(
                r"[^A-Za-z0-9_-]",
                "",
                str(manifest.get("snapshot_id") or "latest"),
            )[:40] or "latest"
            self._send_zip_attachment(
                archive,
                filename=f"geopulse-json-{snapshot_id}.zip",
            )
            return

        file_route = path.strip("/").split("/")
        if (
            len(file_route) == 5
            and file_route[:3] == ["api", "admin", "files"]
            and file_route[4] == "download"
        ):
            file_id = unquote(file_route[3])
            query = parse_qs(parsed.query, keep_blank_values=True)
            requested_run_id = query.get("run_id", [None])[0]
            try:
                entry, content = _load_download_file(file_id, run_id=requested_run_id)
            except FileNotFoundError:
                self._send_error_json("JSON file is not available", 404)
                return
            except RuntimeError:
                self._send_error_json("Downloads are paused during a pipeline run", 409)
                return
            except OverflowError:
                self._send_error_json("JSON file exceeds the download limit", 413)
                return
            except ValueError:
                self._send_error_json("JSON file is incomplete or invalid", 422)
                return
            self._send_attachment(entry, content)
            return

        if (
            len(file_route) == 5
            and file_route[:3] == ["api", "admin", "files"]
            and file_route[4] == "view"
        ):
            file_id = unquote(file_route[3])
            query = parse_qs(parsed.query, keep_blank_values=True)
            requested_run_id = query.get("run_id", [None])[0]
            try:
                self._send_json(_load_json_preview(file_id, run_id=requested_run_id))
            except FileNotFoundError:
                self._send_error_json("JSON file is not available", 404)
            except RuntimeError:
                self._send_error_json("File viewing is paused during a pipeline run", 409)
            except OverflowError:
                self._send_error_json("JSON file exceeds the preview limit", 413)
            except ValueError:
                self._send_error_json("JSON file is incomplete or invalid", 422)
            return

        if path == "/api/admin/code":
            self._send_json(_code_files_payload())
            return

        if path == "/api/admin/code/download.zip":
            try:
                archive = _build_source_archive()
            except FileNotFoundError:
                self._send_error_json("Some allowlisted source files are unavailable", 404)
                return
            except OverflowError:
                self._send_error_json("Source archive exceeds the download limit", 413)
                return
            except ValueError:
                self._send_error_json("A source file could not be decoded", 422)
                return
            except OSError:
                self._send_error_json("Source archive could not be created", 500)
                return
            self._send_zip_attachment(archive)
            return

        code_route = path.strip("/").split("/")
        if (
            len(code_route) == 4
            and code_route[:3] == ["api", "admin", "code"]
        ):
            file_id = unquote(code_route[3])
            try:
                self._send_json({"file": _load_code_file(file_id)})
            except FileNotFoundError:
                self._send_error_json("Source file is not available", 404)
            except OverflowError:
                self._send_error_json("Source file exceeds the viewing limit", 413)
            except ValueError:
                self._send_error_json("Source file cannot be decoded", 422)
            except OSError:
                self._send_error_json("Source file could not be read", 500)
            return

        if path == "/api/admin/feeds":
            self._send_json({"feeds": _feed_list()})
            return

        if path == "/api/admin/state":
            self._send_json(_state_payload())
            return

        if path == "/api/admin/usage":
            state = _state_payload()
            run = state.get("run") or {}
            run_id = run.get("id")
            usage = _run_metrics_for_id(run_id) if run_id else {}
            if not run_id:
                published = resolve_published_run(RUNS_DIR)
                if published:
                    run_id = published[0]
                    usage = _run_metrics_for_id(run_id)
            cost_available = usage.get("estimated_cost_usd") is not None
            self._send_json({
                "run": run,
                "scope": state.get("metrics_scope"),
                "updated_at": state.get("updated_at"),
                "api_calls": usage.get("api_calls"),
                "input_tokens": usage.get("input_tokens"),
                "cached_input_tokens": usage.get("cached_input_tokens"),
                "output_tokens": usage.get("output_tokens"),
                "reasoning_tokens": usage.get("reasoning_tokens"),
                "estimated_cost_usd": usage.get("estimated_cost_usd"),
                "cost_complete": usage.get("cost_complete", False),
                "cost_status": (
                    "estimated" if cost_available and usage.get("cost_complete")
                    else "partial" if cost_available
                    else "not_yet_available"
                ),
                "cost_notes": usage.get("cost_notes", []),
                "retry_api_calls": usage.get("retry_api_calls"),
                "cache_hits": usage.get("cache_hits"),
                "stages": usage.get("stages", {}),
            })
            return

        if path == "/api/admin/runs/history":
            query = parse_qs(parsed.query)
            self._send_json(
                _run_history_payload(query.get("limit", ["50"])[0])
            )
            return

        if path == "/api/admin/relationships":
            query = parse_qs(parsed.query)
            try:
                limit = int(query.get("limit", ["50"])[0])
            except (TypeError, ValueError):
                limit = 50
            limit = max(1, min(limit, 200))
            self._send_json(_relationships_payload(limit=limit))
            return

        if path == "/api/admin/review":
            self._send_json(_review_queue_payload())
            return

        if path == "/api/admin/logs":
            query = parse_qs(parsed.query)
            try:
                limit = int(query.get("limit", ["200"])[0])
            except (TypeError, ValueError):
                limit = 200
            limit = max(1, min(limit, 500))
            requested_run_id = query.get("run_id", [None])[0]
            if requested_run_id is not None:
                try:
                    payload = _run_log_payload(requested_run_id, limit=limit)
                except FileNotFoundError:
                    self._send_error_json("Run logs are not available", 404)
                    return
                except OverflowError:
                    self._send_error_json("Run log exceeds the query limit", 413)
                    return
                self._send_json(payload)
                return
            with RUN_LOCK:
                current_run_id = RUN_STATE.get("id")
            lines = (
                _read_run_tail(PIPELINE_LOG, limit, current_run_id)
                if isinstance(current_run_id, str) and current_run_id
                else _read_tail(PIPELINE_LOG, limit)
            )
            self._send_json({
                "lines": lines,
                "run_id": current_run_id,
                "log_path": str(PIPELINE_LOG.relative_to(ROOT_DIR)),
            })
            return

        self._send_error_json("Not found", 404)

    def _same_origin_request(self):
        origin = self.headers.get("Origin")
        host = self.headers.get("Host", "")
        try:
            return bool(origin) and urlsplit(origin).netloc.casefold() == host.casefold()
        except ValueError:
            return False

    def _password_login_rate_limited(self):
        now = time.monotonic()
        client = self.client_address[0]
        with PASSWORD_LOGIN_LOCK:
            attempts = [
                timestamp
                for timestamp in PASSWORD_LOGIN_FAILURES.get(client, [])
                if now - timestamp < PASSWORD_LOGIN_RATE_WINDOW_SECONDS
            ]
            PASSWORD_LOGIN_FAILURES[client] = attempts
            return len(attempts) >= PASSWORD_LOGIN_RATE_LIMIT

    def _record_password_login_failure(self):
        now = time.monotonic()
        client = self.client_address[0]
        with PASSWORD_LOGIN_LOCK:
            attempts = [
                timestamp
                for timestamp in PASSWORD_LOGIN_FAILURES.get(client, [])
                if now - timestamp < PASSWORD_LOGIN_RATE_WINDOW_SECONDS
            ]
            attempts.append(now)
            PASSWORD_LOGIN_FAILURES[client] = attempts

    def _clear_password_login_failures(self):
        with PASSWORD_LOGIN_LOCK:
            PASSWORD_LOGIN_FAILURES.pop(self.client_address[0], None)

    def _handle_password_login(self):
        if not self._same_origin_request():
            self._send_error_json("Request must come from this dashboard", 403)
            return
        if not admin_auth.password_auth_configured():
            self._send_error_json(
                "Password authentication is not configured on the server.", 503
            )
            return
        if self._password_login_rate_limited():
            self._send_error_json(
                "Too many failed sign-in attempts. Try again later.", 429
            )
            return
        if self.headers.get_content_type() != "application/json":
            self._send_error_json("Expected application/json", 415)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_error_json("Invalid request length", 400)
            return
        if length < 1 or length > MAX_PASSWORD_LOGIN_BYTES:
            self._send_error_json("Invalid request size", 413)
            return
        try:
            request = json.loads(self.rfile.read(length))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_error_json("Invalid JSON body", 400)
            return
        if not isinstance(request, dict) or not isinstance(request.get("password"), str):
            self._send_error_json("Password is required", 400)
            return

        try:
            token = admin_auth.create_password_dashboard_cookie(request["password"])
        except admin_auth.AdminAuthError as error:
            if error.status == 401:
                self._record_password_login_failure()
            self._send_error_json(str(error), error.status)
            return

        self._clear_password_login_failures()
        forwarded_proto = self.headers.get("X-Forwarded-Proto", "").split(",", 1)[0]
        host_name = self.headers.get("Host", "").split(":", 1)[0].casefold()
        secure = forwarded_proto.strip().casefold() == "https" or host_name not in {
            "localhost",
            "127.0.0.1",
            "::1",
        }
        cookie = (
            f"{admin_auth.PASSWORD_DASHBOARD_COOKIE}={token}; Path=/; "
            f"Max-Age={admin_auth.PASSWORD_DASHBOARD_COOKIE_SECONDS}; "
            "HttpOnly; SameSite=Strict"
        )
        if secure:
            cookie += "; Secure"
        self._send_json(
            {"authenticated": True, "auth_method": "password"},
            extra_headers=(("Set-Cookie", cookie),),
        )

    def _handle_password_logout(self):
        if not self._same_origin_request():
            self._send_error_json("Request must come from this dashboard", 403)
            return
        host_name = self.headers.get("Host", "").split(":", 1)[0].casefold()
        secure = (
            self.headers.get("X-Forwarded-Proto", "").split(",", 1)[0].strip().casefold()
            == "https"
            or host_name not in {"localhost", "127.0.0.1", "::1"}
        )
        cookie = (
            f"{admin_auth.PASSWORD_DASHBOARD_COOKIE}=; Path=/; Max-Age=0; "
            "HttpOnly; SameSite=Strict"
        )
        if secure:
            cookie += "; Secure"
        self._send_json(
            {"authenticated": False},
            extra_headers=(("Set-Cookie", cookie),),
        )

    def do_POST(self):
        route_path = urlsplit(self.path).path
        if route_path == "/api/admin/auth/password/login":
            self._handle_password_login()
            return
        if route_path == "/api/admin/auth/password/logout":
            self._handle_password_logout()
            return
        if route_path not in {
            "/api/admin/runs",
            "/api/admin/runs/stop",
            "/api/admin/review",
            "/api/admin/runpod/start",
            "/api/admin/runpod/stop",
            "/api/admin/runpod/restart",
        }:
            self._send_error_json("Not found", 404)
            return

        if self._admin_auth_failure(
            self.headers.get("Authorization"),
            self.headers.get("X-GeoPulse-Admin-Session"),
            self._password_session_cookie(),
        ):
            return

        origin = self.headers.get("Origin")
        host = self.headers.get("Host", "")
        if not origin or urlsplit(origin).netloc.casefold() != host.casefold():
            self._send_error_json("Request must come from this dashboard", 403)
            return

        if self.headers.get_content_type() != "application/json":
            self._send_error_json("Expected application/json", 415)
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_error_json("Invalid request length", 400)
            return

        if length < 1 or length > MAX_REQUEST_BYTES:
            self._send_error_json("Invalid request size", 413)
            return

        try:
            request = json.loads(self.rfile.read(length))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_error_json("Invalid JSON body", 400)
            return

        if not isinstance(request, dict):
            self._send_error_json("Invalid JSON object", 400)
            return

        if route_path.startswith("/api/admin/runpod/"):
            action = route_path.rsplit("/", 1)[-1]
            if action in {"stop", "restart"} and request.get("confirmation") != "STOP":
                self._send_error_json(
                    "Type STOP exactly to confirm stopping or restarting the Pod",
                    400,
                )
                return
            try:
                result = perform_pod_action(action)
            except RunPodControlError as error:
                self._send_error_json(str(error), error.status)
                return
            self._send_json(result, 202)
            return

        if route_path == "/api/admin/review":
            article_id = request.get("article_id")
            decision = request.get("decision")
            reason = request.get("reason", "")
            if (
                not isinstance(article_id, str)
                or not article_id.strip()
                or not isinstance(decision, str)
                or not isinstance(reason, str)
            ):
                self._send_error_json("Invalid review decision payload", 400)
                return
            try:
                saved = set_review_approval(
                    article_id,
                    decision,
                    reason=reason,
                    path=DEFAULT_APPROVALS_PATH,
                )
            except ValueError as error:
                self._send_error_json(str(error), 400)
                return
            self._send_json({
                "article_id": article_id.strip(),
                "decision": saved["decision"] if saved else "pending",
                "saved": saved,
                "review": _review_queue_payload(),
            })
            return

        if route_path == "/api/admin/runs/stop":
            if request.get("confirmation") != "STOP":
                self._send_error_json("Type STOP exactly to confirm forced termination", 400)
                return

            requested_run_id = request.get("run_id")
            if not isinstance(requested_run_id, str) or not requested_run_id.strip():
                self._send_error_json("An active run_id is required", 400)
                return

            process = None
            already_stopping = False
            with RUN_LOCK:
                current_run_id = RUN_STATE.get("id")
                current_status = RUN_STATE.get("status")
                if requested_run_id != current_run_id:
                    self._send_error_json("The requested run is no longer current", 409)
                    return
                if current_status == "stopping":
                    already_stopping = True
                elif current_status not in {"starting", "running"}:
                    self._send_error_json("There is no active pipeline run to stop", 409)
                    return
                else:
                    RUN_STATE["status"] = "stopping"
                    RUN_STATE["stop_requested"] = True
                    process = RUN_PROCESS
                    _save_run_state()

            if process is not None and not already_stopping:
                stop_worker = threading.Thread(
                    target=_terminate_pipeline_process,
                    args=(requested_run_id, process),
                    name=f"geopulse-stop-{requested_run_id}",
                    daemon=True,
                )
                stop_worker.start()
            LOGGER.warning("Forced stop requested for pipeline run %s", requested_run_id)
            self._send_json({
                "run": {
                    "id": requested_run_id,
                    "status": "stopping",
                },
                "already_stopping": already_stopping,
            }, 202)
            return

        if request.get("confirmed") is not True:
            self._send_error_json("Run confirmation is required", 400)
            return

        feed_ids = request.get("feed_ids")
        use_grok = request.get("use_grok", True)
        map_localization_enabled = request.get("map_localization_enabled", True)
        importance_mode = request.get("importance_mode", "embedding")
        stock_settings = request.get("stock_settings", {})
        checkpoint = request.get("checkpoint", "collection")
        if not isinstance(importance_mode, str) or importance_mode not in {
            "embedding", "direct_llm",
        }:
            self._send_error_json("Choose a supported news importance mode", 400)
            return
        if checkpoint not in {
            "collection",
            "clustering",
            "relationship_verification",
            "location",
            "stock_extraction",
            "map_localization",
        }:
            self._send_error_json("Choose a supported pipeline checkpoint", 400)
            return
        if checkpoint != "collection" and importance_mode != "embedding":
            self._send_error_json(
                "News importance mode can only be selected when collecting and filtering news",
                400,
            )
            return
        source_run_id = None
        if checkpoint != "collection":
            published = resolve_published_run(RUNS_DIR)
            if published is None:
                self._send_error_json(
                    "A valid completed run is required for checkpoint execution",
                    409,
                )
                return
            requested_source = request.get("source_run_id")
            source_run_id = published[0]
            if requested_source != source_run_id and checkpoint == "relationship_verification":
                try:
                    requested_source = validate_run_id(requested_source)
                    requested_dir = RUNS_DIR / requested_source
                    summary = validate_run_artifacts(
                        requested_dir,
                        requested_source,
                        check_manifest=True,
                        require_analysis=True,
                    )
                    if importance_unresolved(summary):
                        raise ValueError("Unresolved importance review")
                except (ArtifactIntegrityError, OSError, ValueError) as error:
                    self._send_error_json(
                        f"Relationship checkpoint source is not a valid run: {error}",
                        409,
                    )
                    return
                source_run_id = requested_source
            elif requested_source != source_run_id:
                self._send_error_json(
                    "The published source run changed; refresh the dashboard",
                    409,
                )
                return
            feed_ids = []
        if checkpoint == "collection" and (
            not isinstance(feed_ids, list)
            or not feed_ids
            or len(feed_ids) > len(_feed_list())
            or not all(isinstance(feed_id, str) for feed_id in feed_ids)
            or len(set(feed_ids)) != len(feed_ids)
        ):
            self._send_error_json("Select one or more RSS feeds", 400)
            return
        if not isinstance(use_grok, bool):
            self._send_error_json("Grok search setting must be true or false", 400)
            return
        if not isinstance(map_localization_enabled, bool):
            self._send_error_json(
                "Map localization setting must be true or false",
                400,
            )
            return
        if not isinstance(stock_settings, dict):
            self._send_error_json("Related stock settings must be an object", 400)
            return
        stock_model = stock_settings.get("model", "luna")
        stock_web_search = stock_settings.get("web_search", True)
        stock_min = stock_settings.get("min", 3)
        stock_target = stock_settings.get("target", 5)
        stock_max = stock_settings.get("max", 10)
        if (stock_model not in {"qwen", "luna"} or type(stock_web_search) is not bool
                or any(type(value) is not int for value in (stock_min, stock_target, stock_max))
                or not (0 <= stock_min <= stock_target <= stock_max <= 10)
                or stock_target < 1 or stock_max < 1):
            self._send_error_json("Invalid related stock extraction settings", 400)
            return
        stock_settings = {"model": stock_model, "web_search": stock_web_search,
                          "min": stock_min, "target": stock_target, "max": stock_max}

        if checkpoint == "collection":
            try:
                select_rss_sources(feed_ids)
            except ValueError:
                self._send_error_json("One or more RSS feed IDs are invalid", 400)
                return

        with RUN_LOCK:
            if RUN_STATE.get("status") in ACTIVE_RUN_STATUSES:
                self._send_error_json("A pipeline run is already active", 409)
                return

            run_id = uuid.uuid4().hex[:12]
            RUN_STATE.update({
                "id": run_id,
                "status": "starting",
                "started_at": _utc_now(),
                "finished_at": None,
                "selected_feed_count": len(feed_ids),
                "use_grok": use_grok,
                "map_localization_enabled": map_localization_enabled,
                "importance_mode": importance_mode,
                "stock_settings": stock_settings,
                "checkpoint": checkpoint,
                "source_run_id": source_run_id,
                "return_code": None,
                "stop_requested": False,
                "log_path": str(PIPELINE_LOG.relative_to(ROOT_DIR)),
            })
            _save_run_state()

        worker = threading.Thread(
            target=_run_pipeline,
            args=(
                run_id,
                feed_ids,
                use_grok,
                checkpoint,
                source_run_id,
                map_localization_enabled,
                importance_mode,
                stock_settings,
            ),
            name=f"geopulse-run-{run_id}",
            daemon=True,
        )
        worker.start()
        self._send_json({
            "run": {
                "id": run_id,
                "status": "starting",
                "selected_feed_count": len(feed_ids),
                "use_grok": use_grok,
                "map_localization_enabled": map_localization_enabled,
                "importance_mode": importance_mode,
                "stock_settings": stock_settings,
                "checkpoint": checkpoint,
                "source_run_id": source_run_id,
            }
        }, 202)

    def _serve_file(self, filename, content_type):
        path = WEB_DIR / filename
        try:
            body = path.read_bytes()
        except OSError:
            self._send_error_json("Admin page asset not found", 404)
            return
        self._send_bytes(body, content_type)


def main():
    _setup_server_logger()
    server = ThreadingHTTPServer((HOST, PORT), AdminHandler)
    server.daemon_threads = True
    LOGGER.info("GeoPulse admin server listening on port %s", PORT)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        LOGGER.info("GeoPulse admin server stopped")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
