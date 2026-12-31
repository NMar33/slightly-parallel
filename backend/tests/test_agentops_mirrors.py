"""Authenticated terminal views share a fake PTY and one focus generation."""
import json
import os
import time
from contextlib import contextmanager
from itertools import count
from threading import Event, Thread
from types import SimpleNamespace

import pytest
from anyio import fail_after
from anyio.to_thread import current_default_thread_limiter
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend import memory_index, watcher
from backend.agentops import mirrors
from backend.routers import terminal
from backend.server import create_app


@pytest.fixture
def screen(tmp_path, monkeypatch):
    root = tmp_path / "data"
    (root / "projects" / "Atlas").mkdir(parents=True)
    access = {"Atlas", "Nova"}
    state = SimpleNamespace(skips={}, members=lambda _: access, origins=lambda _: ())
    sizes, writes = [], []
    sid = "abcd1234"
    session = SimpleNamespace(subscribers=set(), buffer=bytearray(), fd=-1, closed=False,
                              resize=lambda *size: sizes.append(size), write=lambda data: writes.append(data) or "written")
    app = create_app(data_root=root, watch=False)
    with TestClient(app) as client:
        monkeypatch.setattr(terminal, "enabled", lambda _: True)
        monkeypatch.setattr(terminal, "_run_plain", lambda *a, **k: None)
        monkeypatch.setattr(mirrors.mode, "team_enabled", lambda _: True)
        monkeypatch.setattr(mirrors.memberships, "current", lambda _: state)
        hub = app.state.terminal_hub
        row = dict(id=sid, agent_id="ag-00000001", backend="plain", project="Atlas")
        hub.sessions[sid] = session
        calls = []
        handler = watcher.DebouncedHandler(lambda: None, root=root)
        monkeypatch.setattr(handler, "_schedule", lambda: None)
        monkeypatch.setattr(handler, "_chat_meta_changed", lambda _: None)
        app.state.watchers.append(SimpleNamespace(_handler=handler))
        monkeypatch.setattr(hub, "listing", lambda *a, **k: calls.append(k["fresh_links"]) or [row])
        monkeypatch.setattr(hub, "attach", lambda *a: (row, sid, session, False, ""))
        monkeypatch.setattr(hub, "note_opened", lambda *a: None)
        monkeypatch.setattr(mirrors.termlib, "get", lambda *a: row)
        token = client.get("/api/terminal/state").json()["token"]
        path = f"/ws/terminal/{sid}?token={token}&input_ready=1"
        first = path + "&view_id=aov_00000001&window_id=Vega&project=Atlas"
        second = path + "&view_id=aov_00000002&window_id=Sol&project=Nova"
        yield SimpleNamespace(connect=client.websocket_connect, first=first, second=second, path=path,
                              sizes=sizes, writes=writes, access=access, session=session, hub=hub, row=row,
                              root=root, calls=calls, handler=handler, state=state, portal=client.portal)
        app.state.watchers.pop()
        hub.sessions.pop(sid, None)


def receive(ws):
    async def read():
        with fail_after(3):
            message = await ws._send_rx.receive()
            ws._raise_on_close(message)
            return message

    return json.loads(ws.portal.call(read)["text"])


def soon(true):
    until = time.monotonic() + 5
    while not true() and time.monotonic() < until:
        time.sleep(0.01)
    return true()


def focus(ws, cols):
    ws.send_json(dict(type="focus", cols=cols, rows=30))
    return receive(ws)


