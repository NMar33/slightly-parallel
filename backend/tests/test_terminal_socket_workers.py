"""An open terminal view keeps working while requests hold every HTTP worker, and a close passes blocked writes."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from anyio.to_thread import current_default_thread_limiter

from backend import termlib
from backend.routers import terminal
from tests.test_terminal import _on, _open, _wait_screen, env, needs_tmux  # noqa: F401 — env is a fixture

HANG_S = 30


@pytest.fixture()
def one_place(monkeypatch) -> None:
    """One place in each of the socket's own pools: whatever kept its place would stop the next step."""
    monkeypatch.setattr(terminal, "MAX_TERMINAL_VIEWS", 1)


@contextmanager
def _every_http_worker_taken(c) -> Iterator[None]:
    pages = [object() for _ in range(int(c.portal.call(current_default_thread_limiter).total_tokens))]

    async def take() -> None:
        for page in pages:
            current_default_thread_limiter().acquire_on_behalf_of_nowait(page)

    async def give_back() -> None:
        for page in pages:
            current_default_thread_limiter().release_on_behalf_of(page)

    c.portal.call(take)
    try:
        yield
    finally:
        c.portal.call(give_back)


def _seen(monkeypatch, owner, name: str) -> threading.Event:
    done, real = threading.Event(), getattr(owner, name)

    def call(*args, **kwargs):
        try:
            return real(*args, **kwargs)
        finally:
            done.set()

    monkeypatch.setattr(owner, name, call)
    return done


def _view(c, sid: str):
    return c.websocket_connect(f"/ws/terminal/{sid}?token={c.get('/api/terminal/state').json()['token']}")


@needs_tmux
def test_select_resize_enter_and_close_pass_while_every_http_worker_is_taken(one_place, env, monkeypatch) -> None:  # noqa: F811
    c, root, _ = env
    _on(c)
    sid = _open(c)["id"]
    termlib.wait_for_prompt(root, sid)
    cancelled = _seen(monkeypatch, termlib, "cancel_selection")
    resized = _seen(monkeypatch, terminal, "_wait_for_tmux_pane_size")
    closed = _seen(monkeypatch, termlib, "close")
    with _view(c, sid) as ws, _every_http_worker_taken(c):
        ws.send_json({"type": "input", "data": "\x1b[<0;1;1M", "typed": False})  # a left click may start a selection
        ws.send_json({"type": "resize", "cols": 91, "rows": 27})
        ws.send_json({"type": "input", "data": "echo ran-$((6*7))\r", "typed": True})
        assert "ran-42" in _wait_screen(root, sid, "ran-42", HANG_S)
        assert cancelled.is_set() and resized.is_set(), "a step this test is about was not taken"
        ws.send_json({"type": "close"})
        assert closed.wait(HANG_S), "the close waited for a page's request"


@needs_tmux
def test_a_close_does_not_wait_behind_a_blocked_write(one_place, env, monkeypatch) -> None:  # noqa: F811
    """The program in one tab reads no input, and its write holds the last write place."""
    c, root, _ = env
    _on(c)
    stuck, other = _open(c)["id"], _open(c)["id"]
    held, release, write = threading.Event(), threading.Event(), termlib.write_operator

    def held_write(data_root, sid, *args):
        if sid == stuck:
            held.set()
            assert release.wait(2 * HANG_S)
        return write(data_root, sid, *args)

    monkeypatch.setattr(termlib, "write_operator", held_write)
    closed = _seen(monkeypatch, termlib, "close")
    with _view(c, stuck) as blocked, _view(c, other) as ws:
        try:
            blocked.send_json({"type": "input", "data": "x", "typed": True})
            assert held.wait(HANG_S)
            ws.send_json({"type": "close"})
            assert closed.wait(HANG_S), "the close waited behind a blocked write"
        finally:
            release.set()
