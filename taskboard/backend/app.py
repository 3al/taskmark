"""FastAPI-приложение taskboard: API доски, очереди, проектов, логов."""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import json
import time
import mimetypes
import os
from pathlib import Path
import re
import sqlite3
from typing import Literal
from urllib.parse import parse_qs

from fastapi import FastAPI, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.routing import APIRoute
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from backend.agents import HARNESS_NAMES, Rejected, Unavailable
from backend import (autostart, baseline, brainstorm, changelog, console, dispatch, dispatch_choice, dispatch_overview, dispatch_replace, dispatch_summary, dispatch_transfer, due_watch, help_docs,
                     lifecycle, notices, notify_watch, registry, reveal,
                     telegram_intake, telegram_source, updater, version)
from backend.board_parser import annotate_age, annotate_fresh, parse_board
from backend.board_repair import apply_repair, plan_repair, visible_columns
from backend.config import (CARD_FLAGS, CARD_LIMITS, DEFAULT_TASK_TYPE, DEFAULTS,
                            TELEGRAM_KEYS, PROJECT_KEYS, SECRET_KEYS,
                            add_assignee, add_criteria_preset, assignees,
                            card_style, criteria_presets,
                            custom_criteria_presets, load_global_config,
                            load_project_config, remove_criteria_preset,
                            save_global_config, save_project_config, split_command,
                            validate_card_style)
from backend.create_task_runner import create_task
from backend.fs_browse import browse_dir
from backend.log_files import log_kind, read_log_text, search_log_places
from backend.task_slices import field_tasks
from backend.epics import (annotate_epics, epic_name, epic_tasks, list_epics,
                           register_epic, set_task_epic)
from backend.migrations import (apply_config_migrations, migrate_global_config,
                                pipeline_removals, record_vault_choice,
                                rename_notes_section, retire_artifact_names)
from backend.pipeline_sources import list_sources
from backend.requirements import (KNOWN_TYPES_FIELD, PREDICATES, annotate_debt,
                                  apply_preset_exceptions, confirm_requirements,
                                  gate_impact, is_terminal, move_debt, old_requirement_marks, requirement_text,
                                  task_debt, task_waivers, unreviewed_task_types)
from backend.queue_ops import (ensure_pipeline_sections, ensure_section, move_task,
                               relink_entry, retitle_entry)
from backend.scaffold import (ENV_PARTS, HARNESSES, agentic_diff,
                              agentic_stale_details, remove_element, resolve_element,
                              scaffold_project, uses_vault)
from backend.search import parse_query, search_tasks
from backend.stall import (annotate_stall, blocker_candidates, can_stall,
                           move_confirmation, set_blocked_by, set_paused,
                           stall_details, stalled_tasks)
from backend.statuses import CATALOG, accepts_assignee, load_pipeline
from backend.tasks_delete import delete_plan, delete_task
from backend.notes import BOARD_AUTHOR, append_note
from backend.task_parser import (EDITABLE_SECTIONS, annotate_marks,
                                 find_task_file, list_all_tasks, parse_task,
                                 set_task_assignee, set_task_section,
                                 set_task_due, set_task_size, set_task_title,
                                 set_task_type)
from backend.validator import validate_project
from backend.watcher import TasksWatcher

DIST_DIR = Path(__file__).parent.parent / "frontend" / "dist"

# Корень установки инструмента: по нему определяется способ обновления
ROOT_DIR = Path(__file__).resolve().parent.parent.parent

# Возможности API: лаунчер сверяет их при подключении к уже запущенному
# серверу, чтобы предупредить об устаревшем процессе
CAPABILITIES = {"move_after_task_id": True, "server_lifecycle": True,
                "move_group": True, "scaffold": True, "agentic_diff": True,
                "harnesses": True, "pipeline_sources": True, "help": True,
                "board_repair": True, "stall": True, "update": True,
                "epic_tasks": True, "agentic_merge": True, "task_copy": True,
                "board_sections": True, "agentic_remove": True,
                "telegram": True, "autostart": True, "notify": True,
                "task_slice": True, "help_search": True,
                "log_search": True, "task_reveal": True, "dispatch": True,
                # Запрос называет проект сам (`?project=`): без этого вкладка
                # нового фронта у старого сервера пишет в активный (TASK-071)
                "tab_project": True}

# Документация API — штатные /docs, /redoc и /openapi.json FastAPI. Группа
# эндпоинта определяется первым сегментом пути после /api/, заголовок — первой
# строкой docstring (см. _document_api). Полноту сверяет test_api_docs: новый
# сегмент без группы или эндпоинт без docstring роняют прогон
API_GROUPS = [
    ("Проекты", "Реестр проектов и выбор активного",
     ("projects", "fs")),
    ("Доска", "Колонки, очередь, поиск и живые обновления",
     ("board", "queue", "search", "slice", "events")),
    ("Задачи", "Чтение, создание, правка, перемещение и удаление задач",
     ("task", "tasks", "epics", "assignees", "criteria-presets")),
    ("Настройки", "Конфиг инструмента и проекта, жизненный цикл статусов",
     ("config", "pipeline", "requires")),
    ("Агентское окружение", "Развёртывание и обновление скиллов, правил и волта",
     ("agentic", "scaffold", "brainstorm", "dispatch")),
    ("Уведомления", "Сообщения агентов человеку на доске",
     ("notify",)),
    ("Обновления", "Проверка и установка новой версии, список изменений",
     ("update", "changelog")),
    ("Telegram", "Задачи из чата Telegram",
     ("telegram",)),
    ("Справка", "Разделы помощи, поиск по ним и локальная лицензия",
     ("help", "license")),
    ("Логи", "Рабочие логи агентов в tasks/logs",
     ("logs",)),
    ("Сервер", "Состояние, автозапуск, остановка и перезапуск",
     ("health", "autostart", "server")),
]

app = FastAPI(
    title="Taskmark",
    version=version.current(),
    description=("HTTP API канбан-доски поверх Markdown-файлов задач. "
                 "Им пользуются веб-интерфейс доски и скрипты `tasks/`; запрос относится к "
                 "проекту из параметра `project`, без него — к активному."),
    openapi_tags=[{"name": name, "description": about} for name, about, _ in API_GROUPS],
    # /docs отдаём своим маршрутом: штатная страница Swagger UI белая
    docs_url=None,
)

API_DOCS_CSS = Path(__file__).with_name("api_docs.css")


@app.get("/docs", include_in_schema=False)
def api_docs_page() -> HTMLResponse:
    """Swagger UI в цветах доски: штатная страница плюс тёмная таблица стилей."""
    page = get_swagger_ui_html(openapi_url=app.openapi_url, title="Taskmark — API")
    css = API_DOCS_CSS.read_text(encoding="utf-8")
    html = page.body.decode("utf-8").replace("</head>", f"<style>{css}</style>\n</head>", 1)
    return HTMLResponse(html)


# Ошибка действия на доске видна человеку красной строкой — и исчезает вместе
# с ней. Строка в логе остаётся: её можно прислать мейнтейнеру. Пишем только
# `/api/*`: промах мимо API (favicon, старый адрес ассета) — шум, а не ошибка
@app.exception_handler(StarletteHTTPException)
async def _logged_http_error(request: Request, exc: StarletteHTTPException):
    if request.url.path.startswith("/api/"):
        console.log(f"ошибка {exc.status_code}: {request.method} {request.url.path} — "
                    f"{exc.detail}")
    return await http_exception_handler(request, exc)


# Проект, который назвал сам запрос (`?project=`). Активный в реестре один на
# машину, а вкладок доски несколько: вкладка, показывающая один проект, писала
# в другой, если соседняя переключилась последней (TASK-071). Без параметра
# действует активный — так ходят скрипты `tasks/` и лаунчер
_request_project: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "request_project", default=None)

# Пути, которым проект вкладки не нужен. Список проектов — то, чем вкладка
# выбирает, куда перейти, когда её проект убрали: отказывать ему значит
# оставить вкладку без выхода. SSE — общий канал всех проектов
_PROJECT_FREE = ("/api/projects", "/api/events", "/api/dispatch/overview",
                 "/api/dispatch/statistics", "/api/dispatch/history/")


class _ProjectScope:
    """ASGI-прослойка: проект из `?project=` действует на весь запрос.

    Неизвестное имя — отказ до эндпоинта: вкладка смотрит на проект, которого
    больше нет в реестре, и любой её запрос, отданный активному, ушёл бы туда,
    куда она не целилась.
    """

    def __init__(self, inner) -> None:
        self.inner = inner

    async def __call__(self, scope, receive, send) -> None:
        path = scope.get("path", "") if scope["type"] == "http" else ""
        if not path.startswith("/api/") or path.startswith(_PROJECT_FREE):
            await self.inner(scope, receive, send)
            return
        query = parse_qs(scope.get("query_string", b"").decode("latin-1"))
        name = (query.get("project") or [""])[0].strip()
        if not name:
            await self.inner(scope, receive, send)
            return
        proj = next((p for p in registry.list_projects().get("projects", [])
                     if p["name"] == name), None)
        if proj is None:
            console.log(f"ошибка 404: {scope.get('method')} {path} — "
                        f"проект не найден: {name}")
            response = JSONResponse(status_code=404, content={"detail": {
                "code": "unknown_project", "message": f"Проект не найден: {name}"}})
            await response(scope, receive, send)
            return
        token = _request_project.set(proj)
        try:
            await self.inner(scope, receive, send)
        finally:
            _request_project.reset(token)


app.add_middleware(_ProjectScope)
watcher = TasksWatcher()
dispatch.process.on_change = lambda: watcher.send("changed")
# Служба уведомлений едет тем же каналом, что и правки файлов задач: второй
# путь до браузера означал бы второе переподключение и вторую точку отказа
notices.bind(watcher.send, watcher.listeners)

# Остановка фонового цикла проверки обновлений (ставится при старте)
_stop_update_loop = None
_stop_telegram_loop = None

# Снимок статусов по проектам для уведомлений в чат. Живёт рядом с поллером и
# переживает его перезапуск: сброс означал бы «первый проход» и молчание о том,
# что случилось за это время
_notify_state: dict = {}
# Расписание напоминаний о сроке: своё, потому что ходит оно реже тика
_due_state: dict = {}


# --- Модели запросов ---

class ProjectIn(BaseModel):
    tasks_dir: str
    name: str | None = None
    activate: bool = True


class ActivateIn(BaseModel):
    name: str


class MoveIn(BaseModel):
    to_section: str
    position: int | None = None
    after_task_id: str | None = None
    group: str | None = None
    # Перенос стоящей задачи в работу подтверждается явно: без признака API
    # отказывает и называет причину — правило одно для всех клиентов
    confirm: bool = False
    # Причина съезда с маршрута (отмены): без неё перенос не выполняется
    reason: str | None = None


class TaskIn(BaseModel):
    title: str
    description: str = ""
    criteria: str = ""
    blocked_by: str = ""
    # Ключ эпика и его имя: имя нужно, только когда ключ ещё не в реестре
    epic: str = ""
    epic_name: str = ""
    # Тип задачи. Рубрику бэклога он же и задаёт — отдельного поля «раздел»
    # у формы нет: два способа сказать одно и то же расходились (TASK-124)
    task_type: str = DEFAULT_TASK_TYPE
    # Пауза новой задачи: у копии она наследуется от оригинала (у обычной
    # задачи её нет — форма создания паузу не спрашивает)
    paused: str = ""
    # Куда добавить: в раздел приёма или сразу в живую очередь
    target: str = "backlog"
    # Позиция в очереди при target=queue: start | end
    queue_position: str = "end"


class TaskUpdateIn(BaseModel):
    title: str | None = None
    # Тип задачи: метка «что это за работа». Статус и доску не трогает
    type: str | None = None
    # Размер задачи (S…XL): оценка объёма. Пустая строка снимает оценку —
    # поэтому None («поле не прислали») и "" значат здесь разное
    size: str | None = None
    # Срок задачи (ГГГГ-ММ-ДД): до какого дня её ждут. Пустая строка снимает
    # срок — как и у размера, None и "" значат здесь разное
    due: str | None = None
    # Простой задачи: список блокеров целиком (строкой или списком) и причина
    # паузы. Пустое значение снимает: [] — все блокировки, "" — паузу
    blocked_by: list[str] | str | None = None
    paused: str | None = None
    # Тела редактируемых секций файла задачи, как их набрал человек: пишутся
    # дословно, без «переносы → абзацы» (см. task_parser.replace_section)
    description: str | None = None
    criteria: str | None = None
    # Текст изменения для changelog: черновик пишет скилл выпуска, человек правит
    release_notes: str | None = None
    # Эпик задачи: ключ реестра. Пустая строка снимает эпик, поэтому None
    # («поле не прислали») и "" значат здесь разное. Имя нужно, только когда
    # ключ ещё не в реестре, — как и в форме создания
    epic: str | None = None
    epic_name: str = ""
    # Исполнитель: кто занимается задачей на этапе проверки. Список открытый —
    # имя приходит текстом, а известные копятся в глобальном конфиге. Пустая
    # строка снимает назначение, поэтому None и "" здесь тоже значат разное
    assignee: str | None = None


