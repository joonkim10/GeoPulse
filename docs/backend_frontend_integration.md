# GeoPulse 백엔드 연동 가이드

관리자 콘솔은 `admin_server.py`의 동일 출처 HTTP API를 사용한다. 서버는 한 번에 하나의 `main.py` 프로세스를 시작한다. Python 수집기와 분석기가 JSON을 생성하며 관리자 서버는 허용 목록에 있는 파일만 제공한다. 이 문서의 ID와 숫자는 응답 구조를 설명하기 위한 예시다.

## 실제 실행 순서

| 단계 키 | 입력과 처리 | 출력 |
| --- | --- | --- |
| initialization | 모듈과 설정 초기화 | 실행 환경 |
| collection | 선택한 RSS와 선택적 Grok 웹 검색, URL 정규화, 출처 표기 통일, UUID 생성, 중복 URL 통합과 매체별 상한 적용 | news |
| filter | 기존 BGE 기본 모델로 제목과 도입부·본문 일부·주제의 임베딩을 결합한다. 관련 및 제외 대표 문장과 비교하고 문맥 가중치를 적용한다. | semantic_filtered_news, review_news, dropped_news |
| review | 관리자 결정을 우선한다. 선택적으로 미결 기사에 한해 LLM이 판정한다. | review_decisions |
| bodies | 통과 기사와 승인된 검토 기사에 한해 공개 본문 보강을 시도한다. | 클러스터 입력 기사 |
| clustering | MiniLM 임베딩, 어휘 검색, 기사 NER로 후보를 찾고 캐시와 기사 쌍 판정으로 군집을 만든다. | cluster_pair_audit, event_relationships, clustered_events |
| entities | 사건 요약과 기사에서 spaCy 추출 후 사전·문맥으로 정규화한다. | entities, entity_extraction_trace |
| relationships | 개체 및 기사 증거를 사용해 후보 관계를 검증한다. | verified_event_relationships, event_merge_review, event_relationship_verification_audit |
| reconciliation | 미병합 동일 사건 후보를 재검토한다. 병합하면 새 ID로 사건과 개체를 재생성하고 방향과 관계를 다시 계산한다. 바뀌지 않은 검증 결과는 재사용한다. | cluster_reconciliation_audit, 최신 사건과 관계 |
| locations | 최종 사건의 지명 역할과 동명 후보를 판별하고 지오코딩한다. | entity_enriched_events, location_extraction_audit |
| stocks | 최종 사건과 검증된 관계를 바탕으로 선택적 Grok 검색을 실행한다. [관련주 연동 가이드](stock_extraction_integration.md)를 참조한다. | event_stock_relations, stock_extraction_audit |
| integrity | 기사 소속, UUID, 사건과 관계, 수량, 증거, 좌표, 종목과 스키마를 대조한다. | integrity |
| publication | 16개 산출물의 SHA-256과 통계를 기록하고 해시를 재검사한 뒤 결과 디렉터리를 교체한다. | run_manifest 및 최종 JSON |

관계 검증의 SAME_EVENT 결과가 병합 검토의 입력이므로 최초 검증이 병합에 앞선다. 기사 쌍 감사 및 병합 이력에는 당시 ID가 남는다. 현재 사건을 표시할 때는 반드시 최종 사건 배열과 검증된 관계를 사용한다.

## HTTP API

기본 경로는 `/api/admin`이다. 조회는 본문 없는 GET이다. POST는 `Content-Type: application/json`과 서버 Host에 일치하는 Origin이 필요하다.

| 메서드 | 경로 | 응답 요약 |
| --- | --- | --- |
| GET | /feeds | feeds 배열의 id, publisher, category |
| POST | /runs | 202와 run. 이미 실행 중이면 409 |
| GET | /state | run, metrics, metrics_scope, updated_at, pipeline, last_success |
| GET | /logs?limit=200 | lines, log_path. 최대 500행 |
| GET | /review | total, counts, items |
| POST | /review | article_id, decision, saved, review |
| GET | /relationships?limit=50 | 기사 단위 후보 relationships, relationship_count, conflict_count, verification_level, event_level_verified, verification_note, available. 최대 200개 |
| GET | /files | run, files. 각 항목에 id, filename, available, viewable, downloadable, size_bytes, modified_at, download_url 등이 있다. |
| GET | /files/{id}/view | id, filename, label, content. content가 파싱된 JSON이다. |
| GET | /files/{id}/download | 원본 파일 |
| GET | /files/download.zip | 허용된 결과와 다운로드용 manifest.json |
| GET | /log-files | 로그 파일 목록 |
| GET | /log-files/{id}/download | 민감값을 가린 로그 |
| GET | /log-files/download.zip | 로그 묶음 |
| GET | /code | 허용된 소스 목록 |
| GET | /code/{id} | file 객체 |
| GET | /code/download.zip | 소스 묶음 |

### 실행 요청과 응답

`POST /api/admin/runs` 요청에는 피드 목록에서 선택한 중복 없는 ID가 필요하다.

```json
{"confirmed":true,"feed_ids":["BBC:world"],"use_grok":false}
```

