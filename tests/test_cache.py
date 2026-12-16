"""Exercise persistent cache storage without external services or user files."""

import io
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import cross_engine_cache as storage
from cross_engine_cache import DATA_TTL, IMMUTABLE_TTL, SEARCH_TTL, Cache, cmd_cache


class CacheTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(directory) / "test-cache"
        self.enterContext(patch.dict(os.environ, CROSS_ENGINE_CACHE_DIR=str(self.root)))
        self.cache = Cache(True)

    def test_disabled_is_noop(self):
        disabled = Cache(False)
        disabled.put("a", {}, SEARCH_TTL)
        self.assertIsNone(disabled.get("a"))
        self.assertFalse(self.root.exists())
        self.cache.put("a", {"ok": True}, SEARCH_TTL)
        self.assertIsNone(disabled.get("a"))

    def test_persistence_keying_and_expiry(self):
        for ttl in (SEARCH_TTL, DATA_TTL, IMMUTABLE_TTL):
            with self.subTest(ttl=ttl), patch.object(storage.time, "time") as clock:
                clock.return_value = 100
                self.cache.put({"q": "needle", "path": "dom"}, {"rows": [1]}, ttl)
                clock.return_value += ttl - 1
                key = {"path": "dom", "q": "needle"}
                self.assertEqual(Cache(True).get(key), ({"rows": [1]}, ttl - 1))
                self.assertIsNone(self.cache.get({**key, "path": "js"}))
                clock.return_value += 1
                self.assertIsNone(self.cache.get(key))
        self.assertNotIn(b"needle", storage._path().read_bytes())

    def test_size_and_lru(self):
        with (
            patch.object(storage, "MAX_BYTES", 128 * 1024),
            patch.object(storage.time, "time", side_effect=range(100, 200)),
        ):
            data = {"content": "x" * (40 * 1024)}
            self.cache.put("a", data, SEARCH_TTL)
            self.cache.put("b", data, SEARCH_TTL)
            self.assertIsNotNone(self.cache.get("a"))
            self.cache.put("c", data, SEARCH_TTL)
            self.assertIsNone(self.cache.get("b"))
            self.assertIsNotNone(self.cache.get("a"))
            self.assertIsNotNone(self.cache.get("c"))
            self.cache.put("huge", {"x": "z" * storage.MAX_BYTES}, DATA_TTL)
            self.assertIsNone(self.cache.get("huge"))
            # Fits under the raw byte limit but cannot fit SQLite's page overhead.
            self.cache.put("large", {"x": "z" * (storage.MAX_BYTES - 100)}, DATA_TTL)
            self.assertIsNone(self.cache.get("large"))
            self.assertIsNotNone(self.cache.get("a"))
            self.assertIsNotNone(self.cache.get("c"))
            self.assertLessEqual(storage._path().stat().st_size, storage.MAX_BYTES)

    def test_shared_cache_across_threads(self):
        def task(i):
            self.cache.put(i, {"i": i}, DATA_TTL)
            return self.cache.get(i)[0]["i"]

        with ThreadPoolExecutor(max_workers=5) as pool:
            self.assertEqual(list(pool.map(task, range(25))), list(range(25)))

    def test_broken_database_is_a_miss(self):
        self.root.mkdir()
        storage._path().write_bytes(b"invalid database")
        self.cache.put("key", {"rows": []}, DATA_TTL)
        self.assertIsNone(self.cache.get("key"))
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(cmd_cache(["status"]), 1)
        self.assertIn("failed", err.getvalue())

    def test_status_and_clear(self):
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cmd_cache(["status"]), 0)
            self.assertFalse(self.root.exists())
            self.cache.put(1, {"k": "v"}, DATA_TTL)
            self.assertEqual(cmd_cache(["status"]), 0)
            self.assertIn("1 active", output.getvalue())
            self.assertEqual(cmd_cache(["clear"]), 0)
        self.assertIsNone(self.cache.get(1))


class Integration(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            patch.dict(os.environ, {"CROSS_ENGINE_CACHE_DIR": self.tmp}, clear=True)
        )

    def test_cli_cache_and_bypass(self):
        import cross_engine as cli

        args = ["compare", "--engines", "gecko", "Foo", "--json"]
        with (
            patch.object(
                cli, "gecko_rows", return_value=cli.EngineResult("gecko")
            ) as search,
            redirect_stdout(io.StringIO()) as out,
        ):
            cli.main([*args, "--cache"])
            cli.main([*args, "--cache"])
            self.assertEqual(search.call_count, 1)
            self.assertIn("cache hit", out.getvalue())
            cli.main([*args, "--cache", "--gecko-path", "dom"])
            with patch.dict(os.environ, CROSS_ENGINE_CACHE="1"):
                cli.main([*args, "--no-cache"])
            with patch.dict(os.environ, SRC_ACCESS_TOKEN="fixture"):
                cli.main([*args, "--cache"])
            self.assertEqual(search.call_count, 4)

    def test_exclude_partial_errors_and_local(self):
        import cross_engine as cli

        args = ["compare", "--engines", "gecko", "Foo", "--cache"]
        with (
            patch.object(
                cli,
                "gecko_rows",
                side_effect=[
                    cli.EngineResult("gecko", notes=["partial results"]),
                    TimeoutError(),
                ],
            ),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(cli.main(args), 0)
            self.assertEqual(cli.main(args), 1)
            cli.main([*args, "--local", "--gecko-root", self.tmp])
        self.assertFalse(storage._path().exists())

    def test_cat_revision_keys(self):
        import cross_engine as cli

        with (
            patch.object(cli, "gecko_cat", return_value=["hi"]) as cat,
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            for ref in ("main", "main", "other"):
                cli.main(["gecko", "cat", "foo", "--cache", "--ref", ref])
            self.assertEqual(cat.call_count, 2)
