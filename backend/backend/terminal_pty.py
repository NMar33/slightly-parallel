"""The plain terminal session implementations shared by the hub and its HTTP routes."""

from __future__ import annotations

import asyncio
import os
import signal
import struct
import threading
import time
from typing import Any, Callable

from fastapi import WebSocket

from . import conpty, termlib

if os.name != "nt":
    import fcntl
    import pty
    import termios


#: The pty's size limits: a Unix winsize and a Windows COORD are 16-bit.
_MAX_ROWS, _MAX_COLS = 500, 1000


def _size(cols: int, rows: int) -> tuple[int, int]:
    return min(max(cols, 1), _MAX_COLS), min(max(rows, 1), _MAX_ROWS)


class PtySession:
    """One pty the server holds: a shell (plain) or a tmux client (tmux)."""

    confirmed_folder: termlib.ConfirmedFolder | None = None
    display_starting_until: float = 0.0

    def __init__(self, session_id: str, argv: list[str], cwd: str, cols: int, rows: int, env: dict[str, str], *,
                 strict_cwd: bool = False):
        self.session_id = session_id
        # Built before the fork: the child of a threaded server only chdirs
        # and execs, it does not touch os.environ.
        full_env = {**os.environ, **env}
        fd_limit = os.sysconf("SC_OPEN_MAX")
        pid, fd = pty.fork()
        if pid == 0:  # child
            try:
                os.chdir(cwd)
            except OSError:
                if strict_cwd:
                    os._exit(126)
            try:
                # Only stdin, stdout and stderr belong to the terminal. In
                # particular, watchdog's native inotify fd is inheritable.
                os.closerange(3, fd_limit)
                os.execvpe(argv[0], argv, full_env)
            finally:
                # The exec failed (no such shell, no tmux): this child is a copy
                # of the server and must end here, whatever happened.
                os._exit(127)
        self.pid = pid
        self._child_status: int | None = None
        self.release_client: Callable[[], None] | None = None
        self.fd = fd
        self._fd_lock = threading.Lock()
        self.resize(cols, rows)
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

    def _child_alive_locked(self) -> bool:
        if self._child_status is not None:
            return False
        try:
            pid, status = os.waitpid(self.pid, os.WNOHANG)
        except ChildProcessError:
            self._child_status = -1  # no child remains to report its status
            return False
        if not pid:
            return True
        self._child_status = status
        return False

    def alive(self) -> bool:
        with self._fd_lock:
            return not self.closed and self._child_alive_locked()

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
            needs_reap = self._child_alive_locked()
            if needs_reap:
                try:
                    os.kill(self.pid, signal.SIGKILL)
                except OSError:
                    pass
        if self.release_client is not None:
            self.release_client()

        if needs_reap:
            def reap() -> None:
                try:
                    os.waitpid(self.pid, 0)
                except ChildProcessError:
                    pass
            threading.Thread(target=reap, daemon=True).start()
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
