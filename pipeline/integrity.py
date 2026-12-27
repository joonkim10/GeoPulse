"""Cross-artifact integrity validation and manifest generation for GeoPulse runs."""

# ── 표준 라이브러리 임포트 ──────────────────────────────────────────────
from datetime import datetime, timezone  # 타임스탬프 생성용
import hashlib                          # SHA-256 해시 계산용
import json                             # JSON 파싱/직렬화용
import math                             # 유한수(isfinite) 검사용
from pathlib import Path                # 파일 경로 조작용

# ── 파이프라인 컨텍스트 상수 임포트 ────────────────────────────────────
from pipeline.run_context import (
    ANALYSIS_ARTIFACTS,              # 분석 단계 아티팩트 정의 목록
    ARTIFACT_BY_FILENAME,            # 파일명 → 아티팩트 메타데이터 매핑
    MANIFEST_SCHEMA_VERSION,         # 매니페스트 스키마 버전
    OPTIONAL_DOWNSTREAM_ARTIFACTS,   # 선택적 다운스트림 아티팩트 목록
    utc_now,                         # 현재 UTC 시각 문자열 생성 함수
    validate_run_id,                 # run_id 형식 검증 함수
)


class ArtifactIntegrityError(ValueError):
    """Raised when a run's JSON artifacts fail cross-file integrity checks."""

    def __init__(self, errors):
        # 오류 목록을 내부에 보관 (개별 오류 접근 가능)
        self.errors = list(errors)
        # 오류들을 세미콜론으로 연결해 메시지 생성
        joined = "; ".join(self.errors)
        # ValueError 초기화 (오류 개수 + 상세 메시지)
        super().__init__(f"Artifact integrity check failed ({len(self.errors)}): {joined}")


def article_id_of(article):
    """기사 객체에서 고유 ID를 추출한다. uuid 우선, 없으면 original_url 사용."""
    # 기사가 dict가 아니면 빈 문자열 반환
    if not isinstance(article, dict):
        return ""
    # uuid 또는 original_url을 문자열로 변환 후 공백 제거
    return str(article.get("uuid") or article.get("original_url") or "").strip()


def count_records(filename, payload):
    """아티팩트 파일명과 JSON 페이로드로부터 레코드 수를 계산한다."""
    # 리스트면 길이가 곧 레코드 수
    if isinstance(payload, list):
        return len(payload)
    # dict인 경우 내부 리스트 키를 탐색
    if isinstance(payload, dict):
        # 관계/비교 리스트 우선 탐색
        for key in ("relationships", "comparisons"):
            if isinstance(payload.get(key), list):
                return len(payload[key])
        # 리뷰 결정 파일 특수 처리
        if filename == "review_decisions.json":
            # decisions 리스트가 있으면 그 길이
            if isinstance(payload.get("decisions"), list):
                return len(payload["decisions"])
            # 없으면 total_review_articles 정수 사용
            total = payload.get("total_review_articles")
            if isinstance(total, int):
                return total
        # 기타 일반 레코드 리스트 키 탐색
        for key in ("events", "items", "records", "locations", "stocks"):
            if isinstance(payload.get(key), list):
                return len(payload[key])
    # 어떤 형태에도 해당하지 않으면 0
    return 0


def _load_json_inside(run_dir, filename, errors):
    """run_dir 내부의 JSON 파일을 안전하게 로드한다. 심볼릭 링크/경로 이탈 방지."""
    # run_dir을 절대 경로로 정규화
    root = Path(run_dir).resolve()
    # 대상 파일 경로 구성
    path = root / filename
    # 심볼릭 링크는 보안상 허용하지 않음
    if path.is_symlink():
        errors.append(f"{filename}: symlink is not allowed inside a run directory")
        return None
    # 파일이 없으면 누락 오류
    if not path.is_file():
        errors.append(f"{filename}: required artifact is missing")
        return None
    try:
        # 실제 경로를 엄격 모드로 확인 (존재해야 함)
        resolved = path.resolve(strict=True)
        # 부모 디렉토리가 run_dir이 아니면 경로 이탈로 간주
        if resolved.parent != root:
            errors.append(f"{filename}: path escapes run directory")
            return None
        # UTF-8로 읽어 JSON 파싱
        return json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        # I/O, 인코딩, JSON 구문 오류 모두 수집
        errors.append(f"{filename}: invalid JSON ({error})")
        return None


def _check_embedded_run_ids(filename, payload, expected_run_id, errors, *, require_top_level=False):
    """페이로드에 포함된 run_id들이 기대값과 일치하는지 검증한다."""
    # dict인 경우 최상위 run_id와 statistics.run_id 확인
    if isinstance(payload, dict):
        top_run_id = payload.get("run_id")
        # 최상위 run_id가 없을 때: require_top_level이면 오류
        if top_run_id is None:
            if require_top_level:
                errors.append(f"{filename}: missing run_id (expected {expected_run_id})")
        # 최상위 run_id가 기대값과 다르면 오류
        elif top_run_id != expected_run_id:
            errors.append(
                f"{filename}: run_id mismatch ({top_run_id!r} != {expected_run_id!r})"
            )
        # statistics 내부 run_id도 확인
        stats = payload.get("statistics")
        if isinstance(stats, dict):
            stats_run_id = stats.get("run_id")
            # statistics.run_id가 존재하고 기대값과 다르면 오류
            if stats_run_id is not None and stats_run_id != expected_run_id:
                errors.append(
                    f"{filename}: statistics.run_id mismatch "
                    f"({stats_run_id!r} != {expected_run_id!r})"
                )
    # 리스트인 경우 각 항목의 run_id 확인
    elif isinstance(payload, list):
        for index, item in enumerate(payload):
            # 항목이 dict이고 run_id가 있으며 기대값과 다르면 오류
            if isinstance(item, dict) and "run_id" in item and item["run_id"] != expected_run_id:
                errors.append(
                    f"{filename}[{index}]: run_id mismatch "
                    f"({item['run_id']!r} != {expected_run_id!r})"
                )


def _extract_article_ids(filename, items, errors):
    """기사 리스트에서 ID 집합을 추출하고 누락/중복을 오류로 기록한다."""
    seen = set()        # 중복 탐지용 집합
    duplicates = set()  # 중복 ID 집합
    missing = 0         # ID 누락 개수
    for item in items:
        # 기사 ID 추출
        aid = article_id_of(item)
        # ID가 없으면 누락 카운트 증가
        if not aid:
            missing += 1
            continue
        # 이미 본 ID면 중복 집합에 추가
        if aid in seen:
            duplicates.add(aid)
        seen.add(aid)
    # 누락이 있으면 오류 기록
    if missing:
        errors.append(f"{filename}: {missing} article(s) missing uuid/original_url")
    # 중복이 있으면 오류 기록
    if duplicates:
        errors.append(
            f"{filename}: {len(duplicates)} duplicate article ID(s) detected"
        )
    # 고유 ID 집합 반환
    return seen


