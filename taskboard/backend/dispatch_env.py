"""Общие каталоги сред в worktree. Состав фиксируется при создании копии."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat
from uuid import uuid4

from backend import scaffold
from backend.config import stored_project_config


class EnvironmentError(RuntimeError):
    pass


DIRECTORIES = {
    "codex": ("skills", "hooks"),
    "claude": ("skills", "hooks"),
    "opencode": ("skills", "commands", "plugin"),
}
LINKS = {f".{key}/{name}" for key, names in DIRECTORIES.items() for name in names}
LINKS.add(scaffold.VAULT_DIR)
FILES = {f".{key}/.gitignore" for key in DIRECTORIES} | set(scaffold.HOOK_REGISTRATION_FILE.values())


def _plain(path: Path) -> bool:
    return path.resolve() == path and not path.is_symlink()


def _specs(root, key):
    """Записи поставки, которые есть в основной папке.

    Пока обновление ждёт в баннере, новых там ещё нет: копия не должна звать
    обработчик, которого в проекте не развернули.
    """
    return [spec for spec in scaffold.HOOK_REGISTRATIONS[key] if scaffold.hook_registered(root, key, [spec])]


def unregistered(cwd, root, active):
    """Файлы настроек копии, где не хватает записей из основной папки."""
    return [name for key, name in scaffold.HOOK_REGISTRATION_FILE.items()
            if active[key] and (specs := _specs(root, key)) and not scaffold.hook_registered(cwd, key, specs)]


def _own_part(entry, key, script):
    """Наша часть записи: только команды, которые пишет сам Taskmark."""
    command = scaffold._hook_command(key, script)
    handlers = [item for item in (entry.get("hooks") if isinstance(entry, dict) else None) or []
                if isinstance(item, dict) and item.get("command") in {command, command + " wait"}]
    return {"matcher": entry["matcher"], "hooks": handlers} if handlers and "matcher" in entry else None


def _registration(root, key):
    """Только записи Taskmark, в том числе прошлой версии, без чужих команд, разрешений и настроек."""
    path = root / scaffold.HOOK_REGISTRATION_FILE[key]
    if not _plain(path):
        raise EnvironmentError(f"Файл регистрации перенаправлен: {path}")
    data = scaffold._read_settings(root, key) or {}
    hooks = data.get("hooks")
    result = {}
    if isinstance(hooks, dict):
        scripts = dict.fromkeys(spec["script"] for spec in scaffold.HOOK_REGISTRATIONS[key])
        for event, entries in hooks.items():
            for entry in entries if isinstance(entries, list) else ():
                for script in scripts:
                    if own := _own_part(entry, key, script):
                        result.setdefault(event, []).append(own)
    if result:
        return json.dumps({"hooks": result}, ensure_ascii=False, indent=2).encode()


def _identity(path, root, name):
    if not _plain(path.parent):
        raise EnvironmentError(f"Каталог среды перенаправлен: {path.parent}")
    info = path.lstat()
    identity = [info.st_dev, info.st_ino]
    if name in LINKS:
        target = root / name
        junction = os.name == "nt" and getattr(info, "st_reparse_tag", 0) == stat.IO_REPARSE_TAG_MOUNT_POINT
        if ((junction or stat.S_ISLNK(info.st_mode)) and _plain(target.parent)
                and _plain(target) and target.is_dir() and path.resolve() == target):
            source = target.stat()
            return identity + [source.st_dev, source.st_ino]
    elif name in FILES and stat.S_ISREG(info.st_mode) and _plain(path):
        return identity + [hashlib.sha256(path.read_bytes()).hexdigest()]
    raise EnvironmentError(f"Изменилась цель или тип подключения: {path}")


def _pending(record):
    """Файл, который Taskmark как раз заменял: обрыв между заменой и слепком не выглядит чужой правкой."""
    return record.with_name("taskmark-env-pending.json")


def _load(cwd, root, record):
    owned = json.loads(record.read_text(encoding="utf-8")) if record.exists() else {}
    pending = _pending(record)
    if pending.exists():
        for name, saved in json.loads(pending.read_text(encoding="utf-8")).items():
            if name in owned and name in FILES and _identity(cwd / name, root, name) == saved:
                owned[name] = saved
    return owned


def refresh(cwd, root, record, active, git):
    """Дописать в файлы регистрации копии недостающие записи поставки, сохранив остальное.

    Файл, который Taskmark создал сам, остаётся на его учёте. Правленный кем-то
    другим с учёта снимается: очистка больше не удалит его вместе с правками.
    Файлы под Git обновляет перенос окружения, иначе записи попали бы в коммит задачи.
    """
    owned = _load(cwd, root, record)
    for key, name in scaffold.HOOK_REGISTRATION_FILE.items():
        path = cwd / name
        if not active or not active[key] or not path.is_file() or not _plain(path):
            continue
        current = _identity(path, root, name)
        if name in owned and owned[name] != current:
            del owned[name]
            record.write_text(json.dumps(owned), encoding="utf-8")
        data = scaffold._read_settings(cwd, key)
        specs = _specs(root, key)
        content = (None if data is None or scaffold.hook_registered(cwd, key, specs)
                   else scaffold.with_hooks(data, key, specs))
        if (content is None or git(cwd, "ls-files", "--", name).stdout
                or git(cwd, "check-ignore", "-q", "--", name, check=False).returncode):
            continue
        fresh = record.with_name(f"taskmark-{key}-{uuid4().hex}.json")
        try:
            fresh.write_bytes(content.encode("utf-8"))
            if name in owned:
                info = fresh.lstat()
                owned[name] = [info.st_dev, info.st_ino, hashlib.sha256(fresh.read_bytes()).hexdigest()]
                _pending(record).write_text(json.dumps({name: owned[name]}), encoding="utf-8")
            os.replace(fresh, path)
        finally:
            fresh.unlink(missing_ok=True)
        if name in owned:
            record.write_text(json.dumps(owned), encoding="utf-8")
            _pending(record).unlink(missing_ok=True)


def verify(cwd, root, record):
    owned = _load(cwd, root, record)
    for name, saved in owned.items():
        if name not in LINKS | FILES or _identity(cwd / name, root, name) != saved:
            raise EnvironmentError(f"Изменилось подключение среды: {name}")
    return owned


def detach(cwd, root, record, unlink):
    owned = verify(cwd, root, record)
    for name, saved in list(owned.items()):
        path = cwd / name
        if _identity(path, root, name) != saved:
            raise EnvironmentError(f"Подмена подключения: {name}")
        if name in LINKS:
            unlink(path)
        else:
            path.unlink()
        del owned[name]
        record.write_text(json.dumps(owned), encoding="utf-8")


def provision(cwd, tasks, record, git, link, unlink, exclude):
    root = tasks.parent
    if record.exists():
        verify(cwd, root, record)
        return
    cfg = stored_project_config(tasks)
    active = scaffold.harness_choice(cfg)
    planned = {}
    vault = scaffold.VAULT_DIR
    if (scaffold.uses_vault(root, cfg) and os.path.lexists(root / vault)
            and not git(root, "ls-files", "--", vault).stdout
            and not git(cwd, "ls-files", "--", vault).stdout):
        if not _plain(root / vault) or not (root / vault).is_dir():
            raise EnvironmentError(f"Неверная цель подключения: {root / vault}")
        if not git(root, "check-ignore", "-q", "--", vault, check=False).returncode:
            planned[vault] = None
    for key, names in DIRECTORIES.items():
        if not active or not active[key]:
            continue
        folder = f".{key}"
        for parent in (root / folder, cwd / folder):
            if not _plain(parent) or (parent.exists() and not parent.is_dir()):
                raise EnvironmentError(f"Неверный каталог среды: {parent}")
        for item in names:
            if key == "opencode" and item == "skills" and active["claude"]:
                continue
            name = f"{folder}/{item}"
            source = root / name
            if not os.path.lexists(source):
                continue
            if not _plain(source) or not source.is_dir():
                raise EnvironmentError(f"Неверная цель подключения: {source}")
            if git(root, "ls-files", "--", name).stdout or git(cwd, "ls-files", "--", name).stdout:
                continue
            if git(root, "check-ignore", "-q", "--", name, check=False).returncode:
                continue
            planned[name] = None
            if item == "hooks" and key in scaffold.HOOK_REGISTRATION_FILE:
                registration = scaffold.HOOK_REGISTRATION_FILE[key]
                if not git(cwd, "ls-files", "--", registration).stdout:
                    content = _registration(root, key)
                    if content:
                        planned[registration] = content
        # Локальный .gitignore из основной папки часто сам игнорируется.
        missing = [Path(n).name for n in planned if Path(n).parent.name == folder
                   and git(cwd, "check-ignore", "-q", "--", n, check=False).returncode]
        if missing:
            planned[f"{folder}/.gitignore"] = "".join(f"/{n}\n" for n in [".gitignore", *missing]).encode()

    for name in planned:
        if os.path.lexists(cwd / name):
            raise EnvironmentError(f"Место подключения занято: {name}")
    if vault in planned:
        # Правило /vault/ исключает каталог, но не символьную ссылку на него.
        exclude(root, f"/{vault}")
    owned = {}
    try:
        for name, content in planned.items():
            path = cwd / name
            path.parent.mkdir(exist_ok=True)
            if not _plain(path.parent):
                raise EnvironmentError(f"Каталог среды перенаправлен: {path.parent}")
            if content is None:
                link(path, root / name)
            else:
                with path.open("xb") as stream:
                    stream.write(content)
            owned[name] = _identity(path, root, name)
            record.write_text(json.dumps(owned), encoding="utf-8")
    except Exception:
        detach(cwd, root, record, unlink)
        record.unlink(missing_ok=True)
        raise
