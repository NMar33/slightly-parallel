"""Delivery via the real API and a sandbox Unix-socket Codex protocol peer."""

import gc
import json
import os
import shlex
import socket
import sys
import time
import tracemalloc
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from websockets.sync.server import unix_serve

from backend import codexdelivery, hookshared, msgdeliver, msgledger, termlib
from backend.server import create_app


pytestmark = pytest.mark.skipif(
    os.name != "posix" or not hasattr(socket, "AF_UNIX"), reason="requires Unix sockets"
)


@pytest.fixture
def delivery(tmp_path, monkeypatch):
    root = tmp_path / "sp"
    target, other = str(uuid4()), str(uuid4())
    agent = "codex-" + target[-8:]
    meta = root / "projects" / "demo" / "chats" / agent
    meta.mkdir(parents=True)
    (meta / "meta.json").write_text(
        json.dumps(dict(tool="codex", session_ref=target, project="demo"))
    )
    state = dict(
        loaded=[other, target],
        busy=False,
        drop=False,
        stale=False,
        reject=False,
        sends=[],
        attempts=[],
        history=[],
        read=[],
        gone=False,
        error=0,
        answers=Event(),
        taken_back=None,
    )

    state["answers"].set()

    def peer(ws):
        for raw in ws:
            r = json.loads(raw)
            method, p = r["method"], r.get("params", {})
            if "id" not in r:
                continue
            if method == "initialize":
                if state["reject"]:
                    ws.send(json.dumps(dict(id=r["id"], error=dict(
                        code=-32600, message="local Unix socket unavailable",
                    ))))
                    continue
                response = {}
            elif method == "thread/loaded/list":
                response = dict(data=state["loaded"], nextCursor=None)
            elif method == "thread/read" and state["gone"]:
                ws.send(json.dumps(dict(id=r["id"], error=dict(code=-32600, message="thread not found"))))
                continue
            elif method == "thread/read":
                response = dict(
                    thread=dict(
                        id=target,
                        status=dict(type="active" if state["busy"] else "idle"),
                        turns=state["history"],
                    )
                )
            elif method == "thread/turns/list":
                assert p.get("sortDirection") == "desc"
                at, newest_first = int(p.get("cursor") or 0), state["history"][::-1]
                page = newest_first[at:at + p["limit"]]
                if state["gone"]:
                    ws.send(json.dumps(dict(id=r["id"], error=dict(code=-32600, message="thread not found"))))
                    continue
                state["answers"].wait(30)
                if p.get("itemsView") == "full":
                    state["read"] += [turn["id"] for turn in page]
                elif p.get("itemsView") == "notLoaded":
                    page = [{**turn, "items": []} for turn in page]
                    if state["taken_back"]:
                        state["history"] = [turn for turn in state["history"] if turn["id"] != state["taken_back"]]
                more = at + p["limit"] < len(newest_first)
                response = dict(data=page, nextCursor=str(at + p["limit"]) if more else None)
            elif method in ("turn/start", "turn/steer"):
                assert p["threadId"] == target
                state["attempts"].append(method)
                if state["stale"]:
                    state.update(stale=False, busy=False)
                    ws.send(
                        json.dumps(
                            dict(
                                id=r["id"],
                                error=dict(
                                    code=-32600,
                                    message="expected active turn id but found no active turn",
                                ),
                            )
                        )
                    )
                    continue
                if state["error"]:
                    ws.send(json.dumps(dict(id=r["id"], error=dict(code=state["error"], message="it went wrong"))))
                    continue
                if method == "turn/steer":
                    assert p["expectedTurnId"] == "active"
                state["sends"].append((method, p["input"][0]["text"]))
                state["history"].append(
                    dict(
                        id="active",
                        status="inProgress",
                        items=[dict(type="userMessage", content=p["input"])],
                    )
                )
                if state["drop"]:
                    ws.close()
                    return
                response = (
                    dict(turnId="active")
                    if method == "turn/steer"
                    else dict(turn=dict(id="active"))
                )
            else:
                raise AssertionError(method)
            ws.send(json.dumps(dict(id=r["id"], result=response)))

    with (
        TemporaryDirectory(dir="/tmp") as short,
        unix_serve(peer, str(Path(short) / "socket")) as server,
    ):
        monkeypatch.setenv("CODEX_HOME", short)
        sock = Path(short) / "app-server-control" / "app-server-control.sock"
        sock.parent.mkdir()
        sock.symlink_to(Path(short) / "socket")
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with TestClient(
                create_app(data_root=root, watch=False, run_monitor=False)
            ) as c:
                yield root, c, state, agent, target, sock
        finally:
            state["answers"].set()
            server.shutdown()
            thread.join()


