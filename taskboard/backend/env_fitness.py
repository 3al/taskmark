"""Годится ли развёрнутое окружение для поручения.

Отличие от поставки само по себе работе не мешает: файлы прошлой версии
согласованы между собой, обновление ждёт в баннере. Мешают четыре вещи: файл
удалён, файл повреждён, скрипт не знает нужных команд, правила написаны для
выключенного автономного режима. Номер версии ни в одной проверке не участвует.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field, replace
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
        return bool(self.groups() or self.script)

    def groups(self) -> dict[str, list[str]]:
        return {label: list(names) for label, names in (
            ("Не хватает", self.missing), ("Повреждены", self.broken),
            ("Регистрация хуков", self.unregistered),
            ("Написаны для выключенного автономного режима", self.other_mode)) if names}

    def reasons(self, groups: dict[str, list[str]]) -> list[str]:
        return [*(f"{label}: {', '.join(dict.fromkeys(names))}." for label, names in groups.items()),
                *self.script]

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


def _rules_without_autonomy(targets: list) -> list[str]:
    """При включении в управляемой секции остаются метки блока.

    Скилл без блока мог быть развёрнут до появления этого блока. Даже
    сохранённый слепок тогда совпадает с вариантом для выключенного режима.
    """
    found = []
    for name, path, expected in targets:
        if "<!-- autonomy -->" not in expected:
            continue
        current = scaffold._current_text("rules", path)
        blocks = re.findall(r"<!-- autonomy -->(.*?)<!-- /autonomy -->", current or "", re.S)
        if current and not any(block.strip() for block in blocks):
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


def _reviews(tasks: Path, cfg: dict, harnesses: list[str], started: bool = False) -> dict[str, Fitness]:
    """Разобрать отличия от поставки: что останавливает поручение, а что ждёт в баннере.

    started — работа уже начата: смена режима её не останавливает.
    """
    root, result = tasks.parent, Fitness()
    selected = scaffold.harness_choice(cfg)
    # Список развёрнутых правил сам читает их как UTF-8. Если чтение
    # не удалось, до обычного разбора повреждённых файлов мы не дойдём.
    try:
        issues = scaffold.environment_issues(tasks, cfg)
        parts = [part for part in _CHECKED if part == "status_script" or (selected is not None and (
            part != "commands" or selected["opencode"]))]
        targets = {part: scaffold.part_targets(root, part, cfg) for part in parts}

    except (OSError, ValueError):
        result.broken = [name for name in scaffold.rules_files(root, cfg)
                         if (root / name).is_file() and scaffold._read(root / name) is None]
        if not result.broken:
            raise
        result._hint(REPAIR)
        return dict.fromkeys(harnesses, result)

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
                result._hint("Примените обновление в баннере на доске." if state in ("missing", "partial") else CHECK)
    result.waiting = {label: list(dict.fromkeys(names)) for label, names in result.waiting.items() if names}

    # Дорогая сверка общая для обеих сред. Различаются только правила и
    # поддержка адреса исполнителя в скрипте.
    rules = (_rules_without_autonomy(targets["rules"])
             if selected is not None and not started and cfg.get("autonomy_enabled") is True else [])
    results = {}
    for harness in harnesses:
        item = replace(result, hints=list(result.hints), script=[])
        if rules:
            item.other_mode = [name for name in rules if not harness or name == scaffold.HARNESS_RULES_FILE[harness]]
            if item.other_mode:
                item._hint(APPLY)
        results[harness] = item

    for name, path, expected in targets["status_script"]:
        text = scaffold._read(path)
        if text is None or ("status_script", name) in broken or baseline.same_text(text, expected):
            continue
        absent = missing_commands(text)
        for harness, item in results.items():
            if absent:
                item.script.append(f"Скрипт {name} не знает команд: {', '.join(absent)}.")
            if harness == "claude" and "TASKMARK_EXECUTOR" not in text:
                item.script.append(f"Скрипт {name} не умеет работать с исполнителем {HARNESS_NAMES[harness]}.")
            if item.script:
                item._hint(APPLY if ("status_script", name) in in_banner else REPAIR)
    return results


def review(tasks: Path, cfg: dict, *, started: bool = False, harness: str = "") -> Fitness:
    return _reviews(tasks, cfg, [harness], started)[harness]


def _panel(tasks: Path, cfg: dict) -> dict:
    selected = scaffold.harness_choice(cfg)
    active = [h for h in ("codex", "claude") if selected is None or selected[h]]
    reviews = _reviews(tasks, cfg, active or [""])
    problems = []
    for harness, item in reviews.items():
        if item.blocked:
            problems.append({"harness": HARNESS_NAMES.get(harness),
                             "reasons": item.reasons(item.groups()), "hints": item.hints})
    if len(problems) == len(reviews):
        # Общие причины и подсказки обеих сред показываем один раз.
        combined = {"harness": None}
        for key in ("reasons", "hints"):
            combined[key] = list(dict.fromkeys(line for problem in problems for line in problem[key]))
        problems = [combined]
    return {"update_waiting": None if problems else next(iter(reviews.values())).waiting or None,
            "environment_problems": problems}


_WAITING_SECONDS = 10
_waiting: dict[Path, tuple] = {}


def update_waiting(tasks: Path) -> dict:
    """Предупреждения проекта для панели диспетчера.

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
        shown = _panel(tasks, cfg)
    except (OSError, ValueError):
        shown = {"update_waiting": None, "environment_problems": []}
    _waiting[tasks] = (key, time.monotonic(), shown)
    return shown
