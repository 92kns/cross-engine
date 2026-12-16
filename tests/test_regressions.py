"""Cross-mode regression cases from the release audit. No online requests."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import chromium
import cross_engine as cli
import cross_engine_mcp as mcp
from cross_engine_cache import Cache
from cross_engine_history import bugs
from cross_engine_interop import _matches
from cross_engine_local import LocalBackend
from cross_engine_perf import classify


def request(mode, term, limit=10):
    return cli.Request(mode, term, cli.validated_query(term, mode), limit, False)


class Evidence(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.backend = LocalBackend("gecko", str(self.root))
        self.enterContext(
            patch("urllib.request.urlopen", side_effect=AssertionError("online"))
        )

    def write(self, path, text):
        target = self.root / path
        target.parent.mkdir(exist_ok=True, parents=True)
        target.write_text(text)

    def test_root_directory(self):
        self.assertTrue(_matches("/dom/events/a.html", "dom"))
        self.assertFalse(_matches("/html/dom/events/a.html", "dom"))
        self.assertFalse(_matches("/dom2/a.html", "dom"))
        self.assertTrue(_matches("/dom/a.html?test", "dom/a.html"))

    def test_partial_files_and_limit(self):
        self.write(
            "dom/Window.webidl",
            "/*sealed*/ interface Window { attribute Document document; };\n"
            + "".join(
                f"partial interface Window {{ undefined method{i}(); }};\n"
                for i in range(7)
            ),
        )
        root = "testing/web-platform/tests/interfaces/"
        self.write(
            root + "html.idl", "interface Window { attribute Document document; };"
        )
        self.write(
            root + "picture-in-picture.idl",
            "partial interface Window { undefined method6(); };",
        )
        report = cli.research([self.backend], request("diff", "Window", 1)).as_dict()
        self.assertEqual(len(report["spec_sources"]["paths"]), 2)
        self.assertIn("method6()", report["diff"]["common"])
        self.assertIn("document", report["diff"]["common"])
        self.assertIn("1 file(s)", report["summary"]["gecko"])
        self.assertEqual(len(report["results"]), 1)

    def test_partial_spec_unknown(self):
        self.write("Feature.webidl", "interface Feature { attribute long last; };")
        self.write(
            "testing/web-platform/tests/interfaces/a.idl",
            "partial interface Feature { attribute long x; };",
        )
        report = cli.research([self.backend], request("diff", "Feature")).as_dict()
        self.assertEqual(report["diff"]["members"]["last"]["spec"], "unknown")

    def test_remote_scope(self):
        with patch.object(
            cli,
            "searchfox_search",
            return_value={
                "normal": {
                    "Textual Occurrences": [
                        {"path": "dom/Window.webidl", "lines": [{"lno": 1}]}
                    ]
                }
            },
        ):
            result = cli.execute_mode(
                cli.RemoteBackend("gecko", "netwerk"), request("idl", "Window")
            )
        self.assertFalse(result.rows)
        self.assertIsNone(result.error)

    def test_scoped_history_uses_git_filter(self):
        backend = LocalBackend("gecko", str(self.root), "dom", "dom")

        def git(*args):
            if args[0] == "rev-parse":
                return "HEAD"
            self.assertIn("--grep=2091178", args)
            self.assertIn("--fixed-strings", args)
            return "abc\t2026-11-25\tA\tBug 2091178"

        with patch.object(LocalBackend, "_git", side_effect=git):
            result = cli.execute_mode(backend, request("news", "2091178"))
        self.assertEqual(result.rows[0].text, "Bug 2091178")

    def test_remote_history_second_page(self):
        def fetch(url, params):
            commit = dict(
                sha="sha",
                html_url="url",
                commit=dict(
                    author={"name": "A"},
                    committer={"date": "2026-12-01"},
                    message="other" if params["page"] == "1" else "feature",
                ),
            )
            return [commit] * (100 if params["page"] == "1" else 1)

        with patch.object(cli, "github_api", side_effect=fetch):
            result = cli.execute_mode(
                cli.RemoteBackend("gecko", "dom", "dom"), request("news", "feature")
            )
        self.assertEqual(result.data["scanned"], 101)
        self.assertEqual(result.rows[0].text, "feature")

    def test_conditional_flags(self):
        self.write(
            cli.FLAG_FILES["gecko"],
            "- name: browser.startup.blankWindow\n  type: bool\n"
            "#if WIN\n  value: true\n#else\n  value: false\n#endif",
        )
        result = cli.execute_mode(self.backend, request("flag", "blankWindow"))
        self.assertEqual(
            [v["status"] for v in result.rows[0].extra["branches"]], ["on", "off"]
        )

    def test_local_wpt(self):
        test = "css/anchor.html"
        self.write(cli.WPT_ROOTS["gecko"] + test, "<!doctype html>")
        self.write(
            "testing/web-platform/meta/" + test + ".ini",
            "[anchor.html]\n  expected: FAIL",
        )
        result = cli.execute_mode(self.backend, request("wpt", test))
        self.assertEqual(result.rows[0].source, "local")
        self.assertIn("FAIL", result.rows[0].text)
        self.write(cli.WPT_ROOTS["blink"] + test, "<!doctype html>")
        self.write(
            "third_party/blink/web_tests/TestExpectations",
            "external/wpt/css/anchor.html [ Failure ]",
        )
        blink = LocalBackend("blink", str(self.root), "third_party/blink")
        result = cli.execute_mode(blink, request("wpt", test))
        self.assertEqual(result.rows[0].kind, "expectation")
        self.assertTrue(result.data["partial"])

    def test_acronym_owners(self):
        folder = "third_party/blink/renderer/modules/webgpu"
        self.write(folder + "/gpu.cc", "")
        self.write(folder + "/OWNERS", "owner@example.com")
        result = cli.execute_mode(
            LocalBackend("blink", str(self.root), "third_party/blink"),
            request("owners", "WebGPU"),
        )
        self.assertEqual(result.data["target"], folder + "/gpu.cc")
        self.assertEqual(result.rows[0].extra["owner"], "owner@example.com")

    def test_profiler_config_and_minified_code(self):
        for path, text in [
            (
                "testing/raptor/browser_function_labels.toml",
                "blink::IntersectionObserver",
            ),
            ("testing/performance/bundle.js", "x" * 8000),
        ]:
            self.assertIsNone(
                classify("gecko", cli.Row("gecko", path, 1, text, "", "local"))
            )

    def test_rank_exact_and_avoid_binaries(self):
        self.write("dom/LongerFeature.cpp", "")
        self.write("dom/Feature.cpp", "")
        self.assertEqual(
            self.backend.find("Feature", 1).rows[0].path, "dom/Feature.cpp"
        )

    def test_ignore_roll_and_mailing_list(self):
        def commit(message):
            return {
                "html_url": "link",
                "sha": "abc",
                "commit": {
                    "message": message + "\nBug: 123",
                    "committer": {"date": "2026-01-01"},
                },
            }

        with patch(
            "cross_engine_history._fetch",
            return_value={
                "items": [
                    commit("Roll dep\nWebGPU update"),
                    commit("Change\nCC webgpu-dev@example.com"),
                ]
            },
        ):
            result = bugs("blink", "WebGPU", "", 10, Cache(False))
        self.assertFalse(result.error)
        self.assertFalse(result.rows)


class Reliability(unittest.TestCase):
    def test_invalid_engine_response(self):
        malformed = {"normal": {"Textual Occurrences": [{"path": "a", "lines": [{}]}]}}
        with (
            patch.object(cli, "searchfox_search", return_value=malformed),
            patch.object(
                cli,
                "webkit_rows",
                return_value=cli.EngineResult(
                    "webkit", [cli.Row("webkit", "ok", 1, "ok", "", "searchfox")]
                ),
            ),
        ):
            report = cli.research(
                [cli.RemoteBackend("gecko"), cli.RemoteBackend("webkit")],
                request("search", "test"),
            )
        self.assertTrue(report.ok)
        self.assertIn("gecko", report.as_dict()["errors"])
        self.assertEqual(report.as_dict()["results"][0]["path"], "ok")

    def test_cache_boundaries(self):
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(Cache, "get", return_value=None),
            patch.object(Cache, "put") as put,
        ):
            for mode in ("news", "find"):
                with (
                    patch.object(
                        cli,
                        "github_api",
                        return_value={"incomplete_results": True, "items": []},
                    ),
                    patch.object(
                        cli, "searchfox_search", return_value={"*timedout*": True}
                    ),
                ):
                    res = cli.execute_mode(
                        cli.RemoteBackend("gecko"),
                        cli.replace(request(mode, "abc"), cache=True),
                    )
                    self.assertTrue(res.data["partial"])
            with (
                patch.dict(os.environ, GH_TOKEN="dummy"),
                patch.object(chromium, "FALLBACK", "always"),
                patch("urllib.request.urlopen") as http,
            ):
                http.return_value.__enter__.return_value.read.return_value = b"[]"
                cli.execute_mode(
                    cli.RemoteBackend("blink", "dom", "dom"),
                    cli.replace(request("news", "*"), cache=True),
                )
                self.assertTrue(http.call_args.args[0].has_header("Authorization"))
            put.assert_not_called()

    def test_nested_error_and_budget(self):
        params = {"name": "search", "arguments": {"source": "local", "query": "term"}}
        result = mcp._call(
            params,
            lambda *_: {
                "query": {},
                "errors": {"gecko": "/private/secret"},
                "results": [{"path": "x", "text": "a" * 10000}],
            },
        )
        self.assertNotIn("/private/secret", str(result))
        self.assertTrue(result["structuredContent"]["results"][0]["truncated"])
        with patch.object(mcp, "MAX_REPLY", 100):
            self.assertTrue(
                mcp._call(params, lambda *_: {"content": "a" * 1000})["isError"]
            )

    def test_real_stdio_policy_ranges_and_cancel(self):
        def call(i, source):
            return {
                "id": i,
                "method": "tools/call",
                "params": {
                    "name": "read_file",
                    "arguments": dict(
                        path="file",
                        source=source,
                        engine="gecko",
                        start_line=2,
                        end_line=2,
                    ),
                },
            }

        messages = [
            dict(
                id=1,
                method="initialize",
                params=dict(
                    protocolVersion=mcp.PROTOCOL,
                    capabilities={},
                    clientInfo={"name": "tests", "version": "1"},
                ),
            ),
            dict(method="notifications/initialized"),
            call(2, "remote"),
            call(3, "local"),
            call(4, "local"),
            dict(method="notifications/cancelled", params={"requestId": 4}),
            dict(method="ping", id=5),
        ]
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "file").write_text("one\ntwo\nthree")
            data = "".join(
                json.dumps(dict(jsonrpc="2.0", **m)) + "\n" for m in messages
            )
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    cli.__file__,
                    "mcp",
                    "--gecko-root",
                    root,
                    "--local-only",
                ],
                text=True,
                input=data,
                capture_output=True,
                check=True,
                timeout=15,
            )
        replies = {r["id"]: r for r in map(json.loads, proc.stdout.splitlines())}
        self.assertEqual(replies[2]["error"]["code"], -32602)
        self.assertEqual(replies[3]["result"]["structuredContent"]["content"], "two")
        self.assertNotIn(4, replies)
        self.assertIn(5, replies)
