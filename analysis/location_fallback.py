"""GeoPulse location fallback. Drop in after the local resolver (stage 1).

LOCATION_PIPELINE=staged (default) or legacy (original Grok transport, no search).
2: OPENAI_API_KEY, LOCATION_GPT_MODEL (project default gpt-6-luna),
   LOCATION_GPT_EFFORT=none (use omit for models without reasoning controls).
3: OPENAI_API_KEY, LOCATION_SEARCH_MODEL (default gpt-6.1-terra),
   LOCATION_SEARCH_EFFORT=medium with web search.
4: Optional Grok web search (config.LOCATION_STAGE4_GROK_SEARCH_ENABLED, default False).
   XAI_API_KEY, grok-4.7 medium. Stage 4 is always a singleton.
LOCATION_LLM_LIMIT=40 covers all requests including retries. 0 and use_grok=False
mean cache-only for this module, including no GPT or publisher HTTP requests.
LOCATION_GPT_BATCH_SIZE=8, LOCATION_SEARCH_BATCH_SIZE=3, LOCATION_LLM_RETRIES=1.
LOCATION_{GPT,SEARCH,VERIFY}_{LIMIT,WORKERS,TIMEOUT} tune individual stages.
LOCATION_WEB_PAGE_LIMIT=40 caps direct article checks separately.
LOCATION_LOG_RAW_OUTPUT=on_issue (default), always, or off controls raw previews.
LOCATION_ALLOW_{FENCE,PROSE,MULTIBLOCK}_RECOVERY=1 toggles selective recovery.
Stage and source details live in events[].location_stages and requests[], not
the legacy top-level provider field written by location_resolution.run().
"""
# [해석] 이 모듈은 로컬 위치 해석기(1단계) 이후에 실행되는 LLM 기반 위치 폴백(fallback) 모듈이다.
# - LOCATION_PIPELINE 환경변수로 "staged"(기본, 다단계) 또는 "legacy"(기존 Grok 단일 전송) 모드를 선택한다.
# - 2단계: OpenAI GPT (기본 gpt-6-luna). 3단계: OpenAI GPT-6.1 Terra + 웹 검색.
# - 4단계: xAI Grok 4.7 + 웹 검색, 이벤트 1건 단위(singleton).
# - LOCATION_LLM_LIMIT 은 재시도를 포함한 전체 요청 상한. 0 또는 use_grok=False면 캐시 전용(외부 HTTP 요청 없음).
# - 각 단계별 배치 크기/워커/타임아웃, 웹 페이지 직접 확인 상한 등으로 세부 조정 가능.
# - LOCATION_LOG_RAW_OUTPUT 으로 응답 원문 프리뷰 기록 정책(on_issue/always/off)을 제어한다.
# - LOCATION_ALLOW_{FENCE,PROSE,MULTIBLOCK}_RECOVERY 로 선별 복구 정책을 제어한다.
# - 단계/출처 정보는 기존 최상위 provider 필드가 아니라 events[].location_stages 와 requests[] 에 기록된다.

import hashlib  # 해시 계산용 (프롬프트/스키마 버전, 캐시 키, 원문 지문 생성)
import json  # JSON 직렬화/역직렬화
import math  # JSON number 유한값(finite) 검증
import os  # 환경변수 읽기
import re  # 정규식 기반 문자열 검사
import tempfile  # 응답 스냅샷 임시 파일
import time  # 시간 측정/대기
import uuid  # 병렬 요청의 고유 스냅샷 이름
from collections import deque  # 배치 큐 관리용 양방향 큐
from concurrent.futures import ThreadPoolExecutor  # 병렬 API 호출용 스레드 풀
from dataclasses import dataclass  # Stage 설정을 불변 데이터클래스로 정의
from pathlib import Path  # 실행별 디버그 산출물 경로
from urllib.parse import urlsplit  # URL 파싱/검증

import config
from analysis import (
    location_api as api,
)  # 기존 location_api 모듈 (프롬프트, 스키마, 비용/에러 유틸 등)
from analysis.geocoder import (  # 지오코더 관련 유틸/데이터
    ALIASES,  # 지명 별칭 매핑
    countries,  # 국가 코드→국가 정보 사전
    country_labels,  # 국가 코드→국가명 표기 목록
    country_names,  # 국가 코드→국가명 목록
    index,  # 지명 인덱스 (이름→후보 목록)
    key,  # 지명 정규화 키
    norm,  # 문자열 정규화
    region_countries,  # 지역명→국가 코드 집합
    valid,  # 지오코드 결과 유효성 검사
)
from analysis.location_api import (  # location_api 에서 직접 가져오는 심볼들
    PLACE_FIELDS,  # 장소 관련 필드 집합
    PROMPT,  # 기본 위치 추출 프롬프트
    RESULT,  # 결과 스키마 정의
    SCHEMA,  # 전체 응답 스키마
    TYPES,  # 허용되는 location_type 값 집합
    Item,  # 이벤트 처리 단위 객체
    run_batches,  # 레거시 모드에서 사용하는 배치 실행 함수
)

# 프롬프트와 스키마를 합친 내용의 SHA-256 해시. 캐시 무효화/버전 식별에 사용.
VERSION = hashlib.sha256(
    (PROMPT + json.dumps(SCHEMA, sort_keys=True)).encode()
).hexdigest()
# 결과 스키마의 최상위 필드 이름 집합 (검증 시 필드 일치 확인용)
FIELDS = set(RESULT["properties"])
# 기사 본문에서 텍스트로 취급할 필드 이름들
TEXT_FIELDS = ("title", "summary", "incipit", "lead", "body", "content")


def payload(event, audit, token):
    """LLM 에 전달할 이벤트 요약 페이로드를 구성한다.
    대표 기사 1건(대표 URL 우선, 없으면 첫 기사)과 나머지 기사 최대 4건을 발췌해 담는다."""
    articles = event.get("articles") or [{}]  # 기사 목록 (없으면 빈 기사 1건)
    representative = event.get("representative_url")  # 대표 기사 URL
    # 대표 URL과 일치하는 기사를 찾고, 없으면 첫 기사를 사용
    article = next(
        (
            a
            for a in articles
            if representative and a.get("original_url") == representative
        ),
        articles[0],
    )

    def excerpt(a, cap):
        """기사에서 텍스트 필드를 cap 길이로 잘라 발췌 레코드를 만든다."""
        record = {k: str(a[k])[:cap] for k in TEXT_FIELDS if a.get(k)}
        record["publisher"] = str(a.get("publisher") or "")[:96]  # 발행사 (최대 96자)
        record["published_at"] = str(a.get("published_at") or "")[:40]  # 발행 시각
        record["url"] = _url(a.get("original_url"))  # 검증된 URL
        return record

    return {
        "event_id": token,  # 이벤트 식별 토큰 (인덱스 문자열)
        "title": event.get("title"),  # 이벤트 제목
        "summary": event.get("summary"),  # 이벤트 요약
        "article": excerpt(article, 4000),  # 대표 기사 (최대 4000자)
        "other_articles": [excerpt(a, 1500) for a in articles if a is not article][
            :4
        ],  # 나머지 기사 최대 4건
        "entities": [  # 엔티티 목록 (최대 40개)
            {"name": ent["name"], "label": ent["label"]}
            for ent in event.get("entities", [])[:40]
        ],
        "location_candidates": audit.get(
            "initial_candidates", []
        ),  # 1단계에서 뽑은 위치 후보
        "published_at": str(event.get("first_published_at") or "")[
            :40
        ],  # 최초 발행 시각
        "category": str(event.get("category") or "")[:48],  # 카테고리
        "venue_clues": [  # 장소 단서 (결정 목록에서 최대 16개)
            {k: d.get(k) for k in ("original_name", "location_role", "disambiguation")}
            for d in audit.get("decisions", [])[:16]
        ],
        "gazetteer": {  # 지명 사전: 유일하게 확정된 후보만 포함
            d["original_name"]: {
                "type": d["precision"],
                "country": countries()[d["country_code"]]["name"],
                "country_code": d["country_code"],
            }
            for d in audit.get("decisions", [])
            if d.get("disambiguation") == "unique"
            and d.get("country_code") in countries()
        },
        "verified_venues": [
            p["name"] for p in audit.get("accepted", [])
        ],  # 이미 검증된 장소명 목록
    }


def texts(data):
    """페이로드 내 모든 텍스트(대표 기사 + 다른 기사들)를 순회하며 생성한다."""
    for obj in [data, data["article"], *data["other_articles"]]:
        for field in TEXT_FIELDS:
            if obj.get(field):
                yield obj[field]


def validate(row, token, source):
    """LLM 응답 행의 형식/내용을 검증하고 정규화한다.
    - 필드 집합, event_id, 타입, confidence 범위, 국가 코드, location_name 일관성,
      evidence 문구가 원문(source)에 실제로 존재하는지 등을 확인한다."""
    if not isinstance(row, dict) or set(row) != FIELDS or row["event_id"] != token:
        raise ValueError("invalid_fields_or_id")
    # confidence 를 제외한 모든 필드는 문자열이어야 한다
    if any(not isinstance(row[k], str) for k in FIELDS - {"confidence"}):
        raise ValueError("invalid_field_type")
    kind = row["location_type"]
    if (
        kind not in TYPES
        or type(row["confidence"]) not in (int, float)
        or not math.isfinite(row["confidence"])
        or not 0 <= row["confidence"] <= 1
    ):
        raise ValueError("invalid_type_or_confidence")
    # unknown/global 인 경우 장소 필드는 비어 있어야 한다
    if kind in {"unknown", "global"}:
        if any(row[k] for k in PLACE_FIELDS):
            raise ValueError("unexpected_place")
        return row
    cc = row["country_code"].strip().upper()  # 국가 코드 정규화
    if cc not in countries():
        raise ValueError("invalid_country")
    labels = {norm(name) for name in country_labels(cc)}  # 해당 국가의 허용 표기들
    if norm(row["country"]) not in labels:
        raise ValueError("invalid_country")
    row = dict(
        row, country_code=cc, country=countries()[cc]["name"]
    )  # 국가명을 표준명으로 교체
    if kind == "country":
        # country 타입이면 location_name 이 국가명 표기 중 하나여야 함
        if norm(row["location_name"]) not in labels:
            raise ValueError("inconsistent_place")
        row["location_name"] = row["country"]
    elif not row[kind].strip() or key(row[kind]) != key(row["location_name"]):
        # 그 외 타입이면 해당 레벨 필드와 location_name 이 일치해야 함
        raise ValueError("inconsistent_place")
    quote = row["evidence"].strip()  # 근거 문구
    # 웹 출처 검증을 생략할 때만 source=None을 전달한다. 원문 대조를 생략해도
    # 지오코딩과 발생 장소 판정에는 모델이 제시한 문구를 그대로 사용한다.
    if source is not None:
        sources = [source] if isinstance(source, str) else texts(source)
        if not quote or not any(quote in text for text in sources):
            raise ValueError("missing_source_quote")
    row["evidence"] = quote
    return row


def mentions(name, quote):
    """quote 안에 name 이 단어 경계 기준으로 등장하는지 검사한다."""
    if not name or not norm(name):
        return False
    normalized = norm(name)
    # 짧은 약어(US, UK 등)는 대문자 그대로의 단어 등장만 인정
    if normalized in {"us", "uk", "usa", "nyc", "drc"}:
        return bool(
            re.search(
                r"(?<!\w)" + normalized.upper() + r"(?!\w)", quote.replace(".", "")
            )
        )
    return bool(re.search(r"(?<!\w)" + re.escape(normalized) + r"(?!\w)", norm(quote)))


def geocode(row, geo, audit=None):
    """Require textual support for each precision, independent of model confidence."""
    # [해석] 모델이 제시한 위치를 실제 지오코더로 검증한다.
    # 신뢰도(confidence)와 무관하게, 근거 문구(evidence) 안에 해당 지명이 실제로 언급되어 있어야 한다.
    # 위치 타입(city/region/country)부터 상위 레벨로 올라가며 조건을 만족하는 유일한 지오코드 후보를 찾는다.
    from analysis.location_resolution import choose  # 모호한 지명 선택 로직

    kind = row["location_type"]
    # unknown/global 이거나 신뢰도가 0.7 미만이면 지오코딩하지 않음
    if kind in {"unknown", "global"} or row["confidence"] < 0.7:
        return None
    cc, quote = row["country_code"], row["evidence"]
    country_explicit = any(
        mentions(n, quote) for n in country_names(cc)
    )  # 국가명이 문구에 명시됐는지
    region = row["region"]
    region_explicit = mentions(region, quote)  # 지역명이 문구에 명시됐는지
    # 지역이 명시됐고 그 지역이 해당 국가에만 속하면 상위 근거로 인정
    parent_supported = region_explicit and region_countries().get(key(region)) == {cc}
    levels = ["city", "region", "country"]
    # 제시된 타입부터 상위 레벨로 순회하며 검증 시도
    for field in levels[levels.index(kind) :]:
        name = row[field]
        if not name:
            continue
        if field == "country":
            # 국가 레벨은 국가명이 명시되거나 상위 근거가 있어야 함
            if not country_explicit and not parent_supported:
                continue
        elif not mentions(name, quote) and not any(
            # 지명 또는 그 별칭이 문구에 등장해야 함
            mentions(alias, quote)
            for alias, target in ALIASES.items()
            if target == key(name)
        ):
            continue
        # A model-supplied country code cannot disambiguate "Paris" on its own.
        # [해석] 모델이 준 국가 코드만으로는 동명 지명(예: Paris)을 구분할 수 없다.
        local = index().get(key(name), [])  # 동명 후보 목록
        if len(local) > 1:
            context = norm(quote)  # 문맥 문자열
            if mentions("NYC", quote):
                context += " new york city"
            chosen, reason = choose(key(name), local, context, "")
            if reason.startswith("conflicting"):
                continue
            if len(chosen) == 1:
                # 유일 후보가 모델이 제시한 국가/정밀도와 일치해야 함
                if (chosen[0]["country_code"], chosen[0]["precision"]) != (cc, field):
                    continue
            elif not any(
                # 후보가 여럿이면, 감사 로그의 결정 중 이름/국가/정밀도/판별 사유가 일치하는 항목이 있어야 함
                key(d["original_name"]) == key(name)
                and d["country_code"] == cc
                and d["precision"] == field
                and d["disambiguation"]
                in {
                    "nearby entity",
                    "country or region",
                    "explicit qualifier",
                    "city qualifier",
                    "state qualifier",
                }
                for d in (audit or {}).get("decisions", [])
            ) and not (
                # 국가 레벨 예외: 국가명이 명시됐고 조지아(동명 국가/주)가 아닌 경우
                field == "country" and country_explicit and key(name) != "georgia"
            ):
                continue
        # 지오코더 조회 (국가 코드는 명시적일 때만 전달)
        options, detail = geo.lookup(
            name, cc if country_explicit or parent_supported or local else ""
        )
        if audit is not None:
            audit.setdefault("llm_geocoding", []).append(
                {"field": field, "name": name, **detail}
            )
        # 유효하고, 정밀도와 이름이 일치하는 후보만 남김
        options = [
            p
            for p in options
            if valid(p) and p["precision"] == field and key(p["name"]) == key(name)
        ]
        if field == "city" and region_explicit and key(region) != key(name):
            # 도시 레벨에서 지역명이 명시됐으면, 해당 행정구역과 일치하는 후보만 남김
            options = [
                p
                for p in options
                if p.get("admin_region")
                and (
                    key(p["admin_region"]) == key(region)
                    or (
                        cc == "AU"
                        and str(p["admin_region"]) == "02"
                        and key(region) == "new south wales"
                    )
                )
            ]
        if len(options) == 1 and options[0]["country_code"] == cc:
            return options[0]  # 유일하게 일치하는 후보 반환
    return None


