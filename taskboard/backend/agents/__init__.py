"""Граница между диспетчером и агентскими средами.

Диспетчер следит за судьбой своих сообщений. Процессы, потоки, службы и окна
остаются внутри адаптера, поэтому имя среды на поведение диспетчера не влияет.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path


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
class Snapshot:
    state: str  # working · idle
    messages: dict[str, MessageState] = field(default_factory=dict)
