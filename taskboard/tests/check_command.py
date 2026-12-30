"""Запуск `run-check` из теста. Истёкший срок объясняется: где стоял скрипт и что успела вывести команда."""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

STATUS_SCRIPT = Path(__file__).resolve().parents[1] / "templates/tasks/set_status.py"
# Незадолго до срока скрипт сам пишет свой стек: после обрыва спросить его уже нельзя
LAUNCH = ("import faulthandler, runpy, sys; faulthandler.dump_traceback_later({}, file=sys.stderr); "
          "sys.argv = sys.argv[1:]; runpy.run_path(sys.argv[0], run_name='__main__')")


def run_check(cwd: Path, *command: str, timeout: float = 30) -> subprocess.CompletedProcess:
    # Оборванный скрипт свою временную папку не уберёт, поэтому она лежит в нашей
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as scratch:
        try:
            return subprocess.run(
                [sys.executable, "-c", LAUNCH.format(timeout * .8), str(STATUS_SCRIPT), "run-check", "--", *command],
                cwd=cwd, capture_output=True, encoding="utf-8", errors="replace", timeout=timeout,
                env={**os.environ, "TMPDIR": scratch, "TEMP": scratch, "TMP": scratch})
        except subprocess.TimeoutExpired as expired:
            shown, errors = (text.decode("utf-8", "replace") if isinstance(text, bytes) else text or ""
                             for text in (expired.stdout, expired.stderr))
    place = re.search(r'set_status\.py", line (\d+) in (\w+)', errors)
    where = f"строка {place[1]}, {place[2]}" if place else "до запуска скрипта дело не дошло"
    steps = " · ".join(shown.split("\n")).strip(" ·") or "ничего"
    # Последняя строка попадает в краткий отчёт прогона, поэтому главное в ней
    raise AssertionError(f"{errors.strip()}\nСрок {timeout:g} с истёк. set_status.py: {where}. Команда вывела: {steps}")
