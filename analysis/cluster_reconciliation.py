"""Conservative, bounded reconciliation after initial event verification."""

# ── 표준 라이브러리 임포트 ──────────────────────────────────────────────
import os  # 환경변수 읽기용
import time  # 실행 시간 측정용
from collections import Counter, defaultdict  # 카운터/기본값 딕셔너리

# ── 분석/파이프라인 모듈 임포트 ────────────────────────────
from analysis import entity_extractor  # 엔티티 추출기 (병합 후 재추출)
from analysis import event_relationship_verifier as verifier  # 관계 검증기
from pipeline.run_context import RunContext  # 실행 컨텍스트
from preprocessing import event_cluster as ec  # 이벤트 클러스터링 유틸

# 재조정 결정으로 허용되는 값들
DECISIONS = ("MERGE", "KEEP_SEPARATE", "UNCERTAIN")

# LLM 응답 스키마 정의 (재조정 결과 레코드 구조)
RESULT = verifier.record(
    event_a_id=verifier.STRING,  # 이벤트 A ID
    event_b_id=verifier.STRING,  # 이벤트 B ID
    decision={"type": "string", "enum": list(DECISIONS)},  # 결정값
    reason=verifier.STRING,  # 결정 사유
    evidence={  # 근거 기사/인용 목록
        "type": "array",
        "items": verifier.record(article_id=verifier.STRING, quote=verifier.STRING),
    },
)


def valid(row, pair):
    """재조정 결과 레코드가 스키마와 쌍 정보에 부합하는지 검증한다."""
    return (
        # dict 타입이어야 함
        isinstance(row, dict)
        # 키 집합이 스키마의 properties 키와 정확히 일치해야 함
        and row.keys() == RESULT["properties"].keys()
        # 이벤트 ID 쌍이 입력 쌍과 일치해야 함
        and verifier.ids(row) == (pair["A"]["event_id"], pair["B"]["event_id"])
        # 결정값이 허용 집합에 속해야 함
        and row["decision"] in DECISIONS
        # 사유는 비어있지 않은 문자열이어야 함
        and isinstance(row["reason"], str)
        and bool(row["reason"].strip())
        # 증거 유효성 검사 (MERGE 결정은 모든 증거 필수)
        and verifier.valid_evidence(
            row["evidence"], pair, require_all=row["decision"] == "MERGE"
        )
    )


# LLM에 전달할 PairTask 정의 (프롬프트 + 응답 스키마 + 검증기)
TASK = verifier.PairTask(
    "cluster_reconciliation",  # 태스크 이름
    (ec.BASE_DIR / "prompts/cluster_reconciliation.txt").read_text(
        encoding="utf8"
    ),  # 프롬프트
    verifier.record(results={"type": "array", "items": RESULT}),  # 응답 스키마
    valid,  # 검증 함수
)


def _key(row, mapping):
    """행의 이벤트 ID 쌍을 현재 매핑 기준으로 정규화된 정렬 튜플 키로 변환한다."""
    # 원래 이벤트 ID 쌍 추출
    a, b = verifier.ids(row)
    # 현재 매핑으로 최신 이벤트 ID로 변환
    a, b = mapping.get(a), mapping.get(b)
    # 둘 다 존재하고 서로 다르면 정렬된 튜플 반환
    if a and b and a != b:
        return tuple(sorted((a, b)))
    # 그렇지 않으면 None (자기 참조 또는 매핑 불가)
    return None