def test_switch(screen):
    e = screen
    with e.connect(e.first) as first:
        assert receive(first)["type"] == "terminal-ready"
        assert receive(first)["view_id"] is None
        before = focus(first, 80)
        with e.connect(e.second) as second:
            assert receive(second)["type"] == "terminal-ready"
            assert receive(second) == receive(first) == before | {"view_count": 2}
            assert e.sizes == [(80, 30)]
            now = focus(second, 120)
            assert receive(first) == now and now["generation"] > before["generation"]
            first.send_json(dict(type="input", data="Atlas", generation=before["generation"]))
            first.send_json(dict(type="resize", cols=90, rows=30, generation=before["generation"]))
            first.send_bytes(b"Sol")
            second.send_json(dict(type="input", data="Vega", typed=False, generation=now["generation"]))
            second.send_json(dict(type="blur", generation=now["generation"]))
            assert receive(first) == receive(second)
            assert e.writes == [b"Vega"] and e.sizes == [(80, 30), (120, 30)]
            last = focus(first, 90)
            assert last["generation"] > now["generation"] and receive(second) == last  # Served before it leaves.
        assert not e.session.closed
    with e.connect(e.first) as reopened:
        assert receive(reopened)["type"] == "terminal-ready"
        assert receive(reopened)["view_id"] is None
        assert focus(reopened, 80)["generation"] > now["generation"]


def test_revoke_quiet_owner(screen):
    e = screen
    with e.connect(e.first) as first, e.connect(e.second) as second:
        receive(first)
        receive(first)
        receive(first)
        receive(second)
        receive(second)
        current = focus(second, 100)
        assert receive(first) == current
        e.access.remove("Nova")
        memory_index.bump_access_epoch(e.root)
        with pytest.raises(WebSocketDisconnect) as error:
            receive(second)
        assert error.value.code == 4403
        assert receive(first)["view_id"] is None
        with e.connect(e.second) as retry, pytest.raises(WebSocketDisconnect) as denied:
            receive(retry)
        assert denied.value.code == 4403


def test_legacy_and_duplicate(screen, monkeypatch):
    e = screen
    with e.connect(e.first) as mirror:
        assert receive(mirror)["type"] == "terminal-ready"
        for path in (e.first, e.path):
            with e.connect(path) as blocked, pytest.raises(WebSocketDisconnect) as denied:
                receive(blocked)
            assert denied.value.code == 4410
    monkeypatch.setattr(mirrors.mode, "team_enabled", lambda _: False)
    with e.connect(e.path) as one, e.connect(e.path) as two:
        e.calls.clear()
        assert receive(one) == receive(two) == {"type": "terminal-ready"}
        assert not e.calls and not getattr(e.handler, "terminal_views", None)


def tmux_client(e, monkeypatch):
    """The views share one invented tmux client; what is asked of it is listed."""
    calls = []
    e.row["backend"] = "tmux"
    monkeypatch.setattr(mirrors.termlib, "pane_pos", lambda *_: {"cols": 87, "rows": 25})
    e.session.close = lambda: calls.append("detach")
    e.session.pid = 42

    def read(root, operation, *args):
        if operation == "list-clients":
            return SimpleNamespace(stdout="42 /dev/pts/1")
        assert operation == "refresh-client" and args == ("-t", "/dev/pts/1")
        calls.append("redraw")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(mirrors.termlib, "tmux_read", read)

    def attach(root, sid, cols, rows, socket):
        calls.append((cols, rows))
        e.hub.clients[sid] = e.session
        return e.row, sid, e.session, True, ""

    async def pump(session, ready):
        calls.append("pump")
        ready.set()

    monkeypatch.setattr(e.hub, "attach", attach)
    monkeypatch.setattr(terminal, "_pump", pump)
    return calls


def test_tmux_one_client(screen, monkeypatch):
    e = screen
    calls = tmux_client(e, monkeypatch)
    with e.connect(e.first) as first:
        receive(first)
        assert receive(first)["cols"] == 87
        e.session.buffer.extend(b"Vega")
        with e.connect(e.second) as second:
            assert receive(second)["type"] == "terminal-ready"
            assert receive(second) == receive(first)
            assert len(e.session.subscribers) == 2
        assert calls == [(87, 25), "pump", "redraw"]
        assert len(e.session.subscribers) == 1
    assert calls == [(87, 25), "pump", "redraw", "detach"]


