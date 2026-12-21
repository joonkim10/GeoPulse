"""GeoPulse location fallback. Drop in after the local resolver (stage 1).

LOCATION_PIPELINE=staged (default) or legacy (original Grok transport, no search).
2: OPENAI_API_KEY, LOCATION_GPT_MODEL (project default gpt-6-luna),
   LOCATION_GPT_EFFORT=none (use omit for models without reasoning controls).
3/4: XAI_API_KEY, grok-4.7 medium with web search. Stage 4 is always a singleton.
LOCATION_LLM_LIMIT=40 covers all requests including retries. 0 and use_grok=False
mean cache-only for this module, including no GPT or publisher HTTP requests.
LOCATION_GPT_BATCH_SIZE=8, LOCATION_SEARCH_BATCH_SIZE=3, LOCATION_LLM_RETRIES=1.
LOCATION_{GPT,SEARCH,VERIFY}_{LIMIT,WORKERS,TIMEOUT} tune individual stages.
LOCATION_WEB_PAGE_LIMIT=40 caps direct article checks separately.
Stage and source details live in events[].location_stages and requests[], not
the legacy top-level provider field written by location_resolution.run().
"""

"""
# [해석] 이 모듈은 로컬 위치 해석기(1단계) 이후에 실행되는 LLM 기반 위치 폴백(fallback) 모듈이다.
# - LOCATION_PIPELINE 환경변수로 "staged"(기본, 다단계) 또는 "legacy"(기존 Grok 단일 전송) 모드를 선택한다.
# - 2단계: OpenAI GPT (기본 gpt-6-luna). 3/4단계: xAI grok-4.7 + 웹 검색. 4단계는 항상 이벤트 1건 단위(singleton).
# - LOCATION_LLM_LIMIT 은 재시도를 포함한 전체 요청 상한. 0 또는 use_grok=False면 캐시 전용(외부 HTTP 요청 없음).
# - 각 단계별 배치 크기/워커/타임아웃, 웹 페이지 직접 확인 상한 등으로 세부 조정 가능.
# - 단계/출처 정보는 기존 최상위 provider 필드가 아니라 events[].location_stages 와 requests[] 에 기록된다.
"""


import hashlib  # 해시 계산용 (프롬프트/스키마 버전, 캐시 키 생성)
import json  # JSON 직렬화/역직렬화
import os  # 환경변수 읽기
import re  # 정규식 기반 문자열 검사
import time  # 시간 측정/대기
from collections import deque  # 배치 큐 관리용 양방향 큐
from concurrent.futures import ThreadPoolExecutor  # 병렬 API 호출용 스레드 풀
from dataclasses import dataclass  # Stage 설정을 불변 데이터클래스로 정의
from urllib.parse import urlsplit  # URL 파싱/검증

from analysis import location_api as api  # 기존 location_api 모듈 (프롬프트, 스키마, 비용/에러 유틸 등)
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
        "other_articles": [excerpt(a, 1500) for a in articles if a is not article][:4],  # 나머지 기사 최대 4건
        "entities": [  # 엔티티 목록 (최대 40개)
            {"name": ent["name"], "label": ent["label"]}
            for ent in event.get("entities", [])[:40]
        ],
        "location_candidates": audit.get("initial_candidates", []),  # 1단계에서 뽑은 위치 후보
        "published_at": str(event.get("first_published_at") or "")[:40],  # 최초 발행 시각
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
        "verified_venues": [p["name"] for p in audit.get("accepted", [])],  # 이미 검증된 장소명 목록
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
    row = dict(row, country_code=cc, country=countries()[cc]["name"])  # 국가명을 표준명으로 교체
    if kind == "country":
        # country 타입이면 location_name 이 국가명 표기 중 하나여야 함
        if norm(row["location_name"]) not in labels:
            raise ValueError("inconsistent_place")
        row["location_name"] = row["country"]
    elif not row[kind].strip() or key(row[kind]) != key(row["location_name"]):
        # 그 외 타입이면 해당 레벨 필드와 location_name 이 일치해야 함
        raise ValueError("inconsistent_place")
    quote = row["evidence"].strip()  # 근거 문구
    # 근거 문구가 원문 텍스트 어딘가에 실제로 존재해야 함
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
    country_explicit = any(mentions(n, quote) for n in country_names(cc))  # 국가명이 문구에 명시됐는지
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
    from analysis.location_resolution import DATELINE, HISTORICAL  # 데이트라인/역사적 언급 패턴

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


