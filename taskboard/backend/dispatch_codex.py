"""Локальный клиент общего Codex App Server для поручений."""

from __future__ import annotations

from collections.abc import Iterable
from importlib.util import module_from_spec, spec_from_file_location
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
from pathlib import Path

from backend import config
from backend.agents import LaunchFailed, NotSent, Rejected, Unavailable, message_origin, own_environment
from backend.agents.agent_process import last_error
from backend.proc import no_window_flags

try:
    import tomllib
except ImportError:  # Python 3.10
    import tomli as tomllib


REACTION_PREFIX = "Реакция на сообщение из карточки:"
# В этой версии проверено отклонение инпута до его добавления к чужому
# активному ходу. Одного наличия sandboxPolicy в схеме для этого мало.
CONSULTATION_SERVER = re.compile(r"^codex-[\w-]+/0\.177\.4(?:\s|$)")


RULES = (
    "\n\n"
    "Сверь маршрут через tasks/set_status.py --list и прочитай AGENTS.md целиком с диска, "
    "даже если уведомление показало часть изменений. Используй актуальные навыки. "
    "Не правь развёрнутые скрипты, навыки, команды, хуки и управляемые секции. "
    "При проблеме окружения остановись и сообщи ведущему. Если чат не может применить "
    "действующие правила, объясни ведущему, почему нужна новая сессия."
)
RULES_SUFFIX = RULES + (
    " Отказ песочницы на обычной команде поручения (карточка, общие папки, тесты, зависимости, сборка, снимок экрана, Git) "
    "не относится к проблемам окружения: сам запроси разрешение Codex на эту команду и продолжай работу. "
    "Команду, которой песочница уже мешала, сразу запускай с таким запросом. "
    "Если разрешение отклонено, запросы запрещены или действие выходит за границы поручения, "
    "не повторяй команду и не обходи отказ. Сохрани команду и причину для ведущего через "
    "tasks/set_status.py dispatch blocked и остановись. Если запись недоступна, назови их последней репликой."
)
# Без последнего вида не узнать сообщение, которое отправила прежняя версия Taskmark.
_SUFFIXES = ("", RULES_SUFFIX, RULES)


def message_input(message: dict) -> str:
    if message.get("consultation"):
        return (
            f"Консультация по проверке Taskmark (попытка {message['id']}).\n"
            "Объясни результат работы или подскажи проверяющему шаги проверки. "
            "Ход предназначен только для чтения. Сохрани текущий этап и готовность результата.\n\n"
            f"{message['text']}"
        )
    return (
        f"{message_origin(message)}"
        f"При первой естественной возможности отправь краткую реплику в канале commentary "
        f"с началом «{REACTION_PREFIX}» и продолжи поручение в этом же ходе. "
        "Свободное сообщение само по себе не подтверждает сценарии, не закрывает открытый вопрос "
        "и не меняет согласованные границы поручения.\n\n"
        f"{message['text']}"
    )


def is_message_input(item: dict, message: dict) -> bool:
    return item.get("type") == "userMessage" and (
        item.get("clientId") == message["id"] or any(
            part.get("type") == "text" and part.get("text") in {message_input(message) + suffix for suffix in _SUFFIXES}
            for part in item.get("content", ())
        )
    )


def has_user_input(thread: dict, message: str) -> bool:
    return any(
        item.get("type") == "userMessage" and any(
            part.get("type") == "text" and part.get("text") in {message + suffix for suffix in _SUFFIXES} for part in item.get("content", [])
        )
        for turn in thread.get("turns", [])
        for item in turn.get("items", [])
    )


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def trusted(root: Path) -> bool:
    """Запуск разрешён только в явно доверенной зарегистрированной папке."""
    try:
        with (codex_home() / "config.toml").open("rb") as stream:
            projects = tomllib.load(stream).get("projects", {})
    except (OSError, ValueError):
        return False
    if not isinstance(projects, dict):
        return False
    for path, entry in projects.items():
        if not isinstance(entry, dict) or entry.get("trust_level") != "trusted":
            continue
        candidate = Path(path).expanduser()
        if candidate.is_absolute() and candidate.resolve() == root:
            return True
    return False


def _socket_path() -> Path:
    return codex_home() / "app-server-control" / "app-server-control.sock"


