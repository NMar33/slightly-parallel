"""Opt-in internal telemetry. A single writer appends and seals immutable segments."""

from __future__ import annotations

import gzip
import hashlib
import inspect
import json
import logging
import math
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections import defaultdict, deque
from collections.abc import Callable
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial, wraps
from pathlib import Path
from typing import Any

from . import hookshared
from .hookshared import lock_file, replace_file, try_lock, unlock
from .logbook import redact

KEY = "monitor.ultra_log"
SEGMENT_BYTES = 16 * 1024 * 1024
_BATCH = 4096
_SYNC_INTERVAL_S = 0.25
#: For the writer to end while the server lives on (the log switched off). A stop of the server has less: server.LOG_STOP_S.
_SHUTDOWN_TIMEOUT_S = 15
DEFAULT_SLOW_REQUEST_LIMIT = 30
_SPOOL_INFLIGHT = ".spool-inflight"
_INFLIGHT_FILE = re.compile(r"^\.spool-inflight(?:-(\d+)-[0-9a-f]{32})?$")
_SEGMENT = re.compile(r"^segment-(\d{8}T\d{6}\.\d{6}Z)-(\d+)-[0-9a-f]{32}\.jsonl(?:\.gz)?$")
_SECRET = re.compile(r"((?:api[_-]?key)=)[^&\s\"']+", re.IGNORECASE)
_GIT_COMMANDS = frozenset({
    "branch", "cat-file", "config", "describe", "diff", "diff-index", "diff-tree", "fetch",
    "for-each-ref", "log", "ls-files", "ls-tree", "merge-base", "remote", "rev-list", "rev-parse",
    "show", "status", "symbolic-ref", "worktree",
})
_GIT_GLOBAL_FLAGS = frozenset({
    "-p", "-P", "--no-optional-locks", "--no-pager", "--paginate", "--literal-pathspecs",
    "--no-literal-pathspecs", "--glob-pathspecs", "--noglob-pathspecs", "--icase-pathspecs",
    "--no-replace-objects", "--no-lazy-fetch",
})
#: The tmux commands the server gives: any other is recorded as unknown.
_TMUX_COMMANDS = frozenset({
    "attach-session", "capture-pane", "delete-buffer", "display-message", "has-session", "if-shell", "kill-pane",
    "kill-session", "list-buffers", "list-clients", "list-panes", "list-sessions", "load-buffer", "new-session",
    "new-window", "paste-buffer", "refresh-client", "save-buffer", "select-pane", "select-window", "send-keys",
    "set-option", "show-environment", "source-file",
})
#: Every flag with a value that termlib.tmux_argv puts before the command must be here, or its value is
#: taken for the command and every operation becomes "unknown". (termlib is the layer above: no import.)
_TMUX_FLAGS_WITH_VALUE = frozenset({"-L", "-S", "-T", "-c", "-f"})
_GIT_LABEL_DIGEST_BYTES = 8
_GIT_HISTORY_MEDIUM_COUNT = 100
_GIT_HISTORY_LARGE_COUNT = 1000
_logger = logging.getLogger()
_recorder: Recorder | None = None
_handler: logging.Handler | None = None
_original_level: int = logging.INFO
_popen = subprocess.Popen
_config_lock = threading.RLock()
_live_lock = threading.Lock()
_LIVE_MARKERS: set[Path] = set()
_LIVE_SEGMENTS: set[Path] = set()
trace_id: ContextVar[str] = ContextVar("ultralog_trace", default="")


def directory() -> Path:
    from .logbook import log_dir
    return log_dir() / "ultralog"


def enabled() -> bool:
    return _recorder is not None


def current_recorder() -> Recorder | None:
    return _recorder


def emit(kind: str, **fields: Any) -> None:
    recorder = _recorder
    if recorder is not None:
        recorder.emit(kind, **fields)


def elapsed(start: float) -> float:
    return round((time.perf_counter() - start) * 1000, 3)


def function_name(fn: Any) -> str:
    """``module:qualname`` of the function itself, under any decorators."""
    while isinstance(fn, partial):      # only the real thing: an object that answers any name never ends
        fn = fn.func
    fn = inspect.unwrap(fn)
    if not hasattr(fn, "__qualname__"):
        fn = type(fn)
    return f"{fn.__module__}:{fn.__qualname__}"


def measured(kind: str, operation: str):
    """Instrument one stable operation name with no command payload or arguments.
    A ``loop`` is a unit of work of its own (request_profile.py)."""
    def decorator(fn):
        owner = function_name(fn)

        @wraps(fn)
        def run(*args, **kwargs):
            recorder = _recorder
            if recorder is None:
                return fn(*args, **kwargs)
            if kind == "loop":
                from . import request_profile       # the layer above: it imports this module

                work = request_profile.Counts.begin("loop", owner, recorder, operation=operation)
                with request_profile.current_work(work):
                    return fn(*args, **kwargs)
            start = time.perf_counter()
            failed = True
            try:
                result = fn(*args, **kwargs)
                failed = False
                return result
            finally:
                recorder.emit(kind, operation=operation, ms=elapsed(start), failed=failed)
        return run
    return decorator