def test_views_do_not_wait_for_the_pages_workers(screen, monkeypatch):
    """Every HTTP worker is taken and one terminal worker is left: two views attach, redraw, pass the focus
    and are refused. One worker also shows that a check gives its place back before its view attaches."""
    e = screen
    calls = tmux_client(e, monkeypatch)
    e.hub.mirrors.workers.total_tokens = 1
    pages = [object() for _ in range(int(e.portal.call(current_default_thread_limiter).total_tokens))]

    async def take():
        for page in pages:
            current_default_thread_limiter().acquire_on_behalf_of_nowait(page)

    async def give_back():
        for page in pages:
            current_default_thread_limiter().release_on_behalf_of(page)

    e.portal.call(take)
    try:
        with e.connect(e.first) as first:
            assert receive(first)["type"] == "terminal-ready"
            receive(first)
            with e.connect(e.second) as second:
                assert receive(second)["type"] == "terminal-ready"
                assert receive(second) == receive(first)
                assert calls[-1] == "redraw"
                assert focus(second, 120) == receive(first)
                e.access.remove("Nova")
                memory_index.bump_access_epoch(e.root)
                with pytest.raises(WebSocketDisconnect) as refused:
                    receive(second)
                assert refused.value.code == 4403
    finally:
        e.portal.call(give_back)


def test_revoked_input_and_output(screen):
    e = screen
    with e.connect(e.first) as view:
        receive(view)
        receive(view)
        event = focus(view, 100)
        peer, = e.session.subscribers
        e.access.clear()
        memory_index.bump_access_epoch(e.root)
        with pytest.raises(WebSocketDisconnect):
            view.portal.call(peer.send_bytes, b"Vega")
        with pytest.raises(WebSocketDisconnect) as denied:
            receive(view)
        assert denied.value.code == 4403
    e.access.add("Atlas")
    with e.connect(e.first) as view:
        receive(view)
        receive(view)
        current = focus(view, 80)
        assert current["generation"] != event["generation"]
        e.access.clear()
        memory_index.bump_access_epoch(e.root)
        view.send_json(dict(type="input", data="Vega", generation=current["generation"]))
        with pytest.raises(WebSocketDisconnect):
            receive(view)
        assert not e.writes


@pytest.mark.parametrize("change", ["meta", "listing", "moved", "deleted", "ledger"])
def test_agent_changes_with_open_socket(screen, change):
    e = screen
    with e.connect(e.first) as view:
        receive(view)
        receive(view)
        event = focus(view, 80)
        e.row["agent_id"] = "ag-00000002"
        folder = e.root / "projects" / "Atlas" / "chats" / "ag-00000001"
        if change == "listing":
            e.hub.mirror_listing("abcd1234", e.row["agent_id"])
        elif change == "moved":
            e.handler.on_any_event(watcher.DirMovedEvent(str(folder), str(folder.parent / "Nova")))
        elif change == "deleted":
            e.handler.on_any_event(watcher.DirDeletedEvent(str(folder)))
        else:
            path = folder / "meta.json" if change == "meta" else mirrors.memberships.ledger(e.root)
            e.handler.on_any_event(watcher.FileModifiedEvent(str(path)))
        view.send_json(dict(type="input", data="Sol", generation=event["generation"]))
        with pytest.raises(WebSocketDisconnect) as denied:
            receive(view)
        assert denied.value.code == 4403 and not e.writes


def test_revoke_after_input_was_dequeued(screen):
    e = screen
    with e.connect(e.first) as view:
        receive(view)
        receive(view)
        focus(view, 80)
        peer, = e.session.subscribers
        pending = peer.guarded(e.session.write)
        e.access.clear()
        memory_index.bump_access_epoch(e.root)
        with pytest.raises(WebSocketDisconnect):
            pending(b"Sol")
        assert not e.writes


def test_hot_path_uses_only_epoch(screen):
    e = screen
    index = memory_index.access_index(e.root)
    with e.connect(e.first) as view:
        receive(view)
        receive(view)
        event = focus(view, 80)
        peer, = e.session.subscribers
        e.calls.clear()
        count = index.refresh_count
        for _ in range(4):
            view.send_json(dict(type="input", data="Sol", generation=event["generation"]))
            view.portal.call(peer.send_bytes, b"Sol")
            assert view.receive_bytes() == b"Sol"
        view.send_json(dict(type="resize", cols=99, rows=30, generation=event["generation"]))
        assert receive(view)["cols"] == 99
        assert e.writes == [b"Sol"] * 4 and not e.calls and index.refresh_count == count
        memory_index.bump_access_epoch(e.root)
        view.portal.call(peer.send_bytes, b"Sol")
        assert view.receive_bytes() == b"Sol" and e.calls == [True]
    assert not e.handler.terminal_views


