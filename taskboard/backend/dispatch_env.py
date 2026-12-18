"""Общие каталоги сред в worktree. Состав фиксируется при создании копии."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat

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


def _registration(root, key):
    """Только точные записи поставки, без чужих команд, разрешений и настроек."""
    path = root / scaffold.HOOK_REGISTRATION_FILE[key]
    if not _plain(path):
        raise EnvironmentError(f"Файл регистрации перенаправлен: {path}")
    data = scaffold._read_settings(root, key) or {}
    hooks = data.get("hooks")
    result = {}
    if isinstance(hooks, dict):
        for spec in scaffold.HOOK_REGISTRATIONS[key]:
            event = spec["event"]
            entries = hooks.get(event)
            expected = scaffold._hook_entry(key, spec)
            if isinstance(entries, list) and expected in entries:
                result.setdefault(event, []).append(expected)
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


def verify(cwd, root, record):
    if not record.exists():
        return {}
    owned = json.loads(record.read_text(encoding="utf-8"))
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