@pytest.mark.parametrize(
    "busy,drop,stale", [(False, False, False), (True, True, False), (True, False, True)]
)
def test_direct_wake_and_single_inbox_read(delivery, busy, drop, stale):
    root, c, state, agent, target, _ = delivery
    state.update(busy=busy, drop=drop, stale=stale)
    if busy:
        state["history"].append(dict(id="active", status="inProgress", items=[]))
    result = c.post("/api/messages", json=dict(to=agent, text="#done")).json()
    mid = result["message"]["id"]
    msgdeliver.retry_waiting(root)
    assert [m for m, _ in state["sends"]] == [
        "turn/steer" if busy and not stale else "turn/start"
    ]
    if stale:
        assert state["attempts"] == ["turn/steer", "turn/start"]
    assert mid in state["sends"][0][1] and "#done" not in state["sends"][0][1]
    assert msgledger.find(root, mid)["delivered_via"] == "codex"
    assert msgledger.claim_for_hook(root, agent) == []
    assert [r["text"] for r in msgledger.inbox(root, agent)["unread"]] == ["#done"]
    assert not msgledger.inbox(root, agent)["unread"]
    assert msgdeliver.retry_waiting(root) == 0


@pytest.mark.parametrize("reason", ["ambiguous", "unreachable"])
def test_cannot_address_codex_leaves_message_for_hook(delivery, reason):
    root, c, state, agent, target, sock = delivery
    if reason == "missing":
        state["loaded"].remove(target)
    elif reason == "ambiguous":
        state["loaded"].append(str(uuid4())[:-8] + target[-8:])
    else:
        sock.unlink()
    row = c.post("/api/messages", json=dict(to=agent, text="hello")).json()["message"]
    assert not state["sends"] and not row["delivered_via"]
    assert [r["id"] for r in msgledger.claim_for_hook(root, agent)] == [row["id"]]


def test_reserved_before_crash_requires_history_check_before_fallback(delivery):
    root, _, state, agent, target, _sock = delivery
    row = msgledger.add(
        root, project="demo", from_agent="operator", to_agent=agent, text="interrupted"
    )
    assert msgledger.claim_codex(root, row["id"], target)
    assert not msgledger.claim_for_hook(root, agent)
    assert not msgledger.inbox(root, agent)["unread"]
    msgdeliver.retry_waiting(root)
    msgdeliver.retry_waiting(root)
    assert not state["attempts"]
    assert [r["id"] for r in msgledger.claim_for_hook(root, agent)] == [row["id"]]
    assert [r["id"] for r in msgledger.inbox(root, agent)["unread"]] == [row["id"]]
    assert not msgledger.inbox(root, agent)["unread"]


def _turn(name, ended, *texts, weight=0):
    items = [dict(type="userMessage", content=[dict(type="text", text=text)]) for text in texts]
    if weight:
        items.append(dict(type="mcpToolCall", result="x" * weight))
    return dict(id=name, status="completed", completedAt=ended, items=items)


