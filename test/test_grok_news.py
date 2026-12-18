import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

from collectors import news


def article_payload(url, published_at=None, publisher="Example News"):
    return {
        "title": "Verified news headline",
        "published_at": published_at or datetime.now(timezone.utc).isoformat(),
        "publisher": publisher,
        "topics": ["world"],
        "countries": ["Exampleland"],
        "languages": ["en"],
        "original_url": url,
        "incipit": "A short factual summary.",
    }


def api_response(articles, citations):
    return {
        "status": "completed",
        "citations": citations,
        "output": [{
            "type": "message",
            "content": [{
                "type": "output_text",
                "text": json.dumps({"articles": articles}),
                "annotations": [],
            }],
        }],
    }


class GrokNewsTests(unittest.TestCase):
    @patch.dict(os.environ, {"XAI_API_KEY": "test-key"})
    @patch("collectors.news.requests.post")
    def test_fetch_uses_web_search_and_keeps_only_recent_cited_urls(self, post):
        recent_url = "https://news.example.com/current-story?utm_source=test"
        old_url = "https://news.example.com/old-story"
        response = Mock()
        response.json.return_value = api_response(
            [
                article_payload(recent_url),
                article_payload(
                    old_url,
                    (datetime.now(timezone.utc) - timedelta(days=5)).isoformat(),
                ),
                article_payload("https://uncited.example.com/story"),
            ],
            ["https://news.example.com/current-story"],
        )
        post.return_value = response

        articles = news.fetch_grok_news(
            {"BBC": {"world": "https://example.com/rss"}},
            max_articles=3,
        )

        self.assertEqual(len(articles), 1)
        self.assertEqual(
            articles[0]["original_url"],
            "https://news.example.com/current-story",
        )
        self.assertEqual(articles[0]["languages"], ["en"])
        self.assertEqual(articles[0]["body"], "")
        args, kwargs = post.call_args
        self.assertEqual(args[0], "https://api.x.ai/v1/responses")
        self.assertEqual(
            kwargs["json"]["tools"],
            [{"type": "web_search"}],
        )
        self.assertEqual(kwargs["json"]["model"], news.GROK_MODEL)
        self.assertNotIn("test-key", repr(kwargs["json"]))
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer test-key")

    @patch.dict(os.environ, {"XAI_API_KEY": ""})
    @patch("collectors.news.requests.post")
    def test_missing_key_skips_grok_without_calling_external_api(self, post):
        self.assertEqual(
            news.fetch_grok_news({"BBC": {"world": "https://example.com/rss"}}),
            [],
        )
        post.assert_not_called()

    @patch.dict(os.environ, {"XAI_API_KEY": "test-key"})
    @patch("collectors.news.requests.post")
    def test_search_failure_returns_no_grok_items_for_rss_fallback(self, post):
        post.side_effect = news.requests.Timeout("mock timeout")
        self.assertEqual(
            news.fetch_grok_news({"BBC": {"world": "https://example.com/rss"}}),
            [],
        )

    @patch("collectors.news.fetch_grok_news")
    @patch("collectors.news.fetch_rss")
    @patch("collectors.news.select_rss_sources")
    @patch("collectors.news.requests.Session")
    def test_fetch_news_merges_grok_results_and_deduplicates_rss(
        self,
        session_class,
        select_sources,
        fetch_rss,
        fetch_grok,
    ):
        now = datetime.now(timezone.utc).isoformat()
        shared_url = "https://news.example.com/shared-story"
        rss_article = {
            "uuid": "rss-id",
            "title": "RSS headline",
            "published_at": now,
            "publisher": "BBC",
            "topics": ["world"],
            "countries": [],
            "languages": ["en"],
            "original_url": shared_url,
            "incipit": "RSS summary",
            "body": "",
        }
        grok_duplicate = article_payload(
            shared_url,
            publisher="BBC",
        )
        grok_duplicate["incipit"] = "A longer Grok summary."
        grok_only = article_payload(
            "https://wire.example.com/other-story",
            publisher="Wire News",
        )
        select_sources.return_value = {
            "BBC": {"world": "https://example.com/rss"},
        }
        fetch_rss.return_value = [rss_article]
        fetch_grok.return_value = [grok_duplicate, grok_only]
        session = Mock()
        session_class.return_value.__enter__.return_value = session

        articles = news.fetch_news(
            max_articles=10,
            selected_feed_ids=["BBC:world"],
        )

        self.assertEqual(len(articles), 2)
        merged = next(item for item in articles if item["original_url"] == shared_url)
        self.assertIn("world", merged["topics"])
        self.assertEqual(merged["incipit"], "A longer Grok summary.")
        self.assertEqual(
            sum(item["original_url"] == shared_url for item in articles),
            1,
        )
        fetch_grok.assert_called_once()

    @patch("collectors.news.fetch_grok_news")
    @patch("collectors.news.fetch_rss")
    @patch("collectors.news.select_rss_sources")
    @patch("collectors.news.requests.Session")
    def test_fetch_news_skips_grok_when_disabled(
        self,
        session_class,
        select_sources,
        fetch_rss,
        fetch_grok,
    ):
        article = {
            "uuid": "rss-id",
            "title": "RSS headline",
            "published_at": datetime.now(timezone.utc).isoformat(),
            "publisher": "BBC",
            "topics": ["world"],
            "countries": [],
            "languages": ["en"],
            "original_url": "https://news.example.com/rss-story",
            "incipit": "RSS summary",
            "body": "",
        }
        select_sources.return_value = {
            "BBC": {"world": "https://example.com/rss"},
        }
        fetch_rss.return_value = [article]
        session_class.return_value.__enter__.return_value = Mock()

        articles = news.fetch_news(
            selected_feed_ids=["BBC:world"],
            use_grok=False,
        )

        self.assertEqual(articles, [article])
        fetch_grok.assert_not_called()


if __name__ == "__main__":
    unittest.main()
