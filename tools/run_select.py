"""Какие тесты нужны правке: карта «тест → строки» и выбор по ней.

Карту записывает полный прогон: для каждого теста — строки проекта, которые он
выполнил, и файлы, которые он прочитал. Она привязана к коммиту. Копия задачи
сравнивается с тем коммитом интеграционной ветки, который в неё уже вошёл,
номера строк переводятся в номера карты.
"""

from __future__ import annotations

import ast
import builtins
import gzip
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from run_trace import KINDS, mask

MAP = "map.json.gz"
# Сколько уже существующих тестов проверяют каждую изменённую строку. В опыте TASK-483 на
# четырёх настоящих правках один тест на строку пропускал часть намеренных поломок, а от
# трёх пропусков не было. Пять взято с запасом.
SEVERAL = 5
# Правке в одну строку пяти тестов мало: они часто проходят функцию одним путём. Поэтому
# выбор пополняется тестами, которые идут иначе, пока сумма их времени не дойдёт до этой,
# в секундах. На восьми процессах это около 15 секунд. Из 25 поломок правкой в одну строку
# выбор ловил 19 без добора и не меньше 23 с ним, больший добор ничего не добавлял.
EXTRA = 100.0
# Функцию вроде обновления базы выполняют сотни тестов, и почти все одинаково: дешёвые из них
# ошибку в редком случае не ловят. Если одним путём её проходит не меньше этой доли тестов,
# к выбору добавляются по `SEVERAL` тестов с каждого другого пути. Для любой функции так
# делать дорого: правка диспетчера выходила бы за бюджет.
USUAL = 0.9
# От этих файлов зависят все тесты сразу
COMMON = {"taskboard/requirements.txt", "taskboard/tests/__init__.py", "tools/run_trace.py"}
HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.M)


class Unknown(Exception):
    """Выбрать тесты нельзя, нужен весь набор. Текст — причина."""


def git(root: Path, *args: str, env: dict | None = None) -> str:
    done = subprocess.run(["git", "-c", "core.quotePath=false", *args], cwd=root, check=True,
                          stdin=subprocess.DEVNULL, capture_output=True, env=env)
    return done.stdout.decode("utf-8", "replace")


# --- Карта ----------------------------------------------------------------


def save_map(path: Path, commit: str, deps: dict[str, dict], times: dict, loads: dict, broken: set) -> None:
    """Записать карту полного прогона. Упавшие и пропущенные тесты в неё не входят и потому запустятся."""
    tests = {}
    for name, found in deps.items():
        if name not in broken:
            tests[name] = {**found, "time": round(times.get(name, 0), 3)}
    text = json.dumps({"commit": commit, "tests": tests, "loads": loads}, ensure_ascii=False)
    draft = path.with_suffix(f".{os.getpid()}")
    draft.write_bytes(gzip.compress(text.encode("utf-8"), 5))
    os.replace(draft, path)


def load_map(shared: Path | None) -> dict:
    if shared is None:
        raise Unknown("проект не в репозитории Git")
    try:
        found = json.loads(gzip.decompress((shared / MAP).read_bytes()))
        for test in found["tests"].values():
            for kind in KINDS:  # направлений ветвлений в карте может не быть
                test[kind] = {name: int(bits, 16) for name, bits in test.get(kind, {}).items()}
        return found
    except FileNotFoundError:
        raise Unknown("карты связей ещё нет, её запишет полный прогон") from None
    except (OSError, ValueError, KeyError, TypeError, EOFError):
        raise Unknown("карта связей не читается") from None


def known_times(shared: Path | None) -> dict[str, float]:
    """Время тестов в последнем полном прогоне."""
    try:
        return {name: test["time"] for name, test in load_map(shared)["tests"].items()}
    except Unknown:
        return {}


# --- Разбор кода -----------------------------------------------------------