```json
{"run":{"id":"a12bc34de567","status":"starting","selected_feed_count":1,"use_grok":false}}
```

`use_grok=false`는 Grok 검색만 끈다. 기사 쌍 및 사건 검증 API는 별도로 동작한다.

### 상태와 진행률

`GET /api/admin/state`의 실행 중 응답 일부는 다음과 같다.

```json
{
  "run":{"id":"a12bc34de567","status":"running","use_grok":false},
  "metrics_scope":"current_run_live",
  "pipeline":{"schema_version":1,"run_id":"a12bc34de567","status":"running","current_stage":"filter","stages":{"filter":{"input_count":320}}},
  "last_success":null
}
```

- 기존 run.status는 starting, running, completed, failed 등을 사용한다. pipeline은 단계별 상태 파일이며 시작 직후 이전 값이 보일 수 있다. 관리자 실행 ID와 일치할 때만 진행 정보로 표시한다. CLI 실행에서는 관리자 run과 별도로 pipeline.run_id를 확인한다.
- 진행률 백분율은 제공하지 않는다. current_stage 및 stages의 완료된 단계 목록을 표시한다. 완료된 단계는 input_count, output_count, duration_seconds를 가진다. 입력과 출력의 단위는 단계에 따라 피드, 기사, 사건, 파일이다. 초기화는 0이다.
- last_success는 마지막 게시본의 run_manifest다. 최초 마이그레이션 전에는 null일 수 있다. 실행 실패 시 최근 실패 정보와 이전 정상 결과를 분리한다. 기존 metrics는 기사 쌍 중심이고 실행 중 일부 값은 로그 기반이다.
- pipeline.failure는 실패 예외 유형이다. 해당 run_id와 단계로 로그를 찾는다. DEBUG는 진행률 등 상세 정보, INFO는 정상 진행, WARNING은 복구 가능한 문제, ERROR는 단계 실패, CRITICAL은 치명적인 중단이다. 강제 종료로 진행 정보 갱신이 끊긴 경우 관리자 프로세스 상태를 함께 확인한다.
- 미리보기 한도는 2 MiB다. 404는 파일 미생성, 409는 실행 중 제한, 413은 크기 초과, 422는 JSON 또는 해시 오류일 수 있다. files 목록의 플래그를 확인하고 필요한 경우 허용된 원본 다운로드를 사용한다.

### 수동 검토

`POST /api/admin/review` 요청과 응답 일부는 다음과 같다.

```json
{"article_id":"article-uuid","decision":"reject","reason":"지역 행사 안내"}
```

```json
{"article_id":"article-uuid","decision":"reject","saved":{"decision":"reject","reason":"지역 행사 안내","source":"manual"}}
```

approve와 reject는 `data/review_approvals.json`에 저장한다. pending은 해당 수동 결정을 해제한다. 저장된 결과는 다음 검토 선별 시점에 반영된다. 이미 게시된 사건 파일을 수정하지 않는다. article_id는 UUID 우선이며 이전 자료는 URL을 쓸 수 있다.

GET /review는 수동 상태를 제공한다. 실제 실행 결과는 review_decisions의 decisions에서 approved, rejected, pending_review 및 decision_source, decision_reason, llm_assessment를 확인한다. 자동 검토 결과에는 id, decision, category, secondary_category, importance, reason이 들어간다. 자동 평가가 없으면 null이다. 미응답·중복·잘못된 응답은 자동 승인하지 않는다. 필터 상태 passed, review, dropped와 최종 검토 결정을 독립적으로 표시한다.

## JSON 연동 계약

파일 ID는 위 표의 파일명에서 확장자를 뺀 값이다. 예를 들어 `GET /api/admin/files/run_manifest/view`의 응답에서 content를 읽는다.

- 사건 배열은 event_id, title, summary, category, articles, article_count, sources, source_count, related_event_ids를 유지한다. 원본 기사 참조는 articles[].uuid다.
- event_relationships는 기사 쌍을 합친 후보이며 미검증이다. 표시할 연결은 verified_event_relationships.relationships에서 event_level_verified가 true인 행만 사용한다. event_a_id, event_b_id는 최종 사건 ID다. direction은 A_TO_B, B_TO_A, SYMMETRIC, UNKNOWN 중 하나다. UNKNOWN에 화살표를 추정하지 않는다. related_event_ids는 양쪽에서 탐색하기 위한 인접 목록이다. evidence는 article_id와 quote의 배열이다.
- event_relationship_verification_audit.comparisons의 before, after, status, errors로 거부·보류·실패를 구분한다. after가 null일 수 있다. SAME_EVENT는 event_merge_review로 분리된다. cluster_reconciliation_audit의 event_id_map, comparisons[].applied, pending, relationship_rechecks를 함께 확인한다. 병합 전 ID는 event_id_map으로 최종 ID에 대응한다.
- entity_enriched_events[].entities의 name, label, aliases, mentions, article_ids와 salience를 사용한다. core는 제목·요약에 등장하거나 다수 기사에서 확인된 개체, mention은 기타 언급이다. entity_extraction_trace는 surface, original_label, name, label, final_name, reason, article_id와 가능한 경우 offset을 보존한다. 요약에 기초한 항목은 article_id가 null이다. 제외된 항목은 최종 이름이 null일 수 있다.
- 위치 버전 2는 location_status, primary_location, map_locations를 사용한다. 기본 지도는 is_map_venue가 true인 유효 좌표만 사용한다. GLOBAL과 UNRESOLVED에는 핀을 만들지 않는다. MULTI_LOCATION은 대표값이 null이다. PARTIALLY_RESOLVED는 일부 누락 안내를 표시한다. 역할, 위경도 순서, 출처 표기, 감사 데이터는 [위치 연동 가이드](frontend_location_integration.md)를 따른다.
- 외부 기사, 모델 근거, 로그는 모두 일반 텍스트로 렌더링한다.

