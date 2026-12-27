"""Запись того, что выполнил и прочитал каждый тест.

Работает внутри процесса с тестами и внутри программ на Python, которые тест
запускает. Строки считает `sys.monitoring` (Python 3.12+): каждая сообщает о себе
один раз за тест, поэтому прогон почти не замедляется.

Строк мало, когда тест проходит функцию дважды: вызов на новой базе выполняет все
строки, и второй, на старой, их не прибавляет. Поэтому для карты записывается ещё,
в какую сторону пошло каждое ветвление. Сообщает об этом не всякий Python.

Скрипты `tasks/*.py` тесты копируют во временную папку. Такая копия узнаётся по
содержимому, и её строки засчитываются шаблону.
"""

from __future__ import annotations

import json
import os
import sys
from functools import partial

FOLDER = "TASKMARK_TRACE"       # куда дочерняя программа кладёт свою запись
ROOT = "TASKMARK_TRACE_ROOT"    # папка репозитория, строки которого считаем
PATHS = "TASKMARK_TRACE_PATHS"  # записывать ли направления ветвлений
KINDS = ("lines", "left", "right")  # выполненные строки и ветвления, прошедшие в каждую сторону
# Эти программы не читают код проекта: связывать с ними тест не нужно
NEUTRAL = {"git", "taskkill", "tasklist", "wmic", "ps", "kill"}
# Копирование скрипта этим модулем не делает тест читателем скрипта
COPIER = "script_copy.py"


