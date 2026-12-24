"""A message to a chat out of reach: few tries, one word to its sender, and it goes in when the chat is back."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from backend import msgdeliver, msgledger, termlib
from backend.server import create_app

SENDER, OTHER, AWAY = "cc-aaaa0001", "cc-aaaa0002", "cc-bbbb0002"
START = datetime(2026, 12, 24, 10, 0)
HOUR = 3600


class World:
    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root, self.patch, self.at = root, monkeypatch, 0.0
        self.tries: list[tuple[float, str]] = []
        self.why = msgdeliver.WHY_NO_TERMINAL
        for agent in (SENDER, OTHER, AWAY):
            folder = root / "projects/alpha/chats" / agent
            folder.mkdir(parents=True)
            (folder / "meta.json").write_text(json.dumps({"agent_id": agent, "tool": "claude-code", "project": "alpha"}), encoding="utf-8")
        monkeypatch.setattr(msgdeliver, "_backoff", {})
        monkeypatch.setattr(msgdeliver, "time", SimpleNamespace(**{**vars(msgdeliver.time), "monotonic": lambda: self.at}))
        monkeypatch.setattr(msgdeliver, "drain_capture_spools", lambda _root: 0)
        monkeypatch.setattr(msgdeliver.stall, "refresh", lambda _root: {})
        monkeypatch.setattr(msgdeliver, "try_delivery", self._try)
        self.go_to(0)

    def _try(self, _root: Path, message: str) -> tuple[bool, str]:
        self.tries.append((self.at, message))
        return False, self.why

    def go_to(self, seconds: float) -> None:
        self.at = seconds
        self.patch.setenv("SP_NOW", (START + timedelta(seconds=seconds)).isoformat())

    def rounds(self, until: float, step: float = 30) -> None:
        while self.at < until:
            self.go_to(self.at + step)
            msgdeliver.retry_waiting(self.root)

    def send(self, sender: str = SENDER) -> str:
        return msgledger.add(self.root, project="alpha", from_agent=sender, to_agent=AWAY, text="look")["id"]

    def reasons(self) -> list[str]:
        return [row["wait_reason"] for row in msgledger.read_rows(self.root)]

    def told(self, sender: str = SENDER) -> list[str]:
        return msgledger.wait_notices(self.root, msgledger.claim_wait_notices(self.root, sender))

    def hook_ran(self) -> None:
        meta = self.root / "projects/alpha/chats" / AWAY / "meta.json"
        meta.write_text(json.dumps({**json.loads(meta.read_text(encoding="utf-8")), "seen": self.at}), encoding="utf-8")


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    return World(tmp_path, monkeypatch)


def test_nine_hours_out_of_reach_cost_few_tries_and_end_at_the_limit(world: World) -> None:
    for _ in range(5):
        world.send()
    world.rounds(4 * HOUR - 30)
    assert set(world.reasons()) == {"terminal"}
    world.rounds(4 * HOUR + 300)                # the next try comes five minutes later at most
    assert set(world.reasons()) == {msgledger.UNDELIVERED}
    spent = len(world.tries)
    assert spent <= 55
    world.rounds(9 * HOUR)
    assert len(world.tries) == spent


def test_each_sender_is_told_once_for_all_its_messages(world: World) -> None:
    mine, theirs = [world.send(), world.send()], world.send(OTHER)
    world.rounds(HOUR, 300)
    world.told()                                # the waiting notices of the first hour
    world.go_to(HOUR + 1900)
    world.told()
    world.rounds(4 * HOUR + 300, 300)
    said = world.told()
    assert len(said) == 1 and "not delivered in 4 h" in said[0] and f"{AWAY} (2: {', '.join(mine)})" in said[0]
    assert theirs not in said[0]
    assert len(world.told(OTHER)) == 1
    msgledger.reconcile(world.root)
    world.rounds(8 * HOUR, 300)
    assert world.told() == world.told(OTHER) == []


@pytest.mark.parametrize("sign", ["its hook", "a tab"])
def test_a_chat_that_is_back_gets_its_messages_at_the_next_round(world: World, sign: str) -> None:
    message = world.send()
    world.rounds(5 * HOUR, 300)
    world.tries.clear()
    world.rounds(6 * HOUR, 300)
    assert world.tries == []
    if sign == "its hook":
        world.hook_ran()
    else:
        termlib.folder(world.root).mkdir(parents=True, exist_ok=True)
        (termlib.folder(world.root) / termlib.REGISTRY).write_text('{"sessions": []}', encoding="utf-8")
    world.rounds(6 * HOUR + 3, 3)
    assert world.tries == [(world.at, message)]
    # Its program may still be starting: a few more tries, and then quiet again.
    world.rounds(8 * HOUR)
    assert [round(at - 6 * HOUR - 3) for at, _ in world.tries] == [0, 30, 90, 210, 450]


def test_a_restart_of_the_server_starts_nothing_over(world: World) -> None:
    world.send()
    world.rounds(5 * HOUR, 300)
    world.told()
    world.tries.clear()
    msgdeliver._backoff.clear()
    world.rounds(9 * HOUR, 30)
    assert len(world.tries) <= 5 and set(world.reasons()) == {msgledger.UNDELIVERED}
    assert world.told() == []


def test_a_busy_chat_or_a_draft_is_never_undelivered(world: World) -> None:
    world.why = msgdeliver.WHY_WORKING
    world.send()
    world.rounds(5 * HOUR, 300)
    assert world.reasons() == ["busy"]


def test_a_new_message_to_a_chat_long_out_of_reach_says_so_at_once(world: World) -> None:
    with TestClient(create_app(data_root=world.root, watch=False, run_monitor=False)) as client:
        def send() -> dict:
            got = client.post("/api/messages", json={"to": AWAY, "text": "look", "agent_id": SENDER}, headers={"x-sp-via": "mcp"})
            assert got.status_code == 201, got.text
            return got.json()

        assert "out of reach since" not in send()["waiting"]
        world.rounds(4 * HOUR + 300, 300)
        world.told()
        assert "out of reach since 2026-12-24 10:00" in send()["waiting"]
        assert world.reasons() == [msgledger.UNDELIVERED] * 2
        world.go_to(world.at + HOUR)
        assert world.told() == []               # its sender knows


def test_the_recipient_is_told_that_messages_are_old(world: World) -> None:
    old = [world.send(), world.send()]
    world.go_to(6 * HOUR)
    new = world.send()
    got = msgledger.inbox(world.root, AWAY)["unread"]
    note = msgledger.late_note(world.root, got)
    assert "2 messages, the oldest sent 6 h ago" in note and all(one in note for one in old) and new not in note
    assert msgledger.late_note(world.root, [row for row in got if row["id"] == new]) == ""


def test_the_limit_is_a_setting(world: World) -> None:
    (world.root / "settings.json").write_text('{"agent": {"message_undelivered_hours": 1}}', encoding="utf-8")
    world.send()
    world.rounds(HOUR + 300, 300)
    assert world.reasons() == [msgledger.UNDELIVERED]