class Source:
    """Файл Python: какие строки составляют одну инструкцию и что в них названо."""

    def __init__(self, text: str) -> None:
        self.text = text.splitlines()
        self.simple: list[tuple[int, int]] = []          # инструкции внутри функций
        self.functions: list[tuple[int, int, int, str, ast.AST]] = []  # начало, тело, конец, имя, узел
        self.outer: list[tuple[int, int, set, ast.AST]] = []  # инструкции модуля и классов
        self.body(ast.parse(text).body, "", False)

    def body(self, nodes: list, prefix: str, inner: bool) -> None:
        for node in nodes:
            start = min([node.lineno, *(item.lineno for item in getattr(node, "decorator_list", ()))])
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not inner:
                first = node.body[0]
                doc = isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)
                head = (first.end_lineno + 1) if doc else first.lineno
                self.functions.append((start, head, node.end_lineno, prefix + node.name, node))
                self.body(node.body, prefix, True)
            elif isinstance(node, ast.ClassDef) and not inner:
                self.outer.append((start, node.body[0].lineno - 1, {node.name}, node))
                self.body(node.body, prefix + node.name + ".", False)
            elif inner:
                blocks = [getattr(node, name) for name in ("body", "orelse", "finalbody") if getattr(node, name, None)]
                blocks += [item.body for item in (*getattr(node, "handlers", ()), *getattr(node, "cases", ()))]
                blocks = [block for block in blocks if isinstance(block, list)]
                self.simple.append((start, blocks[0][0].lineno - 1 if blocks else node.end_lineno))
                for block in blocks:
                    self.body(block, prefix, True)
            else:
                self.outer.append((start, node.end_lineno, bound(node), node))

    def function(self, line: int):
        return next((item for item in self.functions if item[0] <= line <= item[2]), None)

    def statement(self, line: int) -> tuple[int, int]:
        """Границы инструкции внутри функции."""
        around = [item for item in self.simple if item[0] <= line <= item[1]]
        return max(around, default=(line, line))

    def blank(self, line: int) -> bool:
        text = self.text[line - 1].strip() if 0 < line <= len(self.text) else ""
        return not text or text.startswith("#")


def bound(node: ast.AST) -> set[str]:
    """Имена, которые инструкция модуля или класса даёт остальному коду."""
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        return {(item.asname or item.name).split(".")[0] for item in node.names}
    return {item.id for item in ast.walk(node) if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Store)}


def imported(node: ast.AST) -> set[str]:
    module = f"{getattr(node, 'level', 0)}{getattr(node, 'module', '')}"
    return {f"{module}:{item.name}:{item.asname}" for item in node.names}


def working_tree(root: Path) -> str:
    """Дерево Git со всеми файлами папки, новыми тоже. Настоящий индекс не меняется."""
    with tempfile.TemporaryDirectory(prefix="taskmark-index-") as folder:
        index = Path(folder) / "index"
        source = Path(git(root, "rev-parse", "--absolute-git-dir").strip()) / "index"
        if source.is_file():
            shutil.copy2(source, index)  # с ним Git не перечитывает неизменённые файлы
        env = {**os.environ, "GIT_INDEX_FILE": str(index)}
        git(root, "add", "-A", env=env)
        return git(root, "write-tree", env=env).strip()


# --- Правка ----------------------------------------------------------------