@pytest.mark.parametrize("arrived", [True, False])
def test_whether_a_message_arrived_is_read_from_a_chat_of_heavy_turns(delivery, arrived):
    """One such turn is more than SP used to take (16 MB): it never learned, and asked for days."""
    root, _, state, agent, target, _sock = delivery
    row = msgledger.add(root, project="demo", from_agent="operator", to_agent=agent, text="interrupted")
    assert msgledger.claim_codex(root, row["id"], target)
    now = int(hookshared.epoch_of(msgledger.find(root, row["id"])["sent_at"]) or 0)
    notice = [msgledger.wake_text(msgledger.find(root, row["id"]), root)] if arrived else []
    state["history"] = [
        _turn("long ago", now - 7200, weight=20_000_000),
        _turn("before it was sent", now - 2, weight=20_000_000),
        _turn("at work then", now - 1, *notice, weight=20_000_000),     # Codex's seconds are whole
        _turn("later", now + 120, "something else", weight=20_000_000),
        dict(id="cut off", status="interrupted", completedAt=None, items=[]),
        dict(id="now", status="inProgress", items=[]),
    ]
    msgdeliver.retry_waiting(root)
    kept = msgledger.find(root, row["id"])
    assert (kept["delivered_via"], kept["codex_checked"]) == (("codex", "") if arrived else ("", "1"))
    assert state["read"] == ["now", "cut off", "later", "at work then"], "turns that ended before it was sent are not read"
    msgdeliver.retry_waiting(root)
    assert msgledger.waiting(root) == [] and not state["attempts"], "one answer is enough, and nothing is sent again"


def test_a_turn_taken_back_meanwhile_does_not_open_the_whole_chat(delivery):
    """The list named it, the reading never meets it: the date still ends the reading."""
    root, _, state, agent, target, _sock = delivery
    row = msgledger.add(root, project="demo", from_agent="operator", to_agent=agent, text="interrupted")
    assert msgledger.claim_codex(root, row["id"], target)
    now = int(time.time())
    state["history"] = [_turn("ancient", now - 7200), _turn("old", now - 3600), _turn("undone", now + 60)]
    state["taken_back"] = "undone"
    msgdeliver.retry_waiting(root)
    assert state["read"] == ["old"]
    assert msgledger.find(root, row["id"])["codex_checked"] == "1"


@pytest.mark.parametrize("why", ["a turn over the limit", "Codex does not show the chat"])
def test_a_message_codex_can_never_tell_about_is_left_to_the_inbox(delivery, monkeypatch, why):
    """Otherwise it stayed on its way for ever: asked about every 30 seconds, and hidden from the chat."""
    root, _, state, agent, target, _sock = delivery
    row = msgledger.add(root, project="demo", from_agent="operator", to_agent=agent, text="interrupted")
    assert msgledger.claim_codex(root, row["id"], target)
    if why == "a turn over the limit":
        monkeypatch.setattr(codexdelivery, "_MAX_ANSWER_BYTES", 1_000_000)
        state["history"] = [_turn("huge", int(time.time()) + 60, weight=2_000_000)]
    else:
        state["gone"] = True
    msgdeliver.retry_waiting(root)
    assert msgledger.waiting(root) == [] and not state["attempts"]
    [given] = msgledger.inbox(root, agent)["unread"]
    assert given["text"] == "interrupted" and "do not do it again" in given["note"]


