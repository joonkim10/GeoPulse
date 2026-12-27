#뉴스필터 v2
"""GeoPulse semantic news filter (v2).

v1 대비 주요 개선점
1. 더 강한 임베딩 모델 (환경변수 GEOPULSE_MODEL 로 교체 가능)
2. 기준 문장을 "헤드라인 스타일"의 구체적인 문장으로 확충
3. 관련 카테고리 + 무관 카테고리를 하나의 분류 문제로 통합하고 softmax 확률로 판정
   (v1은 스케일이 다른 점수끼리 뺄셈하던 구조였음)
4. 제목 단독 임베딩 + 제목/도입부 임베딩을 결합 (도입부 노이즈 완화)
5. 키워드 보정(약한 prior)으로 짧은 제목의 오분류 감소
6. 라벨 데이터로 임계값을 튜닝하는 evaluate / tune_thresholds 제공
"""

import json
import math
import os
import re
from functools import lru_cache
from pathlib import Path

import numpy as np
from preprocessing import local_model_runtime as runtime
from preprocessing import qwen_embedding


# 영어 기사 기준 기본값. 기사가 다국어면 아래 중 하나로 교체:
#   "intfloat/multilingual-e5-base", "BAAI/bge-m3"
MODEL_NAME = qwen_embedding.configured_model_id()
BGE_BASE = "BAAI/bge-base-en-v1.5"
BGE_MIN_MARGIN = 0.015
DEFAULT_MIN_MARGIN = 0.02

# e5 계열은 입력 앞에 접두어가 필요함
TEXT_PREFIX = "query: " if "e5" in MODEL_NAME.lower() else ""

TEMPERATURE = 0.02          # (최고 관련 점수 - 최고 무관 점수)를 확률로 바꿀 때의 온도
TOP_K_WEIGHTS = (0.6, 0.3, 0.1)
KEYWORD_BOOST = 0.03       # 키워드가 맞으면 해당 클래스 점수에 더하는 값
MAX_INCIPIT_CHARS = 400