class ConfigIn(BaseModel):
    updates: dict
    # Куда переносить задачи выключаемых статусов: {статус: новый статус}
    moves: dict | None = None


class TelegramCheckIn(BaseModel):
    # Токен приходит из формы, а не из конфига: человек проверяет то, что
    # только что вставил, ещё до сохранения
    token: str
    # Прокси — оттуда же и по той же причине: проверка мимо прокси отвечала бы
    # про другой путь, чем тот, которым потом пойдёт бот
    proxy: str = ""
    api_root: str = ""


class AutostartIn(BaseModel):
    enabled: bool


class NotifyIn(BaseModel):
    text: str
    # Вид уведомления. Умолчание — «агент»: снаружи сервера зовёт он, а
    # остальные виды рождаются внутри и наружу не открыты (`notices.external`)
    kind: str = "agent"
    # Тон события: info | success | warning | error. Пусто — уровень вида
    level: str = ""
    # Кто зовёт: модель агента. Показ её называет — уведомление приходит
    # от имени того, кто в этот момент работает, а не от инструмента вообще
    agent: str | None = None
    project: str | None = None
    task: str | None = None
    # Метка источника: по ней уведомление потом отзывают, когда повод отпал.
    # Обычно сессия среды агента — её же отзывает её собственный хук
    key: str | None = None


class BrainstormIn(BaseModel):
    project: str
    task: str
    run: str
    mode: str
    phase: str
    agent: str


class CriteriaPresetIn(BaseModel):
    text: str


class ScaffoldIn(BaseModel):
    # Среды агентов: {"claude": bool, "opencode": bool}. Передан — выбор
    # пользователя запоминается в конфиге проекта и задаёт состав поставки
    harnesses: dict | None = None
    skills: bool | None = None
    commands: bool | None = None
    rules_agents: bool = True
    rules_claude: bool = True
    vault: bool = False
    # Точечное восстановление: создать только перечисленные части
    # (board | create_script | status_script | epics | gitignore | logs |
    #  skills | commands | rules | vault)
    parts: list[str] | None = None
    # Точечное обновление агентского окружения: только эти скиллы/команды/файлы правил
    names: list[str] | None = None


# --- Вспомогательные ---

def _current_project() -> dict | None:
    """Проект запроса: названный вкладкой, иначе активный из реестра."""
    return _request_project.get() or registry.get_active()


def _active_project() -> dict:
    """Проект запроса или 404."""
    proj = _current_project()
    if not proj:
        raise HTTPException(404, "Нет активного проекта")
    return proj


def _ctx() -> tuple[Path, dict]:
    """(tasks_dir, config) активного проекта."""
    proj = _active_project()
    tasks_dir = Path(proj["tasks_dir"])
    return tasks_dir, load_project_config(tasks_dir)


def _watch_projects() -> None:
    """Наблюдать за папками всех проектов реестра, а не только активного.

    Вкладки доски открыты на разных проектах, и живые обновления нужны каждой.
    Событие общее: вкладка перечитывает свой проект, о каком бы ни было
    изменение, — лишнее перечитывание дешевле второго канала событий.
    """
    dirs = [Path(p["tasks_dir"]) for p in registry.list_projects().get("projects", [])]
    if dirs:
        watcher.watch(dirs)
    else:
        watcher.stop()


def _sync_dispatcher() -> None:
    try:
        dispatch.process.reconcile()
    except (OSError, sqlite3.Error) as exc:
        console.log(f"диспетчер Codex не запущен — {exc}")


def _validate_or_400() -> tuple[Path, dict, dict]:
    tasks_dir, cfg = _ctx()
    report = validate_project(tasks_dir, cfg)
    if not report["ok"]:
        raise HTTPException(400, {"message": "Критические проблемы структуры", "report": report})
    return tasks_dir, cfg, report


# --- Проекты ---

def _resolve_tasks_dir(path: Path) -> Path:
    """Путь при добавлении — корень проекта: tasks/ берётся внутри него.

    Обратная совместимость: путь, сам называющийся tasks или уже
    содержащий board.md, используется как есть.
    """
    if path.name.lower() == "tasks" or (path / "board.md").is_file():
        return path
    return path / "tasks"


@app.get("/api/projects")
def api_projects() -> dict:
    """Зарегистрированные проекты и активный из них."""
    result = registry.list_projects()
    result["dispatcher_available"] = dispatch_overview.available()
    return result


@app.get("/api/fs/dirs")
def api_fs_dirs(path: str = "") -> dict:
    """Подпапки каталога — для выбора корня проекта мышью.

    Абсолютного пути браузер не отдаёт, поэтому файловую систему показывает
    сервер. Отказ (нет папки, нет доступа) приходит в теле с `ok: false`:
    обход чужих каталогов упирается в них постоянно, и для окна это обычный
    ответ, а не сбой.
    """
    return browse_dir(path)


@app.post("/api/projects")
def api_register(body: ProjectIn) -> dict:
    """Добавить проект в реестр по пути к его корню."""
    tasks_dir = _resolve_tasks_dir(Path(body.tasks_dir))
    # Несуществующая папка допустима: структуру можно развернуть из UI (scaffold)
    proj = registry.register_project(tasks_dir, name=body.name, activate=body.activate)
    _watch_projects()
    if dispatch.enabled(tasks_dir):
        _sync_dispatcher()
    return {"ok": True, "project": proj,
            "structure": "present" if tasks_dir.is_dir() else "missing"}


@app.post("/api/projects/activate")
def api_activate(body: ActivateIn) -> dict:
    """Сделать проект активным: его открывают вкладки и запросы без `project`."""
    proj = registry.activate_project(body.name)
    if not proj:
        raise HTTPException(404, f"Проект не найден: {body.name}")
    return {"ok": True, "project": proj}


@app.delete("/api/projects/{name}")
def api_remove_project(name: str) -> dict:
    """Убрать проект из реестра. Файлы проекта не трогаются."""
    if not registry.remove_project(name):
        raise HTTPException(404, f"Проект не найден: {name}")
    _watch_projects()
    return {"ok": True}


# --- Конфиг ---

@app.get("/api/update/status")
def api_update_status() -> dict:
    """Что известно о новой версии. Только из кэша — в сеть тут не ходим."""
    return updater.status(load_global_config(), ROOT_DIR)


@app.post("/api/update/check")
def api_update_check() -> dict:
    """Проверить сейчас. Нажатие кнопки и есть согласие на сетевой запрос."""
    cfg = load_global_config()
    updater.check_remote(cfg, force=True)
    return updater.status(cfg, ROOT_DIR)


@app.get("/api/update/plan")
def api_update_plan() -> dict:
    """Можно ли обновиться по кнопке — и если нет, то по каким причинам."""
    return updater.plan(load_global_config(), ROOT_DIR)


@app.post("/api/update/apply")
def api_update_apply() -> dict:
    """Применить обновление: записать запрос и выйти, передав работу лаунчеру.

    Сам сервер git не трогает: он раздаёт `frontend/dist` из папки, которую
    перезаписывает обновление. Проверки повторяются здесь, а не берутся
    с фронта: кнопку могли нажать, когда преграда уже появилась.
    """
    cfg = load_global_config()
    plan = updater.plan(cfg, ROOT_DIR)
    if not plan["ok"]:
        raise HTTPException(400, {"message": "Обновление сейчас невозможно",
                                  "blockers": plan["blockers"]})

    updater.clear_result()
    updater.request_apply(plan)
    proj = _current_project()
    lifecycle.apply_update(int(os.environ.get("TASKBOARD_PORT", 8765)),
                           proj["tasks_dir"] if proj else None)
    return {"ok": True, "version": plan["version"], "tag": plan["tag"]}


@app.post("/api/update/seen")
def api_update_seen() -> dict:
    """Плашку «что нового» показали — больше не показывать."""
    updater.clear_result()
    return {"ok": True}


@app.get("/api/changelog")
def api_changelog(since_version: str = "", limit: int = 0) -> dict:
    """Локальный CHANGELOG.md — «что нового» в уже установленной версии.

    С `since_version` отдаёт **отрезок**: секции строго новее указанной.
    Обновление может перепрыгнуть несколько выпусков, и человеку нужно
    увидеть их все, а не только последний (TASK-099).
    """
    path = ROOT_DIR / "CHANGELOG.md"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {"ok": False, "text": "", "sections": [], "total": 0}
    found = changelog.since(text, since_version)
    # Пропустивший двадцать выпусков получит стену текста, поэтому отдаём
    # свежие, а сколько их всего — числом: окно скажет об остальных словами
    shown = found[:limit] if limit > 0 else found
    return {"ok": True, "text": text, "sections": shown, "total": len(found)}


@app.get("/api/config")
def api_get_config() -> dict:
    """Действующий конфиг: для активного проекта — с его переопределениями.

    Вместе со значениями отдаём `card_limits` — допустимые границы размеров
    превью. Форма ограничивает поля по ним, а не по числам, вписанным в JS:
    иначе границы разъедутся с проверкой бэкенда при первой же правке.
    """
    proj = _current_project()
    if not proj:
        cfg = load_global_config()
        cfg.pop(dispatch.SETTING, None)
        return {**cfg, "card_limits": CARD_LIMITS, "predicates": PREDICATES,
                "notice_kinds": notices.sources_state(cfg),
                "notice_seconds_range": list(notices.SECONDS_RANGE),
                "notice_volume_range": list(notices.VOLUME_RANGE),
                "notice_idle_minutes_range": list(notices.IDLE_MINUTES_RANGE)}
    tasks_dir = Path(proj["tasks_dir"])
    cfg = load_project_config(tasks_dir)
    cfg[dispatch.SETTING] = dispatch.enabled(tasks_dir)
    cfg["approval_checks"] = dispatch.approval_checks(tasks_dir.parent)
    # Файл проекта не должен подставить в форму свою команду запуска
    cfg["launch_commands"] = load_global_config()["launch_commands"]
    cfg["card_limits"] = CARD_LIMITS
    # Список источников уведомлений — из реестра службы, а не из перечня в JS:
    # вид, добавленный в реестр, появляется в настройках сам
    cfg["notice_kinds"] = notices.sources_state(cfg)
    # Границы времени показа — оттуда же, откуда их проверяет бэкенд
    cfg["notice_seconds_range"] = list(notices.SECONDS_RANGE)
    cfg["notice_volume_range"] = list(notices.VOLUME_RANGE)
    cfg["notice_idle_minutes_range"] = list(notices.IDLE_MINUTES_RANGE)
    # Словарь предикатов: без него редактор требований знал бы список проверок
    # только из зашитого в JS перечня, и тот разошёлся бы с движком молча
    cfg["predicates"] = PREDICATES
    # Волт мог быть развёрнут до появления ключа в конфиге — тогда его режим
    # виден только по файлам. Отдаём эффективное значение, иначе форма настроек
    # покажет «выключен» и первым же сохранением это в конфиг и запишет
    cfg.setdefault("vault", uses_vault(tasks_dir.parent, cfg))
    return cfg


def _validate_branches(updates: dict) -> None:
    for key in ("integration_branch", "autonomy_branch"):
        if key in updates and not isinstance(updates[key], str):
            raise HTTPException(400, "Укажите имя ветки строкой.")


