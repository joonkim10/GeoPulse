import json
import os
import re
import uuid
from calendar import timegm
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

import feedparser
import requests
from bs4 import BeautifulSoup


# ==========================================
# CONFIG
# ==========================================

BASE_DIR = Path(__file__).resolve().parent.parent
RAW_DIR = BASE_DIR / "data" / "raw"

MAX_TOTAL_ARTICLES = 1000
MAX_ARTICLES_PER_SOURCE = 250
MAX_ARTICLES_PER_FEED = 2000

MAX_ARTICLE_AGE_DAYS = 3

MAX_ARTICLE_AGE_HOURS = MAX_ARTICLE_AGE_DAYS * 24

REQUEST_TIMEOUT = 20
GROK_REQUEST_TIMEOUT = 90
GROK_MODEL = os.getenv("GEOPULSE_GROK_MODEL", "grok-4.7")
MAX_GROK_ARTICLES = 20
MAX_RSS_BODY_CHARS = 30000
MAX_BODY_FETCHES_PER_RUN = 20
MAX_BODY_RESPONSE_BYTES = 1500000
MAX_FETCHED_BODY_CHARS = 15000
BODY_REQUEST_TIMEOUT = (3, 5)

TRUSTED_ARTICLE_DOMAINS = {
    "bbc.com",
    "bbc.co.uk",
    "aljazeera.com",
    "dw.com",
    "channelnewsasia.com",
    "cnbc.com",
    "techcrunch.com",
}
PAYWALL_MARKERS = (
    "subscribe to continue reading",
    "subscribe to read the full story",
    "already a subscriber",
    "subscription required to read",
    "register to continue reading",
)

HEADERS = {
    "User-Agent": "GeoPulse RSS Reader/1.0",
    "Accept": ("application/rss+xml, application/atom+xml, application/xml, text/xml"),
}


# ==========================================
# RSS SOURCES
# ==========================================

RSS_SOURCES = {
    # --------------------------------------
    # BBC
    # --------------------------------------
    "BBC": {
        "top": "https://feeds.bbci.co.uk/news/rss.xml",
        "world": "https://feeds.bbci.co.uk/news/world/rss.xml",
        "business": "https://feeds.bbci.co.uk/news/business/rss.xml",
        "technology": "https://feeds.bbci.co.uk/news/technology/rss.xml",
        "environment": "https://feeds.bbci.co.uk/news/science_and_environment/rss.xml",
    },
    # --------------------------------------
    # AL JAZEERA
    # --------------------------------------
    "Al Jazeera": {"top": "https://www.aljazeera.com/xml/rss/all.xml"},
    # --------------------------------------
    # DEUTSCHE WELLE
    # --------------------------------------
    "DW": {"top": "https://rss.dw.com/xml/rss-en-all"},
    # --------------------------------------
    # CHANNEL NEWS ASIA
    # --------------------------------------
    "CNA": {
        "top": "https://www.channelnewsasia.com/api/v1/rss-outbound-feed?_format=xml",
        "asia": "https://www.channelnewsasia.com/api/v1/rss-outbound-feed?_format=xml&category=6511",
        "world": "https://www.channelnewsasia.com/api/v1/rss-outbound-feed?_format=xml&category=6311",
        "business": "https://www.channelnewsasia.com/api/v1/rss-outbound-feed?_format=xml&category=6936",
    },
    # --------------------------------------
    # CNBC
    # --------------------------------------
    "CNBC": {
        "top": "https://www.cnbc.com/id/100003114/device/rss/rss.html",
        "world": "https://www.cnbc.com/id/100727362/device/rss/rss.html",
        "business": "https://www.cnbc.com/id/10001147/device/rss/rss.html",
        "technology": "https://www.cnbc.com/id/19854910/device/rss/rss.html",
        "energy": "https://www.cnbc.com/id/19836768/device/rss/rss.html",
    },
    # --------------------------------------
    # TECHCRUNCH
    # --------------------------------------
    "TechCrunch": {"technology": "https://techcrunch.com/feed/"},
}


