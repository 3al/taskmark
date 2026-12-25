"""Копия поставляемого скрипта в папке задач теста.

Копирование через этот модуль не считается чтением скрипта: тест, который его
только положил рядом и не запустил, от правок скрипта не зависит. Запущенную
копию прогон узнаёт по содержимому.
"""

from __future__ import annotations

from pathlib import Path


def install(script: Path, tasks_dir: Path) -> None:
    (tasks_dir / script.name).write_bytes(script.read_bytes())
