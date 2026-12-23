"""Optional server timings. No body contents, query values or session IDs."""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import deque
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from functools import wraps
from threading import Lock
from typing import TYPE_CHECKING, Literal, ParamSpec, TypeVar

from . import cpuprofile, logbook, ultralog

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

    from .db import ViewStore

KEY = "monitor.request_profile"
log = logging.getLogger("sp.profile")
P = ParamSpec("P")
T = TypeVar("T")


def _ms(start: float, end: float | None) -> float | None:
    return None if end is None else round(1000 * (end - start), 3)


def _thread_cpu_resolution_ms() -> float:
    clock = time.get_clock_info("thread_time")
    # GetThreadTimes reports 100 ns units, with a default accounting tick of 15.625 ms.
    resolution = clock.resolution * 1000
    return max(resolution, 15.625) if clock.implementation == "GetThreadTimes()" else resolution


def _duration_fields(
    start: float | None, end: float | None, cpu_ms: float | None, resolution_ms: float,
) -> dict[str, float | None]:
    if start is None or end is None:
        return {"wall_ms": None, "thread_cpu_ms": None}
    wall_ms = 1000 * (end - start)
    return {"wall_ms": round(wall_ms, 3), "thread_cpu_ms": cpu_ms if wall_ms >= resolution_ms else None}


@dataclass(frozen=True)
class WorkerTimings:
    queued: float
    entered: float | None = None
    returned: float | None = None
    resumed: float | None = None
    loop_ready: float | None = None
    cpu_ms: float | None = None

    def fields(self, start: float, resolution_ms: float) -> dict[str, float | None]:
        return {"queued_ms": _ms(start, self.queued), "entered_ms": _ms(start, self.entered),
                "returned_ms": _ms(start, self.returned), "resumed_ms": _ms(start, self.resumed),
                "loop_ready_delay_ms": _ms(self.queued, self.loop_ready),
                **_duration_fields(self.entered, self.returned, self.cpu_ms, resolution_ms)}


@dataclass(frozen=True)
class RebuildStage:
    name: str
    started: float
    ended: float | None = None
    cpu_ms: float | None = None


class RebuildTimings:
    """Keep only recent stages of this store's single serialized rebuild."""

    def __init__(self) -> None:
        self.lock = Lock()
        self.recent: deque[RebuildStage] = deque(maxlen=16)
        self.active: RebuildStage | None = None

    def overlapping(self, start: float, end: float, resolution_ms: float) -> list[dict[str, str | float | None]]:
        with self.lock:
            stages = (*self.recent, self.active)
        rows = []
        for stage in stages:
            if stage is None or stage.started > end or (stage.ended is not None and stage.ended < start):
                continue
            finished = stage.ended if stage.ended is not None and stage.ended <= end else None
            rows.append({"stage": stage.name, "started_ms": _ms(start, stage.started),
                         "finished_ms": _ms(start, finished),
                         **_duration_fields(stage.started, finished, stage.cpu_ms, resolution_ms)})
        return rows


@contextmanager
def rebuild_stage(store: ViewStore, name: str):
    if not ultralog.enabled():
        yield
        return
    timings = store._rebuild_timings
    if timings is None:
        timings = store._rebuild_timings = RebuildTimings()
    start, cpu = time.perf_counter(), time.thread_time()
    with timings.lock:
        timings.active = RebuildStage(name, start)
    try:
        yield
    finally:
        finished = None
        if ultralog.enabled():
            cpu_ms = _ms(cpu, time.thread_time())
            finished = RebuildStage(name, start, time.perf_counter(), cpu_ms)
        with timings.lock:
            if finished is not None:
                timings.recent.append(finished)
            timings.active = None


@dataclass
class TerminalTimings:
    agent_links_ms: float = 0
    pid_walk_ms: float = 0
    full_map_attempts: int = 0
    in_pid_walk: bool = False


@dataclass
class Counts:
    sql_rows: int = 0
    response_rows: int | None = None
    started: float = 0
    dispatch_ms: float | None = None
    view_wait_ms: float = 0
    view_hold_ms: float = 0
    file_lock_wait_ms: float = 0
    view_depth: int = 0
    terminal: TerminalTimings | None = None
    worker: WorkerTimings | None = None

    def observe_terminal_display(self) -> None:
        if ultralog.trace_id.get():
            self.terminal = TerminalTimings()


# A worker thread inherits the request context and updates this request's own counters.
counts: ContextVar[Counts | None] = ContextVar("request_counts", default=None)


async def timed_worker(fn: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs) -> T:
    # Capture hooks import this module through file_safety without server dependencies.
    from starlette.concurrency import run_in_threadpool

    profile = counts.get() if ultralog.trace_id.get() and ultralog.enabled() else None
    if profile is None:
        return await run_in_threadpool(fn, *args, **kwargs)
    queued = time.perf_counter()
    loop_ready_at: float | None = None
    entered: float | None = None
    completion: tuple[float, float | None] | None = None

    def loop_ready() -> None:
        # Measure one event-loop turn at queue entry.
        nonlocal loop_ready_at
        if ultralog.enabled():
            loop_ready_at = time.perf_counter()

    def run() -> T:
        nonlocal entered, completion
        if not ultralog.enabled():
            return fn(*args, **kwargs)
        entered, cpu = time.perf_counter(), time.thread_time()
        try:
            return fn(*args, **kwargs)
        finally:
            if ultralog.enabled():
                cpu_ms = _ms(cpu, time.thread_time())
                completion = (time.perf_counter(), cpu_ms)

    callback = asyncio.get_running_loop().call_soon(loop_ready)
    try:
        return await run_in_threadpool(run)
    finally:
        if ultralog.enabled():
            # Cancellation can leave a worker running. Only publish what
            # it had reported when the request resumed.
            resumed = time.perf_counter()
            started, done = entered, completion
            returned, cpu_ms = done if done is not None and done[0] <= resumed else (None, None)
            if started is not None and started > resumed:
                started = None
            profile.worker = WorkerTimings(queued, started, returned, resumed, loop_ready_at, cpu_ms)
        callback.cancel()


