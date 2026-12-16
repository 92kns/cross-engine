"""Ownership rules and metadata fixtures."""

import unittest
from unittest.mock import Mock

from cross_engine_common import RemoteFileNotFound
from cross_engine_core import EngineResult, Row
from cross_engine_owners import MAX_READS, owners


def component_rule(pattern, name):
    return f'with Files("{pattern}"):\n    BUG_COMPONENT = ("Core", "{name}")'


def repository(engine, files):
    def read(path):
        if path not in files:
            raise RemoteFileNotFound(path)
        return files[path].splitlines()

    return Mock(
        engine=engine, read=Mock(side_effect=read), history=Mock(return_value=[])
    )


class OwnershipTests(unittest.TestCase):
    def test_chromium_scope(self):
        repo = repository(
            "blink",
            {
                "a/b/file.cc": "",
                "a/b/OWNERS": "child@example.org\nper-file *.h=header@example.org",
                "a/OWNERS": "parent@example.org\nfile://shared/OWNERS\nset noparent",
                "shared/OWNERS": "peer@example.org\nfile://a/OWNERS",
                "OWNERS": "root@example.org",
            },
        )
        result = owners(repo, "a/b/file.cc", 10)
        self.assertEqual(
            [r.extra["owner"] for r in result.rows],
            ["child@example.org", "parent@example.org", "peer@example.org"],
        )
        self.assertEqual(result.rows[-1].path, "shared/OWNERS")
        self.assertIn("#L1", result.rows[-1].url)
        repo.history.assert_not_called()

    def test_per_file_noparent(self):
        repo = repository(
            "chromium",
            {
                "a/file.cc": "",
                "a/OWNERS": "general@example.org\n"
                "per-file *.cc=set noparent\nper-file *.cc=only@example.org",
                "OWNERS": "root@example.org",
            },
        )
        result = owners(repo, "a/file.cc", 10)
        self.assertEqual([r.extra["owner"] for r in result.rows], ["only@example.org"])

    def test_implementation_component_and_recent_contributor(self):
        repo = repository(
            "gecko",
            {
                "moz.build": component_rule("**", "General"),
                "dom/moz.build": component_rule("**/*.cpp", "DOM"),
                "dom/base/moz.build": component_rule("*.h", "Other"),
            },
        )
        repo.find.return_value = EngineResult(
            "gecko",
            [
                Row("gecko", path, 0, "", "", "searchfox")
                for path in (
                    "dom/test/Feature.cpp",
                    "dom/base/Feature.h",
                    "dom/base/Feature.cpp",
                )
            ],
        )
        repo.history.return_value = [
            Row("gecko", "", 0, "", "url", "github", extra={"author": "Author"})
        ]
        result = owners(repo, "Feature", 10)
        self.assertEqual(result.data["target"], "dom/base/Feature.cpp")
        component, contributor = result.rows
        self.assertEqual(component.extra["component"], "DOM")
        self.assertEqual(component.line, 2)
        self.assertEqual(contributor.kind, "contributor")
        self.assertFalse(contributor.extra["formal"])

    def test_webkit_last_matching_rule_and_metadata(self):
        repo = repository(
            "webkit",
            {
                "Source/Core/page/Foo.cpp": "",
                ".github/CODEOWNERS": "* @all\n/Source/Core/ @reviewer\n"
                "/Source/Core/* @direct",
                "metadata/contributors.json": '[{"name":"One","github":"reviewer"}]',
            },
        )
        row = owners(repo, "Source/Core/page/Foo.cpp", 5).rows[0]
        self.assertEqual(row.kind, "reviewer")
        self.assertEqual(row.extra["reviewers"], ["@reviewer"])
        self.assertIn("One", row.text)

    def test_final_component_rule(self):
        repo = repository(
            "gecko",
            {
                "dom/Foo.cpp": "",
                "moz.build": component_rule("dom/*", "Specific") + "\n    FINAL = True",
                "dom/moz.build": component_rule("**", "General"),
            },
        )
        self.assertEqual(
            owners(repo, "dom/Foo.cpp", 1).rows[0].extra["component"], "Specific"
        )

    def test_bounded_parent_lookups_and_traversal(self):
        path = "dir/" * 30 + "file.cc"
        repo = repository("blink", {path: ""})
        result = owners(repo, path, 1)
        self.assertTrue(result.data["partial"])
        self.assertLessEqual(repo.read.call_count, MAX_READS + 1)
        with self.assertRaises(ValueError):
            owners(repo, "../file.cc", 1)