def test_previous_agent_screen_is_private(screen):
    e = screen
    with e.connect(e.first) as first:
        receive(first)
        receive(first)
    e.session.buffer.extend(b"Atlas")
    e.row["agent_id"] = "ag-00000002"
    e.access.remove("Atlas")
    with e.connect(e.second) as other:
        assert receive(other) == {"type": "terminal-ready"}


def test_slow_write_does_not_hold_focus(screen):
    e = screen
    gate, started = Event(), Event()

    def slow(data):
        started.set()
        assert gate.wait(8)
        return "written"

    e.session.write = slow
    with e.connect(e.first) as first:
        receive(first)
        receive(first)
        current = focus(first, 80)
        with e.connect(e.second) as second:
            receive(second)
            receive(second)
            receive(first)
            first.send_json(dict(type="input", data="Vega", generation=current["generation"]))
            try:
                assert started.wait(3)
                assert focus(second, 100)["view_id"] == "aov_00000002"
            finally:
                gate.set()


@contextmanager
def refreshing(index):
    """A refresh of the memory index is under way: it holds the lock while it looks at every chat."""
    release, ready = Event(), Event()

    def hold():
        with index._lock:
            ready.set()
            release.wait(20)

    worker = Thread(target=hold)
    worker.start()
    try:
        assert ready.wait(3)
        yield
    finally:
        release.set()
        worker.join()


def test_keys_and_output_do_not_wait_for_a_refresh(screen):
    e = screen
    with e.connect(e.first) as view:
        receive(view)
        receive(view)
        event = focus(view, 80)
        peer, = e.session.subscribers
        with refreshing(memory_index.access_index(e.root)):
            view.send_json(dict(type="input", data="Sol", generation=event["generation"]))
            assert soon(lambda: e.writes == [b"Sol"])
            view.portal.call(peer.send_bytes, b"Vega")
            assert view.receive_bytes() == b"Vega"


def test_a_revocation_is_seen_during_a_refresh_that_the_watcher_did_not_report(screen):
    """The one who revokes waits for the refresh. The view must not: its first key is refused."""
    e = screen
    index = memory_index.access_index(e.root)
    with e.connect(e.first) as view:
        receive(view)
        receive(view)
        event = focus(view, 80)
        asked = index.known_access_epoch()
        with refreshing(index):
            e.access.clear()
            writer = Thread(target=memory_index.bump_access_epoch, args=(e.root,))
            writer.start()
            assert soon(lambda: index.known_access_epoch() != asked)
            assert writer.is_alive()
            view.send_json(dict(type="input", data="Sol", generation=event["generation"]))
            with pytest.raises(WebSocketDisconnect) as refused:
                receive(view)
            assert refused.value.code == 4403 and not e.writes
        writer.join()


def test_access_revision_changes_in_flight(screen, monkeypatch):
    e = screen
    with e.connect(e.first) as view:
        receive(view)
        receive(view)
        event = focus(view, 80)
        peer, = e.session.subscribers
        peer.input_generation = event["generation"]
        listed = e.hub.listing
        changes = [True]

        def concurrent(*args, **kwargs):
            if changes:
                changes.pop()
                memory_index.bump_access_epoch(e.root)
            return listed(*args, **kwargs)

        monkeypatch.setattr(e.hub, "listing", concurrent)
        memory_index.bump_access_epoch(e.root)
        peer.guarded(e.session.write)(b"Sol")
        assert e.writes == [b"Sol"] and not changes
        view.portal.call(peer.send_bytes, b"Vega")
        assert view.receive_bytes() == b"Vega"


