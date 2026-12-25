"""Stream resource samples and request evidence from an isolated daily replay."""

import json
import threading
import time
from collections import Counter
from pathlib import Path
from typing import TypedDict

import psutil
from profile_support import (
    REBUILD_TABLES,
)
from profile_support import (
    is_finite_number as _number,
)
from profile_support import (
    read_records as _records,
)

# isort: split
from backend import ultralog
from backend.ultramarts import TAB_CALLS

RESOURCE_FIELDS = ("cpu_seconds", "rss_bytes", "threads", "fds_or_handles", "children")
POLL_ROUTES = {call.removeprefix("GET "): call.rpartition("/")[2] for call in TAB_CALLS}
REQUEST_FIELDS = ("ms", "view_wait_ms", "view_hold_ms", "dispatch_ms", "file_lock_wait_ms", "sql_rows")
MAX_MINUTES = 120
MAX_ROUTES = 64


class Metric(TypedDict):
    count: int
    sum: int | float
    min: int | float | None
    max: int | float | None
    first: int | float | None
    last: int | float | None


class Minute(TypedDict):
    requests: int
    requests_by_route: dict[str, dict[str, Metric]]
    rebuilds: dict[str, int]


def _stats(fields) -> dict[str, Metric]:
    return {field: {"count": 0, "sum": 0, "min": None, "max": None, "first": None, "last": None}
            for field in fields}


def _observe(metrics, row):
    for field, metric in metrics.items():
        value = row.get(field)
        if not _number(value):
            continue
        if not metric["count"]:
            metric.update(first=value, min=value, max=value)
        metric["count"] += 1
        metric["sum"] += value
        metric["min"] = min(metric["min"], value)
        metric["max"] = max(metric["max"], value)
        metric["last"] = value


class ResourceSampler:
    """Sample one private server PID. The caller owns that process's lifetime."""

    def __init__(self, pid, raw_path, *, interval_s=1.0):
        if not _number(interval_s) or interval_s <= 0:
            raise ValueError("sampling interval must be finite and positive")
        try:
            self._process = psutil.Process(pid)
        except psutil.NoSuchProcess:
            self._process = None
        self.raw_path = Path(raw_path)
        with self.raw_path.open("x", encoding="utf-8"):
            pass
        self._interval = interval_s
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._metrics = {}
        self._counts = Counter()
        self._error = None

    def _read(self) -> dict[str, int | float | None]:
        process = self._process
        if process is None:
            return {field: None for field in RESOURCE_FIELDS}
        try:
            if not process.is_running():
                return {field: None for field in RESOURCE_FIELDS}
        except psutil.Error:
            return {field: None for field in RESOURCE_FIELDS}
        descriptor_count = getattr(process, "num_fds", None) or getattr(process, "num_handles", None)

        def cpu_seconds():
            cpu = process.cpu_times()
            return cpu.user + cpu.system

        readers = zip(RESOURCE_FIELDS, (
            cpu_seconds, lambda: process.memory_info().rss, process.num_threads,
            descriptor_count, lambda: len(process.children()),
        ))
        readings: dict[str, int | float | None] = {}
        for field, read in readers:
            try:
                readings[field] = read() if read else None
            except (psutil.Error, OSError, NotImplementedError):
                readings[field] = None
        return readings

    def sample(self, phase):
        with self._lock:
            row = {"ts": time.time(), "phase": phase, **self._read()}
            with self.raw_path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(row) + "\n")
            if phase not in self._metrics:
                self._metrics[phase] = _stats(RESOURCE_FIELDS)
            _observe(self._metrics[phase], row)
            self._counts[phase] += 1
            return row

    def _run(self):
        try:
            while not self._stop.wait(self._interval):
                self.sample("during")
        except OSError as exc:
            self._error = str(exc)

    def __enter__(self):
        if self._thread is not None:
            raise RuntimeError("resource sampler already started")
        self.sample("during")
        self._thread = threading.Thread(target=self._run, name="daily-resource-sampler", daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_exc):
        self._stop.set()
        if self._thread is not None:
            self._thread.join()

    def summary(self):
        with self._lock:
            missing = [phase for phase in ("before", "during", "after") if not self._counts[phase]]
            for phase, metrics in self._metrics.items():
                missing.extend(f"{phase}.{field}" for field, metric in metrics.items()
                               if metric["count"] < self._counts[phase])
            if self._error:
                missing.append("resource.sampler_error")
            return {
                "samples": dict(self._counts), "phases": {
                    phase: {field: dict(metric) for field, metric in metrics.items()}
                    for phase, metrics in self._metrics.items()
                },
                "missing": missing, "error": self._error, "raw": str(self.raw_path),
            }


def _rebuild_counts():
    return {"total": 0, "zero_tables": 0, "unknown_tables": 0}