def apply_row(item, geo, *, sources=()):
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
    # 웹 검색 출처가 있으면, 그 문구가 실제로 해당 장소를 가리키는지 확인
    if sources and not _matches_place(place, row, sources, geo):
        audit["unresolved_reason"] = "unsupported_search_location"
        return False
    # 역할 검증 실패 시, 두 출처로 보강된 장소가 아니면 거부
    if not supported_role(item, place) and not _corroborated_venue(
        item, place, sources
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
        # 웹 검색 출처 정보를 위치/결정 로그에 기록
        locs[existing]["evidence_urls"] = [s["url"] for s in sources]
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
        role_reason="verified model evidence",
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
_GPT_PROMPT = PROMPT.strip() + "\n\n" + _read_prompt("location_gpt.txt")  # 2단계 프롬프트
_WEB_PROMPT = _read_prompt("location_search.txt")  # 3단계 프롬프트
_VERIFY_PROMPT = _WEB_PROMPT + "\n\n" + _read_prompt("location_verify.txt")  # 4단계 프롬프트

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
_GPT_FIELDS = {**RESULT["properties"], "searchable": {"type": "boolean"}}  # 2단계: 검색 가능 여부 포함
_WEB_FIELDS = {**_GPT_FIELDS, "source_url": {"type": "string"}}  # 3단계: 출처 URL 포함
_VERIFY_FIELDS = {
    **_WEB_FIELDS,
    "second_url": {"type": "string"},  # 4단계: 두 번째 출처 URL
    "second_evidence": {"type": "string"},  # 두 번째 출처 근거 문구
}
_PROMPTS = {2: _GPT_PROMPT, 3: _WEB_PROMPT, 4: _VERIFY_PROMPT}  # 단계별 프롬프트
_CONTRACTS = {2: _GPT_FIELDS, 3: _WEB_FIELDS, 4: _VERIFY_FIELDS}  # 단계별 필드 계약
_SCHEMAS = {  # 단계별 JSON 스키마 (results 배열 형태)
    n: api.record(results={"type": "array", "items": api.record(**fields)})
    for n, fields in _CONTRACTS.items()
}


def _integer(name, default, low=0, high=100000):
    """환경변수에서 정수를 읽어 [low, high] 범위로 클램프한다. 실패 시 default."""
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        value = default
    return max(low, min(value, high))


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

    def identity(self):
        """이 단계의 식별 메타데이터 사전을 반환 (로그/캐시 키용)."""
        return {
            "stage": self.number,
            "provider": self.provider,
            "model": self.model,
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
        prefix = "LOCATION_" + name + "_"  # 환경변수 접두사
        model = (
            (os.getenv("LOCATION_GPT_MODEL", "").strip() or "gpt-6-luna")
            if n == 2
            else "grok-4.7"
        )  # 2단계는 GPT 모델, 3/4단계는 grok
        effort = (
            os.getenv("LOCATION_GPT_EFFORT", "none").strip() if n == 2 else "medium"
        )  # 추론 노력 설정
        yield Stage(
            n,
            "openai" if n == 2 else "xai",  # 제공자
            model,
            effort,
            _integer(prefix + "BATCH_SIZE", size, 1, {2: 20, 3: 5, 4: 1}[n]),  # 배치 크기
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
    if