def select_rss_sources(selected_feed_ids=None):
    """Return the configured RSS feeds selected for a run."""
    if selected_feed_ids is None:
        return RSS_SOURCES

    selected = set(selected_feed_ids)
    if not selected:
        raise ValueError("Select at least one RSS feed")

    available = {
        f"{publisher}:{category}"
        for publisher, feeds in RSS_SOURCES.items()
        for category in feeds
    }
    unknown = selected - available
    if unknown:
        raise ValueError(
            "Unknown RSS feed IDs: "
            + ", ".join(sorted(unknown))
        )

    return {
        publisher: {
            category: url
            for category, url in feeds.items()
            if f"{publisher}:{category}" in selected
        }
        for publisher, feeds in RSS_SOURCES.items()
        if any(f"{publisher}:{category}" in selected for category in feeds)
    }


# ==========================================
# TEXT CLEANING
# ==========================================


def clean_text(text):
    if not text:
        return ""

    soup = BeautifulSoup(str(text), "html.parser")

    for element in soup(["script", "style"]):
        element.decompose()

    text = soup.get_text(separator=" ", strip=True)

    text = re.sub(r"\s+", " ", text)

    return text.strip()


# ==========================================
# URL NORMALIZATION
# ==========================================


def normalize_url(url):
    if not url:
        return ""

    parts = urlsplit(url.strip())

    if parts.scheme.lower() not in {"http", "https"}:
        return ""

    if not parts.netloc:
        return ""

    tracking_parameters = {
        "fbclid",
        "gclid",
        "mc_cid",
        "mc_eid",
        "cmp",
        "ocid",
        "ref",
        "guccounter",
    }

    parameters = parse_qsl(parts.query, keep_blank_values=True)

    filtered_parameters = []

    for key, value in parameters:
        lower_key = key.lower()

        if lower_key.startswith("utm_"):
            continue

        if lower_key in tracking_parameters:
            continue

        filtered_parameters.append((key, value))

    query = urlencode(sorted(filtered_parameters))

    normalized = urlunsplit(
        ("https", parts.netloc.lower(), parts.path.rstrip("/") or "/", query, "")
    )

    return normalized


# ==========================================
# DATE PROCESSING
# ==========================================


def get_published_date(entry):
    published = entry.get("published_parsed")

    if published is None:
        published = entry.get("updated_parsed")

    if published is None:
        return None

    try:
        timestamp = timegm(published)

        date = datetime.fromtimestamp(timestamp, tz=timezone.utc)

        return date

    except (ValueError, TypeError, OverflowError, OSError):
        return None


def is_recent(date):
    if date is None:
        return False

    now = datetime.now(timezone.utc)

    age_hours = (now - date).total_seconds() / 3600

    return -1 <= age_hours <= MAX_ARTICLE_AGE_HOURS


# ==========================================
# TOPIC EXTRACTION
# ==========================================


def extract_topics(entry, feed_category):
    topics = []

    if feed_category != "top":
        topics.append(feed_category)

    for tag in entry.get("tags", []):
        topic = clean_text(tag.get("term", ""))

        if topic:
            topics.append(topic.lower())

    # 중복 태그 제거
    return list(dict.fromkeys(topics))


# ==========================================
# ARTICLE CONVERSION
# ==========================================


def build_article(entry, publisher, feed_category):
    title = clean_text(entry.get("title", ""))

    url = normalize_url(entry.get("link", ""))

    if not title or not url:
        return None

    published_at = get_published_date(entry)

    if not is_recent(published_at):
        return None

    summary = clean_text(entry.get("summary") or entry.get("description") or "")
    body_values = []
    content = entry.get("content") or []
    if isinstance(content, dict):
        content = [content]
    if isinstance(content, list):
        body_values.extend(
            item.get("value", "")
            for item in content
            if isinstance(item, dict)
        )
    if entry.get("content_encoded"):
        body_values.append(entry["content_encoded"])
    rss_body = max(
        (clean_text(value) for value in body_values),
        key=len,
        default="",
    )[:MAX_RSS_BODY_CHARS]
    if rss_body and summary and rss_body.casefold() == summary.casefold():
        rss_body = ""

    topics = extract_topics(entry, feed_category)

    # URL 기반 고정 UUID 생성
    article_id = str(uuid.uuid5(uuid.NAMESPACE_URL, url))

    return {
        "uuid": article_id,
        "title": title,
        "published_at": (published_at.isoformat()),
        "publisher": publisher,
        "topics": topics,
        "countries": [],
        "languages": ["en"],
        "original_url": url,
        "incipit": summary[:2000],
        "body": rss_body,
    }


