"""The operator repairs Slightly Parallel through its own terminal: what must hold while the server is busy.

Every test here goes through the routes, the terminal's websocket and a real tmux. The server is made busy by
holding one thing at a time. While it is still held the keys must reach the program, and what they print must come
back over the same websocket: the operator sees the screen, not the pane. The tests count events and their order,
never seconds. ``HANG_S`` only ends a test that would otherwise wait for good.

Not reproduced here:
- the network. The client runs in this process, without uvicorn: a view that is dropped attaches again, but
  «Connection lost» itself, with its pings and timeouts, does not happen;
- the server's own loops. The apps start with ``watch=False``, so the file watchers and the message, backup and
  memory loops do not run. A lock such a loop would hold is held by the test, and a change on disk that a shared
  view hears of from the watcher is reported by the test;
- a real agent. The agents are a script that draws the program's input box and prints each line it reads. The Codex
  one is tied to its tab by the processes above its hook, as a Codex started in the tab itself is; the shared daemon
  of Codex, whose chats are found by a mark on the screen, does not run;
- a shell with a long start. Some cases type a command as soon as the view is there, before the shell has drawn its
  prompt, and assume that the terminal keeps the keys until the shell reads them. The product starts ``/bin/sh -l``,
  which on macOS runs the system's profile first; this file has not been run on macOS;
- the product's own 10 s limit for a tmux client to become ready. It is raised to ``HANG_S`` for the whole file, so
  a delay between the two is not caught here. test_terminal.py checks that the limit closes the view.
"""

from __future__ import annotations

import asyncio
import builtins
import gc
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import AbstractContextManager, ExitStack, contextmanager
from contextvars import ContextVar
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NamedTuple

import psutil
import pytest
from anyio import move_on_after
from anyio.to_thread import current_default_thread_limiter
from fastapi.testclient import TestClient

from backend import backup, hookshared, memory_index, messagedb, tablink, terminal_limit, termlib, timeauto, watcher
from backend.agentops import mirrors
from backend.file_safety import FileSafetyError, acquire_flock, lock_path
from backend.routers import terminal
from backend.server import create_app
from tests import conftest
from tests.conftest import own_tmux
from tests.test_agent_messages import CODEX, COORD, WORKER, _chat, _fake_agent, _logged, _send, needs_tmux, term  # noqa: F401
from tests.test_capture import capture
from tests.test_terminal import _on, _open, env  # noqa: F401

pytestmark = needs_tmux

HANG_S = 45.0
_ESCAPES = re.compile(rb"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[ -/]*[0-~])")


@pytest.fixture(autouse=True)
def _a_loaded_machine_is_not_a_failure(monkeypatch) -> None:
    """The server closes a view whose tmux client is not ready for keys within 10 s («tmux did not become ready for
    input»). That limit is not what is tested here: only a client that never becomes ready may fail a test."""
    monkeypatch.setattr(terminal, "TMUX_INPUT_READY_TIMEOUT_S", HANG_S)


@pytest.fixture(autouse=True)
def _no_tmux_server_is_left(tmp_path: Path) -> Iterator[None]:
    """``env`` and ``term`` end their tmux server after the app has closed, and not when closing it fails. This one is
    set up before them, so it ends last, whatever happened to them."""
    root = tmp_path / "data"
    with own_tmux(root):
        yield
    assert not termlib._tmux_socket_exists(root), "the test's tmux socket file is still there"


def _socket_path(c: TestClient) -> Callable[[str], str]:
    token = c.get("/api/terminal/state").json()["token"]
    return lambda sid: f"/ws/terminal/{sid}?token={token}"


def _type(ws: Any, text: str) -> None:
    ws.send_json({"type": "input", "data": text, "typed": True})


def _recorded_tabs(root: Path, count: int) -> None:
    """Sleeping tabs in the registry: a busy operator's list without its processes."""
    for i in range(count):
        termlib.put(root, {"id": f"recorded{i:02}", "project": "alpha", "kind": "shell", "backend": "tmux",
                           "asleep": True})


class Hold:
    """Calls that wait inside the server until ``release``."""

    def __init__(self) -> None:
        self.entered, self.release = threading.Semaphore(0), threading.Event()

    def before(self, real: Callable[..., Any]) -> Callable[..., Any]:
        def held(*args: Any, **kwargs: Any) -> Any:
            if not self.release.is_set():
                self.entered.release()
                assert self.release.wait(3 * HANG_S), "the test never released the server"
            return real(*args, **kwargs)
        return held


