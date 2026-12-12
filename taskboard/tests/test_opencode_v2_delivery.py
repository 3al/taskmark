# -*- coding: utf-8 -*-
"""Сквозные требования поставки OpenCode V2 (TASK-330)."""

from __future__ import annotations

import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend import baseline  # noqa: E402
from backend.config import DEFAULTS  # noqa: E402
from backend.scaffold import (agentic_diff, agentic_stale_details,  # noqa: E402
                              resolve_element, scaffold_project)

ROOT = Path(__file__).resolve().parent.parent
SKILLS = ROOT / "templates" / "agentic" / ".claude" / "skills"
OPENCODE_ONLY = {"claude": False, "opencode": True, "codex": False}


class LegacyProjectMigrationTest(unittest.TestCase):
    """Прежний V1-плагин обновляется явно и не уносит соседние файлы."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "проект"
        self.tasks = self.root / "tasks"
        self.cfg = {**DEFAULTS, "harnesses": OPENCODE_ONLY, "vault": False}
        scaffold_project(self.tasks, self.cfg,
                         {"harnesses": OPENCODE_ONLY, "vault": False})

    def test_legacy_plugin_moves_to_v2_with_backup(self) -> None:
        name = "opencode/attention-notify.js"
        plugin = self.root / ".opencode" / "plugin" / "attention-notify.js"
        legacy = ("export const AttentionNotify = async ({ directory }) => ({\n"
                  "  event: async () => {},\n"
                  "})\n")
        plugin.write_text(legacy, encoding="utf-8")
        baseline.write(self.root, "hooks", name, legacy, self.cfg)
        settings = self.root / "opencode.json"
        settings.write_text('{"custom": true}\n', encoding="utf-8")

        item = next(i for i in agentic_stale_details(self.root, self.cfg)
                    if i["part"] == "hooks" and i["name"] == name)
        self.assertEqual(baseline.OUTDATED, item["state"])
        diff = agentic_diff(self.root, "hooks", name, self.cfg)
        self.assertTrue(diff["ok"], diff)
        self.assertGreater(diff["added"], 0)

        done = resolve_element(self.root, "hooks", name, "template", self.cfg)

        self.assertTrue(done["ok"], done)
        self.assertEqual(legacy, (self.root / done["backup"]).read_text(encoding="utf-8"))
        self.assertIn("Plugin.define", plugin.read_text(encoding="utf-8"))
        self.assertEqual('{"custom": true}\n', settings.read_text(encoding="utf-8"))
        self.assertFalse(any(i["part"] == "hooks" and i["name"] == name
                             for i in agentic_stale_details(self.root, self.cfg)))


class SkillRuntimeSignatureTest(unittest.TestCase):
    """V2 отдаёт агенту тело без frontmatter — сигнатура должна быть в нём."""

    def test_every_argument_hint_is_present_in_the_body(self) -> None:
        checked = 0
        for path in sorted(SKILLS.glob("*/SKILL.md")):
            raw = path.read_text(encoding="utf-8")
            match = re.search(r'^argument-hint:\s*"(.*)"\s*$', raw, re.MULTILINE)
            if not match or not match.group(1):
                continue
            checked += 1
            hint = match.group(1)
            body = raw.split("---", 2)[-1]
            with self.subTest(skill=path.parent.name):
                self.assertIn(hint, body, "сигнатура осталась только во frontmatter")
                self.assertNotIn("в `argument-hint` его заголовка", body)
        self.assertGreaterEqual(checked, 12)


class VersionGuideTest(unittest.TestCase):
    """Стратегия версий видна до развёртывания и обновления окружения."""

    def test_guides_name_v2_minimum_and_v1_boundary(self) -> None:
        readme = (ROOT.parent / "README.md").read_text(encoding="utf-8")
        help_text = (ROOT.parent / "docs" / "help" / "01-start.md").read_text(encoding="utf-8")
        for text in (readme, help_text):
            self.assertIn("2.5.1", text)
            self.assertRegex(text, r"(?i)(1\.x|V1).*(не поддерж|не поддер)|не поддерж.*(1\.x|V1)")


class BrainstormV2ContractTest(unittest.TestCase):
    """Текст OpenCode-веток не предписывает агенту прежний task API."""

    def test_opencode_branches_use_subagent_sessions(self) -> None:
        for name in ("brainstorm", "brainstorm-team"):
            text = (SKILLS / name / "SKILL.md").read_text(encoding="utf-8")
            with self.subTest(skill=name):
                self.assertNotIn("task_id", text)
                self.assertNotIn("task(subagent_type", text)
                branches = [line for line in text.splitlines()
                            if line.startswith("**opencode:**")]
                self.assertTrue(branches)
                for branch in branches:
                    self.assertIn("subagent", branch)


if __name__ == "__main__":
    unittest.main()
