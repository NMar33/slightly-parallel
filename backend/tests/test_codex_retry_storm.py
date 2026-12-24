"""Waiting messages of a Codex chat that cannot be reached cost little.

It used to be that every waiting message looked for the chat's tab by itself,
and the wait between tries stopped growing at 30 seconds: one chat out of reach
took 5,692 tries in nine hours.

The rounds are those of ``server._message_loop`` with its own step, on a
clock the test moves. Codex's socket is missing, the messages are sent through
the route, and the two reads that cost a tmux run are replaced by counters:
the search for the chat's tab and the list of all terminals.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from backend import msgdeliver, msgledger, server, tablink, termlib

THREAD = "0c0de000-0000-4000-8000-0000c0de0001"
AGENT = "codex-c0de0001"
MESSAGES = 5


class Chat:
    """An unreachable Codex chat with five waiting messages, and what its rounds cost."""

    def __init__(self, root: Path, monkeypatch, *, tab: str) -> None:
        self.root, self.now = root, 1000.0
        self.lookups: list[float] = []      # when the chat's tab was looked for
        self.listings: list[float] = []     # when all terminals were listed
        self.monkeypatch = monkeypatch
        folder = root / "projects" / "alpha" / "chats" / AGENT
        folder.mkdir(parents=True)
        (folder / "meta.json").write_text(json.dumps(
            {"agent_id": AGENT, "tool": "codex", "session_ref": THREAD, "project": "alpha"}), encoding="utf-8")
        monkeypatch.setenv("CODEX_HOME", str(root.parent / "no-codex"))
        monkeypatch.setattr(msgdeliver, "_backoff", {})
        monkeypatch.setattr(tablink, "proved_codex_tab", lambda *_a, **_k: self.lookups.append(self.now) or tab)
        monkeypatch.setattr(termlib, "listing", lambda *_a, **_k: self.listings.append(self.now) or [])
        self.app = server.create_app(data_root=root, watch=False, run_monitor=False)
        with TestClient(self.app) as client:
            for n in range(MESSAGES):
                sent = client.post("/api/messages", json={"to": AGENT, "text": f"message {n}"})
                assert sent.status_code == 201 and not sent.json()["message"]["delivered_via"], sent.text
        self.lookups.clear()
        self.listings.clear()

    def run(self, rounds: int) -> None:
        """The server's own message loop for this many rounds, no real waiting."""
        class Finished(Exception):
            pass

        left = rounds

        async def step(delay: float) -> None:
            nonlocal left
            if not left:
                raise Finished
            left -= 1
            self.now += delay

        with self.monkeypatch.context() as patch:
            # Only delivery's clock moves: locks and the event loop keep the real one.
            patch.setattr(msgdeliver, "time", SimpleNamespace(**{**vars(time), "monotonic": lambda: self.now}))
            patch.setattr(server, "asyncio", SimpleNamespace(
                sleep=step, to_thread=asyncio.to_thread, CancelledError=asyncio.CancelledError))
            with pytest.raises(Finished):
                asyncio.run(server._message_loop(self.app))

    def waiting(self) -> list[str]:
        return [row["wait_reason"] for row in msgledger.waiting(self.root)]


@pytest.mark.parametrize("tab,reason", [("", "codex_offline"), ("t00000001", "draft")], ids=["no-tab", "draft-in-its-tab"])
def test_a_round_looks_for_an_unreachable_chats_tab_once_however_many_messages_wait(
    tmp_path: Path, monkeypatch, tab: str, reason: str,
) -> None:
    """Four rounds, before any wait begins: at most four tab lookups and four terminal lists."""
    chat = Chat(tmp_path / "data", monkeypatch, tab=tab)
    monkeypatch.setattr(msgdeliver, "_try_in_pane", lambda *_a, **_k: (False, msgdeliver.WHY_INPUT))
    rounds = msgdeliver.BACKOFF_AFTER - 1
    chat.run(rounds)
    assert chat.waiting() == [reason] * MESSAGES, "the messages must still wait, with their reason"
    assert chat.lookups, "no round looked for the chat's tab"
    assert len(chat.lookups) <= rounds and len(chat.listings) <= rounds, (
        f"{rounds} rounds with {MESSAGES} waiting messages for one unreachable Codex chat: "
        f"{len(chat.lookups)} tab lookups and {len(chat.listings)} terminal lists (at most {rounds} of each)")


