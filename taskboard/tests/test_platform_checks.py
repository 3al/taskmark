"""Проверки текущей системы: запуск доски с нуля, отчёт о тестах, код возврата.

Команда запускается так же, как у разработчика и на GitHub. Доска здесь настоящая,
только зависимости берутся из Python прогона: их установку проверяет сама команда.
"""

from __future__ import annotations

import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

TESTS = Path(__file__).resolve().parent
SCRIPT = TESTS.parents[1] / "tools/platform_checks.py"


class PlatformChecksTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.page, self.scratch, self.home = self.root / "page.md", self.root / "scratch", self.root / "home"
        self.scratch.mkdir()
        self.home.mkdir()

    def run_checks(self, *args: str, code: int) -> str:
        """Запустить команду как на GitHub и вернуть отчёт со страницы прогона."""
        scratch = str(self.scratch)
        done = subprocess.run(
            [sys.executable, str(SCRIPT), *args], capture_output=True, encoding="utf-8", timeout=100,
            env={**os.environ, "GITHUB_STEP_SUMMARY": str(self.page), "TMPDIR": scratch, "TEMP": scratch, "TMP": scratch,
                 "HOME": str(self.home), "USERPROFILE": str(self.home)})
        self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        report = self.page.read_text(encoding="utf-8")
        for part in report.split("\n\n"):
            self.assertIn(part, done.stdout, "в терминале отчёт тот же")
        self.assertEqual(list(self.scratch.iterdir()), [], "временные файлы остались")
        return report

    def broken_tool(self) -> str:
        """Копия Taskmark, которая падает при запуске."""
        tool = self.root / "tool"
        tool.mkdir()
        (tool / "taskboard.py").write_text("print('поломка при запуске')\nraise SystemExit(3)\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q", str(tool)], check=True, capture_output=True)
        return str(tool)

    def suite(self, body: str) -> str:
        top = self.root / "suite"
        (top / "tests").mkdir(parents=True)
        (top / "tests/__init__.py").touch()
        shutil.copy(TESTS / "slow.py", top / "tests")
        (top / "tests/test_sample.py").write_text("import unittest\n" + textwrap.dedent(body), encoding="utf-8")
        return str(top)

    def test_board_opens_sample_project_and_stops(self) -> None:
        report = self.run_checks("start", code=0)
        self.assertIn(f"Python {platform.python_version()}", report)
        self.assertRegex(report, r"Git \d+\.\d+")
        self.assertIn("Запуск доски: прошёл", report)
        self.assertNotIn("Тесты", report)
        self.assertEqual(list(self.home.iterdir()), [], "проверка изменила личные настройки")

    def test_broken_board_is_explained_and_tests_still_run(self) -> None:
        top = self.suite("""
            class Sample(unittest.TestCase):
                def test_pass(self): pass
            """)
        report = self.run_checks("--root", self.broken_tool(), "--top", top, code=1)
        self.assertIn("Запуск доски: провал", report)
        self.assertIn("кодом 3", report)
        self.assertIn("поломка при запуске", report)
        self.assertIn("Тесты: прошли", report)

    def test_report_names_failed_and_skipped_tests_with_reasons(self) -> None:
        report = self.run_checks("tests", "--top", self.suite("""
            class Sample(unittest.TestCase):
                def test_pass(self): pass
                def test_bad(self): self.fail("неверный ответ")
                @unittest.skip("нет программы")
                def test_skip(self): pass
            """), code=1)
        self.assertIn("Тесты: провал", report)
        self.assertRegex(report, r"Выполнено 3 за \d+ с, упало 1, пропущено 1")
        self.assertRegex(report, r"tests\.test_sample\.Sample\.test_bad.*неверный ответ")
        self.assertRegex(report, r"нет программы: 1\n.*tests\.test_sample\.Sample\.test_skip")

    def test_run_that_did_not_start_is_a_failure(self) -> None:
        empty = self.root / "empty"
        empty.mkdir()
        report = self.run_checks("tests", "--top", str(empty), code=1)
        self.assertIn("прогон не состоялся", report)
        self.assertIn("Не удалось собрать тесты", report)


if __name__ == "__main__":
    unittest.main()