def _launch_commands(value) -> dict:
    if not isinstance(value, dict) or not set(value) <= set(HARNESS_NAMES):
        raise HTTPException(400, "Команда запуска задаётся для известной среды.")
    commands = {}
    for harness, command in value.items():
        name = HARNESS_NAMES[harness]
        def refuse(reason: str) -> HTTPException:
            return HTTPException(400, {"message": f"Команда запуска {name}. {reason}",
                                       "fields": {f"launch_commands.{harness}": reason}})

        if not isinstance(command, str) or "\n" in command.strip():
            raise refuse("Укажите команду одной строкой.")
        if not command.strip():
            continue
        try:
            program = split_command(command)[0]
        except (ValueError, IndexError) as exc:
            raise refuse("Проверьте кавычки.") from exc
        # Относительный путь зависел бы от папки, из которой запустили доску
        if re.search(r"[\\/]", program) and not Path(program).is_absolute():
            raise refuse("Укажите имя программы из PATH или полный путь.")
        commands[harness] = command.strip()
    return commands


@app.post("/api/config/autonomy")
def api_autonomy_check(body: ConfigIn) -> dict:
    """Проверить готовность проекта к автономным поручениям без запуска."""
    tasks_dir, cfg = _ctx()
    _validate_branches(body.updates)
    return dispatch.dispatch_git.readiness(tasks_dir, {**cfg, **body.updates})


@app.post("/api/config")
def api_save_config(body: ConfigIn) -> dict:
    """Сохранить конфиг инструмента и активного проекта."""
    # Защита от мусора: разрешаем только известные ключи.
    # Проектные ключи берём реестром (PROJECT_KEYS), а не списком: перечисленные
    # руками расходились с ним молча — новая настройка проекта сохранялась в
    # форме, но до конфига не доезжала (TASK-043).
    # Имён системных артефактов здесь нет: они перестали быть настройкой
    # (TASK-053) — переименование не доезжало до текстов скиллов и правил
    allowed = {"port", "theme", "tasks_dir", "update_check",
               "release_manifest_url", "hide_empty_columns", "notice_sources",
               "notice_sticky", "notice_sound", "notice_seconds", "notice_volume",
               "notice_idle_minutes", "launch_commands",
               *PROJECT_KEYS, *CARD_LIMITS, *CARD_FLAGS, *TELEGRAM_KEYS}
    updates = {k: v for k, v in body.updates.items() if k in allowed}

    # Настройки вида проверяет бэкенд, а не только форма: запрос может прийти
    # без UI. Ошибки возвращаются по полям — окно показывает их у ввода, а не
    # общим сообщением внизу длинной вкладки.
    # Выключатели источников уведомлений: чистим до известных видов, храним
    # только отключённые (реестр видов — поставка, а не запрос)
    if "notice_sources" in updates:
        updates["notice_sources"] = notices.normalize_sources(updates["notice_sources"])
    if "notice_sticky" in updates:
        updates["notice_sticky"] = notices.normalize_sticky(updates["notice_sticky"])
    if "notice_sound" in updates:
        updates["notice_sound"] = notices.normalize_sound(updates["notice_sound"])
    if "notice_seconds" in updates:
        updates["notice_seconds"] = notices.normalize_seconds(
            updates["notice_seconds"], DEFAULTS["notice_seconds"])
    if "notice_volume" in updates:
        updates["notice_volume"] = notices.normalize_volume(
            updates["notice_volume"], DEFAULTS["notice_volume"])
    if "notice_idle_minutes" in updates:
        updates["notice_idle_minutes"] = notices.normalize_idle_minutes(
            updates["notice_idle_minutes"], DEFAULTS["notice_idle_minutes"])

    if "launch_commands" in updates:
        updates["launch_commands"] = _launch_commands(updates["launch_commands"])

    updates, invalid = validate_card_style(updates)
    if invalid:
        fields = {}
        for item in invalid:
            key, separator, message = item.partition(":")
            fields[key] = message.strip() if separator else item
        if set(fields) == {"card_stale_days"}:
            summary = "Недопустимый порог возраста задачи"
        else:
            summary = "Недопустимые настройки вида доски"
        raise HTTPException(400, {"code": "invalid_card_style",
                                  "message": summary,
                                  "errors": invalid,
                                  "fields": fields})

    proj = _current_project()
    tasks_dir = Path(proj["tasks_dir"]) if proj else None
    if dispatch.SETTING in updates:
        if not tasks_dir:
            updates.pop(dispatch.SETTING)
        elif type(updates[dispatch.SETTING]) is not bool:
            raise HTTPException(400, "Автономный режим включается галочкой.")
    old_cfg = load_project_config(tasks_dir) if tasks_dir else load_global_config()
    if not tasks_dir:
        updates.pop("autonomy_branch", None)
    _validate_branches(updates)
    proposed = {**old_cfg, **updates}
    branch_changed = any(proposed.get(key) != old_cfg.get(key)
                         for key in ("integration_branch", "autonomy_branch"))
    if tasks_dir and proposed.get(dispatch.SETTING) and (branch_changed or not old_cfg.get(dispatch.SETTING)):
        check = dispatch.dispatch_git.readiness(tasks_dir, proposed)
        if not check["ready"]:
            raise HTTPException(400, check.get("error") or "Подтвердите ветку для поручений.")

    # Плоское состояние старых версий принадлежит прежнему боту. Привязываем
    # его до записи нового токена, иначе смена токена унаследует чужой курсор.
    # Боту, на которого переключились, отмечаем момент: накопленное в его
    # очереди в общем чате уже разобрал прежний бот
    if "telegram_token" in updates:
        old_token = str(old_cfg.get("telegram_token") or "")
        telegram_source.migrate_legacy_state(old_token)
        telegram_source.mark_switch(old_token, str(updates["telegram_token"] or ""))

    # Настройки проекта (жизненный цикл, имена артефактов) пишем в сам проект,
    # свойства инструмента (порт, тема) — в глобальный конфиг
    project_updates = {k: v for k, v in updates.items() if k in PROJECT_KEYS}
    global_updates = {k: v for k, v in updates.items() if k not in PROJECT_KEYS}

    if global_updates or not tasks_dir:
        save_global_config(global_updates or updates)
    cfg = (save_project_config(tasks_dir, project_updates) if tasks_dir and project_updates
           else (load_project_config(tasks_dir) if tasks_dir else load_global_config()))

    # Включённая возможность должна заработать по кнопке «Сохранить», а не
    # после перезапуска сервера: поллер стартует с конфигом, снятым при старте
    if updates.keys() & TELEGRAM_KEYS:
        restart_telegram_poller()
    if dispatch.SETTING in updates:
        _sync_dispatcher()
        watcher.send("changed")

    # Переименования мигрируют данные активного проекта вслед за конфигом
    migrations: list[str] = []
    if tasks_dir:
        migrations = apply_config_migrations(tasks_dir, old_cfg, cfg, body.moves)
    return {"config": cfg, "migrations": migrations}


@app.post("/api/config/preview")
def api_preview_config(body: ConfigIn) -> dict:
    """Что произойдёт с задачами при таком изменении конфига.

    Выключение статуса с непустым разделом — не то, что делают молча: UI
    спрашивает, куда переносить задачи, и предлагает предыдущий по порядку.

    Второе такое же решение — включение требования этапа: оно действует задним
    числом, и живые задачи, прошедшие этап раньше, упрутся на следующем шаге
    вперёд. Цена показывается до сохранения (`gated`), а не выясняется потом.
    """
    proj = _current_project()
    if not proj:
        return {"removals": [], "gated": []}
    tasks_dir = Path(proj["tasks_dir"])
    old_cfg = load_project_config(tasks_dir)
    new_cfg = {**old_cfg, **body.updates}
    return {"removals": pipeline_removals(tasks_dir, old_cfg, new_cfg),
            "gated": gate_impact(tasks_dir, old_cfg, new_cfg)}


# --- Доска и задачи ---

@app.post("/api/telegram/check")
def api_telegram_check(body: TelegramCheckIn) -> dict:
    """Живой ли токен. Имя бота человек должен увидеть своими глазами."""
    token = (body.token or "").strip()
    if not token:
        raise HTTPException(400, "Токен не введён")
    proxy = (body.proxy or "").strip()
    try:
        telegram_source.parse_proxy(proxy)
        root = telegram_source.api_root({"telegram_api_root": body.api_root})
    except telegram_source.TelegramError as exc:
        # Неразобранный адрес — ошибка настройки, а не связи: так и скажем,
        # иначе человек будет искать причину в боте
        raise HTTPException(400, str(exc))
    try:
        me = telegram_source.get_me(token, proxy=proxy, api_root=root)
    except telegram_source.TelegramError as exc:
        # Наш текст уже называет причину целиком: префикс про бота увёл бы
        # человека не туда — бот тут может быть вовсе ни при чём
        raise HTTPException(400, str(exc))
    except Exception as exc:  # noqa: BLE001 — сеть или отказ API: скажем как есть
        raise HTTPException(400, f"Бот не отозвался: {exc}")
    return {"ok": True, "username": me.get("username", "")}


@app.get("/api/telegram/chats")
def api_telegram_chats() -> dict:
    """Чаты, которые бот видел с момента запуска.

    Так человек выбирает чат по имени: у групп id — отрицательное число вида
    -1001234567890, и искать его руками мучительно.

    Уже привязанные чаты в списке есть всегда, даже если бот их в этой сессии
    не встречал: иначе настроенная привязка невидима и нередактируема. Имя
    такого чата спрашивается у Bot API один раз и запоминается.
    """
    cfg = load_global_config()
    chats = telegram_source.seen_chats()
    known = {str(chat["id"]) for chat in chats}
    for chat_id in (cfg.get("telegram_chats") or {}):
        if str(chat_id) in known:
            continue
        try:
            chats.append({"id": int(chat_id),
                          "title": telegram_source.chat_title(cfg, chat_id)})
        except (TypeError, ValueError):
            continue  # мусор в привязке — показывать нечего
    return {"ok": True, "chats": chats}


@app.get("/api/autostart")
def api_autostart_status() -> dict:
    """Запускается ли Taskmark при входе в систему."""
    return {"ok": True, **autostart.status(ROOT_DIR)}


@app.post("/api/autostart")
def api_autostart_set(body: AutostartIn) -> dict:
    """Включить или выключить автозапуск.

    Отказ платформы — не ошибка сервера, а сведения для человека: на macOS и
    Linux автозагрузка заводится руками, и текст с командами возвращается ему.
    """
    result = autostart.enable(ROOT_DIR) if body.enabled else autostart.disable()
    if not result.get("ok"):
        raise HTTPException(400, result.get("error", "Не удалось изменить автозапуск"))
    return result


def _brainstorm_project(name: str) -> dict:
    """Адресат указан отправителем, а не глобальным выбором другой вкладки."""
    for project in registry.list_projects().get("projects", []):
        if project["name"] == name:
            return project
    raise HTTPException(404, f"Проект не найден: {name}")


@app.post("/api/brainstorm")
def api_brainstorm_update(body: BrainstormIn) -> dict:
    """Сообщить режим и этап брейншторма для превью задачи.

    Завершение снимает только указанный запуск. Состояние хранится до
    завершения, перезапуска сервера или 30 минут без обновления этапа.
    """
    project = _brainstorm_project(body.project)
    if not parse_task(Path(project["tasks_dir"]), body.task):
        raise HTTPException(404, f"Задача не найдена: {body.task}")
    try:
        brainstorm.activity.update(body.project, body.task, body.run,
                                   body.mode, body.phase, body.agent)
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    return {"ok": True}


@app.get("/api/brainstorm/{task_id}")
def api_brainstorm_state(task_id: str, project: str) -> dict:
    """Активные брейнштормы задачи в указанном проекте."""
    _brainstorm_project(project)
    return {"items": brainstorm.activity.get(project, task_id)}


@app.get("/api/brainstorm")
def api_brainstorm_snapshot(project: str) -> dict:
    """Активные брейнштормы и ссылки на последние протоколы проекта."""
    found = _brainstorm_project(project)
    tasks_dir = Path(found["tasks_dir"])
    cfg = load_project_config(tasks_dir)
    return {"items": brainstorm.activity.get(project),
            "results": brainstorm.log_results(tasks_dir / cfg.get("logs_dir", "logs"))}


