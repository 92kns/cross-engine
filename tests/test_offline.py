"""Offline tests: no network. Run with `python3 -m unittest discover -s tests`."""

import email.message
import io
import json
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
        for patcher in (
            mock.patch.object(chromium.time, "sleep"),
            mock.patch.object(chromium, "FALLBACK", "off"),
        ):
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


def http_error(url: str, code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, code, "err", email.message.Message(), None)


class MirrorFallbackTest(unittest.TestCase):
    """source.chromium.org 401s -> GitHub mirror, Gitiles and Sourcegraph."""

    def setUp(self):
        for patcher in (
            mock.patch.object(chromium.time, "sleep"),
            mock.patch.object(chromium, "FALLBACK", "auto"),
            mock.patch.object(chromium, "_down_reason", ""),
            mock.patch.object(chromium, "PROJECT", "chromium"),
            mock.patch.object(chromium, "REPO", "chromium/src"),
            mock.patch.object(chromium, "PATH_PREFIX", ""),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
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

    def grpc_401(self, url):
        return http_error(url, 401)

    def test_cat_falls_back_to_raw_github_without_auth(self):
        with self.route(
            {"$rpc": self.grpc_401, "raw.githubusercontent.com": b"a\nb\n"}
        ):
            lines = chromium.fetch_file_contents("base/a.h", "refs/tags/1.2")
        self.assertEqual(lines, ["a", "b"])
        raw = self.requests[-1]
        self.assertIn("/chromium/chromium/refs/tags/1.2/base/a.h", raw.full_url)
        self.assertNotIn("Authorization", raw.headers)
        self.assertIn("raw.githubusercontent.com", chromium.take_fallback_notes()[0])

    def test_down_grimoire_is_skipped_after_the_first_401(self):
        with self.route({"$rpc": self.grpc_401, "raw.githubusercontent.com": b"x\n"}):
            chromium.fetch_file_contents("a")
            chromium.fetch_file_contents("b")
        self.assertEqual(sum("$rpc" in r.full_url for r in self.requests), 1)

    def test_ls_reads_gitiles_json(self):
        body = ")]}'\n" + json.dumps(
            {
                "entries": [
                    {"mode": 33188, "type": "blob", "name": "a.cc"},
                    {"mode": 16384, "type": "tree", "name": "sub"},
                    {"mode": 57344, "type": "commit", "name": "dep"},
                    {"mode": 40960, "type": "blob", "name": "link"},
                ]
            }
        )
        with self.route({"$rpc": self.grpc_401, "googlesource.com": body.encode()}):
            entries = chromium.fetch_directory("/third_party/x/")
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
                "/+/refs/heads/main/third_party/x/?format=JSON"
            )
        )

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

        with self.route({"/batch": UNAUTH, "api.github.com": github}):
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

    def test_search_falls_back_to_sourcegraph_in_scope(self):
        chromium.PATH_PREFIX = "third_party/blink/"
        with (
            self.route({"batch": UNAUTH}),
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

    def test_find_ranks_name_matches_first(self):
        paths = ["x/long/foo_bar_test.cc", "x/foo_bar.h", "x/not_foo_bar.cc"]
        res = webkit.StreamResult(matches=[{"type": "path", "path": p} for p in paths])
        with mock.patch.object(webkit, "stream_search", return_value=res) as sg:
            found = chromium.mirror_find("file:^x/ foo_bar", 2)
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

    def test_other_repos_do_not_fall_back(self):
        chromium.REPO = "v8/v8"
        with (
            self.route({"$rpc": self.grpc_401}),
            self.assertRaises(chromium.GrimoireAuthError),
        ):
            chromium.fetch_file_contents("src/a.h")

    def test_compare_notes_the_fallback_and_relabels_rows(self):
        def job():
            chromium._note("used the mirror")
            res = cross_engine.EngineResult("blink")
            res.rows.append(
                cross_engine.Row("blink", "a.h", 1, "x", "u", source="grimoire")
            )
            return res

        res = cross_engine.run_engine(job, "blink", 5, True)
        self.assertEqual(res.rows[0].source, "github-mirror")
        self.assertTrue(any("used the mirror" in n for n in res.notes))


if __name__ == "__main__":
    unittest.main()