def _trusted_public_article_url(url):
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").casefold().rstrip(".")
        if (
            parsed.scheme.casefold() != "https"
            or not host
            or parsed.username
            or parsed.password
            or parsed.port not in (None, 443)
        ):
            return False
    except ValueError:
        return False
    return any(
        host == domain or host.endswith("." + domain)
        for domain in TRUSTED_ARTICLE_DOMAINS
    )


def fetch_public_article_bodies(
    articles,
    max_requests=MAX_BODY_FETCHES_PER_RUN,
    session=None,
):
    """Fill blank bodies from a small allowlist of public publisher pages."""
    stats = {"attempted": 0, "fetched": 0, "skipped": 0, "failed": 0}
    request_limit = max(0, min(int(max_requests), MAX_BODY_FETCHES_PER_RUN))
    if session is None:
        with requests.Session() as client:
            return fetch_public_article_bodies(articles,max_requests=max_requests,session=client)
    session.headers.update({
        "User-Agent": "GeoPulse public article text fetcher/1.0",
        "Accept": "text/html,application/xhtml+xml",
    })
    try:
        from trafilatura import extract
    except ImportError:
        print("[BODY] trafilatura unavailable; using RSS summaries")
        return stats

    for article in articles:
        if stats["attempted"] >= request_limit:
            break
        if str(article.get("body") or "").strip():
            continue
        url = str(article.get("original_url") or "")
        if not _trusted_public_article_url(url):
            stats["skipped"] += 1
            continue

        stats["attempted"] += 1
        response = None
        try:
            response = session.get(
                url,
                timeout=BODY_REQUEST_TIMEOUT,
                allow_redirects=False,
                stream=True,
            )
            if response.status_code != 200:
                stats["skipped"] += 1
                continue
            content_type = str(
                response.headers.get("Content-Type", "")
            ).casefold()
            if "text/html" not in content_type and "application/xhtml+xml" not in content_type:
                stats["skipped"] += 1
                continue
            try:
                declared_size = int(response.headers.get("Content-Length", "0"))
            except (TypeError, ValueError):
                declared_size = 0
            if declared_size > MAX_BODY_RESPONSE_BYTES:
                stats["skipped"] += 1
                continue

            chunks = []
            size = 0
            for chunk in response.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                size += len(chunk)
                if size > MAX_BODY_RESPONSE_BYTES:
                    chunks = []
                    break
                chunks.append(chunk)
            if not chunks or size > MAX_BODY_RESPONSE_BYTES:
                stats["skipped"] += 1
                continue

            page_text = extract(
                b"".join(chunks),
                include_comments=False,
                include_tables=False,
                favor_precision=True,
            )
            body = clean_text(page_text or "")
            lower_body = body.casefold()
            if (
                len(body) < 250
                or any(marker in lower_body for marker in PAYWALL_MARKERS)
            ):
                stats["skipped"] += 1
                continue
            article["body"] = body[:MAX_FETCHED_BODY_CHARS]
            stats["fetched"] += 1
        except (requests.RequestException, OSError, ValueError) as error:
            stats["failed"] += 1
            print(f"[WARNING] Public article fetch failed: {type(error).__name__}")
        except Exception as error:
            # Extraction failures are non-fatal; the RSS summary remains usable.
            stats["failed"] += 1
            print(f"[WARNING] Article extraction failed: {type(error).__name__}")
        finally:
            if response is not None:
                response.close()

    print(
        "[BODY] "
        f"attempted={stats['attempted']} fetched={stats['fetched']} "
        f"skipped={stats['skipped']} failed={stats['failed']}"
    )
    return stats


# ==========================================
# RSS COLLECTION
# ==========================================


def fetch_rss(session, publisher, category, rss_url):
    print(f"[RSS] {publisher} / {category} 수집 중")

    try:
        response = session.get(rss_url, timeout=REQUEST_TIMEOUT)

        response.raise_for_status()

        feed = feedparser.parse(response.content)

    except requests.RequestException as error:
        print(f"[ERROR] {publisher} / {category}: {error}")

        return []

    if not feed.entries:
        print(f"[WARNING] {publisher} / {category}: No RSS entries")

        return []

    print(f"[FOUND] {publisher} / {category}: {len(feed.entries)}개")

    articles = []

    for entry in feed.entries:
        if len(articles) >= MAX_ARTICLES_PER_FEED:
            break

        try:
            article = build_article(entry, publisher, category)

        except (ValueError, TypeError) as error:
            print(f"[SKIP] Invalid article: {error}")

            continue

        if article is not None:
            articles.append(article)

    return articles


