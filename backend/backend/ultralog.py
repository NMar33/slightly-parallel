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
from collections import defaultdict
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from typing import Any

from .hookshared import lock_file, replace_file, try_lock, unlock
from .logbook import redact

KEY = "monitor.ultra_log"
SEGMENT_BYTES = 16 * 1024 * 1024
_BATCH = 4096
_SYNC_INTERVAL_S = 0.25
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
    while (inner := getattr(fn, "func", None)) is not None and not hasattr(fn, "__qualname__"):
        fn = inner      # functools.partial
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


class Recorder:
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

    def emit(self, kind: str, **fields: Any) -> None:
        event = {**fields, "kind": kind, "ts": time.time()}
        if trace := trace_id.get():
            event.setdefault("trace", trace)
        self.events.put(event)

    def close(self) -> None:
        self.stop.set()
        self._worker.join(timeout=_SHUTDOWN_TIMEOUT_S)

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
        next_spool = 0.0
        stopping = False
        try:
            while True:
                if not stopping:
                    stopping = self.stop.is_set()
                    if write_slices is not None:
                        write_slices(self, stopping)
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
                    if self._path is not None and (self._path.stat().st_size >= self.segment_bytes or self.stop.is_set()):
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


class _MeasuredProcess(_popen):
    def __init__(self, args, *pos, **kw):
        self._sp_recorder = _recorder
        self._sp_start = time.perf_counter()
        self._sp_trace = trace_id.get()
        self._sp_ended = False
        executable = kw.get("executable") or (args[0] if isinstance(args, (tuple, list)) and args else "")
        self._sp_name = Path(os.fsdecode(executable)).name if executable else "(shell)"
        self._sp_fields: dict[str, str] = {}
        if (self._sp_recorder is not None and not kw.get("shell") and self._sp_name.lower() in ("git", "git.exe")):
            try:
                argv = args if isinstance(args, (tuple, list)) else ()
                self._sp_fields = _git_fields(self._sp_recorder, argv, kw.get("cwd"))
            except Exception:  # noqa: BLE001 — optional metadata must not prevent the child from starting
                pass
        try:
            super().__init__(args, *pos, **kw)
        except BaseException as exc:
            if self._sp_recorder is not None:
                self._sp_recorder.emit("subprocess", executable=self._sp_name, phase="spawn",
                                       ms=elapsed(self._sp_start), error=type(exc).__name__, **self._sp_fields)
            raise
        if self._sp_recorder is not None:
            self._sp_recorder.emit("subprocess", executable=self._sp_name, phase="spawn",
                                   ms=elapsed(self._sp_start), **self._sp_fields)
        self._sp_report(self.returncode)

    def _sp_report(self, status) -> None:
        recorder = self._sp_recorder
        if status is not None and recorder is not None and not self._sp_ended:
            self._sp_ended = True
            recorder.emit("subprocess", executable=self._sp_name, phase="exit", status=status,
                          ms=elapsed(self._sp_start), **self._sp_fields,
                          **({"trace": self._sp_trace} if self._sp_trace else {}))

    def wait(self, timeout=None):
        status = super().wait(timeout=timeout)
        self._sp_report(status)
        return status

    def poll(self):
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


def shutdown() -> None:
    """Flush the writer on server stop; enabled hooks can spool across a restart."""
    with _config_lock:
        old = _recorder
        if old is not None:
            _attach(None)
            old.close()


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
