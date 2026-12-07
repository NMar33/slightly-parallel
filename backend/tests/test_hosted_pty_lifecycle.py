import asyncio
import subprocess
import sys
import threading
from pathlib import Path

import psutil

from backend import conpty_host
from backend.routers.terminal import _pump
from backend.terminal_pty import WinPtySession


_REAL_SERVE = conpty_host._serve


class FakeNative:
    def __init__(self, argv, cwd, cols, rows, env):
        self.directory = Path(cwd)
        self.proc = subprocess.Popen([sys.executable, "-c", argv[0]])
        self.pid = self.proc.pid

    def read(self, *, batch_bytes=0):
        self.proc.wait()
        return b""

    def write(self, data):
        (self.directory / "write.started").touch()
        threading.Event().wait(30)
        return "written"

    def kill(self):
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait()


def _serve_with_fake_native(*args):
    conpty_host.conpty.ConPty = FakeNative
    _REAL_SERVE(*args)


def test_close_while_pump_releases_helper_and_write_is_waiting(tmp_path, monkeypatch):
    monkeypatch.setattr(conpty_host, "_serve", _serve_with_fake_native)
    session = WinPtySession("review", ["import time; time.sleep(30)"], str(tmp_path), 80, 24, {})
    host = session.con
    release_started = threading.Event()
    process_closed = threading.Event()
    helper_killed = threading.Event()
    release = host.release
    allow_kill_to_return = threading.Event()
    close_process = host._proc.close
    kill_tree = conpty_host.conpty.kill_tree

    def observe_release():
        release_started.set()
        release()

    def observe_process_close():
        close_process()
        process_closed.set()

    def pause_kill_after_helper_death(pid):
        kill_tree(pid)
        helper_killed.set()
        assert allow_kill_to_return.wait(10)

    monkeypatch.setattr(host, "release", observe_release)
    monkeypatch.setattr(host._proc, "close", observe_process_close)
    monkeypatch.setattr(conpty_host.conpty, "kill_tree", pause_kill_after_helper_death)

    async def run():
        read = session.pump_task = asyncio.create_task(_pump(session))
        write = asyncio.create_task(asyncio.to_thread(session.write, b"x"))
        try:
            async with asyncio.timeout(5):
                while not (tmp_path / "write.started").exists():
                    await asyncio.sleep(.01)
            close = asyncio.create_task(asyncio.to_thread(session.close))
            try:
                assert await asyncio.to_thread(helper_killed.wait, 5)
                assert await asyncio.to_thread(release_started.wait, 5)
                assert not process_closed.is_set()
            finally:
                allow_kill_to_return.set()
            await close
            assert await write == "uncertain"
            await read
            assert process_closed.is_set()
        finally:
            allow_kill_to_return.set()
            session.close()

    asyncio.run(run())


def test_eof_leaves_no_idle_host_process(tmp_path, monkeypatch):
    monkeypatch.setattr(conpty_host, "_serve", _serve_with_fake_native)
    session = WinPtySession("review", ["pass"], str(tmp_path), 80, 24, {})
    host = session.con
    helper = psutil.Process(host._proc.pid)
    try:
        asyncio.run(_pump(session))
        assert not session.alive()
        assert not helper.is_running()
        assert host.control.closed and host.output.closed
    finally:
        session.close()


class FakeBatchedNative(FakeNative):
    def read(self, *, batch_bytes=0):
        if getattr(self, "sent", False):
            return b""
        self.sent = True
        return b"x" * batch_bytes


def _serve_with_batched_native(*args):
    conpty_host.conpty.ConPty = FakeBatchedNative
    _REAL_SERVE(*args)


def test_hosted_pty_sends_batched_reads_over_the_output_pipe(tmp_path, monkeypatch):
    monkeypatch.setattr(conpty_host, "_serve", _serve_with_batched_native)
    session = WinPtySession("batch", ["pass"], str(tmp_path), 80, 24, {})
    try:
        assert session.read_chunk() == b"x" * conpty_host.conpty.PTY_READ_BATCH_BYTES
        assert session.read_chunk() == b""
    finally:
        session.close()
