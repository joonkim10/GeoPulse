"""Local lexical and entity candidate retrieval. No paid API calls."""
# [해석] 이 모듈은 유료 API 호출 없이 로컬에서 어휘(lexical) 및 엔티티(entity) 기반으로
# 기사 간 후보 이웃(neighbor)을 검색한다. 즉, 관련 기사 쌍을 찾아내는 전처리 단계다.

from collections import Counter, defaultdict  # 단어 빈도(Counter), 기본값 딕셔너리(defaultdict)
import math  # IDF 등 로그 계산용
import re  # 정규식 기반 토큰화

# 단어 토큰 패턴: 영숫자로 시작하고, 하이픈(-)이나 아포스트로피(')로 연결된 형태도 하나의 토큰으로 취급
# 예: "robotaxi", "state-of-the-art", "don't"
WORD = re.compile(r"[a-z0-9]+(?:[-'][a-z0-9]+)*", re.I)
# 불용어(의미 없는 흔한 단어) 집합. 토큰화 시 제외된다.
STOP = set("""
a an the to of in on at for from by as and or but is are was were be been
being has have had will would could should can may might it its this that
these those with without over under after before about more most new
says said say report reports news what how why when where who which
""".split())
# 엔티티 레이블별 가중치. ORG/PERSON/EVENT 는 1.0, PRODUCT 는 0.8, FAC 는 0.7,
# GPE/LOC 는 0.2, NORP 는 0.1. 지명(GPE/LOC)은 관련성 신호로서 약하게 취급된다.
LABEL_WEIGHT = {"ORG": 1.0, "PERSON": 1.0, "EVENT": 1.0, "PRODUCT": .8,
                "FAC": .7, "GPE": .2, "LOC": .2, "NORP": .1}
# 노이즈 엔티티(매체명, 일반 명사 등)로 간주해 매칭에서 제외할 이름들
NOISE_ENTITIES = {"ai", "artificial intelligence", "bill", "house", "senate",
                  "congress", "bbc", "cnbc", "reuters", "news"}


def tokens(text):
    # Split hyphenated terms as well so robotaxi-related matches robotaxi.
    # [해석] 하이픈으로 연결된 용어도 분리해서 토큰화한다.
    # 예: "robotaxi-related" → "robotaxi", "related" → "robotaxi" 와 매칭되도록.
    # 소문자로 변환(casefold) 후 영숫자만 추출하고, 길이 2 이상이며 불용어/숫자가 아닌 것만 남긴다.
    return [v for v in re.findall(r"[a-z0-9]+", (text or "").casefold())
            if len(v) >= 2 and v not in STOP and not v.isdigit()]


def bm25_index(articles):
    """기사 목록으로부터 BM25 검색에 필요한 인덱스(문서별 단어 빈도, 길이, 포스팅, IDF)를 구축한다."""
    # 각 기사의 제목 + 도입부(incipit)를 토큰화해 단어 빈도(Counter)로 저장
    docs = [Counter(tokens((a.get("title") or "") + " " + (a.get("incipit") or ""))) for a in articles]
    lengths = [sum(d.values()) for d in docs]  # 각 문서의 토큰 총 개수
    avg = sum(lengths) / max(len(docs), 1) or 1  # 평균 문서 길이 (0 방지)
    postings = defaultdict(list)  # term → [(문서 인덱스, term 빈도), ...] 역색인
    for i, doc in enumerate(docs):
        for term, tf in doc.items():
            postings[term].append((i, tf))
    n = len(docs)  # 전체 문서 수
    # IDF 계산: 흔한 단어는 낮게, 희귀한 단어는 높게 (BM25 표준 IDF 공식)
    idf = {term: math.log(1 + (n - len(rows) + .5) / (len(rows) + .5))
           for term, rows in postings.items()}
    return docs, lengths, avg, postings, idf


def lexical_neighbors(articles, compatible, top_k=4):
    """Return directed ranked BM25 results; use a confidence-independent retrieval cutoff."""
    # [해석] 어휘 기반 BM25 로 각 기사에 대해 유사한 이웃 기사 순위를 매긴다.
    # 결과는 방향성 있는(directed) 순위 목록이며, 신뢰도와 무관한 검색 컷오프를 사용한다.
    docs, lengths, avg, postings, idf = bm25_index(articles)  # BM25 인덱스 구축
    ranked = {}  # 기사 인덱스 → [(이웃 인덱스, 점수), ...] 순위 결과
    for i, doc in enumerate(docs):
        scores = defaultdict(float)  # 이 기사 i 와 다른 기사 j 의 유사도 점수 누적
        for term in doc:
            for j, tf in postings[term]:  # term 을 포함한 다른 문서 j 순회
                if i == j or not compatible(i, j):
                    continue  # 자기 자신 제외, 호환되지 않는 쌍 제외
                # BM25 점수 누적: IDF × (tf 정규화 / 문서 길이 정규화)
                scores[j] += idf[term] * tf * 2.5 / (tf + 1.5 * (.25 + .75 * lengths[j] / avg))
        # 점수 내림차순, 동점이면 인덱스 오름차순으로 정렬해 상위 top_k 만 유지
        ranked[i] = sorted(scores.items(), key=lambda x: (-x[1], x[0]))[:top_k]
    return ranked


