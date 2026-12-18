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
                    cli.EngineResult("gecko", data={"partial": True}),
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


class ProviderCoverage(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.enterContext(
            patch("urllib.request.urlopen", side_effect=AssertionError("offline"))
        )
        self.enterContext(patch.object(Cache, "get", return_value=None))
        self.put = self.enterContext(patch.object(Cache, "put"))

    def compare(self, engine, mode="search", path="", query="Example"):
        import cross_engine as cli

        return cli.execute_mode(
            cli.RemoteBackend(engine, path, path or None),
            cli.Request(
                mode, query, cli.validated_query(query, mode), 5, False, cache=True
            ),
        )

    def test_github_interrupted_second_page(self):
        commit = dict(
            sha="abc",
            html_url="url",
            commit=dict(
                author={"name": "A"}, committer={"date": "2026-01-01"}, message="other"
            ),
        )
        with patch(
            "cross_engine.github_api", side_effect=[[commit] * 100, TimeoutError()]
        ):
            result = self.compare("gecko", "news", "dom")
        self.assertEqual(result.data["scanned"], 100)
        self.assertEqual(result.rows, [])
        self.assertTrue(result.data["partial"])
        self.put.assert_not_called()

    def test_github_missing_first_page(self):
        missing = {"items": [], "total_count": 3}
        with (
            patch("cross_engine.github_api", return_value=missing),
            patch("cross_engine_history._fetch", return_value=missing),
        ):
            news = self.compare("gecko", "news")
            issues = self.compare("blink", "bugs")
        self.assertTrue(news.data["partial"])
        self.assertEqual(issues.data["commits_checked"], 0)
        self.put.assert_not_called()

    def test_timeout_only_in_specification(self):
        with patch(
            "cross_engine.searchfox_search", side_effect=[{}, {"*timedout*": True}]
        ):
            result = self.compare("gecko", "idl")
        self.assertTrue(result.data["spec_partial"])
        self.assertFalse(result.data.get("partial"))
        self.put.assert_not_called()

    def test_incomplete_expectations_with_no_baseline(self):
        import webkit

        with (
            patch("cross_engine._fetch_lines", return_value=[]),
            patch.object(
                webkit, "search_files", return_value=webkit.SearchOutcome(partial=True)
            ),
            patch.object(
                webkit, "fetch_file_contents", side_effect=webkit.RemoteFileNotFound()
            ),
        ):
            result = self.compare("webkit", "wpt", query="dom/example.html")
        self.assertTrue(result.data["partial"])
        self.assertFalse(result.rows)
        self.put.assert_not_called()

    def test_interrupted_and_skipped_streams(self):
        import webkit

        for stream in (
            b'event: progress\ndata: {"done":false}\n',
            b'event: progress\ndata: {"skipped":[{}]}\nevent: done\ndata: {}\n',
            b'event: progress\ndata: {"done":true,"matchCount":2}\n',
        ):
            for engine in ("webkit", "blink"):
                with (
                    self.subTest(stream=stream, engine=engine),
                    patch.object(webkit, "BACKEND", "sourcegraph"),
                    patch("chromium.FALLBACK", "always"),
                    patch.object(
                        webkit,
                        "_open",
                        side_effect=lambda _, payload=stream: io.BytesIO(payload),
                    ),
                ):
                    result = self.compare(engine)
                    self.assertIsNone(result.error)
                    self.assertTrue(result.data["partial"])
                    self.assertEqual(result.rows, [])
        self.put.assert_not_called()

    def test_grimoire_empty_continuation_in_idl(self):
        import chromium

        with (
            patch.object(chromium, "FALLBACK", "off"),
            patch.object(
                chromium,
                "fetch_search",
                return_value=chromium.SearchResult(next_page_token="more"),
            ),
        ):
            result = self.compare("blink", "idl")
        self.assertTrue(result.data["partial"])
        self.assertTrue(result.data["spec_partial"])
        self.put.assert_not_called()

    def test_partial_nested_candidate_search(self):
        import cross_engine as cli

        hit = cli.Row("gecko", "dom/Example.cpp", 1, "Example", "", "searchfox")
        with (
            patch.object(
                cli.RemoteBackend,
                "find",
                return_value=cli.EngineResult("gecko", error="offline"),
            ),
            patch.object(
                cli.RemoteBackend,
                "search",
                return_value=cli.EngineResult("gecko", [hit]),
            ),
            patch.object(
                cli.RemoteBackend, "read", side_effect=cli.RemoteFileNotFound()
            ),
            patch.object(cli.RemoteBackend, "history", return_value=[]),
        ):
            result = self.compare("gecko", "owners")
        self.assertEqual(result.data["target"], hit.path)
        self.assertTrue(result.data["partial"])
        self.assertFalse(result.rows)
        self.put.assert_not_called()

    def test_partial_nested_search_in_perf(self):
        with (
            patch("cross_engine.searchfox_search", return_value={"*timedout*": True}),
            patch("cross_engine.commit_search", return_value=([], 0)),
        ):
            result = self.compare("gecko", "perf")
        self.assertTrue(result.data["partial"])
        self.assertFalse(result.rows)
        self.put.assert_not_called()

    def test_partial_flags_keep_idl_coverage(self):
        import cross_engine as cli

        row = cli.Row("gecko", "Example.webidl", 1, "Example", "", "searchfox")
        with (
            patch.object(
                cli, "idl_engine", return_value=cli.EngineResult("gecko", [row])
            ),
            patch.object(
                cli,
                "_flag_rows",
                return_value=cli.EngineResult("gecko", data={"partial": True}),
            ),
        ):
            result = self.compare("gecko", "diff")
        self.assertFalse(result.data["idl_incomplete"])
        self.assertTrue(result.data["partial"])
        self.put.assert_not_called()

    def test_complete_fallback_is_cacheable(self):
        import webkit

        with (
            patch.object(webkit, "BACKEND", "auto"),
            patch.object(
                webkit,
                "searchfox_search",
                side_effect=webkit.SearchfoxUnavailable("offline"),
            ),
            patch.object(
                webkit,
                "_open",
                return_value=io.BytesIO(b'event: progress\ndata: {"done":true}\n'),
            ),
        ):
            result = self.compare("webkit")
        self.assertTrue(result.complete)
        self.assertIn("unavailable", result.notes[0])
        self.put.assert_called_once()
