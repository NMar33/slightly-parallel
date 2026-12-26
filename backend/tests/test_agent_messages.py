"""Messages between agents: the ledger, the routes, the MCP
tools, and the decision to type into a terminal (a real one, in a sandbox
tmux). The hook that reads the marker: test_agent_message_hook.py."""

from __future__ import annotations

import subprocess
import sqlite3
import errno
import json
import os
import re
import shlex
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from urllib.request import url2pathname

import pytest
from fastapi.testclient import TestClient

from backend import draftdelivery, mcp, msgdeliver, msgledger, termlib
from backend import server as _server
from backend.server import MCP_NEEDS_AGENT, create_app
from tests.refusals import changed, snapshot

FAKE = Path(__file__).resolve().parent / "fixtures" / "fake_agent_prompt.py"
TMUX = termlib.tmux_path() is not None
needs_tmux = pytest.mark.skipif(not TMUX, reason="tmux is not installed")

COORD = "cc-c00rd001"
WORKER = "cc-w0rker01"
CODEX = "codex-0c0dex01"


def _chat(root: Path, agent: str, project: str = "alpha", **meta: Any) -> None:
    d = root / "projects" / project / "chats" / agent
    d.mkdir(parents=True, exist_ok=True)
    tool = "codex" if agent.startswith("codex-") else "claude-code"
    (d / "meta.json").write_text(json.dumps({
        "agent_id": agent, "project": project, "tool": tool,
        "last_active": "2026-11-19T10:00:00", **meta}), encoding="utf-8")


@pytest.fixture()
def root(tmp_path: Path) -> Path:
    r = tmp_path / "data"
    (r / "projects" / "alpha").mkdir(parents=True)
    for a in (COORD, WORKER, CODEX):
        _chat(r, a)
    return r


@pytest.fixture()
def client(root: Path):
    with TestClient(create_app(data_root=root, watch=False, run_monitor=False)) as c:
        yield c


def _send(c: TestClient, sender: str | None, to: str, text: str, **more: Any):
    body: dict[str, Any] = {"to": to, "text": text, **more}
    headers = {}
    if sender:
        body["agent_id"] = sender
        headers = {mcp.VIA_HEADER: mcp.VIA_VALUE}
    return c.post("/api/messages", json=body, headers=headers)


# ---------------------------------------------------------------------------
# The ledger
# ---------------------------------------------------------------------------


def test_a_message_is_kept_and_the_inbox_marks_it_read(root: Path) -> None:
    a = msgledger.add(root, project="alpha", from_agent=COORD, to_agent=WORKER, text="look at the hook")
    b = msgledger.add(root, project="alpha", from_agent=COORD, to_agent=WORKER, text="and the tests")
    assert msgledger.ID_RE.match(a["id"]) and a["id"] != b["id"]
    assert [r["delivered_via"] for r in msgledger.read_rows(root)] == ["", ""]
    got = msgledger.inbox(root, WORKER)
    assert [m["text"] for m in got["unread"]] == ["look at the hook", "and the tests"]
    assert got["recent"] == []
    again = msgledger.inbox(root, WORKER)
    assert again["unread"] == []
    assert {m["id"] for m in again["recent"]} == {a["id"], b["id"]}
    rows = msgledger.read_rows(root)
    assert all(r["delivered_via"] == "inbox" and r["read_at"] for r in rows)
    # The sender can see the messages it sent, but not as received messages.
    own = msgledger.inbox(root, COORD)
    assert own["unread"] == own["recent"] == own["in_flight"] == []
    assert [m["id"] for m in own["sent"]] == [b["id"], a["id"]]


@pytest.mark.parametrize("recipient", [WORKER, CODEX])
def test_waiting_message_alert_age_and_delivery(client, root, monkeypatch, recipient):
    monkeypatch.setenv("SP_NOW", "2026-11-28T10:00:00")
    row = msgledger.add(root, project="alpha", from_agent=COORD, to_agent=recipient, text="private body")
    for minute, expected in [(4, 0), (5, 0), (6, 1)]:
        monkeypatch.setenv("SP_NOW", f"2026-11-28T10:{minute:02d}:00")
        response = client.get("/api/messages/waiting")
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["total"] == expected
        assert "private body" not in response.text
        if expected:
            assert [r["id"] for r in result["messages"]] == [row["id"]]

    assert msgledger.claim_wait_notices(root, recipient) == []
    first = msgledger.claim_wait_notices(root, COORD)
    assert [r["id"] for r in first] == [row["id"]]
    assert msgledger.claim_wait_notices(root, COORD) == []
    monkeypatch.setenv("SP_NOW", "2026-11-28T10:35:59")
    assert msgledger.claim_wait_notices(root, COORD) == []
    monkeypatch.setenv("SP_NOW", "2026-11-28T10:36:00")
    assert [r["id"] for r in msgledger.claim_wait_notices(root, COORD)] == [row["id"]]
    monkeypatch.setenv("SP_NOW", "2026-11-28T12:00:00")
    assert msgledger.claim_wait_notices(root, COORD) == []
    msgledger.inbox(root, recipient)
    assert client.get("/api/messages/waiting").json() == {"total": 0, "messages": []}
    assert msgledger.claim_wait_notices(root, COORD) == []


def test_draft_wait_is_visible_immediately_but_the_hook_threshold_still_applies(client, root, monkeypatch):
    monkeypatch.setenv("SP_NOW", "2026-11-28T10:00:00")
    frame = next(row for row in _CLAUDE_COMPOSERS if row["name"] == "multiline-draft")
    assert msgdeliver._input_state(frame["screen"], "claude-code", cursor_column=frame["cursor_column"]) is False
    monkeypatch.setattr(msgdeliver, "try_delivery", lambda *_: (False, msgdeliver.WHY_INPUT))
    sent = _send(client, COORD, WORKER, "a private message")
    assert sent.status_code == 201, sent.text
    message_id = sent.json()["message"]["id"]
    result = client.get("/api/messages/waiting").json()
    assert result["total"] == 1
    assert result["messages"] == [{
        "id": message_id, "from_agent": COORD, "to_agent": WORKER,
        "sent_at": sent.json()["message"]["sent_at"], "reason": "draft", "age_seconds": 0, "delivery": "normal",
    }]
    monkeypatch.setenv("SP_NOW", "2026-11-28T10:02:00")
    [still_waiting] = client.get("/api/messages/waiting").json()["messages"]
    assert still_waiting["age_seconds"] == 120
    assert msgledger.claim_wait_notices(root, COORD) == []
    msgledger.inbox(root, WORKER)
    assert client.get("/api/messages/waiting").json() == {"total": 0, "messages": []}


@pytest.mark.parametrize(("state", "reason", "expected"), [
    ({"terminal_state": "uncertain"}, "draft", "confirm"),
    ({"codex_thread": "unconfirmed"}, "codex", "confirm"),
    ({"codex_checked": "2026-11-28T10:02:00"}, "codex", "inbox"),
    ({"strayed": "confirmed on another terminal"}, "copy", "inbox"),
    ({}, "", "pending"),
    *[({}, code, code) for code in msgledger.WAIT_REASONS],
])
def test_the_waiting_summary_uses_only_safe_reason_codes(root, monkeypatch, state, reason, expected):
    monkeypatch.setenv("SP_NOW", "2026-11-28T10:00:00")
    row = msgledger.add(root, project="alpha", from_agent=COORD, to_agent=WORKER, text="message")
    with msgledger.editing(root) as rows:
        rows[0].update(state)
    msgledger.remember_waiting(root, {row["id"]: reason})
    monkeypatch.setenv("SP_NOW", "2026-11-28T10:06:00")
    [overdue] = msgledger.waiting_messages(root)
    assert overdue["reason"] == expected
    assert msgledger.WAIT_REASONS[expected][0] in msgledger.wait_notice(overdue)


def test_an_expired_draft_wait_points_to_the_recipient_inbox(root, monkeypatch):
    monkeypatch.setenv("SP_NOW", "2026-11-27T10:00:00")
    row = msgledger.add(root, project="alpha", from_agent=COORD, to_agent=WORKER, text="message")
    msgledger.remember_waiting(root, {row["id"]: "draft"})
    monkeypatch.setenv("SP_NOW", "2026-11-28T10:00:01")
    assert not msgledger.waiting(root)
    [overdue] = msgledger.waiting_messages(root)
    notice = {
        "id": row["id"], "from_agent": COORD, "to_agent": WORKER,
        "sent_at": row["sent_at"], "reason": "inbox",
    }
    assert overdue == {**notice, "delivery": "normal"}
    assert msgledger.claim_wait_notices(root, COORD) == [notice]


@pytest.mark.parametrize(("agent", "why", "code"), [
    (WORKER, msgdeliver.WHY_INPUT, "draft"),
    (WORKER, msgdeliver.WHY_UNREADABLE_INPUT, "unreadable"),
    (WORKER, msgdeliver.WHY_COPY_MODE, "copy"),
    (WORKER, "terminal input is busy", "busy"),
    (WORKER, msgdeliver.WHY_FOREIGN, "unsafe"),
    (WORKER, "the chat has no live terminal in Slightly Parallel", "terminal"),
    (CODEX, "local Unix socket unavailable", "codex_offline"),
    (CODEX, "FileNotFoundError: /private/path", "codex"),
    (CODEX, f"[Errno {errno.ECONNREFUSED}] refused", "codex"),
    (CODEX, "thread absent or ambiguous", "codex_thread"),
    (CODEX, "awaiting confirmation of the earlier send", "confirm"),
    (CODEX, "unexpected private error", "codex"),
])
def test_transport_waits_explain_known_reasons_without_raw_details(agent, why, code):
    assert msgdeliver.waiting_reason(agent, why) == code


@pytest.mark.parametrize("way", msgledger.VIAS)
def test_every_delivery_way_removes_waiting_even_if_an_attempt_finishes_late(root, monkeypatch, way):
    monkeypatch.setenv("SP_NOW", "2026-11-28T10:00:00")
    row = msgledger.add(root, project="alpha", from_agent=COORD, to_agent=WORKER, text="message")
    monkeypatch.setenv("SP_NOW", "2026-11-28T10:06:00")
    assert msgledger.waiting_messages(root)
    with msgledger.editing(root) as rows:
        rows[0]["delivered_via"] = way
    msgledger.remember_waiting(root, {row["id"]: "draft"})
    assert msgledger.waiting_messages(root) == []
    assert msgledger.claim_wait_notices(root, COORD) == []


def test_only_one_hook_claims_the_notice_at_the_configured_threshold(root, monkeypatch):
    (root / "settings.json").write_text('{"agent":{"message_wait_minutes":12}}', encoding="utf-8")
    monkeypatch.setenv("SP_NOW", "2026-11-28T10:00:00")
    row = msgledger.add(root, project="alpha", from_agent=COORD, to_agent=CODEX, text="message")
    monkeypatch.setenv("SP_NOW", "2026-11-28T10:12:00")
    assert msgledger.claim_wait_notices(root, COORD) == []
    monkeypatch.setenv("SP_NOW", "2026-11-28T10:12:01")
    with ThreadPoolExecutor(max_workers=4) as pool:
        notices = list(pool.map(lambda _: msgledger.claim_wait_notices(root, COORD), range(4)))
    assert [notice["id"] for claimed in notices for notice in claimed] == [row["id"]]


def test_text_with_commas_quotes_and_lines_survives_the_ledger(root: Path) -> None:
    text = 'one, "two"\nthree\n#task not a command'
    msgledger.add(root, project="alpha", from_agent=COORD, to_agent=WORKER, text=text)
    assert msgledger.read_rows(root)[0]["text"] == text


def test_a_ledger_that_cannot_be_read_is_not_written_over(root: Path) -> None:
    path = msgledger.ledger_path(root)
    damaged = b"This database has a damaged header" * 10
    path.write_bytes(damaged)
    with pytest.raises(msgledger.LedgerDamaged):
        msgledger.add(root, project="alpha", from_agent=COORD, to_agent=WORKER, text="x")
    assert path.read_bytes() == damaged


@contextmanager
def _unreadable_ledger(root: Path, monkeypatch: pytest.MonkeyPatch):
    """Fail the opening of this root's ledger only. Every other database keeps
    working: coverage.py saves its data through sqlite3.connect in the same process."""
    ledger, real_connect = msgledger.ledger_path(root).resolve(), sqlite3.connect

    def read_fault(database, *args, **kwargs):
        name = os.fsdecode(database)
        if Path(url2pathname(urlsplit(name).path) if name.startswith("file:") else name).resolve() != ledger:
            return real_connect(database, *args, **kwargs)
        exc = sqlite3.OperationalError("injected disk failure")
        exc.sqlite_errorcode = sqlite3.SQLITE_IOERR
        raise exc

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", read_fault)
        yield