@pytest.mark.parametrize("change", ["registry", "origin"])
def test_binding_before_rebuild(screen, change):
    e = screen
    with e.connect(e.first) as view:
        receive(view)
        receive(view)
        peer, = e.session.subscribers
        if change == "registry":
            e.row["agent_id"] = "ag-00000002"
            path = e.root / mirrors.termlib.FOLDER / mirrors.termlib.REGISTRY
        else:
            e.state.origins = lambda _: ("Atlas",)
            path = e.root / "projects" / "Atlas" / "chats" / e.row["agent_id"] / "meta.json"
        e.handler.on_any_event(watcher.FileModifiedEvent(str(path)))
        with pytest.raises(WebSocketDisconnect):
            view.portal.call(peer.send_bytes, b"Nova")


def test_live_shell_role(tmp_path, monkeypatch):
    from backend import termlib

    sid = "a0000001"
    row = dict(id=sid, backend="plain", project="Atlas", kind="shell", role="shell")
    plain = {sid: dict(fg="codex", activity=1.0)}
    links = {sid: {"agent_id": "codex-00000001", "by": "mark"}}
    monkeypatch.setattr(termlib, "_registered", lambda *_: ([row], plain, set(), {}))
    monkeypatch.setattr(termlib, "agent_links", lambda *a, **kw: links)
    enabled = False
    monkeypatch.setattr(mirrors.mode, "team_enabled", lambda _: enabled)

    def listed():
        return termlib.listing(tmp_path)[0]

    before = listed()
    assert before["role"] == "shell" and before["agent_id"] == "codex-00000001"
    enabled = True
    assert listed() == before | {"role": "chat"}
    assert row["role"] == "shell"
    enabled = False
    assert listed() == before
    enabled = True
    row["role"] = "server"
    assert listed()["role"] == "server"
    row["role"] = "shell"
    plain[sid]["fg"] = "bash"
    assert listed()["role"] == "shell"
    for program in ("sleep", "claude"):
        plain[sid]["fg"] = program
        links[sid]["by"] = "remembered"
        assert listed()["role"] == "shell"
    plain.clear()
    assert listed()["role"] == "shell"
    plain[sid] = dict(fg="codex", activity=1.0)
    links.clear()
    assert listed()["role"] == "shell"


def changed(e, *parts, text=None):
    """A file under the data folder is written, and the watcher reports it."""
    path = e.root.joinpath(*parts)
    if text is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    e.handler.on_any_event(watcher.FileModifiedEvent(str(path)))


def other_chat(e, text="{}"):
    changed(e, "projects", "Atlas", "chats", "ag-00000009", "meta.json", text=text)


def test_other_terminals_do_not_restart_the_check(screen, monkeypatch):
    """The page called the connection lost while each write of any chat began the check again."""
    e = screen
    listed, writes = e.hub.listing, iter(range(5))

    def busy(*args, **kwargs):
        if next(writes, None) is not None:
            other_chat(e)
            e.row["last_opened"] = len(e.calls)
            changed(e, mirrors.termlib.FOLDER, mirrors.termlib.REGISTRY)
        return listed(*args, **kwargs)

    monkeypatch.setattr(e.hub, "listing", busy)
    with e.connect(e.first) as view:
        assert receive(view)["type"] == "terminal-ready"
        receive(view)
        assert e.calls == [True]
        peer, = e.session.subscribers
        for _ in range(3):
            other_chat(e)
            view.portal.call(peer.send_bytes, b"Sol")
            assert view.receive_bytes() == b"Sol"
        assert e.calls == [True]


