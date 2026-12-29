"""Расход ходов из файлов сред.

Форматы файлов среды не обещают. Поэтому каждое поле берётся отдельно: чего нет
или что другого вида, то остаётся пустым. Рядом с числами в файлах лежит
переписка, и наружу отсюда выходят только числа и короткие служебные имена.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
import json
import math
from pathlib import Path
import re
from typing import Any

_FIELD = re.compile(r"[A-Za-z0-9_]{1,64}")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]{0,127}")
BLOCK = 256 * 1024


@dataclass
class TurnUsage:
    """Законченный ход. Числа лежат в единицах и под именами самой среды."""
    session: str
    id: str
    started: float | None = None
    ended: float | None = None
    outcome: str | None = None  # completed · failed · limit · interrupted
    model: str | None = None
    effort: str | None = None
    version: str | None = None  # Версия среды: от неё зависит смысл полей.
    tokens: list[dict] = field(default_factory=list)  # Отчёты за этот ход. Каждый — о своей части.
    models: list[dict] = field(default_factory=list)  # Тот же расход по моделям, с вложенными агентами.
    session_tokens: dict = field(default_factory=dict)  # Счётчик всей сессии к концу хода, только для сверки.
    context: dict = field(default_factory=dict)  # Последний ответ хода и размер окна модели.
    limits: list[dict] = field(default_factory=list)  # Первое и последнее показания лимита за ход.
    source: str | None = None  # Поля среды, из которых взяты tokens.
    parent: str | None = None  # Ход исполнителя, внутри которого работал вложенный агент.
    agent: str | None = None  # Вид вложенного агента.
    nested: int | None = None  # Сколько вложенных агентов запустил ход.


def numbers(block: Any) -> dict:
    """Только числа блока, с вложенными блоками. Строки, списки и пустое отбрасываются."""
    found = {}
    for name, value in block.items() if isinstance(block, dict) else ():
        if not _FIELD.fullmatch(name):
            continue
        if isinstance(value, dict):
            value = numbers(value)
            if not value:
                continue
        elif number(value) is None:
            continue
        found[name] = value
    return found


def by_model(block: Any) -> dict:
    """Блок, где числа разложены по именам моделей."""
    items = block.items() if isinstance(block, dict) else ()
    return {name: counted for name, value in items if _MODEL.fullmatch(name) and (counted := numbers(value))}


def number(value: Any) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if isinstance(value, int) or math.isfinite(value) else None


def name(value: Any) -> str | None:
    """Служебное слово среды: уровень, версия, вид агента, ID."""
    return value if isinstance(value, str) and _NAME.fullmatch(value) else None


def model_name(value: Any) -> str | None:
    return value if isinstance(value, str) and _MODEL.fullmatch(value) else None


def block(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def moment(value: Any) -> float | None:
    """Время записи: секунды или строка ISO."""
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except (ValueError, OverflowError, OSError):
            return None
    return number(value)


def edges(values: list) -> list:
    """Первое и последнее показания."""
    return values if len(values) < 2 else [values[0], values[-1]]


def _parsed(line: bytes) -> dict | None:
    try:
        item = json.loads(line)
    except (ValueError, RecursionError):
        return None  # Последняя строка может быть ещё не дописана.
    return item if isinstance(item, dict) else None


def records(path: Path, *markers: bytes) -> Iterator[dict]:
    """Записи, в строке которых есть один из признаков. Остальное не разбирается."""
    with path.open("rb") as stream:
        for line in stream:
            if any(marker in line for marker in markers) and (item := _parsed(line)):
                yield item


class LastRecord:
    """Последняя подходящая запись растущего файла.

    Первый раз файл читается с конца до неё, дальше — только добавленное.
    """

    def __init__(self, marker: bytes, pick: Callable[[dict], Any]):
        self.marker, self.pick = marker, pick
        self._seen: dict[Path, tuple[int, Any]] = {}

    def read(self, path: Path) -> Any:
        """Найденное pick или None. Недоступный файл тоже даёт None."""
        try:
            size = path.stat().st_size
            offset, found = self._seen.get(path, (0, None))
            if size == offset:
                return found
            with path.open("rb") as stream:
                if path in self._seen and size > offset:
                    stream.seek(offset)
                    added = stream.read(size - offset)
                    complete = added.rfind(b"\n") + 1
                    found = self._last(added[:complete].splitlines()) or found
                    offset += complete
                else:
                    offset, found = self._from_end(stream, size)
        except OSError:
            return None
        self._seen[path] = offset, found
        return found

    def _last(self, lines: list[bytes]) -> Any:
        for line in reversed(lines):
            if self.marker in line and (item := _parsed(line)) and (found := self.pick(item)):
                return found
        return None

    def _from_end(self, stream, size: int) -> tuple[int, Any]:
        position, rest, end = size, b"", None
        while position:
            step = min(BLOCK, position)
            position -= step
            stream.seek(position)
            rest = stream.read(step) + rest
            if end is None:
                last = rest.rfind(b"\n")
                if last < 0:
                    continue  # Недописанная строка длиннее прочитанного.
                end, rest = position + last + 1, rest[:last + 1]
            lines = rest.splitlines(keepends=True)
            # Начало первой строки может лежать в предыдущем блоке.
            whole = lines[1:] if position else lines
            if found := self._last(whole):
                return end, found
            rest = lines[0] if position and lines else b""
        return end or 0, None
