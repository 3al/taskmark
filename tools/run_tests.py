"""Полный прогон автотестов частями, со сторожем времени.

    py tools/run_tests.py                  # набор по изменённым файлам
    py tools/run_tests.py --all            # полный набор, обязателен перед выпуском
    py tools/run_tests.py test_registry    # только тесты, в имени которых есть эта строка

Тесты диспетчера занимают больше половины времени: он на каждый шаг запускает
настоящий Git. Поэтому они идут, только если задача меняет диспетчер, его
скрипты или правила. О пропуске и его причине прогон пишет сам.

Набор делится на части по классам и раздаётся нескольким процессам. Прогон
проваливают:

- упавший тест и модуль, который не загрузился;
- зависший тест: он обрывается со стеком, остальные части идут дальше;
- тест дольше порога без метки `@slow("причина")` (`taskboard/tests/slow.py`);
- тест, собранный дважды: об этом прогон сообщает сразу и тесты не запускает;
- прогон набора дольше бюджета.

Причины провала повторяются в самом конце вывода.

Соседние процессы замедляют друг друга, поэтому тест дольше порога в конце
перемеряется в одиночку, и решает меньшее время.

Работает и из рабочей копии задачи: окружение Python берётся из основной папки.
"""

from __future__ import annotations

import argparse
import faulthandler
import importlib.util
import json
import multiprocessing
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from collections import Counter, deque
from multiprocessing.connection import wait
from pathlib import Path
from threading import Lock, Thread

ROOT = Path(__file__).resolve().parents[1]
SLOW = 15.0     # секунд на тест вместе с подготовкой, меньшее из двух измерений
HANG = 120.0    # секунд до обрыва зависшего теста
BUDGET = 120.0  # секунд на обычный прогон
FULL_BUDGET = 240.0  # секунд на прогон вместе с тестами диспетчера
# Замер на 16 ядрах: при 12 и 16 процессах тесты замедляют друг друга, больше их уходит
# на повтор в одиночку, и весь прогон выходит дольше
JOBS = 8
PART = 6        # тестов в части: дорогой класс не должен достаться одному процессу
CONFIRM = 10    # столько подтверждённых долгих тестов достаточно для провала
GRACE = 2.0     # сколько ждать стек после срока зависания

DISPATCH_TESTS = ("tests.test_dispatch", "tests.test_dispatch_claude", "tests.test_dispatch_activity",
                  "tests.test_dispatch_returns", "tests.test_integration_queue")
# Файлы, любая правка которых запускает тесты диспетчера: он сам, его среда и эти тесты
DISPATCH_FILES = re.compile(
    r"taskboard/backend/(dispatch\w*|chat_open|proc)\.py|taskboard/backend/agents/.*"
    r"|taskboard/templates/.*/hooks/(dispatch-\w+|codex_approval)\.py|taskboard/requirements\.txt|tools/run_tests\.py"
    r"|taskboard/tests/(__init__|test_dispatch\w*|test_integration_queue|test_claude_agent|fake_claude|git_sample)\.py")
# В остальном коде и поставляемых правилах решает, говорит ли изменённое место о диспетчере
SHARED_FILES = re.compile(r"taskboard/(backend|templates)/.*")
DISPATCH_WORDS = re.compile(r"dispatch|autonomy|диспетчер|поручени|автономн", re.IGNORECASE)


# --- Процесс, который выполняет тесты -------------------------------------


class Result(unittest.TestResult):
    """Отправляет ведущему процессу начало, время и исход каждого теста."""

    def __init__(self, conn, watch) -> None:
        super().__init__()
        self.conn, self.watch = conn, watch
        self.mark = time.perf_counter()

    def startTest(self, test) -> None:
        super().startTest(test)
        self.watch()
        self.conn.send(("start", test.id()))

    def stopTest(self, test) -> None:
        super().stopTest(test)
        # От конца прошлого теста: подготовка класса тоже входит в цену
        now = time.perf_counter()
        self.conn.send(("time", test.id(), now - self.mark))
        self.mark = now

    def addError(self, test, err) -> None:
        super().addError(test, err)
        self.conn.send(("fail", test.id(), self.errors[-1][1]))

    def addFailure(self, test, err) -> None:
        super().addFailure(test, err)
        self.conn.send(("fail", test.id(), self.failures[-1][1]))

    def addSubTest(self, test, subtest, err) -> None:
        super().addSubTest(test, subtest, err)
        if err is not None:
            found = self.failures if issubclass(err[0], test.failureException) else self.errors
            self.conn.send(("fail", test.id(), f"{subtest}\n{found[-1][1]}"))

    def addUnexpectedSuccess(self, test) -> None:
        super().addUnexpectedSuccess(test)
        self.conn.send(("fail", test.id(), "Тест с expectedFailure неожиданно прошёл.\n"))

    def addSkip(self, test, reason) -> None:
        super().addSkip(test, reason)
        self.conn.send(("skip", test.id(), reason))