@pytest.mark.parametrize("change", ["own chat", "names this terminal", "unreadable", "row", "settings", "too many"])
def test_a_change_that_may_concern_the_terminal_is_checked(screen, monkeypatch, change):
    e = screen
    monkeypatch.setattr(mirrors, "MEMBERSHIP_POLL_S", 60)      # the quiet poll would take some of the changes first
    with e.connect(e.first) as view:
        receive(view)
        receive(view)
        peer, = e.session.subscribers
        e.calls.clear()
        if change == "own chat":
            changed(e, "projects", "Atlas", "chats", "ag-00000001", "meta.json", text="{}")
        elif change == "names this terminal":
            other_chat(e, '{"terminal": "abcd1234"}')
        elif change == "unreadable":
            other_chat(e, None)
        elif change == "row":
            e.row["state"] = "ended"
            changed(e, mirrors.termlib.FOLDER, mirrors.termlib.REGISTRY)
        elif change == "settings":
            changed(e, mirrors.app_settings.SETTINGS_FILENAME)
        else:
            for _ in range(mirrors.CHANGES_KEPT + 1):
                other_chat(e)
        view.portal.call(peer.send_bytes, b"Sol")
        assert view.receive_bytes() == b"Sol" and e.calls == [True]
        e.access.clear()
        changed(e, mirrors.app_settings.SETTINGS_FILENAME)
        with pytest.raises(WebSocketDisconnect):
            view.portal.call(peer.send_bytes, b"Vega")


CHAT = {"agent_id": "ag-00000001", "project": "Atlas", "terminal": "abcd1234", "tool": "claude-code", "turns": []}
OWN = ("projects", "Atlas", "chats", "ag-00000001", "meta.json")
#: What the hook was seen to write on a turn, after the first.
PROMPT = dict(chat_bytes=10, message_count=2, turns=[[2, 1.0, False]], last_active="2030-01-01T00:00:01",
              pending_turn=2, pending_started="2030-01-01T00:00:01", pending_operator=True,
              pending_session_ref="Sol", pending_user_text="Nova")
STOP = dict(chat_bytes=20, message_count=2, turns=[[2, 1.0, False]], last_active="2030-01-01T00:00:02",
            last_answer_at="2030-01-01T00:00:02", last_stop={"at": "2030-01-01T00:00:02"}, capture_stamps=[])


@pytest.fixture
def chat(screen, monkeypatch):
    """An open view of an agent whose chat was written a while ago, and a way to write it."""
    e = screen
    monkeypatch.setattr(mirrors, "MEMBERSHIP_POLL_S", 60)
    monkeypatch.setattr(e.state, "origins", lambda _: ())
    path = e.root.joinpath(*OWN)
    path.parent.mkdir(parents=True)

    def write(told=True, **fields):
        if told:
            changed(e, *OWN, text=json.dumps(CHAT | fields))
        else:
            path.write_text(json.dumps(CHAT | fields), encoding="utf-8")

    write()
    os.utime(path, (9e8, 9e8))
    return SimpleNamespace(write=write, path=path)


def shows(view, peer):
    view.portal.call(peer.send_bytes, b"Sol")
    assert view.receive_bytes() == b"Sol"


def test_a_turn_of_the_agent_does_not_walk_the_tabs(screen, chat):
    e = screen
    with e.connect(e.first) as view:
        receive(view)
        receive(view)
        peer, = e.session.subscribers
        for fields in (PROMPT, STOP) * 3:
            chat.write(**fields)
            shows(view, peer)
        assert e.calls == [True]


@pytest.mark.parametrize("tool", ["antigravity", "opencode"])
def test_a_turn_of_another_recorded_program_does_not_walk_the_tabs_either(screen, chat, tool):
    e = screen
    chat.write(told=False, tool=tool)
    os.utime(chat.path, (9e8, 9e8))
    with e.connect(e.first) as view:
        receive(view)
        receive(view)
        peer, = e.session.subscribers
        for fields in (PROMPT, STOP):
            chat.write(tool=tool, **fields)
            shows(view, peer)
        assert e.calls == [True]
        chat.write(tool=tool, session_ref="Vega")
        shows(view, peer)
        assert e.calls == [True, True]


