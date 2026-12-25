"""Out of inotify watches or instances: the watcher falls back to polling.

What the checks here do not see:
- With no free descriptor at all, the snapshot of open descriptors itself
  fails, and names the EMFILE.
- With one or two free descriptors the probe of the kernel (one descriptor)
  passes, the watcher (its instance, a pipe, a folder listing) does not start
  natively, and the message blames the watcher.
- A leaked descriptor that takes the number of one closed meanwhile is not
  seen when both are eventfds (the kernel gives the id out again), when both
  are inotify instances with no watch (left so by an EMFILE at the pipe, an
  ENOSPC at the root watch, or a close that removed the watch and forgot the
  descriptor), or when both watch the same folder.
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import gc
import importlib.util
import inspect
import itertools
import logging
import os
import shutil
import socket
import stat
import sys
import threading
import time
from typing import Any

import pytest
from watchdog.observers import Observer as RealObserver
from watchdog.observers.polling import PollingObserver

import backend.watcher as watcher_mod
from backend.watcher import Watcher

ON_LINUX = sys.platform.startswith("linux")
linux_only = pytest.mark.skipif(not ON_LINUX, reason="inotify is Linux only")


def _wait(cond, timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return cond()


def _in_time(call, timeout: float = 20.0):
    """What ``call`` gives. A start or a stop that waits for itself while it
    closes fails the test here; it would hang the run for good."""
    done: list = []
    failed: list[BaseException] = []

    def run() -> None:
        try:
            done.append(call())
        except BaseException as exc:  # noqa: BLE001 - raised again in the test's own thread
            failed.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(timeout)
    if failed:
        raise failed[0]
    assert done, f"not finished after {timeout:.0f} s: a deadlock"
    return done[0]


@contextlib.contextmanager
def _watcher(path, make=Watcher, **options):
    """A watcher the test starts itself; stopped however the test ends."""
    w = make(path, **{"on_change": lambda: None, **options})
    try:
        yield w
    finally:
        _in_time(w.stop)


def _threads_of(w) -> dict[str, Any]:
    """The three threads of a watcher that uses inotify."""
    observer: Any = w._observer
    (emitter,) = observer.emitters
    return {"observer": observer, "emitter": emitter, "buffer": emitter._inotify}


def _alive(threads: dict[str, Any]) -> list[str]:
    return [name for name, thread in threads.items() if thread.is_alive()]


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
    with _watcher(tmp_path, on_change=fired.set, delay_ms=50) as w:
        with caplog.at_level(logging.WARNING, logger="sp.watcher"):
            _in_time(w.start)  # the server's call: must not raise
        assert isinstance(w._observer, PollingObserver)
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        text = warnings[0].getMessage()
        assert "fs.inotify.max_user_watches" in text and "fs.inotify.max_user_instances" in text
        # The error that came, and the command for that limit and not the other.
        limit = "max_user_watches" if code == errno.ENOSPC else "max_user_instances"
        assert f"({errno.errorcode[code]}, " in text and f"sysctl fs.inotify.{limit}=" in text
        time.sleep(0.3)  # the poller's first snapshot
        (tmp_path / "chat.txt").write_text("one\n", encoding="utf-8")
        assert _wait(fired.is_set)


def test_server_start_survives_enospc(tmp_path, monkeypatch):
    from backend import server

    monkeypatch.setattr(watcher_mod, "Observer", _failing_observer("schedule", errno.ENOSPC))

    class Store:
        def rebuild(self):
            pass

    watchers = server._start_watchers(tmp_path, Store())  # type: ignore[arg-type]
    try:
        assert [type(w._observer) for w in watchers] == [PollingObserver]
    finally:
        for w in watchers:
            _in_time(w.stop)


def test_other_errno_still_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(watcher_mod, "Observer", _failing_observer("schedule", errno.EACCES))
    with _watcher(tmp_path) as w, pytest.raises(OSError) as exc:
        _in_time(w.start)
    assert exc.value.errno == errno.EACCES


def _fd_identity(fd: int) -> tuple[tuple, str] | None:
    """What tells one open descriptor from another, and what it points at for a
    message; None for a closed number. An open one the kernel does not
    describe (no descriptor left to read its fdinfo with, a /proc without
    fdinfo) is an error of its own: taken for closed, a leak would go unseen.

    The terminal's child runs this too, from its source: only its own imports.
    The path is no part of it: an open file can be renamed or deleted. All
    anonymous inodes (inotify, eventfd) share one inode number, so for them it
    takes the kernel's id of an eventfd, or an inotify instance's first watch
    (the module's docstring says when these repeat)."""
    import os
    import stat

    try:
        st, target = os.fstat(fd), os.readlink(f"/proc/self/fd/{fd}")
    except OSError:
        return None
    if not target.startswith("anon_inode:"):
        return (fd, st.st_dev, st.st_ino, stat.S_IFMT(st.st_mode), ""), target
    try:
        with open(f"/proc/self/fdinfo/{fd}") as info:
            lines = info.read().splitlines()
    except OSError as exc:
        try:
            now, target_now = os.fstat(fd), os.readlink(f"/proc/self/fd/{fd}")
        except OSError:  # closed since the lines above
            return None
        if (now.st_dev, now.st_ino, target_now) != (st.st_dev, st.st_ino, target):
            # Closed too, and its number is another file's by now. Another
            # eventfd or inotify instance there looks the same and is not told
            # apart: the error below is then about that one.
            return None
        raise RuntimeError(f"descriptor {fd} ({target}) is open, but its fdinfo cannot be read: {exc}") from exc
    ids = [line for line in lines if line.startswith("eventfd-id:")]
    watches = [line.split(" mask:")[0] for line in lines if line.startswith("inotify wd:")]
    first = min(watches, key=lambda line: int(line.split()[1][3:], 16), default="")
    return (fd, st.st_dev, st.st_ino, target, ids[0] if ids else first), target


def _open_fds() -> dict[tuple, str]:
    """Every open descriptor: its identity, and what it points at.

    Identities, not a count: an object left behind by an earlier test (a
    sqlite connection is three files) is closed whenever the garbage
    collector runs, and a count then falls for a reason that is not the
    watcher's, or hides a leak of the same size. Sockets are left out: the
    watcher opens none, and the test runner's own thread may at any moment."""
    if not ON_LINUX:
        return {}
    try:
        names = os.listdir("/proc/self/fd")
    except OSError as exc:  # no leak can be seen then: not green over an empty list
        pytest.fail(f"/proc/self/fd cannot be read on Linux: {exc}")
    found = {}
    for name in names:
        known = _fd_identity(int(name))
        if known is None:  # the listing's own descriptor, or another thread's, closed by now
            continue
        key, target = known
        if key[3] != stat.S_IFSOCK and not target.startswith("socket:"):
            found[key] = target
    return found


def _fds_at_start() -> dict[tuple, str]:
    """The snapshot a test compares with, earlier tests' garbage closed first."""
    gc.collect()
    return _open_fds()


def _opened_since(before: dict[tuple, str]) -> list[str]:
    return [f"{key[0]} -> {target}" for key, target in sorted(_open_fds().items(), key=lambda item: item[0][0])
            if key not in before]


def _open_error() -> str:
    """The error an ordinary open gives now, or ""."""
    try:
        os.close(os.open(os.devnull, os.O_RDONLY))
    except OSError as exc:
        return errno.errorcode.get(exc.errno or 0, str(exc))
    return ""


def _inotify_refusal(paths, before: dict[tuple, str]) -> str:
    """What the real kernel answers now to one instance with a watch on each
    of ``paths``: "" when it gives them, else the call, its error and what
    this process holds. Who holds the rest is not known here."""
    if not ON_LINUX:
        return ""
    from watchdog.observers import inotify_c

    fd = inotify_c.inotify_init()
    call, code = "inotify_init", ctypes.get_errno() if fd == -1 else 0
    if fd != -1:
        try:
            for i, path in enumerate(paths, 1):
                if inotify_c.inotify_add_watch(fd, os.fsencode(str(path)), inotify_c.WATCHDOG_ALL_EVENTS) == -1:
                    call, code = f"inotify_add_watch, watch {i} of {len(paths)},", ctypes.get_errno()
                    break
        finally:
            os.close(fd)
    if not code:
        return ""
    said = f"{call} gave {errno.errorcode.get(code, code)}"
    if code == errno.EMFILE and (error := _open_error()):
        return (f"no descriptor can be opened here, so this is not inotify's limit: {said}, "
                f"and an ordinary open gave {error} too")
    limit = {errno.EMFILE: "max_user_instances", errno.ENOSPC: "max_user_watches"}.get(code)
    held, at_start = (list(fds.values()).count("anon_inode:inotify") for fds in (_open_fds(), before))
    reached = f"the user's inotify limit is reached: {limit}. " if limit else ""
    return (f"{reached}{said}; this process holds {held} inotify descriptors now, {at_start} at the start of "
            "the test. This test needs inotify from the real kernel")


def _assert_native(w: Watcher, paths, before: dict[tuple, str]) -> None:
    """The watcher did not fall back to polling. If it did: first what this
    test left open itself, which can use up a limit, then the kernel's answer."""
    if not isinstance(w._observer, PollingObserver):
        return
    _in_time(w.stop)  # a poller at work holds the folder it lists open: no leak
    if not ON_LINUX:
        pytest.fail(f"the watcher polls on {sys.platform}, not the system's native observer")
    if left := _opened_since(before):
        pytest.fail(f"the watcher polls, and this test has left open: {left}")
    pytest.fail(_inotify_refusal(paths, before)
                or f"the watcher polls, but the kernel gives an inotify instance and {len(paths)} watches now")


def test_normal_path_uses_inotify_observer(tmp_path):
    """The system's native observer. On Linux this needs a free inotify
    instance and watch from the real kernel, and fails with the kernel's
    answer when it gets none."""
    before = _fds_at_start()
    if refusal := _inotify_refusal([tmp_path], before):
        pytest.fail(refusal)
    fired = threading.Event()
    with _watcher(tmp_path, on_change=fired.set) as w:
        _in_time(w.start)
        assert w._observer is not None
        _assert_native(w, [tmp_path], before)
        assert isinstance(w._observer, RealObserver)
        (tmp_path / "written.txt").write_text("x\n", encoding="utf-8")
        assert _wait(fired.is_set)
    left = _opened_since(before)
    assert not left, f"left open after the watcher stopped: {left}"


@linux_only
def test_copied_watchdog_code_still_matches():
    """watcher.py copies InotifyBuffer.__init__ and InotifyEmitter.on_thread_start from
    watchdog 6.0.0 to close a failed start; an upgrade that changes them must be looked at."""
    from watchdog.observers.inotify import InotifyEmitter, InotifyObserver
    from watchdog.observers.inotify_buffer import InotifyBuffer
    from watchdog.observers.inotify_c import Inotify

    assert not watcher_mod._WATCHDOG_DIFFERS, (
        f"watchdog is not as watcher.py was checked with: {'; '.join(watcher_mod._WATCHDOG_DIFFERS)}")
    # The three numbers _close_inotify_fds takes out, and the one place that closes them.
    closing = inspect.getsource(Inotify._close_resources)
    assert [closing.count(f"os.close(self.{name})") for name in ("_inotify_fd", "_kill_r", "_kill_w")] == [1, 1, 1]
    assert closing.count("os.close(") == inspect.getsource(Inotify).count("os.close(") == 3
    assert "self._inotify = Inotify(path, recursive=recursive, event_mask=event_mask)" in inspect.getsource(
        InotifyBuffer.__init__)
    assert "self._inotify = InotifyBuffer(path, recursive=self.watch.is_recursive, event_mask=event_mask)" in (
        inspect.getsource(InotifyEmitter.on_thread_start))
    assert RealObserver is InotifyObserver
    assert isinstance(watcher_mod._new_observer(), InotifyObserver)


def _watcher_module_again() -> Any:
    """watcher.py run once more, beside the one in use: its check of watchdog is at the import."""
    assert watcher_mod.__file__ is not None
    spec = importlib.util.spec_from_file_location("backend.watcher_again", watcher_mod.__file__)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@linux_only
@pytest.mark.parametrize("watchdog_is, says", [
    ("as checked", None),
    ("another version", "version 6.0.1, checked with 6.0.0"),
    ("without a method", "Inotify._close_resources"),
    ("without a field", "Inotify._kill_w"),
    ("without a module", "inotify_buffer")])
def test_the_closing_classes_run_only_on_the_checked_watchdog(tmp_path, monkeypatch, caplog, watchdog_is, says):
    """Otherwise watchdog's own observer runs, and still starts, reports a
    change and stops. Needs a free instance and a watch."""
    import watchdog.version
    from watchdog.observers.inotify import InotifyEmitter, InotifyObserver
    from watchdog.observers.inotify_buffer import InotifyBuffer
    from watchdog.observers.inotify_c import Inotify

    def init_without_fields(self, path, *, recursive=False, event_mask=None):
        self._lock = self._closed = self._is_reading = self._inotify_fd = self._kill_r = None

    with monkeypatch.context() as patch, caplog.at_level(logging.WARNING, logger="sp.watcher"):
        if watchdog_is == "another version":
            patch.setattr(watchdog.version, "VERSION_INFO", (6, 0, 1))
        elif watchdog_is == "without a method":
            patch.delattr(Inotify, "_close_resources")
        elif watchdog_is == "without a field":
            patch.setattr(Inotify, "__init__", init_without_fields)
        elif watchdog_is == "without a module":
            patch.setitem(sys.modules, "watchdog.observers.inotify_buffer", None)
        module = _watcher_module_again()
    if says is None:
        assert module._WATCHDOG_DIFFERS == [] and not caplog.records
    else:
        (difference,) = module._WATCHDOG_DIFFERS
        assert says in difference
        assert difference in caplog.text
    if refusal := _inotify_refusal([tmp_path], {}):
        pytest.fail(refusal)
    fired = threading.Event()
    with _watcher(tmp_path, make=module.Watcher, on_change=fired.set, delay_ms=50) as w:
        _in_time(w.start)
        threads = _threads_of(w)
        plain = [type(thread) for thread in threads.values()] == [InotifyObserver, InotifyEmitter, InotifyBuffer]
        assert plain is (says is not None), threads
        assert isinstance(threads["buffer"], InotifyBuffer)
        (tmp_path / "written.txt").write_text("x\n", encoding="utf-8")
        assert _wait(fired.is_set)
        _in_time(w.stop)
        assert _alive(threads) == []


# --- The allocation path: watchdog opens its inotify fd and wake-up pipe,
# then a watch fails. Nothing may stay open after the fallback. The faults are
# injected and the instance is stood in (own_inotify);
# test_a_real_inotify_instance_is_released asks the kernel itself.

@pytest.fixture()
def own_inotify(monkeypatch):
    """The watcher gets inotify whatever the machine has left.

    The kernel's limits on instances and watches are one number each for all
    of the user's programs. When those have used one up, the watcher rightly
    polls, and the fault a test injects further on is never reached. An
    eventfd stands in for the inotify instance: a real descriptor, inherited
    by children as watchdog's is, that never has an event. The wake-up pipe,
    the threads and the closing stay watchdog's own."""
    from watchdog.observers import inotify_c

    watches = itertools.count(1)
    monkeypatch.setattr(inotify_c, "inotify_init", lambda: os.eventfd(0, 0))
    monkeypatch.setattr(inotify_c, "inotify_add_watch", lambda fd, path, mask: next(watches))
    monkeypatch.setattr(inotify_c, "inotify_rm_watch", lambda fd, wd: 0)


class _Ledger:
    """What watchdog opened for its Inotify, and every close of it. A second
    close of a number can hit a file opened meanwhile, so it is a fault too."""

    def __init__(self) -> None:
        self.opened, self.held = 0, set()
        self.closed_again, self.reused_unclosed = [], []

    def took(self, *fds: int) -> None:
        self.opened += len(fds)
        for fd in fds:
            if fd in self.held:  # closed by someone else, and never by its owner
                self.reused_unclosed.append(fd)
            self.held.add(fd)

    def assert_each_closed_once(self, expected: int) -> None:
        """``expected``: how many watchdog opened so far, three for each start
        that got as far as the pipe."""
        assert self.opened == expected, "not every start came to open what it should: nothing to close there"
        assert not self.reused_unclosed, f"given out again, their first owner never closed them: {self.reused_unclosed}"
        assert not self.held, f"never closed: {sorted(self.held)}"
        assert not self.closed_again, f"closed again after they were closed: {self.closed_again}"


@pytest.fixture()
def ledger(monkeypatch):
    """Named after ``own_inotify`` in a test that uses both: it wraps that one.
    Only opens and closes made by watchdog's Inotify or by watcher.py are looked at:
    another thread may close its own file under a number given out again."""
    from watchdog.observers import inotify_c

    book = _Ledger()
    real_init, real_pipe, real_close = inotify_c.inotify_init, os.pipe, os.close

    def caller() -> str:
        return sys._getframe(2).f_globals.get("__name__", "")

    def init():
        fd = real_init()
        if fd != -1 and caller() == inotify_c.__name__:
            book.took(fd)
        return fd

    def pipe():
        ends = real_pipe()
        if caller() == inotify_c.__name__:
            book.took(*ends)
        return ends

    def close(fd):
        if caller() in (inotify_c.__name__, watcher_mod.__name__):
            if fd in book.held:
                book.held.remove(fd)  # before the close: after it the number may be given out again
            else:
                book.closed_again.append(fd)
        real_close(fd)

    monkeypatch.setattr(inotify_c, "inotify_init", init)
    monkeypatch.setattr(os, "pipe", pipe)
    monkeypatch.setattr(os, "close", close)
    return book


@linux_only
def test_terminal_child_releases_server_inotify_watches(tmp_path, own_inotify):
    from backend.terminal_pty import PtySession

    before = _fds_at_start()
    with _watcher(tmp_path) as watcher:
        _in_time(watcher.start)
        assert not isinstance(watcher._observer, PollingObserver)
        # The executed program looks at the numbers the watcher opened here,
        # for the same descriptors. An inherited inotify instance keeps the
        # watches alive after the server exits. -I -S: nothing but this code
        # opens anything there.
        ours = {key: target for key, target in _open_fds().items() if key not in before}
        assert any("eventfd" in target for target in ours.values()), ours
        check = (f"{inspect.getsource(_fd_identity)}\nimport sys\nours = {list(ours)!r}\n"
                 "sys.exit(42 if any((_fd_identity(key[0]) or [None])[0] == key for key in ours) else 0)")
        session = PtySession("watch-check", [sys.executable, "-I", "-S", "-c", check], str(tmp_path), 80, 24, {})
        try:
            # The session's own Popen reaps its child; a bare waitpid would take the status from it.
            assert session._process.wait(timeout=30) == 0
        finally:
            session.close()


def _fail_add_watch(monkeypatch, fail_on, code: int = errno.ENOSPC) -> None:
    """inotify_add_watch fails for the path ``fail_on`` picks; every other call goes
    where it went before: to the kernel, or to ``own_inotify`` in a test that uses it."""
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
        with _watcher(tmp_path, delay_ms=50) as w:
            _in_time(w.start)
            assert isinstance(w._observer, PollingObserver)


def _assert_no_leak(tmp_path) -> None:
    _cycles(tmp_path, 1)  # warm-up: lazy imports, logging handlers
    before = _fds_at_start()
    _cycles(tmp_path, 3)
    left = _opened_since(before)
    assert not left, f"left open after 3 fallback cycles: {left}"


@linux_only
@pytest.mark.parametrize("target", ["root", "child"])
def test_enospc_on_a_real_watch_leaves_no_fd(tmp_path, monkeypatch, own_inotify, ledger, target):
    """One watch fails with ENOSPC, on the root or a folder below it. Real:
    watchdog's start, its pipe and threads, the fallback. Stood in
    (``own_inotify``): the inotify instance and its watches."""
    monkeypatch.setattr(watcher_mod, "POLLING_TIMEOUT_S", 0.1, raising=False)
    (tmp_path / "chats" / "deep").mkdir(parents=True)
    root = os.fsencode(str(tmp_path))
    _fail_add_watch(monkeypatch, (lambda p: p == root) if target == "root" else (lambda p: p != root))
    _assert_no_leak(tmp_path)
    ledger.assert_each_closed_once(3 * 4)  # one warm-up and three cycles


@linux_only
def test_emfile_after_the_fd_is_allocated_leaves_no_fd(tmp_path, request, monkeypatch, own_inotify):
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
    ledger = request.getfixturevalue("ledger")  # around the two above, so watchdog itself calls it
    _assert_no_leak(tmp_path)
    ledger.assert_each_closed_once(4)  # the instance only: each pipe was refused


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
def test_other_errno_on_a_real_watch_raises_and_leaves_no_fd(tmp_path, monkeypatch, own_inotify, ledger):
    """The watch below the root fails with EINVAL. The inotify instance and its
    watches are stood in (``own_inotify``); the pipe and the closing are real."""
    (tmp_path / "sub").mkdir()
    root = os.fsencode(str(tmp_path))
    _fail_add_watch(monkeypatch, lambda p: p != root, code=errno.EINVAL)
    before = _fds_at_start()
    for _ in range(3):
        with _watcher(tmp_path) as w, pytest.raises(OSError) as exc:
            _in_time(w.start)
        assert exc.value.errno == errno.EINVAL
    left = _opened_since(before)
    assert not left, f"left open after 3 failed starts: {left}"
    ledger.assert_each_closed_once(3 * 3)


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
def test_failed_thread_launch_leaves_nothing(tmp_path, monkeypatch, own_inotify, ledger, kind):
    (tmp_path / "chats" / "deep").mkdir(parents=True)
    _fail_thread_launch(monkeypatch, kind)
    fds, threads = _fds_at_start(), set(threading.enumerate())
    for _ in range(3):
        with _watcher(tmp_path) as w, pytest.raises(RuntimeError, match="can't start new thread"):
            _in_time(w.start)
    assert _wait(lambda: set(threading.enumerate()) <= threads), set(threading.enumerate()) - threads
    left = _opened_since(fds)
    assert not left, f"left open after 3 failed starts: {left}"
    ledger.assert_each_closed_once(3 * 3)


@linux_only
@pytest.mark.parametrize("end", ["stopped", "failed start"])
def test_a_real_inotify_instance_is_released(tmp_path, monkeypatch, ledger, end):
    """Nothing stood in: a real instance and real watches, given back when the
    watcher stops, and when a later watch fails its start. Needs a free
    instance and two watches; fails with the kernel's answer when it gets none."""
    folders = [tmp_path, tmp_path / "sub"]
    folders[1].mkdir()
    before = _fds_at_start()
    if refusal := _inotify_refusal(folders, before):
        pytest.fail(refusal)
    root = os.fsencode(str(tmp_path))
    if end == "failed start":
        _fail_add_watch(monkeypatch, lambda p: p != root, code=errno.EINVAL)
    for i in range(3):
        fired = threading.Event()
        with _watcher(tmp_path, on_change=fired.set, delay_ms=50) as w:
            try:
                _in_time(w.start)
            except OSError as exc:
                if end == "stopped" or exc.errno != errno.EINVAL:
                    raise
            else:
                # Before any probe: the probe would meet the EINVAL put in above.
                assert end == "stopped", "the watch's EINVAL did not fail the start; the watcher's log says why"
                _assert_native(w, folders, before)
                assert any("inotify" in target for target in _opened_since(before))
                (tmp_path / f"{i}.txt").write_text("x\n", encoding="utf-8")
                assert _wait(fired.is_set), "the watch reported no change"
        left = _opened_since(before)
        assert not left, f"left open after watcher {i + 1} ({end}): {left}"
        ledger.assert_each_closed_once(3 * (i + 1))


# --- A stop at any moment of the reader thread's life. Whoever closes, the
# reader or the one who stops it, each descriptor is closed exactly once.

MOMENTS = ["before its first look", "before its first read", "in a read", "between two reads"]


@pytest.fixture()
def reader_at(monkeypatch):
    """Holds the reader thread at one moment until the stop has reached it.
    ``reader_at(moment)`` is for the next watcher; it gives the event that
    says the reader is there."""
    from watchdog.observers.inotify_buffer import InotifyBuffer
    from watchdog.observers.inotify_c import Inotify

    real_run, real_read = InotifyBuffer.run, Inotify.read_events
    now = {"moment": "", "there": threading.Event(), "reads": 0}

    def held_until(cond) -> None:
        now["there"].set()
        _wait(cond, timeout=10)

    def run(self):
        if now["moment"] == "before its first look":
            held_until(self.stopped_event.is_set)
        real_run(self)

    def read_events(self, **k):
        now["reads"] += 1
        if now["moment"] == "in a read":
            look = self._check_inotify_fd
            # watchdog calls it inside the read, having said that it reads
            self._check_inotify_fd = lambda: (now["there"].set(), look())[1]
        elif now["moment"] == "between two reads" and now["reads"] == 1:
            os.eventfd_write(self._inotify_fd, 1)  # ends this read, with no event in it
        elif now["moment"] in ("before its first read", "between two reads"):
            held_until(lambda: self._closed)
        return real_read(self, **k)

    monkeypatch.setattr(InotifyBuffer, "run", run)
    monkeypatch.setattr(Inotify, "read_events", read_events)

    def at(moment: str) -> threading.Event:
        now.update(moment=moment, there=threading.Event(), reads=0)
        return now["there"]

    return at


def _start_and_stop(path, there: threading.Event | None) -> None:
    """``there``: stop when it is set; None: at once, wherever the reader is."""
    with _watcher(path) as w:
        _in_time(w.start)
        assert not isinstance(w._observer, PollingObserver)
        assert there is None or _wait(there.is_set), "the reader never came to the moment of the stop"


def _assert_closed_once(ledger: _Ledger, before: dict[tuple, str], watchers: int) -> None:
    ledger.assert_each_closed_once(3 * watchers)  # the instance and both ends of the pipe
    left = _opened_since(before)
    assert not left, f"left open after the watcher stopped: {left}"


@linux_only
@pytest.mark.parametrize("moment", MOMENTS)
def test_a_stop_closes_each_descriptor_once(tmp_path, own_inotify, ledger, reader_at, moment):
    before = _fds_at_start()
    _start_and_stop(tmp_path, reader_at(moment))
    _assert_closed_once(ledger, before, 1)


@linux_only
def test_fifty_starts_and_stops_leave_nothing(tmp_path, own_inotify, ledger, reader_at):
    """Every moment in turn, and stops at once with nothing held."""
    before = _fds_at_start()
    moments = [*MOMENTS, ""]
    for n in range(50):
        moment = moments[n % len(moments)]
        there = reader_at(moment)
        _start_and_stop(tmp_path, there if moment else None)
        _assert_closed_once(ledger, before, n + 1)


def _threads_end_late(monkeypatch) -> None:
    from watchdog.observers.api import EventDispatcher, EventEmitter
    from watchdog.observers.inotify_buffer import InotifyBuffer

    for cls in (EventDispatcher, EventEmitter, InotifyBuffer):
        def run(self, real=cls.run):
            real(self)
            time.sleep(0.3)

        monkeypatch.setattr(cls, "run", run)


@linux_only
def test_no_thread_outlives_the_stop(tmp_path, monkeypatch, own_inotify):
    """Each of the three threads takes a moment to end; the stop waits for it."""
    _threads_end_late(monkeypatch)
    with _watcher(tmp_path) as w:
        _in_time(w.start)
        threads = _threads_of(w)
        assert _alive(threads) == ["observer", "emitter", "buffer"]
        _in_time(w.stop)
        assert _alive(threads) == []


@linux_only
@pytest.mark.parametrize("classes, beside, raises", [
    ("closing", "the emitter stops itself", None),
    ("closing", "the emitter's stop raises", RuntimeError),
    ("watchdog's own", "the emitter stops itself", AttributeError),
    ("watchdog's own", "the emitter's stop raises", RuntimeError)])
def test_a_stop_ends_every_thread_whatever_the_emitter_does(
        tmp_path, monkeypatch, own_inotify, classes, beside, raises):
    """A deleted folder makes the emitter stop itself. Here it does so right
    after the other stop's first look at its buffer: watchdog's own class has
    None there at the close. An error goes on to the caller, with no thread left."""
    if classes != "closing":
        monkeypatch.setattr(watcher_mod, "_ClosingInotifyObserver", None)
    with _watcher(tmp_path) as w:
        _in_time(w.start)
        threads = _threads_of(w)
        emitter, cls = threads["emitter"], type(threads["emitter"])
        now, came = {"buffer": threads["buffer"]}, []
        if beside == "the emitter stops itself":
            def look(_self):
                buffer = now["buffer"]
                stops = sys._getframe(1).f_code.co_name == "on_thread_stop"
                if stops and not came and threading.current_thread() is not emitter:
                    came.append(1)
                    buffer.close()
                    now["buffer"] = None
                return buffer

            monkeypatch.setattr(cls, "_inotify", property(look, lambda _self, buffer: now.update(buffer=buffer)),
                                raising=False)
        else:
            real_stop = cls.on_thread_stop

            def on_thread_stop(self):
                came.append(1)
                real_stop(self)
                raise RuntimeError("the emitter's stop (test)")

            monkeypatch.setattr(cls, "on_thread_stop", on_thread_stop)
        with pytest.raises(raises) if raises else contextlib.nullcontext():
            _in_time(w.stop)
        assert came
        assert _alive(threads) == []


@linux_only
def test_an_interrupted_stop_is_finished_by_the_next(tmp_path, monkeypatch, own_inotify, ledger):
    monkeypatch.setattr(watcher_mod, "OBSERVER_JOIN_TIMEOUT_S", 0.5)
    with _watcher(tmp_path) as w:
        _in_time(w.start)
        threads = _threads_of(w)
        cls = type(threads["emitter"])
        real_stop, came = cls.on_thread_stop, []

        def on_thread_stop(self):
            came.append(1)
            if len(came) == 1:
                raise KeyboardInterrupt
            real_stop(self)

        monkeypatch.setattr(cls, "on_thread_stop", on_thread_stop)
        with pytest.raises(KeyboardInterrupt):
            _in_time(w.stop)
        assert _alive(threads) == ["emitter", "buffer"]
        _in_time(w.stop)
        assert _alive(threads) == []
        assert w._observer is None
    ledger.assert_each_closed_once(3)


@linux_only
def test_a_thread_that_outlives_the_stop_is_waited_for_by_the_next(tmp_path, monkeypatch, own_inotify):
    from watchdog.observers.api import EventDispatcher

    monkeypatch.setattr(watcher_mod, "OBSERVER_JOIN_TIMEOUT_S", 0.1)
    real_run, may_end = EventDispatcher.run, threading.Event()

    def run(self):
        real_run(self)
        may_end.wait(20)

    monkeypatch.setattr(EventDispatcher, "run", run)
    with _watcher(tmp_path) as w:
        try:
            _in_time(w.start)
            threads = _threads_of(w)
            _in_time(w.stop)
            assert _alive(threads) == ["observer"]
            assert w._observer is threads["observer"]
            monkeypatch.setattr(watcher_mod, "OBSERVER_JOIN_TIMEOUT_S", 10)
        finally:
            may_end.set()
        _in_time(w.stop)
        assert _alive(threads) == []
        assert w._observer is None


@linux_only
@pytest.mark.parametrize("cut", [1, 2])
def test_an_interrupt_in_the_wait_for_the_reader_leaves_no_reader(tmp_path, monkeypatch, own_inotify, ledger, cut):
    """Inside the buffer's own close. The first wait for the reader is cut, or
    the second too: the close waits again, and after it the watcher's stop."""
    from watchdog.observers.inotify_buffer import InotifyBuffer

    real_run = InotifyBuffer.run

    def run(self):  # the other threads are gone long before
        real_run(self)
        time.sleep(0.5)

    monkeypatch.setattr(InotifyBuffer, "run", run)
    real_close, alive_at_close = watcher_mod._close_inotify_fds, []
    with _watcher(tmp_path) as w:
        _in_time(w.start)
        threads = _threads_of(w)
        buffer = threads["buffer"]
        real_join, joins = buffer.join, []

        def join(timeout=None):
            joins.append(timeout)
            if len(joins) <= cut:
                raise KeyboardInterrupt
            real_join(timeout)

        def close(ino):
            alive_at_close.append(buffer.is_alive())
            real_close(ino)

        buffer.join = join
        monkeypatch.setattr(watcher_mod, "_close_inotify_fds", close)
        with pytest.raises(KeyboardInterrupt):
            _in_time(w.stop)
        assert _alive(threads) == []
    assert alive_at_close == [cut == 2]
    ledger.assert_each_closed_once(3)


@linux_only
def test_an_inotify_that_cannot_be_closed_keeps_no_thread(tmp_path, monkeypatch, own_inotify, ledger):
    """The wake-up byte cannot be written: the emitter's queue is closed all
    the same, and closing the pipe wakes the reader."""
    from watchdog.observers.inotify_c import Inotify

    monkeypatch.setattr(watcher_mod, "OBSERVER_JOIN_TIMEOUT_S", 1)

    def close(_self):
        raise OSError(errno.EIO, "the wake-up (test)")

    monkeypatch.setattr(Inotify, "close", close)
    with _watcher(tmp_path) as w:
        _in_time(w.start)
        threads = _threads_of(w)
        with pytest.raises(OSError, match="the wake-up"):
            _in_time(w.stop)
        assert _alive(threads) == []
    ledger.assert_each_closed_once(3)


@linux_only
def test_an_error_while_a_failed_start_is_undone_does_not_hide_the_limit(tmp_path, monkeypatch, own_inotify):
    """The start's own error decides: out of watches, so the watcher polls."""
    _fail_add_watch(monkeypatch, lambda _path: True)
    real_stop = watcher_mod._stop_observer

    def stop_observer(obs, threads):
        real_stop(obs, threads)
        if not isinstance(obs, PollingObserver):
            raise RuntimeError("the undoing (test)")

    monkeypatch.setattr(watcher_mod, "_stop_observer", stop_observer)
    with _watcher(tmp_path) as w:
        _in_time(w.start)
        assert isinstance(w._observer, PollingObserver)


@linux_only
def test_a_stop_after_the_watched_folder_is_deleted(tmp_path, ledger):
    """Nothing stood in: the kernel reports the folder's end, and the emitter
    stops itself, before the stop or during it. Needs a free instance and two watches."""
    for n, wait in enumerate([True, False] * 5, 1):
        folder = tmp_path / f"watched{n}"
        (folder / "below").mkdir(parents=True)
        if refusal := _inotify_refusal([folder, folder / "below"], {}):
            pytest.fail(refusal)
        with _watcher(folder, delay_ms=10) as w:
            _in_time(w.start)
            assert not isinstance(w._observer, PollingObserver)
            threads = _threads_of(w)
            shutil.rmtree(folder)
            if wait:
                assert _wait(lambda emitter=threads["emitter"]: not emitter.is_alive()), "the emitter did not stop itself"
            _in_time(w.stop)
            assert _alive(threads) == []
        ledger.assert_each_closed_once(3 * n)


@linux_only
def test_two_stops_at_once_both_return_after_the_threads_have_ended(tmp_path, monkeypatch, own_inotify):
    """The first to come is held in the middle of its stop until the second is
    through, or for a second when that one waits for the first, as it should."""
    from backend import termlib

    _threads_end_late(monkeypatch)
    real_links = termlib.watch_links
    came, one_through = [], threading.Event()

    def watch_links(root, alive):
        if alive is None:
            came.append(1)
            if len(came) == 1:
                one_through.wait(1)
        real_links(root, alive)

    monkeypatch.setattr(termlib, "watch_links", watch_links)
    with _watcher(tmp_path) as w:
        _in_time(w.start)
        threads = _threads_of(w)
        barrier = threading.Barrier(2)
        ends: list = []

        def stop():
            barrier.wait(10)
            try:
                w.stop()
                ends.append(_alive(threads))
            except Exception as exc:  # noqa: BLE001 - looked at below
                ends.append(exc)
            one_through.set()

        stops = [threading.Thread(target=stop, daemon=True) for _ in range(2)]
        for thread in stops:
            thread.start()
        for thread in stops:
            thread.join(20)
        assert ends == [[], []]
        assert came == [1]


@linux_only
@pytest.mark.parametrize("reader", ["is in a read", "has not said it started"])
def test_an_interrupt_while_the_reader_starts_ends_it(tmp_path, monkeypatch, own_inotify, ledger, reader_at, reader):
    """Ctrl-C lands in the wait for the reader's start, when its thread is
    launched already. Left alone it would go round and round without a read."""
    from watchdog.observers.inotify_buffer import InotifyBuffer
    from watchdog.utils import BaseThread

    buffers = []
    in_a_read = reader_at("in a read")

    def start(self):
        buffers.append(self)
        started = self._started
        real_wait, real_set = started.wait, started.set
        interrupted = threading.Event()

        def wait(timeout=None):
            if reader == "is in a read":
                real_wait(10)
                in_a_read.wait(10)
                time.sleep(0.1)  # from the look to the kernel's wait
            started.wait = real_wait
            interrupted.set()
            raise KeyboardInterrupt

        def said():
            interrupted.wait(10)
            time.sleep(0.3)
            real_set()

        started.wait = wait
        if reader != "is in a read":
            started.set = said
        BaseThread.start(self)

    monkeypatch.setattr(InotifyBuffer, "start", start, raising=False)
    try:
        with _watcher(tmp_path) as w, pytest.raises(KeyboardInterrupt):
            _in_time(w.start)
        (buffer,) = buffers
        assert in_a_read.is_set() is (reader == "is in a read")
        if reader != "is in a read":
            assert buffer._started.wait(10)
        assert _wait(lambda: not buffer.is_alive()), "the reader still runs"
        ledger.assert_each_closed_once(3)
    finally:
        for buffer in buffers:
            buffer.stopped_event.set()


@linux_only
def test_a_start_and_stop_at_once_gives_a_real_instance_back(tmp_path, ledger, reader_at):
    """Nothing stood in for the kernel. Needs a free instance and a watch."""
    before = _fds_at_start()
    if refusal := _inotify_refusal([tmp_path], before):
        pytest.fail(refusal)
    there = reader_at("before its first look")
    with _watcher(tmp_path) as w:
        _in_time(w.start)
        _assert_native(w, [tmp_path], before)
        assert _wait(there.is_set)
        assert any("inotify" in target for target in _opened_since(before))
    _assert_closed_once(ledger, before, 1)


@linux_only
def test_a_reader_with_events_in_hand_never_uses_a_closed_number(tmp_path, monkeypatch, own_inotify, ledger):
    """The stop lands after a read, before its events are gone through: a new
    folder among them asks for a watch on an instance already closed."""
    from watchdog.observers import inotify_c

    asked = []

    def add_watch(fd, path, mask):
        asked.append(fd)
        if fd == -1:  # the kernel's answer
            ctypes.set_errno(errno.EBADF)
            return -1
        return len(asked)

    created = inotify_c.InotifyConstants.IN_CREATE | inotify_c.InotifyConstants.IN_ISDIR
    monkeypatch.setattr(inotify_c, "inotify_add_watch", add_watch)
    monkeypatch.setattr(inotify_c.Inotify, "_parse_event_buffer",
                        staticmethod(lambda _buffer: [(1, created, 0, b"new")]))
    ino = watcher_mod._ClosingInotify(os.fsencode(str(tmp_path)), recursive=True)
    number = ino.fd
    lock = ino._lock

    class StopAfterTheRead:
        stopped = False

        def __enter__(self):
            lock.acquire()

        def __exit__(self, *_exc):
            lock.release()
            if not ino._is_reading and not self.stopped:
                self.stopped = True
                ino.close()

    try:
        os.eventfd_write(number, 1)
        ino._lock = StopAfterTheRead()  # type: ignore[assignment]
        events = _in_time(ino.read_events)
        ledger.assert_each_closed_once(3)
    finally:
        if not ino._closed:
            watcher_mod._close_inotify_fds(ino)
    assert [event.name for event in events] == [b"new"]
    assert asked == [number, -1]


@linux_only
def test_closing_from_outside_a_read_holds_watchdogs_lock(tmp_path, monkeypatch, own_inotify):
    """watchdog changes and closes the numbers under its own lock; so does the
    closing that comes after the reader's end. A second one closes nothing."""
    ino = watcher_mod._ClosingInotify(os.fsencode(str(tmp_path)))
    numbers = {ino._inotify_fd, ino._kill_r, ino._kill_w}
    real_close, closes = os.close, []

    def close(fd):
        if fd in numbers:
            closes.append((fd, ino._lock.locked()))
        real_close(fd)

    monkeypatch.setattr(os, "close", close)
    for _ in range(2):
        _in_time(lambda: watcher_mod._close_inotify_fds(ino))
    assert sorted(closes) == [(fd, True) for fd in sorted(numbers)]


# --- What made the tests above fail on good code, each on purpose.

def test_the_ledger_sees_a_start_that_opened_nothing_and_a_number_given_out_unclosed():
    book = _Ledger()
    book.took(7, 8, 9)
    book.held.clear()  # as closed
    book.assert_each_closed_once(3)
    with pytest.raises(AssertionError, match="not every start"):
        book.assert_each_closed_once(6)
    book.took(7, 8, 9)
    book.took(7)
    book.held.clear()
    with pytest.raises(AssertionError, match=r"never closed them: \[7\]"):
        book.assert_each_closed_once(7)


@linux_only
def test_a_descriptor_closed_by_the_garbage_collector_is_not_a_leak(tmp_path, monkeypatch, own_inotify):
    """An earlier test's forgotten object goes away in the middle of a check."""
    root = os.fsencode(str(tmp_path))
    _fail_add_watch(monkeypatch, lambda p: p == root)
    forgotten = [os.open(os.devnull, os.O_RDONLY)]
    real_cycles = _cycles

    def cycles(path, n):
        real_cycles(path, n)
        if n == 3:
            os.close(forgotten.pop())

    monkeypatch.setitem(globals(), "_cycles", cycles)
    try:
        _assert_no_leak(tmp_path)
    finally:
        for fd in forgotten:
            os.close(fd)


@linux_only
def test_garbage_is_closed_before_the_first_look():
    class Forgotten:
        def __init__(self):
            self.fd, self.itself = os.open(os.devnull, os.O_RDONLY), self

        def __del__(self):
            os.close(self.fd)

    forgotten = Forgotten()
    known = _fd_identity(forgotten.fd)
    del forgotten  # only the collector frees it now
    assert known is not None
    assert known[0] not in _fds_at_start()


@linux_only
def test_an_open_file_renamed_or_deleted_is_not_a_leak(tmp_path):
    moved, deleted = tmp_path / "moved", tmp_path / "deleted"
    with moved.open("w"), deleted.open("w"):
        before = _open_fds()
        moved.rename(tmp_path / "elsewhere")
        deleted.unlink()
        assert _opened_since(before) == []


@linux_only
def test_an_open_descriptor_without_fdinfo_is_not_taken_for_closed(monkeypatch):
    fds = [os.eventfd(0, 0)]
    fd = fds[0]

    def refuse(code, close=False):
        def opened(*_a):
            if close:
                os.close(fds.pop())
            raise OSError(code, os.strerror(code))

        monkeypatch.setitem(globals(), "open", opened)

    try:
        for code in (errno.EMFILE, errno.ENOENT):  # ENOENT: a /proc without fdinfo
            refuse(code)
            with pytest.raises(RuntimeError, match=f"descriptor {fd} .* is open, but its fdinfo cannot be read"):
                _fd_identity(fd)
        refuse(errno.ENOENT, close=True)
        assert _fd_identity(fd) is None
    finally:
        for left in fds:
            os.close(left)


@linux_only
def test_a_number_that_became_another_file_is_a_closed_descriptor(monkeypatch):
    """The owner closes it before its fdinfo is read, and an ordinary file is
    opened under the same number before the second look."""
    fd = os.eventfd(0, 0)
    assert _fd_identity(fd) is not None

    def opened(*_a):
        other = os.open(os.devnull, os.O_RDONLY)
        os.dup2(other, fd)  # closes fd and gives its number to the file, in one step
        os.close(other)
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT))

    monkeypatch.setitem(globals(), "open", opened)
    try:
        assert _fd_identity(fd) is None
    finally:
        os.close(fd)


