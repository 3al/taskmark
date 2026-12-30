#!/usr/bin/env python3
"""
Скрипт смены статуса задачи: единая точка правки frontmatter и board.md.

Статус задачи хранится в двух местах — поле `status` в файле задачи и раздел
доски. Правка их по отдельности рано или поздно приводит к рассинхрону
(в файле одно, на доске другое). Этот скрипт меняет оба места за один вызов.

Команда запуска: `py` (Windows), `python` (окружения без лаунчера py — например
Python из Microsoft Store), `python3` (macOS/Linux).

Использование:
  py tasks/set_status.py TASK-004 development
  python tasks/set_status.py TASK-004 development   # то же без лаунчера py
  py tasks/set_status.py TASK-004 testing --agent "Claude Opus 5"
  py tasks/set_status.py TASK-004 completed --position end
  py tasks/set_status.py TASK-004 --position 2         # второй в своём разделе
  py tasks/set_status.py TASK-004 --after TASK-002     # сразу за TASK-002
  py tasks/set_status.py TASK-004 cancelled --reason "дублирует TASK-002"
  py tasks/set_status.py --list             # пайплайн статусов проекта (JSON)
  py tasks/set_status.py TASK-004 --targets # куда можно двинуть задачу (JSON)
  py tasks/set_status.py TASK-004 --debt    # чем задача должна этапам (JSON)
  py tasks/set_status.py run-check -- КОМАНДА АРГУМЕНТЫ

Полный прогон перед сдачей. Скрипт помнит, на каком коде он прошёл, и на том же
коде тесты повторно не запускает:

  py tasks/set_status.py run-check --task TASK-004 -- КОМАНДА АРГУМЕНТЫ

Номер задачи в справочных режимах можно давать и значением флага
(`--targets TASK-004`) — обе формы работают.

Комментарий тоже пишет скрипт: время он берёт из системы (выставить его
задним числом «на глаз» нельзя), строку ставит в конец секции, а снесённый
заголовок «Комментарии» возвращает на его место в шаблоне:

  py tasks/set_status.py TASK-004 --note "корень бага в _apply_role_ui()" --agent "Claude Opus 5"
  py tasks/set_status.py TASK-004 testing --note "готово к проверке" --agent "Claude Opus 5"

Почему задача стоит (блокировки и пауза) — те же два конца, что у статуса,
поэтому правятся тоже одним вызовом:

  py tasks/set_status.py TASK-014 --block TASK-013     # TASK-014 ждёт TASK-013
  py tasks/set_status.py TASK-014 --unblock TASK-013   # снять одну блокировку
  py tasks/set_status.py TASK-014 --unblock            # снять все
  py tasks/set_status.py TASK-014 --pause "ждём ответ контрагента"
  py tasks/set_status.py TASK-014 --resume
  py tasks/set_status.py --stalled                     # что стоит и почему (JSON)

Параметры:
  task_id                 Идентификатор задачи (TASK-NNN)
  status                  Новый статус из пайплайна проекта (см. --list)
  --agent TEXT            Кто меняет статус: попадёт в хвост строки доски.
                          Без него сохраняется прежний исполнитель, дата обновляется.
                          При --note — своя модель, обязательна
  --note ТЕКСТ            Комментарий: время системное, строка — в конец секции
  --position start|end    Куда вставить в целевом разделе (по умолчанию start)
  --position N | --after TASK-NNN
                          Без статуса: переставить внутри раздела — на место N
                          (нумерация --queue) или сразу за названной задачей
  --block TASK-NNN        Задача ждёт другую (правит blocked_by и blocks у обеих)
  --unblock [TASK-NNN]    Снять блокировку; без значения — все
  --pause ПРИЧИНА         Пауза с причиной; статус задачи при этом не меняется
  --resume                Снять паузу
  --reason ПРИЧИНА        Причина съезда с маршрута (отмены) — без неё не переведёт
  --stalled               Срез простоя: что стоит и почему (JSON)
  --tasks-dir PATH        Папка задач (по умолчанию — папка этого скрипта)
"""

import argparse
import json
import os
import shlex
import re
import sys
from datetime import date, datetime, timedelta
from calendar import monthrange
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

PLACEHOLDER = "_(нет)_"


def _utf8_console() -> None:
    """UTF-8 в консоли Windows. Только для запуска как скрипт: при импорте
    подмена потоков ломает stdio вызывающего процесса (например, тестов)."""
    if sys.platform != "win32":
        return
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass

# Контракт с инструментом: что умеет эта копия скрипта. Развёрнутая копия
# живёт в проекте пользователя и обновляется отдельно, кнопкой, — значит
# конфиг может опережать её. Без маркера расхождение молчаливо: настройка
# объявлена, скрипт про неё не знает, а человек уверен, что она работает.
# Имена, а не номер версии, — как CAPABILITIES в backend/app.py: набор
# расширяется, не заводя таблицы соответствия версий возможностям.
SCRIPT_CAPABILITIES = {"stall", "task_types", "task_sizes", "task_assignee",
                       "requires", "comments", "epics", "task_due", "handoff"}

# Дефолты дублируют backend/config.py: скрипт автономен и работает
# без запущенного сервера, в том числе в проектах без установленного taskboard
DEFAULTS = {
    "board_file": "board.md",
    "queue_section": "Queue",
    "queued_status": "queued",
    "pipeline": ["backlog", "queued", "development", "review", "testing", "completed"],
    "actions": {"create": "backlog", "start": "development",
                # Необязательные роли: дефолт называет статус библиотеки,
                # а маршрут без него роль просто теряет (`actions_of`)
                "review": "review", "release_draft": "release_notes",
                "release_lock": "to_release"},
    "integration_branch": "dev",
}

# Каталог статусов — дубль backend/statuses.py (см. выше про автономность).
# Библиотека дефолтов, а не ограничение: свой ключ описывают в конфиге проекта
CATALOG = {
    "backlog": {"label": "Backlog", "section": "Backlog"},
    "todo": {"label": "To Do", "section": "To Do"},
    "queued": {"label": "Queue", "section": "Queue"},
    # reentry: сюда возвращают с проверки, но новую работу берут не отсюда
    "to_fix": {"label": "To Fix", "section": "To Fix", "reentry": True},
    "development": {"label": "Development", "section": "Development"},
    # Ту же рекомендацию несёт `testing`: в простом маршруте проверка автором
    # и есть тестирование. Там, где этапы разведены, совет остаётся здесь —
    # у первого по маршруту (см. `_thin_recommendations`)
    "local_testing": {"label": "Local Testing", "section": "Local Testing",
                      "recommends": [{"id": "verified", "check": "confirm",
                                      "ask": "проверку подтвердил человек"}]},
    "review": {"label": "Review", "section": "Review"},
    "to_testing": {"label": "To Testing", "section": "To Testing"},
    # recommends — что этап просит на выходе, пока проект не объявил этого
    # требованием: печатается напоминанием, ничего не запрещая. В рекомендации
    # попадает только то, что уже стреляло на практике (TASK-101), а не всё,
    # что легко проверить
    "testing": {"label": "Testing", "section": "Testing",
                "recommends": [{"id": "verified", "check": "confirm",
                                "ask": "проверку подтвердил человек"}]},
    "ready_for_release": {"label": "Ready for Release", "section": "Ready for Release"},
    "release_notes": {"label": "Release Notes", "section": "Release Notes",
                      # section_present, а не filled: пустая секция — принятое
                      # решение «пользователю сказать нечего», и требовать текст
                      # значило бы ломать это решение
                      # except_types: у обсуждения и ревью релизного хвоста нет
                      # вовсе — они закрываются коротким путём, и без исключения
                      # их закрытие упирается в оба требования сразу
                      "recommends": [{"id": "release_text", "check": "section_present",
                                      "name": "Изменение для пользователя",
                                      "ask": "тексты релиза написаны",
                                      "except_types": ["discussion", "review"]},
                                     {"id": "release_ok", "check": "confirm",
                                      "ask": "тексты релиза утверждены человеком",
                                      "except_types": ["discussion", "review"]}]},
    "to_release": {"label": "To Release", "section": "To Release"},
    "ready_to_deploy": {"label": "Ready to Deploy", "section": "Ready to Deploy"},
    "completed": {"label": "Completed", "section": "Completed"},
    "done": {"label": "Done", "section": "Done"},
    "cancelled": {"label": "Cancelled", "section": "Cancelled", "offramp": True},
}


# Типы задач — дубль backend/config.py (см. выше про автономность). В отличие
# от статусов это **не** библиотека дефолтов, а закрытый список: тип отвечает
# на вопрос «что это за работа», и ответ не зависит от жизненного цикла проекта.
# letter — буква кружка на превью доски, буквы не повторяются
# section — заголовок рубрики бэклога, куда create_task.py кладёт новую задачу
# commits: False — у работы этого типа коммитов не бывает, и пустая «История
# коммитов» у неё норма, а не долг (см. finish_reminders)
# skip_roles — **роли** этапов, которые этому виду работы не нужны: у обсуждения
# и код-ревью нет ни ревью (они сами им и являются), ни выпуска — выпускать по
# ним нечего. Роль, а не имя статуса: маршрут настраивается per-project, и
# зашитое имя неверно для половины пользователей (TASK-272). Пропуск задаёт
# маршрут этого вида работы целиком — ожидаемый следующий шаг (`--targets`),
# скилл момента и статус конца работы (`skips_release`); достижимость статусов
# остаётся прежней
SKIP_ROLES = ("review", "release")

TASK_TYPES = {
    "feature":    {"label": "Новый функционал", "section": "Новый функционал",
                   "letter": "Н", "color": "sky"},
    "bug":        {"label": "Баг",              "section": "Баги",
                   "letter": "Б", "color": "rose"},
    "refactor":   {"label": "Рефакторинг",      "section": "Рефакторинг",
                   "letter": "Р", "color": "violet"},
    "cleanup":    {"label": "Уборка",           "section": "Уборка",
                   "letter": "У", "color": "emerald"},
    "discussion": {"label": "Обсуждение",       "section": "Обсуждения",
                   "letter": "О", "color": "amber", "commits": False,
                   "skip_roles": SKIP_ROLES},
    "design":     {"label": "Дизайн",           "section": "Дизайн",
                   "letter": "Д", "color": "fuchsia"},
    "review":     {"label": "Код-ревью",        "section": "Код-ревью",
                   "letter": "К", "color": "lime", "commits": False,
                   "skip_roles": SKIP_ROLES},
}


# Размер задачи — дубль backend/config.py. Оценка объёма работы, а не её вид:
# тип отвечает «что это за работа», размер — «браться ли за неё сейчас».
# Ключи прописные: в файле задачи это аббревиатура (`size: L`), строчная буква
# читалась бы как опечатка; разбор регистронезависим — файл правят руками.
# Порядок словаря — порядок возрастания объёма.
TASK_SIZES = {
    "S":  {"label": "S",  "hint": "мелкая правка, один заход"},
    "M":  {"label": "M",  "hint": "обычная задача на сессию"},
    "L":  {"label": "L",  "hint": "несколько сессий, лучше с планом"},
    "XL": {"label": "XL", "hint": "стоит разбить на задачи"},
}


def _titleize(key: str) -> str:
    return " ".join(part.capitalize() for part in key.split("_") if part)


def _thin_recommendations(statuses: list[dict]) -> None:
    """Оставить рекомендацию одного смысла только у самого раннего этапа.

    Каталог привязывает совет к **имени** статуса, а имя в разных маршрутах
    значит разное: там, где локальная проверка и стенд разведены по разным
    этапам, «проверку подтвердил человек» относится к первому из них — на
    втором человек подтвердил её этапом раньше.

    Роль принадлежит месту в маршруте, а не ключу, поэтому совет достаётся
    первому этапу, который его несёт. Это та же половина правила, что уже
    работает у требований: одно требование не должно звучать дважды.

    Повтором считается **та же рекомендация**, а не тот же предикат: `confirm`
    носят и подтверждение проверки, и утверждение текстов релиза — это разные
    события, и схлопывать их по типу проверки нельзя.
    """
    seen: set[tuple[str, str]] = set()
    for meta in statuses:
        recommends = meta.get("recommends")
        if not recommends:
            continue
        kept = []
        for req in recommends:
            same = (str(req.get("id", "")).strip().lower(),
                    str(req.get("check", "")).strip().lower())
            if same in seen:
                continue
            seen.add(same)
            kept.append(req)
        meta["recommends"] = kept


def pipeline_of(cfg: dict) -> list[dict]:
    """Статусы проекта по порядку: [{key, label, section, offramp}].

    Порядок задаёт список из конфига. Поддержаны конфиги, написанные до
    пайплайнов: старый ключ statuses (список) и queue_section/queued_status.
    """
    keys = cfg.get("pipeline")
    if not keys:
        legacy = cfg.get("statuses")
        keys = legacy if isinstance(legacy, list) else None
    keys = list(keys) if keys else list(DEFAULTS["pipeline"])

    queued = cfg.get("queued_status")
    if queued and queued not in keys:
        keys = [queued if k == "queued" else k for k in keys]

    raw = cfg.get("statuses")
    overrides = dict(raw) if isinstance(raw, dict) else {}
    if cfg.get("queue_section"):
        meta = dict(overrides.get(queued or "queued") or {})
        meta.setdefault("section", cfg["queue_section"])
        overrides[queued or "queued"] = meta

    out = []
    for key in dict.fromkeys(k for k in keys if k):
        meta = dict(CATALOG.get(key) or {})
        meta.update(overrides.get(key) or {})
        meta.setdefault("label", _titleize(key))
        meta.setdefault("section", _titleize(key))
        meta["key"] = key
        out.append(meta)

    _thin_recommendations(out)

    # Этапы, спрашивающие исполнителя: полный набор галочек из настроек.
    # Поставка не включает их нигде — зеркало backend/statuses.py
    chosen = cfg.get("assignee_statuses")
    if isinstance(chosen, (list, tuple, set)):
        allowed = {str(k) for k in chosen}
        for meta in out:
            meta["assignee"] = meta["key"] in allowed
    else:
        for meta in out:
            meta["assignee"] = bool(meta.get("assignee"))
    return out


# Необязательные роли: этап, которого у проекта может не быть вовсе. В отличие
# от обязательных их не подменяют соседним статусом — отсутствие роли и значит
# «такого этапа здесь нет»
OPTIONAL_ACTIONS = ("review", "release_draft", "release_lock")


def actions_of(cfg: dict, pipeline: list[dict]) -> dict:
    """Цели действий скиллов: создать, взять из очереди, начать, вернуть."""
    keys = [s["key"] for s in pipeline]
    actions = dict(DEFAULTS["actions"])
    actions.update({k: v for k, v in (cfg.get("actions") or {}).items() if v})

    # Дефолт роли называет статус библиотеки, а маршрут проекта его может не
    # содержать: такая роль не «сломана», её просто нет
    for name in OPTIONAL_ACTIONS:
        if actions.get(name) not in keys:
            actions.pop(name, None)

    if actions.get("create") not in keys:
        actions["create"] = keys[0] if keys else None
    if actions.get("start") not in keys:
        actions["start"] = next((k for k in keys if k != actions.get("create")), None)
    if actions.get("return") not in keys:
        actions["return"] = actions.get("start")
    if actions.get("pick") not in keys:
        # Очередь — это то, откуда берут работу: ближайший статус слева от начала
        # работы. Возвратные (to_fix) пропускаем — новую работу берут не из них
        i = keys.index(actions["start"]) if actions.get("start") in keys else 0
        actions["pick"] = next(
            (s["key"] for s in reversed(pipeline[:i])
             if not s.get("reentry") and not s.get("offramp")),
            actions.get("create"))
    return actions


def release_zone(cfg: dict, pipeline: list[dict]) -> list[str]:
    """Статусы, существующие ради выпуска версий: пул готового и всё за ним.

    Границу задаёт роль, а не имя: `release_draft` (подготовка текстов) и
    `release_lock` (утверждённый состав). Пул готового своей роли не несёт, но
    работой автора тоже не является — он стоит ровно перед подготовкой текстов,
    и та же граница уже отделяет конец работы (`work_done_status`).

    Ролей выпуска проект не объявил — зоны нет: пропускать статус по имени
    значит гадать, а маршрут у каждого свой. Терминал в зону не входит — где-то
    задачу всё равно надо закрыть.
    """
    keys = [s["key"] for s in pipeline if not s.get("offramp")]
    actions = actions_of(cfg, pipeline)
    marks = [keys.index(actions[name]) for name in ("release_draft", "release_lock")
             if actions.get(name) in keys]
    if not marks:
        return []
    return keys[max(min(marks) - 1, 0):len(keys) - 1]


def skip_roles_of(task_type: str) -> tuple:
    """Роли этапов, которые этому виду работы не нужны, — из каталога типов."""
    return tuple(TASK_TYPES.get((task_type or "").strip().lower(), {})
                 .get("skip_roles") or ())


def skips_release(task_type: str) -> bool:
    """Бывает ли у этого вида работы выпуск.

    Не бывает — значит маршрут задачи **короче объявленного**: из проверки она
    идёт сразу в терминальный статус, сколько бы этапов проект между ними ни
    поставил. На этот вопрос опираются и рекомендация следующего шага, и карта
    моментов, и граница конца работы: разойдясь, они запирали задачу — шаг,
    который предлагали, выполнить было нельзя (TASK-292).

    Признак берётся из каталога, а не перечнем имён типов здесь: новый вид
    работы без выпуска (отчёт) получает короткий маршрут записью в поставке.
    Тип не назван или чужой — считаем, что выпуск бывает: молчать по недостатку
    данных нельзя, а лишний отказ виден и правится.
    """
    return "release" in skip_roles_of(task_type)


def skipped_for_type(cfg: dict, pipeline: list[dict], task_type: str) -> set[str]:
    """Статусы, которые этому виду работы не нужны, — по ролям его каталога."""
    skip: set[str] = set()
    if "review" in skip_roles_of(task_type):
        target = actions_of(cfg, pipeline).get("review")
        if target:
            skip.add(target)
    if skips_release(task_type):
        skip.update(release_zone(cfg, pipeline))
    return skip


def directions(pipeline: list[dict], status: str, task_type: str = "",
               cfg: dict | None = None) -> dict:
    """Куда можно двинуть задачу: вперёд, назад и ожидаемый следующий шаг.

    Запретов нет — пайплайн описывает маршрут, а не забор: прыжок вперёд
    (простая задача, ночной хотфикс) законен. Ожидаемым считается ближайший
    следующий статус; съезды (cancelled) доступны всегда, но не ожидаемы.

    Тип задачи сужает **только** ожидаемый шаг: у обсуждения и код-ревью нет ни
    ревью, ни выпуска, и вести их туда рекомендацией значит звать в работу,
    которой не будет. Достижимость статусов тип не трогает — там, где человек
    решит иначе, забором стоять нечему.
    """
    keys = [s["key"] for s in pipeline]
    if status not in keys:
        return {"forward": [], "backward": [], "next": None}
    idx = keys.index(status)

    if pipeline[idx].get("offramp"):
        # Из съезда возвращаются в любой статус маршрута
        return {"forward": [], "backward": [k for k in keys if k != status], "next": None}

    later = keys[idx + 1:]
    offramps = [s["key"] for s in pipeline
                if s.get("offramp") and s["key"] != status and s["key"] not in later]
    ahead = [s["key"] for s in pipeline[idx + 1:] if not s.get("offramp")]
    skip = skipped_for_type(cfg or {}, pipeline, task_type)
    # Пропуск сдвигает рекомендацию вперёд, но не отменяет её: пустой `next`
    # читается как конец маршрута (is_terminal), а вид работы его не задаёт
    wanted = [k for k in ahead if k not in skip] or ahead
    return {"forward": later + offramps, "backward": keys[:idx],
            "next": wanted[0] if wanted else None}


def _read_json(path: Path) -> dict:
    """Прочитать json, при любой ошибке — пустой словарь."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _stored_project_config(tasks_dir: Path) -> dict:
    project = _read_json(tasks_dir.parent / "taskboard" / "config.json")
    project.update(_read_json(tasks_dir / ".taskboard.json"))
    return project


def load_config(tasks_dir: Path) -> dict:
    """Дефолты → глобальный конфиг → per-project переопределения.

    Конфиг проекта живёт в tasks/.taskboard.json; прежнее расположение
    (<корень>/taskboard/config.json) читаем ради совместимости.
    """
    cfg = dict(DEFAULTS)
    cfg.update(_read_json(Path.home() / ".taskboard" / "config.json"))
    cfg.update(_stored_project_config(tasks_dir))
    return cfg


def section_for_status(cfg: dict, status: str) -> str | None:
    """Заголовок раздела доски для статуса (или None, если он вне пайплайна)."""
    for meta in pipeline_of(cfg):
        if meta["key"] == status:
            return meta["section"]
    return None


def find_task_file(tasks_dir: Path, task_id: str) -> Path | None:
    for path in sorted(tasks_dir.glob(f"{task_id}*.md")):
        if re.match(rf"^{re.escape(task_id)}\b.*\.md$", path.name):
            return path
    return None


def _set_frontmatter_status(path: Path, status: str) -> bool:
    """Обновить поле status во frontmatter задачи."""
    content = path.read_text(encoding="utf-8")
    if not content.startswith("---"):
        return False
    end = content.find("\n---", 3)
    if end < 0:
        return False

    header = content[:end]
    if re.search(r"^status:.*$", header, flags=re.MULTILINE):
        header = re.sub(r"^status:.*$", f"status: {status}", header, flags=re.MULTILINE)
    else:
        header += f"\nstatus: {status}"
    path.write_text(header + content[end:], encoding="utf-8")
    return True


def _entry_index(lines: list[str], task_id: str) -> int | None:
    pattern = re.compile(rf"^\s*-\s*(?:~~)?\s*{re.escape(task_id)}\s*·")
    for i, line in enumerate(lines):
        if pattern.match(line):
            return i
    return None


# Забор блока кода: ``` или ~~~ с отступом не больше трёх пробелов (дальше
# markdown считает строку частью списка или кодом-по-отступу)
_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


def _in_fence(lines: list[str]) -> list[bool]:
    """Для каждой строки: лежит ли она внутри блока кода.

    Описания задач сплошь и рядом показывают куски `board.md` и других файлов
    задач, а там строки начинаются с `##`. Без маски такая строка обрывает
    секцию на середине — текст приезжает обрезанным, и заметить это трудно.
    Незакрытый забор маскирует всё до конца файла, как и трактует его markdown.
    """
    mask: list[bool] = []
    fence = False
    for line in lines:
        if _FENCE_RE.match(line):
            fence = not fence
            mask.append(True)          # сама строка забора — тоже не заголовок
            continue
        mask.append(fence)
    return mask


def _section_bounds(lines: list[str], name: str) -> tuple[int, int] | None:
    """Границы раздела ## name: (индекс заголовка, индекс следующего ## или конец)."""
    start = None
    fenced = _in_fence(lines)
    for i, line in enumerate(lines):
        if fenced[i]:
            continue
        m = re.match(r"^##\s+(.*)$", line)
        if not m:
            continue
        if start is None and m.group(1).strip().lower() == name.strip().lower():
            start = i
        elif start is not None:
            return start, i
    return (start, len(lines)) if start is not None else None


# Строка задачи на доске: - TASK-NNN · [Заголовок](файл.md) · агент · дата.
# Заголовок ленивый: человек ставит в него скобки («[BE] Счетчик»), и конец
# ссылки — первое `](`, а не первая `]`
_ENTRY_RE = re.compile(
    r"^\s*-\s*(?:~~)?\s*(?P<id>TASK-\d+)\s*·\s*"
    r"\[(?P<title>.+?)\]\((?P<file>[^)]+)\)(?P<tail>.*)$")


def _retail(entry: str, agent: str | None, date: str) -> str:
    """Заменить хвост записи на «· агент · дата», сохранив прежнего агента."""
    m = re.match(r"^(\s*-\s*(?:~~)?\s*TASK-\d+\s*·\s*\[.+?\]\([^)]*\))(.*)$", entry)
    if not m:
        return entry
    head, tail = m.group(1), m.group(2).strip()

    if agent is None:
        # Прежний исполнитель: первый сегмент хвоста, если он не выглядит датой
        parts = [p.strip() for p in tail.split("·") if p.strip()]
        agent = next((p for p in parts if not re.match(r"^\d{4}-\d{2}-\d{2}$", p)), None)
    if not agent:
        return head
    return f"{head} · {agent} · {date}"


def _drop_placeholder(lines: list[str], start: int, end: int) -> None:
    """Убрать заглушку пустого раздела (in-place)."""
    for i in range(start + 1, min(end, len(lines))):
        if lines[i].strip() == PLACEHOLDER:
            lines.pop(i)
            return


def _blocks(lines: list[str], start: int, end: int) -> list[tuple[int, int]]:
    """Блоки раздела, каждый из которых держит свою заглушку.

    Подразделы ### — самостоятельные блоки: пустеют они поодиночке, и заглушка
    у каждого своя. Раздел без подразделов — один блок.
    """
    subs = [i for i in range(start + 1, min(end, len(lines)))
            if lines[i].startswith("### ")]
    if not subs:
        return [(start, end)]
    return [(at, subs[k + 1] if k + 1 < len(subs) else end)
            for k, at in enumerate(subs)]


def _add_placeholder_if_empty(lines: list[str], name: str) -> None:
    """Вернуть заглушку в опустевшие блоки раздела.

    Блоки обходим с конца: вставка сдвигает границы только тех, что ниже.
    """
    bounds = _section_bounds(lines, name)
    if not bounds:
        return
    start, end = bounds
    for b_start, b_end in reversed(_blocks(lines, start, end)):
        body = lines[b_start + 1:b_end]
        if any(re.match(r"^\s*-\s*(?:~~)?\s*TASK-\d+\s*·", ln) for ln in body):
            continue
        if any(ln.strip() == PLACEHOLDER for ln in body):
            continue
        lines.insert(b_start + 1, "")
        lines.insert(b_start + 2, PLACEHOLDER)


