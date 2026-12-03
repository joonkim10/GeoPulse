
import json
import uuid
import re
import requests
import feedparser

from pathlib import Path
from collections import Counter
from datetime import datetime, timezone
from calendar import timegm
from urllib.parse import (
    urlsplit,
    urlunsplit,
    parse_qsl,
    urlencode
)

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

HEADERS = {
    "User-Agent": "GeoPulse RSS Reader/1.0",
    "Accept": (
        "application/rss+xml, "
        "application/atom+xml, "
        "application/xml, text/xml"
    )
}


# ==========================================
# RSS SOURCES
# ==========================================

RSS_SOURCES = {

    # --------------------------------------
    # BBC
    # --------------------------------------

    "BBC": {
        "top":
            "https://feeds.bbci.co.uk/news/rss.xml",

        "world":
            "https://feeds.bbci.co.uk/news/world/rss.xml",

        "business":
            "https://feeds.bbci.co.uk/news/business/rss.xml",

        "technology":
            "https://feeds.bbci.co.uk/news/technology/rss.xml",

        "environment":
            "https://feeds.bbci.co.uk/news/science_and_environment/rss.xml"
    },

    # --------------------------------------
    # AL JAZEERA
    # --------------------------------------

    "Al Jazeera": {
        "top":
            "https://www.aljazeera.com/xml/rss/all.xml"
    },

    # --------------------------------------
    # DEUTSCHE WELLE
    # --------------------------------------

    "DW": {
        "top":
            "https://rss.dw.com/xml/rss-en-all"
    },

    # --------------------------------------
    # CHANNEL NEWS ASIA
    # --------------------------------------

    "CNA": {
        "top":
            "https://www.channelnewsasia.com/api/v1/rss-outbound-feed?_format=xml",

        "asia":
            "https://www.channelnewsasia.com/api/v1/rss-outbound-feed?_format=xml&category=6511",

        "world":
            "https://www.channelnewsasia.com/api/v1/rss-outbound-feed?_format=xml&category=6311",

        "business":
            "https://www.channelnewsasia.com/api/v1/rss-outbound-feed?_format=xml&category=6936"
    },

    # --------------------------------------
    # CNBC
    # --------------------------------------

    "CNBC": {
        "top":
            "https://www.cnbc.com/id/100003114/device/rss/rss.html",

        "world":
            "https://www.cnbc.com/id/100727362/device/rss/rss.html",

        "business":
            "https://www.cnbc.com/id/10001147/device/rss/rss.html",

        "technology":
            "https://www.cnbc.com/id/19854910/device/rss/rss.html",

        "energy":
            "https://www.cnbc.com/id/19836768/device/rss/rss.html"
    },

    # --------------------------------------
    # TECHCRUNCH
    # --------------------------------------

    "TechCrunch": {
        "technology":
            "https://techcrunch.com/feed/"
    }
}


# ==========================================
# TEXT CLEANING
# ==========================================

def clean_text(text):

    if not text:
        return ""

    soup = BeautifulSoup(
        str(text),
        "html.parser"
    )

    for element in soup(["script", "style"]):
        element.decompose()

    text = soup.get_text(
        separator=" ",
        strip=True
    )

    text = re.sub(
        r"\s+",
        " ",
        text
    )

    return text.strip()


# ==========================================
# URL NORMALIZATION
# ==========================================

def normalize_url(url):

    if not url:
        return ""

    parts = urlsplit(url.strip())

    if parts.scheme.lower() not in {
        "http", "https"
    }:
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
        "guccounter"
    }

    parameters = parse_qsl(
        parts.query,
        keep_blank_values=True
    )

    filtered_parameters = []

    for key, value in parameters:

        lower_key = key.lower()

        if lower_key.startswith("utm_"):
            continue

        if lower_key in tracking_parameters:
            continue

        filtered_parameters.append(
            (key, value)
        )

    query = urlencode(
        sorted(filtered_parameters)
    )

    normalized = urlunsplit((
        "https",
        parts.netloc.lower(),
        parts.path.rstrip("/") or "/",
        query,
        ""
    ))

    return normalized


