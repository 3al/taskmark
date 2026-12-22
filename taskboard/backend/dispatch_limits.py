"""Сверка лимита конкретного хода Codex. Одного наступления срока недостаточно."""

from datetime import datetime
import json

from backend import dispatch_codex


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


def check(client, key, required, now):
    """Вернуть доступность, срок и имена окон, которые нужно проверить повторно."""
    unknown = False, None, required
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
        return None, None
    reset = timestamp(error.get("resetsAt"), now)
    required = []
    if not reset:
        _, reset, required = check(client, key, required, now)
    return reset, json.dumps([key, required], ensure_ascii=False) if reset else None
