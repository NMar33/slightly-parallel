"""#done: a task started by #now owns its stretch from the #now turn.

The card is written either by the agent (POST /api/tasks while the chat's
latest operator message is the #now) or by the server (the agent left it out;
nowlib's ledger holds the turn). Either way the #now turn is recorded exactly
when the card is made, and the turns before it are not the task's work. A
card whose history holds no exact turn (written before this) keeps the
stretch it had: the turn is never estimated from the event's time.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.server import create_app

AGENT = "cc-nowstr01"


def _chat(root: Path, turns: list[tuple[str, str]]) -> None:
    d = root / "projects" / "alpha" / "chats" / AGENT
    d.mkdir(parents=True, exist_ok=True)
    (d / "meta.json").write_text(json.dumps({
        "agent_id": AGENT, "agent_name": "lead", "project": "alpha",
        "created_date": "2609-01", "last_active": "2026-09-01T11:00:00",
    }), encoding="utf-8")
    body = [f"# Chat log — {AGENT}\n"]
    for i, (at, user) in enumerate(turns, start=1):
        body.append(f"\n## Turn {i} · {at}\n**User**: {user}\n**Agent**: ok\n")
    (d / "chat.md").write_text("".join(body), encoding="utf-8")


class _EventClock:
    """The clock the task history is stamped by: the test's chat is laid out
    in the past, so a card is written in the minute after its turn, as it
    would be live. Nothing else of the write is touched."""

    def __init__(self) -> None:
        self.at: datetime | None = None

    def strftime(self, fmt: str, *args) -> str:
        return (self.at or datetime.now()).strftime(fmt)

    @staticmethod
    def time_ns() -> int:
        return time.time_ns()


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from backend import taskevents
    clock = _EventClock()
    monkeypatch.setattr(taskevents, "time", clock)
    root = tmp_path / "data"
    (root / "projects" / "alpha").mkdir(parents=True)
    (root / "now.json").write_text('{"since": "2000-01-01T00:00:00"}', encoding="utf-8")
    (root / "done.json").write_text('{"since": "2000-01-01T00:00:00"}', encoding="utf-8")
    with TestClient(create_app(data_root=root, watch=False)) as c:
        ids = [c.post("/api/tasks", json={
            "created_date": "2609-01", "created_time": f"09:0{i}", "project": "alpha",
            "agent_id": "operator", "title": title, "status": "doing",
        }).json()["metadata"]["id"] for i, title in enumerate(("First", "Second"))]
        c.event_clock = clock  # type: ignore[attr-defined]
        yield c, root, ids


class Chat:
    """A chat written turn by turn, through the real paths: the turns before
    a card are in the past, the turns after it come after its history."""

    def __init__(self, c: TestClient, root: Path, by: str) -> None:
        self.c, self.root, self.by = c, root, by
        self.turns: list[tuple[str, str]] = []
        self.clock = datetime.now() - timedelta(minutes=100)

    def store(self):
        return self.c.app.state.store  # type: ignore[attr-defined]

    def say(self, text: str, at: str | None = None) -> None:
        if at is None:
            self.clock += timedelta(minutes=2)
            at = self.clock.isoformat(timespec="seconds")
        self.clock = max(self.clock, datetime.fromisoformat(at))
        self.turns.append((at, text))
        _chat(self.root, self.turns)
        self.store().rebuild()

    def agent_card(self, text: str, **fields: str) -> str:
        """The agent writes the card for the chat's latest #now, half a minute
        after the chat's latest turn."""
        last = datetime.fromisoformat(self.turns[-1][0])
        self.c.event_clock.at = last + timedelta(seconds=30)  # type: ignore[attr-defined]
        r = self.c.post("/api/tasks", json={
            "created_date": "2609-01", "created_time": "10:00", "project": "alpha",
            "agent_id": AGENT, "title": text, "tags": "ag_idea", **fields,
        })
        assert r.status_code == 201, r.text
        return r.json()["metadata"]["id"]

    def now(self, text: str) -> str:
        before = {t["id"] for t in self.cards()}
        self.say(f"#now {text}")
        if self.by == "agent":
            self.agent_card(text)
        (tid,) = [t["id"] for t in self.cards() if t["id"] not in before]
        return tid

    def cards(self) -> list[dict]:
        self.store().rebuild()
        return [t for t in self.c.get("/api/tasks?project=alpha").json()["tasks"] if t.get("agent_id") == AGENT]

    def started_at(self, tid: str) -> str:
        (row,) = self.store().query(
            "SELECT timestamp FROM task_events_mutual WHERE task_id = ? AND field = 'started'", (tid,))
        return str(row["timestamp"])[:19]

    def stretches(self, tid: str) -> list[tuple[int, int]]:
        self.c.get(f"/api/done-tags?agent_id={AGENT}")
        return [(s["start"], s["end"]) for s in self.c.get(f"/api/tasks/{tid}/done").json()["stretches"]]


