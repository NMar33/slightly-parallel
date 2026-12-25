"""The plain terminal session implementations shared by the hub and its HTTP routes."""

from __future__ import annotations

import asyncio
import os
import struct
import subprocess
import sys
import threading
import time
from typing import Any, Callable

from fastapi import WebSocket

from . import conpty, termlib

if os.name != "nt":
    import fcntl
    import termios


#: The pty's size limits: a Unix winsize and a Windows COORD are 16-bit.
_MAX_ROWS, _MAX_COLS = 500, 1000


def _size(cols: int, rows: int) -> tuple[int, int]:
    return min(max(cols, 1), _MAX_COLS), min(max(rows, 1), _MAX_ROWS)


# Run terminal setup in a fresh interpreter. start_new_session makes it a
# session leader before it claims the slave as its controlling terminal.
_PTY_EXEC = """
import fcntl, os, sys, termios
fcntl.ioctl(0, termios.TIOCSCTTY, 0)
cwd, strict, *argv = sys.argv[1:]
try:
    os.chdir(cwd)
except OSError:
    if strict == "1":
        sys.exit(126)
try:
    os.execvp(argv[0], argv)
except OSError:
    sys.exit(127)
"""


class PtySession:
    """One pty the server holds: a shell (plain) or a tmux client (tmux)."""

    confirmed_folder: termlib.ConfirmedFolder | None = None
    display_starting_until: float = 0.0

    def __init__(self, session_id: str, argv: list[str], cwd: str, cols: int, rows: int, env: dict[str, str], *,
                 strict_cwd: bool = False):
        self.session_id = session_id
        self.fd, slave = os.openpty()
        try:
            self.resize(cols, rows)
            self._process = subprocess.Popen(
                [sys.executable, "-I", "-S", "-c", _PTY_EXEC, cwd, str(int(strict_cwd)), *argv],
                stdin=slave, stdout=slave, stderr=slave, start_new_session=True,
                close_fds=True, env={**os.environ, **env},
            )
        except BaseException:
            os.close(self.fd)
            raise
        finally:
            os.close(slave)
        self.pid = self._process.pid
        self.release_client: Callable[[], None] | None = None
        self._fd_lock = threading.Lock()
        self.buffer = bytearray()  # recent output, replayed on reconnect
        self.subscribers: set[WebSocket] = set()
        self.pump_task: asyncio.Task | None = None
        self.type_task: asyncio.Task | None = None
        self.last_output = time.time()
        self.closed = False

    def read_chunk(self) -> bytes:
        """The next output, blocking (a pump thread); b"" or OSError at the end."""
        return os.read(self.fd, 8192)

    def in_raw_mode(self) -> bool:
        """True once the Unix client's terminal input mode has been set."""
        try:
            return not (termios.tcgetattr(self.fd)[3] & termios.ICANON)
        except (OSError, termios.error):
            return False

    def foreground(self, children: dict[int, list[int]] | None = None) -> str:
        return termlib.foreground_of_fd(self.fd)

    def resize(self, cols: int, rows: int) -> None:
        # The pty takes 16-bit sizes: past them struct.pack raised after the
        # fork, and the shell lived on with no owner.
        cols, rows = _size(cols, rows)
        winsize = struct.pack("HHHH", rows, cols, 0, 0)
        try:
            fcntl.ioctl(self.fd, termios.TIOCSWINSZ, winsize)
        except OSError:
            pass

    def write(self, data: bytes) -> termlib.InputWrite:
        with self._fd_lock:
            if self.closed or self.fd < 0:
                return "failed"
            try:
                # Pin this PTY across the blocking write. The pump can release
                # its fd while the write is blocked, and the OS may reuse it.
                fd = os.dup(self.fd)
            except OSError:
                return "failed"
        written = 0
        try:
            while written < len(data) and not self.closed:
                count = os.write(fd, data[written:])
                if count == 0:
                    break
                written += count
        except OSError:
            pass
        finally:
            os.close(fd)
        if written == len(data):
            return "written"
        return "uncertain" if written else "failed"

    def alive(self) -> bool:
        with self._fd_lock:
            return not self.closed and self._process.poll() is None

    def close(self) -> None:
        """Once only. Kill the child and reap it (off this thread: a zombie per
        closed view otherwise). The fd is closed by whoever reads it, when its
        read returns — closed under a read, its number could go to the next pty
        and the stale read would swallow that terminal's output."""
        with self._fd_lock:
            if self.closed:
                return
            self.closed = True
            # Keep the ownership check and signal together. An alive() call
            # must never reap the child and free its PID between them.
            needs_reap = self._process.poll() is None
            if needs_reap:
                try:
                    self._process.kill()
                except OSError:
                    pass
        if self.release_client is not None:
            self.release_client()

        if needs_reap:
            threading.Thread(target=self._process.wait, name="sp-pty-reap", daemon=True).start()
        if self.pump_task is None or self.pump_task.done():
            self.release()

    def release(self) -> None:
        """Close the fd, once, when nothing reads it any more."""
        with self._fd_lock:
            if self.fd < 0:
                return
            fd, self.fd = self.fd, -1
        try:
            os.close(fd)
        except OSError:
            pass


class WinPtySession(PtySession):
    """A plain terminal on Windows: the same session (buffer, views, pump),
    its pty a ConPTY (conpty.py). There is no fd: ``fd`` stays -1, and the
    pump reads through ``read_chunk``."""

    def __init__(self, session_id: str, argv: list[str], cwd: str, cols: int, rows: int, env: dict[str, str],
                 module: Any = None):
        self.session_id = session_id
        cols, rows = _size(cols, rows)
        from .conpty_host import HostedConPty

        shell_env = {**os.environ, **env}
        self.con = (HostedConPty(argv, cwd, cols, rows, shell_env) if module is None else
                    conpty.ConPty(argv, cwd, cols, rows, shell_env, module=module))
        self.pid = self.con.pid
        self.fd = -1
        self.buffer = bytearray()
        self.subscribers: set[WebSocket] = set()
        self.pump_task: asyncio.Task | None = None
        self.type_task: asyncio.Task | None = None
        self.last_output = time.time()
        self.closed = False

    def read_chunk(self) -> bytes:
        if isinstance(self.con, conpty.ConPty):
            return self.con.read(batch_bytes=conpty.PTY_READ_BATCH_BYTES)
        return self.con.read()

    def foreground(self, children: dict[int, list[int]] | None = None) -> str:
        return self.con.foreground(children)

    def resize(self, cols: int, rows: int) -> None:
        self.con.resize(*_size(cols, rows))

    def write(self, data: bytes) -> termlib.InputWrite:
        return "failed" if self.closed else self.con.write(data)

    def alive(self) -> bool:
        return self.con.alive()

    def close(self) -> None:
        """Once only: the shell and its whole tree end, a blocked read wakes;
        the pseudo console goes when nothing reads it (release)."""
        if self.closed:
            return
        self.closed = True
        self.con.kill()
        if self.pump_task is None or self.pump_task.done():
            self.release()

    def release(self) -> None:
        self.con.release()