def _sync_directory(path: Path) -> None:
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _compress(path: Path) -> None:
    out = Path(str(path) + ".gz")
    temp = path.with_suffix(".gzip-tmp")
    try:
        with path.open("rb") as source, temp.open("wb") as target:
            os.chmod(temp, 0o600)
            with gzip.GzipFile(fileobj=target, mode="wb", compresslevel=3, mtime=0) as compressed:
                shutil.copyfileobj(source, compressed)
            target.flush()
            os.fsync(target.fileno())
        shutil.copystat(path, temp)
        replace_file(temp, out)
        _sync_directory(path.parent)
        path.unlink()
    finally:
        temp.unlink(missing_ok=True)


def _files(root: Path) -> dict[Path, Path]:
    result = {path: path for path in root.glob("segment-*.jsonl") if _SEGMENT.fullmatch(path.name)}
    for path in root.glob("segment-*.jsonl.gz"):
        if _SEGMENT.fullmatch(path.name):
            result[path.with_suffix("")] = path
    return result


@dataclass(frozen=True)
class Segment:
    """One file of the archive. ``name`` stays the same when the writer seals it."""

    name: str
    pid: int
    path: Path

    @property
    def sealed(self) -> bool:
        return self.path.suffix == ".gz"


def segments(root: Path) -> list[Segment]:
    """Every segment once, oldest first; the sealed file where both are there for a moment."""
    found = []
    for raw, path in sorted(_files(root).items()):
        match = _SEGMENT.fullmatch(raw.name)
        if match is not None:
            found.append(Segment(raw.name, int(match[2]), path))
    return found


