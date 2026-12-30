"""Прогон автотестов частями: тесты для правки, весь набор, сторож времени.

    py tools/run_tests.py                  # тесты, которые нужны правке
    py tools/run_tests.py --all            # полный набор
    py tools/run_tests.py test_registry    # только тесты, в имени которых есть эта строка

Каждую изменённую строку проверяют несколько уже существующих тестов, которые
через неё проходят, сколько именно — `SEVERAL` в `run_select.py`. Вместе с ними
идут новые и изменённые тесты и те, чья связь с кодом неизвестна. Какой тест что
выполняет, записывает полный прогон. Сколько тестов пропущено и почему, прогон
пишет сам. Весь набор после сдачи проходит в фоне: `tools/background_tests.py`.

Набор делится на части по классам и раздаётся нескольким процессам. Прогон
проваливают:

- упавший тест и модуль, который не загрузился;
- зависший тест: он обрывается со стеком, остальные части идут дальше;
- тест дольше порога без метки `@slow("причина")` (`taskboard/tests/slow.py`);
- тест, собранный дважды: об этом прогон сообщает сразу и тесты не запускает;
- прогон набора дольше бюджета.

Фоновый прогон и прогон с ключом `--warn-time` о долгом тесте и превышении бюджета
только предупреждают: машина занята или медленнее той, под которую выбраны пределы.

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
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from collections import Counter, deque
from multiprocessing.connection import wait
from pathlib import Path
from threading import Event, Lock, Thread

import run_select
import run_trace
from run_texts import TextTracer
from run_shared import Presence, shared_folder, tests_running

ROOT = Path(__file__).resolve().parents[1]
SLOW = 15.0     # секунд на тест вместе с подготовкой, меньшее из двух измерений
HANG = 120.0    # секунд до обрыва зависшего теста
BUDGET = 120.0  # секунд на прогон по правке
FULL_BUDGET = 240.0  # секунд на полный набор, в фоне только предупреждение
# Замер на 16 ядрах: при 12 и 16 процессах тесты замедляют друг друга, больше их уходит
# на повтор в одиночку, и весь прогон выходит дольше
JOBS = 8
# Полному набору хватает сил на большее: он длинный, и хвост из дорогих тестов ждать меньше
FULL_JOBS = 10
PART = 6        # тестов в части: дорогой класс не должен достаться одному процессу
COSTLY = 2.0    # секунд: такой тест раздаётся отдельной частью
CONFIRM = 10    # столько подтверждённых долгих тестов достаточно для провала
REPEAT = 50     # столько упавших тестов фоновый прогон повторяет в одиночку
GRACE = 2.0     # сколько ждать стек после срока зависания


# --- Процесс, который выполняет тесты -------------------------------------


class Links:
    """Что выполнил и прочитал тест, вместе с подготовкой его модуля и класса."""

    def __init__(self, root: str, folder: str, paths: bool) -> None:
        run_trace.install(folder, root, paths)
        self.folder, self.number = folder, 0
        self.next()
        self.tracer = TextTracer(root, 3)

    def next(self) -> None:
        self.number += 1
        self.path = os.path.join(self.folder, str(self.number))
        os.makedirs(self.path)
        os.environ[run_trace.FOLDER] = self.path

    def take(self) -> dict:
        found = run_trace.collect(self.tracer.take(), self.path)
        shutil.rmtree(self.path, ignore_errors=True)
        self.next()
        return found

    @staticmethod
    def join(*parts: dict) -> dict:
        code: dict[str, dict[str, set]] = {kind: {} for kind in run_trace.KINDS}
        for kind, files in code.items():
            for part in parts:
                for name, numbers in part.get(kind, {}).items():
                    files.setdefault(name, set()).update(numbers)
        return {**code, "unknown": next((part["unknown"] for part in parts if part.get("unknown")), None),
                **{key: set().union(*(part.get(key, ()) for part in parts))
                   for key in ("reads", "deployed", "dirs", "whole", "folders")}}


class Result(unittest.TestResult):
    """Отправляет ведущему процессу начало, время, исход и связи каждого теста."""

    def __init__(self, conn, watch, links: Links | None = None) -> None:
        super().__init__()
        self.conn, self.watch, self.links = conn, watch, links
        self.kind, self.of_module, self.of_class = None, {}, {}
        self.mark = time.perf_counter()

    def startTest(self, test) -> None:
        super().startTest(test)
        self.watch()
        if self.links:
            before, kind = self.links.take(), type(test)
            if self.kind is None or self.kind.__module__ != kind.__module__:
                self.of_module, self.of_class = before, {}
            elif self.kind is not kind:
                self.of_class = before
            self.kind = kind
        self.conn.send(("start", test.id()))

    def stopTest(self, test) -> None:
        super().stopTest(test)
        # От конца прошлого теста: подготовка класса тоже входит в цену
        now = time.perf_counter()
        if self.links:
            found = Links.join(self.of_module, self.of_class, self.links.take())
            self.conn.send(("links", test.id(), run_select.pack(found)))
        self.conn.send(("time", test.id(), now - self.mark))
        self.mark = time.perf_counter()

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


def worker(conn, top: str, log: str, hang: float, links_folder: str | None, paths: bool) -> None:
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
    links = Links(str(Path(top).parent), links_folder, paths) if links_folder else None
    while (names := conn.recv()) is not None:
        watch()
        if names == "collect":
            found = flatten(loader.discover(str(Path(top) / "tests"), top_level_dir=top))
            conn.send(("tests", [describe(test) for test in found]))
        else:
            suite = loader.loadTestsFromNames(names)
            suite.run(Result(conn, watch, links))
            if links:
                conn.send(("loaded", {name: hex(run_trace.mask(numbers)) for name, numbers in links.tracer.loaded.items()},
                           {name: sorted(reads) for name, reads in links.tracer.loads.items()}))
            conn.send(("done",))
        faulthandler.cancel_dump_traceback_later()
    conn.close()


# --- Ведущий процесс -------------------------------------------------------


class Worker:
    """Дочерний процесс прогона вместе со всем, что запустили его тесты."""

    def __init__(self, args, scratch: str, links: bool = False, paths: bool = False) -> None:
        self.hang = args.hang
        handle, self.log = tempfile.mkstemp(suffix=".log", dir=scratch)
        os.close(handle)
        folder = tempfile.mkdtemp(prefix="links-", dir=scratch) if links else None
        self.conn, child = multiprocessing.Pipe()
        self.process = multiprocessing.get_context("spawn").Process(
            target=worker, args=(child, str(args.top), self.log, args.hang, folder, paths))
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
        self.tracing = False
        self.paths = False  # записывать и направления ветвлений: они нужны только карте
        self.links: dict[str, dict] = {}   # тест: что он выполнил и прочитал
        self.loaded: dict[str, int] = {}   # строки, выполненные при импорте модулей
        self.loads: dict[str, set] = {}    # модуль: файлы, прочитанные при импорте
        self.turn = Event()                # фоновому прогону можно брать следующий тест
        self.turn.set()
        self.paused = 0.0
        self.stopped = False
        self.total = 0
        self.started = self.printed = time.monotonic()

    def spawn(self) -> Worker:
        found = Worker(self.args, self.scratch, self.tracing, self.paths)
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
            self.turn.wait()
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
            elif kind == "links":
                self.links[data[0]] = data[1]
            elif kind == "loaded":
                with self.lock:
                    for name, bits in data[0].items():
                        self.loaded[name] = self.loaded.get(name, 0) | int(bits, 16)
                    for name, reads in data[1].items():
                        self.loads.setdefault(name, set()).update(reads)

    def give_way(self, shared: Path) -> None:
        """Уступать обычным прогонам: пока они идут, новые тесты не начинать."""
        while not self.stopped:
            if tests_running(shared):
                if self.turn.is_set():
                    print("Пауза: идёт обычный прогон тестов.", flush=True)
                self.turn.clear()
                self.paused += 0.5
            elif not self.turn.is_set():
                print("Продолжаю.", flush=True)
                self.turn.set()
            time.sleep(0.5)

    def executed(self) -> dict[str, int]:
        """Все строки, выполненные за прогон."""
        found = dict(self.loaded)
        for links in self.links.values():
            for name, bits in links["lines"].items():
                found[name] = found.get(name, 0) | int(bits, 16)
        return found

    def progress(self) -> None:
        now = time.monotonic()
        with self.lock:
            if not self.total or now - self.printed < 15:
                return
            self.printed = now
            print(f"... {len(self.times)} из {self.total}, {now - self.started:.0f} с", flush=True)

    def stop(self) -> None:
        self.stopped = True
        self.turn.set()
        for current in list(self.workers):
            current.kill()


def split(tests: list[dict], jobs: int, limit: int = PART, known: dict[str, float] | None = None) -> list[list[str]]:
    """Части набора: дорогие вперёд, чтобы в конце не ждать одного. known — время из прошлого полного прогона."""
    known = known or {}
    groups: dict[str, list[dict]] = {}
    for test in tests:
        groups.setdefault(test["group"], []).append(test)
    parts = []
    portion = min(limit, len(tests) // jobs + 1)
    # Помеченные как долгие идут первыми и по одному
    for test in tests:
        if (test["slow"] or known.get(test["id"], 0) > COSTLY) and not test["whole"]:
            parts.append([test["id"]])
    for group in sorted(groups.values(), key=len, reverse=True):
        names = [test["id"] for test in group if test["whole"] or not (test["slow"] or known.get(test["id"], 0) > COSTLY)]
        size = len(names) if group[0]["whole"] else portion
        parts += [names[at:at + size] for at in range(0, len(names), size or 1)]
    if known:
        parts.sort(key=lambda names: sum(known.get(name, 1.0) for name in names), reverse=True)
    return parts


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
    root = args.top.resolve().parent
    shared = args.shared or shared_folder(root)
    if args.background:
        if shared is None:
            raise SystemExit("Фоновому прогону нужна папка --shared")
        Thread(target=state.give_way, args=(shared,), daemon=True).start()
        return check(args, state, root, shared)
    with Presence(shared):
        return check(args, state, root, shared)


def check(args, state: Run, root: Path, shared: Path | None) -> int:
    everything = state.collect()
    given = args.jobs
    args.jobs = given or min(JOBS, os.cpu_count() or 1)
    twice = [name for name, count in Counter(test["id"] for test in everything).items() if count > 1
             and (not args.names or any(part in name for part in args.names))]
    if twice:
        print("\nПРОГОН ПРОВАЛЕН: тесты не запускались. Обычно модуль импортирует чужой класс тестов по имени, "
              "импортируйте модуль целиком.")
        print("\n".join(causes("СОБРАНЫ ДВАЖДЫ", twice)), flush=True)
        return 1
    found, selection, commit = everything, None, None
    if args.names:
        found = [test for test in found if any(name in test["id"] for name in args.names)]
    else:
        try:
            if args.all or args.background:
                raise run_select.Unknown("ключ --all" if args.all else "фоновая проверка")
            selection = run_select.Selection(root, shared, [test["id"] for test in found if test["broken"] is None],
                                             extra=args.extra)
            found = [test for test in found if test["id"] in selection.why or test["broken"] is not None]
            announce(selection, len(everything))
        except run_select.Unknown as reason:
            print(f"Полный набор: {reason}.", flush=True)
            args.jobs = given or min(FULL_JOBS, os.cpu_count() or 1)
            commit = clean_commit(root, args.background) if shared else None
        args.budget = args.budget or (BUDGET if selection else FULL_BUDGET)
        state.tracing = hasattr(sys, "monitoring") and bool(selection or commit)
        state.paths = bool(commit)
    if not everything or args.names and not found:
        print("Тесты не найдены.")
        return 1
    tests = {test["id"]: test for test in found}
    for test in tests.values():
        if test["broken"] is not None:
            state.fail(test["id"], test["broken"])
    known = run_select.known_times(shared) if not args.names else {}
    ready = [test for test in tests.values() if test["broken"] is None]
    state.total = len(ready)
    print(f"Тестов: {len(ready)}, процессов: {args.jobs}", flush=True)
    state.execute(split(ready, args.jobs, 1 if args.background else PART, known), args.jobs, state.times)
    elapsed = time.monotonic() - state.started - state.paused

    unstable = repeat_failed(state, tests) if args.background else []
    over = [name for name, seconds in state.times.items() if seconds > args.slow and not tests[name]["slow"]]
    if over:
        print(f"Перемеряю в одиночку: {len(over)}", flush=True)
        confirmed, state.total = [], 0
        for number, name in enumerate(sorted(over, key=state.times.get, reverse=True), 1):
            again: dict[str, float] = {}
            state.execute([[name]], 1, again)
            state.times[name] = min(state.times[name], again.get(name, state.times[name]))
            if state.times[name] > args.slow:
                confirmed.append(name)
            if len(confirmed) == CONFIRM and number < len(over):
                print(f"Остальные не перемерены: {len(over) - number}", flush=True)
                break  # этих достаточно, остальные покажет следующий прогон
        over = confirmed
    late = not args.names and elapsed > args.budget
    if commit and state.links:
        # Пропущенный тест ничего не выполнил: в карте он выглядел бы несвязанным ни с чем
        broken = {name for name, _ in state.failures} | set(unstable) | set(state.skips)
        run_select.save_map(shared / run_select.MAP, commit, state.links, state.times,
                            {name: sorted(reads) for name, reads in state.loads.items()}, broken)
    if selection:
        missed(selection, state)
    if unstable:
        print("\n" + "\n".join(causes("НЕСТАБИЛЬНЫЕ, упали и прошли при повторе", unstable)))
    if args.result:
        args.result.write_text(json.dumps({
            "tests": len(state.times), "elapsed": round(elapsed), "late": late, "unstable": unstable, "over": over,
            "skipped": state.skips,
            "failed": {name: gist(text) for name, text in reversed(state.failures)}}, ensure_ascii=False), encoding="utf-8")
    if late and args.warn_time:
        print(f"\nПредупреждение: полный набор занял {elapsed:.0f} с, ориентир {args.budget:g} с.")
        late = False
    report(args, state, tests, over, late, elapsed)
    return int(bool(state.failures or late or over and not args.warn_time))


def clean_commit(root: Path, background: bool) -> str | None:
    """Коммит, к которому привязать карту. С незакоммиченными правками и в чужой ветке её не пишем."""
    try:
        if run_select.git(root, "status", "--porcelain").strip():
            return None
        commit = run_select.git(root, "rev-parse", "HEAD").strip()
        return commit if background or run_select.Change(root).base == commit else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def repeat_failed(state: Run, tests: dict) -> list[str]:
    """Повторить упавшее в одиночку: фоновый прогон идёт с низким приоритетом и может не успеть за сроком."""
    failed = list(dict.fromkeys(name for name, _ in state.failures if tests[name]["broken"] is None))
    if len(failed) > REPEAT:
        return []
    passed = []
    for name in failed:
        before, state.failures = state.failures, []
        state.execute([[name]], 1, {})
        if state.failures:
            state.failures = before
        else:
            state.failures = [item for item in before if item[0] != name]
            passed.append(name)
    return passed


def announce(selection: run_select.Selection, total: int) -> None:
    """Что запускается, что пропущено и почему."""
    chosen = Counter(selection.why.values())
    if not selection.change.files:
        print("Правок относительно интеграционной ветки нет.")
    for reason, count in chosen.most_common():
        print(f"  {count:4}  {reason}")
    rest = total - len(selection.why)
    if rest:
        print(f"Не запускаются: {rest}. Они не проходят через изменённые строки, или эти строки уже проверяют "
              f"другие тесты, не меньше {selection.several} на строку.\n"
              "Весь набор пройдёт в фоне после сдачи. Запустить его сейчас: py tools/run_tests.py --all")
    for name, (content, skipped) in selection.texts.items():
        print(f"{name}: содержание проверяют {content}, ещё {skipped} только разворачивают файл и не запускаются, "
              f"хватит {selection.several} таких тестов.")
    if selection.loose:
        print(f"Ни один тест не связан с файлами: {', '.join(selection.loose[:10])}"
              + (f" и ещё {len(selection.loose) - 10}" if len(selection.loose) > 10 else ""))
    sys.stdout.flush()


def missed(selection: run_select.Selection, state: Run) -> None:
    found = selection.unchecked(state.executed())
    if found:
        print("\nЭти изменённые строки не выполнил ни один запущенный тест:")
        for name, lines in found[:15]:
            print(f"  {name}: {run_select.ranges(lines)}")
        if len(found) > 15:
            print(f"  и ещё файлов: {len(found) - 15}")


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
        print(f"\n{'Предупреждение, долгие тесты' if args.warn_time else 'ДОЛГИЕ ТЕСТЫ'}: {len(over)}, порог {args.slow:g} с")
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
    slow = [] if args.warn_time else over
    bad = state.failures or slow or late
    print(f"\n{'ПРОГОН ПРОВАЛЕН' if bad else 'ПРОГОН УСПЕШЕН'}: тестов {len(state.times)}, упало {failed}, "
          f"пропущено {len(state.skips)}, долгих {len(over)}. "
          f"Время {elapsed:.0f} с, сумма по тестам {sum(state.times.values()):.0f} с.")
    if bad:
        reasons = {name: gist(text) for name, text in reversed(state.failures)}
        lines = causes("Упали", [f"{name}: {why}" for name, why in reasons.items()]) if reasons else []
        lines += [f"Тест дольше {args.slow:g} с: {name}, {state.times[name]:.2f} с" for name in slow]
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


def use_direct_git() -> None:
    """Запускать в тестах сам Git, а не посредника из `Git\\cmd`: тот поднимает его вторым процессом, 28 мс вместо 17.

    Прямого Git нет или нашёлся не весь — PATH остаётся прежним.
    """
    found = shutil.which("git") if os.name == "nt" else None
    if found is None:
        return
    try:
        # Ответ вида <Git>/mingw64/libexec/git-core, имя средней папки зависит от сборки
        done = subprocess.run([found, "--exec-path"], stdin=subprocess.DEVNULL, capture_output=True,
                              encoding="utf-8", errors="replace")
    except OSError:
        return
    system = Path(done.stdout.strip()).parent.parent
    # Папку usr/bin посредник добавляет сам, без неё не работает `git push`
    direct, helpers = system / "bin", system.parent / "usr/bin"
    if done.returncode or not (direct / "git.exe").is_file() or not helpers.is_dir() or Path(found).parent == direct:
        return
    folders = os.environ["PATH"].split(os.pathsep)
    place = next((at for at, folder in enumerate(folders) if folder and Path(folder) == Path(found).parent), 0)
    os.environ["PATH"] = os.pathsep.join([*folders[:place], str(direct), *folders[place:], str(helpers)])


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Прогон автотестов частями, со сторожем времени")
    parser.add_argument("names", nargs="*", help="часть имени теста, модуля или класса; без неё идёт весь набор")
    parser.add_argument("--all", action="store_true", help="полный набор")
    parser.add_argument("--background", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--extra", type=float, default=run_select.EXTRA, help=argparse.SUPPRESS)
    parser.add_argument("--shared", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--result", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--jobs", type=int, help=f"число процессов (обычно {JOBS}, полный набор {FULL_JOBS})")
    parser.add_argument("--slow", type=float, default=SLOW, help="порог на один тест, секунды")
    parser.add_argument("--hang", type=float, default=HANG, help="срок обрыва зависшего теста, секунды")
    parser.add_argument("--budget", type=float, help=f"бюджет прогона, секунды (по правке {BUDGET:g}, полный набор {FULL_BUDGET:g})")
    parser.add_argument("--warn-time", action="store_true",
                        help="долгие тесты и превышение бюджета — предупреждение, а не провал")
    parser.add_argument("--slowest", type=int, default=0, help="показать столько самых долгих тестов")
    parser.add_argument("--timings", type=Path, help="записать время каждого теста в JSON")
    parser.add_argument("--top", type=Path, default=ROOT / "taskboard", help="папка с пакетом tests")
    args = parser.parse_args()
    args.warn_time |= args.background

    if importlib.util.find_spec("fastapi") is None:
        python = project_python()
        if python is None or Path(sys.executable).resolve() == python.resolve():
            parser.error("нет окружения taskboard/.venv, один раз запустите taskboard.py")
        return subprocess.call([str(python), str(Path(__file__).resolve()), *sys.argv[1:]])
    use_direct_git()
    with tempfile.TemporaryDirectory(prefix="taskmark-run-", ignore_cleanup_errors=True) as scratch:
        # Кэш Python в рабочей копии мешал бы её уборке после приёмки
        os.environ["PYTHONPYCACHEPREFIX"] = str(Path(scratch) / "pycache")
        return run(args, scratch)


if __name__ == "__main__":
    raise SystemExit(main())
