"""Lifecycle ownership with isolated apps and fake PTYs."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest
from fastapi.testclient import TestClient

from backend import termlib
from backend.db import ViewStore
from backend.routers import terminal
from backend.server import create_app
from backend.terminal_hub import TerminalHub, _NoScreen, _TooMany


def test_each_app_exposes_its_own_terminal_hub(tmp_path: Path) -> None:
    roots = [tmp_path / name for name in ("a", "b")]
    for root in roots:
        root.mkdir()
    apps = [create_app(data_root=root, watch=False, run_monitor=False) for root in roots]
    hubs = [getattr(app.state, "terminal_hub", None) for app in apps]
    assert all(hub is not None for hub in hubs)
    assert hubs[0] is not hubs[1]


def test_hub_holds_attaches_and_closes_a_fake_plain_terminal(tmp_path: Path) -> None:
    opened = []

    class FakePty:
        def __init__(self, sid, *_args, **_kwargs):
            self.sid = sid
            self.closed = False
            self.subscribers = set()
            opened.append(self)

        def alive(self):
            return not self.closed

        def close(self):
            self.closed = True

    def unexpected_start(*_args, **_kwargs):
        raise AssertionError("attaching here has no transport that can start a pump")

    hub = TerminalHub(FakePty, unexpected_start)
    row = {"id": "test", "backend": "plain", "cwd": str(tmp_path), "command": "echo one"}
    termlib.put(tmp_path, row)
    session, fresh = hub.hold_plain(tmp_path, row, limit=0)
    assert fresh and opened == [session]
    websocket = object()
    _, key, attached, fresh, pending = hub.attach(tmp_path, row["id"], 80, 24, websocket)
    assert attached is session and not fresh and pending == "echo one"
    assert hub.subscribe(key, session, websocket, in_tmux=False, read_replay=lambda: b"replayed") == (
        True, b"replayed",
    )
    hub.detach(key, session, websocket, in_tmux=False)
    assert not session.closed and not session.subscribers
    hub.close(tmp_path, row["id"])
    assert session.closed and hub.plain_session(row["id"]) is None
    assert termlib.get(tmp_path, row["id"]) is None


def test_hub_wake_holds_the_lifecycle_lock_through_a_racing_close(tmp_path: Path, monkeypatch) -> None:
    hub = TerminalHub(lambda *_args, **_kwargs: None, lambda *_args, **_kwargs: None)
    sid = "sleeping"
    termlib.put(tmp_path, {"id": sid, "backend": "plain", "kind": "shell", "asleep": True})
    monkeypatch.setattr(termlib, "uses_tmux", lambda _settings: False)
    monkeypatch.setattr(hub, "start_plain", lambda *_args: None)
    opening, closing, proceed = Event(), Event(), Event()
    open_session = termlib.open_session

    def paused_open(*args, **kwargs):
        opening.set()
        assert proceed.wait(10)
        return open_session(*args, **kwargs)

    def close():
        closing.set()
        hub.close(tmp_path, sid)

    monkeypatch.setattr(termlib, "open_session", paused_open)
    with ThreadPoolExecutor(max_workers=2) as pool:
        wake = pool.submit(hub.wake, tmp_path, sid, ViewStore(tmp_path), {})
        try:
            assert opening.wait(10)
            assert hub.session_change(sid).locked()
            end = pool.submit(close)
            assert closing.wait(10)
        finally:
            proceed.set()
        assert wake.result(timeout=10)["id"] == sid
        end.result(timeout=10)
    assert termlib.get(tmp_path, sid) is None


def test_shutting_down_an_app_closes_only_its_own_terminals(tmp_path: Path, monkeypatch) -> None:
    closed: list[str] = []

    class FakePty:
        pump_task = None
        type_task = None
        closed = False
        subscribers = ()

        def __init__(self, sid, *_args, **_kwargs):
            self.sid = sid

        def read_chunk(self):
            return b""

        def close(self):
            self.closed = True
            closed.append(self.sid)

    def app_at(root):
        (root / "projects" / "alpha").mkdir(parents=True)
        (root / "integrations.csv").write_text(f"project,path\nalpha,{root}\n", encoding="utf-8")
        return create_app(data_root=root, watch=False, run_monitor=False)

    def open_shell(client, root):
        settings = client.post("/api/settings", json={
            "values": {"terminal.enabled": True, "terminal.keep": "plain"},
        })
        assert settings.status_code == 200
        response = client.post("/api/terminal/sessions", json={"project": "alpha", "cwd": str(root)})
        assert response.status_code == 201, response.text
        return response.json()["session"]["id"]

    monkeypatch.setattr(terminal, "open_pty", FakePty)
    root_a, root_b = tmp_path / "a", tmp_path / "b"
    app_a, app_b = app_at(root_a), app_at(root_b)
    with TestClient(app_b) as b:
        with TestClient(app_a) as a:
            sid_a = open_shell(a, root_a)
            sid_b = open_shell(b, root_b)
        assert closed == [sid_a]
    assert closed == [sid_a, sid_b]


@pytest.mark.parametrize("backend", ["plain", "tmux"])
def test_pending_pty_counts_at_the_limit_and_releases_its_slot_on_failure(tmp_path, monkeypatch, backend):
    opening, release = Event(), Event()
    attempts = []

    def open_pty(sid, *_args, **_kwargs):
        attempts.append(sid)
        if sid == "slow":
            opening.set()
            assert release.wait(5)
            raise OSError("PTY failed to start")
        return FakePty()

    class FakePty:
        pid = 123

        def close(self):
            pass

    hub = TerminalHub(open_pty, lambda *_args: None)
    monkeypatch.setattr("backend.terminal_hub.MAX_TERMINAL_VIEWS", 1)
    monkeypatch.setattr(termlib, "alive_tmux", lambda *_args: True)
    monkeypatch.setattr(termlib, "attach_argv", lambda *_args: ["tmux"])
    monkeypatch.setattr(termlib, "register_client", lambda *_args: lambda: None)

    def start(sid):
        row = {"id": sid, "backend": backend, "cwd": str(tmp_path)}
        if backend == "tmux":
            termlib.put(tmp_path, row)
            return hub.attach(tmp_path, sid, 80, 24, object())[2]
        with hub.session_change(sid):
            return hub.hold_plain(tmp_path, row, limit=1)[0]

    with ThreadPoolExecutor(max_workers=2) as pool:
        slow = pool.submit(start, "slow")
        try:
            assert opening.wait(5)
            other = pool.submit(start, "other")
            with pytest.raises(_TooMany):
                other.result(timeout=2)
            assert attempts == ["slow"]
        finally:
            release.set()
        with pytest.raises(OSError, match="PTY failed to start"):
            slow.result(timeout=5)
    assert isinstance(start("other"), FakePty)


def test_close_all_discards_a_pty_that_finishes_opening_afterwards(tmp_path):
    opening, release = Event(), Event()

    class FakePty:
        closed = False

        def close(self):
            self.closed = True

    pty = FakePty()

    def open_pty(*_args, **_kwargs):
        opening.set()
        assert release.wait(5)
        return pty

    hub = TerminalHub(open_pty, lambda *_args: None)

    def start():
        with hub.session_change("slow"):
            hub.hold_plain(tmp_path, {"id": "slow", "backend": "plain"}, limit=1)

    with ThreadPoolExecutor(max_workers=2) as pool:
        slow = pool.submit(start)
        try:
            assert opening.wait(5)
            pool.submit(hub.close_all).result(timeout=2)
        finally:
            release.set()
        with pytest.raises(_NoScreen):
            slow.result(timeout=5)
    assert pty.closed and hub.plain_session("slow") is None


def test_reaping_a_pty_does_not_hold_the_registry_lock(tmp_path):
    entered, release = Event(), Event()

    class OldPty:
        closed = False

        def alive(self):
            entered.set()
            assert release.wait(10)
            return False

        def close(self):
            self.closed = True

    old = OldPty()
    hub = TerminalHub(lambda *_args, **_kwargs: None, lambda *_args: None)
    hub.sessions["terminal"] = old
    replacement = object()

    def replace():
        with hub.lock:
            assert hub.sessions["terminal"] is old
            hub.sessions["terminal"] = replacement

    with ThreadPoolExecutor(max_workers=2) as pool:
        reap = pool.submit(hub.reap_dead)
        try:
            assert entered.wait(5)
            pool.submit(replace).result(timeout=2)
        finally:
            release.set()
        reap.result(timeout=5)
    assert hub.plain_session("terminal") is replacement


def test_display_polls_reuse_process_observations_and_keep_live_activity(tmp_path):
    class Pty:
        last_output = 1.0
        pid = 10
        closed = False
        observations = 0

        def alive(self):
            return True

        def foreground(self, _children):
            self.observations += 1
            return "bash"

    hub = TerminalHub(lambda *_args, **_kwargs: None, lambda *_args: None)
    session = Pty()
    hub.sessions["terminal"] = session
    first, _ = hub._poll_plain_snapshot()
    session.last_output = 2.0
    second, _ = hub._poll_plain_snapshot()
    assert session.observations == 1
    assert first["terminal"]["activity"] == 1.0
    assert second["terminal"]["activity"] == 2.0
    hub._plain_snapshot(None)
    assert session.observations == 2  # lifecycle and limit reads still observe immediately


def test_reconnect_times_are_visible_immediately_and_persisted_in_one_batch(tmp_path, monkeypatch):
    import asyncio

    hub = TerminalHub(lambda *_args, **_kwargs: None, lambda *_args: None)
    for sid in ("first", "second"):
        termlib.put(tmp_path, {"id": sid, "backend": "plain"})
    recorded = []
    record_opened = termlib.record_opened

    def record(root, stamps):
        recorded.append(stamps)
        record_opened(root, stamps)

    monkeypatch.setattr(termlib, "record_opened", record)

    async def check():
        for sid in ("first", "second"):
            hub.note_opened(tmp_path, sid)
        before_flush = {row["id"]: row["last_opened"] for row in hub.listing(tmp_path)}
        assert set(before_flush) == {"first", "second"}
        assert recorded == []
        await hub.finish_opened()
        assert recorded == [before_flush]
        assert {row["id"]: row["last_opened"] for row in termlib.rows(tmp_path)} == before_flush

    asyncio.run(check())


def test_display_polls_can_show_previous_foreground_while_refresh_runs(monkeypatch):
    entered, release = Event(), Event()
    import time

    class Pty:
        closed = False
        last_output = 1.0

    hub = TerminalHub(lambda *_args, **_kwargs: None, lambda *_args: None)
    held = (("terminal", Pty()),)
    hub.sessions.update(held)
    hub._poll_cache = (held, time.monotonic() - 1, {"terminal": {"fg": "first"}})

    def probe(parents):
        entered.set()
        assert release.wait(5)
        return {"terminal": {"fg": "second"}}, set()

    monkeypatch.setattr(hub, "_plain_snapshot", probe)
    with ThreadPoolExecutor(max_workers=1) as pool:
        refresh = pool.submit(hub._poll_plain_snapshot)
        try:
            assert entered.wait(3)
            assert hub._poll_plain_snapshot()[0]["terminal"]["fg"] == "first"
        finally:
            release.set()
        assert refresh.result(timeout=3)[0]["terminal"]["fg"] == "second"
    assert hub._poll_plain_snapshot()[0]["terminal"]["fg"] == "second"


def test_terminal_shutdown_retries_a_failed_last_opened_batch(tmp_path, monkeypatch):
    import asyncio

    hub = TerminalHub(lambda *_args, **_kwargs: None, lambda *_args: None)
    termlib.put(tmp_path, {"id": "first", "backend": "plain"})
    record_opened = termlib.record_opened
    attempts = []

    def record(root, stamps):
        attempts.append(stamps)
        if len(attempts) == 1:
            raise OSError("temporary registry failure")
        record_opened(root, stamps)

    monkeypatch.setattr(termlib, "record_opened", record)

    async def check():
        hub.note_opened(tmp_path, "first")
        assert hub._opened_task is not None
        await hub._opened_task
        assert termlib.rows(tmp_path)[0].get("last_opened") is None
        await hub.finish_opened()

    asyncio.run(check())
    assert len(attempts) == 2
    assert termlib.rows(tmp_path)[0]["last_opened"] == attempts[0]["first"]
