"""Готовый репозиторий для тестов: собирается один раз, дальше копируется.

Настоящий Git тестам диспетчера нужен, а повторять ради каждого проекта
`init`, настройку и первый коммит незачем: это семь запусков процесса.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
import shutil
import subprocess
import tempfile

_folder = tempfile.TemporaryDirectory(prefix="taskmark-git-", ignore_cleanup_errors=True)


@lru_cache(maxsize=None)
def _sample() -> Path:
    root = Path(_folder.name)

    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)

    git("init", "--initial-branch=dev", "--template=")
    git("config", "user.name", "Taskmark tests")
    git("config", "user.email", "taskmark@example.invalid")
    git("config", "core.autocrlf", "false")
    # Фоновое обслуживание Git меняло бы папку, пока её копируют или убирают
    git("config", "maintenance.auto", "false")
    git("config", "gc.auto", "0")
    (root / ".gitignore").write_text("/tasks/\n", encoding="utf-8")
    (root / "message.txt").write_text("исходный файл\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "Основа")
    return root


def repository(root: Path) -> None:
    """Сделать папку репозиторием с веткой `dev` и одним коммитом."""
    shutil.copytree(_sample(), root, dirs_exist_ok=True)
