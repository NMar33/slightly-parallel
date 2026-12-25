"""Watchdog observer with a coalescing 200ms debounce.

Editors (nvim, VSCode) do write-to-temp+rename which fires several events for
one save. Debounce swallows the storm and calls ``on_change`` at most once per
quiet window.
"""

from __future__ import annotations

import errno
import logging
import os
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
from watchdog.observers.api import BaseObserver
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
if sys.platform.startswith("linux"):
    # watchdog's Inotify opens its inotify fd and a wake-up pipe, then adds
    # the watches; when one fails (out of watches: ENOSPC) the constructor
    # raises before anything owns the object, and the fd and both pipe ends
    # stay open, three per failed start. These subclasses are watchdog's own
    # classes with that one hole closed. InotifyBuffer.__init__ and
    # InotifyEmitter.on_thread_start are copied from watchdog 6.0.0;
    # tests/test_watcher_inotify_limits.py fails when an upgrade changes them.
    from watchdog.observers.api import DEFAULT_OBSERVER_TIMEOUT
    from watchdog.observers.inotify import InotifyEmitter, InotifyObserver
    from watchdog.observers.inotify_buffer import InotifyBuffer
    from watchdog.observers.inotify_c import Inotify, InotifyEvent
    from watchdog.utils import BaseThread
    from watchdog.utils.delayed_queue import DelayedQueue

    def _close_inotify_fds(ino: Inotify) -> None:
        """Close an Inotify's fd and wake-up pipe directly, for one no reader
        thread ever ran on: ``Inotify.close()`` would signal that reader
        (``_is_reading`` starts True) and leave the closing to it."""
        ino.__dict__["_closed"] = True
        ino.__dict__["_is_reading"] = False
        for name in ("_kill_w", "_kill_r", "_inotify_fd"):
            fd = ino.__dict__.pop(name, None)
            if isinstance(fd, int) and fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass

    class _ClosingInotify(Inotify):
        def __init__(self, path: bytes, *, recursive: bool = False, event_mask: int | None = None) -> None:
            try:
                super().__init__(path, recursive=recursive, event_mask=event_mask)
            except BaseException:
                _close_inotify_fds(self)
                raise

    class _ClosingInotifyBuffer(InotifyBuffer):
        def __init__(self, path: bytes, *, recursive: bool = False, event_mask: int | None = None) -> None:
            BaseThread.__init__(self)
            self.name = "sp-watch-read"
            self._queue = DelayedQueue[InotifyEvent | tuple[InotifyEvent, InotifyEvent]](self.delay)
            self._inotify = _ClosingInotify(path, recursive=recursive, event_mask=event_mask)
            try:
                self.start()  # the reader thread; until it runs, nothing else owns the fds
            except BaseException:
                _close_inotify_fds(self._inotify)
                raise

    class _ClosingInotifyEmitter(InotifyEmitter):
        def on_thread_start(self) -> None:
            self.name = "sp-watch-emit"
            path = os.fsencode(self.watch.path)
            event_mask = self.get_event_mask_from_filter()
            self._inotify = _ClosingInotifyBuffer(path, recursive=self.watch.is_recursive, event_mask=event_mask)

    class _ClosingInotifyObserverImpl(InotifyObserver):
        def __init__(self, *, timeout: float = DEFAULT_OBSERVER_TIMEOUT) -> None:
            BaseObserver.__init__(self, _ClosingInotifyEmitter, timeout=timeout)

    _ClosingInotifyObserver = _ClosingInotifyObserverImpl
    _InotifyObserver = InotifyObserver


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
    def _relevant(cls, path: str | bytes, root: Path | None = None) -> bool:
        target = Path(os.fsdecode(path))
        parts = cls._inside(path, root)
        if cls._ignored(parts, root):
            return False
        if any(part.startswith(".") for part in parts if part not in (".", "..")):
            return False
        p = target.name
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
        if event.is_directory:
            self._chat_folder_changed(event)
            # A folder's own "modified" says nothing a child's event does not
            # say (created, deleted, moved all pass below), and on Windows
            # NTFS writes a child's times into the folder when a read handle
            # closes, so every first read reported the folder as modified.
            if event.event_type == "modified":
                return
            # Directory events are useful (new project folder) — pass them,
            # unless they are inside a folder we deliberately ignore.
            parts = self._inside(event.src_path, self._root)
            if not self._ignored(parts, self._root):
                self._tell(os.fsdecode(event.src_path), folder=event.event_type)
                self._schedule()
            return
        self._chat_meta_changed(event)
        # An atomic write renames a dot-prefixed temp file into place: the
        # move's source is noise, where it lands is the write.
        dest = (getattr(event, "dest_path", "") or "") if event.event_type == "moved" else ""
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


def _stop_quietly(obs: BaseObserver) -> None:
    """Stop a half-started observer: emitters it may have started, and its thread if it runs."""
    try:
        obs.unschedule_all()
    except Exception:  # noqa: BLE001 - best effort on a broken observer
        log.debug("unschedule after inotify failure", exc_info=True)
    try:
        obs.stop()
        if obs.is_alive():
            obs.join(timeout=OBSERVER_JOIN_TIMEOUT_S)
    except Exception:  # noqa: BLE001
        log.debug("stop after inotify failure", exc_info=True)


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
            obs.start()
        except BaseException:
            _stop_quietly(obs)
            raise

    def stop(self) -> None:
        self._handler.close()
        if self._observer is None:
            return
        if self.recursive:
            from .termlib import watch_links
            watch_links(self.path, None)
        self._observer.stop()
        self._observer.join(timeout=OBSERVER_JOIN_TIMEOUT_S)
        self._observer = None