def load_collected_news(runs_dir, source_run_id):
    """Read only the raw collection, including from a run stopped before publication."""
    base = Path(runs_dir).resolve(strict=True)
    root = base / validate_run_id(source_run_id)
    if root.is_symlink() or not root.is_dir() or root.resolve().parent != base:
        raise ValueError("Invalid source run directory")
    source = root / "news.json"
    if source.is_symlink() or not source.is_file():
        raise ValueError("Expected a regular news.json in the source run")
    content = source.read_bytes()
    articles = json.loads(content)
    if not isinstance(articles, list) or not articles:
        raise ValueError("Expected a non-empty article list in news.json")
    errors = []
    _extract_article_ids("news.json", articles, errors)
    _check_embedded_run_ids("news.json", articles, source_run_id, errors)
    if any(not isinstance(row, dict) or not isinstance(row.get("title"), str) for row in articles):
        errors.append("news.json: expected article objects with titles")

    manifest_path = root / "manifest.json"
    if manifest_path.is_symlink():
        raise ValueError("Invalid source manifest")
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if (not isinstance(manifest, dict) or manifest.get("run_id") != source_run_id
                or not isinstance(manifest.get("files"), list)):
            raise ValueError("Invalid source manifest")
        entries = [
            row for row in manifest["files"]
            if isinstance(row, dict) and row.get("filename") == "news.json"
        ]
        if (
            len(entries) != 1 or entries[0].get("run_id") != source_run_id
            or entries[0].get("sha256") != hashlib.sha256(content).hexdigest()
            or entries[0].get("size_bytes") != len(content)
            or entries[0].get("record_count") != len(articles)
        ):
            errors.append("news.json: source manifest mismatch")
    if errors:
        raise ArtifactIntegrityError(errors)
    return articles


def _extract_event_ids(filename, events, errors):
    """이벤트 리스트에서 event_id 집합을 추출하고 누락/중복을 오류로 기록한다."""
    seen = set()        # 중복 탐지용 집합
    duplicates = set()  # 중복 event_id 집합
    missing = 0         # event_id 누락 개수
    for event in events:
        # 이벤트가 dict가 아니면 누락 처리
        if not isinstance(event, dict):
            missing += 1
            continue
        # event_id 추출 및 공백 제거
        eid = str(event.get("event_id") or "").strip()
        # event_id가 없으면 누락 카운트 증가
        if not eid:
            missing += 1
            continue
        # 이미 본 ID면 중복 집합에 추가
        if eid in seen:
            duplicates.add(eid)
        seen.add(eid)
    # 누락이 있으면 오류 기록
    if missing:
        errors.append(f"{filename}: {missing} event(s) missing event_id")
    # 중복이 있으면 오류 기록
    if duplicates:
        errors.append(
            f"{filename}: {len(duplicates)} duplicate event_id(s) detected"
        )
    # 고유 event_id 집합 반환
    return seen


def _validate_map_display_events(payload, records, errors):
    """map_display_events.json 아티팩트의 내부 정합성을 검증한다."""
    filename = "map_display_events.json"
    # 레코드가 리스트가 아니면 구조 오류
    if not isinstance(records, list):
        errors.append(f"{filename}: missing events list")
        return

    # 허용되는 상태값 집합 정의
    allowed_statuses = {
        "generated",
        "cached",
        "failed",
        "disabled",
        "skipped_call_limit",
    }
    seen = set()  # 중복 event_id 탐지용
    status_counts = {status: 0 for status in allowed_statuses}  # 상태별 카운트 초기화
    for index, row in enumerate(records):
        # 각 레코드는 객체여야 함
        if not isinstance(row, dict):
            errors.append(f"{filename}.events[{index}]: expected object")
            continue
        # event_id 추출
        event_id = str(row.get("event_id") or "").strip()
        # event_id 누락 검사
        if not event_id:
            errors.append(f"{filename}.events[{index}]: missing event_id")
        # 중복 event_id 검사
        elif event_id in seen:
            errors.append(f"{filename}: duplicate event_id {event_id!r}")
        seen.add(event_id)

        # status 값 검증
        status = row.get("status")
        if not isinstance(status, str) or status not in allowed_statuses:
            errors.append(f"{filename}.events[{index}]: invalid status")
        else:
            status_counts[status] += 1

        # location 객체 존재 및 좌표 유효성 검사
        location = row.get("location")
        if not isinstance(location, dict):
            errors.append(f"{filename}.events[{index}]: missing location")
        else:
            latitude = location.get("latitude")
            longitude = location.get("longitude")
            # 위도(-90~90), 경도(-180~180) 범위 및 타입 검사 (bool 제외)
            if (
                type(latitude) not in (int, float)
                or not -90 <= latitude <= 90
                or type(longitude) not in (int, float)
                or not -180 <= longitude <= 180
            ):
                errors.append(f"{filename}.events[{index}]: invalid map coordinates")

        # generated/cached 상태는 한글 제목/설명이 필수
        if status in {"generated", "cached"}:
            for field in ("title_ko", "description_ko"):
                value = row.get(field)
                # 문자열이고, 비어있지 않고, 한글 문자가 하나 이상 포함되어야 함
                if (
                    not isinstance(value, str)
                    or not value.strip()
                    or not any("\uac00" <= char <= "\ud7a3" for char in value)
                ):
                    errors.append(
                        f"{filename}.events[{index}]: invalid Korean {field}"
                    )

    frontend = payload.get("frontend_compatibility") if isinstance(payload, dict) else None
    if frontend is not None:
        if not isinstance(frontend, dict) or frontend.get("schema_version") != 1:
            errors.append(f"{filename}: invalid frontend compatibility block")
        else:
            frontend_events = frontend.get("events")
            expected_ids = {
                str(row.get("event_id") or "").strip()
                for row in records
                if isinstance(row, dict) and str(row.get("event_id") or "").strip()
            }
            frontend_ids = set()
            allowed_categories = {"climate", "infrastructure", "community"}
            if not isinstance(frontend_events, list):
                errors.append(f"{filename}.frontend_compatibility: missing events list")
                frontend_events = []
            for index, row in enumerate(frontend_events):
                prefix = f"{filename}.frontend_compatibility.events[{index}]"
                if not isinstance(row, dict):
                    errors.append(f"{prefix}: expected object")
                    continue
                event_id = row.get("id")
                if not isinstance(event_id, str) or not event_id.strip():
                    errors.append(f"{prefix}: missing id")
                else:
                    if event_id in frontend_ids:
                        errors.append(f"{prefix}: duplicate id {event_id!r}")
                    frontend_ids.add(event_id)
                category = row.get("category")
                if not isinstance(category, str) or category not in allowed_categories:
                    errors.append(f"{prefix}: invalid display category")
                for field in (
                    "code",
                    "date",
                    "time",
                    "location",
                    "title",
                    "summary",
                    "impact",
                    "scale",
                    "source_category",
                ):
                    if not isinstance(row.get(field), str):
                        errors.append(f"{prefix}: {field} must be a string")
                coords = row.get("coords")
                if (
                    not isinstance(coords, list)
                    or len(coords) != 2
                    or type(coords[0]) not in (int, float)
                    or not -90 <= coords[0] <= 90
                    or type(coords[1]) not in (int, float)
                    or not -180 <= coords[1] <= 180
                ):
                    errors.append(f"{prefix}: invalid coordinates")
                highlights = row.get("highlights")
                if not isinstance(highlights, list) or not all(
                    isinstance(item, str) for item in highlights
                ):
                    errors.append(f"{prefix}: highlights must be a string list")
            if frontend_ids != expected_ids:
                errors.append(
                    f"{filename}.frontend_compatibility: event IDs do not match events"
                )

            allowed_relationship_types = {
                "CAUSAL",
                "IMPACT",
                "RESPONSE",
                "COMMON_CAUSE",
            }
            relationships = frontend.get("causalRelationships")
            if not isinstance(relationships, list):
                errors.append(
                    f"{filename}.frontend_compatibility: missing causalRelationships list"
                )
                relationships = []
            for index, relationship in enumerate(relationships):
                prefix = (
                    f"{filename}.frontend_compatibility."
                    f"causalRelationships[{index}]"
                )
                if not isinstance(relationship, dict):
                    errors.append(f"{prefix}: expected object")
                    continue
                event_a_id = relationship.get("event_a_id")
                event_b_id = relationship.get("event_b_id")
                relationship_type = relationship.get("relationship_type")
                direction = relationship.get("direction")
                if (
                    not isinstance(event_a_id, str)
                    or not isinstance(event_b_id, str)
                    or event_a_id not in frontend_ids
                    or event_b_id not in frontend_ids
                    or event_a_id == event_b_id
                ):
                    errors.append(f"{prefix}: unknown or identical event IDs")
                if (
                    relationship.get("relation") != "RELATED_EVENT"
                    or relationship.get("event_level_verified") is not True
                    or relationship.get("verification_level") != "event_level"
                    or not isinstance(relationship_type, str)
                    or relationship_type not in allowed_relationship_types
                ):
                    errors.append(f"{prefix}: relationship is not frontend-verifiable")
                if relationship_type in {"CAUSAL", "IMPACT", "RESPONSE"}:
                    valid_direction = isinstance(direction, str) and direction in {
                        "A_TO_B",
                        "B_TO_A",
                        "UNKNOWN",
                    }
                else:
                    valid_direction = direction == "SYMMETRIC"
                if not valid_direction:
                    errors.append(f"{prefix}: invalid direction")
                if not isinstance(relationship.get("reason"), str) or not relationship[
                    "reason"
                ].strip():
                    errors.append(f"{prefix}: missing reason")
                evidence = relationship.get("evidence")
                evidence_ids = [
                    item.get("article_id")
                    for item in evidence
                    if isinstance(item, dict)
                    and isinstance(item.get("article_id"), str)
                    and item.get("article_id").strip()
                    and isinstance(item.get("quote"), str)
                    and item.get("quote").strip()
                ] if isinstance(evidence, list) else []
                if len(set(evidence_ids)) < 2:
                    errors.append(f"{prefix}: requires evidence from two articles")

    # statistics 객체 검증
    statistics = payload.get("statistics") if isinstance(payload, dict) else None
    if not isinstance(statistics, dict):
        errors.append(f"{filename}: missing statistics")
        return
    # map_eligible_events 수가 실제 이벤트 수와 일치해야 함
    if statistics.get("map_eligible_events") != len(records):
        errors.append(f"{filename}: map-eligible count does not match events")
    # 상태 카운트 합이 전체 이벤트 수와 일치해야 함
    if sum(status_counts.values()) != len(records):
        errors.append(f"{filename}: event statuses do not cover every event")
    # 각 상태별 통계 일치 검사 (cached는 cache_hits 키로 매핑)
    for status, count in status_counts.items():
        if statistics.get(status if status != "cached" else "cache_hits") != count:
            errors.append(f"{filename}: statistics mismatch for {status}")