# ==========================================
# GROK WEB SEARCH
# ==========================================


def _grok_news_schema(max_articles):
    article_schema = {
        "type": "object",
        "properties": {
            "title": {"type": "string", "maxLength": 500},
            "published_at": {"type": "string", "format": "date-time"},
            "publisher": {"type": "string", "maxLength": 120},
            "topics": {
                "type": "array",
                "items": {"type": "string", "maxLength": 80},
                "maxItems": 12,
            },
            "countries": {
                "type": "array",
                "items": {"type": "string", "maxLength": 80},
                "maxItems": 12,
            },
            "languages": {
                "type": "array",
                "items": {"type": "string", "maxLength": 20},
                "maxItems": 4,
            },
            "original_url": {"type": "string", "format": "uri"},
            "incipit": {"type": "string", "maxLength": 2000},
        },
        "required": [
            "title",
            "published_at",
            "publisher",
            "topics",
            "countries",
            "languages",
            "original_url",
            "incipit",
        ],
        "additionalProperties": False,
    }
    return {
        "type": "object",
        "properties": {
            "articles": {
                "type": "array",
                "items": article_schema,
                "maxItems": max_articles,
            },
        },
        "required": ["articles"],
        "additionalProperties": False,
    }


def _response_text(response_data):
    text_parts = []
    for item in response_data.get("output", []):
        if item.get("type") != "message":
            continue
        for content in item.get("content", []):
            if content.get("type") == "output_text" and content.get("text"):
                text_parts.append(content["text"])
    if not text_parts:
        raise ValueError("Grok returned no text output")
    return "\n".join(text_parts)


def _response_citation_urls(response_data):
    citations = []
    for citation in response_data.get("citations", []):
        if isinstance(citation, str):
            citations.append(citation)
        elif isinstance(citation, dict) and citation.get("url"):
            citations.append(citation["url"])

    # Some Responses API-compatible clients expose URLs as content annotations.
    for item in response_data.get("output", []):
        for content in item.get("content", []):
            for annotation in content.get("annotations", []):
                if isinstance(annotation, dict) and annotation.get("url"):
                    citations.append(annotation["url"])

    return {
        normalize_url(url)
        for url in citations
        if normalize_url(url)
    }


def _parse_grok_date(value):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        published_at = datetime.fromisoformat(
            value.strip().replace("Z", "+00:00")
        )
    except ValueError:
        return None
    if published_at.tzinfo is None:
        published_at = published_at.replace(tzinfo=timezone.utc)
    return published_at.astimezone(timezone.utc)


def _clean_grok_articles(response_data, max_articles):
    if response_data.get("status") not in (None, "completed"):
        raise ValueError("Grok response did not complete")

    payload = json.loads(_response_text(response_data))
    candidates = payload.get("articles")
    if not isinstance(candidates, list):
        raise ValueError("Grok response has no article list")

    citation_urls = _response_citation_urls(response_data)
    articles = []
    seen_urls = set()

    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue

        title = clean_text(candidate.get("title", ""))[:500]
        publisher = clean_text(candidate.get("publisher", ""))[:120]
        url = normalize_url(candidate.get("original_url", ""))
        published_at = _parse_grok_date(candidate.get("published_at"))

        # Only keep article URLs that Grok actually encountered during search.
        if not title or not url or url not in citation_urls:
            continue
        if not publisher or published_at is None or not is_recent(published_at):
            continue
        if url in seen_urls:
            continue

        def clean_list(field, max_items, max_length):
            values = candidate.get(field, [])
            if not isinstance(values, list):
                return []
            cleaned = []
            for value in values:
                if not isinstance(value, str):
                    continue
                text = clean_text(value)[:max_length]
                if text and text not in cleaned:
                    cleaned.append(text)
                if len(cleaned) >= max_items:
                    break
            return cleaned

        topics = clean_list("topics", 12, 80)
        countries = clean_list("countries", 12, 80)
        languages = clean_list("languages", 4, 20) or ["en"]
        incipit = clean_text(candidate.get("incipit", ""))[:2000]

        articles.append({
            "uuid": str(uuid.uuid5(uuid.NAMESPACE_URL, url)),
            "title": title,
            "published_at": published_at.isoformat(),
            "publisher": publisher,
            "topics": topics,
            "countries": countries,
            "languages": languages,
            "original_url": url,
            "incipit": incipit,
            "body": "",
        })
        seen_urls.add(url)
        if len(articles) >= max_articles:
            break

    return articles


