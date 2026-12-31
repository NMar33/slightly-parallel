"""Filesystem safety utilities for Slightly Parallel.

Parallel agents all write into the same ``projects/`` tree. Two agents
in the same project can update the
same ``meta.json`` concurrently; a naive ``open(...).write(...)`` will corrupt
it. Two more can append to ``chat.md`` at the same time and interleave lines.

This module provides the primitives that make those writes safe:

1. ``atomic_write(path, content)`` — write-to-temp + fsync + rename.
2. ``safe_read_json(path, retries=1)`` — retry on ``ENOENT`` once, so a reader
   that races the rename doesn't fail spuriously.
3. ``acquire_flock(path)`` — an exclusive lock as a context manager.
4. ``edit_json(path, change)`` — read, change and write one JSON file under
   one lock.

Cross-platform note: the lock is ``fcntl.flock`` on Linux and macOS and
``msvcrt.locking`` on the first byte on Windows; ``replace_file`` waits out
the moment Windows refuses a replace.
"""

from __future__ import annotations

import base64
import binascii
import copy
import errno
import hashlib
import json
import logging
import os
import re
import stat
import sys
import tempfile
import threading
import time
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, TypeVar, Union

# ``os.replace``, patient on Windows, and the one-try lock: the capture hook
# replaces and locks files the same way, so the one copy is in hookshared.py.
# ``own_store`` lives there too: ``diagnostics.py`` is loaded by path with no
# package (``sp.py report``) and shares ``hookshared.py`` with the server.
from . import hookshared, request_profile, ultralog
from .hookshared import DATA_BACKUP_FOLDER, GIT_BACKUP_FOLDER, is_link, lock_path, own_store, replace_file


class WindowsFile:
    """CreateFileW constants for the Windows paths in the server."""
    LIST_DIRECTORY = 0x0001
    APPEND_DATA = 0x0004
    READ_ATTRIBUTES = 0x0080
    SYNCHRONIZE = 0x00100000
    GENERIC_READ = 0x80000000
    SHARE_READ_WRITE = 0x1 | 0x2
    SHARE_ALL = SHARE_READ_WRITE | 0x4
    OPEN_EXISTING = 3
    OPEN_ALWAYS = 4
    NORMAL = 0x80
    BACKUP_SEMANTICS = 0x02000000
    OPEN_REPARSE_POINT = 0x00200000


