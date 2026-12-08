"""Opt-in internal telemetry. A single writer appends and seals immutable segments."""

from __future__ import annotations

import gzip
import hashlib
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
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from typing import Any

from .hookshared import replace_file
from .logbook import redact

KEY = "monitor.ultra_log"
SEGMENT_BYTES = 16 * 1024 * 1024
_BATCH = 4096
_SYNC_INTERVAL_S = 0.25
_SHUTDOWN_TIMEOUT_S = 15
DEFAULT_SLOW_REQUEST_LIMIT = 30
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
trace_id: ContextVar[str] = ContextVar("ultralog_trace", default="")


def directory() -> Path:
    from .logbook import log_dir
    return log_dir() / "ultralog"


def enabled() -> bool:
    return _recorder is not None


def emit(kind: str, **fields: Any) -> None:
    recorder = _recorder
    if recorder is not None:
        recorder.emit(kind, **fields)


def elapsed(start: float) -> float:
    return round((time.perf_counter() - start) * 1000, 3)


def measured(kind: str, operation: str):
    """Instrument one stable operation name with no command payload or arguments."""
    def decorator(fn):
        @wraps(fn)
        def run(*args, **kwargs):
            recorder = _recorder
            if recorder is None:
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


def _timestamp(value: float) -> str:
    return datetime.fromtimestamp(value, timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")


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
        self._old_segments = self._orphans()
        self._worker = threading.Thread(target=self._run, name="sp-ultralog", daemon=True)
        self._worker.start()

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

    def _orphans(self) -> list[Path]:
        import psutil
        paths = []
        for path in self.root.glob("segment-*.jsonl"):
            match = _SEGMENT.fullmatch(path.name)
            if match and not psutil.pid_exists(int(match[2])):
                paths.append(path)
        return paths

    def _append(self, batch: list[dict[str, Any]]) -> None:
        if self._path is None:
            stamp = _timestamp(min(entry["ts"] for entry in batch))
            self._path = self.root / f"segment-{stamp}-{os.getpid()}-{uuid.uuid4().hex}.jsonl"
        fd = os.open(self._path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
        payload = b"".join((json.dumps(e, ensure_ascii=False, default=str) + "\n").encode("utf-8", "backslashreplace") for e in batch)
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
        batch: list[dict[str, Any]] = []
        sources: list[Path] = []
        durable: set[Path] = set()
        spool_errors: list[str] = []
        next_spool = 0.0
        while True:
            more_hooks = False
            try:
                if not batch:
                    while len(batch) < _BATCH:
                        try:
                            batch.append(self.events.get_nowait())
                        except queue.Empty:
                            break
                    if time.monotonic() >= next_spool or self.stop.is_set():
                        hooks, sources, spool_errors = self._read_spool(durable)
                        batch.extend(hooks)
                        more_hooks = len(sources) == _BATCH
                        next_spool = time.monotonic() + 1
                if batch:
                    self._append(batch)
                    batch.clear()
                    durable.update(sources)
                    sources.clear()
                removal_errors = []
                for path in tuple(durable):
                    try:
                        path.unlink(missing_ok=True)
                        durable.remove(path)
                    except OSError:
                        removal_errors.append(f"stored hook spool file could not be removed: {path.name}")
                if self._path is not None and (self._path.stat().st_size >= self.segment_bytes or self.stop.is_set()):
                    self._seal()
                if self._old_segments:
                    orphan = self._old_segments[0]
                    if orphan.exists():
                        _compress(orphan)
                    self._old_segments.pop(0)
                self.error = " · ".join((spool_errors + removal_errors)[:3])
            except (OSError, ValueError, UnicodeError) as exc:
                self.error = f"{type(exc).__name__}: {exc}"
                if self.stop.is_set():
                    print(f"ultra-log could not finish writing: {self.error}", file=sys.stderr)
                    return
            if self.stop.is_set() and self.events.empty() and not batch and not more_hooks and not self._old_segments:
                return
            if not self.stop.is_set():
                self.stop.wait(_SYNC_INTERVAL_S)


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