def flatten(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from flatten(item)
        else:
            yield item


def describe(test) -> dict:
    """Что ведущему нужно знать о тесте: имя, класс, причина долгой работы."""
    kind = type(test)
    method = getattr(kind, getattr(test, "_testMethodName", ""), None)
    return {
        "id": test.id(),
        "group": f"{kind.__module__}.{kind.__qualname__}",
        "whole": "setUpClass" in {name for base in kind.__mro__[:-1] if base is not unittest.TestCase
                                  for name in vars(base)},
        "slow": getattr(method, "slow_reason", None) or getattr(kind, "slow_reason", None),
        "broken": str(getattr(test, "_exception", "")) if kind.__name__ == "_FailedTest" else None,
    }


def worker(conn, top: str, log: str, hang: float) -> None:
    """Выполнять части набора, пока ведущий их присылает."""
    if os.name != "nt":
        os.setsid()
    # Вывод тестов идёт в файл: он нужен, только если процесс погиб
    out = open(log, "a", encoding="utf-8", errors="replace")
    os.dup2(out.fileno(), 1)
    os.dup2(out.fileno(), 2)
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    sys.path.insert(0, top)

    def watch() -> None:
        faulthandler.dump_traceback_later(hang, file=out)

    loader = unittest.TestLoader()
    while (names := conn.recv()) is not None:
        watch()
        if names == "collect":
            found = flatten(loader.discover(str(Path(top) / "tests"), top_level_dir=top))
            conn.send(("tests", [describe(test) for test in found]))
        else:
            suite = loader.loadTestsFromNames(names)
            suite.run(Result(conn, watch))
            conn.send(("done",))
        faulthandler.cancel_dump_traceback_later()
    conn.close()


# --- Ведущий процесс -------------------------------------------------------


class Worker:
    """Дочерний процесс прогона вместе со всем, что запустили его тесты."""

    def __init__(self, args, scratch: str) -> None:
        self.hang = args.hang
        handle, self.log = tempfile.mkstemp(suffix=".log", dir=scratch)
        os.close(handle)
        self.conn, child = multiprocessing.Pipe()
        self.process = multiprocessing.get_context("spawn").Process(
            target=worker, args=(child, str(args.top), self.log, args.hang))
        self.process.start()
        child.close()

    def receive(self) -> tuple:
        """Следующее сообщение. Вместо него `hung` или `died`, если процесс молчит или погиб."""
        try:
            # Процесс, погибший на старте, канал не закрывает, поэтому ждём и его самого
            ready = wait([self.conn, self.process.sentinel], self.hang + GRACE)
            if not ready:
                return ("hung",)
            return self.conn.recv() if self.conn.poll() else ("died",)
        except (EOFError, OSError):
            return ("died",)

    def output(self) -> str:
        return Path(self.log).read_text(encoding="utf-8", errors="replace")[-12000:]

    def kill(self) -> None:
        if self.process.is_alive():
            if os.name == "nt":
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.process.pid)],
                               capture_output=True)
            else:
                try:
                    os.killpg(self.process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        self.process.join(10)

    def close(self) -> None:
        try:
            self.conn.send(None)
        except OSError:
            pass
        self.process.join(10)
        self.kill()


class Run:
    def __init__(self, args, scratch: str) -> None:
        self.args, self.scratch = args, scratch
        self.lock = Lock()
        self.times: dict[str, float] = {}
        self.failures: list[tuple[str, str]] = []
        self.skips: dict[str, str] = {}
        self.workers: set[Worker] = set()
        self.stopped = False
        self.total = 0
        self.started = self.printed = time.monotonic()

    def spawn(self) -> Worker:
        found = Worker(self.args, self.scratch)
        with self.lock:
            self.workers.add(found)
        return found

    def fail(self, name: str, text: str) -> None:
        with self.lock:
            self.failures.append((name, text))
            print(f"УПАЛ  {name}", flush=True)

    def collect(self) -> list[dict]:
        first = self.spawn()
        first.conn.send("collect")
        answer = first.receive()
        if answer[0] != "tests":
            first.kill()
            raise SystemExit(f"Не удалось собрать тесты:\n{first.output()}")
        first.close()
        return answer[1]

    def execute(self, parts: list[list[str]], jobs: int, times: dict[str, float]) -> None:
        queue = deque(parts)
        threads = [Thread(target=self.serve, args=(queue, times)) for _ in range(min(jobs, len(parts)))]
        for thread in threads:
            thread.start()
        for thread in threads:
            # Короткое ожидание оставляет Ctrl+C рабочим на Windows
            while thread.is_alive():
                thread.join(0.2)

    def serve(self, queue: deque, times: dict[str, float]) -> None:
        current = None
        while not self.stopped:
            try:
                names = queue.popleft()
            except IndexError:
                break
            current = current or self.spawn()
            left = self.part(current, names, times)
            if left is not None:  # процесс погиб, остаток части получит новый
                current.kill()
                current = None
                if left:
                    queue.appendleft(left)
        if current:
            current.close()

    def part(self, current: Worker, names: list[str], times: dict[str, float]) -> list[str] | None:
        """Выполнить часть. Список — тесты, до которых не дошло из-за гибели процесса."""
        try:
            current.conn.send(names)
        except OSError:
            pass
        active, finished = None, set()
        while True:
            kind, *data = current.receive()
            if kind in ("hung", "died"):
                if self.stopped:
                    return []
                culprit = active or next(name for name in names if name not in finished)
                self.fail(culprit, (f"Тест завис и оборван через {self.args.hang:g} с. Стек:\n" if kind == "hung" else
                                    "Процесс с тестом неожиданно завершился. Его вывод:\n")
                          + current.output())
                return [name for name in names if name not in finished and name != culprit]
            if kind == "done":
                return None
            if kind == "start":
                active = data[0]
            elif kind == "time":
                times[data[0]] = data[1]
                finished.add(data[0])
                active = None
                self.progress()
            elif kind == "fail":
                self.fail(*data)
            elif kind == "skip":
                self.skips[data[0]] = data[1]

    def progress(self) -> None:
        now = time.monotonic()
        with self.lock:
            if not self.total or now - self.printed < 15:
                return
            self.printed = now
            print(f"... {len(self.times)} из {self.total}, {now - self.started:.0f} с", flush=True)

    def stop(self) -> None:
        self.stopped = True
        for current in list(self.workers):
            current.kill()


def split(tests: list[dict], jobs: int) -> list[list[str]]:
    """Части набора: большие классы вперёд, чтобы в конце не ждать одного."""
    groups: dict[str, list[dict]] = {}
    for test in tests:
        groups.setdefault(test["group"], []).append(test)
    parts = []
    portion = min(PART, len(tests) // jobs + 1)
    # Помеченные как долгие идут первыми и по одному
    for test in tests:
        if test["slow"] and not test["whole"]:
            parts.append([test["id"]])
    for group in sorted(groups.values(), key=len, reverse=True):
        names = [test["id"] for test in group if test["whole"] or not test["slow"]]
        size = len(names) if group[0]["whole"] else portion
        parts += [names[at:at + size] for at in range(0, len(names), size or 1)]
    return parts


def dispatch_reason(repo: Path) -> str | None:
    """Почему нужны тесты диспетчера; None — правки его не касаются.

    В рабочей копии задачи смотрим всё, что сделано от интеграционной ветки, в
    ней самой — незакоммиченное. Не удалось узнать правки — тесты нужны.
    """
    def git(*args: str) -> str:
        return subprocess.run(["git", "-c", "core.quotePath=false", *args], cwd=repo, check=True, stdin=subprocess.DEVNULL,
                              capture_output=True, encoding="utf-8", errors="replace").stdout

    try:
        settings = repo / "tasks/.taskboard.json"
        stored = json.loads(settings.read_text(encoding="utf-8")) if settings.is_file() else {}
        base = git("merge-base", "HEAD", stored.get("integration_branch") or "dev").strip()
        changed = git("diff", "--name-only", "--no-renames", base).splitlines()
        added = git("ls-files", "--others", "--exclude-standard").splitlines()
        for name in changed + added:
            if DISPATCH_FILES.fullmatch(name):
                return f"изменён {name}"
        for name in filter(SHARED_FILES.fullmatch, changed):
            if DISPATCH_WORDS.search(git("diff", "--no-renames", "--no-ext-diff", base, "--", name).split("\n@@", 1)[-1]):
                return f"изменения в {name} касаются диспетчера"
        for name in filter(SHARED_FILES.fullmatch, added):
            if DISPATCH_WORDS.search((repo / name).read_text(encoding="utf-8", errors="replace")):
                return f"новый файл {name} касается диспетчера"
    except (OSError, ValueError, subprocess.SubprocessError):
        return "не удалось узнать изменённые файлы"
    return None


def run(args, scratch: str) -> int:
    state = Run(args, scratch)
    try:
        return perform(args, state)
    except KeyboardInterrupt:
        print("Прогон прерван.", flush=True)
        return 130
    finally:
        state.stop()


def perform(args, state: Run) -> int:
    found = state.collect()
    everything = found
    if args.names:
        found = [test for test in found if any(name in test["id"] for name in args.names)]
    skipped = 0
    if not args.names:
        reason = "ключ --all" if args.all else dispatch_reason(args.top.resolve().parent)
        if reason is None:
            kept = [test for test in found if test["group"].rpartition(".")[0] not in DISPATCH_TESTS]
            skipped, found = len(found) - len(kept), kept
        else:
            print(f"Полный набор: {reason}.", flush=True)
        args.budget = args.budget or (BUDGET if reason is None else FULL_BUDGET)
    if not found:
        print("Тесты не найдены.")
        return 1
    tests = {test["id"]: test for test in found}
    checked = found if args.names else everything
    twice = [name for name, count in Counter(test["id"] for test in checked).items() if count > 1]
    if twice:
        print("\nПРОГОН ПРОВАЛЕН: тесты не запускались. Обычно модуль импортирует чужой класс тестов по имени, "
              "импортируйте модуль целиком.")
        print("\n".join(causes("СОБРАНЫ ДВАЖДЫ", twice)), flush=True)
        return 1
    for test in tests.values():
        if test["broken"] is not None:
            state.fail(test["id"], test["broken"])
    ready = [test for test in tests.values() if test["broken"] is None]
    state.total = len(ready)
    print(f"Тестов: {len(ready)}, процессов: {args.jobs}", flush=True)
    state.execute(split(ready, args.jobs), args.jobs, state.times)
    elapsed = time.monotonic() - state.started

    over = [name for name, seconds in state.times.items() if seconds > args.slow and not tests[name]["slow"]]
    if over:
        print(f"Перемеряю в одиночку: {len(over)}", flush=True)
        confirmed, state.total = [], 0
        for name in sorted(over, key=state.times.get, reverse=True):
            again: dict[str, float] = {}
            state.execute([[name]], 1, again)
            state.times[name] = min(state.times[name], again.get(name, state.times[name]))
            if state.times[name] > args.slow:
                confirmed.append(name)
            if len(confirmed) == CONFIRM:
                break  # исход уже ясен, остальные покажет следующий прогон
        over = confirmed
    late = not args.names and elapsed > args.budget
    if skipped:
        print(f"Не запускались тесты диспетчера: {skipped}. Изменённые файлы его не касаются. "
              "Полный набор: py tools/run_tests.py --all", flush=True)
    report(args, state, tests, over, late, elapsed)
    return int(bool(state.failures or over or late))


def causes(title: str, names: list[str], shown: int = 10) -> list[str]:
    """Причина провала и тесты, к которым она относится."""
    more = [f"  и ещё {len(names) - shown}"] if len(names) > shown else []
    return [f"{title}: {len(names)}", *(f"  {name}" for name in names[:shown]), *more]


def gist(text: str) -> str:
    """Суть провала одной строкой: у обрыва она в начале, у ошибки в конце."""
    lines = [line.strip() for line in text.splitlines() if line.strip()] or [""]
    return lines[0 if lines[0].startswith(("Тест ", "Процесс ")) else -1][:200]


def report(args, state: Run, tests: dict, over: list, late: bool, elapsed: float) -> None:
    for name, text in state.failures:
        print(f"\n{'=' * 70}\nУПАЛ  {name}\n{'-' * 70}\n{text.rstrip()}")
    if state.skips:
        print(f"\nПропущено: {len(state.skips)}")
        for reason, count in Counter(state.skips.values()).most_common():
            print(f"  {count:4}  {reason}")
    if over:
        print(f"\nДОЛГИЕ ТЕСТЫ: {len(over)}, порог {args.slow:g} с")
        for name in over:
            print(f"  {state.times[name]:6.2f} с  {name}")
        print('  Удешевите подготовку. Если цена неустранима, пометьте тест: @slow("почему он дорог"),\n'
              "  метка лежит в taskboard/tests/slow.py.")
    if late:
        print(f"\nБЮДЖЕТ ПРЕВЫШЕН: прогон занял {elapsed:.0f} с, бюджет {args.budget:g} с.\n"
              "  Каждый тест может укладываться в порог, но весь набор стал дорогим. Самые дорогие — ниже.")
    if args.slowest or late:
        print("\nСамые долгие:")
        for name in sorted(state.times, key=state.times.get, reverse=True)[:args.slowest or 15]:
            reason = tests[name]["slow"]
            print(f"  {state.times[name]:6.2f} с  {name}" + (f"  [{reason}]" if reason else ""))
    if args.timings:
        args.timings.write_text(json.dumps(state.times, ensure_ascii=False, indent=1), encoding="utf-8")
    failed = len({name for name, _ in state.failures})
    bad = state.failures or over or late
    print(f"\n{'ПРОГОН ПРОВАЛЕН' if bad else 'ПРОГОН УСПЕШЕН'}: тестов {len(state.times)}, упало {failed}, "
          f"пропущено {len(state.skips)}, долгих {len(over)}. "
          f"Время {elapsed:.0f} с, сумма по тестам {sum(state.times.values()):.0f} с.")
    if bad:
        reasons = {name: gist(text) for name, text in reversed(state.failures)}
        lines = causes("Упали", [f"{name}: {why}" for name, why in reasons.items()]) if reasons else []
        if over:
            lines += [f"Тест дольше {args.slow:g} с: {name}, {state.times[name]:.2f} с" for name in over]
        if late:
            top = sorted(state.times, key=state.times.get, reverse=True)[:3]
            lines += [f"Прогон занял {elapsed:.0f} с, бюджет {args.budget:g} с. Самые дорогие тесты:",
                      *(f"  {name}, {state.times[name]:.2f} с" for name in top)]
        print("\n".join(["Причины провала:", *lines]))
    sys.stdout.flush()


# --- Окружение -------------------------------------------------------------


def project_python() -> Path | None:
    """Python окружения проекта: своего или, в рабочей копии задачи, основной папки."""
    roots = [ROOT]
    try:
        common = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                                cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
        if common.returncode == 0:
            roots.append(Path(common.stdout.strip()).parent)
    except OSError:
        pass
    inner = "Scripts/python.exe" if os.name == "nt" else "bin/python"
    return next((path for root in roots if (path := root / "taskboard/.venv" / inner).is_file()), None)


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Прогон автотестов частями, со сторожем времени")
    parser.add_argument("names", nargs="*", help="часть имени теста, модуля или класса; без неё идёт весь набор")
    parser.add_argument("--all", action="store_true", help="полный набор вместе с тестами диспетчера")
    parser.add_argument("--jobs", type=int, default=min(JOBS, os.cpu_count() or 1), help="число процессов")
    parser.add_argument("--slow", type=float, default=SLOW, help="порог на один тест, секунды")
    parser.add_argument("--hang", type=float, default=HANG, help="срок обрыва зависшего теста, секунды")
    parser.add_argument("--budget", type=float, help=f"бюджет прогона, секунды (обычно {BUDGET:g}, полный набор {FULL_BUDGET:g})")
    parser.add_argument("--slowest", type=int, default=0, help="показать столько самых долгих тестов")
    parser.add_argument("--timings", type=Path, help="записать время каждого теста в JSON")
    parser.add_argument("--top", type=Path, default=ROOT / "taskboard", help="папка с пакетом tests")
    args = parser.parse_args()

    if importlib.util.find_spec("fastapi") is None:
        python = project_python()
        if python is None or Path(sys.executable).resolve() == python.resolve():
            parser.error("нет окружения taskboard/.venv, один раз запустите taskboard.py")
        return subprocess.call([str(python), str(Path(__file__).resolve()), *sys.argv[1:]])
    with tempfile.TemporaryDirectory(prefix="taskmark-run-", ignore_cleanup_errors=True) as scratch:
        # Кэш Python в рабочей копии мешал бы её уборке после приёмки
        os.environ["PYTHONPYCACHEPREFIX"] = str(Path(scratch) / "pycache")
        return run(args, scratch)


if __name__ == "__main__":
    raise SystemExit(main())
