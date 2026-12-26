"""The server's log, kept small and readable: what ran, how long, what broke.

Two homes for the same lines. A ring of the last few thousand records in
memory, which the health page reads and sums up; and a file beside the
server, for after a restart. The ring is a fixed length. The file is cut
at a few megabytes: the full one is renamed into an archive and
compressed, and archives are kept — up to 50 MB of them and of any age,
unless Settings › Storage sets another limit (0 keeps all). Stdout keeps
only warnings and errors, so the supervisor's own log stays short.

What a line holds: the time, the level, the logger, the message, and for
a request its method, path, status and milliseconds. Never the content of
a chat or an entry — only that something happened, and how long it took.

The point of it: when something is slow or wrong, the operator copies the
health page as text and pastes it to an AI, which reads it the way a
person who wrote the server would.
"""

from __future__ import annotations

import errno
import gzip
import logging
import os
import re
import stat
import sys
import threading
import time
import zlib
from collections import Counter, deque
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .hookshared import (
    AGENT_PATH_ID_PATTERN,
    lock_file,
    lock_path,
    replace_file,
    server_log_archive_key,
    server_log_files,
    server_log_patterns,
)

try:
    import fcntl
except ImportError:   # Windows
    fcntl = None  # type: ignore[assignment]

RING_SIZE = 4000
DEFAULT_TAIL_ENTRIES = 300
#: The live file is cut into an archive once it reaches this size.
FILE_BYTES = 5 * 1024 * 1024
#: Archives are kept without an age limit and up to 50 MB in all (compressed), until the
#: operator saves another limit in Settings › Storage (0 is no limit). The live sp.log is not
#: counted and the newest archive always stays.
DEFAULT_ARCHIVE_DAYS = 0
DEFAULT_ARCHIVE_MAX_MB = 50
ARCHIVE_GZIP_LEVEL = 6
#: How often an idle process looks whether its file was cut by another, and
#: whether a cut file can be compressed by now.
ARCHIVE_TICK_S = 30.0
_REOPEN_TRIES = 8
_COPY_BYTES = 1024 * 1024
_DAY_S = 86_400
# A request over this is named slow in the log; the rebuild has its own bar.
SLOW_REQUEST_MS = 300
SLOW_REBUILD_MS = 2000

STARTED_AT = time.time()
#: The same trouble is said again after so long.
WARN_AGAIN_S = 60.0
_warned_at: dict[tuple[str, str], float] = {}


def warn_rarely(log: logging.Logger, message: str, *, exc_info: bool = False) -> None:
    """For what can fail many times a second: each message of a logger at most once a minute."""
    now, key = time.monotonic(), (log.name, message)
    if now - _warned_at.get(key, float("-inf")) >= WARN_AGAIN_S:
        _warned_at[key] = now       # first: what the logging itself does may come back here
        log.warning(message, exc_info=exc_info)


EXTRA_FIELDS = ("method", "path", "status", "ms", "etag", "client", "why",
                "rss_mb", "peak_mb", "threads", "open_files", "profile", "python_threads", "child_processes", "asyncio_tasks", "growing",
                # «views rebuilt»: whether the build walked every file or only the chats it was told about.
                "walk")

_ID = re.compile(rf"/(?:[a-z]{{2,3}}_[0-9a-f]{{6,}}|{AGENT_PATH_ID_PATTERN}|ses_[0-9a-f]{{6,}})(?=/|$)")


def _query_key(name: str) -> str:
    """Match the ASCII key that the server sees after URL decoding."""
    return "".join(
        f"(?:{re.escape(char)}|%{ord(char):02x}|%{ord(char.upper()):02x})"
        for char in name
    )


# Uvicorn logs the original URL; the query name can include percent escapes.
_TOKEN_KEY = _query_key("token")
_SP_TOKEN_KEY = _query_key("sp_token")
_SECRET = re.compile(rf"((?:{_TOKEN_KEY}|{_SP_TOKEN_KEY})=)[^&\s\"']+", re.IGNORECASE)


def redact(text: str) -> str:
    return _SECRET.sub(r"\1…", text)


def shape(path: str) -> str:
    """One shape for every id: /api/tasks/tk_1234abcd → /api/tasks/{id}."""
    return _ID.sub("/{id}", path.split("?")[0])


class RingHandler(logging.Handler):
    """The last ``size`` records, as plain dicts, in memory."""

    def __init__(self, size: int = RING_SIZE) -> None:
        super().__init__()
        self.records: deque[dict[str, Any]] = deque(maxlen=size)
        self._lock_ = threading.Lock()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            row: dict[str, Any] = {
                "ts": record.created, "level": record.levelname,
                "logger": record.name, "msg": redact(record.getMessage()),
            }
            for k in EXTRA_FIELDS:
                v = getattr(record, k, None)
                if v is not None:
                    row[k] = redact(v) if isinstance(v, str) else v
            if record.exc_info and record.exc_info[1] is not None:
                row["exc"] = redact(f"{type(record.exc_info[1]).__name__}: {record.exc_info[1]}")
            with self._lock_:
                self.records.append(row)
        except Exception:  # noqa: BLE001 — a log line must never raise
            pass

    def tail(self, limit: int = DEFAULT_TAIL_ENTRIES, min_level: str = "INFO") -> list[dict[str, Any]]:
        floor = logging.getLevelName(min_level) if isinstance(min_level, str) else min_level
        floor = floor if isinstance(floor, int) else logging.INFO
        with self._lock_:
            rows = list(self.records)
        # An unknown level name counts as 0: getLevelName answers it with a string.
        levels = {name: logging.getLevelName(name) for name in {str(r["level"]) for r in rows}}
        out = [r for r in rows if (at if isinstance(at := levels[str(r["level"])], int) else 0) >= floor]
        return out[-limit:]

    def snapshot(self) -> list[dict[str, Any]]:
        with self._lock_:
            return list(self.records)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        import json

        payload: dict[str, Any] = {
            "ts": time.time(), "level": record.levelname,
            "logger": record.name, "msg": redact(record.getMessage()),
        }
        for k in EXTRA_FIELDS:
            v = getattr(record, k, None)
            if v is not None:
                payload[k] = redact(v) if isinstance(v, str) else v
        if record.exc_info:
            payload["exc"] = redact(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False)