class Change:
    """Правки самой задачи вместе с незакоммиченными.

    Чужие правки попадают в копию задачи при подготовке сдачи, и история Git об этом
    не говорит: файлы уже объединены, а HEAD прежний. Поэтому основу ищем по содержимому.
    Это коммит интеграционной ветки, от которого копия отличается меньше всего: чужое в
    нём уже есть, а остаток и есть правки задачи, включая разбор конфликтов.
    """

    def __init__(self, root: Path) -> None:
        settings = root / "tasks/.taskboard.json"
        stored = json.loads(settings.read_text(encoding="utf-8")) if settings.is_file() else {}
        branch = stored.get("integration_branch") or "dev"
        self.root = root
        self.tree = working_tree(root)
        start = git(root, "merge-base", "HEAD", branch).strip()
        later = git(root, "rev-list", "--first-parent", f"{start}..{branch}").split()
        commits = [*later, start]
        with ThreadPoolExecutor(8) as pool:
            # При равенстве берётся самый свежий: min возвращает первый, а список идёт от новых
            self.base = commits[min(enumerate(pool.map(self.distance, commits)), key=lambda item: item[1])[0]]
        parts = git(root, "diff", "--name-status", "--no-renames", "-z", self.base, self.tree).split("\0")[:-1]
        self.files = {name: status for name, status in zip(parts[1::2], parts[::2]) if not name.startswith("tasks/")}

    def distance(self, commit: str) -> int:
        """Сколько строк отличает копию от коммита. Двоичный файл считаем за одну."""
        rows = git(self.root, "diff", "--numstat", "--no-renames", commit, self.tree).splitlines()
        return sum(int(a) + int(b) if a != "-" else 1 for a, b, _ in (row.split("\t", 2) for row in rows))

    def hunks(self, name: str) -> list[tuple[int, int, int, int]]:
        """Изменённые места: начало и длина в основе, начало и длина в рабочем файле."""
        if self.files[name] == "A":
            return [(0, 0, 1, len(self.current(name).splitlines()))]
        return hunks(git(self.root, "diff", "-U0", "--no-renames", "--no-ext-diff", self.base, self.tree, "--", name))

    def current(self, name: str) -> str:
        path = self.root / name
        return path.read_text(encoding="utf-8") if path.is_file() else ""


def hunks(text: str) -> list[tuple[int, int, int, int]]:
    return [(int(a), int(b or 1), int(c), int(d or 1)) for a, b, c, d in HUNK.findall(text)]


def translate(moved: list[tuple], start: int, end: int) -> int:
    """Строки основы битами в номерах карты. Место, изменённое после карты, берётся целиком."""
    found, shift = 0, 0
    pieces = []
    line = start
    for old, count, new, size in moved:
        # У вставки и удаления без строк позиция указывает на строку перед местом
        first = new if size else new + 1
        if first > end and size:
            break
        if line < first:
            pieces.append((line + shift, min(end, first - 1) + shift))
            line = min(end + 1, first)
        if size and line <= min(end, first + size - 1):
            pieces.append((old if count else old, old + max(count - 1, 0) if count else old + 1))
            line = first + size
        shift = (old + count if count else old + 1) - (first + size)
        if line > end:
            break
    if line <= end:
        pieces.append((line + shift, end + shift))
    for first, last in pieces:
        first = max(first, 1)
        if last >= first:
            found |= ((1 << (last - first + 1)) - 1) << first
    return found


# --- Выбор -----------------------------------------------------------------


