"""The capture hook tells the server which chats it wrote (capture.py
signal_changed_chats → GET /api/hooks/chat-changed, tk_ffd17e5f): bounded
at CHAT_SIGNAL_TIMEOUT_S on every system, silent on every failure, and the
server only marks the chat, for its own hook only."""

import importlib.util
import json
import socket
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import chatstore, msgledger
from tests.conftest import make_chat

_HOOKS = Path(__file__).resolve().parents[2] / "scripts" / "hooks"
class _Clock:
    """time.monotonic for the hook: moved only by what the test says took time."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _Spy:
    """A real socket from create_connection, with every call recorded."""

    def __init__(self, sock: socket.socket, calls: list[str]) -> None:
        self._sock, self.calls = sock, calls

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.calls.append("close")
        self._sock.close()

    def __getattr__(self, name):
        attr = getattr(self._sock, name)
        if callable(attr):
            def recorded(*args, **kwargs):
                self.calls.append(name)
                return attr(*args, **kwargs)
            return recorded
        return attr


def _spying(monkeypatch) -> list[str]:
    calls: list[str] = []
    real = socket.create_connection

    def connect(address, timeout=None, *args, **kwargs):
        calls.append("connect")
        return _Spy(real(address, timeout, *args, **kwargs), calls)

    monkeypatch.setattr(socket, "create_connection", connect)
    return calls


def _hook(name: str = "sp_capture_signal"):
    spec = importlib.util.spec_from_file_location(name, _HOOKS / "capture.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def hook(monkeypatch, data_root: Path):
    monkeypatch.setenv("SP_CHAT_SIGNAL", "1")
    mod = _hook()
    make_chat(data_root, "ALPHA", "cc-0000aaaa", [("2026-12-06T10:00:00", "hello", "hi")])
    mod.TurnCapture(data_root, "ALPHA", "cc-0000aaaa")
    return mod


def _port_of(listener: socket.socket) -> str:
    return str(listener.getsockname()[1])


# The hook's promises are checked by what it does, not by a stopwatch on a
# shared runner: it never reads an answer (no recv on its socket), it gives
# connect at most the budget it has left (the timeouts it passes, under a
# clock the test moves), and every failure is swallowed.

def test_no_server_raises_nothing_and_reads_nothing(hook, monkeypatch) -> None:
    with socket.socket() as probe:  # a port nobody listens on
        probe.bind(("127.0.0.1", 0))
        port = _port_of(probe)
    monkeypatch.setenv("SP_PORT", port)
    calls = _spying(monkeypatch)
    hook.signal_changed_chats()
    assert calls == ["connect"]  # refused at connect: nothing sent, nothing read


def test_a_server_that_never_answers_is_not_waited_for(hook, monkeypatch) -> None:
    """The request is sent and the socket closed without one read: a hook
    that waited for the answer would call recv here."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)  # accepts into the backlog, never answers
        monkeypatch.setenv("SP_PORT", _port_of(listener))
        calls = _spying(monkeypatch)
        hook.signal_changed_chats()
        conn, _ = listener.accept()
        with conn:
            conn.settimeout(10)
            got = b""
            while chunk := conn.recv(65536):
                got += chunk  # ends at the hook's close: it did not wait
    assert got.startswith(b"GET /api/hooks/chat-changed?project=ALPHA&agent=cc-0000aaaa ")
    assert "recv" not in calls and "makefile" not in calls
    assert calls[0] == "connect" and calls[-1] == "close" and "sendall" in calls


def test_a_slow_refusal_as_on_windows_spends_the_budget_once(hook, data_root: Path, monkeypatch) -> None:
    """Windows answers a closed localhost port only after its retries: the
    first connect is given the whole budget and takes it; nothing after it
    is tried (a second and third chat are signalled in the same run)."""
    for agent in ("cc-0000bbbb", "cc-0000cccc"):
        make_chat(data_root, "ALPHA", agent, [("2026-12-06T10:00:00", "hello", "hi")])
        hook.TurnCapture(data_root, "ALPHA", agent)
    clock = _Clock()
    monkeypatch.setattr(time, "monotonic", clock)
    budgets = []

    def slow_refusal(address, timeout=None, *args, **kwargs):
        assert timeout is not None, "a connect without a budget"
        budgets.append(timeout)
        clock.now += timeout  # it took all it was given
        raise ConnectionRefusedError(address)

    monkeypatch.setattr(socket, "create_connection", slow_refusal)
    hook.signal_changed_chats()
    assert budgets == [pytest.approx(hook.CHAT_SIGNAL_TIMEOUT_S)]


