"""Watchdog observer with a coalescing 200ms debounce.

Editors (nvim, VSCode) do write-to-temp+rename which fires several events for
one save. Debounce swallows the storm and calls ``on_change`` at most once per
quiet window.
"""

from __future__ import annotations

import contextlib
import errno
import logging
import os
import queue
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from . import chatstore, ultralog

from watchdog.events import (
    DirCreatedEvent, DirDeletedEvent, DirModifiedEvent, DirMovedEvent, FileCreatedEvent, FileDeletedEvent,
    FileModifiedEvent, FileMovedEvent, FileSystemEvent, FileSystemEventHandler,
)
from watchdog.observers import Observer
from watchdog.observers.api import BaseObserver, EventDispatcher
from watchdog.observers.polling import PollingObserver

from .file_safety import DATA_BACKUP_FOLDER, GIT_BACKUP_FOLDER, own_store

if os.name == "nt":
    # Windows reports a read as a change too (the last-access time moved),
    # and a request reads the files this watches: the loop described at
    # DebouncedHandler.CHANGES, once per request. The observer is asked
    # for everything but that.
    from watchdog.observers import winapi
    winapi.WATCHDOG_FILE_NOTIFY_FLAGS &= ~winapi.FILE_NOTIFY_CHANGE_LAST_ACCESS

log = logging.getLogger("sp.watcher")

_ClosingInotifyObserver: Callable[[], BaseObserver] | None = None
_InotifyObserver: type[BaseObserver] | None = None
#: What of the installed watchdog is not as the closing classes below were
#: checked with; with anything here they are not used.
_WATCHDOG_DIFFERS: list[str] = []
WATCHDOG_CHECKED = (6, 0, 0)


def _watchdog_differences(
    version: tuple[int, ...], thread: type, inotify: type, buffer: type, emitter: type,
) -> list[str]:
    """The version, and each name the closing classes rely on that is missing.
    A field is on no class: it is looked for in the method that sets or uses it."""
    found = [] if tuple(version) == WATCHDOG_CHECKED else [
        f"version {'.'.join(map(str, version))}, checked with {'.'.join(map(str, WATCHDOG_CHECKED))}"]
    for cls, names in (
        (inotify, ("_close_resources", "close", "read_events")),
        (buffer, ("delay", "run", "stop", "close", "on_thread_stop")),
        (emitter, ("watch", "get_event_mask_from_filter", "on_thread_start", "on_thread_stop")),
    ):
        found += [f"{cls.__name__}.{name}" for name in names if not hasattr(cls, name)]
    for cls, method, names in (
        (thread, "__init__", ("_stopped_event",)),
        (inotify, "__init__", ("_lock", "_closed", "_is_reading", "_inotify_fd", "_kill_r", "_kill_w")),
        (buffer, "__init__", ("_queue", "_inotify")),
        (emitter, "on_thread_start", ("_inotify",)),
        (emitter, "on_thread_stop", ("_inotify",)),
    ):
        code = getattr(getattr(cls, method, None), "__code__", None)
        used = code.co_names if code is not None else ()
        found += [f"{cls.__name__}.{name} in {method}" for name in names if name not in used]
    return found