class Selection:
    def __init__(self, root: Path, shared: Path | None, tests: list[str], several: int = SEVERAL,
                 extra: float = EXTRA) -> None:
        self.root, self.several, self.extra, self.ids = root, several, extra, tests
        self.touched: set[tuple[str, int, int]] = set()  # функции с изменёнными строками
        self.why: dict[str, str] = {}
        try:
            self.change = Change(root)
        except (OSError, ValueError, subprocess.SubprocessError):
            raise Unknown("не удалось узнать изменённые файлы") from None
        self.map = load_map(shared)
        common = sorted(COMMON & set(self.change.files))
        if common:
            raise Unknown(f"изменён {common[0]}, от него зависят все тесты")
        self.known = {name: self.map["tests"][name] for name in tests if name in self.map["tests"]}
        self.sources: dict[str, Source | None] = {}
        self.moves: dict[str, list] = {}
        self.places: dict[str, dict[str, int]] = {}
        self.loose: list[str] = []
        self.texts: dict[str, tuple[int, int]] = {}  # текст: сколько тестов проверяют содержание, сколько пропущено
        try:
            self.choose()
        except (subprocess.SubprocessError, OSError, SyntaxError, UnicodeError) as error:
            raise Unknown(f"правку не удалось разобрать ({type(error).__name__})") from None

    def add(self, names, reason: str) -> None:
        for name in names:
            self.why.setdefault(name, reason)

    def choose(self) -> None:
        self.add((name for name in self.ids if name not in self.known), "новые или без записи в карте")
        if not self.change.files:
            return
        self.add((name for name, test in self.known.items() if test["unknown"]), "связь с кодом неизвестна")
        units: list[set[str]] = []
        installing: dict[str, set[str]] = {}
        for name, status in self.change.files.items():
            linked = self.readers(name, status)
            if name.endswith(".py"):
                found = self.code(name)
                # Установку скрипта в проект проверяют несколько тестов, его работу — выполненные строки
                if deploying := {test for test, links in self.known.items() if name in links["deployed"]}:
                    found.append(deploying)
                units += found
                linked |= set().union(*found, self.changed_tests(name))
            # Слова текста проверяют те, кто его читает, а установку — несколько из остальных
            elif deploying := {test for test, links in self.known.items() if name in links["deployed"]} - linked:
                installing[name] = deploying
                self.texts[name] = len(linked), 0
                linked = linked | deploying
            if not linked and status != "A" and not self.only_grew(name):
                self.loose.append(name)
        self.cover(units, self.unusual(), list(installing.values()))
        for name, tests in installing.items():
            self.texts[name] = self.texts[name][0], len(tests - self.why.keys())

    def only_grew(self, name: str) -> bool:
        """В код только добавили строки. Прежним тестам их не выполнить, а невыполненные назовёт конец прогона."""
        return name.endswith(".py") and not any(count for _, count, _, _ in self.change.hunks(name))

    def readers(self, name: str, status: str) -> set[str]:
        """Тесты, связанные с файлом целиком: прочитали его или запустили в его папке программу."""
        folder = name.rpartition("/")[0]
        modules = {module for module, reads in self.map["loads"].items() if name in reads}
        found = set()
        for test, links in self.known.items():
            lines = links["lines"]
            if (name in links["whole"] or name in links["reads"] and name not in lines
                    or status != "M" and folder in links["dirs"]
                    or any(name.startswith(item + "/") for item in links["folders"])
                    or modules and any(item in lines for item in modules)):
                found.add(test)
        self.add(found, "читают изменённые файлы")
        return found

    def changed_tests(self, name: str) -> set[str]:
        """Новые тесты файла и те, чьё тело стало другим."""
        if not name.startswith("taskboard/tests/") or not (text := self.change.current(name)):
            return set()
        old, found = self.source(name), set()
        before = {item[3]: item for item in old.functions} if old else {}
        module = name.removeprefix("taskboard/").removesuffix(".py").replace("/", ".")
        for *_, title, node in Source(text).functions:
            was = before.get(title)
            if title.rpartition(".")[2].startswith("test") and not (was and ast.dump(was[4]) == ast.dump(node)):
                found.add(f"{module}.{title}")
                if was:  # тест базового класса идёт под именами наследников
                    found |= self.at(name, was[0], was[2])
        found &= set(self.ids)
        self.add(found, "новые или изменённые")
        return found

    # --- Изменённые строки ---

    def source(self, name: str) -> Source | None:
        """Файл в том виде, от которого отходит правка; None — его там не было."""
        if name not in self.sources:
            try:
                text = git(self.root, "show", f"{self.change.base}:{name}")
            except subprocess.CalledProcessError:
                text = None
            self.sources[name] = None if text is None else Source(text)
        return self.sources[name]

    def at(self, name: str, start: int, end: int) -> set[str]:
        """Тесты, которые выполняли эти строки."""
        if name not in self.moves:
            self.moves[name] = hunks(git(self.root, "diff", "-U0", "--no-renames", "--no-ext-diff",
                                         self.map["commit"], self.change.base, "--", name))
            self.places[name] = {test: links["lines"][name] for test, links in self.known.items()
                                 if name in links["lines"]}
        wanted = translate(self.moves[name], start, end)
        return {test for test, bits in self.places[name].items() if bits & wanted}

    def code(self, name: str) -> list[set[str]]:
        """Тесты каждого изменённого места файла."""
        old = self.source(name)
        if old is None:
            return []
        text = self.change.current(name)
        new = Source(text) if text else None
        spans: set[tuple[str, int, int]] = set()
        names: set[tuple[str, bool]] = set()
        methods: set[str] = set()
        for start, count, first, size in self.change.hunks(name):
            if count:
                lines = [line for line in range(start, start + count) if not old.blank(line)]
            else:
                lines = []
            if not lines and new and any(not new.blank(line) for line in range(first, first + size)):
                lines = self.beside(old, new, start, count, first)
            for line in lines:
                self.place(name, old, new, line, spans, names)
            if new:
                self.fresh_names(old, new, first, size, names, methods)
        if name.startswith("taskboard/tests/"):
            # Методы тестов видят только те, кто этот модуль импортирует, поэтому хватает имени
            names |= {(title.rpartition(".")[2], True) for title in methods}
            methods.clear()
        for word, member in names:
            self.references(name, word, member, spans, {(name, word)})
        units = []
        for where, start, end in sorted(spans):
            tests = self.at(where, start, end)
            function = self.source(where).function(start)
            if tests and function:
                self.touched.add((where, function[0], function[2]))
            if where == name and function and function[3].rpartition(".")[2].startswith("test") \
                    and where.startswith("taskboard/tests/"):
                self.add(tests, "новые или изменённые")
            if tests:
                units.append(tests)
        for title in sorted(methods):
            units += self.method(name, old, title)
        return units

    def method(self, name: str, old: Source, title: str) -> list[set[str]]:
        """Тесты нового метода: те, что работали с его классом и проходили места, где метод с таким именем зовут.

        По одному имени искать нельзя: `write` или `stop` есть у десятков посторонних классов.
        Предок тоже ничего не говорит: исполнителей разных сред диспетчер зовёт одинаково,
        а общего класса у них нет.
        """
        owner, _, word = title.rpartition(".")
        inside = [item for item in old.functions if item[3].startswith(owner + ".")]
        users = set().union(*(self.at(name, item[1], item[2]) for item in inside))
        if inside and not users:
            return []
        places: set[tuple[str, int, int]] = set()
        self.references(name, word, True, places, {(name, word)})
        found = [self.at(*place) for place in sorted(places)]
        # У класса без своих функций работу не видно, поэтому берём всех, кто проходит место вызова
        found = [tests & users if users else tests for tests in found]
        # Метод могут звать и не по имени: `__init__`, обработчик чужого базового класса
        return [tests for tests in [*found, users] if tests]

    @staticmethod
    def beside(old: Source, new: Source, start: int, count: int, first: int) -> list[int]:
        """Прежние строки рядом со вставкой: код с обеих сторон в той же функции или перечень, в который она попала."""
        after = start + max(count, 1)
        near = new.function(first)
        if near is None:
            return [start] if any(begin <= start < end and not isinstance(node, ast.ClassDef)
                                  for begin, end, _, node in old.outer) else []
        same = next((found for line in (start, after) if (found := old.function(line)) and found[3] == near[3]), None)
        if same is None:
            return []
        sides = range(min(start, same[2]), same[0] - 1, -1), range(max(after, same[0]), same[2] + 1)
        return [line for side in sides if (line := next((line for line in side if not old.blank(line)), None))]

    def place(self, name: str, old: Source, new: Source | None, line: int, spans: set, names: set) -> None:
        function = old.function(line)
        if function:
            start, head, end, title, node = function
            if line >= head:
                spans.add((name, *old.statement(line)))
                return
            # Подпись, декоратор или описание: важны все, кто вызывает функцию
            spans.add((name, head, end))
            for item in node.decorator_list:
                names.update((word.id, False) for word in ast.walk(item)
                             if isinstance(word, ast.Name) and not hasattr(builtins, word.id))
            return
        for start, end, words, node in old.outer:
            if start <= line <= end:
                if isinstance(node, ast.ClassDef):
                    spans.add((name, start, node.end_lineno))
                    return
                spans.add((name, start, end))
                member = node.col_offset > 0
                names.update((word, member) for word in changed_names(words, node, new))
                return

    @staticmethod
    def fresh_names(old: Source, new: Source, first: int, size: int, names: set, methods: set) -> None:
        """Появившееся определение могло заменить прежнее с тем же именем."""
        before = {item[3] for item in old.functions}
        classes = {item[3].name for item in old.outer if isinstance(item[3], ast.ClassDef)}
        for start, _, _, title, _ in new.functions:
            if first <= start < first + size and title not in before:
                owner = title.rpartition(".")[0]
                if not owner:
                    names.add((title, False))
                elif owner.rpartition(".")[2] in classes:  # новый класс прежний код ещё не зовёт
                    methods.add(title)

    def references(self, origin: str, word: str, member: bool, spans: set, seen: set) -> None:
        """Места, где используется имя уровня модуля или класса."""
        if word.startswith("__") or word.startswith("test_"):
            return
        stem = Path(origin).stem
        # Метод зовут и без имени модуля. Методы тестов видят только те, кто этот модуль импортирует
        anywhere = member and not origin.startswith("taskboard/tests/")
        pattern = re.compile(rf"\b{re.escape(word)}\b")
        for name in self.python_files():
            source = None
            if name != origin and name not in self.sources and not self.mentions(name, word, stem, anywhere):
                continue
            source = self.source(name)
            if source is None or name != origin and not anywhere and not any(stem in text for text in source.text):
                continue
            # Необязательный метод ищут и по строке: hasattr(agent, "send")
            dotted = re.compile(rf"\.{re.escape(word)}\b|attr\(.*[\"']{re.escape(word)}[\"']") if member and name != origin \
                else pattern
            for line, text in enumerate(source.text, 1):
                if not dotted.search(text) or source.blank(line):
                    continue
                function = source.function(line)
                if function:
                    if line >= function[1]:
                        spans.add((name, *source.statement(line)))
                    else:
                        spans.add((name, function[1], function[2]))
                    continue
                for start, end, words, node in source.outer:
                    if start <= line <= end and not isinstance(node, (ast.ClassDef, ast.Import, ast.ImportFrom)):
                        for other in words - {word}:
                            if (name, other) not in seen:
                                seen.add((name, other))
                                self.references(name, other, node.col_offset > 0, spans, seen)

    def python_files(self) -> list[str]:
        if not hasattr(self, "_files"):
            self._files = [name for name in git(self.root, "ls-tree", "-r", "-z", "--name-only", self.change.base).split("\0")
                           if name.endswith(".py")]
        return self._files

    def mentions(self, name: str, word: str, stem: str, anywhere: bool) -> bool:
        """Дешёвая проверка до разбора файла. Изменённые в задаче уже разобраны."""
        path = self.root / name
        if not path.is_file():
            return True
        text = path.read_text(encoding="utf-8", errors="replace")
        return word in text and (anywhere or stem in text)

    def cover(self, units: list[set[str]], paths: list[set[str]] = (), texts: list[set[str]] = ()) -> None:
        """Набрать тесты на изменённые места: сперва несколько на каждое, потом добор на отведённое время.

        Необычные пути и установка текстов набираются вместе со строками: один тест закрывает сразу несколько мест.
        """
        reason = "проходят через изменённые строки"
        left = []
        reasons = {**dict.fromkeys(map(frozenset, texts), "только разворачивают изменённый текст"),
                   **dict.fromkeys(map(frozenset, units), reason),
                   **dict.fromkeys(map(frozenset, paths), "проходят изменённую функцию не так, как почти все")}
        for unit, why in reasons.items():
            need = min(self.several, len(unit)) - len(unit & self.why.keys())
            if need > 0:
                left.append([need, unit, why])
        where = defaultdict(list)
        for item in left:
            for test in item[1]:
                where[test].append(item)
        spent = 0.0
        while left:
            best = max((test for test in where if test not in self.why),
                       key=lambda test: (sum(item[0] > 0 for item in where[test]) / (self.known[test]["time"] + 0.5), test))
            serves = {item[2] for item in where[best] if item[0] > 0}
            self.why[best] = next(why for why in reversed(list(dict.fromkeys(reasons.values()))) if why in serves)
            spent += self.known[best]["time"]
            for item in where[best]:
                item[0] -= 1
            left = [item for item in left if item[0] > 0]
        for test in self.varied(set().union(*units) if units else set()):
            spent += self.known[test]["time"]
            if spent > self.extra:
                break
            self.why[test] = reason

    def unusual(self) -> list[set[str]]:
        """Тесты каждого пути, которым изменённую функцию проходят не так, как почти все остальные."""
        found = []
        for name, start, end in sorted(self.touched):
            wanted = translate(self.moves[name], start, end)
            paths = defaultdict(list)
            for test, bits in self.places[name].items():
                if bits & wanted:
                    paths[tuple(self.known[test][kind].get(name, 0) & wanted for kind in KINDS)].append(test)
            usual = max(paths.values(), key=len)
            if len(usual) < USUAL * sum(map(len, paths.values())):
                continue
            found += [set(tests) for tests in paths.values() if tests is not usual]
        return found

    def varied(self, tests: set[str]):
        """Остальные тесты изменённых мест: вперёд те, что проходят изменённые функции иначе, чем уже выбранные."""
        paths: dict[str, set] = {test: set() for test in tests}
        for number, (name, start, end) in enumerate(sorted(self.touched)):
            wanted = translate(self.moves[name], start, end)
            for test, bits in self.places[name].items():
                if test in paths and bits & wanted:
                    paths[test].add((number, bits & wanted))
        seen = set().union(*(paths[test] for test in tests & self.why.keys()))
        rest = sorted(tests - self.why.keys(), key=lambda test: (self.known[test]["time"], test))
        while rest:
            # Новый путь через функцию ценнее, при равенстве тест дешевле
            best = max(rest, key=lambda test: (bool(paths[test] - seen), -self.known[test]["time"]))
            if not paths[best] - seen:
                yield from rest
                return
            seen |= paths[best]
            rest.remove(best)
            yield best

    # --- Что осталось без проверки ---

    def unchecked(self, executed: dict[str, int]) -> list[tuple[str, list[int]]]:
        """Изменённые строки кода, которые не выполнил ни один запущенный тест."""
        found = []
        for name in sorted(self.change.files):
            if not name.endswith(".py") or name.startswith("taskboard/tests/") or not (self.root / name).is_file():
                continue
            code = executable(self.change.current(name), name)
            changed = {line for _, _, first, size in self.change.hunks(name) for line in range(first, first + size)}
            missed = sorted(line for line in changed & code if not executed.get(name, 0) >> line & 1)
            if missed:
                found.append((name, missed))
        return found