@app.post("/api/notify")
def api_notify(body: NotifyIn) -> dict:
    """Сказать человеку то, что знает только агент: ход перешёл к нему.

    Вход в службу уведомлений **снаружи процесса**: агент живёт в терминале и
    ни про SSE, ни про порт знать не обязан — за него это делает развёрнутый
    `tasks/notify.py`.

    Отвечает `sent`, а не одним «ок»: уведомление могли отключить в настройках
    или доску просто не открыли, и обе причины стоит назвать вслух — иначе
    молчание всплывашки выглядит поломкой инструмента.
    """
    if not notices.external(body.kind):
        raise HTTPException(400, f"Уведомления вида «{body.kind}» шлют не снаружи")
    text = (body.text or "").strip()
    if not text:
        raise HTTPException(400, "Пустое уведомление не показывают")
    level = (body.level or "").strip()
    if level and level not in notices.LEVELS:
        raise HTTPException(400, f"Неизвестный уровень уведомления: {level}. "
                                 f"Известные: {', '.join(notices.LEVELS)}")
    if not notices.enabled(body.kind):
        return {"ok": True, "sent": False, "reason": "disabled"}
    notice = notices.emit(body.kind, text, level, agent=body.agent,
                          project=body.project, task=body.task, key=body.key)
    return {"ok": True, "sent": notice is not None,
            "reason": "" if notice else "no_listeners"}


class DismissIn(BaseModel):
    # Метка, которой источник пометил свои уведомления при отправке
    key: str


@app.post("/api/notify/dismiss")
def api_notify_dismiss(body: DismissIn) -> dict:
    """Убрать с доски то, что больше не ждёт человека.

    Зовёт тот же, кто звал: хук среды видит момент, когда человек ответил, а
    висящая после этого карточка говорит неправду. Доска закрыта или карточки
    уже истаяли — отзывать нечего, и это не ошибка.
    """
    key = (body.key or "").strip()
    if not key:
        raise HTTPException(400, "Отзыв без метки погасил бы чужие уведомления")
    return {"ok": True, "sent": notices.dismiss(key) is not None,
            "reason": "" if notices.audience() else "no_listeners"}


@app.get("/api/health")
def api_health() -> dict:
    """Жив ли сервер: версия, папка инструмента, активный проект."""
    proj = _current_project()
    # Расположение инструмента: лаунчер сверяет, чтобы не подключиться
    # к серверу, запущенному из другой (напр. удалённой) папки
    tool_dir = str(Path(__file__).parent.parent.parent.resolve())
    if not proj:
        return {"ok": False, "project": None, "report": None,
                "capabilities": CAPABILITIES, "tool_dir": tool_dir,
                "version": version.current()}
    tasks_dir = Path(proj["tasks_dir"])
    cfg = load_project_config(tasks_dir)
    report = validate_project(tasks_dir, cfg)
    report["ok"] = report["ok"] and True
    # Health читает любой процесс машины, а доске отсюда нужны только флаги вида
    public = {k: v for k, v in cfg.items() if k not in SECRET_KEYS}
    return {"ok": report["ok"], "project": proj, "config": public, "report": report,
            "capabilities": CAPABILITIES, "tool_dir": tool_dir,
            "version": version.current()}


@app.get("/api/board")
def api_board() -> dict:
    """Доска активного проекта: колонки со строками задач и отчёт о структуре."""
    tasks_dir, cfg, report = _validate_or_400()
    pipeline = load_pipeline(cfg)
    board = parse_board(tasks_dir / cfg.get("board_file", "board.md"), pipeline)
    # Технический раздел починки колонкой не показываем: он для записей,
    # у которых не осталось файла, а не для работы
    board["columns"] = visible_columns(board, cfg)
    annotate_epics(tasks_dir, board)
    # Метки из файла задачи: тип («что это за работа» — кружок с буквой),
    # размер («сколько тут работы» — буквы S…XL) и прогресс плана работы.
    # В строке board.md их нет, как и эпика; читаются одним проходом
    annotate_marks(tasks_dir, board, cfg, pipeline)
    # Причина простоя есть только во frontmatter — карточке она нужна, чтобы
    # маркер «стоит» рисовался без открытия задачи
    annotate_stall(tasks_dir, board, pipeline)
    # Долг этапа тоже виден только из файла задачи — и только он объясняет,
    # почему агент упрётся при следующем движении вперёд
    annotate_debt(tasks_dir, board, cfg, pipeline)
    # Возраст в статусе берётся из строки доски, а до первого перехода — из
    # created файла задачи. Залежалость проверяется ещё и по времени правки
    # файла: порог считает бэкенд, превью получает уже готовый ответ
    annotate_age(tasks_dir, board, cfg, pipeline)
    # Свежесть — та же величина в другом масштабе: «правят прямо сейчас»
    # меряется минутами, а не днями, и живёт своим полем
    annotate_fresh(tasks_dir, board, cfg, pipeline)
    autonomy_enabled = dispatch.enabled(tasks_dir)
    dispatch.annotate_board(tasks_dir, board, pipeline)
    board["report"] = report
    board["config"] = {
        # Фронт рисует колонки, порядок, цвета и правила DnD по пайплайну;
        # queue_section/queued_status оставлены для старых сборок фронта
        "pipeline": pipeline.statuses(),
        "actions": pipeline.actions(),
        "queue_section": pipeline.section_of(pipeline.action("pick") or "") or "Queue",
        "queued_status": pipeline.action("pick"),
        "dnd_full_board": cfg.get("dnd_full_board", True),
        dispatch.SETTING: autonomy_enabled,
        # Размеры превью — доска рисует карточки по ним
        "card_style": card_style(cfg),
        # Сколько висит всплывашка: считает не она сама, а настройка
        "notice_seconds": notices.normalize_seconds(
            cfg.get("notice_seconds"), DEFAULTS["notice_seconds"]),
        # Громкость звука — там же, рядом со временем показа: показ получает
        # готовое число, а не лезет за ним в настройки отдельным запросом
        "notice_volume": notices.normalize_volume(
            cfg.get("notice_volume"), DEFAULTS["notice_volume"]),
    }
    return board


@app.get("/api/tasks/list")
def api_tasks_list(blocker_for: str = "") -> dict:
    """Список задач проекта — подсказки для blocked_by.

    С `blocker_for=TASK-NNN` отдаёт только тех, кем эту задачу вообще можно
    заблокировать: без себя, завершённых, отменённых, уже проставленных и
    всех, кто (пусть и через цепочку) ждёт её саму. Считает бэкенд — фронт
    не знает ни графа зависимостей, ни статусов чужих задач.
    """
    tasks_dir, cfg = _ctx()
    if blocker_for:
        return {"items": blocker_candidates(tasks_dir, cfg, blocker_for)}
    return {"items": list_all_tasks(tasks_dir)}


@app.get("/api/search")
def api_search(q: str = "") -> dict:
    """Живой фильтр доски: задачи, подходящие под запрос.

    text — остаток запроса без токенов отбора (`epic:…`): его подсвечивают.
    active — фильтр включён; без него пустая выдача неотличима от «фильтра нет».
    """
    tasks_dir, _cfg = _ctx()
    parsed = parse_query(q)
    return {"query": q, "text": parsed["text"],
            "active": bool(parsed["text"] or parsed["filters"]),
            "items": search_tasks(tasks_dir, q)}


@app.get("/api/assignees")
def api_assignees() -> dict:
    """Известные исполнители — подсказки поля в окне задачи.

    Список глобальный, а не проектный: человек ведёт несколько проектов одной
    машины, и заводить одни и те же имена в каждом он не станет.
    """
    return {"items": assignees()}


@app.get("/api/epics")
def api_epics() -> dict:
    """Реестр эпиков проекта — подсказки при создании задачи."""
    tasks_dir, _cfg = _ctx()
    return {"items": list_epics(tasks_dir)}


@app.get("/api/epics/{key}/tasks")
def api_epic_tasks(key: str) -> dict:
    """Состав эпика: его задачи в порядке маршрута проекта.

    Имя эпика отдаём тем же ответом: оно живёт только в реестре, и окну иначе
    пришлось бы ходить за ним вторым запросом. Неизвестный ключ — не ошибка:
    пустой состав и пустое имя, окно покажет это словами.
    """
    tasks_dir, cfg = _ctx()
    pipeline = load_pipeline(cfg)
    return {"key": key, "name": epic_name(tasks_dir, key),
            "tasks": epic_tasks(tasks_dir, key, pipeline)}


@app.get("/api/slice")
def api_task_slice(field: str, value: str) -> dict:
    """Срез задач по значению поля — автор, исполнитель — в порядке маршрута.

    Имя приходит от человека, поэтому параметром запроса, а не куском пути: в
    нём пробелы и кириллица. Поле тоже параметр: механизм один на любое поле.
    Неизвестное имя — не ошибка: пустой состав, окно скажет это словами.
    """
    tasks_dir, cfg = _ctx()
    pipeline = load_pipeline(cfg)
    return {"field": field, "value": value,
            "tasks": field_tasks(tasks_dir, field, value, pipeline)}


@app.get("/api/criteria-presets")
def api_criteria_presets() -> dict:
    """Пресеты критериев приёмки: встроенные + сохранённые пользователем.

    custom — подмножество пользовательских: только они удаляемы.
    """
    return {"presets": criteria_presets(), "custom": custom_criteria_presets()}


@app.post("/api/criteria-presets")
def api_add_criteria_preset(body: CriteriaPresetIn) -> dict:
    """Сохранить новый пресет глобально — он доступен из всех проектов."""
    if not body.text.strip():
        raise HTTPException(400, "Пустой пресет")
    return {"presets": add_criteria_preset(body.text),
            "custom": custom_criteria_presets()}


@app.delete("/api/criteria-presets")
def api_remove_criteria_preset(body: CriteriaPresetIn) -> dict:
    """Удалить пользовательский пресет (встроенные остаются)."""
    remove_criteria_preset(body.text)
    return {"presets": criteria_presets(), "custom": custom_criteria_presets()}


def _debt_item(req: dict) -> dict:
    """Требование для интерфейса: что это и может ли человек закрыть его сам.

    `confirm` означает «человек сказал» — его закрывает нажатие человека.
    Остальные предикаты закрываются работой, и кнопки для них нет
    """
    return {"id": req.get("id"), "text": requirement_text(req),
            "check": req.get("check"), "confirmable": req.get("check") == "confirm",
            # Требование входа закрывает человек и **сейчас**: обещать «агент
            # закроет позже» про имя исполнителя нельзя — агент его не знает.
            # `todo` — та же суть указанием, а не утверждением о выполненном:
            # в списке дел «исполнитель назначен» читается как «уже есть»
            "entry": bool(req.get("entry")),
            "todo": req.get("todo") or "",
            "stage": req.get("stage_label") or req.get("stage")}


@app.get("/api/task/{task_id}")
def api_task(task_id: str) -> dict:
    """Задача целиком: поля, текст и долг перед следующими этапами."""
    tasks_dir, cfg = _ctx()
    task = parse_task(tasks_dir, task_id)
    if not task:
        raise HTTPException(404, f"Задача не найдена: {task_id}")
    # Во frontmatter лежит ключ, а имя эпика — только в реестре
    task["epic_name"] = epic_name(tasks_dir, task["meta"].get("epic", ""))
    # Состояние простоя — производное от полей, считаем его на бэкенде, чтобы
    # разбор «~», списков и пустых значений жил в одном месте. Блокеры идут
    # с заголовком и статусом: по одному номеру не понять, далеко ли до
    # разблокировки, а фронт файлов задач не читает
    pipeline = load_pipeline(cfg)
    task["stall"] = stall_details(tasks_dir, task["meta"], pipeline)
    # Можно ли вообще ставить простой в этом статусе: в терминальном UI просто
    # не показывает кнопки — подпись про недоступное действие только шумит
    task["stall"]["can_set"] = can_stall(pipeline, task["meta"].get("status", ""))["ok"]
    # Спрашивает ли этап исполнителя: правило одно, и считает его бэкенд —
    # окно рисует поле по этому признаку, а не по списку статусов у себя
    task["can_assign"] = accepts_assignee(pipeline, task["meta"].get("status", ""))
    # Долг этапа: поля `confirmed`/`waived` окно рисует поимённо, а долг из них
    # не выводится — он считается по положению задачи и требованиям конфига
    debt = task_debt(tasks_dir, task_id, cfg, pipeline)
    task["debt"] = [_debt_item(r) for r in (debt.get("debt") or [])]
    # Списанные требования: в открытой задаче показываем всегда, в том числе у
    # закрытой — там смотрят историю решений, а не работают
    task["old_marks"] = old_requirement_marks(cfg, pipeline, task["meta"])
    task["waived"] = task_waivers(tasks_dir, task_id, cfg, pipeline)
    task["dispatch_enabled"] = dispatch.enabled(tasks_dir)
    task["dispatch"] = dispatch.visible_state(tasks_dir, task_id, task_status=task["meta"].get("status", ""),
                                               pipeline=pipeline)
    workspace = dispatch.workspace_view(tasks_dir, task_id)
    if task["dispatch_enabled"] or workspace:
        task["workspace"] = workspace
    return task