class _RedactingFormatter(logging.Formatter):
    def __init__(self, formatter: logging.Formatter | None) -> None:
        super().__init__()
        self.formatter = formatter or logging.Formatter()

    def format(self, record: logging.LogRecord) -> str:
        return redact(self.formatter.format(record))


def protect_uvicorn_logs() -> None:
    # Uvicorn installs its own handlers. Keep its access formatter's structured
    # arguments and mask the finished line before it reaches stdout or stderr.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "uvicorn.asgi"):
        for handler in logging.getLogger(name).handlers:
            if not isinstance(handler.formatter, _RedactingFormatter):
                handler.setFormatter(_RedactingFormatter(handler.formatter))


RING = RingHandler()
LOG_FILE: Path | None = None
LOG_ROOT_SOURCE: str = ""


# ---------------------------------------------------------------------------
# The file: one write a line, no lock on the way; cut, compressed, kept
# ---------------------------------------------------------------------------
#
# Several servers write one sp.log (two installations side by side, a restart
# that overlaps the old process). What holds, and how:
#
# - A line is one append of the whole line to a file opened for appending
#   only. The system puts each such write at the end, whole; nobody waits for
#   anybody, so a stopped or slow neighbour cannot stop the log.
# - Before a write a process checks that the file it holds is still sp.log
#   (the file's number), and reopens if another process cut it. The check
#   and the write are two steps: a line can still land in the file that was
#   just renamed. It stays there, because of the next point.
# - A cut file is compressed only by one who holds it alone: every writer
#   keeps a shared hold on the file it writes (flock; on Windows the open
#   handle is the hold), and compressing needs the exclusive one, without
#   waiting. Not given — try again on the next tick.
# - Cutting, compressing and pruning run under one maintenance lock, thread
#   and process, taken without waiting and on a descriptor of its own each
#   time: there is no shared descriptor through which one caller could drop
#   another's lock.
# - Every step is a rename or an append. A process killed at any point
#   leaves at most a ``.tmp`` beside the files; the next maintenance pass
#   removes it and finishes the job.
#
# Not promised: a power cut (no fsync a line), a full disk, a network disk,
# the exact order of lines of different processes. And one case with
# several writers: when on every one of the tries to open the live file
# (``_REOPEN_TRIES``) another process cuts it, compresses it and removes
# it between this process's opening and holding it, the line is not
# written to the file. It is not dropped silently: it goes to stderr and
# is counted (``log_lines_dropped`` on the Monitor's summary), and the next
# line is tried anew. (The same run of cuts met after a line was written,
# when this process cuts the file itself, loses nothing: it is counted
# apart, ``log_cut_failures``.) A file cut that often is a file a megabyte-sized
# line limit never gives; a test's limit of a few bytes does.


def _stage(name: str) -> None:
    """A named point between two steps. Nothing here; tests stop a process at one."""


_archive_seq = 0


def _archive_path(log_file: Path) -> Path:
    """A new name for the file being cut: the moment, this process, a counter."""
    global _archive_seq
    _archive_seq += 1
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    return log_file.with_name(f"{log_file.stem}-{stamp}-{os.getpid()}-{_archive_seq}{log_file.suffix}")


def _open_append(path: Path) -> int:
    """A descriptor that can only append to ``path``: every write goes to
    the end of the file as one piece, whoever else writes."""
    if os.name == "nt":   # pragma: no cover — Windows
        return _windows_open(path, append=True)
    return os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_CLOEXEC", 0), 0o644)


def _windows_open(path: Path, *, append: bool) -> int:   # pragma: no cover — Windows
    """Windows: for appending, a handle with the append right alone (the
    system then appends each write atomically) that lets others read,
    write, rename and delete the file — as an open file allows on POSIX.
    For compressing, a handle nobody shares: it is given only while no
    other process has the file open."""
    import msvcrt
    from .file_safety import WindowsFile as win, windows_open

    with ExitStack() as handles:
        handle = windows_open(
            path, handles,
            access=(win.APPEND_DATA | win.READ_ATTRIBUTES | win.SYNCHRONIZE) if append else win.GENERIC_READ,
            share=win.SHARE_ALL if append else 0,
            disposition=win.OPEN_ALWAYS if append else win.OPEN_EXISTING, flags=win.NORMAL,
        )
        flags = (os.O_APPEND if append else os.O_RDONLY) | getattr(os, "O_BINARY", 0)
        fd = msvcrt.open_osfhandle(handle, flags)  # type: ignore[attr-defined]
        handles.pop_all()  # The descriptor now owns the native handle.
        return fd


def _hold_shared(fd: int) -> bool:
    """A writer's hold on the file it writes. False when the file is being
    compressed right now: it is an archive already, reopen the live one."""
    if fcntl is None:   # pragma: no cover — Windows: the open handle is the hold
        return True
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _still_named(fd: int) -> os.stat_result | None:
    """The file behind a held ``fd``, unless it was compressed and removed
    before the hold: such a file has no name left, and lines written to it
    would be nobody's. (Windows: a file with an open handle is never
    compressed, so there the question does not arise.)"""
    try:
        found = os.fstat(fd)
    except OSError:
        return None
    return None if os.name != "nt" and found.st_nlink == 0 else found


