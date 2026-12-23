# GeoPulse 사건 위치 판정

## 처리 순서

1. GLiNER `EmergentMethods/gliner_medium_news-v2.1`이 사건과 기사 텍스트에서 위치 후보를 추출한다. 이후 기존 후보·별칭 및 로컬 지명 자료와 함께 처리하며, 재처리 때 이전 좌표와 추론으로 추가한 지점은 입력 근거에서 제외한다.
2. SQLite 캐시와 로컬 GeoNames, countryinfo, 미국 인구조사국 주별 중심점 자료에서 후보를 조회한다. 외부 GeoNames 조회는 계정과 요청 예산이 있을 때만 사용한다.
3. 사건의 발생지와 국내 법률·제도·경제 지표의 적용 관할을 `EVENT_LOCATION`으로 판정한다. 발언자·조직 소속은 `ACTOR_LOCATION`, 영향 지역은 `AFFECTED_LOCATION`, 비교·과거 사건·발신지·가정은 `CONTEXT_LOCATION`으로 구분한다. 특정 장소를 지정할 근거가 없는 전역 사건은 `GLOBAL`로 둔다.
4. GLiNER와 로컬 검증으로 위치를 확정하지 못한 사건만 외부 LLM 단계로 전달한다. 확정된 복수 발생지와 전역 사건은 제외한다. 입력·제공자·모델·추론 설정·서비스 등급·프롬프트·스키마가 같은 캐시를 먼저 확인한다.
5. 사건 ID, 필드, 국가명과 코드, 신뢰도를 검사한다. 근거 문구와 지오코딩 후보가 뒷받침하는 도시, 행정구역, 국가 순으로 선택한다. 국가 코드만으로 동명 도시를 확정하지 않는다. 이전 응답을 사용해도 위치 역할과 지오코딩을 다시 검증한다.
6. `location_schema_version=2`를 유지한다. `map_locations`에서 `is_map_venue=true`인 항목만 지도에 표시한다. 나머지 후보는 좌표를 비운다. 국가 좌표에는 `coordinate_is_approximate=true`를 붙인다. 발생지가 한 곳이면 `primary_location`을 채우며 여러 곳이면 `MULTI_LOCATION`으로 표시하고 대표 위치를 비운다. 기존 확정 지점과 미확인 발생지가 함께 있으면 `PARTIALLY_RESOLVED`로 기록한다.

## 2단계 판정과 3단계 웹 검색

2단계의 Luna는 사건별로 위치 후보와 `stage3_required`를 반환한다. 기사만으로 발생 장소나 관할을 확정하기 어렵고 같은 사건의 추가 보도로 확인할 수 있을 때 `true`로 표시한다. 3단계는 `true`로 판정된 미해결 사건만 검색하며, 위치 검증과 지오코딩을 통과하면 좌표를 기록한다. 사건별 판정은 `location_extraction_audit.json`의 `events[].stage3_required`에 남는다. 웹 검색 캐시도 동일한 2단계 판정 설정과 승인 기록이 있는 경우에 재사용한다.

## 4단계 Grok 검색

`config.py`의 `LOCATION_STAGE4_GROK_SEARCH_ENABLED` 기본값은 `False`다. 위치 추출은 3단계 OpenAI 웹 검색까지 진행하며 4단계 캐시를 조회하거나 Grok용 호출 예산을 따로 남기지 않는다. `True`로 바꾸면 미해결 사건에 대해 4단계를 다시 사용한다.

## 웹 검색 출처 검증

`config.py`의 `LOCATION_SEARCH_SOURCE_VALIDATION_ENABLED`는 3단계 OpenAI와 4단계 Grok의 웹 검색 결과에만 적용한다. 두 모드 모두 실제 웹 검색 실행 여부를 확인하며, 2단계의 입력 기사 원문 대조는 그대로 유지한다.