@pytest.mark.parametrize("code", [errno.ENOENT, errno.EACCES])
def test_linux_without_proc_fails_the_counting_tests(monkeypatch, code):
    """Leaks cannot be looked for there, so no test passes over an empty list.
    Another system has no /proc, and nothing is asked of it."""
    real_listdir = os.listdir

    def listdir(path="."):
        if path == "/proc/self/fd":
            raise OSError(code, os.strerror(code), path)
        return real_listdir(path)

    monkeypatch.setattr(os, "listdir", listdir)
    monkeypatch.setitem(globals(), "ON_LINUX", True)
    with pytest.raises(pytest.fail.Exception, match=f"/proc/self/fd cannot be read on Linux: .*{os.strerror(code)}"):
        _fds_at_start()
    monkeypatch.setitem(globals(), "ON_LINUX", False)
    assert _fds_at_start() == {}


@linux_only
def test_a_socket_of_another_thread_is_not_a_leak():
    before = _fds_at_start()
    with socket.socket():
        assert _opened_since(before) == []


@linux_only
def test_a_leak_is_seen_when_something_else_closes_as_many(tmp_path, monkeypatch, own_inotify):
    others = [os.open(os.devnull, os.O_RDONLY) for _ in range(3)]
    leaked: list[int] = []

    def cycles(path, n):
        if n == 3:
            while others:
                os.close(others.pop())
            leaked.append(os.eventfd(0, 0))
            leaked.extend(os.pipe())

    monkeypatch.setitem(globals(), "_cycles", cycles)
    try:
        with pytest.raises(AssertionError, match="left open after 3 fallback cycles"):
            _assert_no_leak(tmp_path)
    finally:
        for fd in others + leaked:
            os.close(fd)