def _validate_stock_price_history(payload, records, valid_event_ids, errors):
    """stock_price_history.json 아티팩트의 주가 이력 정합성을 검증한다."""
    filename = "stock_price_history.json"
    # statistics 객체 필수
    if not isinstance(payload.get("statistics"), dict):
        errors.append(f"{filename}: missing statistics")
        return
    statistics = payload["statistics"]
    # window 객체가 있고 sessions가 5여야 함 (5거래일 창 지원)
    if not isinstance(payload.get("window"), dict) or payload["window"].get("sessions") != 5:
        errors.append(f"{filename}: unsupported price window")
    # provider는 yfinance만 허용
    if payload.get("provider") != "yfinance":
        errors.append(f"{filename}: invalid provider")
    seen = set()    # 중복 ticker 탐지용
    counts = {}     # 상태별 카운트
    # 허용 상태값 정의
    allowed_statuses = {
        "success",
        "cached",
        "insufficient_history",
        "no_data",
        "failed",
        "disabled",
        "unverified_listing",
        "invalid_ticker",
        "skipped_limit",
    }
    for index, row in enumerate(records):
        # 각 레코드는 객체여야 함
        if not isinstance(row, dict):
            errors.append(f"{filename}.stocks[{index}]: expected object")
            continue
        # ticker 유효성 및 중복 검사
        ticker = row.get("yahoo_ticker")
        if not isinstance(ticker, str) or not ticker or ticker in seen:
            errors.append(f"{filename}.stocks[{index}]: invalid or duplicate ticker")
        elif isinstance(ticker, str):
            seen.add(ticker)
        # 상태값 검증 및 카운트
        status = row.get("status")
        if status not in allowed_statuses:
            errors.append(f"{filename}.stocks[{index}]: invalid status")
        else:
            counts[status] = counts.get(status, 0) + 1
        # event_ids 참조 무결성 검사
        event_ids = row.get("event_ids")
        if not isinstance(event_ids, list) or any(
            not isinstance(event_id, str) or event_id not in valid_event_ids
            for event_id in event_ids
        ):
            errors.append(f"{filename}.stocks[{index}]: invalid event references")
        # prices 리스트 검증 (최대 5개)
        prices = row.get("prices", [])
        if not isinstance(prices, list) or len(prices) > 5:
            errors.append(f"{filename}.stocks[{index}]: invalid prices")
            continue
        # cached 상태면 market_status 사용, 아니면 status 자체 사용
        market_status = row.get("market_status") if status == "cached" else status
        # success는 정확히 5개 세션 필요
        if market_status == "success" and len(prices) != 5:
            errors.append(f"{filename}.stocks[{index}]: success requires five sessions")
        # insufficient_history는 1~4개 가격 필요
        if market_status == "insufficient_history" and not 1 <= len(prices) < 5:
            errors.append(f"{filename}.stocks[{index}]: invalid partial history")
        # no_data는 가격이 비어있어야 함
        if market_status == "no_data" and prices:
            errors.append(f"{filename}.stocks[{index}]: no_data must not contain prices")
        dates = []  # 날짜 순서 검증용
        for price in prices:
            # 각 가격 행은 date 문자열을 가진 객체여야 함
            if not isinstance(price, dict) or not isinstance(price.get("date"), str):
                errors.append(f"{filename}.stocks[{index}]: malformed price row")
                continue
            # 종가(close)는 유한한 양수여야 함
            close = price.get("close")
            if not isinstance(close, (int, float)) or not math.isfinite(close) or close <= 0:
                errors.append(f"{filename}.stocks[{index}]: invalid close")
            dates.append(price["date"])
        # 날짜가 정렬되어 있고 중복이 없어야 함
        if dates != sorted(set(dates)):
            errors.append(f"{filename}.stocks[{index}]: duplicate or unordered price dates")
    # 고유 ticker 수 통계 일치 검사
    if statistics.get("unique_tickers") != len(records):
        errors.append(f"{filename}: unique ticker count mismatch")
    # 상태별 카운트 통계 일치 검사
    if statistics.get("status_counts") != counts:
        errors.append(f"{filename}: status count mismatch")