class DispatchCaller(BaseModel):
    """Чат, из которого выполнена команда. Скрипты прежних версий среду не называют."""
    harness: Literal["codex", "claude", "opencode"] = "codex"
    executor: bool = False


class DispatchIn(DispatchCaller):
    tasks_dir: str
    session_id: str = Field(default="", max_length=128)
    operation: Literal["start", "status", "question", "resolve", "reply", "checked", "accept", "reconciled",
                       "recheck", "prepare", "integrate", "delivered", "confirm", "cleanup", "gate",
                       "cleanup_report", "inbox", "seen", "refresh", "resume", "return", "withdraw", "replace",
                       "summary", "result", "blocked", "message"] = "start"
    text: str = Field(default="", max_length=4000)
    question_id: str = Field(default="", max_length=128)
    question_version: int | None = Field(default=None, gt=0)
    request_id: str = Field(default="", max_length=128)
    run_id: int | None = Field(default=None, gt=0)
    event_id: int | None = Field(default=None, gt=0)
    executor_session_id: str = Field(default="", max_length=128)
    reply_source: Literal["lead", "telegram"] = "lead"
    local: bool = False
    interrupted: bool = False  # Чат открыли после оборванного хода: к входящим нужна сводка.
    executor_harness: Literal["", "codex", "claude", "opencode", "same"] = ""
    new_executor: bool = False
    no_other_chat: bool = False
    from_release: bool = False
    from_lead: bool = False  # Решил или принял ведущий, а не человек.
    context: str = Field(default="", max_length=4000)
    constraints: str = Field(default="", max_length=4000)
    allowed_task_id: str = Field(default="", max_length=32)
    model: str = Field(default="", max_length=128)
    effort: str = Field(default="", max_length=32)


class DispatchMessageIn(BaseModel):
    run_id: int = Field(gt=0)
    session_id: str = Field(min_length=1, max_length=128)
    request_id: str = Field(min_length=1, max_length=128)
    text: str = Field(min_length=1, max_length=4000)


class DispatchReplyIn(DispatchMessageIn):
    session_id: str = Field(default="", max_length=128)  # У нового исполнителя сессия ещё не открыта.
    question_id: str = Field(min_length=1, max_length=128)
    question_version: int = Field(gt=0)


class DispatchQueueIn(DispatchCaller):
    executor_harness: Literal["", "codex", "claude"] = ""
    tasks_dir: str
    session_id: str = Field(min_length=1, max_length=128)
    operation: Literal["start", "status", "approve", "pause", "resume", "stop", "finish", "lead-answers", "user-answers"]
    lead_answers: bool = False
    request_id: str = Field(default="", max_length=128)
    queue_id: int | None = Field(default=None, gt=0)
    mode: Literal["once", "automatic", "confirm"] | None = None
    all_tasks: bool = False
    allowed_task_ids: list[str] = Field(default_factory=list)
    max_tasks: int | None = Field(default=None, gt=0, le=2_147_483_647)
    proposal_id: int | None = Field(default=None, gt=0)
    run_id: int | None = Field(default=None, gt=0)
    turn_id: str = Field(default="", max_length=128)
    text: str = Field(default="", max_length=4000)
    context: str = Field(default="", max_length=4000)
    constraints: str = Field(default="", max_length=4000)


def _dispatch_project(path: str, request: Request) -> Path:
    loopback = {"127.0.0.1", "::1", "localhost"}
    if (not request.client or request.client.host not in loopback
            or request.url.hostname not in loopback or request.headers.get("X-Taskmark-Dispatch") != "local"):
        raise HTTPException(403, "Поручение принимается от локального скрипта задач.")
    tasks_dir = Path(path).resolve()
    if not registry.find_project(tasks_dir):
        raise HTTPException(404, "Папка задач не зарегистрирована в Taskmark.")
    return tasks_dir


def _refuse_executor(body: DispatchCaller) -> None:
    if body.executor:
        raise HTTPException(403, "Исполнителю доступны только команды выданного ему поручения.")


class TransferIn(DispatchCaller):
    tasks_dir: str
    session_id: str
    operation: Literal["transfer", "outgoing"] = "transfer"
    items: list[str] | None = None
    confirm: str = ""
    executor_choice: Literal["", "same", "codex", "claude"] = ""


@app.post("/api/dispatch/transfer")
def api_dispatch_transfer(body: TransferIn, request: Request) -> dict:
    """Сверить состав передачи или подтвердить смену ведущего чата."""
    if request.headers.get("X-Taskmark-Dispatch") == "board":
        tasks_dir = Path(body.tasks_dir).resolve()
        if not registry.find_project(tasks_dir) or body.operation != "transfer":
            raise HTTPException(404, "Проект недоступен.")
    else:
        tasks_dir = _dispatch_project(body.tasks_dir, request)
    _refuse_executor(body)
    if body.harness not in dispatch.LEAD_HARNESSES:
        raise HTTPException(409, {"code": "transfer_target", "message":
                                  f"Ведущий чат в {HARNESS_NAMES[body.harness]} пока недоступен."})
    target = body.session_id.strip()
    target_name = None
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", target):
        raise HTTPException(400, {"code": "transfer_target", "message": "Укажите ID нового чата."})
    if request.headers.get("X-Taskmark-Dispatch") == "board":
        if not dispatch.enabled(tasks_dir):
            raise HTTPException(403, "Автономный режим выключен.")
        try:
            snapshot = dispatch.ADAPTERS[body.harness]().read(target, turns=False)
        except Rejected as exc:
            raise HTTPException(409, {"code": "transfer_target", "message": "Чат не найден. Проверьте ID."}) from exc
        except Unavailable as exc:
            raise HTTPException(503, "Codex недоступен. Проверьте подключение и повторите попытку.") from exc
        target_name = snapshot.name
        if not snapshot.cwd or not snapshot.cwd.is_relative_to(tasks_dir.parent):
            raise HTTPException(409, {"code": "transfer_target",
                                      "message": "Укажите ID чата в папке выбранного проекта."})
    try:
        if body.confirm:
            dispatch.attach_lead(body.harness, target, tasks_dir)
        with dispatch._delivery_lock:
            result = dispatch_transfer.transfer(tasks_dir, target, body.items, body.confirm,
                                                outgoing=body.operation == "outgoing", harness=body.harness,
                                                executor=body.executor_choice)
    except dispatch_transfer.InvalidTarget as exc:
        raise HTTPException(exc.status, {"code": "transfer_target", "message": str(exc)}) from exc
    except dispatch.DispatchError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    if target_name:
        result["target_name"] = target_name
    if body.confirm:
        watcher.send("changed")
    return result


@app.post("/api/dispatch/queue/control")
def api_dispatch_queue(body: DispatchQueueIn, request: Request) -> dict:
    """Запустить или настроить ограниченный проход Codex по живой очереди проекта."""
    tasks_dir = _dispatch_project(body.tasks_dir, request)
    _refuse_executor(body)
    try:
        return dispatch.queue_command(tasks_dir, body.session_id, body.operation,
                                      **body.model_dump(exclude={"tasks_dir", "session_id", "operation", "executor"}))
    except dispatch.DispatchError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


class CancelLimitIn(BaseModel):
    run_id: int = Field(gt=0)
    event_id: int = Field(gt=0)


@app.post("/api/dispatch/{task_id}/cancel-limit")
def api_cancel_limit(task_id: str, body: CancelLimitIn, request: Request) -> dict:
    """Отменить автопродолжение поручения после восстановления лимита Codex."""
    if request.headers.get("X-Taskmark-Dispatch") != "board":
        raise HTTPException(403, "Отмена доступна в диспетчере.")
    tasks_dir, _ = _ctx()
    try:
        dispatch.store.cancel_limit(tasks_dir, task_id, body.run_id, body.event_id)
    except dispatch.DispatchError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    watcher.send("changed")
    return {"ok": True}


@app.post("/api/dispatch/wake")
def api_dispatch_wake() -> dict:
    """При возврате на доску приблизить сверку поручений с неизвестным исходом."""
    tasks_dir, _ = _ctx()
    dispatch.store.wake_probes(tasks_dir)
    return {"ok": True}


@app.get("/api/dispatch/overview")
def api_dispatch_overview() -> dict:
    """Панель диспетчера по проектам."""
    return dispatch_overview.overview()


@app.get("/api/dispatch/history/{task_id}")
def api_dispatch_history(task_id: str, project: str) -> dict:
    """История поручений задачи."""
    try:
        return dispatch_overview.history(project, task_id)
    except dispatch.DispatchError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@app.get("/api/dispatch/statistics")
def api_dispatch_statistics(start: str, end: str) -> dict:
    """Число задач со сдачей, приёмкой и закрытием за период.

    Начало включается, конец исключается. Обе границы в ISO 8601 с часовым поясом.
    """
    try:
        return dispatch_overview.statistics(start, end)
    except dispatch.DispatchError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@app.get("/api/dispatch/{task_id}")
def api_dispatch_state(task_id: str) -> dict:
    """Текущее состояние поручения и открытый вопрос в карточке."""
    tasks_dir, _ = _ctx()
    return {"dispatch": dispatch.visible_state(tasks_dir, task_id),
            "workspace": dispatch.workspace_view(tasks_dir, task_id)}


@app.post("/api/dispatch/{task_id}/accept")
def api_dispatch_accept(task_id: str, request: Request) -> dict:
    """Завершить приёмку поручения, переданного по прежнему порядку."""
    if request.headers.get("X-Taskmark-Dispatch") != "local":
        raise HTTPException(403, "Приёмка запускается из карточки задачи.")
    tasks_dir, _ = _ctx()
    try:
        result = dispatch.accept_workspace(tasks_dir, task_id)
    except dispatch.DispatchError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    watcher.send("changed")
    return result


@app.post("/api/dispatch/{task_id}/reply")
def api_dispatch_reply(task_id: str, body: DispatchReplyIn, request: Request) -> dict:
    """Сохранить адресный ответ из карточки для доставки в сессию Codex."""
    if request.headers.get("X-Taskmark-Dispatch") != "board":
        raise HTTPException(403, "Этот ответ отправляется из карточки задачи.")
    if not re.fullmatch(r"TASK-[0-9]{3,}", task_id):
        raise HTTPException(400, "Укажите номер задачи TASK-NNN.")
    tasks_dir, _ = _ctx()
    try:
        result = dispatch.send_reply(tasks_dir, task_id, body.run_id, body.session_id, body.question_id,
                                     body.question_version, "board", body.request_id, body.text)
    except dispatch.DispatchError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    watcher.send("changed")
    return result


@app.post("/api/dispatch/{task_id}/message")
def api_dispatch_message(task_id: str, body: DispatchMessageIn, request: Request) -> dict:
    """Сохранить свободное сообщение из карточки для доставки исполнителю Codex."""
    if request.headers.get("X-Taskmark-Dispatch") != "board":
        raise HTTPException(403, "Это сообщение отправляется из карточки задачи.")
    if not re.fullmatch(r"TASK-[0-9]{3,}", task_id):
        raise HTTPException(400, "Укажите номер задачи TASK-NNN.")
    tasks_dir, _ = _ctx()
    try:
        result = dispatch.send_message(tasks_dir, task_id, body.run_id, body.session_id, body.request_id, body.text)
    except dispatch.DispatchError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    watcher.send("changed")
    return result


