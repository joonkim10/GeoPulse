# GeoPulse 사건 위치 연동 가이드

## 관리자 API

기존 관리자 파일 API에 `location_extraction_audit`를 추가했다. 모든 요청은 같은 관리자 세션에서 본문 없이 GET으로 보낸다. 조회 대상은 `data/raw/` 아래의 마지막 저장 결과다.

| 요청 | 응답 |
| --- | --- |
| `GET /api/admin/files` | `{run, files}`. 각 파일의 `id`, `available`, `viewable`, `downloadable`, `download_url`을 먼저 확인한다. |
| `GET /api/admin/files/entity_enriched_events/view` | `{id, filename, label, content}`에서 `content`는 사건 배열이다. |
| `GET /api/admin/files/location_extraction_audit/view` | 같은 응답에서 `content`는 `{schema_version: 1, statistics, events}`다. |
| `GET /api/admin/files/{id}/download` | 두 ID 모두 원본 JSON을 첨부 파일로 반환한다. |

실행 중 409이면 종료 후 갱신한다. 404는 파일 미생성, 413은 크기 초과, 422는 불완전한 JSON이다. 미리보기 한도 2 MiB를 넘으면 허용된 다운로드 경로로 원본을 읽는다. 이전 데이터와 감사 기록은 사건 ID가 일치할 때만 연결한다.

## 사건과 지도 데이터

최상위 배열, `event_id`, `related_event_ids`, `entities`, `articles[].uuid`는 유지된다. `location_schema_version`이 2이면 다음 규칙을 적용한다. 버전이 없으면 기존 지명 목록만 제공하고 좌표 표시를 건너뛴다.

| location_status | 처리 |
| --- | --- |
| RESOLVED | `primary_location` 한 곳을 표시한다. |
| PARTIALLY_RESOLVED | 확정된 한 곳을 표시하고 추가 발생지 미확정 안내를 붙인다. |
| MULTI_LOCATION | 대표값은 null이다. `map_locations` 중 `is_map_venue === true`인 모든 지점을 같은 사건으로 묶는다. 미확정 후보가 함께 있을 수 있다. |
| GLOBAL | 대표값은 null이다. 세계 범위 목록에 포함하고 핀은 생략한다. |
| UNRESOLVED | 대표값은 null이다. 분석 가능한 발생 좌표가 없어 목록에서만 보여 준다. |

`primary_location`은 선정된 `map_locations` 원소와 같은 구조다. 두 필드의 좌표를 중복으로 그리지 않는다. 지명은 정규화 및 중복 병합되므로 배열 순번으로 사건을 연결하지 않는다.

| 필드 | 의미 |
| --- | --- |
| name, original_name | 표준 지명과 정규화 전 후보명 |
| label, reliability, mentions, article_count | 기존 NER 정보. 규칙으로 복원한 후보의 mentions는 최소 1회로 기록한다. |
| country, country_code, admin_region | 국가명, ISO 3166-1 alpha-2, 행정구역명 또는 GeoNames admin1 코드. 미상은 null이다. |
| latitude, longitude | 십진도 단위 위도와 경도. 숫자이면서 각각 [-90, 90], [-180, 180]인지 확인한다. 0은 유효하다. null을 0으로 변환하지 않는다. GeoJSON은 [경도, 위도] 순서다. |
| precision | country, region, city, district, exact, unknown. 국가와 지역 좌표는 대표점이다. exact는 특정 시설 등 지리 자료의 위치를 뜻하며 현장 GPS 측정값을 보장하지 않는다. |
| location_role | EVENT_LOCATION은 발생지, ACTOR_LOCATION은 행위자 소속, AFFECTED_LOCATION은 영향권, CONTEXT_LOCATION은 배경, UNKNOWN은 미판정이다. |
| is_map_venue | 기본 핀 표시 여부. 같은 국가의 더 구체적인 장소가 있으면 국가 대표점은 제외한다. |
| confidence | 0~1 내부 판단 점수다. 확률이나 정확도 백분율로 표시하지 않는다. |
| geocoding_source | countryinfo, us_census_2020, geonames_local, geonames 또는 UNRESOLVED. 캐시 적중 시 원출처를 유지한다. |
| evidence_article_ids | 근거 기사 UUID 배열. 사건 제목만 근거인 경우 비어 있을 수 있다. |