def _validate_optional_downstream(run_dir, expected_run_id, valid_event_ids, errors):
    """선택적 다운스트림 아티팩트(위치/주가/관계 검증 등)를 검증한다."""
    root = Path(run_dir).resolve()
    # 정의된 선택적 아티팩트 목록 순회
    for entry in OPTIONAL_DOWNSTREAM_ARTIFACTS:
        filename = entry["filename"]
        path = root / filename
        # 파일도 없고 심볼릭 링크도 아니면 건너뜀 (선택적이므로)
        if not path.exists() and not path.is_symlink():
            continue
        # JSON 로드 (오류는 errors에 누적)
        payload = _load_json_inside(root, filename, errors)
        if payload is None:
            continue
        # 내장 run_id 검증 (dict는 최상위 run_id 필수)
        _check_embedded_run_ids(
            filename,
            payload,
            expected_run_id,
            errors,
            require_top_level=isinstance(payload, dict),
        )
        # 리스트 형태 아티팩트 처리
        if isinstance(payload, list):
            # 위치/주가 보강 이벤트는 이벤트 집합이 clustered_events와 일치해야 함
            if filename in {"location_enriched_events.json", "stock_enriched_events.json"}:
                downstream_ids = _extract_event_ids(filename, payload, errors)
                if len(payload) != len(valid_event_ids) or downstream_ids != valid_event_ids:
                    errors.append(
                        f"{filename}: event set/count mismatch with clustered_events.json "
                        f"({len(payload)} vs {len(valid_event_ids)})"
                    )
            else:
                # 그 외 리스트는 event_id 참조 무결성만 검사
                for item in payload:
                    if not isinstance(item, dict):
                        continue
                    for key in ("event_id", "event_a_id", "event_b_id"):
                        val = item.get(key)
                        if val is not None and str(val) not in valid_event_ids:
                            errors.append(
                                f"{filename}: references unknown {key}={val!r}"
                            )
        # dict 형태 아티팩트 처리
        elif isinstance(payload, dict):
            records = None
            # 레코드 리스트를 담는 키 탐색
            for key in ("relationships", "events", "locations", "stocks", "items", "records"):
                if isinstance(payload.get(key), list):
                    records = payload[key]
                    break
            if records is not None:
                # 주가 이력은 전용 검증기 사용
                if filename == "stock_price_history.json":
                    _validate_stock_price_history(
                        payload, records, valid_event_ids, errors
                    )
                    continue
                # 지도 표시 이벤트는 전용 검증기 사용
                if filename == "map_display_events.json":
                    _validate_map_display_events(payload, records, errors)
                # 위치/주가 이벤트는 event_id 집합만 검사
                if filename in {"event_locations.json", "event_stocks.json"}:
                    ref_ids = {
                        str(item.get("event_id") or "").strip()
                        for item in records
                        if isinstance(item, dict) and item.get("event_id")
                    }
                    unknown = ref_ids - valid_event_ids
                    if unknown:
                        errors.append(
                            f"{filename}: references {len(unknown)} unknown event_id(s)"
                        )
                else:
                    # 그 외는 각 레코드의 event 참조 키 검사
                    for item in records:
                        if not isinstance(item, dict):
                            continue
                        for key in ("event_id", "event_a_id", "event_b_id"):
                            val = item.get(key)
                            if val is not None and str(val) not in valid_event_ids:
                                errors.append(
                                    f"{filename}: references unknown {key}={val!r}"
                                )


