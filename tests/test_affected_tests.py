# SPDX-License-Identifier: MIT OR Apache-2.0
"""Tests for diff-aware affected-test selection in the knowledge REPL-Tool."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, cast, override

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import knowledge  # noqa: E402

CALC = """def parse(value):
    return _normalize(value)

def _normalize(value):
    return value.strip()

def wrapper(value):
    return parse(value)

def other():
    return 1
"""

TEST_CALC = """from pkg.calc import other, parse, wrapper

def helper(value):
    return wrapper(value)

def test_direct():
    assert parse("x")

def test_transitive():
    assert helper("x")

def test_unrelated():
    assert other() == 1
"""

TEST_PLAIN = """def test_plain():
    pass
"""

CONFIG_SOURCE = """VALUE = 1

def use_value():
    return VALUE
"""


def _change(path: str, **extra: object) -> dict[str, Any]:
    change: dict[str, Any] = {
        "path": path,
        "old_path": None,
        "status": "modified",
        "binary": False,
        "old_ranges": [],
        "new_ranges": [],
    }
    change.update(extra)
    return change


class AffectedTestsTests(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self._cwd = str(Path.cwd())
        self._old_root = os.environ.pop("REPLEN_WORKSPACE_ROOT", None)
        self._tmp = tempfile.TemporaryDirectory(
            prefix="replen-affected-", dir="/tmp/opencode"
        )
        self.workspace = Path(self._tmp.name)
        self._write(
            {
                "pkg/__init__.py": "",
                "pkg/calc.py": CALC,
                "tests/test_calc.py": TEST_CALC,
            }
        )
        os.chdir(self.workspace)
        refreshed = knowledge.refresh()
        self.assertTrue(refreshed["ok"])
        self.assertGreaterEqual(refreshed["targets"], 1)

    @override
    def tearDown(self) -> None:
        os.chdir(self._cwd)
        if self._old_root is not None:
            os.environ["REPLEN_WORKSPACE_ROOT"] = self._old_root
        else:
            os.environ.pop("REPLEN_WORKSPACE_ROOT", None)
        self._tmp.cleanup()

    def _write(self, files: dict[str, str]) -> None:
        for rel, text in files.items():
            path = self.workspace / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")

    def _refresh_after(self, files: dict[str, str]) -> None:
        self._write(files)
        refreshed = knowledge.refresh()
        self.assertTrue(refreshed["ok"])

    def _names(self, rows: list[dict[str, Any]]) -> list[str]:
        return [str(row["name"]) for row in rows]

    def test_direct_and_transitive_selection_with_hops_and_confidence(self) -> None:
        result = knowledge.affected_tests(
            changes=[_change("pkg/calc.py", old_ranges=[[2, 2]], new_ranges=[[2, 2]])]
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["claim"], knowledge.AFFECTED_CLAIM)
        self.assertEqual(result["changed_symbols"][0]["name"], "parse")
        direct = result["direct"]
        self.assertEqual(self._names(direct), ["test_direct"])
        self.assertEqual(direct[0]["hops"], 1)
        self.assertEqual(direct[0]["via"], "calls")
        self.assertAlmostEqual(direct[0]["confidence"], 0.9)
        self.assertEqual(self._names(result["transitive"]), ["test_transitive"])
        self.assertEqual(result["transitive"][0]["hops"], 3)
        self.assertNotIn("test_unrelated", self._names(direct + result["transitive"]))
        self.assertFalse(result["fallback"]["full_suite"])
        self.assertEqual(result["envelope"]["suite"], 3)
        self.assertEqual(result["envelope"]["selected"], 2)
        self.assertNotIn("affected_symbols", result)

    def test_changed_test_file_selects_all_test_units(self) -> None:
        result = knowledge.affected_tests(
            changes=[
                _change("tests/test_calc.py", old_ranges=[[6, 7]], new_ranges=[[6, 7]])
            ]
        )
        changed = self._names(result["changed_tests"])
        self.assertEqual(changed, ["test_direct", "test_transitive", "test_unrelated"])
        self.assertEqual(result["envelope"]["selected"], 3)
        self.assertFalse(result["fallback"]["full_suite"])

    def test_added_test_file_runs_all_new_tests(self) -> None:
        self._refresh_after({"tests/test_new.py": "def test_new():\n    assert 1\n"})
        result = knowledge.affected_tests(
            changes=[
                _change(
                    "tests/test_new.py",
                    status="added",
                    new_ranges=[[1, 2]],
                )
            ]
        )
        self.assertEqual(self._names(result["added_tests"]), ["test_new"])
        self.assertEqual(self._names(result["changed_tests"]), [])
        self.assertIn("test_new", self._names(result["added_tests"]))

    def test_unattributed_tests_always_run_and_are_not_capped(self) -> None:
        self._refresh_after({"tests/test_plain.py": TEST_PLAIN})
        result = knowledge.affected_tests(
            changes=[_change("pkg/calc.py", new_ranges=[[2, 2]])],
            max_tests=1,
        )
        self.assertEqual(self._names(result["unattributed"]), ["test_plain"])
        tests = (
            self._names(result["direct"])
            + self._names(result["transitive"])
            + self._names(result["unattributed"])
        )
        self.assertIn("test_plain", tests)

    def test_cycles_and_depth_clamp(self) -> None:
        self._refresh_after(
            {
                "pkg/cycle.py": (
                    "def a():\n    return b()\n\ndef b():\n    return a()\n"
                ),
                "tests/test_cycle.py": (
                    "from pkg.cycle import a\n\ndef test_cycle():\n    assert a()\n"
                ),
            }
        )
        result = knowledge.affected_tests(
            changes=[_change("pkg/cycle.py", new_ranges=[[2, 2]])],
            depth=99,
            explain=True,
        )
        self.assertEqual(self._names(result["direct"]), ["test_cycle"])
        self.assertEqual(result["envelope"]["depth"], 8)
        self.assertTrue(result["envelope"]["clamped"])
        self.assertFalse(result["fallback"]["full_suite"])
        affected = self._names(result["affected_symbols"])
        self.assertIn("b", affected)
        self.assertNotIn("a", affected)
        self.assertNotIn("test_cycle", affected)

    def test_max_tests_caps_attributed_rows_and_names_cut(self) -> None:
        files = {"pkg/many.py": "def target():\n    return 1\n"}
        tests = [
            "from pkg.many import target\n",
            "",
        ]
        for index in range(4):
            tests.extend([f"def test_{index}():", "    assert target() == 1", ""])
        files["tests/test_many.py"] = "\n".join(tests)
        self._refresh_after(files)
        result = knowledge.affected_tests(
            changes=[_change("pkg/many.py", new_ranges=[[2, 2]])], max_tests=2
        )
        self.assertEqual(len(result["direct"]), 2)
        self.assertEqual(result["envelope"]["cut"]["reason"], "max_tests")
        self.assertEqual(result["envelope"]["cut"]["kept"], 2)
        self.assertEqual(result["envelope"]["cut"]["dropped"], 2)

    def test_outside_symbol_change_widens_to_file_symbols(self) -> None:
        self._refresh_after(
            {
                "pkg/config.py": CONFIG_SOURCE,
                "tests/test_config.py": (
                    "from pkg.config import use_value\n\n"
                    "def test_use_value():\n"
                    "    assert use_value() == 1\n"
                ),
            }
        )
        result = knowledge.affected_tests(
            changes=[_change("pkg/config.py", old_ranges=[[1, 1]], new_ranges=[[1, 1]])]
        )
        self.assertIn("use_value", self._names(result["changed_symbols"]))
        self.assertIn("test_use_value", self._names(result["direct"]))
        self.assertTrue(
            any(row["kind"] == "outside_symbol" for row in result["unknown"])
        )
        self.assertFalse(result["fallback"]["full_suite"])

    def test_deleted_renamed_binary_config_and_unindexed_fallbacks(self) -> None:
        self._refresh_after({"settings.toml": "value = 1\n"})
        cases = [
            (_change("pkg/calc.py", status="deleted"), "deleted_path_unmapped"),
            (
                _change("pkg/calc.py", status="renamed", old_path="pkg/old.py"),
                "renamed_path_unmapped",
            ),
            (_change("pkg/calc.py", binary=True), "binary_file"),
            (_change("settings.toml", new_ranges=[[1, 1]]), "data_file"),
            (_change("missing.py", new_ranges=[[1, 1]]), "unindexed_path"),
        ]
        for change, kind in cases:
            with self.subTest(kind=kind):
                result = knowledge.affected_tests(changes=[change])
                self.assertTrue(result["fallback"]["full_suite"], kind)
                self.assertIn(kind, result["fallback"]["reasons"])
                self.assertTrue(
                    any(row["kind"] == kind for row in result["unknown"]), kind
                )

    def test_old_side_only_change_and_no_call_graph_fallback(self) -> None:
        result = knowledge.affected_tests(
            changes=[_change("pkg/calc.py", old_ranges=[[2, 2]], new_ranges=[])]
        )
        self.assertTrue(result["fallback"]["full_suite"])
        self.assertIn("old_side_unmapped", result["fallback"]["reasons"])
        self._refresh_after(
            {
                "pkg/lib.rs": "pub fn helper() -> i32 {\n    1\n}\n",
                "tests/test_lib.rs": "pub fn test_helper() {\n    assert!(true);\n}\n",
            }
        )
        rust = knowledge.affected_tests(
            changes=[_change("pkg/lib.rs", new_ranges=[[2, 2]])]
        )
        self.assertTrue(rust["fallback"]["full_suite"])
        self.assertIn("partial_call_graph", rust["fallback"]["reasons"])

    def test_explain_includes_affected_intermediate_symbols(self) -> None:
        result = knowledge.affected_tests(
            changes=[_change("pkg/calc.py", new_ranges=[[2, 2]])], explain=True
        )
        names = self._names(result["affected_symbols"])
        self.assertIn("wrapper", names)
        self.assertIn("helper", names)
        self.assertNotIn("parse", names)
        self.assertNotIn("test_direct", names)

    def test_diff_text_and_coarse_paths_inputs(self) -> None:
        diff = (
            "--- a/pkg/calc.py\n"
            "+++ b/pkg/calc.py\n"
            "@@ -2 +2 @@\n"
            "-    return _normalize(value)\n"
            "+    return _normalize(value) or ''\n"
        )
        result = knowledge.affected_tests(diff=diff)
        self.assertEqual(self._names(result["direct"]), ["test_direct"])
        coarse = knowledge.affected_tests(paths=["pkg/calc.py"])
        self.assertTrue(coarse["ok"])
        self.assertIn(
            "test_direct", self._names(coarse["direct"] + coarse["transitive"])
        )
        self.assertFalse(coarse["fallback"]["full_suite"])

    def test_deterministic_output_and_validation(self) -> None:
        changes = [_change("pkg/calc.py", new_ranges=[[2, 2]])]
        first = knowledge.affected_tests(changes=changes)
        second = knowledge.affected_tests(changes=changes)
        self.assertEqual(
            json.dumps(first, sort_keys=True), json.dumps(second, sort_keys=True)
        )
        cases = [
            ("no source", knowledge.affected_tests),
            (
                "two sources",
                lambda: knowledge.affected_tests(changes=changes, diff="x"),
            ),
            ("empty changes", lambda: knowledge.affected_tests(changes=[])),
            ("bad change item", lambda: knowledge.affected_tests(changes=["bad"])),
            (
                "traversal path",
                lambda: knowledge.affected_tests(changes=[{"path": "../outside.py"}]),
            ),
            (
                "bool depth",
                lambda: knowledge.affected_tests(changes=changes, depth=True),
            ),
            (
                "negative depth",
                lambda: knowledge.affected_tests(changes=changes, depth=-1),
            ),
            (
                "zero max_tests",
                lambda: knowledge.affected_tests(changes=changes, max_tests=0),
            ),
            (
                "bad explain",
                lambda: knowledge.affected_tests(
                    changes=changes, explain=cast("Any", "yes")
                ),
            ),
            (
                "reversed range",
                lambda: knowledge.affected_tests(
                    changes=[_change("pkg/calc.py", new_ranges=[[3, 2]])]
                ),
            ),
        ]
        for label, call in cases:
            with self.subTest(label=label), self.assertRaises(ValueError):
                call()


if __name__ == "__main__":
    unittest.main()
