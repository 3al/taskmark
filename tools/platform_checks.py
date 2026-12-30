"""Проверки Taskmark на текущей системе: запуск доски с нуля и полный набор тестов.

    py tools/platform_checks.py          # обе проверки
    py tools/platform_checks.py start    # только запуск доски
    py tools/platform_checks.py tests    # только тесты

То же самое GitHub Actions запускает на Windows, macOS и Linux после push в `dev`
(`.github/workflows/checks.yml`), там итог попадает на страницу прогона. Рабочая доска,
её порт, личные настройки и список проектов не затрагиваются: доска запускается из
копии во временной папке, со своей домашней папкой и на свободном порту.

Тесты идут на том Python, которым запущена проверка. Описание — `tools/platform_checks.md`.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import platform
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from collections import deque
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WINDOWS = os.name == "nt"
READY = 420.0   # секунд на установку зависимостей и первый ответ сервера
STOP = 20.0     # секунд на остановку сервера
HANG = 300      # секунд до обрыва зависшего теста: машины GitHub медленнее рабочей
TAIL = 40       # строк вывода в отчёте о сбое
CARD = "Проверка запуска"


class Failed(Exception):
    """Проверка не прошла, текст — причина для отчёта."""


# --- Отчёт -----------------------------------------------------------------


def publish(text: str) -> None:
    """Напечатать часть отчёта, а на GitHub добавить её и на страницу прогона."""
    print(f"\n{text}\n", flush=True)
    if page := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(page, "a", encoding="utf-8") as out:
            out.write(text + "\n\n")


def version(program: str) -> str:
    found = shutil.which(program)
    if not found:
        return "нет"
    done = subprocess.run([found, "--version"], capture_output=True, encoding="utf-8", errors="replace")
    number = re.search(r"\d+(\.\d+)+", done.stdout)
    return number[0] if number else "не отвечает"


def environment() -> str:
    system = f"macOS {platform.mac_ver()[0]}" if sys.platform == "darwin" else platform.platform()
    return (f"## {system} · Python {platform.python_version()}\n\n"
            f"Процессор {platform.machine()}, ядер {os.cpu_count()}. Git {version('git')}, Node {version('node')}, "
            f"zsh {version('zsh')}.")


def quoted(text: str) -> str:
    return "`" + text.replace("`", "'") + "`"


def ending(lines) -> str:
    """Конец вывода блоком: по нему видна причина сбоя."""
    return "\n".join(["```", *(line.rstrip().replace("```", "'''") for line in list(lines)[-TAIL:]), "```"])


# --- Запуск доски ----------------------------------------------------------


def copy_tool(root: Path, target: Path) -> None:
    """Файлы репозитория без зависимостей и личных данных, как после `git clone`."""
    done = subprocess.run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=root,
                          capture_output=True, encoding="utf-8")
    if done.returncode:
        raise Failed(f"не удалось получить список файлов: {done.stderr.strip()}")
    for name in filter(None, done.stdout.split("\0")):
        if (root / name).is_file():  # удалённый, но ещё не закоммиченный файл пропускаем
            (target / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(root / name, target / name)


def sample_project(folder: Path) -> Path:
    tasks = folder / "tasks"
    tasks.mkdir(parents=True)
    (tasks / "TASK-001-start.md").write_text(
        f"---\nid: TASK-001\ntitle: {CARD}\nstatus: backlog\ncreated: 2026-01-01\n---\n\n## Описание\n\nПример.\n",
        encoding="utf-8")
    (tasks / "board.md").write_text(
        f"# Tasks Board\n\n## Backlog\n\n- TASK-001 · [{CARD}](TASK-001-start.md) · Проверка · 2026-01-01\n",
        encoding="utf-8")
    return tasks


def free_port() -> int:
    while True:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        if port != 8765:  # порт рабочей доски
            return port


class Board:
    """Доска, запущенная из копии так, как её запускает пользователь."""

    def __init__(self, folder: Path) -> None:
        self.folder, self.tool, self.log = folder, folder / "taskmark", folder / "output.log"
        self.port = free_port()
        self.site = f"http://127.0.0.1:{self.port}"
        # Системный прокси к своему компьютеру не нужен
        self.open = urllib.request.build_opener(urllib.request.ProxyHandler({})).open
        home = folder / "home"
        home.mkdir()
        env = {name: value for name, value in os.environ.items() if not name.startswith(("TASKMARK_", "TASKBOARD_"))}
        env.update(HOME=str(home), USERPROFILE=str(home), APPDATA=str(home / "AppData/Roaming"), PYTHONIOENCODING="utf-8")
        with open(self.log, "wb") as out:
            self.process = subprocess.Popen(
                [sys.executable, str(self.tool / "taskboard.py"), "--yes", "--no-browser", "--port", str(self.port),
                 "--tasks-dir", str(folder / "project/tasks")],
                cwd=folder / "project", env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                start_new_session=not WINDOWS)

    def get(self, path: str, method: str = "GET") -> str:
        with self.open(urllib.request.Request(self.site + path, method=method), timeout=10) as answer:
            return answer.read().decode("utf-8", errors="replace")

    def health(self) -> dict | None:
        try:
            return json.loads(self.get("/api/health"))
        except (OSError, ValueError, http.client.HTTPException):
            return None

    def exited(self) -> bool:
        """Процесс завершился с ошибкой. В Windows перезапуск под своим окружением — новый процесс, прежний выходит с 0."""
        code = self.process.poll()
        return code is not None and not (WINDOWS and code == 0)

    def wait_ready(self) -> dict:
        end = time.monotonic() + READY
        while (state := self.health()) is None:
            if self.exited():
                raise Failed(f"процесс завершился с кодом {self.process.returncode}, сервер не ответил")
            if time.monotonic() > end:
                raise Failed(f"сервер не ответил за {READY:g} с")
            time.sleep(0.5)
        return state

    def check(self) -> None:
        state = self.wait_ready()
        if Path(state["tool_dir"]).resolve() != self.tool.resolve():
            raise Failed(f"ответил чужой сервер: {state['tool_dir']}")
        page = self.get("/")
        files = re.findall(r'(?:src|href)="(/assets/[^"]+)"', page)
        if 'id="root"' not in page or not files:
            raise Failed("вместо страницы доски пришло другое содержимое")
        for name in files:
            if self.get(name) != (self.tool / "taskboard/frontend/dist" / name[1:]).read_bytes().decode("utf-8"):
                raise Failed(f"файл страницы {name} пришёл не тем, что лежит в сборке")
        if CARD not in self.get("/api/board"):
            raise Failed("на доске нет карточки временного проекта")

    def stop(self) -> None:
        self.get("/api/server/stop", "POST")
        end = time.monotonic() + STOP
        while self.health() is not None or not WINDOWS and self.process.poll() is None:
            if time.monotonic() > end:
                raise Failed(f"сервер не остановился за {STOP:g} с")
            time.sleep(0.2)

    def kill(self) -> None:
        """Убрать процессы, оставшиеся после сбоя."""
        if WINDOWS:
            # После перезапуска под своим окружением номер процесса неизвестен, а папка в команде — только наша
            script = ("Get-CimInstance Win32_Process | Where-Object { $_.ProcessId -ne $PID -and $_.CommandLine -and "
                      "$_.CommandLine.Contains($env:BOARD_FOLDER) } | "
                      "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }")
            subprocess.run(["powershell.exe", "-NoProfile", "-Command", script], capture_output=True,
                           env={**os.environ, "BOARD_FOLDER": str(self.folder)})
        else:
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        self.process.wait(10)

    def output(self) -> list[str]:
        return self.log.read_text(encoding="utf-8", errors="replace").splitlines()


def check_start(root: Path, folder: Path) -> bool:
    """Поставить копию с нуля, открыть доску на временном проекте и остановить её."""
    started, board = time.monotonic(), None
    print("Запуск доски: ставлю зависимости и жду сервер.", flush=True)
    try:
        copy_tool(root, folder / "taskmark")
        sample_project(folder / "project")
        board = Board(folder)
        board.check()
        board.stop()
    except (Failed, OSError, ValueError, KeyError, http.client.HTTPException) as error:
        reason = str(error) if isinstance(error, Failed) else f"{type(error).__name__}: {error}"
        if board:
            board.kill()
        publish("\n".join([f"### Запуск доски: провал\n\n{reason[:1].upper()}{reason[1:]}.",
                           *(["\nКонец вывода:\n", ending(board.output())] if board else [])]))
        return False
    fresh = ("Зависимости поставлены с нуля" if environment_python(folder)
             else "Зависимости взяты из Python, которым запущена проверка, их установка не проверена")
    publish(f"### Запуск доски: прошёл за {time.monotonic() - started:.0f} с\n\n"
            f"{fresh}. Страница и её файлы открываются, карточка временного проекта на доске, сервер остановлен.")
    return True


def environment_python(folder: Path) -> Path | None:
    """Python окружения, которое поставила проверка запуска."""
    path = folder / "taskmark/taskboard/.venv" / ("Scripts/python.exe" if WINDOWS else "bin/python")
    return path if path.is_file() else None


def remove(folder: Path) -> bool:
    # Windows отпускает файлы завершённого процесса не сразу
    for _ in range(20):
        shutil.rmtree(folder, ignore_errors=True)
        if not folder.exists():
            return True
        time.sleep(0.5)
    return False


# --- Тесты -----------------------------------------------------------------


def check_tests(folder: Path, top: Path, jobs: int | None) -> bool:
    """Полный набор. Долгие тесты и общее время только предупреждают, падения и зависания проваливают."""
    result = folder / "result.json"
    command = [str(environment_python(folder) or sys.executable), str(ROOT / "tools/run_tests.py"), "--all", "--warn-time",
               "--hang", str(HANG), "--top", str(top), "--result", str(result), *(["--jobs", str(jobs)] if jobs else [])]
    last: deque[str] = deque(maxlen=TAIL)
    with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          encoding="utf-8", errors="replace", env={**os.environ, "PYTHONIOENCODING": "utf-8"}) as process:
        for line in process.stdout:
            print(line, end="", flush=True)
            last.append(line)
    passed = process.returncode == 0
    if not result.is_file():
        publish(f"### Тесты: прогон не состоялся, код {process.returncode}\n\n{ending(last)}")
        return False
    publish(tests_report(json.loads(result.read_text(encoding="utf-8")), passed))
    return passed


def tests_report(found: dict, passed: bool) -> str:
    failed, skipped, over = found["failed"], found["skipped"], found["over"]
    parts = [f"### Тесты: {'прошли' if passed else 'провал'}",
             f"Выполнено {found['tests']} за {found['elapsed']} с, упало {len(failed)}, пропущено {len(skipped)}."]
    if failed:
        parts.append("**Упали**\n\n" + "\n".join(f"- `{name}`: {quoted(reason)}" for name, reason in failed.items()))
    if skipped:
        reasons: dict[str, list[str]] = {}
        for name, reason in skipped.items():
            reasons.setdefault(reason, []).append(name)
        parts.append("**Пропущены**\n\n" + "\n".join(
            f"- {reason}: {len(names)}\n" + "\n".join(f"  - `{name}`" for name in sorted(names))
            for reason, names in sorted(reasons.items(), key=lambda item: -len(item[1]))))
    if over:
        parts.append("**Предупреждение: долгие тесты**\n\n" + "\n".join(f"- `{name}`" for name in over))
    return "\n\n".join(parts)


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Проверки Taskmark на текущей системе")
    parser.add_argument("part", nargs="?", choices=("start", "tests"), help="одна проверка; без неё идут обе")
    parser.add_argument("--jobs", type=int, help="число процессов с тестами")
    parser.add_argument("--root", type=Path, default=ROOT, help=argparse.SUPPRESS)
    parser.add_argument("--top", type=Path, default=ROOT / "taskboard", help=argparse.SUPPRESS)
    args = parser.parse_args()
    publish(environment())
    folder = Path(tempfile.mkdtemp(prefix="taskmark-checks-")).resolve()
    passed = True
    try:
        if args.part != "tests":
            passed = check_start(args.root, folder)
        if args.part != "start":
            passed = check_tests(folder, args.top, args.jobs) and passed
    finally:
        if not remove(folder):
            publish(f"**Временная папка не убрана:** `{folder}`")
            passed = False
    return int(not passed)


if __name__ == "__main__":
    raise SystemExit(main())