def _validate_analysis(reports, clustered, enriched, final, cluster_audit):
    """Validate the final graph against the decisions and the articles that support it."""
    # 분석 모듈에서 검증기/유틸 임포트 (순환 임포트 방지를 위해 함수 내 임포트)
    from analysis import event_relationship_verifier as verifier
    from analysis.stock_extractor import validate_results

    # event_id → 보강된 이벤트 매핑
    by_id = {event["event_id"]: event for event in enriched}
    # 각 이벤트의 검증 컨텍스트 구성
    contexts = {key: verifier.context(event) for key, event in by_id.items()}
    owners = {}  # article_id → 소속 event_id 매핑
    for base in clustered:
        eid = base["event_id"]
        event = by_id[eid]
        # 클러스터 기본 정보가 보강 이벤트와 일치하는지 확인
        if any(event.get(key) != value for key, value in base.items()):
            raise ValueError(f"entity_enriched_events.json: inconsistent cluster {eid}")
        articles = event["articles"]
        # 클러스터 구성 기사 ID 집합
        members = {article_id_of(article) for article in articles}
        # 소유권 매핑 갱신 (각 기사가 해당 이벤트 소유)
        owners.update(dict.fromkeys(members, eid))
        # 엔티티 증거의 article_ids가 클러스터 구성원 부분집합인지 확인
        if any(not set(entity.get("article_ids", [])) <= members for entity in event["entities"]):
            raise ValueError(f"entity_enriched_events.json: stale entity evidence in {eid}")
        # 대표 기사가 실제 articles 내에 존재하는지 확인
        if "representative_url" in base and not any(
            article.get("original_url") == event["representative_url"]
            and article.get("title") == event["title"]
            and article.get("incipit") == event["summary"] for article in articles
        ):
            raise ValueError(f"clustered_events.json: invalid representative article in {eid}")

    # 클러스터 재조정 감사 리포트 검증
    reconciliation = reports["cluster_reconciliation_audit"]
    mapping = reconciliation["event_id_map"]
    stats = reconciliation["statistics"]
    # 매핑이 최종 이벤트 집합과 일치하고, 자기 자신으로 매핑되며, 카운트가 일치해야 함
    if (set(mapping.values()) != set(by_id) or any(mapping.get(k) != k for k in by_id)
            or stats["output_events"] != len(by_id)
            or stats["input_events"] - stats["merges"] != len(by_id)):
        raise ValueError("cluster_reconciliation_audit.json: invalid final event mapping or counts")
    # 각 비교 항목의 병합 대상 검증
    for item in reconciliation["comparisons"]:
        targets = {mapping[key] for key in item["source_cluster_ids"]}
        # 최종 이벤트 집합이 일치하고, 적용된 경우 단일 대상이어야 함
        if targets != set(item["final_event_ids"]) or (item["applied"] and len(targets) != 1):
            raise ValueError("cluster_reconciliation_audit.json: stale merge target")
    # 대기 중인 병합 쌍 검증
    for item in reconciliation["pending"]:
        a, b = verifier.ids(item)
        # 자기 참조 금지, 양쪽 모두 최종 이벤트에 존재해야 함
        if a == b or a not in by_id or b not in by_id:
            raise ValueError("cluster_reconciliation_audit.json: invalid pending event pair")

    candidates = set()  # 관계 검증 후보 쌍 집합
    for comparison in cluster_audit["comparisons"]:
        a, b = verifier.ids(comparison)
        # 기사 소유권이 현재 클러스터와 일치하는지 확인 (오래된 비교 방지)
        if (owners[comparison["article_a_id"]] != a or owners[comparison["article_b_id"]] != b):
            raise ValueError("cluster_pair_audit.json: stale article ownership")
        # RELATED_EVENT 관계인 서로 다른 이벤트 쌍을 후보로 추가 (정렬된 튜플)
        if a != b and comparison["relation"] == "RELATED_EVENT":
            candidates.add(tuple(sorted((a, b))))

    # 관계 검증 감사 리포트 검증
    audit = reports["event_relationship_verification_audit"]
    if "causal_graph" in audit:
        from analysis.causal_reasoning import validate_graph
        validate_graph(audit, enriched)
    accepted, reviews = [], []  # 수락된 관계, 리뷰 대상 병합
    graph = {eid: set() for eid in by_id}  # 최종 관계 그래프 (인접 집합)
    for item in audit["comparisons"]:
        a, b = verifier.ids(item["before"])
        # 후보에 없는 쌍이면 오류 (알 수 없거나 중복된 쌍)
        if (a, b) not in candidates:
            raise ValueError("event_relationship_verification_audit.json: unknown or duplicate pair")
        # 후보에서 제거 (중복 방지)
        candidates.remove((a, b))
        row = item["after"]
        # 비활성/실패 상태는 건너뜀
        if row is None and item["status"] in ("disabled", "failed"):
            continue
        # verified/cached 상태가 아니거나 유효하지 않으면 오류
        if item["status"] not in ("verified", "cached") or not verifier.valid(
            row, {"A": contexts[a], "B": contexts[b]}
        ):
            raise ValueError("event_relationship_verification_audit.json: invalid decision or evidence")
        # RELATED_EVENT는 그래프에 추가, SAME_EVENT는 리뷰 목록에 추가
        if row["relation"] == "RELATED_EVENT":
            graph[a].add(b)
            graph[b].add(a)
            accepted.append(row)
        elif row["relation"] == "SAME_EVENT":
            reviews.append(row)
    # 미처리 후보가 있거나 verified 통계가 수락 수와 다르면 오류
    if candidates or audit["statistics"]["verified"] != len(accepted):
        raise ValueError("event_relationship_verification_audit.json: missing candidates or invalid count")
    # 클러스터 쌍 감사의 최종 관계 수가 수락 수와 일치해야 함
    if cluster_audit["statistics"]["event_relationship_count"] != len(accepted):
        raise ValueError("cluster_pair_audit.json: incorrect final relationship count")
    # 최종 관계 / 검증된 관계 / 병합 리뷰 리포트 일관성 검사
    for name, report, expected in (
        ("event_relationships", final, [verifier.final_relationship(row, by_id) for row in accepted]),
        ("verified_event_relationships", reports["verified_event_relationships"], accepted),
        ("event_merge_review", reports["event_merge_review"], reviews),
    ):
        # 검증 레벨, 관계 수, 관계 목록 일치 및 모든 행이 이벤트 레벨 검증됨이어야 함
        if (report.get("verification_level") != "event_level"
                or report.get("relationship_count") != len(expected)
                or report.get("relationships") != expected
                or any(row.get("event_level_verified") is not True for row in report["relationships"])):
            raise ValueError(f"{name}.json: unverified or inconsistent relationships")
    # 각 이벤트의 related_event_ids가 그래프와 일치해야 함 (정렬된 순서)
    if any(event["related_event_ids"] != sorted(graph[eid]) for eid, event in by_id.items()):
        raise ValueError("related_event_ids mismatch with verified event relationships")

    # 주가 추출 감사 리포트 검증 (별도 모듈 함수 위임)
    stock_audit = reports["stock_extraction_audit"]
    validate_results(reports["event_stock_relations"], stock_audit, enriched)
    # 요약 정보 반환
    return {
        "reconciliation_merges": stats["merges"],
        "verified_relationships": len(accepted),
        "stock_relations": stock_audit["statistics"]["extracted_stock_relations"],
    }


def verify_manifest_against_disk(run_dir, manifest):
    """Verify manifest.json entries against actual files on disk inside run_dir."""
    errors = []
    root = Path(run_dir).resolve()
    # 매니페스트가 dict가 아니면 즉시 오류
    if not isinstance(manifest, dict):
        raise ArtifactIntegrityError(["manifest.json: invalid manifest object"])

    # run_id 검증
    run_id = manifest.get("run_id")
    try:
        validate_run_id(run_id)
    except ValueError as error:
        errors.append(f"manifest.json: {error}")
        raise ArtifactIntegrityError(errors)

    # files 리스트 존재 및 비어있지 않음 확인
    files = manifest.get("files")
    if not isinstance(files, list) or not files:
        errors.append("manifest.json: files list is missing or empty")
        raise ArtifactIntegrityError(errors)

    seen_filenames = set()  # 중복 파일명 탐지용
    for entry in files:
        # 각 항목은 객체여야 함
        if not isinstance(entry, dict):
            errors.append("manifest.json: non-object file entry")
            continue
        # 파일명 검증 (경로 구분자 없는 순수 파일명이어야 함)
        filename = entry.get("filename")
        if not isinstance(filename, str) or Path(filename).name != filename:
            errors.append(f"manifest.json: invalid filename {filename!r}")
            continue
        # 중복 파일명 검사
        if filename in seen_filenames:
            errors.append(f"manifest.json: duplicate filename {filename}")
            continue
        seen_filenames.add(filename)

        # 매니페스트 항목의 run_id가 매니페스트 run_id와 일치해야 함
        if entry.get("run_id") != run_id:
            errors.append(
                f"manifest.json: {filename} run_id mismatch "
                f"({entry.get('run_id')!r} != {run_id!r})"
            )

        # 실제 파일 존재 및 심볼릭 링크/경로 이탈 방지
        path = root / filename
        if path.is_symlink() or not path.is_file() or path.resolve().parent != root:
            errors.append(f"manifest.json: {filename} is missing from run directory")
            continue

        # 실제 파일 내용 읽어 크기/해시 계산
        content = path.read_bytes()
        actual_size = len(content)
        actual_sha = hashlib.sha256(content).hexdigest()
        # 크기 일치 검사
        if entry.get("size_bytes") != actual_size:
            errors.append(
                f"manifest.json: {filename} size mismatch "
                f"(manifest={entry.get('size_bytes')}, actual={actual_size})"
            )
        # SHA-256 해시 일치 검사
        if entry.get("sha256") != actual_sha:
            errors.append(
                f"manifest.json: {filename} sha256 mismatch"
            )
        # JSON 파싱 가능 여부 확인
        try:
            parsed = json.loads(content)
        except (UnicodeDecodeError, json.JSONDecodeError):
            errors.append(f"manifest.json: {filename} is not valid JSON")
            continue
        # 실제 레코드 수 계산 및 일치 검사
        actual_count = count_records(filename, parsed)
        if entry.get("record_count") != actual_count:
            errors.append(
                f"manifest.json: {filename} record_count mismatch "
                f"(manifest={entry.get('record_count')}, actual={actual_count})"
            )

    # 디스크에 존재하는 필수 아티팩트가 매니페스트에 모두 포함되었는지 확인
    for name in ARTIFACT_BY_FILENAME:
        if (root / name).is_file() and name not in seen_filenames:
            errors.append(f"manifest.json: missing artifact entry for {name}")
    # 오류가 있으면 예외 발생
    if errors:
        raise ArtifactIntegrityError(errors)
    return True