def _timestamp(value: float) -> str:
    return datetime.fromtimestamp(value, timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")


def _real_key(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return Path(os.path.abspath(path))


def _marker_lock_path(marker: Path) -> Path:
    return marker.parent / f"{marker.name}.lock"


def _segment_lock_path(segment: Path) -> Path:
    return segment.parent / f".{segment.name}.lock"


def _acquire_exclusive_lock(lock_path: Path) -> Any:
    while True:
        fh = open(lock_path, "a", encoding="utf-8")
        try:
            if not try_lock(fh):
                fh.close()
                raise OSError(f"ultra-log lock is busy: {lock_path}")
            try:
                path_stat = os.stat(lock_path)
            except FileNotFoundError:
                unlock(fh)
                fh.close()
                continue
            if os.path.samestat(os.fstat(fh.fileno()), path_stat):
                return fh
            unlock(fh)
            fh.close()
        except BaseException:
            fh.close()
            raise


def _release_exclusive_lock(fh: Any, lock_path: Path, *, remove_lock: bool) -> None:
    try:
        if remove_lock and os.name != "nt":
            lock_path.unlink(missing_ok=True)
    except OSError:
        pass
    finally:
        unlock(fh)
        fh.close()
    if remove_lock and os.name == "nt":
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def _cleanup_dead_lock(lock_path: Path, target: Path) -> None:
    if not lock_path.exists() or target.exists():
        return
    try:
        with lock_file(lock_path, mode="a", timeout_s=0.0) as (_, held):
            if held and not target.exists() and os.name != "nt":
                lock_path.unlink(missing_ok=True)
        if held and not target.exists() and os.name == "nt":
            lock_path.unlink(missing_ok=True)
    except OSError:
        pass


def _is_marker_live(marker: Path) -> bool:
    with _live_lock:
        if _real_key(marker) in _LIVE_MARKERS:
            return True
    lock_path = _marker_lock_path(marker)
    if not lock_path.exists():
        return False
    try:
        with lock_file(lock_path, mode="a", timeout_s=0.0) as (_, held):
            return not held
    except FileNotFoundError:
        return False


def _is_segment_live(segment: Path, live_marker_segs: set[str]) -> bool:
    if segment.name in live_marker_segs:
        return True
    with _live_lock:
        if _real_key(segment) in _LIVE_SEGMENTS:
            return True
    lock_path = _segment_lock_path(segment)
    if not lock_path.exists():
        return False
    try:
        with lock_file(lock_path, mode="a", timeout_s=0.0) as (_, held):
            return not held
    except FileNotFoundError:
        return False


def read(root: Path, start: float = 0, end: float = math.inf):
    for raw, path in sorted(_files(root).items()):
        reader = gzip.open if path.suffix == ".gz" else open
        try:
            stream = reader(path, "rb")
        except FileNotFoundError:
            stream = gzip.open(Path(str(raw) + ".gz"), "rb")
        with stream:
            for line in stream:
                if not line.endswith(b"\n"):
                    continue
                row = json.loads(line)
                if start <= row["ts"] < end:
                    yield row


#: Set by request_profile.py: writes the slices of long works, on the writer's own thread.
#: Called with the recorder, and with True once, when it is about to stop.
write_slices: Callable[[Recorder, bool], None] | None = None
#: Set there too: tells of the works that are still going on, on the same thread, this often. The writer comes
#: round twice in the margin, so that a work is told of within that time of any age it reaches.
write_open_works: Callable[[Recorder], None] | None = None
OPEN_WORKS_EVERY_S = 5.0
_OPEN_WORKS_MARGIN_S = 2 * _SYNC_INTERVAL_S
#: Set there too: called from any thread after ``configure`` or ``shutdown`` has switched the log on or off.
switched: Callable[[], None] | None = None
#: Set there too: the id of the work this code runs in, for the mark of a lock file it takes.
work_id: Callable[[], str] | None = None


class Recorder:
    #: Records that found no room in the queue. It has no limit, so there are none; one that gets a limit counts here.
    dropped = 0

    def __init__(self, root: Path, *, segment_bytes: int = SEGMENT_BYTES) -> None:
        self.root = root
        self.git_projects: dict[Path, str] = {}
        self.git_label_key = uuid.uuid4().bytes
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.segment_bytes = segment_bytes
        self.events: queue.SimpleQueue[dict[str, Any]] = queue.SimpleQueue()
        self.stop = threading.Event()
        self.error = ""
        self.first_ts = 0.0
        self.last_ts = 0.0
        self._path: Path | None = None
        self._inflight_name = f"{_SPOOL_INFLIGHT}-{os.getpid()}-{uuid.uuid4().hex}"
        self._marker_lock_fh: Any = None
        self._segment_lock_fh: Any = None
        self._locked_segment: Path | None = None
        own_marker = self._inflight_path()
        self._marker_lock_fh = _acquire_exclusive_lock(_marker_lock_path(own_marker))
        with _live_lock:
            _LIVE_MARKERS.add(_real_key(own_marker))
        try:
            self._orphan_markers: list[Path] = []
            self._recovery_errors: list[str] = []
            self._old_segments = self._orphans()
            self._worker = threading.Thread(target=self._run, name="sp-ultralog", daemon=True)
            self._worker.start()
        except BaseException:
            self._release_segment_lock()
            self._release_marker_lock()
            raise

    def emit(self, /, kind: str, **fields: Any) -> None:       # a record may have a field called self
        event = {"ts": time.time(), **fields, "kind": kind}     # what is told later says itself when it was
        if trace := trace_id.get():
            event.setdefault("trace", trace)
        self.events.put(event)

    def close(self, timeout_s: float = _SHUTDOWN_TIMEOUT_S) -> None:
        self.stop.set()
        self._worker.join(timeout=timeout_s)
        if _abandoned:      # dropped after the writer's last look
            _reap_abandoned(self, True)

    def __enter__(self) -> Recorder:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def _release_marker_lock(self) -> None:
        own_marker = self._inflight_path()
        with _live_lock:
            _LIVE_MARKERS.discard(_real_key(own_marker))
        fh = getattr(self, "_marker_lock_fh", None)
        self._marker_lock_fh = None
        if fh is not None:
            _release_exclusive_lock(fh, _marker_lock_path(own_marker), remove_lock=not own_marker.exists())

    def _release_segment_lock(self) -> None:
        seg = getattr(self, "_locked_segment", None) or self._path
        self._locked_segment = None
        if seg is not None:
            with _live_lock:
                _LIVE_SEGMENTS.discard(_real_key(seg))
        fh = getattr(self, "_segment_lock_fh", None)
        self._segment_lock_fh = None
        if fh is not None and seg is not None:
            _release_exclusive_lock(fh, _segment_lock_path(seg), remove_lock=not seg.exists())

    def _live_marker_segments(self) -> set[str]:
        names: set[str] = set()
        for marker in self.root.glob(f"{_SPOOL_INFLIGHT}*"):
            if _INFLIGHT_FILE.fullmatch(marker.name) is None or not _is_marker_live(marker):
                continue
            try:
                info = json.loads(marker.read_text(encoding="utf-8"))
            except (OSError, ValueError, UnicodeError):
                continue
            if isinstance(info, dict) and isinstance(info.get("segment"), str):
                names.add(info["segment"])
        return names

    def _orphans(self) -> list[Path]:
        live_marker_segs = self._live_marker_segments()
        paths = []
        for path in self.root.glob("segment-*.jsonl"):
            if _SEGMENT.fullmatch(path.name) and not _is_segment_live(path, live_marker_segs):
                paths.append(path)
        return paths

    def _sweep_dead_locks(self) -> None:
        for lock_path in self.root.glob(f"{_SPOOL_INFLIGHT}*.lock"):
            marker_name = lock_path.name[:-5]
            if _INFLIGHT_FILE.fullmatch(marker_name) is None:
                continue
            marker = self.root / marker_name
            with _live_lock:
                live = _real_key(marker) in _LIVE_MARKERS
            if not live and not marker.exists():
                _cleanup_dead_lock(lock_path, marker)
        for lock_path in self.root.glob(".segment-*.jsonl.lock"):
            seg_name = lock_path.name[1:-5]
            if _SEGMENT.fullmatch(seg_name) is None:
                continue
            seg = self.root / seg_name
            with _live_lock:
                live = _real_key(seg) in _LIVE_SEGMENTS
            if not live and not seg.exists():
                _cleanup_dead_lock(lock_path, seg)

    def _encode_batch(self, batch: list[dict[str, Any]]) -> bytes:
        return b"".join(
            (json.dumps(e, ensure_ascii=False, default=str) + "\n").encode("utf-8", "backslashreplace")
            for e in batch
        )

    def _ensure_segment(self, batch: list[dict[str, Any]]) -> Path:
        if self._path is None:
            stamp = _timestamp(min(entry["ts"] for entry in batch))
            candidate = self.root / f"segment-{stamp}-{os.getpid()}-{uuid.uuid4().hex}.jsonl"
            fh = _acquire_exclusive_lock(_segment_lock_path(candidate))
            with _live_lock:
                _LIVE_SEGMENTS.add(_real_key(candidate))
            self._segment_lock_fh = fh
            self._locked_segment = candidate
            self._path = candidate
        return self._path

    def _inflight_path(self) -> Path:
        return self.root / getattr(self, "_inflight_name", _SPOOL_INFLIGHT)

    def _write_inflight(self, info: dict[str, Any]) -> None:
        marker = self._inflight_path()
        temp = self.root / f"{marker.name}.tmp"
        raw = json.dumps(info, separators=(",", ":")).encode("utf-8")
        try:
            fd = os.open(temp, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(raw)
                fh.flush()
                os.fsync(fh.fileno())
            replace_file(temp, marker)
        finally:
            temp.unlink(missing_ok=True)

    def _recover_inflight_spool(self) -> set[Path]:
        own_marker = self._inflight_path()
        own_key = _real_key(own_marker)
        spool_dir = self.root / "hook-spool"
        all_recovered: set[Path] = set()
        pending_markers: list[Path] = []
        recovery_errors: list[str] = []
        for marker in sorted(self.root.glob(f"{_SPOOL_INFLIGHT}*")):
            if _INFLIGHT_FILE.fullmatch(marker.name) is None:
                continue
            is_own = _real_key(marker) == own_key
            if not is_own and _is_marker_live(marker):
                continue
            raw = marker.read_text(encoding="utf-8")
            try:
                info = json.loads(raw)
                if not isinstance(info, dict):
                    raise ValueError("invalid spool receipt")
            except (ValueError, UnicodeError):
                marker.unlink(missing_ok=True)
                if not is_own:
                    _cleanup_dead_lock(_marker_lock_path(marker), marker)
                continue
            recovered = {
                spool_dir / name
                for name in (info.get("durable") or [])
                if isinstance(name, str) and (spool_dir / name).exists()
            }
            seg_name = info.get("segment")
            offset = info.get("offset")
            end = info.get("end")
            digest = info.get("sha256")
            files = info.get("files")
            committed = False
            refused = False
            if (
                isinstance(seg_name, str)
                and seg_name not in ("", ".", "..")
                and Path(seg_name).name == seg_name
                and isinstance(offset, int)
                and not isinstance(offset, bool)
                and isinstance(end, int)
                and not isinstance(end, bool)
                and 0 <= offset < end
                and isinstance(digest, str)
                and isinstance(files, list)
            ):
                seg = self.root / seg_name
                gz = Path(str(seg) + ".gz")
                seg_size = seg.stat().st_size if seg.is_file() else 0
                if seg.is_file() and seg_size >= end:
                    with seg.open("rb") as fh:
                        fh.seek(offset)
                        chunk = fh.read(end - offset)
                    committed = len(chunk) == end - offset and hashlib.sha256(chunk).hexdigest() == digest
                elif gz.is_file():
                    with gzip.open(gz, "rb") as fh:
                        fh.seek(offset)
                        chunk = fh.read(end - offset)
                    committed = len(chunk) == end - offset and hashlib.sha256(chunk).hexdigest() == digest
                if not committed and seg.is_file() and seg_size > offset:
                    rb_start = info.get("start", offset)
                    if not isinstance(rb_start, int) or isinstance(rb_start, bool) or not (0 <= rb_start <= offset):
                        rb_start = offset
                    if seg_size > end:
                        refused = True
                        recovery_errors.append(
                            f"refused to truncate {seg.name}: size {seg_size} exceeds marker end {end}"
                        )
                        self._old_segments = [p for p in self._old_segments if p != seg]
                    elif rb_start == 0:
                        seg.unlink(missing_ok=True)
                        self._old_segments = [p for p in self._old_segments if p != seg]
                        if getattr(self, "_path", None) == seg:
                            self._path = None
                            self._release_segment_lock()
                        else:
                            _cleanup_dead_lock(_segment_lock_path(seg), seg)
                    else:
                        with seg.open("r+b") as fh:
                            fh.truncate(rb_start)
                            os.fsync(fh.fileno())
            if refused:
                continue
            if committed and isinstance(files, list):
                for name in files:
                    if isinstance(name, str) and (spool_dir / name).exists():
                        recovered.add(spool_dir / name)
            if not recovered:
                marker.unlink(missing_ok=True)
                if not is_own:
                    _cleanup_dead_lock(_marker_lock_path(marker), marker)
            else:
                if not is_own:
                    pending_markers.append(marker)
                all_recovered.update(recovered)
        self._orphan_markers = pending_markers
        self._recovery_errors = recovery_errors
        self._sweep_dead_locks()
        return all_recovered

    def _append(self, batch: list[dict[str, Any]], payload: bytes | None = None) -> None:
        target = self._ensure_segment(batch)
        fd = os.open(target, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
        if payload is None:
            payload = self._encode_batch(batch)
        with os.fdopen(fd, "ab", buffering=0) as stream:
            offset = stream.tell()
            try:
                if offset == 0:
                    _sync_directory(self.root)
                remaining = memoryview(payload)
                while remaining:
                    written = stream.write(remaining)
                    if not written:
                        raise OSError("no data written to ultra-log")
                    remaining = remaining[written:]
                os.fsync(stream.fileno())
            except OSError:
                stream.truncate(offset)
                raise
        first = min(entry["ts"] for entry in batch)
        self.first_ts = min(self.first_ts, first) if self.first_ts else first
        self.last_ts = max(self.last_ts, max(entry["ts"] for entry in batch))

    def _seal(self) -> None:
        path = self._path
        if path is not None:
            _compress(path)
            self._path = None
            self._release_segment_lock()

    def _read_spool(self, skip: set[Path]) -> tuple[list[dict[str, Any]], list[Path], list[str]]:
        records = []
        sources = []
        errors = []
        for path in sorted((self.root / "hook-spool").glob("*.json")):
            if path in skip:
                continue
            try:
                with path.open(encoding="utf-8") as stream:
                    found = json.load(stream)
                rows = found if isinstance(found, list) else [found]
                if not rows or any(not isinstance(row, dict) or not isinstance(row.get("kind"), str)
                                   or not isinstance(row.get("ts"), (int, float))
                                   or not 0 <= row["ts"] < 253402300799 for row in rows):
                    raise ValueError("invalid event")
            except (OSError, ValueError, UnicodeError):
                errors.append(f"unreadable hook spool file {path.name}")
                continue
            records.extend(rows)
            sources.append(path)
            if len(sources) == _BATCH:
                break
        return records, sources, errors

    def _run(self) -> None:
        queued: list[dict[str, Any]] = []
        hooks: list[dict[str, Any]] = []
        sources: list[Path] = []
        durable: set[Path] = set()
        inflight_recovered = False
        spool_errors: list[str] = []
        next_spool = next_open_works = 0.0
        stopping = False
        try:
            while True:
                if not stopping:
                    stopping = self.stop.is_set()
                    if write_slices is not None:
                        write_slices(self, stopping)
                    if write_open_works is not None and not stopping and time.monotonic() >= next_open_works:
                        next_open_works = time.monotonic() + OPEN_WORKS_EVERY_S - _OPEN_WORKS_MARGIN_S
                        write_open_works(self)
                    _reap_abandoned(self, stopping)
                more_hooks = False
                try:
                    if not inflight_recovered:
                        durable.update(self._recover_inflight_spool())
                        inflight_recovered = True
                    if not queued and not hooks:
                        while len(queued) < _BATCH:
                            try:
                                queued.append(self.events.get_nowait())
                            except queue.Empty:
                                break
                        if time.monotonic() >= next_spool or self.stop.is_set():
                            hooks, sources, spool_errors = self._read_spool(durable)
                            more_hooks = len(sources) == _BATCH
                            next_spool = time.monotonic() + 1
                    batch = queued + hooks
                    if batch:
                        queue_payload = self._encode_batch(queued)
                        spool_payload = self._encode_batch(hooks)
                        payload = queue_payload + spool_payload
                        if sources or durable:
                            target = self._ensure_segment(batch)
                            base_offset = target.stat().st_size if target.exists() else 0
                            spool_offset = base_offset + len(queue_payload)
                            self._write_inflight({
                                "durable": sorted(p.name for p in durable),
                                "segment": target.name,
                                "start": base_offset,
                                "offset": spool_offset,
                                "end": spool_offset + len(spool_payload),
                                "sha256": hashlib.sha256(spool_payload).hexdigest(),
                                "files": [p.name for p in sources],
                            })
                        self._append(batch, payload)
                        queued.clear()
                        hooks.clear()
                        durable.update(sources)
                        sources.clear()
                    removal_errors = []
                    for path in tuple(durable):
                        try:
                            path.unlink(missing_ok=True)
                            durable.remove(path)
                        except OSError:
                            removal_errors.append(f"stored hook spool file could not be removed: {path.name}")
                    if not durable:
                        self._inflight_path().unlink(missing_ok=True)
                        for orphan_marker in tuple(getattr(self, "_orphan_markers", ())):
                            orphan_marker.unlink(missing_ok=True)
                            _cleanup_dead_lock(_marker_lock_path(orphan_marker), orphan_marker)
                        self._orphan_markers = []
                    # At the stop the file is closed by the round that knew of the stop when it began and has emptied the
                    # queue. A stop that comes while a round is writing would close the file with records still waiting,
                    # and they would begin another one.
                    done = stopping and self.events.empty() and not more_hooks
                    if self._path is not None and (self._path.stat().st_size >= self.segment_bytes or done):
                        self._seal()
                    if self._old_segments:
                        orphan = self._old_segments[0]
                        if orphan.exists():
                            _compress(orphan)
                        _cleanup_dead_lock(_segment_lock_path(orphan), orphan)
                        self._old_segments.pop(0)
                    self.error = " · ".join((getattr(self, "_recovery_errors", []) + spool_errors + removal_errors)[:3])
                except (OSError, ValueError, UnicodeError) as exc:
                    hooks.clear()
                    sources.clear()
                    inflight_recovered = False
                    self.error = f"{type(exc).__name__}: {exc}"
                    if self.stop.is_set():
                        print(f"ultra-log could not finish writing: {self.error}", file=sys.stderr)
                        return
                if stopping and self.events.empty() and not queued and not hooks and not more_hooks and not self._old_segments:
                    return
                if not self.stop.is_set():
                    self.stop.wait(_SYNC_INTERVAL_S)
        finally:
            self._release_segment_lock()
            self._release_marker_lock()


class _FullLog(logging.Handler):
    def __init__(self, recorder: Recorder) -> None:
        super().__init__(logging.DEBUG)
        self.recorder = recorder

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.recorder.emit("log", level=record.levelname, logger=record.name,
                               message=_SECRET.sub(r"\1…", redact(self.format(record))))
        except Exception:  # noqa: BLE001 — a diagnostic handler must never break its caller
            self.handleError(record)


def _git_command(args, cwd) -> tuple[str, Path]:
    """Recognize Git's leading options without retaining argument values."""
    words = iter(args[1:])
    folder = Path(os.fsdecode(cwd)) if cwd is not None else Path.cwd()
    for word in words:
        arg = os.fsdecode(word)
        if arg in ("-c", "--config-env"):
            next(words, None)
        elif arg == "-C":
            value = next(words, None)
            if value is None:
                break
            target = Path(os.fsdecode(value))
            folder = folder / target
        elif arg in _GIT_GLOBAL_FLAGS or arg.startswith(("--config-env=", "--namespace=", "--exec-path=")):
            continue
        elif arg in _GIT_COMMANDS:
            return arg, Path(os.path.abspath(folder))
        else:
            break
    return "unknown", Path(os.path.abspath(folder))


def _git_fields(recorder: Recorder, args, cwd) -> dict[str, str]:
    from .gitwork import cached_history_count

    command, folder = _git_command(args, cwd)
    fields = {"git_subcommand": command}
    projects = recorder.git_projects
    for parent in (folder, *folder.parents):
        label = projects.get(parent)
        if label:
            break
    else:
        digest = hashlib.blake2s(os.fsencode(os.path.normcase(folder)), key=recorder.git_label_key, digest_size=_GIT_LABEL_DIGEST_BYTES)
        label = "repo-" + digest.hexdigest()
    fields["git_repo"] = label
    count = cached_history_count(folder)
    if count is not None:
        fields["git_history_size"] = (
            "large" if count >= _GIT_HISTORY_LARGE_COUNT
            else "medium" if count >= _GIT_HISTORY_MEDIUM_COUNT else "small"
        )
    return fields


def _tmux_operation(args) -> str:
    """The command in a tmux call, without its arguments."""
    words = iter(args[1:])
    for word in words:
        arg = os.fsdecode(word)
        if arg in _TMUX_FLAGS_WITH_VALUE:
            next(words, None)
        elif not arg.startswith("-"):
            return arg if arg in _TMUX_COMMANDS else "unknown"
    return "unknown"


CHILD_SCHEMA = 1
#: The kernel's account of a process's reads and writes; None where there is none.
_child_io: str | None = "/proc/{pid}/io" if sys.platform.startswith("linux") else None
_wait4 = getattr(os, "wait4", None)         # not on Windows
_CHILD_IO_FIELDS = {
    "rchar": "read_logical_bytes", "wchar": "write_logical_bytes", "read_bytes": "read_physical_bytes",
    "write_bytes": "write_physical_bytes", "cancelled_write_bytes": "write_cancelled_bytes",
}
#: Children dropped by their caller before they ended. The writer waits for them.
_abandoned: deque[_MeasuredProcess] = deque()


def _open_child_io(pid: int) -> int | None:
    """The right to read is checked when the file is opened, and only a running child passes: opened
    now, it can still be read when the child has ended and nobody has waited for it yet."""
    assert _child_io is not None
    try:
        return os.open(_child_io.format(pid=pid), os.O_RDONLY)
    except OSError:
        return None


def _read_child_io(fd: int) -> dict[str, int]:
    rows = (line.partition(b": ") for line in os.pread(fd, 1024, 0).splitlines())
    counted = {key.decode("ascii"): int(value) for key, _, value in rows}
    return {name: counted[key] for key, name in _CHILD_IO_FIELDS.items()}


def _reap_abandoned(recorder: Recorder, last: bool) -> None:
    """On the writer's thread: the exit records of the children nobody waits for."""
    for _ in range(len(_abandoned)):
        try:
            child = _abandoned.popleft()
        except IndexError:
            return
        if child._sp_recorder is not recorder:
            _abandoned.append(child)
        elif child.poll() is None:
            if last:
                child._sp_let_go()
            else:
                _abandoned.append(child)


class _MeasuredProcess(_popen):
    """A child with a record of its start and one of its end, with what it used: exact for this child,
    whatever else ends at the same time. It includes the children it waited for itself."""
    _sp_recorder: Recorder | None = None
    _sp_io: int | None = None
    _sp_pid: Any = None

    def __init__(self, args, *pos, **kw):
        self._sp_recorder = _recorder
        self._sp_start = time.perf_counter()
        self._sp_trace = trace_id.get()
        self._sp_ended = False
        executable = kw.get("executable") or (args[0] if isinstance(args, (tuple, list)) and args else "")
        self._sp_name = Path(os.fsdecode(executable)).name if executable else "(shell)"
        # The start, once for both records: they are paired by it. It cannot be counted back from each one's own moment,
        # which is taken after its ``ms``: a busy machine can stop the thread between the two.
        self._sp_fields: dict[str, Any] = {"schema": CHILD_SCHEMA, "spawned_ts": round(time.time(), 6)}
        self._sp_used: dict[str, Any] = {}
        if self._sp_recorder is not None:
            try:
                self._sp_fields.update(self._sp_origin(args, kw))
            except Exception:  # noqa: BLE001 — optional metadata must not prevent the child from starting
                pass
        try:
            super().__init__(args, *pos, **kw)
        except BaseException as exc:
            self._sp_take_io()          # a program that cannot be started was a process for a moment
            if self._sp_recorder is not None:
                self._sp_recorder.emit("subprocess", executable=self._sp_name, phase="spawn",
                                       ms=elapsed(self._sp_start), error=type(exc).__name__, **self._sp_fields)
            raise
        if self._sp_recorder is not None:
            self._sp_recorder.emit("subprocess", executable=self._sp_name, phase="spawn",
                                   ms=elapsed(self._sp_start), **self._sp_fields)
        self._sp_report(self.returncode)

    @property
    def pid(self):
        return self._sp_pid

    @pid.setter
    def pid(self, pid) -> None:  # pyright: ignore[reportIncompatibleVariableOverride]
        """subprocess sets it as soon as the child is there: the earliest moment to open the child's account. After
        Popen() has returned other threads have had their turns, and a ``git`` call can be over."""
        self._sp_pid = pid
        if pid is not None and self._sp_io is None and self._sp_recorder is not None and _child_io is not None:
            self._sp_io = _open_child_io(pid)
            self._sp_used["io_missed"] = self._sp_io is None

    def _sp_origin(self, args, kw) -> dict[str, Any]:
        """Whose work started the child, and which of the known operations it is."""
        from . import request_profile       # the layer above: it imports this module

        work = request_profile.named(request_profile.starter())       # it has a record from now on, however small it is
        fields: dict[str, Any] = {"work": work[0]} if work is not None else {}
        name = self._sp_name.lower().removesuffix(".exe")
        if not kw.get("shell") and self._sp_recorder is not None and name in ("git", "tmux"):
            argv = args if isinstance(args, (tuple, list)) else ()
            if name == "tmux":
                fields["operation"] = _tmux_operation(argv)
            else:
                try:
                    fields.update(_git_fields(self._sp_recorder, argv, kw.get("cwd")))
                    fields["operation"] = fields["git_subcommand"]
                except Exception:  # noqa: BLE001 — the work is known without them
                    pass
        return fields

    def _sp_take_io(self) -> None:
        """Read the child's account, if it has ended, and close it."""
        fd, self._sp_io = self._sp_io, None
        if fd is None:
            return
        try:
            self._sp_used.update(_read_child_io(fd))
        except (OSError, KeyError, ValueError):
            self._sp_used["io_missed"] = True
        finally:
            os.close(fd)

    def _try_wait(self, wait_flags):
        """What wait() and poll() ask the system with; subprocess holds its lock around it."""
        if self._sp_recorder is None or _wait4 is None:
            return super()._try_wait(wait_flags)  # pyright: ignore[reportAttributeAccessIssue] — POSIX only
        try:
            if self._sp_io is not None:     # ended, and still there to be read
                if os.waitid(os.P_PID, self.pid, os.WEXITED | os.WNOWAIT | (wait_flags & os.WNOHANG)) is None:
                    return 0, 0
                self._sp_take_io()
            pid, status, used = _wait4(self.pid, wait_flags)
        except ChildProcessError:           # somebody else waited for it, as in subprocess itself
            self._sp_take_io()
            return self.pid, 0
        if pid == self.pid:
            self._sp_used.update(
                cpu_user_ms=round(used.ru_utime * 1000, 3), cpu_system_ms=round(used.ru_stime * 1000, 3),
                minor_faults_count=used.ru_minflt, major_faults_count=used.ru_majflt,
                vol_switches_count=used.ru_nvcsw, invol_switches_count=used.ru_nivcsw,
            )
        return pid, status

    def _sp_let_go(self) -> None:
        """Nobody records this child any more: it is subprocess's own again."""
        self._sp_take_io()
        self._sp_recorder = None
        super().__del__()

    def __del__(self):
        if self._child_created and self.returncode is None and self._sp_recorder is not None:  # pyright: ignore[reportAttributeAccessIssue]
            if self._sp_recorder is _recorder:
                _abandoned.append(self)
                return
            self._sp_take_io()
        super().__del__()

    def _sp_report(self, status) -> None:
        recorder = self._sp_recorder
        if status is not None and recorder is not None and not self._sp_ended:
            self._sp_ended = True
            recorder.emit("subprocess", executable=self._sp_name, phase="exit", status=status, exit_code=status,
                          ms=elapsed(self._sp_start), **self._sp_fields, **self._sp_used,
                          **({"trace": self._sp_trace} if self._sp_trace else {}))

    def _sp_waiting(self) -> AbstractContextManager[None]:
        if self._sp_recorder is None:
            return nullcontext()
        from . import request_profile       # the layer above: it imports this module

        return request_profile.waiting_for("child")

    def communicate(self, input=None, timeout=None):
        with self._sp_waiting():        # it reads until the child has ended or closed its output
            return super().communicate(input, timeout=timeout)

    def wait(self, timeout=None):
        with self._sp_waiting():
            status = super().wait(timeout=timeout)
        self._sp_report(status)
        return status

    def poll(self):
        if self._sp_recorder is not None and _wait4 is not None:
            # As subprocess does it, through _try_wait: its own poll() waits without asking what was used.
            if self.returncode is None and self._waitpid_lock.acquire(False):  # pyright: ignore[reportAttributeAccessIssue]
                try:
                    if self.returncode is None:
                        pid, status = self._try_wait(os.WNOHANG)
                        if pid == self.pid:
                            self._handle_exitstatus(status)  # pyright: ignore[reportAttributeAccessIssue]
                finally:
                    self._waitpid_lock.release()  # pyright: ignore[reportAttributeAccessIssue]
            status = self.returncode
        else:
            status = super().poll()
        self._sp_report(status)
        return status


def _attach(recorder: Recorder | None) -> None:
    global _recorder, _handler, _original_level
    if _handler is not None:
        _logger.removeHandler(_handler)
        _handler = None
        _logger.setLevel(_original_level)
        subprocess.Popen = _popen
    _recorder = recorder
    hookshared.mark_locks("server" if recorder is not None else None, work_id)
    if recorder is not None:
        _original_level = _logger.level
        _handler = _FullLog(recorder)
        _handler.setFormatter(logging.Formatter("%(message)s"))
        _logger.addHandler(_handler)
        _logger.setLevel(logging.DEBUG)
        subprocess.Popen = _MeasuredProcess


@contextmanager
def configured(recorder: Recorder):
    with _config_lock:
        original = _recorder
        _attach(recorder)
        try:
            yield
        finally:
            _attach(original)


_config_error = ""


def _git_projects(data_root: Path) -> dict[Path, str]:
    from .chatstore import is_code
    from .csvio import read_rows

    projects: dict[Path, set[str]] = defaultdict(set)
    try:
        rows = read_rows(data_root / "integrations.csv")
    except (OSError, UnicodeError):
        return {}
    for row in rows:
        code = str(row.get("project") or "")
        raw_folder = row.get("path")
        if raw_folder is None or not raw_folder.strip() or not is_code(code):
            continue
        folder = Path(raw_folder)
        if not folder.is_absolute():
            continue
        projects[Path(os.path.abspath(folder))].add(code)
        try:
            projects[folder.resolve()].add(code)
        except (OSError, RuntimeError):
            pass
    return {folder: next(iter(codes)) for folder, codes in projects.items() if len(codes) == 1}


def refresh_git_projects(data_root: Path) -> None:
    with _config_lock:
        if _recorder is not None:
            _recorder.git_projects = _git_projects(data_root)


def _profile(recorder: Recorder | None, timeout_s: float = _SHUTDOWN_TIMEOUT_S) -> None:
    """Look for what is slow inside the works, and what is read again, until this is called with None: that waits
    ``timeout_s`` at most."""
    from . import cpuprofile        # the layer above: it imports this module

    if recorder is None:
        cpuprofile.stop(timeout_s)
    else:
        cpuprofile.start(recorder)


def configure(on: bool, *, data_root: Path | None = None) -> None:
    global _config_error
    with _config_lock:
        old = _recorder
        if on and old is None:
            recorder = None
            try:
                recorder = Recorder(directory())
                (recorder.root / "hook-spool").mkdir(mode=0o700, exist_ok=True)
                (recorder.root / "enabled").touch(mode=0o600)
                _attach(recorder)
                _profile(recorder)
                _config_error = ""
            except OSError as exc:
                _config_error = str(exc)
                if recorder is not None:
                    recorder.close()
        elif not on:
            try:
                (directory() / "enabled").unlink(missing_ok=True)
                _config_error = ""
            except OSError as exc:
                _config_error = str(exc)
            shutdown()
        if on and data_root is not None:
            refresh_git_projects(data_root)
        if old is None and _recorder is not None and switched is not None:
            switched()


def shutdown(timeout_s: float = _SHUTDOWN_TIMEOUT_S) -> None:
    """Flush the writer on server stop; enabled hooks can spool across a restart."""
    with _config_lock:
        old = _recorder
        if old is not None:
            began = time.monotonic()
            _attach(None)
            _profile(None, timeout_s)       # its last records are for the writer, which ends after it
            old.close(max(0.1, timeout_s - (time.monotonic() - began)))
            if switched is not None:
                switched()


def status(root: Path | None = None) -> dict[str, Any]:
    root = directory() if root is None else root
    recorder = _recorder
    active = recorder is not None and recorder.root == root
    files = _files(root)
    size = 0
    error = (recorder.error if active and recorder is not None else "") or _config_error
    bounds = []
    for path in files.values():
        try:
            info = path.stat()
            size += info.st_size
            stamp = path.name.split("-")[1]
            first = datetime.strptime(stamp, "%Y%m%dT%H%M%S.%fZ").replace(tzinfo=timezone.utc).timestamp()
            bounds.append((first, info.st_mtime))
        except FileNotFoundError:
            continue
        except (OSError, IndexError, ValueError) as exc:
            error = str(exc)
    return {"enabled": active, "first_ts": min((a for a, _ in bounds), default=0),
            "last_ts": max((b for _, b in bounds), default=0), "bytes": size, "segments": len(files),
            "error": error, "queued": recorder.events.qsize() if active and recorder is not None else 0}


def describe(info: dict[str, Any]) -> str:
    def when(value: float) -> str:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(value))
    start, end = info["first_ts"], info["last_ts"]
    span = f"{when(start)} to {when(end)}" if start and end else "no segments yet"
    state = "on" if info["enabled"] else "off"
    health = f" · write error {info['error']}" if info["error"] else ""
    return f"Ultra-log {state} · {info['bytes']} bytes · {info['segments']} segments · {span}{health}"


def request_stats(root: Path, start: float, end: float, *, slow_limit: int = DEFAULT_SLOW_REQUEST_LIMIT) -> dict[str, Any]:
    import heapq
    import statistics

    paths: dict[str, list[float]] = defaultdict(list)
    slowest: list[tuple[float, int, dict[str, Any]]] = []
    for i, row in enumerate(read(root, start, end)):
        if row["kind"] != "request":
            continue
        ms = row["ms"]
        paths[f"{row['method']} {row['route']}"].append(ms)
        item = ms, i, row
        if len(slowest) < slow_limit:
            heapq.heappush(slowest, item)
        elif item > slowest[0]:
            heapq.heapreplace(slowest, item)
    result = []
    for path, samples in sorted(paths.items()):
        samples.sort()
        n = len(samples)
        result.append({"path": path, "n": n, "p50_ms": statistics.median(samples),
                       "p95_ms": samples[math.ceil(n * .95) - 1], "max_ms": samples[-1]})
    return {"paths": result, "slowest": [row for _, _, row in sorted(slowest, reverse=True)]}
