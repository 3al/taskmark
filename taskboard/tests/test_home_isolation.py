"""Тесты не касаются личной папки Taskmark того, кто их запускает."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from backend import config, dispatch, registry


class HomeIsolationTest(unittest.TestCase):
    def test_personal_files_are_replaced_in_tests_and_their_scripts(self):
        temporary = Path(tempfile.gettempdir()).resolve()
        child = subprocess.run([sys.executable, "-c", "from pathlib import Path; print(Path.home())"],
                               capture_output=True, encoding="utf-8", check=True,
                               env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        for path in (config.GLOBAL_DIR, registry.PROJECTS_FILE, dispatch.store.path,
                     Path.home(), Path(child.stdout.strip())):
            with self.subTest(path=path):
                self.assertTrue(path.resolve().is_relative_to(temporary), "используется личная папка")

    def test_git_keeps_the_settings_of_the_machine(self):
        self.assertTrue(os.environ.get("GIT_CONFIG_GLOBAL"))


if __name__ == "__main__":
    unittest.main()
