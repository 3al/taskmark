"""Общая для всех рабочих копий папка прогонов и признак «сейчас идут тесты».

Лежит в служебной папке Git основного проекта: её видят все рабочие копии, а в
репозиторий она не попадает. Занятость держится на блокировке файла, поэтому
после гибели процесса она снимается сама.
"""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

NAME = "taskmark-tests"


def common_git(root: Path) -> Path | None:
    """Служебная папка Git, общая для рабочих копий; None — это не корень репозитория."""
    try:
        done = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir", "--show-toplevel"],
                              cwd=root, capture_output=True, encoding="utf-8", errors="replace",
                              stdin=subprocess.DEVNULL)
    except OSError:
        return None
    lines = done.stdout.splitlines()
    if done.returncode or len(lines) != 2 or Path(lines[1]).resolve() != Path(root).resolve():
        return None
    return Path(lines[0])


def shared_folder(root: Path) -> Path | None:
    git = common_git(root)
    if git is None:
        return None
    (git / NAME / "runs").mkdir(parents=True, exist_ok=True)
    return git / NAME


class Lock:
    """Блокировка файла на время жизни процесса."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.file = None

    def take(self) -> bool:
        file = open(self.path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt
                file.seek(0)
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            file.close()
            return False
        self.file = file
        return True

    def drop(self) -> None:
        if self.file:
            self.file.close()
            self.file = None


class Presence:
    """Отметка обычного прогона: пока она держится, фоновый уступает."""

    def __init__(self, shared: Path | None) -> None:
        self.lock = Lock(shared / "runs" / str(os.getpid())) if shared else None

    def __enter__(self) -> None:
        # Файл на миг занимает фоновый прогон, когда проверяет, жив ли владелец
        for _ in range(50 if self.lock else 0):
            if self.lock.take():
                break
            time.sleep(0.02)

    def __exit__(self, *_) -> None:
        if self.lock:
            self.lock.drop()
            self.lock.path.unlink(missing_ok=True)


def tests_running(shared: Path) -> bool:
    """Идёт ли сейчас хотя бы один обычный прогон в любой рабочей копии."""
    for path in (shared / "runs").iterdir():
        lock = Lock(path)
        try:
            if not lock.take():
                return True
            lock.drop()
            path.unlink(missing_ok=True)  # осталась от погибшего прогона
        except OSError:
            continue
    return False
