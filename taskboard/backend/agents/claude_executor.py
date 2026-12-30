"""Сессии Claude Code в тех понятиях, в которых диспетчер ведёт поручение.

ID сообщения вычисляется из сессии и текста. Поэтому повтор той же отправки
узнаётся без отдельной записи, а ходом поручения служит само сообщение.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field, replace
import json
from pathlib import Path
import time
from uuid import UUID, uuid4, uuid5

from backend import dispatch_limits
from backend.agents import (Activity, Address, Checking, Choice, LaunchFailed, Message, NotSent, Rejected, SessionBusy,
                            Snapshot, Turn, Unavailable, consultation_input, message_origin)
from backend.agents.agent_process import locked, read_json, write_json
from backend.agents.claude import RUNNING, Added, Claude
from backend.agents import claude_usage
from backend.agents.journal import TurnUsage

RULES_SUFFIX = (
    "\n\n"
    "Сверь маршрут через tasks/set_status.py --list и действуй по CLAUDE.md и актуальным навыкам. "
    "Не правь развёрнутые скрипты, навыки, команды, хуки и управляемые секции. "
    "При проблеме окружения остановись и сообщи ведущему."
)
# Часы машины и среды расходятся. Чуть раньше срока лимит отказал бы снова.
LIMIT_MARGIN = 60
_TURN_STATES = {"done": "completed", "failed": "failed", "interrupted": "interrupted",
                # Процесса уже нет, а приём не подтверждён: работа не идёт и не закончена.
                "unknown": "interrupted", "not_started": "failed"}


def message_input(message: dict) -> str:
    return (
        f"{message_origin(message)}"
        "Ответь на него и продолжи поручение. "
        "Свободное сообщение само по себе не подтверждает сценарии, не закрывает открытый вопрос "
        "и не меняет согласованные границы поручения.\n\n"
        f"{message['text']}"
    )


def added_input(message: dict) -> str:
    """Сообщение, которое исполнитель получит посреди хода."""
    return (
        f"{message_origin(message)}"
        "При первой возможности коротко откликнись на него отдельной репликой и продолжи поручение в этом же ходе. "
        "Если задача уже передана на проверку, только ответь: не меняй файлы и не возобновляй работу. "
        "Свободное сообщение само по себе не подтверждает сценарии, не закрывает открытый вопрос "
        "и не меняет согласованные границы поручения.\n\n"
        f"{message['text']}"
    )


def message_id(session: str, text: str) -> str:
    return str(uuid5(UUID(session), text))


def event_id(session: str, event: dict) -> str:
    return message_id(session, f"taskmark-event:{event['tasks_dir']}:{event['run_id']}:{event['id']}")


@dataclass(frozen=True)
class ClaudeTurn(Turn):
    answer: str = ""
    resets_at: float | None = None
    added: dict[str, Added] = field(default_factory=dict)  # Сообщения, переданные посреди хода.


@dataclass(frozen=True)
class ClaudeSnapshot(Snapshot):
    status: str = ""
    model: tuple[str | None, str | None] = (None, None)
    chat_open: bool = False

    def event_turn(self, event: dict) -> Turn | None:
        """Ход с событием Taskmark. Невыданное закрытому чату событие хода не имеет."""
        mid = event_id(self.session, event)
        state = self.messages.get(mid)
        if state is None:
            return None
        if state.stage in RUNNING:
            return Turn(id=mid, state="running") if self.chat_open or self.active else None
        return Turn(id=mid, state=_TURN_STATES[state.stage], answered=bool(state.answer))

    def _turn(self, text: str) -> Turn | None:
        mid = message_id(self.session, text + RULES_SUFFIX)
        return next((turn for turn in self.turns if turn.id == mid), None)

    def input_turn(self, text: str) -> Turn | None:
        return self._turn(text)

    def _added(self, message: dict) -> tuple[Turn, Added] | None:
        mid = message_id(self.session, added_input(message))
        return next(((turn, turn.added[mid]) for turn in reversed(self.turns) if mid in turn.added), None)

    def message_turn(self, message: dict, expected: str | None) -> str | None:
        if message.get("consultation"):
            mid = message_id(self.session, consultation_input(message))
            turn = next((turn for turn in self.turns if turn.id == mid), None)
        elif (found := self._added(message)) and found[1].state == "accepted":
            turn = found[0]
        else:
            turn = self._turn(message_input(message))
        return turn.id if turn and expected in {None, "", turn.id} else None

    def message_returned(self, message: dict) -> bool:
        found = None if message.get("consultation") else self._added(message)
        return bool(found and found[1].state == "returned")

    @staticmethod
    def message_output(turn: ClaudeTurn, message: dict, messages: list[dict]) -> list[tuple]:
        output = []
        added = turn.added and turn.added.get(message_id(message["session_id"], added_input(message)))
        if added and added.reply:
            output.append(("message_reaction", added.reply_id, added.reply))
        if turn.state == "completed" and turn.answer:
            output.append(("message_answer", turn.id, turn.answer))
        return output


class ClaudeExecutor:
    harness = "claude"
    consultations = True  # Отвечает на вопросы о сданной работе в режиме чтения.

    def __init__(self, agent: Claude | None = None):
        self.agent = agent or Claude()
        self._awake: set[str] = set()  # Закрытые чаты, которые разрешено продолжить в фоне.
        self._journals = claude_usage.Journals()

    @staticmethod
    def automatic_approvals(root: Path) -> bool | None:
        """Исполнитель всегда запускается с автоматической проверкой, от настроек человека она не зависит."""
        return True

    @staticmethod
    def trusted(root: Path) -> bool:
        """Доверием служат регистрация проекта и включённая автономность.

        Их человек включает сам, а диспетчер проверяет перед каждым запуском.
        Отметка самого Claude Code лежит в профиле, который выбирает команда
        запуска, и Taskmark её не видит.
        """
        return True

    @staticmethod
    def label(model: str | None, effort: str | None) -> str:
        return f"Claude Code ({model})" if model else ""

    def _address(self, session: str) -> Address:
        try:
            folder = self.agent.root / str(UUID(session))
        except ValueError as exc:
            raise Rejected("Неверный ID сессии Claude Code.") from exc
        cwd = read_json(folder / "session.json").get("cwd")
        if not cwd:
            raise Rejected("Сессия Claude Code не найдена.")
        return Address(self.harness, self.agent.connection, str(UUID(session)), Path(cwd))

    def start_session(self, cwd: Path) -> str:
        problem = self.agent.check(cwd)
        if problem:
            raise LaunchFailed(problem)
        address = self.agent.open(cwd)
        write_json(self.agent.root / address.session / "session.json", {"cwd": str(cwd)})
        return address.session

    def attach(self, session: str, cwd: Path) -> None:
        """Взять на учёт чат, из которого пришла команда.

        До этого его хуки молчали, поэтому идущий ход записывается здесь.
        """
        try:
            address = self.agent.open(cwd, session)
        except ValueError as exc:
            raise Rejected("Неверный ID чата Claude Code.") from exc
        folder = self.agent.root / address.session
        try:
            with locked(folder / "lock"):
                record = read_json(folder / "session.json")
                write_json(folder / "session.json", {"cwd": str(cwd), **record, "lead": True})
                if self.agent._chat(folder) or self.agent.snapshot(address).state == "working":
                    return
                turn, now = str(uuid4()), time.time()
                (folder / "chat/turns").mkdir(exist_ok=True)
                write_json(folder / "chat/turns" / f"{turn}.json", {"started": now})
                write_json(folder / "chat/state.json", {"open": True, "busy": True, "opened": now, "turn": turn})
        except TimeoutError as exc:
            raise Unavailable("Чат Claude Code занят. Повторите команду.") from exc

    @staticmethod
    def _withdraw(folder: Path) -> None:
        """Забрать у закрытого чата непоказанные события: их покажут входящие."""
        waiting = [path for name in ("inbox", "taken") for path in (folder / "chat" / name).glob("*.json")
                   if not (folder / "chat/shown" / path.name).exists()]
        for path in waiting:
            path.unlink(missing_ok=True)

    def withdraw(self, session: str, events: list[dict]) -> None:
        """Забрать непоказанные события поручений, которые ведёт уже другой чат."""
        address = self._address(session)
        inbox = self.agent.root / address.session / "chat/inbox"
        for event in events:
            (inbox / f"{event_id(address.session, event)}.json").unlink(missing_ok=True)

    def read(self, session: str, *, turns: bool = True) -> ClaudeSnapshot:
        address = self._address(session)
        folder = self.agent.root / address.session
        lead = bool(read_json(folder / "session.json").get("lead"))
        if lead:
            try:
                with locked(folder / "lock", 1):
                    if not self.agent._chat(folder):
                        self._withdraw(folder)
            except (OSError, TimeoutError):
                pass  # Чат как раз открывается или пишет. Следующий опрос повторит сверку.
        base = self.agent.snapshot(address)
        found = []
        for mid, state in base.messages.items():
            attempts = sorted((folder / "messages" / mid).glob("[0-9]*"))
            try:
                moment = (attempts[0] / "launch.json").stat().st_mtime
            except (IndexError, OSError):
                continue  # Запуска ещё не было.
            cause = state.detail
            choice = f"Claude Code не принял выбор. Его ответ: {cause}" if state.reason == "choice" else ""
            if state.stage == "not_started" and not choice:
                cause = f"Claude Code не запустился. {cause}".strip()
            elif state.denied:
                cause = f"Отказано в разрешении: {', '.join(state.denied)}."
            unsent = ""
            if state.stage == "not_started" and state.reason in {"network", "choice", "limit"}:
                saved = read_json(folder / "messages" / mid / "message.json")
                unsent = saved["text"].removesuffix(RULES_SUFFIX)
            found.append((moment, (state.model, state.requested, None), ClaudeTurn(
                unsent=unsent,
                id=mid, state="running" if state.stage in RUNNING else _TURN_STATES[state.stage],
                limit=state.reason == "limit", network=state.reason == "network", cause=cause, declined=bool(state.denied),
                choice=choice, begun=bool(state.model or state.stage == "done"),
                answered=bool(state.answer), answer=state.answer, resets_at=state.resets_at,
                refused=(state.detail or "Правка файлов не отключена.") if state.reason == "read_only" else "",
                added=self.agent.added(address, mid))))
        chat = self.agent._chat(folder)
        for path in (folder / "chat/turns").glob("*.json"):
            item = read_json(path)
            state = item.get("state") or ("running" if chat.get("busy") and chat.get("turn") == path.stem
                                          else "interrupted")
            answer = item.get("answer") or ""
            found.append((item.get("started", 0), (item.get("model"), None, item.get("effort") or None), ClaudeTurn(
                id=path.stem, state=state, answered=bool(answer), answer=answer)))
        found.sort(key=lambda item: item[0])
        model = requested = effort = None
        named = next((index for index in reversed(range(len(found))) if found[index][1][0]), None)
        if named is not None:
            moment, (model, requested, effort), turn = found[named]
            if turn.id in base.messages:  # Уровень фонового хода называет только журнал переписки.
                answer = self._journals.last(address.session, folder)
                if answer and answer.at >= moment:
                    effort = answer.effort
                elif answer and turn.state == "running":
                    found[named] = moment, found[named][1], replace(turn, named=False)
        return ClaudeSnapshot(state=base.state, messages=base.messages, chat_open=bool(chat),
                              loaded=not lead or bool(chat) or base.active or address.session in self._awake,
                              session=address.session, cwd=address.cwd.resolve(),
                              turns=tuple(turn for _, _, turn in found) if turns else (),
                              status=base.state, model=(model, effort), requested=requested)

    def activity(self, session: str, snapshot: ClaudeSnapshot) -> Activity:
        """Ход открытого чата виден только по началу: остальное показывает само окно."""
        address, mid = self._address(session), snapshot.latest.id
        if not mid:
            return Activity()
        started = read_json(self.agent.root / address.session / "chat/turns" / f"{mid}.json").get("started")
        return self.agent.activity(address, mid) or Activity(started=started)

    def load(self, session: str) -> None:
        """Переписку поднимает сам запуск хода. Закрытому чату он здесь разрешается."""
        self._awake.add(self._address(session).session)

    def load_unchanged(self, session: str, before: ClaudeSnapshot) -> None:
        current = self.read(session)
        if current.state != "idle" or current.latest.id != before.latest.id:
            raise Rejected("Переписка Claude Code изменилась. Сверьте историю сессии.")

    def model(self, session: str, snapshot: ClaudeSnapshot | None = None) -> tuple[str | None, str | None]:
        return snapshot.model if snapshot else (None, None)

    def usage(self, session: str) -> list[TurnUsage] | None:
        """Законченные ходы сессии с расходом. None: файлов сессии нет."""
        return claude_usage.turns(self.agent, self._journals, self._address(session).session)

    def usage_mark(self, session: str) -> str:
        """Меняется, когда в сессии появились новые сведения о расходе."""
        folder = self.agent.root / str(UUID(session))
        files = [*folder.glob("messages/*/[0-9]*/*.json*"), *folder.glob("chat/turns/*.json")]
        return f"{len(files)}:{sum(path.stat().st_size for path in files)}" if files else ""

    def check_choice(self, session: str, choice: Choice) -> None:
        """Списка моделей и уровней у среды нет. Отказ она называет в начале самого хода."""

    def _send(self, session: str, text: str, choice: Choice) -> str:
        text += RULES_SUFFIX
        address = self._address(session)
        return self._deliver(address, self._message(message_id(address.session, text), text, choice))

    @staticmethod
    def _message(mid: str, text: str, choice: Choice, **fields) -> Message:
        """Уровень продолженная сессия забывает, поэтому выбор идёт с каждым ходом."""
        return Message(mid, text, model=choice[0] or "", effort=choice[1] or "", **fields)

    def _deliver(self, address: Address, message: Message) -> str:
        sent = self.agent.send(address, message)
        self._awake.discard(address.session)
        if sent.outcome == "accepted":
            return message.id
        if sent.reason == "busy":
            raise SessionBusy("Исполнитель Claude Code сейчас занят.")
        if sent.outcome == "unknown":
            raise Unavailable(sent.detail)
        raise Rejected(sent.detail)

    def send(self, session: str, text: str, *, permissions: dict | None = None,
             folders: Iterable[Path] = (), choice: Choice = (None, None)) -> str:
        return self._send(session, text, choice)

    def retry(self, session: str, turn_id: str, *, choice: Choice = (None, None)) -> str:
        """Повторить запуск, который сорвался из-за сети или недоступной модели."""
        address = self._address(session)
        state = self.agent.snapshot(address).messages[turn_id]
        if state.stage == "not_started":
            # Сообщение до Claude Code не дошло, отправляем его же.
            saved = read_json(self.agent.root / address.session / "messages" / turn_id / "message.json")
            return self._deliver(address, self._message(turn_id, saved["text"], choice, origin=saved["origin"]))
        # Сообщение уже в переписке, повторное с тем же ID среда пропустила бы.
        failure, reason = (("отказа среды", "выбранная модель была недоступна") if state.reason == "choice"
                           else ("сбоя сети", "не было связи"))
        return self._send(session, f"Taskmark, продолжение после {failure} ({turn_id}).\n\n"
                                   f"Предыдущее сообщение в этой сессии осталось без ответа: {reason}. Выполни его.", choice)

    def send_event(self, session: str, payload: dict) -> str:
        """Открытый чат покажет событие сам, закрытый продолжится фоновым ходом."""
        address = self._address(session)
        return self._deliver(address, Message(event_id(address.session, payload), (
            "Событие Taskmark для ведущего чата. Это уведомление, а не слова пользователя.\n"
            + json.dumps(payload, ensure_ascii=False)), origin="system"))

    def send_message(self, session: str, message: dict, turn_id: str | None = None,
                     folders: Iterable[Path] = (), choice: Choice = (None, None)) -> str:
        if turn_id:
            address, text = self._address(session), added_input(message)
            if not self.agent.add(address, turn_id, Message(message_id(address.session, text), text)):
                raise NotSent("Сообщение будет передано после текущего хода.")
            return turn_id
        return self._send(session, message_input(message), choice)

    def identity(self) -> str:
        """Смена установки или команды запуска означает, что возможности пора проверить заново."""
        signature = self.agent.signature()
        if signature is None:
            raise NotSent("Не найдена команда запуска Claude Code.")
        return signature

    def confirm_read_only(self) -> None:
        """Rejected: правка файлов не отключается. Checking: проба ещё идёт."""
        outcome, detail = self.agent.probe_read_only()
        if outcome == "refused":
            raise Rejected(detail)
        if outcome == "checking":
            raise Checking
        if outcome != "confirmed":
            raise Unavailable(detail)

    def consultation_permissions(self, session: str, folders: Iterable[Path] = ()) -> dict:
        return {}  # Права задаёт каждый запуск, возвращать после ответа нечего.

    def start_consultation(self, session: str, message: dict, choice: Choice = (None, None)) -> str:
        address, text = self._address(session), consultation_input(message)
        return self._deliver(address, self._message(message_id(address.session, text), text, choice, read_only=True))

    def interrupt(self, session: str, turn_id: str) -> None:
        try:
            outcome = self.agent.stop(self._address(session), turn_id)
        except (TimeoutError, ValueError) as exc:
            raise Unavailable("Не удалось проверить остановку Claude Code.") from exc
        if outcome == "unknown":
            raise Unavailable("Claude Code не подтвердил остановку.")
        if outcome != "stopped":
            raise Rejected("Этот ход идёт в открытом чате или уже завершился.")

    def limit(self, turn: ClaudeTurn, now: float) -> tuple[float | None, str, str]:
        """Срок следующей попытки, её область и описание исчерпанного лимита.

        Срок мог пройти, пока доска была выключена: тогда попытка нужна сразу.
        """
        reset = turn.resets_at
        return (reset + LIMIT_MARGIN if reset else None, json.dumps(["claude", []]),
                dispatch_limits.description(reset))

    def check_limit(self, scope: str, now: float) -> tuple[bool, float | None, str | None]:
        """Остаток лимита без хода не узнать. Проверкой служит само продолжение.

        Если лимит ещё действует, новый ход вернёт новый срок.
        """
        return True, None, scope

    def idle_server(self, session: str, cwd: Path) -> int | None:
        return None  # Между ходами процессов нет, папку никто не держит.