- 기본값 `False`에서는 기사 페이지를 내려받지 않고 모델이 반환한 URL과 인용문을 감사 기록에 남긴다. 근거 문구는 지오코딩과 실제 발생 장소 판정에 계속 사용한다. 검증하지 않은 인용문 두 개로 행위자나 영향 지역을 발생 장소로 바꿀 수 없다.
- `True`에서는 검색 제공자의 인용 목록과 기사 원문을 대조한다. 4단계에서는 두 출처의 독립성과 동일 장소 여부도 확인한다. 설정별로 웹 검색 캐시를 구분한다.

실행 로그와 `location_extraction_audit.json`의 `search_source_validation_enabled`에서 설정을 확인할 수 있다. 사건별 `location_stages`의 `sources`에 URL과 인용문을 보관하며, 검증을 생략한 후보는 채택 여부와 관계없이 `source_validation`에 `skipped_by_config`를 기록한다.

## 국가명과 지역 검증

국가 코드를 확인한 뒤 해당 코드에 등록된 국가명과 별칭만 GeoNames 표준명으로 통일한다. 예를 들어 `PS`와 함께 온 `Palestine`과 `State of Palestine`은 `Palestinian Territory`로 처리한다. 도시명으로도 쓰이는 `Palestine`은 미국 텍사스주의 동명 도시와 함께 조회한다. 도시를 선택하려면 원문에 구분 근거가 필요하다.