@contextmanager
def _held_alone(path: Path) -> Iterator[int | None]:
    """A descriptor to read ``path`` through, while no writer holds the
    file; None when one does (or the file is gone). Never waits."""
    try:
        fd = _windows_open(path, append=False) if os.name == "nt" else os.open(path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        yield None
        return
    try:
        if fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                yield None
                return
        yield fd
    finally:
        os.close(fd)


_maintenance_thread_lock = threading.Lock()


@contextmanager
def _maintenance(log_file: Path) -> Iterator[bool]:
    """The one lock for cutting, compressing and pruning: this process's
    threads, then the processes. Taken without waiting — False means
    somebody is at it, come back later — and through a descriptor opened
    for this call alone."""
    if not _maintenance_thread_lock.acquire(blocking=False):
        yield False
        return
    try:
        with ExitStack() as stack:
            try:   # only taking the lock may fail quietly: what the caller's work raises is the caller's
                _, held = stack.enter_context(lock_file(lock_path(log_file), timeout_s=0.0))
            except OSError:
                held = False
            yield held
    finally:
        _maintenance_thread_lock.release()


@dataclass(frozen=True)
class RetentionState:
    """Whether compressed archive limits are positively known, their values, and why not."""

    days: int | None
    max_mb: int | None
    known: bool
    source: str = "unknown"     # "new_install" | "default" | "stored" | "uninitialized" | "unknown"
    reason: str = ""

    @property
    def limits(self) -> tuple[int, int] | None:
        if not self.known or self.days is None or self.max_mb is None:
            return None
        return (self.days, self.max_mb)


@dataclass(frozen=True)
class RetentionSource:
    """Live source of archive limits, consulted afresh before every deletion."""

    read: Callable[[], RetentionState]
    guard: Callable[[], AbstractContextManager[bool]] | None = None
    read_locked: Callable[[], RetentionState] | None = None


class FileKeptChanging(OSError):
    """The live file was cut under every try to open and hold it."""


class ArchivingFileHandler(logging.Handler):
    """The log file: a line is one append; a full file is cut into an archive."""

    def __init__(self, path: Path | str, *, max_bytes: int = FILE_BYTES) -> None:
        super().__init__()
        self.path = Path(path)
        self.max_bytes = max_bytes
        # No limit until the settings are read (configure_retention): the handler exists from the
        # import of the server, before anybody knows what the operator chose, and a default
        # that deletes must not act in that gap. Compression needs no setting and goes on.
        self._retention_lock = threading.RLock()
        self._retention_gen = 0
        self.max_days, self.max_mb, self.limits_known = 0, 0, False
        self.limit_state = RetentionState(None, None, False, source="uninitialized", reason="settings not loaded yet")
        self._limit_source: RetentionSource | None = None
        self._fd: int | None = None
        self._file: tuple[int, int] | None = None   # the open file's number
        self._wake = threading.Event()
        self._stopped = False
        self._keeper: threading.Thread | None = None
        self.dropped = 0        # lines that went to stderr instead of the file
        self.cut_failures = 0   # times cutting the full file failed after a line was written
        try:
            self._reopen()
        except FileKeptChanging:
            pass   # the first line opens it; a folder that cannot be written still raises

    # -- writing ------------------------------------------------------------

    def emit(self, record: logging.LogRecord) -> None:
        try:
            line = self.format(record) + "\n"
        except Exception:  # noqa: BLE001 — logging must not raise into the caller
            self.handleError(record)
            return
        try:
            self._append(line.encode("utf-8", "replace"))
        except Exception as exc:  # noqa: BLE001 — as above; the line is not lost without a word
            self._drop(line, exc)

    def _cut_failed(self, why: BaseException) -> None:
        """Cutting the file, or opening the new one, failed after a line
        was written: counted apart from the lines not taken, and said on
        stderr without the line (it is in the file)."""
        self.cut_failures += 1
        try:
            sys.stderr.write(redact(f"sp.log: cutting the full file failed ({type(why).__name__}: {why}); the line is written\n"))
        except Exception:  # noqa: BLE001 — stderr closed or broken: the count stays
            pass

    def _drop(self, line: str, why: BaseException) -> None:
        """A line the file did not take: counted, and written to stderr
        (masked once more) — by a plain write, not through logging."""
        self.dropped += 1
        try:
            sys.stderr.write(redact(f"sp.log did not take a line ({type(why).__name__}: {why}): {line}"))
        except Exception:  # noqa: BLE001 — stderr closed or broken: the count stays
            pass

    def _append(self, data: bytes) -> None:
        size = self._live_size()
        _stage("checked")   # the file can be cut between the check and the write: the line stays in the archive
        assert self._fd is not None
        done = os.write(self._fd, data)
        while done < len(data):   # the system took a part (a disk filling up): the rest follows
            done += os.write(self._fd, data[done:])
        # The line is in the file from here on: what cutting the full file raises is a
        # failure of maintenance, never a line that was not taken.
        if self.max_bytes and size + len(data) >= self.max_bytes:
            try:
                self._cut()
            except Exception as exc:  # noqa: BLE001 — the next line opens the file anew
                self._cut_failed(exc)

    def _live_size(self) -> int:
        """The live file's size, after making sure the open file is the live one."""
        from .file_safety import file_number

        try:
            now = os.stat(self.path)
        except OSError:
            now = None
        if self._fd is None or now is None or file_number(now) != self._file:
            self._reopen()
            assert self._fd is not None
            return os.fstat(self._fd).st_size
        return now.st_size

    def _reopen(self) -> None:
        """Open the live file and hold it. A try fails only when another
        process cut the file between this one's opening and holding it.
        The last try settles for a file that was cut but still has its
        name: held, it cannot be compressed, and a line written there
        stays (the next line looks for the live file again). When even
        that fails — cut, compressed and removed in the gap, every time —
        ``FileKeptChanging``. Never waits for anybody."""
        self._close_fd()
        for attempt in range(_REOPEN_TRIES):
            if self._open_held(cut_will_do=attempt == _REOPEN_TRIES - 1):
                return
        raise FileKeptChanging(f"cannot open {self.path} for appending: it was cut on each of {_REOPEN_TRIES} tries")

    def _open_held(self, *, cut_will_do: bool) -> bool:
        from .file_safety import file_number

        fd = _open_append(self.path)
        _stage("opened")   # opening and holding are two steps: the file can be cut, compressed and removed between them
        if _hold_shared(fd):
            found = self._still_live(fd)
            if found is None and cut_will_do:
                found = _still_named(fd)
            if found is not None:
                self._fd, self._file = fd, file_number(found)
                return True
        os.close(fd)   # cut, and compressed or being compressed: the path names a new file by now
        return False

    def _still_live(self, fd: int) -> os.stat_result | None:
        """The file behind ``fd``, when it is the one the log's path names
        now. Asked while holding it: from here on nobody compresses it, so
        a file that passes takes lines that stay. One that was cut before
        the hold — removed already, or about to be compressed — does not."""
        from .file_safety import file_number

        try:
            named = os.stat(self.path)
        except OSError:
            return None
        found = _still_named(fd)
        return found if found is not None and file_number(found) == file_number(named) else None

    def _close_fd(self) -> None:
        fd, self._fd, self._file = self._fd, None, None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    # -- cutting ------------------------------------------------------------

    def _cut(self) -> None:
        """Rename the full live file into an archive. Skipped when somebody
        else is at maintenance, or cut it already; the next line tries again."""
        from .file_safety import file_number

        with _maintenance(self.path) as held:
            if not held:
                return
            try:
                now = os.stat(self.path)
            except OSError:
                return
            if file_number(now) != self._file or now.st_size < self.max_bytes:
                return
            # Not the patient replace: a line being written never waits. A cut that
            # Windows refuses (a reader has the file open without sharing) is tried
            # again at the next line.
            try:
                os.replace(self.path, _archive_path(self.path))
            except OSError:
                return
            _stage("cut")
        self._reopen()
        self._wake.set()

    # -- keeping ------------------------------------------------------------

    def start_keeper(self) -> None:
        """The thread that compresses what was cut and prunes by the limits."""
        if self._keeper is None:
            self._keeper = threading.Thread(target=self._keep, name="sp-log-archive", daemon=True)
            self._keeper.start()

    def _keep(self) -> None:
        while not self._stopped:
            try:
                self.tick()
            except Exception as exc:  # noqa: BLE001 — the keeper must outlive one bad pass
                sys.stderr.write(f"sp.log archive pass failed: {exc!r}\n")
            self._wake.wait(ARCHIVE_TICK_S)
            self._wake.clear()

    def _apply_state_locked(self, state: RetentionState) -> RetentionState:
        if state.known and state.days is not None and state.max_mb is not None:
            days, max_mb = max(0, int(state.days)), max(0, int(state.max_mb))
            normalized = RetentionState(days=days, max_mb=max_mb, known=True, source=state.source, reason="")
            self.max_days, self.max_mb, self.limits_known, self.limit_state = days, max_mb, True, normalized
            return normalized
        unknown = RetentionState(None, None, False, source=state.source, reason=state.reason)
        self.max_days, self.max_mb, self.limits_known, self.limit_state = 0, 0, False, unknown
        return unknown

    def current_retention_state(self) -> RetentionState:
        with self._retention_lock:
            return self.limit_state

    @contextmanager
    def _prune_guard(self, gen: int, source: RetentionSource | None) -> Iterator[bool]:
        """Hold ``_retention_lock`` (and the source's file lock) across the final check and unlink.

        If retention changed or was forgotten since this pass began (``_retention_gen != gen``),
        cancel the stale pass without reading the old source or mutating ``limit_state``."""
        with self._retention_lock:
            if self._retention_gen != gen or self._limit_source is not source:
                yield False
                return
            if source is not None and source.guard is not None:
                with source.guard() as clear:
                    yield clear
            else:
                yield True

    def tick(self) -> dict[str, int]:
        """One pass: let go of a file another process cut, then compress and prune."""
        self.acquire()
        try:
            if not self._stopped:
                self._live_size()
        except OSError:
            pass
        finally:
            self.release()
        with self._retention_lock:
            gen = self._retention_gen
            source = self._limit_source
            static_known = self.limits_known
            static_days, static_mb = self.max_days, self.max_mb
        if source is not None:
            fresh = source.read()
            with self._retention_lock:
                if self._retention_gen != gen or self._limit_source is not source:
                    return keep_archives(self.path, max_days=0, max_mb=0)
                state = self._apply_state_locked(fresh)
            if not state.known:
                return keep_archives(self.path, max_days=0, max_mb=0)
            read_for_prune = source.read_locked or source.read

            def check_source_locked() -> tuple[int, int] | None:
                if self._retention_gen != gen or self._limit_source is not source:
                    return None
                return self._apply_state_locked(read_for_prune()).limits

            return keep_archives(
                self.path,
                max_days=state.days or 0,
                max_mb=state.max_mb or 0,
                check_limits=check_source_locked,
                guard=lambda: self._prune_guard(gen, source),
            )
        if not static_known:
            return keep_archives(self.path, max_days=0, max_mb=0)

        def check_static_locked() -> tuple[int, int] | None:
            if self._retention_gen != gen or self._limit_source is not None or not self.limits_known:
                return None
            return (self.max_days, self.max_mb)

        return keep_archives(
            self.path,
            max_days=static_days,
            max_mb=static_mb,
            check_limits=check_static_locked,
            guard=lambda: self._prune_guard(gen, None),
        )

    def set_retention(self, *, max_days: int, max_mb: int) -> None:
        with self._retention_lock:
            self._retention_gen += 1
            self._limit_source = None
            self._apply_state_locked(RetentionState(days=max_days, max_mb=max_mb, known=True, source="stored"))
        self._wake.set()

    def set_retention_state(self, state: RetentionState) -> RetentionState:
        with self._retention_lock:
            self._retention_gen += 1
            self._limit_source = None
            applied = self._apply_state_locked(state)
        if applied.known:
            self._wake.set()
        return applied

    def set_retention_source(self, source: RetentionSource) -> RetentionState:
        with self._retention_lock:
            self._retention_gen += 1
            self._limit_source = source
            state = self._apply_state_locked(source.read())
        self._wake.set()
        return state

    def refresh_retention(self) -> RetentionState | None:
        """Re-read the currently installed retention source (if any) without changing ownership.

        Takes no path or source argument: callers outside the data-root owner can only signal
        that settings changed, never install or restore an earlier data root's source."""
        with self._retention_lock:
            source = self._limit_source
            if source is None:
                return None
            self._retention_gen += 1
            state = self._apply_state_locked(source.read())
        self._wake.set()
        return state

    def forget_retention(self, *, reason: str = "settings not loaded yet", source: str = "uninitialized") -> None:
        """The limits are not known any more (before start, mid-swap, or unreadable settings): remove nothing."""
        with self._retention_lock:
            self._retention_gen += 1
            self._limit_source = None
            self._apply_state_locked(RetentionState(None, None, False, source=source, reason=reason))

    def close(self) -> None:
        self.acquire()
        try:
            self._stopped = True
            self._close_fd()
        finally:
            self.release()
        self._wake.set()
        super().close()


def _compress(fd: int, target: Path) -> None:
    """Write ``target`` (.gz) from the archive read through ``fd``, by way
    of a ``.tmp`` and a rename."""
    temp = target.with_name(target.name + ".tmp")
    size = 0
    with open(temp, "wb") as raw:
        with gzip.GzipFile(fileobj=raw, mode="wb", compresslevel=ARCHIVE_GZIP_LEVEL, mtime=0) as packed:
            while chunk := os.read(fd, _COPY_BYTES):
                packed.write(chunk)
                size += len(chunk)
        raw.flush()
        os.fsync(raw.fileno())
    _stage("compressed")
    if size != os.fstat(fd).st_size:   # held alone, so nobody can have appended: a guard, not a case
        temp.unlink(missing_ok=True)
        return
    replace_file(temp, target)   # patient on Windows: a scan of the file just written
    _stage("published")


def _same_lines(fd: int, packed: Path) -> bool:
    """Does the compressed file hold exactly the bytes of the plain one?"""
    try:
        with gzip.open(packed, "rb") as stream:
            while True:
                mine, theirs = os.read(fd, _COPY_BYTES), stream.read(_COPY_BYTES)
                if mine != theirs:
                    return False
                if not mine:
                    return True
    except (OSError, EOFError, zlib.error):
        return False


def keep_archives(
    log_file: Path | str,
    *,
    max_days: int = 0,
    max_mb: int = 0,
    now: float | None = None,
    check_limits: Callable[[], tuple[int, int] | None] | None = None,
    guard: Callable[[], AbstractContextManager[bool]] | None = None,
) -> dict[str, int]:
    """One maintenance pass over the archives of ``log_file``, under the
    maintenance lock (nothing is done when it is taken): clear what a killed
    pass left, compress every cut file no writer holds any more, then prune
    compressed archives by the operator's limits — the oldest first, none
    at all while both limits are 0. Answers what it did."""
    live = Path(log_file)
    done = {"compressed": 0, "waiting": 0, "pruned": 0, "busy": 0, "differ": 0}
    with _maintenance(live) as held:
        if not held:
            done["busy"] = 1
            return done
        archive, unfinished = server_log_patterns(live)
        try:
            names = [entry.name for entry in live.parent.iterdir()]
        except OSError:
            return done
        for name in sorted(n for n in names if unfinished.match(n)):
            # ours to clear: only a holder of this lock writes one
            (live.parent / name).unlink(missing_ok=True)
        plain_archives: list[tuple[tuple[str, int, int], str]] = []
        for name in names:
            found = archive.match(name)
            if not found or found.group(2):
                continue
            order = server_log_archive_key(live, name, pattern=archive)
            if order is not None:
                plain_archives.append((order, name))
        plain_archives.sort()
        for _, name in plain_archives:
            plain, packed = live.parent / name, live.parent / (name + ".gz")
            gone = False
            with _held_alone(plain) as fd:
                if fd is None:
                    done["waiting"] += 1   # a writer still holds it: its lines are safe where they are
                    continue
                # A pass killed after the .gz was published left both. Either way the plain
                # file goes only once the compressed one, read back, holds the same bytes;
                # a pair that differs is left as it is (readers take the plain one).
                if not packed.exists():
                    _compress(fd, packed)
                    os.lseek(fd, 0, os.SEEK_SET)
                whole = packed.exists() and _same_lines(fd, packed)
                if not whole:
                    done["differ"] += 1
                if whole and os.name != "nt":
                    plain.unlink(missing_ok=True)   # still held alone: nobody appended in between
                    gone = True
            if whole and not gone:   # pragma: no cover — Windows: a file is removed once its handle is closed
                try:
                    plain.unlink()
                except OSError:
                    continue
            if whole:
                _stage("removed")
                done["compressed"] += 1
        done["pruned"] = _prune(
            live,
            max_days,
            max_mb,
            time.time() if now is None else now,
            check_limits=check_limits,
            guard=guard,
        )
    return done


def _prune(
    live: Path,
    max_days: int,
    max_mb: int,
    now: float,
    *,
    check_limits: Callable[[], tuple[int, int] | None] | None = None,
    guard: Callable[[], AbstractContextManager[bool]] | None = None,
) -> int:
    """Remove compressed archives past the limits, the oldest first. Called
    under the maintenance lock. A compressed file whose plain one is still
    there is not an archive yet — a writer holds the plain one, or the two
    differ — and is neither removed nor counted. The size limit never takes
    the newest archive: a limit smaller than one archive still leaves the
    last of the history. The files of the old rotation (``sp.log.1`` …) are
    not archives: never removed here and not counted.

    When ``check_limits`` is supplied, limits are re-read right before every
    ``unlink`` while holding ``guard`` (the retention lock and the settings
    file lock shared with ``edit_json``): a stale source, an unknown limit, a
    limit lowered to keep the archive, or a busy settings lock stops removal."""
    if max_days <= 0 and max_mb <= 0:
        return 0
    packed = _packed(live)
    total, removed = sum(size for _, size, _ in packed), 0
    for at, (when, size, path) in enumerate(packed):
        too_old = max_days > 0 and now - when > max_days * _DAY_S
        too_much = max_mb > 0 and total > max_mb * 1024 * 1024 and at < len(packed) - 1
        if not (too_old or too_much):
            break
        _stage("before_prune_unlink")
        with (guard() if guard is not None else nullcontext(True)) as clear:
            if not clear:
                break
            if check_limits is not None:
                fresh = check_limits()
                if fresh is None:
                    break
                max_days, max_mb = fresh
                too_old = max_days > 0 and now - when > max_days * _DAY_S
                too_much = max_mb > 0 and total > max_mb * 1024 * 1024 and at < len(packed) - 1
                if not (too_old or too_much):
                    break
            try:
                path.unlink()
            except OSError:
                break   # the oldest first, strictly: one that cannot go now is not passed over for a newer one
        total -= size
        removed += 1
    return removed


def _packed(live: Path) -> list[tuple[float, int, Path]]:
    """The compressed archives of ``live`` the limits are about, as (cut at, bytes, file), oldest first.

    Order comes strictly from ``server_log_archive_key`` ``(stamp, pid, seq)``,
    never from file size or lexicographic filename; ``when`` and ``st_size``
    are used only to test whether an archive exceeds the age or size cap."""
    archive, _ = server_log_patterns(live)
    keyed: list[tuple[tuple[str, int, int], str, float, int, Path]] = []
    try:
        entries = list(live.parent.iterdir())
    except OSError:
        return []
    for entry in entries:
        found = archive.match(entry.name)
        if not found or not found.group(2):
            continue
        if entry.with_name(entry.name[:-len(found.group(2))]).exists():
            continue
        order = server_log_archive_key(live, entry.name, pattern=archive)
        if order is None:
            continue
        try:
            when = datetime.strptime(order[0], "%Y%m%dT%H%M%S.%fZ").replace(tzinfo=timezone.utc).timestamp()
            keyed.append((order, entry.name, when, entry.stat().st_size, entry))
        except (OSError, ValueError):
            continue
    keyed.sort(key=lambda item: (item[0], item[1]))
    return [(when, size, entry) for _, _, when, size, entry in keyed]


#: Every file of the log, oldest first: the one list all readers use (hookshared has it,
#: so the report run by path, without the package, reads the same files).
log_files = server_log_files

_FILE_HANDLER: ArchivingFileHandler | None = None


def active_log_file() -> Path | None:
    """The actual path the live file handler writes to (never reconstructed by hand)."""
    if _FILE_HANDLER is not None:
        return _FILE_HANDLER.path
    return LOG_FILE


def _safe_abs_dir(p: Path) -> Path:
    """Return the absolute path of directory ``p``, resolving symlinks when
    possible and falling back to ``os.path.abspath`` on symlink loops or OSError."""
    try:
        return p.resolve()
    except (OSError, RuntimeError):
        return Path(os.path.abspath(p))


def active_log_place() -> tuple[Path | None, str]:
    """(folder, source) where the live sp.log and its archives actually live.

    Resolves ``live.parent`` (never dereferencing ``sp.log`` itself, because
    rotation and archive listing happen in ``live.parent``) and falls back to
    ``os.path.abspath`` on symlink loops or OSError so reading never raises 500.
    ``source`` is ``"SP_LOG_DIR"`` when set by the environment variable at
    install time, ``"program"`` for the default program folder (written from
    the first second of start, before the data folder is known), or ``""``
    when file logging is off.
    """
    live = active_log_file()
    if live is None:
        return None, ""
    folder = _safe_abs_dir(live.parent)
    if LOG_ROOT_SOURCE:
        return folder, LOG_ROOT_SOURCE
    return folder, "SP_LOG_DIR" if os.environ.get("SP_LOG_DIR") else "program"


def lines_dropped() -> int:
    """Lines this process could not write to the log file (they went to stderr)."""
    return _FILE_HANDLER.dropped if _FILE_HANDLER is not None else 0


def cut_failures() -> int:
    """Times this process failed to cut the full file after writing a line (the line is in the file)."""
    return _FILE_HANDLER.cut_failures if _FILE_HANDLER is not None else 0


def retention() -> tuple[int, int] | None:
    """(days, megabytes) the archives are kept by now, 0 for no limit; None while
    the limits are not known (not read yet, or the settings could not be read):
    nothing is removed then."""
    if _FILE_HANDLER is None:
        return None
    return _FILE_HANDLER.current_retention_state().limits


def retention_state() -> RetentionState | None:
    """Current RetentionState of the installed file handler, or None if no file handler."""
    return _FILE_HANDLER.current_retention_state() if _FILE_HANDLER is not None else None


def archives_counted(log_file: Path | str) -> tuple[int, int]:
    """(how many, bytes) of the archives the size limit counts: the compressed ones, by the
    list the pruning itself walks. Not the files cut and not yet compressed, not the old rotation's."""
    packed = _packed(Path(log_file))
    return len(packed), sum(size for _, size, _ in packed)


def refresh_retention() -> None:
    """Signal that settings may have changed: re-read the active retention source, if any.

    Takes no path or source argument by design, so a stale request can never replace the
    active data root's retention source."""
    if _FILE_HANDLER is None:
        return
    _FILE_HANDLER.refresh_retention()


def configure_retention(
    limits: RetentionSource | RetentionState | tuple[int, int] | None,
    *,
    reason: str = "settings not loaded yet",
) -> None:
    """Configure archive retention on the installed handler.

    Production callers pass ``app_settings.server_log_limit_source(data_root)`` so
    limits are re-read afresh before every deletion, or ``None`` during startup,
    data-root switches and shutdown so nothing is removed while unknown."""
    if _FILE_HANDLER is None:
        return
    if limits is None:
        _FILE_HANDLER.forget_retention(reason=reason)
    elif isinstance(limits, RetentionSource):
        _FILE_HANDLER.set_retention_source(limits)
    elif isinstance(limits, RetentionState):
        if limits.known and limits.limits is not None:
            _FILE_HANDLER.set_retention_state(limits)
        else:
            _FILE_HANDLER.forget_retention(reason=limits.reason or reason, source=limits.source)
    else:
        _FILE_HANDLER.set_retention(max_days=limits[0], max_mb=limits[1])

#: The memory line goes to the log this often, and warns past these.
MEMORY_EVERY_S = 300
MEMORY_HIGH_MB = 1024
MEMORY_JUMP_MB = 300
_last_rss = 0.0


def memory_info() -> Any:
    """This process's memory in bytes, as psutil gives it: ``rss`` and ``vms``, on Windows ``peak_wset`` too."""
    import psutil
    return psutil.Process().memory_info()


def process_memory() -> dict[str, Any]:
    """This process: memory now and at its peak, threads, open files — on
    Linux, macOS and Windows (psutil; the peak from the OS's own count)."""
    out: dict[str, Any] = {"rss_mb": 0.0, "peak_mb": 0.0, "threads": 0, "open_files": 0}
    try:
        import psutil
        mi, p = memory_info(), psutil.Process()
        out["rss_mb"] = round(mi.rss / 1048576, 1)
        out["peak_mb"] = round(getattr(mi, "peak_wset", 0) / 1048576, 1)     # Windows
        out["threads"] = p.num_threads()
        out["open_files"] = p.num_handles() if hasattr(p, "num_handles") else p.num_fds()  # pyright: ignore[reportAttributeAccessIssue] — Windows only
    except Exception:  # noqa: BLE001 — a count we cannot read stays 0
        pass
    if not out["peak_mb"]:
        try:
            import resource
            peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss     # KB on Linux, bytes on macOS
            out["peak_mb"] = round(peak / 1048576 if sys.platform == "darwin" else peak / 1024, 1)
        except Exception:  # noqa: BLE001
            pass
    # Read a moment apart, the peak can come out a hair under the reading now.
    out["peak_mb"] = max(out["peak_mb"], out["rss_mb"])
    return out


RESOURCE_EVERY_S = 60
# Minimum total growth over two consecutive increases.
RESOURCE_GROWTH = {"threads": 8, "open_files": 8, "child_processes": 4, "asyncio_tasks": 8, "rss_mb": 64}


#: The names the server and the libraries it runs on give their threads, without the numbers in them.
_THREAD_NAME = re.compile(r"sp-sysmon|sp-ultralog|sp(?:-[a-z]+)+|MainThread|asyncio|uvloop|AnyIO(?: worker thread)?"
                          r"|ThreadPoolExecutor|pty|Thread")
#: What a ``resources`` record counts together; any other thread is ``other`` there.
_THREAD_GROUPS = {"pty": "pty", "asyncio": "asyncio", "AnyIO": "AnyIO", "AnyIO worker thread": "AnyIO", "Thread": "Thread",
                  "ThreadPoolExecutor": "Thread", "MainThread": "MainThread", "sp-sysmon": "sysmon", "sp-ultralog": "ultra"}


def thread_name(name: str) -> str:
    """Which of the known threads this is, for every record that names threads: the ``snapshot`` has a row under this
    name, ``resources`` a count of its group. A name nobody here gives is ``other``."""
    known = _THREAD_NAME.match(name)
    return known[0] if known is not None else "other"


def resource_sample(asyncio_tasks: int) -> dict[str, Any]:
    import psutil

    sample = process_memory()
    groups = Counter(_THREAD_GROUPS.get(thread_name(t.name), "other") for t in threading.enumerate())
    try:
        children = len(psutil.Process().children())
    except psutil.Error:
        children = None
    sample.update(sampled_at=time.time(), python_threads=dict(groups), child_processes=children,
                  asyncio_tasks=asyncio_tasks)
    return sample


def record_resources(history: deque, sample: dict[str, Any]) -> None:
    from . import ultralog

    history.append(sample)
    growing = []
    if len(history) == 3:
        for key, threshold in RESOURCE_GROWTH.items():
            first, mid, last = (row[key] for row in history)
            if None not in (first, mid, last) and first < mid < last and last - first >= threshold:
                growing.append(key)
    logging.getLogger("sp.resources").log(logging.WARNING if growing else logging.INFO,
                                          "server resources", extra={**sample, "growing": growing})
    ultralog.emit("resources", source="server_minute", **sample, growing=growing)


def thread_stacks() -> list[dict[str, Any]]:
    """Code locations in this interpreter. Keep source text, locals and absolute paths out."""
    names = {t.ident: t.name for t in threading.enumerate()}
    rows = []
    for ident, frame in sys._current_frames().items():
        stack = []
        while frame is not None:
            stack.append({"file": os.path.basename(frame.f_code.co_filename),
                          "line": frame.f_lineno, "function": frame.f_code.co_name})
            frame = frame.f_back
        rows.append({"id": ident, "name": names.get(ident, "unknown"), "stack": stack})
    return rows


def note_memory() -> dict[str, Any]:
    """One line in the log with the process's memory: kept in the rotating
    file, so a report after a restart still has the hours before it. A
    warning when it is high or jumped since the last line."""
    global _last_rss
    m = process_memory()
    jump = m["rss_mb"] - _last_rss if _last_rss else 0.0
    why = ("high" if m["rss_mb"] >= MEMORY_HIGH_MB else "jump" if jump >= MEMORY_JUMP_MB else None)
    logging.getLogger("sp.memory").log(
        logging.WARNING if why else logging.INFO,
        f"memory {m['rss_mb']:.0f} MB, peak {m['peak_mb']:.0f} MB" + (f" (+{jump:.0f} MB)" if why == "jump" else ""),
        extra={**m, **({"why": why} if why else {})},
    )
    from . import ultralog
    if ultralog.enabled():
        try:
            import psutil
        except ImportError:
            ultralog.emit("resources", **m)
        else:
            try:
                process = psutil.Process()
                cpu = process.cpu_times()
                ultralog.emit("resources", **m, cpu_user_s=cpu.user, cpu_system_s=cpu.system,
                              system_cpu_pct=psutil.cpu_percent())
            except (OSError, psutil.Error):
                ultralog.emit("resources", **m)
    _last_rss = m["rss_mb"]
    return m


def log_dir() -> Path:
    """Where the file goes: SP_LOG_DIR, else .sp beside the repo (the
    launcher's state folder; .merkhet when only the old one exists)."""
    env = os.environ.get("SP_LOG_DIR")
    if env:
        return Path(env).expanduser()
    root = Path(__file__).resolve().parents[2]
    if os.environ.get("SP_SANDBOX") == "1":
        # A test server (the browser tests, a measurement) keeps its own log:
        # it filled the operator's with its starts and its slow requests.
        return root / ".sp" / "sandbox"
    old = root / ".merkhet"
    return old if old.is_dir() and not (root / ".sp").exists() else root / ".sp"


def _validate_traversal(path: Path) -> None:
    """Ensure every component crossed by '..' resolves to an existing directory.

    POSIX kernels enforce this in mkdir()/stat(); Win32 lexically collapses
    'loop\\..\\other' before hitting NTFS, so checking each component preceding
    '..' gives identical behaviour on Linux, macOS and Windows.
    """
    if ".." not in path.parts:
        return
    if path.anchor:
        cur = Path(path.anchor)
        parts = path.parts[1:]
    else:
        cur = Path(os.getcwd())
        parts = path.parts
    for part in parts:
        if part == ".":
            continue
        if part == "..":
            st = os.stat(cur)
            if not stat.S_ISDIR(st.st_mode):
                raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), str(cur))
            cur = cur.resolve(strict=True).parent
        else:
            cur = cur / part