# ---------------------------------------------------------------------------
# 기준 문장 (헤드라인 스타일로 구체적으로 작성할수록 정확도가 올라감)
# ---------------------------------------------------------------------------
CATEGORIES = {
    "conflict": [
        "Troops cross the border as war breaks out between two countries",
        "Airstrikes and missile attacks hit cities amid ongoing armed conflict",
        "Civil war escalates as rebel forces seize territory",
        "Ceasefire agreement reached after peace negotiations",
        "Military tensions rise as navies and armies conduct large-scale deployments",
        "Territorial dispute escalates over contested islands or borders",
        "Nuclear threats and missile tests raise regional security fears",
        "Terrorist attack kills dozens and triggers a security crackdown",
        "War crimes allegations and international investigation into attacks on civilians",
        "Fighting spills across the border as militants and army exchange fire",
    ],
    "politics": [
        "Government announces a major policy change after cabinet decision",
        "Presidents and prime ministers meet for a summit on bilateral relations",
        "National election results lead to a change of government",
        "Sanctions imposed on a country amid a diplomatic dispute",
        "Parliament passes or rejects a major piece of legislation",
        "Coalition government collapses and triggers a political crisis",
        "Leader is impeached, resigns or is removed from office",
        "Countries sign a treaty or international agreement",
        "Government imposes sanctions on foreign companies, banks or satellite and telecom firms",
    ],
    "economy": [
        "Central bank raises or cuts interest rates to fight inflation",
        "GDP growth slows as the economy heads toward recession",
        "Currency plunges against the US dollar in foreign exchange markets",
        "Federal Reserve signals change in monetary policy",
        "New tariffs imposed as trade war between major economies escalates",
        "Global stock markets tumble amid financial turmoil",
        "Unemployment and inflation data surprise economists",
        "Sovereign debt crisis and default fears hit financial markets",
        "Supply chain disruptions hit global manufacturing and shipping",
        "Carmaker ends production at factory and cuts thousands of jobs",
        "Company announces layoffs, plant closure or restructuring",
        "Billionaire investor's fortune, investment strategy and succession plans",
        "Retailers and supermarkets face rising food prices and cost of living pressure",
    ],
    "technology": [
        "Semiconductor shortage or chip factory investment reshapes the industry",
        "Major breakthrough in artificial intelligence announced by leading labs",
        "Government introduces regulation of artificial intelligence",
        "Export controls on advanced chips and technology between countries",
        "Big tech companies face antitrust action or major acquisition",
        "Quantum computing and advanced computing milestone",
        "Major cyberattack disrupts critical infrastructure or governments",
        "Scientific breakthrough with large industrial or economic implications",
        "Chip company chief testifies before Congress on export controls and national security",
    ],
    "disaster": [
        "Powerful earthquake strikes leaving many dead and buildings destroyed",
        "Severe flooding forces mass evacuations and kills hundreds",
        "Hurricane or typhoon makes landfall causing widespread damage",
        "Wildfires spread and thousands are evacuated",
        "Industrial explosion or dam collapse causes mass casualties",
        "Volcanic eruption disrupts air travel and communities",
        "Emergency declared as rescue teams respond to catastrophe",
    ],
    "environment": [
        "Countries agree on climate commitments at the UN climate summit",
        "Government sets new carbon emission targets and climate legislation",
        "Illegal wildlife trade and environmental crime crackdown across borders",
        "Global treaty on plastic pollution or biodiversity is negotiated",
        "Record global temperatures and extreme weather linked to climate change",
        "Conservation charity launches river restoration and nature recovery project",
        "Waste, pollution and habitat loss prompt calls for stronger environmental rules",
    ],
    "energy": [
        "Crude oil prices surge after supply disruption",
        "OPEC announces production cuts affecting global oil markets",
        "Natural gas shortage and pipeline disruption cause energy crisis",
        "Power grid failure causes nationwide blackout",
        "Nuclear power plant construction or shutdown policy announced",
        "Massive investment in renewable energy and the energy transition",
    ],
    "society": [
        "Mass protests and demonstrations against the government",
        "Humanitarian crisis as aid agencies warn of famine and displacement",
        "Refugees flee conflict as migration crisis deepens at the border",
        "Human rights violations condemned by United Nations",
        "Nationwide strike paralyzes key industries and transport",
        "Disease outbreak declared a public health emergency by the WHO",
        "Murder case and violent crime shock the public and spark a safety debate",
        "Man charged with murder after attacking a stranger at a train station or in the street",
    ],
}