def supported_role(item, place):
    """Prevent a model from turning a known actor, impact or comparison into a venue."""
    # [해석] 모델이 알려진 행위자/영향/비교 대상을 장소(venue)로 오인하지 않도록 역할을 검증한다.
    from analysis.location_resolution import (
        DATELINE,
        HISTORICAL,
    )  # 데이트라인/역사적 언급 패턴

    row = item.row
    # 역사적 언급이면서 제목/요약에 없는 근거라면 거부
    if HISTORICAL.search(row["evidence"]) and not any(
        row["evidence"] in (item.event.get(k) or "") for k in ("title", "summary")
    ):
        return False
    # 데이트라인이 있는데 그 뒤에 해당 장소명이 없으면 거부
    dateline = DATELINE.match(row["evidence"])
    if dateline and not mentions(place["name"], row["evidence"][dateline.end() :]):
        return False
    decisions = item.audit.get("decisions", [])
    region = row["region"]
    role_names = {key(place["name"])}  # 역할 확인 대상 이름 집합
    if place["precision"] == "country":
        role_names.update(key(n) for n in country_labels(place["country_code"]))
        # Falling back to country precision must retain exclusions on the region.
        # [해석] 국가 정밀도로 폴백하더라도 지역에 대한 제외 규칙은 유지해야 한다.
        if (
            region
            and mentions(region, row["evidence"])
            and region_countries().get(key(region)) == {place["country_code"]}
        ):
            # A confirmed regional venue stands even if its country also speaks.
            # [해석] 지역 장소가 이미 EVENT_LOCATION 으로 확인됐다면 국가명이 언급돼도 유지.
            if any(
                key(d["original_name"]) == key(region)
                and d["location_role"] == "EVENT_LOCATION"
                for d in decisions
            ):
                return True
            role_names.add(key(region))
        # "미국인/미국 기업" 등 사람/조직을 가리키는 표현은 장소가 아니므로 거부
        for name in country_names(place["country_code"]):
            if re.search(
                r"\b"
                + re.escape(name)
                + r" (?:men|women|nationals?|citizens?|soldiers?|companies|businesses|multinationals|attorney)\b",
                row["evidence"],
                re.IGNORECASE,
            ) and not re.search(
                r"\b(?:in|across|within) (?:the )?" + re.escape(place["name"]) + r"\b",
                row["evidence"],
                re.IGNORECASE,
            ):
                return False
    # 결정 로그를 순회하며 행위자/영향 위치, 참조/데이트라인, 충돌 문맥이면 거부
    for decision in decisions:
        if key(decision["original_name"]) not in role_names:
            continue
        if decision["location_role"] in (
            "ACTOR_LOCATION",
            "AFFECTED_LOCATION",
        ) or decision["role_reason"] in (
            "reference",
            "dateline",
            "unrelated or historical body reference",
            "conflict reference",
        ):
            return False
        if decision["disambiguation"] in (
            "conflicting context",
            "conflicting qualifiers",
        ):
            return False
    return True


def apply_row(item, geo, *, sources=(), source_validation_skipped=False):
    """검증된 LLM 결과 행을 이벤트/감사 로그에 반영한다.
    전역(global) 처리, 미해결 사유 기록, 지오코딩, 장소 목록 갱신, 통계 갱신 등을 수행."""
    from analysis.location_resolution import EVENT, GLOBAL, finalize  # 상수/마무리 함수

    event, audit, row = item.event, item.audit, item.row
    audit["llm_fallback"] = row  # 감사 로그에 LLM 원본 결과 저장
    old_status = event["location_status"]  # 반영 전 상태 저장
    # global 판정: 기존 UNRESOLVED, 신뢰도 0.7 이상, 텍스트에 전역 표현이 있을 때
    if (
        row["location_type"] == "global"
        and old_status == "UNRESOLVED"
        and row["confidence"] >= 0.7
        and any(GLOBAL.search(text) for text in texts(item.data))
    ):
        event.update(location_status="GLOBAL", primary_location=None)
        audit.update(location_status="GLOBAL", accepted=[])
        audit.pop("unresolved_reason", None)
        geo.stats["unresolved_events"] -= 1  # 미해결 카운트 감소
        geo.stats["global_events"] += 1  # 전역 카운트 증가
        return True
    # unknown/global 이거나 신뢰도 부족이면 미해결 사유 기록 후 실패
    if row["location_type"] in ("unknown", "global") or row["confidence"] < 0.7:
        audit["unresolved_reason"] = (
            "insufficient_evidence"
            if row["location_type"] in ("unknown", "global")
            else "low_confidence"
        )
        return False
    start = len(audit.get("llm_geocoding", []))  # 지오코딩 로그 시작 위치
    place = geocode(row, geo, audit)  # 지오코딩 시도
    if not place:
        # 지오코딩 실패 시 원인 분류
        attempts = audit.get("llm_geocoding", [])[start:]
        if any(a.get("skipped") in ("budget", "provider quota") for a in attempts):
            reason = "geocoding_limit"
        elif any(
            a.get("attempts") and a["attempts"][-1] != "success" for a in attempts
        ):
            reason = "geocoding_failure"
        else:
            reason = "unverified_geography" if attempts else "insufficient_evidence"
        audit["unresolved_reason"] = reason
        return False
    # 모델이 제시한 문구는 위의 지오코딩과 아래의 역할 판정에 계속 쓰인다.
    # 검증하지 않은 두 문구만으로 행위자·영향 지역을 발생 장소로 바꾸지는 않는다.
    verified_sources = () if source_validation_skipped else sources
    if verified_sources and not _matches_place(place, row, verified_sources, geo):
        audit["unresolved_reason"] = "unsupported_search_location"
        return False
    if not supported_role(item, place) and (
        not verified_sources or not _corroborated_venue(item, place, verified_sources)
    ):
        audit["unresolved_reason"] = "conflicting_role_or_geography"
        return False
    # 근거 문구가 포함된 기사들의 ID 수집
    ids = sorted(
        {
            a.get("uuid") or a.get("article_id")
            for a in event.get("articles", [])
            if any(row["evidence"] in (a.get(k) or "") for k in TEXT_FIELDS)
        }
        - {None}
    )
    locs = event["map_locations"]  # 이벤트의 지도 위치 목록
    decisions = audit.setdefault("decisions", [])  # 결정 로그 목록
    name = place["name"]
    # 동일 이름의 기존 위치가 있는지 인덱스 찾기
    existing = next(
        (
            i
            for i, p in enumerate(locs)
            if key(p.get("original_name") or p["name"]) == key(name)
        ),
        None,
    )
    # 이미 지도 장소로 등록된 항목이면 추가 근거 없이는 반영하지 않음
    if existing is not None and locs[existing].get("is_map_venue"):
        audit["unresolved_reason"] = "no_additional_evidence"
        return False
    if existing is None:
        # 새 위치 항목 추가
        locs.append(
            {
                "name": name,
                "original_name": name,
                "inferred": True,
                "label": "GPE",
                "reliability": "high",
                "mentions": 1,
                "article_count": len(ids),
            }
        )
        decisions.append(
            {
                "original_name": name,
                "attempts": [],
                "options": 1,
                "candidates": [],
                "cache_hit": False,
            }
        )
        existing = len(locs) - 1
    if sources:
        # 감사 기록에는 모델의 응답을 보존하되 지도에는 허용된 기사 URL만 노출한다.
        locs[existing]["evidence_urls"] = [
            url for s in sources if (url := _url(s["url"]))
        ]
        decisions[existing]["web_evidence"] = list(sources)
    # 지오코드 결과 및 역할/신뢰도/근거 기사 정보로 위치 항목 갱신
    locs[existing].update(
        place,
        location_role=EVENT,
        confidence=row["confidence"],
        evidence_article_ids=ids,
        coordinate_is_approximate=place["precision"] == "country",
    )
    # 결정 로그 갱신 (이전 역할, 역할 사유, 발췌문, 필드, 기사 ID, 판별 사유)
    decisions[existing].update(
        prior_role=decisions[existing].get("location_role"),
        role_reason=(
            "model evidence (source validation skipped)"
            if source_validation_skipped
            else "verified model evidence"
        ),
        excerpt=row["evidence"],
        field=next(
            (
                field
                for obj in [event, *event.get("articles", [])]
                for field in TEXT_FIELDS
                if row["evidence"] in (obj.get(field) or "")
            ),
            None,
        ),
        article_id=ids[0] if ids else None,
        disambiguation="verified geocode",
    )
    # 제외 목록 중 중복/필터 관련 항목만 유지
    audit["excluded"] = [
        x
        for x in audit.get("excluded", [])
        if "name" in x
        and x["reason"]
        in (
            "normalized duplicate",
            "NER reliability filter",
            "organization or name fragment",
        )
    ]
    finalize(event, audit)  # 최종 상태 확정
    if old_status != event["location_status"]:
        # 상태가 바뀌면 통계 카운터 갱신
        geo.stats[old_status.lower() + "_events"] -= 1
        geo.stats[event["location_status"].lower() + "_events"] += 1
    audit.pop("unresolved_reason", None)
    if event["location_status"] == "PARTIALLY_RESOLVED":
        audit["unresolved_reason"] = "additional_venue_unverified"
    geo.stats["llm_resolved_events"] += 1  # LLM 해결 이벤트 수 증가
    geo.stats["llm_resolved_" + place["precision"]] += 1  # 정밀도별 해결 수 증가
    return True


# Stage configuration and contracts. The existing API module has an xAI-only
# request body, so the multi-provider adapter lives here, without global patches.
# [해석] 단계 설정과 스키마 계약. 기존 API 모듈은 xAI 전용 요청 본문만 지원하므로,
# 다중 제공자 어댑터를 전역 패치 없이 이 모듈 안에 구현한다.
def _read_prompt(filename):
    """프롬프트 파일을 읽어 내용을 반환한다. 비어 있으면 예외."""
    path = api.BASE_DIR / "prompts" / filename
    content = path.read_text(encoding="utf-8-sig").strip()
    if not content:
        raise ValueError(f"Empty location prompt: {path}")
    return content


# location_api already reads location_extraction.txt at startup.
# [해석] location_api 는 시작 시 location_extraction.txt 를 이미 읽는다. 비어 있으면 오류.
if not PROMPT.strip():
    raise ValueError("Empty location prompt: location_extraction.txt")
_GPT_PROMPT = (
    PROMPT.strip() + "\n\n" + _read_prompt("location_gpt.txt")
)  # 2단계 프롬프트
_WEB_PROMPT = _read_prompt("location_search.txt")  # 3단계 프롬프트
_VERIFY_PROMPT = (
    _WEB_PROMPT + "\n\n" + _read_prompt("location_verify.txt")
)  # 4단계 프롬프트

# URL validation is independent of the model instructions.
# [해석] URL 검증은 모델 지시문과 무관하게 독립적으로 수행한다. 허용 도메인 목록.
_DOMAINS = (
    "bbc.com",
    "bbc.co.uk",
    "dw.com",
    "aljazeera.com",
    "channelnewsasia.com",
    "cnbc.com",
    "techcrunch.com",
    "apnews.com",
    "reuters.com",
    "theguardian.com",
    "abc.net.au",
    "cbc.ca",
    "abcnews.go.com",
    "euronews.com",
    "news.un.org",
)
# 각 단계별 결과 스키마 필드 정의
_GPT_FIELDS = {
    **RESULT["properties"],
    "stage3_required": {"type": "boolean"},
}
_WEB_FIELDS = {
    **RESULT["properties"],
    "searchable": {"type": "boolean"},
    "source_url": {"type": "string"},
}
_VERIFY_FIELDS = {
    **_WEB_FIELDS,
    "second_url": {"type": "string"},  # 4단계: 두 번째 출처 URL
    "second_evidence": {"type": "string"},  # 4단계: 두 번째 출처 근거 문구
}
_PROMPTS = {2: _GPT_PROMPT, 3: _WEB_PROMPT, 4: _VERIFY_PROMPT}  # 단계별 프롬프트
_CONTRACTS = {2: _GPT_FIELDS, 3: _WEB_FIELDS, 4: _VERIFY_FIELDS}  # 단계별 필드 계약
_SCHEMAS = {  # 단계별 JSON 스키마 (results 배열 형태)
    n: api.record(results={"type": "array", "items": api.record(**fields)})
    for n, fields in _CONTRACTS.items()
}

# 응답 원문 진단 및 선별 복구 정책 상수
_RAW_PREVIEW_LIMIT = 4000  # 블록당 원문 프리뷰 최대 길이
_RAW_TOTAL_PREVIEW_LIMIT = 8000  # 요청 1건당 원문 프리뷰 총합 상한
_EXTRA_PREVIEW_LIMIT = 500  # JSON 외부 설명문(prefix/suffix) 프리뷰 상한
_MAX_EXTERNAL_PROSE_LEN = 600  # 선별 복구 허용 시 외부 설명문 최대 길이
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_CODE_FENCE_RE = re.compile(
    r"^\s*```(?:json|JSON)?\s*\r?\n?(.*?)\r?\n?```\s*$", re.DOTALL
)
_JSON_KEY_MARKER_RE = re.compile(
    r'"(?:results|event_id|location_type|country_code|country|region|city|'
    r"location_name|confidence|evidence|stage3_required|searchable|source_url|"
    r'second_url|second_evidence)"\s*:'
)
_TRAILING_KEY_COLON_RE = re.compile(r'"\s*:\s*$')
_RETRYABLE_STATUS_ERROR_CODES = {
    "server_error",
    "rate_limit_exceeded",
    "timeout",
    "internal_error",
}
_AUTH_STATUS_ERROR_CODES = {
    "insufficient_quota",
    "invalid_api_key",
    "authentication_error",
    "permission_denied",
}


