"""Исполнитель Claude Code в тех понятиях, в которых диспетчер ведёт поручение.

ID сообщения вычисляется из сессии и текста. Поэтому повтор той же отправки
узнаётся без отдельной записи, а ходом поручения служит само сообщение.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid5

from backend import dispatch_limits
from backend.agents import (Address, LaunchFailed, Message, NotSent, Rejected, SessionBusy, Snapshot, Turn,
                            Unavailable)
from backend.agents.agent_process import read_json, write_json
from backend.agents.claude import RUNNING, Claude

RULES_SUFFIX = (
    "\n\n"
    "Сверь маршрут через tasks/set_status.py --list и действуй по CLAUDE.md и актуальным навыкам. "
    "Не правь развёрнутые скрипты, навыки, команды, хуки и управляемые секции. "
    "При проблеме окружения остановись и сообщи ведущему."
)
_TURN_STATES = {"done": "completed", "failed": "failed", "interrupted": "interrupted",
                # Процесса уже нет, а приём не подтверждён: работа не идёт и не закончена.
                "unknown": "interrupted", "not_started": "failed"}


def message_input(message: dict) -> str:
    return (
        f"Свободное сообщение из карточки Taskmark (попытка {message['id']}).\n"
        "Ответь на него и продолжи поручение. "
        "Свободное сообщение само по себе не подтверждает сценарии, не закрывает открытый вопрос "
        "и не меняет согласованные границы поручения.\n\n"
        f"{message['text']}"
    )


def message_id(session: str, text: str) -> str:
    return str(uuid5(UUID(session), text))


@dataclass(frozen=True)
class ClaudeTurn(Turn):
    answer: str = ""
    resets_at: float | None = None


@dataclass(frozen=True)
class ClaudeSnapshot(Snapshot):
    status: str = ""
    model: tuple[str | None, str | None] = (None, None)

    def _turn(self, text: str) -> Turn | None:
        mid = message_id(self.session, text + RULES_SUFFIX)
        return next((turn for turn in self.turns if turn.id == mid), None)

    def input_turn(self, text: str) -> Turn | None:
        return self._turn(text)

    def message_turn(self, message: dict, expected: str | None) -> str | None:
        turn = self._turn(message_input(message))
        return turn.id if turn and expected in {None, "", turn.id} else None

    @staticmethod
    def message_output(turn: ClaudeTurn, message: dict, messages: list[dict]) -> list[tuple]:
        return [("message_answer", turn.id, turn.answer)] if turn.state == "completed" and turn.answer else []


class ClaudeExecutor:
    harness = "claude"
    consultations = False

    def __init__(self, agent: Claude | None = None):
        self.agent = agent or Claude()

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

    def read(self, session: str, *, turns: bool = True) -> ClaudeSnapshot:
        address = self._address(session)
        folder = self.agent.root / address.session
        base = self.agent.snapshot(address)
        found, model = [], None
        for mid, state in base.messages.items():
            attempts = sorted((folder / "messages" / mid).glob("[0-9]*"))
            try:
                moment = (attempts[0] / "launch.json").stat().st_mtime
            except (IndexError, OSError):
                continue  # Запуска ещё не было.
            cause = state.detail
            if state.stage == "not_started":
                cause = f"Claude Code не запустился. {cause}".strip()
            elif state.denied:
                cause = f"Отказано в разрешении: {', '.join(state.denied)}."
            found.append((moment, state.model, ClaudeTurn(
                id=mid, state="running" if state.stage in RUNNING else _TURN_STATES[state.stage],
                limit=state.reason == "limit", cause=cause, declined=bool(state.denied),
                answered=bool(state.answer), answer=state.answer, resets_at=state.resets_at)))
        chat = self.agent._chat(folder)
        for path in (folder / "chat/turns").glob("*.json"):
            item = read_json(path)
            state = item.get("state") or ("running" if chat.get("busy") and chat.get("turn") == path.stem
                                          else "interrupted")
            answer = item.get("answer") or ""
            found.append((item.get("started", 0), item.get("model"), ClaudeTurn(
                id=path.stem, state=state, answered=bool(answer), answer=answer)))
        found.sort(key=lambda item: item[0])
        for _, name, _ in found:
            model = name or model
        return ClaudeSnapshot(state=base.state, session=address.session, cwd=address.cwd.resolve(),
                              turns=tuple(turn for _, _, turn in found) if turns else (),
                              status=base.state, model=(model, None))

    def load(self, session: str) -> None:
        """Переписку поднимает сам запуск хода, заранее загружать нечего."""
        self._address(session)

    def load_unchanged(self, session: str, before: ClaudeSnapshot) -> None:
        current = self.read(session)
        if current.state != "idle" or current.latest.id != before.latest.id:
            raise Rejected("Переписка Claude Code изменилась. Сверьте историю сессии.")

    def model(self, session: str, snapshot: ClaudeSnapshot | None = None) -> tuple[str | None, str | None]:
        return snapshot.model if snapshot else (None, None)

    def _send(self, session: str, text: str) -> str:
        text += RULES_SUFFIX
        address = self._address(session)
        mid = message_id(address.session, text)
        sent = self.agent.send(address, Message(mid, text))
        if sent.outcome == "accepted":
            return mid
        if sent.reason == "busy":
            raise SessionBusy("Исполнитель Claude Code сейчас занят.")
        if sent.outcome == "unknown":
            raise Unavailable(sent.detail)
        raise Rejected(sent.detail)

    def send(self, session: str, text: str, *, permissions: dict | None = None) -> str:
        return self._send(session, text)

    def send_message(self, session: str, message: dict, turn_id: str | None = None) -> str:
        if turn_id:
            raise NotSent("Сообщение будет передано после текущего хода.")
        return self._send(session, message_input(message))

    def consultation_permissions(self, session: str) -> dict:
        raise Rejected("Консультация по сданной работе в Claude Code пока недоступна.")

    def start_consultation(self, session: str, message: dict) -> str:
        raise Rejected("Консультация по сданной работе в Claude Code пока недоступна.")

    def interrupt(self, session: str, turn_id: str) -> None:
        try:
            outcome = self.agent.stop(self._address(session), turn_id)
        except (TimeoutError, ValueError) as exc:
            raise Unavailable("Не удалось проверить остановку Claude Code.") from exc
        if outcome == "unknown":
            raise Unavailable("Claude Code не подтвердил остановку.")
        if outcome != "stopped":
            raise Rejected("Этот ход идёт в открытом чате или уже завершился.")

    def limit(self, turn: ClaudeTurn, now: float) -> tuple[float | None, str | None, str]:
        """Срок только показывается: автоматического продолжения пока нет."""
        return None, None, dispatch_limits.description(turn.resets_at)

    def check_limit(self, scope: str, now: float) -> tuple[bool, float | None, str | None]:
        return False, None, None

    def idle_server(self, session: str, cwd: Path) -> int | None:
        return None  # Между ходами процессов нет, папку никто не держит.
