"""Реестр проектов taskboard (~/.taskboard/projects.json)."""

from __future__ import annotations

import json
from pathlib import Path

from backend.config import GLOBAL_DIR, PROJECTS_FILE


def _real(tasks_dir: str) -> str:
    """Настоящий путь папки задач.

    Проект могли перенести и оставить на прежнем месте ссылку. Диспетчер, Git и
    поиск по реестру сравнивают настоящие пути, путь через ссылку для них чужой.
    """
    path = Path(tasks_dir)
    try:
        return str(path.resolve()) if path.is_absolute() else tasks_dir
    except (OSError, RuntimeError):  # Ссылка ведёт сама на себя или диск недоступен
        return tasks_dir


def _load() -> dict:
    """Прочитать реестр, при ошибке — пустая структура."""
    try:
        data = json.loads(PROJECTS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"active": None, "projects": []}
    for project in data.get("projects", []):
        if project.get("tasks_dir"):
            project["tasks_dir"] = _real(project["tasks_dir"])
    return data


def _save(data: dict) -> None:
    GLOBAL_DIR.mkdir(parents=True, exist_ok=True)
    PROJECTS_FILE.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _default_name(tasks_dir: Path) -> str:
    """Имя проекта по умолчанию — имя родительской папки tasks/."""
    return tasks_dir.parent.name or str(tasks_dir)


def list_projects() -> dict:
    """Вернуть реестр целиком; проекты — по имени, без учёта регистра.

    Порядок — только в ответе: файл хранит порядок добавления, и переписывать
    его ради показа незачем.
    """
    data = _load()
    data["projects"] = sorted(data.get("projects", []),
                              key=lambda p: (p["name"].casefold(), p["name"]))
    return data


def find_project(tasks_dir: Path) -> dict | None:
    """Запись проекта по папке задач или None, если такой нет в реестре."""
    tasks_dir = tasks_dir.resolve()
    for proj in _load().get("projects", []):
        if Path(proj["tasks_dir"]) == tasks_dir:
            return proj
    return None


def register_project(tasks_dir: Path, name: str | None = None, activate: bool = True) -> dict:
    """
    Зарегистрировать проект (или обновить существующий по tasks_dir).

    Дубликаты имён разрешаются числовым суффиксом.
    """
    tasks_dir = tasks_dir.resolve()
    data = _load()

    for proj in data["projects"]:
        if Path(proj["tasks_dir"]) == tasks_dir:
            if activate:
                data["active"] = proj["name"]
            _save(data)
            return proj

    base = name or _default_name(tasks_dir)
    existing = {p["name"] for p in data["projects"]}
    final = base
    n = 2
    while final in existing:
        final = f"{base}-{n}"
        n += 1

    proj = {"name": final, "tasks_dir": str(tasks_dir)}
    data["projects"].append(proj)
    if activate or not data["active"]:
        data["active"] = final
    _save(data)
    return proj


def remove_project(name: str) -> bool:
    """Удалить проект из реестра (файлы проекта не трогаются).

    Если удалён активный проект — активным становится следующий по списку
    (при удалении последнего — предыдущий).
    """
    data = _load()
    idx = next((i for i, p in enumerate(data["projects"]) if p["name"] == name), None)
    if idx is None:
        return False
    data["projects"].pop(idx)
    if data["active"] == name:
        if data["projects"]:
            nxt = data["projects"][idx] if idx < len(data["projects"]) else data["projects"][-1]
            data["active"] = nxt["name"]
        else:
            data["active"] = None
    _save(data)
    return True


def activate_project(name: str) -> dict | None:
    """Сделать проект активным, вернуть его запись."""
    data = _load()
    for proj in data["projects"]:
        if proj["name"] == name:
            data["active"] = name
            _save(data)
            return proj
    return None


def get_active() -> dict | None:
    """Вернуть запись активного проекта."""
    data = _load()
    for proj in data["projects"]:
        if proj["name"] == data["active"]:
            return proj
    return None