IRRELEVANT = {
    "gaming": [
        "New video game release date and trailer revealed",
        "Patch notes add new characters and season content to multiplayer game",
        "Game review and gameplay impressions",
        "New gaming console bundle and downloadable content",
    ],
    "sports": [
        "Team wins the match with last-minute goal",
        "Basketball and football game results and highlights",
        "Star player injured and out for the season",
        "Club signs striker in transfer window",
        "League schedule and championship standings",
        "Cricket, rugby or tennis match between national teams",
        "T20 or test cricket match decided after a dramatic batting collapse",
        "Athlete contract talks, return to the team and transfer negotiations",
        "Young athletes choose college sports scholarships and pro careers",
    ],
    "entertainment": [
        "Celebrity couple spotted together amid dating rumors",
        "Movie review and box office results for new film",
        "Singer announces new album and world concert tour",
        "Actor reveals details of personal life in interview",
        "Television series finale and award show nominations",
        "Tributes pour in after the death of a famous actor or musician",
        "Veteran actor looks back on his film career",
        "Documentary or television programme cancelled by broadcaster",
        "Radio show and podcast episode schedule and presenters",
    ],
    "lifestyle": [
        "Easy recipes and restaurant review of the week",
        "Fashion trends and beauty products for the new season",
        "Best holiday destinations and travel tips",
        "Relationship advice and personal wellness tips",
        "Best shopping deals and discounts on gadgets",
    ],
    "minor_technology": [
        "Smartphone review and consumer gadget comparison",
        "App update adds minor features and bug fixes",
        "Tutorial on optimizing software performance",
        "How to configure a database or programming tool",
    ],
    "local_news": [
        "Town hosts annual community festival",
        "Local school announces schedule changes",
        "New cafe opens downtown",
        "Minor traffic accident causes brief delays on local road",
        "City council debates neighborhood parking rules",
        "Charity toy swap and holiday community event for families",
        "New community counselling centre opens for local residents",
        "Local volunteers organise neighbourhood fundraiser",
    ],
    "offbeat": [
        "Quirky story about a strange gift or novelty object",
        "Amusing viral incident and light-hearted human interest story",
        "Leader receives a bizarre present from a admirer",
    ],
    "personal_stories": [
        "I experienced a personal ordeal and here is my story",
        "A resident shares what happened to their own car or home",
        "First-person account of an everyday experience",
        "Readers share their personal experiences and opinions",
    ],
    "misc_noise": [
        "Horoscope and astrology predictions for the week",
        "Viral social media trend and internet memes",
        "Sponsored content and product advertisement",
        "Obituary of a local resident and community notices",
        "Lottery results and weather forecast for the weekend",
    ],
    "culture": [
        "UNESCO adds cuisine or tradition to intangible cultural heritage list",
        "Food culture, regional dishes and culinary traditions",
        "Art exhibition, museum opening and literature prize",
        "Traditional festival and cultural heritage celebration",
    ],
}

# 약한 prior: 정규식이 맞으면 해당 클래스 점수에 KEYWORD_BOOST 가산
KEYWORDS = {
    "conflict": r"\b(war|invasion|airstrike|missile|ceasefire|troops|militar\w*|shelling|hostages?)\b",
    "politics": r"\b(sanctions?|summit|parliament|election|treaty|impeach\w*|prime minister|diplomat\w*)\b",
    "economy": r"\b(tariffs?|inflation|recession|interest rates?|central bank|gdp|currency|default)\b",
    "technology": r"\b(semiconductors?|chips?|artificial intelligence|ai regulation|export controls?|cyberattack)\b",
    "disaster": r"\b(earthquake|tsunami|hurricane|typhoon|flood\w*|wildfires?|eruption|death toll)\b",
    "energy": r"\b(opec|crude|oil prices?|natural gas|pipeline|blackout|nuclear)\b",
    "society": r"\b(protests?|refugees?|famine|humanitarian|outbreak|pandemic|strike)\b",
    "sports": r"\b(nba|nfl|mlb|premier league|champions league|transfer window|playoffs?|cricket|t20|test match|wickets?|innings|rugby|tennis|golfers?|marathon)\b",
    "culture": r"\b(unesco|cultural heritage|cuisine|museum|exhibition)\b",
    "gaming": r"\b(playstation|xbox|nintendo|steam|dlc|esports?)\b",
    "entertainment": r"\b(box office|trailer|album|celebrity|netflix series|red carpet|actor|actress|oscar)\b",
    "lifestyle": r"\b(recipe|horoscope|skincare|fashion week|travel tips)\b",
}
KEYWORD_PATTERNS = {k: re.compile(v, re.IGNORECASE) for k, v in KEYWORDS.items()}


# ---------------------------------------------------------------------------
# 엔진
# ---------------------------------------------------------------------------
@lru_cache(maxsize=1)
def load_engine():
    print(f"[MODEL] importance initializing model={MODEL_NAME}", flush=True)
    model = qwen_embedding.get_model()

    names, kinds, matrices = [], [], []
    total = len(CATEGORIES) + len(IRRELEVANT)
    for kind, groups in (("relevant", CATEGORIES), ("irrelevant", IRRELEVANT)):
        for name, sentences in groups.items():
            names.append(name)
            kinds.append(kind)
            matrices.append(
                qwen_embedding.encode_texts(
                    [TEXT_PREFIX + s for s in sentences],
                    task="importance_document",
                    prompt_role="Document",
                )
            )
            print(f"[MODEL] importance references={len(names)}/{total} category={name}", flush=True)

    is_relevant = np.array([k == "relevant" for k in kinds])
    return model, names, is_relevant, matrices