@pytest.mark.parametrize("trouble", ["Codex is off", "its answers come too late", "it refuses SP"])
def test_a_message_unconfirmed_for_a_day_goes_to_the_inbox_with_a_note(delivery, monkeypatch, trouble):
    root, _, state, agent, target, sock = delivery
    row = msgledger.add(root, project="demo", from_agent="operator", to_agent=agent, text="interrupted")
    assert msgledger.claim_codex(root, row["id"], target)
    if trouble == "Codex is off":
        sock.unlink()
    elif trouble == "it refuses SP":
        state["reject"] = True
    else:
        monkeypatch.setattr(codexdelivery, "_SEARCH_S", 0.1)
        state["answers"].clear()
    # 24 hours of real time, also where the clocks change that day.
    sent = hookshared.epoch_of(msgledger.find(root, row["id"])["sent_at"]) or 0
    day = datetime.fromtimestamp(sent + msgledger.TERMINAL_RETRY_S, timezone.utc)
    monkeypatch.setenv("SP_NOW", (day - timedelta(seconds=1)).isoformat())
    msgdeliver.retry_waiting(root)
    assert msgledger.find(root, row["id"])["codex_checked"] == ""
    assert msgledger.inbox(root, agent)["unread"] == []
    monkeypatch.setenv("SP_NOW", day.isoformat())
    assert [r["id"] for r in msgledger.waiting(root)] == [row["id"]]
    msgdeliver.retry_waiting(root)
    assert msgledger.waiting(root) == [] and not state["attempts"], "it is neither asked about nor sent again"
    [given] = msgledger.inbox(root, agent)["unread"]
    assert given["text"] == "interrupted" and "do not do it again" in given["note"]
    assert msgledger.inbox(root, agent)["unread"] == []


@pytest.mark.parametrize("code,taken", [(-32603, True), (-32602, False)])
def test_an_error_at_the_send_leaves_the_message_to_be_asked_about_only_if_codex_may_have_it(delivery, code, taken):
    root, c, state, agent, target, _sock = delivery
    state["error"] = code
    row = c.post("/api/messages", json=dict(to=agent, text="hello")).json()["message"]
    kept = msgledger.find(root, row["id"])
    assert (kept["codex_thread"], kept["wait_reason"]) == ((target, "confirm") if taken else ("", "codex"))
    assert state["attempts"] == ["turn/start"]


def test_a_reply_that_is_only_late_is_asked_for_again(delivery, monkeypatch):
    root, _, state, agent, target, _sock = delivery
    row = msgledger.add(root, project="demo", from_agent="operator", to_agent=agent, text="interrupted")
    assert msgledger.claim_codex(root, row["id"], target)
    monkeypatch.setattr(codexdelivery, "_SEARCH_S", 0.1)
    state["answers"].clear()
    msgdeliver.retry_waiting(root)
    assert [r["id"] for r in msgledger.waiting(root)] == [row["id"]] and not state["attempts"]
    assert msgledger.inbox(root, agent)["unread"] == [], "it may still be on its way"


def test_a_heavy_answer_is_not_kept_once_it_is_read(delivery):
    """An answer may be 64 MB: asking again and again must not add them up."""
    root, _, state, agent, target, _sock = delivery
    row = msgledger.add(root, project="demo", from_agent="operator", to_agent=agent, text="interrupted")
    assert msgledger.claim_codex(root, row["id"], target)
    claimed, weight = msgledger.find(root, row["id"]), 20_000_000
    state["history"] = [_turn("heavy", int(time.time()) + 60, weight=weight)]
    held = []
    tracemalloc.start()
    try:
        for _ in range(4):
            assert codexdelivery.try_delivery(root, claimed, {}) == (False, codexdelivery.AWAITING_CONFIRMATION)
            gc.collect()
            held.append(tracemalloc.get_traced_memory()[0])
    finally:
        tracemalloc.stop()
    assert state["read"] == ["heavy"] * 4
    assert max(held) < weight, f"bytes still held after each answer: {held}"