def test_the_wait_between_tries_of_an_unreachable_chat_keeps_growing(tmp_path: Path, monkeypatch) -> None:
    """Fifteen minutes of rounds: the last wait is longer than the first one the back-off made."""
    chat = Chat(tmp_path / "data", monkeypatch, tab="")
    chat.run(int(15 * 60 / server.MESSAGE_TICK_SECONDS))
    assert chat.waiting() == ["codex_offline"] * MESSAGES
    tried = sorted(set(chat.lookups))
    waits = [later - earlier for earlier, later in zip(tried, tried[1:])]
    held = [wait for wait in waits if wait > server.MESSAGE_TICK_SECONDS]
    assert held, f"the chat was tried at every round: {len(tried)} rounds"
    assert waits == sorted(waits), f"a wait became shorter with nothing changed: {waits}"
    assert held[-1] > held[0], (
        f"{len(tried)} rounds tried an unreachable Codex chat in 15 minutes and the wait between them "
        f"stopped growing: {waits} seconds")


def _tries(chat: Chat) -> list[float]:
    return sorted(set(chat.lookups))


def test_the_waits_of_a_chat_out_of_reach_double_up_to_five_minutes(tmp_path: Path, monkeypatch) -> None:
    chat = Chat(tmp_path / "data", monkeypatch, tab="")
    chat.run(int(30 * 60 / server.MESSAGE_TICK_SECONDS))
    tried = _tries(chat)
    assert [later - earlier for earlier, later in zip(tried, tried[1:])] == [30, 60, 120, 240, 300, 300, 300, 300]


@pytest.mark.parametrize("sign", ["its hook", "a tab"])
def test_a_chat_that_may_be_back_is_tried_at_the_next_round(tmp_path: Path, monkeypatch, sign: str) -> None:
    chat = Chat(tmp_path / "data", monkeypatch, tab="")
    chat.run(int(10 * 60 / server.MESSAGE_TICK_SECONDS))
    chat.lookups.clear()
    chat.run(1)
    assert chat.lookups == [], "the chat is still held"
    if sign == "its hook":
        meta = chat.root / "projects" / "alpha" / "chats" / AGENT / "meta.json"
        meta.write_text(json.dumps({**json.loads(meta.read_text(encoding="utf-8")), "last_active": "2026-12-24T10:00:00"}), encoding="utf-8")
    else:
        termlib.folder(chat.root).mkdir(parents=True, exist_ok=True)
        (termlib.folder(chat.root) / termlib.REGISTRY).write_text('{"sessions": []}', encoding="utf-8")
    chat.run(1)
    assert len(_tries(chat)) == 1


def test_a_message_on_its_way_is_still_asked_about_by_itself(tmp_path: Path, monkeypatch) -> None:
    """Codex took one message and has not confirmed it: the refusal of another is not its answer."""
    chat = Chat(tmp_path / "data", monkeypatch, tab="")
    rows = [dict(row) for row in msgledger.waiting(chat.root)]
    rows[2]["codex_thread"] = THREAD
    asked: list[str] = []

    def deliver(_root: Path, message: str) -> tuple[bool, str]:
        asked.append(message)
        return False, msgdeliver.codexdelivery.SOCKET_UNAVAILABLE

    monkeypatch.setattr(msgledger, "waiting", lambda _root: rows)
    monkeypatch.setattr(msgdeliver, "try_delivery", deliver)
    msgdeliver.retry_waiting(chat.root)
    assert asked == [rows[0]["id"], rows[2]["id"]]
