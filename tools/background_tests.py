"""Полный прогон тестов в фоне после сдачи задач. Только для репозитория Taskmark.

    py tools/background_tests.py            # проверить всё, что уже внесено в dev
    py tools/background_tests.py --status   # чем кончился прошлый прогон

Команда сразу возвращает управление. Дальше один на проект наблюдатель:

- ждёт минуту тишины: ни одна рабочая копия не гоняет тесты и `dev` не меняется,
  поэтому несколько сдач подряд попадают в один прогон;
- проверяет отдельную копию `dev` с приоритетом ниже обычного и меньшим числом процессов;
- уступает: пока идёт обычный прогон, новых тестов не начинает, потом продолжает;
- записывает карту «тест → строки», по которой выбираются тесты для правок;
- при провале отправляет ведущему событие с задачами, внесёнными с прошлого
  успешного прогона, при успехе — с теми из них, что ещё ждут приёмки.

Тест дольше порога прогон не проваливает: его называют вывод прогона и `--status`.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from run_shared import Lock, shared_folder, tests_running

QUIET = 60.0   # секунд без прогонов и новых сдач до начала
JOBS = 6       # обычный прогон берёт 8, фоновому оставляем меньше
FAILED, PASSED = "full_run_failed", "full_run_passed"
TASK = re.compile(r"\bTASK-\d{3,}\b")


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "core.quotePath=false", *args], cwd=root, check=True, capture_output=True,
                          stdin=subprocess.DEVNULL, encoding="utf-8", errors="replace").stdout.strip()


def main_folder(root: Path) -> Path:
    """Основная папка проекта: первая в списке рабочих копий."""
    return Path(git(root, "worktree", "list", "--porcelain").splitlines()[0].removeprefix("worktree "))


def branch_of(root: Path) -> str:
    try:
        stored = json.loads((root / "tasks/.taskboard.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        stored = {}
    return stored.get("integration_branch") or "dev"


def tip_of(root: Path) -> str:
    return git(root, "rev-parse", "--verify", f"refs/heads/{branch_of(root)}^{{commit}}")


# --- Состояние -------------------------------------------------------------


def read_state(shared: Path) -> dict:
    try:
        return json.loads((shared / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def write_state(shared: Path, **fields) -> dict:
    state = {**read_state(shared), **fields, "at": datetime.now().strftime("%Y-%m-%d %H:%M")}
    draft = shared / f"state.{os.getpid()}"
    draft.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(draft, shared / "state.json")
    return state


def tasks_between(root: Path, passed: str | None, tip: str) -> list[str]:
    """Задачи, внесённые с прошлого успешного прогона. Первого прогона ещё не было — задача верхнего коммита."""
    try:
        subjects = git(root, "log", "--reverse", "--format=%s", *([f"{passed}..{tip}"] if passed else ["-1", tip]))
    except subprocess.CalledProcessError:
        subjects = git(root, "log", "-1", "--format=%s", tip)
    return list(dict.fromkeys(TASK.findall(subjects)))


def watching(shared: Path) -> bool:
    """Есть ли у проекта живой наблюдатель."""
    lock = Lock(shared / "watcher")
    free = lock.take()
    lock.drop()
    return not free


def describe(root: Path, shared: Path) -> tuple[str, bool]:
    """Состояние словами и признак: весь набор прошёл на текущем коде ветки."""
    state, tip = read_state(shared), tip_of(root)
    active = watching(shared)
    # Перечень относится к последнему проверенному коммиту
    over = state.get("over") if state.get("checked") == tip else None
    slow = f" Дольше 15 с: {short(over)}." if over else ""
    if state.get("passed") == tip:
        return f"Полный прогон прошёл на текущем коде ({tip[:7]}, {state['at']}).{slow}", True
    if active:
        return f"Полный прогон на {tip[:7]} ещё впереди: {state.get('phase', 'ожидание')}.", False
    if state.get("checked") == tip:
        return f"Полный прогон на {tip[:7]} провален: {state.get('reason', '')}{slow} Вывод: {shared / 'last.log'}", False
    return f"Полного прогона на текущем коде ({tip[:7]}) не было. Запустить: py tools/background_tests.py", False


# --- Прогон ----------------------------------------------------------------


def python_of(root: Path) -> str:
    """Python окружения проекта: в отдельной копии его нет."""
    path = root / "taskboard/.venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    return str(path) if path.is_file() else sys.executable


def checkout(root: Path, tip: str, folder: Path) -> Path:
    """Отдельная копия коммита. Рабочие копии проекта и его ветки не затрагиваются."""
    copy = folder / "taskmark"
    git(root, "clone", "--quiet", "--shared", "--no-checkout", str(root), str(copy))
    git(copy, "checkout", "--quiet", "--detach", tip)
    modules = root / "taskboard/frontend/node_modules"
    if modules.is_dir():
        target = copy / "taskboard/frontend/node_modules"
        if os.name == "nt":
            from _winapi import CreateJunction
            CreateJunction(str(modules), str(target))
        else:
            target.symlink_to(modules, target_is_directory=True)
    return copy


def remove(folder: Path) -> None:
    """Убрать копию. Ссылка на зависимости снимается первой, сами они остаются."""
    link = folder / "taskmark/taskboard/frontend/node_modules"
    try:
        if os.path.lexists(link):
            os.rmdir(link) if os.name == "nt" else link.unlink()
    except OSError:
        return  # со ссылкой внутри папку не трогаем

    def writable(function, path, _):
        os.chmod(path, stat.S_IWRITE)
        function(path)

    for _ in range(5):
        try:
            shutil.rmtree(folder, onerror=writable)
            return
        except OSError:
            time.sleep(1)


def run_all(root: Path, shared: Path, tip: str) -> dict:
    """Весь набор на копии коммита. Ответ — итог прогона или причина, почему его нет."""
    folder = Path(tempfile.mkdtemp(prefix="taskmark-full-"))
    try:
        copy, result = checkout(root, tip, folder), folder / "result.json"
        with open(shared / "last.log", "w", encoding="utf-8") as log:
            code = subprocess.call(
                [python_of(root), str(copy / "tools/run_tests.py"), "--background", "--shared", str(shared),
                 "--result", str(result), "--jobs", str(JOBS)],
                cwd=folder, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        found = json.loads(result.read_text(encoding="utf-8")) if result.is_file() else {}
        return {**found, "code": code}
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return {"code": -1, "error": f"{type(error).__name__}: {error}"}
    finally:
        remove(folder)


def reason_of(result: dict) -> str:
    """Почему прогон провален, одной фразой."""
    failed = result.get("failed")
    if failed:
        return f"упало тестов: {len(failed)} ({short(failed)})."
    return f"прогон не состоялся ({result.get('error') or 'код ' + str(result['code'])})."


def short(names) -> str:
    names = list(names)
    return ", ".join(name.rpartition(".")[2] for name in names[:5]) + (f" и ещё {len(names) - 5}" if len(names) > 5 else "")


# --- Событие ведущему ------------------------------------------------------


def database() -> Path:
    return Path.home() / ".taskboard/dispatch.sqlite3"


def told(root: Path, tasks: list[str], tip: str, kind: str, compose) -> int:
    """Положить событие во входящие ведущих этих задач. Ответ — скольким чатам.

    compose читает поручения и отдаёт текст для каждого запуска, к которому событие относится.
    Пишем в базу напрямую: `backend.dispatch` из свежей `dev` мог бы обновить её
    схему под ногами у ещё не перезапущенного сервера.
    """
    path = database()
    if not tasks or not path.is_file():
        return 0
    db = sqlite3.connect(path, timeout=20)
    try:
        with db:
            texts = compose(db, str(root / "tasks"), ", ".join("?" * len(tasks)))
            for run, text in texts.items():
                event = db.execute("""
                    INSERT INTO dispatch_events (run_id, kind, text, request_id, occurred_at) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(run_id, kind, request_id) DO NOTHING
                """, (run, kind, text, tip, datetime.now(timezone.utc).isoformat(timespec="microseconds")))
                if event.rowcount:
                    db.execute("INSERT INTO dispatch_lead_delivery (event_id) VALUES (?)", (event.lastrowid,))
            return len(texts)
    except sqlite3.Error as error:
        print(f"Событие ведущему не записано: {error}", flush=True)
        return 0
    finally:
        db.close()


def report_success(root: Path, passed: str | None, tip: str) -> None:
    """Назвать каждому ведущему его внесённые и ещё не принятые задачи. Нет таких — нет и события."""
    tasks = tasks_between(root, passed, tip)

    def compose(db, folder, marks) -> dict[int, str]:
        leads: dict[tuple, list] = {}
        # Проверки сбрасываются при возврате: доработка, которая снова не внесена, сюда не попадает.
        for run, task, ready, *lead in db.execute(f"""
            SELECT run.id, run.task_id, run.state = 'ready', run.lead_harness, run.source_session_id
            FROM dispatch_runs run JOIN dispatch_workspaces work
              ON work.tasks_dir = run.tasks_dir AND work.task_id = run.task_id
            WHERE run.tasks_dir = ? AND run.task_id IN ({marks}) AND run.source_session_id IS NOT NULL
              AND run.id IN (SELECT max(id) FROM dispatch_runs WHERE kind IN ('development', 'local')
                             GROUP BY tasks_dir, task_id)
              AND run.state NOT IN ('queued', 'returning', 'paused', 'closed')
              AND run.checks IS NOT NULL AND work.phase IN ('published', 'delivered')
              AND NOT EXISTS (SELECT 1 FROM dispatch_events WHERE run_id = run.id AND kind IN ('accepted', 'completed'))
            ORDER BY run.task_id
        """, (folder, *tasks)):
            leads.setdefault(tuple(lead), []).append((run, task, ready))
        texts = {}
        for rows in leads.values():
            waiting = [task for _, task, ready in rows if ready]
            unfinished = [task for _, task, ready in rows if not ready]
            parts = [f"Полный прогон тестов на {branch_of(root)} ({tip[:7]}) прошёл."]
            if waiting:
                parts.append(f"{'Сданы и ждут' if len(waiting) > 1 else 'Сдана и ждёт'} приёмки: {', '.join(waiting)}.")
            if unfinished:
                many = len(unfinished) > 1
                parts.append(f"{'Внесены, но ещё не сданы' if many else 'Внесена, но ещё не сдана'}: "
                             f"{', '.join(unfinished)}.")
            texts[max(run for run, _, _ in rows)] = " ".join(parts)
        return texts

    told(root, tasks, tip, PASSED, compose)


def report_failure(root: Path, shared: Path, passed: str | None, tip: str, reason: str) -> None:
    tasks = tasks_between(root, passed, tip)
    since = "с прошлого успешного прогона" if passed else "последней, успешных прогонов ещё не было"
    text = (f"Полный прогон тестов на {branch_of(root)} ({tip[:7]}) провален: {reason} "
            f"Внесены {since}: {', '.join(tasks) or 'коммиты без номера задачи'}. "
            f"Вывод: {shared / 'last.log'}")
    print(text, flush=True)

    def compose(db, folder, marks) -> dict[int, str]:
        return {run: text for run, in db.execute(f"""
            SELECT max(id) FROM dispatch_runs
            WHERE tasks_dir = ? AND task_id IN ({marks})
              AND kind IN ('development', 'local') AND source_session_id IS NOT NULL
            GROUP BY lead_harness, source_session_id
        """, (folder, *tasks))}

    if not told(root, tasks, tip, FAILED, compose):
        # Ведущего нет: зовём человека через доску
        subprocess.run([sys.executable, str(root / "tasks/notify.py"), text[:300], "--agent", "Фоновый прогон",
                        "--level", "warning"], stdin=subprocess.DEVNULL, check=False)


# --- Наблюдатель -----------------------------------------------------------


def settled(root: Path, shared: Path, quiet: float) -> str:
    """Дождаться тишины и вернуть коммит, который пора проверять."""
    tip, since = tip_of(root), time.monotonic()
    while time.monotonic() - since < quiet:
        time.sleep(min(2.0, quiet / 4))
        now = tip_of(root)
        if now != tip or tests_running(shared):
            tip, since = now, time.monotonic()
    return tip


def watch(root: Path, shared: Path, quiet: float) -> int:
    lock = Lock(shared / "watcher")
    for _ in range(20):
        if lock.take():
            break
        time.sleep(0.5)  # прежний наблюдатель мог как раз заканчивать
    else:
        return 0
    try:
        while (tip := tip_of(root)) != read_state(shared).get("checked"):
            write_state(shared, phase="жду тишины")
            tip = settled(root, shared, quiet)
            write_state(shared, phase="идёт прогон")
            print(f"{datetime.now():%Y-%m-%d %H:%M} прогон {tip[:7]}", flush=True)
            result = run_all(root, shared, tip)
            passed, over = read_state(shared).get("passed"), result.get("over") or []
            if result["code"] == 0:
                write_state(shared, checked=tip, passed=tip, phase="", reason="", over=over)
                report_success(root, passed, tip)
            else:
                reason = reason_of(result)
                write_state(shared, checked=tip, phase="", reason=reason, over=over)
                report_failure(root, shared, passed, tip, reason)
    finally:
        lock.drop()
    return 0


def start(root: Path, shared: Path, quiet: float) -> None:
    """Запустить наблюдателя отдельно от сессии исполнителя: её завершение его не трогает."""
    script = root / "tools/background_tests.py"
    command = [sys.executable, str(script if script.is_file() else Path(__file__).resolve()), "--watch",
               "--root", str(root), "--quiet", str(quiet)]
    with open(shared / "watcher.log", "a", encoding="utf-8") as log:
        options = {"cwd": tempfile.gettempdir(), "stdin": subprocess.DEVNULL, "stdout": log, "stderr": log,
                   "env": {**os.environ, "PYTHONIOENCODING": "utf-8"}}
        if os.name != "nt":
            subprocess.Popen(command, start_new_session=True, preexec_fn=lambda: os.nice(10), **options)
            return
        # Без окна, но со своей консолью: Git в тестах не мигает окнами. Приоритет наследуют все дочерние
        flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.BELOW_NORMAL_PRIORITY_CLASS
        try:
            subprocess.Popen(command, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **options)
        except PermissionError:
            subprocess.Popen(command, creationflags=flags, **options)


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Полный прогон тестов в фоне")
    parser.add_argument("--status", action="store_true", help="чем кончился прошлый прогон; код 0 — текущий код проверен")
    parser.add_argument("--watch", action="store_true", help=argparse.SUPPRESS)
    # Аргументом, а не переменной окружения: её унаследовали бы тесты и приняли бы проект за свой
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1], help=argparse.SUPPRESS)
    parser.add_argument("--quiet", type=float, default=QUIET, help=argparse.SUPPRESS)
    args = parser.parse_args()
    root = main_folder(args.root)
    shared = shared_folder(root)
    if shared is None:
        parser.error("проект не в репозитории Git")
    if args.watch:
        return watch(root, shared, args.quiet)
    text, passed = describe(root, shared)
    if args.status or passed:
        print(text)
        return int(not passed)
    if read_state(shared).get("checked") == tip_of(root):
        write_state(shared, checked=None)  # повторная просьба: проверить тот же код ещё раз
    start(root, shared, args.quiet)
    deadline = time.monotonic() + 20
    while not watching(shared):
        if time.monotonic() > deadline:
            print(f"Наблюдатель не запустился, подробности: {shared / 'watcher.log'}")
            return 1
        time.sleep(0.1)
    print(f"Полный прогон {branch_of(root)} поставлен в фон. Он начнётся, когда минуту не будет других прогонов и сдач. "
          "Исход узнает ведущий. Состояние: py tools/background_tests.py --status")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
