"""Установка зависимостей при запуске: причина отказа видна, недоделанная установка повторяется."""

from __future__ import annotations

import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from tests.test_project_from_cwd import load_launcher


class Restarted(Exception):
    """Запускатель дошёл до перезапуска под своим окружением."""


class InstallTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.venv = Path(temp.name) / "venv"
        self.launcher = load_launcher()
        self.marks = Path(temp.name) / "installs"
        for name, value in (("VENV_DIR", self.venv), ("deps_installed", lambda: False),
                            ("venv_python", lambda: self.python)):
            patch = mock.patch.object(self.launcher, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.python = Path(temp.name) / "нет окружения"

    def start(self, installer: str) -> str:
        """Запустить установку, где вместо pip и venv выполняется `installer`, и вернуть вывод."""
        run, out = self.launcher.subprocess.run, io.StringIO()

        def replaced(command, **options):
            with self.marks.open("a", encoding="utf-8") as log:
                log.write(command[2] + "\n")
            return run([sys.executable, "-c", installer], **options)

        with mock.patch.object(self.launcher.subprocess, "run", replaced), mock.patch("sys.stdout", out), \
                mock.patch.object(self.launcher.os, "execv", side_effect=Restarted):
            try:
                self.launcher.ensure_deps(True)
            except Restarted:
                out.write("ПЕРЕЗАПУСК")
            except SystemExit as stop:
                out.write(f"ВЫХОД {stop.code}")
        return out.getvalue()

    def installs(self) -> list[str]:
        return self.marks.read_text(encoding="utf-8").split() if self.marks.exists() else []

    def test_failed_installation_names_the_reason(self) -> None:
        output = self.start("import sys; print('подробности'); sys.exit('ERROR: нет места на диске')")
        self.assertIn("ERROR: нет места на диске", output)
        self.assertIn("ВЫХОД 1", output)
        self.assertNotIn("Traceback", output)

    def test_successful_installation_restarts_in_the_environment(self) -> None:
        self.assertIn("ПЕРЕЗАПУСК", self.start("pass"))
        self.assertEqual(self.installs(), ["venv", "pip"])

    def test_interrupted_installation_is_finished_by_the_next_start(self) -> None:
        """Окружение есть, а библиотек в нём нет: иначе запуск перезапускал бы сам себя без конца."""
        self.python = Path(sys.executable)
        self.assertIn("ПЕРЕЗАПУСК", self.start("pass"))
        self.assertEqual(self.installs(), [], "в готовое окружение запуск просто переходит")
        with mock.patch.object(self.launcher, "in_venv", return_value=True):
            self.assertIn("ПЕРЕЗАПУСК", self.start("pass"))
        self.assertEqual(self.installs(), ["pip"])


class RequirementsTest(unittest.TestCase):
    def test_file_is_ascii(self) -> None:
        """Старый pip, который ставится с Python 3.10, читает файл в кодировке системы.

        Русский комментарий в UTF-8 не читается в cp1252, и доска не устанавливалась
        на Windows с западноевропейской кодировкой.
        """
        text = (Path(__file__).resolve().parents[1] / "requirements.txt").read_bytes()
        self.assertTrue(text.isascii(), "в requirements.txt допустима только латиница")


if __name__ == "__main__":
    unittest.main()