def validate_run_artifacts(run_dir, expected_run_id, *, check_manifest=False, require_analysis=False):
    """Validate all JSON artifacts inside a run directory before publication."""
    # run_id 형식 검증 (실패 시 즉시 예외)
    validate_run_id(expected_run_id)
    root = Path(run_dir).resolve()
    errors = []

    # ── 핵심 아티팩트 로드 ──────────────────────────────────────────────
    news = _load_json_inside(root, "news.json", errors)
    passed = _load_json_inside(root, "semantic_filtered_news.json", errors)
    review = _load_json_inside(root, "review_news.json", errors)
    dropped = _load_json_inside(root, "dropped_news.json", errors)
    review_decisions = _load_json_inside(root, "review_decisions.json", errors)
    clustered_events = _load_json_inside(root, "clustered_events.json", errors)
    event_relationships = _load_json_inside(root, "event_relationships.json", errors)
    enriched_events = _load_json_inside(root, "entity_enriched_events.json", errors)
    audit = _load_json_inside(root, "cluster_pair_audit.json", errors)

    # ── 타입 검사: 리스트여야 하는 아티팩트 ────────────────────────────
    list_artifacts = (
        ("news.json", news),
        ("semantic_filtered_news.json", passed),
        ("review_news.json", review),
        ("dropped_news.json", dropped),
        ("clustered_events.json", clustered_events),
        ("entity_enriched_events.json", enriched_events),
    )
    for filename, payload in list_artifacts:
        if payload is not None and not isinstance(payload, list):
            errors.append(f"{filename}: expected a JSON list")

    # ── 타입 검사: dict여야 하는 아티팩트 ──────────────────────────────
    dict_artifacts = (
        ("review_decisions.json", review_decisions),
        ("event_relationships.json", event_relationships),
        ("cluster_pair_audit.json", audit),
    )
    for filename, payload in dict_artifacts:
        if payload is not None and not isinstance(payload, dict):
            errors.append(f"{filename}: expected a JSON object")

    # 로드/타입 단계에서 오류가 있으면 즉시 중단
    if errors:
        raise ArtifactIntegrityError(errors)

    # ── 1. 모든 아티팩트의 run_id 일관성 검사 ───────────────────────────
    for filename, payload in list_artifacts:
        _check_embedded_run_ids(filename, payload, expected_run_id, errors)
    for filename, payload in dict_artifacts:
        _check_embedded_run_ids(
            filename,
            payload,
            expected_run_id,
            errors,
            require_top_level=True,
        )

    # ── 2. 수집 기사 수 == PASS + REVIEW + DROP 및 분할 정합성 ──────────
    # 전체 수집 기사 수가 세 버킷의 합과 일치해야 함
    if len(news) != len(passed) + len(review) + len(dropped):
        errors.append(
            f"Article count mismatch: news.json={len(news)} != "
            f"passed({len(passed)}) + review({len(review)}) + dropped({len(dropped)})"
        )

    # 각 버킷에서 기사 ID 집합 추출
    news_ids = _extract_article_ids("news.json", news, errors)
    passed_ids = _extract_article_ids("semantic_filtered_news.json", passed, errors)
    review_ids = _extract_article_ids("review_news.json", review, errors)
    dropped_ids = _extract_article_ids("dropped_news.json", dropped, errors)

    # 버킷 간 중복 ID 확인 (교집합이 있으면 안 됨)
    overlap_pr = passed_ids & review_ids
    overlap_pd = passed_ids & dropped_ids
    overlap_rd = review_ids & dropped_ids
    if overlap_pr or overlap_pd or overlap_rd:
        errors.append(
            "Duplicate article IDs across filter buckets: "
            f"passed∩review={len(overlap_pr)}, "
            f"passed∩dropped={len(overlap_pd)}, "
            f"review∩dropped={len(overlap_rd)}"
        )

    # 세 버킷의 합집합이 수집 기사 ID 집합과 정확히 일치해야 함
    partition_ids = passed_ids | review_ids | dropped_ids
    if partition_ids != news_ids:
        missing_from_partition = len(news_ids - partition_ids)
        extra_in_partition = len(partition_ids - news_ids)
        errors.append(
            f"Filter partition article IDs do not match news.json "
            f"(missing={missing_from_partition}, extra={extra_in_partition})"
        )

    # ── 리뷰 결정 파일 정합성 검사 ──────────────────────────────────────
    # total_review_articles가 review_news.json 길이와 일치해야 함
    total_review_reported = review_decisions.get("total_review_articles")
    if total_review_reported != len(review):
        errors.append(
            f"review_decisions.json: total_review_articles={total_review_reported} "
            f"!= review_news.json({len(review)})"
        )
    # 결정 카운트 합이 review 길이와 일치해야 함
    review_counts = review_decisions.get("counts") or {}
    approved_count = int(review_counts.get("approved", 0))
    rejected_count = int(review_counts.get("rejected", 0))
    pending_count = int(review_counts.get("pending_review", 0))
    if approved_count + rejected_count + pending_count != len(review):
        errors.append(
            f"review_decisions.json: counts sum "
            f"({approved_count}+{rejected_count}+{pending_count}) != {len(review)}"
        )

    # 승인된 리뷰 기사 ID 집합 구성
    approved_review_ids = set()
    rejected_review_ids = set()
    pending_review_ids = set()
    decision_rows = review_decisions.get("decisions") or []
    if isinstance(decision_rows, list):
        # decisions 길이가 review 길이와 일치해야 함
        if len(decision_rows) != len(review):
            errors.append(
                f"review_decisions.json: decisions length ({len(decision_rows)}) "
                f"!= review_news.json ({len(review)})"
            )
        for row in decision_rows:
            if not isinstance(row, dict):
                continue
            # article_id 추출
            aid = str(row.get("article_id") or "").strip()
            # 리뷰 기사 집합에 없는 ID를 참조하면 오류
            if aid and aid not in review_ids:
                errors.append(
                    f"review_decisions.json: decision references unknown review article_id {aid!r}"
                )
            # 승인 결정이면 승인 집합에 추가
            if row.get("decision") == "approved" and aid:
                approved_review_ids.add(aid)
            elif row.get("decision") == "rejected" and aid:
                rejected_review_ids.add(aid)
            elif row.get("decision") == "pending_review" and aid:
                pending_review_ids.add(aid)
    if (
        approved_review_ids | rejected_review_ids | pending_review_ids != review_ids
        or len(approved_review_ids) != approved_count
        or len(rejected_review_ids) != rejected_count
        or len(pending_review_ids) != pending_count
    ):
        errors.append("review_decisions.json: per-article decisions disagree with review counts")

    # 클러스터링 입력 = PASS + 승인된 REVIEW
    clustering_input_ids = passed_ids | approved_review_ids
    expected_input_count = len(passed) + approved_count

    # ── 3. 클러스터링 이벤트: 기사 ID, 중복, event ID 검사 ─────────────
    event_ids = _extract_event_ids("clustered_events.json", clustered_events, errors)
    clustered_article_ids = set()          # 클러스터링에 포함된 기사 ID 집합
    duplicate_clustered_articles = set()   # 중복 기사 ID 집합
    unknown_clustered_articles = set()     # 클러스터링 입력에 없는 기사 ID 집합
    total_clustered_articles = 0           # 총 클러스터링 기사 수

    for event in clustered_events:
        if not isinstance(event, dict):
            continue
        ev_articles = event.get("articles")
        # articles 리스트가 없으면 오류
        if not isinstance(ev_articles, list):
            errors.append(
                f"clustered_events.json: event {event.get('event_id')!r} missing articles list"
            )
            continue
        # 선언된 article_count가 실제 개수와 다르면 오류
        declared_count = event.get("article_count")
        if declared_count is not None and declared_count != len(ev_articles):
            errors.append(
                f"clustered_events.json: event {event.get('event_id')!r} "
                f"article_count={declared_count} != len(articles)={len(ev_articles)}"
            )
        total_clustered_articles += len(ev_articles)
        for article in ev_articles:
            aid = article_id_of(article)
            # 기사 ID 누락 검사
            if not aid:
                errors.append(
                    f"clustered_events.json: article in event {event.get('event_id')!r} missing ID"
                )
                continue
            # 중복 기사 ID 검사
            if aid in clustered_article_ids:
                duplicate_clustered_articles.add(aid)
            clustered_article_ids.add(aid)
            # 클러스터링 입력에 없는 기사 ID 검사
            if aid not in clustering_input_ids:
                unknown_clustered_articles.add(aid)

    # 중복/알 수 없는 기사 ID 오류 기록
    if duplicate_clustered_articles:
        errors.append(
            f"clustered_events.json: {len(duplicate_clustered_articles)} "
            "duplicate article ID(s) across events"
        )
    if unknown_clustered_articles:
        errors.append(
            f"clustered_events.json: {len(unknown_clustered_articles)} "
            "article ID(s) not present in this run's clustering input"
        )
    # 클러스터링된 기사 수/집합이 기대 입력과 일치해야 함
    if total_clustered_articles != expected_input_count or clustered_article_ids != clustering_input_ids:
        errors.append(
            f"clustered_events.json: clustered article count/set mismatch "
            f"(clustered={total_clustered_articles}, expected_input={expected_input_count})"
        )

    # ── 4. clustered_events.json의 이벤트 참조 무결성 ───────────────────
    for event in clustered_events:
        if not isinstance(event, dict):
            continue
        eid = str(event.get("event_id") or "")
        for rel_id in event.get("related_event_ids") or []:
            rel_str = str(rel_id)
            # 자기 참조 금지
            if rel_str == eid:
                errors.append(
                    f"clustered_events.json: event {eid!r} self-references in related_event_ids"
                )
            # 존재하지 않거나 병합된 이벤트 ID 참조 금지
            elif rel_str not in event_ids:
                errors.append(
                    f"clustered_events.json: event {eid!r} references missing/merged event_id {rel_str!r}"
                )

    # ── 5. 엔티티 보강 이벤트와 클러스터링 이벤트 일관성 ────────────────
    enriched_ids = _extract_event_ids("entity_enriched_events.json", enriched_events, errors)
    # 이벤트 수와 ID 집합이 일치해야 함
    if len(enriched_events) != len(clustered_events) or enriched_ids != event_ids:
        errors.append(
            f"entity_enriched_events.json: event count/IDs mismatch with clustered_events.json "
            f"({len(enriched_events)} vs {len(clustered_events)})"
        )
    for event in enriched_events:
        if not isinstance(event, dict):
            continue
        eid = str(event.get("event_id") or "")
        # related_event_ids 참조 무결성 검사
        for rel_id in event.get("related_event_ids") or []:
            if str(rel_id) not in event_ids:
                errors.append(
                    f"entity_enriched_events.json: event {eid!r} references missing event_id {rel_id!r}"
                )

    # ── 6. 이벤트 관계 일관성 (삭제/병합된 이벤트 참조 금지) ─────────────
    relationships = event_relationships.get("relationships")
    if not isinstance(relationships, list):
        errors.append("event_relationships.json: missing relationships list")
        relationships = []
    else:
        # 선언된 relationship_count가 실제 길이와 일치해야 함
        declared_rel_count = event_relationships.get("relationship_count")
        if declared_rel_count is not None and declared_rel_count != len(relationships):
            errors.append(
                f"event_relationships.json: relationship_count={declared_rel_count} "
                f"!= len(relationships)={len(relationships)}"
            )
        for idx, rel in enumerate(relationships):
            if not isinstance(rel, dict):
                errors.append(f"event_relationships.json[{idx}]: non-object record")
                continue
            ea = str(rel.get("event_a_id") or "")
            eb = str(rel.get("event_b_id") or "")
            # 양쪽 이벤트 ID가 존재해야 함
            if ea not in event_ids:
                errors.append(
                    f"event_relationships.json[{idx}]: references missing/merged event_a_id {ea!r}"
                )
            if eb not in event_ids:
                errors.append(
                    f"event_relationships.json[{idx}]: references missing/merged event_b_id {eb!r}"
                )
            # 자기 참조 금지
            if ea and ea == eb:
                errors.append(
                    f"event_relationships.json[{idx}]: self-referential relationship {ea!r}"
                )
            # 지지 기사가 클러스터링 입력에 존재해야 함
            for sup in rel.get("supporting_articles") or []:
                if isinstance(sup, dict):
                    sup_id = str(sup.get("uuid") or "").strip()
                    if sup_id and sup_id not in clustering_input_ids:
                        errors.append(
                            f"event_relationships.json[{idx}]: supporting article {sup_id!r} "
                            "not in run's clustering input"
                        )

    # ── 7. 클러스터 쌍 감사 정합성 ──────────────────────────────────────
    statistics = audit.get("statistics")
    comparisons = audit.get("comparisons")
    if not isinstance(statistics, dict):
        errors.append("cluster_pair_audit.json: missing statistics object")
        statistics = {}
    if not isinstance(comparisons, list):
        errors.append("cluster_pair_audit.json: missing comparisons list")
        comparisons = []

    # input_articles 통계가 기대 클러스터링 입력 수와 일치해야 함
    if statistics.get("input_articles") != expected_input_count:
        errors.append(
            f"cluster_pair_audit.json: statistics.input_articles={statistics.get('input_articles')} "
            f"!= expected clustering input ({expected_input_count})"
        )
    # output_events 통계가 클러스터링 이벤트 수와 일치해야 함
    if statistics.get("output_events") != len(clustered_events):
        errors.append(
            f"cluster_pair_audit.json: statistics.output_events={statistics.get('output_events')} "
            f"!= clustered_events.json ({len(clustered_events)})"
        )
    for idx, comp in enumerate(comparisons):
        if not isinstance(comp, dict):
            continue
        # 비교 항목의 이벤트 ID 참조 검사
        for key in ("event_a_id", "event_b_id"):
            val = comp.get(key)
            if val is not None and str(val) not in event_ids:
                errors.append(
                    f"cluster_pair_audit.json: comparisons[{idx}] references missing/merged {key}={val!r}"
                )
        # 비교 항목의 기사 ID 참조 검사
        for key in ("article_a_id", "article_b_id"):
            val = comp.get(key)
            if val is not None and str(val) not in clustering_input_ids:
                errors.append(
                    f"cluster_pair_audit.json: comparisons[{idx}] references unknown {key}={val!r}"
                )

    # ── 레거시 스냅샷은 이벤트 레벨 검증 이전 형식. 새 실행은 전체 세트 필수 ──
    analysis_summary = {}
    # require_analysis이거나, 관계 스키마 v2이거나, 분석 아티팩트가 하나라도 존재하면
    # 전체 분석 리포트 검증 수행
    if require_analysis or event_relationships.get("schema_version") == 2 or any(
        (root / entry["filename"]).exists() for entry in ANALYSIS_ARTIFACTS
    ):
        reports = {}
        for entry in ANALYSIS_ARTIFACTS:
            name = entry["filename"]
            payload = _load_json_inside(root, name, errors)
            # event_stock_relations는 리스트, 나머지는 dict
            expected_type = list if entry["id"] == "event_stock_relations" else dict
            if not isinstance(payload, expected_type):
                errors.append(f"{name}: expected {expected_type.__name__}")
                continue
            _check_embedded_run_ids(name, payload, expected_run_id, errors, require_top_level=True)
            reports[entry["id"]] = payload
        # 로드 단계 오류가 없으면 심층 분석 검증 수행
        if not errors:
            try:
                analysis_summary = _validate_analysis(
                    reports, clustered_events, enriched_events, event_relationships, audit
                )
            except (ValueError, KeyError, TypeError, AttributeError) as error:
                errors.append(f"Analysis integrity: {error}")

    # ── 8. 선택적 다운스트림 아티팩트 검증 ──────────────────────────────
    _validate_optional_downstream(root, expected_run_id, event_ids, errors)

    # 누적된 오류가 있으면 예외 발생
    if errors:
        raise ArtifactIntegrityError(errors)

    # ── 9. 선택적 매니페스트 검증 ───────────────────────────────────────
    if check_manifest:
        manifest_path = root / "manifest.json"
        # 매니페스트 파일 존재 및 심볼릭 링크 아님 확인
        if not manifest_path.is_file() or manifest_path.is_symlink():
            raise ArtifactIntegrityError(["manifest.json: missing from published run directory"])
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        # 매니페스트 run_id 일치 확인
        if manifest.get("run_id") != expected_run_id:
            raise ArtifactIntegrityError(["manifest.json: run_id mismatch"])
        # 매니페스트와 디스크 내용 대조
        verify_manifest_against_disk(root, manifest)

    # 검증 요약 정보 반환
    return {
        "run_id": expected_run_id,
        "articles": len(news),
        "passed": len(passed),
        "review": len(review),
        "dropped": len(dropped),
        "approved_review": approved_count,
        "rejected_review": rejected_count,
        "pending_review": pending_count,
        "clustering_input": expected_input_count,
        "events": len(clustered_events),
        "enriched_events": len(enriched_events),
        "relationships": len(relationships),
        "audit_comparisons": len(comparisons),
        **analysis_summary,
    }


