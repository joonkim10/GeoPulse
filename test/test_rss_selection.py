import unittest

from collectors.news import RSS_SOURCES, select_rss_sources


class RSSSelectionTests(unittest.TestCase):
    def test_none_selects_all_configured_feeds(self):
        selected = select_rss_sources()
        self.assertEqual(selected, RSS_SOURCES)
        self.assertEqual(
            sum(len(feeds) for feeds in selected.values()),
            17,
        )

    def test_selects_only_requested_feed_ids(self):
        selected = select_rss_sources(["BBC:world", "CNA:business"])
        self.assertEqual(
            selected,
            {
                "BBC": {"world": RSS_SOURCES["BBC"]["world"]},
                "CNA": {"business": RSS_SOURCES["CNA"]["business"]},
            },
        )

    def test_rejects_empty_selection(self):
        with self.assertRaises(ValueError):
            select_rss_sources([])

    def test_rejects_unknown_feed_ids(self):
        with self.assertRaises(ValueError):
            select_rss_sources(["Unknown:feed"])


if __name__ == "__main__":
    unittest.main()