def windows_open(path: Path, handles: ExitStack, *, access: int, share: int, disposition: int, flags: int) -> int:
    """Register the native handle for cleanup until the caller transfers ownership."""
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                  wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.CreateFileW(str(path), access, share, None, disposition, flags, None)
    if handle in (None, wintypes.HANDLE(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
    handles.callback(kernel.CloseHandle, handle)
    return handle


__all__ = [
    "WindowsFile",
    "windows_open",
    "DATA_BACKUP_FOLDER",
    "GIT_BACKUP_FOLDER",
    "atomic_write",
    "atomic_write_json",
    "safe_read_json",
    "acquire_flock",
    "edit_json",
    "given_path",
    "is_link",
    "lock_path",
    "file_number",
    "open_nofollow",
    "own_store",
    "path_touches",
    "replace_file",
    "walk_path_hops",
    "FileSafetyError",
    "APPEND_RECEIPT_GLOB",
    "APPEND_RECEIPT_SUFFIX",
    "AppendSettlement",
    "append_range_matches",
    "append_receipt_path",
    "append_receipt_target_name",
    "confirmed_append_size",
    "inspect_append_receipt",
    "settle_append_receipt",
    "write_append_receipt",
]


PathLike = Union[str, os.PathLike]

READ_RETRY_DELAY_S = 0.01
WINDOWS_READ_MAX_ATTEMPTS = 20
FILE_LOCK_TIMEOUT_S = 5.0
FILE_LOCK_POLL_INTERVAL_S = 0.01
_ReadResult = TypeVar("_ReadResult")


class FileSafetyError(OSError):
    """Raised when a filesystem-safety primitive cannot be honored."""


def open_nofollow(path: PathLike, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
    """POSIX: refuse a symlink at the final component. The caller pins ancestors."""
    return os.open(path, flags | os.O_NOFOLLOW, mode, dir_fd=dir_fd)


def file_number(found: os.stat_result) -> tuple[int, int]:
    """What tells one file from another: the device and the file's number.
    On Windows the number alone — ``stat`` and ``fstat`` spell the volume apart there."""
    return (0 if os.name == "nt" else found.st_dev, found.st_ino)


def file_stamp(path: Path, *, include_ctime: bool = False, include_device: bool = False) -> tuple[int, ...]:
    """One stat per cache check. Callers decide which errors mean missing."""
    st = path.stat()
    stamp = (st.st_size, st.st_mtime_ns, st.st_ino)
    if include_ctime:
        stamp = (*stamp, st.st_ctime_ns)
    return (*stamp, st.st_dev) if include_device else stamp   # both sides are from stat: no file_number


#: Written twice within one tick of the disk's clock, a file may keep its stamp. The coarsest
#: tick is two seconds (exFAT), so ``read_changed`` reads a file written this lately every time.
STAMP_SETTLED_S = 2.5
_kept_reads_lock = threading.Lock()
_kept_reads: dict[tuple[Path, str], tuple[tuple[int, ...], Any]] = {}


def read_changed(path: Path, what: str, load: Callable[[], _ReadResult]) -> _ReadResult:
    """``load()``, or what it gave when ``path`` had the stamp it has now. ``what`` tells apart the
    things read from one file. A missing file raises, and a failed ``load`` is not kept.

    Beside a busy thread every file call waits for the interpreter: one look at a stamp costs a
    quarter of opening and reading the file."""
    stamp = file_stamp(path, include_ctime=True)
    key = (path, what)
    with _kept_reads_lock:
        kept = _kept_reads.get(key)
    if kept and kept[0] == stamp:
        return kept[1]
    settled = time.time() - stamp[1] / 1e9 > STAMP_SETTLED_S  # Before the read: a slow one makes no file older.
    value = load()
    if settled:
        try:
            unchanged = file_stamp(path, include_ctime=True) == stamp
        except OSError:
            unchanged = False
        if unchanged:
            with _kept_reads_lock:
                if len(_kept_reads) >= 2000:
                    _kept_reads.clear()
                _kept_reads[key] = (stamp, value)
    return value


# ---------------------------------------------------------------------------
# Atomic writes
# ---------------------------------------------------------------------------


# Whether writes wait for the disk. On by default — a power cut must not
# leave a half-written ledger. SP_FSYNC=0 turns it off where nothing
# outlives the run: the test suite, which starts ~800 data roots.
DURABLE = os.environ.get("SP_FSYNC", "1") != "0"


def atomic_write(
    path: PathLike,
    content: Union[str, bytes],
    *,
    encoding: str = "utf-8",
    mode: int = 0o644,
    fsync: bool = True,
    before_replace: Callable[[], None] | None = None,
) -> None:
    """Atomically write ``content`` to ``path``.

    Writes to a sibling tempfile (same directory ⇒ same filesystem ⇒
    ``os.replace`` is atomic on POSIX), fsyncs the temp file, then renames
    it into place. Readers see either the old or new content — never a
    partial write.

    ``fsync=True`` guarantees durability on power-loss; disable for tests
    that hammer the filesystem. If supplied, ``before_replace`` may raise
    to discard the staged file before any replace attempt.
    """
    p = Path(path)
    parent = p.parent
    parent.mkdir(parents=True, exist_ok=True)

    if isinstance(content, str):
        data = content.encode(encoding)
    elif isinstance(content, (bytes, bytearray)):
        data = bytes(content)
    else:
        raise TypeError(f"content must be str or bytes, got {type(content).__name__}")

    # Cyrillic filenames: Path/os.replace/tempfile all accept unicode paths.
    fd, tmp_path = tempfile.mkstemp(
        prefix=f".{p.name}.",
        suffix=".tmp",
        dir=str(parent),
    )
    try:
        with os.fdopen(fd, "wb") as f:
            if f.write(data) != len(data):
                raise OSError(errno.EIO, "short atomic write", p)
            f.flush()
            if fsync and DURABLE:
                os.fsync(f.fileno())
        os.chmod(tmp_path, mode)
        if before_replace is None:
            replace_file(tmp_path, str(p))
        else:
            replace_file(tmp_path, str(p), before_replace=before_replace)
    except BaseException:
        # cleanup the temp on any failure (including KeyboardInterrupt)
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def write_in_place(path: PathLike, text: str | bytes, *, before_replace: Callable[[], None] | None = None) -> None:
    """Write a file of the operator's (AGENTS.md, CLAUDE.md, a tool's
    settings) atomically and as it stands: through a symlink to the file it
    names, and with the file's own permissions. Pass bytes to keep line
    endings exactly as provided.

    A plain ``atomic_write`` renames a new file over the path. Where
    CLAUDE.md is a link to AGENTS.md, that replaced the link with a copy,
    and a settings file kept private (0600) came back readable by all.
    """
    p = Path(path)
    target = Path(os.path.realpath(p)) if p.is_symlink() else p
    try:
        mode = target.stat().st_mode & 0o7777
    except OSError:
        mode = 0o644
    if isinstance(text, bytes):
        atomic_write(target, text, mode=mode, before_replace=before_replace)
        return
    # The file's own line ends: text read in Python came in with \n, and a
    # CRLF file written back as LF showed every line changed in git.
    try:
        with open(target, "rb") as fh:
            crlf = b"\r\n" in fh.read(65536)
    except OSError:
        crlf = False
    if crlf:
        text = text.replace("\r\n", "\n").replace("\n", "\r\n")
    atomic_write(target, text, mode=mode, before_replace=before_replace)


def chosen_folder(text: str) -> Path:
    """A folder someone named — in a setting or an environment variable — as a place: full and resolved.

    Whatever stops the text from being a place is one kind of answer, a
    ``ValueError`` with the reason: nothing in it, a NUL, a ``~user`` that
    is nobody, a path that is not a full one (it would hang on where the
    server was started), a path the system cannot even look at (too long),
    a path where something that is not a folder already is.
    Never another exception: the caller shows the reason and goes on.
    """
    picked = text.strip()
    if not picked:
        raise ValueError("no folder is named")
    if "\0" in picked:
        raise ValueError("the folder's name holds a NUL character")
    try:
        path = Path(picked).expanduser()
    except (RuntimeError, KeyError, OSError, ValueError) as exc:
        raise ValueError(f"the folder cannot be found from {picked}: {exc}") from exc
    if not path.is_absolute():
        raise ValueError(f"not a full path: {picked}")
    try:
        path = path.resolve()
        there = os.stat(path)
    except FileNotFoundError:
        return path                             # not there yet: it will be made
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(f"the folder cannot be used: {picked} ({type(exc).__name__}: {exc})") from exc
    if not stat.S_ISDIR(there.st_mode):
        raise ValueError(f"not a folder, something else is there: {picked}")
    return path


MAX_SYMLINK_HOPS = 40


def walk_path_hops(raw: Path) -> Iterator[tuple[Path, bool]]:
    """Walk ``raw`` component by component, expanding symlinks one ``os.readlink`` hop at a time.

    Yields ``(candidate, is_final)`` before following any link at ``candidate``
    (with ``candidate.parent`` already resolved), so an intermediate link
    passing through a guarded boundary (``alias -> <data>/git-backup -> outside``)
    is observed at every hop. Raises ``ValueError`` on NUL bytes or link loops.
    """
    if "\0" in str(raw):
        raise ValueError("the folder's name holds a NUL character")
    abs_raw = raw if raw.is_absolute() else Path(os.path.abspath(raw))
    parts = list(abs_raw.parts)
    if not parts:
        return
    cur = Path(parts[0])
    queue: list[str] = parts[1:]
    hops = 0
    while queue:
        part = queue.pop(0)
        if part in ("", "."):
            continue
        if part == "..":
            cur = cur.parent
            if not queue:
                yield cur, True
            continue
        candidate = cur / part
        yield candidate, not queue
        if is_link(candidate):
            hops += 1
            if hops > MAX_SYMLINK_HOPS:
                raise ValueError(f"too many levels of symbolic links: {raw}")
            target_str = os.readlink(candidate)
            if "\0" in target_str:
                raise ValueError("a symbolic link target holds a NUL character")
            target = Path(target_str)
            t_parts = list(target.parts)
            if target.is_absolute():
                cur = Path(t_parts[0])
                queue = t_parts[1:] + queue
            else:
                queue = t_parts + queue
        else:
            cur = candidate


def path_touches(path: Path, target: Path) -> bool:
    """Whether walking ``path`` (expanding symlinks one hop at a time) passes through ``target``."""
    return any(candidate == target for candidate, _is_final in walk_path_hops(path))


def store_folder(data_root: Path, text: str, name: str) -> Path:
    """The folder of one of the server's own stores, or a ``ValueError`` saying why there is none.

    ``text`` is the folder someone named (a setting, a variable); empty
    means the default, the subfolder ``name`` of the data folder. Whether
    the place is fit is a matter of the place alone — the same answer for
    saving the setting, for the page, for the check-up and for the work
    itself, with or without anything to store yet:

    * the text reads as a place (``chosen_folder``);
    * every hop of the unresolved path is walked (expanding symlinks one
      ``os.readlink`` hop at a time), so a link at ``<data_root>/<name>`` or
      among the records is refused even when reached via an outer alias link
      pointing to ``<data_root>/<name> -> outside``;
    * ancestors above ``data_root`` (such as macOS ``/var -> /private/var``)
      resolve normally;
    * inside the data folder a store stands only in its own subfolder
      ``name`` — anywhere else there it would be among the records, archived
      and watched as one of them;
    * that subfolder is a real folder or not there yet — not a link, not a
      file;
    * the folder is there, or the nearest folder above it is one that can
      be written to, so it can be made.
    """
    try:
        root = data_root.resolve()
    except (OSError, ValueError, RuntimeError) as exc:
        raise ValueError(f"the data folder cannot be used: {data_root} ({type(exc).__name__}: {exc})") from exc
    own = root / name

    def below(child: Path, parent: Path) -> bool:
        try:
            child.relative_to(parent)
            return True
        except ValueError:
            return False

    def check_unresolved(raw: Path) -> None:
        for candidate, is_final in walk_path_hops(raw):
            if candidate == own:
                if is_link(own) or (os.path.lexists(own) and not own.is_dir()):
                    raise ValueError(f"{own} is a link or not a folder; a real folder of that name is needed in the data folder")
            elif below(candidate, root) and not below(candidate, own):
                if candidate != root or is_final:
                    raise ValueError(f"{candidate} is among the records of the data folder; inside it only its subfolder {name} is for this")

    picked = text.strip()
    path = chosen_folder(picked) if picked else own

    try:
        if picked:
            check_unresolved(Path(picked).expanduser())
        if below(path, own) and (is_link(own) or (os.path.lexists(own) and not own.is_dir())):
            raise ValueError(f"{own} is a link or not a folder; a real folder of that name is needed in the data folder")
        if below(path, root) and not below(path, own):
            raise ValueError(f"{path} is among the records of the data folder; inside it only its subfolder {name} is for this")
        above = path
        while not os.path.lexists(above) and above != above.parent:
            above = above.parent
        if not above.is_dir():
            raise ValueError(f"not a folder, something else is there: {above}")
        if not os.access(above, os.W_OK | os.X_OK):
            raise ValueError(f"the folder cannot be written to: {above}")
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"the folder cannot be used: {path} ({type(exc).__name__}: {exc})") from exc
    return path


def atomic_write_json(
    path: PathLike,
    obj: Any,
    *,
    indent: int = 2,
    fsync: bool = True,
) -> None:
    """Atomic JSON dump — convenience wrapper around ``atomic_write``.

    ``ensure_ascii=False`` so Cyrillic keys/values write as UTF-8 (not \\uXXXX).
    """
    payload = json.dumps(obj, indent=indent, ensure_ascii=False, sort_keys=False) + "\n"
    try:
        data = payload.encode("utf-8")
    except UnicodeEncodeError:
        # POSIX paths decoded with surrogateescape carry lone surrogates; escape them so the JSON stays valid UTF-8.
        data = (json.dumps(obj, indent=indent, ensure_ascii=True, sort_keys=False) + "\n").encode("utf-8")
    # Trailing newline is a filesystem convention; grep, diff, cat behave better.
    atomic_write(path, data, fsync=fsync)


# ---------------------------------------------------------------------------
# Reads that race atomic writes
# ---------------------------------------------------------------------------


def read_with_windows_retry(read: Callable[[], _ReadResult]) -> _ReadResult:
    """Retry a Windows sharing denial, sleeping at most 190 ms in total.

    Python's Windows CRT may report a sharing violation as EACCES without
    a native error code. A persistent access denial still reaches the caller.
    """
    if os.name == "nt":
        for _ in range(WINDOWS_READ_MAX_ATTEMPTS - 1):
            try:
                return read()
            except PermissionError as exc:
                if exc.errno != errno.EACCES or getattr(exc, "winerror", None) not in (None, 32, 33):
                    raise
                time.sleep(READ_RETRY_DELAY_S)
    return read()


def safe_read_json(
    path: PathLike,
    *,
    retries: int = 1,
    retry_delay_s: float = READ_RETRY_DELAY_S,
) -> Any:
    """Read + ``json.loads`` a file, retrying on ``ENOENT`` and truncated JSON.

    Between an atomic-writer's ``unlink(old)`` and ``rename(tmp, dst)`` there
    is a microsecond window where a reader can see ``FileNotFoundError``.
    Retrying once resolves it. We also retry on ``json.JSONDecodeError``: on
    some kernels the reader can observe the file *during* the write to the
    temp path if the temp path was mistaken for the final path (belt +
    suspenders; costs nothing when the file is well-formed).

    ``retries`` is the retry count. Windows sharing failures have their own
    budget and propagate when that budget is exhausted.
    """
    assert retries >= 0
    p = Path(path)
    remaining = iter(range(retries))

    def read_json() -> Any:
        while True:
            try:
                with open(p, "rb") as f:
                    data = f.read()
                if not data:
                    raise json.JSONDecodeError("empty file", "", 0)
                return json.loads(data.decode("utf-8-sig"))
            except (FileNotFoundError, PermissionError, json.JSONDecodeError) as exc:
                if isinstance(exc, PermissionError) and os.name == "nt":
                    raise  # The outer retry owns the Windows sharing budget.
                if next(remaining, None) is None:
                    raise
                time.sleep(retry_delay_s)

    return read_with_windows_retry(read_json)


# ---------------------------------------------------------------------------
# File locks
# ---------------------------------------------------------------------------


def given_path(raw: Any) -> Path | None:
    """A folder or file named in a ledger or meta.json, or None when none is
    named. ``Path("")`` is ``.`` — the server's own working folder — so an
    empty field read straight into a Path pointed every caller at the
    server's checkout instead of at nothing."""
    text = str(raw or "").strip()
    return Path(text).expanduser() if text else None


def edit_json(path: PathLike, change: Any, *, default: Any = None,
              timeout_s: float = FILE_LOCK_TIMEOUT_S) -> Any:
    """Read, change and write one JSON state file under one lock.

    Fourteen JSON files at the data root are load-mutate-save cycles inside
    request handlers. Four of them took a lock; the rest did not, so two
    concurrent posts each read the file, each added a row and the second
    write forgot the first — never a corrupt file, just a missing row. Half
    of them also read with a bare ``json.loads``, which sees an empty file
    if it lands in an atomic writer's rename window and then writes a
    document with everything else dropped.

    This is the one cycle: the lock beside the file, ``safe_read_json``'s
    retry, the caller's change, and an atomic write — skipped when the file
    was read whole and the change left it equal. ``change(data)`` may
    mutate ``data`` in place and return ``None``, or return the document to
    write instead. Returns what was written.

    A file that is missing or empty reads as ``default`` (``{}`` unless
    given). One that holds something else — JSON that does not parse, or
    of the wrong shape — reads as ``default`` too, and is first set aside
    beside itself (``_set_aside``): before, the write replaced it, so a
    hand edit with one typo in settings.json lost every setting in it. A
    file that exists and cannot be read is an error, not an empty one.
    """
    p = Path(path)
    base = {} if default is None else default
    with acquire_flock(lock_path(p), timeout_s=timeout_s):
        try:
            data = safe_read_json(p)
        except FileNotFoundError:
            data = None
        except ValueError:          # JSON that does not parse (or not UTF-8)
            _set_aside(p)
            data = None
        if data is not None and not isinstance(data, type(base)):
            _set_aside(p)
            data = None
        # What was on disk, to leave the file alone when the change changed
        # nothing: terminal attaches, settings saves and prefs
        # rewrote their file, with an fsync, on every call.
        read = copy.deepcopy(data) if data is not None else None
        if data is None:
            data = copy.deepcopy(base)
        out = change(data)
        if out is None:
            out = data
        # Compared as written: 1 == True and 1 == 1.0 in Python, not on disk.
        if read is None or json.dumps(out, ensure_ascii=False) != json.dumps(read, ensure_ascii=False):
            atomic_write_json(p, out)
    return out


def _set_aside(p: Path) -> None:
    """Keep a JSON state file that does not read as its kind, as
    ``<name>.unreadable-<stamp>`` beside it, before a write replaces it.
    An empty file holds nothing to keep."""
    try:
        if p.stat().st_size == 0:
            return
    except FileNotFoundError:
        return
    stem = f"{p.name}.unreadable-{time.strftime('%Y%m%d-%H%M%S')}"
    kept, n = p.with_name(stem), 1
    while kept.exists():            # two in one second: never one over the other
        n += 1
        kept = p.with_name(f"{stem}-{n}")
    replace_file(p, kept)
    logging.getLogger("sp.files").warning("%s did not read as JSON of its kind: kept as %s", p.name, kept.name)


@contextmanager
def acquire_flock(
    path: PathLike,
    *,
    mode: str = "a",
    timeout_s: float = FILE_LOCK_TIMEOUT_S,
    poll_s: float = FILE_LOCK_POLL_INTERVAL_S,
) -> Iterator[Any]:
    """Acquire an exclusive ``fcntl.flock`` on ``path`` (context manager).

    Yields the open file handle. On exit, the lock is released automatically
    when the fd closes.

    ``mode`` is passed to ``open()``; ``"a"`` for appenders (chat.md), ``"r+"``
    for read-modify-write.

    ``timeout_s`` bounds the wait; raises ``FileSafetyError`` if the lock
    can't be acquired in time (prevents one wedged agent from stalling
    another indefinitely).

    Usage::

        with acquire_flock("chat.md") as f:
            f.write("--- turn ---\\n")

    Note: ``flock`` is advisory — code that ignores it can still corrupt.
    All Slightly Parallel writers (the capture hooks) must cooperate.
    """
    if hookshared.fcntl is None and hookshared.msvcrt is None:  # pragma: no cover
        raise FileSafetyError("no file locking on this platform")

    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)

    # Ensure the file exists so open("a") + LOCK_EX has something to lock.
    if not p.exists():
        p.touch()

    profile = request_profile.counts.get()
    started = time.perf_counter() if profile is not None else 0
    holders = _FileHolders(started) if profile is not None and ultralog.enabled() else None
    # Around the lock: a wait can also end by an error, and then nothing is waited for either.
    with holders or nullcontext(), hookshared.lock_file(p, mode=mode, timeout_s=timeout_s, poll_s=poll_s, on_wait=holders) as (fh, held):
        if holders is not None:
            holders.over()
        if profile is not None:
            ended = time.perf_counter()
            profile.charge("file_lock_wait_ms", (ended - started) * 1000)
            # A wait can be a little shorter than asked for, and the mere opening of the file a long one.
            if holders is not None and holders.seen or ended - started >= poll_s and timeout_s != 0:
                for since, until, holder in holders.parts(ended) if holders is not None else ():
                    named, pid = holder or (None, None)
                    request_profile.waited("file", _lock_label(p.name), since, until, named, pid)
        if not held:
            raise FileSafetyError(f"could not acquire flock on {p} within {timeout_s}s")
        if hookshared.fcntl is None:  # pragma: no cover — the Windows lock moved the position
            fh.seek(0, os.SEEK_END)
        yield fh


class _FileHolders:
    """Who held a lock file while a work waited for it, one after the other. Told before each sleep."""
    #: Between taking a lock and marking it: not told as a holder nobody knows. By time, unlike the end of a wait
    #: (``parts``): this gap ends when the holder's mark says that it began, not when the waiter wakes up and looks, so
    #: a long sleep does not lengthen it. A holder that was itself stopped for longer between the two is told as nobody
    #: first: a name is missing there, and none is wrong for more than this time.
    TO_MARK_S = 0.001

    def __init__(self, started: float) -> None:
        self.started = started
        self.seen: list[tuple[float, request_profile.FileHolder | None]] = []
        self.waiting: request_profile.waiting_for | None = None
        self.looked_again = False       # and the last one was still there

    def __enter__(self) -> None:
        pass

    def __exit__(self, *_exc: object) -> None:
        self.over()

    def over(self) -> None:
        """The wait is, however it ended. Whoever says it again changes nothing."""
        waiting, self.waiting = self.waiting, None
        if waiting is not None:
            waiting.__exit__()

    def last(self) -> tuple[str, str] | None:
        """Asked by another thread, while the list is written."""
        for _since, holder in self.seen[-1:]:
            return None if holder is None else holder[0]
        return None

    def __call__(self, lock: Any) -> None:
        if self.waiting is None:
            self.waiting = request_profile.waiting_for("file", self.last)
            self.waiting.__enter__()
        now, mark = time.perf_counter(), hookshared.lock_holder(lock)
        # Named while it holds the lock: a work of this server can be gone when the wait is over.
        holder = None if mark is None else request_profile.holder_of_file(mark)
        self.looked_again = bool(self.seen) and self.seen[-1][1] == holder
        if self.looked_again:
            return
        if mark is None:
            since = now if self.seen else self.started
        else:       # it says since when, on the clock of all processes
            since = max(self.started, min(now, mark.since + time.perf_counter() - time.monotonic()))
        while self.seen and self.seen[-1][0] >= since:
            self.seen.pop()
        if not self.seen:
            self.seen.append((self.started, None))
        if self.seen[-1][1] is None and since - self.seen[-1][0] <= self.TO_MARK_S:
            since = self.seen.pop()[0]
        self.seen.append((since, holder))

    def parts(self, ended: float) -> list[tuple[float, float, request_profile.FileHolder | None]]:
        seen = self.seen or [(self.started, None)]
        # A holder takes its mark away just before the lock. Whoever looks between the two finds nobody, and the next
        # try has the lock: that was the same holder still. By looks, not by time: a busy machine makes a sleep longer.
        if len(seen) > 1 and seen[-1][1] is None and not self.looked_again:
            seen = seen[:-1]
        ends = [since for since, _ in seen[1:]] + [ended]
        return [(since, until, holder) for (since, holder), until in zip(seen, ends)]


def _lock_label(name: str) -> str:
    """Which kind of file the lock is for, by the names the server gives itself. Any other name can be the title
    of somebody's document, so nothing of it is kept."""
    from .entities import KNOWN_FILES, LOCK_KINDS       # here: a hook that only locks a file has no use for them

    of = name.removesuffix(".lock")
    if of in KNOWN_FILES or of == hookshared.SETTINGS_FILENAME:
        return of
    return next((kind.partition("-")[0] for pattern, kind in LOCK_KINDS if re.search(pattern, name)), "other")


def cleanup_boundary(path: Path) -> bool:
    """A link, reparse point or mounted directory is outside a retention sweep."""
    info = path.lstat()
    return (stat.S_ISLNK(info.st_mode)
            or bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
            or path.is_mount())


def contains_linux_mount(path: Path, *, canonical: bool = False) -> bool:
    """Include same-device bind mounts, which ismount alone cannot identify."""
    if not sys.platform.startswith("linux"):
        return False
    # A no-follow caller may already hold the canonical directory open.
    base = os.fsencode(path if canonical else path.resolve())
    # Kernel mountinfo encodes whitespace and backslashes as octal escapes.
    # Match its representation directly; no decoding of arbitrary filenames.
    base = (base.replace(b"\\", br"\134").replace(b" ", br"\040")
            .replace(b"\t", br"\011").replace(b"\n", br"\012"))
    mounts = Path("/proc/self/mountinfo").read_bytes().splitlines()
    if not mounts:
        raise OSError("empty mount table")
    return any((target := row.split()[4]) == base or target.startswith(base + b"/") for row in mounts)


# ---------------------------------------------------------------------------
# Shared append-receipt crash recovery (csvio, termlog)
# ---------------------------------------------------------------------------

APPEND_RECEIPT_SUFFIX = ".append.tmp"
APPEND_RECEIPT_GLOB = ".*.append.tmp"
APPEND_RECEIPT_HASH_CHUNK_BYTES = 65_536
APPEND_RECEIPT_INLINE_MAX_BYTES = 65_536


@dataclass(frozen=True)
class AppendSettlement:
    status: str
    moved_bytes: int = 0
    error: str = ""
    start: int = 0
    end: int = 0
    sha256: str = ""


def append_receipt_path(path: PathLike) -> Path:
    p = Path(path)
    return p.parent / f".{p.name}{APPEND_RECEIPT_SUFFIX}"


def append_receipt_target_name(receipt: PathLike) -> str | None:
    name = Path(receipt).name
    if not (name.startswith(".") and name.endswith(APPEND_RECEIPT_SUFFIX)):
        return None
    target_name = name[1 : -len(APPEND_RECEIPT_SUFFIX)]
    if not target_name or target_name.startswith(".") or "/" in target_name or "\\" in target_name:
        return None
    return target_name


def write_append_receipt(
    path: PathLike,
    start: int,
    payload: bytes,
    *,
    store_payload: bool = False,
) -> Path:
    """Atomically record an in-flight append ``[start, start + len(payload))``."""
    target = Path(path)
    receipt = append_receipt_path(target)
    record: dict[str, Any] = {
        "v": 1,
        "file": target.name,
        "start": start,
        "end": start + len(payload),
        "sha256": hashlib.sha256(payload).hexdigest(),
    }
    if store_payload and len(payload) <= APPEND_RECEIPT_INLINE_MAX_BYTES:
        record["payload_b64"] = base64.b64encode(payload).decode("ascii")
    atomic_write(
        receipt,
        json.dumps(record, separators=(",", ":")) + "\n",
        mode=0o600,
        fsync=True,
    )
    return receipt


def _stream_sha256(path: Path, start: int, end: int) -> str:
    digest = hashlib.sha256()
    remaining = end - start
    with open(path, "rb") as fh:
        fh.seek(start)
        while remaining > 0:
            chunk = fh.read(min(APPEND_RECEIPT_HASH_CHUNK_BYTES, remaining))
            if not chunk:
                return ""
            digest.update(chunk)
            remaining -= len(chunk)
    return digest.hexdigest()


def append_range_matches(path: PathLike, start: int, end: int, sha256: str) -> bool:
    """Return True iff ``path`` is a regular file whose bytes ``[start, end)`` match ``sha256``.

    Accepts ``st_size >= end`` — intentionally wider than receipt settlement's ``size == end`` —
    so a pending chunk still verifies after another writer settles the receipt and appends past
    ``end``. Missing, non-regular (including symlinks) or shorter files return False; other read
    OSErrors propagate so callers never mistake an unreadable disk for an uncommitted chunk.
    """
    if not sha256 or not (0 <= start < end):
        return False
    target = Path(path)
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(st.st_mode) or st.st_size < end:
        return False
    try:
        return _stream_sha256(target, start, end) == sha256
    except FileNotFoundError:
        return False


def _read_slice(path: Path, start: int, length: int) -> bytes:
    with open(path, "rb") as fh:
        fh.seek(start)
        return fh.read(length)


def _parse_append_receipt(
    receipt: Path,
    expected_name: str,
    *,
    raise_on_io_error: bool,
) -> tuple[tuple[int, int, str, bytes | None] | None, str | None]:
    if receipt.is_symlink():
        return None, f"refused to recover {expected_name}: invalid inflight marker"
    try:
        raw_text = receipt.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, None
    except UnicodeError:
        return None, f"refused to recover {expected_name}: invalid inflight marker"
    except OSError as exc:
        if raise_on_io_error:
            raise
        return None, f"refused to recover {expected_name}: {exc}"
    try:
        info = json.loads(raw_text)
    except ValueError:
        return None, f"refused to recover {expected_name}: invalid inflight marker"
    if not isinstance(info, dict) or info.get("file") != expected_name:
        return None, f"refused to recover {expected_name}: invalid inflight marker"
    start = info.get("start")
    end = info.get("end")
    digest = info.get("sha256")
    if (
        not isinstance(start, int)
        or isinstance(start, bool)
        or not isinstance(end, int)
        or isinstance(end, bool)
        or not (0 <= start < end)
        or not isinstance(digest, str)
        or not digest
    ):
        return None, f"refused to recover {expected_name}: invalid inflight marker"
    expected_payload: bytes | None = None
    raw_b64 = info.get("payload_b64")
    if raw_b64 is not None:
        if not isinstance(raw_b64, str):
            return None, f"refused to recover {expected_name}: invalid inflight marker"
        try:
            expected_payload = base64.b64decode(raw_b64.encode("ascii"), validate=True)
        except (ValueError, binascii.Error):
            return None, f"refused to recover {expected_name}: invalid inflight marker"
        if len(expected_payload) != end - start:
            return None, f"refused to recover {expected_name}: invalid inflight marker"
    return (start, end, digest, expected_payload), None


def inspect_append_receipt(
    path: PathLike,
    *,
    max_rollback_bytes: int | None = None,
) -> str | None:
    """Read-only check whether settling ``path``'s append receipt would be refused."""
    target = Path(path)
    receipt = append_receipt_path(target)
    if not (receipt.exists() or receipt.is_symlink()):
        return None
    parsed, err = _parse_append_receipt(receipt, target.name, raise_on_io_error=False)
    if err is not None or parsed is None:
        return err
    start, end, digest, expected_payload = parsed
    try:
        file_bytes = target.stat().st_size if target.is_file() else 0
    except OSError as exc:
        return f"failed to inspect {target.name}: {exc}"
    if file_bytes == start:
        return None
    if file_bytes < start:
        return f"refused to truncate {target.name}: size {file_bytes} is below marker start {start}"
    if file_bytes > end:
        return f"refused to truncate {target.name}: size {file_bytes} exceeds marker end {end}"
    if file_bytes == end:
        try:
            if _stream_sha256(target, start, end) == digest:
                return None
        except OSError as exc:
            return f"failed to inspect {target.name}: {exc}"
        return f"refused to truncate {target.name}: bytes at [{start}, {end}) do not match marker"
    tail_len = file_bytes - start
    if max_rollback_bytes is not None and (
        tail_len > max_rollback_bytes or (end - start) > max_rollback_bytes
    ):
        return (
            f"refused to truncate {target.name}: incomplete tail {tail_len} bytes "
            f"exceeds {max_rollback_bytes} byte limit"
        )
    if expected_payload is not None:
        try:
            tail = _read_slice(target, start, tail_len)
        except OSError as exc:
            return f"failed to inspect {target.name}: {exc}"
        if not expected_payload.startswith(tail):
            return f"refused to truncate {target.name}: partial bytes do not match marker"
    return None


def confirmed_append_size(
    path: PathLike,
    spool: Any | None = None,
    *,
    file_exists: bool = True,
) -> tuple[int | None, str | None]:
    """Return ``(confirmed_byte_size, error)`` for a read-only snapshot of ``path``.

    ``confirmed_byte_size`` is ``None`` when no error occurred and ``path`` had
    ``start == 0`` (the file did not exist before the unfinished append). Any
    corrupt, unreadable, or contradictory receipt returns ``(None, error)``.
    """
    target = Path(path)
    receipt = append_receipt_path(target)
    if not (receipt.exists() or receipt.is_symlink()):
        if not file_exists:
            return None, None
        if spool is None:
            return target.stat().st_size, None
        spool.seek(0, os.SEEK_END)
        return spool.tell(), None
    parsed, err = _parse_append_receipt(receipt, target.name, raise_on_io_error=False)
    if err is not None or parsed is None:
        return None, err or f"refused to snapshot {target.name}: invalid marker"
    start, end, digest, expected_payload = parsed
    if not file_exists:
        if start == 0:
            return None, None
        return None, f"refused to snapshot {target.name}: file is missing while marker start is {start}"
    if spool is None:
        file_bytes = target.stat().st_size
    else:
        spool.seek(0, os.SEEK_END)
        file_bytes = spool.tell()
    if file_bytes < start:
        return None, f"refused to snapshot {target.name}: size {file_bytes} is below marker start {start}"
    if file_bytes > end:
        return None, f"refused to snapshot {target.name}: size {file_bytes} exceeds marker end {end}"
    if file_bytes == start:
        return (None if start == 0 else start), None
    if file_bytes == end:
        if spool is None:
            actual_digest = _stream_sha256(target, start, end)
        else:
            h = hashlib.sha256()
            spool.seek(start)
            rem = end - start
            while rem > 0:
                chunk = spool.read(min(APPEND_RECEIPT_HASH_CHUNK_BYTES, rem))
                if not chunk:
                    break
                h.update(chunk)
                rem -= len(chunk)
            actual_digest = h.hexdigest()
        if actual_digest == digest:
            return end, None
        return None, f"refused to snapshot {target.name}: bytes at [{start}, {end}) do not match marker"
    if expected_payload is not None:
        tail_len = file_bytes - start
        if spool is None:
            tail = _read_slice(target, start, tail_len)
        else:
            spool.seek(start)
            tail = spool.read(tail_len)
        if not expected_payload.startswith(tail):
            return None, f"refused to snapshot {target.name}: partial bytes do not match marker"
    return (None if start == 0 else start), None


def settle_append_receipt(
    path: PathLike,
    *,
    max_rollback_bytes: int | None = None,
    strict: bool = True,
    force_fsync: bool = False,
    before_truncate: Callable[[Path, int, bytes], tuple[int | None, int]] | None = None,
) -> AppendSettlement:
    """Settle an in-flight append receipt before reading or appending ``path``."""
    target = Path(path)
    receipt = append_receipt_path(target)
    if not (receipt.exists() or receipt.is_symlink()):
        return AppendSettlement("none")
    parsed, err = _parse_append_receipt(receipt, target.name, raise_on_io_error=not strict)
    if err is not None or parsed is None:
        if strict:
            return AppendSettlement("refused", error=err or f"refused to recover {target.name}")
        receipt.unlink(missing_ok=True)
        return AppendSettlement("stale")
    start, end, digest, expected_payload = parsed
    try:
        target_stat = target.stat() if target.is_file() else None
        file_bytes = target_stat.st_size if target_stat is not None else 0
    except OSError as exc:
        if not strict:
            raise
        return AppendSettlement("refused", error=f"failed to inspect {target.name}: {exc}")

    def _clear_receipt(status: str, moved: int = 0) -> AppendSettlement:
        try:
            receipt.unlink(missing_ok=True)
        except OSError as exc:
            if not strict:
                raise
            return AppendSettlement("refused", error=f"failed to clear marker for {target.name}: {exc}")
        return AppendSettlement(status, moved_bytes=moved, start=start, end=end, sha256=digest)

    if file_bytes == start:
        return _clear_receipt("clean")
    if file_bytes < start or file_bytes > end:
        if strict:
            msg = (
                f"refused to truncate {target.name}: size {file_bytes} is below marker start {start}"
                if file_bytes < start
                else f"refused to truncate {target.name}: size {file_bytes} exceeds marker end {end}"
            )
            return AppendSettlement("refused", error=msg)
        return _clear_receipt("stale")
    if file_bytes == end:
        try:
            matched = _stream_sha256(target, start, end) == digest
        except OSError as exc:
            if not strict:
                raise
            return AppendSettlement("refused", error=f"failed to inspect {target.name}: {exc}")
        if matched:
            return _clear_receipt("committed")
        if strict:
            return AppendSettlement(
                "refused",
                error=f"refused to truncate {target.name}: bytes at [{start}, {end}) do not match marker",
            )
        return _clear_receipt("stale")

    tail_len = file_bytes - start
    if max_rollback_bytes is not None and (
        tail_len > max_rollback_bytes or (end - start) > max_rollback_bytes
    ):
        return AppendSettlement(
            "refused",
            error=(
                f"refused to truncate {target.name}: incomplete tail {tail_len} bytes "
                f"exceeds {max_rollback_bytes} byte limit"
            ),
        )
    tail_bytes = b""
    if expected_payload is not None or before_truncate is not None:
        try:
            tail_bytes = _read_slice(target, start, tail_len)
        except OSError as exc:
            if not strict:
                raise
            return AppendSettlement("refused", error=f"failed to inspect {target.name}: {exc}")
    if expected_payload is not None and not expected_payload.startswith(tail_bytes):
        if strict:
            return AppendSettlement(
                "refused",
                error=f"refused to truncate {target.name}: partial bytes do not match marker",
            )
        return _clear_receipt("stale")

    if before_truncate is not None:
        try:
            truncate_to, moved = before_truncate(target, start, tail_bytes)
        except OSError as exc:
            if not strict:
                raise
            return AppendSettlement("refused", error=f"failed to recover {target.name}: {exc}")
    else:
        truncate_to, moved = start, tail_len

    try:
        if truncate_to is None:
            target.unlink(missing_ok=True)
        else:
            with open(target, "r+b") as fh:
                fh.truncate(truncate_to)
                fh.flush()
                if force_fsync or DURABLE:
                    os.fsync(fh.fileno())
            if target_stat is not None:
                os.utime(target, ns=(target_stat.st_atime_ns, target_stat.st_mtime_ns))
    except OSError as exc:
        if not strict:
            raise
        return AppendSettlement("refused", error=f"failed to recover {target.name}: {exc}")

    return _clear_receipt("rolled_back", moved=moved)
