"""Годится ли развёрнутое окружение для поручения.

Отличие от поставки само по себе работе не мешает: файлы прошлой версии
согласованы между собой, обновление ждёт в баннере. Мешают четыре вещи: файл
удалён, файл повреждён, скрипт не знает нужных команд, правила написаны для
выключенного автономного режима. Номер версии ни в одной проверке не участвует.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
import time

from backend import baseline, config, scaffold
from backend.agents import HARNESS_NAMES

# Команды диспетчера, которыми исполнитель доводит поручение до сдачи.
# Называешь исполнителю новую — допиши: иначе он получит отказ от старого скрипта.
EXECUTOR_COMMANDS = (
    "start", "status", "question", "resolve", "blocked", "prepare", "checked", "integrate",
    "delivered", "result", "gate",
)

LABELS = {"skills": "Навыки", "commands": "Команды", "hooks": "Хуки", "hook_registration": "Регистрация хуков",
          "rules": "Правила", "template": "Шаблон задачи", "vault": "Волт"}
_SCRIPTS = "Скрипты"
# Без этих частей исполнитель работает: их нехватка — забота баннера.
_OPTIONAL = {"logs", "epics", "vault", "template"}
_CHECKED = ("status_script", "create_script", "notify_script", "skills", "commands", "hooks", "rules")

APPLY = "Примените обновление в баннере на доске и повторите."
CHECK = "Проверьте баннеры на доске."
REPAIR = "Исправьте файл и повторите."


@dataclass
class Fitness:
    missing: list[str] = field(default_factory=list)
    unregistered: list[str] = field(default_factory=list)
    broken: list[str] = field(default_factory=list)
    other_mode: list[str] = field(default_factory=list)
    script: list[str] = field(default_factory=list)  # Чего не умеет скрипт, готовыми фразами.
    hints: list[str] = field(default_factory=list)
    waiting: dict[str, list[str]] = field(default_factory=dict)

    @property
    def blocked(self) -> bool:
        return bool(self.missing or self.unregistered or self.broken or self.other_mode or self.script)

    def _hint(self, text: str) -> None:
        if text not in self.hints:
            self.hints.append(text)


@lru_cache(maxsize=64)
def _damaged(text: str, python: bool) -> bool:
    if not text.strip():
        return True
    lines = text.splitlines()
    if any(line.startswith("<<<<<<< ") for line in lines) and any(line.startswith(">>>>>>> ") for line in lines):
        return True
    if python:
        try:
            ast.parse(text)
        except (SyntaxError, ValueError):
            return True
    return False


@lru_cache(maxsize=16)
def missing_commands(text: str) -> list[str]:
    """Каких команд диспетчера нет в тексте скрипта. Команды читаются из его же разбора аргументов."""
    absent = list(EXECUTOR_COMMANDS)
    for node in ast.walk(ast.parse(text)):
        if not (isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "add_argument" and node.args
                and getattr(node.args[0], "value", None) == "operation"):
            continue
        for option in node.keywords:
            if option.arg == "choices":
                known = {getattr(item, "value", None) for item in getattr(option.value, "elts", ())}
                # Аргумент operation есть и у прохода по очереди: нужен набор, который подходит лучше.
                absent = min(absent, [name for name in EXECUTOR_COMMANDS if name not in known], key=len)
    return absent


def _mode_lines(on: str, off: str) -> set[str]:
    """Строки, которые есть только при включённом режиме. Номера шагов в заголовках зависят и от другого."""
    return {line for line in set(on.splitlines()) - set(off.splitlines())
            if line.strip() and not line.startswith("#")}


def _written_for_other_mode(root: Path, cfg: dict, targets: dict) -> list[str]:
    """Элементы, развёрнутые при выключенном режиме, хотя сейчас он включён."""
    off = {part: {(name, path): text for name, path, text in scaffold.part_targets(root, part, scaffold.other_mode(cfg))}
           for part in ("rules", "skills", "commands")}
    found, rules_off = [], False
    for part in off:  # Правила первыми: по ним видно, чем считать скиллы прошлой версии.
        for name, path, on in targets.get(part, ()):
            without = off[part].get((name, path))
            current = scaffold._current_text(part, path)
            if current is None or without is None or baseline.same_text(on, without) or baseline.same_text(current, on):
                continue
            lines = _mode_lines(on, without)
            lacks = bool(lines) and lines.isdisjoint(current.splitlines())
            base = baseline.read(root, part, name, cfg)
            if part == "rules":
                other = lacks
                rules_off |= other
            else:
                # Прежняя версия скилла могла ещё не иметь части про режим,
                # поэтому одного её отсутствия мало.
                other = lacks and (rules_off or baseline.same_text(current, without)
                                   or baseline.same_text(base, without))
            if other:
                found.append(name)
    return found


def _registration_works(root: Path, name: str) -> bool:
    """Подключены ли все обработчики, которые в проекте есть. Записи могут быть от прошлой версии."""
    harness = next(key for key, file in scaffold.HOOK_REGISTRATION_FILE.items() if file == name)
    folder = root / name.split("/")[0] / "hooks"
    hooks = (scaffold._read_settings(root, harness) or {}).get("hooks") or {}
    entries = [entry for group in hooks.values() if isinstance(group, list) for entry in group]
    scripts = {spec["script"] for spec in scaffold.HOOK_REGISTRATIONS[harness]}
    return all(any(scaffold._is_ours(entry, script) for entry in entries)
               for script in scripts if (folder / script).is_file())


def review(tasks: Path, cfg: dict, *, started: bool = False, harness: str = "") -> Fitness:
    """Разобрать отличия от поставки: что останавливает поручение, а что ждёт в баннере.

    started — работа уже начата: смена режима её не останавливает.
    """
    root, result = tasks.parent, Fitness()
    selected = scaffold.harness_choice(cfg)
    issues = scaffold.environment_issues(tasks, cfg)
    parts = [part for part in _CHECKED if part == "status_script" or (selected is not None and (
        part != "commands" or selected["opencode"]))]
    targets = {part: scaffold.part_targets(root, part, cfg) for part in parts}

    in_banner = {(issue["part"], name) for issue in issues for name in issue["names"]}
    broken = set()
    for part, items in targets.items():
        for name, path, expected in items:
            if not path.is_file():
                continue
            text = scaffold._current_text(part, path)
            if baseline.same_text(text, expected):
                continue
            if text is None or _damaged(text, path.suffix == ".py"):
                broken.add((part, name))
                result.broken.append(name)
                result._hint(CHECK if (part, name) in in_banner else REPAIR)

    has_baseline = (baseline.store_dir(root, cfg) / baseline.BASELINE_DIR).is_dir()
    for issue in issues:
        part, state = issue["part"], issue["state"]
        names = [name for name in issue["names"] if (part, name) not in broken]
        if state == "extra" or part in {"logs", "epics"} or not names:
            continue
        waiting = result.waiting.setdefault(LABELS.get(part, _SCRIPTS), [])
        if state == "outdated":
            waiting += names
            continue
        if part in _OPTIONAL:
            waiting += names
            continue
        if selected is None and part != "status_script":
            continue
        if part == "hook_registration":
            for name in names:
                path = root / name
                if path.is_file() and scaffold.hooks_unreadable(path):
                    result.unregistered.append(name)
                    # Баннер не трогает файл, который не может прочитать.
                    result._hint(f"Исправьте JSON в {path} и повторите.")
                elif has_baseline and _registration_works(root, name):
                    waiting.append(name)
                else:
                    result.unregistered.append(name)
                    result._hint(CHECK)
            continue
        # Элемент, который Taskmark сюда не разворачивал, появился в новой поставке.
        addable = has_baseline and (state == "partial" or part in {"hooks", "notify_script"})
        for name in names:
            if addable and baseline.read(root, part, name, cfg) is None:
                waiting.append(name)
            else:
                result.missing.append(name)
                result._hint(CHECK)
    result.waiting = {label: list(dict.fromkeys(names)) for label, names in result.waiting.items() if names}

    for name, path, expected in targets["status_script"]:
        text = scaffold._read(path)
        if text is None or (("status_script", name) in broken) or baseline.same_text(text, expected):
            continue
        if absent := missing_commands(text):
            result.script.append(f"Скрипт {name} не знает команд: {', '.join(absent)}.")
        # Адрес этого исполнителя Taskmark передаёт через переменную, другого способа узнать его у скрипта нет.
        if harness == "claude" and "TASKMARK_EXECUTOR" not in text:
            result.script.append(f"Скрипт {name} не умеет работать с исполнителем {HARNESS_NAMES[harness]}.")
        if result.script:
            result._hint(APPLY if ("status_script", name) in in_banner else REPAIR)

    if selected is not None and not started and cfg.get("autonomy_enabled") is True:
        result.other_mode = _written_for_other_mode(root, cfg, targets)
        if result.other_mode:
            result._hint(APPLY)
    return result


_WAITING_SECONDS = 10
_waiting: dict[Path, tuple] = {}


def update_waiting(tasks: Path) -> dict[str, list[str]] | None:
    """Обновление, которое ждёт в баннере и работе не мешает: группа → имена.

    Панель спрашивает каждые несколько секунд, а полная сверка стоит долей
    секунды. Применение баннера и смена настроек видны сразу, по времени файлов.
    """
    def changed(path: Path) -> int:
        try:
            return path.stat().st_mtime_ns
        except OSError:
            return 0

    cfg = config.load_project_config(tasks)
    script = tasks / cfg.get("status_script", "set_status.py")
    key = tuple(map(changed, (config.project_config_path(tasks), baseline.store_dir(tasks.parent, cfg) / baseline.META_FILE,
                              script)))
    saved = _waiting.get(tasks)
    if saved and saved[0] == key and time.monotonic() - saved[1] < _WAITING_SECONDS:
        return saved[2]
    try:
        fitness = review(tasks, cfg)
        shown = None if fitness.blocked else fitness.waiting or None
    except (OSError, ValueError):
        shown = None  # Причину назовёт проверка перед запуском.
    _waiting[tasks] = (key, time.monotonic(), shown)
    return shown