@linux_only
def test_a_number_taken_again_is_a_new_descriptor(tmp_path):
    """Two inotify instances differ in more than their number, so the second is
    new even with the number of the first; a watch added later does not make
    one new. Needs one real instance and two watches at a time, as above."""
    from watchdog.observers import inotify_c

    before = _fds_at_start()
    seen = []
    for name in ("first", "second"):
        folder = tmp_path / name
        (folder / "below").mkdir(parents=True)
        if refusal := _inotify_refusal([folder, folder / "below"], before):
            pytest.fail(refusal)
        fd = inotify_c.inotify_init()
        assert fd != -1, "the instance free a moment ago is taken"
        try:
            assert inotify_c.inotify_add_watch(fd, os.fsencode(str(folder)), inotify_c.WATCHDOG_ALL_EVENTS) != -1
            known = _fd_identity(fd)
            assert inotify_c.inotify_add_watch(
                fd, os.fsencode(str(folder / "below")), inotify_c.WATCHDOG_ALL_EVENTS) != -1
            assert _fd_identity(fd) == known
        finally:
            os.close(fd)
        assert known is not None
        seen.append(known[0][1:])  # all but the number
    assert seen[0] != seen[1]


@linux_only
@pytest.mark.parametrize("used_up, code", [
    ("inotify_init", errno.EMFILE), ("inotify_add_watch", errno.ENOSPC)])