BY = pytest.mark.parametrize("by", ["server", "agent"])


# -- ties: the event's time does not tell the #now turn ----------------------

def test_a_turn_stamped_in_the_second_of_the_started_event(env) -> None:
    # The critic's case: turn 3 has the same second as the card's started event.
    c, root, _ids = env
    ch = Chat(c, root, "agent")
    ch.say("hello")
    ch.say("#now build the export")
    x = ch.agent_card("build the export")
    ch.say("work", at=ch.started_at(x))
    ch.say("#done")
    assert ch.stretches(x) == [(2, 4)]


def test_a_service_turn_before_the_card_is_written(env) -> None:
    # A tool's turn (a task notification) lands between the #now and the card.
    c, root, _ids = env
    ch = Chat(c, root, "agent")
    ch.say("hello")
    ch.say("#now build the export")
    ch.say("<task-notification>helper finished</task-notification>")
    x = ch.agent_card("build the export")
    ch.say("#done")
    assert ch.stretches(x) == [(2, 4)]


def test_two_turns_in_the_same_second(env) -> None:
    # The #now and a tool's turn share a second; the card comes after both.
    c, root, _ids = env
    ch = Chat(c, root, "agent")
    ch.say("hello")
    same = (ch.clock + timedelta(minutes=2)).isoformat(timespec="seconds")
    ch.say("#now build the export", at=same)
    ch.say("<task-notification>helper finished</task-notification>", at=same)
    x = ch.agent_card("build the export")
    ch.say("#done")
    assert ch.stretches(x) == [(2, 4)]