@app.post("/api/dispatch/{task_id}")
def api_dispatch_request(task_id: str, body: DispatchIn, request: Request) -> dict:
    """Принять явное поручение Codex или обновление от сессии-исполнителя."""
    tasks_dir = _dispatch_project(body.tasks_dir, request)
    special = (body.operation, task_id) in {("inbox", "inbox"), ("seen", "queue")}
    if not special and not re.fullmatch(r"TASK-[0-9]{3,}", task_id):
        raise HTTPException(400, "Укажите номер задачи TASK-NNN.")
    operation = body.operation
    if body.event_id:
        operation = {"resume": "recover", "question": "recover-question"}.get(operation, operation)
    try:
        if body.executor:
            dispatch.check_executor(dispatch.store.find(tasks_dir, task_id), body.harness, body.session_id, operation)
        if body.executor_harness == "same" and operation != "replace":
            raise dispatch.DispatchError("Прежнего исполнителя выбирают при передаче управления или замене.", 400)
        try:
            choice = dispatch_choice.checked(body.model, body.effort)
        except ValueError as exc:
            raise dispatch.DispatchError(str(exc), 400) from exc
        if any(choice) and operation not in {"start", "return", "resume", "recover", "replace"}:
            raise dispatch.DispatchError("Модель и уровень называют при выдаче, возврате, продолжении остановленной "
                                         "работы и замене исполнителя.", 400)
        if operation == "replace":
            if body.executor_harness == "opencode":
                raise dispatch.DispatchError("Исполнитель OpenCode пока недоступен.", 403)
            result = dispatch_replace.replace_command(tasks_dir, task_id, body.session_id, body.executor_harness,
                                                      body.request_id, choice)
            watcher.send("changed")
            return result
        if body.operation == "start":
            result = dispatch.submit(tasks_dir, task_id, body.session_id, body.text,
                                     local=body.local, context=body.context, constraints=body.constraints,
                                     allowed_task_id=body.allowed_task_id, harness=body.harness,
                                     executor_harness=body.executor_harness, choice=choice)
            if result["route"] == "local" and result.get("cwd"):
                watcher.send("changed")
            return result
        if body.operation == "status":
            return dispatch.status(tasks_dir, task_id)
        if operation in {"return", "withdraw"}:
            result = dispatch.return_command(tasks_dir, task_id, body.session_id, operation, body.text,
                                             body.request_id, harness=body.harness,
                                             executor_harness=body.executor_harness,
                                             new_executor=body.new_executor, no_other_chat=body.no_other_chat,
                                             from_release=body.from_release, choice=choice)
            watcher.send("changed")
            return result
        if operation in dispatch.LEAD_ACTIONS or operation in {"inbox", "seen"}:
            result = dispatch.lead_command(tasks_dir, task_id, body.session_id, operation,
                                           body.text, body.request_id, body.event_id, choice)
            if operation == "inbox" and body.interrupted:
                result.update(dispatch_summary.summary(tasks_dir, body.session_id))
            if operation in dispatch.LEAD_ACTIONS:
                watcher.send("changed")
            return result
        if body.operation == "reply":
            result = dispatch.send_reply(tasks_dir, task_id, body.run_id, body.executor_session_id,
                                         body.question_id, body.question_version, body.reply_source,
                                         body.request_id, body.text, body.session_id, by_lead=body.from_lead)
            watcher.send("changed")
            return result
        if body.operation == "message":
            result = dispatch.send_lead_message(tasks_dir, task_id, body.session_id, body.request_id, body.text)
            watcher.send("changed")
            return result
        if body.operation == "gate":
            dispatch.check_handoff(tasks_dir, task_id, body.text)
            return {"ok": True}
        if body.operation == "accept":
            with dispatch._delivery_lock:
                dispatch.check_lead(dispatch.store.find(tasks_dir, task_id), body.harness, body.session_id)
                result = dispatch.accept_workspace(tasks_dir, task_id)
            watcher.send("changed")
            return result
        if body.operation in {"prepare", "integrate", "delivered", "confirm", "cleanup"}:
            result = dispatch.delivery_command(tasks_dir, task_id, body.session_id, body.operation, body.text,
                                               body.harness, by_lead=body.from_lead)
            watcher.send("changed")
            return result
        result = dispatch.agent_update(tasks_dir, task_id, body.session_id, body.operation,
                                       body.text, body.question_id, body.question_version, body.request_id)
        if body.operation in {"question", "resolve"}:
            watcher.send("changed")
        return result
    except dispatch.DispatchError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@app.get("/api/tasks/{task_id}/move-debt")
def api_move_debt(task_id: str, section: str) -> dict:
    """С каким долгом задача окажется в целевом разделе.

    Спрашивается доской **до** переноса: рука человека не гейтится, но цену
    движения он должен видеть заранее, а не узнавать её от агента через два
    этапа. Ничего не пишет — это вопрос, а не действие.

    `terminal` — цель в конце маршрута. Список требований там тот же, но
    называть его долгом нельзя: в терминальном статусе долг не считается
    (`crossed`), и обещание «агент закроет позже» неисполнимо — задача
    закрыта, закрывать требование некому. Это, наоборот, последний момент,
    когда его ещё можно выполнить, и окно должно сказать именно так.
    """
    tasks_dir, cfg = _ctx()
    pipeline = load_pipeline(cfg)
    target = pipeline.status_for_section(section)
    if not target:
        return {"ok": True, "task": task_id, "debt": []}
    debt = move_debt(tasks_dir, task_id, cfg, target, pipeline)
    return {"ok": True, "task": task_id, "target": target,
            "terminal": is_terminal(pipeline, target),
            "debt": [_debt_item(r) for r in debt]}


class ConfirmIn(BaseModel):
    ids: list[str]
    section: str | None = None


class CommentIn(BaseModel):
    text: str


@app.post("/api/tasks/{task_id}/comment")
def api_add_comment(task_id: str, body: CommentIn) -> dict:
    """Дописать комментарий человека в хронологию задачи.

    Отдельный эндпоинт, а не правка секции: «Комментарии» — хронология, и
    строка в ней складывается из системного времени, подписи источника и сути.
    Отдай эту секцию текстовому редактору — и время можно будет выдумать, а
    прежние строки переписать; ровно от этого её и защищают.
    """
    tasks_dir, _cfg = _ctx()
    path = find_task_file(tasks_dir, task_id)
    if path is None:
        raise HTTPException(404, f"Задача не найдена: {task_id}")
    note = append_note(path, body.text)
    if note is None:
        raise HTTPException(400, "Пустой комментарий не записывается")
    return {"ok": True, "note": note}


@app.post("/api/tasks/{task_id}/reveal")
def api_task_reveal(task_id: str) -> dict:
    """Показать файл задачи в файловом менеджере системы, выделив его."""
    tasks_dir, _cfg = _ctx()
    path = find_task_file(tasks_dir, task_id)
    if path is None:
        raise HTTPException(404, f"Задача не найдена: {task_id}")
    try:
        reveal.reveal(path)
    except reveal.RevealError as exc:
        raise HTTPException(500, str(exc)) from exc
    return {"ok": True}


@app.post("/api/tasks/{task_id}/confirm")
def api_confirm(task_id: str, body: ConfirmIn) -> dict:
    """Подтвердить требования этапа от имени человека.

    Только предикат `confirm`: он и означает «человек сказал», а решать за
    человека агент не вправе. Требования, которые закрываются работой (чеклист,
    секции, поля), отсюда не закрываются — их подтверждать нечем.
    """
    tasks_dir, cfg = _ctx()
    result = confirm_requirements(tasks_dir, task_id, body.ids, body.section or "",
                                  cfg, load_pipeline(cfg))
    if not result.get("ok"):
        raise HTTPException(404, result.get("error", "Задача не найдена"))
    return result


@app.post("/api/requires/exceptions")
def api_apply_requires_exceptions() -> dict:
    """Дописать в требования проекта исключения, появившиеся в поставке.

    Правит **только** `except_types` и только дописыванием: `requires` —
    настройки пользователя, он мог переписать формулировку или снять требование
    ещё с каких-то типов. Приведение к эталону затёрло бы его работу, поэтому
    остального конфига эта кнопка не касается вовсе.
    """
    tasks_dir, cfg = _ctx()
    updated, applied = apply_preset_exceptions(cfg, load_pipeline(cfg).statuses())
    if not applied:
        return {"ok": True, "applied": []}
    save_project_config(tasks_dir, {"requires": updated["requires"]})
    return {"ok": True, "applied": applied}


@app.post("/api/requires/types-reviewed")
def api_mark_types_reviewed() -> dict:
    """Отметить типы задач просмотренными: спрашиваем про них один раз.

    Ничего не настраивает — требования человек правит сам, и решить за него,
    относится ли его требование к новому типу, нельзя. Задача этой отметки одна:
    не спрашивать второй раз. Вечная строка в баннере обесценивает соседние.
    """
    tasks_dir, cfg = _ctx()
    types = unreviewed_task_types(cfg, load_pipeline(cfg).statuses())
    if not types:
        return {"ok": True, "marked": []}
    known = list(cfg.get(KNOWN_TYPES_FIELD) or [])
    save_project_config(tasks_dir, {KNOWN_TYPES_FIELD: known + types})
    return {"ok": True, "marked": types}


@app.get("/api/tasks/stalled")
def api_stalled() -> dict:
    """Что сейчас стоит и почему — срез простоя по всем задачам проекта."""
    tasks_dir, cfg = _ctx()
    return stalled_tasks(tasks_dir, load_pipeline(cfg))


@app.post("/api/tasks")
def api_create_task(body: TaskIn) -> dict:
    """Создать задачу: файл из шаблона и строку на доске."""
    tasks_dir, cfg, report = _validate_or_400()
    if not report["features"]["create_task"]:
        raise HTTPException(400, "Создание задач отключено: нет create_task.py")
    # Новый ключ эпика пополняет реестр: имя эпика хранится только там, и
    # задача не должна ссылаться на эпик, которого никто не знает по имени
    if body.epic.strip():
        register_epic(tasks_dir, body.epic, body.epic_name)

    # Автор задачи, заведённой из окна: сама доска. Полем формы это не
    # спрашивают — человек, сидящий за доской, и есть «доска», а имени его
    # инструмент не знает. Из чата приезжает ник, у агента — имя его модели
    result = create_task(tasks_dir, cfg, {**body.model_dump(),
                                          "author": BOARD_AUTHOR})
    if not result.get("ok"):
        raise HTTPException(400, result.get("error", "Ошибка создания задачи"))

    # Пауза скрипту создания неизвестна: он знает только блокировки. Ставим её
    # отдельным шагом — копия задачи наследует простой оригинала целиком, а
    # половина простоя врала бы о том, чего задача ждёт
    if body.paused.strip() and result.get("id"):
        set_paused(tasks_dir, result["id"], body.paused)

    # Сразу в живую очередь: задача создаётся в бэклог и переносится
    if body.target == "queue" and result.get("id"):
        position = 0 if body.queue_position == "start" else None
        pipeline = load_pipeline(cfg)
        queue_section = pipeline.section_of(pipeline.action("pick") or "")
        if not queue_section:
            raise HTTPException(400, "В пайплайне нет статуса очереди")
        move = move_task(tasks_dir, cfg, result["id"], queue_section, position)
        if not move.get("ok"):
            raise HTTPException(400, f"Задача создана, но не попала в очередь: {move.get('error')}")
        result["status"] = move.get("status")
    return result