# ==========================================
# DATE PROCESSING
# ==========================================

def get_published_date(entry):

    published = entry.get(
        "published_parsed"
    )

    if published is None:
        published = entry.get(
            "updated_parsed"
        )

    if published is None:
        return None

    try:

        timestamp = timegm(published)

        date = datetime.fromtimestamp(
            timestamp,
            tz=timezone.utc
        )

        return date

    except (
        ValueError,
        TypeError,
        OverflowError,
        OSError
    ):

        return None


def is_recent(date):

    if date is None:
        return False

    now = datetime.now(
        timezone.utc
    )

    age_hours = (
        now - date
    ).total_seconds() / 3600

    return (
        -1 <= age_hours
        <= MAX_ARTICLE_AGE_HOURS
    )


# ==========================================
# TOPIC EXTRACTION
# ==========================================

def extract_topics(entry, feed_category):

    topics = []

    if feed_category != "top":
        topics.append(feed_category)

    for tag in entry.get("tags", []):

        topic = clean_text(
            tag.get("term", "")
        )

        if topic:
            topics.append(topic.lower())

    # 중복 태그 제거
    return list(
        dict.fromkeys(topics)
    )


# ==========================================
# ARTICLE CONVERSION
# ==========================================

def build_article(
    entry,
    publisher,
    feed_category
):

    title = clean_text(
        entry.get("title", "")
    )

    url = normalize_url(
        entry.get("link", "")
    )

    if not title or not url:
        return None

    published_at = get_published_date(
        entry
    )

    if not is_recent(published_at):
        return None

    summary = clean_text(
        entry.get("summary")
        or entry.get("description")
        or ""
    )

    topics = extract_topics(
        entry,
        feed_category
    )

    # URL 기반 고정 UUID 생성
    article_id = str(
        uuid.uuid5(
            uuid.NAMESPACE_URL,
            url
        )
    )

    return {

        "uuid": article_id,

        "title": title,

        "published_at": (
            published_at.isoformat()
        ),

        "publisher": publisher,

        "topics": topics,

        "countries": [],

        "languages": ["en"],

        "original_url": url,

        "incipit": summary[:2000],

        "body": ""
    }


# ==========================================
# RSS COLLECTION
# ==========================================

def fetch_rss(
    session,
    publisher,
    category,
    rss_url
):

    print(
        f"[RSS] {publisher} / "
        f"{category} 수집 중"
    )

    try:

        response = session.get(
            rss_url,
            timeout=REQUEST_TIMEOUT
        )

        response.raise_for_status()

        feed = feedparser.parse(
            response.content
        )

    except requests.RequestException as error:

        print(
            f"[ERROR] {publisher} / "
            f"{category}: {error}"
        )

        return []

    if not feed.entries:

        print(
            f"[WARNING] {publisher} / "
            f"{category}: No RSS entries"
        )

        return []

    print(
        f"[FOUND] {publisher} / "
        f"{category}: "
        f"{len(feed.entries)}개"
    )

    articles = []

    for entry in feed.entries:

        if len(articles) >= MAX_ARTICLES_PER_FEED:
            break

        try:

            article = build_article(
                entry,
                publisher,
                category
            )

        except (ValueError, TypeError) as error:

            print(
                f"[SKIP] Invalid article: {error}"
            )

            continue

        if article is not None:

            articles.append(article)

    return articles


# ==========================================
# DUPLICATE PROCESSING
# ==========================================

def merge_duplicate(existing, incoming):

    # 다른 RSS 채널에서 발견된 토픽 통합
    existing["topics"] = list(
        dict.fromkeys(
            existing["topics"]
            + incoming["topics"]
        )
    )

    # 더 긴 요약 사용
    if len(incoming["incipit"]) > len(
        existing["incipit"]
    ):

        existing["incipit"] = (
            incoming["incipit"]
        )


