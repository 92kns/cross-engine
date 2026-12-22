"""Offline tests: no network. Run with `python3 -m unittest discover -s tests`."""

import email.message
import io
import json
import os
import re
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import chromium
import cross_engine
import webkit


class FakeResponse(io.BytesIO):
    status = 200
    reason = "OK"

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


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


def http_error(url: str, code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, code, "err", email.message.Message(), None)


class ChromiumMirrorTest(unittest.TestCase):
    """chromium/src through GitHub and Sourcegraph, never a Google host."""

    def setUp(self):
        for patcher in (
            mock.patch.dict(os.environ),
            mock.patch.object(chromium.time, "sleep"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        for name in ("GITHUB_TOKEN", "GH_TOKEN"):
            os.environ.pop(name, None)
        chromium.take_fallback_notes()
        self.requests: list = []

    def route(self, handlers: dict):
        """Patch urlopen; the first handler whose key is in the URL answers."""

        def opener(req, *a, **k):
            url = req.full_url if hasattr(req, "full_url") else req
            self.requests.append(req)
            for key, answer in handlers.items():
                if key in url:
                    out = answer(url) if callable(answer) else answer
                    if isinstance(out, Exception):
                        raise out
                    return FakeResponse(out)
            raise AssertionError(f"unexpected request {url}")

        return mock.patch.object(chromium.urllib.request, "urlopen", opener)

    def test_cat_reads_raw_github_without_auth(self):
        os.environ["GITHUB_TOKEN"] = "dummy"
        with self.route({"raw.githubusercontent.com": b"a\nb\n"}):
            lines = chromium.fetch_file_contents("base/a.h", "refs/tags/1.2")
        self.assertEqual(lines, ["a", "b"])
        raw = self.requests[-1]
        self.assertIn("/chromium/chromium/refs/tags/1.2/base/a.h", raw.full_url)
        self.assertNotIn("Authorization", raw.headers)
        self.assertEqual(chromium.take_fallback_notes(), [])

    def test_ls_reads_github_contents(self):
        def entry(name, kind, url="https://raw/x"):
            return {"name": name, "type": kind, "download_url": url}

        body = [
            entry("a.cc", "file"),
            entry("sub", "dir", None),
            entry("dep", "file", None),
            entry("link", "symlink"),
        ]
        with self.route({"api.github.com": json.dumps(body).encode()}):
            entries = chromium.fetch_directory("/third_party/x/", "refs/tags/1.2")
        self.assertEqual(
            entries,
            [
                ("a.cc", "file"),
                ("sub", "dir"),
                ("dep", "submodule"),
                ("link", "symlink"),
            ],
        )
        self.assertTrue(
            self.requests[-1].full_url.endswith(
                "/chromium/chromium/contents/third_party/x?ref=1.2"
            )
        )

    def test_ls_errors_and_cut_off_listings(self):
        with (
            self.route({"api.github.com": b'{"type": "file"}'}),
            self.assertRaisesRegex(RuntimeError, "use cat"),
        ):
            chromium.fetch_directory("base/a.h")
        with (
            self.route({"api.github.com": b'{"type": "submodule"}'}),
            self.assertRaisesRegex(RuntimeError, "is a submodule"),
        ):
            chromium.fetch_directory("third_party/crossbench")
        for code, message in ((404, "not found"), (403, "rate limit")):
            with (
                self.route({"api.github.com": lambda url, c=code: http_error(url, c)}),
                self.assertRaisesRegex(RuntimeError, message),
            ):
                chromium.fetch_directory("base")
        full = [{"name": "a", "type": "file", "download_url": "u"}] * 1000
        with self.route({"api.github.com": json.dumps(full).encode()}):
            chromium.fetch_directory("base")
        self.assertIn("at most 1000", chromium.take_fallback_notes()[0])

    def test_log_maps_github_commits_and_shrinks_pages_on_500(self):
        commit = {
            "sha": "abc123",
            "commit": {
                "committer": {"date": "2026-12-01T10:00:00Z"},
                "author": {"name": "Dev"},
                "message": "Fix it\n\nCr-Commit-Position: refs/heads/main@{#1}\n"
                "Reviewed-on: https://review/1\n",
            },
        }

        def github(url):
            if "per_page=100" in url:
                return http_error(url, 500)
            return json.dumps([commit]).encode()

        with self.route({"api.github.com": github}):
            entries = chromium.fetch_history("base/x/", "refs/heads/main", 100)
        self.assertEqual(entries[0]["commitId"], "abc123")
        self.assertEqual(entries[0]["author"]["name"], "Dev")
        self.assertEqual(
            entries[0]["metadata"],
            {
                "Cr-Commit-Position": "refs/heads/main@{#1}",
                "Reviewed-on": "https://review/1",
            },
        )
        self.assertIn("per_page=30", self.requests[-1].full_url)
        self.assertIn("sha=main", self.requests[-1].full_url)

    def sg_result(self):
        return webkit.StreamResult(
            matches=[
                {
                    "type": "content",
                    "path": "third_party/blink/a.h",
                    "chunkMatches": [
                        {
                            "content": "class Foo {\n",
                            "contentStart": {"line": 9, "column": 0},
                            "ranges": [
                                {
                                    "start": {"line": 9, "column": 6},
                                    "end": {"line": 9, "column": 9},
                                }
                            ],
                        }
                    ],
                }
            ],
            match_count=1,
        )

    def test_search_uses_sourcegraph_in_scope(self):
        token = chromium._path_prefix.set("third_party/blink/")
        self.addCleanup(chromium._path_prefix.reset, token)
        with (
            self.route({}),
            mock.patch.object(
                webkit, "stream_search", return_value=self.sg_result()
            ) as sg,
        ):
            pages = list(chromium.search_all("symbol:Foo", limit=5))
        q = sg.call_args.args[0]
        self.assertIn(r"repo:^github\.com/chromium/chromium$", q)
        self.assertIn("patterntype:regexp", q)
        self.assertIn("file:^third_party/blink/", q)
        self.assertIn("case:yes", q)
        ln = pages[0].files[0].snippets[0].lines[0]
        self.assertEqual((ln.line_number, ln.line_text), (10, "class Foo {"))
        self.assertEqual((ln.ranges[0].start, ln.ranges[0].end), (6, 9))
        self.assertIn("approximations", chromium.take_fallback_notes()[0])

    def test_find_ranks_name_matches_first(self):
        paths = ["x/long/foo_bar_test.cc", "x/foo_bar.h", "x/not_foo_bar.cc"]
        res = webkit.StreamResult(matches=[{"type": "path", "path": p} for p in paths])
        with mock.patch.object(webkit, "stream_search", return_value=res) as sg:
            found = chromium.find_files("file:^x/ foo_bar", 2)
        self.assertEqual(found, ["x/foo_bar.h", "x/long/foo_bar_test.cc"])
        self.assertIn("type:path", sg.call_args.args[0])

    def test_symbol_regex_skips_forward_declarations_and_calls(self):
        body, case = chromium.translate_query("symbol:Foo file:\\.h$")
        self.assertTrue(case)
        self.assertIn("file:\\.h$", body)
        rx = re.compile(body.split(" file:")[0], re.M)
        for hit in (
            "class CORE_EXPORT Foo final : public Bar {",
            "interface Foo {",
            "void Foo::Foo() {",
            "int Foo(int x) {",
        ):
            self.assertTrue(rx.search(hit), hit)
        for miss in ("class Foo;", "  Foo(x);", "  int Foo(int x);"):
            self.assertFalse(rx.search(miss), miss)

    def test_compare_collects_backend_notes(self):
        def job():
            chromium.record_fallback("index is old")
            return cross_engine.EngineResult("blink")

        res = cross_engine.run_engine(job, "blink", 5, True)
        self.assertIn("index is old", res.notes)


if __name__ == "__main__":
    unittest.main()