if sys.platform.startswith("linux"):
    # watchdog's Inotify opens its inotify fd and a wake-up pipe, then adds
    # the watches; when one fails (out of watches: ENOSPC) the constructor
    # raises before anything owns the object, and the fd and both pipe ends
    # stay open, three per failed start. The reader thread closes them after a
    # stop, but only from inside a read: stopped before its first read, it
    # ends and leaves all three open. These subclasses are watchdog's own
    # classes with those two holes closed. InotifyBuffer.__init__ and
    # InotifyEmitter.on_thread_start are copied from watchdog 6.0.0;
    # tests/test_watcher_inotify_limits.py fails when an upgrade changes them.
    # They use watchdog's private names, so with any other watchdog they are
    # left alone and its own observer runs as it is.
    try:
        from watchdog.observers.api import DEFAULT_OBSERVER_TIMEOUT
        from watchdog.observers.inotify import InotifyEmitter, InotifyObserver
        from watchdog.observers.inotify_buffer import InotifyBuffer
        from watchdog.observers.inotify_c import Inotify, InotifyEvent
        from watchdog.utils import BaseThread
        from watchdog.utils.delayed_queue import DelayedQueue
        from watchdog.version import VERSION_INFO

        _WATCHDOG_DIFFERS = _watchdog_differences(VERSION_INFO, BaseThread, Inotify, InotifyBuffer, InotifyEmitter)

        def _pop_and_close_fds(ino: Inotify) -> None:
            """Close whatever of an Inotify's fd and wake-up pipe is still open,
            each once however often this is called: a number is taken out before it
            is closed. The caller holds ``ino._lock``, or no other thread has ``ino``."""
            ino.__dict__["_closed"] = True
            ino.__dict__["_is_reading"] = False
            for name in ("_kill_w", "_kill_r", "_inotify_fd"):
                fd = ino.__dict__.pop(name, None)
                if isinstance(fd, int) and fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass

        def _close_inotify_fds(ino: Inotify) -> None:
            """The same for a caller without the lock, when no reader thread runs:
            ``Inotify.close()`` would signal that reader (``_is_reading`` starts
            True) and leave the closing to it."""
            lock = ino.__dict__.get("_lock")  # not there yet when inotify_init itself failed
            with lock if lock is not None else contextlib.nullcontext():
                _pop_and_close_fds(ino)

        class _ClosingInotify(Inotify):
            # What a closed instance answers. A reader still going through its last
            # events then gets EBADF from the kernel, which watchdog expects, and
            # never uses a number that may be another file's by now.
            _inotify_fd = _kill_r = _kill_w = -1

            def __init__(self, path: bytes, *, recursive: bool = False, event_mask: int | None = None) -> None:
                try:
                    super().__init__(path, recursive=recursive, event_mask=event_mask)
                except BaseException:
                    _close_inotify_fds(self)
                    raise

            def _close_resources(self) -> None:
                _pop_and_close_fds(self)  # watchdog calls this with its _lock held, and that lock is not reentrant

        class _ClosingInotifyBuffer(InotifyBuffer):
            def __init__(self, path: bytes, *, recursive: bool = False, event_mask: int | None = None) -> None:
                BaseThread.__init__(self)
                self._queue = DelayedQueue[InotifyEvent | tuple[InotifyEvent, InotifyEvent]](self.delay)
                self._inotify = _ClosingInotify(path, recursive=recursive, event_mask=event_mask)
                try:
                    self.start()  # the reader thread; until it runs, nothing else owns the fds
                except BaseException:
                    # An interrupt can come with the thread already launched, and
                    # nobody else has this buffer to stop it. The stop wakes a
                    # reader inside a read; the numbers are closed after its end,
                    # or it could go on to wait on another file's. A thread that
                    # is not alive yet ends at its first look, without a read.
                    self._stopped_event.set()
                    try:
                        if self.is_alive():
                            self.stop()
                            self.join(timeout=OBSERVER_JOIN_TIMEOUT_S)
                    finally:
                        _close_inotify_fds(self._inotify)
                    raise

            def on_thread_stop(self) -> None:
                try:
                    super().on_thread_stop()
                finally:
                    self._queue.close()  # or the emitter waits in it for good

            def close(self) -> None:
                try:
                    super().close()  # stops the reader and waits for its end
                finally:
                    try:
                        if self.is_alive():  # that wait was cut short
                            self.join(timeout=OBSERVER_JOIN_TIMEOUT_S)
                    finally:
                        _close_inotify_fds(self._inotify)  # a reader that never read closed nothing

        class _ClosingInotifyEmitter(InotifyEmitter):
            _inotify: InotifyBuffer | None = None  # until the start has made one

            def on_thread_start(self) -> None:
                path = os.fsencode(self.watch.path)
                event_mask = self.get_event_mask_from_filter()
                self._inotify = _ClosingInotifyBuffer(path, recursive=self.watch.is_recursive, event_mask=event_mask)

            def on_thread_stop(self) -> None:
                # Two may be here at once: the one who stops the watcher, and this
                # thread itself when the watched folder is deleted. watchdog sets
                # _inotify to None between the other's look and its close. The
                # closed buffer stays: closing it again does nothing, and a read
                # of it gives None at once.
                if (buffer := self._inotify) is not None:
                    buffer.close()

        class _ClosingInotifyObserverImpl(InotifyObserver):
            def __init__(self, *, timeout: float = DEFAULT_OBSERVER_TIMEOUT) -> None:
                BaseObserver.__init__(self, _ClosingInotifyEmitter, timeout=timeout)

        _InotifyObserver = InotifyObserver
        if not _WATCHDOG_DIFFERS:
            _ClosingInotifyObserver = _ClosingInotifyObserverImpl
    except Exception as exc:  # noqa: BLE001 - another watchdog must not stop the import
        _ClosingInotifyObserver = None
        _WATCHDOG_DIFFERS = [f"{type(exc).__name__}: {exc}"]
    if _WATCHDOG_DIFFERS:
        log.warning("watchdog's own inotify observer is used as it is: %s", "; ".join(_WATCHDOG_DIFFERS))


