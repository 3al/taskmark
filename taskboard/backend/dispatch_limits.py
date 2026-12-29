"""Лимит среды: что делать, пока он исчерпан, как об этом сказать и как его сверить.

Для Codex одного наступления срока недостаточно, поэтому доступность проверяют отдельно.
"""

from datetime import datetime
import json
import re
from typing import NamedTuple

from backend import dispatch_codex, dispatch_network

# Срок неизвестен: с таким промежутком пробуем продолжить одну остановленную задачу.
PROBE_EVERY = 30 * 60
# Отказ по лимиту приходит за секунды. Пока проба не прожила столько, остальные ждут.
PROBE_TIME = 60


class Wait(NamedTuple):
    until: float
    known: bool


def decide(reset, now, current=None) -> Wait:
    """Что делать с работой среды, исчерпавшей лимит. Пока ответ один: ждать.

    Другой выбор, например передать задачу другой среде, добавляется здесь.
    current — уже известное ожидание этой среды.
    """
    if current and current["until"] > now and (not reset or reset <= now):
        return Wait(current["until"], bool(current["known"]))
    return Wait(reset, True) if reset else Wait(now + PROBE_EVERY, False)


def hold_text(what: str, agent: str, hold: dict) -> str:
    """Почему работа не начинается: what — «Работа начнётся» или «Доработка начнётся»."""
    if hold["probing"]:
        return f"Проверяем, восстановлен ли лимит {agent}."
    when = datetime.fromtimestamp(hold["until"]).strftime("%d.%m.%Y %H:%M")
    return f"{what} после восстановления лимита {agent}, " + (
        f"ожидается {when}." if hold["known"] else f"следующая проба {when}.")


_HELD = re.compile(r"(?:Работа|Доработка) (?:начнётся|продолжится) после восстановления лимита |"
                   r"Проверяем, восстановлен ли лимит ")
_AFTER = re.compile(r"(?:Продолжится|Работа начнётся) после (TASK-\d{3,})\.")


def waits(run) -> dict | None:
    """Чего ждёт поручение без хода: лимита своей среды, сети или задачи, занявшей проект."""
    detail = run["detail"] or ""
    if run["state"] in {"queued", "suspended", "returning"} and _HELD.match(detail):
        return {"kind": "limit"}
    after = _AFTER.fullmatch(detail)
    if after and (run["state"] == "suspended" or run["state"] == "idle" and run["recovery_event"]):
        return {"kind": "place", "task_id": after[1]}
    return {"kind": "network"} if dispatch_network.waits(run) else None


def cause(error: dict) -> str:
    for key in ("message", "additionalDetails", "codexErrorInfo"):
        value = error.get(key)
        if isinstance(value, str) and value.strip() and value != "usageLimitExceeded":
            return " ".join(value.split())[:1000]
    return ""


def timestamp(value, now):
    if type(value) not in (int, float) or not now < value < 253402300800:
        return None
    try:
        datetime.fromtimestamp(value)
    except (OverflowError, OSError, ValueError):
        return None
    return value


def description(reset, *, repeated=False):
    when = datetime.fromtimestamp(reset).strftime("%d.%m.%Y %H:%M:%S") if reset else None
    prefix = "Лимит ещё не восстановлен. " if repeated else "Лимит исчерпан. "
    return prefix + (f"Ожидаемое восстановление — {when}." if when else "Срок неизвестен.")


def known_until(run):
    """Время восстановления, если следующая попытка назначена на известный срок."""
    return None if "Срок неизвестен" in (run["detail"] or "") else run["next_probe"]


def check(client, key, required, now):
    """Вернуть доступность, срок и имена окон, которые нужно проверить повторно.

    None вместо доступности: по ответу Codex её не определить.
    """
    unknown = None, None, required
    try:
        data = client.rate_limits()
    except (dispatch_codex.Rejected, dispatch_codex.Unavailable):
        return unknown
    if not isinstance(data, dict):
        return unknown
    by_id = data.get("rateLimitsByLimitId")
    if by_id and not isinstance(by_id, dict):
        return unknown
    snapshot = by_id.get(key) if by_id else data.get("rateLimits")
    if not isinstance(snapshot, dict) or (snapshot.get("limitId") or (key if by_id else "codex")) != key:
        return unknown
    windows = {name: snapshot[name] for name in ("primary", "secondary") if snapshot.get(name) is not None}
    if not windows or not set(required).issubset(windows):
        return unknown
    exhausted = []
    for name, window in windows.items():
        percent = window.get("usedPercent") if isinstance(window, dict) else None
        if type(percent) not in (int, float) or not 0 <= percent <= 100:
            return unknown
        if percent >= 100:
            exhausted.append(name)
    if not exhausted:
        return True, None, required
    resets = [timestamp(windows[name].get("resetsAt"), now) for name in exhausted]
    return False, max(resets) if all(resets) else None, exhausted


def initial(client, error, now):
    key = error.get("limitId") or "codex"
    if not isinstance(key, str):
        return None, json.dumps(["codex", []])
    reset = timestamp(error.get("resetsAt"), now)
    required = []
    if not reset:
        _, reset, required = check(client, key, required, now)
    return reset, json.dumps([key, required], ensure_ascii=False)
