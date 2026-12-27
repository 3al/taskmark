"""Кто работает с содержанием текстов поставки, а кто их только разворачивает.

Правила и скиллы сотни тестов получают при подготовке: код проекта читает шаблон
и кладёт его в папку теста. От слов в шаблоне такие тесты не зависят. Зависят
те, кто взял текст в руки:

- сам открыл шаблон или развёрнутую копию;
- получил текст ответом кода проекта;
- передал его в проверку `assert…`.

Копия отличается от шаблона подстановками и вырезанными блоками, поэтому текст
узнаётся по словам, которые идут в нём подряд. Слишком короткий так не узнать,
его тесты по-прежнему связаны с файлом целиком.
"""

from __future__ import annotations

import os
import sys
from functools import lru_cache
from pathlib import Path
from unittest import TestCase

from run_trace import Tracer

TEXTS = "taskboard/templates/"
TESTS, BACKEND = "taskboard/tests/", "taskboard/backend/"
RUN = 8     # столько слов подряд считаются узнанным текстом
DEPTH = 5   # глубже во вложенные ответы не заглядываем


def windows(text: str) -> set[int]:
    """Все отрезки текста по несколько слов. Разметка строк и отступы значения не имеют."""
    words = text.split()
    return {hash(tuple(words[at:at + RUN])) for at in range(len(words) - RUN + 1)}


class TextTracer(Tracer):
    """Запись связей, которая различает работу с текстом поставки и его установку."""

    def __init__(self, root: str, tool: int) -> None:
        self.texts: dict[int, set[str]] = {}
        self.known: set[str] = set()   # тексты, которые можно узнать
        for path in sorted(Path(root, TEXTS).rglob("*.md")):
            name = path.relative_to(root).as_posix()
            for window in windows(path.read_text(encoding="utf-8", errors="replace")):
                self.texts.setdefault(window, set()).add(name)
                self.known.add(name)
        self.found = lru_cache(maxsize=64)(self.search)
        self.givers: set = set()       # функции проекта, внутри которых читали текст
        super().__init__(root, tool)
        monitoring = sys.monitoring
        monitoring.register_callback(tool, monitoring.events.PY_RETURN, self.returned)
        self.tool = tool
        self.watch_checks()

    def search(self, text: str) -> frozenset[str]:
        return frozenset().union(*(self.texts[window] for window in windows(text) & self.texts.keys()))

    def notice(self, value, depth: int = 0) -> None:
        """Тест держит в руках это значение: записать тексты, которые в нём есть."""
        if isinstance(value, (bytes, bytearray)):
            value = value.decode("utf-8", "replace")
        if isinstance(value, str):
            self.reads |= self.found(value)
        elif depth < DEPTH:
            if isinstance(value, dict):
                value = [*value.keys(), *value.values()]
            if isinstance(value, (list, tuple, set, frozenset)):
                for item in value:
                    self.notice(item, depth + 1)

    def nearest(self, frame) -> tuple[str, object]:
        """Ближайший в стеке файл проекта и его кадр."""
        while frame is not None:
            if name := self.name(frame.f_code.co_filename):
                return name, frame
            frame = frame.f_back
        return "", None

    def audit(self, event: str, args: tuple) -> None:
        try:
            if event != "open" or not self.took(*args[:2]):
                self.record(event, args)  # не через super().audit: лишний кадр сбил бы разбор стека
        except Exception:  # Ошибка записи не должна сорвать открытие файла в самом тесте
            self.programs.append({"kind": "ошибка записи", "rest": "", "scripts": [], "folder": None})

    def took(self, path, mode) -> bool:
        """Текст прочитал код проекта для установки или сам тест в развёрнутой копии."""
        if self.quiet or self.loading or not isinstance(path, (str, os.PathLike)) or not os.fspath(path).endswith(".md") \
                or isinstance(mode, str) and mode[:1] in ("w", "a", "x"):
            return False
        name, frame = self.nearest(sys._getframe(2))
        inside = self.inside(path)
        if inside in self.known and name.startswith(BACKEND):
            self.deployed.add(inside)
            self.follow(frame)
            return True
        if inside is None and name.startswith(TESTS):
            self.opened(os.fspath(path))
            return True
        return False

    def opened(self, path: str) -> None:
        self.quiet = True
        try:
            self.notice(Path(path).read_bytes())
        except OSError:
            pass  # файла нет, и тест его тоже не прочитает
        finally:
            self.quiet = False

    def follow(self, frame) -> None:
        """Следить за ответами функций, внутри которых прочитан текст: их может получить тест."""
        while frame is not None:
            code = frame.f_code
            if code not in self.givers and self.name(code.co_filename).startswith(BACKEND):
                self.givers.add(code)
                sys.monitoring.set_local_events(self.tool, code, sys.monitoring.events.PY_RETURN)
            frame = frame.f_back

    def returned(self, code, offset: int, value) -> None:
        caller = sys._getframe(1).f_back
        if caller and self.name(caller.f_code.co_filename).startswith(TESTS):
            self.notice(value)

    def watch_checks(self) -> None:
        """Содержание может прийти и в обход: ответом сервера или выводом программы."""
        def watched(check):
            def call(case, *args, **options):
                self.notice(args)
                return check(case, *args, **options)
            return call

        for name in dir(TestCase):
            # Проверки исключений получают функцию, а не значение
            if name.startswith("assert") and not name.startswith(("assertRaises", "assertWarns", "assertLogs", "assertNoLogs")):
                setattr(TestCase, name, watched(getattr(TestCase, name)))