class Tracer:
    def __init__(self, root: str, tool: int) -> None:
        self.root = os.path.normcase(os.path.abspath(root)) + os.sep
        self.names: dict[str, str] = {}
        self.copies: dict[str, list[str]] | None = None
        self.loading: list[str] = []   # модули, которые сейчас импортируются
        self.loaded: dict[str, set] = {}  # строки, выполненные при импорте
        self.loads: dict[str, set] = {}   # модуль: файлы, прочитанные при его импорте
        self.quiet = False
        self.clear()
        monitoring = sys.monitoring
        monitoring.use_tool_id(tool, "taskmark")
        monitoring.register_callback(tool, monitoring.events.LINE, self.line)
        monitoring.register_callback(tool, monitoring.events.PY_START, self.enter)
        events = monitoring.events.LINE | monitoring.events.PY_START
        self.places: dict = {}  # код: строка каждой его инструкции
        if os.environ.get(PATHS) and hasattr(monitoring.events, "BRANCH_LEFT"):
            for kind, event in (("left", monitoring.events.BRANCH_LEFT), ("right", monitoring.events.BRANCH_RIGHT)):
                monitoring.register_callback(tool, event, partial(self.branch, kind))
                events |= event
        monitoring.set_events(tool, events)
        self.watch_imports()
        sys.addaudithook(self.audit)

    def clear(self) -> None:
        self.lines: dict[str, set] = {}
        self.sides: dict[str, dict[str, set]] = {"left": {}, "right": {}}
        self.reads: set[str] = set()
        self.deployed: set[str] = set()  # скрипты, которые код проекта взял для установки
        self.dirs: set[str] = set()
        self.programs: list[dict] = []

    def take(self) -> dict:
        """Записанное с прошлого вызова. Каждая строка снова сообщит о себе."""
        found = {"lines": self.lines, **self.sides, "reads": self.reads, "deployed": self.deployed, "dirs": self.dirs, "programs": self.programs}
        self.clear()
        sys.monitoring.restart_events()
        return found

    # --- Имена файлов ---

    def inside(self, path) -> str | None:
        """Путь внутри репозитория или None."""
        try:
            path = os.path.abspath(os.fsdecode(path))
        except (TypeError, ValueError, OSError):
            return None
        if not os.path.normcase(path).startswith(self.root):
            return None
        name = path[len(self.root):].replace(os.sep, "/")
        return None if name == ".git" or name.startswith((".git/", "tasks/")) else name

    def name(self, path: str) -> str:
        """Файл репозитория, которому принадлежит код; пусто — чужой код."""
        known = self.names.get(path)
        if known is None:
            known = "" if path.startswith("<") else self.inside(path) or self.original(path)
            self.names[path] = known
        return known

    def original(self, path: str) -> str:
        if self.copies is None:
            self.copies = {}
            self.quiet = True
            for folder, _, files in os.walk(os.path.join(self.root, "taskboard", "templates")):
                for name in files:
                    if name.endswith(".py"):
                        self.copies.setdefault(name, []).append(os.path.join(folder, name))
            self.quiet = False
        sources = self.copies.get(os.path.basename(path))
        if not sources:
            return ""
        self.quiet = True
        try:
            with open(path, "rb") as file:
                text = file.read()
            for source in sources:
                with open(source, "rb") as file:
                    if file.read() == text:
                        return self.inside(source) or ""
        except OSError:
            pass
        finally:
            self.quiet = False
        return ""

    # --- События ---

    def line(self, code, number: int):
        name = self.names.get(code.co_filename)
        if name is None:
            name = self.name(code.co_filename)
        if name:
            place = self.loaded if self.loading else self.lines
            place.setdefault(name, set()).add(number)
        return sys.monitoring.DISABLE

    def enter(self, code, offset: int):
        """Вход в функцию: тело в одну строку с `def` отдельного события не даёт."""
        return sys.monitoring.DISABLE if code.co_name == "<module>" else self.line(code, code.co_firstlineno)

    def branch(self, kind: str, code, offset: int, target: int):
        name = self.names.get(code.co_filename)
        if name and not self.loading:
            if code not in self.places:
                self.places[code] = [place[0] for place in code.co_positions()]
            if number := self.places[code][offset // 2]:  # инструкция занимает два байта
                self.sides[kind].setdefault(name, set()).add(number)
        return sys.monitoring.DISABLE

    def watch_imports(self) -> None:
        from importlib.machinery import SourceFileLoader

        tracer, original = self, SourceFileLoader.exec_module

        def exec_module(loader, module):
            tracer.loading.append(tracer.name(loader.path))
            try:
                return original(loader, module)
            finally:
                tracer.loading.pop()

        SourceFileLoader.exec_module = exec_module

    def audit(self, event: str, args: tuple) -> None:
        try:
            self.record(event, args)
        except Exception:  # Ошибка записи не должна сорвать открытие файла в самом тесте
            self.programs.append({"kind": "ошибка записи", "rest": "", "scripts": [], "folder": None})

    def record(self, event: str, args: tuple) -> None:
        if self.quiet or event not in ("open", "shutil.copyfile", "os.listdir", "os.scandir", "subprocess.Popen"):
            return
        if event == "subprocess.Popen":
            self.program(args[1], args[2])
            return
        path = args[0]
        if not isinstance(path, (str, bytes, os.PathLike)):
            return
        if event == "open" and isinstance(args[1], str) and args[1][:1] in ("w", "a", "x"):
            return
        name = self.inside(path)
        if name is None or self.service():
            return
        if event.startswith("os."):
            self.dirs.add(name)
        elif self.loading:
            if self.loading[-1]:
                self.loads.setdefault(self.loading[-1], set()).add(name)
        elif name.startswith("taskboard/templates/") and name.endswith(".py") and self.by_backend():
            self.deployed.add(name)
        else:
            self.reads.add(name)

    def by_backend(self) -> bool:
        """Файл понадобился самому Taskmark, а не проверке в тесте."""
        frame = sys._getframe(3)
        while frame is not None:
            name = self.name(frame.f_code.co_filename)
            if name:
                return name.startswith("taskboard/backend/")
            frame = frame.f_back
        return False

    @staticmethod
    def service() -> bool:
        """Файл открыл сам Python: импорт, показ стека, копирование скрипта."""
        try:
            frame = sys._getframe(3)
        except ValueError:
            return True  # Python открывает сам запускаемый скрипт
        for _ in range(8):
            if frame is None:
                return False
            name = os.path.basename(frame.f_code.co_filename)
            if "importlib._bootstrap" in name or name in ("traceback.py", COPIER):
                return True
            frame = frame.f_back
        return False

    def program(self, command, cwd) -> None:
        from subprocess import list2cmdline

        text = command if isinstance(command, str) else list2cmdline(map(os.fsdecode, command))
        exe, rest = split_program(text)
        kind = os.path.basename(exe).lower().removesuffix(".exe")
        if kind in NEUTRAL:
            return
        scripts = []
        if kind.startswith("python"):
            for word in rest.replace('"', " ").split():
                if word.endswith(".py") and (name := self.name(os.path.join(cwd or "", word))):
                    scripts.append(name)
        folder = self.inside(cwd) if cwd else None
        self.programs.append({"kind": kind, "rest": rest, "scripts": scripts, "folder": folder})


def split_program(text: str) -> tuple[str, str]:
    """Программа и остаток командной строки."""
    if text.startswith('"'):
        exe, _, rest = text[1:].partition('"')
    else:
        exe, _, rest = text.partition(" ")
    return exe, rest.strip()


# --- Дочерняя программа ---------------------------------------------------


def child() -> None:
    """Начать запись в программе, которую запустил тест. Зовётся из sitecustomize."""
    import atexit
    from subprocess import list2cmdline

    folder, root = os.environ.get(FOLDER), os.environ.get(ROOT)
    if not folder or not root or not hasattr(sys, "monitoring") or not os.path.isdir(folder):
        return
    tracer = Tracer(root, 4)
    target = os.path.join(folder, f"{os.getpid()}.json")

    def save() -> None:
        tracer.quiet = True
        found = tracer.take()
        for name, numbers in tracer.loaded.items():
            found["lines"].setdefault(name, set()).update(numbers)
        for names in tracer.loads.values():
            found["reads"] |= names
        found["command"] = list2cmdline(sys.orig_argv[1:])
        try:
            with open(target + ".part", "w", encoding="utf-8") as file:
                json.dump(found, file, default=sorted)
            os.replace(target + ".part", target)
        except OSError:
            pass  # папку уже убрали: тест закончился раньше программы

    atexit.register(save)


def install(folder: str, root: str, paths: bool) -> None:
    """Подключить запись ко всем программам на Python, которые запустит этот процесс."""
    hook = os.path.join(folder, "hook")
    os.makedirs(hook, exist_ok=True)
    with open(os.path.join(hook, "sitecustomize.py"), "w", encoding="utf-8") as file:
        file.write("import importlib.util as u\n"
                   f"s = u.spec_from_file_location('taskmark_run_trace', {os.path.abspath(__file__)!r})\n"
                   "m = u.module_from_spec(s); s.loader.exec_module(m); m.child()\n")
    os.environ[ROOT] = root
    os.environ[PATHS] = "1" if paths else ""
    os.environ["PYTHONPATH"] = os.pathsep.join(filter(None, [hook, os.environ.get("PYTHONPATH")]))


def collect(found: dict, folder: str) -> dict:
    """Связи теста: добавить записи его программ и назвать то, что узнать не удалось."""
    finished = []
    for name in os.listdir(folder) if os.path.isdir(folder) else ():
        if name.endswith(".json"):
            with open(os.path.join(folder, name), encoding="utf-8") as file:
                part = json.load(file)
            finished.append(part["command"])
            for kind in KINDS:
                for path, numbers in part[kind].items():
                    found[kind].setdefault(path, set()).update(numbers)
            for key in ("reads", "deployed", "dirs"):
                found[key].update(part[key])
            # Что запустила сама программа, связываем хотя бы с её кодом
            found["programs"] += [{**program, "near": list(part["lines"])} for program in part["programs"]]
    whole, folders, unknown = set(), set(), None
    for program in found.pop("programs"):
        if program["kind"].startswith("python") and program["rest"] in finished:
            continue
        if program["scripts"]:
            whole.update(program["scripts"])
        elif program["folder"]:
            folders.add(program["folder"])
        elif program.get("near"):
            whole.update(program["near"])
        else:
            unknown = program["kind"]
    return {**found, "whole": whole, "folders": folders, "unknown": unknown}


def mask(numbers) -> int:
    """Номера строк одним числом: бит на строку."""
    found = 0
    for number in numbers:
        found |= 1 << number
    return found