def _encode(model, texts):
    if model is qwen_embedding.peek_model():
        return qwen_embedding.encode_texts(
            [TEXT_PREFIX + t for t in texts],
            task="importance_query",
        )
    return model.encode([TEXT_PREFIX + t for t in texts], normalize_embeddings=True)


def _article_embeddings(model, articles):
    """제목 단독 + (제목 + 도입부) 임베딩을 결합."""
    titles = [(a.get("title") or "").strip() for a in articles]
    fulls = []
    for a, t in zip(articles, titles):
        incipit = (a.get("incipit") or "").strip()[:MAX_INCIPIT_CHARS]
        fulls.append(f"{t}. {incipit}" if incipit else t)

    e_title = _encode(model, titles)
    e_full = _encode(model, fulls)

    # 제목이 더 신뢰도 높으므로 제목 비중을 높게
    combined = 0.6 * e_title + 0.4 * e_full
    norms = np.linalg.norm(combined, axis=1, keepdims=True)
    return combined / np.clip(norms, 1e-9, None), titles, fulls


def _class_scores(embeddings, matrices):
    """각 클래스별 상위 k 유사도의 가중평균. 반환: (N, C)"""
    weights = np.array(TOP_K_WEIGHTS)
    out = np.zeros((embeddings.shape[0], len(matrices)))
    for j, refs in enumerate(matrices):
        sims = runtime.cosine_matrix(
            embeddings,
            refs,
            stage="news_importance_similarity",
        )
        k = min(len(weights), sims.shape[1])
        top = -np.sort(-sims, axis=1)[:, :k]
        w = weights[:k] / weights[:k].sum()
        out[:, j] = top @ w
    return out


def _keyword_boost(texts, names):
    boost = np.zeros((len(texts), len(names)))
    for j, name in enumerate(names):
        pattern = KEYWORD_PATTERNS.get(name)
        if pattern is None:
            continue
        for i, text in enumerate(texts):
            if pattern.search(text):
                boost[i, j] = KEYWORD_BOOST
    return boost


def _softmax(x, temperature):
    z = x / temperature
    z = z - z.max(axis=1, keepdims=True)
    e = np.exp(z)
    return e / e.sum(axis=1, keepdims=True)


def score_articles(articles):
    """판정 임계값과 무관한 순수 점수 계산 (튜닝/평가에도 재사용)."""
    model, names, is_relevant, matrices = load_engine()
    embeddings, titles, fulls = _article_embeddings(model, articles)

    raw = _class_scores(embeddings, matrices)
    boost = _keyword_boost(fulls, names)
    adjusted = raw + boost

    scored = []
    rel_idx = np.where(is_relevant)[0]
    irr_idx = np.where(~is_relevant)[0]

    for i, title in enumerate(titles):
        rel_order = rel_idx[np.argsort(-adjusted[i, rel_idx])]
        best = rel_order[0]
        best_irr = irr_idx[np.argmax(adjusted[i, irr_idx])]

        # 카테고리는 관련/무관 클래스 전체에서 선택 (스포츠 기사가 억지로
        # politics 등으로 분류되지 않도록)
        all_order = np.argsort(-adjusted[i])
        top, second = all_order[0], all_order[1]

        scored.append(
            {
                "has_title": bool(title),
                "title_words": len(title.split()),
                "kw_hit": bool(boost[i].any()),
                # 클래스 개수에 영향받지 않도록 "최고 관련 vs 최고 무관"만 비교
                "relevance_prob": float(
                    1.0
                    / (
                        1.0
                        + np.exp(
                            -(adjusted[i, best] - adjusted[i, best_irr]) / TEMPERATURE
                        )
                    )
                ),
                # 최고 점수가 중앙값보다 얼마나 튀는가 (낮으면 제목이 모호함)
                "peak": float(adjusted[i].max() - np.median(adjusted[i])),
                "category": names[top],
                "secondary_category": names[second],
                "best_relevant_category": names[best],
                "semantic_score": float(adjusted[i, best]),
                "category_margin": float(adjusted[i, top] - adjusted[i, second]),
                "irrelevant_category": names[best_irr],
                "irrelevant_score": float(adjusted[i, best_irr]),
                "semantic_margin": float(adjusted[i, best] - adjusted[i, best_irr]),
                "max_any_score": float(adjusted[i].max()),
                "category_scores": {
                    names[j]: round(float(adjusted[i, j]), 4) for j in rel_idx
                },
                "irrelevant_scores": {
                    names[j]: round(float(adjusted[i, j]), 4) for j in irr_idx
                },
            }
        )
    return scored