def _tidy_section(lines: list[str], name: str) -> None:
    """Причесать раздел: без двойных пустых строк, с отбивкой перед следующим ##.

    Записи переезжают между разделами, оставляя за собой то лишние пустые
    строки, то слипшийся с записью заголовок — доска должна оставаться читаемой.
    """
    bounds = _section_bounds(lines, name)
    if not bounds:
        return
    start, end = bounds
    body = lines[start + 1:end]

    tidy: list[str] = []
    for line in body:
        if not line.strip() and tidy and not tidy[-1].strip():
            continue  # схлопнуть подряд идущие пустые
        tidy.append(line)
    while tidy and not tidy[-1].strip():
        tidy.pop()
    if tidy and tidy[0].strip():
        tidy.insert(0, "")
    # Отбивка перед следующим разделом (в конце файла не нужна)
    if end < len(lines):
        tidy.append("")

    lines[start + 1:end] = tidy


def set_status(tasks_dir: Path, task_id: str, status: str,
               agent: str | None = None, position: str = "start",
               force: bool = False, reason: str | None = None,
               via: str | None = None, manual: str | None = None) -> dict:
    """
    Перевести задачу в новый статус: frontmatter + раздел board.md.

    Возвращает {"ok": True, "section": ...} либо {"ok": False, "error": ...}.
    Операция идемпотентна: повторный вызов с тем же статусом ничего не ломает.

    force — взять в работу стоящую задачу: блокировка ровно от этого и
    защищает, поэтому без явного признака такой перевод не выполняется.

    reason — причина съезда с маршрута (отмены). Обязательна: из отмены не
    возвращаются, и «почему» должно остаться в файле.

    via / manual — источник перехода: `via` называет скилл, который его делает,
    `manual` — причину ручного хода. На запись влияет только `manual`: он меняет
    подпись строки перевода и добавляет причину в «Комментарии». Требует ли
    момент назвать источник — решает вызывающий (`transition_gate`): доска
    двигает задачи всегда, и правило это про агентский путь, а не про данные.
    """
    tasks_dir = Path(tasks_dir)
    cfg = load_config(tasks_dir)

    pipeline = pipeline_of(cfg)
    known = [s["key"] for s in pipeline]
    if status not in known:
        return {"ok": False,
                "error": f"Статус {status} не входит в пайплайн проекта. "
                         f"Допустимо: {', '.join(known)}"}

    meta_status = next((s for s in pipeline if s["key"] == status), {})
    reason = _one_line(reason)
    if meta_status.get("offramp") and not reason:
        return {"ok": False,
                "error": f"Нужна причина: перевод в «{meta_status.get('label', status)}» "
                         f"без неё не выполняется — добавьте --reason \"…\""}

    # Стоящую задачу берут в работу — единственный аномальный переход: ждать
    # внутри ревью или тестирования законно, назад по маршруту тем более, а в
    # терминальном простой снимется сам. Зеркало backend/stall.py
    task_path = find_task_file(tasks_dir, task_id)
    actions = actions_of(cfg, pipeline)
    stale_warning = ""
    if task_path is not None and status in (actions.get("start"),
                                            actions.get("return")):
        state = effective_stall(tasks_dir, _read_meta(task_path), pipeline)
        # Показываем, почему записанная связь больше не удерживает задачу.
        if state["stale"]:
            stale_warning = f"зависимость сейчас не удерживает: {state['stale_reason']}"
        if state["stalled"] and not force:
            parts = []
            if state["active_blockers"]:
                parts.append(f"ждёт {', '.join(state['active_blockers'])}")
            if state["paused"]:
                parts.append(f"на паузе: {state['paused']}")
            return {"ok": False,
                    "error": f"{task_id} {' и '.join(parts)}. "
                             f"Всё равно взять в работу — повторите с --force"}

    section = section_for_status(cfg, status)
    if not section:
        return {"ok": False, "error": f"Не удалось определить раздел для статуса {status}"}

    task_file = find_task_file(tasks_dir, task_id)
    if task_file is None:
        return {"ok": False, "error": f"Файл задачи не найден: {task_id}"}

    board_path = tasks_dir / cfg.get("board_file", "board.md")
    if not board_path.is_file():
        return {"ok": False, "error": f"Файл доски не найден: {board_path}"}

    # Гейт требований этапа. Стоит только здесь, на агентском пути: доска
    # пропускает всегда, и это осознанно — у человека есть контекст, которого
    # у агента нет. Пересечение считаем от статуса из файла: раздел доски мог
    # разъехаться с ним, а источник правды — файл
    from_status = current_status(tasks_dir, task_id) or ""
    via, manual = _one_line(via), _one_line(manual)
    owner = task_moment_skill(cfg, pipeline, task_file, from_status, status)

    pending = unmet(move_requirements(cfg, pipeline, from_status, status), task_file)
    blocked = [r for r in pending if r.get("mandatory")]
    if blocked:
        return {"ok": False,
                "error": gate_message(task_id, pipeline, from_status, status, blocked)}

    # Гейт входа: этап, спрашивающий исполнителя, спрашивает его сейчас, а не на
    # выходе — всё время, пока задача там стоит, должно быть видно, кто ею занят.
    # Имя знает только человек, поэтому агент обязан спросить: у доски свой путь
    # (перенос проходит, а незаполненный исполнитель становится долгом)
    if unmet(entry_requirements(pipeline, status), task_file):
        return {"ok": False,
                "error": f"Этап «{_label_of(pipeline, status)}» спрашивает "
                         f"исполнителя: кто займётся задачей? Назовите его — "
                         f"--assignee \"Имя\" (известные имена: --assignees)"}

    lines = board_path.read_text(encoding="utf-8").splitlines()
    src_idx = _entry_index(lines, task_id)
    if src_idx is None:
        return {"ok": False, "error": f"{task_id} не найден на доске — добавьте запись вручную"}

    if _section_bounds(lines, section) is None:
        return {"ok": False, "error": f"Раздел «{section}» отсутствует в {board_path.name}"}

    # Из какого раздела забираем — чтобы вернуть в него заглушку
    from_section = None
    for i in range(src_idx, -1, -1):
        m = re.match(r"^##\s+(.*)$", lines[i])
        if m:
            from_section = m.group(1).strip()
            break

    date = datetime.now().strftime("%Y-%m-%d")
    entry = _retail(lines.pop(src_idx), agent, date)

    start, end = _section_bounds(lines, section) or (0, 0)
    _drop_placeholder(lines, start, end)
    start, end = _section_bounds(lines, section) or (0, 0)

    task_lines = [
        i for i in range(start + 1, end)
        if re.match(r"^\s*-\s*(?:~~)?\s*TASK-\d+\s*·", lines[i])
    ]
    if position == "end" and task_lines:
        insert_at = task_lines[-1] + 1
    elif task_lines:
        insert_at = task_lines[0]
    else:
        # Пустой раздел: сразу после заголовка, отделив одной пустой строкой
        insert_at = start + 1
        if insert_at < len(lines) and not lines[insert_at].strip():
            insert_at += 1
        else:
            lines.insert(insert_at, "")
            insert_at += 1
    lines.insert(insert_at, entry)

    if from_section and from_section.lower() != section.lower():
        _add_placeholder_if_empty(lines, from_section)

    _tidy_section(lines, section)
    if from_section:
        _tidy_section(lines, from_section)

    # Диспетчер может закрыть поручение, увидев новый статус карточки.
    transition_agent = _one_line(agent)
    transition_run = _note_run(tasks_dir, task_id) if from_status != status else None
    if transition_agent and from_status != status:
        transition_agent = f"{transition_agent}, {_agent_note_labels(tasks_dir, transition_run)}"

    board_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    if not _set_frontmatter_status(task_file, status):
        return {"ok": False,
                "error": f"Доска обновлена, но во {task_file.name} нет frontmatter — "
                         f"проставьте status: {status} вручную"}

    # Структуру файла снимаем до собственных записей: строка перевода вернёт
    # снесённый заголовок секции на место, и посчитанные после неё
    # предупреждения молчали бы о том, что заголовок вообще сносили
    structure = check_task_file(task_file)

    # Прыжок вперёд законен, но пропущенные шаги стоит видеть в логе
    keys = [s["key"] for s in pipeline]
    prev = next((s["key"] for s in pipeline
                 if from_section and s["section"].lower() == from_section.lower()), None)
    skipped: list[str] = []
    if prev in keys and status in keys and keys.index(status) > keys.index(prev) + 1:
        # Съезды и возвратные статусы не «пропускаются»: маршрут через них не идёт
        between = pipeline[keys.index(prev) + 1:keys.index(status)]
        skipped = [s["key"] for s in between
                   if not s.get("offramp") and not s.get("reentry")]

    if reason:
        _set_fields(task_file, {"cancel_reason": reason})

    # Доехали до конца маршрута — «ждёт» про закрытую задачу больше не правда
    cleared = clear_stall(tasks_dir, task_id, agent) if is_terminal(pipeline, status) else None

    # След перевода — первым: дальше в ту же секцию может лечь строка о снятом
    # подтверждении, и она объясняет уже случившийся переход. Подпись начинает
    # источник, а в скобках уточняются модель и метки агента.
    add_transition(tasks_dir, task_id, _label_of(pipeline, from_status),
                   _label_of(pipeline, status), transition_agent, manual=bool(manual), link=transition_run)

    # Причина ручного хода — отдельной строкой: подпись говорит, что переход
    # прошёл мимо скилла, а «почему» знает только тот, кто так решил
    if manual and owner:
        note_event(tasks_dir, task_id,
                   MANUAL_TEXT.format(skill=owner, reason=manual), agent, automatic=False)

    # Возврат назад: этапы правее цели задача пройдёт заново, и подтверждения
    # прошлой итерации к новой не относятся
    keys_all = [s["key"] for s in pipeline]
    unconfirmed: list[str] = []
    if (from_status in keys_all and status in keys_all
            and keys_all.index(status) < keys_all.index(from_status)):
        unconfirmed = reset_confirmations(task_file, cfg, pipeline, status)
        if unconfirmed:
            # Строкой в комментарии, а не только в консоль: снятие объясняет, почему
            # то же самое подтверждали дважды. Без него история показывает два
            # подтверждения подряд без причины между ними.
            # Имя — своё, если передано; иначе событие подписывает сам скрипт:
            # сброс сделал он, а выдумывать за агента модель нельзя
            # Формулировки, а не идентификаторы: правило для всех строк,
            # которые читает человек, — одно
            add_note(tasks_dir, task_id,
                     f"возврат в «{_label_of(pipeline, status)}» — снято "
                     f"подтверждение: "
                     f"{'; '.join(requirement_names(cfg, pipeline, unconfirmed))}",
                     agent=agent or "set_status.py", link=None if manual else transition_run)

    note_dependency_status_change(tasks_dir, pipeline, task_id, from_status, status, agent)

    # Задача уходит на проверку — знание записывают здесь, пока жив контекст
    # сессии, в которой его добыли. Точка вычисляется из конфига: это статус,
    # в котором идёт работа (`actions.start`), а событие — уход из него вперёд
    handoff = (handoff_reminders(cfg, task_file)
               if _is_handoff(cfg, pipeline, from_status, status) else [])

    # Конец работы — время прибрать хвосты в файле задачи: позже, при выпуске,
    # автор деталей уже не помнит
    reminders = (finish_reminders(tasks_dir, task_id, task_file, cfg)
                 if status == work_done_status(cfg, pipeline,
                                               task_type_of(task_file)) else [])

    return {"ok": True, "task": task_id, "status": status, "section": section,
            "file": task_file.name, "from": prev, "skipped": skipped,
            "stall_cleared": bool(cleared and cleared.get("cleared")),
            "unconfirmed": unconfirmed,
            # Отдельным ключом от reminders: передача говорит о знании, конец
            # работы — о хвостах задачи. Склеенные, они теряют причину
            "handoff_reminders": handoff,
            "reminders": reminders,
            # Отдельным ключом от reminders: это разные механизмы — конец работы
            # напоминает о хвостах задачи, этап говорит о невыполненном на выходе
            "stage_reminders": stage_reminders(pipeline, from_status, pending, task_id),
            # Что потребует новый этап — сказанное на входе, а не в момент отказа
            "announce": stage_announcement(cfg, pipeline, status, task_file, task_id),
            # Кто ведёт этот момент маршрута: скилл вызывают вместо скрипта, а не
            # после него, поэтому имя звучит там, где агент точно окажется
            "moment_skill": task_moment_skill(cfg, pipeline, task_file, prev, status),
            # Незаполненное у задачи, которую только что взяли в работу: свой
            # канал от `reminders`, потому что момент противоположный — начало
            "entry_reminders": entry_reminders(task_file, task_id, cfg,
                                               pipeline, status),
            # Смена статуса — единственный момент, когда файл задачи заведомо
            # открывают: заодно показываем, что в нём разъехалось. Сюда же —
            # записи о требованиях, которых механизм не знает: они выглядят
            # закрытыми этапами, а не гасят ничего
            "warnings": structure + ([stale_warning] if stale_warning else []) + [
                f"в полях {CONFIRMED_FIELD}/{WAIVED_FIELD} не опознано: "
                f"{', '.join(unknown)} — таких требований в маршруте нет, и "
                f"этап они не закрывают"
                for unknown in [unknown_requirement_ids(cfg, pipeline, task_file)]
                if unknown]}


# --- Комментарии и структура файла задачи -----------------------------------
# Комментарий пишет скрипт, а не агент руками: время он берёт из системы,
# поэтому выставить его «на глаз» задним числом нельзя, а строка всегда встаёт
# в конец секции — так лог остаётся хронологией, а не набором строк в случайном
# порядке.

NOTES_SECTION = "Комментарии"
# Прежнее имя секции: она называлась по автору, а пишет туда давно не только
# агент (подтверждения с доски). Файлы задач переименовывает разовая миграция
# инструмента; здесь имя нужно, чтобы не заводить вторую секцию и не ругаться
# на файл, до которого миграция не дошла, — заголовок чинится на месте
LEGACY_NOTES_SECTION = "Заметки агента"
COMMITS_SECTION = "История коммитов"
CHECKLIST_SECTION = "Чеклист"

# Порядок секций файла задачи — эталон tasks/_TEMPLATE.md. «История доработок»
# появляется только после возврата с ревью, поэтому необязательна
RELEASE_SECTION = "Изменение для пользователя"

# Порядок секций файла задачи. «История доработок» появляется после возврата
# с ревью, «Изменение для пользователя» — при отборе в выпуск: обе создаются
# скиллами и в шаблоне новой задачи не нужны. «Чеклист» — тоже необязательная:
# это план под конкретную работу, который заводит агент, а не часть эталона
TASK_SECTIONS = ("Описание", RELEASE_SECTION, CHECKLIST_SECTION, "История доработок",
                 NOTES_SECTION, COMMITS_SECTION)

NOTE_RE = re.compile(r"^- \*\*(\d{4}-\d{2}-\d{2} \d{2}:\d{2})\*\* · [^·]+ · .+$")

# Перевод статуса — та же строка комментария, но в позиции автора стоит
# источник перехода: «доска» у переноса мышью, «скрипт (Модель)» здесь. Источник
# — часть факта наравне со статусами: по нему видно, прошёл переход через
# инструмент или мимо него, а мимо инструмента теряются хвосты задачи.
# Формула зеркалит `backend/notes.py`: скрипт автономен и пишет сам, но
# расходиться форматам нельзя — историю читают разбором и рисуют одинаково.
TRANSITION_TEXT = "{was} → {now}"
SCRIPT_SOURCE = "скрипт"
USER_DECISION = "решение пользователя"
LEAD_DECISION = "решение ведущего"
# Тот же источник, но мимо скилла момента. Зеркало `backend/notes.py`
MANUAL_SOURCE = "скрипт вручную"

# Остальные действия жизненного цикла: простой, тип, название. Строку пишет тот
# же вызов, что правит поля, — иначе событие остаётся только во frontmatter, где
# видно нынешнее состояние, но не видно, когда и что с задачей сделали.
#
# Стрелки здесь нет намеренно: она — признак перевода статуса, и «было → стало»
# в другом событии читалось бы разбором как переход. По той же причине название
# берётся в кавычки: в нём стрелка может быть своя.
# Формулы зеркалят `backend/notes.py` — расходиться текстам нельзя
BLOCK_TEXT = "блокировка: ждёт {ids}"
UNBLOCK_TEXT = "блокировка снята: {ids}"
BLOCKS_TEXT = "блокирует {id}"
UNBLOCKS_TEXT = "больше не блокирует {id}"
DEPENDENCY_AVAILABLE_TEXT = "задача доступна после перехода {id} в «{status}»"
DEPENDENCY_HELD_TEXT = "задача снова заблокирована после перехода {id} в «{status}»"
PAUSE_TEXT = "пауза: {reason}"
RESUME_TEXT = "пауза снята"
TYPE_TEXT = "тип: {now} (было {was})"
SIZE_TEXT = "размер: {now} (было {was})"
# Срок задачи: до какого дня её ждут. Во frontmatter видно только
# нынешнюю дату, а перенос срока — как раз то, что объясняет ход работы
DUE_TEXT = "срок: {now} (было {was})"
ASSIGNEE_TEXT = "исполнитель: {now} (было {was})"
TITLE_TEXT = "название: «{now}» (было «{was}»)"


def _headings(lines: list[str]) -> list[str]:
    """Заголовки второго уровня файла в порядке следования."""
    out = []
    for line in lines:
        m = re.match(r"^##\s+(.*)$", line)
        if m:
            out.append(m.group(1).strip())
    return out


def _rename_legacy_notes(lines: list[str]) -> list[str]:
    """Привести прежний заголовок секции комментариев к нынешнему имени.

    Секцию переименовала разовая миграция инструмента, но файл мог до неё не
    дойти (проект без запущенного taskboard, отдельная копия задачи). Чинить
    молча можно только заголовок, которого в файле ещё нет: если рядом уже
    стоит «Комментарии», два заголовка сливать нельзя — это правка содержимого,
    а не имени, и её должен увидеть человек.
    """
    heads = [h.lower() for h in _headings(lines)]
    if NOTES_SECTION.lower() in heads or LEGACY_NOTES_SECTION.lower() not in heads:
        return lines
    out = []
    for line in lines:
        m = re.match(r"^##\s+(.*)$", line)
        if m and m.group(1).strip().lower() == LEGACY_NOTES_SECTION.lower():
            line = f"## {NOTES_SECTION}"
        out.append(line)
    return out


def check_task_file(path: Path) -> list[str]:
    """Что разъехалось в файле задачи: секции, их порядок, хронология заметок.

    Не запрет, а видимость: файл правят руками, и нарушения копятся молча —
    снесённый заголовок секции, «История коммитов» посреди файла, комментарии
    вразнобой. Проверка идёт при каждой смене статуса, поэтому агент видит
    список сразу, а не через пять задач.
    """
    try:
        lines = Path(path).read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return []
    # Прежнее имя секции — не нарушение структуры, а неприехавшая миграция:
    # ругаться на неё значит выдать агенту предупреждение за чужую работу
    lines = _rename_legacy_notes(lines)

    warnings: list[str] = []
    heads = _headings(lines)
    lower = [h.lower() for h in heads]

    # Шапку разбирают и чужие парсеры (GitHub, Obsidian): значение с `: ` без
    # кавычек для них ошибка, хотя доска и скрипты его читают
    if lines and lines[0].startswith("---"):
        end = next((i for i, ln in enumerate(lines[1:], 1) if ln.startswith("---")), None)
        bad = header_yaml_issues("\n".join(lines[1:end])) if end else []
        if bad:
            warnings.append(f"шапка не разбирается как YAML ({', '.join(bad)}): значение "
                            f"с «: », « #» или служебным символом в начале пишется в "
                            f"двойных кавычках — чинится кнопкой «Починить данные» на доске")

    # «История коммитов» появляется при первом коммите — её отсутствие законно,
    # а вот секция заметок есть в шаблоне всегда: нет её — заголовок снесли
    if NOTES_SECTION.lower() not in lower:
        warnings.append(f"нет секции «{NOTES_SECTION}»: заголовки задачи — её структура, "
                        f"их не сносят (эталон — tasks/_TEMPLATE.md)")

    if lower and COMMITS_SECTION.lower() in lower and lower[-1] != COMMITS_SECTION.lower():
        warnings.append(f"«{COMMITS_SECTION}» не последняя секция файла")

    for name in TASK_SECTIONS:
        if lower.count(name.lower()) > 1:
            warnings.append(f"секция «{name}» встречается {lower.count(name.lower())} раза: "
                            f"дописывать нужно в существующую, а не заводить вторую")

    known = [h for h in heads if h.lower() in [s.lower() for s in TASK_SECTIONS]]
    order = [s.lower() for s in TASK_SECTIONS]
    positions = [order.index(h.lower()) for h in known]
    if positions != sorted(positions):
        warnings.append("секции идут не в порядке шаблона: "
                        + " → ".join(s for s in TASK_SECTIONS if s.lower() in lower))

    bounds = _section_bounds(lines, NOTES_SECTION)
    if bounds:
        start, end = bounds
        stamps: list[str] = []
        malformed = 0
        in_comment = False
        for i in range(start + 1, end):
            line = lines[i].rstrip()
            # Комментарии агенту читателю не видны; отступ — продолжение списка
            if in_comment:
                in_comment = "-->" not in line
                continue
            if line.lstrip().startswith("<!--"):
                in_comment = "-->" not in line
                continue
            if not line.strip() or line.startswith((" ", "\t")):
                continue
            m = NOTE_RE.match(line)
            if m:
                stamps.append(m.group(1))
            elif line.startswith("- "):
                # Ругаемся только на попытку записать комментарий: свободный текст
                # старых задач (формат до перехода на строки списка) не наше дело
                malformed += 1
        if malformed:
            warnings.append(f"строк не в формате комментария: {malformed} "
                            f"(нужно `- **ГГГГ-ММ-ДД ЧЧ:ММ** · Модель · суть`)")
        for prev, cur in zip(stamps, stamps[1:]):
            if cur < prev:
                warnings.append(f"комментарии не в хронологии: {cur} после {prev} — "
                                f"новый комментарий пишется в конец секции (--note)")
                break

    return warnings


def _insert_notes_section(lines: list[str]) -> list[str]:
    """Вернуть снесённую секцию комментариев на её место — перед историей коммитов."""
    block = [f"## {NOTES_SECTION}", ""]
    for i, line in enumerate(lines):
        m = re.match(r"^##\s+(.*)$", line)
        if m and m.group(1).strip().lower() == COMMITS_SECTION.lower():
            return lines[:i] + block + lines[i:]
    while lines and not lines[-1].strip():
        lines.pop()
    return lines + [""] + block


def add_note(tasks_dir: Path, task_id: str, text: str,
             agent: str | None = None, *, annotate_agent: bool = False, link: dict | None = None,
             decided_by: str = "") -> dict:
    """Дописать комментарий в конец секции «Комментарии».

    agent обязателен: модель — единственное, чего скрипт про агента не знает,
    а копирование её из соседней строки как раз и делает историю ложной.
    annotate_agent добавляет метки к явному комментарию из --note.
    decided_by подписывает строку чужим решением (USER_DECISION, LEAD_DECISION), agent — тот, кто её записал.
    """
    tasks_dir = Path(tasks_dir)
    path = find_task_file(tasks_dir, task_id)
    if path is None:
        return {"ok": False, "error": f"Файл задачи не найден: {task_id}"}

    text = _one_line(text)
    if not text:
        return {"ok": False, "error": "Пустой комментарий: нужен текст — --note \"суть\""}

    agent = _one_line(agent)
    if not agent:
        return {"ok": False,
                "error": "Не указана модель: добавьте --agent \"Модель\". Имя берётся "
                         "из текущей сессии, а не из соседней строки комментариев"}

    if annotate_agent:
        link = _note_run(tasks_dir, task_id)
        labels = _agent_note_labels(tasks_dir, link)
        agent = f"{decided_by} (записал {agent}, {labels})" if decided_by else f"{agent} ({labels})"
    note = f"- **{datetime.now().strftime('%Y-%m-%d %H:%M')}** · {agent} · {text}"

    lines = _rename_legacy_notes(path.read_text(encoding="utf-8").splitlines())
    if _section_bounds(lines, NOTES_SECTION) is None:
        lines = _insert_notes_section(lines)
    start, end = _section_bounds(lines, NOTES_SECTION) or (0, 0)

    body = lines[start + 1:end]
    while body and not body[-1].strip():
        body.pop()
    if body and body[0].strip():
        body.insert(0, "")
    elif not body:
        body = [""]
    body.append(note)
    if end < len(lines):
        body.append("")
    lines[start + 1:end] = body

    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if link:
        reported = f"{decided_by.capitalize()}: {text}" if decided_by else text
        _publish_note(link, reported, automatic=not annotate_agent)
    return {"ok": True, "task": task_id, "file": path.name, "note": note,
            "warnings": check_task_file(path)}


def add_transition(tasks_dir: Path, task_id: str, was: str, now: str,
                   agent: str | None = None, manual: bool = False, link: dict | None = None) -> dict | None:
    """Записать перевод статуса строкой в «Комментарии».

    Пишется **всегда**, а не только когда на этапе объявлены требования:
    история переводов обязана быть полной у любого проекта. Возврат назад даёт
    две строки — сам перевод и снятое подтверждение: это разные факты об одном
    событии, и склеенные они теряют и полноту, и единый формат.

    None — переводить было нечего: повторный вызов с тем же статусом
    идемпотентен, и записывать «Testing → Testing» значит засорять хронологию.
    """
    was, now = _one_line(was), _one_line(now)
    if not was or not now or was == now:
        return None
    agent = _one_line(agent)
    # Ручной ход подписан отдельно: иначе он неотличим от прохода через скилл,
    # и заметить его можно только вычитав историю глазами
    kind = MANUAL_SOURCE if manual else SCRIPT_SOURCE
    source = f"{kind} ({agent})" if agent else kind
    return add_note(tasks_dir, task_id,
                    TRANSITION_TEXT.format(was=was, now=now), agent=source, link=None if manual else link)


