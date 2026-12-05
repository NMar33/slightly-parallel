"""The bytes a tmux client prints reach the page unchanged and in order (tk_d48702cb).

The duplicated rows of tk_d48702cb were first suspected in the PTY read ->
WebSocket path: reordered reads, a UTF-8 character or an escape sequence
split at a chunk edge. This test taps the real pump's reads and compares them
with the frames the socket delivers, for an Ink-style TUI with an exact-width
Cyrillic row and a spinner redrawn with relative moves.

TERMINAL_STREAM_DUMP=<file> writes the recording (chunks base64, the tmux capture)
for frontend/src/features/terminal/fixtures/ink-spinner-tmux.json
(frontend/src/features/terminal/stream.test.ts replays it into xterm.js).
"""

from __future__ import annotations

import base64
import json
import os
import shlex
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import termlib
from backend.routers import terminal
from backend.server import create_app

TMUX = termlib.tmux_path() is not None
FAKE_TUI = Path(__file__).parent / "fixtures" / "ink_spinner.py"
COLS, ROWS = 82, 26


@pytest.mark.skipif(not TMUX or os.name == "nt", reason="tmux is not installed")
def test_pty_reads_reach_the_socket_byte_for_byte_and_in_order(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("SHELL", "/bin/sh")
    root = tmp_path / "data"
    (root / "projects" / "alpha").mkdir(parents=True)
    work = tmp_path / "work"
    work.mkdir()
    (root / "integrations.csv").write_text(f"project,path\nalpha,{work}\n", encoding="utf-8")

    reads: list[bytes] = []
    real = terminal.PtySession.read_chunk

    def tapped(session):  # the bytes exactly as os.read returned them
        data = real(session)
        reads.append(data)
        return data

    monkeypatch.setattr(terminal.PtySession, "read_chunk", tapped)
    try:
        with TestClient(create_app(data_root=root, watch=False)) as c:
            assert c.post("/api/settings", json={"values": {"terminal.enabled": True}}).status_code == 200
            tok = c.get("/api/terminal/state").json()["token"]
            cmd = f"{shlex.quote(sys.executable)} {shlex.quote(str(FAKE_TUI))} {COLS} 30"
            sid = c.post("/api/terminal/sessions", json={"kind": "shell", "project": "alpha"}).json()["session"]["id"]
            termlib.wait_for_prompt(root, sid)
            frames: list[bytes] = []
            seen = b""
            deadline = time.monotonic() + 30
            with c.websocket_connect(f"/ws/terminal/{sid}?token={tok}&cols={COLS}&rows={ROWS}") as ws:
                ws.send_text(json.dumps({"type": "input", "data": f"clear; exec {cmd}\r", "typed": True}))
                while b"ink-spinner-done" not in seen and time.monotonic() < deadline:
                    got = ws.receive_bytes()
                    frames.append(got)
                    seen += got
                time.sleep(0.3)
                plain = termlib.tmux(root, "capture-pane", "-p", "-t", termlib.PREFIX + sid).stdout
            c.post(f"/api/terminal/sessions/{sid}/close", json={})
    finally:
        termlib.tmux(root, "kill-server")

    assert b"ink-spinner-done" in seen, "the fake TUI did not finish"
    if os.environ.get("TERMINAL_STREAM_DUMP"):
        Path(os.environ["TERMINAL_STREAM_DUMP"]).write_text(json.dumps({
            "cols": COLS, "rows": ROWS, "plain": plain,
            "reads": [base64.b64encode(r).decode() for r in reads],
            "chunks": [base64.b64encode(f).decode() for f in frames],
        }, ensure_ascii=False), encoding="utf-8")
    # Every frame the socket delivered is one PTY read, same bytes, same order.
    assert frames == reads[: len(frames)]


@pytest.mark.skipif(os.name == "nt", reason="uses a Unix pty")
def test_streaming_terminals_retire_readers_after_each_wave() -> None:
    import asyncio
    import threading

    def readers():
        return {t for t in threading.enumerate() if t.name.startswith("pty_")}

    async def exercise():
        baseline = readers()
        for wave in range(3):
            sessions = []
            try:
                for i in range(4):
                    command = "i=0; while [ $i -lt 500 ]; do echo spinner-$i; i=$((i+1)); done; echo DONE; read hold"
                    session = terminal.PtySession(f"spinner-{wave}-{i}", ["/bin/sh", "-c", command],
                                                  "/", 80, 24, {})
                    sessions.append(session)
                    session.pump_task = asyncio.create_task(terminal._pump(session))
                async with asyncio.timeout(10):
                    while not all(b"DONE" in s.buffer for s in sessions):
                        await asyncio.sleep(.01)
                assert len(readers() - baseline) <= len(sessions) + 1
            finally:
                for s in sessions:
                    s.close()
                await asyncio.wait_for(asyncio.gather(*(s.pump_task for s in sessions)), 5)
            deadline = time.monotonic() + 2
            while readers() - baseline and time.monotonic() < deadline:
                await asyncio.sleep(.01)
            assert not readers() - baseline, "closed terminals kept idle PTY readers"

    asyncio.run(exercise())


@pytest.mark.parametrize("cancel_again", [False, True])
def test_cancelling_pump_releases_session_after_its_blocked_read(cancel_again: bool) -> None:
    import asyncio
    import threading
    from types import SimpleNamespace

    reading = threading.Event()
    closing = asyncio.Event()
    unblock = threading.Event()
    released_event = threading.Event()
    finished = threading.Event()
    released = []

    def read():
        reading.set()
        unblock.wait(5)
        finished.set()
        return b""

    def release():
        released.append(finished.is_set())
        released_event.set()

    session = SimpleNamespace(closed=False, read_chunk=read, close=closing.set, release=release)

    async def exercise():
        task = asyncio.create_task(terminal._pump(session))
        try:
            assert await asyncio.to_thread(reading.wait, 3)
            task.cancel()
            await asyncio.wait_for(closing.wait(), 3)
            if cancel_again:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 3)
            unblock.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3)
            assert await asyncio.to_thread(released_event.wait, 3)
            assert released == [True]
        finally:
            unblock.set()

    asyncio.run(exercise())
