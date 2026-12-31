# SPDX-License-Identifier: MIT OR Apache-2.0
"""Automatic build and incremental refresh tests for the knowledge tool."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import override

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import knowledge  # noqa: E402


class IncrementalRefreshTests(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self._cwd = str(Path.cwd())
        self._old_root = os.environ.pop("REPLEN_WORKSPACE_ROOT", None)
        self._tmp = tempfile.TemporaryDirectory(
            prefix="replen-knowledge-incremental-", dir="/tmp/opencode"
        )
        self.workspace = Path(self._tmp.name)
        self._write(
            {
                "pkg/calc.py": "def parse(value):\n    return value.strip()\n",
                "pkg/other.py": "def stable():\n    return 1\n",
            }
        )
        os.chdir(self.workspace)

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

    def _names(self, result: dict[str, object]) -> list[str]:
        items = result.get("results")
        if not isinstance(items, list):
            return []
        out: list[str] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            target = item.get("target")
            if isinstance(target, dict) and isinstance(target.get("name"), str):
                out.append(str(target["name"]))
        return out

    def test_any_knowledge_call_builds_and_refreshes_without_manual_refresh(
        self,
    ) -> None:
        first = knowledge.search(aspects=["parse"])
        self.assertIn("parse", self._names(first))

        self._write(
            {
                "pkg/calc.py": "def renamed(value):\n    return value.strip()\n",
            }
        )
        refreshed = knowledge.search(aspects=["renamed"])
        self.assertIn("renamed", self._names(refreshed))
        stale = knowledge.search(aspects=["parse"])
        self.assertNotIn("parse", self._names(stale))

    def test_refresh_skips_unchanged_files_and_only_reextracts_touched(self) -> None:
        self.assertTrue(knowledge.status().get("ok"))
        self._write(
            {
                "pkg/calc.py": "def parse(value):\n    return value.strip().lower()\n",
            }
        )
        first = knowledge.refresh()
        self.assertEqual(first["updated_files"], 1)
        self.assertGreaterEqual(first["unchanged_files"], 1)
        second = knowledge.refresh()
        self.assertEqual(second["updated_files"], 0)
        self.assertEqual(second["removed_files"], 0)
        self.assertGreaterEqual(second["unchanged_files"], 2)
        self.assertEqual(second["revision"], first["revision"])

    def test_deleted_file_is_pruned_on_next_call(self) -> None:
        self.assertIn("stable", self._names(knowledge.search(aspects=["stable"])))
        (self.workspace / "pkg" / "other.py").unlink()
        result = knowledge.search(aspects=["stable"])
        self.assertNotIn("stable", self._names(result))
        refreshed = knowledge.refresh()
        self.assertEqual(refreshed["removed_files"], 0)

    def test_config_change_is_detected_without_manual_refresh(self) -> None:
        config = self.workspace / ".replen" / "knowledge" / "config.toml"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(
            '[[target]]\nsource = "inline:note"\nbrief = "zephyr guide"\ntext = "zephyr guide text"\n',
            encoding="utf-8",
        )
        self.assertIn("zephyr", str(knowledge.search(aspects=["zephyr"])).lower())
        config.write_text(
            '[[target]]\nsource = "inline:note"\nbrief = "quasar guide"\ntext = "quasar guide text"\n',
            encoding="utf-8",
        )
        result = knowledge.search(aspects=["quasar"])
        self.assertIn("quasar", str(result).lower())
        self.assertNotIn("zephyr", str(result).lower())


if __name__ == "__main__":
    unittest.main()
