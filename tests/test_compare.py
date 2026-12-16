"""Offline regression tests for comparison output and CLI validation."""

import io
import json
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from http.client import IncompleteRead
from unittest.mock import patch

import chromium
import cross_engine as cli
import webkit
from cross_engine_common import RemoteFileNotFound


class Limits(unittest.TestCase):
    def test_invalid_limits_rejected_before_network_access(self):
        for cmd in ("compare", "gecko", "blink", "chromium", "webkit"):
            for value in ("0", "-1"):
                with (
                    self.subTest(cmd=cmd, value=value),
                    redirect_stderr(io.StringIO()) as err,
                    patch("urllib.request.urlopen") as request,
                ):
                    try:
                        status = cli.main([cmd, "test", "-L", value])
                    except SystemExit as exc:
                        status = exc.code
                    request.assert_not_called()
                    self.assertEqual(status, 2)
                    self.assertIn("positive integer", err.getvalue())

    def test_history_limit_preserves_summary(self):
        first, latest = [
            cli.commit_row("gecko", kind, date, "author", "subject", "url", kind)
            for kind, date in (("first", "2025-01-01"), ("latest", "2026-01-01"))
        ]
        with (
            patch.object(
                cli, "commit_search", side_effect=[([first], 2), ([latest], 2)]
            ),
            redirect_stdout(io.StringIO()) as out,
        ):
            status = cli.main(
                [
                    "compare",
                    "--history",
                    "test",
                    "--engines",
                    "gecko",
                    "-L",
                    "1",
                    "--json",
                ]
            )
        self.assertEqual(status, 0)
        data = json.loads(out.getvalue())
        self.assertEqual(len(data["results"]), 1)
        self.assertIn("latest 2026-01-01", data["summary"]["gecko"])


class Wpt(unittest.TestCase):
    def test_url_and_engine_paths(self):
        test = "css/my test.html"
        for root in cli.WPT_ROOTS.values():
            self.assertEqual(cli.wpt_test_path(root + test), test)
        self.assertEqual(
            cli.wpt_test_path("https://wpt.fyi/results/css/my%20test.html#details"),
            test,
        )
        with self.assertRaises(ValueError):
            cli.wpt_test_path("https://wpt.fyi/results/%2e%2e/test.html")

    def test_sourcegraph_only_reports_missing_for_404(self):
        for status in (404, 503):
            error = urllib.error.HTTPError("url", status, "error", {}, None)
            with (
                patch("urllib.request.urlopen", side_effect=error),
                self.assertRaises(RuntimeError) as caught,
            ):
                webkit._sourcegraph_raw("test.html", None)
            self.assertEqual(
                isinstance(caught.exception, RemoteFileNotFound), status == 404
            )

    def test_missing_baseline_preserves_search_alerts(self):
        outcome = webkit.SearchOutcome(alerts=["older index"])
        with (
            patch.object(webkit, "search_files", return_value=outcome),
            patch.object(
                webkit, "fetch_file_contents", side_effect=RemoteFileNotFound()
            ),
        ):
            result = cli.wpt_webkit("test.html", 10)
        self.assertIn("no text baseline", result.summary)
        self.assertIn("older index", result.notes)

    def test_baseline_failure_does_not_hide_other_engines(self):
        with (
            patch.object(cli, "_fetch_lines", return_value=[]),
            patch.object(cli, "gecko_cat", side_effect=RemoteFileNotFound()),
            patch.object(webkit, "search_files", return_value=webkit.SearchOutcome()),
            patch.object(
                webkit,
                "fetch_file_contents",
                side_effect=RuntimeError("service unavailable"),
            ),
            redirect_stdout(io.StringIO()) as out,
        ):
            status = cli.main(
                ["compare", "--wpt", "test.html", "--engines", "gecko,webkit", "--json"]
            )
        self.assertEqual(status, 0)
        data = json.loads(out.getvalue())
        self.assertEqual(data["errors"], {"webkit": "service unavailable"})
        self.assertIn("no metadata", data["summary"]["gecko"])


class BackendResults(unittest.TestCase):
    def test_incomplete_read_is_an_engine_error(self):
        with patch.object(cli, "gecko_cat", side_effect=IncompleteRead(b"partial")):
            result = cli.flag_engine("gecko", "example", 1)
        self.assertIn("IncompleteRead", result.error)

    def test_flag_sources_and_line_numbers(self):
        lines = ["", "", '  name: "Example",', '  status: "stable",']

        def mirror(path):
            chromium._note("used mirror")
            return lines

        with patch.object(chromium, "fetch_file_contents", side_effect=mirror):
            result = cli.flag_engine("blink", "example", 1)
        self.assertEqual(result.rows[0].source, "github-mirror")
        self.assertEqual(result.rows[0].line, 3)
        self.assertTrue(any("used mirror" in note for note in result.notes))
        with patch.object(chromium, "fetch_file_contents", return_value=lines):
            result = cli.flag_engine("chromium", "example", 1)
        self.assertEqual(result.rows[0].source, "grimoire")
        self.assertEqual(result.notes, [])