def install(*, file: bool = True) -> None:
    """Wire the root logger once: the ring, the archiving file, warnings to
    stdout. On repeat, also protect any handlers Uvicorn has set up since."""
    global LOG_FILE, LOG_ROOT_SOURCE, _FILE_HANDLER
    protect_uvicorn_logs()
    root = logging.getLogger()
    if any(getattr(h, "_sp_logbook", False) for h in root.handlers):
        return
    RING._sp_logbook = True  # type: ignore[attr-defined]
    RING.setLevel(logging.INFO)
    root.addHandler(RING)

    out = logging.StreamHandler(sys.stdout)
    out.setFormatter(JsonFormatter())
    out.setLevel(logging.WARNING)
    out._sp_logbook = True  # type: ignore[attr-defined]
    root.addHandler(out)

    if file:
        try:
            source = "SP_LOG_DIR" if os.environ.get("SP_LOG_DIR") else "program"
            d = log_dir()
            _validate_traversal(d)
            d.mkdir(parents=True, exist_ok=True)
            # Resolve strictly ONLY after traversal validation and mkdir accepted
            # the raw path, so relative paths become absolute without lexically
            # collapsing unresolvable components like loop/../other on any OS.
            d = d.resolve(strict=True)
            LOG_FILE = d / "sp.log"
            fh = ArchivingFileHandler(LOG_FILE)
            fh.setFormatter(JsonFormatter())
            fh.setLevel(logging.INFO)
            fh._sp_logbook = True  # type: ignore[attr-defined]
            root.addHandler(fh)
            fh.start_keeper()
            _FILE_HANDLER = fh
            LOG_ROOT_SOURCE = source
        except (OSError, RuntimeError) as exc:
            _FILE_HANDLER = None
            LOG_FILE = None
            LOG_ROOT_SOURCE = ""
            root.warning("log file not writable (%s) — logging to memory and stdout", exc)
    root.setLevel(logging.INFO)
    # uvicorn writes its own access line per request; the server's "req"
    # line says the same with the time it took, so the second one is noise.
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)