def changed_names(words: set[str], node: ast.AST, new: Source | None) -> set[str]:
    """Имена инструкции, значение которых в новом файле стало другим."""
    if new is None:
        return words
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        now = set().union(*(imported(item[3]) for item in new.outer if isinstance(item[3], (ast.Import, ast.ImportFrom))))
        return {(part.rsplit(":", 1)[1] if not part.endswith(":None") else part.split(":")[-2]).split(".")[0]
                for part in imported(node) - now}
    same = {ast.dump(item[3]) for item in new.outer}
    return set() if ast.dump(node) in same else words


def executable(text: str, name: str) -> set[int]:
    """Строки, о которых Python сообщает при выполнении."""
    found, queue = set(), [compile(text, name, "exec", dont_inherit=True)]
    while queue:
        code = queue.pop()
        found |= {line for _, _, line in code.co_lines() if line}
        found.discard(code.co_firstlineno if code.co_name != "<module>" else 0)
        queue += [item for item in code.co_consts if hasattr(item, "co_lines")]
    return found


def ranges(lines: list[int]) -> str:
    """Номера строк коротко: 3–5, 9."""
    parts: list[list[int]] = []
    for line in lines:
        if parts and line == parts[-1][1] + 1:
            parts[-1][1] = line
        else:
            parts.append([line, line])
    return ", ".join(str(a) if a == b else f"{a}–{b}" for a, b in parts)


def pack(found: dict) -> dict:
    """Связи теста в виде, пригодном для передачи и записи."""
    return {**{kind: {name: hex(mask(numbers)) for name, numbers in found[kind].items()} for kind in KINDS},
            **{key: sorted(found[key]) for key in ("reads", "deployed", "dirs", "whole", "folders")}, "unknown": found["unknown"]}
