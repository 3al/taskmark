"""Сбой сети при запуске исполнителя: когда повторять, что показывать и когда звать ведущего."""

from datetime import datetime
import re

# Паузы между попытками в секундах, последняя повторяется, пока связь не появится.
DELAYS = (60, 120, 300, 600, 900)
# Сеть не появилась за это время: ведущий узнаёт причину, попытки продолжаются.
TELL_AFTER = 30 * 60

_FAILURE = re.compile(
    r"tunnel connection failed: 5\d\d|bad gateway|service unavailable|gateway time-?out"
    r"|connection ?(?:error|refused|reset|aborted|closed|timed ?out)"
    r"|(?:unable|failed|could not|couldn't) (?:to )?connect|timed out|timeout"
    r"|getaddrinfo|name or service not known|name resolution|could not resolve|nodename nor servname"
    r"|network is (?:unreachable|down)|no route to host|fetch failed|socket hang up"
    r"|\bE(?:CONNREFUSED|CONNRESET|CONNABORTED|TIMEDOUT|NOTFOUND|HOSTUNREACH|NETUNREACH|NETDOWN|AI_AGAIN)\b"
    r"|winerror (?:100(?:50|51|53|54|60|61|64|65)|1100[1-4])\b", re.IGNORECASE)
# Вход и сертификат повтор не исправит, даже если рядом сказано о соединении.
_REFUSED = re.compile(r"\b40[137]\b|certificate", re.IGNORECASE)
_WAITS = re.compile(r"Следующая попытка в \d\d:\d\d\.$")


def failed(text: str) -> bool:
    """Сбой сети, который может пройти сам. Незнакомую причину сетью не считаем."""
    return bool(_FAILURE.search(text)) and not _REFUSED.search(text)


def after_failure(previous: dict | None, turn: str, now: float) -> dict:
    """Что помнить о сбое. previous — запись прошлой попытки того же запуска."""
    if not previous or previous["turn"] != turn:
        return {"turn": turn, "step": 0, "since": now, "told": False}
    return {**previous, "step": previous["step"] + 1}


def pause(state: dict) -> int:
    return DELAYS[min(state["step"], len(DELAYS) - 1)]


def description(cause: str, moment: float) -> str:
    cause = cause.strip()
    cause += "" if cause.endswith((".", "!", "?")) else "."
    return f"{cause} Следующая попытка в {datetime.fromtimestamp(moment).strftime('%H:%M')}."


def waits(run) -> bool:
    """Поручение ждёт следующей попытки запуска."""
    return bool(run["state"] == "idle" and run["next_probe"] and not run["recovery_event"]
                and _WAITS.search(run["detail"] or ""))
