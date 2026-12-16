import io
import json
import os
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import cross_engine as cli
from cross_engine_local import LocalBackend


class LocalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(TemporaryDirectory())
        self.root = Path(self.tmp) / "src"
        self.root.mkdir()
        self.env = self.enterContext(
            patch.dict(
                os.environ,
                {
                    "CROSS_ENGINE_GECKO_ROOT": str(self.root),
                    "CROSS_ENGINE_WEBKIT_ROOT": "",
                },
            )
        )
        self.http = self.enterContext(
            patch("urllib.request.urlopen", side_effect=AssertionError("not offline"))
        )
        self.target = self.root / "Foo.webidl"
        self.target.write_text("interface Foo {\n attribute long size;\n};")

    def invoke(self, *args):
        with redirect_stdout(io.StringIO()) as out:
            code = cli.main([*args, "--local", "--json"])
        return code, json.loads(out.getvalue())

    def test_working_tree(self):
        for cmd in ("find", "search"):
            _, rows = self.invoke("firefox", cmd, "Foo")
            self.assertEqual(rows[0]["source"], "local")
            self.assertTrue(rows[0]["working_tree"])
        self.target.write_text("changed")
        _, data = self.invoke("gecko", "cat", "Foo.webidl")
        self.assertEqual(data["content"], "changed")
        _, entries = self.invoke("gecko", "ls")
        self.assertEqual(entries[0]["name"], "Foo.webidl")

    def test_no_network_for_idl_or_brief(self):
        status, data = self.invoke(
            "compare", "--idl", "Foo", "--engines", "gecko,webkit"
        )
        self.assertEqual(status, 0)
        self.assertIn("webkit", data["errors"])
        self.assertEqual(data["members"]["gecko"], ["size"])
        self.assertEqual(data["results"][0]["url"], "local://gecko/Foo.webidl#L1")
        self.invoke("compare", "--brief", "Foo", "--engines", "gecko,webkit")
        self.assertEqual(
            self.invoke("compare", "--history", "foo", "--engines", "gecko")[0], 1
        )

    def test_explicit_remote(self):
        with patch.object(
            cli, "webkit_rows", return_value=cli.EngineResult("webkit")
        ) as remote:
            self.invoke("compare", "Foo", "--engines", "gecko,webkit", "--allow-remote")
            remote.assert_called_once()

    def test_exclusions_and_fallback(self):
        (self.root / "obj-test").mkdir()
        (self.root / "obj-test" / "foo").write_text("Foo")
        (self.root / "binary").write_bytes(b"Foo\0")
        link = self.root / "link"
        link.symlink_to(self.root.parent)
        for fallback in (True, False):
            with (
                patch("shutil.which", return_value=None)
                if fallback
                else self.subTest(rg=True)
            ):
                _, data = self.invoke("compare", "Foo", "--engines", "gecko")
                self.assertEqual([r["path"] for r in data["results"]], ["Foo.webidl"])
        backend = LocalBackend("gecko", self.tmp + "/src")
        for path in ("../foo", "/etc/passwd", "link/src/Foo.webidl", ".git/config"):
            with self.assertRaises(ValueError):
                backend.read(path)
        with self.assertRaises(ValueError):
            backend.read("Foo.webidl", "old")

    def test_blink_shares_chromium_checkout(self):
        (self.root / "third_party/blink").mkdir(parents=True)
        (self.root / "third_party/blink/foo.cc").write_text("Foo")
        _, data = self.invoke(
            "compare", "Foo", "--engines", "blink", "--chromium-root", str(self.root)
        )
        self.assertEqual(
            [r["path"] for r in data["results"]], ["third_party/blink/foo.cc"]
        )