def decide(s, pass_prob, drop_prob, min_margin, floor, min_peak, min_title_words=3):
    if not s["has_title"]:
        return "dropped", "Missing title"
    if s["max_any_score"] < floor:
        return "dropped", "Out of domain (low similarity to all references)"
    # 프로그램명처럼 짧고 핵심 키워드도 없는 제목 (예: "Tech Life")
    if (
        s["title_words"] <= min_title_words
        and not s["kw_hit"]
        and s["relevance_prob"] < 0.99
    ):
        return "dropped", "Non-specific (very short title, no key terms)"
    # 관련 확률이 충분히 높은 기사는 먼저 통과시킨다 (peak 규칙의 오탐 방지)
    if s["relevance_prob"] >= pass_prob and s["semantic_margin"] >= min_margin:
        return "passed", "Relevant news"
    # 통과하지 못했고, 관련 확률도 절반 미만이며, 제목이 모호하면 제외
    if s["peak"] < min_peak and s["relevance_prob"] < 0.5:
        return "dropped", "Non-specific (title too generic to classify)"
    if s["relevance_prob"] <= drop_prob:
        # 잘못된 무관 카테고리 점수가 근소하게 앞선 경우 바로 버리지 않고 검토 대상으로 보존
        if (
            s["relevance_prob"] > 0.25
            and (
                s["semantic_margin"] >= -0.02
                or (s["kw_hit"] and s["semantic_score"] >= floor)
            )
        ):
            return (
                "review",
                f"Borderline category conflict "
                f"({s['best_relevant_category']} vs {s['irrelevant_category']})",
            )
        return "dropped", f"Irrelevant ({s['irrelevant_category']})"
    return "review", "Uncertain relevance"


