"""Рабочие копии поручений и перенос принятого снимка через Git."""

from __future__ import annotations

from collections.abc import Iterator
from errno import EACCES, EBUSY, EPERM
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
from uuid import uuid4

from backend import config, dispatch_env, env_fitness, scaffold
from backend.agents import HARNESS_NAMES
from backend.proc import no_window_flags


WORKTREES = ".taskmark-worktrees"
# Каталоги, которые Python и pytest создают заново, и файлы, которые там бывают.
# Всё остальное внутри них считается файлом пользователя.
CACHE_FILES = {
    "__pycache__": re.compile(r"[^/]+\.py[co]"),
    ".pytest_cache": re.compile(r"\.gitignore|CACHEDIR\.TAG|README\.md|v/(?:[^/.]+/)*[^/.]+"),
}
# Коммит с версиями файлов окружения, которые Taskmark сам перенёс в эту копию.
# Ссылка принадлежит рабочей копии и исчезает вместе с ней.
TRANSFERRED = "refs/worktree/taskmark-environment"
CLEANUP_BUSY_DETAIL = "Очистка ждёт освобождения рабочей папки. Закройте приложение, которое её удерживает."


class WorkspaceError(Exception):
    """Git отказался выполнить безопасную операцию."""


class UnsavedWorkspace(WorkspaceError):
    """В зарегистрированной папке есть правки или файлы для разбора."""


class CleanupPending(WorkspaceError):
    """Рабочий каталог пока занят и очистку можно повторить."""


