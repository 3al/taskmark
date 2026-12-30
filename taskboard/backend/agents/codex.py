"""Адаптер Codex. Переводит ответы App Server в общий снимок сессии."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
import json
from pathlib import Path
import re

from backend import dispatch_codex, dispatch_limits
from backend.agents import Activity, Busy, Choice, NotSent, Rejected, Snapshot, Turn, Unavailable
from backend.agents.codex_usage import Rollouts, last_choice
from backend.agents.journal import LastRecord, TurnUsage

_TURN_STATES = {"inProgress": "running", "completed": "completed", "failed": "failed", "interrupted": "interrupted"}
# Codex принимает консультацию только в свободную сессию, иначе её можно повторить.
_CONSULTATION_BUSY = ("ActiveTurnOutputSchemaMismatch", "NotIdle", "active writer")


@dataclass(frozen=True)
class CodexTurn(Turn):
    raw: dict = field(default_factory=dict, repr=False, compare=False)

    @property
    def items(self) -> list[dict]:
        return self.raw.get("items") or []


def _error(raw: dict) -> dict:
    error = raw.get("error")
    return error if isinstance(error, dict) else {"message": error}


def _turn(raw: dict) -> CodexTurn:
    error = _error(raw)
    items = raw.get("items") or []
    return CodexTurn(
        id=raw.get("id"),
        state=_TURN_STATES.get(raw.get("status"), ""),
        limit=error.get("kind") == "limit" or error.get("codexErrorInfo") == "usageLimitExceeded",
        cause=dispatch_limits.cause(error),
        choice=(f"Codex не принял выбор. Его ответ: {error.get('message') or 'модель недоступна'}"
                if error.get("codexErrorInfo") == "modelNotFound" else ""),
        begun=raw.get("status") == "completed" or any(item.get("type") != "userMessage" for item in items),
        declined=any(item.get("status") == "declined" for item in items),
        answered=any(item.get("type") == "agentMessage" and item.get("phase") != "commentary"
                     and item.get("text") for item in items),
        # Поля нет у служб, которые всегда отдавали ход целиком.
        complete=raw.get("itemsView", "full") == "full",
        raw=raw,
    )


@dataclass(frozen=True)
class CodexSnapshot(Snapshot):
    status: str = ""  # Состояние словами Codex, только для текста ошибки.
    model: tuple[str | None, str | None] = (None, None)
    path: Path | None = None  # Файл сессии: служба называет в нём модель и уровень каждого хода.

    def input_turn(self, text: str) -> Turn | None:
        """Последний ход, начатый этим текстом."""
        return next((turn for turn in reversed(self.turns)
                     if dispatch_codex.has_user_input({"turns": [turn.raw]}, text)), None)

    def message_turn(self, message: dict, expected: str | None) -> str | None:
        """Ход, принявший свободное сообщение. expected ограничивает поиск одним ходом."""
        return next((turn.id for turn in self.turns if (not expected or turn.id == expected)
                     and any(dispatch_codex.is_message_input(item, message) for item in turn.items)), None)

    def event_turn(self, event: dict) -> Turn | None:
        """Ход ведущего, в переписку которого попало событие Taskmark."""
        for turn in reversed(self.turns):
            for item in turn.items:
                if (item.get("type"), item.get("namespace"), item.get("name")) != (
                        "functionCallOutput", "taskmark", "taskmark_event"):
                    continue
                try:
                    payload = json.loads(item.get("output"))
                except (ValueError, TypeError):
                    continue
                if isinstance(payload, dict) and all(payload.get(key) == event[key] for key in
                                                     ("tasks_dir", "run_id", "id")):
                    return turn
        return None

    @staticmethod
    def message_output(turn: CodexTurn, message: dict, messages: list[dict]) -> list[tuple]:
        """Реакция и ответ на сообщение: вид события, ID записи и текст."""
        items = turn.items
        start = next((i for i, item in enumerate(items) if dispatch_codex.is_message_input(item, message)), None)
        if start is None:
            return []
        output = []
        for item in items[start + 1:]:
            if item.get("type") == "userMessage":
                if not any(dispatch_codex.is_message_input(item, other) for other in messages):
                    break
                continue
            if item.get("type") != "agentMessage" or not item.get("id") or not item.get("text"):
                continue
            content = item["text"].strip()
            if content.startswith(dispatch_codex.REACTION_PREFIX):
                reaction = content.removeprefix(dispatch_codex.REACTION_PREFIX).strip()
                if reaction:
                    output.append(("message_reaction", item["id"], reaction))
            elif (turn.state == "completed" and
                  (item.get("phase") == "final_answer" or (item.get("phase") is None and item is items[-1]))):
                if message["consultation"]:
                    try:
                        content = json.loads(content)[f"answer_{message['id']}"]
                    except (ValueError, KeyError, TypeError):
                        continue
                output.append(("message_answer", item["id"], content))
        return output


def _snapshot(session: str, thread: dict) -> CodexSnapshot:
    status = thread.get("status") or {}
    kind = status.get("type")
    flags = status.get("activeFlags") or []
    waiting = ""
    if kind == "active":
        waiting = ("approval" if "waitingOnApproval" in flags
                   else "input" if "waitingOnUserInput" in flags else "")
        state = "waiting" if waiting else "working"
    else:
        state = {"idle": "idle", "notLoaded": "idle", "systemError": "unavailable"}.get(kind, "unknown")
    name, cwd, path = thread.get("name"), thread.get("cwd"), thread.get("path")
    return CodexSnapshot(
        state=state, session=thread.get("id", session), cwd=Path(cwd).resolve() if cwd else None,
        loaded=kind != "notLoaded", waiting=waiting, name=name.strip() if isinstance(name, str) else "",
        turns=tuple(_turn(raw) for raw in thread.get("turns") or ()),
        status=str(kind), model=dispatch_codex.model_info(thread), path=Path(path) if isinstance(path, str) and path else None,
    )


class CodexAgent:
    harness = "codex"
    consultations = True  # Отвечает на вопросы о сданной работе в режиме чтения.

    def __init__(self, client=None):
        self.client = client if client is not None else dispatch_codex.Codex()
        self._choices = LastRecord(b'"turn_context"', last_choice)
        self._rollouts = Rollouts()

    def _call(self, method: str, *args, **kwargs):
        try:
            return getattr(self.client, method)(*args, **kwargs)
        except Rejected as exc:
            if "active writer" in str(exc).casefold():
                raise Busy(*exc.args) from exc
            raise

    @staticmethod
    def trusted(root: Path) -> bool:
        return dispatch_codex.trusted(root)

    @staticmethod
    def automatic_approvals(root: Path) -> bool | None:
        return dispatch_codex.automatic_approvals(root)

    @staticmethod
    def label(model: str | None, effort: str | None) -> str:
        return dispatch_codex.agent_label(model, effort)

    def attach(self, session: str, cwd: Path) -> None:
        """Чат Codex известен его службе, отдельный учёт не нужен."""

    def withdraw(self, session: str, events: list[dict]) -> None:
        """Событие уходит в Codex сразу новым ходом, забирать нечего."""

    def read(self, session: str, *, turns: bool = True) -> CodexSnapshot:
        # thread/read сохраняет исходную сессию и не подписывается на неё.
        return _snapshot(session, self._call("read", session, include_turns=turns))

    def activity(self, session: str, snapshot: CodexSnapshot) -> Activity:
        """Codex называет начало хода и незавершённые действия, но не их время и процессы."""
        turn = snapshot.latest
        items = turn.items
        running = next((item for item in reversed(items) if item.get("status") == "inProgress"), None)
        text = ""
        if running:
            text = "выполняет команду" if running.get("type") == "commandExecution" else "использует инструмент"
        output = sum(len(item.get(key) or "") for item in items for key in ("aggregatedOutput", "text")
                     if isinstance(item.get(key) or "", str))
        action = json.dumps([[item.get("id"), item.get("status")] for item in items[-20:]] + [len(items)])
        started = turn.raw.get("startedAt")
        return Activity(started=float(started) if isinstance(started, (int, float)) else None,
                        action=action, pulse=f"{action}:{output}",
                        command=str(running.get("id") or "") if running else "", text=text)

    def start_session(self, cwd: Path) -> str:
        return self._call("start_thread", cwd)

    def load(self, session: str) -> None:
        self._call("resume_thread", session)

    def load_unchanged(self, session: str, before: CodexSnapshot) -> None:
        """Загрузить сессию и убедиться, что она та же и по-прежнему свободна."""
        try:
            self.load(session)
            current = self.read(session)
        except Unavailable as exc:
            raise Rejected("Не удалось подтвердить загрузку исходной сессии Codex.") from exc
        if current.state != "idle" or not current.loaded:
            raise Rejected(f"После загрузки исходная сессия Codex не готова ({current.status}).")
        if current.session != session:
            raise Rejected("Codex вернул другую сессию после загрузки.")
        if current.cwd != before.cwd:
            raise Rejected("При загрузке изменилась рабочая папка сессии Codex.")
        if current.latest.id != before.latest.id or current.latest.state == "running":
            raise Rejected("При загрузке изменился последний ход Codex. Сверьте историю сессии.")

    def model(self, session: str, snapshot: CodexSnapshot | None = None) -> tuple[str | None, str | None]:
        """Модель и уровень последнего хода. Файл сессии точнее: thread/read сообщает их не всегда."""
        previous, previous_effort = self.client.models.get(session, (None, None))
        if snapshot is None:
            return previous, previous_effort
        model, effort = snapshot.model
        found = self._choices.read(snapshot.path) if snapshot.path else None
        # Запись нового хода могла ещё не появиться, прошлая о нём ничего не говорит.
        if found and snapshot.latest.id in {None, found[0]}:
            model, effort = found[1:]
        if not model or model == previous:
            model = model or previous
            effort = effort or previous_effort
        self.client.models[session] = (model, effort)
        return model, effort

    def usage(self, session: str) -> list[TurnUsage] | None:
        """Законченные ходы сессии с расходом. None: файла сессии нет."""
        return self._rollouts.turns(session)

    def usage_mark(self, session: str) -> str:
        """Меняется, когда в сессии появились новые сведения о расходе."""
        path = self._rollouts.main(session)
        return str(path.stat().st_size) if path else ""

    def check_choice(self, session: str, choice: Choice) -> None:
        if any(choice):
            self._call("check_choice", session, *choice)

    def _chosen(self, session: str, choice: Choice) -> dict:
        """Параметры хода с выбранными моделью и уровнем. ChoiceRefused: служба такой пары не знает."""
        self.check_choice(session, choice)
        named = {key: value for key, value in zip(("model", "effort"), choice) if value}
        return {"choice": named} if named else {}

    def send(self, session: str, text: str, *, permissions: dict | None = None,
             folders: Iterable[Path] = (), choice: Choice = (None, None)) -> str:
        return self._call("start_turn", session, text + dispatch_codex.RULES_SUFFIX,
                          permissions=permissions, folders=folders, **self._chosen(session, choice))

    def retry(self, session: str, turn_id: str, *, choice: Choice = (None, None)) -> str:
        """Выполнить сообщение, которое среда приняла, но не начала из-за недоступной модели."""
        return self.send(session, f"Taskmark, продолжение после отказа среды ({turn_id}).\n\n"
                                  "Предыдущее сообщение в этой сессии осталось без ответа. Выполни его.", choice=choice)

    def send_message(self, session: str, message: dict, turn_id: str | None = None,
                     folders: Iterable[Path] = (), choice: Choice = (None, None)) -> str:
        """Свободное сообщение: новым ходом либо в указанный идущий ход."""
        text = dispatch_codex.message_input(message)
        if turn_id:
            return self._call("steer", session, turn_id, text, message["id"])
        return self._call("start_turn", session, text + dispatch_codex.RULES_SUFFIX,
                          message_id=message["id"], folders=folders, **self._chosen(session, choice))

    def send_event(self, session: str, payload: dict) -> str:
        return self._call("send_event", session, json.dumps(payload, ensure_ascii=False))

    def identity(self) -> str:
        return self._call("identity")

    def confirm_read_only(self) -> None:
        self._call("confirm_read_only")

    def consultation_permissions(self, session: str, folders: Iterable[Path] = ()) -> dict:
        return self._call("consultation_permissions", session, folders)

    def start_consultation(self, session: str, message: dict, choice: Choice = (None, None)) -> str:
        chosen = self._chosen(session, choice)
        try:
            return self.client.start_consultation(session, message, **chosen)
        except Rejected as exc:
            if any(reason in str(exc) for reason in _CONSULTATION_BUSY):
                raise NotSent(*exc.args) from exc
            raise

    def interrupt(self, session: str, turn_id: str) -> None:
        self._call("interrupt", session, turn_id)

    def limit(self, turn: CodexTurn, now: float) -> tuple[float | None, str | None, str]:
        """Срок, область повторной проверки и описание исчерпанного лимита."""
        error = _error(turn.raw)
        reset, scope = dispatch_limits.initial(self.client, error, now)
        detail = dispatch_limits.description(reset)
        # У старых источников бывает только подпись времени без даты и часового пояса.
        hint = error.get("resetsAt")
        if not reset and isinstance(hint, str) and re.fullmatch(r"(?:[01]?\d|2[0-3]):[0-5]\d", hint):
            detail += f" Время по данным Codex — {hint}."
        return reset, scope, detail

    def check_limit(self, scope: str, now: float) -> tuple[bool | None, float | None, str | None]:
        """Доступность, новый срок и область следующей проверки."""
        # В версии 11 после списка окон также сохраняли сообщение Codex.
        key, required = json.loads(scope)[:2]
        available, reset, windows = dispatch_limits.check(self.client, key, required, now)
        return available, reset, json.dumps([key, windows]) if reset else None

    def idle_server(self, session: str, cwd: Path) -> int | None:
        """PID службы, если папку держит только свободная исходная сессия."""
        try:
            pid, loaded = self._call("loaded")
            if session not in loaded:
                return None
            for other in loaded:
                if other != session and self.read(other, turns=False).cwd in {None, cwd}:
                    return None
            own = self.read(session, turns=False)
        except (Unavailable, Rejected):
            return None
        return pid if own.cwd == cwd and own.state == "idle" and own.loaded else None
