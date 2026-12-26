"""Files the server opens again although nothing in them changed, for the ultra-log (``reread`` records).

Only while the ultra-log is on. ``open`` is replaced then, as ``subprocess.Popen`` is (ultralog.py): it opens the file as
ever, and when that was for reading it looks at the size and the time of what it has just opened. The first open of a
file is an open; one that finds the size and the time of the open before, whoever made that, is an unchanged open too.
An open counts for the work that made it (request_profile.py), by its owner.

A row has no more of a name than ``name_told`` gives, as the index names the watcher's files. Not seen: ``os.open``, files that a library reads by itself
(DuckDB) or another program does (git), and code that took hold of ``open`` before. Not counted: empty files, and what
the ultra-log's own writer reads.
"""
from __future__ import annotations

import builtins
import functools
import io
import logging
import os
import stat
import threading
import time
from _io import open as _built_in_open      # io.open itself can be somebody's patch by now
from typing import Any

from . import logbook, request_profile, ultralog
from .ultraindex_schema import name_told

SCHEMA = 1
#: Files remembered, by the time of their last open.
SEEN_MAX = 50_000
ROWS_MAX = 200
#: The kernel's own files: each has 4096 bytes and an old time whatever is in it now.
_KERNEL_DEVICES = {os.stat("/sys").st_dev} if os.path.isdir("/sys") and os.path.ismount("/sys") else set()
log = logging.getLogger("sp.rereads")


class _Row:
    __slots__ = ("opens", "unchanged", "bytes", "files")

    def __init__(self) -> None:
        self.opens = self.unchanged = self.bytes = 0
        self.files: set[tuple[int, int]] = set()        # of the unchanged opens


class Opens:
    """What was opened while one recording lasts."""

    def __init__(self, recorder: ultralog.Recorder) -> None:
        self.recorder, self._writer = recorder, recorder._worker.ident
        # Taken again by the same thread when a collection inside it ends an object that opens a file.
        self._lock = threading.RLock()
        # Device and inode, and the size and time it had; the longest unused first.
        self._seen: dict[tuple[int, int], tuple[int, int]] = {}
        self._rows: dict[tuple[str, str], _Row] = {}
        self._since = time.monotonic()

    def note(self, file: Any, stream: Any) -> None:
        if isinstance(file, int) or threading.get_ident() == self._writer:
            return
        info = os.fstat(stream.fileno())
        # Not a pipe, a device, /proc or /sys; nor a file system that does not tell files apart.
        if not stat.S_ISREG(info.st_mode) or not info.st_size or not info.st_ino or info.st_dev in _KERNEL_DEVICES:
            return
        work = request_profile.innermost()
        owner = request_profile.owner_now(work) if work is not None and work.work else ""
        key, now = (info.st_dev, info.st_ino), (info.st_size, info.st_mtime_ns)
        of = owner, name_told(os.path.basename(os.fsdecode(file)))
        with self._lock:
            before = self._seen.pop(key, None)
            if before is None and len(self._seen) >= SEEN_MAX:
                del self._seen[next(iter(self._seen))]
            self._seen[key] = now
            row = self._rows.get(of)
            if row is None:
                row = self._rows[of] = _Row()
            row.opens += 1
            if before == now:
                row.unchanged += 1
                row.bytes += info.st_size
                row.files.add(key)

    def write(self) -> None:
        """One record of what was opened since the last one, if some of it was unchanged."""
        with self._lock:
            found, self._rows = self._rows, {}
            now = time.monotonic()
            span_s, self._since = now - self._since, now
        again = sorted(((of, row) for of, row in found.items() if row.unchanged), key=lambda item: -item[1].bytes)
        if again:
            self.recorder.emit(
                "reread", schema=SCHEMA, mono_ns=time.monotonic_ns(), started_ts=logbook.STARTED_AT, span_s=round(span_s, 3),
                rows=[{**({"work_owner": owner} if owner else {}), "file": file, "opens_count": row.opens,
                       "unchanged_opens_count": row.unchanged, "files_count": len(row.files), "unchanged_bytes": row.bytes}
                      for (owner, file), row in again[:ROWS_MAX]],
                rows_cut_count=max(0, len(again) - ROWS_MAX))


_opens: Opens | None = None


class _CountedOpen:
    """``open`` while there is somebody to count, and plainly the built-in one after that: whoever took hold of this
    object may keep it. No function, which would become a method where a class keeps ``open`` as an attribute."""

    def __call__(self, file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        stream = _built_in_open(file, mode, *args, **kwargs)
        opens = _opens
        if opens is not None and "r" in mode and "+" not in mode:
            try:
                opens.note(file, stream)
            except Exception as exc:  # noqa: BLE001 — counting must never fail the open
                # The kind only: the text of an OSError holds the path.
                logbook.warn_rarely(log, "an opened file could not be counted: " + type(exc).__name__)
        return stream


_counted_open = functools.update_wrapper(_CountedOpen(), _built_in_open)


def _replace_open(old: Any, new: Any) -> None:
    """Only where ``old`` is in place: another's patch stays."""
    for module in (builtins, io):
        if module.open is old:
            module.open = new  # type: ignore[assignment]


def start(recorder: ultralog.Recorder) -> Opens:
    global _opens
    _opens = Opens(recorder)
    _replace_open(_built_in_open, _counted_open)
    if builtins.open is not _counted_open or io.open is not _counted_open:
        log.warning("open was replaced by something else already: not every file read again is counted")
    return _opens


def stop() -> None:
    """Give ``open`` back and write what is held."""
    global _opens
    _replace_open(_counted_open, _built_in_open)
    opens, _opens = _opens, None
    if opens is not None:
        opens.write()


def _after_fork() -> None:      # the child has no writer, and maybe a lock that nobody will let go
    global _opens
    _opens = None


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)