def group_candidates(comparisons, reviews, mapping):
    """Retain all cross-cluster counterevidence, including non-SAME judgments."""
    grouped = defaultdict(list)  # 키별 비교 판단 목록
    selected = set()  # 재조정 후보로 선택된 키 집합
    for row in comparisons:
        key = _key(
            row, mapping
        )  # 이 주석을 보셨다면 당신은 운이 정말 좋으시네요. 곧 좋은 일이 일어날것 같아요.
        # 매핑 불가/자기 참조는 건너뜀
        if key is None:
            continue
        # 비교 판단에서 관련 필드만 추출해 그룹에 추가
        grouped[key].append(
            {
                k: row.get(k)
                for k in (
                    "event_a_id",
                    "event_b_id",
                    "article_a_id",
                    "article_b_id",
                    "article_a",
                    "article_b",
                    "relation",
                    "relationship_type",
                    "direction",
                    "reason",
                    "similarity",
                    "source",
                )
            }
        )
        # SAME_EVENT 판단이 있으면 후보로 선택
        if row["relation"] == "SAME_EVENT":
            selected.add(key)
    by_pair = defaultdict(list)  # 키별 병합 리뷰 목록
    for review in reviews:
        key = _key(review, mapping)
        # SAME_EVENT 리뷰면 후보로 선택하고 리뷰 목록에 추가
        if key and review["relationship_type"] == "SAME_EVENT":
            selected.add(key)
            by_pair[key].append(review)
    result = {}
    # 선택된 키를 정렬 순서로 순회
    for key in sorted(selected):
        judgments = grouped[key]
        # 사전 판단의 관계 유형 집합
        prior_relations = {j["relation"] for j in judgments}
        # 병합 리뷰가 있으면 SAME_EVENT 추가
        if by_pair[key]:
            prior_relations.add("SAME_EVENT")
        # 결과 구성: 기사 판단, 병합 리뷰, 충돌 정보
        result[key] = {
            "article_judgments": judgments,
            "merge_reviews": by_pair[key],
            # 관계 유형이 2개 이상이면 충돌로 기록
            "conflicts": sorted(prior_relations) if len(prior_relations) > 1 else [],
        }
    return result


def _merge(state, left, right):
    """두 클러스터(기사 인덱스 목록)를 병합해 새 이벤트를 생성한다."""
    # 두 인덱스 목록을 합쳐 정렬
    indices = sorted(left + right)
    # 클러스터링 유틸로 새 이벤트 생성
    event = ec.build_event(
        indices, state.articles, state.embeddings, state.similarities, state.dates
    )
    if not getattr(state, "features_available", True):
        event["cohesion"] = None
    # 대표 제목을 제목과 동일하게 설정
    event["representative_title"] = event["title"]
    # 엔티티 추출 후 첫 번째 결과 반환
    return entity_extractor.extract_entities([event])[0]


def _reverify(events, state, mapping, ctx, **options):
    """Rebuild directions and conflicts from original judgments under their new owners."""
    name = "event_relationship_verification_audit.json"
    # 이전 검증 감사 리포트 로드
    previous = ctx.read_report(name)
    # 매핑 후에도 변경되지 않은 이벤트 쌍의 이전 결과 보관
    unchanged = {
        verifier.ids(entry["before"]): entry
        for entry in previous["comparisons"]
        # 양쪽 이벤트 ID가 자기 자신으로 매핑된 경우만 (변경 없음)
        if all(mapping[eid] == eid for eid in verifier.ids(entry["before"]))
    }
    # 현재 이벤트 집합 기준으로 관계 후보 재계산
    candidates = state.relationships(events, mapping)
    # 관계 검증 재실행 (변경 없는 쌍은 이전 결과 재사용)
    verifier.verify(events, ctx, candidates=candidates, unchanged=unchanged, **options)
    # 현재 통계 로드
    current = ctx.read_report(name)["statistics"]
    # 재검증 요약 반환
    return {
        "previous_statistics": previous["statistics"],
        "statistics": current,
        # 영향받은 후보 수 = 전체 후보 - 변경 없는 수
        "affected": len(candidates) - current["unchanged"],
    }