@pytest.fixture
def codex_pane(delivery, tmp_path, monkeypatch):
    if termlib.tmux_path() is None:
        pytest.skip("requires tmux")
    monkeypatch.setenv("SHELL", "/bin/sh")
    root, c, _, agent, _, _ = delivery
    assert c.post("/api/settings", json={"values": {"terminal.enabled": True}}).is_success
    program = Path(__file__).parent / "fixtures" / "fake_agent_prompt.py"
    log = tmp_path / "submitted.txt"
    crumb = root / ".sessions" / "test" / f"{agent}.json"
    meta = root / "projects" / "demo" / "chats" / agent / "meta.json"
    meta.write_text(json.dumps({**json.loads(meta.read_text()), "prompt_hook": True}))

    def start(draft="", look=""):
        command = " ".join((
            f"SP_FAKE_CRUMB={shlex.quote(str(crumb))}", f"SP_FAKE_AGENT={agent}",
            "SP_FAKE_LIVE_INPUT=1", f"SP_FAKE_CODEX_LOOK={shlex.quote(look)}",
            shlex.join([sys.executable, str(program), str(log), "codex", draft]),
        ))
        result = c.post("/api/terminal/sessions", json={
            "kind": "shell", "project": "demo", "command": command, "label": agent,
        })
        assert result.status_code == 201, result.text
        sid = result.json()["session"]["id"]
        for _ in range(100):
            if crumb.exists() and "fake agent ready" in termlib.capture(root, sid)["text"]:
                return sid
            time.sleep(0.05)
        pytest.fail("the Codex pane did not start")

    try:
        yield start, log, meta
    finally:
        termlib.tmux_read(root, "kill-server")


def _submitted(log):
    for _ in range(100):
        if log.exists():
            return log.read_text(encoding="utf-8").splitlines()
        time.sleep(0.05)
    return []


@pytest.mark.parametrize("socket_state", ["missing", "refused", "overlong"])
def test_offline_codex_retries_waiting_messages_in_its_pane(delivery, codex_pane, socket_state, tmp_path, monkeypatch):
    root, c, state, agent, _, sock = delivery
    sock.unlink()
    if socket_state == "refused":
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(sock))
    if socket_state == "overlong":
        monkeypatch.setenv("CODEX_HOME", str(tmp_path / ("long-" * 32)))
    queued = c.post("/api/messages", json=dict(to=agent, text="#done")).json()["message"]
    assert queued["wait_reason"] == "codex_offline"
    start, log, _ = codex_pane
    start()
    assert msgdeliver.retry_waiting(root) == 1
    assert _submitted(log) == [msgledger.wake_text(queued)]
    assert not state["sends"]
    row = msgledger.find(root, queued["id"])
    assert row["delivered_via"] == "terminal" and not row["wait_reason"]
    assert msgdeliver.retry_waiting(root) == 0


def test_live_app_server_without_the_thread_delivers_in_the_pane(delivery, codex_pane):
    """2 Dec: a newer Codex started its own shared app-server; our TUIs were not
    loaded in it. The message must reach the agent's pane, not wait forever."""
    root, c, state, agent, target, _ = delivery
    state["loaded"].remove(target)
    start, log, _ = codex_pane
    start()
    queued = c.post("/api/messages", json=dict(to=agent, text="#done")).json()["message"]
    if not queued["delivered_via"]:
        assert queued["wait_reason"] != "codex_thread"
        assert msgdeliver.retry_waiting(root) == 1
    assert _submitted(log) == [msgledger.wake_text(queued)]
    assert not state["sends"]
    row = msgledger.find(root, queued["id"])
    assert row["delivered_via"] == "terminal" and not row["wait_reason"]


@pytest.mark.parametrize(("condition", "reason"), [
    ("draft", "draft"), ("copy", "copy"), ("working", "busy"),
])
def test_offline_codex_leaves_an_unsafe_pane_untouched(delivery, codex_pane, condition, reason):
    root, c, _, agent, _, sock = delivery
    sock.unlink()
    start, log, meta = codex_pane
    sid = start("operator draft" if condition == "draft" else "")
    if condition == "copy":
        assert termlib.tmux(root, "copy-mode", "-t", f"={termlib.PREFIX}{sid}:").returncode == 0
    if condition == "working":
        meta.write_text(json.dumps({**json.loads(meta.read_text()), "pending_turn": 1}))
    before = termlib.capture(root, sid)["text"]
    queued = c.post("/api/messages", json=dict(to=agent, text="message")).json()["message"]
    assert queued["wait_reason"] == reason and not queued["delivered_via"]
    assert not log.exists()
    assert termlib.capture(root, sid)["text"] == before
    messages = c.get("/api/messages/waiting").json()["messages"]
    assert [(row["id"], row["reason"]) for row in messages] == ([(queued["id"], "draft")] if condition == "draft" else [])