def current_status(tasks_dir: Path, task_id: str) -> str | None:
    """Статус задачи из frontmatter."""
    path = find_task_file(Path(tasks_dir), task_id)
    if path is None:
        return None
    m = re.search(r"^status:\s*(.+?)\s*$", path.read_text(encoding="utf-8"), flags=re.MULTILINE)
    return m.group(1) if m else None


# --- Эпики ------------------------------------------------------------------
# Зеркало backend/epics.py: имя эпика живёт только в реестре `epics.md`, состав
# собирается по полю `epic:` задач. Два источника одного среза — скрипт и окно
# эпика — обязаны показывать одно и то же.

EPICS_FILE = "epics.md"

# Запись эпика: «## E056-18500 — Инвентаризация» (имя может отсутствовать).
# Суффикс ключа не обязан быть числовым: кроме Jira-ключей заводят мнемонические
# («E001-STALL»). Заголовки разделов самого реестра («## Список эпиков») под
# шаблон ключа не подходят и эпиками не считаются
_EPIC_RE = re.compile(
    r"^##\s+(?P<key>[A-Za-z][\w.]*-[A-Za-z0-9][\w.-]*)\s*(?:—|-|–)?\s*(?P<name>.*)$")


def epics(tasks_dir: Path) -> list[dict]:
    """Эпики реестра: [{key, name}]. Нет файла — пустой список, не ошибка."""
    try:
        content = (Path(tasks_dir) / EPICS_FILE).read_text(encoding="utf-8-sig")
    except OSError:
        return []
    out = []
    for line in content.splitlines():
        m = _EPIC_RE.match(line.strip())
        if m:
            out.append({"key": m.group("key"), "name": m.group("name").strip()})
    return out


# Имя поля frontmatter: всё прочее сопоставилось бы с чужой строкой шапки
_FIELD_RE = re.compile(r"^[A-Za-z_][\w-]*$")


def field_slice(tasks_dir: Path, field: str, value: str) -> dict:
    """Срез задач по значению поля: {field, value, total, tasks: [{id, status, label, title, file}]}.

    Зеркало `backend/task_slices.py`: окно доски и скрипт показывают один
    состав. Поле — параметр: автор, исполнитель и эпик отбираются одним
    механизмом.

    Порядок — **пайплайна проекта**, а не номера задачи: список читают как
    маршрут. Съезды (отмена) идут за терминальным статусом, статус вне
    пайплайна — следом: молча прятать задачу, у которой статус выключили из
    настроек, нельзя, но места в маршруте у неё уже нет.

    Пустое значение задач без значения не собирает: `author: ~` — это «автора
    нет». Неизвестное значение — пустой состав, а не ошибка.
    """
    tasks_dir = Path(tasks_dir)
    field = (field or "").strip()
    value = (value or "").strip()
    out: dict = {"field": field, "value": value, "total": 0, "tasks": []}
    if (not _FIELD_RE.match(field) or not value or value == EMPTY
            or not tasks_dir.is_dir()):
        return out

    pipeline = pipeline_of(load_config(tasks_dir))
    order = {s["key"]: i for i, s in enumerate(pipeline)}
    offramp = len(order) + 1        # съезды — за терминальным статусом
    unknown = len(order) + 2        # статус вне пайплайна — следом за ними
    meta_of = {s["key"]: s for s in pipeline}

    tasks = []
    for path in sorted(tasks_dir.glob("TASK-*.md")):
        m = re.match(r"^(TASK-\d+)", path.name)
        if not m:
            continue
        meta = _read_meta(path)
        if str(meta.get(field, "") or "").strip() != value:
            continue
        status = str(meta.get("status", "")).strip()
        info = meta_of.get(status)
        rank = (order[status] if info and not info.get("offramp")
                else offramp if info else unknown)
        tasks.append({"id": m.group(1), "status": status,
                      "label": info["label"] if info else status,
                      "title": str(meta.get("title", "")).strip(),
                      "file": path.name, "_rank": rank})

    tasks.sort(key=lambda t: (t["_rank"], t["id"]))
    for task in tasks:
        task.pop("_rank")
    out["total"] = len(tasks)
    out["tasks"] = tasks
    return out


def epic_slice(tasks_dir: Path, key: str) -> dict:
    """Состав эпика: {epic, name, total, tasks} — срез по полю `epic` с именем из реестра."""
    key = (key or "").strip()
    report = field_slice(tasks_dir, "epic", key)
    name = next((e["name"] for e in epics(tasks_dir) if e["key"] == key), "")
    return {"epic": key, "name": name, "total": report["total"], "tasks": report["tasks"]}


def queue(tasks_dir: Path, limit: int = 5) -> dict:
    """Живая очередь: раздел `actions.pick` доски прямо сейчас.

    Нужна, чтобы агент не называл очередь по памяти: доску правят через UI и
    другие агенты, и снимок, прочитанный в начале сессии, устаревает молча.
    Чтение всей доски ради этого — лишние тысячи токенов, поэтому здесь
    компактный срез: верхушка очереди в порядке следования.

    limit — сколько задач вернуть (0 — всю очередь).
    """
    tasks_dir = Path(tasks_dir)
    cfg = load_config(tasks_dir)
    pipeline = pipeline_of(cfg)
    status = actions_of(cfg, pipeline).get("pick")
    section = section_for_status(cfg, status) if status else None
    out: dict = {"status": status, "section": section, "total": 0, "tasks": []}
    if not section:
        return out

    board = tasks_dir / cfg.get("board_file", "board.md")
    if not board.is_file():
        return out
    lines = board.read_text(encoding="utf-8").splitlines()
    bounds = _section_bounds(lines, section)
    if not bounds:
        return out

    start, end = bounds
    tasks: list[dict] = []
    for i in range(start + 1, end):
        m = _ENTRY_RE.match(lines[i])
        if not m:
            continue
        # Признак простоя идёт вместе с очередью: без него агент не отличит
        # стоящую задачу от свободной и возьмёт первую сверху. Считается он
        # с поправкой на закрытые блокеры — иначе протухшая пометка выбрасывает
        # свободную работу из очереди, и никто об этом не узнаёт
        path = find_task_file(tasks_dir, m.group("id"))
        state = effective_stall(tasks_dir, _read_meta(path) if path else {}, pipeline)
        tasks.append({"position": len(tasks) + 1, "id": m.group("id"),
                      "title": m.group("title"), "file": m.group("file"),
                      "meta": re.sub(r"^·\s*", "", m.group("tail").strip()).strip(),
                      "stalled": state["stalled"],
                      "blocked_by": state["blocked_by"], "paused": state["paused"],
                      "stale": state["stale"], "stale_reason": state["stale_reason"]})
    out["total"] = len(tasks)
    out["tasks"] = tasks if limit <= 0 else tasks[:limit]
    return out


def reorder(tasks_dir: Path, task_id: str, position: str | None = None,
            after: str | None = None) -> dict:
    """Переставить задачу внутри её раздела доски.

    Перестановка — не переход: `status:`, дата и исполнитель в строке и
    хронология задачи не меняются, гейт источника её не касается.

    position — `start`, `end` или номер места с единицы, в той же нумерации,
               что печатает `--queue`: подразделы ### считаются насквозь, и
               задача встаёт на место той, что сейчас занимает этот номер
               (в её подраздел).
    after    — встать сразу за названной задачей того же раздела, внутри её
               подраздела: хвост подраздела не перескакивает через следующий ###.
    """
    if (position is None) == (after is None):
        return {"ok": False, "error": "укажите одно: --position или --after"}

    tasks_dir = Path(tasks_dir)
    cfg = load_config(tasks_dir)
    board = tasks_dir / cfg.get("board_file", "board.md")
    if not board.is_file():
        return {"ok": False, "error": f"Файл доски не найден: {board}"}
    lines = board.read_text(encoding="utf-8").splitlines()
    fenced = _in_fence(lines)

    def entries(section_start: int, section_end: int) -> list[tuple[int, str]]:
        return [(i, m.group("id")) for i in range(section_start + 1, section_end)
                if not fenced[i] and (m := _ENTRY_RE.match(lines[i]))]

    def section_of(idx: int) -> str | None:
        for i in range(idx, -1, -1):
            m = re.match(r"^##\s+(.*)$", lines[i])
            if m and not fenced[i]:
                return m.group(1).strip()
        return None

    src_idx = next((i for i, line in enumerate(lines)
                    if not fenced[i] and (m := _ENTRY_RE.match(line))
                    and m.group("id") == task_id), None)
    section = section_of(src_idx) if src_idx is not None else None
    bounds = _section_bounds(lines, section) if section else None
    if bounds is None:
        return {"ok": False, "error": f"{task_id} не найден на доске"}
    others = [e for e in entries(*bounds) if e[1] != task_id]

    if after is not None:
        if after == task_id:
            return {"ok": False, "error": f"{task_id} не может встать за самой собой"}
        if after not in [tid for _, tid in others]:
            where = next((section_of(i) for i, line in enumerate(lines)
                          if not fenced[i] and (m := _ENTRY_RE.match(line))
                          and m.group("id") == after), None)
            if where:
                return {"ok": False,
                        "error": f"{after} лежит в разделе «{where}», а {task_id} — "
                                 f"в «{section}». Перестановка — внутри раздела; "
                                 f"перенос в другой раздел — смена статуса"}
            return {"ok": False, "error": f"{after} не найден на доске"}
        slot = [tid for _, tid in others].index(after) + 1
    elif position in ("start", "end"):
        slot = 0 if position == "start" else len(others)
    else:
        total = len(others) + 1
        try:
            number = int(str(position).strip())
        except ValueError:
            number = 0
        if not 1 <= number <= total:
            return {"ok": False,
                    "error": f"место {position!s} вне раздела «{section}»: "
                             f"в нём {total} задач — номер от 1 до {total}, "
                             f"либо start / end"}
        slot = number - 1

    # Точка вставки считается до изъятия строки, поэтому сдвиг учитывается явно.
    # Встать на место задачи — перед её строкой; в конец — за последней
    if slot < len(others):
        insert_at = others[slot][0]
    else:
        insert_at = others[-1][0] + 1 if others else src_idx
    lines.insert(insert_at, lines[src_idx])
    lines.pop(src_idx + 1 if insert_at <= src_idx else src_idx)

    _add_placeholder_if_empty(lines, section)
    _tidy_section(lines, section)
    board.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"ok": True, "task": task_id, "section": section,
            "position": slot + 1, "total": len(others) + 1}


def _section_text(lines: list[str], name: str) -> str | None:
    """Тело секции или None, если её нет.

    Пустая строка и None — **разные ответы**: пустая секция «Изменение для
    пользователя» означает принятое решение «пользователю сказать нечего»,
    а отсутствие секции — что до задачи ещё не добирались.
    """
    bounds = _section_bounds(lines, name)
    if bounds is None:
        return None
    start, end = bounds
    return "\n".join(lines[start + 1:end]).strip()


def changelog(tasks_dir: Path, status: str = "") -> dict:
    """Задачи статуса вместе с текстами для changelog.

    Собирать changelog по файлам вручную — механическая работа, на которой
    легко перепутать «секции нет» с «секция пустая» или зацепить соседнюю.
    Скрипт отдаёт разбор, скилл выпуска принимает решения.

    Статус не задан — берётся цель `release_lock` (утверждённый состав выпуска).
    Режим только читает: ничего не переносит и не правит.
    """
    tasks_dir = Path(tasks_dir)
    cfg = load_config(tasks_dir)
    pipeline = pipeline_of(cfg)
    if not status:
        status = actions_of(cfg, pipeline).get("release_lock") or ""
        if not status:
            return {"status": "", "section": None, "tasks": [],
                    "error": "в пайплайне проекта нет статуса утверждённого состава "
                             "(действие release_lock)"}

    known = {s["key"] for s in pipeline}
    if status not in known:
        return {"status": status, "section": None, "tasks": [],
                "error": f"неизвестный статус: {status} "
                         f"(есть: {', '.join(sorted(known))})"}

    section = section_for_status(cfg, status)
    out: dict = {"status": status, "section": section, "tasks": []}
    board = tasks_dir / cfg.get("board_file", "board.md")
    if not section or not board.is_file():
        return out

    lines = board.read_text(encoding="utf-8").splitlines()
    bounds = _section_bounds(lines, section)
    if not bounds:
        return out

    start, end = bounds
    for i in range(start + 1, end):
        m = _ENTRY_RE.match(lines[i])
        if not m:
            continue
        path = find_task_file(tasks_dir, m.group("id"))
        notes = None
        commits: list[str] = []
        if path is not None:
            try:
                task_lines = path.read_text(encoding="utf-8-sig").splitlines()
            except OSError:
                task_lines = None
            if task_lines is not None:
                notes = _section_text(task_lines, RELEASE_SECTION)
                commits = _commit_hashes(task_lines)
        out["tasks"].append({"id": m.group("id"), "title": m.group("title"),
                             "file": m.group("file"), "notes": notes,
                             "commits": commits})
    return out


# Строка «Истории коммитов»: «- `abc1234` сообщение». Строки без хэша (пояснения
# текстом) коммитами не считаются
_COMMIT_LINE_RE = re.compile(r"^\s*[-*]\s*`(?P<hash>[0-9a-fA-F]{7,40})`")


def _commit_hashes(lines: list[str]) -> list[str]:
    """Хэши коммитов задачи в порядке секции «История коммитов».

    По ним выпуск переносит в выпускаемую ветку только код отобранных задач.
    """
    body = _section_text(lines, COMMITS_SECTION)
    if not body:
        return []
    return [m.group("hash") for m in map(_COMMIT_LINE_RE.match, body.splitlines()) if m]


# --- Простой задачи: блокировки и пауза -------------------------------------
# Зеркало backend/stall.py: скрипт автономен и работает без сервера, поэтому
# правила живут в двух местах и должны меняться синхронно.

EMPTY = "~"


def parse_ids(value) -> list[str]:
    """Список задач из значения поля: «~», пусто и None — это «нет»."""
    if isinstance(value, (list, tuple, set)):
        value = ", ".join(str(v) for v in value)
    out: list[str] = []
    for part in re.split(r"[,\s]+", str(value or "")):
        part = part.strip().upper()
        if not part or part == EMPTY or part in out:
            continue
        out.append(part)
    return out


def format_ids(ids) -> str:
    """Значение поля из списка задач (пустой список — «~»)."""
    ids = parse_ids(ids)
    return ", ".join(ids) if ids else EMPTY


LOST_LETTERS = (
    "В тексте вместо букв знаки вопроса: их подставила оболочка, восстановить буквы нельзя. Ничего не записано. "
    "Запишите текст заново в файл UTF-8, не передавая его через конвейер PowerShell, и повторите команду. "
    "Если знаки вопроса нужны, возьмите их в обратные кавычки."
)


def _lost_letters(*texts: str | None) -> str:
    """Причина отказа, если в одном из текстов буквы заменены знаками вопроса.

    Windows PowerShell 5.1 передаёт текст программе в ASCII. Нелатинских букв после
    этого не остаётся, поэтому даже одна такая буква означает, что текст цел.
    Ложный отказ хуже пропуска: сомнительный текст принимается.
    """
    for text in texts:
        if not text or any(char.isalpha() and not char.isascii() for char in text):
            continue
        prose = re.sub(r"```.*?```|`[^`\n]*`", " ", text, flags=re.DOTALL)
        words = (word.strip("*_~#>|\"'()[]{}<>.,:;!") for word in prose.split())
        # Одиночный «?» бывает и предлогом, и подстановкой в SQL — он ничего не доказывает.
        lost = [len(word) for word in words if len(word) > 1 and set(word) == {"?"}]
        if re.search(r"[A-Za-z0-9]", prose):
            # Слова обычно разной длины, а повтор одинаковых «????» — заполнитель.
            damaged = len(set(lost)) > 1 and max(lost) >= 4
        else:
            damaged = sum(lost) >= 4
        if damaged:
            return LOST_LETTERS
    return ""


def _one_line(text) -> str:
    """Причина паузы живёт одной строкой frontmatter — перенос её разорвал бы."""
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return "" if text == EMPTY else text


# Шапку задачи читают и чужие парсеры YAML: GitHub, Obsidian, PyYAML. Значение
# без кавычек для них — «простой скаляр», и `: `, ` #` или служебный символ в
# начале делают шапку невалидной. Такое значение пишется в двойных кавычках,
# остальные — как есть: метки вида `telegram:123:45` и обычные заголовки не
# меняются, а шапки других задач при записи не трогаются. Та же пара функций
# живёт в бэкенде (`backend/task_parser.py`), их поведение сверяет тест
_YAML_LEAD = set("-?:,[]{}#&*!|>'\"%@`")


def yaml_needs_quotes(value: str) -> bool:
    """Ломает ли значение YAML, если записать его без кавычек."""
    value = str(value)
    if not value or value == EMPTY:
        return False
    return (value != value.strip() or value[0] in _YAML_LEAD
            or ": " in value or value.endswith(":")
            or " #" in value or "\t" in value)


def yaml_value(value) -> str:
    """Значение поля для записи в шапку: в кавычках, только если без них нельзя."""
    value = str(value)
    if not yaml_needs_quotes(value):
        return value
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


_YAML_ESCAPES = {"\\": "\\", '"': '"', "/": "/", "t": "\t", "n": "\n"}


def yaml_unquote(raw: str) -> str:
    """Значение поля как текст: обрамляющие кавычки сняты, экранирование раскручено.

    Значение без кавычек возвращается как есть — так читаются файлы, записанные
    до правила. Кавычки снимаются, только если строка — целый скаляр в кавычках:
    `"Foo" bar "baz"` из старого файла остаётся текстом.
    """
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] == "'":
        inner = raw[1:-1]
        return inner.replace("''", "'") if "'" not in inner.replace("''", "") else raw
    if len(raw) >= 2 and raw[0] == raw[-1] == '"':
        out, i, inner = [], 0, raw[1:-1]
        while i < len(inner):
            ch = inner[i]
            if ch == '"':
                return raw
            if ch == "\\" and i + 1 < len(inner):
                nxt = inner[i + 1]
                out.append(_YAML_ESCAPES.get(nxt, "\\" + nxt))
                i += 2
                continue
            if ch == "\\":
                return raw
            out.append(ch)
            i += 1
        return "".join(out)
    return raw


def yaml_quoted(raw: str) -> bool:
    """Значение уже записано скаляром в кавычках."""
    raw = raw.strip()
    return len(raw) >= 2 and raw[0] == raw[-1] in "\"'" and yaml_unquote(raw) != raw


def header_yaml_issues(header: str) -> list[str]:
    """Поля шапки, которые чужой парсер YAML не разберёт: `[ключ, …]`."""
    bad = []
    for line in header.splitlines():
        key, sep, value = line.partition(":")
        if not sep or not key.strip() or key != key.strip():
            continue
        value = value.strip()
        if value and not yaml_quoted(value) and yaml_needs_quotes(value):
            bad.append(key)
    return bad


def _read_meta(path: Path) -> dict:
    """Frontmatter файла задачи (key: value до закрывающего ---)."""
    content = path.read_text(encoding="utf-8-sig")
    if not content.startswith("---"):
        return {}
    end = content.find("\n---", 3)
    if end < 0:
        return {}
    meta = {}
    for line in content[3:end].splitlines():
        if ":" in line:
            key, _, value = line.partition(":")
            meta[key.strip()] = yaml_unquote(value)
    return meta


def task_type_of(task_path) -> str:
    """Вид работы из frontmatter задачи; файла нет или поля нет — пусто.

    Пустое читается как «вид работы неизвестен», и исключения каталога к такой
    задаче не применяются: заведённая до появления поля задача идёт обычным
    маршрутом.
    """
    if not task_path:
        return ""
    try:
        return _one_line(_read_meta(Path(task_path)).get("type")).strip().lower()
    except OSError:
        return ""


def _set_fields(path: Path, updates: dict) -> bool:
    """Записать поля frontmatter; отсутствующие дописать в конец шапки."""
    content = path.read_text(encoding="utf-8")
    if not content.startswith("---"):
        return False
    end = content.find("\n---", 3)
    if end < 0:
        return False

    header = content[:end]
    for key, value in updates.items():
        line = f"{key}: {yaml_value(value)}"
        pattern = rf"^{re.escape(key)}:.*$"
        if re.search(pattern, header, flags=re.MULTILINE):
            header = re.sub(pattern, lambda _m, ln=line: ln, header, flags=re.MULTILINE)
        else:
            header = header.rstrip("\n") + f"\n{line}"
    path.write_text(header + content[end:], encoding="utf-8")
    return True


def is_terminal(pipeline: list[dict], status: str) -> bool:
    """Конец маршрута: терминальный статус или съезд.

    Имена не подставляем: пайплайн настраивается, и терминал может называться
    как угодно. Признак структурный — нет ожидаемого следующего шага.
    """
    if not status:
        return False
    keys = [s["key"] for s in pipeline]
    if status not in keys:
        return False
    return directions(pipeline, status)["next"] is None


def can_stall(pipeline: list[dict], status: str) -> dict:
    """Можно ли ставить простой на задачу в этом статусе: `{ok, reason}`.

    Стоять может задача, у которой есть следующий шаг маршрута: для
    завершённой или отменённой «ждёт» — не правда, а мусор в данных.
    Зеркало backend/stall.py: правила должны совпадать.
    """
    if not is_terminal(pipeline, status):
        return {"ok": True, "reason": ""}
    meta = next((s for s in pipeline if s["key"] == status), {})
    label = meta.get("label", status)
    what = "снята с маршрута" if meta.get("offramp") else "завершена"
    return {"ok": False,
            "reason": f"Задача {what} (статус «{label}») — простой не имеет смысла"}


def stall_of(meta: dict) -> dict:
    """Производное состояние «стоит» по frontmatter задачи."""
    blocked_by = parse_ids(meta.get("blocked_by"))
    paused = _one_line(meta.get("paused"))
    return {"blocked_by": blocked_by, "blocks": parse_ids(meta.get("blocks")),
            "paused": paused, "stalled": bool(blocked_by or paused)}


def _resolved_statuses(pipeline: list[dict]) -> set[str]:
    """Этапы, на которых обычная зависимость освобождается."""
    route = [stage["key"] for stage in pipeline if not stage.get("offramp")]
    start = next((index for index, key in enumerate(route)
                  if key in {"ready_for_release", "ready_to_deploy"}), len(route))
    resolved = set(route[start:])
    resolved.update(stage["key"] for stage in pipeline if is_terminal(pipeline, stage["key"]))
    return resolved


def resolve_ids(tasks_dir: Path, ids, pipeline: list[dict]) -> list[dict]:
    """Развернуть номера блокеров в `[{id, title, status, found, resolved, cancelled}]`.

    Зеркало backend/stall.py. Номера мало: «TASK-013» ничего не говорит о том,
    держит ли эта задача до сих пор. Ненайденный блокер не выбрасываем —
    помечаем `found: False`.
    """
    task_ids = parse_ids(ids)
    if not task_ids:
        return []
    tasks_dir = Path(tasks_dir)
    resolved_statuses = _resolved_statuses(pipeline)
    out: list[dict] = []
    for task_id in task_ids:
        path = find_task_file(tasks_dir, task_id)
        meta = _read_meta(path) if path else {}
        status = meta.get("status", "")
        entry = next((s for s in pipeline if s["key"] == status), {})
        resolved = status in resolved_statuses
        ready = resolved and not is_terminal(pipeline, status)
        out.append({"id": task_id, "title": meta.get("title", ""),
                    "status": status, "label": entry.get("label", status),
                    "found": path is not None,
                    "resolved": resolved, "ready": ready,
                    "cancelled": resolved and bool(entry.get("offramp"))})
    return out


def stale_reason(blockers: list[dict], unblock_hint: str = "--unblock") -> str:
    """Чем протухла пометка и что с ней делать — одной строкой для агента.

    Зеркало backend/stall.py. Выполненный блокер и отменённый разводятся
    текстом: первый снимает вопрос, второй его задаёт — предмет ждущей задачи
    мог отпасть вместе с ним.
    """
    ready = [f'{b["id"]} на этапе «{b["label"]}»' for b in blockers if b["ready"]]
    done = [b["id"] for b in blockers if b["resolved"] and not (b["ready"] or b["cancelled"])]
    cancelled = [b["id"] for b in blockers if b["cancelled"]]
    parts = ready.copy()
    if done:
        parts.append(f"{', '.join(done)} "
                     f"{'завершены' if len(done) > 1 else 'завершена'}")
    if cancelled:
        parts.append(f"{', '.join(cancelled)} "
                     f"{'отменены' if len(cancelled) > 1 else 'отменена'}, "
                     f"проверьте, не отпал ли вместе с ней предмет задачи")
    if ready or not parts:
        return " и ".join(parts)
    ids = " ".join(b["id"] for b in blockers)
    return f"{' и '.join(parts)} — снять пометку: {unblock_hint} {ids}"


def effective_stall(tasks_dir: Path, meta: dict, pipeline: list[dict]) -> dict:
    """Стоит ли задача **на самом деле** — с поправкой на закрытые блокеры.

    Связь живёт в файле, пока её не снимут. Очередь, срез и гейт старта
    учитывают её по текущему этапу блокера.
    """
    state = stall_of(meta)
    blockers = resolve_ids(tasks_dir, state["blocked_by"], pipeline)
    active = [b["id"] for b in blockers if not b["resolved"]]
    stalled = bool(active or state["paused"])
    stale = bool(blockers) and not stalled
    state["blocked_by_tasks"] = blockers
    state["active_blockers"] = active
    state["stale"] = stale
    state["stale_reason"] = stale_reason(blockers) if stale else ""
    state["stalled"] = stalled
    return state


def _edit_list_field(path: Path, field: str, task_id: str, add: bool) -> None:
    ids = parse_ids(_read_meta(path).get(field))
    if add and task_id not in ids:
        ids.append(task_id)
    elif not add and task_id in ids:
        ids.remove(task_id)
    else:
        return
    _set_fields(path, {field: format_ids(ids)})


