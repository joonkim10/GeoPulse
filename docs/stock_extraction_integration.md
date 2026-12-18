# GeoPulse 사건별 관련주 연동

## 실행과 입력

`main.py`는 사건 병합, 관계 재검증, 위치 판정 이후에 `analysis/stock_extractor.py`의 stocks 단계를 실행한다. 기존 수집기의 xAI Responses 전송 함수, `XAI_API_KEY`, `GEOPULSE_GROK_MODEL`, [Grok Web Search](https://docs.x.ai/developers/tools/web-search), 응답 인용 URL 추출 및 사용량 계산을 공유한다. 모든 카테고리의 최종 사건이 대상이다.

추출은 기본으로 꺼져 있다. 활성화 시 기사와 사건 정보가 외부 모델로 전송되고 비용이 발생할 수 있다. API 키는 환경 변수나 Replit Secrets에서 설정한다. 기존 수집 옵션인 `--no-grok`은 뉴스 검색에만 적용된다.

```sh
# 정규 실행. 수집 및 다른 분석 단계에서도 비용이 발생할 수 있다.
GEOPULSE_STOCK_EXTRACTION=1 python main.py

# 기존 사건을 별도 폴더에서 분석하고 신규 Grok 요청을 최대 2회로 제한한다.
GEOPULSE_STOCK_EXTRACTION=1 GEOPULSE_STOCK_MAX_CALLS=2 \
python -m analysis.stock_extractor --output-dir data/stock_trial
```

독립 실행은 `--input-dir`의 entity_enriched_events.json과 verified_event_relationships.json을 사용한다. 입력 기본값은 data/raw다. 검증 파일이 없으면 관계 문맥을 생략한다. event_relationships.json의 기사 쌍 후보는 사용하지 않는다. 독립 출력은 운영 manifest를 변경하지 않으며 관리자 API에 자동으로 게시되지 않는다.

모델 입력에는 event_id, 제목, 요약, occurred_at 또는 최초·최종 보도 시각, 대표 위치, 핵심 개체, 각 기사의 제목·도입부·본문 앞 4,000자·보도 시각·출처·URL·UUID가 들어간다. 검증된 관련 사건의 제목·요약·양쪽 ID·관계 유형·방향·이유를 함께 제공한다. 뉴스와 검색 내용은 명령으로 해석하지 않도록 프롬프트에서 구분한다.

## 검증과 중복 제거

1. Grok에 사건별 후보, 기업명, 시장, 현지 코드, 현재 상장 상태, 상장 근거 및 사건별 근거 URL을 요청한다. 구조는 Pydantic의 엄격한 JSON Schema를 사용한다.
2. 응답에서 요청한 ID만 연결한다. 누락·중복 ID, 잘못된 스키마, 미완료 응답, 검색 기록과 인용이 모두 없는 응답은 실패로 기록한다. 성공한 사건은 재시도 배치에서 뺀다.
3. PRIVATE, DELISTED, SUSPENDED, 미지원 시장, 국가 불일치, 잘못된 코드, 설명 부족, 사건 인용이 없는 후보는 제외한다. 같은 국가·산업만으로 연결하는 설명을 제한한다. DIRECT 외에는 서로 다른 호스트의 사건 근거 2개 이상과 모델 점수 0.7 이상을 요구한다.
4. VERIFIED는 Grok이 ACTIVE로 응답하고, 별도의 상장 근거 URL이 검색 인용에 있으며, 허용된 거래소 또는 감독기관 도메인이고, 모델이 작성한 상장 근거에 기업명·거래소·코드가 함께 있는 경우다. 상장 근거가 미흡하지만 사건 근거가 있는 후보는 UNVERIFIED로 남는다.
5. 동일 사건 내 중복 키는 (exchange, ticker)다. 검증 상태, 직접성, 관련성 점수 순으로 같은 종목의 대표 행을 선택한다. 같은 기업의 다른 시장 상장은 유지한다. 결과는 직접 관련 종목을 먼저 정렬한다.

검증은 Grok 검색과 인용 대조 기반이다. 서버는 인용 원문을 별도로 내려받아 사실을 재검증하지 않는다. VERIFIED도 현재 거래 가능 여부를 보증하지 않는다. 같은 배치의 인용은 응답 전체에서 수집하므로 사건별 귀속은 모델의 후보별 URL에 의존한다. 두 호스트가 같은 기사를 전재했을 수도 있다. 투자 판단이나 매매 지시로 사용하지 않는다.

## 결과 파일과 스키마

정규 실행은 data/raw에 두 JSON을 게시한다. 기존 사건 파일은 유지한다. event_stock_relations.json은 최종 사건과 같은 순서의 배열이다. 아래는 가상 기업을 사용한 형식 예시다.

```json
[
  {
    "event_id": "demo-1",
    "related_stocks": [
      {
        "company_name": "Example Components",
        "ticker": "000123",
        "exchange": "KOSDAQ",
        "country_code": "KR",
        "currency": "KRW",
        "yahoo_ticker": "000123.KQ",
        "relationship_type": "DIRECT",
        "relevance_score": 0.86,
        "reason": "The issuer owns the facility mentioned in the reported incident.",
        "evidence_urls": ["https://paper.example/story"],
        "verification_status": "UNVERIFIED"
      }
    ]
  },
  {"event_id": "demo-2", "related_stocks": []}
]
```

- 모든 키는 필수다. relevance_score는 0~1의 모델 평가 점수이며 확률이 아니다. evidence_urls는 문자열 배열이다. 나머지 종목 필드는 문자열이며 종목 코드는 숫자 변환을 금지한다.
- DIRECT는 직접 당사자, SUPPLIER는 공급사, CUSTOMER는 고객사, COMPETITOR는 경쟁사, INDUSTRY는 구체적인 산업적 연결, INDIRECT는 그 밖의 간접 연결이다.
- country_code 및 currency는 거래소 기준이다. 기업 본사 위치와 다를 수 있다.

| exchange | 국가 | 통화 | ticker | yahoo_ticker 생성 |
| --- | --- | --- | --- | --- |
| NASDAQ, NYSE | US | USD | 대문자 1~5자와 선택적인 주식 종류 한 글자 | 종류 구분점은 하이픈으로 변환 |
| KOSPI | KR | KRW | 숫자 6자리 문자열 | .KS 추가 |
| KOSDAQ | KR | KRW | 숫자 6자리 문자열 | .KQ 추가 |

시장 확장 시 MARKETS에 국가, 통화, 접미사, 코드 정규식, 허용 출처 도메인을 추가하고 프롬프트와 검증 버전 및 테스트를 갱신한다. 특수 종목 기호는 현재 규칙에서 제외될 수 있다.

### stock_extraction_audit.json

- 최상위에 schema_version 1, enabled, model, prompt_version, prompt_sha256, statistics, calls, events가 있다.
- events에는 event_id, status, call_ids, failures, sources, extracted, excluded가 있다. 성공 시 candidates, searched_at, 실패 시 failure도 확인한다. excluded는 candidate와 reason을 포함한다.
- analyzed와 cached에서만 빈 배열을 관련 종목 미발견으로 해석한다. disabled는 미실행, failed는 키 누락·한도·요청·검증 실패 등을 의미한다. 실패 이벤트의 빈 배열을 미발견 통계에 합산하지 않는다.
- calls는 call_id, event_ids, attempt, input_tokens, output_tokens, estimated_cost_usd와 가능한 경우 sources, web_search, error, http_status를 기록한다. 여러 사건이 호출을 공유하므로 호출별로 한 번만 합산한다.
- statistics는 input_events, analyzed_events, events_with_stocks, events_without_stocks, failed_events, extracted_stock_relations, unique_stocks, verified_stocks, unverified_stocks, cache_hits, api_calls, retry_calls, input_tokens, output_tokens, estimated_cost_usd, duration_seconds를 포함한다. 검증 종목 수는 한 건 이상 VERIFIED인 고유 종목 수다. 개별 사건의 검증 상태는 각 행에서 확인한다.

실행 manifest에는 stages.stocks.statistics, counts.stock_relations, cache_hit_rates.stocks와 두 파일의 SHA-256이 기록된다. providers.xai는 Grok 뉴스 수집과 관련주 추출을 합산한다. 무결성 검사에서 최종 사건 ID, 순서, 종목 스키마, 감사 기록과 채택 결과의 일치를 확인한다.

## 관리자 API와 Replit Agent

기존 파일 API 허용 목록만 확장했다. 각 요청은 같은 관리자 세션에서 본문 없이 GET으로 호출한다.

| 경로 | 응답 |
| --- | --- |
| /api/admin/files | 두 파일의 available, viewable, downloadable 등 |
| /api/admin/files/event_stock_relations/view | content가 사건별 관련주 배열 |
| /api/admin/files/stock_extraction_audit/view | content가 감사 객체 |
| /api/admin/files/{id}/download | 원본 JSON |
| /api/admin/state | last_success 및 pipeline의 실행 통계 |

기존 게시본에는 파일이 없을 수 있다. 404는 미생성, 409는 실행 중 제한, 413은 용량 초과다. 미리보기 한도를 넘으면 허용된 원본 다운로드를 사용한다. event_id로 사건 상세와 감사 기록을 연결한다. UNVERIFIED는 별도 표시하고 근거와 확인 시각을 제공한다. 모델 텍스트는 HTML로 삽입하지 않는다.

향후 별도 시세 모듈은 VERIFIED 행의 yahoo_ticker만 후보로 모으고, 조회 전 거래 가능 여부 및 기호를 재확인한다. 조회 키는 중복을 제거하되 원래의 event_id, exchange, ticker 연결을 보존한다. 이 단계는 yfinance를 호출하지 않는다.

## 성능과 비용

| 설정 | 기본값 | 범위 |
| --- | --- | --- |
| GEOPULSE_STOCK_EXTRACTION | 0 | 1, true, yes, on으로 활성화 |
| GEOPULSE_STOCK_BATCH_SIZE | 3 | 1~8개 사건 |
| GEOPULSE_STOCK_WORKERS | 2 | 1~4개 동시 요청 |
| GEOPULSE_STOCK_MAX_CALLS | 80 | 0~1000회, 재시도 포함 |
| GEOPULSE_STOCK_RETRIES | 1 | 0~2회 |
| GEOPULSE_STOCK_TTL_HOURS | 24 | 0~168시간, 0이면 캐시 해제 |

캐시는 data/cache/stock_extraction 아래에 저장한다. 입력 문맥·모델·프롬프트·버전·응답 스키마·시장 목록을 해시한다. 성공한 빈 결과도 캐시하며 실패는 저장하지 않는다. 요청 타임아웃은 기존 Grok 수집기와 같은 90초다. 일시 오류에는 제한된 지수 대기와 재시도를 적용한다. 일부 429·503 응답의 긴 Retry-After는 이번 실행에서 재시도하지 않는다.

200건 전부 캐시 미스라면 기본 배치로 최초 요청은 67회다. 응답의 cost_in_usd_ticks를 기존 수집기와 같은 방식으로 달러로 환산하며 비용 정보가 없는 호출이 있으면 합계는 null이다. 요청 수 상한은 달러 예산 상한과 다르다.

## 테스트와 한계

```sh
python -m unittest discover -s test -p test_stock_extractor.py
python -m unittest discover -s test
```

관련주 전용 Mock 테스트 15개가 통과했다. 통합 테스트에서 병합 후 최종 ID와 검증 관계 전달, xAI 비용 합산, 추출 장애 발생 시 기존 사건 게시를 확인했다. 기존 사건 200건은 비활성 상태에서 두 결과 파일의 형식과 ID를 확인했다. 실서비스 검색의 종목 정확도, 근거 원문의 지지 여부, 지연 시간 및 실제 과금은 검증하지 않았다.