## 감사 및 통계

`statistics`의 `input_events`, `location_candidates`, `resolved_events`, `partially_resolved_events`, `multi_location_events`, `global_events`, `unresolved_events`, `ambiguous_locations`, `geocoding_cache_hits`, `geocoding_api_calls`, `llm_api_calls`, `input_tokens`, `output_tokens`, `estimated_cost_usd`, `duration_seconds`는 위치 단계 단독 집계다. 비용은 기존 클러스터 모듈의 토큰 단가 기반 추정치다.

`events[]`를 `event_id`로 연결한다. `ner_candidates`는 원본 NER 지명, `initial_candidates`는 중복 제거와 보완을 마친 후보, `accepted`는 채택한 발생지, `excluded`는 기본 핀에서 제외한 후보와 사유다. `decisions[]`에는 역할 근거, 원문 일부, 기사 ID, 동명 후보, 선택 근거, 출처, `cache_hit`, 시도 순서별 `attempts` 및 생략 시 `skipped`가 있다. 선택적 모델 오류는 사건의 `llm_error`에 남는다. 원문은 신뢰할 수 없는 텍스트로 처리하고 HTML로 삽입하지 않는다.

## 실행과 마이그레이션

의존성 설치 후 기본 파이프라인은 최종 병합 뒤 위치를 판정한다. 독립 NER 실행도 출력 파일 옆에 감사 JSON을 저장한다. 기존 파일을 보존한 채 NER 이후만 재실행하려면 아래 명령을 사용한다.

```sh
python -m analysis.location_resolution --output-dir data/location_preview
```

입력 기본값은 `data/raw/entity_enriched_events.json`이며 `--input`으로 바꿀 수 있다. 관리자 API에 적용하려면 원본을 백업한 뒤 출력 경로를 `data/raw`로 지정한다. 미리보기 디렉터리는 관리자 API에 노출되지 않는다. 기존 클러스터 파일은 변경하지 않는다.

- 영구 캐시는 `data/cache/geocoding.sqlite3`에 저장한다. 정규화한 이름, 국가 제한, 제공자와 버전을 구분하며 후보 목록을 재사용한다. 배포 환경에서는 영속 볼륨이 필요하다.
- 외부 조회는 `GEONAMES_USERNAME`이 있을 때만 활성화한다. `LOCATION_GEOCODING_LIMIT` 기본값은 실행당 10회다. 5초 타임아웃, 일시 오류 시 최대 1회 재시도, 호출 간 최소 1초를 적용한다. 같은 캐시를 쓰는 작업에 시간당 1,000 및 일당 10,000 요청 상한을 적용한다. 다른 서버와 계정을 공유할 때는 한도를 나눠 설정한다.
- `LOCATION_LLM_LIMIT` 기본값은 0이다. 양수로 설정하고 OpenAI 키를 제공하면 발생지가 불명확한 일부 사건의 제목, 요약, 지명과 발췌문을 전송한다. 역할만 반영한다.
- 단위 테스트는 `python -m unittest discover -s test`로 실행한다. 실제 GeoNames 검증은 키 설정 후 `python -m unittest discover -s test -p integration_locations.py`로 별도 실행한다.

## Replit Agent 작업 목록

1. 관리자 파일 목록에서 두 파일의 가용성을 확인하고 기존 사건 상세에 역할, 정밀도, 근거 기사 링크를 추가한다.
2. 기본 지도에는 채택된 발생지만 표시한다. 소속·영향·배경은 별도 선택 레이어로 분리하고 미판정은 목록에 남긴다.
3. 복수 위치를 사건 하나로 집계한다. 상태별 건수, 캐시와 호출 통계, 감사 상세를 연결한다.
4. 지도 및 재배포 데이터에 [GeoNames](https://www.geonames.org/export/) 출처와 CC BY 표시를 제공한다. 로컬 도시는 [geonamescache](https://pypi.org/project/geonamescache/), 국가는 [countryinfo](https://pypi.org/project/countryinfo/), 미국 주는 [미국 인구조사국 2020년 인구 중심점](https://www2.census.gov/geo/docs/reference/cenpop2020/CenPop2020_Mean_ST.txt)을 사용한다. 주 좌표는 원본의 주명과 위경도를 발췌했다.