class _ResponseParseError(ValueError):
    """응답 분석/파싱/스키마 검증 실패 사유와 재시도 가능 여부를 함께 전달한다."""

    def __init__(self, code, message, *, transient=False, retryable=None, block=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.transient = transient
        self.retryable = transient if retryable is None else retryable
        self.block = block


def _integer(name, default, low=0, high=100000):
    """환경변수에서 정수를 읽어 [low, high] 범위로 클램프한다. 실패 시 default."""
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        value = default
    return max(low, min(value, high))


def _bool_env(name, default):
    """환경변수 불리언 플래그를 읽는다."""
    raw = os.getenv(name, "1" if default else "0").strip().lower()
    return raw not in ("0", "false", "no", "off", "")


def _clip(text, limit):
    """문자열을 limit 길이로 자르고 절단 여부를 표기한다."""
    text = "" if text is None else str(text)
    if len(text) <= limit:
        return text
    return text[:limit] + f"...[truncated:{len(text)}]"


def _atomic_debug_write(path, content):
    """Persist one debug artifact durably, then publish it with an atomic rename."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
        if hasattr(os, "O_DIRECTORY"):
            directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _debug_json_bytes(value):
    return (
        json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n"
    ).encode("utf-8")


def _response_json_value(value):
    """Convert an SDK response object to its JSON body, excluding private fields."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(k): _response_json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_response_json_value(v) for v in value]
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        try:
            return dump(mode="json")
        except TypeError:
            return dump()
    attributes = getattr(value, "__dict__", None)
    if isinstance(attributes, dict):
        return {
            key: _response_json_value(item)
            for key, item in attributes.items()
            if not key.startswith("_")
        }
    raise TypeError(f"Unsupported response value: {type(value).__name__}")


def _save_stage3_request(debug_dir, stage, batch, attempt, request):
    """Snapshot the Stage 3 prompt, schema, payload and non-secret request settings."""
    if debug_dir is None or stage.number != 3:
        return None

    root = Path(debug_dir) / "stage3"
    root.mkdir(parents=True, exist_ok=True)
    prompt_path = root / "prompt.txt"
    schema_path = root / "schema.json"
    _atomic_debug_write(
        prompt_path, _PROMPTS[stage.number].encode("utf-8")
    )
    _atomic_debug_write(
        schema_path, _debug_json_bytes(_SCHEMAS[stage.number])
    )

    call_key = (
        f"attempt-{attempt:02d}-events-"
        + "-".join(
            re.sub(r"[^A-Za-z0-9_-]", "_", str(item.data.get("event_id", "")))[:48]
            for item in batch
        )
        + "-"
        + uuid.uuid4().hex
    )
    input_name = f"{call_key}.json"
    settings_name = f"{call_key}.json"
    input_path = root / "inputs" / input_name
    settings_path = root / "requests" / settings_name
    response_path = root / "responses" / f"{call_key}.json"

    try:
        input_payload = json.loads(request["input"])
    except (KeyError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError("Could not snapshot Stage 3 request input") from exc
    _atomic_debug_write(input_path, _debug_json_bytes(input_payload))

    text_format = request.get("text", {}).get("format", {})
    settings = {
        "run_id": Path(debug_dir).parent.parent.name,
        "stage": stage.identity(),
        "timeout_seconds": stage.timeout,
        "batch_size": len(batch),
        "attempt": attempt,
        "event_ids": [str(item.data.get("event_id", "")) for item in batch],
        "endpoint": (
            "https://api.openai.com/v1/responses"
            if stage.provider == "openai"
            else "https://api.x.ai/v1/responses"
        ),
        "prompt_file": "prompt.txt",
        "schema_file": "schema.json",
        "input_file": f"inputs/{input_name}",
        "request_input_sha256": hashlib.sha256(
            request["input"].encode("utf-8")
        ).hexdigest(),
        "request": {
            key: value
            for key, value in request.items()
            if key not in ("input", "instructions", "text")
        },
        "text_format": {
            "type": text_format.get("type"),
            "name": text_format.get("name"),
            "strict": text_format.get("strict"),
        },
    }
    _atomic_debug_write(settings_path, _debug_json_bytes(settings))
    return {
        "call_key": call_key,
        "settings_path": settings_path,
        "response_path": response_path,
        "relative_settings_path": str(settings_path.relative_to(Path(debug_dir))),
        "relative_response_path": str(response_path.relative_to(Path(debug_dir))),
    }


def _save_stage3_response(
    debug_dir, capture, response, stage, batch, attempt, request_id
):
    """Save the entire response object immediately after the API call returns."""
    if capture is None:
        return None, None
    payload = {
        "run_id": Path(debug_dir).parent.parent.name,
        "captured_at": time.time(),
        "stage": stage.identity(),
        "attempt": attempt,
        "event_ids": [str(item.data.get("event_id", "")) for item in batch],
        "sdk_request_id": api.safe(request_id),
        "response_id": api.safe(_get(response, "id", None)),
        "response": _response_json_value(response),
    }
    _atomic_debug_write(capture["response_path"], _debug_json_bytes(payload))
    return (
        capture["relative_response_path"],
        payload["response_id"],
    )


def _sanitize_raw(text, limit):
    """원문 프리뷰 저장 시 제어문자를 공백으로 치환하고 상한을 적용한다."""
    cleaned = _CONTROL_CHARS_RE.sub(" ", "" if text is None else str(text))
    return _clip(cleaned, limit)


def _reject_json_constant(token):
    """NaN, Infinity, -Infinity 등 비표준 JSON 상수를 거부한다."""
    raise ValueError(f"invalid_json_constant:{token}")


def _reject_duplicate_keys(pairs):
    """동일 객체 내 중복 JSON 키를 거부한다."""
    obj = {}
    for k, v in pairs:
        if k in obj:
            raise ValueError(f"duplicate_json_key:{k}")
        obj[k] = v
    return obj


def _has_json_fragment(text):
    """외부 설명문/다른 블록에 깨진 JSON 잔해나 중첩 구조가 섞였는지 판별한다."""
    if not text:
        return False
    if _JSON_KEY_MARKER_RE.search(text):
        return True
    if "{" in text or "}" in text:
        return True
    stripped = text.strip()
    if stripped.endswith(("[", ",")) or stripped.startswith(("]", ",")):
        return True
    # 'Here is the JSON:' 같은 일반 안내문은 허용하고 '"key":' 잔해만 차단
    if _TRAILING_KEY_COLON_RE.search(stripped):
        return True
    return False


def _strip_outer_fence_markers(prefix, suffix):
    """외부 텍스트에서 바깥쪽 마크다운 코드 펜스 표식만 분리한다."""
    raw_p, raw_s = prefix.strip(), suffix.strip()
    clean_p = re.sub(r"```(?:json|JSON)?\s*$", "", raw_p).strip()
    clean_s = re.sub(r"^\s*```", "", raw_s).strip()
    return clean_p, clean_s, (raw_p != clean_p), (raw_s != clean_s)


def _is_results_root(obj):
    """응답 최상위가 {'results': [...]} 구조인지 확인한다."""
    return (
        isinstance(obj, dict)
        and set(obj) == {"results"}
        and isinstance(obj["results"], list)
    )


@dataclass(frozen=True)
class Stage:
    """하나의 LLM 처리 단계 설정을 담는 불변 데이터클래스."""

    number: int  # 단계 번호 (2/3/4)
    provider: str  # 제공자 ("openai" 또는 "xai")
    model: str  # 모델명
    effort: str  # 추론 노력(reasoning effort) 설정
    batch: int  # 배치당 이벤트 수
    workers: int  # 동시 워커 수
    timeout: int  # 요청 타임아웃(초)
    limit: int  # 이 단계의 호출 상한

    @property
    def web(self):
        """웹 검색을 사용하는 단계(3/4)인지 반환."""
        return self.number in (3, 4)

    @property
    def skip_source_validation(self):
        """2단계의 입력 기사 대조는 웹 출처 검증 설정과 무관하게 유지한다."""
        return self.web and not config.LOCATION_SEARCH_SOURCE_VALIDATION_ENABLED

    def identity(self):
        """이 단계의 식별 메타데이터 사전을 반환 (로그/캐시 키용)."""
        provider = self.provider
        model = self.model
        if self.number == 2 and os.getenv("GEOPULSE_LOCAL_LLM_BASE_URL", "").strip():
            from analysis.local_llm import model_id
            provider = "local_vllm"
            model = model_id()
        return {
            "stage": self.number,
            "provider": provider,
            "model": model,
            "reasoning_effort": self.effort,
            "web_search": self.web,
        }


def _stages(limit):
    """환경변수를 읽어 2/3/4 단계 Stage 객체를 순서대로 생성한다."""
    for n, name, size, workers, timeout in (
        (2, "GPT", 8, 3, 60),
        (3, "SEARCH", 3, 2, 180),
        (4, "VERIFY", 1, 2, 180),
    ):
        # 실행과 캐시 조회가 같은 단계 목록을 사용하므로 이전 Grok 결과도 제외된다.
        if n == 4 and not config.LOCATION_STAGE4_GROK_SEARCH_ENABLED:
            continue
        prefix = "LOCATION_" + name + "_"  # 환경변수 접두사
        if n == 2:
            provider = "openai"
            model = os.getenv("LOCATION_GPT_MODEL", "").strip() or "gpt-6-luna"
            effort = os.getenv("LOCATION_GPT_EFFORT", "none").strip()
        elif n == 3:
            provider = "openai"
            model = (
                os.getenv("LOCATION_SEARCH_MODEL", "").strip() or "gpt-6.1-terra"
            )
            effort = os.getenv("LOCATION_SEARCH_EFFORT", "medium").strip()
        else:
            provider = "xai"
            model = "grok-4.7"
            effort = "medium"
        yield Stage(
            n,
            provider,
            model,
            effort,
            _integer(
                prefix + "BATCH_SIZE", size, 1, {2: 20, 3: 5, 4: 1}[n]
            ),  # 배치 크기
            _integer(prefix + "WORKERS", workers, 1, 4),  # 워커 수
            _integer(prefix + "TIMEOUT", timeout, 5, 600),  # 타임아웃
            _integer(prefix + "LIMIT", limit, 0, limit),  # 단계별 호출 상한
        )


def _url(value):
    """Only ordinary public publisher article paths. Never fetch query strings,
    redirects, userinfo, custom ports, user-controlled subdomains or raw IPs."""
    # [해석] 일반적인 공개 발행사 기사 경로만 허용한다.
    # 쿼리스트링, 리다이렉트, userinfo, 사용자 지정 포트, 사용자 제어 서브도메인, 원시 IP는
    # 절대 가져오지(fetch) 않는다.
    if (
        not isinstance(value, str)
        or len(value) > 1800
        or re.search(r"[\s\\\x00-\x1f\x7f]", value)  # 공백/제어문자 금지
    ):
        return ""
    try:
        parsed = urlsplit(value)
        host = (parsed.hostname or "").lower()
        if (
            parsed.scheme != "https"  # HTTPS만 허용
            or host.removeprefix("www.") not in _DOMAINS  # 허용 도메인만
            or parsed.netloc.lower()
            not in (host, host + ":443")  # netloc 검증 (userinfo/포트 금지)
            or parsed.path in ("", "/")  # 루트 경로 금지
            or parsed.path.startswith("//")
            or ".." in parsed.path.split("/")  # 경로 순회 금지
        ):
            return ""
    except ValueError:
        return ""
    # 쿼리/프래그먼트를 제거한 정규화 URL 반환
    return "https://" + host + parsed.path


def _publisher(url):
    """URL 에서 발행사 식별자를 추출한다 (bbc.com/bbc.co.uk → "bbc")."""
    host = urlsplit(url).hostname.removeprefix("www.")
    return "bbc" if host in ("bbc.com", "bbc.co.uk") else host


def _get(obj, k, default=None):
    """객체가 dict 면 .get, 아니면 getattr 로 속성을 읽는 헬퍼."""
    return obj.get(k, default) if isinstance(obj, dict) else getattr(obj, k, default)


def _search_info(response):
    """Only provider metadata proves a search happened. Never trust URLs in generated JSON alone."""
    # [해석] 제공자 메타데이터만이 실제 웹 검색이 수행됐음을 증명한다.
    # 모델이 생성한 JSON 안의 URL만으로는 절대 신뢰하지 않는다.
    found = set()  # 검색으로 확인된 URL 집합

    def add(entry):
        """문자열 또는 객체에서 URL 을 추출해 유효하면 집합에 추가."""
        url = _url(entry if isinstance(entry, str) else _get(entry, "url"))
        if url:
            found.add(url)

    for citation in _get(response, "citations", []) or []:
        add(citation)  # 인용 목록에서 URL 수집
    count = 0  # 완료된 웹 검색 호출 수
    for out in _get(response, "output", []) or []:
        if (
            _get(out, "type") == "web_search_call"
            and _get(out, "status") == "completed"
        ):
            count += 1  # 완료된 검색 호출 카운트
            for src in _get(_get(out, "action"), "sources", []) or []:
                add(src)  # 검색 액션의 출처 URL 수집
        if _get(out, "type") == "message":
            content = _get(out, "content", None)
            if not isinstance(content, (list, tuple)):
                continue
            for part in content:
                for note in _get(part, "annotations", []) or []:
                    if _get(note, "type") == "url_citation":
                        add(note)  # 메시지 어노테이션의 인용 URL 수집
    return count, found


def _classify_output_messages(response, terminal_after_search=False):
    """Keep output order and identify assistant messages after the final search."""
    raw_output = _get(response, "output", None)
    output = raw_output if isinstance(raw_output, (list, tuple)) else []
    message_items = [
        (output_index, item)
        for output_index, item in enumerate(output)
        if _get(item, "type") == "message"
    ]
    search_indices = [
        output_index
        for output_index, item in enumerate(output)
        if _get(item, "type") == "web_search_call"
    ]
    last_search_index = max(search_indices) if search_indices else None
    excluded = []

    if terminal_after_search and last_search_index is not None:
        intermediate = [
            (output_index, item)
            for output_index, item in message_items
            if output_index < last_search_index
        ]
        after_search = [
            (output_index, item)
            for output_index, item in message_items
            if output_index > last_search_index
        ]
        for output_index, _ in intermediate:
            excluded.append(
                {
                    "output_index": output_index,
                    "reason": "message_before_last_web_search",
                }
            )
    else:
        intermediate = []
        after_search = message_items

    candidates = []
    final_assistant_count = 0
    for output_index, item in after_search:
        role = _get(item, "role", None)
        if role not in (None, "assistant"):
            excluded.append(
                {"output_index": output_index, "reason": "non_assistant_message"}
            )
            continue
        final_assistant_count += 1
        status = _get(item, "status", None)
        if status not in (None, "completed"):
            excluded.append(
                {"output_index": output_index, "reason": "message_not_completed"}
            )
            continue
        candidates.append((output_index, item))

    return {
        "last_search_output_index": last_search_index,
        "intermediate_message_count": len(intermediate),
        "final_message_count": final_assistant_count,
        "candidate_output_indices": [
            output_index for output_index, _ in candidates
        ],
        "candidate_messages": candidates,
        "excluded_output_items": excluded,
    }


def _output_index_from_source(source):
    """Return the original Responses output index for a selected text block."""
    match = re.match(r"^output\[(\d+)\]", str(source or ""))
    return int(match.group(1)) if match else None


def _extract_text_blocks(response, *, terminal_after_search=False):
    """response.output_text 의 암묵적 문자열 결합을 피하고 블록별로 분리 추출한다."""
    raw_output = _get(response, "output", None)
    output = raw_output if isinstance(raw_output, (list, tuple)) else []
    segmentation = _classify_output_messages(
        response, terminal_after_search=terminal_after_search
    )
    candidate_indices = {
        index for index, _ in segmentation["candidate_messages"]
    }
    blocks = []
    refusals = []
    output_types = []

    for out_idx, out in enumerate(output):
        out_type = str(_get(out, "type") or "unknown")
        output_types.append(out_type)
        if out_type == "refusal":
            refusals.append(str(_get(out, "refusal") or _get(out, "text") or ""))
            continue
        if out_type != "message":
            continue
        if terminal_after_search and out_idx not in candidate_indices:
            continue
        content = _get(out, "content", None)
        if not isinstance(content, (list, tuple)):
            continue
        for part_idx, part in enumerate(content):
            part_type = str(_get(part, "type") or "unknown")
            if part_type == "refusal":
                refusals.append(str(_get(part, "refusal") or _get(part, "text") or ""))
            elif part_type in ("output_text", "text"):
                text = _get(part, "text")
                blocks.append(
                    {
                        "source": f"output[{out_idx}].content[{part_idx}]",
                        "type": part_type,
                        "text": "" if text is None else str(text),
                    }
                )

    # output 속성 자체가 없는 비표준/모킹 응답에 한해 output_text 폴백
    used_fallback = False
    if raw_output is None and not blocks and not refusals:
        top_text = _get(response, "output_text", None)
        if isinstance(top_text, str):
            blocks.append(
                {
                    "source": "response.output_text",
                    "type": "output_text",
                    "text": top_text,
                }
            )
            used_fallback = True

    return {
        "blocks": blocks,
        "non_empty": [b for b in blocks if b["text"].strip()],
        "refusals": refusals,
        "output_types": output_types,
        "used_fallback": used_fallback,
        "segmentation": segmentation,
    }


def _parse_single_block(text):
    """단일 텍스트 블록을 엄격 파싱 -> 코드 펜스 -> raw_decode 순으로 분석한다."""
    decoder = json.JSONDecoder(
        parse_constant=_reject_json_constant,
        object_pairs_hook=_reject_duplicate_keys,
    )
    diag = {
        "parse_mode": "none",
        "external_text_detected": False,
        "external_text_kind": "none",
        "external_len": 0,
        "external_fragment": False,
        "unbalanced_fence": False,
        "prefix_preview": "",
        "suffix_preview": "",
        "json_object_count": 0,
        "error_code": None,
        "error_detail": "",
        "error_context": "",
    }
    if not text.strip():
        diag["error_code"] = "empty_output"
        return None, diag

    strict_err = None
    # 1) 엄격 JSON 파싱 (앞뒤 공백만 허용)
    try:
        obj = decoder.decode(text)
        diag["parse_mode"] = "strict"
        diag["json_object_count"] = 1 if isinstance(obj, dict) else 0
        return obj, diag
    except json.JSONDecodeError as exc:
        strict_err = exc
        pos = exc.pos
        diag["error_detail"] = f"{exc.msg} at line {exc.lineno} col {exc.colno}"
        diag["error_context"] = _sanitize_raw(text[max(0, pos - 60) : pos + 60], 200)
    except ValueError as exc:
        msg = str(exc)
        if msg.startswith(("invalid_json_constant:", "duplicate_json_key:")):
            diag["error_code"] = msg.split(":", 1)[0]
            diag["error_detail"] = msg
            return None, diag
        strict_err = exc
    except RecursionError as exc:
        diag["error_code"] = "json_decode_error"
        diag["error_detail"] = f"recursion limit exceeded: {exc}"
        return None, diag

    # 2) 단일 코드 펜스로만 감싼 응답
    fence_match = _CODE_FENCE_RE.fullmatch(text)
    if fence_match:
        inner = fence_match.group(1)
        try:
            obj = decoder.decode(inner)
            diag.update(
                parse_mode="code_fence",
                external_text_detected=True,
                external_text_kind="code_fence",
                json_object_count=1 if isinstance(obj, dict) else 0,
                error_detail="",
                error_context="",
            )
            return obj, diag
        except (json.JSONDecodeError, RecursionError):
            # 펜스 내부에 설명문이 함께 섞였을 수 있으므로 3단계 탐색으로 넘긴다.
            pass
        except ValueError as exc:
            msg = str(exc)
            if msg.startswith(("invalid_json_constant:", "duplicate_json_key:")):
                diag["error_code"] = msg.split(":", 1)[0]
                diag["error_detail"] = msg
                return None, diag

    # 3) 최상위 JSON 객체 탐색 (외부 설명문 / 다중 JSON / 깨진 래퍼 감지)
    matches = []
    fatal_errors = []
    pos = 0
    while True:
        start = text.find("{", pos)
        if start == -1:
            break
        try:
            obj, end = decoder.raw_decode(text, start)
        except (json.JSONDecodeError, RecursionError):
            pos = start + 1
        except ValueError as exc:
            msg = str(exc)
            if msg.startswith(("invalid_json_constant:", "duplicate_json_key:")):
                fatal_errors.append(msg)
            pos = start + 1
        else:
            matches.append((start, end, obj))
            pos = end

    if fatal_errors:
        msg = fatal_errors[0]
        diag["error_code"] = msg.split(":", 1)[0]
        diag["error_detail"] = msg
        return None, diag

    diag["json_object_count"] = len(matches)
    if len(matches) > 1:
        diag["error_code"] = "multiple_json_objects"
        diag["error_detail"] = (
            f"found {len(matches)} top-level JSON objects in single block"
        )
        return None, diag

    if len(matches) == 1:
        start, end, obj = matches[0]
        raw_prefix, raw_suffix = text[:start], text[end:]
        prose_p, prose_s, has_open, has_close = _strip_outer_fence_markers(
            raw_prefix, raw_suffix
        )
        has_fence = has_open or has_close
        has_prose = bool(prose_p or prose_s)
        has_fragment = _has_json_fragment(prose_p) or _has_json_fragment(prose_s)

        if has_prose and has_fence:
            ext_kind = "prose_with_fence"
        elif has_prose:
            ext_kind = "prose"
        elif has_open and not has_close:
            ext_kind = "code_fence_unclosed"
        elif has_close and not has_open:
            ext_kind = "code_fence_unopened"
        else:
            ext_kind = "code_fence"

        diag.update(
            external_text_detected=bool(raw_prefix.strip() or raw_suffix.strip()),
            external_text_kind=ext_kind,
            external_len=len(prose_p) + len(prose_s),
            external_fragment=has_fragment,
            unbalanced_fence=(has_open != has_close),
            prefix_preview=_sanitize_raw(raw_prefix.strip(), _EXTRA_PREVIEW_LIMIT),
            suffix_preview=_sanitize_raw(raw_suffix.strip(), _EXTRA_PREVIEW_LIMIT),
        )
        # 깨진 바깥 {"results": [...]} 안에서 내부 이벤트 객체만 잡힌 경우를 truncated_json 으로 명확히 분류
        if has_fragment and not _is_results_root(obj):
            diag.update(
                external_text_kind="broken_json_wrapper",
                error_code="truncated_json",
                error_detail="matched inner JSON object inside truncated or broken wrapper",
            )
            return None, diag

        diag.update(
            parse_mode="extracted_json",
            error_detail="",
            error_context="",
        )
        return obj, diag

    stripped = text.lstrip()
    if stripped.startswith(("{", "[")) or _JSON_KEY_MARKER_RE.search(text):
        diag["error_code"] = "truncated_json"
    elif isinstance(strict_err, json.JSONDecodeError):
        diag["error_code"] = "non_json_text"
    else:
        diag["error_code"] = "json_decode_error"
    return None, diag


def _validate_json_schema(value, schema, path="$"):
    """외부 의존성 없이 _SCHEMAS[stage.number] JSON 스키마 계약을 재검증한다."""
    errors = []
    if not isinstance(schema, dict):
        return errors

    if "const" in schema and value != schema["const"]:
        return [f"{path}: expected const {schema['const']!r}"]
    if "enum" in schema and value not in schema["enum"]:
        return [f"{path}: value {value!r} not in enum"]

    for keyword in ("allOf", "anyOf", "oneOf"):
        if keyword in schema:
            sub_results = [
                _validate_json_schema(value, sub, path) for sub in schema[keyword]
            ]
            ok_count = sum(1 for errs in sub_results if not errs)
            if keyword == "allOf" and ok_count != len(sub_results):
                return [f"{path}: failed allOf constraint"]
            if keyword == "anyOf" and ok_count == 0:
                return [f"{path}: failed all anyOf branches"]
            if keyword == "oneOf" and ok_count != 1:
                return [f"{path}: matched {ok_count} oneOf branches (expected 1)"]

    expected_type = schema.get("type")
    if expected_type is not None:
        allowed = expected_type if isinstance(expected_type, list) else [expected_type]

        def _matches(t):
            if t == "null":
                return value is None
            if t == "boolean":
                return isinstance(value, bool)
            if t == "integer":
                return isinstance(value, int) and not isinstance(value, bool)
            if t == "number":
                return (
                    isinstance(value, (int, float))
                    and not isinstance(value, bool)
                    and math.isfinite(value)
                )
            if t == "string":
                return isinstance(value, str)
            if t == "array":
                return isinstance(value, list)
            if t == "object":
                return isinstance(value, dict)
            return True

        if not any(_matches(t) for t in allowed):
            return [f"{path}: expected type {allowed}, got {type(value).__name__}"]

    if isinstance(value, dict):
        props = schema.get("properties") or {}
        for req in schema.get("required") or ():
            if req not in value:
                errors.append(f"{path}: missing required key {req!r}")
        addl = schema.get("additionalProperties", True)
        for k, v in value.items():
            if k in props:
                errors.extend(_validate_json_schema(v, props[k], f"{path}.{k}"))
            elif addl is False:
                errors.append(f"{path}: unexpected key {k!r}")
            elif isinstance(addl, dict):
                errors.extend(_validate_json_schema(v, addl, f"{path}.{k}"))
    elif isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            errors.append(f"{path}: len {len(value)} < minItems {schema['minItems']}")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errors.append(f"{path}: len {len(value)} > maxItems {schema['maxItems']}")
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for idx, item in enumerate(value):
                errors.extend(
                    _validate_json_schema(item, item_schema, f"{path}[{idx}]")
                )
    elif isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errors.append(f"{path}: len {len(value)} < minLength {schema['minLength']}")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errors.append(f"{path}: len {len(value)} > maxLength {schema['maxLength']}")
        pattern = schema.get("pattern")
        if isinstance(pattern, str):
            try:
                if re.search(pattern, value) is None:
                    errors.append(f"{path}: failed pattern {pattern!r}")
            except re.error:
                pass
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{path}: {value} < minimum {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{path}: {value} > maximum {schema['maximum']}")
        ex_min = schema.get("exclusiveMinimum")
        if isinstance(ex_min, bool):
            if ex_min and "minimum" in schema and value <= schema["minimum"]:
                errors.append(f"{path}: {value} <= minimum {schema['minimum']}")
        elif isinstance(ex_min, (int, float)) and value <= ex_min:
            errors.append(f"{path}: {value} <= exclusiveMinimum {ex_min}")
        ex_max = schema.get("exclusiveMaximum")
        if isinstance(ex_max, bool):
            if ex_max and "maximum" in schema and value >= schema["maximum"]:
                errors.append(f"{path}: {value} >= maximum {schema['maximum']}")
        elif isinstance(ex_max, (int, float)) and value >= ex_max:
            errors.append(f"{path}: {value} >= exclusiveMaximum {ex_max}")

    return errors


def _check_event_ids(rows, expected_ids):
    """응답 행들의 event_id 누락/미확인/중복 여부를 점검한다."""
    seen = set()
    duplicate_ids = set()
    unknown_ids = set()
    for row in rows:
        event_id = row.get("event_id") if isinstance(row, dict) else None
        if not isinstance(event_id, str):
            continue
        if event_id in seen:
            duplicate_ids.add(event_id)
        seen.add(event_id)
        if expected_ids and event_id not in expected_ids:
            unknown_ids.add(event_id)
    return {
        "missing_event_ids": sorted(expected_ids - seen),
        "unknown_event_ids": sorted(unknown_ids),
        "duplicate_event_ids": sorted(duplicate_ids),
    }


def _validate_candidate(
    parsed,
    parse_diag,
    schema,
    expected_ids,
    *,
    allow_fence,
    allow_prose,
    require_exact_ids=False,
):
    """단일 파싱 결과를 복구 정책 + 스키마 재검증 + event_id 정합성 기준으로 검증한다."""
    is_recovered_path = parse_diag["parse_mode"] != "strict"
    if is_recovered_path:
        if parse_diag["unbalanced_fence"]:
            return (
                None,
                None,
                _ResponseParseError(
                    "external_text_rejected",
                    f"unbalanced code fence ({parse_diag['external_text_kind']})",
                    transient=True,
                ),
            )
        if parse_diag["external_text_kind"] == "code_fence" and not allow_fence:
            return (
                None,
                None,
                _ResponseParseError(
                    "external_text_rejected",
                    "code fence wrapped JSON rejected by policy",
                    transient=True,
                ),
            )
        if parse_diag["external_text_kind"] in ("prose", "prose_with_fence"):
            if not allow_prose:
                return (
                    None,
                    None,
                    _ResponseParseError(
                        "external_text_rejected",
                        "prose detected outside JSON (recovery disabled)",
                        transient=True,
                    ),
                )
            if parse_diag["external_fragment"]:
                return (
                    None,
                    None,
                    _ResponseParseError(
                        "external_text_rejected",
                        "JSON fragment detected outside payload",
                        transient=True,
                    ),
                )
            if parse_diag["external_len"] > _MAX_EXTERNAL_PROSE_LEN:
                return (
                    None,
                    None,
                    _ResponseParseError(
                        "external_text_rejected",
                        f"external prose too long ({parse_diag['external_len']} chars)",
                        transient=True,
                    ),
                )

    schema_errors = _validate_json_schema(parsed, schema)
    if not _is_results_root(parsed):
        return (
            None,
            {"schema_errors": schema_errors[:20]},
            _ResponseParseError(
                "invalid_results",
                "root must be {'results': [...]}",
                transient=True,
            ),
        )
    if schema_errors:
        return (
            None,
            {"schema_errors": schema_errors[:20]},
            _ResponseParseError(
                "schema_validation_error",
                "; ".join(schema_errors[:5]),
                transient=True,
            ),
        )

    id_diag = _check_event_ids(parsed["results"], expected_ids)
    # 복구 응답과 Stage 3 최종 응답은 event_id 오염/중복/누락을 허용하지 않는다.
    if is_recovered_path or require_exact_ids:
        if (
            id_diag["unknown_event_ids"]
            or id_diag["duplicate_event_ids"]
            or id_diag["missing_event_ids"]
        ):
            return (
                None,
                {**id_diag, "schema_errors": []},
                _ResponseParseError(
                    "invalid_event_ids",
                    f"response event_id mismatch: missing={id_diag['missing_event_ids']}, "
                    f"unknown={id_diag['unknown_event_ids']}, "
                    f"duplicate={id_diag['duplicate_event_ids']}",
                    transient=True,
                ),
            )
        if expected_ids and not parsed["results"]:
            return (
                None,
                {**id_diag, "schema_errors": []},
                _ResponseParseError(
                    "invalid_event_ids",
                    "response returned empty results for non-empty batch",
                    transient=True,
                ),
            )

    return parsed["results"], {**id_diag, "schema_errors": []}, None


def _attach_raw_previews(log, blocks, force=False):
    """정책(LOCATION_LOG_RAW_OUTPUT)과 길이 상한에 따라 블록별 원문 프리뷰를 로그에 기록한다."""
    mode = os.getenv("LOCATION_LOG_RAW_OUTPUT", "on_issue").strip().lower()
    if mode == "off" or (mode != "always" and not force):
        return
    remaining = _RAW_TOTAL_PREVIEW_LIMIT
    previews = []
    for block in blocks:
        if remaining <= 0:
            previews.append(
                {
                    "source": block["source"],
                    "type": block["type"],
                    "len": len(block["text"]),
                    "preview": "[omitted:total_preview_limit]",
                }
            )
            continue
        allowance = min(_RAW_PREVIEW_LIMIT, remaining)
        preview = _sanitize_raw(block["text"], allowance)
        remaining -= min(len(block["text"]), allowance)
        previews.append(
            {
                "source": block["source"],
                "type": block["type"],
                "len": len(block["text"]),
                "preview": preview,
            }
        )
    log["raw_blocks_preview"] = previews


def _spaces(s):
    """연속 공백을 단일 공백으로 정리한다."""
    return " ".join(s.split())


def _download(url):
    """검증된 URL 에서 HTML/텍스트를 제한된 크기/시간 내에 안전하게 내려받아 텍스트를 추출한다."""
    import requests  # HTTP 클라이언트 (지연 임포트)
    from bs4 import BeautifulSoup  # HTML 파서 (지연 임포트)

    if not url or _url(url) != url:  # URL 재검증
        return ""
    # Do not forward credentials from .netrc, cookies or the LLM client.
    # [해석] .netrc 자격증명, 쿠키, LLM 클라이언트 인증 정보를 전달하지 않는다.
    with requests.Session() as session:
        session.trust_env = False  # 환경변수 기반 프록시/인증 무시
        with session.get(
            url,
            stream=True,  # 스트리밍 다운로드
            allow_redirects=False,  # 리다이렉트 금지
            timeout=(3, 5),  # 연결/읽기 타임아웃
            headers={
                "User-Agent": "GeoPulse evidence checker/1.0",
                "Accept": "text/html, text/plain",
            },
        ) as response:
            # 200 응답 + 허용된 Content-Type 인지 확인
            if response.status_code != 200 or response.headers.get(
                "Content-Type", ""
            ).split(";")[0].strip().lower() not in (
                "text/html",
                "text/plain",
                "application/xhtml+xml",
            ):
                return ""
            plain = (
                response.headers.get("Content-Type", "")
                .lower()
                .startswith("text/plain")
            )  # 순수 텍스트 여부
            data = bytearray()  # 다운로드 버퍼
            start = time.monotonic()  # 시작 시각
            for chunk in response.iter_content(32768):
                # 1.5MB 초과 또는 10초 초과 시 중단
                if len(data) + len(chunk) > 1_500_000 or time.monotonic() - start > 10:
                    return ""
                data.extend(chunk)
    if not data:
        return ""
    if plain:
        # 순수 텍스트는 디코딩 후 공백 정리하여 최대 100000자 반환
        return _spaces(data.decode("utf-8", errors="replace"))[:100000]
    soup = BeautifulSoup(bytes(data), "html.parser")  # HTML 파싱
    # 불필요한 노드 제거
    for node in soup.select(
        "script,style,aside,nav,footer,form,noscript,iframe,template"
    ):
        node.decompose()
    # article/main/soup 우선순위로 본문 컨테이너 선택
    article = soup.find("article") or soup.find("main") or soup
    # 제목/본문 태그 텍스트를 이어 붙여 최대 100000자 반환
    text = " ".join(p.get_text(" ", strip=True) for p in article.select("h1,h2,p"))
    return _spaces(text)[:100000]


class _Pages:
    """One bounded, transient page cache per execution. Do not persist full articles."""

    # [해석] 실행당 하나의 크기 제한된 임시 페이지 캐시. 전체 기사 내용은 영속화하지 않는다.

    def __init__(self):
        self.pages = {}  # URL→텍스트 캐시
        self.limit = _integer(
            "LOCATION_WEB_PAGE_LIMIT", 40, 0, 500
        )  # 최대 캐시 페이지 수

    def fetch(self, url):
        """URL 페이지를 캐시에서 꺼내거나 다운로드한다. 캐시 한도 초과 시 예외."""
        if url not in self.pages:
            if len(self.pages) >= self.limit:
                raise ValueError("source_page_limit")
            import requests

            try:
                self.pages[url] = _download(url)
            except (requests.RequestException, OSError, ValueError, UnicodeError):
                self.pages[url] = ""  # 실패 시 빈 문자열 캐시
        return self.pages[url]


def _words(s):
    """문자열에서 4자 이상의 영숫자 단어 집합을 추출하고, 흔한 불용어는 제외한다."""
    return set(re.findall(r"[a-z0-9]{4,}", norm(s or ""))) - {
        "after",
        "from",
        "with",
        "this",
        "that",
        "have",
        "says",
        "said",
        "over",
        "more",
        "amid",
        "their",
        "will",
        "what",
        "when",
        "were",
        "been",
        "they",
        "news",
        "than",
        "year",
        "week",
        "into",
        "first",
        "about",
        "including",
        "world",
        "report",
        "reports",
    }


def _verify_article(data, url, quote, citations, pages):
    """Bind the passage to a real page AND this event, not merely to the batch."""
    # [해석] 인용 문구를 실제 페이지와 이 이벤트에 연결한다 (배치 전체가 아니라).
    url = _url(url)
    if not url or url not in citations:  # 제공자 인용 목록에 없으면 거부
        raise ValueError("uncited_source")
    quote = _spaces(quote)
    if not 12 <= len(quote) <= 800:  # 인용 길이 제한
        raise ValueError("invalid_search_quote")
    articles = [data["article"], *data["other_articles"]]
    originals = [
        a for a in articles if a.get("url") == url
    ]  # 원본 기사 중 URL 일치 항목
    # 원본 기사 텍스트에 인용이 그대로 있으면 바로 통과
    if any(quote in _spaces(a.get(k, "")) for a in originals for k in TEXT_FIELDS):
        return {"url": url, "quote": quote}
    page = pages.fetch(url)  # 페이지 다운로드/캐시 조회
    if not page or quote not in page:  # 페이지에 인용이 없으면 거부
        raise ValueError("unverified_source_quote")
    if not originals:
        # 원본 기사에 없는 URL 이면, 제목/요약 단어와 인근 페이지 문맥의 겹침을 확인
        anchors = _words(data.get("title")) | _words(data.get("summary"))
        for a in articles:
            anchors.update(_words(a.get("title")))
        offset = page.index(quote)
        nearby = page[max(0, offset - 450) : offset + len(quote) + 450]
        if (
            len(anchors & _words(nearby)) < 2
        ):  # 겹치는 단어 2개 미만이면 무관한 검색 결과로 판단
            raise ValueError("unrelated_search_result")
    return {"url": url, "quote": quote}


def _matches_place(place, row, sources, geo):
    """검색 출처 문구들이 실제로 해당 장소를 지지하는지 검증한다."""
    names = {place["name"]}
    if place["precision"] == "country":
        names.update(country_labels(place["country_code"]))  # 국가명 표기들도 허용
    if key(place["name"]) == key(row["location_name"]):
        names.add(row["location_name"])
    # 모든 출처 문구에 장소명(또는 별칭)이 언급돼야 함
    if not all(any(mentions(name, src["quote"]) for name in names) for src in sources):
        return False
    if len(sources) == 2:
        # The second article must independently resolve to the same place.
        # "Paris, Texas" and "Paris, France" share a name, not a geocode.
        # [해석] 두 번째 기사는 독립적으로 동일한 장소로 지오코딩돼야 한다.
        # "Paris, Texas"와 "Paris, France"는 이름만 같을 뿐 지오코드가 다르다.
        second = geocode(dict(row, evidence=sources[1]["quote"]), geo)
        fields = ("country_code", "precision", "admin_region", "latitude", "longitude")
        if not second or any(second.get(k) != place.get(k) for k in fields):
            return False
    return True


def _corroborated_venue(item, place, sources):
    """Only two independent explicit venue statements may reverse an actor-only tag."""
    # [해석] 두 개의 독립적이고 명시적인 장소 진술만이 "행위자 전용" 태그를 뒤집을 수 있다.
    from analysis.location_resolution import DATELINE, HISTORICAL

    if len(sources) != 2 or place["precision"] != item.row["location_type"]:
        return False
    # 충돌 판별 이력이 있으면 거부
    if any(
        d.get("disambiguation", "").startswith("conflicting")
        for d in item.audit.get("decisions", [])
    ):
        return False
    # "in/at/near/across/within <장소명>" 형태의 명시적 장소 표현 패턴
    pattern = (
        r"\b(?:in|at|near|across|within) (?:the )?"
        + re.escape(norm(place["name"]))
        + r"\b"
    )
    for src in sources:
        quote = src["quote"]
        if (
            DATELINE.match(quote)  # 데이트라인
            or HISTORICAL.search(quote)  # 역사적 언급
            or re.search(
                r"\b(?:hypothetical|might|could|would|possible|risk of|threat of|based in|headquartered in)\b",
                quote,
                re.IGNORECASE,
            )  # 가정/가능성/본사 소재 표현
            or not re.search(pattern, norm(quote))  # 명시적 장소 표현 없음
        ):
            return False
    return True


def _reported_sources(stage, raw):
    """원문을 요청하지 않고 모델이 반환한 URL과 인용문을 짝지어 보관한다."""
    sources = [{"url": raw["source_url"], "quote": raw["evidence"]}]
    if stage.number == 4:
        sources.append({"url": raw["second_url"], "quote": raw["second_evidence"]})
    return [s for s in sources if s["url"] or s["quote"]]


def _check(stage, item, raw, citations, pages):
    """단계별 응답을 검증해 정규화된 행, 검색 판단, 출처 목록을 반환한다."""
    if not isinstance(raw, dict) or set(raw) != set(_CONTRACTS[stage.number]):
        raise ValueError("invalid_fields_or_id")
    search_field = "searchable" if stage.web else "stage3_required"
    if type(raw[search_field]) is not bool or any(
        not isinstance(v, str)
        for k, v in raw.items()
        if k not in (search_field, "confidence")
    ):
        raise ValueError("invalid_field_type")
    token = item.data["event_id"]
    core = {k: raw[k] for k in FIELDS}  # 기본 결과 필드만 추출
    if core["event_id"] != token:
        raise ValueError("invalid_fields_or_id")
    sources = []
    if stage.skip_source_validation:
        # 출처 검증만 생략한다. 국가명·코드, 지명과 유형, 신뢰도는 공통 검증을 거친다.
        # unknown에 URL이 남아 있어도 searchable에 따라 다음 단계로 진행한다.
        sources = _reported_sources(stage, raw)
        row = validate(core, token, None)
    elif not stage.web or core["location_type"] in ("unknown", "global"):
        # 검증을 켠 웹 단계에서 unknown/global이면 출처 필드가 비어 있어야 한다.
        if stage.web and any(
            raw.get(k)
            for k in ("source_url", "second_url", "second_evidence", "evidence")
        ):
            raise ValueError("unexpected_source")
        row = validate(core, token, item.data)
    else:
        # 웹 단계: 첫 번째 출처 문구를 실제 페이지/이벤트와 검증
        src = _verify_article(
            item.data, raw["source_url"], raw["evidence"], citations, pages
        )
        sources.append(src)
        if stage.number == 4:
            # 4단계: 두 번째 출처도 검증하고, 독립성(다른 발행사/다른 문구) 확인
            second = _verify_article(
                item.data, raw["second_url"], raw["second_evidence"], citations, pages
            )
            if _publisher(src["url"]) == _publisher(second["url"]) or norm(
                src["quote"]
            ) == norm(second["quote"]):
                raise ValueError("not_independent")
            sources.append(second)
        core["evidence"] = src["quote"]  # 검증된 문구로 교체
        # The source string here comes from a verified page, not just the model.
        # [해석] 여기서 쓰는 출처 문자열은 모델이 아니라 검증된 페이지에서 온 것이다.
        row = validate(core, token, src["quote"])
    return row, raw[search_field], sources


def _client(stage):
    """단계에 맞는 LLM 클라이언트(OpenAI 또는 xAI)를 생성한다."""
    if stage.number == 2 and os.getenv("GEOPULSE_LOCAL_LLM_BASE_URL", "").strip():
        from analysis.local_llm import LocalResponsesClient
        return LocalResponsesClient(
            timeout=stage.timeout,
            allow_cloud_fallback=False,
        )
    from openai import OpenAI  # 지연 임포트

    name = "OPENAI_API_KEY" if stage.provider == "openai" else "XAI_API_KEY"
    secret = os.getenv(name, "").strip()
    if not secret:
        raise RuntimeError(name + " is missing")
    base = (
        "https://api.openai.com/v1"
        if stage.provider == "openai"
        else api.BASE_URL
    )
    return OpenAI(api_key=secret, base_url=base, timeout=stage.timeout, max_retries=0)


def _record_price(stage, log, usage):
    """요청 비용을 로그에 기록한다 (로컬 추정치는 청구서가 아님)."""
    # Preserve the original reporting contract. Local estimates are not invoices.
    # [해석] 기존 보고 계약을 유지한다. 로컬 추정치는 실제 청구서가 아니다.
    if stage.provider == "xai":
        # xAI 응답에 제공자 비용이 없으면 xAI 요금표로 토큰 비용을 추정한다.
        value = api.cost(usage, log)
        mode = (
            "provider"
            if getattr(usage, "cost_in_usd_ticks", None) is not None
            else "tokens_only"
        )
    else:
        # Mirror the project's gpt-6-luna rates. Allow overrides for deployments.
        # [해석] 프로젝트의 gpt-6-luna 요금을 반영하고, 배포별 환경변수 오버라이드를 허용.
        try:
            defaults = {
                "gpt-6-luna": ("0.10", "0.50"),
                "gpt-6.1-terra": ("1.00", "5.00"),
            }
            default = defaults.get(stage.model, ("", ""))
            inp = float(os.getenv("LOCATION_GPT_INPUT_USD_PER_M", default[0]))
            out = float(os.getenv("LOCATION_GPT_OUTPUT_USD_PER_M", default[1]))
            if not (0 <= inp < 1e6 and 0 <= out < 1e6):
                raise ValueError
            value = (
                log["input_tokens"] * inp + log["output_tokens"] * out
            ) / 1e6  # 백만 토큰당 요금 계산
            mode = "tokens_only"
        except ValueError:
            value, mode = 0.0, "rate_unavailable"
    log.update(
        estimated_cost_usd=value,
        cost_basis=mode if usage is not None else "usage_unavailable",
    )


def _request(client, stage, batch, attempt, debug_dir=None):
    """One paid Responses call. Workers do not touch SQLite or shared counters."""
    # [해석] 유료 Responses API 호출 1회. 워커 스레드는 SQLite나 공유 카운터에 접근하지 않는다.
    # - 응답 원문/블록 메타데이터/해시를 기록해 오류 원인을 추적할 수 있게 한다.
    # - response.output_text 의 암묵적 결합 대신 output[].content[] 블록을 분리 검증한다.
    # - JSON 외부 설명문, 코드 펜스, 다중 JSON, 깨진 래퍼를 감지하고 복구 가능한 경우만 선별 채택한다.
    # - 파싱·스키마 검증 실패 시 retryable_parse_error/transient 신호를 남겨 _dispatch() 가 재시도한다.
    start = time.monotonic()  # 시작 시각
    log = dict(  # 요청 로그 초기화
        **stage.identity(),
        endpoint=api.endpoint(client),  # 엔드포인트 식별자
        tier="default",
        batch_size=len(batch),  # 배치 크기
        retry=attempt,  # 재시도 횟수
        http_status=None,
        request_id=None,
        error=None,
        error_code=None,
        error_message=None,
        param=None,
        input_tokens=0,
        output_tokens=0,
        success_events=0,
        failed_events=len(batch),
        search_calls=0,
        # 응답 진단 필드
        response_status=None,
        incomplete_details=None,
        output_item_types=[],
        text_block_count=0,
        non_empty_block_count=0,
        refusal_count=0,
        used_output_text_fallback=False,
        raw_output_len=0,
        raw_output_sha256=None,
        parse_mode="none",
        recovered=False,
        last_search_output_index=None,
        intermediate_message_count=0,
        final_message_count=0,
        candidate_output_indices=[],
        final_candidate_output_index=None,
        adopted_output_index=None,
        excluded_output_items=[],
        external_text_detected=False,
        external_text_kind="none",
        json_object_count=0,
        schema_errors=[],
    )
    usage = None
    rows = None
    citations = set()
    extracted_blocks = []
    expected_ids = {
        i.data["event_id"]
        for i in batch
        if isinstance(getattr(i, "data", None), dict)
        and isinstance(i.data.get("event_id"), str)
    }
    allow_fence = _bool_env("LOCATION_ALLOW_FENCE_RECOVERY", True)
    allow_prose = _bool_env("LOCATION_ALLOW_PROSE_RECOVERY", True)
    allow_multiblock = _bool_env("LOCATION_ALLOW_MULTIBLOCK_RECOVERY", True)

    # Responses API 요청 본문 구성
    request = {
        "model": stage.model,
        "store": False,  # 저장 안 함
        "max_output_tokens": (
            4096 * len(batch) + 2048 if stage.web else 512 * len(batch) + 512
        ),  # 웹 단계는 더 많은 출력 토큰 허용
        "instructions": _PROMPTS[stage.number],  # 단계별 시스템 프롬프트
        "input": json.dumps(
            {"events": [i.data for i in batch]}, ensure_ascii=False
        ),  # 배치 입력
        "text": {
            "format": {
                "type": "json_schema",
                "name": f"location_stage_{stage.number}",
                "strict": True,  # 엄격 스키마
                "schema": _SCHEMAS[stage.number],
            }
        },
    }
    if stage.effort and stage.effort != "omit":
        request["reasoning"] = {
            "effort": stage.effort
        }  # 추론 노력 설정 ("omit"이면 생략)
    if stage.web:
        request["tools"] = [{"type": "web_search"}]
        if stage.provider == "xai":
            request["include"] = ["no_inline_citations"]

    capture = None
    try:
        capture = _save_stage3_request(debug_dir, stage, batch, attempt, request)
        if capture:
            log["debug_settings_path"] = capture["relative_settings_path"]
        response = client.responses.create(**request)  # API 호출
        actual_provider = _get(response, "geopulse_provider", None)
        if actual_provider:
            log["provider"] = actual_provider
            log["model"] = _get(
                response,
                "geopulse_model",
                log.get("model"),
            )
            fallback_reason = _get(response, "geopulse_fallback_reason", None)
            if fallback_reason:
                log["fallback_reason"] = fallback_reason
        if capture:
            response_path, response_id = _save_stage3_response(
                debug_dir,
                capture,
                response,
                stage,
                batch,
                attempt,
                _get(response, "_request_id", None),
            )
            log["raw_response_path"] = response_path
            log["response_id"] = response_id
        status = _get(response, "status", None)
        incomplete = _get(response, "incomplete_details", None)
        incomplete_reason = _get(incomplete, "reason", None) if incomplete else None
        log.update(
            http_status=200,
            request_id=api.safe(_get(response, "_request_id", None)),
            response_status=status
            if isinstance(status, str)
            else api.safe(str(status))
            if status is not None
            else None,
            incomplete_details=(
                api.safe(str(incomplete_reason or incomplete)) if incomplete else None
            ),
        )
        usage = _get(response, "usage", None)  # 토큰 사용량
        for field in ("input_tokens", "output_tokens"):
            log[field] = _get(usage, field, 0) or 0

        # 상태 실패/미완료/검색 미실행 이전에도 원문과 블록 메타데이터를 먼저 확보한다.
        extracted = _extract_text_blocks(response, terminal_after_search=stage.web)
        extracted_blocks = extracted["blocks"]
        segmentation = extracted["segmentation"]
        log.update(
            last_search_output_index=segmentation["last_search_output_index"],
            intermediate_message_count=segmentation["intermediate_message_count"],
            final_message_count=segmentation["final_message_count"],
            candidate_output_indices=segmentation["candidate_output_indices"],
            excluded_output_items=segmentation["excluded_output_items"],
        )
        combined = "\n---BLOCK---\n".join(b["text"] for b in extracted_blocks)
        log.update(
            output_item_types=extracted["output_types"],
            text_block_count=len(extracted_blocks),
            non_empty_block_count=len(extracted["non_empty"]),
            refusal_count=len(extracted["refusals"]),
            used_output_text_fallback=extracted["used_fallback"],
            raw_output_len=len(combined),
            raw_output_sha256=hashlib.sha256(combined.encode("utf-8")).hexdigest(),
        )

        # 웹 검색 호출 수는 미완료 응답에서도 디버깅용으로 기록하되, citations 는 검증 완료 후 반영
        found_citations = set()
        if stage.web:
            log["search_calls"], found_citations = _search_info(response)

        # 1) 거절 / 실패 / 미완료 응답 차단
        # 주의: 개별 이벤트의 model_refusal/content_filter 는 log["block"] 을 설정하지 않아
        # 다른 배치까지 회로 차단되지 않도록 한다.
        if extracted["refusals"]:
            raise _ResponseParseError(
                "model_refusal",
                " | ".join(extracted["refusals"]),
                transient=False,
                retryable=False,
            )
        if status == "failed":
            resp_err = _get(response, "error", None)
            err_code = str(_get(resp_err, "code") or "response_failed")
            err_msg = str(_get(resp_err, "message") or f"status=failed ({err_code})")
            transient = err_code in _RETRYABLE_STATUS_ERROR_CODES
            block = (
                "credentials_or_quota" if err_code in _AUTH_STATUS_ERROR_CODES else None
            )
            raise _ResponseParseError(
                err_code,
                err_msg,
                transient=transient,
                retryable=False,
                block=block,
            )
        if status != "completed":
            if incomplete_reason == "content_filter":
                raise _ResponseParseError(
                    "incomplete_content_filter",
                    "incomplete_details.reason=content_filter",
                    transient=False,
                    retryable=False,
                )
            if incomplete_reason == "max_output_tokens":
                raise _ResponseParseError(
                    "incomplete_max_output_tokens",
                    "incomplete_details.reason=max_output_tokens",
                    transient=True,
                    retryable=True,
                )
            raise _ResponseParseError(
                "incomplete_response",
                f"status={status}, reason={incomplete_reason}",
                transient=True,
                retryable=True,
            )

        # 2) 웹 검색 실행 여부 검증 (error_code/error_message 모두 _advance() 호환 값 유지)
        if stage.web:
            if not log["search_calls"]:
                raise _ResponseParseError(
                    "web_search_not_executed",
                    "web_search_not_executed",
                    transient=True,
                    retryable=True,
                )
            citations = found_citations

        if stage.web and segmentation["last_search_output_index"] is not None:
            candidates = segmentation["candidate_messages"]
            if len(candidates) != 1:
                if len(candidates) > 1:
                    log["excluded_output_items"].extend(
                        {
                            "output_index": index,
                            "reason": "ambiguous_multiple_final_messages",
                        }
                        for index, _ in candidates
                    )
                    code = "ambiguous_final_messages"
                    message = (
                        "multiple assistant messages follow the last web_search_call"
                    )
                else:
                    code = "no_final_message_after_search"
                    message = (
                        "no completed assistant message follows the last web_search_call"
                    )
                raise _ResponseParseError(
                    code, message, transient=True, retryable=True
                )
            log["final_candidate_output_index"] = candidates[0][0]

        non_empty = extracted["non_empty"]
        if not non_empty:
            raise _ResponseParseError(
                "empty_output",
                "no non-empty output_text blocks",
                transient=True,
                retryable=True,
            )

        schema = _SCHEMAS[stage.number]

        # 3) 단일 텍스트 블록 vs 다중 텍스트 블록 분리 처리 (단순 결합 금지)
        if len(non_empty) == 1:
            parsed, parse_diag = _parse_single_block(non_empty[0]["text"])
            log.update(
                parse_mode=parse_diag["parse_mode"],
                external_text_detected=parse_diag["external_text_detected"],
                external_text_kind=parse_diag["external_text_kind"],
                json_object_count=parse_diag["json_object_count"],
            )
            if parse_diag["prefix_preview"]:
                log["prefix_preview"] = parse_diag["prefix_preview"]
            if parse_diag["suffix_preview"]:
                log["suffix_preview"] = parse_diag["suffix_preview"]
            if parse_diag["error_context"]:
                log["error_context"] = parse_diag["error_context"]

            if parsed is None:
                raise _ResponseParseError(
                    parse_diag["error_code"] or "json_decode_error",
                    parse_diag["error_detail"] or "failed to parse JSON response",
                    transient=True,
                    retryable=True,
                )

            rows, val_diag, err = _validate_candidate(
                parsed,
                parse_diag,
                schema,
                expected_ids,
                allow_fence=allow_fence,
                allow_prose=allow_prose,
                require_exact_ids=stage.web,
            )
            if val_diag:
                log.update(val_diag)
            if err is not None:
                raise err
            log["recovered"] = parse_diag["parse_mode"] != "strict"
            log["adopted_output_index"] = _output_index_from_source(
                non_empty[0]["source"]
            )

        else:
            analyses = []
            json_candidates = []
            non_json_blocks = []
            for block in non_empty:
                parsed, parse_diag = _parse_single_block(block["text"])
                analyses.append(
                    {
                        "source": block["source"],
                        "len": len(block["text"]),
                        "parse_mode": parse_diag["parse_mode"],
                        "error_code": parse_diag["error_code"],
                        "json_object_count": parse_diag["json_object_count"],
                        "external_text_kind": parse_diag["external_text_kind"],
                    }
                )
                if parsed is not None:
                    json_candidates.append((block, parsed, parse_diag))
                else:
                    non_json_blocks.append((block, parse_diag))
            log["block_analyses"] = analyses

            if not allow_multiblock:
                raise _ResponseParseError(
                    "multiple_text_blocks",
                    f"received {len(non_empty)} non-empty text blocks; concatenation blocked",
                    transient=True,
                    retryable=True,
                )
            if len(json_candidates) != 1:
                if len(json_candidates) > 1:
                    log["excluded_output_items"].extend(
                        {
                            "output_index": _output_index_from_source(block["source"]),
                            "reason": "multiple_json_blocks_in_final_message",
                            "source": block["source"],
                        }
                        for block, _, _ in json_candidates
                    )
                raise _ResponseParseError(
                    "multiple_json_blocks"
                    if len(json_candidates) > 1
                    else "multiple_text_blocks",
                    f"found {len(json_candidates)} JSON blocks across {len(non_empty)} text blocks",
                    transient=True,
                    retryable=True,
                )

            # 나머지 블록이 전부 순수 안내문(JSON 잔해/중괄호 없음)이고 짧은 경우에만 선별 채택
            other_len = sum(len(b["text"].strip()) for b, _ in non_json_blocks)
            unsafe_other = [
                b["source"]
                for b, d in non_json_blocks
                if d["error_code"] != "non_json_text" or _has_json_fragment(b["text"])
            ]
            if unsafe_other:
                raise _ResponseParseError(
                    "multiple_text_blocks",
                    f"non-selected blocks contain JSON fragments or parse errors: {unsafe_other}",
                    transient=True,
                    retryable=True,
                )
            if other_len > _MAX_EXTERNAL_PROSE_LEN:
                raise _ResponseParseError(
                    "external_text_rejected",
                    f"combined non-JSON blocks too long ({other_len} chars)",
                    transient=True,
                    retryable=True,
                )

            selected_block, parsed, parse_diag = json_candidates[0]
            log.update(
                external_text_detected=True,
                external_text_kind=(
                    "multi_block_prose+" + parse_diag["external_text_kind"]
                    if parse_diag["external_text_detected"]
                    else "multi_block_prose"
                ),
                json_object_count=parse_diag["json_object_count"],
                selected_block_source=selected_block["source"],
                ignored_block_count=len(non_json_blocks),
            )
            if parse_diag["prefix_preview"]:
                log["prefix_preview"] = parse_diag["prefix_preview"]
            if parse_diag["suffix_preview"]:
                log["suffix_preview"] = parse_diag["suffix_preview"]

            # 다중 블록 선별은 항상 복구 경로로 취급한다.
            effective_diag = dict(parse_diag, parse_mode="selected_single_block")
            rows, val_diag, err = _validate_candidate(
                parsed,
                effective_diag,
                schema,
                expected_ids,
                allow_fence=allow_fence,
                allow_prose=allow_prose,
                require_exact_ids=stage.web,
            )
            if val_diag:
                log.update(val_diag)
            if err is not None:
                raise err
            log.update(parse_mode="selected_single_block", recovered=True)
            log["adopted_output_index"] = _output_index_from_source(
                selected_block["source"]
            )

        # 이상 징후(복구, 외부 설명문, 다중 블록, 폴백 사용)가 있었으면 원문 프리뷰 보존
        _attach_raw_previews(
            log,
            extracted_blocks,
            force=(
                log["recovered"]
                or log["external_text_detected"]
                or log["non_empty_block_count"] > 1
                or log["used_output_text_fallback"]
            ),
        )

    except _ResponseParseError as exc:
        rows = None
        citations = set()
        log.update(
            error="invalid_response",
            error_code=exc.code,
            error_message=api.safe(exc.message),
            retryable_parse_error=bool(exc.retryable),
        )
        if exc.transient:
            log["transient"] = True
        if exc.block:
            log["block"] = exc.block
        _attach_raw_previews(log, extracted_blocks, force=True)

    except (ValueError, TypeError, AttributeError) as exc:
        rows = None
        citations = set()
        log.update(
            error="invalid_response",
            error_code=type(exc).__name__,
            error_message=api.safe(str(exc)),
            transient=True,
            retryable_parse_error=True,
        )
        _attach_raw_previews(log, extracted_blocks, force=True)

    except Exception as exc:  # noqa: BLE001 — normalize SDK-specific failures here.
        # [해석] SDK별 예외를 여기서 정규화한다.
        rows = None
        citations = set()
        log.update(api.error_details(exc))  # 에러 상세 정보 기록
        status = log.get("http_status")
        # 자격증명/쿼터 문제 → 차단
        if log.get("error_code") == "insufficient_quota" or status in (401, 403):
            log["block"] = "credentials_or_quota"
        # 일시적 오류(타임아웃/레이트리밋/5xx/네트워크) → 재시도 가능 표시
        elif (
            status in (408, 429)
            or isinstance(status, int)
            and 500 <= status < 600
            or isinstance(exc, (api.APIConnectionError, TimeoutError, ConnectionError))
        ):
            log["transient"] = True
            headers = getattr(getattr(exc, "response", None), "headers", {}) or {}
            wait = headers.get("retry-after", "")
            if str(wait).isdigit():
                log["retry_after"] = min(
                    int(wait), 120
                )  # Retry-After 헤더 반영 (최대 120초)
        else:
            log["block"] = "bad_request" if status == 400 else "api_failure"

    _record_price(stage, log, usage)  # 비용 기록
    if log.get("provider") == "local_vllm":
        log.update(estimated_cost_usd=0.0, cost_basis="local_inference_no_provider_charge")
    log["duration_seconds"] = round(time.monotonic() - start, 3)  # 소요 시간
    return rows, log, citations


def _digest(stage, data, *, stage2_key=None):
    """특정 단계의 캐시 키(다이제스트)를 계산한다."""
    parts = [
        "geopulse-location-v3",
        VERSION,  # 프롬프트/스키마 버전
        stage.identity(),  # 단계 식별 정보
        _PROMPTS[stage.number],  # 단계 프롬프트
        _SCHEMAS[stage.number],  # 단계 스키마
        dict(data, event_id=""),  # 이벤트 데이터 (event_id 제외)
    ]
    if stage.web:
        # 웹 결과는 해당 입력을 승인한 2단계 설정에서만 재사용한다.
        parts.append(stage2_key)
    # 검증 생략 결과는 출처를 검증한 결과와 별도 키에 저장한다.
    if stage.skip_source_validation:
        parts.append("source_validation_skipped")
    return hashlib.sha256(
        json.dumps(parts, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def _stage_record(item, stage):
    """감사 로그의 location_stages 사전에서 해당 단계 레코드를 가져오거나 생성한다."""
    return item.audit.setdefault("location_stages", {}).setdefault(
        str(stage.number), stage.identity()
    )


def _apply(item, row, sources, geo, stage, origin):
    """단계 결과를 적용하고 감사 로그/통계를 갱신한다."""
    item.row = row
    state = _stage_record(item, stage)  # 이 단계의 상태 레코드
    state.update(
        status=origin,  # "success"/"cached"/"replayed"
        location_type=row["location_type"],
        confidence=row["confidence"],
        candidate=row["location_name"],
    )
    ok = apply_row(
        item,
        geo,
        sources=sources,
        source_validation_skipped=stage.skip_source_validation,
    )
    state["accepted"] = ok  # 수용 여부 기록
    if not ok:
        state["reason"] = item.audit.get("unresolved_reason")  # 실패 사유
    if stage.skip_source_validation:
        # 응답 처리 성공 여부(status), 후보 채택 여부(accepted)와 출처 검증을 구분한다.
        state.update(sources=sources, source_validation="skipped_by_config")
    elif sources:
        state["sources"] = sources
        state["source_validation"] = (
            "failed"
            if state.get("reason") == "unsupported_search_location"
            else "verified"
        )
    if ok:
        item.audit["resolved_stage"] = stage.number  # 해결된 단계 번호
        item.audit.pop("failure_reason", None)
        item.audit.pop("validation_error", None)
    return ok


def _reuse(item, geo, stages, previous):
    """Check all stage keys before spending anything, including previously verified
    web results. A preview cannot assert web verification; only our own DB can."""
    # [해석] 비용을 지출하기 전에 모든 단계 캐시 키를 확인한다 (이전에 검증된 웹 결과 포함).
    # 미리보기(preview)는 웹 검증을 주장할 수 없고, 우리 DB만이 이를 보장할 수 있다.
    token = item.data["event_id"]
    previous = previous or {}
    for stage in reversed(stages):  # 상위 단계(4→3→2)부터 역순 확인
        digest = _digest(stage, item.data, stage2_key=item.digest)
        hit = geo.db.execute(
            "SELECT payload FROM location_inference WHERE key=?", (digest,)
        ).fetchone()  # DB 캐시 조회
        origin = "cached"
        try:
            if hit:
                obj = json.loads(hit[0])
                if not isinstance(obj, dict) or obj.get("stage") != stage.number:
                    raise ValueError("wrong_cache_version")
                # 웹 단계 캐시는 24시간 이내만 유효
                if stage.web and not 0 <= time.time() - obj["checked_at"] <= 86400:
                    continue
                sources = obj["sources"]
                row = dict(obj["result"], event_id=token)
                stage3_required = obj.get("stage3_required")
            elif (
                # DB 에 없으면 이전 실행 결과(previous)에서 비웹 단계 재생 시도
                not stage.web
                and previous.get("inference_key") == digest
                and previous.get("resolved_stage") == stage.number
                and previous.get("llm_status") in ("cached", "success", "replayed")
            ):
                origin = "replayed"
                sources = []
                row = dict(previous["llm_fallback"], event_id=token)
                stage3_required = previous.get("stage3_required")
            else:
                continue
            if type(stage3_required) is not bool or (stage.web and not stage3_required):
                raise ValueError("invalid_cached_stage3_decision")
            if row.get("location_type") == "unknown":
                continue  # unknown 결과는 재사용하지 않음
            # 검증 생략 시 URL과 문구가 모두 빈 항목은 저장하지 않으므로 개수의
            # 상한만 확인한다. 검증 모드에서는 기존과 동일한 출처 수를 요구한다.
            if not isinstance(sources, list) or len(sources) > stage.number - 2:
                raise ValueError("wrong_source_count")
            # 캐시에서도 필드 타입은 항상 검사한다. 검증 생략 모드에서는
            # URL이 비었거나 두 인용문이 같아도 지오코딩과 역할 판정으로 넘긴다.
            if any(
                not isinstance(s, dict)
                or not isinstance(s["url"], str)
                or not isinstance(s["quote"], str)
                for s in sources
            ):
                raise ValueError("invalid_cached_evidence")
            if stage.skip_source_validation:
                checked = validate(row, token, None)
            else:
                expected_sources = (
                    0 if row.get("location_type") == "global" else stage.number - 2
                )
                if len(sources) != expected_sources:
                    raise ValueError("wrong_source_count")
                if any(
                    not _url(s["url"]) or _url(s["url"]) != s["url"] or not s["quote"]
                    for s in sources
                ):
                    raise ValueError("invalid_cached_evidence")
                if len(sources) == 2 and (
                    _publisher(sources[0]["url"]) == _publisher(sources[1]["url"])
                    or norm(sources[0]["quote"]) == norm(sources[1]["quote"])
                ):
                    raise ValueError("not_independent")
                checked = validate(
                    row, token, sources[0]["quote"] if sources else item.data
                )
        except (KeyError, IndexError, TypeError, ValueError):
            item.audit["invalid_cache"] = True  # 잘못된 캐시 표시
            continue
        if _apply(item, checked, sources, geo, stage, origin):
            item.audit.update(
                inference_key=digest,
                llm_status=origin,
                stage3_required=stage3_required,
            )
            geo.stats[
                "llm_cache_hits" if origin == "cached" else "llm_replayed_events"
            ] += 1  # 캐시/재생 통계 증가
            return True
        item.audit["location_stages"].pop(
            str(stage.number), None
        )  # 실패 시 단계 레코드 제거
        item.audit["cache_rejected"] = True
    return False


def _accept_batch(stage, batch, response, log, citations, geo, pages):
    """배치 응답을 이벤트별로 검증/적용하고, 실패한 이벤트 목록을 반환한다."""
    by_token = {}  # event_id→행 매핑 (중복은 None 으로 표시)
    for row in response or ():
        if isinstance(row, dict) and isinstance(row.get("event_id"), str):
            token = row["event_id"]
            by_token[token] = None if token in by_token else row  # 중복 감지
    invalid = []  # 실패한 이벤트 목록
    log["accepted_events"] = 0
    for item in batch:
        token = item.data["event_id"]
        state = _stage_record(item, stage)
        state.setdefault("calls", []).append(log["call"])  # 이 호출 번호 기록
        item.audit.setdefault("llm_calls", []).append(log["call"])
        try:
            if (
                response is None
            ):  # 응답 자체가 없으면 실패 (간결한 error_code 우선 사용)
                raise ValueError(
                    log.get("block")
                    or log.get("error_code")
                    or log.get("error_message")
                    or "api_failure"
                )
            if token not in by_token:
                raise ValueError("missing_result")  # 결과 누락
            if by_token[token] is None:
                raise ValueError("duplicate_result")  # 결과 중복
            row, search_decision, sources = _check(
                stage, item, by_token[token], citations, pages
            )  # 응답 검증
        except ValueError as exc:
            reason = api.safe(str(exc))
            state.update(status="failed", reason=reason)  # 실패 기록
            if response is not None:
                item.audit["validation_error"] = reason
                # 국가명·지명 검증에서 먼저 탈락해 _apply에 도달하지 못해도
                # 해당 사건에 유일하게 대응하는 응답의 출처는 분석용으로 남긴다.
                raw = by_token.get(token)
                if (
                    stage.skip_source_validation
                    and raw
                    and set(raw) == set(_CONTRACTS[stage.number])
                ):
                    state.update(
                        sources=_reported_sources(stage, raw),
                        source_validation="skipped_by_config",
                    )
            invalid.append(item)
            continue
        state.pop("reason", None)
        item.audit.pop("validation_error", None)
        if stage.web:
            state["searchable"] = search_decision
        else:
            item.audit["stage3_required"] = search_decision
        accepted = _apply(item, row, sources, geo, stage, "success")  # 결과 적용
        if accepted:
            log["accepted_events"] += 1
            digest = _digest(stage, item.data, stage2_key=item.digest)
            item.audit["inference_key"] = digest
            # 캐시 항목 구성 (단계/결과/출처/확인 시각)
            cached = {
                "stage": stage.number,
                "result": row,
                "sources": sources,
                "checked_at": time.time(),
                "stage3_required": item.audit["stage3_required"],
            }
            with geo.db:  # DB 트랜잭션으로 캐시 저장
                geo.db.execute(
                    "INSERT OR REPLACE INTO location_inference VALUES (?,?)",
                    (digest, json.dumps(cached, ensure_ascii=False)),
                )
    log.update(
        success_events=len(batch) - len(invalid), failed_events=len(invalid)
    )  # 성공/실패 수 갱신
    if invalid and not log["error"]:
        # 첫 실패 사유를 로그 에러로 기록
        log.update(
            error="invalid_response",
            error_message=_stage_record(invalid[0], stage)["reason"],
        )
    return invalid


def _dispatch(stage, items, geo, pages, calls, remaining, debug_dir=None):
    """Keep the first probe serial, enforce total/phase budgets before submitting,
    and apply all changes on the thread owning the geocoder's SQLite connection."""
    # [해석] 첫 프로브는 직렬로 실행하고, 제출 전에 전체/단계 예산을 강제하며,
    # 모든 변경은 지오코더의 SQLite 연결을 소유한 스레드(현재 스레드)에서 적용한다.
    allowance = min(remaining, stage.limit)  # 이 단계에서 허용된 호출 수
    if (
        stage.number == 3
        and config.LOCATION_STAGE4_GROK_SEARCH_ENABLED
        and _integer("LOCATION_VERIFY_LIMIT", remaining) > 0
    ):
        # Keep up to one fifth available for single-event verification.
        # [해석] 4단계(단일 이벤트 검증)를 위해 최대 1/5 예산을 남겨둔다.
        allowance = min(allowance, remaining - remaining // 5)
    if not items:
        return None
    for item in items:
        _stage_record(item, stage).update(
            status="skipped", reason="api_call_limit"
        )  # 기본 스킵 표시
    if not allowance:
        return None
    try:
        client = _client(stage)  # 클라이언트 생성
    except api.CLIENT_ERRORS as exc:
        # 클라이언트 구성 오류 시 모든 항목 실패 처리
        for item in items:
            _stage_record(item, stage).update(
                status="failed", reason="client_configuration_error"
            )
        print("[LOCATION LLM] " + json.dumps(api.error_details(exc)))
        return "client_configuration_error"
    attempts = _integer("LOCATION_LLM_RETRIES", 1, 0, 3)  # 재시도 상한
    # 배치 큐 초기화 (배치 단위, 시도 0)
    queue = deque(
        (items[i : i + stage.batch], 0) for i in range(0, len(items), stage.batch)
    )
    sent = failures = 0  # 전송 수/연속 실패 수
    blocked = None  # 차단 사유
    delay = 0  # 재시도 전 대기 시간
    try:
        with ThreadPoolExecutor(max_workers=stage.workers) as pool:
            while queue and sent < allowance and not blocked:
                if delay:
                    time.sleep(delay)  # 재시도 대기
                    delay = 0
                # 첫 요청 또는 실패 직후에는 1개만, 그 외에는 워커 수만큼 병렬 제출
                width = 1 if sent == 0 or failures else stage.workers
                jobs = []
                for _ in range(min(width, len(queue), allowance - sent)):
                    batch, attempt = queue.popleft()
                    jobs.append(
                        (
                            pool.submit(
                                _request,
                                client,
                                stage,
                                batch,
                                attempt,
                                debug_dir,
                            ),
                            batch,
                            attempt,
                        )
                    )
                    sent += 1
                for job, batch, attempt in jobs:
                    response, log, citations = job.result()  # 응답 수거
                    log["call"] = len(calls) + 1
                    calls.append(log)
                    missing = _accept_batch(
                        stage, batch, response, log, citations, geo, pages
                    )  # 배치 결과 적용
                    api.record_call(log, geo.stats)  # 통계 기록
                    if log.get("block"):
                        blocked = log["block"]  # 차단 사유 전파
                    if not missing:
                        failures = 0
                        continue
                    # A real search with an inaccessible source is not an API outage.
                    # [해석] 실제 검색은 했으나 출처에 접근 못 한 것은 API 장애가 아니다.
                    failures = failures + 1 if response is None else 0
                    if failures >= 3:
                        blocked = (
                            blocked or "repeated_request_error"
                        )  # 3회 연속 실패 시 회로 차단
                    if blocked or attempt >= attempts:
                        continue
                    if log.get("transient"):
                        # 일시적 오류: 지수 백오프(파싱 오류는 최소 1초) + Retry-After 반영 후 분할 재큐잉
                        base_delay = (
                            1 if log.get("retryable_parse_error") else 2**attempt
                        )
                        delay = max(delay, base_delay, log.get("retry_after", 0))
                        # web_search_not_executed 는 이벤트 단위, 그 외는 배치 절반 크기로 분할
                        split = (
                            1
                            if log.get("error_code") == "web_search_not_executed"
                            else max(1, (len(missing) + 1) // 2)
                        )
                        for offset in reversed(range(0, len(missing), split)):
                            queue.appendleft(
                                (missing[offset : offset + split], attempt + 1)
                            )
                    elif (
                        log["error"] == "invalid_response"
                        and log.get("retryable_parse_error") is not False
                        and (not stage.web or response is None)
                    ):
                        # 재시도 가능으로 남은 형식 오류는 이벤트 단위로 분할해 재시도
                        # (model_refusal/content_filter 등 retryable_parse_error=False 는 제외)
                        for item in reversed(missing):
                            queue.appendleft(([item], attempt + 1))
    finally:
        client.close()  # 클라이언트 정리
    if blocked:
        # 차단된 경우 아직 스킵 상태인 항목에 회로 차단 사유 기록
        for item in items:
            state = _stage_record(item, stage)
            if state["status"] == "skipped":
                state.update(reason="circuit_open", circuit_reason=blocked)
    return blocked


def _needs_location(event):
    """이 이벤트가 추가 위치 해석(LLM 폴백)이 필요한지 판단한다."""
    if event.get("location_status") == "GLOBAL":
        return False  # 이미 전역으로 확정
    venues = [p for p in event.get("map_locations", []) if p.get("is_map_venue")]
    # RESOLVED/MULTI_LOCATION 이고 모든 장소가 유효하며 신뢰도 0.7 이상이면 불필요
    return not (
        event.get("location_status") in ("RESOLVED", "MULTI_LOCATION")
        and venues
        and all(valid(p) and p.get("confidence", 0) >= 0.7 for p in venues)
    )


def _advance(item, stage):
    """이 항목이 다음 단계로 진행할 자격이 있는지 판단한다."""
    state = _stage_record(item, stage)
    if (
        state.get("accepted")  # 이미 수용됨
        or not _needs_location(item.event)  # 위치 해석 불필요
        or state["status"] == "skipped"  # 스킵됨
    ):
        return False
    if state["status"] == "failed":
        # A broken API request does not automatically authorize a paid lookup.
        # A genuine search with poor evidence may instead need a second publisher.
        # [해석] 깨진 API 요청이 자동으로 유료 조회를 허가하지는 않는다.
        # 다만 근거가 부족한 실제 검색은 두 번째 발행사 확인이 필요할 수 있다.
        return stage.web and state["reason"] in (
            "uncited_source",
            "unverified_source_quote",
            "unrelated_search_result",
            "invalid_search_quote",
            "missing_result",
            "duplicate_result",
            "inconsistent_place",
            "invalid_country",
            "web_search_not_executed",
        )
    if state.get("reason") == "geocoding_limit":
        return False  # 지오코딩 예산 소진 시 중단
    if stage.number == 2:
        return item.audit.get("stage3_required") is True
    if state.get("location_type") in ("unknown", "global"):
        return state.get("searchable", False)  # unknown/global 은 검색 가능할 때만 진행
    return True


def _priority(item):
    """예산이 빠듯할 때 구체적 단서가 있는 항목을 우선 정렬하는 키를 반환한다."""
    last = list(item.audit["location_stages"].values())[-1]
    # Rank concrete clues first when budgets are tight. Avoid excluding NER misses.
    # [해석] 예산이 빠듯하면 구체적 단서를 먼저 처리한다. NER 누락 항목은 배제하지 않는다.
    return (
        last.get("location_type", "unknown")
        in ("unknown", "global"),  # unknown/global 은 후순위
        not item.data["location_candidates"],  # 후보 없으면 후순위
        not item.data["article"].get("url"),  # URL 없으면 후순위
    )


def _finish(item, stats):
    """이벤트 처리 결과를 마무리하고 통계를 갱신한다."""
    audit = item.audit
    if audit.get("llm_status") in ("cached", "replayed"):
        stats["llm_success_events"] += 1  # 캐시/재생도 성공으로 카운트
        return
    entries = list(audit["location_stages"].values())
    last = entries[-1] if entries else {"status": "disabled", "reason": "llm_disabled"}
    status = last["status"]
    audit["llm_status"] = status
    stats[f"llm_{status}_events"] += 1  # 상태별 통계 증가
    if status != "success":
        audit["failure_reason"] = last["reason"]  # 실패 사유 기록
        audit["unresolved_reason"] = last["reason"]
    if last.get("circuit_reason"):
        audit["circuit_reason"] = last["circuit_reason"]  # 회로 차단 사유 기록


def run_fallback(
    events, audits, geo, previous=None, *, use_grok=True, debug_dir=None
):
    """Mutate the existing events/audits and return the request list expected by run()."""
    # [해석] 기존 events/audits 를 제자리에서 변경하고, run() 이 기대하는 요청 목록을 반환한다.
    mode = os.getenv("LOCATION_PIPELINE", "staged").strip().lower()  # 파이프라인 모드
    if mode == "legacy":
        return _legacy(
            events, audits, geo, previous, use_grok=use_grok
        )  # 레거시 모드 위임
    if mode != "staged":
        raise ValueError("LOCATION_PIPELINE must be staged or legacy")
    limit = _integer("LOCATION_LLM_LIMIT", 40)  # 전체 호출 상한
    stages = tuple(_stages(limit))  # 단계 설정 목록
    stats = geo.stats
    geo.db.execute(
        "CREATE TABLE IF NOT EXISTS location_inference (key TEXT PRIMARY KEY, payload TEXT)"
    )  # 캐시 테이블 준비
    pending = []  # 처리 대기 항목
    calls = []  # 요청 로그 목록
    for i, (event, audit) in enumerate(zip(events, audits, strict=True)):
        if not _needs_location(event):
            audit["llm_status"] = "not_required"  # 위치 해석 불필요
            continue
        stats["llm_fallback_targets"] += 1  # 폴백 대상 수 증가
        audit["location_stages"] = {}  # 단계 기록 초기화
        # 이전 실행에서 남은 관련 필드 정리
        for field in (
            "llm_status",
            "failure_reason",
            "inference_key",
            "resolved_stage",
            "validation_error",
            "llm_fallback",
            "llm_calls",
            "circuit_reason",
            "unresolved_reason",
            "stage3_required",
        ):
            audit.pop(field, None)
        data = payload(event, audit, str(i))  # LLM 입력 페이로드 생성
        item = Item(event, audit, data, _digest(stages[0], data))
        if not _reuse(item, geo, stages, (previous or {}).get(event["event_id"])):
            pending.append(item)  # 캐시 미스면 대기 목록에 추가
        else:
            _finish(item, stats)  # 캐시 히트면 마무리
    pages = _Pages()  # 페이지 캐시 생성
    active = pending  # 현재 활성 항목
    if use_grok and limit:
        for stage in stages:
            if not active:
                break
            if stage.limit == 0:
                break  # 단계 비활성화
            remaining = max(0, limit - stats["llm_api_calls"])  # 남은 전체 예산
            blocked = _dispatch(
                stage, active, geo, pages, calls, remaining, debug_dir
            )  # 단계 실행
            if blocked or stage.number == 4:
                break  # 차단 또는 마지막 단계면 중단
            # 다음 단계로 진행할 자격이 있는 항목을 우선순위로 정렬
            active = sorted(
                (item for item in active if _advance(item, stage)), key=_priority
            )
    for item in pending:
        _finish(item, stats)  # 남은 항목 마무리
    stats["final_unresolved_events"] = sum(
        e["location_status"] == "UNRESOLVED" for e in events
    )  # 최종 미해결 이벤트 수
    return calls


def _legacy(events, audits, geo, previous=None, *, use_grok=True):
    """레거시 파이프라인: 단일 Grok 전송(웹 검색 없음) 방식으로 폴백을 수행한다."""
    stats = geo.stats
    pending, calls = [], []
    geo.db.execute(
        "CREATE TABLE IF NOT EXISTS location_inference (key TEXT PRIMARY KEY, payload TEXT)"
    )  # 캐시 테이블 준비
    for i, (event, audit) in enumerate(zip(events, audits, strict=True)):
        venues = [p for p in event.get("map_locations", []) if p.get("is_map_venue")]
        # 전역 확정이거나, 이미 유효한 장소가 신뢰도 0.7 이상으로 확정된 경우 불필요
        if event["location_status"] == "GLOBAL" or (
            event["location_status"] in ("RESOLVED", "MULTI_LOCATION")
            and venues
            and all(p.get("confidence", 0) >= 0.7 for p in venues)
        ):
            audit["llm_status"] = "not_required"
            continue
        stats["llm_fallback_targets"] += 1
        data = payload(event, audit, str(i))  # 페이로드 생성
        # 레거시 캐시 키: 버전 + 추론 설정 + 페이로드
        content = json.dumps(
            [VERSION, api.inference_config(), dict(data, event_id="")],
            sort_keys=True,
            ensure_ascii=False,
        )
        digest = hashlib.sha256(content.encode()).hexdigest()
        audit["inference_key"] = digest
        item = Item(event, audit, data, digest)
        cached = geo.db.execute(
            "SELECT payload FROM location_inference WHERE key=?", (digest,)
        ).fetchone()  # DB 캐시 조회
        if cached:
            try:
                row = json.loads(cached[0])
                row["event_id"] = str(i)
                item.row = validate(row, str(i), data)  # 캐시 결과 검증
            except (TypeError, ValueError):
                audit["invalid_cache"] = True
            else:
                stats["llm_cache_hits"] += 1
                audit["llm_status"] = "cached"
        if previous and item.row is None:
            prior = previous.get(event["event_id"], {})
            if prior.get("validation_error"):
                audit["previous_validation_error"] = prior["validation_error"]
            # 이전 실행의 성공 결과를 재생할 수 있는지 확인
            if (
                prior.get("llm_status") in {"success", "cached", "replayed"}
                and prior.get("inference_key", digest) == digest
                and prior.get("initial_candidates") == audit["initial_candidates"]
                and isinstance(prior.get("llm_fallback"), dict)
            ):
                row = dict(prior["llm_fallback"], event_id=str(i))
                try:
                    item.row = validate(row, str(i), data)
                except ValueError as exc:
                    audit["previous_validation_error"] = str(exc)
                else:
                    stats["llm_replayed_events"] += 1
                    audit["llm_status"] = "replayed"
        pending.append(item)
    missing = [item for item in pending if item.row is None]  # 캐시/재생 실패 항목
    if use_grok:
        run_batches(missing, stats, validate, calls)  # 배치 실행 (레거시 API)
    else:
        for item in missing:
            item.audit["failure_reason"] = "llm_disabled"  # 비활성 처리
    for item in pending:
        audit = item.audit
        if item.row is None:
            reason = audit["failure_reason"]
            # 실패 사유를 상태로 매핑
            state = (
                "disabled"
                if reason == "llm_disabled"
                else "skipped"
                if reason in ("api_call_limit", "circuit_open")
                else "failed"
            )
            audit.update(llm_status=state, unresolved_reason=reason)
            stats[f"llm_{state}_events"] += 1
            continue
        stats["llm_success_events"] += 1
        audit.setdefault("llm_status", "success")
        if apply_row(item, geo) and audit["llm_status"] != "cached":
            # 새로 성공한 결과는 DB 캐시에 저장
            with geo.db:
                geo.db.execute(
                    "INSERT OR REPLACE INTO location_inference VALUES (?,?)",
                    (item.digest, json.dumps(item.row, ensure_ascii=False)),
                )
    stats["final_unresolved_events"] = sum(
        e["location_status"] == "UNRESOLVED" for e in events
    )  # 최종 미해결 이벤트 수
    return calls