# Один транспорт для диспетчера и поставляемого хука. В частности, Windows
# подключается к сокету через Winsock, поскольку CPython не кодирует AF_UNIX.
_transport_path = (Path(__file__).resolve().parents[1] / "templates/agentic/.codex/hooks"
                   / "codex_approval.py")
_spec = spec_from_file_location("taskmark_codex_channel", _transport_path)
_transport = module_from_spec(_spec)
_spec.loader.exec_module(_transport)


def model_info(response: dict) -> tuple[str | None, str | None]:
    model = response.get("model")
    effort = response.get("reasoningEffort")
    return (model if isinstance(model, str) else None,
            effort if isinstance(effort, str) else None)


def agent_label(model: str | None, effort: str | None) -> str:
    """Подпись уведомления по известной модели сессии Codex."""
    model = (model or "").strip()
    if not model:
        return ""
    versioned = re.fullmatch(r"gpt-(\d+(?:\.\d+)*)-(astra|sol)", model)
    if versioned:
        version, name = versioned.groups()
        model = f"{name.capitalize()} {version}"
    effort = (effort or "").strip()
    details = f"{model} {effort[:1].upper()}{effort[1:]}" if effort else model
    return f"Codex ({details})"


def with_folders(access: dict, folders: Iterable[Path]) -> dict | None:
    """Права сессии с открытыми на запись папками. None — менять их не нужно или нельзя.

    Дополняется только обычная запись в рабочую папку. Чтение, полный доступ и
    собственный профиль выбрал человек, а профиль при такой замене пропал бы.
    """
    sandbox, profile = access.get("sandbox"), access.get("activePermissionProfile")
    if not isinstance(sandbox, dict) or sandbox.get("type") != "workspaceWrite":
        return None
    if profile and not str(profile.get("id") or "").startswith(":"):
        return None
    opened = sandbox.get("writableRoots") or []
    missing = [str(folder) for folder in folders if str(folder) not in opened]
    return {**sandbox, "writableRoots": [*opened, *missing]} if missing else None