def test_the_ledger_fault_leaves_other_databases_alone(root, tmp_path, monkeypatch):
    msgledger.add(root, project="alpha", from_agent=WORKER, to_agent=COORD, text="earlier")
    path, real_connect = msgledger.ledger_path(root), sqlite3.connect
    with _unreadable_ledger(root, monkeypatch):
        for database in (path, str(path), path.as_uri() + "?mode=ro"):
            with pytest.raises(sqlite3.OperationalError, match="injected"):
                sqlite3.connect(database, uri=True)
        other = tmp_path / "other.sqlite"
        for database in (other, str(other), other.as_uri() + "?mode=ro", ":memory:"):
            sqlite3.connect(database, uri=True).close()
    assert sqlite3.connect is real_connect


@pytest.mark.parametrize("fault", ["corrupt", "io"])
@pytest.mark.parametrize("reply", [False, True])
def test_send_classifies_message_ledger_read_failures(client, root, monkeypatch, fault, reply):
    row = msgledger.add(root, project="alpha", from_agent=WORKER, to_agent=COORD, text="earlier")
    path = msgledger.ledger_path(root)
    if fault == "corrupt":
        path.write_bytes(b"invalid database header" * 10)
    before = path.read_bytes()
    with _unreadable_ledger(root, monkeypatch) if fault == "io" else nullcontext():
        response = _send(client, COORD, WORKER, "new message", **({"reply_to": row["id"]} if reply else {}))
    assert response.status_code == (503 if fault == "io" else 409), response.text
    detail = response.json()["detail"]
    assert path.name in detail and "injected" not in detail
    assert path.read_bytes() == before


def test_control_characters_never_reach_a_terminal(client: TestClient, root: Path) -> None:
    r = _send(client, COORD, WORKER, "a\x1b[201~\rrm -rf ~\r\nb\tc\x07")
    assert r.status_code == 201
    assert msgledger.read_rows(root)[0]["text"] == "a[201~\nrm -rf ~\nb\tc"


# ---------------------------------------------------------------------------
# The routes and the MCP tools
# ---------------------------------------------------------------------------


def test_an_agent_sends_and_the_ledger_names_it(client: TestClient, root: Path) -> None:
    r = _send(client, COORD, WORKER, "check the marker")
    assert r.status_code == 201, r.text
    m = r.json()["message"]
    assert (m["from_agent"], m["to_agent"], m["project"], m["text"]) == (COORD, WORKER, "alpha", "check the marker")
    # No terminal here: it waits for the hook or the inbox.
    assert r.json()["delivered_via"] == "" and "next prompt" in r.json()["waiting"]
    listed = client.get(f"/api/messages?agent_id={WORKER}").json()
    assert listed["total"] == 1 and listed["messages"][0]["id"] == m["id"]


def test_the_operator_sends_from_the_page(client: TestClient) -> None:
    r = _send(client, None, WORKER, "from the page")
    assert r.status_code == 201, r.text
    assert r.json()["message"]["from_agent"] == msgledger.OPERATOR


def test_refusals_write_nothing(client: TestClient, root: Path) -> None:
    assert _send(client, COORD, "cc-nobody00", "x").status_code == 404
    assert _send(client, COORD, COORD, "to myself").status_code == 422
    assert _send(client, COORD, WORKER, "   ").status_code == 422
    assert _send(client, COORD, WORKER, "x" * (msgledger.TEXT_MAX + 1)).status_code == 422
    assert _send(client, COORD, WORKER, "x", reply_to="msg_00000000").status_code == 404
    assert _send(client, COORD, "", "x").status_code == 422
    assert msgledger.read_all_rows(root) == []


def test_a_reply_names_the_message_it_answers(client: TestClient) -> None:
    first = _send(client, COORD, WORKER, "what broke?").json()["message"]
    r = _send(client, WORKER, COORD, "the lock", reply_to=first["id"])
    assert r.status_code == 201 and r.json()["message"]["reply_to"] == first["id"]


def test_message_card_reads_only_its_thread_and_leaves_the_inbox_unread(client: TestClient, root: Path) -> None:
    first = msgledger.add(root, project="alpha", from_agent=COORD, to_agent=WORKER, text="First")
    reply = msgledger.add(root, project="alpha", from_agent=WORKER, to_agent=COORD, text="Reply", reply_to=first["id"])
    follow_up = msgledger.add(root, project="alpha", from_agent=COORD, to_agent=WORKER, text="Follow-up", reply_to=reply["id"])
    msgledger.add(root, project="alpha", from_agent=COORD, to_agent=WORKER, text="Separate conversation")
    msgledger.add(root, project="alpha", from_agent=OLD, to_agent=COORD, text="Another chat", reply_to=first["id"])
    before = msgledger.read_rows(root)
    result = client.get(f"/api/messages/{reply['id']}")
    assert result.status_code == 200
    assert result.json()["message"]["text"] == "Reply"
    assert [m["id"] for m in result.json()["thread"]] == [first["id"], reply["id"], follow_up["id"]]
    assert msgledger.read_rows(root) == before
    assert client.get("/api/messages/msg_deadbeef").status_code == 404


class _Api(mcp.Api):
    def __init__(self, c: TestClient) -> None:
        super().__init__("http://testserver")
        self.c = c

    def _call(self, method: str, path: str, body: dict | None = None) -> Any:
        r = self.c.request(method, path, json=body, headers={mcp.VIA_HEADER: mcp.VIA_VALUE})
        if r.status_code >= 400:
            raise mcp.ApiError(f"{r.status_code}: {r.json().get('detail', '')}")
        return r.json()


def test_the_sender_can_find_its_message_after_the_answer_is_lost(client, root, monkeypatch):
    class LostAnswer(_Api):
        def _call(self, method, path, body=None):
            result = super()._call(method, path, body)
            if method == "POST" and path == "/api/messages":
                raise self._transport_error(method, ConnectionResetError("lost answer"))
            return result

    tr = mcp.Translator(LostAnswer(client), cwd=str(root))
    monkeypatch.setattr(tr, "identity", lambda: {"project": "alpha", "agent_id": COORD})
    msgledger.add(root, project="alpha", from_agent=CODEX, to_agent=WORKER, text="someone else's send")
    with pytest.raises(mcp.ApiError) as failure:
        tr.call("message", {"to": WORKER, "text": "check before retrying"})

    assert "messages" in str(failure.value) and "sent" in str(failure.value)
    [sent] = tr.call("messages", {"recent": 1})["sent"]
    assert (sent["to_agent"], sent["text"]) == (WORKER, "check before retrying")
    assert tr.call("messages", {"recent": 0})["sent"] == []
    assert [r["id"] for r in msgledger.read_rows(root) if r["from_agent"] == COORD] == [sent["id"]]


def test_invalid_inbox_query_has_a_readable_reason_and_a_documented_bound(client, root):
    endpoint = "/api/messages/inbox"
    reply = client.post(endpoint + "?recent=500", json={"agent_id": COORD},
                        headers={mcp.VIA_HEADER: mcp.VIA_VALUE})
    assert reply.status_code == 422
    data = reply.json()
    assert isinstance(data["detail"], str) and "recent" in data["detail"] and "100" in data["detail"]
    assert [reason["field"] for reason in data["reasons"]] == ["recent"]

    translator = mcp.Translator(_Api(client), cwd=str(root))
    tools = {tool["name"]: tool["inputSchema"]["properties"] for tool in translator.tool_defs()}
    routes = client.get("/openapi.json").json()["paths"]
    for tool, prop, method, route in (
        ("messages", "recent", "post", endpoint),
        ("deck", "days", "get", "/api/sprints/deck"),
    ):
        [query] = [param["schema"] for param in routes[route][method]["parameters"] if param["name"] == prop]
        assert tools[tool][prop]["minimum"] == query["minimum"]
        assert tools[tool][prop]["maximum"] == query["maximum"]


def test_route_and_mcp_gate_refusals_carry_the_same_detail_and_reasons(client, monkeypatch):
    headers = {mcp.VIA_HEADER: mcp.VIA_VALUE}
    rejected = client.post("/api/messages", json={"agent_id": COORD}, headers=headers)
    assert rejected.status_code == 422
    monkeypatch.setattr(_server.AgentsViaMcp, "_enforced", lambda self: True)
    blocked = client.post("/api/not-an-agent-write", json={"agent_id": COORD}, headers=headers)
    assert blocked.status_code == 403
    for response in (rejected, blocked):
        body = response.json()
        assert isinstance(body["detail"], str)
        assert [reason["reason"] for reason in body["reasons"]] == [body["detail"]]


def test_a_busy_message_send_can_be_retried_once(client, root, monkeypatch) -> None:
    monkeypatch.setattr(msgledger, "MESSAGE_LEDGER_LOCK_TIMEOUT_S", 0)
    tr = mcp.Translator(_Api(client), cwd=str(root))
    monkeypatch.setattr(tr, "identity", lambda: {"project": "alpha", "agent_id": COORD})
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "message", "arguments": {"to": WORKER, "text": "hello"},
    }}

    with msgledger.editing(root):
        response = _send(client, COORD, WORKER, "hello")
        assert response.status_code == 503, response.text
        assert response.headers["Retry-After"] == "1"
        reply = mcp.handle(tr, call)
        assert reply["result"]["isError"] is True
        hint = reply["result"]["content"][0]["text"]
        assert hint == "503: the message ledger is busy. Retry in 1 second."
        assert msgledger.read_rows(root) == []

    sent = _send(client, COORD, WORKER, "hello")
    assert sent.status_code == 201, sent.text
    assert [row["id"] for row in msgledger.read_rows(root)] == [sent.json()["message"]["id"]]


def test_a_busy_inbox_leaves_the_message_unread(client, root, monkeypatch) -> None:
    queued = msgledger.add(root, project="alpha", from_agent=COORD, to_agent=WORKER, text="hello")
    monkeypatch.setattr(msgledger, "MESSAGE_LEDGER_LOCK_TIMEOUT_S", 0)
    api = _Api(client)
    with msgledger.editing(root):
        with pytest.raises(mcp.ApiError, match="503.*message ledger is busy"):
            api.post("/api/messages/inbox", {"agent_id": WORKER})
        assert not msgledger.read_rows(root)[0]["read_at"]

    got = api.post("/api/messages/inbox", {"agent_id": WORKER})
    assert [row["id"] for row in got["unread"]] == [queued["id"]]


def test_a_busy_delivery_keeps_the_successful_send(client, root, monkeypatch) -> None:
    monkeypatch.setattr(msgledger, "MESSAGE_LEDGER_LOCK_TIMEOUT_S", 0)

    def deliver(data_root, message_id):
        assert msgledger.find(data_root, message_id) is not None
        with msgledger.editing(data_root):
            return msgledger.claim_codex(data_root, message_id, "some-thread"), ""

    monkeypatch.setattr(msgdeliver, "try_delivery", deliver)
    sent = _send(client, COORD, WORKER, "hello")
    assert sent.status_code == 201, sent.text
    assert "the message ledger is busy" in sent.json()["waiting"]
    assert [row["id"] for row in msgledger.read_rows(root)] == [sent.json()["message"]["id"]]


def test_the_mcp_tools_stamp_the_agent_and_cannot_send_as_the_operator(root: Path, monkeypatch) -> None:
    monkeypatch.setattr(_server.AgentsViaMcp, "_enforced", lambda self: True)
    with TestClient(create_app(data_root=root, watch=False, run_monitor=False)) as c:
        def as_agent(agent: str) -> mcp.Translator:
            tr = mcp.Translator(_Api(c), cwd=str(root))
            monkeypatch.setattr(tr, "identity", lambda: {"project": "alpha", "agent_id": agent})
            return tr

        # (a) What the model sends as its own name is refused, and nothing is
        # written (it used to be written over in silence).
        before = snapshot(root, skip=("logs/",))
        for forged in ({"agent_id": "operator"}, {"from": "operator"}, {"agent_id": "operator", "from": "operator"}):
            with pytest.raises(mcp.ApiError, match="stamped by Slightly Parallel; leave (it|them) out$"):
                as_agent(COORD).call("message", {"to": WORKER, "text": "hello", **forged})
        assert changed(before, snapshot(root, skip=("logs/",))) == []
        # (b) The valid call is stamped with the agent.
        sent = as_agent(COORD).call("message", {"to": WORKER, "text": "hello"})
        assert sent["message"]["from_agent"] == COORD
        got = as_agent(WORKER).call("messages", {})
        assert [m["text"] for m in got["unread"]] == ["hello"] and "reply_to" in got["how_to_reply"]
        assert as_agent(WORKER).call("messages", {})["unread"] == []
        reply = as_agent(WORKER).call("message", {"to": COORD, "text": "hi back", "reply_to": sent["message"]["id"]})
        assert reply["message"]["reply_to"] == sent["message"]["id"]
        # The mark with no agent — a hand-made request as the operator — is refused.
        r = c.post("/api/messages", json={"to": WORKER, "text": "as the operator"},
                   headers={mcp.VIA_HEADER: mcp.VIA_VALUE})
        assert r.status_code == 403 and r.json()["detail"] == MCP_NEEDS_AGENT
        # An agent over plain HTTP, past the translator, is refused too.
        c.cookies.clear()
        r = c.post("/api/messages", json={"to": WORKER, "text": "raw", "agent_id": COORD})
        assert r.status_code == 422
        assert [m["text"] for m in msgledger.read_rows(root)] == ["hello", "hi back"]