def test_the_checks_run_when_the_machine_has_no_inotify_left(tmp_path, request, monkeypatch, used_up, code):
    """The same refusal makes a watcher poll, and does not reach one with own_inotify."""
    from watchdog.observers import inotify_c

    refused = []

    def refuse(*_a):
        refused.append(used_up)
        ctypes.set_errno(code)
        return -1

    monkeypatch.setattr(inotify_c, "inotify_init", lambda: os.eventfd(0, 0))
    monkeypatch.setattr(inotify_c, used_up, refuse)
    before = _fds_at_start()
    for polls in (True, False):
        if not polls:
            request.getfixturevalue("own_inotify")
        with _watcher(tmp_path) as w:
            _in_time(w.start)
            assert isinstance(w._observer, PollingObserver) is polls
            assert any("eventfd" in target for target in _opened_since(before)) is not polls
            assert refused == [used_up]
        assert not _opened_since(before)


# --- The messages of the checks that need the real kernel.

def _no_instance() -> int:
    ctypes.set_errno(errno.EMFILE)
    return -1


def _polling(path) -> Watcher:
    w = Watcher(path, on_change=lambda: None)
    w._observer = PollingObserver()  # watches nothing; _assert_native stops it
    w._observer.start()
    return w


@linux_only
@pytest.mark.parametrize("call, code, says", [
    ("inotify_init", errno.EMFILE, "max_user_instances. inotify_init gave EMFILE"),
    ("inotify_add_watch", errno.ENOSPC, "max_user_watches. inotify_add_watch, watch 2 of 2, gave ENOSPC")],
    ids=["instances", "watches"])