def note_event(tasks_dir: Path, task_id: str, text: str, agent: str | None = None,
               *, automatic: bool = True) -> None:
    """Записать действие жизненного цикла строкой в «Комментарии».

    Подпись — источник, а не модель: модель уточняет его в скобках. Файл задачи,
    прочитанный сверху вниз, обязан давать полную картину произошедшего, а
    frontmatter показывает только нынешнее состояние.
    """
    source = f"{SCRIPT_SOURCE} ({agent})" if _one_line(agent) else SCRIPT_SOURCE
    add_note(tasks_dir, task_id, text, agent=source, link=_note_run(tasks_dir, task_id) if automatic else None)


def note_dependency_status_change(tasks_dir: Path, pipeline: list[dict], task_id: str,
                                  previous: str, current: str, agent: str | None) -> None:
    """Зеркало backend/stall.py: комментарий о смене доступности."""
    if not previous or previous == current:
        return
    resolved_statuses = _resolved_statuses(pipeline)
    available = current in resolved_statuses
    if available == (previous in resolved_statuses):
        return
    task_id = task_id.strip().upper()
    template = DEPENDENCY_AVAILABLE_TEXT if available else DEPENDENCY_HELD_TEXT
    text = template.format(id=task_id, status=_label_of(pipeline, current))
    for path in sorted(tasks_dir.glob("TASK-*.md")):
        match = re.match(r"^(TASK-\d+).*\.md$", path.name)
        if not match:
            continue
        try:
            meta = _read_meta(path)
        except OSError:
            continue
        state = stall_of(meta)
        if (task_id not in state["blocked_by"] or state["paused"]
                or is_terminal(pipeline, meta.get("status", ""))):
            continue
        others = [blocker for blocker in state["blocked_by"] if blocker != task_id]
        if all(blocker["resolved"] for blocker in resolve_ids(tasks_dir, others, pipeline)):
            note_event(tasks_dir, match.group(1), text, agent)


def set_blocked_by(tasks_dir: Path, task_id: str, ids, agent: str | None = None) -> dict:
    """Задать блокеров задачи, синхронно правя `blocks` у них.

    Два конца зависимости — та же ловушка, что статус в файле и на доске:
    правка одного руками разъезжается молча. Поэтому правим оба сразу.

    В хронологию идёт **разница**, а не поданный список: повторный вызов чинит
    односторонние ссылки, и событием это не является. Пишется обоим концам —
    файл блокера иначе молчит о том, что на него встали.
    """
    tasks_dir = Path(tasks_dir)
    task_id = task_id.strip().upper()
    path = find_task_file(tasks_dir, task_id)
    if path is None:
        return {"ok": False, "error": f"Файл задачи не найден: {task_id}"}

    ids = parse_ids(ids)
    if task_id in ids:
        return {"ok": False, "error": "Задача не может блокировать сама себя"}

    old = parse_ids(_read_meta(path).get("blocked_by"))
    _set_fields(path, {"blocked_by": format_ids(ids)})

    missing = []
    for blocker in ids:
        blocker_path = find_task_file(tasks_dir, blocker)
        if blocker_path is None:
            missing.append(blocker)
            continue
        _edit_list_field(blocker_path, "blocks", task_id, add=True)

    for blocker in old:
        if blocker in ids:
            continue
        blocker_path = find_task_file(tasks_dir, blocker)
        if blocker_path is not None:
            _edit_list_field(blocker_path, "blocks", task_id, add=False)

    added = [i for i in ids if i not in old]
    removed = [i for i in old if i not in ids]
    if added:
        note_event(tasks_dir, task_id, BLOCK_TEXT.format(ids=", ".join(added)), agent)
    if removed:
        note_event(tasks_dir, task_id, UNBLOCK_TEXT.format(ids=", ".join(removed)), agent)
    for blocker, text in ([(b, BLOCKS_TEXT) for b in added]
                          + [(b, UNBLOCKS_TEXT) for b in removed]):
        if find_task_file(tasks_dir, blocker) is not None:
            note_event(tasks_dir, blocker, text.format(id=task_id), agent)

    return {"ok": True, "task": task_id, "blocked_by": ids, "missing": missing}


def _stall_allowed(tasks_dir: Path, path: Path) -> dict:
    """Разрешено ли ставить простой на задачу в её текущем статусе."""
    cfg = load_config(Path(tasks_dir))
    return can_stall(pipeline_of(cfg), _read_meta(path).get("status", ""))


def block(tasks_dir: Path, task_id: str, blocker: str, agent: str | None = None) -> dict:
    """Добавить блокера к задаче."""
    path = find_task_file(Path(tasks_dir), task_id)
    if path is None:
        return {"ok": False, "error": f"Файл задачи не найден: {task_id}"}
    verdict = _stall_allowed(tasks_dir, path)
    if not verdict["ok"]:
        return {"ok": False, "error": verdict["reason"]}
    current = parse_ids(_read_meta(path).get("blocked_by"))
    return set_blocked_by(tasks_dir, task_id, current + parse_ids(blocker), agent)


def unblock(tasks_dir: Path, task_id: str, blocker: str = "",
            agent: str | None = None) -> dict:
    """Снять блокера (без аргумента — всех)."""
    path = find_task_file(Path(tasks_dir), task_id)
    if path is None:
        return {"ok": False, "error": f"Файл задачи не найден: {task_id}"}
    drop = parse_ids(blocker)
    current = parse_ids(_read_meta(path).get("blocked_by"))
    keep = [i for i in current if i not in drop] if drop else []
    return set_blocked_by(tasks_dir, task_id, keep, agent)


def set_paused(tasks_dir: Path, task_id: str, reason: str,
               agent: str | None = None) -> dict:
    """Поставить задачу на паузу с причиной (пустая причина — снять).

    Пауза — метка, а не статус: `status` и раздел доски остаются как были.

    Строка в хронологию идёт только при смене состояния: «снял паузу», когда её
    не было, — не событие, а повторный вызов скрипта.
    """
    path = find_task_file(Path(tasks_dir), task_id)
    if path is None:
        return {"ok": False, "error": f"Файл задачи не найден: {task_id}"}
    reason = _one_line(reason)
    # Снятие разрешено всегда: убрать мусор нужно и там, где поставить нельзя
    if reason:
        verdict = _stall_allowed(tasks_dir, path)
        if not verdict["ok"]:
            return {"ok": False, "error": verdict["reason"]}
    was = _one_line(_read_meta(path).get("paused", "")).strip(EMPTY)
    _set_fields(path, {"paused": reason or EMPTY})
    if reason and reason != was:
        note_event(tasks_dir, task_id, PAUSE_TEXT.format(reason=reason), agent)
    elif not reason and was:
        note_event(tasks_dir, task_id, RESUME_TEXT, agent)
    return {"ok": True, "task": task_id.strip().upper(), "paused": reason}


def set_type(tasks_dir: Path, task_id: str, value: str,
             agent: str | None = None) -> dict:
    """Сменить тип задачи. Тип — метка работы, статус и доску он не трогает.

    Правится скриптом, а не руками: значение закрытое, и опечатка в нём
    означает молча пропавшую метку на доске.

    Тип задаёт исключения в требованиях этапа, поэтому его смена идёт в
    хронологию: ею объясняется, почему переход прошёл или не прошёл.
    """
    path = find_task_file(Path(tasks_dir), task_id)
    if path is None:
        return {"ok": False, "error": f"Файл задачи не найден: {task_id}"}
    value = (value or "").strip().lower()
    if value not in TASK_TYPES:
        return {"ok": False,
                "error": f"Неизвестный тип задачи: {value or '(пусто)'} "
                         f"(допустимо: {', '.join(TASK_TYPES)})"}
    was = str(_read_meta(path).get("type", "") or "").strip().lower()
    _set_fields(path, {"type": value})
    if value != was:
        note_event(tasks_dir, task_id,
                   TYPE_TEXT.format(now=value, was=was or "не указан"), agent)
    return {"ok": True, "task": task_id.strip().upper(), "type": value,
            "label": TASK_TYPES[value]["label"]}


def types() -> dict:
    """Каталог типов задач: список спрашивают у скрипта, а не помнят."""
    return {"types": [{"key": key, **meta} for key, meta in TASK_TYPES.items()]}


# Размеры, при которых план окупается. Список не выдуман здесь: каталог размеров
# сам говорит про `L` — «несколько сессий, лучше с планом»
PLAN_SIZES = ("L", "XL")
PLAN_HINT_TEXT = ("работа на несколько сессий — заведите план: пункты в секции "
                  "«## {section}» файла задачи. Их состояние переживёт сессию, "
                  "а прогресс виден на карточке")


def _plan_hint(path: Path, size: str) -> str:
    """Позвать к плану, если работа крупная, а плана нет.

    Момент выбран не случайно: «многошаговая ли работа» — суждение, и правило,
    которое его требует, не срабатывает. Но к этой минуте суждение уже вынесено
    самим агентом — он назвал размер. Остаётся сказать вслух.

    Ничего не требует: план необязателен, и молчание в ответ — законный исход.
    Секция уже есть — говорить не о чем.
    """
    if size not in PLAN_SIZES:
        return ""
    try:
        lines = Path(path).read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return ""
    # План — это пункты, а не заголовок: пустая секция досталась задаче от
    # прежнего шаблона и ничего о работе не говорит
    if _plan_items(lines):
        return ""
    return PLAN_HINT_TEXT.format(section=CHECKLIST_SECTION)


def _plan_items(lines: list[str]) -> list[str]:
    """Пункты плана — закрытые и открытые."""
    bounds = _section_bounds(lines, CHECKLIST_SECTION)
    if not bounds:
        return []
    start, end = bounds
    return [lines[i] for i in range(start + 1, end)
            if re.match(r"^\s*-\s*\[[ xX]\]", lines[i])]


def set_size(tasks_dir: Path, task_id: str, value: str,
             agent: str | None = None) -> dict:
    """Проставить или снять размер задачи. Как и тип, по маршруту не двигает.

    Пустое значение **снимает оценку** (`size: ~`): оценка наугад хуже её
    отсутствия, и передумать должно быть чем.

    Смена идёт в хронологию: «взял как M, оказалось XL» объясняет ход работы
    следующей сессии. Повтор того же значения событием не считается.
    """
    path = find_task_file(Path(tasks_dir), task_id)
    if path is None:
        return {"ok": False, "error": f"Файл задачи не найден: {task_id}"}
    value = (value or "").strip().upper()
    if value and value not in TASK_SIZES:
        return {"ok": False,
                "error": f"Неизвестный размер задачи: {value} "
                         f"(допустимо: {', '.join(TASK_SIZES)})"}
    was = str(_read_meta(path).get("size", "") or "").strip().upper()
    was = was if was in TASK_SIZES else ""
    _set_fields(path, {"size": value or "~"})
    if value != was:
        note_event(tasks_dir, task_id,
                   SIZE_TEXT.format(now=value or "не указан",
                                    was=was or "не указан"), agent)
    return {"ok": True, "task": task_id.strip().upper(), "size": value,
            "label": TASK_SIZES[value]["label"] if value else "не указан",
            # Крупная работа без плана — повод позвать к нему, а не требование
            "hint": _plan_hint(path, value)}


DUE_FIELD = "due"


def parse_due_input(value: str, today: "date | None" = None) -> "date | None":
    """Дата или целое число дней, недель, месяцев от локального сегодня.

    Копия в backend/due_input.py и автономном set_status.py: синхронность
    проверяют общие календарные примеры в test_due_input.py.
    """
    value = (value or "").strip().lower()
    try:
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            return date.fromisoformat(value)
        match = re.fullmatch(
            r"([0-9]+)\s+(день|дня|дней|неделя|недели|недель|месяц|месяца|месяцев)",
            value,
        )
        if not match:
            return None
        count = int(match.group(1))
        unit = match.group(2)
        base = today or date.today()
        if unit.startswith("месяц"):
            year, month = divmod(base.year * 12 + base.month - 1 + count, 12)
            month += 1
            return date(year, month, min(base.day, monthrange(year, month)[1]))
        return base + timedelta(days=count * (7 if unit.startswith("недел") else 1))
    except (ValueError, OverflowError):
        return None


def parse_due(value: str) -> "date | None":
    """Разобрать срок. None — значение непригодно, «» — снятие (проверяют до вызова).

    Формат один — `ГГГГ-ММ-ДД`. Времени у срока нет: оно нужно редко, а два вида
    значения расползлись бы по текстам, сравнениям и форматированию.
    """
    try:
        return date.fromisoformat((value or "").strip())
    except ValueError:
        return None


def due_left(value: str, today: "date | None" = None) -> "int | None":
    """Сколько дней осталось до срока: 0 — сегодня, отрицательное — просрочен.

    Считается по календарным дням локального пояса машины: у срока нет времени,
    и «осталось 0.4 дня» ничего не значило бы.
    """
    due = parse_due(value)
    if due is None:
        return None
    return (due - (today or date.today())).days


def set_due(tasks_dir: Path, task_id: str, value: str,
            agent: str | None = None) -> dict:
    """Проставить или снять срок задачи. По маршруту не двигает.

    Пустое значение **снимает срок** (`due: ~`): задача без срока — норма, и
    передумать должно быть чем. Перенос идёт в хронологию: «двигали дважды»
    объясняет ход работы лучше, чем одна нынешняя дата во frontmatter.
    """
    tasks_dir = Path(tasks_dir)
    path = find_task_file(tasks_dir, task_id)
    if path is None:
        return {"ok": False, "error": f"Файл задачи не найден: {task_id}"}
    value = (value or "").strip()
    parsed = parse_due_input(value) if value else None
    if value and parsed is None:
        return {"ok": False,
                "error": f"Не разобрал срок: {value}. Нужна дата ГГГГ-ММ-ДД или число и единица: 2 дня, 3 недели, 1 месяц."}
    value = parsed.isoformat() if parsed else ""
    was = _one_line(_read_meta(path).get(DUE_FIELD))
    was = "" if was == EMPTY else was
    _set_fields(path, {DUE_FIELD: value or EMPTY})
    if value != was:
        note_event(tasks_dir, task_id,
                   DUE_TEXT.format(now=value or "не указан",
                                   was=was or "не указан"), agent)
    return {"ok": True, "task": task_id.strip().upper(), "due": value,
            "left": due_left(value) if value else None}


def due_slice(tasks_dir: Path, horizon: int = 7) -> dict:
    """Что горит и что просрочено — срез по срокам, а не грепом по файлам.

    `horizon` — сколько дней вперёд считать «горит». Завершённые и отменённые
    задачи в срез не идут: срок у них смысла не имеет.
    """
    tasks_dir = Path(tasks_dir)
    cfg = load_config(tasks_dir)
    pipeline = pipeline_of(cfg)
    closed = {st["key"] for st in pipeline if st.get("offramp")} | {pipeline[-1]["key"]}
    today = date.today()
    overdue: list[dict] = []
    soon: list[dict] = []
    for path in sorted(tasks_dir.glob("TASK-*.md")):
        meta = _read_meta(path)
        due = _one_line(meta.get(DUE_FIELD))
        if not due or due == EMPTY:
            continue
        left = due_left(due, today)
        if left is None:
            continue
        status = _one_line(meta.get("status"))
        if status in closed:
            continue
        entry = {"id": _one_line(meta.get("id")) or path.stem.split("-")[0],
                 "title": _one_line(meta.get("title")),
                 "status": status, "label": _label_of(pipeline, status),
                 "due": due, "left": left, "file": path.name}
        if left < 0:
            overdue.append(entry)
        elif left <= horizon:
            soon.append(entry)
    overdue.sort(key=lambda e: e["due"])
    soon.sort(key=lambda e: e["due"])
    return {"today": today.isoformat(), "horizon": horizon,
            "overdue": overdue, "soon": soon,
            "total": len(overdue) + len(soon)}


def sizes() -> dict:
    """Каталог размеров задачи: список спрашивают у скрипта, а не помнят."""
    return {"sizes": [{"key": key, **meta} for key, meta in TASK_SIZES.items()]}

def _global_config_path() -> Path:
    """Файл глобального конфига инструмента — общий для всех проектов машины."""
    return Path.home() / ".taskboard" / "config.json"


def assignees() -> dict:
    """Известные исполнители: список общий для всех проектов машины.

    Людей поставка не знает — имена приносит работа, поэтому список открытый и
    пополняется тем, что назначили. Он нужен, чтобы спрашивать «кто занимается
    задачей» с вариантами, а не с чистого листа.
    """
    stored = _read_json(_global_config_path())
    return {"assignees": [str(n) for n in (stored.get("assignees") or [])]}


