"""Offline checks for doctor output and backend telemetry."""

import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import Mock, patch

import chromium
import webkit
from cross_engine_core import EngineResult, Row
from cross_engine_doctor import cmd_doctor


def backend(engine):
    fake = Mock(engine=engine)
    row = Row(engine, "path", 1, "match", "url", "searchfox")
    fake.search.return_value = EngineResult(engine, rows=[row])
    fake.find.return_value = EngineResult(engine, rows=[row])
    fake.read.return_value = ["file"]
    return fake


def doctor(*backends, args=()):
    with (
        patch("cross_engine_output._color", False),
        redirect_stdout(io.StringIO()) as output,
    ):
        status = cmd_doctor(list(args), list(backends), None)
    return status, output.getvalue()


class DoctorTests(unittest.TestCase):
    def test_text(self):
        fake = backend("gecko")
        status, output = doctor(fake)
        self.assertEqual(status, 0)
        self.assertIn("missing (optional)", output)
        self.assertIn("  gecko    search  ok (searchfox)", output)
        self.assertIn("  gecko    cat     ok (1 lines)", output)
        self.assertNotIn("fallback", output)
        fake.search.return_value.notes = ["partial search"]
        _, output = doctor(fake, args=["--verbose"])
        self.assertIn("partial search", output)
        self.assertIn(" ms  fallback=no", output)
        self.assertIn("index_last_fetched=unknown", output)

    def test_failures_are_independent(self):
        fake = backend("webkit")
        fake.search.return_value = EngineResult("webkit", error="offline")
        fake.find.return_value = EngineResult("webkit", notes=["retry later"])
        fake.read.return_value = [" "]
        status, output = doctor(fake, backend("gecko"), args=["--json"])
        self.assertEqual(status, 1)
        report = json.loads(output)
        self.assertEqual(report["schema_version"], 1)
        self.assertIsNone(report["searchfox_cli"])
        self.assertFalse(report["ok"])
        search, find, cat, *others = report["checks"]
        self.assertEqual(search["error"], "offline")
        self.assertIn("no results", find["error"])
        self.assertEqual(find["notes"], ["retry later"])
        self.assertEqual(cat["error"], "empty file")
        self.assertEqual(len(others), 3)
        for item in others:
            self.assertTrue(item["ok"])
            self.assertGreaterEqual(item["duration_ms"], 0)

    def test_webkit_fallback_freshness_and_file_failure(self):
        fake = backend("webkit")
        fake.search.side_effect = lambda q, limit: EngineResult(
            "webkit", notes=webkit.search_files(q.text, limit=limit).alerts
        )
        fake.read.side_effect = webkit.fetch_file_contents
        response = io.BytesIO(
            b"event: matches\n"
            b'data: [{"type":"path","repoLastFetched":"2024-01-02T03:04:05Z"}]\n'
        )
        with (
            patch.object(webkit, "BACKEND", "auto"),
            patch.object(webkit, "searchfox_search", return_value=[]),
            patch.object(webkit, "_open", return_value=response),
            patch.object(webkit, "_github_raw", return_value=None),
            patch.object(webkit, "_sourcegraph_raw", side_effect=TimeoutError),
        ):
            status, output = doctor(fake, args=["--json"])
        self.assertEqual(status, 1)
        search, find, cat = json.loads(output)["checks"]
        self.assertEqual(search["index_last_fetched"], "2024-01-02T03:04:05+00:00")
        self.assertTrue(search["fallback"])
        self.assertIsNone(find["index_last_fetched"])
        self.assertFalse(find["fallback"])
        self.assertTrue(cat["fallback"])
        self.assertEqual(cat["backend"], "sourcegraph")
        self.assertEqual(cat["error"], "timed out")

    def test_chromium_mirror_read(self):
        fake = backend("blink")
        fake.read.side_effect = chromium.fetch_file_contents
        with (
            patch.object(chromium, "_use_mirror", return_value=True),
            patch.object(chromium, "mirror_file", return_value=["line"]),
        ):
            status, output = doctor(fake, args=["--verbose", "--json"])
        self.assertEqual(status, 0)
        cat = json.loads(output)["checks"][-1]
        self.assertTrue(cat["fallback"])
        self.assertEqual(cat["backend"], "github-mirror")
        self.assertIn("raw.githubusercontent.com", cat["notes"][0])