def test_the_budget_is_shared_by_the_chats_of_one_run(hook, data_root: Path, monkeypatch) -> None:
    """Each connect gets what is left of one budget, never a fresh one."""
    for agent in ("cc-0000bbbb", "cc-0000cccc"):
        make_chat(data_root, "ALPHA", agent, [("2026-12-06T10:00:00", "hello", "hi")])
        hook.TurnCapture(data_root, "ALPHA", agent)
    clock = _Clock()
    monkeypatch.setattr(time, "monotonic", clock)
    budgets = []

    def refused_after(address, timeout=None, *args, **kwargs):
        budgets.append(timeout)
        clock.now += 0.08
        raise ConnectionRefusedError(address)

    monkeypatch.setattr(socket, "create_connection", refused_after)
    hook.signal_changed_chats()
    assert budgets == pytest.approx([0.2, 0.12, 0.04])


def test_an_old_server_without_the_route_is_ignored(hook, monkeypatch) -> None:
    answered = threading.Event()

    def old_server(listener: socket.socket) -> None:
        conn, _ = listener.accept()
        with conn:
            conn.recv(65536)
            conn.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            answered.set()

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        monkeypatch.setenv("SP_PORT", _port_of(listener))
        threading.Thread(target=old_server, args=(listener,), daemon=True).start()
        calls = _spying(monkeypatch)
        hook.signal_changed_chats()  # raises nothing
        assert answered.wait(10)
    assert "recv" not in calls


def test_turned_off_it_sends_nothing(hook, monkeypatch) -> None:
    monkeypatch.setenv("SP_CHAT_SIGNAL", "0")
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: pytest.fail("no signal when off"))
    hook.signal_changed_chats()


# The server's side ---------------------------------------------------------

def _signal(client: TestClient, root: Path, project: str, agent: str, token: str | None):
    headers = {msgledger.STOP_PROOF_HEADER: msgledger.stop_proof(root, token)} if token else {}
    return client.get("/api/hooks/chat-changed", params={"project": project, "agent": agent}, headers=headers)


def _token(folder: Path) -> str:
    token = "a" * 64
    (folder / msgledger.STOP_TOKEN_FILE).write_text(json.dumps({"token": token}), encoding="utf-8")
    return token


def test_the_server_marks_its_own_hooks_chat_and_nothing_else(client: TestClient, data_root: Path) -> None:
    make_chat(data_root, "ALPHA", "cc-0000aaaa", [("2026-12-06T10:00:00", "hello", "hi")])
    folder = chatstore.folder(data_root, "ALPHA", "cc-0000aaaa")
    token = _token(folder)
    store = client.app.state.store  # type: ignore[attr-defined]
    store._take_changes()
    assert _signal(client, data_root, "ALPHA", "cc-0000aaaa", token).status_code == 204
    assert store._take_changes() == ({folder}, set(), False, False)
    # No proof, a wrong one, another chat's, or a path for a name: refused, nothing marked.
    assert _signal(client, data_root, "ALPHA", "cc-0000aaaa", None).status_code == 403
    assert _signal(client, data_root, "ALPHA", "cc-0000aaaa", "b" * 64).status_code == 403
    make_chat(data_root, "ALPHA", "cc-0000bbbb", [("2026-12-06T10:00:00", "hello", "hi")])
    assert _signal(client, data_root, "ALPHA", "cc-0000bbbb", token).status_code == 403
    assert _signal(client, data_root, "../ALPHA", "cc-0000aaaa", token).status_code == 403
    assert store._take_changes() == (set(), set(), False, False)


def test_a_real_server_marks_the_chat_though_the_hook_closed_first(hook, data_root: Path, monkeypatch) -> None:
    """The hook sends and closes without reading the answer: the server,
    a real uvicorn on a socket, still takes the request and marks the chat."""
    import asyncio

    import uvicorn

    from backend.server import create_app

    app = create_app(data_root=data_root, watch=False, run_monitor=False)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="on"))
    thread = threading.Thread(target=lambda: asyncio.run(server.serve(sockets=[listener])), daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 30
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        assert server.started
        store = app.state.store
        store._take_changes()
        monkeypatch.setenv("SP_PORT", _port_of(listener))
        hook.signal_changed_chats()
        folder = chatstore.folder(data_root, "ALPHA", "cc-0000aaaa")
        deadline = time.monotonic() + 5
        while folder not in store._changed_chats and time.monotonic() < deadline:
            time.sleep(0.02)
        assert store._take_changes() == ({folder}, set(), False, False)
    finally:
        server.should_exit = True
        thread.join(15)
        listener.close()