def _remember_assignee(name: str) -> None:
    """Запомнить имя в глобальном конфиге, если оно новое.

    Читаем-правим-пишем один ключ: остальное в файле принадлежит инструменту, и
    переписывать его целиком отсюда нельзя.
    """
    name = " ".join((name or "").split())
    known = assignees()["assignees"]
    if not name or name in known:
        return
    path = _global_config_path()
    stored = _read_json(path)
    stored["assignees"] = [*known, name]
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(stored, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    except OSError:
        pass  # список подсказок — удобство, а не условие работы


def set_assignee(tasks_dir: Path, task_id: str, value: str,
                 agent: str | None = None, status: str = "") -> dict:
    """Назначить исполнителя задачи или снять назначение (`assignee: ~`).

    Список имён открытый: проверять нечего, кроме пустоты, — зато назначают не
    на каждом этапе. Спрашивает ли этап исполнителя, объявляет пайплайн
    (флаг `assignee`); `status` — этап, на котором задача окажется, если имя
    ставят вместе с переводом.

    **Снятие разрешено везде**: задачу могли перенести с этапа проверки, и
    застрявшее имя надо чем-то убирать.
    """
    tasks_dir = Path(tasks_dir)
    path = find_task_file(tasks_dir, task_id)
    if path is None:
        return {"ok": False, "error": f"Файл задачи не найден: {task_id}"}
    value = " ".join((value or "").split())
    cfg = load_config(tasks_dir)
    pipeline = pipeline_of(cfg)
    status = status or _one_line(_read_meta(path).get("status"))
    if value and not entry_requirements(pipeline, status):
        return {"ok": False,
                "error": f"Этап «{_label_of(pipeline, status)}» исполнителя не "
                         f"спрашивает — включить можно в настройках инструмента, "
                         f"галочкой «исполнитель» у статуса"}
    was = _one_line(_read_meta(path).get(ASSIGNEE_FIELD))
    was = "" if was == EMPTY else was
    _set_fields(path, {ASSIGNEE_FIELD: value or EMPTY})
    if value != was:
        note_event(tasks_dir, task_id,
                   ASSIGNEE_TEXT.format(now=value or "не назначен",
                                        was=was or "не назначен"), agent)
        _remember_assignee(value)
    return {"ok": True, "task": task_id.strip().upper(), "assignee": value}


def clear_stall(tasks_dir: Path, task_id: str, agent: str | None = None) -> dict:
    """Снять с задачи и блокировки, и паузу (при переезде в конец маршрута)."""
    path = find_task_file(Path(tasks_dir), task_id)
    if path is None:
        return {"ok": False, "cleared": False}
    state = stall_of(_read_meta(path))
    if not state["stalled"]:
        return {"ok": True, "cleared": False}
    if state["blocked_by"]:
        set_blocked_by(tasks_dir, task_id, [], agent)
    if state["paused"]:
        set_paused(tasks_dir, task_id, "", agent)
    return {"ok": True, "cleared": True,
            "blocked_by": state["blocked_by"], "paused": state["paused"]}


def stalled(tasks_dir: Path) -> dict:
    """Срез «что сейчас стоит и почему» — для агента, как `--queue`.

    Причина простоя лежит во frontmatter, поэтому доску читать незачем.

    Задача с протухшей пометкой из среза не исчезает — пометка-то стоит, и
    снять её кому-то придётся, — но помечена `stale` с объяснением: иначе
    читающий идёт смотреть блокер и обнаруживает, что тот давно закрыт.
    """
    tasks_dir = Path(tasks_dir)
    pipeline = pipeline_of(load_config(tasks_dir))
    tasks = []
    for path in sorted(tasks_dir.glob("TASK-*.md")):
        m = re.match(r"^(TASK-\d+).*\.md$", path.name)
        if not m:
            continue
        try:
            meta = _read_meta(path)
        except OSError:
            continue
        if not stall_of(meta)["stalled"]:
            continue
        state = effective_stall(tasks_dir, meta, pipeline)
        tasks.append({"id": m.group(1).upper(), "title": meta.get("title", ""),
                      "status": meta.get("status", ""), "file": path.name,
                      "blocked_by": state["blocked_by"],
                      "blocked_by_tasks": state["blocked_by_tasks"],
                      "paused": state["paused"],
                      "stale": state["stale"], "stale_reason": state["stale_reason"]})
    return {"total": len(tasks), "tasks": tasks}


# --- НАЧАЛО БЛОКА: требования этапа -----------------------------------------
# Блок обособлен маркерами намеренно: те же правила нужны бэкенду, чтобы рисовать
# долг на карточке, и переносить их туда следует копированием, а не восстановлением
# логики по следам.
#
# Чего механизм НЕ делает: он не гарантирует, что этап выполнен. Доска пропускает
# всегда, HTTP-API открыт, `--waive` существует. Он гарантирует, что этап нельзя
# пройти **молча**: пропуск перестаёт быть режимом умолчания и становится
# поступком — названным и оставившим след.
#
# Две реакции на одно требование: рекомендация статуса (объявлена в CATALOG, в
# конфиге проекта её нет) печатает напоминание, требование из `requires` проекта
# даёт отказ. Слова у них одни и те же — разница в том, состоялся переход или нет.

CONFIRMED_FIELD = "confirmed"
WAIVED_FIELD = "waived"


def _req_list(value) -> list[dict]:
    """Объявления требований из конфига: без `id` требование не существует.

    Идентификатор обязателен, потому что именно он попадает во frontmatter:
    пользовательский текст с запятой внутри рвал бы разбор плоского списка.
    """
    if not isinstance(value, (list, tuple)):
        return []
    return [dict(r) for r in value if isinstance(r, dict) and _one_line(r.get("id"))]


def parse_req_ids(value) -> list[str]:
    """Идентификаторы требований из поля frontmatter — как их написал человек.

    Отдельно от `parse_ids`: тот приводит к верхнему регистру, потому что разбирает
    `TASK-NNN`. Идентификатор требования человек пишет в конфиге строчными, и в
    файле задачи он обязан выглядеть так же — иначе конфиг и данные читаются как
    разные вещи. Сравнение при этом регистронезависимое.
    """
    if isinstance(value, (list, tuple, set)):
        value = ", ".join(str(v) for v in value)
    out: list[str] = []
    for part in re.split(r"[,\s]+", str(value or "")):
        part = part.strip()
        if not part or part == EMPTY or part.lower() in [o.lower() for o in out]:
            continue
        out.append(part)
    return out


def format_req_ids(ids) -> str:
    """Значение поля из списка идентификаторов (пустой список — «~»)."""
    ids = parse_req_ids(ids)
    return ", ".join(ids) if ids else EMPTY


def requirement_text(req: dict) -> str:
    """Голая формулировка требования, как её написал человек в конфиге.

    По смыслу это утверждение о выполненном («проверку подтвердил человек»),
    поэтому в комментариях она стоит сама по себе, без служебного префикса.
    """
    return _one_line(req.get("ask") or req.get("name") or req.get("id"))


def requirement_wording(req: dict) -> str:
    """Как требование называется в отказе и напоминании: текст плюс идентификатор.

    Идентификатор здесь обязателен — им гасят требование (`--confirm <id>`), и
    отказ, не назвавший его, заставляет лезть в конфиг.
    """
    return f"«{requirement_text(req)}» ({_one_line(req.get('id'))})"


def requirement_names(cfg: dict, pipeline: list[dict], ids: list[str]) -> list[str]:
    """Формулировки требований по идентификаторам — для строк, которые читает человек.

    Нет объявления — остаётся идентификатор: врать нечем.
    """
    out = []
    for req_id in ids:
        req = requirement_by_id(cfg, pipeline, req_id)
        out.append(requirement_text(req) if req else req_id)
    return out


def requirement_by_id(cfg: dict, pipeline: list[dict], req_id: str) -> dict | None:
    """Найти объявление требования по идентификатору — где бы оно ни стояло.

    Нужно там, где показать надо формулировку, а на руках только `id`:
    идентификатор — служебное имя, и в тексте, который читает человек, ему не
    место.
    """
    needle = _one_line(req_id).lower()
    for status in [s["key"] for s in pipeline]:
        for req in stage_requirements(cfg, pipeline, status):
            if _one_line(req.get("id")).lower() == needle:
                return req
    return None


def _requirement_kind(req: dict) -> tuple[str, str]:
    """Отпечаток требования: что проверяется и у чего.

    Сопоставлять декларации по `id` нельзя: идентификатор человек придумывает
    сам, и вытеснение по имени заставляло его **угадывать** идентификатор
    рекомендации из каталога — иначе своё требование звучало вторым ритуалом
    (TASK-135). Смысл задают предикат и его параметр; регистр имени секции не
    важен, как и при её поиске в файле.
    """
    return (_one_line(req.get("check")).lower(), _one_line(req.get("name")).lower())


# Исполнитель — требование **входа**, а не выхода: остальные проверки говорят,
# что должно быть сделано, чтобы уйти с этапа, а имя нужно ровно тогда, когда
# задача на этап попала, — иначе всё время, пока она там стоит, неизвестно, кто
# ею занят. Объявить его в `requires` значило бы спросить имя на выходе, то есть
# когда оно уже не нужно.
#
# Декларации в конфиге у него нет: этап объявляет это флагом `assignee` в
# пайплайне (галочка «исполнитель» в настройках инструмента)
ASSIGNEE_FIELD = "assignee"
# `ask` — утверждение о выполненном («исполнитель назначен»): так требования
# читаются в долге и в отказе. `todo` — то же самое указанием, для мест, где
# человеку говорят, что сделать: «уедет с долгом — исполнитель назначен» звучит
# как сообщение о том, что он уже есть
ASSIGNEE_REQUIREMENT = {"id": "assignee", "check": "field", "name": ASSIGNEE_FIELD,
                        "ask": "исполнитель назначен",
                        "todo": "назначить исполнителя"}


def entry_requirements(pipeline: list[dict], status: str) -> list[dict]:
    """Что этап требует на входе. Сейчас это только исполнитель.

    Съезд с маршрута не спрашивает никого: отменённой задачей не занимаются.
    """
    meta = next((s for s in pipeline if s["key"] == status), {})
    if not meta.get("assignee") or meta.get("offramp"):
        return []
    return [dict(ASSIGNEE_REQUIREMENT, mandatory=True, entry=True,
                 stage=status, stage_label=meta.get("label", status))]


def stage_requirements(cfg: dict, pipeline: list[dict], status: str) -> list[dict]:
    """Что этап просит на выходе: объявленное проектом и рекомендованное каталогом.

    `mandatory` — объявлено в `requires` и потому даёт отказ; иначе рекомендация,
    дающая напоминание. Объявленное вытесняет рекомендацию **того же смысла**:
    одно требование не должно звучать дважды, отказом и напоминанием.
    """
    meta = next((s for s in pipeline if s["key"] == status), {})
    # `stage` — чьё это требование. Долг копится с разных этапов, и назвать
    # чужой (тот, откуда задачу двигают) значит соврать в тексте отказа
    stage = {"stage": status, "stage_label": meta.get("label", status)}
    declared = [dict(r, mandatory=True, **stage)
                for r in _req_list((cfg.get("requires") or {}).get(status))]
    seen = {_requirement_kind(r) for r in declared}
    seen |= {_one_line(r.get("id")).lower() for r in declared}
    recommended = [dict(r, mandatory=False, **stage)
                   for r in _req_list(meta.get("recommends"))
                   if _requirement_kind(r) not in seen
                   and _one_line(r.get("id")).lower() not in seen]
    return declared + recommended


def _section_filled(lines: list[str], name: str) -> bool:
    """Есть ли в секции хоть что-то. Не то же, что «секция есть»: пустая секция
    «Изменение для пользователя» — это принятое решение «сказать нечего»."""
    bounds = _section_bounds(lines, name)
    if bounds is None:
        return False
    start, end = bounds
    return any(lines[i].strip() for i in range(start + 1, end))


def requirement_met(req: dict, task_path) -> bool:
    """Выполнено ли требование — по одному лишь файлу задачи.

    Граница жёсткая: ни git, ни сети, ни обхода файловой системы. Долг считается
    для каждой карточки доски, и предикат, лезущий наружу, превращает открытие
    доски в ожидание.

    Неизвестный предикат истинен (fail-open): непонятная декларация не должна
    останавливать работу — про неё скажет валидатор, а не отказ посреди дела.
    """
    path = Path(task_path)
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return True

    check = _one_line(req.get("check"))
    name = _one_line(req.get("name"))
    if check == "section_present":
        return bool(name) and _section_bounds(lines, name) is not None
    if check == "section_filled":
        return bool(name) and _section_filled(lines, name)
    if check == "field":
        return bool(name) and bool(_one_line(_read_meta(path).get(name)))
    if check == "confirm":
        done = [i.lower() for i in parse_req_ids(_read_meta(path).get(CONFIRMED_FIELD))]
        return _one_line(req.get("id")).lower() in done
    return True


def unknown_requirement_ids(cfg: dict, pipeline: list[dict], task_path) -> list[str]:
    """Идентификаторы в `confirmed` / `waived`, которых нет ни у одного требования.

    Движок сравнивает записи с `id` из конфига и **всё незнакомое игнорирует**:
    требование остаётся невыполненным, хотя поле выглядит заполненным. Возврат
    назад такую запись не снимает (снимается только распознанное), и увидеть её
    иначе как чтением конфига нельзя — значит сказать обязан скрипт.

    Известными считаются идентификаторы **всех** этапов маршрута, включая
    рекомендации каталога: задача могла закрыть требование другого этапа раньше,
    и честная запись об этом не мусор.

    Удалять ничего нельзя: запись может быть опечаткой в конфиге, а не в задаче,
    и тогда стёрся бы факт.
    """
    meta = _read_meta(Path(task_path))
    written = parse_req_ids(meta.get(CONFIRMED_FIELD)) + parse_req_ids(meta.get(WAIVED_FIELD))
    if not written:
        return []
    known = {_one_line(r.get("id")).lower()
             for s in pipeline
             for r in stage_requirements(cfg, pipeline, s["key"])}
    seen: list[str] = []
    for value in written:
        if value.lower() not in known and value not in seen:
            seen.append(value)
    return seen


def requirement_applies(req: dict, task_path) -> bool:
    """Относится ли требование к этой задаче — по её типу.

    Часть требований бессмысленна по типу работы: «История коммитов» у
    задачи-обсуждения пуста не по недосмотру, а потому что коммитов там не
    будет никогда. Требование, невыполнимое в принципе, учит списывать и всё
    остальное.

    Хранится **исключение** (`except_types`), а не белый список: новый тип в
    поставке белый список молча перестал бы покрывать — тихая потеря, — а
    исключение молча включит, и это заметно. Нет ключа — требование ко всем
    типам; нет типа у задачи (заведена до появления поля) — тоже.
    """
    skip = req.get("except_types") or req.get("except_type")
    if isinstance(skip, str):
        skip = [skip]
    skip = [_one_line(t).lower() for t in (skip or [])]
    if not skip:
        return True
    return _one_line(_read_meta(Path(task_path)).get("type")).lower() not in skip


def unmet(reqs: list[dict], task_path) -> list[dict]:
    """Требования, ложные сейчас, не списанные и относящиеся к этой задаче."""
    waived = [i.lower()
              for i in parse_req_ids(_read_meta(Path(task_path)).get(WAIVED_FIELD))]
    return [r for r in reqs
            if _one_line(r.get("id")).lower() not in waived
            and requirement_applies(r, task_path)
            and not requirement_met(r, task_path)]


def crossed(pipeline: list[dict], status: str) -> list[str]:
    """Этапы, которые задача уже прошла: строго левее текущего, без съездов.

    В съезде и в терминальном статусе пересечения нет вовсе. Без этих двух
    ограничителей механизм навесил бы долг на всю историю проекта задним числом.
    """
    keys = [s["key"] for s in pipeline]
    if status not in keys:
        return []
    if pipeline[keys.index(status)].get("offramp") or is_terminal(pipeline, status):
        return []
    return [s["key"] for s in pipeline[:keys.index(status)] if not s.get("offramp")]


def move_requirements(cfg: dict, pipeline: list[dict],
                      current: str, target: str) -> list[dict]:
    """Что должно быть закрыто, чтобы задача оказалась в целевом статусе.

    Правило одно: **переход вперёд разрешён, если в целевой позиции долг пуст**.
    Поэтому смотрим не на пересекаемый отрезок, а на **все пройденные этапы** —
    требования всего, что окажется левее цели.

    Так задумано с самого начала: агент, уходя с этапа, видит все незакрытые
    долги предыдущих и гасит их. Считать только отрезок `[исходный … цель)`
    значило бы, что этап, пройденный мимо гейта — рукой на доске, — не проверится
    уже никогда: один перенос мышью снимал бы проверку насовсем и молча, в отличие
    от `--waive`, который хотя бы оставляет строку.

    Не проверяется никогда: движение назад и в съезд. Возврат идёт по маршруту
    правильно, а у задачи в съезде долга нет вовсе.
    """
    keys = [s["key"] for s in pipeline]
    if current not in keys or target not in keys:
        return []
    if pipeline[keys.index(target)].get("offramp"):
        return []
    if keys.index(target) <= keys.index(current):
        return []
    passed = [s["key"] for s in pipeline[:keys.index(target)] if not s.get("offramp")]
    return [r for key in passed for r in stage_requirements(cfg, pipeline, key)]


def reset_confirmations(task_path, cfg: dict, pipeline: list[dict],
                        target: str) -> list[str]:
    """Снять подтверждения этапов, которые задача пройдёт заново. Вернуть снятые.

    Возврат назад — это признание, что этап не закрыт: задача пойдёт по нему
    ещё раз, и подтверждение прошлой итерации к новой не относится. Оставленное,
    оно гасит требование там, где вторая итерация принесла новое — другую
    проверку человеком, другие коммиты, другое знание.

    Подтверждения этапов **левее** цели остаются: их задача заново не проходит.

    `waived` не трогаем. Списание — решение о самом требовании («оно к этой
    задаче не относится»), а не о степени готовности; сбрасывая его, мы заставили
    бы списывать одно и то же на каждом круге, а рутина списаний — главный
    признак того, что механизм неверен.
    """
    path = Path(task_path)
    keys = [s["key"] for s in pipeline]
    if target not in keys:
        return []
    again = [s["key"] for s in pipeline[keys.index(target):] if not s.get("offramp")]
    ids = {_one_line(r.get("id")).lower()
           for key in again for r in stage_requirements(cfg, pipeline, key)}
    if not ids:
        return []

    confirmed = parse_req_ids(_read_meta(path).get(CONFIRMED_FIELD))
    dropped = [i for i in confirmed if i.lower() in ids]
    if dropped:
        kept = [i for i in confirmed if i.lower() not in ids]
        _set_fields(path, {CONFIRMED_FIELD: format_req_ids(kept)})
    return dropped


def _label_of(pipeline: list[dict], status: str) -> str:
    return next((s.get("label", status) for s in pipeline if s["key"] == status), status)


def _requirement_line(req: dict, task_id: str = "") -> str:
    """Строка о невыполненном требовании: чем оно гасится, сказано тут же.

    Идентификатор задачи входит в подсказку: её копируют как есть, а без
    `TASK-NNN` буквальный запуск отвечает «нужен TASK-NNN для --confirm». Имя
    интерпретатора читающий только что набрал сам, номер задачи за него может
    подставить только скрипт.
    """
    how = _confirm_hint(req, task_id) or "сделать и повторить"
    return f"{requirement_wording(req)} — {how}"


def _confirm_hint(req: dict, task_id: str = "") -> str:
    """Чем гасится требование-подтверждение — пустая строка для остальных.

    Отметку делает агент за человека, поэтому подсказка нужна там же, где
    названо требование: слова «проверил, всё ок» приходят в чат, и другого
    сигнала, что их надо записать, у агента нет. Остальные требования закрывает
    сама работа, и советовать по ним нечего.
    """
    if _one_line(req.get("check")) != "confirm":
        return ""
    task = f"{task_id} " if task_id else ""
    return f"отметить: {task}--confirm {_one_line(req.get('id'))} \"как подтвердили\""


def gate_message(task_id: str, pipeline: list[dict], current: str,
                 target: str, blocked: list[dict]) -> str:
    """Текст отказа: что не выполнено, чем гасится и как обойти намеренно.

    Этап называется у каждого требования: долг копится с разных этапов, в том
    числе с пройденных мимо гейта — рукой на доске.
    """
    lines = [f"{task_id} → {target}: не закрыты требования пройденных этапов:"]
    lines += [f"  - {_requirement_line(r, task_id)} "
              f"[{r.get('stage_label') or r.get('stage')}]"
              for r in blocked]
    lines.append(f"Пропустить намеренно: {task_id} --waive <id> --reason \"почему\" "
                 "(останется строкой в комментариях)")
    return "\n".join(lines)


def stage_reminders(pipeline: list[dict], current: str, pending: list[dict],
                    task_id: str = "") -> list[str]:
    """Напоминания о невыполненных рекомендациях — теми же словами, что и отказ.

    Печатается только невыполненное и только на движении вперёд: шум равен тому,
    что не сделано. Это то, чем раньше был обвес скиллов, — но работает у всех,
    включая тех, кто ничего не настраивал.

    Называется **этап требования**, а не покидаемый: долг приходит и с этапов,
    пройденных раньше, и «уходя из „X“» в таком случае врёт про момент —
    человек начинает искать причину не там.
    """
    return [f"этап «{r.get('stage_label') or _label_of(pipeline, current)}» остался "
            f"незакрытым: {_requirement_line(r, task_id)}"
            for r in pending if not r.get("mandatory")]


def stage_announcement(cfg: dict, pipeline: list[dict], status: str,
                       task_path=None, task_id: str = "") -> str:
    """Что этап потребует на выходе — сказанное при входе в него.

    Требование, о котором узнают в момент отказа, выглядит придиркой; то же
    самое, сказанное на входе, — условием работы.

    Задача известна — требования, к её типу не относящиеся, не называются:
    обещать то, чего не спросят, хуже, чем молчать.

    У требований-подтверждений названо и то, чем они гасятся: человек говорит
    «проверил» посреди этапа, а не при уходе с него, — на выходе подсказка
    опоздает.

    Рекомендации каталога называются наравне с объявленными, но своими словами:
    иначе проект, ничего не объявлявший, узнавал бы имя требования только из
    напоминания при уходе — то есть уже после момента, — и агенту оставалось бы
    угадывать его. Угаданное мимо каталога ничего не гасит и оседает мусором.
    """
    reqs = stage_requirements(cfg, pipeline, status)
    if task_path is not None:
        reqs = [r for r in reqs if requirement_applies(r, task_path)]
    parts = []
    label = _label_of(pipeline, status)
    for mandatory, what in ((True, "требует на выходе: "), (False, "на выходе ждёт: ")):
        said = [_announced(r, task_id) for r in reqs
                if bool(r.get("mandatory")) is mandatory]
        if said:
            # Этап называется один раз: во второй части он тот же самый
            lead = what if parts else f"этап «{label}» {what}"
            parts.append(lead + "; ".join(said))
    return ", ".join(parts)


def _announced(req: dict, task_id: str) -> str:
    """Требование в анонсе: формулировка и — у подтверждений — чем гасится."""
    hint = _confirm_hint(req, task_id)
    return f"{requirement_wording(req)} — {hint}" if hint else requirement_wording(req)


def task_debt(tasks_dir, task_id: str, cfg: dict | None = None) -> dict:
    """Долг задачи в её нынешнем положении.

    Долг **вычисляется, а не хранится**: хранимое производное поле разъезжается
    молча и переживает честный возврат через ревью, где списывать нечего.
    """
    tasks_dir = Path(tasks_dir)
    path = find_task_file(tasks_dir, task_id)
    if path is None:
        return {"ok": False, "error": f"Файл задачи не найден: {task_id}"}
    cfg = load_config(tasks_dir) if cfg is None else cfg
    pipeline = pipeline_of(cfg)
    status = current_status(tasks_dir, task_id) or ""
    reqs = [r for key in crossed(pipeline, status)
            for r in stage_requirements(cfg, pipeline, key)]
    # Плюс то, что спрашивает нынешний этап на входе: незаполненный исполнитель —
    # долг сразу, пока задача на этапе стоит, а не при попытке уйти с него
    reqs += entry_requirements(pipeline, status)
    pending = unmet(reqs, path)
    return {"ok": True, "task": task_id, "status": status,
            "debt": [r for r in pending if r.get("mandatory")],
            "recommended": [r for r in pending if not r.get("mandatory")]}


def markable_requirements(cfg: dict, pipeline: list[dict], check: str = "") -> list[dict]:
    """Требования маршрута, которые вообще можно отметить, — без повторов.

    Идентификатор человек придумывает сам, и опечатка в нём неотличима от
    честной записи: перечислить known — единственный способ показать разницу.
    `check` сужает список до одного предиката (подтверждают только `confirm`).
    """
    seen: set[str] = set()
    out: list[dict] = []
    for status in [s["key"] for s in pipeline]:
        for req in stage_requirements(cfg, pipeline, status):
            req_id = _one_line(req.get("id")).lower()
            if not req_id or req_id in seen:
                continue
            if check and _one_line(req.get("check")) != check:
                continue
            seen.add(req_id)
            out.append(req)
    return out


def _markable_hint(cfg: dict, pipeline: list[dict], check: str, what: str) -> str:
    """Хвост отказа: что вместо этого можно отметить."""
    known = markable_requirements(cfg, pipeline, check)
    if not known:
        return f"{what} в этом проекте нечего: таких требований в маршруте нет"
    return f"{what} можно: {'; '.join(requirement_wording(r) for r in known)}"


def _mark_requirement(tasks_dir, task_id: str, field: str, req_id: str,
                      text: str, agent: str | None, what: str | None,
                      check: str = "", by_lead: bool = False) -> dict:
    """Записать факт (подтверждение или списание) и оставить строку в комментариях.

    Во frontmatter идёт только идентификатор — плоским списком, как `blocked_by`.
    Человеческая причина живёт в «Комментариях» со временем из системы: она
    нужна тому, кто придёт к задаче позже, а не механизму.

    **Отмечается только объявленное требование.** Запись фиксирует факт о
    конкретном требовании маршрута; идентификатор, которого там нет, — опечатка,
    и принятая молча она даёт строку в хронологии о том, чего никто не делал.
    Зеркало `backend/requirements.py`.
    """
    tasks_dir = Path(tasks_dir)
    path = find_task_file(tasks_dir, task_id)
    if path is None:
        return {"ok": False, "error": f"Файл задачи не найден: {task_id}"}
    req_id = _one_line(req_id)
    if not req_id:
        return {"ok": False, "error": "Нужен идентификатор требования"}
    text = _one_line(text)
    if not text:
        return {"ok": False,
                "error": f"«{req_id}»: без объяснения не выполняется — причина "
                         f"остаётся в файле для того, кто придёт позже"}

    cfg = load_config(tasks_dir)
    pipeline = pipeline_of(cfg)
    req = requirement_by_id(cfg, pipeline, req_id)
    doing = "Списать" if what else "Подтвердить"
    if req is None:
        return {"ok": False,
                "error": f"«{req_id}»: такого требования в маршруте нет. "
                         f"{_markable_hint(cfg, pipeline, check, doing)}"}
    # Предикат `confirm` означает «человек сказал»; остальные закрываются
    # работой, и словом их не закрыть — в отличие от списания, которое обходит
    # любое требование, потому и требует причины
    if check and _one_line(req.get("check")) != check:
        return {"ok": False,
                "error": f"«{req_id}»: закрывается работой, а не решением — "
                         f"подтверждать нечем. "
                         f"{_markable_hint(cfg, pipeline, check, doing)}"}

    # Повтор ничего не меняет — и писать о нём нечего: событие было одно, а
    # вторая одинаковая строка засоряет хронологию, ради которой комментарии и ведут
    ids = parse_req_ids(_read_meta(path).get(field))
    if req_id.lower() in [i.lower() for i in ids]:
        return {"ok": True, "task": task_id, "id": req_id, "already": True, "note": ""}

    # В строке — формулировка требования, а не его идентификатор: комментарии
    # читает человек, и служебное имя ему ничего не говорит. Для подтверждения
    # префикса нет вовсе — формулировка сама им является («проверку подтвердил
    # человек»), и «подтверждено: проверку подтвердил человек» было тавтологией
    named = requirement_text(req)
    if by_lead:
        # Формулировка утверждает, что проверил человек, поэтому здесь она только цитируется
        named = f"требование «{named}» закрыл ведущий по поручению пользователя"
    line = f"{named} — {text}" if what is None else f"{what}: {named} — {text}"
    note = add_note(tasks_dir, task_id, line, agent=agent)
    if not note.get("ok"):
        return note

    ids.append(req_id)
    _set_fields(path, {field: format_req_ids(ids)})
    return {"ok": True, "task": task_id, "id": req_id, "already": False,
            "note": note["note"]}


def _unmark_requirement(tasks_dir, task_id: str, field: str, req_id: str,
                        agent: str | None, what: str) -> dict:
    """Снять факт (подтверждение или списание) и оставить строку в комментариях.

    Пустой `req_id` снимает все. Причина здесь не спрашивается: списание требовало
    её как обход, а снятие — возврат к честному состоянию, объяснять нечего.

    Снятие такое же решение, как сам факт, поэтому оно тоже громкое: молчаливое
    неотличимо от того, что списания и не было.
    """
    tasks_dir = Path(tasks_dir)
    path = find_task_file(tasks_dir, task_id)
    if path is None:
        return {"ok": False, "error": f"Файл задачи не найден: {task_id}"}

    current = parse_req_ids(_read_meta(path).get(field))
    req_id = _one_line(req_id)
    if req_id:
        removed = [i for i in current if i.lower() == req_id.lower()]
    else:
        removed = list(current)
    if not removed:
        return {"ok": True, "task": task_id, "removed": []}

    cfg = load_config(tasks_dir)
    named = requirement_names(cfg, pipeline_of(cfg), removed)
    note = add_note(tasks_dir, task_id, f"{what}: {'; '.join(named)}", agent=agent)
    if not note.get("ok"):
        return note

    kept = [i for i in current if i not in removed]
    _set_fields(path, {field: format_req_ids(kept)})
    return {"ok": True, "task": task_id, "removed": removed, "note": note["note"]}


def unwaive_requirement(tasks_dir, task_id: str, req_id: str = "",
                        agent: str | None = None) -> dict:
    """Снять списание: требование снова считается — и снова попадёт в долг."""
    return _unmark_requirement(tasks_dir, task_id, WAIVED_FIELD, req_id, agent,
                               "снято списание")


def unconfirm_requirement(tasks_dir, task_id: str, req_id: str = "",
                          agent: str | None = None) -> dict:
    """Снять подтверждение, не двигая задачу.

    Возврат назад по маршруту снимает подтверждения сам, но это грубый
    инструмент: он меняет статус. Подтвердили преждевременно — снимается точечно.
    """
    return _unmark_requirement(tasks_dir, task_id, CONFIRMED_FIELD, req_id, agent,
                               "снято подтверждение")


def confirm_requirement(tasks_dir, task_id: str, req_id: str, text: str,
                        agent: str | None = None, *, by_lead: bool = False) -> dict:
    """Отметить требование выполненным: подтверждение — тоже факт, не суждение.

    by_lead — принял ведущий по поручению пользователя, и строка говорит это прямо.
    """
    return _mark_requirement(tasks_dir, task_id, CONFIRMED_FIELD, req_id, text,
                             agent, None, check="confirm", by_lead=by_lead)


def waive_requirement(tasks_dir, task_id: str, req_id: str, reason: str,
                      agent: str | None = None) -> dict:
    """Списать требование — единственный легальный обход, громкий и со следом."""
    return _mark_requirement(tasks_dir, task_id, WAIVED_FIELD, req_id, reason,
                             agent, "списано")


# --- КОНЕЦ БЛОКА: требования этапа ------------------------------------------


# --- Конец работы над задачей -----------------------------------------------
# Правило «финализируй скиллом» записано в правилах проекта и не срабатывает:
# напоминание, лежащее вдали от места действия, проигрывает контексту, который
# «вроде бы уже есть». Работает то, что сказано в момент операции, — поэтому
# говорит сам скрипт.


def work_done_status(cfg: dict, pipeline: list[dict],
                     task_type: str = "") -> str | None:
    """Статус, в котором кончается работа автора над задачей.

    Это не обязательно терминальный статус. С релизным хвостом задача уходит
    в пул готового, а конец маршрута наступает при выпуске — когда её закрывает
    релизный скилл, а автор давно забыл детали. Но у части проектов хвоста нет
    вовсе, и работа кончается именно в терминальном статусе.

    Имена не подставляем, правило выводится из конфига: задана цель подготовки
    текстов (`actions.release_draft`) — работа кончается перед ней; не задана —
    в последнем статусе маршрута.

    Вид работы, который не выпускают, хвоста не проходит вовсе: работа над ним
    кончается в терминальном статусе, как в проекте без хвоста. Иначе хвосты
    задачи спрашивались бы в пуле готового — там, где обсуждение не появится
    никогда, то есть не спрашивались бы вообще.
    """
    keys = [s["key"] for s in pipeline if not s.get("offramp")]
    if not keys:
        return None
    draft = actions_of(cfg, pipeline).get("release_draft")
    if draft in keys and not skips_release(task_type):
        i = keys.index(draft)
        if i > 0:
            return keys[i - 1]
    return keys[-1]


# Каждый момент маршрута ведёт свой скилл, и обход скилла прямым вызовом скрипта
# найден трижды подряд (TASK-189): терялись то оценка, то знание и хвосты, то
# сверка коммитов и разблокированные. Три одинаковые заплаты означали нехватку
# общего правила, а не три особых случая, поэтому карта здесь одна.
#
# Слова-триггеры в описании скилла этому не противостоят: описание срабатывает,
# когда человек формулирует запрос его словами, а агент с заученным маршрутом
# команд идёт коротким путём. Зато скрипт он зовёт неизбежно — там и встречаем.
# Отказ на переходе, у которого есть свой скилл. Обойти можно (`--manual`), но
# громко и с причиной — тем же приёмом, что отмена требует `--reason`, а
# требование этапа списывается через `--waive`. Смысл не в защите: подделать
# `--via` ничего не стоит, — а в том, что молчаливый пропуск становится выбором
GATE_TEXT = ("этот переход делает скилл {skill}: позовите его — или, если "
             "двигаете вручную, назовите причину: {task} {target} "
             "--manual \"почему\"")
FOREIGN_VIA_TEXT = ("этот переход делает скилл {skill}, а не {via}: позовите "
                    "его — или, если двигаете вручную, назовите причину: "
                    "{task} {target} --manual \"почему\"")
MANUAL_TEXT = "перевод вручную, мимо скилла {skill}: {reason}"
START_SKILL = "start-task"
HANDOFF_SKILL = "handoff-task"
FIX_SKILL = "fix-task"
FINALIZE_SKILL = "finalize-task"
RELEASE_SKILL = "release"


def moment_skill(cfg: dict, pipeline: list[dict], from_status: str | None,
                 target: str, task_type: str = "") -> str:
    """Какой скилл отвечает за этот момент маршрута — строкой для агента.

    Карта выводится из `actions`, а не из имён статусов: у каждого проекта свой
    маршрут, и зашитое имя неверно для половины пользователей.

    Строка одна и шагов скилла не пересказывает: длинную инструкцию пролистают,
    и обесценятся заодно соседние строки. Она звучит и у того, кто скилл вызвал,
    — проверить это скрипт не может, а молчать «на всякий случай» значит молчать
    ровно там, где нужнее.

    Момент, у которого своего скилла нет (возврат мимо рабочего статуса,
    постановка в очередь), остаётся без имени: назвать не тот скилл хуже, чем
    не назвать никакого.
    """
    keys = [s["key"] for s in pipeline]
    if target not in keys:
        return ""
    actions = actions_of(cfg, pipeline)
    work = actions.get("start")
    here = keys.index(target)
    there = keys.index(from_status) if from_status in keys else None
    offramp = bool(pipeline[here].get("offramp"))

    if target == work and not offramp:
        # Возврат в работу — это доработка после чужих замечаний, а не старт
        return (FIX_SKILL if there is not None and there > here else START_SKILL)
    if _is_handoff(cfg, pipeline, from_status, target):
        return HANDOFF_SKILL
    if _in_release_tail(cfg, pipeline, target, task_type):
        # За концом работы задачу ведёт уже выпуск, и финализировать там нечего.
        # У работы, которую не выпускают, этой ветки нет: её маршрут кончается
        # терминальным статусом, и закрывает её та же финализация
        return RELEASE_SKILL
    if offramp:
        # Съезд ведёт та же финализация: причину отмены спрашивает она
        return FINALIZE_SKILL
    if target == actions.get("pick"):
        # Постановка в очередь — приоритизация, а не продвижение задачи: работы
        # за ней не стоит и финализировать нечего. Момент идёт до всякого скилла
        # и своего не имеет, поэтому здесь молчим, откуда бы в очередь ни пришли
        return ""
    if there is None or here > there:
        return FINALIZE_SKILL
    return ""


# Скиллы, которые ведут моменты маршрута. `--via` с одним из них на чужом
# моменте — не источник, а подмена: возврат с проверки под `start-task` проходил
# гейт и терял всё, ради чего возврат ведёт `fix-task`. Скилл вне карты (ревью)
# момента не подменяет — он сам зовёт скрипт на своём шаге
ROUTE_SKILLS = (START_SKILL, HANDOFF_SKILL, FIX_SKILL, FINALIZE_SKILL, RELEASE_SKILL)

TRANSITION_LINE_RE = re.compile(
    r"^- \*\*\d{4}-\d{2}-\d{2} \d{2}:\d{2}\*\* · [^·]+ · "
    r"(?P<from>[^·→,:«»]+) → (?P<to>[^·→,:«»]+)$")


def was_past_work(cfg: dict, pipeline: list[dict], task_path) -> bool:
    """Уходила ли задача дальше рабочего статуса — по истории переводов.

    Возврат в работу бывает и в два шага: назад в очередь (своего скилла у
    этого момента нет), а оттуда вход слева — неотличимый по статусам от
    первого старта. Отличает его история: работу уже сдавали.

    Строки переводов пишут оба пути — скрипт и доска, — а статусы в них названы
    подписями. Подпись, которой в маршруте нет (статус переименовали), не
    считается: гадать по ней хуже, чем промолчать.
    """
    work = actions_of(cfg, pipeline).get("start")
    keys = [s["key"] for s in pipeline]
    if work not in keys:
        return False
    here = keys.index(work)
    index = {}
    for i, s in enumerate(pipeline):
        if s.get("offramp"):
            continue
        index[str(s["key"]).lower()] = i
        index[str(s.get("label", s["key"])).strip().lower()] = i
    try:
        lines = Path(task_path).read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return False
    bounds = _section_bounds(lines, NOTES_SECTION)
    if not bounds:
        return False
    for line in lines[bounds[0] + 1:bounds[1]]:
        m = TRANSITION_LINE_RE.match(line.strip())
        if not m:
            continue
        for name in (m.group("from"), m.group("to")):
            i = index.get(name.strip().lower())
            if i is not None and i > here:
                return True
    return False


def task_moment_skill(cfg: dict, pipeline: list[dict], task_path,
                      from_status: str | None, target: str) -> str:
    """Скилл момента с учётом самой задачи: её истории и её вида работы.

    История отличает возврат от старта, вид работы — конец её маршрута от
    конца маршрута проекта. Чистая `moment_skill` остаётся для расчёта по
    статусам, когда файла задачи нет.
    """
    owner = moment_skill(cfg, pipeline, from_status, target,
                         task_type_of(task_path))
    if owner == START_SKILL and task_path and was_past_work(cfg, pipeline, task_path):
        return FIX_SKILL
    return owner


# Оценка объёма ставится не при заведении задачи (строить её тогда не на чем) и
# не в конце (там она уже никому не нужна), а при взятии в работу — когда контекст
# изучен. Момент этот агент проходит вызовом скрипта, поэтому пустое поле называем
# здесь: проверяемое проверяем, как незакрытые чекбоксы в конце работы.
SIZE_REMINDER_TEXT = ("размер не оценён — изучите контекст и проставьте: "
                      "{task} --size <ключ>, каталог с пояснениями — --sizes")

# Уход из работы агент узнаёт по перевод статуса — и именно этот признак поглощает
# соседний процесс: коммит, push и MR успевают пройти раньше, чем кто-то вспомнит
# про статус. Поэтому выход описывается **событиями** и говорится на входе: на
# выходе подсказка опоздает к тому, ради чего она есть.
# Про MR тут не говорится намеренно: это словарь опциональной возможности, а
# строку читают все проекты. Коммит и push универсальны и в том же сценарии
# случаются раньше — момент они ловят не хуже
EXIT_RULE_TEXT = ("выход из работы ведёт скилл handoff-task, и выходом считается "
                  "коммит, push или слова человеку «готово, проверьте» — даже "
                  "если статус в этот момент трогать не собирались")


def entry_reminders(task_path: Path, task_id: str, cfg: dict,
                    pipeline: list[dict], target: str) -> list[str]:
    """Что сказать задаче, которую только что взяли в работу.

    Момент — вход в `actions.start`, любым путём: и первый старт, и возврат на
    доработку. Канал один, а строк в нём две природы: проверяемое по данным
    (незаполненная оценка) и правило самого этапа (чем работа кончается).

    Правило выхода говорится **здесь**, а не при уходе: коммит, push и MR
    случаются раньше первого вызова скрипта, и сказанное на выходе опаздывает
    ровно к тому событию, ради которого написано.

    Не гейт: оценку ставят, изучив контекст, — то есть уже после перевода. Отказ
    здесь требовал бы оценки раньше, чем её на чём строить.
    """
    if target != actions_of(cfg, pipeline).get("start"):
        return []
    out: list[str] = []
    try:
        size = str(_read_meta(Path(task_path)).get("size", "") or "").strip().upper()
    except OSError:
        size = ""
    if size not in TASK_SIZES:
        out.append(SIZE_REMINDER_TEXT.format(task=task_id))
    out.append(EXIT_RULE_TEXT)
    return out


# Скрипт видит только собственные вызовы, а коммит, push и запрос на слияние
# проходят мимо него — именно там работа и уезжает наружу, пока задача числится
# в разработке. Заметить это может хук среды; решение принимает скрипт, иначе
# одно правило пришлось бы писать дважды, на JSON и на JS
WORK_HINT_TEXT = ("{tasks} в рабочем статусе. Коммит, push и запрос на слияние — "
                  "признак того, что работа кончилась: передачу ведёт скилл "
                  "handoff-task")


def commit_task_ids(command: str) -> set[str]:
    """Только явный текст сообщений. Файлы и подстановки не исполняем."""
    # Многострочные литералы могут сами содержать кавычки и разделители команд.
    def literal(match):
        return shlex.quote(match["body"])

    command = re.sub(
        r"""(?s)"?\$\(cat\s+<<-?\s*['"]?(\w+)['"]?\s*\n(?P<body>.*?)\n\s*\1\s*\)"?""",
        literal, command)
    command = re.sub(r"""(?s)@(['"])\r?\n(?P<body>.*?)\r?\n\1@""", literal, command)
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    ids = set()
    committing = git = message = False
    try:
        for word in lexer:
            if re.fullmatch(r"[;&|\n]+", word):
                committing = git = message = False
            elif not committing:
                committing = git and word == "commit"
                git = word == "git"
            elif message:
                ids.update(re.findall(r"\bTASK-\d+\b", word.upper()))
                message = False
            elif word == "--":
                committing = False
            elif word == "--message" or re.fullmatch(r"-[asqv]*m", word):
                message = True
            elif match := re.fullmatch(r"(?:--message=|-[asqv]*m)(.+)", word, re.S):
                ids.update(re.findall(r"\bTASK-\d+\b", match[1].upper()))
    except ValueError:
        # Незакрытая кавычка в неизвестном синтаксисе оболочки.
        pass
    return ids


def work_hint(tasks_dir: Path, command: str = "") -> dict:
    """Задачи в рабочем статусе и готовая подсказка для хука среды.

    Пусто — говорить не о чем: работа не идёт, и коммит к ней не относится.

    Подсказка, а не запрет: коммит в середине работы законен, а блокировка учила
    бы её обходить. Дело хука — сказать вслух в момент действия, и только.
    """
    tasks_dir = Path(tasks_dir)
    cfg = load_config(tasks_dir)
    pipeline = pipeline_of(cfg)
    work = actions_of(cfg, pipeline).get("start")
    if not work:
        return {"in_work": [], "hint": ""}

    named = commit_task_ids(command)
    found = []
    for path in sorted(tasks_dir.glob("TASK-*.md")):
        meta = _read_meta(path)
        if str(meta.get("status", "") or "").strip().lower() == work:
            task_id = str(meta.get("id") or "-".join(path.stem.split("-")[:2])).strip().upper()
            if (task_id and (not named or task_id in named)
                    and not effective_stall(tasks_dir, meta, pipeline)["stalled"]):
                found.append(task_id)
    if not found:
        return {"in_work": [], "hint": ""}
    return {"in_work": found,
            "hint": WORK_HINT_TEXT.format(tasks=", ".join(found))}


# Буфер хэндоффа: файл, переживающий переход в новую сессию — в том числе в
# другую среду, где штатного возобновления нет вовсе (у каждой своё хранилище и
# свой внутренний формат). Лежит рядом с задачами: папка уже вне git, а доска и
# валидатор смотрят только `TASK-*.md`.
HANDOFF_FILE = "handoff.md"

# Час — граница доверия, а не удаления: старше него буфер не подставляется молча,
# но содержимое остаётся видно, и решает человек. Считает возраст скрипт, потому
# что время он берёт из системы, а не из памяти агента.
HANDOFF_FRESH_MINUTES = 60

HANDOFF_BUSY = ("предыдущий хэндофф не забрали — переход не состоялся. "
                "Прочитайте его (--handoff-read) или сотрите (--handoff-clear): "
                "дозаписывать и затирать чужое нельзя")


def handoff_path(tasks_dir: Path) -> Path:
    return Path(tasks_dir) / HANDOFF_FILE


def _handoff_body(text: str) -> str:
    """Тело буфера — всё, что ниже шапки."""
    if not text.startswith("---"):
        return text
    end = text.find("\n---", 3)
    if end < 0:
        return ""
    return text[end + 4:].lstrip("\n")


def _handoff_age(written: str) -> int | None:
    """Возраст буфера в минутах; None — время не разобралось."""
    try:
        stamp = datetime.strptime(written.strip(), "%Y-%m-%d %H:%M")
    except (ValueError, AttributeError):
        return None
    return max(int((datetime.now() - stamp).total_seconds() // 60), 0)


def _handoff_task(tasks_dir: Path, task_id: str) -> dict:
    """Названная в буфере задача — с её **сегодняшним** статусом.

    Статус читается в момент чтения, а не хранится в буфере: пока тот лежал,
    задачу могли двинуть, и записанная копия соврала бы. В буфере остаётся то,
    чего нет больше нигде, а состояние доезжает из файла задачи.
    """
    path = find_task_file(Path(tasks_dir), task_id)
    if path is None:
        return {"id": task_id, "found": False, "status": "", "title": "", "file": ""}
    meta = _read_meta(path)
    return {"id": task_id, "found": True,
            "status": str(meta.get("status", "") or ""),
            "title": str(meta.get("title", "") or ""),
            "file": path.name}


def _handoff_transfer(tasks_dir: Path, refs: str | None = None) -> dict:
    caller = _dispatch_caller()
    session = caller["session_id"]
    if (not session or caller["executor"] or caller["harness"] in _UNSUPPORTED_START_HARNESSES
            or _stored_project_config(tasks_dir).get("autonomy_enabled") is not True):
        return {}
    payload = {**caller, "operation": "outgoing" if refs is None else "transfer"}
    if refs is not None:
        source, _, keys = refs.partition(":")
        if not keys or session == source:
            return {}
        payload["items"] = keys.split(",")
    result = {}
    if _dispatch_http(tasks_dir, "transfer", payload, result=result):
        return {}
    if refs is None:
        keys = ",".join(i["key"] for i in result["items"])
        return {"dispatch_refs": f"{session}:{keys}"} if keys else {}
    if result["items"] and all(i["source"] == source for i in result["items"]):
        return {"transfer": {k: result[k] for k in ("items", "target", "token")}}
    return {}


def handoff_read(tasks_dir: Path) -> dict:
    """Что лежит в буфере: возраст, свежесть и тело.

    Чтение ничего не стирает — очистка отдельным вызовом, её делает тот же
    скилл сразу после того, как контекст восстановлен.
    """
    path = handoff_path(tasks_dir)
    if not path.is_file():
        return {"exists": False, "fresh": False, "age_minutes": None, "body": "",
                "written": "", "agent": "", "harness": "", "tasks": []}

    text = path.read_text(encoding="utf-8-sig")
    meta = _read_meta(path)
    age = _handoff_age(str(meta.get("written", "") or ""))
    tasks = [_handoff_task(tasks_dir, part.strip())
             for part in str(meta.get("tasks", "") or "").split(",")
             if part.strip() and part.strip() != "~"]
    return {"exists": True,
            # Неразобранное время — не повод верить буферу: свежесть требует
            # доказательства, а не отсутствия опровержения
            "fresh": age is not None and age < HANDOFF_FRESH_MINUTES,
            "age_minutes": age,
            "written": str(meta.get("written", "") or ""),
            "agent": str(meta.get("agent", "") or ""),
            "harness": str(meta.get("harness", "") or ""),
            "tasks": tasks,
            **_handoff_transfer(tasks_dir, str(meta.get("dispatch_refs", ""))),
            "body": _handoff_body(text),
            "path": str(path)}


def handoff_write(tasks_dir: Path, draft: Path, agent: str = "",
                  harness: str = "", tasks: str = "") -> dict:
    """Записать буфер из черновика, проставив шапку.

    Черновик передаётся путём, а не через stdin: в PowerShell перенаправления
    ввода нет, и `< файл` там не работает.

    Буфер на месте и его не забрали — значит переход не состоялся. Дозаписывать
    в него нельзя (две сессии склеятся в одну кашу), затирать тоже: чужая работа
    исчезнет молча. Отказываем и называем причину.
    """
    tasks_dir = Path(tasks_dir)
    draft = Path(draft)
    existing = handoff_read(tasks_dir)
    if existing["exists"]:
        return {"ok": False, "error": HANDOFF_BUSY,
                "age_minutes": existing["age_minutes"],
                "path": str(handoff_path(tasks_dir))}
    if not draft.is_file():
        return {"ok": False, "error": f"черновик не найден: {draft}"}

    body = draft.read_text(encoding="utf-8-sig").strip()
    if not body:
        return {"ok": False, "error": "черновик пуст — передавать нечего"}
    if refusal := _lost_letters(body):
        return {"ok": False, "error": refusal}

    # Задачи сессии называет агент: какие из них он трогал, знает только он, а
    # рабочий статус этого не заменяет — в разговоре живут и уже сданные, и
    # ждущие выпуска. Не назвал — берём хотя бы те, что в работе: это меньшее
    # приближение, но лучше пустого поля. Статусы здесь не сохраняются: их
    # дочитает `handoff_read` в момент чтения
    named = [part.strip().upper() for part in str(tasks or "").replace(";", ",").split(",")
             if part.strip()]
    tasks_line = named or (work_hint(tasks_dir).get("in_work") or [])
    header = ["---",
              f"written: {datetime.now().strftime('%Y-%m-%d %H:%M')}",
              f"agent: {agent.strip() or '~'}",
              f"harness: {harness.strip() or '~'}",
              f"tasks: {', '.join(tasks_line) if tasks_line else '~'}",
              *(f"{k}: {v}" for k, v in _handoff_transfer(tasks_dir).items()),
              "---", ""]
    path = handoff_path(tasks_dir)
    path.write_text("\n".join(header) + body + "\n", encoding="utf-8")
    return {"ok": True, "path": str(path), "tasks": tasks_line}


def handoff_clear(tasks_dir: Path) -> dict:
    """Стереть буфер. Нечего стирать — это не ошибка, а обычное состояние."""
    path = handoff_path(tasks_dir)
    if not path.is_file():
        return {"ok": True, "existed": False, "path": str(path)}
    path.unlink()
    return {"ok": True, "existed": True, "path": str(path)}


def transition_gate(tasks_dir: Path, task_id: str, target: str,
                    via: str | None, manual: str | None) -> str:
    """Текст отказа, если переход требует назвать источник. Пусто — можно идти.

    **Стоит на агентском пути, а не в данных.** У требований этапа есть
    эквивалент на стороне доски (долг карточки), а здесь его нет и быть не
    может: человек двигает карточки мышью и объяснять это не обязан. Правило
    про то, чем агент зовёт инструмент, — значит его место у интерфейса.

    Гейт молчит там, где скилла нет: момент без своего скилла (возврат мимо
    рабочего статуса) и проект, где окружение не развёрнуто.
    """
    via = _one_line(via)
    if _one_line(manual):
        return ""
    tasks_dir = Path(tasks_dir)
    cfg = load_config(tasks_dir)
    pipeline = pipeline_of(cfg)
    from_status = current_status(tasks_dir, task_id) or ""
    owner = task_moment_skill(cfg, pipeline, find_task_file(tasks_dir, task_id),
                              from_status, target)
    if not owner or not skill_deployed(tasks_dir, owner):
        return ""
    if not via:
        return GATE_TEXT.format(skill=owner, task=task_id.upper(), target=target)
    if via in ROUTE_SKILLS and via != owner:
        return FOREIGN_VIA_TEXT.format(skill=owner, via=via,
                                       task=task_id.upper(), target=target)
    return ""


def skill_deployed(tasks_dir: Path, name: str) -> bool:
    """Лежит ли скилл рядом с проектом.

    Структура задач разворачивается **отдельно** от агентского окружения: папку
    `tasks/` со скриптом копируют в другие репозитории, окружение разворачивают
    кнопкой позже, а скилл можно удалить руками. Требовать вызова того, чего в
    проекте нет, — значит упираться на каждом переходе.

    Раскладок две: одна копия в `.claude/skills`, а в `.opencode/skills` скиллы
    попадают только у проекта без Claude Code.
    """
    root = Path(tasks_dir).parent
    return any((root / harness / "skills" / name / "SKILL.md").is_file()
               for harness in (".claude", ".opencode"))


def _in_release_tail(cfg: dict, pipeline: list[dict], target: str,
                     task_type: str = "") -> bool:
    """Начался ли релизный хвост — то, что ведёт уже выпуск, а не автор задачи.

    Граница та же, по которой считается конец работы (`work_done_status`): цель
    подготовки текстов и всё за ней. Хвоста в проекте нет — нет и границы.

    Нет его и у вида работы, который не выпускают: там, где рекомендация уже
    ведёт задачу мимо хвоста, карта моментов обязана считать так же — иначе
    предложенный шаг закреплён за скиллом, которому эту задачу вести нечем.
    """
    if skips_release(task_type):
        return False
    keys = [s["key"] for s in pipeline if not s.get("offramp")]
    draft = actions_of(cfg, pipeline).get("release_draft")
    if draft not in keys or target not in keys:
        return False
    return keys.index(target) >= keys.index(draft)


def _is_handoff(cfg: dict, pipeline: list[dict], from_status: str | None,
                target: str) -> bool:
    """Отдаёт ли этот переход задачу на проверку.

    Событие — **уход вперёд из статуса, где идёт работа** (`actions.start`, тот
    же ключ, по которому скиллы находят рабочий статус). Возврат назад передачей
    не является: работа не кончилась, а началась заново. Съезд с маршрута — тоже
    не передача, это отмена.
    """
    work = actions_of(cfg, pipeline).get("start")
    if not work or from_status != work:
        return False
    keys = [s["key"] for s in pipeline]
    if work not in keys or target not in keys:
        return False
    if pipeline[keys.index(target)].get("offramp"):
        return False
    return keys.index(target) > keys.index(work)


def _unchecked_boxes(lines: list[str]) -> list[str]:
    """Незакрытые пункты плана задачи.

    Секция необязательна — её заводит агент под конкретную работу. Нет её —
    возвращаем пусто: спрашивать план с того, кто его не вёл, незачем.
    """
    bounds = _section_bounds(lines, CHECKLIST_SECTION)
    if not bounds:
        return []
    start, end = bounds
    out = []
    for i in range(start + 1, end):
        m = re.match(r"^\s*-\s*\[\s\]\s*(.+?)\s*$", lines[i])
        if m:
            out.append(m.group(1))
    return out


def _has_entries(lines: list[str], name: str) -> bool:
    """Есть ли в секции хоть одна строка списка."""
    bounds = _section_bounds(lines, name)
    if not bounds:
        return False
    start, end = bounds
    return any(lines[i].lstrip().startswith("- ") for i in range(start + 1, end))


def _type_has_commits(lines: list[str]) -> bool:
    """Бывают ли коммиты у работы этого типа — по каталогу, а не по списку здесь.

    Тип неизвестен или не назван (задача заведена до появления поля) — считаем,
    что бывают: молчать о пустой секции по недостатку данных нельзя.
    """
    for line in lines[1:]:
        if line.startswith("---"):
            break
        if line.startswith("type:"):
            meta = TASK_TYPES.get(line[len("type:"):].strip())
            return bool(meta.get("commits", True)) if meta else True
    return True


def waiting_on(tasks_dir: Path, task_id: str) -> list[str]:
    """Кто помечен ждущим эту задачу — по их собственным `blocked_by`."""
    task_id = task_id.strip().upper()
    return [t["id"] for t in stalled(tasks_dir)["tasks"]
            if task_id in t["blocked_by"] and t["id"] != task_id]


def _unclosed_plan_text(boxes: list[str]) -> str:
    """Незакрытые пункты плана — первые три поимённо, остальные счётом."""
    shown = ", ".join(f"«{b}»" for b in boxes[:3])
    tail = f" и ещё {len(boxes) - 3}" if len(boxes) > 3 else ""
    return f"незакрытых пунктов плана: {len(boxes)} — {shown}{tail}"


def handoff_reminders(cfg: dict, task_path: Path | None = None) -> list[str]:
    """Что сделать, отдавая задачу на проверку: пока жив контекст работы.

    Отдельный канал от `finish_reminders`, и по единственному критерию —
    **что можно потерять, отложив**. Знание теряется: до конца работы задача
    доезжает и без агента (рукой на доске), и тогда записывать его некому — а
    ухода из рабочего статуса не минует ни одна задача (TASK-137). Остальные
    хвосты наоборот раньше невыполнимы: план работы закрывается вместе с самой
    работой, а коммиты в части процессов идут уже после проверки человеком.

    Про волт можно только напомнить: «стоит ли сохранять знание» — суждение, а
    не проверка. Ничего не запрещает: задача может честно не давать знаний.

    **Сама передача от волта не зависит.** Строка про знание — добавка к моменту,
    а не его причина: проект без волта передаёт задачу так же, и молчать там
    значит не комментировать момент вовсе.
    """
    # Причина не называет, что будет дальше с задачей: строка звучит и при
    # закрытии коротким путём, где дальше не будет ничего. Верное всегда — то,
    # ради чего скилл и нужен
    # Скилл передачи назван строкой момента, которая печатается рядом; здесь —
    # то, чего в ней нет: что именно осталось сделать, раз работа кончилась
    out = ["работа над задачей кончилась — закройте план работы и скажите "
           "человеку, что именно проверять"]
    try:
        lines = Path(task_path).read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        lines = []
    boxes = _unchecked_boxes(lines)
    if boxes:
        out.append(_unclosed_plan_text(boxes))
    if cfg.get("vault"):
        out.append("что выяснилось про проект, сохраните в волт (внутри "
                   "handoff-task — скилл write-vault), пока помните: в следующей "
                   "задаче на ту же тему это не придётся вычитывать заново")
    return out


def finish_reminders(tasks_dir: Path, task_id: str, task_path: Path,
                     cfg: dict) -> list[str]:
    """Что осталось прибрать, раз задача дошла до конца работы.

    Проверяемое — проверяем: незакрытые чекбоксы, пустая история коммитов и
    чужие пометки видны в данных, поэтому о них говорится конкретно. Про волт
    здесь не напоминают — его срок раньше, см. `handoff_reminders`.
    """
    out: list[str] = []

    try:
        lines = Path(task_path).read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        lines = []

    # Про незакрытый план здесь не говорим: он закрывается вместе с работой, и
    # момент у него один — уход из рабочего статуса (`handoff_reminders`)
    if _type_has_commits(lines) and not _has_entries(lines, COMMITS_SECTION):
        out.append(f"секция «{COMMITS_SECTION}» пуста: по строке на коммит "
                   f"задачи — `<short-hash>` и сообщение")

    waiting = waiting_on(tasks_dir, task_id)
    if waiting:
        out.append(f"задачу ждут: {', '.join(waiting)} — свой простой она снимет "
                   f"сама, а их пометки снимают у них: --unblock {task_id.upper()}")
    return out


def describe(tasks_dir: Path, task_id: str | None = None) -> dict:
    """Пайплайн проекта и — для задачи — законные цели перехода.

    Это единственный источник знаний о жизненном цикле для скиллов: они
    выражают намерение (продвинуть, вернуть, взять в работу), а конкретные
    статусы берут отсюда, поэтому не содержат жёстких имён.
    """
    cfg = load_config(Path(tasks_dir))
    pipeline = pipeline_of(cfg)
    out: dict = {
        # `assignee` — спрашивает ли этап исполнителя. Условие «если этап его
        # спрашивает» скиллы проверяют здесь: собранный без признака пайплайн
        # делал его непроверяемым, и агент спрашивал имя там, где оно не нужно
        "pipeline": [{"key": s["key"], "label": s["label"], "section": s["section"],
                      "offramp": bool(s.get("offramp")),
                      "assignee": bool(s.get("assignee"))} for s in pipeline],
        "actions": actions_of(cfg, pipeline),
        "start_route": _start_route(Path(tasks_dir), task_id),
        # Чем проект выпускает версии. Пусто — своего механизма нет, скилл
        # выпуска доводит подготовку и останавливается, а не гадает
        "release_script": (cfg.get("release_script") or "").strip(),
        # Куда коммитится проверенное. Пусто — схема выключена, выпуск идёт
        # из текущей ветки целиком
        "integration_branch": (cfg.get("integration_branch") or "").strip(),
    }
    if task_id:
        status = current_status(Path(tasks_dir), task_id)
        path = find_task_file(Path(tasks_dir), task_id)
        task_type = str((_read_meta(path).get("type") if path else "") or "")
        out["task"] = task_id
        out["current"] = status
        out["type"] = task_type
        out.update(directions(pipeline, status or "", task_type, cfg))
        # Долг по каждой цели — тем же вызовом, которым скилл и так спрашивает
        # маршрут: второй команде «а можно ли туда» взяться неоткуда
        blocked: dict[str, list[dict]] = {}
        if path is not None:
            for target in out.get("forward", []):
                rest = unmet(move_requirements(cfg, pipeline, status or "", target), path)
                stopping = [r for r in rest if r.get("mandatory")]
                if stopping:
                    blocked[target] = stopping
            if cfg.get("autonomy_enabled") is not True:
                workspace = _workspace_guidance(Path(tasks_dir), task_id)
                if workspace:
                    out["workspace"] = workspace
        out["blocked"] = blocked
    return out


def _read_dispatch_row(query: str, tasks_dir: Path, task_id: str) -> dict | None:
    import sqlite3
    from contextlib import closing

    path = Path.home() / ".taskboard" / "dispatch.sqlite3"
    if not path.is_file():
        return None
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute(query, (str(tasks_dir.resolve()), task_id.upper())).fetchone()
            return dict(row) if row else None
    except sqlite3.Error as exc:
        # У диспетчера прежней версии таблицы может не быть.
        if "no such table" not in str(exc):
            raise
        return None


def _read_workspace(tasks_dir: Path, task_id: str) -> dict | None:
    return _read_dispatch_row("""
        SELECT cwd, branch, phase FROM dispatch_workspaces
        WHERE tasks_dir = ? AND task_id = ?
    """, tasks_dir, task_id)


_SESSION_VARIABLES = (("codex", "CODEX_SESSION_ID"), ("codex", "CODEX_THREAD_ID"),
                      ("claude", "CLAUDE_CODE_SESSION_ID"), ("opencode", "OPENCODE_SESSION_ID"))


def _dispatch_caller() -> dict:
    """Адрес текущего чата.

    Исполнителю его явно задаёт Taskmark: остальные переменные процесс мог
    унаследовать от чата, из которого запущен.
    """
    address = os.environ.get("TASKMARK_EXECUTOR")
    if address:
        harness, _, session = address.partition(":")
        return {"harness": harness, "session_id": session, "executor": True}
    if os.environ.get("CLAUDECODE") and os.environ.get("CLAUDE_CODE_SESSION_ID"):
        return {"harness": "claude", "session_id": os.environ["CLAUDE_CODE_SESSION_ID"], "executor": False}
    for harness, name in _SESSION_VARIABLES:
        if os.environ.get(name):
            return {"harness": harness, "session_id": os.environ[name], "executor": False}
    return {"harness": "codex", "session_id": "", "executor": False}


def _dispatch_session() -> str:
    return _dispatch_caller()["session_id"]


_UNSUPPORTED_START_HARNESSES = {"opencode": "OpenCode"}
_LEAD_HARNESSES = {"codex", "claude"}


def _start_harness(requested: str | None) -> str:
    if requested in {"claude", "opencode"}:
        return requested
    if os.environ.get("TASKMARK_EXECUTOR"):
        return _dispatch_caller()["harness"]
    if os.environ.get("CLAUDECODE") or os.environ.get("CLAUDE_CODE_SESSION_ID"):
        return "claude"
    if os.environ.get("OPENCODE_SESSION_ID"):
        return "opencode"
    return "codex" if _dispatch_session() else ""


def _start_route(tasks_dir: Path, task_id: str | None = None,
                 harness: str | None = None) -> dict:
    harness = _start_harness(harness)
    if _stored_project_config(tasks_dir).get("autonomy_enabled") is not True:
        return {"route": "local", "harness": harness,
                "guidance": "Начните работу в текущем чате по обычным правилам проекта."}
    if harness in _LEAD_HARNESSES:
        task = task_id or "TASK-NNN"
        return {
            "route": "dispatcher", "harness": harness,
            "guidance": f"Для нового поручения сначала вызовите `py tasks/set_status.py dispatch start {task}`. "
                        "Выданное поручение продолжайте в рабочей папке задачи.",
        }
    name = _UNSUPPORTED_START_HARNESSES.get(harness, "этой среды")
    return {
        "route": "blocked", "harness": harness,
        "guidance": f"Автономный запуск из {name} пока недоступен. "
                    "Откройте Codex или Claude Code либо выключите автономный режим и повторите поручение.",
    }


def _start_transition_refusal(tasks_dir: Path, task_id: str, target: str,
                              manual: str | None) -> str:
    """Запрет первого агентского входа в работу, включая прямой вызов скрипта."""
    if _one_line(manual):
        return ""
    route = _start_route(tasks_dir, task_id)
    if route["route"] != "blocked":
        return ""
    cfg = load_config(tasks_dir)
    pipeline = pipeline_of(cfg)
    if target != actions_of(cfg, pipeline).get("start"):
        return ""
    current = current_status(tasks_dir, task_id)
    if current == target:
        return ""
    owner = task_moment_skill(cfg, pipeline, find_task_file(tasks_dir, task_id), current, target)
    return "" if owner == FIX_SKILL else route["guidance"]


def _note_run(tasks_dir: Path, task_id: str) -> dict | None:
    import sqlite3

    session = _dispatch_session()
    if not session:
        return None
    try:
        run = _read_dispatch_row("""
            SELECT id, session_id, source_session_id, kind, state FROM dispatch_runs
            WHERE tasks_dir = ? AND task_id = ? ORDER BY id DESC LIMIT 1
        """, tasks_dir, task_id)
    except (OSError, sqlite3.Error):
        # Комментарий доступен и при недоступном хранилище поручений.
        return None
    # Завершённые состояния совпадают с FINISHED_STATES в backend/dispatch.py.
    if not run or run["kind"] == "local" or run["state"] in ("ready", "failed", "paused", "closed"):
        return None
    if session == run["session_id"]:
        return {"id": run["id"], "role": "исполнитель", "kind": "executor_note"}
    if session == run["source_session_id"]:
        return {"id": run["id"], "role": "ведущий", "kind": "lead_note"}
    return None


def _publish_note(link: dict, text: str, automatic: bool) -> None:
    """Запуск определён до записи карточки. Не переносим заметку в новый запуск."""
    import sqlite3
    from contextlib import closing
    from datetime import timezone

    path = Path.home() / ".taskboard" / "dispatch.sqlite3"
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True)) as db, db:
            db.execute("""
                INSERT INTO dispatch_events (run_id, kind, text, occurred_at)
                VALUES (?, ?, ?, ?)
            """, (link["id"], "script_note" if automatic else link["kind"], text,
                  datetime.now(timezone.utc).isoformat(timespec="microseconds")))
    except (OSError, sqlite3.Error):
        print("[!] Комментарий сохранён в карточке, но журнал поручения недоступен.", file=sys.stderr)


def _agent_note_labels(tasks_dir: Path, link: dict | None) -> str:
    tasks_dir = tasks_dir.resolve()
    # Режим проекта читается отдельно от поручения, как в backend/dispatch.py.
    project = _stored_project_config(tasks_dir)
    mode = "включён" if project.get("autonomy_enabled") is True else "выключен"
    role = link["role"] if link else ""
    return ", ".join(filter(None, (role, f"автономный режим {mode}")))


def _managed_workspace(tasks_dir: Path, task_id: str) -> bool:
    import sqlite3

    try:
        return _read_workspace(tasks_dir, task_id) is not None
    except sqlite3.Error:
        # При недоступной базе проверку перехода всё равно выполняет сервер.
        return True


def _workspace_guidance(tasks_dir: Path, task_id: str) -> dict | None:
    """Подсказки для уже выделенной копии после отключения автономности."""
    import sqlite3

    try:
        workspace = _read_workspace(tasks_dir, task_id)
    except sqlite3.Error:
        return None
    if not workspace:
        return None

    phase = workspace["phase"]
    task_id = task_id.upper()
    if phase in {"delivered", "confirmed"}:
        cleanup = (f"После перевода на следующий этап выполните "
                   f'`py tasks/set_status.py dispatch cleanup {task_id}`.')
        guidance = cleanup
        if phase == "delivered":
            guidance = (
                "Коммит уже записан при сдаче. Приёмку записывает действующий ведущий чат. "
                "После явного подтверждения человека в нём в основной папке отметьте подтверждение этапа, если оно настроено, "
                f'и выполните `py tasks/set_status.py dispatch confirm {task_id} "слова человека"`. '
                f"{cleanup}"
            )
    elif phase in {"working", "preparing", "prepared", "publishing", "published", "ready", "blocked"}:
        guidance = (
            "Продолжайте в указанной папке и ветке по инструкциям исходной сессии из карточки. "
            "Если задача на проверке без подготовленной рабочей версии, верните её через fix-task. "
            f"При возврате на доработку до интеграции используйте "
            f"`py tasks/set_status.py dispatch start {task_id} --local`."
        )
    else:
        return None
    return {**workspace, "guidance": guidance}


DISPATCH_TEXT_LIMIT = 4000  # Столько принимает диспетчер, см. DispatchIn в backend/app.py.


def _dispatch_text(source: str) -> str:
    """Текст команды из файла или стандартного ввода: оболочка портит кавычки и переносы."""
    try:
        data = sys.stdin.buffer.read() if source == "-" else Path(source).read_bytes()
    except OSError as exc:
        raise ValueError(f"Не удалось прочитать {source}: {exc.strerror or exc}") from exc
    # Windows PowerShell сохраняет перенаправленный вывод в UTF-16 с меткой порядка байтов.
    encoding = "utf-16" if data[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig"
    try:
        text = data.decode(encoding).replace("\r\n", "\n").strip()
    except UnicodeDecodeError as exc:
        raise ValueError("Текст не в UTF-8. Сохраните файл в этой кодировке и повторите команду.") from exc
    if not text:
        raise ValueError("Текст пуст, отправлять нечего.")
    if len(text) > DISPATCH_TEXT_LIMIT:
        raise ValueError(f"В тексте {len(text)} символов, можно не больше {DISPATCH_TEXT_LIMIT}. "
                         "Сократите его или сошлитесь на файл в папке проекта.")
    return text


def _dispatch(argv: list[str], *, quiet: bool = False) -> int:
    if argv[:1] == ["transfer"]:
        parser = argparse.ArgumentParser(description="Проверить состав передачи и принять управление в этом чате")
        parser.add_argument("--tasks-dir", type=Path, default=Path(__file__).parent)
        parser.add_argument("--items", help="Ключи поручений и проходов через запятую")
        parser.add_argument("--confirm", default="", help="Код проверенного состава после согласия человека")
        parser.add_argument("--executor", choices=("same", "codex", "claude"), default="",
                            help="исполнитель, которого назвал человек: same — прежний, иначе среда нового")
        args = parser.parse_args(argv[1:])
        return _dispatch_http(args.tasks_dir.resolve(), "transfer", {
            "operation": "transfer", **_dispatch_caller(),
            "items": args.items.split(",") if args.items else None, "confirm": args.confirm,
            "executor_choice": args.executor,
        })
    if argv[:1] == ["queue"]:
        return _dispatch_queue(argv[1:])
    parser = argparse.ArgumentParser(description="Поручение одной задачи локальному исполнителю")
    parser.add_argument("operation", choices=("start", "status", "question", "resolve", "reply", "checked",
                                              "accept", "reconciled", "recheck", "prepare",
                                              "integrate", "delivered", "confirm", "cleanup", "gate",
                                              "cleanup_report", "inbox", "seen", "refresh", "resume",
                                              "return", "withdraw", "replace", "summary", "result", "blocked",
                                              "message"))
    parser.add_argument("task_id", nargs="?")
    parser.add_argument("text", nargs="?", default="")
    parser.add_argument("--text-file", metavar="ПУТЬ",
                        help="взять текст из файла в UTF-8, «-» — из стандартного ввода")
    parser.add_argument("--question-id", default="")
    parser.add_argument("--question-version", type=int)
    parser.add_argument("--request-id", default="")
    parser.add_argument("--run-id", type=int, help="запуск, которому адресован ответ")
    parser.add_argument("--event-id", type=int, help="прочитанное событие ведущего чата")
    parser.add_argument("--executor-session-id", default="", help="сессия исполнителя, которой адресован ответ")
    parser.add_argument("--interrupted", action="store_true",
                        help="добавить к входящим сводку поручений: прошлый ход чата оборвался")
    parser.add_argument("--local", action="store_true", help="выполнить задачу в текущем чате")
    parser.add_argument("--harness", choices=("codex", "claude", "opencode"),
                        help="среда, из которой запрошен запуск задачи")
    parser.add_argument("--executor", choices=("codex", "claude", "same"), default="",
                        help="среда исполнителя, по умолчанию та же, что у ведущего; same отменяет замену")
    parser.add_argument("--model", default="",
                        help="модель исполнителя, как её называет среда; без ключа — из настроек среды")
    parser.add_argument("--effort", default="",
                        help="уровень рассуждений исполнителя, как его называет среда")
    parser.add_argument("--new-executor", action="store_true",
                        help="после согласия человека передать возврат новому исполнителю")
    parser.add_argument("--no-other-chat", action="store_true",
                        help="человек подтвердил, что над возвращаемой задачей не работает другой чат")
    parser.add_argument("--from-release", action="store_true",
                        help="человек согласен вернуть задачу, хотя выпуск с ней может быть уже собран")
    parser.add_argument("--from-lead", action="store_true",
                        help="reply и confirm: решил или принял ведущий, а не человек")
    parser.add_argument("--context", default="", help="краткие договорённости и ссылки по задаче")
    parser.add_argument("--constraints", default="", help="границы работы исполнителя")
    parser.add_argument("--only-task", default="", help="номер задачи, согласованной для запуска")
    parser.add_argument("--tasks-dir", type=Path, default=Path(__file__).parent)
    args = parser.parse_args(argv)
    if args.from_lead and args.operation not in {"reply", "confirm"}:
        parser.error("--from-lead подписывает ответ и приёмку: dispatch reply или dispatch confirm")
    tasks_dir = args.tasks_dir.resolve()
    if args.text_file is not None:
        try:
            if args.text:
                raise ValueError("Укажите текст один раз: в команде или через --text-file.")
            args.text = _dispatch_text(args.text_file)
        except ValueError as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 1
    if refusal := _lost_letters(args.text, args.context, args.constraints):
        print(f"[ERROR] {refusal}", file=sys.stderr)
        return 1
    standalone = False
    if args.operation == "start":
        route = _start_route(tasks_dir, args.task_id, args.harness)
        if route["route"] == "blocked":
            print(f"[ERROR] {route['guidance']}", file=sys.stderr)
            return 1
        standalone = route["route"] == "local"
        if standalone and route["harness"] not in _LEAD_HARNESSES:
            print(json.dumps({"route": "local"}))
            return 0
    if args.operation == "inbox":
        if args.task_id:
            parser.error("входящие читаются для ведущего чата целиком")
        args.task_id = "inbox"
    elif (args.operation, args.task_id) != ("seen", "queue") and (
            not args.task_id or not re.fullmatch(r"TASK-[0-9]{3,}", args.task_id)):
        parser.error("укажите номер задачи TASK-NNN")
    if args.operation == "checked" and (refusal := _stale_full_run(tasks_dir, args.task_id)):
        print(f"[ERROR] {refusal}", file=sys.stderr)
        return 1
    payload = {"operation": args.operation, **_dispatch_caller(), "text": args.text,
               "question_id": args.question_id, "question_version": args.question_version,
               "request_id": args.request_id, "run_id": args.run_id, "event_id": args.event_id,
               "executor_session_id": args.executor_session_id,
               "local": args.local, "interrupted": args.interrupted, "executor_harness": args.executor,
               "new_executor": args.new_executor, "no_other_chat": args.no_other_chat,
               "from_release": args.from_release, "from_lead": args.from_lead, "context": args.context, "constraints": args.constraints,
               "allowed_task_id": args.only_task, "model": args.model, "effort": args.effort}
    return _dispatch_http(tasks_dir, args.task_id, payload, quiet=quiet, standalone=standalone)


def _dispatch_queue(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Ограниченный проход по живой очереди")
    parser.add_argument("operation", choices=("start", "status", "approve", "pause", "resume", "stop", "finish",
                                              "lead-answers", "user-answers"))
    parser.add_argument("text", nargs="?", default="")
    parser.add_argument("--tasks-dir", type=Path, default=Path(__file__).parent)
    parser.add_argument("--mode", choices=("once", "automatic", "confirm"))
    parser.add_argument("--executor", dest="executor_harness", choices=("codex", "claude"), default="",
                        help="среда исполнителя при запуске прохода")
    parser.add_argument("--lead-answers", action="store_true",
                        help="при запуске: пользователь разрешил ведущему отвечать на вопросы исполнителей")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--all", action="store_true", dest="all_tasks", help="вся живая To Do")
    scope.add_argument("--only-task", action="append", dest="allowed_task_ids", default=[],
                       help="разрешённый номер задачи, можно повторять")
    parser.add_argument("--limit", type=int, dest="max_tasks", help="предел числа запусков")
    parser.add_argument("--request-id", default="")
    parser.add_argument("--queue-id", type=int)
    parser.add_argument("--proposal-id", type=int)
    parser.add_argument("--run-id", type=int)
    parser.add_argument("--turn-id", default="")
    parser.add_argument("--context", default="")
    parser.add_argument("--constraints", default="")
    payload = vars(parser.parse_args(argv))
    if refusal := _lost_letters(payload["text"], payload["context"], payload["constraints"]):
        print(f"[ERROR] {refusal}", file=sys.stderr)
        return 1
    tasks_dir = payload.pop("tasks_dir").resolve()
    caller = _dispatch_caller()
    if not caller["session_id"]:
        parser.error("откройте ведущий чат в папке проекта")
    payload.update(caller)
    return _dispatch_http(tasks_dir, "queue/control", payload)


def _dispatch_http(tasks_dir: Path, route: str, payload: dict, *,
                   quiet: bool = False, standalone: bool = False, result: dict | None = None) -> int:
    port = load_config(tasks_dir).get("port", 8765)
    request = Request(f"http://127.0.0.1:{port}/api/dispatch/{route}",
                      data=json.dumps({**payload, "tasks_dir": str(tasks_dir)}).encode("utf-8"), method="POST",
                      headers={"Content-Type": "application/json", "X-Taskmark-Dispatch": "local"})
    try:
        timeout = {"prepare": 90, "integrate": 90, "delivered": 90,
                   "inbox": 5 if payload.get("interrupted") else 2}.get(payload["operation"], 5)
        with urlopen(request, timeout=timeout) as response:
            if result is not None:
                result.update(json.load(response))
            elif not quiet:
                output = response.read().decode("utf-8")
                if payload["operation"] == "question":
                    reply = json.loads(output)
                    if "question_markdown" in reply:
                        if reply["question_markdown"] is not None:
                            print(reply["question_markdown"])
                        else:
                            print("Вопрос уже сохранён. Повторять реплику не нужно.", file=sys.stderr)
                        return 0
                print(output)
    except HTTPError as exc:
        if standalone and exc.code == 404:
            print(json.dumps({"route": "local"}))
            return 0
        print(f"[ERROR] Диспетчер: {exc.read().decode('utf-8', errors='replace')}", file=sys.stderr)
        return 1
    except (OSError, URLError):
        if standalone:
            print(json.dumps({"route": "local"}))
            return 0
        clue = "Сверьте состояние исходным запросом с тем же ID." if route == "queue/control" else (
            "Проверьте поручение в карточке задачи."
        )
        print(f"[ERROR] Ответ Taskmark не получен. {clue}", file=sys.stderr)
        return 1
    return 0


def _run_windows_check(command: list[str], env: dict[str, str], timeout: int | None) -> int:
    """Запустить проверку в своём Windows Job Object вместе с её потомками."""
    import ctypes
    import subprocess
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", BasicLimits),
            ("IoInfo", ctypes.c_ulonglong * 6),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
    ]
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]

    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        limits = ExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        job_object_extended_limit_information = 9
        if not kernel.SetInformationJobObject(job, job_object_extended_limit_information,
                                             ctypes.byref(limits), ctypes.sizeof(limits)):
            raise ctypes.WinError(ctypes.get_last_error())
        # Обёртка ждёт сигнала. В момент запуска команды её потомки уже
        # наследуют Job Object; сторонние процессы туда не попадают.
        # python.exe из venv на Windows может породить настоящий интерпретатор
        # до присоединения процесса к Job Object. Запускаем интерпретатор
        # напрямую и без стартовых модулей проекта.
        worker = [sys._base_executable, "-I", "-S", "-B", str(Path(__file__).resolve()),
                  "_check-child", *command]
        with subprocess.Popen(worker, env=env, stdin=subprocess.PIPE,
                              creationflags=subprocess.CREATE_NEW_PROCESS_GROUP) as process:
            try:
                process_set_quota_and_terminate = 0x0100 | 0x0001
                handle = kernel.OpenProcess(process_set_quota_and_terminate, False, process.pid)
                if not handle:
                    raise ctypes.WinError(ctypes.get_last_error())
                try:
                    if not kernel.AssignProcessToJobObject(job, handle):
                        raise ctypes.WinError(ctypes.get_last_error())
                finally:
                    kernel.CloseHandle(handle)
                process.stdin.write(b"1")
                process.stdin.close()
                return process.wait(timeout=timeout)
            finally:
                kernel.CloseHandle(job)
                job = None
    finally:
        if job:
            kernel.CloseHandle(job)


# Последний успешный полный прогон: отпечаток кода · время · команда
FULL_RUN_FIELD = "full_run"


def _project_root(cwd: Path) -> Path:
    return next((path for path in (cwd, *cwd.parents) if (path / ".git").exists()), cwd)


def _code_fingerprint(root: Path, tasks_dir: Path) -> str | None:
    """Отпечаток всех файлов проекта, которые видит Git, вместе с незакоммиченными.

    Коммит и записи в карточках его не меняют, а любая правка, новый или
    удалённый файл меняют. None — определить код нельзя.
    """
    import shutil
    import subprocess
    import tempfile

    try:
        with tempfile.TemporaryDirectory(prefix="taskmark-index-") as folder:
            index = Path(folder) / "index"

            def git(*args: str) -> str:
                return subprocess.run(
                    ["git", *args], cwd=root, check=True, stdin=subprocess.DEVNULL, capture_output=True,
                    env={**os.environ, "GIT_INDEX_FILE": str(index)},
                    encoding="utf-8", errors="replace").stdout

            source = Path(git("rev-parse", "--absolute-git-dir").strip()) / "index"
            if source.is_file():
                # Копия индекса избавляет Git от чтения неизменённых файлов
                shutil.copy2(source, index)
            git("add", "-A")
            shared = Path(os.path.abspath(tasks_dir))
            name = shared.relative_to(root).as_posix() if shared.is_relative_to(root) else shared.name
            git("rm", "-r", "-f", "-q", "--cached", "--ignore-unmatch", "--", name)
            if any(line.startswith("160000 ") for line in git("ls-files", "-s").splitlines()):
                return None  # правки внутри вложенного репозитория Git здесь не видит
            return git("write-tree").strip()
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _full_run(path: Path) -> tuple[str, str, str] | None:
    parts = _one_line(_read_meta(path).get(FULL_RUN_FIELD)).split(" · ", 2)
    return tuple(parts) if len(parts) == 3 else None


def _stale_full_run(tasks_dir: Path, task_id: str) -> str | None:
    """Почему записанный прогон не подходит для сдачи. Записи нет — не мешаем."""
    import sqlite3

    path = find_task_file(tasks_dir, task_id)
    known = _full_run(path) if path else None
    if not known:
        return None
    try:
        workspace = _read_workspace(tasks_dir, task_id)
    except sqlite3.Error:
        workspace = None
    cwd = Path(workspace["cwd"]) if workspace else Path.cwd()
    code = _code_fingerprint(_project_root(cwd), tasks_dir)
    if code is None or code == known[0]:
        return None
    return (f"Полный прогон от {known[1]} прошёл на другом коде: {known[0][:10]}, сейчас {code[:10]}. "
            f"Повторите его: run-check --task {task_id} -- {known[2]}")


def _run_check(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="set_status.py run-check",
                                     description="Выполнить команду проверок проекта.")
    parser.add_argument("--timeout", type=int, help="Ограничение времени прогона в секундах")
    parser.add_argument("--task", metavar="TASK-NNN",
                        help="Полный прогон перед сдачей задачи: успех запоминается вместе с кодом, "
                             "на том же коде команда не повторяется")
    parser.add_argument("--again", action="store_true",
                        help="Повторить прогон на том же коде, например после смены зависимостей")
    parser.add_argument("--tasks-dir", type=Path, default=Path(__file__).parent, help="Папка задач")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="Команда проекта после --")
    args = parser.parse_args(argv)
    if args.command[:1] != ["--"] or len(args.command) < 2:
        parser.error("укажите команду проекта после --")
    if args.timeout is not None and args.timeout < 1:
        parser.error("--timeout должен быть положительным")
    command = args.command[1:]
    if not args.task:
        return _execute_check(parser, command, args.timeout)

    import subprocess

    tasks_dir, task_id = Path(os.path.abspath(args.tasks_dir)), args.task.upper()
    path = find_task_file(tasks_dir, task_id)
    if path is None:
        parser.error(f"файл задачи не найден: {task_id}")
    root = _project_root(Path.cwd())
    code, line = _code_fingerprint(root, tasks_dir), _one_line(subprocess.list2cmdline(command))
    known = _full_run(path)
    if known and code == known[0] and line == known[2] and not args.again:
        print(f"[OK] Повтор не нужен: эта команда уже прошла {known[1]} на том же коде ({code[:10]}). "
              "Запустить всё равно: --again")
        return 0

    result = _execute_check(parser, command, args.timeout)
    path = find_task_file(tasks_dir, task_id)
    if path is None:
        print("[!] Карточка задачи пропала, прогон не записан.", file=sys.stderr)
    elif result:
        known = _full_run(path)
        if known and known[0] == code:
            _set_fields(path, {FULL_RUN_FIELD: EMPTY})
    elif code is None:
        print("[!] Прогон не записан: не удалось определить код через Git.", file=sys.stderr)
    elif _code_fingerprint(root, tasks_dir) != code:
        print("[!] Прогон не записан: код изменился, пока шли проверки. Запустите команду снова.", file=sys.stderr)
    else:
        when = datetime.now().strftime("%Y-%m-%d %H:%M")
        _set_fields(path, {FULL_RUN_FIELD: f"{code} · {when} · {line}"})
        note_event(tasks_dir, task_id, f"Полный прогон прошёл на коде `{code[:10]}`: `{line}`")
        print(f"[OK] Полный прогон записан в {task_id}: код {code[:10]}.")
    return result


