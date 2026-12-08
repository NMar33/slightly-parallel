"""Out of inotify watches or instances: the watcher falls back to polling."""

from __future__ import annotations

import ctypes
import errno
import logging
import os
import sys
import threading
import time

import pytest
from watchdog.observers import Observer as RealObserver
from watchdog.observers.polling import PollingObserver

import backend.watcher as watcher_mod
from backend.watcher import Watcher


def _wait(cond, timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return cond()


def _failing_observer(where: str, code: int):
    class Failing(RealObserver):  # type: ignore[misc, valid-type]
        def schedule(self, *a, **k):
            if where == "schedule":
                raise OSError(code, "inotify limit (test)")
            return super().schedule(*a, **k)

        def start(self):
            if where == "start":
                raise OSError(code, "inotify limit (test)")
            return super().start()

    return Failing


@pytest.mark.parametrize("where", ["schedule", "start"])
@pytest.mark.parametrize("code", [errno.ENOSPC, errno.EMFILE])
def test_inotify_limit_falls_back_to_polling(tmp_path, monkeypatch, caplog, where, code):
    monkeypatch.setattr(watcher_mod, "Observer", _failing_observer(where, code))
    monkeypatch.setattr(watcher_mod, "POLLING_TIMEOUT_S", 0.1, raising=False)
    fired = threading.Event()
    w = Watcher(tmp_path, on_change=fired.set, delay_ms=50)
    with caplog.at_level(logging.WARNING, logger="sp.watcher"):
        w.start()  # the server's call: must not raise
    try:
        assert isinstance(w._observer, PollingObserver)
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        text = warnings[0].getMessage()
        assert "fs.inotify.max_user_watches" in text and "fs.inotify.max_user_instances" in text
        time.sleep(0.3)  # the poller's first snapshot
        (tmp_path / "chat.txt").write_text("one\n", encoding="utf-8")
        assert _wait(fired.is_set)
    finally:
        w.stop()


def test_server_start_survives_enospc(tmp_path, monkeypatch):
    from backend import server

    monkeypatch.setattr(watcher_mod, "Observer", _failing_observer("schedule", errno.ENOSPC))

    class Store:
        def rebuild(self):
            pass

    watchers = server._start_watchers(tmp_path, Store())  # type: ignore[arg-type]
    for w in watchers:
        w.stop()


def test_other_errno_still_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(watcher_mod, "Observer", _failing_observer("schedule", errno.EACCES))
    w = Watcher(tmp_path, on_change=lambda: None)
    with pytest.raises(OSError) as exc:
        w.start()
    assert exc.value.errno == errno.EACCES
    w.stop()


def test_normal_path_uses_inotify_observer(tmp_path):
    w = Watcher(tmp_path, on_change=lambda: None)
    w.start()
    try:
        assert w._observer is not None
        assert not isinstance(w._observer, PollingObserver)
        assert isinstance(w._observer, RealObserver)
        fired = threading.Event()
        w._handler._on_change = fired.set
        (tmp_path / "written.txt").write_text("x\n", encoding="utf-8")
        assert _wait(fired.is_set)
    finally:
        w.stop()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="inotify is Linux only")
def test_copied_watchdog_code_still_matches():
    """watcher.py copies InotifyBuffer.__init__ and InotifyEmitter.on_thread_start from
    watchdog 6.0.0 to close a failed start; an upgrade that changes them must be looked at."""
    import inspect

    import watchdog.version
    from watchdog.observers.inotify import InotifyEmitter, InotifyObserver
    from watchdog.observers.inotify_buffer import InotifyBuffer

    assert watchdog.version.VERSION_INFO == (6, 0, 0)
    assert "self._inotify = Inotify(path, recursive=recursive, event_mask=event_mask)" in inspect.getsource(
        InotifyBuffer.__init__)
    assert "self._inotify = InotifyBuffer(path, recursive=self.watch.is_recursive, event_mask=event_mask)" in (
        inspect.getsource(InotifyEmitter.on_thread_start))
    assert RealObserver is InotifyObserver
    assert isinstance(watcher_mod._new_observer(), InotifyObserver)


# --- The real allocation path: watchdog opens its inotify fd and wake-up pipe,
# then a watch fails. Nothing may stay open after the fallback.

linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="inotify is Linux only")


def _fd_count() -> int:
    return len(os.listdir("/proc/self/fd"))


@linux_only
def test_terminal_child_releases_server_inotify_watches(tmp_path):
    from backend.terminal_pty import PtySession

    watcher = Watcher(tmp_path, on_change=lambda: None)
    watcher.start()
    try:
        assert not isinstance(watcher._observer, PollingObserver)
        # Observe the executed program's own descriptors. An inherited
        # inotify instance keeps the watches alive after the server exits.
        check = ("import sys; from pathlib import Path; "
                 "inherited = any('inotify wd:' in f.read_text() for f in "
                 "Path('/proc/self/fdinfo').iterdir() if f.exists()); "
                 "sys.exit(42 if inherited else 0)")
        session = PtySession("watch-check", [sys.executable, "-c", check], str(tmp_path), 80, 24, {})
        try:
            _, status = os.waitpid(session.pid, 0)
            assert os.waitstatus_to_exitcode(status) == 0
        finally:
            session.release()
    finally:
        watcher.stop()


