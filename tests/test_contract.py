"""Regression fixtures for CLI output before the backend split."""

import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import cross_engine as cli


class CompareContract(unittest.TestCase):
    def invoke(self, *args):
        with redirect_stdout(io.StringIO()) as out:
            status = cli.main(["compare", *args])
        return status, out.getvalue()

    def test_search_alias_and_filter(self):
        rows = [
            cli.Row("gecko", p, 3, "foo", "url", "searchfox", vendored=v)
            for p, v in [("third_party/foo", True), ("docs/foo.md", False)]
        ]
        with patch.object(
            cli, "gecko_rows", return_value=cli.EngineResult("gecko", rows)
        ):
            status, out = self.invoke("foo", "--engines", "firefox,gecko", "--json")
        self.assertEqual(status, 0)
        data = json.loads(out)
        self.assertEqual(data.pop("schema_version"), 1)
        self.assertEqual(
            data,
            {
                "query": {
                    "type": "search",
                    "text": "foo",
                    "mode": "term",
                    "case": False,
                },
                "results": [rows[1].as_dict()],
                "errors": {},
                "notes": {
                    "gecko": ["hid 1 third-party, vendored or tooling matches (--all)"]
                },
                "start": {"gecko": ["docs/foo.md"]},
            },
        )

    def test_brief_sections(self):
        with (
            patch.object(cli, "gecko_cat", return_value=[]),
            patch.object(cli, "searchfox_search", return_value={}),
        ):
            status, out = self.invoke(
                "--brief", "Example", "--engines", "gecko", "--json"
            )
        self.assertEqual(status, 0)
        data = json.loads(out)
        self.assertEqual(data["query"], {"text": "Example", "type": "brief"})
        self.assertEqual(data["schema_version"], 1)
        self.assertIsNone(data["spec_idl"])
        self.assertEqual(
            list(data["engines"]["gecko"]), ["flags", "files", "definitions", "idl"]
        )
        self.assertEqual(data["engines"]["gecko"]["idl"]["members"], [])

    def test_text_timeout(self):
        with patch.object(cli, "gecko_rows", side_effect=TimeoutError):
            self.assertEqual(
                self.invoke("foo", "--engines", "gecko"),
                (1, "== gecko  error: timed out\n"),
            )

    def test_parallel_cli_scopes_are_restored(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor

        import chromium

        barrier = threading.Barrier(2)
        seen = {}

        def capture(name, **kwargs):
            barrier.wait(timeout=5)
            seen[name] = chromium.scope()

        before = chromium.scope()
        with (
            patch.object(chromium, "run_find", side_effect=capture),
            ThreadPoolExecutor(2) as pool,
        ):
            list(
                pool.map(
                    lambda name: chromium.main(
                        ["find", name, "--repo", name, "--path", name]
                    ),
                    ["one", "two"],
                )
            )
        self.assertEqual(chromium.scope(), before)
        for name in ("one", "two"):
            self.assertEqual(seen[name].repo, name)
            self.assertEqual(seen[name].prefix, name + "/")