def _new_observer() -> BaseObserver:
    """The native observer; on Linux the inotify one that cleans up a failed start."""
    if _ClosingInotifyObserver is not None and Observer is _InotifyObserver:
        return _ClosingInotifyObserver()
    return Observer()

CHANGE_DEBOUNCE_MS = 200
CALLBACK_FINISH_POLL_INTERVAL_S = 0.05
OBSERVER_JOIN_TIMEOUT_S = 2.0


class DebouncedHandler(FileSystemEventHandler):
    """Fires ``on_change`` once, ``delay_ms`` after the last event."""

    def __init__(self, on_change: Callable[[], Any], delay_ms: int = CHANGE_DEBOUNCE_MS,
                 root: Path | str | None = None, on_event: Callable[..., None] | None = None,
                 write_gate: Callable[..., str] | None = None):
        super().__init__()
        # Told each change it schedules a callback for: the file's path, or a
        # folder's path with folder=<event type> (ViewStore.note_watch_event).
        self._on_event = on_event
        self._write_gate = write_gate
        # The watched folder: the filters below read the path inside it. The
        # data root itself may sit under a dot folder (~/.slightly-parallel
        # is the default) or one named like an ignored folder.
        self._root = Path(root) if root is not None else None
        self._on_change = on_change
        self._delay = delay_ms / 1000.0
        self._timer: threading.Timer | None = None
        self._lock = threading.Lock()
        self._running = False   # a callback is in progress
        self._dirty = False     # events came while it ran: run once more
        self._stopped = False
        self._worker: threading.Thread | None = None

    def close(self, wait: float = 30.0) -> None:
        """No callback after this: the pending one is cancelled, and one
        already running is waited for (a data root swap must not overlap a
        rebuild of the old one) and does not run again."""
        with self._lock:
            self._stopped = True
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
        if self._worker is threading.current_thread():
            return              # closed from inside its own callback: nothing to wait for
        end = time.monotonic() + wait
        while time.monotonic() < end:
            with self._lock:
                if not self._running:
                    return
            time.sleep(CALLBACK_FINISH_POLL_INTERVAL_S)
        log.warning("a watcher callback still runs after %.0f s", wait)

    # Folders whose contents are pictures the server itself writes. A tour
    # capture drops seventeen screenshots into the data root in a minute;
    # rebuilding every view for each of them starves the app the capture is
    # photographing, and the shots come back missing what they aimed at.
    # ``programs`` holds the programs' registry and the log of their calls
    # (programs.py), which no view reads: a program polling its mailbox
    # appends a line a call.
    # ``notes-delivery`` holds note subscriptions and dispatch logs
    # (notesubs.py), which no DuckDB view reads: writing a dispatch must not
    # trigger a catalogue rebuild.
    # ``optimizer`` holds the optimizer's journal (ultraindex.py), which no
    # view reads either.
    IGNORED_DIRS = frozenset({"tour_shots", "monitor", ".capture", "terminal", "timer", "programs", "notes-delivery",
                              "optimizer"})

    # Filter noise: swap files, lock files, anything under a dot folder
    # (the hook's own .sessions registry, which no view reads), obvious junk.
    @staticmethod
    def _inside(path: str | bytes, root: Path | None) -> tuple[str, ...]:
        """The parts of ``path`` below ``root`` (all of them with no root)."""
        target = Path(os.fsdecode(path))
        if root is None:
            return target.parts
        for here, top in ((target, root), (target.resolve(), root.resolve())):
            try:
                return here.relative_to(top).parts
            except ValueError:
                continue
        return target.parts

    @classmethod
    def _ignored(cls, parts: tuple[str, ...], root: Path | None) -> bool:
        """Is this inside one of the server's own picture folders? They sit
        at the top of the data root; a project that happens to be called
        timer or monitor is not one of them. With no root to measure from,
        any part counts."""
        if root is not None and (
            chatstore.is_chat_memory_parts(parts)
            or chatstore.is_chat_spool_parts(parts)
            or chatstore.is_project_memory_parts(parts)
        ):
            return True
        if root is None:
            return bool(cls.IGNORED_DIRS.intersection(parts))
        if not parts:
            return False
        # The server's own store folders (gitmirror.py and backup.py): writing copies/archives there
        # is not a record change. Only the real top-level folder of each name — a project so called,
        # or a link of that name, is watched like anything else.
        target = root.joinpath(*parts)
        return (
            parts[0] in cls.IGNORED_DIRS
            or own_store(root, target, GIT_BACKUP_FOLDER)
            or own_store(root, target, DATA_BACKUP_FOLDER)
        )

    @classmethod
    def _live_place(cls, path: str | bytes, root: Path | None) -> bool:
        """May the views read this place? Not an ignored folder, and not a
        dot name or anything under one, for a file and a folder alike: the
        catalogue's own versions (disk_catalogue.py), the hook's .sessions."""
        parts = cls._inside(path, root)
        if cls._ignored(parts, root):
            return False
        return not any(part.startswith(".") for part in parts if part not in (".", ".."))

    @classmethod
    def _relevant(cls, path: str | bytes, root: Path | None = None) -> bool:
        if not cls._live_place(path, root):
            return False
        p = Path(os.fsdecode(path)).name
        if not p:
            return False
        if p.endswith(("~", ".swp", ".swo", ".tmp", ".lock")):
            return False
        return True

    def _schedule(self) -> None:
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
            self._timer = threading.Timer(self._delay, self._fire)
            self._timer.name = "sp-watch-changed"
            self._timer.daemon = True
            self._timer.start()

    @ultralog.measured("loop", "watch_changed")
    def _changed(self) -> Any:
        """One unit of work: what a whole burst of events asks for, once it is quiet, not one event."""
        return self._on_change()

    def _fire(self) -> None:
        # One callback at a time: a burst during a long rebuild marks it to
        # run once more instead of starting a thread per quiet window.
        with self._lock:
            if self._stopped:
                return
            if self._running:
                self._dirty = True
                return
            self._running = True
            self._worker = threading.current_thread()
        try:
            while True:
                retry = False
                try:
                    retry = self._changed() == "retry"
                except Exception:  # never let a callback crash the observer thread
                    log.exception("watcher on_change failed")
                with self._lock:
                    if self._stopped:
                        self._running = False
                        return
                    if not self._dirty:
                        self._running = False
                        if retry:
                            if self._timer is not None:
                                self._timer.cancel()
                            self._timer = threading.Timer(self._delay, self._fire)
                            self._timer.name = "sp-watch-changed"
                            self._timer.daemon = True
                            self._timer.start()
                        return
                    self._dirty = False
        except BaseException:
            with self._lock:
                self._running = False
            raise

    # What counts as a change. watchdog also reports every open and every
    # close-without-write, and the rebuild reads the CSVs it watches: each
    # rebuild's own reads scheduled the next one, once a second, forever,
    # with the server at full CPU and nobody asking it anything.
    CHANGES = frozenset({"created", "modified", "deleted", "moved"})

    def _chat_meta_changed(self, event: FileSystemEvent) -> None:
        """Tell the terminals' chat links which chat's meta.json changed:
        their polls look at it on the next read instead of within their
        30 seconds (termlib.LINK_COLD_S). And the link by mark (tablink),
        with the data folder this watcher watches: the folder is known here
        and is never worked out again from the file's path."""
        for path in (event.src_path, getattr(event, "dest_path", "")):
            name = os.fsdecode(path) if path else ""
            if os.path.basename(os.path.dirname(os.path.dirname(name))) == ".sessions":
                from .tablink import crumb_file_changed
                crumb_file_changed(name)
            if os.path.basename(name) == "meta.json" and os.path.basename(os.path.dirname(os.path.dirname(name))) == "chats":
                from .termlib import link_file_changed
                link_file_changed(name)
                if self._root is not None:
                    from . import tablink
                    tablink.meta_changed(self._root, name, write_gate=getattr(self, "_write_gate", None))   # a mark waiting in it is looked for on the tabs' screens

    def _chat_folder_changed(self, event: FileSystemEvent) -> None:
        """A new folder of breadcrumbs: its first file may come before the
        observer watches it, and then has no event of its own."""
        name = os.fsdecode(event.src_path)
        if event.event_type != "modified" and os.path.basename(os.path.dirname(name)) == ".sessions":
            from .tablink import crumb_file_changed
            crumb_file_changed(os.path.join(name, "new"))

    def on_any_event(self, event: FileSystemEvent) -> None:  # type: ignore[override]
        if event.event_type not in self.CHANGES:
            return
        if listener := getattr(self, "terminal_views", None):
            listener(event)
        dest = (getattr(event, "dest_path", "") or "") if event.event_type == "moved" else ""
        if event.is_directory:
            self._chat_folder_changed(event)
            # A folder's own "modified" says nothing a child's event does not
            # say (created, deleted, moved all pass below), and on Windows
            # NTFS writes a child's times into the folder when a read handle
            # closes, so every first read reported the folder as modified.
            if event.event_type == "modified":
                return
            # Directory events are useful (new project folder) — pass them,
            # unless they are inside a folder we deliberately ignore or under
            # a dot folder. A move is told once, on its first live end: a
            # folder made ready under a dot name and renamed into place
            # counts by where it lands.
            for end in (event.src_path, dest):
                if end and self._live_place(end, self._root):
                    self._tell(os.fsdecode(end), folder=event.event_type)
                    self._schedule()
                    break
            return
        self._chat_meta_changed(event)
        # An atomic write renames a dot-prefixed temp file into place: the
        # move's source is noise, where it lands is the write.
        if self._relevant(event.src_path, self._root):
            self._tell(os.fsdecode(event.src_path))
            if dest and self._relevant(dest, self._root):
                self._tell(os.fsdecode(dest))
            self._schedule()
        elif dest and self._relevant(dest, self._root):
            self._tell(os.fsdecode(dest))
            self._schedule()

    def _tell(self, path: str | None, folder: str | None = None) -> None:
        """Pass a change on (ViewStore.note_watch_event): a file's path, or
        a folder's path with what happened to it."""
        if self._on_event is not None:
            try:
                if folder is None:
                    self._on_event(path)
                else:
                    self._on_event(path, folder=folder)
            except Exception:  # noqa: BLE001 — never let it crash the observer thread
                log.exception("watcher on_event failed")