서안지구와 가자지구의 상위 국가 코드는 [GeoNames 행정구역 목록](https://download.geonames.org/export/dump/admin1CodesASCII.txt)의 `PS.WE`와 `PS.GZ`를 따른다. 원문에서 발생 지역을 확인했지만 지역 좌표가 없으면 국가 단위 근사 좌표를 사용한다. 원조 대상이나 발언자 등으로만 언급된 곳은 제외한다.

개별 복구에서는 도시·행정구역·국가에 국가명과 유효한 2자리 코드를 요구한다. 여러 국가에 걸친 해역이나 권역만 확인된 경우에는 `unknown`과 빈 위치 필드를 반환하도록 한다. 이때 사건은 `UNRESOLVED`로 남는다. 재시도 후에도 국가 코드가 없거나 국가명이 코드와 다르면 `invalid_country`로 실패한다.

## 요청과 비용

`analysis.location_api.get_client()`는 `XAI_API_KEY`로 xAI 전용 클라이언트를 생성한다. 배치 판정, 개별 복구, 단일 사건 역할 검토가 모두 `https://api.x.ai/v1/responses`로 전송된다. OpenAI 호환 SDK를 사용하며 키가 없을 때는 `client_configuration_error`를 남긴다. 클러스터링과 사건 관계 검증은 기존 OpenAI 설정을 유지한다. 뉴스·관련주 검색에 사용하는 `GEOPULSE_GROK_MODEL`은 위치 모델에 영향을 주지 않는다.

2단계 기본 모델은 `gpt-6-luna`, 3단계 기본 모델은 `gpt-6.1-terra`이며 두 단계 모두 OpenAI Responses API를 사용한다. 3단계는 추론 강도 `medium`과 웹 검색을 사용한다. 4단계는 xAI `grok-4.7`/`medium`으로 웹 검색 결과를 교차 검증한다. `gpt-6.1-terra`와 Responses API 웹 검색은 [OpenAI 모델 문서](https://developers.openai.com/api/docs/models/gpt-6.1-terra)와 [웹 검색 문서](https://developers.openai.com/api/docs/guides/tools-web-search)를 따른다. 요청은 `store=false`, `text.format.type=json_schema`, `strict=true`를 사용한다. 출력 한도 설정은 `max(1024, 384 × 배치 크기)`다. 로컬에서 단일 후보로 확인된 지명의 유형과 국가명·코드를 참고 자료로 제공하며 좌표는 모델에 맡기지 않는다. 개별 복구에서는 모델이 원문 문장 번호를 선택하고 서버가 인용문을 복원한다.

비용은 응답의 `usage.cost_in_usd_ticks`를 달러로 환산해 합산한다. 해당 값이 없을 때만 [공식 요금표](https://docs.grok.com/developers/pricing)를 기준으로 입력, 캐시된 입력, 출력 토큰 비용을 추정한다. `--no-grok` 또는 관리자 화면의 Grok 끄기를 선택하면 이 실행에서 Grok을 호출하지 않는다. 위치 모듈은 로컬 판정과 기존 캐시를 계속 사용한다.

| 환경변수 | 기본값 | 역할 |
| --- | --- | --- |
| `OPENAI_API_KEY` | 미설정 | 위치 2·3단계 OpenAI 요청에 필요하다. |
| `XAI_API_KEY` | 미설정 | xAI 인증 키. 새 요청에 필요하다. |
| `LOCATION_SEARCH_MODEL` | `gpt-6.1-terra` | 위치 3단계 OpenAI 모델 |
| `LOCATION_SEARCH_EFFORT` | `medium` | 위치 3단계 추론 강도 |
| `LOCATION_GPT_MODEL` | `gpt-6-luna` | 위치 2단계 OpenAI 모델 |
| `LOCATION_GPT_EFFORT` | `none` | 위치 2단계 추론 강도 |
| `LOCATION_GROK_MODEL` | `grok-4.7` | 기존 위치 API/레거시 모드에서 쓰는 xAI 모델. 기본 staged 파이프라인의 3단계에는 적용되지 않는다. |
| `LOCATION_LLM_LIMIT` | 40 | 실행당 추가 호출 한도. 재시도와 개별 복구를 포함한다. 0이면 새 요청을 보내지 않는다. |
| `LOCATION_LLM_BATCH_SIZE` | 5 | 한 요청의 사건 수. 1~20 |
| `LOCATION_LLM_WORKERS` | 2 | 첫 배치를 확인한 뒤 사용하는 최대 동시 호출 수. 1~4 |
| `LOCATION_LLM_RETRIES` | 1 | 최초 요청 뒤의 추가 시도 한도. 0~3 |
| `LOCATION_GLINER_THRESHOLD` | 0.5 | GLiNER 위치 후보 신뢰도 기준. 0~1 |
| `LOCATION_GLINER_BATCH_SIZE` | 8 | 로컬 GLiNER 추론 배치 크기. 1~32 |
| `LOCATION_GLINER_MAX_CHUNKS` | 12 | 사건당 GLiNER 입력 텍스트 청크 상한. 1~64 |
| `GEONAMES_USERNAME` | 미설정 | 설정한 경우에만 외부 GeoNames 조회 활성화 |
| `LOCATION_GEOCODING_LIMIT` | 10 | 외부 GeoNames 호출 한도 |

400, 인증·권한 오류, 사용량 소진 등 영구 오류는 이후 전송을 차단한다. 429와 5xx, 일시적 연결 오류는 제한된 지수 백오프를 사용한다. 연속 실패 중 같은 유형이 3회 누적되면 회로를 연다. 병렬 전송을 이미 마친 요청은 결과를 수집한다. 유효한 행을 보존하고 누락·중복·잘못된 인용이 있는 사건만 개별 복구한다. 잘못된 응답과 통신 실패는 캐시하지 않는다.

## 기존 실행만 재검증

`--input`에는 기존 실행의 `entity_enriched_events.json`을 지정한다. `--output-dir`에 같은 산출물이 존재하거나 입력과 같은 디렉터리이면 거부한다. 명시하지 않은 캐시는 출력 디렉터리에 생성한다. 재처리는 뉴스 수집, 클러스터링, 관계 검증, 주식 추출, 배포를 수행하지 않는다.

[기존 국가 검토 집합](data/location_replays/f5f6a034edf1/review_set.json) 90건에서 기대 국가가 지도 표시 국가에 하나 이상 포함되는지 비교했다. 기존 GPT6-Luna 저장 결과는 80건, Grok 4.3은 추론 끔과 낮음에서 각각 75건, Grok 4.7의 낮은 추론 설정은 83건이 일치했다. Grok 4.7은 위치 보완 대상 52건을 11회 호출로 처리했고 비용은 약 0.184달러였다. Grok에는 지명 표준 정보를 추가했으므로 이 [비교 결과](data/location_replays/f5f6a034edf1/grok47_review90/comparison.json)는 해당 집합에서의 처리 방식 전체를 평가한다. 도시 정확도나 전체 뉴스에 대한 모델 성능으로 일반화할 수 없다.

다음 명령은 저장된 Grok 4.7 결과를 외부 호출 없이 다시 검사한다. 매번 새 출력 디렉터리를 사용한다.

```bash
base=data/location_replays/f5f6a034edf1
indices=$(python -c 'import json,sys; print(",".join(str(r["index"]) for r in json.load(open(sys.argv[1]))))' "$base/review_set.json")
LOCATION_GROK_MODEL=grok-4.7 \
LOCATION_LLM_LIMIT=0 LOCATION_GEOCODING_LIMIT=0 GEONAMES_USERNAME= \
python -m analysis.location_resolution \
  --input data/runs/f5f6a034edf1/entity_enriched_events.json \
  --indices "$indices" --resume-from "$base/grok47_review90" \
  --output-dir "$base/grok47_recheck"
```

`--resume-from`은 동일한 실행 ID·제공자·모델·추론 설정·서비스 등급과 동일한 원문, 엔티티, 기사·사건 참조를 확인한다. 이전 디렉터리의 감사 파일과 사건 파일이 모두 필요하다. 캐시에 없는 기존 정상 응답을 재검증하고, 누락되거나 이전 검증에 실패한 행만 새 요청 대상으로 둔다. 이전 OpenAI 실행을 Grok으로 다시 처리할 때는 이 옵션을 생략한다.

`--indices`로 0부터 시작하는 사건 번호를 쉼표로 구분해 선택할 수 있다. 양수 호출 한도를 설정하면 비용이 발생할 수 있다.

## 상태와 감사 기록

- `location_extraction_audit.json`의 `status`와 `stages`에 전체 위치 단계, LLM, 지오코딩의 성공·부분 실패·실패를 남긴다. 호출을 끄면 LLM에 `disabled`가 표시될 수 있다. 자연스러운 근거 부족과 처리 실패는 따로 센다.
- `requests`의 각 호출에는 모델, 엔드포인트, 상태, 요청 ID, 오류 코드와 파라미터, 메시지, 배치 크기, 시도 번호, 유효·실패 건수, 사용량, 시간, 비용을 기록한다. 사건의 `llm_calls`로 호출 번호를 연결한다. 본문과 인증 헤더는 요청 로그에 남기지 않는다.
- `llm_success_events`는 검증을 통과한 응답 수다. 캐시, 재검증 결과, 근거 부족 응답도 포함한다. 지도에 채택된 모델 결과는 `llm_resolved_events`, 한 곳 이상 표시된 사건 수는 `mapped_events`로 확인한다.
- `llm_api_errors`와 `llm_validation_errors`는 요청 및 내용 오류를 구분한다. 유효 응답이 아직 없는 사건은 `llm_failed_events`와 `llm_skipped_events`로 나뉜다. 개별 `unresolved_reason`, `validation_error`, `circuit_reason`으로 원인을 추적한다.
- 사건별 `country_validation_errors`에 국가 검증에서 거부된 호출 번호, 위치 유형, 국가명과 코드를 남긴다. 재시도가 성공해도 이 기록은 유지한다. 최종 실패 건수는 `llm_failed_events`에서 확인한다.
- 위치 단독 재처리는 단계가 부분 실패하거나 실패하면 파일을 기록하고 종료 코드 2를 반환한다.
- 전체 파이프라인에서 위치 단계가 일부 실패해도 무결성 검사와 게시를 마치면 실행 요약은 `status=completed_with_warnings`, `location_status=partial_failure`이고 종료 코드는 0이다. 관리자는 이를 ‘경고와 함께 완료’로 표시한다. 이전 실행의 종료 코드 3은 동일 실행의 게시 기록, 위치 부분 실패, 산출물 무결성이 확인된 경우에만 이 상태로 해석한다.
- 위치 단계가 전부 실패하면 종료 코드 3을 유지한다. 무결성 검사나 게시 중 예외가 발생하면 종료 코드 1을 반환하며 관리자는 실패로 표시한다.