@app.patch("/api/tasks/{task_id}")
def api_update_task(task_id: str, body: TaskUpdateIn) -> dict:
    """Обновить поля задачи.

    title — переименовывает файл и правит доску; blocked_by и paused — причины
    простоя во frontmatter (статус и раздел доски при этом не меняются).
    """
    tasks_dir, cfg, _report = _validate_or_400()
    board_path = tasks_dir / cfg.get("board_file", "board.md")

    result: dict = {"ok": True}

    if body.title is not None:
        renamed = set_task_title(tasks_dir, task_id, body.title)
        if not renamed.get("ok"):
            raise HTTPException(400, renamed.get("error", "Ошибка переименования"))

        # Файл — источник правды: его переименовали, значит правка состоялась.
        # Строки на доске может не быть (задачу с доски убрали) — сообщаем это
        # флагом, а не ошибкой
        title, new_file = renamed["title"], renamed["file"]
        linked = relink_entry(board_path, task_id, new_file)
        titled = retitle_entry(board_path, task_id, title)
        result.update(
            title=title,
            file=new_file,
            board=bool(linked.get("ok") and titled.get("ok")),
        )

    if body.type is not None:
        typed = set_task_type(tasks_dir, task_id, body.type)
        if not typed.get("ok"):
            raise HTTPException(400, typed.get("error", "Ошибка смены типа"))
        result["type"] = typed["type"]

    if body.size is not None:
        sized = set_task_size(tasks_dir, task_id, body.size)
        if not sized.get("ok"):
            raise HTTPException(400, sized.get("error", "Ошибка смены размера"))
        result["size"] = sized["size"]

    if body.due is not None:
        dated = set_task_due(tasks_dir, task_id, body.due)
        if not dated.get("ok"):
            raise HTTPException(400, dated.get("error", "Ошибка смены срока"))
        result["due"] = dated["due"]

    if body.assignee is not None:
        # Исполнителя спрашивают не на каждом этапе: на своих задачу делает
        # тот, кто её взял. Правило спрашиваем у пайплайна — окно поле прячет,
        # а API обязано отказать: иначе прятание превращается в украшение.
        # Снятие имени разрешено всюду: задачу могли перенести с этапа
        # проверки, и застрявшее имя надо чем-то убирать
        name = " ".join(body.assignee.split())
        if name:
            task = parse_task(tasks_dir, task_id)
            status = (task or {}).get("meta", {}).get("status", "")
            pipeline = load_pipeline(cfg)
            if not accepts_assignee(pipeline, status):
                label = pipeline.label_of(status) if status else "—"
                raise HTTPException(
                    400, f"Этап «{label}» исполнителя не спрашивает — "
                         f"включить можно в настройках жизненного цикла")
        assigned = set_task_assignee(tasks_dir, task_id, name)
        if not assigned.get("ok"):
            raise HTTPException(400, assigned.get("error", "Ошибка назначения"))
        # Имя запоминается после записи, а не до: список подсказок не должен
        # пополняться тем, что в задачу не доехало
        if assigned["assignee"]:
            add_assignee(assigned["assignee"])
        result["assignee"] = assigned["assignee"]

    if body.epic is not None:
        # Сначала пишем в задачу: она же проверяет форму ключа. Регистрация
        # идёт следом — реестр не должен пополняться ключом, который отклонён
        epiced = set_task_epic(tasks_dir, task_id, body.epic)
        if not epiced.get("ok"):
            raise HTTPException(400, epiced.get("error", "Ошибка смены эпика"))
        if epiced["epic"]:
            register_epic(tasks_dir, epiced["epic"], body.epic_name)
        result["epic"] = epiced["epic"]
        result["epic_name"] = epic_name(tasks_dir, epiced["epic"])

    # Правка текста задачи: каждая секция пишется отдельно и точечно — пока
    # карточка открыта, в тот же файл пишет агент.
    # Список берём из реестра, а не перечисляем здесь: второй источник правды
    # уже приводил к тому, что новая секция до правки не доезжала
    for key, _heading in EDITABLE_SECTIONS:
        text = getattr(body, key, None)
        if text is None:
            continue
        saved = set_task_section(tasks_dir, task_id, key, text)
        if not saved.get("ok"):
            raise HTTPException(400, saved.get("error", "Ошибка правки задачи"))
        result.setdefault("sections", {})[key] = saved["text"]

    if body.blocked_by is not None or body.paused is not None:
        # Простой ставится не в любом статусе: у завершённой или отменённой
        # задачи «ждёт» — мусор в данных. Правило спрашиваем у бэкенда, чтобы
        # UI, API и set_status.py не разъехались в трактовках
        task = parse_task(tasks_dir, task_id)
        status = (task or {}).get("meta", {}).get("status", "")
        verdict = can_stall(load_pipeline(cfg), status)
        # Снятие простоя разрешено всегда: убрать мусор нужно и там, где
        # поставить его уже нельзя
        setting = bool(body.blocked_by) or bool((body.paused or "").strip())
        if setting and not verdict["ok"]:
            raise HTTPException(400, verdict["reason"])

    if body.blocked_by is not None:
        # Список задаётся целиком: у блокеров синхронно правится `blocks`,
        # снятые блокировки со второго конца убираются
        blocked = set_blocked_by(tasks_dir, task_id, body.blocked_by)
        if not blocked.get("ok"):
            raise HTTPException(400, blocked.get("error", "Ошибка простановки блокировки"))
        result["blocked_by"] = blocked["blocked_by"]
        if blocked["missing"]:
            result["missing"] = blocked["missing"]

    if body.paused is not None:
        paused = set_paused(tasks_dir, task_id, body.paused)
        if not paused.get("ok"):
            raise HTTPException(400, paused.get("error", "Ошибка простановки паузы"))
        result["paused"] = paused["paused"]

    return result


@app.get("/api/tasks/{task_id}/delete-plan")
def api_delete_plan(task_id: str) -> dict:
    """Что заденет удаление: название, статус и кого задача держит.

    Диалог подтверждения называет последствия до удаления, а не после.
    """
    tasks_dir, _cfg = _ctx()
    plan = delete_plan(tasks_dir, task_id)
    if not plan.get("ok"):
        raise HTTPException(404, plan.get("error", "Задача не найдена"))
    return plan


@app.delete("/api/tasks/{task_id}")
def api_delete_task(task_id: str) -> dict:
    """Удалить задачу: файл и строку доски за одно действие.

    Возможность выключена по умолчанию — проверку делает сам модуль удаления,
    чтобы правило было одним для доски и для любого другого клиента.
    """
    tasks_dir, cfg = _ctx()
    result = delete_task(tasks_dir, cfg, task_id)
    if not result.get("ok"):
        raise HTTPException(400, result.get("error", "Ошибка удаления задачи"))
    return result


@app.post("/api/tasks/{task_id}/move")
def api_move(task_id: str, body: MoveIn) -> dict:
    """Переместить задачу: сменить статус или место в разделе."""
    tasks_dir, cfg, _report = _validate_or_400()
    pipeline = load_pipeline(cfg)

    # Стоящую задачу берут в работу — это и есть то, от чего защищает
    # блокировка. Отказываем, пока клиент не подтвердил явно: тогда правило
    # соблюдает любой клиент, а не только доска (она спрашивает у пользователя
    # и повторяет вызов с confirm)
    target = pipeline.status_for_section(body.to_section) or ""
    try:
        dispatch.check_handoff(tasks_dir, task_id, target, pipeline)
    except dispatch.DispatchError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    if not body.confirm:
        verdict = move_confirmation(tasks_dir, pipeline, task_id, target)
        if verdict["confirm"]:
            raise HTTPException(400, {"code": "stall_confirm",
                                      "message": verdict["reason"]})

    result = move_task(tasks_dir, cfg, task_id, body.to_section, body.position,
                       body.after_task_id, body.group, reason=body.reason)
    if not result.get("ok"):
        # Код отличает «нужна причина отмены» от прочих ошибок: по нему доска
        # открывает поле ввода, а не показывает красную строку
        if result.get("code"):
            raise HTTPException(400, {"code": result["code"], "message": result["error"]})
        raise HTTPException(400, result.get("error", "Ошибка перемещения"))
    return result


@app.post("/api/queue/ensure")
def api_ensure_queue() -> dict:
    """Создать недостающий раздел очереди (кнопка на баннере доски)."""
    tasks_dir, cfg, _report = _validate_or_400()
    board_path = tasks_dir / cfg.get("board_file", "board.md")
    pipeline = load_pipeline(cfg)
    pick = pipeline.action("pick")
    if not pick:
        raise HTTPException(400, "В пайплайне нет статуса очереди")
    ensure_section(board_path, pipeline, pick)
    return {"ok": True}


@app.post("/api/board/sections/ensure")
def api_ensure_sections() -> dict:
    """Создать разделы под статусы пайплайна, которых нет на доске."""
    tasks_dir, cfg, _report = _validate_or_400()
    board_path = tasks_dir / cfg.get("board_file", "board.md")
    pipeline = load_pipeline(cfg)
    return {"ok": True, "created": ensure_pipeline_sections(board_path, pipeline)}


@app.get("/api/board/repair")
def api_board_repair_plan() -> dict:
    """Что разошлось между доской и файлами задач (предпросмотр починки)."""
    tasks_dir, cfg, _report = _validate_or_400()
    return plan_repair(tasks_dir, cfg)


@app.post("/api/board/repair")
def api_board_repair_apply() -> dict:
    """Применить починку: доска — источник правды, файлы подстраиваются."""
    tasks_dir, cfg, _report = _validate_or_400()
    return apply_repair(tasks_dir, cfg)


@app.get("/api/pipeline")
def api_pipeline() -> dict:
    """Пайплайн активного проекта и каталог доступных статусов (для настроек)."""
    tasks_dir, cfg = _ctx()
    pipeline = load_pipeline(cfg)
    return {
        "pipeline": pipeline.statuses(),
        "actions": pipeline.actions(),
        "catalog": [{"key": key, **meta} for key, meta in CATALOG.items()],
    }


@app.get("/api/pipeline/sources")
def api_pipeline_sources() -> dict:
    """Готовые жизненные циклы: пресеты и пайплайны других проектов реестра."""
    proj = _current_project()
    return {"items": list_sources(Path(proj["tasks_dir"]) if proj else None)}


# --- Помощь ---

@app.get("/api/license", response_class=PlainTextResponse)
def api_license() -> PlainTextResponse:
    """Лицензия текущей установки Taskmark из локального файла LICENSE."""
    return PlainTextResponse((ROOT_DIR / "LICENSE").read_text(encoding="utf-8"))


@app.get("/api/help")
def api_help() -> dict:
    """Разделы помощи: те же файлы docs/help, на которые ссылается README."""
    return {"items": help_docs.list_sections()}


# Объявлен до /api/help/{section_id}: иначе «search» разбирался бы как раздел
@app.get("/api/help/search")
def api_help_search(q: str = "") -> dict:
    """Места справки по запросу и то, чем их подсвечивать: `terms` и `phrase`."""
    highlight, items = help_docs.search_places(q)
    return {"query": q, **highlight, "items": items}


@app.get("/api/help/{section_id}")
def api_help_section(section_id: str) -> dict:
    """Раздел справки по его id."""
    section = help_docs.get_section(section_id)
    if not section:
        raise HTTPException(404, f"Раздел помощи не найден: {section_id}")
    return section


# Части поставки, расхождения которых разбираются в окне: многофайловые и
# одиночные файлы в tasks/ — разрешаются они одинаково
# Части, которые открываются в окне расхождений. Ровно те, что умеют
# устаревать (`outdated` в `ENV_PARTS`): у остальных сверять нечего — запись о
# хуке либо наша, либо её нет, а папка логов не бывает «не такой». Список
# держится производным, потому что разъехавшись он даёт кнопку, которая
# отвечает «неизвестная часть» — а чинить расхождение больше нечем
_DIFFABLE_PARTS = tuple(part["part"] for part in ENV_PARTS if part.get("outdated"))


@app.get("/api/agentic/stale")
def api_agentic_stale() -> dict:
    """Расхождения окружения активного проекта и чем их можно разрешить.

    `can_merge` — есть ли git: слияние выполняет `git merge-file`, и без него
    окно не должно предлагать кнопку, которая гарантированно откажет.
    """
    tasks_dir, cfg = _ctx()
    return {"items": agentic_stale_details(tasks_dir.parent, cfg),
            "can_merge": baseline.git_available()}


@app.get("/api/agentic/diff")
def api_agentic_diff(part: str, name: str) -> dict:
    """Diff элемента: сводный, «что нового в шаблоне» и «что своего в проекте»."""
    tasks_dir, cfg = _ctx()
    if part not in _DIFFABLE_PARTS:
        raise HTTPException(400, f"Неизвестная часть: {part}")
    result = agentic_diff(tasks_dir.parent, part, name, cfg)
    if not result.get("ok"):
        raise HTTPException(404, result.get("error", "Элемент не найден"))
    return result


class ResolveIn(BaseModel):
    part: str
    name: str
    action: str  # merge | template | keep


@app.post("/api/agentic/resolve")
def api_agentic_resolve(body: ResolveIn) -> dict:
    """Разрешить расхождение элемента: слить, взять шаблон или оставить своё."""
    tasks_dir, cfg = _ctx()
    if body.part not in _DIFFABLE_PARTS:
        raise HTTPException(400, f"Неизвестная часть: {body.part}")
    result = resolve_element(tasks_dir.parent, body.part, body.name, body.action, cfg)
    if not result.get("ok"):
        raise HTTPException(400, result.get("error", "Не удалось разрешить расхождение"))
    watcher.send("changed")
    return result


class RemoveIn(BaseModel):
    part: str
    name: str


@app.post("/api/agentic/remove")
def api_agentic_remove(body: RemoveIn) -> dict:
    """Удалить лишний элемент: скилл выключенной возможности и его обёртку.

    Удаляется только то, что при текущих настройках не поставляется, и только
    по кнопке: молча снести файл, который пользователь мог править, нельзя.
    Прежнее содержимое уходит в бэкап, как при обновлении из шаблона.
    """
    tasks_dir, cfg = _ctx()
    result = remove_element(tasks_dir.parent, body.part, body.name, cfg)
    if not result.get("ok"):
        raise HTTPException(400, result.get("error", "Не удалось удалить элемент"))
    watcher.send("changed")
    return result