def analyze_news(
    articles,
    pass_prob=0.60,     # 관련 확률이 이 이상이면 통과
    drop_prob=0.40,     # 관련 확률이 이 이하이면 제외
    min_margin=None,    # 생략 시 모델별 기본값. 직접 지정한 값은 0도 존중한다.
    floor=0.35,         # 어느 클래스와도 이보다 덜 비슷하면 도메인 밖으로 제외
    min_peak=0.05,      # 최고 점수가 중앙값보다 이 값 이상 튀어야 함 (관련 확률 0.5 미만일 때만 적용)
    min_title_words=3,  # 이 단어 수 이하 + 키워드 없음이면 제외 (0이면 사실상 끔)
    show_all=True,      # PASS / REVIEW / DROP 목록을 모두 출력
    min_similarity=None,  # [호환용] v1 인자. 점수 체계가 달라져 무시됨
    review_margin=None,   # [호환용] v1 인자. 무시됨
    calibration=None,
    **_ignored,
):
    if min_similarity is not None or review_margin is not None:
        print(
            "[SEMANTIC] min_similarity / review_margin 은 v2에서 사용되지 않습니다. "
            "pass_prob, drop_prob, min_margin, floor 를 사용하세요."
        )

    results = {"passed": [], "review": [], "dropped": []}
    if not articles:
        return results

    if min_margin is None:
        min_margin = BGE_MIN_MARGIN if MODEL_NAME == BGE_BASE else DEFAULT_MIN_MARGIN
    print(f"[SEMANTIC] model={MODEL_NAME} articles={len(articles)}", flush=True)
    scored = score_articles(articles)
    identity = qwen_embedding.model_identity("importance_query")
    if calibration is None:
        calibration = load_calibration()
    else:
        calibration = _validated_calibration(calibration, identity, "provided")
    calibrated = calibration is not None
    if calibrated:
        thresholds = calibration["thresholds"]
        pass_prob = thresholds["pass_prob"]
        drop_prob = thresholds["drop_prob"]
        min_margin = thresholds["min_margin"]
        floor = thresholds["floor"]
        min_peak = thresholds["min_peak"]
        min_title_words = thresholds["min_title_words"]

    for article, s in zip(articles, scored, strict=True):
        if calibrated or MODEL_NAME != qwen_embedding.MODEL_ID:
            status, reason = decide(
                s, pass_prob, drop_prob, min_margin, floor, min_peak, min_title_words
            )
        else:
            # Do not reuse the old BGE thresholds with Qwen vector scores.
            # Until labeled calibration exists, route every article to bounded
            # structured review instead of silently dropping it.
            status, reason = "review", "Qwen importance thresholds are not calibrated"
        results[status].append(
            {
                **article,
                "category": s["category"],
                "secondary_category": s["secondary_category"],
                "best_relevant_category": s["best_relevant_category"],
                "relevance_prob": round(s["relevance_prob"], 4),
                "peak": round(s["peak"], 4),
                "semantic_score": round(s["semantic_score"], 4),
                "category_margin": round(s["category_margin"], 4),
                "classification_uncertain": s["category_margin"] < 0.02,
                "importance_model": identity["model_id"],
                "importance_calibrated": calibrated,
                "irrelevant_category": s["irrelevant_category"],
                "irrelevant_score": round(s["irrelevant_score"], 4),
                "semantic_margin": round(s["semantic_margin"], 4),
                "status": status,
                "reason": reason,
                "category_scores": s["category_scores"],
                "irrelevant_scores": s["irrelevant_scores"],
            }
        )

    for group in results.values():
        group.sort(key=lambda x: x["relevance_prob"], reverse=True)

    print(f"[SEMANTIC] 전체: {len(articles)}개")
    print(f"[PASS] {len(results['passed'])}개")
    print(f"[REVIEW] {len(results['review'])}개")
    print(f"[DROP] {len(results['dropped'])}개")

    if show_all:
        print_results(results)
    return results


def print_results(results):
    """passed / review / dropped 전체를 사람이 보기 좋게 출력."""
    labels = {"passed": "PASS", "review": "REVIEW", "dropped": "DROP"}
    for key in ("passed", "review", "dropped"):
        items = results[key]
        print(f"\n===== {labels[key]} ({len(items)}) =====")
        for a in items:
            title = (a.get("title") or "(제목 없음)").strip()
            print(
                f"[{labels[key]}] {title[:80]}\n"
                f"    분류={a['category']} (관련최고={a['best_relevant_category']}) "
                f"prob={a['relevance_prob']:.2f} margin={a['semantic_margin']:+.3f} "
                f"peak={a['peak']:.3f}\n"
                f"    사유={a['reason']}"
            )


def calibration_path():
    return Path(
        os.getenv("GEOPULSE_SEMANTIC_CALIBRATION_PATH")
        or runtime.MODEL_CACHE_DIR / "semantic_filter_calibration.json"
    )