def test_the_operator_has_no_inbox(client: TestClient) -> None:
    assert client.post("/api/messages/inbox", json={}).status_code == 422


# ---------------------------------------------------------------------------
# Is the input line empty?
# ---------------------------------------------------------------------------

RULE = "\x1b[38;5;244m" + "─" * 60 + "\x1b[39m"


def _cc(row: str, under: str = RULE, top: str = RULE) -> str:
    return f"history\n{top}\n\x1b[39m❯ {row}\n{under}\n  ⏵⏵ auto mode on\n\n"


@pytest.mark.parametrize("screen, tool, empty", [
    (_cc(""), "claude-code", True),
    (_cc("", top="\x1b[38;5;244m" + "─" * 40 + " chat-name ─\x1b[39m"), "claude-code", True),
    (_cc("half typed"), "claude-code", False),
    (_cc("", under="  second line of input"), "claude-code", False),
    (_cc("\x1b[2mTry \"fix the tests\"\x1b[0m"), "claude-code", True),
    ("Do you want to proceed?\n❯ 1. Yes\n  2. No\n", "claude-code", False),
    ("Do you want to proceed?\n" + RULE + "\n❯ 1. Yes\n" + RULE + "\n", "claude-code", False),
    ("$ ls\n$ \n", "claude-code", False),
    ("\x1b[1;2m› \x1b[0mearlier message\n\n\x1b[1m›\x1b[0m \x1b[2mAsk Codex to do anything\x1b[0m\n\n  \x1b[2mmodel · ~/x\x1b[0m\n",
     "codex", True),
    ("\x1b[1m›\x1b[0m #now half typed\n\n  model · ~/x\n", "codex", False),
    ("\x1b[1m›\x1b[0m \n  a second line\n", "codex", False),
    (_cc(""), "opencode", False),
])
def test_input_line(screen: str, tool: str, empty: bool) -> None:
    assert msgdeliver.input_empty(screen, tool) is empty


@pytest.mark.parametrize("width, draft, empty", [
    (102, " " * 98, True),
    (63, " " * 59, True),
    (102, "\u00a0 ", True),
    (102, "\x1b[2m   \x1b[0m", True),
    (102, "  \n   ", True),
    (102, '  \x1b[2mTry "fix the tests"\x1b[0m ', True),
    (102, "abc", False),
    (102, " x", False),
    (102, " " * 90 + "\x1b[0mx", False),
    (102, " \n   x", False),
    (102, " \n───x", False),
    (102, " \n───", False),
    (102, " \n" + "─" * 102, False),
], ids=["102-column-erase-tail", "63-column-erase-tail", "nbsp", "faint-spaces", "blank-continuation",
        "faint-placeholder", "ordinary-draft", "leading-space", "after-erase-length-spaces", "continuation",
        "rule-like-draft", "short-rule-draft", "full-rule-draft"])
def test_claude_input_ignores_padding_but_not_ordinary_text(width, draft, empty) -> None:
    border = "\x1b[38;5;244m" + "─" * width + "\x1b[39m"
    assert msgdeliver.input_empty(_cc(draft, top=border, under=border), "claude-code") is empty


@pytest.mark.parametrize("screen", [
    _cc("ordinary draft\n" + RULE + "\n❯\u00a0"),
    _cc("").replace("\n\x1b[39m❯", "\n  \x1b[39m❯"),
    _cc("\x1b[2munknown text\x1b[0m"),
    _cc(" \x1b[2munknown text\x1b[0m "),
    _cc('Try "fix the tests"'),
], ids=["two-candidates", "indented", "unknown-faint", "padded-unknown-faint", "ordinary-placeholder-text"])
def test_claude_input_requires_a_single_recognized_composer(screen: str) -> None:
    assert not msgdeliver.input_empty(screen, "claude-code")


# The frames were captured with tmux capture-pane -pe from Claude Code 2.1.333.
# The contextual suggestion uses generic words in place of the live text.
_CLAUDE_COMPOSERS = json.loads(
    (Path(__file__).parent / "fixtures" / "claude_composers.json").read_text(encoding="utf-8")
)


@pytest.mark.parametrize("fixture", _CLAUDE_COMPOSERS, ids=lambda row: row["name"])
def test_claude_composers_captured_in_tmux(fixture):
    screen, column = fixture["screen"], fixture["cursor_column"]
    assert msgdeliver._input_state(screen, "claude-code", cursor_column=column) is fixture["empty"]
    if fixture["empty"]:
        assert msgdeliver._input_state(
            screen, "claude-code", cursor_row=fixture["cursor_row"], cursor_column=column,
        ) is True


def test_claude_contextual_suggestion_needs_cursor_at_input_start():
    screen = next(row["screen"] for row in _CLAUDE_COMPOSERS if row["name"] == "contextual-suggestion")
    assert msgdeliver._input_state(screen, "claude-code", cursor_column=3) is False


# Real colored Codex panes at 63 and 80 columns, with local labels anonymized.
_CODEX_WRAPPED_COMPOSERS = json.loads(
    (Path(__file__).parent / "fixtures" / "codex_composers.json").read_text(encoding="utf-8")
)


@pytest.mark.parametrize("fixture", _CODEX_WRAPPED_COMPOSERS, ids=lambda row: row["name"])
def test_codex_wrapped_status_preserves_empty_composer_proof(fixture):
    screen, column = fixture["screen"], fixture["column"]
    assert msgdeliver._input_state(screen, "codex", cursor_row=0, cursor_column=column) is True
    assert msgdeliver._input_state(screen, "codex", cursor_row=0, cursor_column=column + 1) is False
    for replacement in ("› \n  a multiline draft", "› Ask Codex to do anything"):
        draft = replacement + "\n" + screen.split("\n", 1)[1]
        assert msgdeliver._input_state(draft, "codex", cursor_column=column) is False


_BETWEEN_RULES = json.loads(
    (Path(__file__).parent / "fixtures" / "codex_composer_between_rules.json").read_text(encoding="utf-8"))
_TOP, _COMPOSER, _BOTTOM, _STATUS, _SHORTCUTS = _BETWEEN_RULES["screen"].rstrip("\n").split("\n")
_GREY, _DIM_HINT = "\x1b[38;5;244m", "\x1b[2mAsk Codex to do anything"


def _between_rules(*rows: str, column: int | None = _BETWEEN_RULES["column"]) -> bool | None:
    """What the server says of the screen. It types only when two readings both say "empty": of
    the whole screen, and of the screen from the row above the cursor's. Here the cursor may be
    on any row: True when some row passes both, else the whole screen's answer (never True)."""
    whole = msgdeliver._input_state("\n".join(rows) + "\n", "codex", cursor_column=column)
    for at in range(len(rows)):
        above = 1 if at else 0
        if whole is True and msgdeliver._input_state("\n".join(rows[at - above:]) + "\n", "codex",
                                                     cursor_row=above, cursor_column=column) is True:
            return True
    return whole if whole is not True else None


_SGR = re.compile(r"\x1b\[[0-9;:]*m")


def _visible(raw: str) -> list[tuple[int, bool]]:
    """Where each visible character of a captured row is in the raw text, and whether it is dim."""
    out, dim, k = [], False, 0
    while k < len(raw):
        code = _SGR.match(raw, k)
        if code:
            for part in code.group()[2:-1].split(";") or [""]:
                dim = True if part == "2" else False if part in ("", "0", "22") else dim
            k = code.end()
        else:
            out.append((k, dim))
            k += 1
    return out


def _put(raw: str, column: int, text: str, *, over: bool = False) -> str:
    """The row with ``text`` typed — never dim — at a visible column (``over``: in place of the
    character there). Column len(row) is the row's end."""
    cells = _visible(raw)
    k, dim = cells[column] if column < len(cells) else (len(raw), cells[-1][1] if cells else False)
    return raw[:k] + ("\x1b[22m" + text + "\x1b[2m" if dim else text) + raw[k + (1 if over and column < len(cells) else 0):]


def _cut(raw: str, column: int) -> str:
    """The row cut off on the right after ``column`` visible characters, keeping its escapes up to there."""
    cells = _visible(raw)
    if column >= len(cells):
        return raw
    return raw[:cells[0][0]] if column == 0 else raw[:cells[column - 1][0] + 1]


def _single_edits_of_the_composer_between_rules():
    """Every single edit of the real frame, with whether the frame is still Codex's empty
    composer. Still empty: spaces at the right end of a row, and what Codex itself varies — the
    words of its status (its shape is checked: two spaces in, the " · " of the first row) and the
    gap before the warnings in its shortcuts. Everything else is not empty."""
    frame = [_TOP, _COMPOSER, _BOTTOM, _STATUS, _SHORTCUTS]
    names = ["top rule", "composer", "bottom rule", "status", "shortcuts"]
    texts = [msgdeliver._text(msgdeliver._cells(row)) for row in frame]
    gap = range(texts[4].index("shortcuts") + len("shortcuts"), texts[4].index("⚠") + 1)   # the run of spaces before ⚠
    dot = texts[3].index(" · ")

    def with_row(i: int, row: str) -> tuple[str, ...]:
        return tuple(frame[:i] + [row] + frame[i + 1:])

    for i, name in enumerate(names):
        yield f"{name} deleted", tuple(frame[:i] + frame[i + 1:]), False
        for shift in (1, 2):
            yield f"{name} shifted right by {shift}", with_row(i, " " * shift + frame[i]), False
        for column in range(len(texts[i]) + 1):
            at_end = column == len(texts[i])
            yield (f"{name} cut at {column} with ANSI", with_row(i, _cut(frame[i], column)),
                   at_end or i == 1 and column > msgdeliver._INPUT_START_COLUMN
                   or i == 3 and column >= dot + 3 or i == 4 and column in gap)
            yield (f"{name} cut at {column} without ANSI", with_row(i, texts[i][:column]),
                   at_end and i in (0, 2) or i == 3 and column >= dot + 3)
            yield (f"a space typed into {name} at {column}", with_row(i, _put(frame[i], column, " ")),
                   at_end or i == 3 and column > 2 or i == 4 and column in gap)
            yield (f"x typed into {name} at {column}", with_row(i, _put(frame[i], column, "x")),
                   i == 3 and column >= 2 and column not in (dot + 1, dot + 2))
        for column in range(len(texts[i])):
            yield (f"x over {name} at {column}", with_row(i, _put(frame[i], column, "x", over=True)),
                   i == 3 and column >= 2 and column not in (dot, dot + 1, dot + 2))
            if not texts[i][column].isspace():
                yield (f"a space over {name} at {column}", with_row(i, _put(frame[i], column, " ", over=True)),
                       i == 3 and column > 2 and texts[i][column] != "·"
                       or i == 1 and column == len(texts[i]) - 1)       # the hint is a letter shorter: its words are Codex's
    for k in range(1, len(frame)):
        yield f"the screen cut above row {k}", tuple(frame[k:]), False
        yield f"the screen cut below row {k}", tuple(frame[:k]), False
    for k in range(len(frame) + 1):
        for row, what in (("", "an empty row"), ("   ", "a row of spaces"), ("x", "a row of text")):
            still = k == len(frame) and what == "an empty row" or k == 0     # above the frame is history; an empty row under it is no row
            yield f"{what} put in before row {k}", tuple(frame[:k] + [row] + frame[k:]), still
    yield "the hint not dim", with_row(1, _COMPOSER.replace("\x1b[2m", "")), False
    yield "no hint", with_row(1, _COMPOSER.replace(_DIM_HINT, "")), False
    yield "a dim space before the hint", with_row(1, _COMPOSER.replace(_DIM_HINT, "\x1b[2m Ask Codex to do anything")), False
    yield "a dim tab before the hint", with_row(1, _COMPOSER.replace(_DIM_HINT, "\x1b[2m\tAsk Codex to do anything")), False
    yield "no rule above, all under the composer dim", (_COMPOSER, "\x1b[2m" + "─" * 80, "\x1b[2m  model · ~/x"), False
    yield "no rule above, a dim rule the last row", (_COMPOSER, "\x1b[2m" + "─" * 80), False
    for n in (1, 3, 8, 19):
        yield f"both rules {n} long", (_GREY + "─" * n, _COMPOSER, _GREY + "─" * n, _STATUS, _SHORTCUTS), False
    for ch in ("x", "=", "-", "━", "—", "_"):
        yield f"both rules made of {ch}", (_GREY + ch * 80, _COMPOSER, _GREY + ch * 80, _STATUS, _SHORTCUTS), False
    yield "the status deleted and the shortcuts twice", (_TOP, _COMPOSER, _BOTTOM, _SHORTCUTS, _SHORTCUTS), False