def _minute() -> Minute:
    return {"requests": 0, "requests_by_route": {}, "rebuilds": _rebuild_counts()}


def _count_rebuild(counts, tables):
    counts["total"] += 1
    counts["zero_tables"] += tables == 0
    counts["unknown_tables"] += tables is None


def summarize_ultra(log_dir, raw_path, *, minutes_path=None):
    """Read sealed private ultra-log segments and retain the relevant JSONL.

    The default minute artifact is adjacent to the raw artifact. Minute and
    route groups have fixed bounds. The raw artifact keeps overflow records.
    """
    raw_path = Path(raw_path)
    minutes_path = Path(minutes_path) if minutes_path is not None else raw_path.with_name("ultra-minutes.jsonl")
    segments = [segment.path for segment in ultralog.segments(Path(log_dir))]
    counters = Counter()
    completed_polls = dict.fromkeys(POLL_ROUTES, 0)
    metrics = _stats(REQUEST_FIELDS)
    rebuilds = _rebuild_counts()
    startup = {}
    minutes: dict[int, Minute] = {}

    with raw_path.open("x", encoding="utf-8") as raw:
        for segment in segments:
            for row in _records(segment, counters):
                kind, message = row.get("kind"), row.get("message", "")
                request = kind == "request"
                rebuild = kind == "log" and isinstance(message, str) and message.startswith("views rebuilt:")
                if kind == "log" and isinstance(message, str) and message.startswith("git logs warm:"):
                    startup.setdefault("git", {"ts": row["ts"]})
                elif kind == "log" and message == "task statistics warm":
                    startup.setdefault("analytics", {"ts": row["ts"]})
                elif kind == "log" and message == "task statistics not warmed":
                    counters["analytics_failed"] += 1
                elif not (request or rebuild):
                    continue
                raw.write(json.dumps(row, ensure_ascii=True) + "\n")
                if not (request or rebuild):
                    continue
                minute = int(row["ts"] // 60)
                if minute not in minutes and len(minutes) < MAX_MINUTES:
                    minutes[minute] = _minute()
                bucket = minutes.get(minute)
                if bucket is None:
                    counters["out_of_budget"] += 1
                if request:
                    counters["requests"] += 1
                    route, status = row.get("route"), row.get("status")
                    if (isinstance(route, str) and route in completed_polls and row.get("method") == "GET"
                            and row.get("complete") is True and type(status) is int and 200 <= status < 300):
                        completed_polls[route] += 1
                    _observe(metrics, row)
                    # Routes without the ViewStore dependency emit an explicit null.
                    # Missing field keys still indicate incomplete evidence.
                    for field in REQUEST_FIELDS:
                        if field == "dispatch_ms" and field in row and row[field] is None:
                            continue
                        if not _number(row.get(field)):
                            counters[f"missing_{field}"] += 1
                    if bucket is not None:
                        bucket["requests"] += 1
                        routes = bucket["requests_by_route"]
                        route = row.get("route")
                        if not isinstance(route, str) or len(route) > 256 or (
                            route not in routes and len(routes) >= MAX_ROUTES
                        ):
                            route = "(other)"
                        if route not in routes:
                            routes[route] = _stats(REQUEST_FIELDS)
                        _observe(routes[route], row)
                else:
                    table_count = REBUILD_TABLES.search(message)
                    tables = int(table_count[1]) if table_count else None
                    _count_rebuild(rebuilds, tables)
                    if bucket is not None:
                        _count_rebuild(bucket["rebuilds"], tables)

    with minutes_path.open("x", encoding="utf-8") as stream:
        for minute, bucket in sorted(minutes.items()):
            stream.write(json.dumps({"minute_ts": minute * 60, **bucket}) + "\n")

    missing = []
    if not segments:
        missing.append("ultralog.segments")
    for field in ("invalid", "unreadable", "out_of_budget"):
        if counters[field]:
            missing.append(f"ultralog.{field}")
    if not counters["requests"]:
        missing.append("request")
    else:
        missing.extend(f"request.{field}" for field in REQUEST_FIELDS
                       if counters[f"missing_{field}"] or not metrics[field]["count"])
    if not rebuilds["total"]:
        missing.append("rebuild")
    missing.extend(f"startup.{phase}" for phase in ("git", "analytics") if phase not in startup)
    if counters["analytics_failed"]:
        missing.append("startup.analytics_failed")
    return {
        "segments": len(segments), "invalid_records": counters["invalid"],
        "requests": counters["requests"], "request_metrics": metrics, "completed_polls": completed_polls,
        "rebuilds": rebuilds, "startup": startup, "missing": missing,
        "raw": str(raw_path), "minutes": str(minutes_path),
    }
