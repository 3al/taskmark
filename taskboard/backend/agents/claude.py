"""Адаптер Claude Code. Состояние целиком на диске, перезапуск его не теряет."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from uuid import UUID, uuid4

from backend import config, dispatch_limits, dispatch_network
from backend.agents import Activity, Address, Message, MessageState, Sent, Snapshot, own_environment
from backend.agents import programs
from backend.agents.agent_process import alive, identity, kill_tree, last_error, locked, read_json, write_json
from backend.proc import no_window_flags

START_GRACE = 10
RUNNING = {"accepted", "running"}
# Инструменты, которыми исполнитель ждёт фоновую команду.
WAITERS = {"Yield", "TaskOutput", "BashOutput", "Monitor", "Sleep"}
SHELLS = {"Bash", "PowerShell"}
PROGRAM_PROBE = 10
# Ниже этой доли одного ядра программа только ждёт.
PROGRAM_LOAD = .02
# Набор, которым нельзя изменить файлы: ни правкой, ни командой, ни через MCP или вложенного агента.
READ_ONLY_TOOLS = ("Read", "Grep", "Glob")
READ_ONLY_OPTIONS = ("--tools", ",".join(READ_ONLY_TOOLS), "--strict-mcp-config")
PROBE_TIMEOUT = 60
PROBE_PAUSE = 60  # Недоступную среду чаще не запускаем.
PROGRAM_SPENT = .05  # Меньшее неотличимо от погрешности счётчика Windows.
_holders: list[subprocess.Popen] = []


@dataclass(frozen=True)
class Added:
    """Сообщение, переданное в идущий ход: waiting · accepted · returned."""
    state: str
    reply: str = ""
    reply_id: str = ""


def _reap() -> None:
    """Забрать код завершённых держателей, не ожидая работающих."""
    _holders[:] = [holder for holder in _holders if holder.poll() is None]


def _events(path: Path) -> list[dict]:
    """Записи потока. Обёртка могла добавить свои строки, последняя — не дописана."""
    try:
        lines = path.read_bytes().splitlines()
    except OSError:
        return []
    result = []
    for line in lines:
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            result.append(item)
    return result


def _resets_at(info: dict, folder: Path) -> float | None:
    """Срок, названный при отказе. Срок, который к отказу уже прошёл, ничего не обещает."""
    windows = info.get("unifiedWindows")
    exhausted = [window for window in (windows.values() if isinstance(windows, dict) else ())
                 if isinstance(window, dict) and window.get("status") == "rejected"]
    # При нескольких исчерпанных окнах работа возможна после самого позднего.
    resets = [window.get("resetsAt") for window in exhausted] or [info.get("resetsAt")]
    refused = (folder / "out.jsonl").stat().st_mtime
    known = [dispatch_limits.timestamp(value, refused) for value in resets]
    return max(known) if all(known) else None


def _started(item: dict) -> str | None:
    """ID сообщения, которое среда начала выполнять."""
    if item.get("type") == "user" and item.get("isReplay"):
        return item.get("uuid")
    if item.get("type") == "command_lifecycle" and item.get("state") == "started":
        return item.get("command_uuid")
    return None


def _added(folder: Path, events: list[dict]) -> dict[str, Added]:
    """Сообщения, переданные в ход после его начала."""
    names = {path.name for path in (folder / "input").glob("*.*")}
    found = {name.removesuffix(".back"): Added("returned") for name in names if name.endswith(".back")}
    sent = {}
    for name in names:
        if name.endswith(".sent"):
            sent[read_json(folder / "input" / name).get("uuid")] = name.removesuffix(".sent")
    found.update({mid: Added("waiting") for mid in sent.values()})
    last = None  # Ответ отличается от отклика тем, что после отклика работа продолжается.
    awaiting: list[str] = []
    for item in events:
        kind, uid = item.get("type"), _started(item)
        if uid in sent and found[sent[uid]].state == "waiting":
            found[sent[uid]] = Added("accepted")
            awaiting.append(sent[uid])
        elif kind == "command_lifecycle" and item.get("state") == "cancelled" and item.get("command_uuid") in sent:
            found[sent[item["command_uuid"]]] = Added("returned")
        elif kind == "assistant" and not item.get("parent_tool_use_id") and not item.get("error"):
            if last:
                found.update({mid: Added("accepted", *last[1]) for mid in last[0]})
                last = None
            content = (item.get("message") or {}).get("content")
            text = "\n\n".join(part["text"] for part in content if isinstance(part, dict) and part.get("type") == "text"
                               and part.get("text")).strip() if isinstance(content, list) else ""
            if text and awaiting:
                last, awaiting = (awaiting, (text, str(item.get("uuid") or uid or text[:40]))), []
        elif kind == "result":
            last, awaiting = None, []
    # Новая передача того же сообщения важнее следа прежней.
    found.update({name.removesuffix(".json"): Added("waiting") for name in names if name.endswith(".json")})
    return found


def _attempt(folder: Path, mid: str) -> tuple[MessageState, bool]:
    """Состояние одной попытки и попало ли сообщение в переписку."""
    refused = read_json(folder / "refused")
    events = _events(folder / "out.jsonl")
    if refused.get("choice"):
        # Ход остановлен до работы. Сообщение могло ещё не попасть в переписку.
        seen = any(item.get("type") == "user" and item.get("isReplay") and item.get("uuid") == mid for item in events)
        return MessageState("failed" if seen else "not_started", reason="choice", detail=refused["detail"]), seen
    if refused.get("detail"):
        return MessageState("failed", reason="read_only", detail=refused["detail"]), True
    seen = mentioned = False
    worked = missing = False
    model, requested, denied, limit, result = "", "", [], None, None
    for item in events:
        kind = item.get("type")
        if _started(item) not in {None, mid}:
            result = limit = None  # Опоздавшее сообщение продолжило работу в том же процессе.
        if kind == "user" and item.get("isReplay") and item.get("uuid") == mid:
            seen = True
        elif kind == "command_lifecycle" and item.get("command_uuid") == mid:
            # completed приходит и на повтор прерванного сообщения. Конец
            # работы подтверждает только result.
            mentioned = True
        elif kind == "assistant":
            # Отказ API среда тоже показывает репликой, но с полем error.
            worked = worked or not item.get("error")
            missing = missing or item.get("error") == "model_not_found"
            if not item.get("error") and not item.get("parent_tool_use_id"):  # У вложенного агента модель своя.
                model = (item.get("message") or {}).get("model") or model
        elif kind == "system" and item.get("subtype") == "init":
            requested = item.get("model") or requested
        elif kind == "system" and item.get("subtype") == "permission_denied":
            denied.append(item.get("tool_name") or "")
        elif kind == "rate_limit_event":
            info = item.get("rate_limit_info") or {}
            limit = info if info.get("status") == "rejected" else None
        elif kind == "result":
            result = item
    common = {"model": model, "requested": requested, "denied": tuple(dict.fromkeys(filter(None, denied)))}
    working = alive(read_json(folder / "holder.json")) or alive(read_json(folder / "child.json"))
    if result is not None and working and any(item.state == "waiting" for item in _added(folder, events).values()):
        result = None
    if result is not None:
        answer = result.get("result") if isinstance(result.get("result"), str) else ""
        if not result.get("is_error"):
            return MessageState("done", answer=answer, **common), True
        offline = (not limit and not worked and result.get("terminal_reason") == "api_error"
                   and dispatch_network.failed(answer))
        unavailable = missing and not worked and "--model" in _options(folder)
        return MessageState("failed", reason="limit" if limit else "choice" if unavailable
                            else "network" if offline else "error", detail=answer,
                            resets_at=_resets_at(limit, folder) if limit else None, **common), True
    if working:
        return MessageState("running" if seen else "accepted", **common), seen
    if (folder / "stopped").exists():
        return MessageState("interrupted", reason="stopped", **common), seen
    if seen:
        return MessageState("interrupted", **common), True
    if not (folder / "exit.json").exists() and not (folder / "holder.json").exists():
        try:
            if time.time() - folder.stat().st_mtime < START_GRACE:
                return MessageState("accepted"), False
        except OSError:
            pass
    if mentioned:
        return MessageState("unknown", detail="Claude Code не подтвердил запись сообщения."), False
    problem = last_error(folder / "err.txt")
    if _unsupported(folder):
        return MessageState("failed", reason="read_only", detail=problem), True
    return MessageState("not_started", reason="network" if dispatch_network.failed(problem) else "launch",
                        detail=problem), False


def _options(folder: Path) -> list[str]:
    return read_json(folder / "launch.json").get("command") or []


def _unsupported(folder: Path) -> bool:
    """Среда не знает ключей, которые отключают правку."""
    return bool(read_json(folder / "launch.json").get("tools")) and "unknown option" in last_error(folder / "err.txt")


def _moment(item: dict) -> float | None:
    value = item.get("timestamp") or item.get("written_at")
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return None


def _described(tool: dict, *, background: bool = False) -> str:
    """Описание, данное исполнителем. Текст команды может содержать личные настройки."""
    given = (tool.get("input") or {}).get("description")
    if isinstance(given, str) and given.strip():
        return " ".join(given.split())[:200]
    if background:
        return "выполняет фоновую команду"
    name = tool.get("name") or ""
    if name in SHELLS:
        return "выполняет команду"
    return "использует инструмент" if not name or name.startswith("mcp__") else f"инструмент {name}"


def _turn_activity(events: list[dict]) -> tuple[Activity, float | None]:
    """Последнее действие и текущая команда по потоку хода, а также время первой команды."""
    tools, finished, background = {}, set(), {}
    nested: dict[str, float] = {}
    acted = first = current = None
    actions = pulse = 0
    for item in events:
        kind, subtype, moment = item.get("type"), item.get("subtype"), _moment(item)
        if kind == "tool_progress":
            continue  # Только отсчёт времени: он идёт и у зависшей команды.
        pulse += 1
        if kind == "system":
            task = item.get("task_id")
            if subtype == "task_started" and task:
                background[task] = (item.get("tool_use_id"), moment)
            elif subtype == "task_notification" or (subtype == "task_updated" and (
                    (item.get("patch") or {}).get("status") in {"completed", "failed", "killed", "stopped"})):
                background.pop(task, None)
        if kind not in {"assistant", "user"}:
            continue
        actions += 1
        acted = moment or acted
        parent = item.get("parent_tool_use_id")
        if parent:
            nested[parent] = moment or nested.get(parent, 0)
        content = (item.get("message") or {}).get("content")
        for part in content if isinstance(content, list) else ():
            if not isinstance(part, dict):
                continue
            if part.get("type") == "tool_use":
                first = first or moment
                if not parent:
                    current = part.get("id")
                    tools[current] = (part, moment)
            elif part.get("type") == "tool_result":
                finished.add(part.get("tool_use_id"))
    command, text, since = "", "", None
    if current:
        tool, begun = tools[current]
        waited = None
        if tool.get("name") in WAITERS and background:
            named = (tool.get("input") or {}).get("task_id")
            waited = named if named in background else list(background)[-1]
        if waited:
            # Между двумя ожиданиями одной команды исполнитель занят всё ею же.
            origin, begun = background[waited]
            command, since = waited, begun
            text = _described(tools[origin][0] if origin in tools else {}, background=True)
        elif current not in finished:
            command, text = current, _described(tool)
            # Работа вложенного агента видна по его действиям.
            since = max(filter(None, (begun, nested.get(current))), default=None)
    return Activity(acted=acted, action=str(actions), pulse=str(pulse),
                    command=command, text=text, since=since), first


class Claude:
    harness = "claude"

    def __init__(self, root: Path | None = None, command: list[str] | None = None,
                 permission_mode: str = "auto"):
        self.root = root or config.GLOBAL_DIR / "agents" / "claude"
        self._configured = command
        self.permission_mode = permission_mode
        # Локальная среда одна, сессии различает профиль Claude Code.
        self.connection = os.environ.get("CLAUDE_CONFIG_DIR", "")
        self._parsed: dict[str, tuple[Path, int, Activity, float | None]] = {}
        self._load: dict[str, tuple[Path, float, dict, bool | None]] = {}
        self._probe_after = 0.0

    @property
    def command(self) -> list[str]:
        """Команда читается перед каждым запуском: её меняют в настройках."""
        return self._configured or config.launch_command("claude")

    def _session(self, address: Address) -> Path:
        return self.root / str(UUID(address.session))

    def _command(self) -> list[str] | None:
        """Заданная команда либо отказ. Штатный CLI вместо неё не вызывается."""
        command = self.command
        executable = shutil.which(command[0])
        return [executable, *command[1:]] if executable else None

    def check(self, cwd: Path) -> str | None:
        if self._command() is None:
            return f"Не найдена команда запуска Claude Code: {self.command[0]}"
        if not Path(cwd).is_dir():
            return f"Недоступна рабочая папка: {cwd}"
        return None

    def open(self, cwd: Path, session: str | None = None) -> Address:
        """Новая сессия либо присоединение к существующей по её ID."""
        address = Address(self.harness, self.connection, str(UUID(session)) if session else str(uuid4()), Path(cwd))
        folder = self._session(address)
        for name in ("messages", "chat/inbox", "chat/taken", "chat/shown"):
            (folder / name).mkdir(parents=True, exist_ok=True)
        if session and not (folder / "created").exists():
            (folder / "created").touch()
        return address

    def _chat(self, folder: Path) -> dict:
        state = read_json(folder / "chat/state.json")
        if state.get("process") and not alive(state["process"]):
            return {}  # Окно закрыто аварийно, SessionEnd не было.
        return state if state.get("open") else {}

    def _message(self, folder: Path, mid: str) -> tuple[MessageState, bool]:
        if (folder / "chat/inbox" / f"{mid}.json").exists():
            return MessageState("accepted"), False
        shown = read_json(folder / "chat/shown" / f"{mid}.json")
        if shown:
            return MessageState(shown.get("stage") or "running", answer=shown.get("answer", ""),
                                model=shown.get("model", "")), True
        if (folder / "chat/taken" / f"{mid}.json").exists():
            return MessageState("accepted"), False
        states = [_attempt(path, mid) for path in sorted((folder / "messages" / mid).glob("[0-9]*"))]
        if not states:
            return MessageState("not_started"), False
        seen = any(item[1] for item in states)
        for state, _ in states:
            if state.stage in {"done", "failed"}:
                return state, True
        last = states[-1][0]
        if last.stage in {"unknown", "not_started"} and seen:
            return MessageState("interrupted", detail=last.detail), True
        return last, seen

    def _states(self, folder: Path) -> dict[str, tuple[MessageState, bool]]:
        return {path.name: self._message(folder, path.name) for path in (folder / "messages").iterdir()}

    def snapshot(self, address: Address) -> Snapshot:
        _reap()
        folder = self._session(address)
        states = self._states(folder)
        # Уведомление, которое ждёт закрытый чат, сессию не занимает.
        background = any(state.stage in RUNNING and any((folder / "messages" / mid).glob("[0-9]*"))
                         for mid, (state, _) in states.items())
        working = background or self._chat(folder).get("busy")
        return Snapshot("working" if working else "idle", {mid: state for mid, (state, _) in states.items()})

    def activity(self, address: Address, mid: str) -> Activity | None:
        """Признаки жизни фонового хода. У хода в открытом чате потока нет."""
        attempts = sorted((self._session(address) / "messages" / mid).glob("[0-9]*"))
        if not attempts:
            return None
        folder, session = attempts[-1], address.session
        try:
            started = (folder / "launch.json").stat().st_mtime
            size = (folder / "out.jsonl").stat().st_size
        except OSError:
            return None
        saved = self._parsed.get(session)
        if not saved or saved[:2] != (folder, size):
            saved = (folder, size, *_turn_activity(_events(folder / "out.jsonl")))
            self._parsed[session] = saved
        found, first = saved[2:]
        return replace(found, started=started, programs=self._programs(session, folder, first))

    def _programs(self, session: str, folder: Path, first: float | None) -> bool | None:
        """Тратили ли программы хода время процессора с прошлого замера."""
        now = time.monotonic()
        saved = self._load.get(session)
        if saved and saved[0] == folder and now - saved[1] < PROGRAM_PROBE:
            return saved[3]
        child = read_json(folder / "child.json")
        found = programs.descendants(child["pid"]) if alive(child) else None
        if found is None:
            return None
        # Сам Claude Code, его обёртка и серверы MCP запущены до первой команды.
        used = {(pid, born): cpu for pid, (born, cpu) in found.items() if first and born >= first - 1}
        worked = False
        if saved and saved[0] == folder:
            spent = sum(cpu - saved[2].get(key, 0) for key, cpu in used.items())
            worked = spent >= max(PROGRAM_SPENT, PROGRAM_LOAD * (now - saved[1]))
        self._load[session] = (folder, now, used, worked)
        return worked

    def send(self, address: Address, message: Message) -> Sent:
        """Повтор с тем же ID безопасен: он сообщает судьбу или сверяет её."""
        folder, mid = self._session(address), str(UUID(message.id))
        try:
            with locked(folder / "lock"):
                return self._send(folder, address, mid, message)
        except TimeoutError:
            return Sent("not_sent", "busy")

    def _send(self, folder: Path, address: Address, mid: str, message: Message) -> Sent:
        record, target = folder / "messages" / mid, folder / "messages" / mid / "message.json"
        saved = read_json(target)
        if saved and (saved["text"], saved["origin"]) != (message.text, message.origin):
            return Sent("rejected", "conflict", "С этим ID уже отправлено другое сообщение.")
        states = self._states(folder)
        if mid in states and states[mid][0].stage not in {"not_started", "unknown"}:
            return Sent("accepted")
        if any(state.stage in RUNNING and any((folder / "messages" / other).glob("[0-9]*"))
               for other, (state, _) in states.items()):
            return Sent("not_sent", "busy")
        body = {"text": message.text, "origin": message.origin}
        chat = self._chat(folder)
        # Ответ с доски — слова человека и идёт обычным вводом, открыт чат или
        # нет. Пробуждение окна среда помечает как «не ввод пользователя».
        # Устаревшее окно продолжить переписку не даст хук.
        if chat.get("busy") and message.origin == "user":
            return Sent("not_sent", "busy")
        if chat and message.origin != "user":
            record.mkdir(exist_ok=True)
            write_json(target, body)
            write_json(folder / "chat/inbox" / f"{mid}.json", body)
            return Sent("accepted")
        problem = self.check(address.cwd)
        if problem:
            return Sent("not_sent", "launch", problem)
        created = any(seen for _, seen in states.values()) or self._created(folder)
        record.mkdir(exist_ok=True)
        write_json(target, body)
        return self._launch(record, address, mid, message, created)

    def add(self, address: Address, turn: str, message: Message) -> bool:
        """Передать сообщение в идущий фоновый ход. False: сейчас он его не примет."""
        folder, mid = self._session(address), str(UUID(message.id))
        try:
            with locked(folder / "lock"):
                attempts = sorted((folder / "messages" / turn).glob("[0-9]*"))
                if not attempts or not (attempts[-1] / "input").is_dir():
                    return False
                attempt, target = attempts[-1], attempts[-1] / "input" / f"{mid}.json"
                known = _added(attempt, _events(attempt / "out.jsonl")).get(mid)
                if known and known.state != "returned":
                    return True
                if (any((attempt / name).exists() for name in ("closed", "held", "stopped"))
                        or not alive(read_json(attempt / "holder.json"))):
                    return False
                write_json(target, {"text": message.text})
                for name in (".back", ".sent"):
                    target.with_suffix(name).unlink(missing_ok=True)
                return True
        except TimeoutError:
            return False

    def added(self, address: Address, turn: str) -> dict[str, Added]:
        """Что стало с сообщениями, переданными в ход."""
        attempts = [path for path in sorted((self._session(address) / "messages" / turn).glob("[0-9]*"))
                    if any((path / "input").glob("*.*"))]
        return _added(attempts[-1], _events(attempts[-1] / "out.jsonl")) if attempts else {}

    def signature(self) -> str | None:
        """Отличает одну установку среды от другой. Саму команду не раскрывает."""
        command = self._command()
        if command is None:
            return None
        parts = []
        for part in command:
            try:
                parts.append([part, Path(part).stat().st_mtime_ns])
            except (OSError, ValueError):
                parts.append([part])
        return hashlib.sha256(json.dumps(parts).encode("utf-8")).hexdigest()

    def probe_read_only(self) -> tuple[str, str]:
        """Отключает ли среда правку файлов: confirmed · refused · checking · unavailable.

        Команда /cost модель не вызывает и лимит не тратит, но набор инструментов среда
        называет и для неё. Запуск долгий, поэтому итог забирает один из следующих вызовов.
        """
        _reap()
        root = self.root / "probe"
        current = read_json(root / "current.json").get("name")
        if current:
            folder = root / current
            record = read_json(folder / "holder.json")
            if alive(record):
                return "checking", ""
            (root / "current.json").unlink(missing_ok=True)
            refused = read_json(folder / "refused").get("detail")
            verified, unsupported = (folder / "verified").exists(), _unsupported(folder)
            problem = last_error(folder / "err.txt")
            shutil.rmtree(folder, ignore_errors=True)
            if verified:
                return "confirmed", ""
            if refused or unsupported:
                return "refused", refused or problem
            self._probe_after = time.monotonic() + PROBE_PAUSE
        if time.monotonic() < self._probe_after:
            return "unavailable", ""
        folder = root / uuid4().hex
        folder.mkdir(parents=True)
        # Папка своя: хуки и правила проекта в пробе не участвуют.
        failed = self._start(folder, folder, [*READ_ONLY_OPTIONS, "--no-session-persistence"], str(uuid4()), "/cost",
                             own_environment(), tools=READ_ONLY_TOOLS, probe=True, timeout=PROBE_TIMEOUT)
        if failed:
            shutil.rmtree(folder, ignore_errors=True)
            self._probe_after = time.monotonic() + PROBE_PAUSE
            return "unavailable", failed
        write_json(root / "current.json", {"name": folder.name})
        return "checking", ""

    @staticmethod
    def _created(folder: Path) -> bool:
        if (folder / "created").exists():
            return True
        # Поток оборвался до записи сообщения: успела ли появиться сессия,
        # неизвестно. Повторы по очереди пробуют продолжить её и создать.
        attempts = sorted((folder / "messages").glob("*/[0-9]*"), key=lambda path: path.stat().st_mtime_ns)
        begun = next((index for index, path in enumerate(attempts) if _events(path / "out.jsonl")), None)
        return begun is not None and (len(attempts) - begun) % 2 == 1

    def _launch(self, record: Path, address: Address, mid: str, message: Message, created: bool) -> Sent:
        attempt = record / f"{len(list(record.glob('[0-9]*'))) + 1:03}"
        attempt.mkdir()
        options = [value for name, value in (("--model", message.model), ("--effort", message.effort)) if value
                   for value in (name, value)]
        if message.read_only:
            options.extend(READ_ONLY_OPTIONS)
        env = own_environment()
        # Ведущему, продолженному в фоне, нужны все его команды.
        if not read_json(self._session(address) / "session.json").get("lead"):
            env["TASKMARK_EXECUTOR"] = f"{self.harness}:{address.session}"
        env["TASKMARK_AGENT_TURN"] = mid
        failed = self._start(attempt, address.cwd, [*options, "--resume" if created else "--session-id", address.session],
                             mid, message.text, env, tools=READ_ONLY_TOOLS if message.read_only else None,
                             effort=message.effort)
        return Sent("not_sent", "launch", failed) if failed else Sent("accepted")

    def _start(self, attempt: Path, cwd: Path, options: list[str], mid: str, text: str, env: dict, **limits) -> str:
        """Запустить держателя хода. Возвращает причину, если запуск не удался."""
        # Задание идёт через stdin: команды запуска по-разному разбирают кавычки.
        write_json(attempt / "launch.json", {
            "cwd": str(cwd),
            "command": [*self._command(), "-p", "--input-format", "stream-json", "--output-format", "stream-json",
                        "--verbose", "--replay-user-messages", "--permission-mode", self.permission_mode, *options],
            "input": {"type": "user", "uuid": mid, "message": {"role": "user", "content": text}},
            **limits,
        })
        # Без DETACHED_PROCESS: python из venv запускает второй процесс, и тому,
        # не найдя консоли, Windows открывала бы видимое окно на каждый ход.
        detached = ({"creationflags": no_window_flags(subprocess.CREATE_NEW_PROCESS_GROUP)}
                    if os.name == "nt" else {"start_new_session": True})
        try:
            holder = subprocess.Popen([sys.executable, str(Path(__file__).with_name("claude_turn.py")), str(attempt)],
                                      env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL, close_fds=True, **detached)
        except OSError as exc:
            (attempt / "err.txt").write_text(str(exc), encoding="utf-8")
            write_json(attempt / "exit.json", {"code": None})
            return str(exc) or type(exc).__name__
        _holders.append(holder)
        record_identity = identity(holder.pid)
        if record_identity["started"] and not (attempt / "holder.json").exists():
            write_json(attempt / "holder.json", record_identity)
        return ""

    def stop(self, address: Address, message_id: str) -> str:
        """Остановить фоновую работу по своему сообщению, чужую не задевая."""
        folder = self._session(address)
        with locked(folder / "lock"):
            attempts = sorted((folder / "messages" / str(UUID(message_id))).glob("[0-9]*"))
            if not attempts:
                return "not_running"
            processes = [read_json(attempts[-1] / name) for name in ("holder.json", "child.json")]
            if not any(map(alive, processes)):
                return "not_running"
            (attempts[-1] / "stopped").touch()
            for process in processes:
                kill_tree(process)
            end = time.monotonic() + 5
            while time.monotonic() < end:
                if not any(map(alive, processes)):
                    return "stopped"
                time.sleep(.05)
            return "unknown"