#: The events ``on_any_event`` acts on (``DebouncedHandler.CHANGES``), as the
#: observer's filter. Without one, inotify also reported every open and every
#: close-without-write: each file a request read woke the observer thread
#: twice, and on a page that reads the chat folders the request ran three
#: times slower beside it (75 ms alone, 180-280 ms with the watcher).
CHANGE_EVENTS = [
    FileCreatedEvent, FileModifiedEvent, FileDeletedEvent, FileMovedEvent,
    DirCreatedEvent, DirModifiedEvent, DirDeletedEvent, DirMovedEvent,
]


#: Out of inotify watches (ENOSPC) or instances (EMFILE): the kernel limits
#: ``fs.inotify.max_user_watches`` / ``max_user_instances``. The watcher then
#: polls the same path instead of failing the server's start; the limits are
#: never raised from here.
INOTIFY_LIMIT_ERRNOS = (errno.ENOSPC, errno.EMFILE)
#: How often the polling fallback rescans the watched tree.
POLLING_TIMEOUT_S = 1.0


def _observer_threads(obs: BaseObserver) -> list[threading.Thread]:
    """The threads of an observer: its emitters, their inotify readers, its dispatcher."""
    threads: list[threading.Thread] = []
    for emitter in list(obs.emitters):
        reader = getattr(emitter, "_inotify", None)
        threads += [emitter, reader] if isinstance(reader, threading.Thread) else [emitter]
    return [*threads, obs]