def git(cwd: Path, *args: str, check: bool = True, data: str | None = None,
        index: Path | None = None):
    try:
        # Служебный stdin диспетчера остаётся открытым до остановки сервера.
        result = subprocess.run(
            ["git", "-c", "core.hooksPath=" + os.devnull, "-C", str(cwd), *args],
            stdin=subprocess.DEVNULL if data is None else None,
            input=data, capture_output=True, timeout=20, encoding="utf-8", errors="replace",
            creationflags=no_window_flags(),
            env=None if index is None else {**os.environ, "GIT_INDEX_FILE": str(index)},
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise WorkspaceError("Git недоступен или не ответил вовремя. Проверьте установку Git и PATH.") from exc
    if check and result.returncode:
        explanation = result.stderr.strip() or result.stdout.strip()
        raise WorkspaceError(f"Git: {explanation[:1000]}")
    return result


def value(cwd: Path, *args: str) -> str:
    return git(cwd, *args).stdout.strip()


def head(cwd: Path, ref: str = "HEAD") -> str:
    return value(cwd, "rev-parse", "--verify", ref + "^{commit}")


def _worktree_entries(root: Path) -> Iterator[tuple[Path, str | None]]:
    for entry in value(root, "worktree", "list", "--porcelain", "-z").split("\0\0"):
        fields = dict(field.split(" ", 1) for field in entry.split("\0") if " " in field)
        if "worktree" in fields:
            yield Path(fields["worktree"]).resolve(), fields.get("branch")


def registered_worktrees(root: Path) -> dict[str, Path]:
    return {ref: path for path, ref in _worktree_entries(root) if ref is not None}


def target_branch(cfg: dict) -> str:
    return (cfg.get("integration_branch") or "").strip() or (cfg.get("autonomy_branch") or "").strip()


def check_repository(tasks_dir: Path) -> None:
    root = tasks_dir.parent
    top = git(root, "rev-parse", "--show-toplevel", check=False)
    if top.returncode or Path(top.stdout.strip()).resolve() != root:
        raise WorkspaceError("Откройте проект в корне доступного Git-репозитория.")
    help_text = git(root, "merge-tree", "-h", check=False)
    if "--write-tree" not in help_text.stdout + help_text.stderr:
        raise WorkspaceError("Для интеграции рабочих копий нужен Git 2.38 или новее.")
    if value(root, "ls-files", "--", tasks_dir.name):
        raise WorkspaceError("Исключите общую папку задач из отслеживания Git в проекте.")


def uncommitted(tasks_dir: Path) -> list[str]:
    """Правки и новые файлы основной папки, которых не будет в копии от закоммиченной ветки."""
    status = git(tasks_dir.parent, "status", "--porcelain", "-z", "--no-renames", "--untracked-files=normal").stdout
    own = (tasks_dir.name + "/", WORKTREES + "/")
    return [entry[3:] for entry in status.split("\0") if entry and not entry[3:].startswith(own)]


def check_branch(tasks_dir: Path, branch: str) -> tuple[str, str]:
    root = tasks_dir.parent
    ref = "refs/heads/" + branch
    if not branch:
        raise WorkspaceError("Выберите существующую локальную ветку для поручений.")
    if ("\0" in branch or git(root, "check-ref-format", ref, check=False).returncode
            or git(root, "show-ref", "--verify", "--quiet", ref, check=False).returncode):
        raise WorkspaceError(f"Локальная ветка «{branch}» не найдена. Восстановите её или выберите другую в настройках.")
    if value(root, "ls-tree", ref, "--", tasks_dir.name):
        raise WorkspaceError(f"Исключите общую папку задач из отслеживания Git в ветке «{branch}».")
    return ref, head(root, ref)


def plan(tasks_dir: Path, branch: str, key: str) -> tuple[Path, str, str]:
    check_repository(tasks_dir)
    ref, base = check_branch(tasks_dir, branch)
    return tasks_dir.parent / WORKTREES / key, ref, base


def readiness(tasks_dir: Path, cfg: dict) -> dict:
    root = tasks_dir.parent
    target = target_branch(cfg)
    result = {"ready": False, "target": target, "branches": [], "current": ""}
    try:
        refs = git(root, "for-each-ref", "--format=%(refname:strip=2)", "refs/heads/", check=False).stdout
        result["branches"] = [name for name in refs.splitlines() if not name.startswith("taskmark/")]
        check_repository(tasks_dir)
        if not (cfg.get("integration_branch") or "").strip():
            result["current"] = git(root, "symbolic-ref", "-q", "--short", "HEAD", check=False).stdout.strip()
            if not target and result["branches"]:
                return result
            if not result["branches"]:
                raise WorkspaceError("Нет локальных веток. Создайте первый коммит или получите ветку проекта.")
        check_branch(tasks_dir, target)
        result["ready"] = True
    except WorkspaceError as exc:
        result["error"] = str(exc)
    return result


def _link_tasks(path: Path, target: Path) -> None:
    if os.name == "nt":
        from _winapi import CreateJunction

        CreateJunction(str(target), str(path))
    else:
        path.symlink_to(target, target_is_directory=True)


def _unlink_tasks(path: Path) -> None:
    if os.name == "nt":
        path.rmdir()
    else:
        path.unlink()


def _exclude(root: Path, *ignores: str) -> None:
    exclude = root / value(root, "rev-parse", "--git-path", "info/exclude")
    # Исключение действует только в этом локальном репозитории.
    exclude.parent.mkdir(parents=True, exist_ok=True)
    with exclude.open("a+b") as stream:
        stream.seek(0)
        existing = stream.read().splitlines()
        for ignore in ignores:
            if ignore.encode() not in existing:
                stream.write(f"\n{ignore}\n".encode())


def _environment(cwd: Path, tasks: Path, action: str = "verify") -> dict:
    record = Path(value(cwd, "rev-parse", "--absolute-git-dir")) / "taskmark-env.json"
    try:
        if action == "refresh":
            active = scaffold.harness_choice(config.load_project_config(tasks))
            dispatch_env.refresh(cwd, tasks.parent, record, active, git)
        if action == "provision":
            dispatch_env.provision(cwd, tasks, record, git, _link_tasks, _unlink_tasks, _exclude)
        owned = dispatch_env.verify(cwd, tasks.parent, record)
        if owned and (value(cwd, "ls-files", "--", *owned) or
                      set(git(cwd, "check-ignore", "--", *owned, check=False).stdout.splitlines()) != set(owned)):
            raise WorkspaceError("Подключения среды должны оставаться вне Git.")
        if action == "detach" and owned:
            dispatch_env.detach(cwd, tasks.parent, record, _unlink_tasks)
        return owned
    except (OSError, RuntimeError, ValueError) as exc:
        raise WorkspaceError(f"Не удалось подключить окружение: {exc}") from exc


def provision(work: dict) -> None:
    tasks_dir = Path(work["tasks_dir"])
    root, cwd = tasks_dir.parent, Path(work["cwd"])
    ref = "refs/heads/" + work["branch"]
    linked = registered_worktrees(root).get(ref)
    if linked is None:
        if cwd.exists():
            raise WorkspaceError(f"Путь рабочей папки уже занят: {cwd}")
        folder = cwd.parent
        if folder.is_symlink() or folder.resolve() != folder:
            raise WorkspaceError("Каталог рабочих копий перенаправлен.")
        if value(root, "ls-files", "--", WORKTREES):
            raise WorkspaceError("Каталог рабочих копий занят отслеживаемыми файлами.")
        _exclude(root, f"/{WORKTREES}/", f"/{tasks_dir.name}")
        git(root, "worktree", "add", "-b", work["branch"], str(cwd), work["base"])
    elif linked != cwd:
        raise WorkspaceError("Ветка задачи открыта в другой рабочей папке.")
    shared = cwd / tasks_dir.name
    if not shared.exists() and not shared.is_symlink():
        _link_tasks(shared, tasks_dir)
    verify(work, refresh=True)
    _environment(cwd, tasks_dir, "provision")


def shared_folders(cwd: Path, tasks_dir: Path) -> tuple[Path, ...]:
    """Папка задач и волт, подключённые к рабочей копии ссылками.

    Адреса берутся из проекта, а не из ссылок копии: ссылку может подменить исполнитель.
    """
    def shared(target: Path) -> bool:
        try:
            return _shared_link(cwd / target.name, target)
        except (WorkspaceError, OSError):
            return False

    return tuple(target for target in (tasks_dir, tasks_dir.parent / scaffold.VAULT_DIR) if shared(target))


def _is_ancestor(cwd: Path, older: str, newer: str) -> bool:
    return git(cwd, "merge-base", "--is-ancestor", older, newer, check=False).returncode == 0


def included_base(work: dict) -> str:
    """Самый свежий коммит ветки проекта, который рабочая копия уже включает.

    База поручения обновляется при подготовке сдачи. Ветку проекта могли слить
    в копию и вручную, а принятый результат сам становится частью этой ветки.
    """
    cwd, newest = Path(work["cwd"]), work["base"]
    merged = git(cwd, "merge-base", "HEAD", work["target"], check=False).stdout.strip()
    for candidate in (work["integration_commit"], merged):
        if candidate and _is_ancestor(cwd, candidate, work["target"]) and _is_ancestor(cwd, newest, candidate):
            newest = candidate
    return newest


def _branch_name(work: dict) -> str:
    return work["target"].removeprefix("refs/heads/")


def _text(path: Path) -> str | None:
    if not path.is_file():
        return None
    return path.read_bytes().decode("utf-8-sig", errors="replace").replace("\r\n", "\n")


def _committed_text(cwd: Path, revision: str, name: str) -> str | None:
    result = git(cwd, "show", f"{revision}:{name}", check=False)
    return None if result.returncode else result.stdout.removeprefix("\ufeff")


def _transferred(cwd: Path) -> dict[str, tuple[str, str]]:
    """Перенесённые Taskmark файлы: имя → режим и blob. Удалённый файл отмечен нулями."""
    if git(cwd, "rev-parse", "--verify", "--quiet", TRANSFERRED, check=False).returncode:
        return {}
    fields = git(cwd, "diff-tree", "-r", "-z", "--no-renames", TRANSFERRED + "^", TRANSFERRED).stdout.split("\0")
    return {name: (entry.split()[1], entry.split()[3]) for entry, name in zip(fields[::2], fields[1::2])}


def _forget_transfer(cwd: Path) -> None:
    git(cwd, "update-ref", "-d", TRANSFERRED)


def _overlay(cwd: Path, base: str, changes: dict[str, tuple[str, str]]) -> str:
    """Коммит поверх base, где файлы changes заменены указанными версиями."""
    index = cwd / value(cwd, "rev-parse", "--git-path", f"taskmark-index-{uuid4().hex}")
    try:
        git(cwd, "read-tree", base, index=index)
        git(cwd, "update-index", "-z", "--index-info", index=index,
            data="".join(f"{mode} {blob}\t{name}\0" for name, (mode, blob) in changes.items()))
        tree = git(cwd, "write-tree", index=index).stdout.strip()
    finally:
        index.unlink(missing_ok=True)
    return commit(cwd, tree, base, "Окружение из основной папки")


def _task_base(work: dict) -> str:
    """База, относительно которой в копии остаются только правки самой задачи."""
    cwd, base = Path(work["cwd"]), included_base(work)
    changes = _transferred(cwd)
    return _overlay(cwd, base, changes) if changes else base


def _transfer(work: dict, names: list[str]) -> None:
    """Обновить файлы окружения в копии. Версия запоминается, чтобы не попасть в коммит задачи."""
    cwd, root = Path(work["cwd"]), Path(work["tasks_dir"]).parent
    base, changes = included_base(work), _transferred(cwd)
    for name in names:
        if os.path.realpath(cwd / name) != str(cwd / name):
            raise WorkspaceError(f"Файл окружения перенаправлен ссылкой: {name}.")
        if (root / name).is_file():
            entry = value(cwd, "ls-tree", base, "--", name).split()
            blob = value(cwd, "hash-object", "-w", f"--path={name}", "--", str(root / name))
            changes[name] = (entry[0] if entry else "100644", blob)
        else:
            changes[name] = ("0", "0" * len(base))
    # Запись раньше файлов: после обрыва копия выглядит отставшей, а не правленной задачей.
    git(cwd, "update-ref", TRANSFERRED, _overlay(cwd, base, changes))
    for name in names:
        if (root / name).is_file():
            (cwd / name).parent.mkdir(parents=True, exist_ok=True)
            (cwd / name).write_bytes((root / name).read_bytes())
        else:
            (cwd / name).unlink(missing_ok=True)


def _undo_transfer(cwd: Path, tree: str) -> None:
    """Вернуть перенесённым файлам версию из tree. Файлы, которые потом правили, остаются."""
    for name, (_mode, blob) in _transferred(cwd).items():
        path = cwd / name
        current = value(cwd, "hash-object", f"--path={name}", "--", str(path)) if path.is_file() else "0" * len(blob)
        if current != blob:
            continue
        if value(cwd, "ls-tree", tree, "--", name):
            git(cwd, "restore", f"--source={tree}", "--worktree", "--", name)
        else:
            path.unlink(missing_ok=True)
    _forget_transfer(cwd)


def check_instructions(tasks: Path, cwd: Path, harness: str = "codex", *, any_mode: bool = False,
                       work: dict | None = None, transfer: bool = False) -> list[str]:
    """Сверить развёрнутое окружение и видимые исполнителю файлы.

    Обновление, которое ждёт в баннере, ход не останавливает: см. env_fitness.

    work — рабочая копия поручения: по её базе правка окружения, сделанная
    самой задачей, отличается от отставания копии.

    any_mode — работа уже начата: расхождения, которые целиком объясняет
    переключатель автономности, её не останавливают.

    transfer — обновить в копии файлы из Git, которые отстали от основной
    папки, если остальное в порядке. Возвращает имена обновлённых файлов.
    """
    root = tasks.parent
    cfg = config.load_project_config(tasks)
    selected = scaffold.harness_choice(cfg)
    if selected is not None and not selected[harness]:
        raise WorkspaceError(f"В настройках окружения проекта не выбран {HARNESS_NAMES[harness]}.")
    fitness = env_fitness.review(tasks, cfg, started=any_mode, harness=harness)
    groups = fitness.groups()
    paths = {root / name for name in ("AGENTS.md", "CLAUDE.md")
             if (root / name).exists() or (cwd / name).exists()}
    # Эти файлы сверяются только ради обновления: сами по себе работу они не останавливают.
    optional = set()
    registration = set()
    if selected:
        registration = {root / name for name in dispatch_env.unregistered(cwd, root, selected)}
        parts = ["skills", "hooks"]
        if selected["opencode"]:
            parts.append("commands")
        for part in parts:
            paths.update(path for _, path, _ in scaffold.part_targets(root, part, cfg))
        if transfer:
            optional = {root / path.relative_to(cwd) for path in scaffold.removable_files(cwd, cfg)}
            optional = {path for path in optional if not path.exists()}
            if scaffold.uses_vault(root, cfg):
                optional.update(path for _, path, _ in scaffold.part_targets(root, "vault", cfg)
                                if (cwd / path.relative_to(root)).is_file())
    revisions, outdated, both = None, [], []
    for path in sorted(paths | optional | registration):
        name = path.relative_to(root).as_posix()
        copy = cwd / name
        if not path.is_file() and not copy.is_file() and selected and path not in registration:
            continue  # Отсутствие в поставке уже перечислено выше.
        current, copied = _text(path), _text(copy)

        def same(other: str | None) -> bool:
            return current == other or (any_mode and scaffold.differ_by_mode(root, path, current, other, cfg))

        if current is not None and same(copied) and path not in registration:
            continue
        if work and current != copied:
            if revisions is None:
                moved = _transferred(cwd)
                revisions = [included_base(work)]
            known = [_committed_text(cwd, revision, name)
                     for revision in ([TRANSFERRED] if name in moved else []) + revisions]
            if copied in known and (copied is not None or (
                    transfer and git(cwd, "check-ignore", "-q", "--", name, check=False).returncode)):
                outdated.append(name)
                continue
            if copied is not None and path not in registration and any(map(same, known)):
                continue  # Основная папка прежняя, правку внесла задача.
            if copied is not None and any(text is not None for text in known):
                both.append(name)
                continue
        if path in registration:
            groups.setdefault("Регистрация хуков в рабочей копии", []).append(name)
        elif path not in optional:
            groups.setdefault("Расхождения в рабочей копии", []).append(name)
    hints = list(fitness.hints)
    if not fitness.unregistered:
        for name in groups.get("Регистрация хуков в рабочей копии", []):
            if (cwd / name).is_file() and scaffold.hooks_unreadable(cwd / name):
                hints.append(f"Исправьте JSON в {cwd / name} и повторите.")
            else:
                hints.append(f"Добавьте в {cwd / name} записи хуков Taskmark из такого же файла основной папки "
                             "и повторите. Остальное в файле сохраните.")
    if "Расхождения в рабочей копии" in groups:
        hints.append("Сверьте обе папки перед повтором.")
    if outdated and not transfer:
        groups["Устарели в рабочей папке"] = outdated
        hints.append("Перенесите обновление этих файлов из основной папки в рабочую и повторите." if any_mode else
                     f"Зафиксируйте обновление этих файлов в ветке «{_branch_name(work)}» и повторите.")
    if both:
        groups["Изменились и в задаче, и в основной папке"] = both
        hints.append(f"Правки задачи сохранены. Зафиксируйте обновление основной папки в ветке «{_branch_name(work)}», "
                     "а правки задачи в её ветке. Затем в рабочей папке слейте "
                     f"«{_branch_name(work)}» в ветку задачи и повторите.")
    if groups or fitness.script:
        details = "\n".join(fitness.reasons(groups))
        raise WorkspaceError(f"Проверьте окружение проекта.\n{details}\n{' '.join(hints)}")
    if outdated:
        _transfer(work, outdated)
    return outdated


def refresh_unstarted(work: dict) -> str:
    """Обновить только нетронутую копию после отказа до первого хода."""
    cwd = verify(work)
    tasks = Path(work["tasks_dir"])
    tip = head(cwd, work["target"])
    if tip == work["base"]:
        return tip
    current = head(cwd)
    if current == tip:
        return tip  # Восстановление после завершённого Git и прерванной записи базы.
    if current != work["base"] or git(cwd, "merge-base", "--is-ancestor", current, tip,
                                      check=False).returncode:
        raise WorkspaceError("Ветки разошлись или есть самостоятельные коммиты. Сверьте историю с ведущим.")
    if _local_status(cwd, cwd / tasks.name, has_shared_link=True):
        raise WorkspaceError("В рабочей копии есть локальные файлы или правки. Сохраните их перед повтором.")
    if value(cwd, "ls-tree", tip, "--", tasks.name):
        raise WorkspaceError("Входящие изменения затрагивают общую папку задач.")
    _check_incoming(work, tip)
    git(cwd, "merge", "--ff-only", "--no-overwrite-ignore", "--no-autostash", tip)
    return head(cwd)


def verify(work: dict, *, refresh: bool = False) -> Path:
    """Сверить копию с поручением. refresh — заодно дописать в неё новые записи хуков."""
    tasks_dir = Path(work["tasks_dir"])
    cwd = Path(work["cwd"])
    if (cwd.resolve() != cwd or (cwd / tasks_dir.name).resolve() != tasks_dir
            or registered_worktrees(tasks_dir.parent).get("refs/heads/" + work["branch"]) != cwd
            or value(cwd, "symbolic-ref", "-q", "HEAD") != "refs/heads/" + work["branch"]):
        raise WorkspaceError("Рабочая папка, общая папка задач или ветка задачи изменилась.")
    _environment(cwd, tasks_dir, "refresh" if refresh else "verify")
    return cwd


def _check_incoming(work: dict, tree: str) -> None:
    cwd = Path(work["cwd"])
    owned = _environment(cwd, Path(work["tasks_dir"]))
    if owned and value(cwd, "ls-tree", "-r", tree, "--", *owned):
        raise WorkspaceError("Входящие изменения затрагивают общее окружение рабочей копии.")


def snapshot(work: dict, *, conflict: bool = False) -> str:
    cwd = verify(work)
    unmerged = value(cwd, "ls-files", "-u")
    if unmerged and not conflict:
        raise WorkspaceError("В рабочей папке остались неразрешённые файлы Git.")
    shared = Path(work["tasks_dir"]).name
    if value(cwd, "ls-files", "--", shared):
        raise WorkspaceError("Общая папка задач попала в индекс Git.")
    if git(cwd, "check-ignore", "--quiet", "--", shared, check=False).returncode:
        raise WorkspaceError("Git должен игнорировать общую папку задач.")
    index = cwd / value(cwd, "rev-parse", "--git-path", f"taskmark-index-{uuid4().hex}")
    try:
        git(cwd, "read-tree", "HEAD", index=index)
        git(cwd, "add", "-A", index=index)
        if git(cwd, "ls-files", "--", shared, index=index).stdout.strip():
            raise WorkspaceError("Общая папка задач попала в снимок Git.")
        if unmerged:
            unmerged_paths = git(cwd, "diff", "--diff-filter=U", "--name-only", "-z").stdout.split("\0")
            for name in filter(None, unmerged_paths):
                path = cwd / name
                if path.is_file() and not path.is_symlink() and any(
                        line.startswith((b"<<<<<<< ", b">>>>>>> "))
                        for line in path.read_bytes().splitlines()):
                    raise WorkspaceError(f"В файле {name} ещё видны маркеры конфликта.")
        return git(cwd, "write-tree", index=index).stdout.strip()
    finally:
        index.unlink(missing_ok=True)


def commit(cwd: Path, tree: str, parent: str, message: str) -> str:
    return git(cwd, "commit-tree", tree, "-p", parent, data=message + "\n").stdout.strip()


def _incoming(cwd: Path, tip: str, source: str) -> str:
    """Вершина ветки проекта для слияния со снимком задачи.

    У снимка с перенесённым окружением своя база. Вершина с тем же родителем
    показывает Git, что перенесённые файлы задача не меняла.
    """
    if not _transferred(cwd):
        return tip
    return commit(cwd, value(cwd, "rev-parse", tip + "^{tree}"), head(cwd, source + "^"), "Ветка проекта")


def prepare(work: dict) -> tuple[str, str, str | None]:
    """Вычислить результат слияния в Git; конфликт оставляет ветку проекта нетронутой."""
    cwd = verify(work)
    root = Path(work["tasks_dir"]).parent
    tip = head(root, work["target"])
    if snapshot(work) != work["review_tree"]:
        raise WorkspaceError("Рабочие файлы изменились после проверки. Передайте результат на проверку заново.")
    source = commit(cwd, work["review_tree"], _task_base(work), f"{work['task_id']}: рабочий снимок")
    merged = git(cwd, "merge-tree", "--write-tree", _incoming(cwd, tip, source), source, check=False)
    if merged.returncode not in {0, 1} or not merged.stdout.splitlines():
        raise WorkspaceError("Git не смог сравнить правки. Нужен Git с поддержкой merge-tree --write-tree.")
    return tip, source, merged.stdout.splitlines()[0] if merged.returncode == 0 else None


def open_conflict(work: dict) -> None:
    cwd = verify(work)
    _check_incoming(work, work["merge_tip"])
    merging = git(cwd, "rev-parse", "--verify", "MERGE_HEAD", check=False)
    if merging.returncode == 0:
        if value(cwd, "rev-parse", "MERGE_HEAD^{tree}") != value(cwd, "rev-parse", work["merge_tip"] + "^{tree}"):
            raise WorkspaceError("В папке задачи уже начато другое слияние.")
        return
    if snapshot(work) != work["review_tree"]:
        raise WorkspaceError("Рабочие файлы изменились после проверки.")
    git(cwd, "reset", "--soft", work["source_commit"])
    git(cwd, "read-tree", work["review_tree"])
    result = git(cwd, "merge", "--no-ff", "--no-commit",
                 _incoming(cwd, work["merge_tip"], work["source_commit"]), check=False)
    if result.returncode and not value(cwd, "ls-files", "-u"):
        raise WorkspaceError("Git не удалось открыть конфликт в рабочей папке задачи.")


def stage_delivery(work: dict) -> str:
    """Доставить объединённое дерево в выделенную папку для прогона проверок."""
    cwd = verify(work)
    target_tree = value(cwd, "rev-parse", work["integration_commit"] + "^{tree}")
    _check_incoming(work, target_tree)
    current = snapshot(work)
    if current == target_tree:
        _forget_transfer(cwd)
        return target_tree
    if current != work["review_tree"]:
        raise WorkspaceError("Файлы изменились во время подготовки. Рабочие правки сохранены.")
    git(cwd, "reset", "--soft", work["source_commit"])
    git(cwd, "read-tree", work["review_tree"])
    # Без сверки с диском Git считает файлы изменёнными и отказывается их обновить.
    git(cwd, "update-index", "-q", "--refresh", check=False)
    git(cwd, "read-tree", "-m", "-u", work["review_tree"], target_tree)
    _forget_transfer(cwd)
    return target_tree


def finish_conflict(work: dict) -> str:
    cwd = verify(work)
    merged = snapshot(work, conflict=True)
    if git(cwd, "rev-parse", "--verify", "MERGE_HEAD", check=False).returncode == 0:
        git(cwd, "merge", "--quit")
    git(cwd, "read-tree", merged)
    _forget_transfer(cwd)
    return merged


def apply(work: dict) -> None:
    root = Path(work["tasks_dir"]).parent
    ref, candidate = work["target"], work["integration_commit"]
    if git(root, "merge-base", "--is-ancestor", candidate, ref, check=False).returncode == 0:
        return
    if head(root, ref) != work["merge_tip"]:
        raise WorkspaceError("Интеграционная ветка изменилась. Повторите интеграцию.")
    active = registered_worktrees(root).get(ref)
    if active is not None:
        if active != root:
            raise WorkspaceError("Интеграционная ветка открыта в другой рабочей папке.")
        if value(root, "status", "--porcelain", "--untracked-files=all"):
            raise WorkspaceError("В основной папке есть незакоммиченные правки. Интеграция ждёт.")
        if value(root, "symbolic-ref", "-q", "HEAD") != ref:
            raise WorkspaceError("В основной папке переключилась ветка. Повторите интеграцию.")
        git(root, "merge", "--ff-only", candidate)
    else:
        git(root, "update-ref", ref, candidate, work["merge_tip"])


class MissingDelivery(WorkspaceError):
    """История ветки больше не подтверждает поставку."""


def delivery_tip(work: dict, retry: str) -> str:
    root = Path(work["tasks_dir"]).parent
    target, commit_id = work["target"], work["integration_commit"]
    tip = head(root, target)
    if tip != commit_id:
        result = git(root, "merge-base", "--is-ancestor", commit_id, tip, check=False)
        if result.returncode == 1:
            raise MissingDelivery(
                f"Ветка {target} не содержит коммит поставки {commit_id}. Рабочая папка сохранена. "
                f"В папке ветки {target} выполните `git merge {commit_id}`, затем {retry}.")
        if result.returncode:
            raise WorkspaceError(f"Не удалось проверить коммит {commit_id} в ветке {target}.")
    return tip


def overlap_warning(work: dict, tip: str) -> str:
    """Сравниваем пути каждого последующего коммита, включая отменённые правки."""
    root = Path(work["tasks_dir"]).parent
    commit_id = work["integration_commit"]
    if tip == commit_id or commit_id == work["merge_tip"]:
        return ""
    try:
        paths = git(root, "diff-tree", "--no-commit-id", "--name-only", "-r", "-z", commit_id).stdout
        own = {p for p in paths.split("\0") if p and not p.startswith(("taskboard/frontend/dist/", "frontend/dist/"))}
        if not own:
            return ""
        history = git(root, "log", "--format=%x00%H", "--name-only", "-z", "--diff-merges=first-parent",
                      f"{commit_id}..{tip}").stdout
        for item in history.split("\0\0"):
            revision, _, names = item.lstrip("\0").partition("\0")
            common = sorted(own.intersection(names.removeprefix("\n").split("\0")))
            if common:
                listing = ", ".join(common[:3])[:180].replace("\n", " ")
                more = "…" if len(common) > 3 or len(listing) == 180 else ""
                return f"Коммит {revision[:7]} также изменил {listing}{more}. Перепроверьте эти файлы."
    except WorkspaceError:
        return "Не удалось сверить файлы последующих коммитов."
    return ""


def cleanup(work: dict, *, idle_server=None) -> None:
    tasks_dir = Path(work["tasks_dir"])
    cwd = Path(work["cwd"])
    root = tasks_dir.parent
    ref = "refs/heads/" + work["branch"]
    if (cwd.parent != root / WORKTREES or cwd.resolve() != cwd
            or cwd.parent.resolve() != cwd.parent or work["branch"] != "taskmark/" + cwd.name):
        raise WorkspaceError("Папка или ветка больше не соответствует рабочей копии Taskmark.")
    candidate = work["integration_commit"]
    if candidate:
        delivery_tip(work, "повторите dispatch cleanup")

    shared = cwd / tasks_dir.name
    if _registered_for_cleanup(root, cwd, ref):
        if cwd.exists():
            if not _shared_link(shared, tasks_dir):
                # Очистка могла прерваться после снятия ссылки.
                _link_tasks(shared, tasks_dir)
            if snapshot(work) != work["review_tree"]:
                _undo_transfer(cwd, work["review_tree"])
            current_tree = snapshot(work)
            if current_tree != work["review_tree"]:
                reason = "Рабочая папка сохранена: в ней есть правки после приёмки."
                if work["review_tree"]:
                    changed = git(cwd, "diff-tree", "-r", "--no-renames", "--name-only", "-z",
                                  work["review_tree"], current_tree).stdout.partition("\0")[0]
                    reason += f" Например, {changed!r}."
                raise WorkspaceError(reason)
            files = _local_status(cwd, shared, has_shared_link=_shared_link(shared, tasks_dir))
            ignored = _ignored_file(files)
            if ignored is not None:
                raise WorkspaceError(f"Рабочая папка сохранена: в ней есть локальные игнорируемые файлы, "
                                     f"например {ignored!r}.")
            if files:
                accepted = commit(cwd, work["review_tree"], work["base"], f"{work['task_id']}: принятый снимок")
                git(cwd, "reset", "--soft", accepted)
                git(cwd, "read-tree", work["review_tree"])
            _detach_environment(cwd, shared, tasks_dir)
            if _shared_link(shared, tasks_dir):
                _unlink_tasks(shared)
        try:
            git(root, "worktree", "remove", str(cwd))
        except WorkspaceError as exc:
            if _registered_for_cleanup(root, cwd, ref):
                if cwd.exists() and not _shared_link(shared, tasks_dir):
                    _link_tasks(shared, tasks_dir)
                message = str(exc).casefold()
                if any(reason in message for reason in ("permission denied", "device or resource busy",
                                                        "being used by another process")):
                    raise CleanupPending(CLEANUP_BUSY_DETAIL) from exc
                raise

    tip = git(root, "rev-parse", "--verify", ref, check=False)
    if tip.returncode == 0 and value(root, "rev-parse", ref + "^{tree}") != work["review_tree"]:
        raise WorkspaceError("Ветка задачи сохранена: в ней есть правки после приёмки.")
    if _registered_for_cleanup(root, cwd, ref):
        raise WorkspaceError("Временная ветка открыта в рабочей папке.")
    _remove_unregistered(cwd, shared, tasks_dir, idle_server)
    if tip.returncode == 0:
        git(root, "update-ref", "--no-deref", "-d", ref, tip.stdout.strip())


def _registered_for_cleanup(root: Path, cwd: Path, ref: str) -> bool:
    registered = False
    for path, branch in _worktree_entries(root):
        if branch == ref and path != cwd:
            raise WorkspaceError("Временная ветка открыта в другой рабочей папке.")
        if path == cwd:
            if branch != ref:
                raise WorkspaceError("Ветка или регистрация рабочей папки изменилась.")
            registered = True
    return registered


def _remove_unregistered(cwd: Path, shared: Path, tasks_dir: Path, idle_server=None) -> None:
    # Без регистрации нельзя сверить файлы с Git. Убираем только пустой
    # каталог и, если она осталась, штатную ссылку, без рекурсивного удаления.
    try:
        local = next((entry.name for entry in cwd.iterdir() if entry != shared), None)
        if local is not None:
            raise WorkspaceError(f"В оставшейся рабочей папке обнаружены посторонние файлы или папки, "
                                 f"например {local!r}.")
        if _shared_link(shared, tasks_dir):
            _unlink_tasks(shared)
        cwd.rmdir()
    except FileNotFoundError:
        pass
    except OSError as exc:
        if exc.errno not in {EACCES, EBUSY, EPERM}:
            raise
        if os.name == "nt" and idle_server and exc.winerror == 32:
            from backend.dispatch_windows import release_helper
            try:
                released, owner = release_helper(cwd, idle_server)
                if released:
                    cwd.rmdir()
                    return
                if owner:
                    raise CleanupPending(f"Очистка ждёт освобождения рабочей папки. "
                                         f"Папку удерживает {owner}. Taskmark повторит очистку.") from exc
            except OSError:
                pass
        raise CleanupPending(CLEANUP_BUSY_DETAIL) from exc


def _saved_commit(root: Path, commit_id: str) -> bool:
    refs = value(root, "for-each-ref", "--contains", commit_id, "--format=%(refname)",
                 "refs/heads", "refs/remotes", "refs/tags", "refs/stash")
    return any(not ref.startswith("refs/heads/taskmark/") for ref in refs.splitlines())


def _shared_link(path: Path, tasks_dir: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    tag = getattr(info, "st_reparse_tag", 0)
    junction = os.name == "nt" and tag == stat.IO_REPARSE_TAG_MOUNT_POINT
    if not (stat.S_ISLNK(info.st_mode) or junction) or path.resolve() != tasks_dir:
        raise WorkspaceError("Вместо ссылки на общие карточки обнаружена другая папка или ссылка.")
    return True


def _outside_cache(cwd: Path, name: str) -> str | None:
    """Путь, который не даёт удалить игнорируемую запись Git. None означает кэш."""
    parts = PurePosixPath(name).parts
    depth = next((index for index, part in enumerate(parts) if part in CACHE_FILES), None)
    if depth is None:
        return name
    cache = cwd.joinpath(*parts[:depth + 1])
    pending = [cwd / name]
    while pending:
        path = pending.pop()
        # Git показывает кэш за junction как файлы рабочей папки. Сверка
        # полного пути замечает ссылку и в самом кэше, и в каталогах над ним.
        mode = path.lstat().st_mode
        if os.path.realpath(path) == str(path):
            if stat.S_ISDIR(mode):
                pending.extend(path.iterdir())
                continue
            if stat.S_ISREG(mode) and CACHE_FILES[cache.name].fullmatch(path.relative_to(cache).as_posix()):
                continue
        return path.relative_to(cwd).as_posix()
    return None


def _local_status(cwd: Path, shared: Path, *, has_shared_link: bool) -> list[str]:
    """Правки и локальные файлы копии без штатных ссылок и кэша, который можно удалить."""
    status = git(cwd, "status", "--porcelain", "-z", "--no-renames",
                 "--untracked-files=normal", "--ignored=matching").stdout
    # Git for Windows может показать junction на репозиторий карточек
    # даже с исключающим pathspec. Исключаем только проверенную ссылку.
    shared_entries = {f"!! {shared.name}", f"!! {shared.name}/"} if has_shared_link else set()
    owned = _environment(cwd, shared.resolve())
    for name in owned:
        shared_entries.update({f"!! {name}", f"!! {name}/"})
    # Git может свернуть игнорируемый родительский каталог в одну строку.
    for folder in {Path(name).parent for name in owned}:
        entry = f"!! {folder}/"
        if entry in status and all(item.relative_to(cwd).as_posix() in owned
                                   for item in (cwd / folder).iterdir()):
            shared_entries.add(entry)
    result = []
    for entry in status.split("\0"):
        if not entry or entry in shared_entries:
            continue
        if entry.startswith("!! "):
            local = _outside_cache(cwd, entry[3:])
            if local is None:
                continue
            entry = "!! " + local
        result.append(entry)
    return result


def _ignored_file(files: list[str]) -> str | None:
    return next((entry[3:] for entry in files if entry.startswith("!! ")), None)


def _detach_environment(cwd: Path, shared: Path, tasks_dir: Path) -> None:
    owned = _environment(cwd, tasks_dir, "detach")
    if owned:
        empty = {f"!! {folder}/" for folder in {Path(name).parent for name in owned}
                 if not any((cwd / folder).iterdir())}
        remaining = _local_status(cwd, shared, has_shared_link=_shared_link(shared, tasks_dir))
        if set(remaining) - empty:
            raise UnsavedWorkspace("В каталоге среды остались локальные файлы.")


def discard_cancelled(work: dict) -> None:
    """Удалить артефакты рабочей копии после схода задачи с маршрута."""
    tasks_dir = Path(work["tasks_dir"])
    root = tasks_dir.parent
    cwd = Path(work["cwd"])
    if (cwd.parent != root / WORKTREES or cwd.resolve() != cwd
            or cwd.parent.resolve() != cwd.parent or work["branch"] != "taskmark/" + cwd.name):
        raise WorkspaceError("Папка или ветка больше не соответствует рабочей копии Taskmark.")

    ref = "refs/heads/" + work["branch"]
    entries = list(_worktree_entries(root))
    linked = next((path for path, branch in entries if branch == ref), None)
    if linked is not None and linked != cwd:
        raise WorkspaceError("Временная ветка открыта в другой рабочей папке.")
    tip_result = git(root, "rev-parse", "--verify", ref, check=False)
    tip = tip_result.stdout.strip() if tip_result.returncode == 0 else None
    saved = tip is None or _saved_commit(root, tip)

    if cwd.exists() and linked == cwd:
        if tip is None or value(cwd, "symbolic-ref", "-q", "HEAD") != ref:
            raise WorkspaceError("Ветка или регистрация рабочей папки изменилась.")
        shared = cwd / tasks_dir.name
        has_link = _shared_link(shared, tasks_dir)
        _undo_transfer(cwd, "HEAD")
        files = _local_status(cwd, shared, has_shared_link=has_link)
        ignored = _ignored_file(files)
        if ignored is not None:
            raise UnsavedWorkspace(f"В рабочей папке остались локальные игнорируемые файлы, например {ignored!r}.")
        candidate = work["integration_commit"]
        if (has_link and candidate and (saved or tip == work["source_commit"])
                and (files or not saved) and _saved_commit(root, candidate)
                and snapshot(work) == value(root, "rev-parse", candidate + "^{tree}")):
            # Снимок уже сохранён в интеграционной истории. Синхронизируем
            # локальный индекс, чтобы Git сам проверил возможность удаления.
            git(cwd, "reset", "--soft", candidate)
            git(cwd, "read-tree", candidate)
            tip, saved, files = candidate, True, []
        if files:
            raise UnsavedWorkspace("В рабочей папке остались незакоммиченные правки или новые файлы.")
        if not saved:
            raise UnsavedWorkspace("У временной ветки есть коммиты, которые ещё не сохранены в другой ветке или теге.")
        _detach_environment(cwd, shared, tasks_dir)
        if has_link:
            _unlink_tasks(shared)
        try:
            git(root, "worktree", "remove", str(cwd))
        except WorkspaceError:
            if has_link and cwd.exists() and not shared.exists():
                _link_tasks(shared, tasks_dir)
            raise
    else:
        if not saved:
            raise WorkspaceError("У оставшейся ветки есть коммиты, которые ещё не сохранены в другой ветке или теге.")
        if linked == cwd:
            git(root, "worktree", "remove", str(cwd))
        elif cwd.exists():
            if any(path == cwd for path, _ in entries):
                raise WorkspaceError("Ветка или регистрация рабочей папки изменилась.")
            # Git мог снять регистрацию, пока папку ещё удерживала ссылка.
            shared = cwd / tasks_dir.name
            if any(entry != shared for entry in cwd.iterdir()):
                raise WorkspaceError("В оставшейся рабочей папке обнаружены посторонние файлы или папки.")
            if _shared_link(shared, tasks_dir):
                _unlink_tasks(shared)
            cwd.rmdir()

    if tip is not None:
        if ref in registered_worktrees(root):
            raise WorkspaceError("Временная ветка открыта в рабочей папке.")
        git(root, "update-ref", "--no-deref", "-d", ref, tip)