def test_a_used_up_limit_is_named_as_measured(tmp_path, monkeypatch, call, code, says):
    """The second of two watches is refused: one free watch is not enough."""
    from watchdog.observers import inotify_c

    folders = [tmp_path, tmp_path / "sub"]

    def refuse(*args):
        if args and args[1] == os.fsencode(str(folders[0])):
            return 1
        ctypes.set_errno(code)
        return -1

    monkeypatch.setattr(inotify_c, "inotify_init", lambda: os.eventfd(0, 0))
    monkeypatch.setattr(inotify_c, call, refuse)
    before = _fds_at_start()
    held = list(before.values()).count("anon_inode:inotify")
    message = _inotify_refusal(folders, before)
    assert says in message
    assert f"this process holds {held} inotify descriptors now, {held} at the start" in message
    with pytest.raises(pytest.fail.Exception, match=errno.errorcode[code]):
        _assert_native(_polling(tmp_path), folders, before)
    assert not _opened_since(before)


@linux_only
def test_the_message_counts_what_this_process_holds(tmp_path, monkeypatch):
    from watchdog.observers import inotify_c

    one = {(3,): "anon_inode:inotify"}
    monkeypatch.setattr(inotify_c, "inotify_init", _no_instance)
    monkeypatch.setitem(globals(), "_open_fds", lambda: {**one, (4,): "anon_inode:inotify", (5,): os.devnull})
    assert "holds 2 inotify descriptors now, 1 at the start" in _inotify_refusal([tmp_path], one)