def _execute_check(parser: argparse.ArgumentParser, command: list[str], timeout: int | None) -> int:
    import signal
    import subprocess
    import tempfile
    import time

    root = _project_root(Path.cwd())
    temp_parent = Path(tempfile.gettempdir()).resolve()
    if temp_parent.is_relative_to(root):
        parser.error("укажите системный временный каталог вне рабочей папки проекта")

    try:
        scratch = tempfile.TemporaryDirectory(prefix="taskmark-check-", dir=temp_parent)
        try:
            env = {**os.environ, "TASKMARK_CHECK_DIR": scratch.name, "TMPDIR": scratch.name,
                   "TEMP": scratch.name, "TMP": scratch.name}
            if os.name == "nt":
                return _run_windows_check(command, env, timeout)
            with subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL,
                                  start_new_session=True) as process:
                try:
                    return process.wait(timeout=timeout)
                finally:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
        finally:
            # Windows завершает процессы Job Object асинхронно. Их рабочие
            # каталоги могут быть заняты ещё несколько мгновений.
            deadline = time.monotonic() + 3
            while True:
                try:
                    scratch.cleanup()
                    break
                except PermissionError:
                    if os.name != "nt" or time.monotonic() >= deadline:
                        raise
                    time.sleep(0.05)
    except subprocess.TimeoutExpired:
        print("[ERROR] Время проверки истекло.", file=sys.stderr)
        return 124
    except KeyboardInterrupt:
        return 130
    except OSError as exc:
        print(f"[ERROR] Не удалось выполнить проверку: {exc}", file=sys.stderr)
        return 1


