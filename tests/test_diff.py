import unittest

from cross_engine_core import EngineResult, Row
from cross_engine_diff import combine, matrix


class DifferenceTests(unittest.TestCase):
    def test_absent_and_missing(self):
        results = [
            EngineResult("gecko", data={"members": ["a", "b"]}),
            EngineResult("webkit", data={"members": ["a"]}),
            EngineResult("blink", error="offline"),
        ]
        data = matrix(results, "foo.idl", ["a", "b"])
        self.assertEqual(
            data["members"]["b"],
            {
                "gecko": "present",
                "spec": "present",
                "webkit": "not_seen",
                "blink": "unknown",
            },
        )
        self.assertEqual(data["uncertain"], ["a"])
        self.assertEqual(data["different"], ["b"])

    def test_partial_interface(self):
        result = combine(
            EngineResult("gecko", data={"members": []}),
            EngineResult(
                "gecko",
                rows=[
                    Row(
                        "gecko",
                        "pref",
                        1,
                        "foo",
                        "url",
                        "github",
                        extra={"status": "true"},
                    )
                ],
            ),
            3,
        )
        self.assertEqual(
            matrix([result], "spec", ["other"])["members"]["other"]["gecko"], "unknown"
        )
        self.assertEqual(result.data["flags"][0]["name"], "foo")

    def test_unavailable_flags_do_not_change_idl_coverage(self):
        idl = EngineResult(
            "gecko",
            rows=[Row("gecko", "file", 1, "interface Example", "url", "searchfox")],
            data={"members": ["one"]},
        )
        result = combine(idl, EngineResult("gecko", error="offline"), 4)
        data = matrix([result], "spec.idl", ["one", "two"])
        self.assertEqual(data["members"]["two"]["gecko"], "not_seen")
        self.assertTrue(result.data["partial"])