def _update_cluster_audit(ctx, audit, mapping, events):
    """Article comparisons remain historical, but their ownership is always current."""
    # 비교 항목의 이벤트 소유권을 현재 매핑으로 갱신
    for row in audit["comparisons"]:
        for field in ("event_a_id", "event_b_id"):
            row[field] = mapping[row[field]]
    stats = audit["statistics"]
    # 관계 검증 감사 리포트의 비교 항목 로드
    checks = ctx.read_report("event_relationship_verification_audit.json")[
        "comparisons"
    ]
    # RELATED_EVENT로 검증된 항목의 원래(before) 정보 추출
    verified = [
        item["before"]
        for item in checks
        if item["after"] and item["after"]["relation"] == "RELATED_EVENT"
    ]
    # 통계 갱신 (초기값 보존 + 최종값 반영)
    stats.update(
        initial_output_events=stats["output_events"],  # 초기 이벤트 수
        initial_event_relationship_count=stats.get(
            "event_relationship_count", 0
        ),  # 초기 관계 수
        initial_event_relationship_conflict_count=stats.get(
            "event_relationship_conflict_count", 0
        ),  # 초기 충돌 수
        output_events=len(events),  # 최종 이벤트 수
        merged_articles=stats["input_articles"] - len(events),  # 병합된 기사 수
        event_relationship_count=len(verified),  # 최종 관계 수
        event_relationship_conflict_count=sum(
            bool(row.get("conflicts")) for row in verified
        ),  # 최종 충돌 수
    )
    # 갱신된 감사 리포트 저장
    ctx.write_json("cluster_pair_audit.json", audit)