@contextmanager
def _held(monkeypatch: pytest.MonkeyPatch, owner: Any, name: str, work: list[Callable[[], Any]],
          waiting: int = 1) -> Iterator[list[Future[Any]]]:
    """``work`` runs, and ``waiting`` calls of ``owner.name`` stand still, for as long as the block lasts."""
    hold = Hold()
    monkeypatch.setattr(owner, name, hold.before(getattr(owner, name)))
    with ThreadPoolExecutor(len(work)) as pool:
        running = [pool.submit(job) for job in work]
        try:
            deadline = time.monotonic() + HANG_S
            for _ in range(waiting):
                while not hold.entered.acquire(timeout=0.05):
                    for job in running:
                        if job.done():
                            job.result()  # a job that failed on its way says why
                    assert time.monotonic() < deadline and not all(job.done() for job in running), f"{name} was not reached"
            yield running
        finally:
            hold.release.set()
        for job in running:
            job.result(HANG_S)


def _taken(lock: Any) -> bool:
    """Another thread cannot have this lock now."""
    def free() -> bool:
        got = lock.acquire(blocking=False)
        if got:
            lock.release()
        return got

    with ThreadPoolExecutor(1) as other:
        return not other.submit(free).result()


def _file_taken(file: Path) -> bool:
    """Another writer of ``file`` cannot have its lock file now."""
    try:
        with acquire_flock(lock_path(file), timeout_s=0):
            return False
    except FileSafetyError:
        return True


def _message_writer_waits(root: Path) -> bool:
    """Another writer of the messages cannot begin now."""
    try:
        with messagedb.connection(root, write=True, timeout=0):
            return False
    except messagedb.LedgerBusy:
        return True


