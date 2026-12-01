"""Карточка разрешения следует за состоянием диалога в Codex App Server."""
from __future__ import annotations

import importlib.util
import json
import os
import socket
import unittest
from unittest.mock import patch

from tests.test_attention_dismiss_live import _Live, CODEX_HOOK

MODULE = CODEX_HOOK.with_name("codex_approval.py")


def load_module():
    spec = importlib.util.spec_from_file_location("codex_approval", MODULE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Channel:
    """Внешний канал Codex с паузами и действиями между событиями."""

    def __init__(self, events):
        self.events = iter(events)
        self.sent = []

    def send(self, data):
        self.sent.append(data)

    def receive(self):
        for event in self.events:
            if isinstance(event, Exception):
                raise event
            if callable(event):
                event()
            else:
                return event
        raise EOFError


class ApprovalResolutionTest(_Live):
    HOOK = CODEX_HOOK
    SESSION = "сессия-1"
    ACTIVE = {"type": "active", "activeFlags": []}
    WAITING = {"type": "active", "activeFlags": ["waitingOnApproval"]}
    IDLE = {"type": "idle"}

    def status(self, status, session=SESSION):
        return {"method": "thread/status/changed", "params": {
            "threadId": session, "status": status}}

    def observe(self, events, initial=ACTIVE, during_read=()):
        channel = _Channel([
            {"id": 1, "result": {}}, *during_read,
            {"id": 2, "result": {"thread": {"id": self.SESSION, "status": initial}}},
            *events, self.status(self.IDLE),
        ])
        with patch.dict(os.environ, self.env(CODEX_SESSION_ID=self.SESSION), clear=True):
            load_module().observe(channel, self.root, self.SESSION, "ход-1")
        self.assertEqual(["initialize", "initialized", "thread/read"],
                         [msg["method"] for msg in channel.sent])

    def test_long_auto_review_never_warns(self):
        for decision in ("approved", "denied"):
            with self.subTest(decision=decision):
                self.observe([
                    {"method": "item/autoApprovalReview/started", "params": {"threadId": self.SESSION}},
                    *(socket.timeout() for _ in range(10)),
                    {"method": "item/autoApprovalReview/completed", "params": {
                        "threadId": self.SESSION, "review": {"status": decision}}},
                ])
                self.assertEqual([], self.board.sent_texts())

    def test_accept_dismisses_while_command_is_running(self):
        self.observe([
            self.status(self.WAITING), self.status(self.WAITING),
            lambda: self.assertShown("разрешения"),
            self.status(self.ACTIVE),
            lambda: self.assertGone("разрешения"),
        ])
        self.assertEqual(1, len(self.board.sent_texts()))

    def test_decline_dismisses_an_open_dialog_seen_in_snapshot(self):
        self.observe([lambda: self.assertShown("разрешения"), self.status(self.IDLE)],
                     initial=self.WAITING)
        self.assertGone("разрешения")

    def test_unrelated_completion_keeps_open_permission(self):
        self.observe([
            self.status(self.WAITING),
            {"method": "item/completed", "params": {"threadId": self.SESSION}},
            {"method": "serverRequest/resolved", "params": {
                "threadId": self.SESSION, "requestId": 11}},
            self.status(self.IDLE, session="сессия-2"),
            lambda: self.hook("PostToolUse", session_id=self.SESSION, tool_name="Bash",
                              tool_use_id="соседняя-команда"),
            lambda: self.hook("PostToolUse", session_id=self.SESSION, tool_name="request_user_input"),
            lambda: self.assertShown("разрешения"),
            self.status(self.ACTIVE),
        ])
        self.assertEqual(1, len(self.board.sent_texts()))
        self.assertGone("разрешения")

    def test_other_session_waiting_is_silent(self):
        self.observe([self.status(self.WAITING, session="сессия-2")])
        self.assertEqual([], self.board.sent_texts())

    def test_broadcast_received_during_initial_read_is_handled(self):
        self.observe([lambda: self.assertShown("разрешения")],
                     during_read=[self.status(self.WAITING)])
        self.assertGone("разрешения")


class WebSocketTest(unittest.TestCase):
    def test_frames_fragmentation_ping_and_utf8(self):
        module = load_module()
        client, server = socket.socketpair()
        self.addCleanup(client.close)
        self.addCleanup(server.close)
        channel = module.Channel(client)
        data = json.dumps({"текст": "я"}, ensure_ascii=False).encode("utf-8")
        server.sendall(bytes([1, 3]) + data[:3] + b"\x89\x01x" +
                       bytes([128, len(data)-3]) + data[3:])
        self.assertEqual({"текст": "я"}, channel.receive())
        header = server.recv(2)
        self.assertEqual(b"\x8a\x81", header)
        mask = server.recv(4)
        self.assertEqual(ord('x'), server.recv(1)[0] ^ mask[0])


if __name__ == "__main__":
    unittest.main()