## 비용, 저장 및 검증

`data/raw/run_manifest.json`의 schema_version은 1이다. run_id, started_at, finished_at, duration_seconds, status, stages, counts, relationships, providers, api_calls, cache_hit_rates, warnings, errors, integrity, sha256을 제공한다. counts에는 collected, duplicates, filter, review, events, entities가 있다. relationships는 최종 검증 통계다. stages.reconciliation.statistics와 rechecks에서 병합 및 재검증을 확인한다. stages.locations.statistics는 위치 및 지오코딩 통계다.

providers의 openai, xai, geonames 항목에서 api_calls와 estimated_cost_usd를 확인한다. 토큰 사용량은 제공되는 경우 input_tokens와 output_tokens다. null은 추정 불가를 뜻한다. OpenAI 비용은 프로젝트 단가 기준이며 실제 청구서와 다를 수 있다. 상위 집계와 단계 통계를 다시 합산하지 않는다. cache_hit_rates의 article_pairs와 geocoding은 0~1이며 분모가 없으면 null이다. 수집 및 공개 본문 HTTP 요청은 모델·지오코딩 호출 합계에서 제외한다.

단계 상태는 `data/logs/pipeline_status.json`, 실행별 기록은 `data/logs/runs/`에 있다. 동시 실행은 데이터 루트별 파일 잠금으로 제한한다. Linux의 동일 파일시스템 디렉터리 교환으로 정상 게시본을 교체한다. 실패 시 기존 raw가 유지된다. 별도 도구로 raw의 일부만 재생성하면 게시본 해시와 달라진다. 독립 실험은 다른 경로에 저장한다. ZIP의 manifest.json은 다운로드 목록이며 실행 통계는 run_manifest.json에 있다.

## 실행과 평가

```sh
python -m unittest discover -s test
OMP_NUM_THREADS=2 python test/replay_pipeline.py
HF_HOME="$PWD/.cache/huggingface" HF_HUB_OFFLINE=1 python -m preprocessing.evaluate_filter
```

재생은 로컬 모델, 저장 기사, 기사 쌍 캐시 복사본을 사용한다. 신규 유료 요청, RSS·본문 재수집 및 실제 결과 게시를 생략한다. 평가 자료는 `test/fixtures/classification.json`이다. 사람이 검토한 기사만 label_source를 human으로 바꾸고 relevant와 category를 확정한다. automatic은 임시 라벨이다. 평가 양성은 passed이며 review는 음성에 포함한다. confusion_matrix의 행은 실제, 열은 예측이고 순서는 음성·양성이다. category_matrix는 실제 카테고리별 예측 분포다.

실제 운영 실행 및 별도 외부 API 검증에는 비용이 발생할 수 있다.

```sh
python main.py
python main.py --feed-id BBC:world --no-grok
GEOPULSE_LIVE_TEST=1 python -m unittest discover -s test -p integration_event_relationship_verifier.py
python -m unittest discover -s test -p integration_locations.py
```

OpenAI는 OPENAI_API_KEY, Grok은 XAI_API_KEY, GeoNames는 GEONAMES_USERNAME을 사용한다. GEOPULSE_REVIEW_LLM_TRIAGE=1은 자동 검토를 켠다. 기본 최대 24건, 3회다. GEOPULSE_NER_LLM_LIMIT 및 LOCATION_LLM_LIMIT는 기본 0이다. GEOPULSE_MAX_API_CALLS는 기사 비교와 검증 단계별 제한이다. 모든 공급자에 대한 통합 과금 상한으로 해석하지 않는다. GEOPULSE_DEBUG=1이면 상세 로그를 기록한다.

## Replit Agent 작업 목록

1. 기존 상태 조회에 실행 ID, 현재 단계, 소요 시간, 마지막 정상 결과와 실패 배너를 연결한다.
2. 수동 승인과 자동 판정을 분리하고 카테고리, 중요도, 근거와 미결 사유를 표시한다.
3. 검증된 사건 그래프와 미검증 후보 및 병합 이력을 분리한다.
4. 핵심 개체, 원본 교정 기록, 위치 역할과 출처를 사건 상세에 연결한다.
5. 제공자별 비용과 캐시 통계, 무결성 결과, 로그 수준 필터를 연결한다. 이전 파일에 새 필드가 없으면 기존 표시를 유지한다.