def terminal_timings() -> TerminalTimings | None:
    profile = counts.get()
    return profile.terminal if profile is not None else None


def terminal_stage(stage: Literal["agent_links", "pid_walk"]):
    def decorate(fn):
        @wraps(fn)
        def timed(*args, **kwargs):
            timing = terminal_timings()
            is_pid = stage == "pid_walk"
            if timing is None or (is_pid and timing.in_pid_walk):
                return fn(*args, **kwargs)
            start = time.perf_counter()
            if is_pid:
                timing.in_pid_walk = True
            try:
                return fn(*args, **kwargs)
            finally:
                ms = 1000 * (time.perf_counter() - start)
                if is_pid:
                    timing.pid_walk_ms += ms
                    timing.in_pid_walk = False
                else:
                    timing.agent_links_ms += ms
        return timed
    return decorate


@contextmanager
def view_lock(lock):
    profile = counts.get()
    if profile is None or profile.view_depth:
        with lock:
            yield
        return
    start = time.perf_counter()
    with lock:
        acquired = time.perf_counter()
        profile.view_wait_ms += (acquired - start) * 1000
        profile.view_depth += 1
        try:
            yield
        finally:
            profile.view_hold_ms += (time.perf_counter() - acquired) * 1000
            profile.view_depth -= 1


class RequestProfile:
    def __init__(self, app: ASGIApp, *, owner) -> None:
        self.app = app
        self.owner = owner
        self.store = None
        self.sample_at = 0.0
        self.agents = (0, 0)

    def agent_counts(self, store) -> tuple[int, int]:
        now = time.monotonic()
        if self.store is not store or now - self.sample_at >= 5:
            rows = store.agent_snapshot()
            cutoff = time.time()
            active = 0
            for agent in rows:
                try:
                    at = datetime.fromisoformat(str(agent.get("last_active") or "")).timestamp()
                except (ValueError, OSError, OverflowError):
                    continue
                active += 0 <= cutoff - at <= 60
            self.agents = (len(rows), active)
            self.store, self.sample_at = store, now
        return self.agents

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        detailed = self.owner.state.profile_requests
        archive = ultralog.enabled()
        with cpuprofile.tracked(scope) if archive and scope["type"] != "lifespan" else nullcontext() as opened:
            if scope["type"] != "http" or not (detailed or archive):
                await self.app(scope, receive, send)
            else:
                await self._profiled(scope, receive, send, detailed, opened)

    async def _profiled(self, scope: Scope, receive: Receive, send: Send, detailed: bool,
                        opened: cpuprofile.OpenRequest | None) -> None:
        start = time.perf_counter()
        count = Counts(started=start)
        token = counts.set(count)
        trace = ultralog.trace_id.set(uuid.uuid4().hex) if opened is not None else None
        status, size, complete = 500, 0, False
        first = None
        end = None
        store = self.owner.state.store

        async def measured(message: Message) -> None:
            nonlocal status, size, complete, first, end
            await send(message)
            if message["type"] == "http.response.start":
                status = message["status"]
                first = time.perf_counter()
                if opened is not None:
                    opened.answered = True
            elif message["type"] == "http.response.body":
                size += len(message.get("body", b""))
                if not message.get("more_body", False):
                    complete = True
                    end = time.perf_counter()

        try:
            await self.app(scope, receive, measured)
        finally:
            counts.reset(token)
            finished = end or time.perf_counter()
            elapsed = finished - start
            agents, active = self.agent_counts(store)
            profile = {
                "method": scope["method"], "route": getattr(scope.get("route"), "path", None) or "(unmatched)",
                "status": status, "ms": round(1000 * elapsed, 2),
                "headers_ms": round(1000 * (first - start), 2) if first else None,
                "body_bytes": size, "complete": complete, "sql_rows": count.sql_rows,
                "response_rows": 0 if status == 304 else count.response_rows,
                "known_agents": agents, "active_agents_60s": active,
                "dispatch_ms": count.dispatch_ms, "view_wait_ms": round(count.view_wait_ms, 3),
                "view_hold_ms": round(count.view_hold_ms, 3), "file_lock_wait_ms": round(count.file_lock_wait_ms, 3),
            }
            if detailed:
                log.info("request profile", extra={"profile": profile})
            if trace is not None and opened is not None:
                try:
                    extra: dict[str, object] = {}
                    if ultralog.enabled() and 1000 * elapsed >= logbook.SLOW_REQUEST_MS:
                        if count.terminal is not None:
                            extra.update(agent_links_ms=round(count.terminal.agent_links_ms, 3),
                                         pid_walk={"ms": round(count.terminal.pid_walk_ms, 3),
                                                   "full_map_attempts": count.terminal.full_map_attempts})
                        if count.worker is not None or profile["route"] == "/api/terminal/sessions":
                            resolution = _thread_cpu_resolution_ms()
                            extra["thread_cpu_resolution_ms"] = resolution
                            if count.worker is not None:
                                extra["worker"] = count.worker.fields(start, resolution)
                            timings = getattr(store, "_rebuild_timings", None)
                            extra["rebuild_stages"] = [] if timings is None else timings.overlapping(
                                start, finished, resolution,
                            )
                    ultralog.emit("request", endpoint=opened.label, **profile, **extra)
                finally:
                    ultralog.trace_id.reset(trace)
