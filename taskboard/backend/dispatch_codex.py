"""Локальный клиент общего Codex App Server для поручений."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from importlib.util import module_from_spec, spec_from_file_location
from itertools import count
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
from pathlib import Path
from uuid import uuid4

from backend import config, dispatch_choice
from backend.agents import (ChoiceRefused, LaunchFailed, NotSent, Rejected, Unavailable, consultation_input, message_origin,
                            own_environment)
from backend.agents.agent_process import last_error
from backend.proc import no_window_flags

try:
    import tomllib
except ImportError:  # Python 3.10
    import tomli as tomllib


REACTION_PREFIX = "Реакция на сообщение из карточки:"
READ_ONLY = {"type": "readOnly", "networkAccess": False}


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
        return consultation_input(message)
    return (
        f"{message_origin(message)}"
        f"При первой естественной возможности отправь краткую реплику в канале commentary "
        f"с началом «{REACTION_PREFIX}» и продолжи поручение в этом же ходе. "
        "Свободное сообщение само по себе не подтверждает сценарии, не закрывает открытый вопрос "
        "и не меняет согласованные границы поручения.\n\n"
        f"{message['text']}"
    )


def consultation_params(session: str, message: dict) -> dict:
    # Codex сверяет схему до добавления ввода к активному ходу. Уникальное
    # поле исключает добавление консультации к ходу с прежними правами.
    answer = f"answer_{message['id']}"
    return {
        "threadId": session, "input": [{"type": "text", "text": message_input(message)}],
        "clientUserMessageId": message["id"], "approvalPolicy": "never", "sandboxPolicy": READ_ONLY,
        "outputSchema": {"type": "object", "properties": {answer: {"type": "string"}},
                         "required": [answer], "additionalProperties": False},
    }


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


_FULL_ACCESS = {"sandbox_mode": "danger-full-access", "default_permissions": ":danger-full-access"}
_APPROVAL_KEYS = {"approval_policy", "approvals_reviewer", *_FULL_ACCESS}


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def _settings(folder: Path) -> dict:
    with (folder / "config.toml").open("rb") as stream:
        return tomllib.load(stream)


def trusted(root: Path) -> bool:
    """Запуск разрешён только в явно доверенной зарегистрированной папке."""
    try:
        projects = _settings(codex_home()).get("projects", {})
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


def automatic_approvals(root: Path) -> bool | None:
    """Обходится ли Codex без ответов человека на запросы разрешений. None: по настройкам не понять.

    Без явного выбора проверяющего терминал спрашивает человека, а настольное
    приложение проверяет само, и по файлу их не различить.
    """
    try:
        # Ключи команды запуска сильнее любых файлов.
        if any(part.startswith("-") for part in config.launch_command("codex")[1:]):
            return None
        settings = _settings(codex_home())
        # Выбор профиля в самом файле действует только в прежних версиях Codex.
        profiles = settings.get("profiles")
        profile = profiles.get(settings.get("profile")) if isinstance(profiles, dict) else None
        if isinstance(profile, dict) and _APPROVAL_KEYS & profile.keys():
            return None
        if trusted(root):
            try:
                settings |= _settings(root / ".codex")
            except FileNotFoundError:
                pass
    except (OSError, ValueError, TypeError):
        return None
    policy, reviewer = settings.get("approval_policy"), settings.get("approvals_reviewer")
    if policy == "never":
        return True
    full = [settings[key] == value for key, value in _FULL_ACCESS.items() if key in settings]
    if any(full):
        return True if all(full) else None
    if reviewer == "auto_review" and (policy in (None, "on-request") or isinstance(policy, dict)):
        return True
    return False if reviewer == "user" and policy in (None, "on-request") else None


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
    effort = (effort or "").strip()
    details = " ".join(filter(None, (dispatch_choice.model_name(model), dispatch_choice.effort_name(effort))))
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

    @contextmanager
    def _connect(self) -> Iterator[tuple]:
        """Подключение к службе: канал, её название и отправка запросов по порядку."""
        initialized = False
        try:
            channel = _transport.connect(_socket_path())
            with channel.stream:
                server = self._request(channel, 1, "initialize", {
                    "clientInfo": {"name": "taskmark_dispatch", "version": "1"},
                })
                channel.send({"method": "initialized"})
                initialized = True
                numbers = count(2)
                yield (channel, server.get("userAgent") or "",
                       lambda method, params: self._request(channel, next(numbers), method, params))
        except (OSError, EOFError, ValueError, KeyError, Unavailable) as exc:
            if not initialized:
                raise NotSent from exc
            raise Unavailable from exc

    def _rpc(self, method: str, params: dict, *, with_pid=False):
        with self._connect() as (channel, _, call):
            result = call(method, params)
            if with_pid:
                from backend.dispatch_windows import peer_pid
                return peer_pid(channel.stream), result
            return result

    def identity(self) -> str:
        """Как служба называет себя. Смена названия означает, что её возможности пора проверить заново."""
        with self._connect() as (_, server, _):
            return server

    def confirm_read_only(self) -> None:
        """Проверить на самой службе то, на чём держится вопрос о сданной работе. Модель не участвует.

        Проверок две: запись в режиме чтения не проходит, а ввод с другой схемой
        ответа не попадает в уже идущий ход. Rejected — подтверждения нет.
        """
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder, self._connect() as (_, _, call):
            self._confirm_no_writes(call, Path(folder).resolve())
            self._confirm_separate_turn(call, folder)

    @staticmethod
    def _confirm_no_writes(call: Callable, folder: Path) -> None:
        shell = ["cmd.exe", "/d", "/c"] if os.name == "nt" else ["/bin/sh", "-c"]
        result = call("command/exec", {
            "command": [*shell, "echo started&& echo x> probe"], "cwd": str(folder),
            "sandboxPolicy": READ_ONLY, "timeoutMs": 5000,
        })
        if "started" not in (result.get("stdout") or ""):
            raise Rejected("Пробная команда в режиме чтения не запустилась.")
        if (folder / "probe").exists():
            raise Rejected("Пробная команда записала файл в режиме чтения.")

    @staticmethod
    def _confirm_separate_turn(call: Callable, folder: str) -> None:
        # Адрес модели закрыт: ход остаётся идущим, пока Codex пробует подключиться, а лимит не тратится.
        provider = {"name": "Taskmark", "base_url": "http://127.0.0.1:9/v1", "wire_api": "responses",
                    "requires_openai_auth": False, "request_max_retries": 2, "stream_max_retries": 2}
        # Программы пользователя пробному ходу не нужны.
        servers = (call("config/read", {}).get("config") or {}).get("mcp_servers") or {}
        session = call("thread/start", {"cwd": folder, "ephemeral": True, "config": {
            "model_provider": "taskmark_probe", "model_providers": {"taskmark_probe": provider}, "notify": [],
            "features": {"hooks": False, "plugins": False, "apps": False},
            "mcp_servers": {name: {"enabled": False} for name in servers},
        }})["thread"]["id"]
        turn_id = None
        try:
            first, second = ({"id": uuid4().hex, "text": "Проверка", "consultation": True} for _ in range(2))
            turn_id = call("turn/start", consultation_params(session, first))["turn"]["id"]
            try:
                call("turn/start", consultation_params(session, second))
            except Rejected:
                return
            raise Rejected("Вопрос может попасть в чужой идущий ход.")
        finally:
            for method, params in (("turn/interrupt", {"threadId": session, "turnId": turn_id}),
                                   ("thread/unsubscribe", {"threadId": session})):
                try:
                    if params.get("turnId", session):
                        call(method, params)
                except (Rejected, Unavailable, OSError, EOFError, ValueError):
                    pass  # Несохраняемую сессию служба забудет и сама.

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

    def _catalog(self) -> list[dict]:
        models, cursor = [], None
        while True:
            page = self._rpc("model/list", {"includeHidden": True, **({"cursor": cursor} if cursor else {})})
            models += page.get("data") or []
            cursor = page.get("nextCursor")
            if not cursor:
                return models

    def check_choice(self, session: str, model: str | None, effort: str | None) -> None:
        """Сверить выбор со списком самой службы до начала хода.

        Негодный выбор служба запоминает в сессии, поэтому пробовать его ходом нельзя.
        Список есть не у всех версий, а чужие поставщики моделей в него не входят.
        """
        try:
            known = {item["model"]: item for item in self._catalog()}
            if model and model not in known:
                provider = (self._rpc("config/read", {}).get("config") or {}).get("model_provider")
                if known and provider in {None, "openai"}:
                    names = ", ".join(name for name, item in known.items() if not item.get("hidden"))
                    raise ChoiceRefused(f"Codex не принял выбор: модель {model} недоступна. Доступны: {names}.")
        except ChoiceRefused:
            raise
        except (Rejected, KeyError):
            return
        model = model or self.models.get(session, (None, None))[0]
        levels = [item.get("reasoningEffort") for item in (known.get(model) or {}).get("supportedReasoningEfforts") or ()]
        if effort and levels and effort not in levels:
            raise ChoiceRefused(f"Codex не принял выбор: у модели {model} нет уровня «{effort}». "
                                f"Доступны: {', '.join(levels)}.")

    def start_turn(self, session: str, prompt: str, *, message_id: str | None = None, permissions: dict | None = None,
                   folders: Iterable[Path] = (), choice: dict | None = None) -> str:
        turn = self._start_turn(session, prompt, message_id, permissions, folders, choice or {})
        if choice:
            model, effort = self.models.get(session, (None, None))
            self.models[session] = (choice.get("model", model), choice.get("effort", effort))
        return turn

    def _start_turn(self, session, prompt, message_id, permissions, folders, choice) -> str:
        params = {"threadId": session, "input": [{"type": "text", "text": prompt}], **choice, **(permissions or {})}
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
        result = self._rpc("thread/resume", {"threadId": session})
        sandbox, approval = result.get("sandbox"), result.get("approvalPolicy")
        if not isinstance(sandbox, dict) or not sandbox.get("type") or approval is None:
            raise Rejected("Codex не подтвердил исходные разрешения сессии.")
        return {"sandboxPolicy": with_folders(result, folders) or sandbox, "approvalPolicy": approval}

    def start_consultation(self, session: str, message: dict, choice: dict | None = None) -> str:
        return self._rpc("turn/start", {**consultation_params(session, message), **(choice or {})})["turn"]["id"]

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