def grok_search(prompt, name, schema):
    """Shared xAI Responses transport. Retries belong to the calling stage."""
    api_key = os.getenv("XAI_API_KEY")
    if not api_key:
        raise RuntimeError("Missing xAI credentials")
    response = requests.post(
        "https://api.x.ai/v1/responses",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json={
            "model": GROK_MODEL,
            "input": [{"role": "user", "content": prompt}],
            "tools": [{"type": "web_search"}],
            "text": {"format": {"type": "json_schema", "name": name,
                                "strict": True, "schema": schema}},
            "include": ["no_inline_citations"],
            "store": False,
        },
        timeout=GROK_REQUEST_TIMEOUT,
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("Invalid search response")
    return payload


def grok_usage(payload):
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        usage = {}
    cost = usage.get("cost_in_usd_ticks")
    counts = {name: value if type(value) is int and value >= 0 else 0
              for name in ("input_tokens", "output_tokens")
              for value in (usage.get(name),)}
    return {**counts, "estimated_cost_usd": cost / 1e10
            if type(cost) in (float, int) and 0 <= cost < float("inf") else None}


def fetch_grok_news(rss_sources, max_articles=MAX_GROK_ARTICLES):
    """Supplement RSS results with recent articles found through Grok web search."""
    api_key = os.getenv("XAI_API_KEY")
    if not api_key:
        print("[GROK SKIP] XAI_API_KEY is not configured; continuing with RSS only")
        return []
    if max_articles <= 0:
        return []

    selected_topics = [
        f"{publisher}: {category}"
        for publisher, feeds in rss_sources.items()
        for category in feeds
    ]
    if not selected_topics:
        return []

    article_limit = min(max_articles, MAX_GROK_ARTICLES)
    prompt = (
        "Use web search to find up to "
        f"{article_limit} distinct, verifiable English-language news articles "
        f"published in the last {MAX_ARTICLE_AGE_DAYS} days. Focus on these "
        "selected news areas: "
        + ", ".join(selected_topics)
        + ". Prefer established news publishers and direct article pages. "
        "Only include a story when its publication date and article URL can be "
        "verified from the searched pages. Do not invent details or URLs. "
        "Use ISO 639-1 language codes and write a concise factual summary "
        "for each article in incipit. "
        "Return only the requested article data."
    )
    from pipeline.runtime import metric
    metric(grok=dict(api_calls=1,estimated_cost_usd=None))
    print(f"[API CALL] Grok web search ({GROK_MODEL})")
    try:
        payload=grok_search(prompt,"geopulse_news",_grok_news_schema(article_limit))
        metric(grok=dict(api_calls=1,**grok_usage(payload)))
        if payload.get("status", "completed") != "completed":
            raise ValueError("incomplete search")
        articles = _clean_grok_articles(payload, article_limit)
    except (requests.RequestException, ValueError, TypeError, json.JSONDecodeError) as error:
        print(f"[GROK ERROR] Web search failed; continuing with RSS ({type(error).__name__})")
        return []

    print(f"[GROK] Verified recent articles: {len(articles)}")
    return articles


# ==========================================
# DUPLICATE PROCESSING
# ==========================================


def merge_duplicate(existing, incoming):
    # 다른 RSS 채널에서 발견된 토픽 통합
    existing["topics"] = list(dict.fromkeys(existing["topics"] + incoming["topics"]))

    # 더 긴 요약 사용
    if len(incoming["incipit"]) > len(existing["incipit"]):
        existing["incipit"] = incoming["incipit"]


# ==========================================
# SOURCE BALANCING
# ==========================================


def balance_sources(grouped_articles, max_articles):
    result = []

    positions = {publisher: 0 for publisher in grouped_articles}

    # 언론사별로 하나씩 순환하며 선택
    while len(result) < max_articles:
        added = False

        for publisher, articles in grouped_articles.items():
            position = positions[publisher]

            if position >= len(articles):
                continue

            result.append(articles[position])

            positions[publisher] += 1

            added = True

            if len(result) >= max_articles:
                break

        if not added:
            break

    return result


# ==========================================
# MAIN NEWS COLLECTION
# ==========================================


def fetch_news(
    max_articles=MAX_TOTAL_ARTICLES,
    selected_feed_ids=None,
    use_grok=True,
):
    if max_articles <= 0:
        return []

    rss_sources = select_rss_sources(selected_feed_ids)
    grouped_articles = {}

    duplicate_count = 0

    with requests.Session() as session:
        session.headers.update(HEADERS)

        for publisher, feeds in rss_sources.items():
            print(f"\n===== {publisher.upper()} =====")

            source_articles = {}

            for category, rss_url in feeds.items():
                articles = fetch_rss(session, publisher, category, rss_url)

                new_count = 0

                for article in articles:
                    url = article["original_url"]

                    if url in source_articles:
                        merge_duplicate(source_articles[url], article)

                        duplicate_count += 1

                        continue

                    source_articles[url] = article

                    new_count += 1

                print(f"[COLLECTED] {publisher} / {category}: {new_count}개")

            articles = list(source_articles.values())

            # 언론사별 최신 기사 우선
            articles.sort(key=lambda article: (article["published_at"]), reverse=True)

            articles = articles[:MAX_ARTICLES_PER_SOURCE]

            grouped_articles[publisher] = articles

            print(f"[SOURCE TOTAL] {publisher}: {len(articles)}개")

    # Grok adds verified web-search results alongside the selected RSS feeds.
    if use_grok:
        grok_articles = fetch_grok_news(
            rss_sources,
            max_articles=min(max_articles, MAX_GROK_ARTICLES),
        )
    else:
        print("[GROK SKIP] Disabled for this run; collecting RSS only")
        grok_articles = []
    articles_by_url = {
        article["original_url"]: article
        for articles in grouped_articles.values()
        for article in articles
    }
    for article in grok_articles:
        publisher=" ".join(article["publisher"].split())
        article["publisher"]=next((p for p in grouped_articles if p.casefold()==publisher.casefold()),publisher)
        url = article["original_url"]
        if url in articles_by_url:
            merge_duplicate(articles_by_url[url], article)
            duplicate_count += 1
            continue
        grouped_articles.setdefault(article["publisher"], []).append(article)
        articles_by_url[url] = article

    for publisher, articles in grouped_articles.items():
        articles.sort(key=lambda article: article["published_at"], reverse=True)
        grouped_articles[publisher] = articles[:MAX_ARTICLES_PER_SOURCE]

    # 특정 언론사의 과도한 비중 방지
    all_articles = balance_sources(grouped_articles, max_articles)

    # 동일 URL 최종 중복 검사
    unique_articles = {}

    for article in all_articles:
        url = article["original_url"]

        if url in unique_articles:
            merge_duplicate(unique_articles[url], article)

            duplicate_count += 1

        else:
            unique_articles[url] = article

    all_articles = list(unique_articles.values())

    # 전체 기사 최신순 정렬
    all_articles.sort(key=lambda article: (article["published_at"]), reverse=True)

    # ======================================
    # COLLECTION STATISTICS
    # ======================================

    source_counts = Counter(article["publisher"] for article in all_articles)

    print("\n===== COLLECTION SUMMARY =====")

    for publisher in grouped_articles:
        count = source_counts.get(publisher, 0)

        print(f"[SOURCE] {publisher}: {count}개")

    from pipeline.runtime import metric
    metric(duplicates=duplicate_count, sources=len(source_counts))
    print(f"[DUPLICATES] {duplicate_count}개")

    print(f"[SOURCES] {len(source_counts)}개")

    print(f"[COLLECTED] {len(all_articles)}개")

    return all_articles


# ==========================================
# SAVE NEWS
# ==========================================


def save_news(articles, filename="news.json"):
    from pipeline.runtime import output
    directory=output(RAW_DIR)
    directory.mkdir(parents=True,exist_ok=True)
    path=directory / filename

    with open(path, "w", encoding="utf-8") as file:
        json.dump(articles, file, ensure_ascii=False, indent=4)

    print(f"[SAVE] {path}")


# ==========================================
# STANDALONE EXECUTION
# ==========================================

if __name__ == "__main__":
    import sys

    sys.path.insert(
        0,
        str(Path(__file__).resolve().parent.parent)
    )

    from run_logging import run_with_file_logging

    def run_collection():
        articles = fetch_news()
        save_news(articles, "news.json")

    raise SystemExit(
        run_with_file_logging(
            run_collection,
            run_name="RSS collection"
        )
    )