@app.post("/api/scaffold")
def api_scaffold(body: ScaffoldIn | None = None) -> dict:
    """Развернуть структуру tasks/ и агентское окружение в активном проекте."""
    tasks_dir, cfg = _ctx()
    # None — «не задано»: пусть решает состав по выбранным средам, а не пустое значение
    options = {k: v for k, v in (body.model_dump() if body else {}).items() if v is not None}
    harnesses = options.get("harnesses")
    if harnesses is not None:
        # Выбор сред и волта делается в диалоге и живёт в конфиге проекта:
        # дальше по нему проверяется полнота поставки и считается эталон
        # скиллов, а сам диалог больше не спрашивают
        cfg = save_project_config(tasks_dir, {
            "harnesses": {h: bool(harnesses.get(h)) for h in HARNESSES},
            "vault": bool(options.get("vault"))})
    result = scaffold_project(tasks_dir, cfg, options)
    # Скрипт проекта только что обновился — теперь он знает про «Комментарии»,
    # и файлы задач можно переименовать вслед за ним, не дожидаясь рестарта
    rename_notes_section(tasks_dir, cfg)
    # Папки задач могло не быть до развёртывания — наблюдать было нечего
    _watch_projects()
    return {"ok": True, **result}


# --- Логи ---

@app.get("/api/logs")
def api_logs() -> dict:
    """Файлы логов проекта (`tasks/logs`)."""
    tasks_dir, cfg = _ctx()
    logs_path = tasks_dir / cfg.get("logs_dir", "logs")
    if not logs_path.is_dir():
        return {"files": []}
    files = [
        {"name": f.name, "size": f.stat().st_size, "mtime": f.stat().st_mtime}
        for f in sorted(logs_path.iterdir()) if f.is_file()
    ]
    return {"files": files}


# Объявлен до /api/logs/{name}: иначе «search» разбирался бы как имя файла
@app.get("/api/logs/search")
def api_logs_search(q: str = "") -> dict:
    """Места логов по запросу и то, чем их подсвечивать: `terms` и `phrase`."""
    tasks_dir, cfg = _ctx()
    logs_path = tasks_dir / cfg.get("logs_dir", "logs")
    highlight, items = search_log_places(logs_path, q)
    return {"query": q, **highlight, "items": items}


@app.get("/api/logs/{name}")
def api_log(name: str) -> dict:
    """Содержимое файла лога."""
    tasks_dir, cfg = _ctx()
    path = (tasks_dir / cfg.get("logs_dir", "logs") / name).resolve()
    if not str(path).startswith(str((tasks_dir / cfg.get("logs_dir", "logs")).resolve())):
        raise HTTPException(400, "Недопустимое имя файла")
    if not path.is_file():
        raise HTTPException(404, "Лог не найден")
    return {"name": name, "content": read_log_text(path), "kind": log_kind(name)}


# --- Жизненный цикл сервера ---

@app.post("/api/server/stop")
def api_server_stop() -> dict:
    """Остановить сервер."""
    port = int(os.environ.get("TASKBOARD_PORT", "8765"))
    lifecycle.stop_server(port)
    return {"ok": True, "action": "stop"}


@app.post("/api/server/restart")
def api_server_restart() -> dict:
    """Перезапустить сервер: применяет смену порта и перечитывает конфиги."""
    port = int(os.environ.get("TASKBOARD_PORT", "8765"))
    proj = _current_project()
    lifecycle.restart_server(port, proj["tasks_dir"] if proj else None)
    return {"ok": True, "action": "restart"}


# --- SSE ---

def _asset_ready(path: Path, size: int) -> bool:
    actual = path.stat().st_size
    if actual == size:
        return True
    # Git на Windows может заменить LF на CRLF при переносе сборки.
    return (actual > size and path.suffix in (".js", ".css")
            and len(path.read_bytes().replace(b"\r\n", b"\n")) == size)


def build_version(dist: Path, previous: str | None = None) -> str | None:
    """Версия готовой сборки. Во время записи и переноса файлы могут исчезать."""
    try:
        html = (dist / "index.html").read_text(encoding="utf-8")
        version = re.search(r'<meta name="taskboard-build" content="([a-f0-9]+)">', html)
        manifest = re.search(r'<!-- build-files (.+) -->\s*$', html)
        if version and manifest and version[1] != previous:
            files = json.loads(manifest[1])
            if files and all(_asset_ready(dist / name, size) for name, size in files.items()):
                return version[1]
    except (OSError, ValueError, AttributeError):
        pass
    return None


@app.get("/api/events")
async def api_events():
    """Поток событий (SSE): правки файлов задач и уведомления для доски."""
    q = watcher.subscribe()

    async def stream():
        try:
            yield "data: connected\n\n"
            enabled = all((DIST_DIR.parent / name).is_dir() for name in ("src", "node_modules"))
            previous = None
            next_check = 0.0
            while not watcher.stopped.is_set():
                if enabled and time.monotonic() >= next_check:
                    current = await asyncio.to_thread(build_version, DIST_DIR, previous)
                    next_check = time.monotonic() + 1
                    if current and current != previous:
                        previous = current
                        yield "data: " + json.dumps({"event": "build", "version": current}) + "\n\n"
                try:
                    msg = await asyncio.to_thread(q.get, timeout=1)
                    if msg == "shutdown":
                        return
                    yield f"data: {msg}\n\n"
                except Exception:
                    yield ": ping\n\n"  # keep-alive
        finally:
            watcher.unsubscribe(q)

    return StreamingResponse(stream(), media_type="text/event-stream")


def _document_api() -> None:
    """Разложить эндпоинты /api/* по группам и дать им заголовки из docstring.

    Первое предложение docstring — заголовок в /docs, остальное — описание. Сегмента
    нет в API_GROUPS — эндпоинт остаётся без группы, и это ловит test_api_docs.
    """
    group_of = {seg: name for name, _, segments in API_GROUPS for seg in segments}
    for route in app.routes:
        if not isinstance(route, APIRoute) or not route.path.startswith("/api/"):
            continue
        group = group_of.get(route.path.split("/")[2])
        if group and not route.tags:
            route.tags = [group]
        doc = inspect.cleandoc(route.endpoint.__doc__ or "")
        if doc:
            first, _, rest = doc.partition("\n")
            head, _, tail = first.partition(". ")
            route.summary = route.summary or head.strip().rstrip(".")
            route.description = f"{tail}\n{rest}".strip()


_document_api()


# --- Статика фронтенда ---

if DIST_DIR.is_dir():
    app.mount("/", StaticFiles(directory=str(DIST_DIR), html=True), name="frontend")
else:
    @app.get("/", include_in_schema=False)
    def no_frontend() -> dict:
        return {
            "ok": False,
            "message": "Фронтенд не собран: отсутствует taskboard/frontend/dist. "
                       "Запустите taskboard.py — bootstrap предложит сборку (нужен node).",
        }


def _telegram_tick(cfg: dict):
    """Что делать на каждом проходе цикла опроса чата.

    Попутчиков двое, и беда одного не должна отменять другого: наблюдатель за
    статусами читает одну доску на проект, напоминание о сроке — файлы задач, и
    ходят они с разной частотой (расписание внутри `due_watch`).
    """
    def tick() -> None:
        for run in (lambda: notify_watch.check_all(cfg, _notify_state),
                    lambda: due_watch.check_all(cfg, _due_state)):
            try:
                run()
            except Exception:  # noqa: BLE001 — проход переживает любую неудачу
                pass
    return tick


def restart_telegram_poller() -> None:
    """Поднять поллер заново по текущему конфигу.

    Зовётся и при старте, и при сохранении настроек: поллер снимает конфиг
    один раз, поэтому включение возможности иначе ждало бы перезапуска сервера.
    Выключенная возможность потока не создаёт — «перезапуск» её просто гасит.
    """
    global _stop_telegram_loop
    if _stop_telegram_loop is not None:
        _stop_telegram_loop()
    # Расписание напоминаний сбрасываем: человек только что правил настройки и
    # ждёт, что порог заработает сейчас, а не через час. Повторов это не даёт —
    # от них защищает отметка о посланном, а не молчание
    _due_state.clear()
    cfg = load_global_config()
    _stop_telegram_loop = telegram_source.start_polling(
        cfg, handle=lambda message: telegram_intake.handle(message, cfg=cfg),
        # Попутчики цикла — наблюдатель за статусами и напоминание о сроке:
        # своих таймеров им не нужно, а состояние переживает перезапуск
        # поллера — иначе сохранение настроек считалось бы первым проходом
        tick=_telegram_tick(cfg))


def start_watcher() -> None:
    """Навесить watcher на проекты реестра (вызывается при старте сервера)."""
    _watch_projects()


@app.on_event("startup")
def _startup() -> None:
    # В dev-режиме (uvicorn --reload) сервер живёт в подпроцессе,
    # поэтому watcher стартуем через событие, а не извне
    start_watcher()
    # Запись автозагрузки прежних версий не задавала рабочую папку и заводила
    # проект в системной папке Windows при каждом входе в систему (TASK-233).
    # Ведёт она сюда же, поэтому `stale` о ней молчит — чиним сами
    # …под защитой: автозапуск — удобство, и его сбой не повод не пустить
    # человека к доске. Незакрытое исключение здесь роняет старт сервера
    # целиком, и инструмент перестаёт запускаться вовсе (TASK-254)
    try:
        if autostart.refresh_if_outdated(ROOT_DIR):
            console.log("автозапуск: запись обновлена")
    except Exception as exc:
        console.log(f"автозапуск: запись не обновлена — {exc}")
    # Разовая чистка: прежние версии писали в глобальный конфиг слепок всех
    # дефолтов, и правки поставки переставали доезжать (TASK-088)
    migrate_global_config()
    # Имена системных артефактов перестали быть настройкой (TASK-053):
    # у кого они переименованы, возвращаем к именам поставки. Проходим по
    # всем проектам реестра, а не только по активному, — иначе миграция
    # ждала бы переключения на проект, где скиллы уже сломаны
    # …и там же секция «Заметки агента» переезжает в «Комментарии» (TASK-131):
    # имя описывало автора, а пишет туда и человек с доски. Проход идёт только
    # по проектам, где развёрнутый set_status.py про новое имя уже знает
    for proj in registry.list_projects().get("projects", []):
        tasks_dir = Path(proj["tasks_dir"])
        try:
            retire_artifact_names(tasks_dir)
            rename_notes_section(tasks_dir, load_project_config(tasks_dir))
            # …и ключ волта переезжает из эвристики по файлам в конфиг
            # проекта: автономный set_status.py читает только его
            record_vault_choice(tasks_dir)
        except Exception:
            pass
    # Проверка обновлений — фоном и только при согласии (update_check: auto).
    # В путь запроса доски сеть не попадает никогда
    cfg = load_global_config()
    updater.check_in_background(cfg)
    # …и дальше по таймеру: инструмент локальный, его держат запущенным днями,
    # а проверка «при старте» у такого пользователя не случается вовсе (TASK-125).
    # Находку доводим до открытой доски событием: точка в шапке читается из
    # кэша при загрузке страницы и сама бы не зажглась (TASK-126)
    global _stop_update_loop
    _stop_update_loop = updater.start_periodic_check(
        cfg, check=lambda c: updater.check_and_notify(c, ROOT_DIR))
    # Задачи из чата: поллер живёт тем же способом, что и проверка обновлений —
    # потоком-демоном внутри уже работающего сервера. Опрос и обработчик держат
    # один снимок конфига: иначе остановленный поллер мог бы записать последнюю
    # пачку старого бота под уже новый токен. Сохранение любой Telegram-настройки
    # перезапускает поллер, поэтому остальные поля тоже доезжают сразу
    restart_telegram_poller()
    _sync_dispatcher()


@app.on_event("shutdown")
def _shutdown() -> None:
    # Разорвать SSE-подписки: иначе открытый EventSource браузера
    # не даёт uvicorn завершить процесс при reload
    watcher.shutdown()
    if _stop_update_loop is not None:
        _stop_update_loop()
    if _stop_telegram_loop is not None:
        _stop_telegram_loop()
    dispatch.process.stop()