def test_only_the_real_frame_and_its_free_edits_are_an_empty_codex_composer_between_rules():
    """Generated, not chosen: every row deleted, shifted, cut off; a space and a character typed
    into, and over, every column of every row; rows put in between; the hint undimmed. "Empty" is
    said of the frame itself and of the edits that leave it Codex's empty composer, and of no
    other — whichever row the cursor is on. And with the cursor anywhere but the input start, or
    unknown, of none at all."""
    edits = list(_single_edits_of_the_composer_between_rules())
    assert len(edits) > 1000 and len({rows for _, rows, _ in edits}) > 900
    wrong = [name for name, rows, still in edits if (_between_rules(*rows) is True) != still]
    assert not wrong, (len(wrong), wrong[:12])
    for column in (None, 0, 1, 3, 40):
        said = [name for name, rows, _ in edits if _between_rules(*rows, column=column) is True]
        assert not said and _between_rules(_TOP, _COMPOSER, _BOTTOM, _STATUS, _SHORTCUTS, column=column) is not True, (column, said[:5])


def test_codex_empty_composer_between_two_rules_is_empty():
    """Codex 0.177 in a tab with no window attached cannot learn the terminal's background and
    draws its composer between two grey rules (a real pane on a clean home, the path anonymized).
    Empty, the cursor at the input start, Codex's status and shortcuts under it: empty — with
    earlier output above it too."""
    assert "Ask Codex to do anything" in _COMPOSER and set(msgdeliver._text(msgdeliver._cells(_TOP)).strip()) == {"─"}
    assert _between_rules(_TOP, _COMPOSER, _BOTTOM, _STATUS, _SHORTCUTS) is True
    assert _between_rules("earlier output", "", _TOP, _COMPOSER, _BOTTOM, _STATUS, _SHORTCUTS) is True


@pytest.mark.parametrize("rows, column", [
    ((_TOP, _COMPOSER, _BOTTOM, _STATUS, _SHORTCUTS), 3),                                       # the cursor is not at the input start
    ((_TOP, _COMPOSER.replace(_DIM_HINT, "x"), _BOTTOM, _STATUS, _SHORTCUTS), 2),               # one character typed
    ((_TOP, _COMPOSER.replace(_DIM_HINT, "x"), _BOTTOM, _STATUS, _SHORTCUTS), 3),
    ((_TOP, _COMPOSER.replace(_DIM_HINT, "Ask Codex to do anything"), _BOTTOM, _STATUS, _SHORTCUTS), 2),   # the hint's words, typed
    ((_TOP, _COMPOSER + "\x1b[0mx", _BOTTOM, _STATUS, _SHORTCUTS), 2),                           # a character after the hint
    ((_TOP, _COMPOSER.replace(_DIM_HINT, " "), _BOTTOM, _STATUS, _SHORTCUTS), 2),               # a space
    ((_TOP, _COMPOSER.replace(_DIM_HINT, "    "), _BOTTOM, _STATUS, _SHORTCUTS), 2),
    ((_TOP, _COMPOSER.replace(_DIM_HINT, ""), _BOTTOM, _STATUS, _SHORTCUTS), 2),                # no hint and nothing typed: not the empty look
    ((_TOP, _COMPOSER, "\x1b[0m  a second line", _BOTTOM, _STATUS, _SHORTCUTS), 2),              # a second line of a draft
    ((_TOP, _COMPOSER, "\x1b[0m", "  a pasted line", _BOTTOM, _STATUS, _SHORTCUTS), 2),          # a paste under a blank row
    ((_TOP, _COMPOSER.replace(_DIM_HINT, ""), "\x1b[0m  a second line", _BOTTOM, _STATUS, _SHORTCUTS), 2),
    ((_COMPOSER, _BOTTOM, _STATUS, _SHORTCUTS), 2),                                             # one rule, not two: none above
    (("", _COMPOSER, _BOTTOM, _STATUS, _SHORTCUTS), 2),
    (("some text", _COMPOSER, _BOTTOM, _STATUS, _SHORTCUTS), 2),
    ((_TOP, _COMPOSER, _STATUS, _SHORTCUTS), 2),                                                # one rule, not two: none below
    ((_TOP, _COMPOSER, _GREY + "─" * 79, _STATUS, _SHORTCUTS), 2),                              # rules of different lengths
    ((_GREY + "─" * 79, _COMPOSER, _BOTTOM, _STATUS, _SHORTCUTS), 2),
    ((_TOP, _COMPOSER, _GREY + "─" * 40 + " " + "─" * 39, _STATUS, _SHORTCUTS), 2),             # a rule with a gap
    ((_GREY + "─" * 8, _COMPOSER, _GREY + "─" * 8, _STATUS, _SHORTCUTS), 2),                    # short runs of ─: somebody's text
    (("=" * 80, _COMPOSER, "=" * 80, _STATUS, _SHORTCUTS), 2),                                  # twin rows that are not rules
    (("x" * 80, _COMPOSER, "x" * 80, _STATUS, _SHORTCUTS), 2),
    ((_GREY + "┌" + "─" * 78 + "┐", _COMPOSER, _GREY + "└" + "─" * 78 + "┘", _STATUS, _SHORTCUTS), 2),   # another frame
    ((_GREY + "╭" + "─" * 78 + "╮", "│ " + _COMPOSER, _GREY + "╰" + "─" * 78 + "╯", _STATUS, _SHORTCUTS), 2),
    ((_TOP, _COMPOSER, _BOTTOM), 2),                                                            # the screen cut: nothing of Codex under it
    ((_TOP, _COMPOSER, _BOTTOM, _STATUS), 2),
    ((_TOP, _COMPOSER, _BOTTOM, _SHORTCUTS[:30]), 2),
    ((_TOP, _COMPOSER), 2),
    ((_TOP, _COMPOSER, _BOTTOM, "  another program's status", "  q quit · h help"), 2),           # another program with rules like these
    ((_TOP, _COMPOSER, _BOTTOM, _STATUS, "  press ? for shortcuts"), 2),
    ((_TOP, _COMPOSER, _BOTTOM, "not indented · status", _SHORTCUTS), 2),
    ((_TOP, _COMPOSER, _BOTTOM, _STATUS, _SHORTCUTS, "a row under the shortcuts"), 2),
])
def test_codex_composer_between_two_rules_is_never_called_empty_when_anything_differs(rows, column):
    """The error here would be to type over the operator's draft: every look that is not exactly
    the empty one — a character, a space, a second line, a paste, one rule or rules that are not
    twins, another frame, a cut screen, another program's rows — is a draft or unreadable."""
    assert _between_rules(*rows, column=column) is not True


def test_screen_readers_never_raise_on_truncated_or_malformed_frames(tmp_path: Path, monkeypatch) -> None:
    """Truncated prompt rows, unexpected types and internal parse faults never escape screen reading
    or _check: any frame that cannot be parsed refuses typing with WHY_UNREADABLE_INPUT."""
    sid = "t12345678"
    _chat(tmp_path, CODEX, terminal=sid, prompt_hook=True)
    pane = {
        "id": "%1", "session": "$1", "pid": "12345", "fg": "codex",
        "active": "1", "window_active": "1", "linked": "0", "sync": "0",
        "input_off": "0", "in_mode": "0", "dead": "0",
        "cursor_x": "2", "cursor_y": "1", "width": "80",
        "attached": "1", "clients": "",
    }
    state = {"rows": [_TOP, _COMPOSER, _BOTTOM, _STATUS, _SHORTCUTS]}
    monkeypatch.setattr(termlib, "tmux_path", lambda: "/usr/bin/tmux")
    monkeypatch.setattr(termlib, "get", lambda _r, _s: {"id": sid, "backend": "tmux"})
    monkeypatch.setattr(termlib, "operator_editing", lambda _r, _s: False)
    monkeypatch.setattr(msgdeliver, "_pane", lambda _r, _s: pane)
    monkeypatch.setattr(msgdeliver, "occupant_why", lambda _r, _a, _p: "")
    monkeypatch.setattr(msgdeliver, "_clients_owned", lambda _r, _s, _p: True)

    def fake_tmux_read(_root, *args):
        start = int(args[args.index("-S") + 1]) if "-S" in args else 0
        out = "\n".join(state["rows"][max(0, start):]) + "\n"
        return subprocess.CompletedProcess([], 0, out)

    monkeypatch.setattr(termlib, "tmux_read", fake_tmux_read)
    assert msgdeliver._check(tmp_path, CODEX, idle_only=True, terminal_sid=sid) == (sid, pane, "")

    # The critic's R2 frame: composer row truncated to "›" (plain and with ANSI) must refuse, never raise.
    for short in ("›", _cut(_COMPOSER, 1), "", _cut(_COMPOSER, 0)):
        state["rows"] = [_TOP, short, _BOTTOM, _STATUS, _SHORTCUTS]
        assert msgdeliver._check(tmp_path, CODEX, idle_only=True, terminal_sid=sid) == (
            sid, None, msgdeliver.WHY_UNREADABLE_INPUT,
        )
    state["rows"] = [_TOP, "› ", _BOTTOM, _STATUS, _SHORTCUTS]
    assert msgdeliver._check(tmp_path, CODEX, idle_only=True, terminal_sid=sid) == (
        sid, None, msgdeliver.WHY_INPUT,
    )

    # Named parse errors inside _check become WHY_UNREADABLE_INPUT; TmuxError still propagates.
    state["rows"] = [_TOP, _COMPOSER, _BOTTOM, _STATUS, _SHORTCUTS]
    real_input_state = msgdeliver._input_state
    for err in (IndexError("short row"), KeyError("row"), TypeError("bad cell"), ValueError("bad int"), AttributeError("none")):
        monkeypatch.setattr(msgdeliver, "_input_state", lambda *_a, _e=err, **_kw: (_ for _ in ()).throw(_e))
        assert msgdeliver._check(tmp_path, CODEX, idle_only=True, terminal_sid=sid) == (
            sid, None, msgdeliver.WHY_UNREADABLE_INPUT,
        )
    monkeypatch.setattr(msgdeliver, "_input_state", real_input_state)
    monkeypatch.setattr(termlib, "tmux_read", lambda *_a, **_kw: (_ for _ in ()).throw(termlib.TmuxError("tmux timeout")))
    with pytest.raises(termlib.TmuxError):
        msgdeliver._check(tmp_path, CODEX, idle_only=True, terminal_sid=sid)

    # Unexpected argument types across screen readers never raise and never authorize typing.
    for bad in (None, 123, b"bytes", ["lines"]):
        for tool in msgdeliver.TOOLS:
            assert msgdeliver._input_state(bad, tool) is None  # type: ignore[arg-type]
            assert msgdeliver.input_empty(bad, tool) is False  # type: ignore[arg-type]
            assert msgdeliver.draft_matches(bad, tool, 1, 5, "abc") is False  # type: ignore[arg-type]
            assert msgdeliver._framed_draft_frame(bad, 2, 1, tool=tool) == ""  # type: ignore[arg-type]
        assert msgdeliver._opencode_draft_frame(bad, 5, 1) == ""  # type: ignore[arg-type]
        assert msgdeliver._antigravity_modal(bad) is None  # type: ignore[arg-type]
        assert msgdeliver._antigravity_busy(bad) is False  # type: ignore[arg-type]
        assert msgdeliver._antigravity_error(bad) == ""  # type: ignore[arg-type]
        assert msgdeliver._opencode_busy(bad) is False  # type: ignore[arg-type]
    for bad_cursor in ("2", True, False, 1.5):
        for tool in msgdeliver.TOOLS:
            assert msgdeliver._input_state(_BETWEEN_RULES["screen"], tool, cursor_column=bad_cursor) is None  # type: ignore[arg-type]
            assert msgdeliver._input_state(_BETWEEN_RULES["screen"], tool, cursor_row=bad_cursor) is None  # type: ignore[arg-type]

    # Right-truncation at every column (with ANSI and without) across neighboring screen readers never raises.
    samples = [
        *[(row["screen"], "claude-code") for row in _CLAUDE_COMPOSERS],
        *[(row["screen"], "codex") for row in _CODEX_WRAPPED_COMPOSERS],
        ("history\n" + "─" * 40 + "\n> \x1b[2mAsk anything\x1b[0m\n" + "─" * 40 + "\n  Gemini 4 · ? for shortcuts\n", "antigravity"),
        ("Requesting permission for: ls\n> 1. Yes\n  2. No\n↑/↓ Navigate · esc to cancel\n", "antigravity"),
        ("─" * 30 + "\nHow was this?\n[1] Good  [2] Fine  [0] Skip\n" + "─" * 30 + "\n? for shortcuts\n", "antigravity"),
        ("  ┃  \x1b[2mAsk anything...\x1b[0m\n  ┃  build · gpt-5\n  ╹" + "▀" * 30 + "\n", "opencode"),
    ]
    for sample, tool in samples:
        lines = sample.rstrip("\n").split("\n")
        for i, line in enumerate(lines):
            plain = msgdeliver._text(msgdeliver._cells(line))
            for col in range(len(plain) + 1):
                for cut_line in (_cut(line, col), plain[:col]):
                    frame = "\n".join(lines[:i] + [cut_line] + lines[i + 1:]) + "\n"
                    assert msgdeliver._input_state(frame, tool, cursor_row=i, cursor_column=2) in (True, False, None)
                    assert isinstance(msgdeliver.draft_matches(frame, tool, i, 5, "abc", reject_stash=True), bool)
                    assert isinstance(msgdeliver._framed_draft_frame(frame, 2, i, tool=tool), str)
                    assert isinstance(msgdeliver._opencode_draft_frame(frame, 5, i), str)
                    assert msgdeliver._antigravity_modal(frame) is None or len(msgdeliver._antigravity_modal(frame) or ()) == 2
                    assert isinstance(msgdeliver._antigravity_error(frame), str)


