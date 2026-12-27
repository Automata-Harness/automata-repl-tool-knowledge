# SPDX-License-Identifier: MIT OR Apache-2.0
"""Tests for Python AST call and test-unit extraction."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import knowledge  # noqa: E402


def _by_name(rows: list[dict[str, object]]) -> dict[str, dict[str, object]]:
    return {str(row["name"]): row for row in rows}


class PythonExtractionTests(unittest.TestCase):
    def test_extracts_direct_method_and_imported_calls(self) -> None:
        source = """import helpers

def parse(value):
    return helpers.normalize(value)

class Store:
    def save(self, item):
        self.validate(item)
        return parse(item)

def outer():
    def inner():
        return hidden()
    return inner()
"""
        rows = knowledge._extract_python("pkg/mod.py", source, "hash")
        by_name = _by_name(rows)
        parse_extra = by_name["parse"]["extra"]
        store_extra = by_name["save"]["extra"]
        outer_extra = by_name["outer"]["extra"]
        assert isinstance(parse_extra, dict) and isinstance(store_extra, dict)
        assert isinstance(outer_extra, dict)
        store_row_extra = by_name["Store"]["extra"]
        assert isinstance(store_row_extra, dict)
        self.assertEqual(parse_extra["calls"], ["normalize"])
        self.assertEqual(store_extra["calls"], ["validate", "parse"])
        self.assertEqual(outer_extra["calls"], ["inner"])
        self.assertNotIn("calls", store_row_extra)

    def test_marks_python_tests_and_fixtures_semantically(self) -> None:
        source = """import pytest
from pkg.mod import parse

@pytest.fixture
def fixture_value():
    return 1

def helper(value):
    return parse(value)

def test_parse(fixture_value):
    assert helper(fixture_value)
"""
        rows = knowledge._extract_python("tests/test_math.py", source, "hash")
        by_name = _by_name(rows)
        test_extra = by_name["test_parse"]["extra"]
        fixture_extra = by_name["fixture_value"]["extra"]
        helper_extra = by_name["helper"]["extra"]
        assert isinstance(test_extra, dict)
        assert isinstance(fixture_extra, dict)
        assert isinstance(helper_extra, dict)
        self.assertIs(test_extra["is_test"], True)
        self.assertEqual(test_extra["test_kind"], "test")
        self.assertEqual(test_extra["calls"], ["helper"])
        self.assertIs(fixture_extra["is_test"], False)
        self.assertEqual(fixture_extra["test_kind"], "fixture")
        self.assertIs(helper_extra["is_test"], False)
        self.assertNotIn("test_kind", helper_extra)

    def test_non_python_test_markers_do_not_promote_python_helpers(self) -> None:
        source = """def helper():
    return 1

def TestContainer():
    return 2
"""
        rows = knowledge._extract_python("tests/test_helpers.py", source, "hash")
        by_name = _by_name(rows)
        for name in ("helper", "TestContainer"):
            extra = by_name[name]["extra"]
            assert isinstance(extra, dict)
            self.assertIs(extra["is_test"], False)

    def test_syntax_error_returns_no_symbols(self) -> None:
        rows = knowledge._extract_python("pkg/broken.py", "def broken(:\n", "hash")
        self.assertEqual(rows, [])


if __name__ == "__main__":
    unittest.main()