@contextmanager
def _views_held(store: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[list[Future[Any]]]:
    """A rebuild stands still where it publishes, and holds the lock of the views."""
    with _held(monkeypatch, store, "_next_publication", [store.rebuild]) as held:
        assert _taken(store._lock), "the pause does not hold the lock of the views"
        yield held


def test_a_held_job_that_fails_on_its_way_says_why(monkeypatch) -> None:
    def broken() -> None:
        raise LookupError("no such page")

    with pytest.raises(LookupError, match="no such page"), _held(monkeypatch, termlib, "listing", [broken]):
        pytest.fail("nothing is held")


# ---------------------------------------------------------------- requests hold every HTTP worker


@contextmanager
def _every_http_worker_busy(c: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    limiter = c.portal.call(current_default_thread_limiter)
    workers = int(limiter.total_tokens)

    def page() -> None:
        assert c.get("/api/sessions").status_code == 200

    # More requests than workers: the rest wait in line, as on the operator's machine.
    with _held(monkeypatch, c.app.state.store, "_fetch", [page] * (workers + 8), waiting=workers):
        assert limiter.available_tokens == 0
        yield
        assert limiter.available_tokens == 0, "the server was not busy to the end"


def _read_until(ws: Any, done: Callable[[dict[str, Any]], bool]) -> bool:
    """Read what the server sends until ``done``; a close raises, a server that stays silent gives False."""
    async def read() -> bool:
        with move_on_after(HANG_S):
            while True:
                message = await ws._send_rx.receive()
                ws._raise_on_close(message)
                if done(message):
                    return True
        return False

    return ws.portal.call(read)


def _frame(ws: Any, kind: str) -> dict[str, Any]:
    """The next text frame of this type; the terminal's own output between them is passed over."""
    got: list[dict[str, Any]] = []

    def done(message: dict[str, Any]) -> bool:
        got.append(json.loads(message.get("text") or "{}"))
        return got[-1].get("type") == kind

    assert _read_until(ws, done), f"the terminal never sent {kind!r}"
    return got[-1]


def _shows(ws: Any, text: str) -> None:
    """This view's socket brings ``text`` to the screen."""
    raw = bytearray()

    def done(message: dict[str, Any]) -> bool:
        raw.extend(message.get("bytes") or b"")
        return text.encode() in _ESCAPES.sub(b"", bytes(raw))

    assert _read_until(ws, done), f"{text!r} never came back over the websocket, only {_ESCAPES.sub(b'', bytes(raw))!r}"


@contextmanager
def _views(c: TestClient, tabs: list[str]) -> Iterator[list[Any]]:
    path = _socket_path(c)
    with ExitStack() as sockets:
        yield [sockets.enter_context(c.websocket_connect(path(sid))) for sid in tabs]


def _shared_path(c: TestClient, sid: str) -> str:
    """A view of an agent's terminal that several windows may share (multi-agent development is on)."""
    c.post("/api/settings", json={"values": {"agents.multi_agent_development": True}}).raise_for_status()
    c.app.state.store.rebuild()  # type: ignore[attr-defined]
    return _socket_path(c)(sid) + "&input_ready=1&view_id=view-1&window_id=window-1&project=alpha"


class AgentView(NamedTuple):
    ws: Any
    chat: str                            # the chat that the product says holds this terminal
    keys: Callable[[str], None]
    log: Path                            # the lines the agent read
    turn_passes: Callable[[], None]      # the agent's hook writes its chat, and the watcher reports it
    another_chat_names_the_tab: Callable[[], None]


OWN, SHARED, CODEX_SHARED = "own view", "shared view", "shared view of a Codex chat"
TURN = "shared view as a turn passes"
# What the capture hook changes in a chat's meta.json on an ordinary turn. Nothing here says who holds the tab.
PENDING = {"pending_turn", "pending_started", "pending_operator", "pending_session_ref", "pending_user_text"}
OPENED = PENDING | {"chat_bytes", "message_count", "turns", "last_active", "capture_stamps"}
ENDED = PENDING | {"chat_bytes", "last_active", "last_answer_at", "last_stop", "capture_stamps"}


@contextmanager
def _working_agent(c: Any, root: Path, work: Path, view: str) -> Iterator[AgentView]:
    """The view of an agent at work, attached and already typed into."""
    threads = set(threading.enumerate())
    agent = CODEX if view == CODEX_SHARED else WORKER
    sid, log = _fake_agent(c, root, work, agent)
    chat = c.app.state.terminal_hub.listed(root, sid, fresh_links=True)["agent_id"]
    assert chat == agent

    chats = root / "projects" / "alpha" / "chats"
    hook = capture.TurnCapture(root, "alpha", agent)

    def reported(chat: str) -> None:
        handler.on_any_event(watcher.FileModifiedEvent(str(chats / chat / "meta.json")))

    def hook_writes(write: Callable[[str], Any], text: str, fields: set[str]) -> None:
        meta = chats / agent / "meta.json"
        before = json.loads(meta.read_text(encoding="utf-8"))
        write(text)
        after = json.loads(meta.read_text(encoding="utf-8"))
        changed = {k for k in before | after if before.get(k) != after.get(k)}
        assert changed and changed <= fields, f"not an ordinary turn's write: {changed - fields}"
        reported(agent)

    def turn_passes() -> None:
        hook_writes(hook.complete_turn, "done", ENDED)
        hook_writes(hook.open_turn, "and now this", OPENED)

    def another_chat_names_the_tab() -> None:
        # Active earlier than the agent, so the tab stays the agent's. Of two chats active at the same moment the one
        # whose folder the disk lists first would get it.
        _chat(root, COORD, terminal=sid, last_active="2026-11-19T09:00:00", terminal_at="2026-11-19T09:00:00")
        reported(COORD)

    if view == TURN:
        hook.open_turn("the first question")
        # A file written a moment before it is read may change again within the same clock tick, so the view cannot
        # know that it saw this content, and the first change after costs one check. An old file has no such doubt.
        written = time.time() - 60
        os.utime(chats / agent / "meta.json", (written, written))
    else:
        # A turn is open since long ago: a key that looks for a missed Stop would walk every tab and process here.
        _chat(root, agent, terminal=sid, pending_turn=1, pending_started="2026-11-19T10:00:00")
    # The watcher tells a shared view what changed on disk; without one the view asks again twice a second.
    handler = watcher.DebouncedHandler(lambda: None, root=root)
    c.app.state.watchers.append(SimpleNamespace(_handler=handler))
    try:
        with c.websocket_connect(_socket_path(c)(sid) if view == OWN else _shared_path(c, sid)) as ws:
            more: dict[str, Any] = {}
            if view != OWN:
                ws.send_json({"type": "focus", "cols": 100, "rows": 30})
                while (owner := _frame(ws, "owner"))["view_id"] is None:
                    pass
                more = {"generation": owner["generation"]}

            def keys(text: str) -> None:
                for key in text:
                    ws.send_json({"type": "input", "data": key, "typed": True, **more})

            keys("warm\r")
            _shows(ws, "got: warm")
            yield AgentView(ws, chat, keys, log, turn_passes, another_chat_names_the_tab)
    finally:
        c.app.state.watchers.pop()
        handler.close()
        for timer in threading.enumerate():  # each report began one, and a cancelled one takes a moment to end
            if timer not in threads and timer.name == "sp-watch-changed":
                timer.join(HANG_S)


def test_no_timer_of_the_watcher_outlives_the_view(term) -> None:  # noqa: F811
    c, root, work = term
    before = set(threading.enumerate())
    with _working_agent(c, root, work, TURN) as agent:
        agent.turn_passes()
    assert not [t for t in threading.enumerate() if t not in before and t.name == "sp-watch-changed"]


def test_open_terminals_take_keys_while_every_http_worker_is_busy(env, monkeypatch) -> None:  # noqa: F811
    c, root, _ = env
    _on(c)
    _recorded_tabs(root, 53)
    tabs = [_open(c)["id"] for _ in range(5)]
    with _views(c, tabs) as views:
        for ws in views:
            _type(ws, "warm-")
            _shows(ws, "warm-")
        with _every_http_worker_busy(c, monkeypatch):
            for i, ws in enumerate(views):
                for key in f"tab{i}":
                    _type(ws, key)
                _shows(ws, f"tab{i}")


def test_a_dropped_terminal_attaches_again_while_every_http_worker_is_busy(env, monkeypatch) -> None:  # noqa: F811
    c, root, _ = env
    _on(c)
    _recorded_tabs(root, 57)
    sid = _open(c)["id"]
    path = _socket_path(c)
    with _views(c, [sid]) as [ws]:
        _type(ws, "before-")
        _shows(ws, "before-")
    with _every_http_worker_busy(c, monkeypatch), c.websocket_connect(path(sid) + "&input_ready=1") as again:
        _frame(again, "terminal-ready")
        _shows(again, "before-")
        _type(again, "after")
        _shows(again, "after")


@pytest.mark.parametrize("agent", [WORKER, CODEX], ids=["Claude Code", "Codex"])
def test_an_agents_shared_view_attaches_while_every_http_worker_is_busy(term, monkeypatch, agent) -> None:  # noqa: F811
    """The check that this view may see the terminal must not wait for a page's worker: the screen would stay black
    until one of the held requests ends."""
    c, root, work = term
    sid, _log = _fake_agent(c, root, work, agent)
    shared = _shared_path(c, sid)
    with c.websocket_connect(shared) as ws:
        _shows(ws, "fake agent ready")
    with _every_http_worker_busy(c, monkeypatch), c.websocket_connect(shared) as again:
        _shows(again, "fake agent ready")


def test_enter_runs_the_command_while_every_http_worker_is_busy(env, monkeypatch) -> None:  # noqa: F811
    """What the server notes about a line when Enter is pressed must not wait for a page's worker: the line would
    not run until one of the held requests ends."""
    c, root, work = env
    _on(c)
    sid = _open(c)["id"]
    ran = work / "ran"
    with _views(c, [sid]) as [ws]:
        _type(ws, "echo warm$((1+1)) | tee -a ran\r")
        _shows(ws, "warm2")
        with _every_http_worker_busy(c, monkeypatch):
            _type(ws, "echo busy$((1+1)) | tee -a ran\r")
            assert _logged(ran, 2, HANG_S) == ["warm2", "busy2"], "Enter waited for a page's request"
            _shows(ws, "busy2")
        _type(ws, "echo last >> ran\r")
        assert _logged(ran, 3, HANG_S) == ["warm2", "busy2", "last"]


# ---------------------------------------------------------------- one slow thing at a time


def _tab_list(c: TestClient) -> Callable[[], Any]:
    return lambda: c.get("/api/terminal/sessions?fresh=true").raise_for_status()  # not the last poll's answer


def _tab_walk(c, _root, monkeypatch, _chat_id) -> AbstractContextManager[Any]:
    return _held(monkeypatch, termlib, "listing", [_tab_list(c)])


def _process_table(c, _root, monkeypatch, _chat_id) -> AbstractContextManager[Any]:
    return _held(monkeypatch, terminal_limit, "_process_parents",
                 [lambda: c.get("/api/terminal/limit").raise_for_status()])


def _agent_links(c, _root, monkeypatch, _chat_id) -> AbstractContextManager[Any]:
    return _held(monkeypatch, termlib, "agent_links", [_tab_list(c)])


def _timer_disk_reads(c, _root, monkeypatch, _chat_id) -> AbstractContextManager[Any]:
    # The timer's own thread runs this every TICK_SEC.
    timer = timeauto.of(c.app)
    return _held(monkeypatch, timer, "modes", [timer.tick])


def _view_rebuild(c, _root, monkeypatch, _chat_id) -> AbstractContextManager[Any]:
    return _views_held(c.app.state.store, monkeypatch)


def _memory_refresh(_c, root, monkeypatch, _chat_id) -> AbstractContextManager[Any]:
    # Reading the chats' memory: the index looks at every chat's folder under its lock.
    return _held(monkeypatch, memory_index, "_file_sig", [lambda: memory_index.get_memory_index(root)])


def _meta_of(root: Path, chat: str) -> Path:
    return root / "projects" / "alpha" / "chats" / chat / "meta.json"


def _message_writer(_c, root, _monkeypatch, _chat_id) -> AbstractContextManager[Any]:
    return messagedb.connection(root, write=True)


def _registry_lock(_c, root, _monkeypatch, _chat_id) -> AbstractContextManager[Any]:
    return acquire_flock(lock_path(termlib.registry_path(root)))


def _chat_meta_lock(_c, root, _monkeypatch, chat) -> AbstractContextManager[Any]:
    return acquire_flock(lock_path(_meta_of(root, chat)))


def _backup_lock(_c, _root, _monkeypatch, _chat_id) -> AbstractContextManager[Any]:
    return backup.BUSY


# Each hold, and whether what it is named after is really held now, for the chat of the view. ``None``: a function
# that stands still, and ``_held`` goes on only once it does.
HOLDS: dict[Callable[..., AbstractContextManager[Any]], Callable[[Any, Path, str], bool] | None] = {
    _tab_walk: None, _process_table: None, _agent_links: None, _timer_disk_reads: None,
    _view_rebuild: lambda c, _root, _chat_id: _taken(c.app.state.store._lock),
    _memory_refresh: lambda _c, root, _chat_id: _taken(memory_index.access_index(root)._lock),
    _message_writer: lambda _c, root, _chat_id: _message_writer_waits(root),
    _registry_lock: lambda _c, root, _chat_id: _file_taken(termlib.registry_path(root)),
    _chat_meta_lock: lambda _c, root, chat: _file_taken(_meta_of(root, chat)),
    _backup_lock: lambda _c, _root, _chat_id: _taken(backup.BUSY),
}


@pytest.mark.parametrize("view", [OWN, SHARED, CODEX_SHARED, TURN])
def test_typed_keys_arrive_and_show_while_the_server_is_held(term, monkeypatch, view) -> None:  # noqa: F811
    c, root, work = term
    assert _send(c, WORKER, COORD, "a message that waits: this chat has no terminal").status_code == 201
    with _working_agent(c, root, work, view) as agent:
        lines = ["warm"]
        for busy, really_held in HOLDS.items():
            if view == TURN and busy is _chat_meta_lock:
                continue  # the hook that writes the turn waits for that lock itself
            name = busy.__name__.strip("_")
            lines.append(f"held-by-{name}")
            try:
                with monkeypatch.context() as patch, busy(c, root, patch, agent.chat) as held:
                    assert really_held is None or really_held(c, root, agent.chat), f"{name} holds something else"
                    if view == TURN:
                        agent.turn_passes()
                    agent.keys(lines[-1] + "\r")
                    assert _logged(agent.log, len(lines), HANG_S) == lines
                    _shows(agent.ws, f"got: {lines[-1]}")
                    if isinstance(held, list):
                        assert not any(job.done() for job in held), "the server was released before the keys arrived"
            except BaseException as exc:
                exc.add_note(f"while the server was held by: {name}")
                raise


class _CountedLock:
    def __init__(self, real: Any, count: Callable[[], None]) -> None:
        self.real, self.count = real, count

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        self.count()  # a try too: some callers wait by trying again and again
        return self.real.acquire(blocking, timeout)

    def release(self) -> None:
        self.real.release()

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, *_: Any) -> None:
        self.release()


def _socket_costs(c: Any, monkeypatch: pytest.MonkeyPatch, root: Path, view: str) -> Counter[str]:
    """From now on: what the work of the views' sockets reads and locks, by name. Opened before the views.

    Not counted: other files than the three named here; the locks a key takes by design, all held for a moment
    in memory (the terminal's input lock file, the hub's, the input state's, the timer's signals); every other lock
    not named here (the build's, the message ledger's own, the memberships' cache); a process started without
    termlib's tmux calls; single processes asked through psutil, except for their children."""
    on_socket: ContextVar[bool] = ContextVar("on_socket", default=False)
    cost: Counter[str] = Counter()
    serve = mirrors.Mirrors.serve

    async def marked(*args: Any) -> None:
        on_socket.set(True)  # this socket's work and its worker threads, not the server's own loops
        await serve(*args)

    def note(what: str) -> None:
        if on_socket.get() and what:
            cost[what] += 1

    def counted(owner: Any, name: str, what: Callable[..., str]) -> None:
        real = getattr(owner, name)

        def call(*args: Any, **kwargs: Any) -> Any:
            note(what(*args))
            return real(*args, **kwargs)

        monkeypatch.setattr(owner, name, call)

    def product_file(file: Any, *_: Any) -> str:
        if not isinstance(file, (str, os.PathLike)):
            return ""
        if Path(file) == termlib.registry_path(root):
            return "tab registry"
        if Path(file).suffix == ".json" and Path(file).parent.parent.name == ".sessions":
            return "breadcrumb"
        if Path(file).name != "meta.json":
            return ""
        # After its own chat changed, a view may read that one file again.
        return "" if view == TURN and Path(file).parent.name == WORKER else "chat meta"

    def shared_lock(fh: Any) -> str:
        name = Path(fh.name).name
        return "" if name.startswith("input-") else f"lock {name}"  # the terminal's own: it keeps the keys in order

    monkeypatch.setattr(mirrors.Mirrors, "serve", marked)
    counted(termlib, "listing", lambda *_: "tab walk")
    counted(terminal_limit, "_process_parents", lambda *_: "process table")
    counted(psutil, "process_iter", lambda *_: "process table")
    counted(psutil.Process, "children", lambda *_: "process children")
    # psutil._ppid_map is left alone: conftest takes a changed one for a test's own table and switches ps off.
    counted(terminal_limit, "_ps_parents", lambda *_: "ps")
    counted(hookshared, "_ps_parents", lambda *_: "ps")
    if sys.platform.startswith("linux"):
        assert terminal_limit._ps_parents(), "the counters switched off the way the product reads processes"
    counted(termlib, "_tmux", lambda *_, **__: "tmux")
    counted(builtins, "open", product_file)
    counted(io, "open", product_file)
    counted(hookshared, "try_lock", shared_lock)
    counted(hookshared, "try_lock_shared", shared_lock)
    counted(sqlite3, "connect", lambda *_, **__: "database")
    monkeypatch.setattr(backup, "BUSY", _CountedLock(backup.BUSY, lambda: note("backup lock")))
    store, timer = c.app.state.store, timeauto.of(c.app)
    counted(store, "_read_rows", lambda *_: "view query")
    for owner, name, what in ((memory_index.access_index(root), "_lock", "memory index lock"), (store, "_lock", "view lock"),
                              (termlib, "_link_lock", "links lock"), (tablink, "_crumb_lock", "breadcrumbs lock"),
                              (timer, "_lock", "timer lock"), (timer, "_modes_lock", "timer lock")):
        monkeypatch.setattr(owner, name, _CountedLock(getattr(owner, name), partial(note, what)))
    counted(termlib, "write_operator", lambda *_: "key")
    return cost


@pytest.mark.parametrize("view", [OWN, SHARED, CODEX_SHARED, TURN])
def test_a_key_takes_no_shared_lock_and_reads_no_list_at_5_and_at_58_tabs(term, monkeypatch, view) -> None:  # noqa: F811
    """Every shared lock ends its wait by itself after seconds: a key path that takes one and carries on without it
    still delivers the key, late. So the locks are counted, not waited for."""
    c, root, work = term
    cost = _socket_costs(c, monkeypatch, root, view)
    with _working_agent(c, root, work, view) as agent:
        lines, seen = ["warm"], {}
        for others in (4, 57):
            _recorded_tabs(root, others)
            lines.append(f"abcdefghijklmnopq{others:02}")
            cost.clear()
            if view == TURN:
                agent.turn_passes()
            agent.keys(lines[-1] + "\r")
            assert _logged(agent.log, len(lines), HANG_S) == lines
            _shows(agent.ws, f"got: {lines[-1]}")
            seen[others + 1] = dict(cost)
        # Enter asks tmux once where the cursor stands.
        assert seen == {tabs: {"key": 20, "tmux": 1} for tabs in (5, 58)}, f"by number of tabs: {seen}"


@pytest.mark.parametrize("view", [SHARED, CODEX_SHARED])
def test_a_shared_view_checks_once_who_holds_the_tab_when_another_chat_names_it(term, monkeypatch, view) -> None:  # noqa: F811
    """Here the wait is by design: the view may belong to somebody else now, so the next key and the screen wait for
    the walk that tells. The change is paid for once, by the task that reads the keys and the one that sends the
    screen if both meet it, and never by the keys that follow."""
    c, root, work = term
    cost = _socket_costs(c, monkeypatch, root, view)
    with _working_agent(c, root, work, view) as agent:
        seen = {}
        for others in (4, 57):
            _recorded_tabs(root, others)
            cost.clear()
            agent.another_chat_names_the_tab()
            agent.keys("Z")
            _shows(agent.ws, "Z")
            change = cost["tab walk"]
            cost.clear()
            line = f"abcdefghijklmnopq{others:02}"
            agent.keys(line + "\r")
            _shows(agent.ws, f"got: Z{line}")
            seen[others + 1] = (change, cost["key"], cost["tab walk"])
        assert all(change in (1, 2) and keys == 20 and walks == 0 for change, keys, walks in seen.values()), (
            f"by number of tabs: walks for the change, keys after it, walks for them: {seen}")


# ---------------------------------------------------------------- what a terminal takes, it gives back


def test_twenty_terminal_cycles_return_threads_descriptors_children_and_tasks(term) -> None:  # noqa: F811
    c, root, work = term
    path = _socket_path(c)
    process = psutil.Process()
    anchor = _open(c)["id"]  # tmux's server stays up between the cycles

    async def tasks() -> int:
        return len(asyncio.all_tasks())

    def held() -> Counter[str]:
        gc.collect()
        # The two shared pools have a limit and keep idle workers. Every other thread belongs to somebody.
        own = Counter(t.name.split("_")[0] for t in threading.enumerate()
                      if not t.name.startswith(("AnyIO worker thread", "asyncio_")))
        return Counter({
            **{f"thread {name}": n for name, n in own.items()},
            "descriptors": process.num_fds(),
            "children": len(process.children()),
            "tasks": c.portal.call(tasks),
            "views": len(c.app.state.terminal_hub.clients),
            "tmux sessions": len(termlib.tmux(root, "list-sessions").stdout.splitlines()),
            "tmux clients": len(termlib.tmux(root, "list-clients").stdout.splitlines()),
        })

    def cycle(n: int) -> None:
        sid = _open(c)["id"]
        for visit in ("first", "again"):
            with c.websocket_connect(path(sid)) as ws:
                _type(ws, f"echo {visit}-{n}-$((6*7))\r")
                _shows(ws, f"{visit}-{n}-42")
            assert c.get("/api/terminal/sessions").status_code == 200
            assert _send(c, WORKER, COORD, f"{visit} {n}").status_code == 201
        assert c.post(f"/api/terminal/sessions/{sid}/close", json={}).is_success

    for n in range(3):
        cycle(n)
    # What the warm-up still gives back must not count as its level: a leak would hide under it.
    warmed, same = held(), 0
    deadline = time.monotonic() + HANG_S
    while same < 10:
        assert time.monotonic() < deadline, f"the server never came to rest: {warmed}"
        time.sleep(0.05)
        now = held()
        same = same + 1 if now == warmed and not now["views"] and not now["tmux clients"] else 0
        warmed = now
    for n in range(3, 23):
        cycle(n)
    deadline = time.monotonic() + HANG_S
    # A dropped socket's client ends a moment after the socket: wait for the counts, not for a time.
    while grown := {what: (warmed[what], now) for what, now in held().items() if now > warmed[what]}:
        assert time.monotonic() < deadline, f"after 20 cycles, warmed and now: {grown}"
        time.sleep(0.05)
    assert [row["id"] for row in termlib.rows(root)] == [anchor]


def test_an_app_that_fails_to_close_leaves_no_tmux_server_and_no_socket_file(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("SHELL", "/bin/sh")
    root, close = tmp_path / "failing", TestClient.__exit__
    (root / "projects" / "alpha").mkdir(parents=True)

    def fails(client: TestClient, *error: Any) -> None:
        close(client, *error)
        raise RuntimeError("the app failed to close")

    monkeypatch.setattr(TestClient, "__exit__", fails)
    with pytest.raises(RuntimeError, match="the app failed to close"), own_tmux(root):
        with TestClient(create_app(data_root=root, watch=False, run_monitor=False)) as c:
            _on(c)
            _open(c)
            assert termlib.tmux(root, "list-sessions", running_only=True).returncode == 0
    assert termlib.tmux(root, "list-sessions", running_only=True).returncode != 0, "the tmux server still runs"
    assert not termlib._tmux_socket_exists(root), "the tmux socket file is still there"


@pytest.fixture()
def server(tmp_path) -> Iterator[Path]:
    """The data root of a tmux server that runs, for a test of how it ends."""
    root = tmp_path / "server"
    root.mkdir()
    with own_tmux(root):
        termlib.tmux(root, "new-session", "-d", "sleep 600").check_returncode()
        yield root


def _runs(root: Path) -> bool:
    return termlib.tmux(root, "list-sessions", running_only=True).returncode == 0


def test_a_kill_that_ends_the_server_late_is_no_failure(server, monkeypatch) -> None:
    real = conftest._run

    def slow(argv: list[str], **options: Any) -> Any:
        done = real(argv, **options)
        time.sleep(2 * conftest.TMUX_END_S)
        return done

    with monkeypatch.context() as patch:
        patch.setattr(conftest, "TMUX_END_S", 0.1)
        patch.setattr(conftest, "_run", slow)
        with own_tmux(server):
            pass
    assert not _runs(server) and not termlib._tmux_socket_exists(server)


def _tmux_answers_late(monkeypatch: pytest.MonkeyPatch, times: int) -> None:
    """The clean-up's first questions to tmux run out of time, then it answers."""
    real, left = conftest._run, iter(range(times))

    def slow(argv: list[str], **options: Any) -> Any:
        if next(left, None) is not None:
            raise subprocess.TimeoutExpired(argv, options["timeout"])
        return real(argv, **options)

    monkeypatch.setattr(conftest, "_run", slow)


def test_a_tmux_server_that_answers_late_is_asked_again(server, monkeypatch) -> None:
    _tmux_answers_late(monkeypatch, 3)
    with own_tmux(server):
        pass
    assert not _runs(server), "the tmux server still runs"
    assert not termlib._tmux_socket_exists(server)


def test_a_clean_up_that_fails_removes_the_socket_and_hides_no_error(server, monkeypatch) -> None:
    pid = termlib.tmux(server, "display-message", "-p", "#{pid}", running_only=True).stdout.strip()
    with monkeypatch.context() as patch:
        _tmux_answers_late(patch, 1_000_000)
        patch.setattr(conftest, "TMUX_END_S", 0.2)
        with pytest.raises(ValueError, match="the test's own failure") as failed, own_tmux(server):
            raise ValueError("the test's own failure")
    try:
        assert "still there" in "".join(failed.value.__notes__)
        assert not termlib._tmux_socket_exists(server)
    finally:
        psutil.Process(int(pid)).terminate()  # with its socket gone, only its process is left to end it


def test_a_test_that_replaced_tmux_is_cleaned_up_with_the_real_one(server, monkeypatch) -> None:
    def replaced(*_: Any, **__: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess([], 0, "", "")  # a server that answers for ever

    with monkeypatch.context() as patch:
        for owner, name in ((termlib, "tmux"), (termlib, "tmux_read"), (termlib, "_tmux"), (subprocess, "run")):
            patch.setattr(owner, name, replaced)
        patch.setattr(conftest, "TMUX_END_S", 10.0)
        with own_tmux(server):
            pass
    assert not _runs(server), "the tmux server still runs"


def test_a_tmux_folder_set_for_a_while_inside_the_block_is_cleaned_too(server, monkeypatch) -> None:
    with tempfile.TemporaryDirectory(prefix="sp-", dir="/tmp") as folder:  # short: a socket's path has a limit
        with own_tmux(server):
            # Undone before the block ends, as pytest may undo a test's monkeypatch before it leaves a fixture.
            with monkeypatch.context() as patch:
                patch.setenv("TMUX_TMPDIR", folder)
                termlib.tmux(server, "new-session", "-d", "sleep 600").check_returncode()
                assert _runs(server) and termlib._tmux_socket_exists(server)
        assert not _runs(server) and not termlib._tmux_socket_exists(server), "the server in the first folder is left"
        monkeypatch.setenv("TMUX_TMPDIR", folder)
        assert not _runs(server) and not termlib._tmux_socket_exists(server), "the server in the changed folder is left"
        monkeypatch.delenv("TMUX_TMPDIR")


# ---------------------------------------------------------------- one more tab while the others start


def test_one_more_tab_is_usable_while_others_start_and_the_views_rebuild(env, monkeypatch) -> None:  # noqa: F811
    c, root, work = env
    _on(c)
    path = _socket_path(c)
    store = c.app.state.store

    def start(n: int) -> Callable[[], Any]:
        return lambda: _open(c, command=f"echo started-{n} >> tab{n}")

    # Each of the four waits for its shell's prompt before its command is typed.
    with _held(monkeypatch, termlib, "wait_for_prompt", [start(n) for n in range(4)], waiting=4) as starting, \
            _views_held(store, monkeypatch) as rebuilding:
        sid = _open(c)["id"]
        with c.websocket_connect(path(sid)) as ws:
            for key in "echo first-$((6*7)) | tee -a mine\r":  # at once: nothing has been drawn yet
                _type(ws, key)
            assert _logged(work / "mine", 1, HANG_S) == ["first-42"]
            _shows(ws, "first-42")
            _type(ws, "echo second >> mine\r")
            assert _logged(work / "mine", 2, HANG_S) == ["first-42", "second"]
        assert not any(job.done() for job in [*starting, *rebuilding])
    assert [_logged(work / f"tab{n}", 1, HANG_S) for n in range(4)] == [[f"started-{n}"] for n in range(4)]