@pytest.mark.parametrize(("look", "reason"), [
    ("rules", ""), ("rules-space", "draft"), ("rules-cursor-above", "unreadable"),
])
def test_a_message_is_typed_into_codexs_composer_between_rules_only_when_it_is_empty_under_the_cursor(
        delivery, codex_pane, look, reason):
    """The delivery of a message itself, in a real tmux pane where Codex draws its composer between
    two rules (as it does with no window attached). Empty, the cursor in it: the message is typed.
    One space where the hint should begin: a draft, nothing typed. The cursor on another row while
    the composer below looks empty: not readable, nothing typed — the server asks the screen twice,
    the second time from the row above the cursor, and both must say "empty"."""
    root, c, _, agent, _, sock = delivery
    sock.unlink()
    start, log, _ = codex_pane
    sid = start(look=look)
    before = termlib.capture(root, sid)["text"]
    assert "─" * 40 in before and "Ask Codex to do anything" in before
    queued = c.post("/api/messages", json=dict(to=agent, text="message")).json()["message"]
    if not reason:
        if not queued["delivered_via"]:
            assert msgdeliver.retry_waiting(root) == 1
        assert _submitted(log) == [msgledger.wake_text(queued)]
        assert msgledger.find(root, queued["id"])["delivered_via"] == "terminal"
    else:
        assert queued["wait_reason"] == reason and not queued["delivered_via"], queued
        assert msgdeliver.retry_waiting(root) == 0
        assert not log.exists() and termlib.capture(root, sid)["text"] == before


def test_service_status_distinguishes_refused_socket_from_protocol_failure(delivery):
    _, client, state, _, _, sock = delivery

    def status(expected_state, reason, fallback):
        response = client.get("/api/terminal/services")
        assert response.status_code == 200, response.text
        [service] = response.json()["services"]
        assert (service["state"], service["reason"], service["terminal_fallback"]) == (expected_state, reason, fallback)
        assert not state["attempts"] and not state["sends"]

    status("up", "socket_reachable", False)
    sock.unlink()
    status("down", "socket_missing", True)
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(sock))
    try:
        status("down", "socket_refused", True)
    finally:
        sock.unlink()
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(sock))
        listener.listen(1)

        def reject():
            with listener.accept()[0] as connection:
                connection.recv(4096)
                connection.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")

        peer = Thread(target=reject, daemon=True)
        peer.start()
        status("down", "socket_protocol", False)
        peer.join(timeout=2)


@pytest.mark.parametrize("claimed", [False, True])
def test_codex_rpc_and_confirmation_never_touch_the_pane(delivery, codex_pane, claimed):
    root, c, state, agent, target, sock = delivery
    start, log, _ = codex_pane
    start()
    if claimed:
        queued = msgledger.add(root, project="demo", from_agent="operator", to_agent=agent, text="earlier send")
        assert msgledger.claim_codex(root, queued["id"], target)
        assert msgdeliver.retry_waiting(root) == 0
        assert msgledger.find(root, queued["id"])["wait_reason"] == "confirm"
        sock.unlink()
        assert msgdeliver.try_delivery(root, queued["id"]) == (
            False, "awaiting confirmation of the earlier send",
        )
        assert not state["sends"]
    else:
        queued = c.post("/api/messages", json=dict(to=agent, text="RPC first")).json()["message"]
        assert queued["delivered_via"] == "codex" and len(state["sends"]) == 1
    assert not log.exists()