def _stop_observer(obs: BaseObserver, threads: list[threading.Thread]) -> None:
    """Stop an observer, started or half-started; safe to repeat.

    The dispatcher thread waits for its stop event without a limit, and
    watchdog sends that only when every emitter stopped without an error. So
    it is sent from here too, and ``threads`` (_observer_threads, from before
    the first stop) are waited for, up to OBSERVER_JOIN_TIMEOUT_S each, before
    an error of the emitters' stop goes on to the caller. watchdog's own waits
    inside ``obs.stop()``, for an emitter and its reader, have no limit."""
    try:
        obs.stop()
    finally:
        with contextlib.suppress(queue.Full):
            obs.event_queue.put_nowait(EventDispatcher.stop_event)
        for thread in threads:
            if thread.is_alive():
                thread.join(timeout=OBSERVER_JOIN_TIMEOUT_S)


class Watcher:
    """Thin wrapper managing the observer lifecycle."""

    def __init__(
        self,
        path: Path,
        on_change: Callable[[], Any],
        delay_ms: int = CHANGE_DEBOUNCE_MS,
        recursive: bool = True,
        on_event: Callable[..., None] | None = None,
        write_gate: Callable[..., str] | None = None,
    ):
        self.path = Path(path)
        self.recursive = recursive
        self._handler = DebouncedHandler(
            on_change, delay_ms=delay_ms, root=self.path, on_event=on_event, write_gate=write_gate,
        )
        self._observer: BaseObserver | None = None
        self._stopping: list[threading.Thread] = []  # its threads, once a stop has begun
        self._stop_lock = threading.Lock()

    def start(self) -> None:
        if self._observer is not None:
            return
        if not self.path.exists():
            log.warning("watch path does not exist: %s", self.path)
            return
        obs: BaseObserver = _new_observer()
        try:
            self._start_observer(obs)
        except OSError as exc:
            if exc.errno not in INOTIFY_LIMIT_ERRNOS:
                raise
            limit = "fs.inotify.max_user_watches" if exc.errno == errno.ENOSPC else "fs.inotify.max_user_instances"
            log.warning(
                "inotify limit reached watching %s (%s, %s); polling every %.1fs instead. "
                "Raise the limit to get instant updates back: fs.inotify.max_user_watches "
                "(out of watches, ENOSPC) or fs.inotify.max_user_instances (out of instances, EMFILE), "
                "e.g. sudo sysctl %s=<higher>",
                self.path, errno.errorcode.get(exc.errno, exc.errno), exc, POLLING_TIMEOUT_S, limit,
            )
            obs = PollingObserver(timeout=POLLING_TIMEOUT_S)
            self._start_observer(obs)
        self._observer = obs
        if self.recursive:
            from .termlib import watch_links
            watch_links(self.path, obs.is_alive)
        log.info("watching %s (recursive=%s, %s)", self.path, self.recursive, type(obs).__name__)

    def _start_observer(self, obs: BaseObserver) -> None:
        """Schedule and start ``obs``; on any failure (a watch, the buffer's
        reader, the emitter or the dispatcher thread) stop and join whatever
        started, then re-raise. A failed start leaves no fd, pipe or thread."""
        try:
            obs.schedule(self._handler, str(self.path), recursive=self.recursive, event_filter=CHANGE_EVENTS)
            obs.name = "sp-watch"
            for emitter in obs.emitters:        # whichever kind this observer has
                emitter.name = "sp-watch-emit"
            obs.start()
            for thread in _observer_threads(obs):       # an inotify emitter makes its reader when it starts
                if thread is not obs and thread not in obs.emitters:
                    thread.name = "sp-watch-read"
        except BaseException:
            try:
                _stop_observer(obs, _observer_threads(obs))
            except Exception:  # noqa: BLE001 - the start's own error is the one to tell
                log.debug("stop after a failed start", exc_info=True)
            raise

    def stop(self) -> None:
        """End the observer's threads. A caller that comes during another's
        stop waits for that stop. watchdog waits for its emitters without a
        limit, and _stop_observer after it for a limited time. When a thread
        outlives that, or the stop is interrupted, the observer is kept, and
        the next stop() goes on with it."""
        self._handler.close()  # outside the lock: a callback it waits for may stop the watcher itself
        with self._stop_lock:
            obs = self._observer
            if obs is None:
                return
            self._stopping = self._stopping or _observer_threads(obs)
            try:
                if self.recursive:
                    from .termlib import watch_links
                    watch_links(self.path, None)
            finally:
                try:
                    _stop_observer(obs, self._stopping)
                finally:
                    if not any(thread.is_alive() for thread in self._stopping):
                        self._observer, self._stopping = None, []