def _validated_calibration(payload, expected, source):
    def reject(reason):
        print(f"[CALIBRATION] importance path={source} status={reason}", flush=True)
        return None

    if not isinstance(payload, dict) or payload.get("schema_version", 1) != 1:
        return reject("invalid_format")
    if payload.get("identity") != expected:
        actual = payload.get("identity")
        fields = [k for k in expected if not isinstance(actual, dict) or actual.get(k) != expected[k]]
        return reject(f"identity_mismatch fields={','.join(fields) or 'extra_fields'}")
    if "document_identity" in payload and payload["document_identity"] != qwen_embedding.model_identity(
        "importance_document", prompt_role="Document"
    ):
        return reject("document_identity_mismatch")
    if payload.get("deployment_ready") is not True:
        return reject("not_deployment_ready")
    thresholds = payload.get("thresholds")
    required = ("pass_prob", "drop_prob", "min_margin", "floor", "min_peak", "min_title_words")
    if not isinstance(thresholds, dict) or any(
        type(thresholds.get(key)) not in (float, int)
        or (isinstance(thresholds[key], float) and not math.isfinite(thresholds[key]))
        for key in required
    ):
        return reject("invalid_thresholds")
    if not (
        0 <= thresholds["pass_prob"] <= 1
        and -1 <= thresholds["drop_prob"] <= thresholds["pass_prob"]
        and -1 <= thresholds["floor"] <= 1
        and -2 <= thresholds["min_margin"] <= 2
        and thresholds["min_peak"] >= 0
        and type(thresholds["min_title_words"]) is int and thresholds["min_title_words"] >= 0
    ):
        return reject("invalid_threshold_range")
    print(
        f"[CALIBRATION] importance path={source} status=loaded model={expected['model_id']} "
        f"pass_prob={thresholds['pass_prob']} min_margin={thresholds['min_margin']}",
        flush=True,
    )
    return payload


def load_calibration(path=None):
    target = Path(path) if path is not None else calibration_path()
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        reason = "missing" if isinstance(exc, FileNotFoundError) else type(exc).__name__
        print(f"[CALIBRATION] importance path={target} status={reason}", flush=True)
        return None
    return _validated_calibration(payload, qwen_embedding.model_identity("importance_query"), target)


# 기존 semantic_filter 함수와의 호환성 유지
def semantic_filter(articles, pass_prob=0.60, min_margin=None, **kwargs):
    return analyze_news(
        articles, pass_prob=pass_prob, min_margin=min_margin, **kwargs
    )["passed"]


# ---------------------------------------------------------------------------
# 평가 / 임계값 튜닝
# ---------------------------------------------------------------------------
def tune_thresholds(labeled, recall_weight=1.0):
    """
    labeled: [(article_dict, True/False), ...]  True = 중요 뉴스
    passed 를 양성으로 보고 F-beta(beta=recall_weight)가 최대인 임계값을 탐색.
    review 는 사람이 확인하므로 양성에 포함하지 않는다.
    권장: 직접 라벨링한 100~300건이면 충분.
    """
    articles = [a for a, _ in labeled]
    y = np.array([bool(l) for _, l in labeled])
    scored = score_articles(articles)

    prob = np.array([s["relevance_prob"] for s in scored])
    margin = np.array([s["semantic_margin"] for s in scored])
    beta2 = recall_weight ** 2

    best = None
    for pp in np.arange(0.30, 0.96, 0.05):
        for mm in (-0.02, 0.0, 0.01, BGE_MIN_MARGIN, DEFAULT_MIN_MARGIN, 0.03, 0.05):
            pred = (prob >= pp) & (margin >= mm)
            tp = int((pred & y).sum())
            fp = int((pred & ~y).sum())
            fn = int((~pred & y).sum())
            precision = tp / (tp + fp) if tp + fp else 0.0
            recall = tp / (tp + fn) if tp + fn else 0.0
            denom = beta2 * precision + recall
            f = (1 + beta2) * precision * recall / denom if denom else 0.0
            if best is None or f > best["f_beta"]:
                best = {
                    "pass_prob": round(float(pp), 2),
                    "min_margin": mm,
                    "precision": round(precision, 3),
                    "recall": round(recall, 3),
                    "f_beta": round(f, 3),
                }
    print("[TUNE] 최적 임계값:", best)
    return best