def test_the_former_viewer_of_a_codex_tab_gets_nothing_while_its_new_holder_is_looked_up(screen, chat, monkeypatch):
    """No file tells that another chat took the tab: the check the turn starts is the first to see it."""
    e, gate, began, listing = screen, Event(), Event(), screen.hub.listing
    chat.write(told=False, tool="codex")
    os.utime(chat.path, (9e8, 9e8))

    def slow(*args, **kwargs):
        began.set()
        assert gate.wait(8)
        return listing(*args, **kwargs)

    with e.connect(e.first) as view:
        receive(view)
        receive(view)
        peer, = e.session.subscribers
        sent, send = [], peer.socket.send_bytes

        async def noted(data):
            sent.append(data)
            await send(data)

        monkeypatch.setattr(peer.socket, "send_bytes", noted)
        monkeypatch.setattr(e.hub, "listing", slow)
        e.row["agent_id"] = "ag-00000002"
        chat.write(tool="codex", **PROMPT)
        output = Thread(target=lambda: pytest.raises(WebSocketDisconnect, view.portal.call, peer.send_bytes, b"Sol"))
        output.start()
        try:
            assert began.wait(3)
            time.sleep(0.2)
            assert output.is_alive() and not sent
        finally:
            gate.set()
            output.join(5)
        with pytest.raises(WebSocketDisconnect) as refused:
            receive(view)
        assert refused.value.code == 4403 and not sent


def test_views_that_ask_together_share_a_look(tmp_path):
    """One change makes every view ask. Whoever asked before a look began is answered by it, nobody by an older one."""
    gate, began, seen = Event(), Event(), []

    def listing(root, *, fresh_links):
        assert fresh_links
        seen.append(len(seen))
        number = seen[-1]
        began.set()
        assert gate.wait(8)
        return [{"id": "Vega", "agent_id": number}]

    class Looks:
        given, numbers = 0, count(1)

        def __next__(self):
            self.given = next(self.numbers)
            return self.given

    service, answers = mirrors.Mirrors(SimpleNamespace(listing=listing), 8), []
    service.looks = Looks()
    views = [Thread(target=lambda: answers.append(service.holder(tmp_path, "Vega")))]
    views[0].start()
    assert began.wait(3)
    views += [Thread(target=lambda: answers.append(service.holder(tmp_path, "Vega"))) for _ in range(20)]
    for view in views[1:]:
        view.start()
    assert soon(lambda: service.looks.given == 22)      # The first asked and began, the others asked and wait.
    gate.set()
    for view in views:
        view.join(5)
    assert sorted(answers) == [0] + [1] * 20 and seen == [0, 1]
    assert service.holder(tmp_path, "Vega") == 2 and service.holder(tmp_path, "Sol") is None


@pytest.mark.parametrize("fields", [
    {"terminal": "abcd9999"}, {"helper": True}, {"project": "Nova"}, {"session_ref": "Vega"},
    {"a_field_nobody_listed": 1}])
def test_any_other_field_of_the_chat_is_checked(screen, chat, fields):
    e = screen
    with e.connect(e.first) as view:
        receive(view)
        receive(view)
        peer, = e.session.subscribers
        chat.write(**PROMPT | fields)
        shows(view, peer)
        assert e.calls == [True, True]
        for turn in (STOP, PROMPT):       # The check has seen the new facts: the next turns are turns again.
            chat.write(**turn | fields)
            shows(view, peer)
        assert e.calls == [True, True]
        chat.write(**PROMPT)              # Put back is a change too.
        shows(view, peer)
        assert e.calls == [True, True, True]


@pytest.mark.parametrize("kind", [{"tool": "codex"}, {"terminal_by": "mark"}, {"terminal_by": "turn"},
                                  {"tool": "a new program"}, {"terminal_by": "a new way"}, {"tool": None}],
                         ids=["Codex", "found by a mark", "found by a turn", "a new program", "a new way", "no program"])
def test_a_turn_is_checked_where_the_running_programs_decide_too(screen, chat, kind):
    """Two chats name one tab, and the programs in it say who holds it: ``listed`` stands for them here.
    The other takes the tab over while the first one's chat gets nothing but fields of a turn."""
    e = screen
    other_chat(e, json.dumps(CHAT | kind | {"agent_id": "ag-00000009"}))
    chat.write(told=False, **kind)
    os.utime(chat.path, (9e8, 9e8))
    with e.connect(e.first) as view:
        receive(view)
        receive(view)
        event = focus(view, 80)
        peer, = e.session.subscribers
        for n, fields in enumerate((PROMPT, STOP), len(e.calls) + 1):
            chat.write(**kind | fields)
            shows(view, peer)
            assert len(e.calls) == n
        e.row["agent_id"] = "ag-00000009"
        chat.write(**kind | PROMPT | {"pending_ping": True})
        view.send_json(dict(type="input", data="Sol", generation=event["generation"]))
        with pytest.raises(WebSocketDisconnect) as refused:
            receive(view)
        assert refused.value.code == 4403 and not e.writes


