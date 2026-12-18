"""Validate actual CLI output offline. Only this CI check needs jsonschema."""

import io
import json
import os
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from jsonschema import Draft202012Validator

import cross_engine as cli

SCHEMA = Path(__file__).resolve().parents[1] / "docs" / "compare.schema.json"
NAME = "Example"
IDL = "interface Example { attribute long value; };"
SPEC = cli.WPT_ROOTS["gecko"] + "interfaces/example.idl"
TEST = "dom/example.html"
FILES = {
    "dom/Example.webidl": IDL,
    SPEC: IDL,
    cli.FLAG_FILES["gecko"]: "- name: dom.example.enabled\n  type: bool\n  value: true",
    cli.WPT_ROOTS["gecko"] + TEST: "<!doctype html>",
    "testing/web-platform/meta/" + TEST + ".ini": "[example.html]\n  expected: FAIL",
    ".github/CODEOWNERS": "* @example",
}
HIT = {"path": "dom/Example.webidl", "lines": [{"lno": 1, "line": IDL}]}
COMMIT = {
    "sha": "abc",
    "html_url": "https://example.org/commit",
    "commit": {
        "author": {"name": "A"},
        "committer": {"date": "2026-01-01"},
        "message": "Enable Example by default",
    },
}


def read(path, ref):
    if path not in FILES:
        raise cli.RemoteFileNotFound(path)
    return FILES[path].splitlines()


def history(url):
    if "bugzilla" in url:
        return {"bugs": [{"id": 1, "summary": NAME, "status": "NEW"}]}
    if "web-features" in url:
        return {"features": {"example": {"name": NAME}}, "browsers": {}}
    return {"items": [COMMIT]}


class ReportSchema(unittest.TestCase):
    def test_all_modes(self):
        schema = json.loads(SCHEMA.read_text())
        Draft202012Validator.check_schema(schema)
        validator = Draft202012Validator(schema)
        runs = [
            dict(
                id=i,
                browser_name=name,
                browser_version="1",
                os_name="Linux",
                time_start="2026-01-01",
                labels=["experimental", "master"],
                revision="abc",
            )
            for i, name in enumerate(("chrome", "firefox", "safari"), 1)
        ]
        search = {
            "runs": runs,
            "results": [
                {"test": "/" + TEST, "legacy_status": [{"status": s} for s in "PFP"]}
            ],
        }
        index = {
            "normal": {
                "Files": [{"path": HIT["path"]}],
                "Definitions (Example)": [HIT, dict(HIT, path=SPEC)],
            }
        }
        queries = {
            "wpt": TEST,
            "interop": "dom",
            "spec": "https://example.org/#example",
        }
        with (
            patch.dict(os.environ, {}, clear=True),
            patch("urllib.request.urlopen", side_effect=AssertionError("offline")),
            patch.object(cli, "searchfox_search", return_value=index),
            patch.object(cli, "gecko_cat", side_effect=read),
            patch.object(
                cli, "github_api", return_value={"items": [COMMIT], "total_count": 1}
            ),
            patch("cross_engine_history._fetch", side_effect=history),
            patch("cross_engine_interop._fetch", side_effect=[runs, search]),
        ):
            for mode in ("search", *cli.MODES):
                with self.subTest(mode=mode), redirect_stdout(io.StringIO()) as out:
                    args = ["compare", "--json", "--engines", "gecko"]
                    if mode != "search":
                        args.append("--" + mode)
                    status = cli.main([*args, queries.get(mode, NAME)])
                    data = json.loads(out.getvalue())
                    self.assertEqual(status, 0, data)
                    self.assertEqual(data["query"]["type"], mode)
                    validator.validate(data)
                    if mode == "brief":
                        for section in data["engines"]["gecko"].values():
                            self.assertTrue(section["results"], section)
                    else:
                        self.assertTrue(data["results"], data)