def test_an_old_card_without_an_exact_turn_keeps_its_stretch(env) -> None:
    # A card written before the turn was recorded: its started event says
    # only "with #now". The stretch is the base one, from the chat's start.
    import csv
    c, root, _ids = env
    ch = Chat(c, root, "agent")
    ch.say("hello")
    ch.say("look around")
    x = ch.now("build the export")
    path = root / "task_events.csv"
    with path.open(encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    for r in rows:
        if r["task_id"] == x and r["field"] == "started":
            r["new_value"] = f"in the chat, with #now (written by {AGENT})"
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    ch.store().rebuild()
    ch.say("work")
    ch.say("#done")
    assert ch.stretches(x) == [(1, 5)]


# -- the class ----------------------------------------------------------------

@BY
def test_now_after_unrelated_turns_starts_at_the_now_turn(env, by) -> None:
    c, root, _ids = env
    ch = Chat(c, root, by)
    ch.say("hello")
    ch.say("look around the repo")
    x = ch.now("build the export")
    ch.say("work")
    ch.say("#done")
    assert ch.stretches(x) == [(3, 5)]


@BY
def test_now_as_the_first_turn(env, by) -> None:
    c, root, _ids = env
    ch = Chat(c, root, by)
    x = ch.now("build the export")
    ch.say("work")
    ch.say("#done")
    assert ch.stretches(x) == [(1, 3)]


@BY
def test_now_after_a_previous_done(env, by) -> None:
    c, root, (t1, _t2) = env
    ch = Chat(c, root, by)
    ch.say(f"{t1} let's build it")
    ch.say("#done")
    ch.say("chatter")
    x = ch.now("build the export")
    ch.say("work")
    ch.say("#done")
    assert ch.stretches(x) == [(4, 6)]
    assert ch.stretches(t1) == [(1, 2)]


@BY
def test_now_after_another_task_was_named(env, by) -> None:
    c, root, (t1, _t2) = env
    ch = Chat(c, root, by)
    ch.say(f"{t1} let's look")
    ch.say("chatter")
    x = ch.now("build the export")
    ch.say("work")
    ch.say("#done")
    assert ch.stretches(x) == [(3, 5)]


@BY
def test_two_now_tasks_closed_by_one_done(env, by) -> None:
    c, root, _ids = env
    ch = Chat(c, root, by)
    ch.say("chatter")
    a = ch.now("build the export")
    ch.say("work")
    ch.say("more chatter")
    b = ch.now("build the import")
    ch.say("work")
    ch.say(f"#done {a} {b}")
    assert ch.stretches(a) == [(2, 7)]
    assert ch.stretches(b) == [(5, 7)]


@BY
def test_two_now_tasks_closed_by_separate_dones(env, by) -> None:
    c, root, _ids = env
    ch = Chat(c, root, by)
    ch.say("chatter")
    a = ch.now("build the export")
    ch.say("work")
    ch.say("#done")
    ch.say("more chatter")
    b = ch.now("build the import")
    ch.say("work")
    ch.say("#done")
    assert ch.stretches(a) == [(2, 4)]
    assert ch.stretches(b) == [(6, 8)]


def test_a_task_named_by_id_without_now_keeps_its_stretch(env) -> None:
    # Unchanged from the base: no #now, the stretch reaches back to the chat's start.
    c, root, (t1, _t2) = env
    ch = Chat(c, root, "server")
    ch.say("hello")
    ch.say("look around")
    ch.say(f"{t1} let's build it")
    ch.say("work")
    ch.say("#done")
    assert ch.stretches(t1) == [(1, 5)]


@BY
def test_a_now_turn_outside_the_window_leaves_the_window(env, by) -> None:
    # X started by #now at turn 1; a #done of another task at turn 3 ends the
    # window; X is named again later and closed: its stretch starts after
    # turn 3, not back at its #now turn.
    c, root, (t1, _t2) = env
    ch = Chat(c, root, by)
    x = ch.now("build the export")
    ch.say("work")
    ch.say(f"#done {t1}")
    ch.say("chatter")
    ch.say(f"{x} more on it")
    ch.say("#done")
    assert ch.stretches(x) == [(4, 6)]


# -- a card the gate does not take as the #now card ---------------------------

def _started(ch: Chat, tid: str) -> str:
    (row,) = ch.store().query(
        "SELECT new_value FROM task_events_mutual WHERE task_id = ? AND field = 'started'", (tid,))
    return str(row["new_value"])


def _status(c: TestClient, tid: str) -> str:
    return c.get(f"/api/tasks/{tid}").json()["metadata"]["status"]


def test_a_second_card_in_the_now_turn_has_no_exact_turn(env) -> None:
    # Two POSTs in one #now turn: the first is the #now card, the gate makes
    # the second an ordinary agent card. Its history and stretch are the base ones.
    c, root, _ids = env
    ch = Chat(c, root, "agent")
    ch.say("hello")
    ch.say("#now build the export")
    a = ch.agent_card("build the export")
    b = ch.agent_card("a finding of the work")
    assert _status(c, a) == "doing" and _status(c, b) == "agent"
    assert _started(ch, a) == f"in the chat, with #now ({AGENT}#2; written by {AGENT})"
    ch.say("work")
    ch.say(f"#done {a} {b}")
    assert ch.stretches(a) == [(2, 4)]
    assert ch.stretches(b) == [(1, 4)]
    assert _started(ch, b) == f"in the chat, with #now (written by {AGENT})"


def test_an_agent_card_after_the_servers_now_card(env) -> None:
    # The turn ended without a card, so the server wrote it; a finding the
    # agent files after it is an ordinary agent card, with no exact turn.
    c, root, _ids = env
    ch = Chat(c, root, "server")
    ch.say("hello")
    a = ch.now("build the export")
    b = ch.agent_card("a finding of the work", status="agent")
    assert _status(c, b) == "agent"
    ch.say("work")
    ch.say(f"#done {a} {b}")
    assert ch.stretches(a) == [(2, 4)]
    assert ch.stretches(b) == [(1, 4)]
    assert _started(ch, b) == f"in the chat, with #now (written by {AGENT})"


def test_a_demoted_card_closed_by_a_later_done(env) -> None:
    # The demoted card is closed on its own after the #now card was: its
    # stretch runs from the turn after that #done, as on base.
    c, root, _ids = env
    ch = Chat(c, root, "agent")
    ch.say("#now build the export")
    a = ch.agent_card("build the export")
    b = ch.agent_card("a finding of the work")
    ch.say("work")
    ch.say(f"#done {a}")
    ch.say("chatter")
    ch.say(f"#done {b}")
    assert ch.stretches(a) == [(1, 3)]
    assert ch.stretches(b) == [(4, 5)]


def test_a_second_card_through_mcp_has_no_exact_turn(env, monkeypatch) -> None:
    from backend import mcp

    c, root, _ids = env

    class Api(mcp.Api):
        def __init__(self) -> None:
            super().__init__("http://testserver")

        def _call(self, method: str, path: str, body: dict | None = None):
            r = c.request(method, path, json=body, headers={mcp.VIA_HEADER: mcp.VIA_VALUE})
            assert r.status_code < 400, r.text
            return r.json()

    monkeypatch.setattr(mcp.Translator, "identity", lambda self: {"project": "alpha", "agent_id": AGENT})
    tr = mcp.Translator(Api(), cwd=str(root))
    ch = Chat(c, root, "agent")
    ch.say("hello")
    ch.say("#now build the export")
    c.event_clock.at = datetime.fromisoformat(ch.turns[-1][0]) + timedelta(seconds=30)  # type: ignore[attr-defined]
    for title in ("build the export", "a finding of the work"):
        tr.call("write_entry", {"lens": "task", "fields": {"title": title, "tags": "ag_idea"}})
    by_title = {t["title"]: t["id"] for t in ch.cards()}
    a, b = by_title["build the export"], by_title["a finding of the work"]
    assert _started(ch, a) == f"in the chat, with #now ({AGENT}#2; written by {AGENT})"
    ch.say("work")
    ch.say(f"#done {a} {b}")
    assert ch.stretches(a) == [(2, 4)]
    assert ch.stretches(b) == [(1, 4)]
    assert _started(ch, b) == f"in the chat, with #now (written by {AGENT})"
