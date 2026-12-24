"""Долгие и молчащие ходы: что наблюдалось и когда об этом пора сказать.

Модуль только считает время. Ход он не прерывает и к среде не обращается.
"""

from __future__ import annotations

from collections.abc import Callable
import json
from math import log2

from backend.agents import Activity

SILENT_AFTER = 10 * 60
LONG_AFTER = 15 * 60
SAVE_EVERY = 10
EVENTS = ("turn_silent", "turn_long")
# Дольше этого без опроса — Taskmark или машина стояли, молчание не подтверждено.
UNOBSERVED = 2 * 60


def observe(before: dict | None, found: Activity, turn: str, now: float) -> dict:
    """Новое состояние хода. Моменты, которых среда не сообщила, замечает сам опрос."""
    if before is None:
        fresh = found.started is not None and now - found.started < UNOBSERVED
        return {"turn": turn, "started": found.started, "acted": found.acted or (found.started if fresh else None),
                "action": found.action, "pulse": found.pulse, "alive": now, "command": found.command,
                "text": found.text, "since": (found.since or now) if found.command else None,
                "programs": found.programs, "floor": 0, "mark": None, "told": {}, "checked": now}
    state = {**before, "started": found.started or before["started"], "action": found.action,
             "pulse": found.pulse, "text": found.text, "programs": found.programs, "checked": now}
    gap = now - before["checked"]
    if gap > UNOBSERVED:
        state["alive"] = min(now, before["alive"] + gap)
    acted = found.action != before["action"]
    if found.acted:
        state["acted"] = found.acted
    elif acted:
        state["acted"] = now
    if acted or found.pulse != before["pulse"] or found.programs:
        state["alive"] = now
        state["told"] = {key: value for key, value in state["told"].items() if key != "turn_silent"}
    if found.command != before["command"]:
        state.update(command=found.command, since=(found.since or now) if found.command else None, told={})
    elif found.since:
        state["since"] = found.since
    return state


def _reached(state: dict, now: float) -> tuple[str, int] | None:
    silent = now - max(state["alive"], state["floor"])
    waiting = now - max(state["since"], state["floor"]) if state["command"] else 0
    # Работа программ неизвестна: молчание во время команды ни о чём не говорит.
    if silent >= SILENT_AFTER and (state["programs"] is not None or not state["command"]):
        return "turn_silent", int(log2(silent / SILENT_AFTER))
    if waiting >= LONG_AFTER:
        return "turn_long", int(log2(waiting / LONG_AFTER))
    return None


def due(state: dict, now: float) -> bool:
    return _reached(state, now) is not None


def judge(state: dict, now: float, held: bool, undelivered: Callable[[], bool]) -> str | None:
    """Обновить пометку и вернуть вид события, если ведущему пора сообщить."""
    if held:
        state.update(floor=now, mark=None, told={})
        return None
    reached = _reached(state, now)
    previous, state["mark"] = state["mark"], reached[0] if reached else None
    if not reached:
        return None
    kind, level = reached
    if level <= state["told"].get(kind, -1):
        return None
    revived = previous == "turn_silent" and kind == "turn_long"
    state["told"] = {**state["told"], kind: level}
    # Ожившая команда — не ухудшение. Ведущий узнаёт о ней вместо прежнего сообщения, если его не видел.
    return None if revived and not undelivered() else kind


def _minutes(seconds: float) -> str:
    total = max(0, int(seconds // 60))
    hours, minutes = divmod(total, 60)
    return f"{hours} ч {minutes} мин" if hours else f"{minutes} мин"


def _ago(seconds: float) -> str:
    return "только что" if seconds < 60 else f"{_minutes(seconds)} назад"


def describe(state: dict, now: float) -> str:
    started = f"Ход идёт {_minutes(now - state['started'])}" if state["started"] else "Начало хода неизвестно"
    acted = (f"последнее действие {_ago(now - state['acted'])}" if state["acted"]
             else "время последнего действия неизвестно")
    subject = f": {state['text']}" if state["command"] else ""
    if state["mark"] == "turn_silent":
        return f"Нет признаков жизни {_minutes(now - max(state['alive'], state['floor']))}. {started}, {acted}{subject}."
    alive = ("Работают ли её программы, неизвестно." if state["programs"] is None
             else "Ход жив, её программы работают." if state["programs"] else
             f"Её программы работали {_ago(now - state['alive'])}.")
    return f"Долгая команда, {_minutes(now - max(state['since'], state['floor']))}{subject}. {alive} {started}, {acted}."


def view(run: dict) -> dict | None:
    """Сведения об идущем ходе для карточки, панели и команды dispatch status."""
    if run["state"] != "running" or not run["activity"]:
        return None
    state = json.loads(run["activity"])
    return {**{key: state[key] for key in ("started", "acted", "since", "alive", "programs", "checked")},
            "command": state["text"] if state["command"] else None,
            "mark": {"turn_silent": "silent", "turn_long": "long"}.get(state["mark"])}