@linux_only
def test_a_process_out_of_descriptors_is_not_the_inotify_limit(tmp_path, monkeypatch):
    """The kernel says EMFILE for both; an ordinary open tells them apart. Both
    answers are stood in: the real limit belongs to the whole process."""
    from watchdog.observers import inotify_c

    before = _fds_at_start()
    real_open = os.open

    def no_descriptor(path, *a, **k):
        if path == os.devnull:
            raise OSError(errno.EMFILE, "Too many open files")
        return real_open(path, *a, **k)

    monkeypatch.setattr(inotify_c, "inotify_init", _no_instance)
    monkeypatch.setattr(os, "open", no_descriptor)
    message = _inotify_refusal([tmp_path], before)
    assert "not inotify's limit: inotify_init gave EMFILE, and an ordinary open gave EMFILE too" in message
    assert "max_user" not in message


@linux_only
def test_a_leak_of_the_test_itself_is_named_before_the_limit(tmp_path, monkeypatch):
    """The watcher's own leak can use up the limit: the kernel then refuses, and the leak is the cause."""
    from watchdog.observers import inotify_c

    before = _fds_at_start()
    leaked = os.eventfd(0, 0)
    monkeypatch.setattr(inotify_c, "inotify_init", _no_instance)
    try:
        with pytest.raises(pytest.fail.Exception, match=f"has left open: .*{leaked} -> ") as failed:
            _assert_native(_polling(tmp_path), [tmp_path], before)
    finally:
        os.close(leaked)
    assert "limit" not in str(failed.value)


@linux_only
def test_a_watcher_that_polls_without_a_reason_is_a_fault(tmp_path, monkeypatch):
    monkeypatch.setitem(globals(), "_inotify_refusal", lambda paths, before: "")
    before = _fds_at_start()
    w = _polling(tmp_path)
    with pytest.raises(pytest.fail.Exception, match="polls, but the kernel gives an inotify instance"):
        _assert_native(w, [tmp_path], before)
    assert w._observer is None, "the poller still ran while its descriptors were looked at"
    monkeypatch.setitem(globals(), "ON_LINUX", False)
    with pytest.raises(pytest.fail.Exception, match="not the system's native observer") as failed:
        _assert_native(_polling(tmp_path), [tmp_path], before)
    assert "inotify" not in str(failed.value)
