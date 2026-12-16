"""Offline fixtures for timeline evidence and public issue references."""

import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from cross_engine_cache import Cache
from cross_engine_history import bugs, timeline


def commit(message, date="2020-01-02"):
    return {
        "sha": "abc",
        "html_url": "https://github.com/example",
        "commit": {"message": message, "committer": {"date": date}},
    }


class ResearchTests(unittest.TestCase):
    def setUp(self):
        self.fetch = self.enterContext(patch("cross_engine_history._fetch"))
        self.cache = Cache(False)
        self.dataset = {
            "features": {
                "resize-observer": {
                    "name": "Resize observer",
                    "status": {"support": {"firefox": "69"}},
                }
            },
            "browsers": {
                "firefox": {"releases": [{"version": "69", "date": "2019-09-03"}]}
            },
        }

    def test_milestones_and_evidence(self):
        self.fetch.side_effect = [
            self.dataset,
            {"items": [commit("Mention ResizeObserver", "2013-02-14")]},
            {
                "items": [
                    commit("Revert Enable ResizeObserver by default"),
                    commit("Enable ResizeObserver tests by default"),
                    commit("Enable ResizeObserver by default", "2019-08-01"),
                ]
            },
        ]
        result = timeline("gecko", "ResizeObserver", 10, self.cache)
        self.assertEqual(
            [r.kind for r in result.rows], ["mention", "enablement", "support"]
        )
        self.assertEqual(result.rows[1].extra["date"], "2019-08-01")
        self.assertEqual(result.rows[2].extra["version"], "69")
        self.assertEqual(result.rows[2].extra["date"], "2019-09-03")
        self.assertIn("order=asc", self.fetch.call_args.args[0])

    def test_ambiguous(self):
        self.dataset["features"]["resize-observer-v2"] = {}
        self.fetch.side_effect = [self.dataset, {"items": []}, {"items": []}]
        result = timeline("gecko", "resize", 10, self.cache)
        self.assertFalse(result.rows)
        self.assertEqual(len(result.data["candidates"]), 2)

    def test_unknown_date_and_partial(self):
        self.dataset["browsers"] = {}
        self.fetch.side_effect = [
            self.dataset,
            OSError("offline"),
            {"items": [commit("Enable something unrelated by default")]},
        ]
        result = timeline("gecko", "Resize Observer", 10, self.cache)
        self.assertTrue(result.data["partial"])
        self.assertEqual(len(result.rows), 1)
        self.assertIsNone(result.rows[0].extra["date"])

    def test_bugzilla(self):
        self.fetch.return_value = {
            "bugs": [
                dict(
                    id=1,
                    status="NEW",
                    summary="ResizeObserver",
                    last_change_time="2025-12-24T00:00:00Z",
                )
            ]
        }
        for engine in ("webkit", "gecko"):
            result = bugs(engine, "ResizeObserver", "2025-12-01", 1, self.cache)
            self.assertIn("last_change_time=2025-12-01", self.fetch.call_args.args[0])
            self.assertEqual(result.rows[0].extra["status"], "NEW")
            self.assertEqual(result.rows[0].extra["date"], "2025-12-24")

    def test_chromium_incomplete(self):
        self.fetch.return_value = {
            "items": [
                commit(
                    "ResizeObserver subject\ncrbug.com/123\n"
                    "Bug: 123, chromium:456, v8:888\nFixed: 789"
                )
            ]
        }
        result = bugs("blink", "ResizeObserver", "2025-01-01", 10, self.cache)
        self.assertTrue(result.data["partial"])
        self.assertIn("issues.chromium.org", result.data["tracker"])
        self.assertEqual([r.extra["id"] for r in result.rows], ["123", "456", "789"])
        self.assertIsNone(result.rows[0].extra["status"])
        self.assertIsNone(result.rows[0].extra["title"])
        self.assertIn(
            "committer-date:>=2025-01-01",
            parse_qs(urlsplit(self.fetch.call_args.args[0]).query)["q"][0],
        )

    def test_chromium_rate_limit(self):
        self.fetch.side_effect = RuntimeError("rate limited")
        result = bugs("chromium", "WebGPU", "", 3, self.cache)
        self.assertIn("rate limited", result.error)
        self.assertIn("tracker", result.data)

    def test_mention_after_release_is_flagged(self):
        self.fetch.side_effect = [
            self.dataset,
            {"items": [commit("ResizeObserver")]},
            {"items": []},
        ]
        result = timeline("gecko", "ResizeObserver", 10, self.cache)
        self.assertTrue(any("postdates" in note for note in result.notes))
