"""Offline tests: no network. Run with `python3 -m unittest discover -s tests`."""

import io
import json
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import chromium
import cross_engine


def _batch(status: str, payload: dict) -> bytes:
    """A Grimoire /batch envelope: outer 200, inner `status`."""
    return (
        "--batch_x\r\nContent-Type: application/http\r\n\r\n"
        f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\n\r\n"
        f"{json.dumps(payload)}\r\n--batch_x--\r\n"
    ).encode()


UNAUTH = _batch("401 Unauthorized", {"error": {"code": 401, "message": "no auth"}})


class FakeResponse(io.BytesIO):
    status = 200
    reason = "OK"

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def fake_urlopen(*bodies: bytes):
    it = iter(bodies)
    return mock.patch.object(
        chromium.urllib.request,
        "urlopen",
        side_effect=lambda *a, **k: FakeResponse(next(it)),
    )


class SendBatchTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(chromium.time, "sleep")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.boundaries: list[str] = []

    def build(self, boundary: str) -> tuple[str, str]:
        self.boundaries.append(boundary)
        return "https://example.invalid/batch", "body"

    def test_inner_401_is_retried_with_a_fresh_request(self):
        ok = _batch("200 OK", {"suggestions": []})
        with fake_urlopen(UNAUTH, ok):
            self.assertEqual(chromium._send_batch(self.build, 1), {"suggestions": []})
        self.assertEqual(len(self.boundaries), 2)
        self.assertNotEqual(self.boundaries[0], self.boundaries[1])

    def test_persistent_401_raises_instead_of_returning_empty(self):
        with fake_urlopen(*[UNAUTH] * 4), self.assertRaisesRegex(RuntimeError, "auth"):
            chromium._send_batch(self.build, 1)

    def test_other_errors_raise_without_retry(self):
        bad = _batch("400 Bad Request", {"error": {"code": 400, "message": "bad q"}})
        with fake_urlopen(bad), self.assertRaisesRegex(RuntimeError, "bad q"):
            chromium._send_batch(self.build, 1)
        self.assertEqual(len(self.boundaries), 1)

    def test_suggest_and_search_surface_the_error(self):
        with fake_urlopen(*[UNAUTH] * 4), self.assertRaises(RuntimeError):
            chromium.fetch_suggest("key", {}, 1)
        with fake_urlopen(*[UNAUTH] * 4), self.assertRaises(RuntimeError):
            chromium.fetch_search("key", {}, 1)


SEARCHFOX_DATA = {
    "*timedout*": False,
    "normal": {
        "Textual Occurrences": [
            {"path": "dom/a.cpp", "lines": [{"lno": 3, "line": "  x  "}]},
            {"path": "dom/a.cpp", "lines": [{"lno": 3, "line": "dup"}]},
        ],
        "Files": [{"path": "dom/a.cpp"}],
    },
    "third_party": {
        "Textual Occurrences": [
            {"path": "third_party/b.c", "lines": [{"lno": 1, "line": "y"}]}
        ]
    },
}


class SearchfoxRowsTest(unittest.TestCase):
    def test_rows_dedupe_strip_and_flag_vendored(self):
        rows = cross_engine.searchfox_rows(SEARCHFOX_DATA)
        self.assertEqual(
            [(r.path, r.line) for r in rows], [("dom/a.cpp", 3), ("third_party/b.c", 1)]
        )
        self.assertEqual(rows[0].text, "x")
        self.assertFalse(rows[0].vendored)
        self.assertTrue(rows[1].vendored)

    def test_files_only(self):
        rows = cross_engine.searchfox_rows(SEARCHFOX_DATA, files_only=True)
        self.assertEqual([(r.path, r.line) for r in rows], [("dom/a.cpp", 0)])

    def test_definition_label_matching(self):
        match = cross_engine._is_definition_of
        self.assertTrue(match("Definitions (mozilla::dom::Foo)", "Foo"))
        self.assertTrue(match("Definitions (Foo)", "mozilla::dom::Foo"))
        self.assertFalse(match("Uses (Foo)", "Foo"))
        self.assertFalse(match("Definitions (FooBar)", "Foo"))


class SpecRegexTest(unittest.TestCase):
    def test_fragment_matches_single_and_multipage_urls(self):
        rx = re.compile(
            cross_engine.spec_regex("https://html.spec.whatwg.org/#navigate")
        )
        self.assertTrue(rx.search("// https://html.spec.whatwg.org/#navigate"))
        self.assertTrue(
            rx.search("https://html.spec.whatwg.org/multipage/browsing.html#navigate")
        )
        self.assertFalse(rx.search("https://html.spec.whatwg.org/#navigate-fragid"))

    def test_no_backslash_hash_or_dash(self):
        rx = cross_engine.spec_regex("https://drafts.csswg.org/css-x/#a-b")
        self.assertNotIn("\\#", rx)
        self.assertNotIn("\\-", rx)


class GeckoPassthroughTest(unittest.TestCase):
    def run_gecko(self, *argv: str) -> list[str]:
        with (
            mock.patch.object(cross_engine, "find_searchfox_cli", return_value="sfcli"),
            mock.patch.object(cross_engine.subprocess, "call", return_value=0) as call,
        ):
            self.assertEqual(cross_engine.cmd_gecko(list(argv)), 0)
        return call.call_args.args[0]

    def test_named_command_adds_tree_and_flag(self):
        self.assertEqual(
            self.run_gecko("can-gc", "Foo::Bar"),
            ["sfcli", "-R", cross_engine.GECKO_TREE, "--can-gc", "Foo::Bar"],
        )

    def test_sf_defaults_tree_unless_given(self):
        self.assertEqual(
            self.run_gecko("sf", "-q", "X"),
            ["sfcli", "-R", cross_engine.GECKO_TREE, "-q", "X"],
        )
        self.assertEqual(
            self.run_gecko("sf", "-R", "mozilla-beta", "-q", "X"),
            ["sfcli", "-R", "mozilla-beta", "-q", "X"],
        )


if __name__ == "__main__":
    unittest.main()