def build_run_manifest(run_dir, run_id, summary=None, created_at=None):
    """Build manifest.json strictly from the actual artifact files in run_dir."""
    # run_id 형식 검증
    validate_run_id(run_id)
    root = Path(run_dir).resolve()
    # 생성 시각: 인자로 받거나 현재 UTC 시각 사용
    stamp = created_at or utc_now()
    files = []

    # 아티팩트 정의를 순회하며 실제 파일 기반으로 매니페스트 항목 생성
    for entry in ARTIFACT_BY_FILENAME.values():
        filename = entry["filename"]
        path = root / filename
        # 파일이 없거나 심볼릭 링크면 건너뜀
        if not path.is_file() or path.is_symlink():
            continue
        # 경로 이탈 방지
        if path.resolve().parent != root:
            continue
        # 파일 내용 읽어 해시/크기 계산
        content = path.read_bytes()
        parsed = json.loads(content)
        # 파일 수정 시각을 ISO 형식(초 단위)으로 변환
        modified_at = datetime.fromtimestamp(
            path.stat().st_mtime,
            timezone.utc,
        ).isoformat(timespec="seconds")
        # 매니페스트 파일 항목 추가
        files.append({
            "id": entry["id"],
            "filename": filename,
            "label": entry["label"],
            "run_id": run_id,
            "sha256": hashlib.sha256(content).hexdigest(),
            "size_bytes": len(content),
            "record_count": count_records(filename, parsed),
            # schema_version: dict면 페이로드 값, 아니면 아티팩트 정의 값, 기본 1
            "schema_version": (parsed.get("schema_version", 1) if isinstance(parsed, dict)
                               else entry.get("schema_version", 1)),
            "created_at": stamp,
            "modified_at": modified_at,
        })

    # 아티팩트가 하나도 없으면 오류
    if not files:
        raise FileNotFoundError(f"No artifacts found in run directory: {root}")

    # 최종 매니페스트 객체 반환
    return {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "run_id": run_id,
        "snapshot_id": run_id,
        "created_at": stamp,
        "integrity_verified": True,
        "summary": summary or {},
        "files": files,
    }