def main() -> None:
    if sys.argv[1:2] == ["dispatch"]:
        _utf8_console()
        raise SystemExit(_dispatch(sys.argv[2:]))
    if sys.argv[1:2] == ["run-check"]:
        _utf8_console()
        raise SystemExit(_run_check(sys.argv[2:]))
    if sys.argv[1:2] == ["_check-child"]:
        import subprocess

        if sys.stdin.buffer.read(1) != b"1":
            raise SystemExit(1)
        try:
            raise SystemExit(subprocess.call(sys.argv[2:], stdin=subprocess.DEVNULL))
        except OSError as exc:
            _utf8_console()
            print(f"[ERROR] Не удалось запустить команду проверки: {exc}", file=sys.stderr)
            raise SystemExit(1)
    _utf8_console()
    parser = argparse.ArgumentParser(description="Сменить статус задачи (файл + доска)")
    parser.add_argument("task_id", nargs="?", help="Идентификатор задачи (TASK-NNN)")
    parser.add_argument("status", nargs="?", help="Новый статус")
    parser.add_argument("--list", action="store_true",
                        help="Показать пайплайн статусов проекта (JSON)")
    # nargs="?" — номер задачи можно дать и позиционно (`TASK-004 --targets`):
    # так выглядят все остальные операции над задачей, и рука тянется туда же
    parser.add_argument("--targets", metavar="TASK-NNN", nargs="?", const="",
                        default=None,
                        help="Законные цели перехода для задачи (JSON)")
    parser.add_argument("--queue", action="store_true",
                        help="Живая очередь доски прямо сейчас (JSON)")
    parser.add_argument("--changelog", metavar="СТАТУС", nargs="?", const="", default=None,
                        help="задачи статуса и их тексты для changelog "
                             "(без значения — утверждённый состав выпуска)")
    parser.add_argument("--limit", type=int, default=5,
                        help="Сколько задач очереди показать, 0 — все (default: 5)")
    parser.add_argument("--work-hint", action="store_true",
                        help="Задачи в рабочем статусе и подсказка для хука среды (JSON)")
    parser.add_argument("--via", metavar="СКИЛЛ", default=None,
                        help="Чем делается переход: имя скилла, который ведёт этот момент")
    parser.add_argument("--manual", metavar="ПРИЧИНА", default=None,
                        help="Перевод вручную, мимо скилла: причина остаётся в задаче")
    parser.add_argument("--epic", metavar="КЛЮЧ", default=None,
                        help="Состав эпика: задачи в порядке маршрута (JSON)")
    parser.add_argument("--by", nargs=2, metavar=("ПОЛЕ", "ЗНАЧЕНИЕ"), default=None,
                        help="Срез задач по полю, например --by author \"Имя\": "
                             "задачи в порядке маршрута (JSON)")
    parser.add_argument("--block", metavar="TASK-NNN", default=None,
                        help="Задача ждёт другую: правит blocked_by и blocks у обеих")
    parser.add_argument("--unblock", metavar="TASK-NNN", nargs="?", const="", default=None,
                        help="Снять блокировку (без значения — все блокировки)")
    parser.add_argument("--pause", metavar="ПРИЧИНА", default=None,
                        help="Пауза с причиной: статус задачи не меняется")
    parser.add_argument("--resume", action="store_true",
                        help="Снять паузу")
    parser.add_argument("--type", dest="task_type", metavar="ТИП", default=None,
                        help="сменить тип задачи (см. --types)")
    parser.add_argument("--types", action="store_true",
                        help="каталог типов задач (JSON)")
    parser.add_argument("--size", dest="task_size", metavar="РАЗМЕР", default=None,
                        help="оценить объём задачи: S | M | L | XL (пусто — снять)")
    parser.add_argument("--sizes", action="store_true",
                        help="каталог размеров задачи (JSON)")
    parser.add_argument("--due", dest="task_due", metavar="СРОК", default=None,
                        help="дата ГГГГ-ММ-ДД или число дней, недель, месяцев (пусто — снять)")
    parser.add_argument("--due-slice", dest="due_slice", nargs="?", const=7,
                        type=int, metavar="ДНЕЙ", default=None,
                        help="что просрочено и что горит в ближайшие N дней (JSON, по умолчанию 7)")
    parser.add_argument("--assignee", metavar="ИМЯ", default=None,
                        help="кто занимается задачей на этапе проверки (пусто — снять)")
    parser.add_argument("--assignees", action="store_true",
                        help="известные исполнители: общий на машине список (JSON)")
    parser.add_argument("--stalled", action="store_true",
                        help="Что сейчас стоит и почему (JSON)")
    parser.add_argument("--debt", metavar="TASK-NNN", nargs="?", const="",
                        default=None,
                        help="Долг задачи: требования пройденных этапов (JSON)")
    parser.add_argument("--confirm", nargs=2, metavar=("ID", "ЧТО СКАЗАЛ ЧЕЛОВЕК"),
                        default=None,
                        help="Отметить требование выполненным (нужен --agent)")
    parser.add_argument("--waive", metavar="ID", default=None,
                        help="Списать требование: нужен --reason, след — в комментариях")
    parser.add_argument("--unwaive", metavar="ID", nargs="?", const="", default=None,
                        help="Снять списание (без значения — все)")
    parser.add_argument("--unconfirm", metavar="ID", nargs="?", const="", default=None,
                        help="Снять подтверждение, не двигая задачу (без значения — все)")
    parser.add_argument("--note", metavar="ТЕКСТ", default=None,
                        help="Дописать комментарий (время — системное, строка — в конец)")
    parser.add_argument("--from-user", action="store_true",
                        help="Текст --note — решение пользователя, а --agent его только записал")
    parser.add_argument("--from-lead", action="store_true",
                        help="Решил или принял ведущий, а не человек: подпись для --note и --confirm")
    parser.add_argument("--agent", default=None,
                        help="Кто меняет статус (попадёт в строку доски); при --note — модель")
    parser.add_argument("--position", metavar="start|end|N", default=None,
                        help="Место в разделе: при смене статуса — start (по умолчанию) "
                             "или end; без статуса — перестановка на start, end или "
                             "номер из --queue")
    parser.add_argument("--after", metavar="TASK-NNN", default=None,
                        help="Переставить задачу сразу за названной в том же разделе")
    parser.add_argument("--force", action="store_true",
                        help="Взять в работу стоящую задачу (блокировка/пауза)")
    parser.add_argument("--reason", default=None, metavar="ПРИЧИНА",
                        help="Причина съезда с маршрута (отмены) — обязательна")
    parser.add_argument("--handoff-write", dest="handoff_write", metavar="ЧЕРНОВИК",
                        default=None,
                        help="Записать буфер хэндоффа из файла-черновика")
    parser.add_argument("--handoff-read", dest="handoff_read", action="store_true",
                        help="Что лежит в буфере хэндоффа: возраст и тело (JSON)")
    parser.add_argument("--handoff-clear", dest="handoff_clear", action="store_true",
                        help="Стереть буфер хэндоффа")
    parser.add_argument("--harness", default="",
                        help="Среда, из которой пишется хэндофф (claude, opencode, codex)")
    parser.add_argument("--tasks", dest="handoff_tasks", metavar="TASK-NNN[,TASK-MMM]",
                        default="",
                        help="Задачи сессии для хэндоффа (по умолчанию — те, что в работе)")
    parser.add_argument("--tasks-dir", default=None,
                        help="Папка задач (default: папка этого скрипта)")
    args = parser.parse_args()
    if args.from_user and args.note is None:
        parser.error("--from-user подписывает комментарий: добавьте --note \"решение\"")
    if args.from_lead and (args.from_user or args.note is None and not args.confirm):
        parser.error("--from-lead подписывает --note или --confirm и не сочетается с --from-user")
    decided_by = LEAD_DECISION if args.from_lead else USER_DECISION if args.from_user else ""
    # До любой записи: текст может прийти вместе со сменой статуса.
    if refusal := _lost_letters(args.note, args.confirm and args.confirm[1], args.reason, args.manual, args.pause):
        print(f"[ERROR] {refusal}", file=sys.stderr)
        sys.exit(1)

    tasks_dir = Path(args.tasks_dir) if args.tasks_dir else Path(__file__).parent

    if args.queue:
        print(json.dumps(queue(tasks_dir, args.limit), ensure_ascii=False, indent=2))
        return

    if args.changelog is not None:
        report = changelog(tasks_dir, args.changelog)
        # Отказ говорится словами и ненулевым кодом: пустой список задач —
        # нормальный ответ, и путать его с «такого статуса нет» нельзя
        if report.get("error"):
            print(f"[ERROR] {report['error']}", file=sys.stderr)
            sys.exit(1)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return

    if args.by is not None:
        # Неизвестное имя — не ошибка: человек мог ещё не принести ни одной
        # задачи, и пустой состав честно это говорит
        print(json.dumps(field_slice(tasks_dir, *args.by), ensure_ascii=False, indent=2))
        return

    if args.epic is not None:
        report = epic_slice(tasks_dir, args.epic)
        known = [e["key"] for e in epics(tasks_dir)]
        # Пустой вывод на опечатку в ключе неотличим от эпика без задач, поэтому
        # неизвестный ключ — ошибка с перечнем верных. Ключа нет в реестре, но
        # задачи с ним есть — показываем: реестр мог отстать от файлов
        if args.epic not in known and not report["total"]:
            print(f"[ERROR] Эпик не найден: {args.epic or '(пусто)'}"
                  + (f" (в реестре: {', '.join(known)})" if known
                     else f" (реестр {EPICS_FILE} пуст)"), file=sys.stderr)
            sys.exit(1)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return

    if args.types:
        print(json.dumps(types(), ensure_ascii=False, indent=2))
        return

    if args.sizes:
        print(json.dumps(sizes(), ensure_ascii=False, indent=2))
        return

    if args.assignees:
        print(json.dumps(assignees(), ensure_ascii=False, indent=2))
        return

    if args.work_hint:
        # Старые хуки не передают stdin, старый скрипт игнорирует новый ввод.
        command = sys.stdin.read() if os.environ.get("TASKMARK_HINT_STDIN") == "1" else ""
        print(json.dumps(work_hint(tasks_dir, command), ensure_ascii=False, indent=2))
        return

    if args.handoff_read:
        print(json.dumps(handoff_read(tasks_dir), ensure_ascii=False, indent=2))
        return

    if args.handoff_write:
        result = handoff_write(tasks_dir, Path(args.handoff_write),
                               agent=args.agent or "", harness=args.harness or "",
                               tasks=args.handoff_tasks or "")
        if not result["ok"]:
            print(f"[ERROR] {result['error']}")
            sys.exit(1)
        tasks = ", ".join(result["tasks"]) if result["tasks"] else "нет задач в работе"
        print(f"[OK] хэндофф записан: {result['path']} ({tasks})")
        return

    if args.handoff_clear:
        result = handoff_clear(tasks_dir)
        print("[OK] буфер хэндоффа пуст"
              if result["existed"] else "[i] буфер хэндоффа и так пуст")
        return

    if args.stalled:
        print(json.dumps(stalled(tasks_dir), ensure_ascii=False, indent=2))
        return

    if args.due_slice is not None:
        print(json.dumps(due_slice(tasks_dir, args.due_slice),
                         ensure_ascii=False, indent=2))
        return

    if args.debt is not None:
        task_id = args.debt or args.task_id
        if not task_id:
            parser.error("нужен TASK-NNN для --debt")
        result = task_debt(tasks_dir, task_id)
        if not result.get("ok"):
            print(f"[ERROR] {result.get('error')}", file=sys.stderr)
            sys.exit(1)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return

    if args.list or args.targets is not None:
        task_id = (args.targets or args.task_id) if args.targets is not None else None
        if args.targets is not None and not task_id:
            parser.error("нужен TASK-NNN для --targets")
        print(json.dumps(describe(tasks_dir, task_id), ensure_ascii=False, indent=2))
        return

    if args.task_id and args.status:
        refusal = _start_transition_refusal(tasks_dir, args.task_id, args.status, args.manual)
        if refusal:
            print(f"[ERROR] {refusal}", file=sys.stderr)
            sys.exit(1)

    # Подтверждение и списание — факты о задаче, а не этап: идут и сами по себе,
    # и вместе со сменой статуса (погасить долг и двинуть задачу за один вызов)
    for flag, action, done in (
        (args.confirm, lambda: confirm_requirement(
            tasks_dir, args.task_id, args.confirm[0], args.confirm[1], agent=args.agent,
            by_lead=args.from_lead),
         "подтверждено"),
        (args.waive, lambda: waive_requirement(
            tasks_dir, args.task_id, args.waive, args.reason, agent=args.agent),
         "списано"),
        # Снятие идёт тем же путём: это тоже факт о задаче, а не этап
        (args.unwaive is not None, lambda: unwaive_requirement(
            tasks_dir, args.task_id, args.unwaive, agent=args.agent), "снято списание"),
        (args.unconfirm is not None, lambda: unconfirm_requirement(
            tasks_dir, args.task_id, args.unconfirm, agent=args.agent),
         "снято подтверждение"),
    ):
        if not flag:
            continue
        if not args.task_id:
            parser.error("нужен TASK-NNN для --confirm / --waive / --unwaive / --unconfirm")
        result = action()
        if not result.get("ok"):
            print(f"[ERROR] {result.get('error')}", file=sys.stderr)
            sys.exit(1)
        if "removed" in result:
            if not result["removed"]:
                print(f"[i] {result['task']}: снимать нечего")
            else:
                print(f"[OK] {result['task']}: {done} — {', '.join(result['removed'])}")
                print(result["note"])
        elif result.get("already"):
            print(f"[i] {result['task']}: «{result['id']}» уже отмечено раньше — "
                  f"повтор ничего не изменил")
        else:
            print(f"[OK] {result['task']}: {done} «{result['id']}»")
            print(result["note"])

    if ((args.confirm or args.waive or args.unwaive is not None
         or args.unconfirm is not None) and not args.status and args.note is None):
        return

    # Тип — метка работы, а не этап: по маршруту он задачу не двигает, поэтому
    # флаг работает и сам по себе, и вместе со сменой статуса
    if args.task_type is not None:
        if not args.task_id:
            parser.error("нужен TASK-NNN для --type")
        result = set_type(tasks_dir, args.task_id, args.task_type, args.agent)
        if not result.get("ok"):
            print(f"[ERROR] {result.get('error')}", file=sys.stderr)
            sys.exit(1)
        print(f"[OK] {result['task']}: тип — {result['label']} ({result['type']})")
        if not args.status and args.note is None:
            return

    # Срок — не этап: по маршруту не двигает, порядок тот же, что у размера
    if args.task_due is not None:
        if not args.task_id:
            parser.error("нужен TASK-NNN для --due")
        result = set_due(tasks_dir, args.task_id, args.task_due, args.agent)
        if not result.get("ok"):
            print(f"[ERROR] {result.get('error')}", file=sys.stderr)
            sys.exit(1)
        if result["due"]:
            left = result["left"]
            when = ("сегодня" if left == 0 else
                    f"через {left} дн." if left > 0 else f"просрочен на {-left} дн.")
            print(f"[OK] {result['task']}: срок — {result['due']} ({when})")
        else:
            print(f"[OK] {result['task']}: срок снят")
        if not args.status and args.note is None:
            return

    # Размер — оценка объёма, не этап: тот же порядок, что у типа
    if args.task_size is not None:
        if not args.task_id:
            parser.error("нужен TASK-NNN для --size")
        result = set_size(tasks_dir, args.task_id, args.task_size, args.agent)
        if not result.get("ok"):
            print(f"[ERROR] {result.get('error')}", file=sys.stderr)
            sys.exit(1)
        print(f"[OK] {result['task']}: размер — {result['label']}")
        if result.get("hint"):
            print(f"[i] {result['hint']}")
        if not args.status and args.note is None:
            return

    # Исполнитель — свойство этапа, а не этап: флаг работает и сам по себе, и
    # вместе с переводом. Именно вместе он и нужен чаще всего: этап, спрашивающий
    # исполнителя, без имени не пропустит, поэтому назначаем **до** перевода и
    # проверяем имя по целевому статусу, а не по нынешнему
    if args.assignee is not None:
        if not args.task_id:
            parser.error("нужен TASK-NNN для --assignee")
        result = set_assignee(tasks_dir, args.task_id, args.assignee, args.agent,
                              status=args.status or "")
        if not result.get("ok"):
            print(f"[ERROR] {result.get('error')}", file=sys.stderr)
            sys.exit(1)
        print(f"[OK] {result['task']}: исполнитель — "
              f"{result['assignee'] or 'не назначен'}")
        if not args.status and args.note is None:
            return

    # Блокировки и пауза правят только frontmatter: статус задачи и её раздел
    # доски остаются на месте, поэтому эти флаги идут без аргумента `status`
    stall_flags = (args.block is not None or args.unblock is not None
                   or args.pause is not None or args.resume)
    if stall_flags:
        if not args.task_id:
            parser.error("нужен TASK-NNN для --block / --unblock / --pause / --resume")

        def apply(result: dict, message) -> None:
            if not result.get("ok"):
                print(f"[ERROR] {result.get('error')}", file=sys.stderr)
                sys.exit(1)
            print(message(result))
            if result.get("missing"):
                print(f"[i] задачи не найдены в проекте: {', '.join(result['missing'])}")

        if args.block:
            apply(block(tasks_dir, args.task_id, args.block, args.agent),
                  lambda r: f"[OK] {r['task']} ждёт {format_ids(r['blocked_by'])}")
        if args.unblock is not None:
            apply(unblock(tasks_dir, args.task_id, args.unblock, args.agent),
                  lambda r: f"[OK] {r['task']}: блокировки — {format_ids(r['blocked_by'])}")
        if args.pause:
            apply(set_paused(tasks_dir, args.task_id, args.pause, args.agent),
                  lambda r: f"[OK] {r['task']} на паузе: {r['paused']}")
        if args.resume:
            apply(set_paused(tasks_dir, args.task_id, "", args.agent),
                  lambda r: f"[OK] {r['task']}: пауза снята")

        if not args.status and args.note is None:
            return

    # Комментарий сам по себе статус не трогает. Но вместе со сменой статуса он
    # описывает **её** («переведена в …»), поэтому пишется только после того, как
    # переход состоялся: при отказе гейта строка оставалась в файле, и история
    # задачи начинала врать о событии, которого не было
    # Перестановка внутри раздела — не переход: гейт источника, статус и
    # хронология её не касаются. Номер места и --after — только про раздел,
    # где задача уже лежит, поэтому со сменой статуса они не сочетаются
    if args.status and (args.after is not None
                        or args.position not in (None, "start", "end")):
        parser.error("номер места и --after переставляют задачу внутри её раздела — "
                     "сначала смените статус, затем переставьте отдельным вызовом")
    if not args.status and (args.position is not None or args.after is not None):
        if not args.task_id:
            parser.error("нужен TASK-NNN для --position / --after")
        moved = reorder(tasks_dir, args.task_id, position=args.position, after=args.after)
        if not moved.get("ok"):
            print(f"[ERROR] {moved.get('error')}", file=sys.stderr)
            sys.exit(1)
        print(f"[OK] {moved['task']}: место в разделе «{moved['section']}» — "
              f"{moved['position']} из {moved['total']}")
        if args.note is None:
            return

    if args.note is not None and not args.status:
        if not args.task_id:
            parser.error("нужен TASK-NNN для --note")
        result = add_note(tasks_dir, args.task_id, args.note, agent=args.agent,
                          annotate_agent=True, decided_by=decided_by)
        if not result.get("ok"):
            print(f"[ERROR] {result.get('error')}", file=sys.stderr)
            sys.exit(1)
        print(f"[OK] {result['task']}: комментарий записан в «{NOTES_SECTION}»")
        print(result["note"])
        for warning in result.get("warnings", []):
            print(f"[!] {warning}")
        return

    if not args.task_id or not args.status:
        parser.error("нужны TASK-NNN и статус "
                     "(либо --list / --targets / --queue / --stalled / --block / --pause)")

    refusal = transition_gate(tasks_dir, args.task_id, args.status,
                              args.via, args.manual)
    if refusal:
        print(f"[ERROR] {refusal}", file=sys.stderr)
        sys.exit(1)

    if _managed_workspace(tasks_dir, args.task_id):
        if _dispatch(["gate", args.task_id, args.status, "--tasks-dir", str(tasks_dir)], quiet=True):
            sys.exit(1)

    result = set_status(tasks_dir, args.task_id, args.status,
                        agent=args.agent, position=args.position or "start", force=args.force,
                        reason=args.reason, via=args.via, manual=args.manual)

    if not result.get("ok"):
        print(f"[ERROR] {result.get('error')}", file=sys.stderr)
        sys.exit(1)

    print(f"[OK] {result['task']} → {result['status']} (раздел «{result['section']}»)")

    # Переход состоялся — теперь можно записать комментарий о нём
    if args.note is not None:
        note = add_note(tasks_dir, args.task_id, args.note, agent=args.agent,
                        annotate_agent=True, decided_by=decided_by)
        if note.get("ok"):
            print(f"[OK] {note['task']}: комментарий записан в «{NOTES_SECTION}»")
            print(note["note"])
        else:
            print(f"[ERROR] {note.get('error')}", file=sys.stderr)

    if result.get("stall_cleared"):
        print("[i] простой снят: задача дошла до конца маршрута")
    if result.get("unconfirmed"):
        print(f"[i] снято подтверждение: {', '.join(result['unconfirmed'])} — "
              f"эти этапы задача проходит заново")
    if result.get("skipped"):
        # Не запрет, а видимость: пайплайн описывает ожидаемый маршрут
        print(f"[i] минуя {', '.join(result['skipped'])}")
    for reminder in result.get("entry_reminders", []):
        print(f"[i] {reminder}")
    if result.get("announce"):
        print(f"[i] {result['announce']}")
    for warning in result.get("warnings", []):
        print(f"[!] {warning}")
    # Не гейт, а подсказка: переход уже выполнен, код возврата прежний.
    # Каналы раздельные по механизму, печатаются подряд одним видом строки
    for reminder in (result.get("stage_reminders", [])
                     + result.get("handoff_reminders", [])
                     + result.get("reminders", [])):
        print(f"[!] {reminder}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[CANCEL] Отменено пользователем", file=sys.stderr)
        sys.exit(1)