def test_offline_codex_never_uses_a_stale_tab_claim(delivery, codex_pane):
    root, c, _, agent, _, sock = delivery
    sock.unlink()
    start, log, meta = codex_pane
    sid = start()
    meta.write_text(json.dumps({**json.loads(meta.read_text()), "terminal": sid}))
    crumb = root / ".sessions" / "test" / f"{agent}.json"
    occupant = json.loads(crumb.read_text())
    other = "codex-deadbeef" if agent != "codex-deadbeef" else "codex-cafebabe"
    crumb.with_name(f"{other}.json").write_text(json.dumps({
        **occupant, "agent_id": other, "at": occupant["at"] + 0.1,
    }))
    queued = c.post("/api/messages", json=dict(to=agent, text="stale tab")).json()["message"]
    assert queued["wait_reason"] == "codex_offline"
    assert not log.exists()


@pytest.mark.parametrize("first", ["terminal", "codex"])
def test_terminal_and_codex_claims_are_exclusive(delivery, first):
    root, _, state, agent, target, _ = delivery
    row = msgledger.add(root, project="demo", from_agent="operator", to_agent=agent, text="race")
    mid = row["id"]
    if first == "terminal":
        assert msgledger.claim_terminal(root, mid, "t0000aaaa")
        assert msgledger.begin_terminal(root, mid)
        assert not msgledger.claim_codex(root, mid, target)
        msgledger.finish_terminal(root, mid)
        assert not msgledger.claim_codex(root, mid, target)
    else:
        assert msgledger.claim_codex(root, mid, target)
        assert not msgledger.claim_terminal(root, mid, "t0000aaaa")
    assert not state["sends"]


def test_a_connected_peers_rejection_does_not_enable_fallback(delivery, codex_pane):
    _, c, state, agent, _, _ = delivery
    start, log, _ = codex_pane
    start()
    state["reject"] = True
    queued = c.post("/api/messages", json=dict(to=agent, text="rejected RPC")).json()["message"]
    assert not queued["delivered_via"] and not state["sends"]
    assert queued["wait_reason"] == "codex"
    assert not log.exists()


@pytest.mark.parametrize("placeholder,empty", [
    ("\x1b[2mAsk Codex to do anything\x1b[0m", True),
    ("", False),
    ("a draft", False),
])
def test_real_codex_status_and_shortcuts_do_not_hide_a_draft(placeholder, empty):
    footer = ("  local-test default · /scratch\n  \x1b[1m←\x1b[0m for agents · "
              "\x1b[1m?\x1b[0m for shortcuts    ⚠ 2 warnings · \x1b[1mf2\x1b[0m to view")
    assert msgdeliver.input_empty(f"› {placeholder}\n \n{footer}\n\n", "codex") is empty


def test_wait_reason_is_confirmation_as_soon_as_a_codex_reply_is_lost(delivery, codex_pane):
    root, c, state, agent, target, _ = delivery
    start, log, _ = codex_pane
    start()
    state["drop"] = True

    queued = c.post("/api/messages", json=dict(to=agent, text="lost acknowledgement")).json()["message"]
    assert queued["codex_thread"] == target and not queued["delivered_via"]
    assert queued["wait_reason"] == "confirm"
    assert not log.exists()

    assert msgdeliver.retry_waiting(root) == 0
    assert msgledger.find(root, queued["id"])["delivered_via"] == "codex"
    assert len(state["sends"]) == 1 and not log.exists()


def test_a_connected_peer_dropping_the_websocket_handshake_does_not_enable_fallback(delivery, codex_pane):
    _, c, state, agent, _, sock = delivery
    start, log, _ = codex_pane
    start()
    sock.unlink()
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(sock))
        listener.listen(1)

        def drop():
            with listener.accept()[0] as connection:
                connection.recv(4096)

        peer = Thread(target=drop, daemon=True)
        peer.start()
        queued = c.post("/api/messages", json=dict(to=agent, text="lost handshake")).json()["message"]
        peer.join(timeout=2)

    assert not peer.is_alive()
    assert queued["wait_reason"] == "codex" and not queued["delivered_via"]
    assert not state["sends"] and not log.exists()