def test_a_chat_that_cannot_be_read_for_a_moment_closes_nothing(screen, chat):
    """Windows refuses a read while a file is replaced. The terminal's holder is known without it."""
    e = screen
    with e.connect(e.first) as view:
        receive(view)
        receive(view)
        peer, = e.session.subscribers
        changed(e, *OWN, text="{")
        shows(view, peer)
        assert e.calls == [True, True]
        chat.write(**PROMPT)               # What the check saw is not known: this write is looked into.
        shows(view, peer)
        assert e.calls == [True, True, True]


def test_a_turn_is_known_by_its_folder_however_the_watcher_spells_the_path(screen, chat):
    e = screen
    with e.connect(e.first) as view:
        receive(view)
        receive(view)
        peer, = e.session.subscribers
        chat.write(told=False, **PROMPT)
        service = e.hub.mirrors
        with service.changes_lock:
            service.changes.append(str(e.root / "projects" / ".." / "projects" / "Atlas" / "chats" / "ag-00000001" / "meta.json"))
            service.change += 1
        shows(view, peer)
        assert e.calls == [True]


def test_a_tab_found_by_its_screen_later_is_checked_from_then_on(screen, chat):
    e = screen
    with e.connect(e.first) as view:
        receive(view)
        receive(view)
        peer, = e.session.subscribers
        chat.write(**PROMPT)
        shows(view, peer)
        assert e.calls == [True]
        for n, fields in enumerate((STOP, PROMPT, STOP), 2):
            chat.write(**fields | {"terminal_by": "mark"})
            shows(view, peer)
            assert e.calls == [True] * n


@pytest.mark.parametrize("first", [True, False], ids=["the first check", "a later check"])
def test_a_chat_written_during_the_check_is_not_taken_for_seen(screen, chat, monkeypatch, first):
    """The check read the chat before the write, and the watcher tells of the write after the check."""
    e, listed, writes = screen, screen.hub.listing, []

    def busy(*args, **kwargs):
        row = listed(*args, **kwargs)
        if writes:
            chat.write(told=False, **writes.pop())
        return row

    monkeypatch.setattr(e.hub, "listing", busy)
    moved = {"terminal": "abcd9999"}
    if first:
        writes.append(moved)
    with e.connect(e.first) as view:
        receive(view)
        receive(view)
        peer, = e.session.subscribers
        if not first:
            writes.append(moved)
            chat.write(session_ref="Vega")
            shows(view, peer)
        before = len(e.calls)
        changed(e, *OWN)
        shows(view, peer)
        assert len(e.calls) == before + 1


def test_a_row_changed_during_the_check_and_put_back_is_checked_again(screen, monkeypatch):
    """The check answered for the row in between, not for the one that stands."""
    e = screen
    with e.connect(e.first) as view:
        receive(view)
        receive(view)
        peer, = e.session.subscribers
        service = peer.room.service
        listed, unrelated, turns = e.hub.listing, service.unrelated, []

        def between(*args, **kwargs):
            if not turns:
                turns.append("changed")
                e.row["project"] = "Nova"
                changed(e, mirrors.termlib.FOLDER, mirrors.termlib.REGISTRY)
            return listed(*args, **kwargs)

        def back(*args):
            if turns == ["changed"]:
                turns.append("put back")
                e.row["project"] = "Atlas"
            return unrelated(*args)

        monkeypatch.setattr(e.hub, "listing", between)
        monkeypatch.setattr(service, "unrelated", back)
        e.calls.clear()
        changed(e, mirrors.app_settings.SETTINGS_FILENAME)
        view.portal.call(peer.send_bytes, b"Sol")
        assert view.receive_bytes() == b"Sol"
        assert turns == ["changed", "put back"] and e.calls == [True, True]