def reconcile(
    events,
    state,
    ctx: RunContext,
    *,
    max_rounds=None,
    api=None,
    workers=3,
    size=4,
    retries=ec.MAX_RETRIES,
    verification_enabled=None,
    budget=None,
    cluster_audit=None,
):
    """Only disjoint merges may share a round's results."""
    # 클러스터 감사 리포트 로드 (없으면 컨텍스트에서 읽음)
    cluster_audit = cluster_audit or ctx.read_report("cluster_pair_audit.json")
    # 호출 예산 설정 (없으면 클러스터링 통계 기반으로 초기화)
    budget = budget or verifier.CallBudget.after_clustering(cluster_audit["statistics"])
    # 실행 시간 측정 시작
    start = time.monotonic()
    # 최대 라운드 수 설정 (환경변수 또는 기본 3)
    if max_rounds is None:
        max_rounds = int(os.getenv("GEOPULSE_RECONCILIATION_MAX_ROUNDS", "3"))
    # 음수 라운드 수는 허용하지 않음
    if max_rounds < 0:
        raise ValueError("Reconciliation round limit cannot be negative")
    # 현재 살아있는 이벤트 매핑 (event_id → 이벤트)
    live = {event["event_id"]: event for event in events}
    # 이벤트 수 불일치(누락/중복 ID) 검사
    if len(live) != len(events) or not all(live):
        raise ValueError("Missing or duplicate event ID")
    # 이벤트 ID 매핑 초기화 (자기 자신으로 매핑)
    mapping = {key: key for key in live}
    # 초기 클러스터 비교 항목
    comparisons = cluster_audit["comparisons"]
    # 병합 리뷰 리포트 로드
    reviews = ctx.read_report("event_merge_review.json")["relationships"]
    # 재조정 후보 그룹 구성
    groups = group_candidates(comparisons, reviews, mapping)
    members = defaultdict(list)  # 이벤트 ID → 기사 인덱스 목록 매핑
    # 후보가 있고 라운드가 허용되면 구성원 매핑 구축
    if groups and max_rounds:
        for index, owner in state.article_to_event.items():
            members[owner].append(index)
        # 구성원 집합이 살아있는 이벤트와 일치하고 각 이벤트의 기사 수와 일치해야 함
        if set(members) != set(live) or any(
            len(members[key]) != len(event["articles"]) for key, event in live.items()
        ):
            raise ValueError("Cluster membership mismatch")
    # 통계 카운터 초기화
    stats = Counter(
        input_events=len(events),  # 입력 이벤트 수
        candidates=len(groups),  # 재조정 후보 수
        rounds=0,  # 수행된 라운드 수
        merges=0,  # 병합 수
        # SAME_EVENT 기사 쌍 수 (매핑 가능한 것만)
        same_event_article_pairs=sum(
            r["relation"] == "SAME_EVENT" and _key(r, mapping) is not None
            for r in comparisons
        ),
    )
    history, rechecks, seen = [], [], set()  # 이력, 재검증 결과, 처리된 키 집합
    # LLM 응답 캐시 SQLite 경로
    cache = ctx.cache_dir / "event_verification.sqlite3"
    print("\n===== CLUSTER RECONCILIATION =====")
    print(f"[CANDIDATES] {len(groups)}")
    # 라운드 0이면 재조정 건너뜀
    if not max_rounds:
        print("[RECONCILIATION SKIP] GEOPULSE_RECONCILIATION_MAX_ROUNDS=0")
    # 라운드별 반복 수행
    for number in range(1, max_rounds + 1):
        # 후보가 없으면 중단
        if not groups:
            break
        stats["rounds"] = number
        entries, pairs = {}, {}  # 이번 라운드 결과 항목, LLM 입력 쌍
        for key, prior in groups.items():
            a, b = key
            # 이번 라운드 항목 초기화
            entry = entries[key] = {
                "round": number,
                "source_cluster_ids": [a, b],  # 병합 전 클러스터 ID
                "conflicts": prior["conflicts"],  # 사전 충돌 정보
                "after": None,  # LLM 판정 결과 (초기 None)
                "status": "failed",  # 상태 (초기 failed)
                "errors": [],  # 오류 목록
                "applied": False,  # 실제 병합 적용 여부
            }
            # 시간 호환성 검사: 두 클러스터 기사 간 시간 범위가 겹쳐야 함
            if not all(
                ec.time_compatible(state.dates[i], state.dates[j], state.max_hours)
                for i in members[a]
                for j in members[b]
            ):
                entry.update(status="blocked", reason="incompatible_or_missing_time")
                continue
            # LLM 입력 쌍 구성 (컨텍스트 + 사전 판단)
            pairs[key] = {
                "A": verifier.context(live[a]),
                "B": verifier.context(live[b]),
                "prior": prior,
            }
        # LLM 기반 평가 수행 (재시도/예산/워커 설정 포함)
        verifier.evaluate(
            TASK,
            pairs,
            entries,
            stats,
            cache,
            api=api,
            workers=workers,
            size=size,
            retries=retries,
            budget=budget,
        )
        # 이번 라운드 이력을 전체 이력에 추가
        history.extend(entries.values())
        # 처리된 키 집합에 추가
        seen.update(entries)
        merged = 0  # 이번 라운드 병합 수
        for (a, b), entry in entries.items():
            row = entry["after"]
            # LLM 판정이 없으면 상태 카운트 후 계속
            if row is None:
                stats[entry["status"]] += 1
                continue
            # 결정별 카운트 증가 (소문자 키)
            stats[row["decision"].lower()] += 1
            # 이미 병합되어 사라진 이벤트에 대한 결과는 무효화
            if a not in live or b not in live:
                # A result about a former subset must never authorize the next merge.
                entry["superseded"] = True
                continue
            # MERGE가 아니면 병합하지 않음
            if row["decision"] != "MERGE":
                continue
            # 실제 병합 수행
            event = _merge(state, members[a], members[b])
            new = event["event_id"]
            # 새 이벤트 ID가 이미 매핑에 있으면 충돌 오류
            if new in mapping:
                raise ValueError("Merged event ID collision")
            # 구성원 병합 및 갱신
            members[new] = sorted(members.pop(a) + members.pop(b))
            # 살아있는 이벤트 집합에서 a, b 제거 후 new 추가
            del live[a], live[b]
            live[new] = event
            # 매핑 갱신 (a, b를 참조하던 모든 이전 ID를 new로 리다이렉트)
            mapping = {
                old: new if target in (a, b) else target
                for old, target in mapping.items()
            }
            mapping[new] = new
            # 병합 적용 표시 및 카운트 증가
            entry["applied"] = True
            merged += 1
            stats["merges"] += 1
        print(f"[ROUND {number}] pairs={len(entries)} merged={merged}")
        # 이번 라운드에서 병합이 없으면 다음 라운드 중단
        if not merged:
            groups = {}
            break

        # 이벤트 목록을 기사 수 내림차순, ID 오름차순으로 정렬
        events = sorted(
            live.values(), key=lambda e: (-e["article_count"], e["event_id"])
        )
        # 병합 후 관계 재검증 수행
        rechecks.append(
            _reverify(
                events,
                state,
                mapping,
                ctx,
                api=api,
                workers=workers,
                size=size,
                retries=retries,
                enabled=verification_enabled,
                budget=budget,
            )
        )
        # A verdict about a former subset cannot authorize another merge.
        # 병합 리뷰 리포트에서 새로 추가된 리뷰를 수집
        for row in ctx.read_report("event_merge_review.json")["relationships"]:
            if row not in reviews:
                reviews.append(row)
        # 다음 라운드 후보 재구성 (이미 처리된 키 제외)
        groups = {
            key: prior
            for key, prior in group_candidates(comparisons, reviews, mapping).items()
            if key not in seen
        }

    # 클러스터 감사 리포트 갱신
    _update_cluster_audit(ctx, cluster_audit, mapping, events)
    # 이력 항목에 최종 이벤트 ID와 after 결과 요약 반영
    # Keep the historical source IDs only as keys into the explicit lineage map.
    for entry in history:
        # 원래 클러스터 ID들을 현재 매핑으로 변환해 최종 이벤트 ID 집합 구성
        entry["final_event_ids"] = sorted(
            {mapping[key] for key in entry["source_cluster_ids"]}
        )
        # after 결과는 decision/reason/evidence만 남김
        if entry["after"]:
            entry["after"] = {
                key: entry["after"][key] for key in ("decision", "reason", "evidence")
            }
    # 최종 통계 갱신
    stats.update(
        output_events=len(events), pending=len(groups), comparisons=len(history)
    )
    # 예상 비용 및 소요 시간 계산
    stats["estimated_cost_usd"] = verifier.estimated_cost(stats)
    stats["duration_seconds"] = round(time.monotonic() - start, 3)
    # 누락 가능성이 있는 통계 키 기본값 설정
    for name in (
        "keep_separate",
        "uncertain",
        "failed",
        "blocked",
        "cache_hits",
        "api_calls",
        "retry_calls",
        "input_tokens",
        "output_tokens",
    ):
        stats.setdefault(name, 0)
    # 최종 요약 출력
    print(
        f"[RECONCILIATION] merges={stats['merges']} final={len(events)} "
        f"failed={stats['failed']} pending={len(groups)} cached={stats['cache_hits']} "
        f"calls={stats['api_calls']} rechecked={sum(r['affected'] for r in rechecks)}"
    )
    # 재조정 감사 리포트 저장
    ctx.write_json(
        "cluster_reconciliation_audit.json",
        {
            "schema_version": 1,
            "run_id": ctx.run_id,
            "model": ec.LLM_MODEL,
            "tier": ec.SERVICE_TIER,
            "prompt_version": TASK.version,
            "max_rounds": max_rounds,
            "statistics": stats,
            "event_id_map": mapping,  # 이벤트 ID 계보 매핑
            "comparisons": history,  # 전체 비교 이력
            "relationship_rechecks": rechecks,  # 관계 재검증 이력
            # 미처리 후보 목록
            "pending": [{"event_a_id": a, "event_b_id": b} for a, b in groups],
        },
    )
    # 최종 이벤트 목록 반환
    return events
