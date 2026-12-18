# 사건 위치 판정

기존 NER 및 규칙 기반 위치 판정 후 확정되지 않았거나 신뢰도가 0.7 미만인 사건을 배치로 분석한다. 확정된 복수 발생지와 전역 사건은 재분석하지 않는다. 모델 응답에서 원문의 근거 문구와 국가 코드를 확인하고, 좌표는 기존 지오코더에서만 얻는다. 동명이인이거나 지오코딩 결과가 여러 개인 경우 추측하지 않고 다음 정밀도로 내려간다. 국가 대표 좌표에는 `coordinate_is_approximate: true`가 기록된다.

`OPENAI_API_KEY`와 기존 사건 군집화 모델 설정을 사용한다. `LOCATION_LLM_LIMIT`은 실행당 최대 호출 수(재시도 포함, 기본 40, 0이면 비활성화), `LOCATION_LLM_BATCH_SIZE`는 배치 크기(기본 5, 최대 20), `LOCATION_LLM_RETRIES`는 재시도 수(기본 1, 최대 3)다. LLM 사용 시 비용이 발생한다. GeoNames는 기존 `GEONAMES_USERNAME` 및 `LOCATION_GEOCODING_LIMIT` 설정을 사용한다. 정상 검증된 추론 결과만 지오코딩 캐시 DB에 저장하며 API 오류나 잘못된 응답은 저장하지 않는다.

실행별 `location_extraction_audit.json`에 대상, 호출, 재시도, 캐시, 성공 정밀도, 실패, 토큰과 추정 비용을 기록한다. 실제 장소 정확도는 원문과 지오코딩 데이터 품질에 의존한다. 기존 결과만 다시 처리하려면 `python -m analysis.location_resolution --output-dir data/location_preview`를 사용한다.