@pytest.mark.parametrize("screen", [
    "›    \n\n  \x1b[2mmodel · ~/x\x1b[0m\n",
    "› \n    \n  \x1b[2mmodel · ~/x\x1b[0m\n",
    "› \n    \n",
], ids=["first-line", "continuation", "last-line"])
def test_codex_whitespace_drafts_are_not_ready_even_without_recent_typing(screen) -> None:
    assert not msgdeliver.input_empty(screen, "codex")


def test_without_a_live_terminal_the_message_waits(root: Path) -> None:
    row = msgledger.add(root, project="alpha", from_agent=COORD, to_agent=WORKER, text="x")
    typed, why = msgdeliver.try_terminal(root, row["id"])
    assert not typed and why
    assert msgledger.find(root, row["id"])["delivered_via"] == ""  # type: ignore[index]


# ---------------------------------------------------------------------------
# Into a real terminal (a sandbox tmux of the test's own data root)
# ---------------------------------------------------------------------------


@pytest.fixture()
def term(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SHELL", "/bin/sh")
    root = tmp_path / "data"
    (root / "projects" / "alpha").mkdir(parents=True)
    work = tmp_path / "work"
    work.mkdir()
    (root / "integrations.csv").write_text(f"project,path\nalpha,{work}\n", encoding="utf-8")
    for a in (COORD, WORKER):
        _chat(root, a)
    with TestClient(create_app(data_root=root, watch=False, run_monitor=False)) as c:
        assert c.post("/api/settings", json={"values": {"terminal.enabled": True}}).status_code == 200
        yield c, root, work
    termlib.tmux(root, "kill-server")


def _crumb(root: Path, agent: str) -> Path:
    return root / ".sessions" / "f0f0f0f0f0f0" / f"{agent}.json"


def _fake_cmd(root: Path, work: Path, agent: str, typed: str = "") -> tuple[str, Path]:
    """The command that starts the fake agent for ``agent``, writing the
    breadcrumb its capture hook would (the processes above it)."""
    log = work / f"{agent}.log"
    env = f"SP_FAKE_CRUMB={shlex.quote(str(_crumb(root, agent)))} SP_FAKE_AGENT={agent} "
    tool = "codex" if agent.startswith("codex-") else "claude-code"
    return env + " ".join(shlex.quote(x) for x in (sys.executable, str(FAKE), str(log), tool, typed)), log


def _ready(root: Path, sid: str, agent: str = "") -> None:
    deadline = time.time() + 60  # only a hang: a loaded machine starts Python in seconds
    while time.time() < deadline:
        if "fake agent ready" in termlib.capture(root, sid)["text"] and (not agent or _crumb(root, agent).exists()):
            return
        time.sleep(0.1)
    raise AssertionError(f"the fake agent did not start: {termlib.capture(root, sid)['text']!r}")


def _fake_agent(c: TestClient, root: Path, work: Path, agent: str, typed: str = "") -> tuple[str, Path]:
    cmd, log = _fake_cmd(root, work, agent, typed)
    got = c.post("/api/terminal/sessions", json={"kind": "shell", "project": "alpha", "command": cmd, "label": agent})
    assert got.status_code == 201, got.text
    sid = got.json()["session"]["id"]
    _chat(root, agent, terminal=sid)
    termlib._link_cache = (None, 0.0, {})  # the hook just wrote the link
    _ready(root, sid)
    return sid, log


def _logged(log: Path, want: int, wait: float = 5.0) -> list[str]:
    deadline = time.time() + wait
    lines: list[str] = []
    while time.time() < deadline:
        lines = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
        if len(lines) >= want:
            break
        time.sleep(0.1)
    return lines


@needs_tmux
def test_typed_into_the_live_terminal_once_with_its_marker(term) -> None:
    c, root, work = term
    _, log = _fake_agent(c, root, work, WORKER)
    r = _send(c, COORD, WORKER, "look at the lock\n" + "details " * 300 + "#task")
    assert r.status_code == 201 and r.json()["typed"] and r.json()["delivered_via"] == "terminal", r.text
    m = r.json()["message"]
    lines = _logged(log, 1)
    assert lines == [msgledger.wake_text(m)]
    assert msgdeliver.retry_waiting(root) == 0
    time.sleep(0.5)
    assert _logged(log, 2, wait=0.5) == lines


@needs_tmux
def test_not_typed_over_the_operators_half_typed_line(term) -> None:
    c, root, work = term
    sid, log = _fake_agent(c, root, work, WORKER, typed="half typed")
    before = termlib.capture(root, sid)["text"]
    r = _send(c, COORD, WORKER, "wait for the line")
    assert r.status_code == 201 and not r.json()["typed"] and r.json()["delivered_via"] == ""
    assert "input line" in r.json()["waiting"]
    [waiting] = c.get("/api/messages/waiting").json()["messages"]
    assert waiting["id"] == r.json()["message"]["id"] and waiting["reason"] == "draft"
    assert msgdeliver.retry_waiting(root) == 0
    assert not log.exists()
    assert termlib.capture(root, sid)["text"] == before
    # The operator clears the line: the next round types it, once.
    Path(str(log) + ".clear").write_text("", encoding="utf-8")
    deadline = time.time() + 5
    typed = 0
    while time.time() < deadline and not typed:
        time.sleep(0.3)
        typed = msgdeliver.retry_waiting(root)
    assert typed == 1
    lines = _logged(log, 1)
    assert lines == [msgledger.wake_text(r.json()["message"])]
    assert msgdeliver.retry_waiting(root) == 0
    assert c.get("/api/messages/waiting").json()["total"] == 0


@pytest.fixture()
def held_tab_walk(monkeypatch):
    """Reading every tab and its processes never ends until ``release``: a busy server."""
    from threading import Event

    entered, release = Event(), Event()
    real = termlib.listing

    def listing(*args, **kwargs):
        entered.set()
        assert release.wait(30)
        return real(*args, **kwargs)

    yield lambda: monkeypatch.setattr(termlib, "listing", listing), entered, release
    release.set()


@needs_tmux
def test_typing_to_a_working_agent_never_waits_for_the_tab_walk(term, held_tab_walk) -> None:
    """22 Dec: one Latin letter typed while the agent worked looked for a missed
    Stop in every tab, under the lock the next keys wait for: up to 72 seconds."""
    hold, _entered, release = held_tab_walk
    c, root, work = term
    sid, log = _fake_agent(c, root, work, WORKER)
    _chat(root, WORKER, terminal=sid, pending_turn=1, pending_started="2026-11-19T10:00:00")
    token = c.get("/api/terminal/state").json()["token"]
    with c.websocket_connect(f"/ws/terminal/{sid}?token={token}") as ws:
        ws.receive_bytes()
        hold()
        try:
            for key in ("a", "б", "1", "в", "\r"):
                ws.send_json({"type": "input", "data": key, "typed": True})
            assert _logged(log, 1) == ["aб1в"]
        finally:
            release.set()


@needs_tmux
def test_typing_never_waits_while_a_saved_draft_looks_for_a_missed_stop(term, held_tab_walk) -> None:
    hold, entered, release = held_tab_walk
    c, root, work = term
    sid, _log = _fake_agent(c, root, work, WORKER)
    _chat(root, WORKER, terminal=sid, pending_turn=1, pending_started="2026-11-19T10:00:00")
    pane = msgdeliver._pane(root, sid)
    assert pane is not None
    draft = draftdelivery.Candidate(WORKER, "claude-code", draftdelivery.pane_identity(pane), 0, "kept draft", 0)
    draftdelivery.save(root, sid, draft, pane, method="screen")
    hold()
    with ThreadPoolExecutor(max_workers=2) as pool:
        restoring = pool.submit(msgdeliver.restore_draft, root, sid)
        try:
            assert entered.wait(5)
            typed = pool.submit(termlib.write_operator, root, sid, lambda _data: "written", "б".encode())
            assert typed.result(timeout=5) == "written"
        finally:
            release.set()
        assert restoring.result(timeout=30) is False
    assert draftdelivery.saved(root, sid)["text"] == "kept draft"


@needs_tmux
@pytest.mark.parametrize("draft", ["", "half typed"], ids=["typed", "refused"])
def test_a_send_reads_one_process_table_for_all_tabs(term, monkeypatch, draft) -> None:
    """The check for a missed Stop and the reason of a refused send each list
    every tab; walking the machine's processes once per tab held a send for seconds."""
    import psutil

    from backend import terminal_limit

    c, root, work = term
    _fake_agent(c, root, work, COORD)
    sid, _ = _fake_agent(c, root, work, WORKER, typed=draft)
    _chat(root, WORKER, terminal=sid, pending_turn=1, pending_started="2026-11-19T10:00:00")
    walks, tables, listings = [], [], []
    children, table, listing = psutil.Process.children, terminal_limit._process_parents, termlib.listing

    def seen(calls, real):
        def call(*args, **kwargs):
            calls.append(1)
            return real(*args, **kwargs)
        return call

    monkeypatch.setattr(psutil.Process, "children", seen(walks, children))
    monkeypatch.setattr(terminal_limit, "_process_parents", seen(tables, table))
    monkeypatch.setattr(termlib, "listing", seen(listings, listing))
    sent = _send(c, COORD, WORKER, "look")
    assert sent.status_code == 201 and sent.json()["typed"] is not bool(draft), sent.text
    assert sent.json()["message"]["wait_reason"] == ("draft" if draft else "")
    assert len(listings) == 2 and len(tables) == 2 and not walks


@needs_tmux
def test_a_shell_in_front_gets_nothing(term) -> None:
    c, root, work = term
    got = c.post("/api/terminal/sessions", json={"kind": "shell", "project": "alpha", "label": "sh"})
    sid = got.json()["session"]["id"]
    _chat(root, WORKER, terminal=sid)
    termlib._link_cache = (None, 0.0, {})
    time.sleep(0.5)
    r = _send(c, COORD, WORKER, "echo pwned")
    assert not r.json()["typed"] and "shell" in r.json()["waiting"]


OLD = "cc-01d0c4a1"


@needs_tmux
def test_a_chat_whose_hook_runs_elsewhere_gets_nothing_typed_in_the_terminal_its_meta_names(term) -> None:
    """19 Nov: Codex's shared app-server daemon, started in one terminal, ran
    the hooks of every Codex chat, so each chat's meta named that terminal.
    A message for the chat seen last was typed into the pane where another
    chat ran. The chat's breadcrumb (its hook's processes) does not hold the
    pane's shell: nothing is typed, and the hook hands the message over."""
    c, root, work = term
    sid, log = _fake_agent(c, root, work, WORKER)
    # The other chat: its hook ran under a process outside the pane (this
    # test's own chain stands for the daemon), its meta names the same
    # terminal and was active last.
    import os
    from backend.hookshared import ancestors
    _crumb(root, OLD).write_text(json.dumps({"agent_id": OLD, "session_id": OLD, "at": time.time(),
                                             "pids": [os.getpid(), *ancestors()]}), encoding="utf-8")
    _chat(root, OLD, terminal=sid, last_active="2099-01-01T00:00:00")
    termlib._link_cache = (None, 0.0, {})
    r = _send(c, COORD, OLD, "for the old chat")
    assert r.status_code == 201 and not r.json()["typed"] and r.json()["delivered_via"] == "", r.text
    assert "does not run in this terminal" in r.json()["waiting"]
    assert msgdeliver.retry_waiting(root) == 0
    time.sleep(0.5)
    assert not log.exists()
    got = msgledger.claim_for_hook(root, OLD)
    assert [m["text"] for m in got] == ["for the old chat"] and got[0]["delivered_via"] == "hook"
    # The chat that does run there still gets its own.
    r = _send(c, COORD, WORKER, "for the one in the pane")
    assert r.json()["typed"], r.text
    assert _logged(log, 1) == [msgledger.wake_text(r.json()["message"])]


@needs_tmux
def test_a_terminal_reused_by_a_newer_chat_gets_nothing_for_the_old_one(term) -> None:
    c, root, work = term
    got = c.post("/api/terminal/sessions", json={"kind": "shell", "project": "alpha", "label": "reused"})
    sid = got.json()["session"]["id"]
    target = termlib.PREFIX + sid
    termlib.wait_for_prompt(root, sid)
    old_cmd, old_log = _fake_cmd(root, work, OLD)
    termlib.tmux(root, "send-keys", "-t", target, "-l", old_cmd)
    termlib.tmux(root, "send-keys", "-t", target, "Enter")
    _ready(root, sid)
    # The old chat quits (end of input) and a new one starts in the same shell.
    termlib.tmux(root, "send-keys", "-t", target, "C-d")
    new_cmd, new_log = _fake_cmd(root, work, WORKER)
    deadline = time.time() + 5
    while time.time() < deadline and msgdeliver._pane(root, sid)["fg"] not in termlib.SHELLS:  # type: ignore[index]
        time.sleep(0.1)
    termlib.tmux(root, "send-keys", "-t", target, "-l", new_cmd)
    termlib.tmux(root, "send-keys", "-t", target, "Enter")
    _ready(root, sid, WORKER)
    # Both metas name the terminal; the old one even looks the newest.
    _chat(root, WORKER, terminal=sid)
    _chat(root, OLD, terminal=sid, last_active="2099-01-01T00:00:00")
    termlib._link_cache = (None, 0.0, {})
    r = _send(c, COORD, OLD, "for the old chat")
    assert not r.json()["typed"] and r.json()["delivered_via"] == "", r.text
    assert "has quit" in r.json()["waiting"]
    assert msgdeliver.retry_waiting(root) == 0
    time.sleep(0.5)
    assert not new_log.exists() and not old_log.exists()
    r = _send(c, COORD, WORKER, "for the new chat")
    assert r.json()["typed"], r.text
    assert _logged(new_log, 1) == [msgledger.wake_text(r.json()["message"])]
    assert [m["text"] for m in msgledger.claim_for_hook(root, OLD)] == ["for the old chat"]


def test_two_chats_in_one_program_the_newer_one_holds_the_pane(root: Path) -> None:
    """A /clear or a resume inside one running program: the chat that
    prompted from it last is the one there."""
    import os
    from backend.hookshared import ancestors
    chain = ancestors()
    pane = chain[0]  # this test's parent stands for the pane's shell
    me = os.getpid()
    for agent, at in ((OLD, time.time() - 5), (WORKER, time.time())):
        _crumb(root, agent).parent.mkdir(parents=True, exist_ok=True)
        _crumb(root, agent).write_text(json.dumps({"agent_id": agent, "at": at, "pids": [99999999, me, *chain]}),
                                       encoding="utf-8")
    assert msgdeliver.occupant_why(root, WORKER, pane) == ""
    assert "newer chat" in msgdeliver.occupant_why(root, OLD, pane)
    assert "no breadcrumb" in msgdeliver.occupant_why(root, COORD, pane)


def test_ledger_reads_see_every_change_and_hand_out_their_own_rows(tmp_path):
    row = msgledger.add(tmp_path, project="alpha", from_agent="cc-aaaa0001", to_agent="cc-bbbb0002", text="first")
    path = msgledger.ledger_path(tmp_path)
    got = msgledger.read_rows(tmp_path)
    assert [r["text"] for r in got] == ["first"]
    got[0]["text"] = "changed by a caller"
    got.append({"id": "msg_extra"})
    assert [r["text"] for r in msgledger.read_rows(tmp_path)] == ["first"]

    with msgledger.editing(tmp_path) as rows:
        rows[0]["text"] = "secnd"
    assert [r["text"] for r in msgledger.read_rows(tmp_path)] == ["secnd"]
    assert msgledger.find(tmp_path, row["id"])["text"] == "secnd"
    path.unlink()
    assert msgledger.read_rows(tmp_path) == []


def test_a_damaged_ledger_refuses_edits_and_recovers_after_restore(tmp_path):
    msgledger.add(tmp_path, project="alpha", from_agent=COORD, to_agent=WORKER, text="kept")
    path = msgledger.ledger_path(tmp_path)
    good = path.read_bytes()
    path.write_bytes(b"bad header" * 50)
    for _ in range(2):
        with pytest.raises(msgledger.LedgerDamaged):
            msgledger.add(tmp_path, project="alpha", from_agent=COORD, to_agent=WORKER, text="refused")
        with pytest.raises(msgledger.LedgerDamaged):
            msgledger.find(tmp_path, "msg_0000dead", for_write=True)
    path.write_bytes(good)
    assert [r["text"] for r in msgledger.read_rows(tmp_path)] == ["kept"]


def test_a_chat_with_nothing_overdue_reads_the_wait_notices_without_the_ledger_lock(root, monkeypatch):
    """Every prompt and Stop asks for overdue sends; with none due the
    answer comes without waiting for the ledger's lock, which the server's
    sends need. A due one is still claimed under the lock."""
    from backend import hookshared

    monkeypatch.setenv("SP_NOW", "2026-11-28T10:00:00")
    row = msgledger.add(root, project="alpha", from_agent=COORD, to_agent="cc-bbbb0002", text="body")
    path = msgledger.ledger_path(root)
    before = path.read_bytes()
    with hookshared.locked(path, timeout_s=None) as held:
        assert held
        started = time.monotonic()
        assert msgledger.claim_wait_notices(root, COORD) == []
        assert msgledger.claim_wait_notices(root, "cc-bbbb0002") == []
        assert time.monotonic() - started < msgledger.MESSAGE_LEDGER_LOCK_TIMEOUT_S
    assert path.read_bytes() == before
    monkeypatch.setenv("SP_NOW", "2026-11-28T10:06:00")
    assert [r["id"] for r in msgledger.claim_wait_notices(root, COORD)] == [row["id"]]
    assert msgledger.claim_wait_notices(root, COORD) == []


def test_a_damaged_ledger_is_still_reported_to_a_chat_with_nothing_overdue(root, monkeypatch):
    msgledger.add(root, project="alpha", from_agent=COORD, to_agent=WORKER, text="body")
    msgledger.ledger_path(root).write_bytes(b"invalid database header" * 100)
    with pytest.raises(msgledger.LedgerDamaged):
        msgledger.claim_wait_notices(root, COORD)


@pytest.mark.parametrize(("agent", "why", "reason"), [
    ("cc-bbbb0002", "this message already has a terminal send", "unsafe"),
    ("cc-bbbb0002", "tmux did not confirm the submission", "unsafe"),
    ("cc-bbbb0002", msgdeliver.WHY_NO_TERMINAL, "terminal"),
    ("codex-bbbb0002", "local Unix socket unavailable", "codex_offline"),
])
def test_the_delivery_measurement_names_the_reason_of_the_recipients_kind(tmp_path, monkeypatch, agent, why, reason):
    from backend import ultralog

    row = msgledger.add(tmp_path, project="alpha", from_agent=COORD, to_agent=agent, text="body")
    events: list[dict[str, Any]] = []
    monkeypatch.setattr(ultralog, "enabled", lambda: True)
    monkeypatch.setattr(ultralog, "emit", lambda kind, **fields: events.append({"kind": kind, **fields}))
    monkeypatch.setattr(termlib, "startup_for_agent", lambda *_: False)
    monkeypatch.setattr(msgdeliver, "try_terminal", lambda *_: (False, why))
    monkeypatch.setattr(msgdeliver.codexdelivery, "try_delivery", lambda *_: (False, why))
    assert msgdeliver.try_delivery(tmp_path, row["id"]) == (False, why)
    assert [(e["kind"], e["delivered"], e["reason"]) for e in events] == [("delivery", False, reason)]


def test_a_delivery_attempt_says_where_its_time_went(tmp_path, monkeypatch):
    """The measurement log's delivery event names its stages; a stage inside
    another counts once, and the stages add up to the attempt. A clock of
    the test's own: what is checked is what was measured, not how long the
    machine took."""
    from backend import ultralog

    row = msgledger.add(tmp_path, project="alpha", from_agent=COORD, to_agent="cc-bbbb0002", text="body")
    events: list[dict[str, Any]] = []
    now = [1000.0]

    def wait(seconds: float) -> None:
        now[0] += seconds
    monkeypatch.setattr(time, "perf_counter", lambda: now[0])
    monkeypatch.setattr(ultralog, "enabled", lambda: True)
    monkeypatch.setattr(ultralog, "emit", lambda kind, **fields: events.append({"kind": kind, **fields}))
    monkeypatch.setattr(termlib, "startup_for_agent", lambda *_: (wait(0.02), False)[1])

    def in_pane(root, msg_id):
        with msgdeliver._stage("check"):
            wait(0.03)
            with msgdeliver._stage("tmux"):
                wait(0.01)
        wait(0.005)          # inside the attempt, in no stage
        return False, msgdeliver.WHY_NO_TERMINAL
    monkeypatch.setattr(msgdeliver, "try_terminal", in_pane)
    msgdeliver.try_delivery(tmp_path, row["id"])
    (event,) = [e for e in events if e["kind"] == "delivery"]
    stages = event["stages"]
    assert stages["startup"] == pytest.approx(20) and stages["check"] == pytest.approx(30)
    assert stages["tmux"] == pytest.approx(10) and stages["other"] == pytest.approx(5)
    assert "ledger" in stages
    assert sum(stages.values()) == pytest.approx(event["ms"]) and event["ms"] == pytest.approx(65)
    # Outside a measured attempt a stage records nothing.
    with msgdeliver._stage("check"):
        pass
    assert getattr(msgdeliver._stages, "record", None) is None


def test_a_delivery_attempt_splits_the_ledger_into_lock_read_and_write(tmp_path, monkeypatch):
    """Inside the ledger stage: waiting for its lock, reading it and writing
    it back are stages of their own, each counted once."""
    from backend import ultralog

    row = msgledger.add(tmp_path, project="alpha", from_agent=COORD, to_agent="cc-bbbb0002", text="body")
    events: list[dict[str, Any]] = []
    monkeypatch.setattr(ultralog, "enabled", lambda: True)
    monkeypatch.setattr(ultralog, "emit", lambda kind, **fields: events.append({"kind": kind, **fields}))
    monkeypatch.setattr(termlib, "startup_for_agent", lambda *_: False)

    def in_pane(root, msg_id):
        with msgdeliver._stage("ledger"), msgledger.editing(root) as rows:
            rows[0]["wait_reason"] = "busy"
        return False, msgdeliver.WHY_NO_TERMINAL
    monkeypatch.setattr(msgdeliver, "try_terminal", in_pane)
    msgdeliver.try_delivery(tmp_path, row["id"])
    (event,) = [e for e in events if e["kind"] == "delivery"]
    stages = event["stages"]
    assert {"ledger_lock", "ledger_read", "ledger_write"} <= set(stages)
    assert all(v >= 0 for v in stages.values())
    assert sum(stages.values()) == pytest.approx(event["ms"], abs=1)
    # Outside a measured attempt (a hook, the MCP server) nothing is recorded.
    with msgledger.editing(tmp_path) as rows:
        rows[0]["wait_reason"] = ""
    assert getattr(msgdeliver._stages, "record", None) is None


class _PaneDelivery:
    """A real ledger, a pane that is free, tmux and the paste observed."""

    SID = "t0000aaaa"
    PANE = {"id": "%1", "session": "$1", "pid": "1", "fg": "claude", "clients": ""}

    def __init__(self, root: Path, monkeypatch: Any):
        self.root = root
        self.steps: list[str] = []
        self.row = msgledger.add(root, project="alpha", from_agent=COORD, to_agent=WORKER, text="body")
        real_write = msgledger._update

        def write(db, mine, changes):
            if not changes:
                return
            self.steps.append(f"write:{mine['terminal_state'] or mine['delivered_via'] or '-'}")
            real_write(db, mine, changes)

        def tmux(_root, op, *args, **_kw):
            self.steps.append(op)
            return subprocess.CompletedProcess([op], 1 if op == self.fail_op else 0, "", "")

        def submit(_root, sid, pinned, agent, buf):
            self.steps.append(f"paste:{self.state()}")
            return self.submit_result()
        self.fail_op = ""
        self.submit_result: Any = lambda: (True, "")
        monkeypatch.setattr(msgledger, "_update", write)
        monkeypatch.setattr(termlib, "tmux", tmux)
        monkeypatch.setattr(msgdeliver, "_check", lambda *_, **__: (self.SID, self.PANE, ""))
        monkeypatch.setattr(msgdeliver, "_submit_checked", submit)

    def state(self) -> str:
        row = msgledger.find(self.root, self.row["id"])
        return row["terminal_state"] or row["delivered_via"] or "-"

    def attempt(self) -> tuple[bool, str]:
        return msgdeliver._try_in_pane(self.root, self.SID, self.row["id"])


def test_a_terminal_send_writes_the_ledger_twice_and_marks_it_unsafe_before_the_paste(tmp_path, monkeypatch):
    d = _PaneDelivery(tmp_path, monkeypatch)
    assert d.attempt() == (True, "")
    # The text into a tmux buffer (no input reaches the pane), one write that
    # claims the message and marks a resend unsafe, the paste, the delivery.
    assert d.steps == ["load-buffer", "write:sending", "paste:sending", "write:terminal"]
    assert msgledger.find(tmp_path, d.row["id"])["delivered_via"] == "terminal"


def test_a_send_cut_off_after_the_claim_is_never_typed_twice(tmp_path, monkeypatch):
    d = _PaneDelivery(tmp_path, monkeypatch)

    def die():
        raise KeyboardInterrupt  # the server stops while the paste is under way
    d.submit_result = die
    with pytest.raises(KeyboardInterrupt):
        d.attempt()
    assert d.state() == "sending"
    d.steps.clear()
    d.submit_result = lambda: (True, "")
    assert d.attempt()[0] is False
    assert not [s for s in d.steps if s.startswith("paste")], "a possibly typed message was typed again"
    assert d.state() == "uncertain"


def test_a_send_cut_off_before_the_claim_leaves_the_message_to_retry(tmp_path, monkeypatch):
    d = _PaneDelivery(tmp_path, monkeypatch)
    real_claim = msgledger.claim_terminal

    def die(*_a, **_k):
        raise KeyboardInterrupt  # the server stops right after loading the buffer
    monkeypatch.setattr(msgledger, "claim_terminal", die)
    with pytest.raises(KeyboardInterrupt):
        d.attempt()
    assert d.state() == "-" and not [s for s in d.steps if s.startswith("write")]
    monkeypatch.setattr(msgledger, "claim_terminal", real_claim)
    d.steps.clear()
    assert d.attempt() == (True, "")
    assert d.steps == ["load-buffer", "write:sending", "paste:sending", "write:terminal"]


def test_a_buffer_that_cannot_be_loaded_writes_nothing(tmp_path, monkeypatch):
    d = _PaneDelivery(tmp_path, monkeypatch)
    d.fail_op = "load-buffer"
    ok, _why = d.attempt()
    assert ok is False and d.steps == ["load-buffer"] and d.state() == "-"


def test_a_refused_paste_returns_the_claim_for_a_retry(tmp_path, monkeypatch):
    d = _PaneDelivery(tmp_path, monkeypatch)
    d.submit_result = lambda: (False, "the input line changed")
    assert d.attempt() == (False, "the input line changed")
    assert d.steps == ["load-buffer", "write:sending", "paste:sending", "write:-", "delete-buffer"]
    assert d.state() == "-" and msgledger.retryable(msgledger.find(tmp_path, d.row["id"]))


def test_a_recipient_failing_the_same_way_is_retried_at_most_every_backoff(tmp_path, monkeypatch):
    """Five rounds in a row with the same reason: the loop then tries that
    recipient once per BACKOFF_SECONDS; a success, another reason or a
    message typed when sent restores the usual rhythm. Other recipients
    are not held back."""
    from backend import draftdelivery

    msgdeliver._backoff.clear()
    stuck, other = "cc-bbbb0002", "cc-cccc0003"
    for text in ("one", "two"):
        msgledger.add(tmp_path, project="alpha", from_agent=COORD, to_agent=stuck, text=text)
    msgledger.add(tmp_path, project="alpha", from_agent=COORD, to_agent=other, text="three")
    by_id = {r["id"]: r["to_agent"] for r in msgledger.read_rows(tmp_path)}
    calls: list[str] = []
    answer = {stuck: (False, msgdeliver.WHY_FOREIGN), other: (False, msgdeliver.WHY_FOREIGN)}
    monkeypatch.setattr(draftdelivery, "awaiting_automatic_restore", lambda *_: [])
    monkeypatch.setattr(msgdeliver, "try_delivery",
                        lambda root, msg_id: calls.append(by_id[msg_id]) or answer[by_id[msg_id]])
    clock = [1000.0]
    monkeypatch.setattr(msgdeliver.time, "monotonic", lambda: clock[0])

    def round_at(t: float) -> list[str]:
        clock[0] = 1000.0 + t
        calls.clear()
        msgdeliver.retry_waiting(tmp_path)
        return sorted(calls)

    for n in range(msgdeliver.BACKOFF_AFTER):
        assert round_at(3 * n) == [stuck, stuck, other]
    # After five failing rounds both recipients are held back, each on its own.
    assert round_at(15) == []
    assert round_at(12 + msgdeliver.BACKOFF_SECONDS - 1) == []
    assert round_at(12 + msgdeliver.BACKOFF_SECONDS) == [stuck, stuck, other]
    assert round_at(12 + msgdeliver.BACKOFF_SECONDS + 3) == []
    # Another reason starts the count again.
    answer[stuck] = (False, msgdeliver.WHY_BUSY)
    assert round_at(12 + 2 * msgdeliver.BACKOFF_SECONDS) == [stuck, stuck, other]
    assert round_at(12 + 2 * msgdeliver.BACKOFF_SECONDS + 3) == [stuck, stuck]
    # A success restores the rhythm at once.
    answer[stuck] = (True, "")
    assert round_at(12 + 2 * msgdeliver.BACKOFF_SECONDS + 6) == [stuck, stuck]
    assert round_at(12 + 2 * msgdeliver.BACKOFF_SECONDS + 9) == [stuck, stuck]
    # A message typed when it was sent ends the hold too.
    msgdeliver.clear_backoff(tmp_path, other)
    assert other in round_at(12 + 2 * msgdeliver.BACKOFF_SECONDS + 12)
    msgdeliver._backoff.clear()


def test_an_old_failure_streak_does_not_hold_back_a_new_message(tmp_path, monkeypatch):
    """A streak counted on messages that later went another way (a Stop
    hook) does not hold back the next message: it gets the full five rounds."""
    clock = [1000.0]
    monkeypatch.setattr(msgdeliver.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(msgdeliver, "_backoff", {})
    monkeypatch.setattr(msgdeliver.draftdelivery, "awaiting_automatic_restore", lambda *_: [])
    tries = []
    outcome = [(False, msgdeliver.WHY_WORKING)]
    monkeypatch.setattr(msgdeliver, "try_delivery", lambda root, mid: (tries.append(mid), outcome[0])[1])
    msgledger.add(tmp_path, project="alpha", from_agent="cc-aaaa0001", to_agent="cc-bbbb0002", text="one")
    for _ in range(6):
        msgdeliver.retry_waiting(tmp_path)
        clock[0] += 3
    # The message reaches the chat another way (its Stop hook): the loop never sees a success.
    with msgledger.editing(tmp_path) as rows:
        for r in rows:
            r["delivered_via"] = "stop"
    clock[0] += 3600
    msgdeliver.retry_waiting(tmp_path)
    msgledger.add(tmp_path, project="alpha", from_agent="cc-aaaa0001", to_agent="cc-bbbb0002", text="two")
    tries.clear()
    for _ in range(5):
        msgdeliver.retry_waiting(tmp_path)
        clock[0] += 3
    assert len(tries) == 5


@pytest.mark.parametrize("why", [msgdeliver.WHY_INPUT, msgdeliver.WHY_COPY_MODE])
def test_a_line_the_person_clears_never_holds_a_message_back(tmp_path, monkeypatch, why):
    """A half-typed line or copy mode: tried every round however long it
    lasts, so the message goes in at the next round once the person clears
    it. (An input line that cannot be read has its own, short pause: the
    test after this one.)"""
    from backend import draftdelivery

    monkeypatch.setattr(msgdeliver, "_backoff", {})
    msgledger.add(tmp_path, project="alpha", from_agent=COORD, to_agent="cc-bbbb0002", text="one")
    tries: list[int] = []
    monkeypatch.setattr(draftdelivery, "awaiting_automatic_restore", lambda *_: [])
    monkeypatch.setattr(msgdeliver, "try_delivery", lambda *_: (tries.append(1), (False, why))[1])
    clock = [1000.0]
    monkeypatch.setattr(msgdeliver.time, "monotonic", lambda: clock[0])
    for _ in range(3 * msgdeliver.BACKOFF_AFTER):
        msgdeliver.retry_waiting(tmp_path)
        clock[0] += 3
    assert len(tries) == 3 * msgdeliver.BACKOFF_AFTER


def test_an_unreadable_input_line_is_tried_with_a_pause_that_doubles_to_twelve_seconds(tmp_path, monkeypatch):
    """An open menu, or a chat compacting its context for minutes
    (a try every 3 s was 20 failures in one minute). Tries at
    0, 3, 9, 21, 33 … s: the pause doubles from 3 s to 12 s and stays, so
    the message goes in at most 12 s after the line can be read again; the
    log says once that the recipient is held, and for how long when it ends."""
    from backend import draftdelivery, ultralog

    monkeypatch.setattr(msgdeliver, "_backoff", {})
    agent = "cc-bbbb0002"
    msgledger.add(tmp_path, project="alpha", from_agent=COORD, to_agent=agent, text="one")
    answer = [(False, msgdeliver.WHY_UNREADABLE_INPUT)]
    tried: list[float] = []
    clock = [1000.0]
    monkeypatch.setattr(draftdelivery, "awaiting_automatic_restore", lambda *_: [])
    monkeypatch.setattr(msgdeliver, "try_delivery", lambda *_: (tried.append(clock[0] - 1000.0), answer[0])[1])
    monkeypatch.setattr(msgdeliver.time, "monotonic", lambda: clock[0])
    events: list[dict] = []
    monkeypatch.setattr(ultralog, "emit", lambda kind, **fields: events.append(fields) if kind == "backoff" else None)

    six_minutes_of_rounds = int(360 / 3)
    for _ in range(six_minutes_of_rounds):
        msgdeliver.retry_waiting(tmp_path)
        clock[0] += 3
    assert tried[:6] == [0.0, 3.0, 9.0, 21.0, 33.0, 45.0]
    assert len(tried) == 32                                   # was 120: one a round
    assert all(b - a <= msgdeliver.UNREADABLE_MAX_PAUSE_S for a, b in zip(tried, tried[1:]))
    assert events == [{"event": "hold", "agent": agent, "reason": "unreadable", "fails": 2, "next_in_s": 6.0}]

    # The line can be read again: the message goes in at the next try, and the run ends.
    answer[0] = (True, "")
    events.clear()
    for _ in range(5):
        msgdeliver.retry_waiting(tmp_path)
        clock[0] += 3
    assert tried[-1] - tried[-2] <= msgdeliver.UNREADABLE_MAX_PAUSE_S
    assert [e["event"] for e in events] == ["release"] and events[0]["why"] == "sent" and events[0]["reason"] == "unreadable"
    assert not msgdeliver._backoff


def test_a_half_typed_line_after_an_unreadable_one_is_tried_at_the_next_round_again(tmp_path, monkeypatch):
    """Another reason ends the unreadable run's pause: the person closed the menu and is typing."""
    from backend import draftdelivery

    monkeypatch.setattr(msgdeliver, "_backoff", {})
    msgledger.add(tmp_path, project="alpha", from_agent=COORD, to_agent="cc-bbbb0002", text="one")
    answer = [(False, msgdeliver.WHY_UNREADABLE_INPUT)]
    tried: list[float] = []
    clock = [1000.0]
    monkeypatch.setattr(draftdelivery, "awaiting_automatic_restore", lambda *_: [])
    monkeypatch.setattr(msgdeliver, "try_delivery", lambda *_: (tried.append(clock[0] - 1000.0), answer[0])[1])
    monkeypatch.setattr(msgdeliver.time, "monotonic", lambda: clock[0])

    def rounds(n: int) -> None:
        for _ in range(n):
            msgdeliver.retry_waiting(tmp_path)
            clock[0] += 3

    rounds(8)                                                 # tries at 0, 3, 9, 21
    answer[0] = (False, msgdeliver.WHY_INPUT)
    rounds(4)                                                 # 24 is held (till 33); then every round
    assert tried == [0.0, 3.0, 9.0, 21.0, 33.0]
    rounds(3)
    assert tried[5:] == [36.0, 39.0, 42.0]


def test_the_delivery_event_numbers_the_failures_of_one_wait(tmp_path, monkeypatch):
    """One wait is one run of failures of a message for one reason. The
    measurement log numbers them, so a reader counts waits (attempt == 1),
    not tries; a delivery says how many failures came before it, plus one."""
    from backend import ultralog

    monkeypatch.setattr(msgdeliver, "_failing", {})
    monkeypatch.setattr(ultralog, "enabled", lambda: True)
    events: list[dict] = []
    monkeypatch.setattr(ultralog, "emit", lambda kind, **fields: events.append(fields) if kind == "delivery" else None)
    outcomes = iter([(False, msgdeliver.WHY_UNREADABLE_INPUT)] * 3 + [(False, msgdeliver.WHY_INPUT)] * 2 + [(True, "")]
                    + [(False, msgdeliver.WHY_UNREADABLE_INPUT)])
    monkeypatch.setattr(msgdeliver, "_try_delivery", lambda root, msg_id, seen=None: next(outcomes))
    for _ in range(6):
        msgdeliver.try_delivery(tmp_path, "msg_one")
    msgdeliver.try_delivery(tmp_path, "msg_two")

    assert [(e["reason"], e["attempt"]) for e in events] == [
        ("unreadable", 1), ("unreadable", 2), ("unreadable", 3), ("draft", 1), ("draft", 2), ("sent", 3), ("unreadable", 1)]
    assert sum(e["attempt"] == 1 and not e["delivered"] for e in events) == 3      # three waits, six failed tries
    assert list(msgdeliver._failing) == [(str(tmp_path), "msg_two")]             # a delivered message is forgotten


def test_the_back_off_says_when_it_holds_a_recipient_and_how_long_it_held(tmp_path, monkeypatch):
    """The measurement log: one «hold» when a run starts holding a recipient
    back, one «release» with the time held when it ends (sent, another
    reason, a reason the person clears, nothing waiting); and the delivery
    event names the recipient."""
    from backend import draftdelivery, ultralog

    msgdeliver._backoff.clear()
    stuck = "cc-bbbb0002"
    row = msgledger.add(tmp_path, project="alpha", from_agent=COORD, to_agent=stuck, text="one")
    events: list[dict[str, Any]] = []
    monkeypatch.setattr(ultralog, "emit", lambda kind, **f: events.append({"kind": kind, **f}))
    monkeypatch.setattr(draftdelivery, "awaiting_automatic_restore", lambda *_: [])
    answer = [(False, msgdeliver.WHY_FOREIGN)]
    monkeypatch.setattr(msgdeliver, "try_delivery", lambda root, msg_id: answer[0])
    clock = [1000.0]
    monkeypatch.setattr(msgdeliver.time, "monotonic", lambda: clock[0])

    def round_at(t: float) -> None:
        clock[0] = 1000.0 + t
        msgdeliver.retry_waiting(tmp_path)

    def backoff() -> list[dict[str, Any]]:
        return [e for e in events if e["kind"] == "backoff"]

    for n in range(msgdeliver.BACKOFF_AFTER - 1):
        round_at(3 * n)
    assert backoff() == []
    round_at(12)
    assert backoff() == [{"kind": "backoff", "event": "hold", "agent": stuck, "reason": "unsafe",
                          "fails": msgdeliver.BACKOFF_AFTER, "next_in_s": msgdeliver.BACKOFF_SECONDS}]
    round_at(15)                                   # held: no try, no second «hold»
    round_at(12 + msgdeliver.BACKOFF_SECONDS)      # tried again, still failing
    assert [e["event"] for e in backoff()] == ["hold"]
    answer[0] = (True, "")
    round_at(12 + msgdeliver.BACKOFF_SECONDS + 3)  # held: not tried, nothing ends yet
    assert [e["event"] for e in backoff()] == ["hold"]
    round_at(12 + 2 * msgdeliver.BACKOFF_SECONDS)  # tried, typed
    release = backoff()[-1]
    assert release["event"] == "release" and release["why"] == "sent"
    assert release["held_s"] == pytest.approx(2 * msgdeliver.BACKOFF_SECONDS)
    # A run that never held anything ends silently.
    events.clear()
    answer[0] = (False, msgdeliver.WHY_FOREIGN)
    with msgledger.editing(tmp_path) as rows:
        rows[0]["delivered_via"] = ""
    round_at(200)
    answer[0] = (False, msgdeliver.WHY_INPUT)      # the person's draft: ends the run
    round_at(203)
    assert backoff() == []
    # The delivery event names the recipient.
    monkeypatch.undo()
    events.clear()
    monkeypatch.setattr(ultralog, "enabled", lambda: True)
    monkeypatch.setattr(ultralog, "emit", lambda kind, **f: events.append({"kind": kind, **f}))
    monkeypatch.setattr(termlib, "startup_for_agent", lambda *_: False)
    monkeypatch.setattr(msgdeliver, "try_terminal", lambda root, msg_id: (False, msgdeliver.WHY_NO_TERMINAL))
    msgdeliver.try_delivery(tmp_path, row["id"])
    (delivery,) = [e for e in events if e["kind"] == "delivery"]
    assert delivery["agent"] == stuck


def test_a_held_recipient_with_nothing_waiting_any_more_is_released_in_the_log(tmp_path, monkeypatch):
    from backend import draftdelivery, ultralog

    msgdeliver._backoff.clear()
    msgledger.add(tmp_path, project="alpha", from_agent=COORD, to_agent="cc-bbbb0002", text="one")
    events: list[dict[str, Any]] = []
    monkeypatch.setattr(ultralog, "emit", lambda kind, **f: events.append({"kind": kind, **f}))
    monkeypatch.setattr(draftdelivery, "awaiting_automatic_restore", lambda *_: [])
    monkeypatch.setattr(msgdeliver, "try_delivery", lambda root, msg_id: (False, msgdeliver.WHY_FOREIGN))
    clock = [1000.0]
    monkeypatch.setattr(msgdeliver.time, "monotonic", lambda: clock[0])
    for n in range(msgdeliver.BACKOFF_AFTER):
        clock[0] = 1000.0 + 3 * n
        msgdeliver.retry_waiting(tmp_path)
    msgledger.inbox(tmp_path, "cc-bbbb0002")       # the message goes another way
    clock[0] = 1100.0
    msgdeliver.retry_waiting(tmp_path)
    release = [e for e in events if e["kind"] == "backoff"][-1]
    assert release["event"] == "release" and release["why"] == "nothing waiting"
    assert release["held_s"] == pytest.approx(1100.0 - 1012.0)


@pytest.mark.parametrize("failures", range(1, msgdeliver.BACKOFF_AFTER))
def test_a_run_that_held_nobody_ends_without_a_log_event(tmp_path, monkeypatch, failures):
    """One to four failures, then a success: the back-off never held the
    recipient, so the measurement log gets no «backoff» event at all."""
    from backend import draftdelivery, ultralog

    msgdeliver._backoff.clear()
    msgledger.add(tmp_path, project="alpha", from_agent=COORD, to_agent="cc-bbbb0002", text="one")
    events: list[dict[str, Any]] = []
    monkeypatch.setattr(ultralog, "emit", lambda kind, **f: events.append({"kind": kind, **f}))
    monkeypatch.setattr(draftdelivery, "awaiting_automatic_restore", lambda *_: [])
    answer = [(False, msgdeliver.WHY_FOREIGN)]
    monkeypatch.setattr(msgdeliver, "try_delivery", lambda root, msg_id: answer[0])
    clock = [1000.0]
    monkeypatch.setattr(msgdeliver.time, "monotonic", lambda: clock[0])
    for n in range(failures):
        clock[0] = 1000.0 + 3 * n
        msgdeliver.retry_waiting(tmp_path)
    assert (str(tmp_path), "cc-bbbb0002") in msgdeliver._backoff, "the run did not start: nothing tested"
    answer[0] = (True, "")
    clock[0] = 1000.0 + 3 * failures
    msgdeliver.retry_waiting(tmp_path)
    assert (str(tmp_path), "cc-bbbb0002") not in msgdeliver._backoff
    assert [e for e in events if e["kind"] == "backoff"] == []


def test_retry_after_retention_acknowledges_original_send_without_recreating_it(client, root, monkeypatch):
    from backend import app_settings, msgarchive
    monkeypatch.setenv("SP_NOW", "2025-01-01T12:00:00")
    body = {"request_id": "synthetic-retry-1"}
    first = _send(client, COORD, WORKER, "only send once", **body)
    assert first.status_code == 201
    mid = first.json()["message"]["id"]
    msgledger.inbox(root, WORKER)
    monkeypatch.setenv("SP_NOW", "2026-12-01T12:00:00")
    with msgledger.transaction(root) as db:
        db.executemany("INSERT INTO messages(id,sent_at) VALUES(?,?)",
                       [(f"busy-{i}", "2026-12-01T01:00:00") for i in range(msgarchive.ACTIVE_DAY_MIN)])
    app_settings.save(root, {app_settings.MESSAGE_DB_MB: 1, app_settings.MESSAGE_PROTECTED_DAYS: 1})
    monkeypatch.setattr(msgarchive, "CSV_MB", 1)
    assert msgarchive.prune_database(root) == 1
    assert msgledger.find(root, mid) is None
    again = _send(client, COORD, WORKER, "only send once", **body)
    assert again.status_code == 200
    assert again.json()["existing"] and again.json()["message"]["id"] == mid
    assert not again.json()["typed"] and not again.json()["waiting"]
    assert _send(client, COORD, WORKER, "different payload", **body).status_code == 409
    assert not msgledger.inbox(root, WORKER)["unread"]
    assert msgledger.find(root, mid) is None


def test_message_body_models_preserve_legacy_json_and_openapi(client):
    # Programs and older clients can supply numbers, additional keys and either identity spelling.
    response = client.post("/api/messages", json={"actor": COORD, "to": WORKER, "text": 123, "extra": True})
    assert response.status_code == 201, response.text
    assert response.json()["message"]["text"] == "123"
    assert client.post("/api/messages", json={"to": WORKER, "text": "x", "request_id": None}).status_code == 422
    paths = client.get("/openapi.json").json()["paths"]
    for path in ("/api/messages", "/api/messages/inbox"):
        body = paths[path]["post"]["requestBody"]
        assert body == {"required": True, "content": {"application/json": {
            "schema": {"type": "object", "additionalProperties": True, "title": "Body"}}}}
        assert client.post(path, json=[]).status_code == 422


def test_live_polls_ignore_delivered_history_and_keep_pending_order(tmp_path, monkeypatch):
    stamp = msgledger.now_local()
    with msgledger.transaction(tmp_path) as db:
        db.executemany(
            "INSERT INTO messages (id,to_agent,sent_at,delivered_via,archived,codex_thread,wait_reason,strayed) "
            "VALUES (?,?,?,?,?,?, 'draft',?)",
            [
                ("past", WORKER, stamp, "terminal", 0, "", "yes"),
                ("archive", WORKER, stamp, "", 1, "", "yes"),
                ("other", COORD, stamp, "", 0, "", ""),
                ("claimed", WORKER, stamp, "", 0, "thread", "yes"),
                ("new", WORKER, stamp, "", 0, "", ""),
            ],
        )
    original = msgledger._public_message

    def pending_only(row):
        assert row["id"] not in {"past", "archive"}
        return original(row)

    monkeypatch.setattr(msgledger, "_public_message", pending_only)
    assert not msgledger.stop_needs_wake(tmp_path, WORKER)
    assert [r["id"] for r in msgledger.waiting_messages(tmp_path)] == ["other", "new"]
    with msgledger.transaction(tmp_path) as db:
        db.execute("UPDATE messages SET strayed='yes' WHERE id='new'")
    assert msgledger.stop_needs_wake(tmp_path, WORKER)