# ==========================================
# SOURCE BALANCING
# ==========================================

def balance_sources(
    grouped_articles,
    max_articles
):

    result = []

    positions = {
        publisher: 0
        for publisher in grouped_articles
    }

    # 언론사별로 하나씩 순환하며 선택
    while len(result) < max_articles:

        added = False

        for publisher, articles in (
            grouped_articles.items()
        ):

            position = positions[publisher]

            if position >= len(articles):
                continue

            result.append(
                articles[position]
            )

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
    max_articles=MAX_TOTAL_ARTICLES
):

    if max_articles <= 0:
        return []

    grouped_articles = {}

    duplicate_count = 0

    with requests.Session() as session:

        session.headers.update(
            HEADERS
        )

        for publisher, feeds in (
            RSS_SOURCES.items()
        ):

            print(
                f"\n===== {publisher.upper()} ====="
            )

            source_articles = {}

            for category, rss_url in (
                feeds.items()
            ):

                articles = fetch_rss(
                    session,
                    publisher,
                    category,
                    rss_url
                )

                new_count = 0

                for article in articles:

                    url = article["original_url"]

                    if url in source_articles:

                        merge_duplicate(
                            source_articles[url],
                            article
                        )

                        duplicate_count += 1

                        continue

                    source_articles[url] = article

                    new_count += 1

                print(
                    f"[COLLECTED] "
                    f"{publisher} / {category}: "
                    f"{new_count}개"
                )

            articles = list(
                source_articles.values()
            )

            # 언론사별 최신 기사 우선
            articles.sort(
                key=lambda article: (
                    article["published_at"]
                ),
                reverse=True
            )

            articles = articles[
                :MAX_ARTICLES_PER_SOURCE
            ]

            grouped_articles[publisher] = (
                articles
            )

            print(
                f"[SOURCE TOTAL] "
                f"{publisher}: "
                f"{len(articles)}개"
            )

    # 특정 언론사의 과도한 비중 방지
    all_articles = balance_sources(
        grouped_articles,
        max_articles
    )

    # 동일 URL 최종 중복 검사
    unique_articles = {}

    for article in all_articles:

        url = article["original_url"]

        if url in unique_articles:

            merge_duplicate(
                unique_articles[url],
                article
            )

            duplicate_count += 1

        else:

            unique_articles[url] = article

    all_articles = list(
        unique_articles.values()
    )

    # 전체 기사 최신순 정렬
    all_articles.sort(
        key=lambda article: (
            article["published_at"]
        ),
        reverse=True
    )

    # ======================================
    # COLLECTION STATISTICS
    # ======================================

    source_counts = Counter(
        article["publisher"]
        for article in all_articles
    )

    print("\n===== COLLECTION SUMMARY =====")

    for publisher in RSS_SOURCES:

        count = source_counts.get(
            publisher,
            0
        )

        print(
            f"[SOURCE] "
            f"{publisher}: {count}개"
        )

    print(
        f"[DUPLICATES] "
        f"{duplicate_count}개"
    )

    print(
        f"[SOURCES] "
        f"{len(source_counts)}개"
    )

    print(
        f"[COLLECTED] "
        f"{len(all_articles)}개"
    )

    return all_articles


# ==========================================
# SAVE NEWS
# ==========================================

def save_news(
    articles,
    filename="news.json"
):

    RAW_DIR.mkdir(
        parents=True,
        exist_ok=True
    )

    path = RAW_DIR / filename

    with open(
        path,
        "w",
        encoding="utf-8"
    ) as file:

        json.dump(
            articles,
            file,
            ensure_ascii=False,
            indent=4
        )

    print(f"[SAVE] {path}")


# ==========================================
# STANDALONE EXECUTION
# ==========================================

if __name__ == "__main__":

    articles = fetch_news()

    save_news(
        articles,
        "news.json"
    )