def entity_neighbors(entity_rows, compatible, top_k=4):
    """Weighted shared normalized entities, with IDF and small geographic weight."""
    # [해석] 정규화된 엔티티 공유를 기반으로 이웃 기사를 순위 매긴다.
    # IDF 가중치와 엔티티 레이블별 가중치(지명은 작게)를 사용한다.
    n = len(entity_rows)  # 전체 기사(엔티티 행) 수
    entries = []  # 각 기사의 정규화 엔티티 → 최대 가중치 매핑
    postings = defaultdict(list)  # 엔티티 이름 → [(기사 인덱스, 가중치), ...]
    for i, rows in enumerate(entity_rows):
        current = {}  # 이 기사의 엔티티명 → 가중치
        for item in rows:
            name = str(item.get("normalized", "")).strip().casefold()  # 정규화 엔티티명
            weight = LABEL_WEIGHT.get(item.get("label"), 0)  # 레이블별 가중치 (없으면 0)
            if not name or name in NOISE_ENTITIES or not weight:
                continue  # 빈 이름, 노이즈 엔티티, 가중치 0 은 제외
            current[name] = max(current.get(name, 0), weight)  # 동일 엔티티는 최대 가중치 유지
        entries.append(current)
        for name, weight in current.items():
            postings[name].append((i, weight))  # 역색인 구축
    ranked = {}
    for i, doc in enumerate(entries):
        scores = defaultdict(float)  # 기사 i 와 다른 기사 j 의 엔티티 유사도 점수
        for name, weight in doc.items():
            rows = postings[name]
            # 엔티티 희귀도(IDF) 계산: 흔한 엔티티는 낮게, 희귀한 엔티티는 높게
            rarity = math.log(1 + (n - len(rows) + .5) / (len(rows) + .5))
            for j, other_weight in rows:
                if i != j and compatible(i, j):
                    # 희귀도 × 두 기사 중 작은 가중치 (양쪽 모두 가진 엔티티만 기여)
                    scores[j] += rarity * min(weight, other_weight)
        # Geographic-only overlap is weak and should not swamp useful ones.
        # [해석] 지명만 겹치는 경우는 약하므로, 유용한 신호를 압도하지 않도록 최소 점수 0.20 미만은 제외.
        ranked[i] = sorted(((j, s) for j, s in scores.items() if s >= .20),
                           key=lambda x: (-x[1], x[0]))[:top_k]
    return ranked


def fuse_rankings(rankings, k=20):
    """Union reciprocal ranks. Keep the best rank per undirected pair per signal."""
    # [해석] 여러 신호(어휘, 엔티티 등)의 순위를 RRF(Reciprocal Rank Fusion)로 융합한다.
    # 신호별로, 비방향성 쌍(undirected pair)마다 가장 좋은(작은) 순위 하나만 유지한다.
    details = defaultdict(dict)  # (i, j) 쌍 → {신호명: {rank, score}}
    for signal, rankings_by_article in rankings.items():
        for i, rows in rankings_by_article.items():
            for rank, (j, score) in enumerate(rows, 1):  # rank 는 1부터 시작
                if i == j:
                    continue  # 자기 자신 제외
                pair = (min(i, j), max(i, j))  # 비방향성 쌍으로 정규화 (i<j)
                old = details[pair].get(signal)  # 같은 신호의 기존 기록
                # 더 좋은 순위이거나, 순위가 같고 점수가 더 높으면 갱신
                if old is None or rank < old["rank"] or (rank == old["rank"] and score > old["score"]):
                    details[pair][signal] = {"rank": rank, "score": round(float(score), 6)}
    # 각 쌍에 대해 신호별 최적 순위를 RRF 점수(1/(k+rank) 합)로 환산해 반환
    return {pair: {"signals": signals,
                   "rrf": sum(1 / (k + s["rank"]) for s in signals.values())}
            for pair, signals in details.items()}