class Codex:
    def __init__(self):
        self.models: dict[str, tuple[str | None, str | None]] = {}
        self._started: dict[str, dict] = {}  # До первого хода служба не даёт перечитать права сессии.

    def _rpc(self, method: str, params: dict, *, with_pid=False, consultation=False):
        initialized = False
        try:
            channel = _transport.connect(_socket_path())
            with channel.stream:
                server = self._request(channel, 1, "initialize", {
                    "clientInfo": {"name": "taskmark_dispatch", "version": "1"},
                })
                channel.send({"method": "initialized"})
                initialized = True
                if consultation and not CONSULTATION_SERVER.match(server.get("userAgent") or ""):
                    raise Rejected("Для этой версии Codex запуск консультации только для чтения не подтверждён.")
                result = self._request(channel, 2, method, params)
                if with_pid:
                    from backend.dispatch_windows import peer_pid
                    return peer_pid(channel.stream), result
                return result
        except (OSError, EOFError, ValueError, KeyError, Unavailable) as exc:
            if not initialized:
                raise NotSent from exc
            raise Unavailable from exc

    @staticmethod
    def _request(channel, request_id: int, method: str, params: dict) -> dict:
        channel.send({"id": request_id, "method": method, "params": params})
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            try:
                message = channel.receive()
            except socket.timeout:
                continue
            if "method" in message or message.get("id") != request_id:
                continue
            if "error" in message:
                raise Rejected(message["error"].get("message") or method)
            return message["result"]
        raise Unavailable

    @staticmethod
    def _start_service() -> None:
        command = config.launch_command("codex")
        executable = shutil.which(command[0])
        if not executable:
            raise LaunchFailed(f"Не найдена команда запуска Codex: {command[0]}")
        # Служба наследует вывод команды и держит его открытым, поэтому ошибка
        # читается из файла: ожидание конца канала продолжалось бы вечно.
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            errors = Path(folder) / "err.txt"
            try:
                with errors.open("wb") as stream:
                    code = subprocess.run([executable, *command[1:], "app-server", "daemon", "start"],
                                          stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                          stderr=stream, timeout=15,
                                          # Служба передаёт своё окружение командам всех сессий.
                                          env=own_environment(),
                                          creationflags=no_window_flags()).returncode
            except subprocess.TimeoutExpired as exc:
                raise LaunchFailed("Команда запуска Codex не завершилась за 15 секунд.") from exc
            except OSError as exc:
                raise LaunchFailed(f"Команда запуска Codex не выполнена. {exc}") from exc
            if code:
                reason = last_error(errors)
                raise LaunchFailed(f"Команда запуска Codex завершилась с ошибкой (код {code})."
                                   + (f" {reason}" if reason else ""))

    def start_thread(self, cwd: Path) -> str:
        if not _socket_path().exists():
            self._start_service()
        # Настройки песочницы и проверяющего наследуются из конфигурации Codex.
        response = self._rpc("thread/start", {"cwd": str(cwd)})
        session = response["thread"]["id"]
        self.models[session] = model_info(response)
        self._started[session] = response
        return session

    def start_turn(self, session: str, prompt: str, *, message_id: str | None = None,
                   permissions: dict | None = None, folders: Iterable[Path] = ()) -> str:
        params = {"threadId": session, "input": [{"type": "text", "text": prompt}], **(permissions or {})}
        if message_id:
            params["clientUserMessageId"] = message_id
        # Права, сохранённые перед консультацией, уже содержат общие папки.
        policy = None if permissions else self._open_folders(session, folders)
        if policy:
            try:
                return self._rpc("turn/start", {**params, "sandboxPolicy": policy})["turn"]["id"]
            except Rejected:
                pass  # Папки не приняты: исполнитель запросит разрешение на запись сам.
        return self._rpc("turn/start", params)["turn"]["id"]

    def _open_folders(self, session: str, folders: Iterable[Path]) -> dict | None:
        """Права следующего хода. Читаются каждый раз: человек мог сменить их в самой сессии."""
        if not folders:
            return None
        started = self._started.pop(session, None)
        try:
            access = self._rpc("thread/resume", {"threadId": session})
        except (Rejected, Unavailable):
            access = started or {}
        return with_folders(access, folders)

    def consultation_permissions(self, session: str, folders: Iterable[Path] = ()) -> dict:
        result = self._rpc("thread/resume", {"threadId": session}, consultation=True)
        sandbox, approval = result.get("sandbox"), result.get("approvalPolicy")
        if not isinstance(sandbox, dict) or not sandbox.get("type") or approval is None:
            raise Rejected("Codex не подтвердил исходные разрешения сессии.")
        return {"sandboxPolicy": with_folders(result, folders) or sandbox, "approvalPolicy": approval}

    def start_consultation(self, session: str, message: dict) -> str:
        answer = f"answer_{message['id']}"
        # Codex сверяет схему до добавления ввода к активному ходу. Уникальное
        # поле исключает добавление консультации к ходу с прежними правами.
        result = self._rpc("turn/start", {
            "threadId": session, "input": [{"type": "text", "text": message_input(message)}],
            "clientUserMessageId": message["id"], "approvalPolicy": "never",
            "sandboxPolicy": {"type": "readOnly", "networkAccess": False},
            "outputSchema": {"type": "object", "properties": {answer: {"type": "string"}},
                             "required": [answer], "additionalProperties": False},
        }, consultation=True)
        return result["turn"]["id"]

    def steer(self, session: str, turn_id: str, prompt: str, message_id: str) -> str:
        result = self._rpc("turn/steer", {"threadId": session, "expectedTurnId": turn_id,
                           "clientUserMessageId": message_id, "input": [{"type": "text", "text": prompt}]})
        if result.get("turnId") != turn_id:
            raise Unavailable
        return turn_id

    def send_event(self, session: str, payload: str) -> str:
        return self._rpc("turn/start", {"threadId": session, "input": [],
                         "toolOutput": {"namespace": "taskmark", "name": "taskmark_event",
                                        "output": payload}})["turn"]["id"]

    def resume_thread(self, session: str) -> None:
        response = self._rpc("thread/resume", {"threadId": session})
        self.models[session] = model_info(response)

    def loaded(self) -> tuple[int, list[str]]:
        pid, result = self._rpc("thread/loaded/list", {}, with_pid=True)
        if result.get("nextCursor") or not isinstance(result.get("data"), list):
            raise Unavailable
        return pid, result["data"]

    def interrupt(self, session: str, turn_id: str) -> None:
        self._rpc("turn/interrupt", {"threadId": session, "turnId": turn_id})

    def rate_limits(self) -> dict:
        return self._rpc("account/rateLimits/read", {})

    def read(self, session: str, *, include_turns: bool = True) -> dict:
        return self._rpc("thread/read", {"threadId": session, "includeTurns": include_turns})["thread"]
