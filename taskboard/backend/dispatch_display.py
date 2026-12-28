"""Общие для карточки и панели сведения о текущем ходе поручения."""

from datetime import datetime
from html.parser import HTMLParser
import re


class _VisibleText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = set()

    def handle_starttag(self, tag, attrs):
        if tag in {"style", "script", "template"}:
            self.hidden.add(tag)

    def handle_endtag(self, tag):
        self.hidden.discard(tag)

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def error_text(text):
    """Страница ошибки может быть вложена в сообщение среды."""
    if not text or not re.search(r"<(?:!doctype html|html|head|body|style|title|h1)\b", text, re.I):
        return text
    parser = _VisibleText()
    parser.feed(text)
    parser.close()
    return " ".join(" ".join(parser.parts).split()) or "Служба вернула страницу ошибки."


TURN_BOUNDARIES = ("work_started", "resumed", "returned", "executor_replaced",
                   "lead_reply", "reply", "telegram_reply", "ready")


def current_event(run, kind, started=None):
    for event in reversed(run["events"]):
        if event["kind"] in TURN_BOUNDARIES or event["id"] <= run.get("turn_boundary", 0):
            break
        if event["kind"] == kind and (kind != "blocked" or event.get("origin") == "executor"):
            if started and datetime.fromisoformat(event["occurred_at"]).timestamp() < started:
                return None
            return event
    return None


def show_failure(view, run):
    for field in ("detail", "reply_detail"):
        if view.get(field):
            view[field] = error_text(view[field])
    if view["state"] == "idle" and not view.get("waits") and not view.get("next_probe"):
        event = current_event(run, "blocked")
        if event:
            view["obstacle"] = error_text(event["text"])
