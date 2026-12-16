"""WPT API contract tests without live requests."""

import unittest
from unittest.mock import Mock, patch

from cross_engine_cache import Cache
from cross_engine_interop import interop


def file(name, *codes):
    return {
        "test": "/css/" + name,
        "legacy_status": [
            {"status": code, "passes": 0, "total": 0} if isinstance(code, str) else code
            for code in codes
        ],
    }


class InteropTests(unittest.TestCase):
    def setUp(self):
        self.runs = [
            dict(
                id=i,
                browser_name=name,
                browser_version="1",
                os_name="Linux",
                revision="abc",
                labels=["experimental", "master"],
                time_start="2026-01-01",
            )
            for i, name in enumerate(["chrome", "firefox", "safari"], 1)
        ]
        # Deliberately different from both selection and display order.
        self.search = {"runs": list(reversed(self.runs)), "results": []}
        self.fetch = self.enterContext(
            patch("cross_engine_interop._fetch", side_effect=[self.runs, self.search])
        )
        self.cache = Mock(spec=Cache)
        self.cache.get.return_value = None

    def compare(self, path="css/", limit=20):
        return interop(["gecko", "webkit", "blink"], path, limit, self.cache)

    def test_alignment_shared_coverage_and_ranking(self):
        self.search["results"] = [
            file("a.html", "P", "P", "P"),
            file("b.html", "S", "P", ""),
            file("c.html", "P", "F", "F"),
            file("d.html", "T", "C", "E"),
            file("e.html", "PF", None, "?"),
        ]
        gecko, webkit, blink = self.compare(limit=1)
        self.assertIn("aligned=true", self.fetch.call_args_list[0].args[0])
        self.assertIn("run_ids=1,2,3", self.fetch.call_args.args[0])
        self.assertEqual(gecko.data["shared"], 3)
        self.assertEqual(gecko.data["shared_passes"], 1)
        self.assertEqual(gecko.data["disagreements"], 2)
        self.assertEqual(gecko.data["outcomes"]["CRASH"], 1)
        self.assertEqual(webkit.data["outcomes"]["TIMEOUT"], 1)
        self.assertEqual(blink.data["outcomes"]["ERROR"], 1)
        self.assertEqual(blink.data["outcomes"]["MISSING"], 1)
        self.assertEqual(blink.data["outcomes"]["UNKNOWN"], 1)
        self.assertEqual(len(gecko.rows), 1)
        self.assertEqual(gecko.rows[0].path, "/css/c.html")
        self.assertTrue(gecko.rows[0].extra["disagreement"])
        self.assertEqual(gecko.rows[0].extra["file_status"], "FAIL")
        self.assertEqual(webkit.rows[0].extra["file_status"], "PASS")
        self.assertIsNone(webkit.rows[0].extra["subtests_total"])
        self.cache.put.assert_not_called()

    def test_zero_subtests_passed_and_exact_path(self):
        ok = {"status": "O", "passes": 1, "total": 1}
        self.search["results"] = [
            file("a.html?1", ok, {**ok, "passes": 0}, ok),
            file("a.html-other", "P", "P", "P"),
        ]
        gecko, *_ = self.compare("/css/a.html")
        self.assertEqual(gecko.data["matched"], 1)
        self.assertEqual(gecko.data["shared_passes"], 0)
        self.assertEqual(gecko.rows[0].extra["subtests_passed"], 0)
        self.assertIn("0/1 subtests", gecko.rows[0].text)
        self.cache.get.return_value = (self.cache.put.call_args.args[1], 13)
        gecko, *_ = self.compare("/css/a.html")
        self.assertIn("13s", gecko.notes[-1])

    def test_unknown_coverage(self):
        self.search["results"] = [file("a", "O", {"status": "O"}, "S")]
        gecko, *_ = self.compare()
        self.assertIsNone(gecko.data["shared_passes"])
        self.assertIsNone(gecko.rows[0].extra["disagreement"])
        self.assertIn("unknown", gecko.rows[0].text)

    def test_pinned_runs(self):
        results = interop(["gecko"], "css", 1, self.cache, (3, 2, 1))
        self.assertIsNone(results[0].error)
        self.assertIn(
            "run_id=3&run_id=2&run_id=1", self.fetch.call_args_list[0].args[0]
        )

    def test_pinned_mismatch(self):
        results = interop(["gecko"], "css", 1, self.cache, (3, 2, 4))
        self.assertIn("different run IDs", results[0].error)
        self.cache.put.assert_not_called()

    def test_empty(self):
        for result in self.compare():
            self.assertFalse(result.error)
            self.assertIn("no matching", result.summary)

    def test_unaligned(self):
        self.runs[0]["revision"] = "def"
        for result in self.compare():
            self.assertIn("unaligned", result.error)
        self.assertEqual(self.fetch.call_count, 1)
        self.cache.put.assert_not_called()

    def test_wrong_runs(self):
        self.search["runs"] = [{"id": 4}, {"id": 2}, {"id": 1}]
        for result in self.compare():
            self.assertIn("run IDs", result.error)
