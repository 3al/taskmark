"""Граница между диспетчером и агентскими средами.

Диспетчер следит за судьбой своих сообщений. Процессы, потоки, службы и окна
остаются внутри адаптера, поэтому имя среды на поведение диспетчера не влияет.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path


class Unavailable(Exception):
    """Среда недоступна или исход отправки неизвестен."""


class NotSent(Unavailable):
    """Запрос точно не дошёл до среды, его можно повторить."""


class Rejected(Exception):
    """Среда отклонила конкретный запрос."""


class Busy(Rejected):
    """Сессию держит другое подключение."""


@dataclass(frozen=True)
class Address:
    harness: str
    connection: str  # Различает серверы и профили среды, секретов не содержит.
    session: str
    cwd: Path


@dataclass(frozen=True)
class Message:
    id: str  # Диспетчер записывает его до отправки и узнаёт по нему судьбу.
    text: str
    # "user" — слова человека, "system" — уведомление Taskmark. Среда вправе
    # не считать уведомление согласием человека, поэтому подменять их нельзя.
    origin: str = "user"
    model: str = ""
    effort: str = ""


@dataclass(frozen=True)
class Sent:
    """accepted · not_sent (можно повторить) · rejected · unknown (только сверка)."""
    outcome: str
    reason: str = ""
    detail: str = ""


@dataclass(frozen=True)
class MessageState:
    """accepted · running · done · failed · interrupted · not_started · unknown."""
    stage: str
    answer: str = ""
    reason: str = ""
    detail: str = ""
    resets_at: float | None = None
    denied: tuple[str, ...] = ()
    model: str = ""


@dataclass(frozen=True)
class Turn:
    """Ход сессии. Пустое состояние означает, что среда его не подтвердила."""
    id: str | None = None
    state: str = ""  # running · completed · failed · interrupted
    limit: bool = False
    cause: str = ""  # Объяснение ошибки словами среды.
    declined: bool = False  # В ходе отклонено действие.
    answered: bool = False  # Есть итоговый ответ, а не только промежуточные реплики.


@dataclass(frozen=True)
class Snapshot:
    state: str  # working · waiting · idle · unavailable · unknown
    messages: dict[str, MessageState] = field(default_factory=dict)
    session: str = ""
    cwd: Path | None = None
    loaded: bool = True  # False: перед отправкой сессию нужно загрузить.
    waiting: str = ""  # approval · input
    name: str = ""
    turns: tuple[Turn, ...] = ()

    @property
    def active(self) -> bool:
        return self.state in {"working", "waiting"}

    @property
    def latest(self) -> Turn:
        return self.turns[-1] if self.turns else Turn()