# ---------------------------------------------------------------------------
# Reading it back
# ---------------------------------------------------------------------------


def _pct(values: list[int], q: float) -> int:
    if not values:
        return 0
    s = sorted(values)
    return int(s[min(len(s) - 1, int(len(s) * q))])


def stats(records: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """The ring summed up: requests by path shape, rebuilds, errors."""
    rows = RING.snapshot() if records is None else records
    by_path: dict[str, dict[str, Any]] = {}
    rebuild_ms: list[int] = []
    errors = 0
    warnings = 0
    slow = 0
    requests = 0
    first_ts = rows[0]["ts"] if rows else time.time()
    for r in rows:
        lvl = r.get("level")
        if lvl == "ERROR" or lvl == "CRITICAL":
            errors += 1
        elif lvl == "WARNING":
            warnings += 1
        msg = str(r.get("msg") or "")
        if msg == "req" and r.get("path"):
            requests += 1
            ms = int(r.get("ms") or 0)
            if ms >= SLOW_REQUEST_MS:
                slow += 1
            key = f"{r.get('method', 'GET')} {shape(str(r['path']))}"
            b = by_path.setdefault(key, {"path": key, "n": 0, "ms": [], "errors": 0})
            b["n"] += 1
            b["ms"].append(ms)
            if int(r.get("status") or 0) >= 500:
                b["errors"] += 1
        elif msg.startswith("views rebuilt") and r.get("ms") is not None:
            rebuild_ms.append(int(r["ms"]))
    paths = [
        {
            "path": b["path"], "n": b["n"], "p50_ms": _pct(b["ms"], 0.5),
            "max_ms": max(b["ms"]) if b["ms"] else 0, "total_ms": sum(b["ms"]),
            "errors": b["errors"],
        }
        for b in by_path.values()
    ]
    paths.sort(key=lambda p: (-p["total_ms"], p["path"]))
    return {
        "since": first_ts,
        "records_n": len(rows),
        "requests": {"n": requests, "slow_n": slow, "by_path": paths[:40]},
        "rebuilds": {
            "n": len(rebuild_ms), "p50_ms": _pct(rebuild_ms, 0.5),
            "max_ms": max(rebuild_ms) if rebuild_ms else 0,
            "last_ms": rebuild_ms[-1] if rebuild_ms else 0,
        },
        "errors_n": errors,
        "warnings_n": warnings,
    }


def _when(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def line(r: dict[str, Any]) -> str:
    """One record as one plain line."""
    parts = [_when(r["ts"]), f"{r['level']:<7}", r.get("logger", "")]
    if r.get("msg") == "req" and r.get("path"):
        parts.append(f"{r.get('method', '')} {r.get('path', '')} → {r.get('status', '')} in {r.get('ms', 0)} ms")
    else:
        parts.append(str(r.get("msg", "")))
        if r.get("ms") is not None:
            parts.append(f"({r['ms']} ms)")
        if r.get("why"):
            parts.append(f"— {r['why']}")
    if r.get("exc"):
        parts.append(f"| {r['exc']}")
    return " ".join(str(p) for p in parts)


def text(summary: dict[str, Any], tail: list[dict[str, Any]]) -> str:
    """The health page as plain text — what the operator copies for an AI."""
    s = summary
    ultra_lines: list[str] = []
    if ultra := s.get("ultra_log"):
        from .ultralog import describe
        ultra_lines.append(describe(ultra))
    folder_lines: list[str] = []
    if s.get("log_root"):
        src = s.get("log_root_source")
        folder_lines.append(f"log folder: {s['log_root']}" + (f" ({src})" if src else ""))
    out = [
        "# Slightly Parallel health",
        f"generated: {_when(time.time())}",
        f"server started: {_when(s['started_at'])}  (up {int(s['uptime_s'] // 60)} min)",
        f"data root: {s['data_root']}",
        f"log file: {s.get('log_file') or 'none'} ({s.get('log_file_bytes', 0)} bytes)",
        *folder_lines,
        *ultra_lines,
        f"views: age {s['view_age_ms']} ms, load errors {len(s['load_errors'])}",
        f"memory: rss {s.get('rss_mb', 0)} MB, peak {s.get('peak_mb', 0)} MB, threads {s.get('threads', 0)}, open files {s.get('open_files', 0)}",
        "",
        "## Rebuilds",
        f"count {s['rebuilds']['n']}, p50 {s['rebuilds']['p50_ms']} ms, "
        f"max {s['rebuilds']['max_ms']} ms, last {s['rebuilds']['last_ms']} ms",
        "",
        f"## Requests (last {s['records_n']} log lines, since {_when(s['since'])})",
        f"count {s['requests']['n']}, slow (>= {SLOW_REQUEST_MS} ms) {s['requests']['slow_n']}, "
        f"warnings {s['warnings_n']}, errors {s['errors_n']}",
        "",
        f"{'n':>6} {'p50 ms':>7} {'max ms':>7} {'errors':>6}  path",
    ]
    for p in s["requests"]["by_path"]:
        out.append(f"{p['n']:>6} {p['p50_ms']:>7} {p['max_ms']:>7} {p['errors']:>6}  {p['path']}")
    if s["load_errors"]:
        out += ["", "## Load errors"]
        for e in s["load_errors"]:
            out.append(f"- {e.get('file')} [{e.get('stage')}]: {e.get('error')}")
    out += ["", f"## Log tail ({len(tail)} lines)"]
    out += [line(r) for r in tail]
    return "\n".join(out) + "\n"
