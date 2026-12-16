import re
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

import cross_engine as cli
from cross_engine_core import EngineResult, Row
from cross_engine_local import LocalBackend
from cross_engine_perf import feature_pattern, perf


class Perf(unittest.TestCase):
    def test_normalize(self):
        for name in ("ResizeObserver", "resize_observer", "resize-observer"):
            for other in ("ResizeObserver", "resize_observer", "resize-observer"):
                self.assertRegex(other, re.compile(feature_pattern(name), re.I))

    def test_local_includes_hidden_benchmarks_once(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "PerformanceTests").mkdir()
            (root / "PerformanceTests/x.html").write_text("resize-observer")
            (root / "foo.cpp").write_text(
                "ResizeObserverX;\nclass ResizeObserver;\nTRACE_POINT(ResizeObserver);"
            )
            result = perf(
                LocalBackend("webkit", tmp),
                "ResizeObserver",
                10,
                Mock(side_effect=AssertionError()),
            )
            self.assertEqual(
                [row.kind for row in result.rows],
                ["benchmark", "instrumentation", "implementation", "implementation"],
            )
            self.assertEqual(result.rows[2].line, 2)
            self.assertIn("unavailable", result.notes[0])

    def test_balance(self):
        backend = Mock(
            engine="gecko", path="", user_path=None, capabilities=frozenset()
        )
        backend.scoped.return_value.search.return_value = EngineResult(
            "gecko",
            [
                Row("gecko", path, 1, text, "url", "searchfox")
                for path, text in [
                    ("testing/talos/x", "Foo"),
                    ("dom/x.cpp", "PROFILER_MARKER(Foo)"),
                    ("dom/y.cpp", "class Foo {}"),
                ]
            ],
        )
        commit = cli.commit_row(
            "gecko", "id", "2026-01-01", "author", "Fix Foo regression", "url", "commit"
        )
        result = perf(backend, "Foo", 4, Mock(return_value=([commit], 1)))
        self.assertEqual(
            [row.extra["category"] for row in result.rows],
            ["benchmark", "instrumentation", "implementation", "history"],
        )
        self.assertTrue(all(row.extra["reason"] for row in result.rows))