def _fail_add_watch(monkeypatch, fail_on, code: int = errno.ENOSPC) -> None:
    """inotify_add_watch fails for the path ``fail_on`` picks; every other call is the real one."""
    from watchdog.observers import inotify_c

    real = inotify_c.inotify_add_watch

    def add_watch(fd, path, mask):
        if fail_on(path):
            ctypes.set_errno(code)
            return -1
        return real(fd, path, mask)

    monkeypatch.setattr(inotify_c, "inotify_add_watch", add_watch)


def _cycles(tmp_path, n: int) -> None:
    for _ in range(n):
        w = Watcher(tmp_path, on_change=lambda: None, delay_ms=50)
        w.start()
        assert isinstance(w._observer, PollingObserver)
        w.stop()


def _assert_no_leak(tmp_path) -> None:
    _cycles(tmp_path, 1)  # warm-up: lazy imports, logging handlers
    before = _fd_count()
    _cycles(tmp_path, 3)
    assert _fd_count() == before, f"fds before {before}, after 3 fallback cycles {_fd_count()}"


@linux_only
@pytest.mark.parametrize("target", ["root", "child"])
def test_enospc_on_a_real_watch_leaves_no_fd(tmp_path, monkeypatch, target):
    monkeypatch.setattr(watcher_mod, "POLLING_TIMEOUT_S", 0.1, raising=False)
    (tmp_path / "chats" / "deep").mkdir(parents=True)
    root = os.fsencode(str(tmp_path))
    _fail_add_watch(monkeypatch, (lambda p: p == root) if target == "root" else (lambda p: p != root))
    _assert_no_leak(tmp_path)


@linux_only
def test_emfile_after_the_fd_is_allocated_leaves_no_fd(tmp_path, monkeypatch):
    """The inotify fd exists, the wake-up pipe cannot be made: out of descriptors."""
    from watchdog.observers import inotify_c

    monkeypatch.setattr(watcher_mod, "POLLING_TIMEOUT_S", 0.1, raising=False)
    real_init = inotify_c.inotify_init
    state = {"armed": False}

    def init():
        state["armed"] = True  # the next pipe is the Inotify's own
        return real_init()

    real_pipe = os.pipe

    def pipe():
        if state["armed"]:
            state["armed"] = False
            raise OSError(errno.EMFILE, "Too many open files")
        return real_pipe()

    monkeypatch.setattr(inotify_c, "inotify_init", init)
    monkeypatch.setattr(inotify_c.os, "pipe", pipe)
    _assert_no_leak(tmp_path)


@linux_only
def test_emfile_from_inotify_init_falls_back(tmp_path, monkeypatch):
    from watchdog.observers import inotify_c

    monkeypatch.setattr(watcher_mod, "POLLING_TIMEOUT_S", 0.1, raising=False)

    def init():
        ctypes.set_errno(errno.EMFILE)
        return -1

    monkeypatch.setattr(inotify_c, "inotify_init", init)
    _assert_no_leak(tmp_path)


@linux_only
def test_other_errno_on_a_real_watch_raises_and_leaves_no_fd(tmp_path, monkeypatch):
    (tmp_path / "sub").mkdir()
    root = os.fsencode(str(tmp_path))
    _fail_add_watch(monkeypatch, lambda p: p != root, code=errno.EINVAL)
    before = _fd_count()
    for _ in range(3):
        w = Watcher(tmp_path, on_change=lambda: None)
        with pytest.raises(OSError) as exc:
            w.start()
        assert exc.value.errno == errno.EINVAL
        w.stop()
    assert _fd_count() == before


# --- A thread that cannot be launched, after the inotify fd and pipe exist:
# the buffer's reader, the emitter, or the observer's dispatcher. The error
# propagates; no fd, pipe or thread stays.

def _fail_thread_launch(monkeypatch, kind: str) -> None:
    from watchdog.observers.inotify import InotifyEmitter, InotifyObserver
    from watchdog.observers.inotify_buffer import InotifyBuffer

    cls = {"buffer": InotifyBuffer, "emitter": InotifyEmitter, "dispatcher": InotifyObserver}[kind]
    name = "_start_joinable_thread" if hasattr(threading, "_start_joinable_thread") else "_start_new_thread"
    real = getattr(threading, name)

    def launch(func, *a, **k):
        if isinstance(getattr(func, "__self__", None), cls):
            raise RuntimeError("can't start new thread")
        return real(func, *a, **k)

    monkeypatch.setattr(threading, name, launch)


@linux_only
@pytest.mark.parametrize("kind", ["buffer", "emitter", "dispatcher"])
def test_failed_thread_launch_leaves_nothing(tmp_path, monkeypatch, kind):
    (tmp_path / "chats" / "deep").mkdir(parents=True)
    _fail_thread_launch(monkeypatch, kind)
    fds, threads = _fd_count(), set(threading.enumerate())
    for _ in range(3):
        w = Watcher(tmp_path, on_change=lambda: None)
        with pytest.raises(RuntimeError, match="can't start new thread"):
            w.start()
        w.stop()
    assert _wait(lambda: set(threading.enumerate()) <= threads), set(threading.enumerate()) - threads
    assert _fd_count() == fds, f"fds before {fds}, after 3 failed starts {_fd_count()}"
