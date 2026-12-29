"""Граница между диспетчером и агентскими средами.

Диспетчер следит за судьбой своих сообщений. Процессы, потоки, службы и окна
остаются внутри адаптера, поэтому имя среды на поведение диспетчера не влияет.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
from typing import Optional


HARNESS_NAMES = {"codex": "Codex", "claude": "Claude Code", "opencode": "OpenCode"}
# Признаки чужого чата. Исполнитель, запущенный из него, не должен их унаследовать.
FOREIGN_CHAT = {
    "CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_CHILD_SESSION",
    "CLAUDE_CODE_CHILD_NOTES_DIR", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_EXECPATH",
    "CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_MESSAGING_TOKEN", "CLAUDE_CODE_SESSION_ATTENDED",
    "CODEX_SESSION_ID", "CODEX_THREAD_ID", "OPENCODE_SESSION_ID", "TASKMARK_EXECUTOR",
}


def own_environment() -> dict[str, str]:
    """Окружение для запуска среды. Настройки профиля и подключения сохраняются."""
    return {key: value for key, value in os.environ.items() if key.upper() not in FOREIGN_CHAT}


Choice = tuple[Optional[str], Optional[str]]  # Модель и уровень рассуждений. None: как настроено в среде.


class Unavailable(Exception):
    """Среда недоступна или исход отправки неизвестен."""


class NotSent(Unavailable):
    """Запрос точно не дошёл до среды, его можно повторить."""


class SessionBusy(NotSent):
    """Сессия занята своим ходом. Запрос ждёт его окончания в очереди."""


class LaunchFailed(Unavailable):
    """Команда запуска среды не сработала. Текст показывают человеку."""


class Checking(Unavailable):
    """Проверка среды ещё идёт, итог будет позже."""


class Rejected(Exception):
    """Среда отклонила конкретный запрос."""


class ChoiceRefused(Rejected):
    """Среда не приняла выбранную модель или уровень. Текст показывают человеку."""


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
    read_only: bool = False  # Ответ без права менять файлы.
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
    requested: str = ""  # Во что среда развернула выбранную модель.


@dataclass(frozen=True)
class Turn:
    """Ход сессии. Пустое состояние означает, что среда его не подтвердила."""
    id: str | None = None
    state: str = ""  # running · completed · failed · interrupted
    limit: bool = False
    network: bool = False  # Сбой сети до начала работы: запуск можно повторить.
    cause: str = ""  # Объяснение ошибки словами среды.
    declined: bool = False  # В ходе отклонено действие.
    answered: bool = False  # Есть итоговый ответ, а не только промежуточные реплики.
    refused: str = ""  # Почему остановлен ход только для чтения: среда не отключила правку.
    choice: str = ""  # Почему среда не приняла выбранную модель или уровень. Работа не начиналась.
    begun: bool = True  # Исполнитель уже ответил или действовал.
    named: bool = True  # Модель и уровень в снимке — уже этого хода, а не прошлого.
    complete: bool = True  # Среда отдала ход целиком: чего в нём нет, того и не было.
    unsent: str = ""  # Исходное сообщение, если запуск сорвался до передачи в сессию.


@dataclass(frozen=True)
class Activity:
    """Признаки жизни идущего хода. Чего среда не сообщает, то None."""
    started: float | None = None
    acted: float | None = None  # Время последнего действия исполнителя.
    action: str = ""  # Меняется с каждым действием: время знают не все среды.
    pulse: str = ""  # Меняется и от промежуточного вывода.
    command: str = ""  # ID команды, которой занят исполнитель.
    text: str = ""  # Её описание. Текст команды сюда не попадает.
    since: float | None = None
    programs: bool | None = None  # Работали ли программы хода с прошлого опроса.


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
    requested: str | None = None  # Во что среда развернула выбранную модель.

    @property
    def active(self) -> bool:
        return self.state in {"working", "waiting"}

    def message_returned(self, message: dict) -> bool:
        """Сообщение точно не попало в идущий ход, хотя он ещё не закончен."""
        return False

    @property
    def latest(self) -> Turn:
        return self.turns[-1] if self.turns else Turn()


def consultation_input(message: dict) -> str:
    """Вопрос о сданной работе. По этому тексту сверяется доставка, менять его нельзя."""
    lead = ("Это сообщение ведущего, а не решение пользователя. " if message.get("source") == "lead" else "")
    return (
        f"Консультация по проверке Taskmark (попытка {message['id']}).\n"
        f"{lead}Объясни результат работы или подскажи проверяющему шаги проверки. "
        "Ход предназначен только для чтения. Сохрани текущий этап и готовность результата.\n\n"
        f"{message['text']}"
    )


def message_origin(message: dict) -> str:
    """Кто написал исполнителю. Подпись доски неизменна: по тексту сверяется доставка."""
    if message.get("source") == "lead":
        return (f"Дополнение ведущего к поручению Taskmark (попытка {message['id']}).\n"
                "Это сообщение ведущего, а не решение пользователя. Учти его в работе. ")
    return f"Свободное сообщение из карточки Taskmark (попытка {message['id']}).\n"
