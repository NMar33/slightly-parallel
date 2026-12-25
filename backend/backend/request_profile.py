"""Optional server timings. No body contents, query values or session IDs.

The unit of work begins and ends here. While the ultra-log is on, a request, a
turn of a background loop and a start-up job each are one: ``Counts`` holds what
it used, ``counts`` says which one the running code is in. A work is sealed when
its record is written. Code that still runs in its context after that, a task or
a pool job that outlived it, is charged to a work of its own, which names the
sealed one in ``parent_work`` and carries ``after_parent``.

A ``request`` record holds a whole work. The others are ``work``
records, and one that lasts longer than ``SLICE_EVERY_S`` is written in slices:
each holds what was added since the one before, the last has ``partial: false``.
``result`` of a slice that is not the last says that nothing has failed so far.

A job of a thread pool is a work too (``WorkPool``; the pool of anyio, where the
routes that are plain functions run, while the ultra-log is on). A work that runs
on a pool's thread or on a thread of its own carries what the kernel counted for
that thread between the work's two ends. A work inside it on the same thread has
its own part, which is not in the outer one's. What a job of a request does to
the request's own counters (``sql_rows``, ``view_wait_ms``) stays there.

What a work waited for (worklocks.py) is its own, a pool job's too: the sums
``lock_wait_ms``, ``notify_wait_ms`` and ``file_wait_ms``, and in ``waits`` the
longest of the waits, each with the work that held the lock or gave the notice.

On the thread of an event loop works take turns, so there the CPU is counted by
the steps of its tasks (``follow_ultra_log``): each step goes to the work its own
task is in. A task made inside a work is a work too. A small one that ends before
that work does leaves no record: it is counted in its parent. A task made outside
any work, the server's own loops and the web server's, shares one work with the
others of its coroutine.
"""
from __future__ import annotations

import asyncio
import functools
import logging
import os
import threading
import time
import uuid
import weakref
from collections import deque
from collections.abc import Callable, Coroutine
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import Context, ContextVar, Token
from dataclasses import dataclass, field
from datetime import datetime
from functools import wraps
from threading import Lock
from typing import TYPE_CHECKING, Any, Literal, ParamSpec, TypeVar

try:
    import resource
except ImportError:     # Windows
    resource = None

from . import hookshared, logbook, ultralog

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

    from .db import ViewStore

KEY = "monitor.request_profile"
NO_HANDLER = "(no handler)"
#: How often a long work writes what it used since its last record.
SLICE_EVERY_S = 60.0
#: What a work is charged with, as its record names it.
_CHARGED = ("sql_rows", "view_wait_ms", "view_hold_ms", "file_lock_wait_ms")
#: The version of the fields every record of a work has.
WORK_SCHEMA = 1
#: Where the kernel counts for the thread that asks. Linux only.
_THREAD_DIR = "/proc/thread-self"
_READ_BYTES = 1024
#: The lines of ``io``, as a record names them.
_IO_FIELDS = {
    b"rchar": "read_logical_bytes", b"wchar": "write_logical_bytes",
    b"syscr": "read_calls_count", b"syscw": "write_calls_count",
    b"read_bytes": "read_physical_bytes", b"write_bytes": "write_physical_bytes",
    b"cancelled_write_bytes": "write_cancelled_bytes",
}
# The CPU clock of one thread, readable from another. Not on macOS and Windows.
_clock_of_thread = getattr(time, "pthread_getcpuclockid", None)
_read_clock = getattr(time, "clock_gettime", None)
ThreadKind = Literal["pool", "own", "loop"]
#: A child task that used less CPU than this is counted in its parent.
FOLD_BELOW_MS = 20
#: How many of its waits a record tells one by one: the longest.
WAITS_MAX = 16
WaitKind = Literal["lock", "notify", "file"]
WorkKind = Literal["request", "loop", "pool", "task", "rebuild", "start"]
Result = Literal["ok", "error", "cancelled"]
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
class _Slices:
    """How a work that writes its own record has been written so far."""
    recorder: ultralog.Recorder
    record: Literal["loop", "work"]
    fields: dict[str, Any]
    at: float                       # the last record, or the start
    count: int = 0
    written: dict[str, float] = field(default_factory=dict)
    #: Of pool jobs that outlived a sealed work. Nobody says when they end: closed when nothing came for a while.
    charged_at: float | None = None


class _Reading:
    """What the kernel had counted for one thread at one moment. A counter that could not be read is not in it."""
    __slots__ = ("values", "schedstat_size", "io_size")

    def __init__(self, values: dict[str, float], schedstat_size: int, io_size: int) -> None:
        self.values, self.schedstat_size, self.io_size = values, schedstat_size, io_size

    def since(self, before: _Reading) -> dict[str, float]:
        """What was counted between two readings, without the readings themselves: the kernel counts the
        first one's ``io`` after answering it, and the second one's ``schedstat`` before its ``io``."""
        spent = {name: value - before.values[name] for name, value in self.values.items() if name in before.values}
        if "read_calls_count" in spent:
            spent["read_calls_count"] = max(0, spent["read_calls_count"] - 1 - bool(self.schedstat_size))
            spent["read_logical_bytes"] = max(0, spent["read_logical_bytes"] - before.io_size - self.schedstat_size)
        return spent


def _close(files: tuple[int | None, ...]) -> None:
    for fd in files:
        if fd is not None:
            os.close(fd)


class _Thread:
    """The counters of the thread that made it, and the work that thread is in.

    Its two files are opened once: opening them for every reading costs ten times
    the reading. They are closed when this object goes, which is when its thread
    has ended and no work holds it."""

    def __init__(self) -> None:
        self.kind: ThreadKind = "own"
        self.lock = Lock()              # its own thread moves on while the writer's looks
        self.work: Counts | None = None
        self.last: _Reading | None = None
        self.clock = _clock_of_thread(threading.get_ident()) if _clock_of_thread is not None else None
        self.schedstat, self.io = self._open("schedstat"), self._open("io")
        weakref.finalize(self, _close, (self.schedstat, self.io)).atexit = False

    @staticmethod
    def _open(name: str) -> int | None:
        try:
            return os.open(f"{_THREAD_DIR}/{name}", os.O_RDONLY)
        except OSError:
            return None

    @staticmethod
    def _text(fd: int | None) -> bytes:
        if fd is None:
            return b""
        try:
            return os.pread(fd, _READ_BYTES, 0)
        except OSError:         # the thread has ended
            return b""

    def read(self, *, here: bool) -> _Reading:
        """``here``: on the thread itself. From another one its faults and switches cannot be asked for."""
        values: dict[str, float] = {}
        if here:
            values["cpu_ms"] = 1000 * time.thread_time()
        elif self.clock is not None and _read_clock is not None:
            try:
                values["cpu_ms"] = 1000 * _read_clock(self.clock)
            except OSError:
                pass
        schedstat, io = self._text(self.schedstat), self._text(self.io)
        if schedstat:
            values["runq_ms"] = int(schedstat.split()[1]) / 1e6
        for line in io.splitlines():
            name, _, value = line.partition(b": ")
            if name in _IO_FIELDS:
                values[_IO_FIELDS[name]] = int(value)
        if here and resource is not None and hasattr(resource, "RUSAGE_THREAD"):
            used = resource.getrusage(resource.RUSAGE_THREAD)
            values.update(vol_switches_count=used.ru_nvcsw, invol_switches_count=used.ru_nivcsw,
                          minor_faults_count=used.ru_minflt, major_faults_count=used.ru_majflt)
        return _Reading(values, len(schedstat) if here else 0, len(io))

    def switch(self, to: Counts | None) -> Counts | None:
        """On the thread itself: what was counted so far goes to the work it was in. Returns that work."""
        with self.lock:
            now, was = self.read(here=True), self.work
            if was is not None and self.last is not None:
                was.add_used(now.since(self.last))
            self.work, self.last = to, now if to is not None else None
        return was

    def used_by(self, work: Counts) -> dict[str, float]:
        """From any thread: what this work has used, the part that is still going on included."""
        with self.lock:
            used = dict(work.used)
            if self.work is work and self.last is not None:
                for name, value in self.read(here=False).since(self.last).items():
                    used[name] = used.get(name, 0) + value
        return used


_threads = threading.local()


class _LoopThread:
    """The thread of an event loop, and the work it is in. Only its CPU clock is read, at every turn: the
    kernel's other counters cost ten times that."""
    kind: ThreadKind = "loop"

    def __init__(self) -> None:
        self.work: Counts | None = None
        self.since = 0.0
        self.stepping = False                               # in a step of a measured task
        self.factory: _TaskFactory | None = None            # the one in use: steps are measured for it
        # Windows counts in ticks longer than a step: that says nothing about whose the time was.
        self.counts_cpu = _thread_cpu_resolution_ms() < 1

    def switch(self, to: Counts | None) -> Counts | None:
        """The CPU since the last switch goes to the work it was in. Returns that work."""
        now, was = time.thread_time(), self.work
        if was is not None and self.counts_cpu:
            was.used["cpu_ms"] += 1000 * (now - self.since)
        self.work, self.since = to, now
        return was

    def will_count(self, work: Counts, *, steps: int = 0) -> None:
        """This work will be counted here. Before anybody else knows it."""
        work.thread_kind = self.kind
        work.used.update(steps_count=steps, folded_tasks_count=0)
        if self.counts_cpu:
            work.used["cpu_ms"] = 0.0


def _loop_thread() -> _LoopThread:
    held = getattr(_threads, "loop", None)
    if held is None:
        held = _threads.loop = _LoopThread()
    return held


def _this_thread() -> _Thread | _LoopThread:
    if asyncio._get_running_loop() is not None:
        return _loop_thread()
    held = getattr(_threads, "held", None)
    if held is None:
        held = _threads.held = _Thread()
    return held


@dataclass(frozen=True)
class _Origin:
    """What a work needs to know of the sealed one it outlived."""
    work: str
    root_work: str
    owner: str

    @classmethod
    def of(cls, sealed: Counts) -> _Origin:
        if sealed.slices is not None and sealed.slices.charged_at is not None:
            # Itself a work of pool jobs, closed for its silence, and a job goes on: they outlived the same one.
            return cls(sealed.parent_work, sealed.root_work, sealed.owner)
        return cls(sealed.work, sealed.root_work or sealed.work, sealed.owner)


@dataclass(frozen=True, slots=True)
class _Wait:
    """A part of the time a work waited, and the one it waited for: its ``work`` and ``owner``, where known."""
    kind: WaitKind
    resource: str
    started: float
    ended: float
    holder: tuple[str, str] | None
    pid: int | None = None              # of a holder in another process

    def fields(self, since: float) -> dict[str, Any]:
        work, owner = self.holder or ("", "")
        held = {name: value for name, value in (("holder_work", work), ("holder_owner", owner), ("holder_pid", self.pid)) if value}
        return {"wait_kind": self.kind, "resource": self.resource, **held,
                "started_ms": round(1000 * (self.started - since), 3),
                "wait_ms": round(1000 * (self.ended - self.started), 3)}


@dataclass(eq=False)
class Counts:
    """One unit of work, with what it used itself: a work inside it has its own counters. ``work`` is
    empty while the ultra-log is off: then these are a request's plain counters."""
    sql_rows: int = 0
    response_rows: int | None = None
    started: float = 0
    dispatch_ms: float | None = None
    view_wait_ms: float = 0
    view_hold_ms: float = 0
    file_lock_wait_ms: float = 0
    terminal: TerminalTimings | None = None
    worker: WorkerTimings | None = None
    work: str = ""
    work_kind: WorkKind = "request"
    owner: str = NO_HANDLER
    parent: Counts | None = None        # while both are open
    parent_work: str = ""
    root_work: str = ""
    cause_work: str = ""                # who asked for it, where that is known apart from the parent
    after_parent: bool = False          # the parent was sealed first
    children_open: int = 0
    sealed: bool = False
    slices: _Slices | None = None
    #: What the kernel counted for it, up to the last boundary, and the thread it runs on now. On the loop's
    #: thread it changes without a lock, so there all its keys are in it before the writer's thread can see it.
    used: dict[str, float] = field(default_factory=dict)
    thread: _Thread | None = None
    thread_kind: ThreadKind | None = None
    #: A request's pool job: what it is charged with is the request's.
    charges_request: bool = False
    #: What runs a task's work. A task can be thrown away without an end.
    task: weakref.ref[_Stepped] | None = None
    #: The tasks of one coroutine that belong to no work: it has no end, and is silent while they are.
    shared: bool = False
    recorded_children: bool = False
    #: Another work's record names it: it has to have one of its own.
    named: bool = False
    #: An open request's: the function that answers it is found on the way.
    scope: Scope | None = None
    waited_ms: dict[WaitKind, float] = field(default_factory=lambda: {"lock": 0.0, "notify": 0.0, "file": 0.0})
    waits: list[_Wait] = field(default_factory=list)
    waits_cut: int = 0
    lock: Lock = field(default_factory=Lock)

    @classmethod
    def begin(cls, kind: WorkKind, owner: str, recorder: ultralog.Recorder, *, outlived: _Origin | None = None,
              until_silent: bool = False, context: Context | None = None, cause: str = "", **fields: Any) -> Counts:
        """A work that writes its own record. Its parent is the sealed work it ``outlived``, else the one
        this code runs in, or the ``context`` given. Nobody else knows the new work yet."""
        now = time.perf_counter()
        work = cls(started=now, work=uuid.uuid4().hex, work_kind=kind, owner=owner, cause_work=cause)
        if trace := ultralog.trace_id.get():
            fields["trace"] = trace         # the writer's thread, which writes the slices, does not have it
        work.slices = _Slices(recorder, "loop" if kind == "loop" else "work", fields, now,
                              charged_at=now if until_silent else None)
        parent = innermost(context) if outlived is None else None
        if parent is not None and parent.work:      # none: a request that began before the ultra-log was switched on
            with parent.lock:
                if parent.sealed:
                    outlived = _Origin.of(parent)
                else:
                    parent.children_open += 1
                    work.parent, work.parent_work, work.root_work = parent, parent.work, parent.root_work or parent.work
        if outlived is not None:        # by name only: holding it would keep a finished request in memory
            work.parent_work, work.root_work, work.after_parent = outlived.work, outlived.root_work, True
        return work

    def charge(self, name: str, amount: float) -> None:
        """Add to a counter; after the seal, to the work of whoever still runs in this context."""
        with self.lock:
            if not self.sealed:
                setattr(self, name, getattr(self, name) + amount)
                if self.slices is not None and self.slices.charged_at is not None:
                    self.slices.charged_at = time.perf_counter()
                return
        if (late := _outlived(self)) is not None:
            late.charge(name, amount)

    def waited(self, wait: _Wait) -> None:
        """Add a wait that is over; after the seal, to the work of whoever still runs in this context."""
        with self.lock:
            if not self.sealed:
                self.waited_ms[wait.kind] += 1000 * (wait.ended - wait.started)
                self._keep(wait)
                if self.slices is not None and self.slices.charged_at is not None:
                    self.slices.charged_at = time.perf_counter()
                return
        if (late := _outlived(self)) is not None:
            late.waited(wait)

    def _keep(self, wait: _Wait) -> None:
        self.waits.append(wait)
        if len(self.waits) > WAITS_MAX:
            self.waits.remove(min(self.waits, key=lambda kept: kept.ended - kept.started))
            self.waits_cut += 1

    def _waits(self, since: float) -> list[dict[str, Any]]:
        return [wait.fields(since) for wait in sorted(self.waits, key=lambda wait: wait.started)]

    def _wait_sums(self) -> dict[str, float]:
        return {**{f"{kind}_wait_ms": ms for kind, ms in self.waited_ms.items()}, "waits_cut_count": self.waits_cut}

    def measured(self) -> dict[str, Any]:
        """What the record of a whole request has beside the fields of its profile."""
        return {**{name: round(value, 3) for name, value in {**self.used, **self._wait_sums()}.items()},
                "waits": self._waits(self.started)}

    def add_used(self, spent: dict[str, float]) -> None:
        for name, value in spent.items():
            self.used[name] = self.used.get(name, 0) + value

    def identity(self, result: Result, *, partial: bool = False, slice: int = 0) -> dict[str, Any]:
        """The fields every record of a work has, and those of its parent if there is one."""
        fields: dict[str, Any] = {
            "schema": WORK_SCHEMA, "work": self.work, "work_kind": self.work_kind, "owner": self.owner, "result": result,
            "partial": partial, "slice": slice, "children_open_count": self.children_open,
        }
        if self.thread_kind is not None:
            fields["thread_kind"] = self.thread_kind
        if self.parent_work:
            after = self.after_parent or (self.parent is not None and self.parent.sealed)
            fields.update(parent_work=self.parent_work, root_work=self.root_work, after_parent=after)
            if after:       # started by it, and not waited for
                fields["cause_work"] = self.parent_work
        if self.cause_work:
            fields["cause_work"] = self.cause_work
        return fields

    def note(self, **facts: Any) -> None:
        """Say more of this work in the records it writes from now on."""
        with self.lock:
            if self.slices is not None:
                self.slices.fields.update(facts)

    def seal(self, result: Result) -> dict[str, Any]:
        """End the work: nothing changes in it from here on. Returns what its record says of it."""
        with self.lock:
            fields = self.identity(result)
            if self.sealed:
                return fields
            self.sealed = True
            if self.slices is not None:
                self._write(result, partial=False)
            parent, self.parent = self.parent, None
        _child_recorded(parent)
        return fields

    def fold(self) -> bool:
        """Count a small task that is over in the work it was made in, instead of a record. Not when a record
        names it, its own slice, a child's or that of a work that waited for it, nor when its parent is measured on another thread."""
        parent = self.parent
        if parent is None:
            return False
        # The only place that holds two works at once, the older one first. Both, so that the writer's thread
        # can put a slice of this work before the question or after the answer, not between them.
        with parent.lock, self.lock:
            used = self.used
            if (self.sealed or self.named or self.recorded_children or self.children_open or self.slices is None or self.slices.count
                    or used.get("cpu_ms", 0) >= FOLD_BELOW_MS or parent.sealed or parent.thread_kind != "loop"):
                return False
            parent.children_open -= 1
            parent.add_used({**used, "folded_tasks_count": 1 + used.get("folded_tasks_count", 0)})
            for name in _CHARGED:
                setattr(parent, name, getattr(parent, name) + getattr(self, name))
            for kind, ms in self.waited_ms.items():
                parent.waited_ms[kind] += ms
            for wait in self.waits:
                parent._keep(wait)
            parent.waits_cut += self.waits_cut
            self.sealed, self.parent = True, None
        return True

    def write_slice(self, now: float, *, last: bool) -> bool:
        """On the writer's thread. True when the work ended by it."""
        with self.lock:
            slices, parent = self.slices, None
            if self.sealed or slices is None:
                return False
            if self.task is not None and self.task() is None:       # thrown away without an end
                self.sealed = True
                self._write("cancelled", partial=False)
                parent, self.parent = self.parent, None
            elif self.shared and self.used["steps_count"] == slices.written.get("steps_count", 0):
                return False
            elif slices.charged_at is not None and (last or now - slices.charged_at >= SLICE_EVERY_S):
                self.sealed = True
                self._write("ok", partial=False)
            else:
                if last or now - slices.at >= SLICE_EVERY_S:
                    self._write("ok", partial=True)
                return False
        _child_recorded(parent)
        return True

    def _write(self, result: Result, *, partial: bool) -> None:
        """What was added since the last record of this work. The caller holds the lock."""
        slices = self.slices
        assert slices is not None
        slices.at = time.perf_counter()
        ended = slices.at if slices.charged_at is None else slices.charged_at
        thread = self.thread
        now: dict[str, float] = {
            "ms": 1000 * (ended - self.started),
            **{name: value for name in _CHARGED if (value := getattr(self, name)) or not self.charges_request},
            **(self.used if thread is None else thread.used_by(self)), **self._wait_sums(),
        }
        # The start of what this record covers, as a reader finds it: the moment of the record less its ``ms``.
        waits = self._waits(slices.at - (now["ms"] - slices.written.get("ms", 0)) / 1000)
        self.waits = []
        if now["ms"] < _thread_cpu_resolution_ms():     # Windows counts a thread's CPU in ticks of 15.6 ms
            now.pop("cpu_ms", None)
        since = {name: round(value - slices.written.get(name, 0), 3) for name, value in now.items()}
        if slices.record == "loop":
            since["failed"] = result != "ok"
        slices.recorder.emit(slices.record, **slices.fields, **since, waits=waits,
                             **self.identity(result, partial=partial, slice=slices.count))
        slices.written, slices.count = {**slices.written, **now}, slices.count + 1

    def observe_terminal_display(self) -> None:
        if ultralog.trace_id.get():
            self.terminal = TerminalTimings()


def _child_recorded(parent: Counts | None) -> None:
    """A work inside this one is over and has a record that names it. The caller holds no work's lock."""
    if parent is not None:
        with parent.lock:
            if not parent.sealed:
                parent.children_open -= 1
                parent.recorded_children = True


# A worker thread inherits the request context and updates this request's own counters.
counts: ContextVar[Counts | None] = ContextVar("request_counts", default=None)
# The work of the pool job or task this code runs in, where ``counts`` stays the request's.
_inner: ContextVar[Counts | None] = ContextVar("inner_work", default=None)

# The works that write ``work`` records and have not ended, and by the sealed work those of the pool jobs that
# outlived it. The writer's thread sees a work from the moment it is here: it is put in complete.
_long: dict[str, Counts] = {}
_long_pool: dict[str, Counts] = {}
_long_lock = Lock()


def innermost(context: Context | None = None) -> Counts | None:
    if context is None:
        return _inner.get() or counts.get()
    return context.get(_inner) or context.get(counts)


def named(work: Counts | None) -> tuple[str, str] | None:
    """How another work's record names this one, which from now on has to have a record itself."""
    if work is None or not work.work:
        return None
    work.named = True
    handler = work.scope.get("endpoint") if work.scope is not None else None
    return work.work, work.owner if handler is None else ultralog.function_name(handler)


#: The works that took a lock file, by their id: a mark in the table of the locks holds no more than that.
_took_files: weakref.WeakValueDictionary[str, Counts] = weakref.WeakValueDictionary()


def _file_taken() -> str:
    work = innermost()
    if work is None or not work.work:
        return ""
    _took_files[work.work] = work
    return work.work


ultralog.work_id = _file_taken


#: How a record names who holds a lock file: the work and its owner, or the kind of the other process and its number.
FileHolder = tuple[tuple[str, str], int | None]


def holder_of_file(mark: hookshared.LockMark) -> FileHolder:
    if mark.pid == os.getpid():
        return named(_took_files.get(mark.work)) or (mark.work, ""), None
    return (mark.work, f"process:{mark.kind}"), mark.pid


def waited(kind: WaitKind, resource: str, started: float, ended: float, holder: tuple[str, str] | None = None,
           pid: int | None = None) -> None:
    """The code that runs here waited: its innermost work did, a request's pool job and not the request."""
    if ultralog.enabled() and (work := innermost()) is not None and work.work:
        work.waited(_Wait(kind, resource, started, ended, holder, pid))


def _is_open_request(work: Counts | None) -> bool:
    """Whose pool jobs and tasks are charged to it, and not to works of their own."""
    return work is not None and work.work_kind == "request" and not work.sealed


def current() -> Counts | None:
    """The work this code is in: never a sealed one."""
    work = counts.get()
    return _outlived(work) if work is not None and work.sealed else work


def asked_by() -> str:
    """The name of the request, loop or job this code runs for, sealed or not; empty without one."""
    work = counts.get()
    return work.work if work is not None else ""


def _result_of(exc: BaseException | None) -> Result:
    return "ok" if exc is None else "cancelled" if isinstance(exc, asyncio.CancelledError) else "error"


class current_work:
    """Run code in this work, seal it at the end and leave what was found before: the work, if any, and
    what the thread was counted for. ``cut_off`` instead, from any thread, when that end will never come."""

    def __init__(self, work: Counts) -> None:
        self.work = work

    def __enter__(self) -> Counts:
        work = self.work
        self.found: Token[Counts | None] | None = None
        if work.charges_request:
            self.in_pool = _inner.set(work)
        else:
            self.found, self.in_pool = counts.set(work), _inner.set(None)
        self.thread = _this_thread()
        if isinstance(self.thread, _LoopThread):
            self.thread.will_count(work)        # no step of its own: it is a part of one that is another work's
        else:
            work.thread, work.thread_kind = self.thread, self.thread.kind
        self.was = self.thread.switch(work)
        if work.slices is not None:
            with _long_lock:
                if not work.sealed:         # cut off while it was beginning
                    _long[work.work] = work
        return work

    def __exit__(self, _kind: object, exc: BaseException | None, _where: object) -> None:
        self.thread.switch(self.was)
        self.work.thread = None
        _inner.reset(self.in_pool)
        if self.found is not None:
            counts.reset(self.found)
        _end_long(self.work, _result_of(exc))

    def cut_off(self) -> None:
        _end_long(self.work, "cancelled")


def _end_long(work: Counts, result: Result) -> None:
    work.seal(result)
    with _long_lock:
        _long.pop(work.work, None)


def start_job(fn: Callable[P, T]) -> Callable[P, T]:
    """A job of the server's start is a unit of work."""
    owner = ultralog.function_name(fn)

    @wraps(fn)
    def run(*args: P.args, **kwargs: P.kwargs) -> T:
        recorder = ultralog.current_recorder()
        if recorder is None:
            return fn(*args, **kwargs)
        with current_work(Counts.begin("start", owner, recorder)):
            return fn(*args, **kwargs)
    return run


def _outlived(sealed: Counts) -> Counts | None:
    """The work of the code that runs on in the context of a sealed one: one for a task, until the task
    ends; one for all pool jobs of the sealed work, until nothing was charged to it for a while (a callback of the loop counts as one of them)."""
    recorder = ultralog.current_recorder()
    if recorder is None or not sealed.work:
        return None
    origin = _Origin.of(sealed)
    for found in (_inner.get(), counts.get()):
        if found is not None and not found.sealed and (
                found.parent_work == origin.work or found.charges_request and found.root_work == origin.root_work):
            return found
    try:
        task = asyncio.current_task()
    except RuntimeError:        # no loop in this thread
        task = None
    if task is not None:
        late = Counts.begin("task", _task_owner(task), recorder, outlived=origin)
        with _long_lock:
            _long[late.work] = late
        counts.set(late)        # in the task's own context
        task.add_done_callback(functools.partial(_task_ended, late))
        return late
    with _long_lock:        # found or made in one go: all pool threads of a closed request share one
        late = _long_pool.get(origin.work)
        if late is None or late.sealed:
            late = Counts.begin("pool", origin.owner, recorder, outlived=origin, until_silent=True)
            _long_pool[origin.work] = _long[late.work] = late
        return late


def _task_owner(task: asyncio.Task[Any]) -> str:
    return _coroutine_name(task.get_coro())


def _coroutine_name(coro: Any) -> str:
    frame = getattr(coro, "cr_frame", None)
    module = frame.f_globals.get("__name__") if frame is not None else type(coro).__module__
    return f"{module}:{getattr(coro, '__qualname__', type(coro).__qualname__)}"


def _task_ended(late: Counts, task: asyncio.Task[Any]) -> None:
    # Not exception(): that marks the failure as seen, and asyncio would no longer report it.
    _end_long(late, "cancelled" if task.cancelled() else _result_of(getattr(task, "_exception", None)))


def write_slices(recorder: ultralog.Recorder, last: bool) -> None:
    """Called by the ultra-log's writer between its batches."""
    if not last and recorder is ultralog.current_recorder() and (marks := hookshared.lock_marks) is not None:
        marks.lend()
    if not _long:
        return
    now = time.perf_counter()
    with _long_lock:
        works = [work for work in _long.values() if work.slices is not None and work.slices.recorder is recorder]
    for work in works:
        if work.write_slice(now, last=last) or last:        # after the last one nobody asks for more
            with _long_lock:
                _long.pop(work.work, None)
                if _long_pool.get(work.parent_work) is work:
                    _long_pool.pop(work.parent_work)


ultralog.write_slices = write_slices


class _Stepped(Coroutine[Any, Any, Any]):
    """What a measured task runs instead of its coroutine: the same steps, and the CPU of each is given to the
    work this task is in at that moment. It answers for the coroutine whatever is asked of one."""
    __slots__ = ("coro", "thread", "factory", "work", "own", "fresh", "__weakref__")

    def __init__(self, coro: Coroutine[Any, Any, Any], factory: _TaskFactory, work: Counts) -> None:
        self.coro, self.thread, self.factory, self.work = coro, factory.thread, factory, work
        self.own = None if work.shared else work
        self.fresh = self.own is not None

    def __await__(self) -> _Stepped:
        return self

    def __iter__(self) -> _Stepped:
        return self

    def __next__(self) -> Any:
        return self.send(None)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.coro, name)

    def send(self, value: Any) -> Any:
        return self._step(self.coro.send, value)

    def throw(self, *exc: Any) -> Any:
        return self._step(self.coro.throw, *exc)

    def close(self) -> None:
        try:
            self.coro.close()
        except BaseException as exc:        # out of a ``finally`` of the coroutine
            self._ended(exc)
            raise
        self._ended(asyncio.CancelledError())

    def _step(self, go_on: Callable[..., Any], *value: Any) -> Any:
        thread = self.thread
        if thread.factory is not self.factory and not self._follow():
            return go_on(*value)
        if self.fresh:
            self._enter()
        self.work.used["steps_count"] += 1
        was, stepping, thread.stepping = thread.switch(self.work), thread.stepping, True
        try:
            sent = go_on(*value)
        except BaseException as exc:
            self._stop(was, stepping)
            self._ended(exc)
            raise
        self._stop(was, stepping)
        return sent

    def _stop(self, was: Counts | None, stepping: bool) -> None:
        self.thread.stepping = stepping
        work = self.thread.switch(was)      # the one it began with, or a request opened or closed meanwhile
        if work is not None:
            self.work = work

    def _follow(self) -> bool:
        """The ultra-log was switched since the last step. A task of no work goes on under the new log."""
        factory = self.thread.factory
        if factory is None or self.own is not None:
            return False
        self.factory, self.work = factory, factory.shared_work(self.coro)
        return True

    def _enter(self) -> None:
        """In the task's own context, before its first step."""
        self.fresh = False
        if self.work.charges_request:
            _inner.set(self.work)
        else:
            counts.set(self.work)
            _inner.set(None)

    def _ended(self, exc: BaseException) -> None:
        work = self.own
        if work is None or work.sealed:
            return
        result = _result_of(None if isinstance(exc, StopIteration) else exc)
        if result == "ok" and work.fold():
            with _long_lock:
                _long.pop(work.work, None)
        else:
            _end_long(work, result)


class _TaskFactory:
    """Makes the tasks of one loop while the ultra-log is on: ordinary ones, of a coroutine that is measured."""

    def __init__(self, loop: asyncio.AbstractEventLoop, recorder: ultralog.Recorder) -> None:
        self.before, self.recorder = loop.get_task_factory(), recorder
        self.thread = _loop_thread()
        self.thread.factory = self
        self.shared: dict[str, Counts] = {}

    def __call__(self, loop: asyncio.AbstractEventLoop, coro: Any, **options: Any) -> Any:
        if self.thread.factory is not self:         # out of use, and called by one that was set above it
            return self._make(loop, coro, options)
        if ultralog.current_recorder() is not self.recorder:
            _follow_on(loop)                        # switched, and nobody said so: from the next task on
            return self._make(loop, coro, options)
        context = options.get("context")
        inside = innermost(context)
        if inside is None or not inside.work:
            work = self.shared_work(coro)
            return self._make(loop, _Stepped(coro, self, work), options)
        work = Counts.begin("task", _coroutine_name(coro), self.recorder, context=context)
        work.charges_request = _is_open_request(counts.get() if context is None else context.get(counts))
        self.thread.will_count(work)
        stepped = _Stepped(coro, self, work)
        work.task = weakref.ref(stepped)
        with _long_lock:
            _long[work.work] = work
        return self._make(loop, stepped, options)

    def _make(self, loop: asyncio.AbstractEventLoop, coro: Any, options: dict[str, Any]) -> Any:
        return self.before(loop, coro, **options) if self.before is not None else asyncio.Task(coro, loop=loop, **options)

    def shared_work(self, coro: Any) -> Counts:
        name = _coroutine_name(coro)
        work = self.shared.get(name)
        if work is None:
            work = self.shared[name] = Counts.begin("task", name, self.recorder, context=Context())
            work.shared = True
            self.thread.will_count(work)
            with _long_lock:
                _long[work.work] = work
        return work


_task_factories: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _TaskFactory] = weakref.WeakKeyDictionary()
_following: weakref.WeakSet[asyncio.AbstractEventLoop] = weakref.WeakSet()


def follow_ultra_log(loop: asyncio.AbstractEventLoop) -> None:
    """Count the CPU of this loop's tasks by their steps whenever the ultra-log is on. On the loop's thread.
    While it is off the loop has the task factory it had, most often none."""
    _following.add(loop)
    _follow_on(loop)


def ultra_log_switched() -> None:
    """From any thread, after the ultra-log was switched."""
    for loop in list(_following):
        try:
            loop.call_soon_threadsafe(_follow_on, loop)
        except RuntimeError:        # closed
            pass


def _follow_on(loop: asyncio.AbstractEventLoop) -> None:
    recorder, factory = ultralog.current_recorder(), _task_factories.get(loop)
    if factory is not None:
        if factory.recorder is recorder:
            return
        # One set above ours since then keeps calling it: ours is out of use, and only hands on.
        factory.thread.factory = None
        del _task_factories[loop]
        if loop.get_task_factory() is factory:
            loop.set_task_factory(factory.before)
    if recorder is not None:
        factory = _task_factories[loop] = _TaskFactory(loop, recorder)
        loop.set_task_factory(factory)


def _job_owner(fn: Callable[..., Any]) -> str:
    """The function a pool is to run. A framework hands over a helper of its own with the route's function in it."""
    name = ultralog.function_name(fn)
    if isinstance(fn, functools.partial) and name.startswith(("fastapi.", "starlette.")):
        given = next((value for value in (*fn.args, *fn.keywords.values()) if callable(value)), None)
        if given is not None:
            return ultralog.function_name(given)
    return name


class _Job:
    """One job of a pool, a work from the moment it is handed over until it has run."""

    def __init__(self, fn: Callable[[], Any], recorder: ultralog.Recorder) -> None:
        self.context: Context | None = None
        inside = getattr(fn.func, "__self__", None) if isinstance(fn, functools.partial) else None
        if isinstance(fn, functools.partial) and isinstance(inside, Context) and fn.args:
            # asyncio.to_thread: a copy of the caller's context, and the function to run in it.
            self.context = inside
            fn = functools.partial(fn.args[0], *fn.args[1:], **fn.keywords)
        self.fn = fn
        self.work = Counts.begin("pool", _job_owner(fn), recorder)
        self.work.thread_kind = "pool"
        self.taken = False

    def _take(self) -> bool:
        """The pool's thread runs it, or whoever waited has dropped it: not both."""
        with self.work.lock:
            taken, self.taken = self.taken, True
        return not taken

    def __call__(self) -> Any:
        run = self._run if self._take() else self.fn
        return run() if self.context is None else self.context.run(run)

    def _run(self) -> Any:
        work = self.work
        work.charges_request = _is_open_request(counts.get())
        work.used["pool_queue_ms"] = 1000 * (time.perf_counter() - work.started)
        _this_thread().kind = "pool"
        with current_work(work):
            return self.fn()

    def drop(self) -> None:
        """It will not run any more, or has run."""
        if self._take():
            self.work.seal("cancelled")


class WorkPool(ThreadPoolExecutor):
    """The thread pool of this server: while the ultra-log is on, each job is a work.

    ``one_work`` names the function a pool of one thread serves for its whole life: its
    many small jobs are one work, which ends with the pool. A terminal's reader has a job
    for every piece of output, and a record for each would be most of the log."""

    def __init__(self, max_workers: int | None = None, thread_name_prefix: str = "", *,
                 one_work: Callable[..., Any] | None = None) -> None:
        super().__init__(1 if one_work is not None else max_workers, thread_name_prefix)
        self._owner = ultralog.function_name(one_work) if one_work is not None else ""
        self._recorder: ultralog.Recorder | None = None
        self._whole: current_work | None = None

    def submit(self, fn: Callable[..., T], /, *args: Any, **kwargs: Any) -> Future[T]:
        recorder = ultralog.current_recorder()
        if self._owner:
            if recorder is not self._recorder:
                self._change(recorder)
            return super().submit(fn, *args, **kwargs)
        if recorder is None:
            return super().submit(fn, *args, **kwargs)
        job = _Job(functools.partial(fn, *args, **kwargs) if args or kwargs else fn, recorder)
        try:
            future = super().submit(job)
        except BaseException:
            job.drop()
            raise
        future.add_done_callback(lambda _done: job.drop())
        return future

    def _change(self, recorder: ultralog.Recorder | None) -> None:
        """The one work begins and ends on the pool's thread, before and after the jobs it covers."""
        whole, self._whole, self._recorder = self._whole, None, recorder
        if whole is not None:
            try:
                ending = super().submit(whole.__exit__, None, None, None)
            except RuntimeError:        # shut down already, or the interpreter is ending
                whole.cut_off()
            else:
                ending.add_done_callback(lambda done: whole.cut_off() if done.cancelled() else None)
        if recorder is not None:
            whole = self._whole = current_work(Counts.begin("pool", self._owner, recorder))
            try:
                super().submit(self._begin, whole)
            except RuntimeError:
                whole.cut_off()
                raise

    @staticmethod
    def _begin(whole: current_work) -> None:
        _this_thread().kind = "pool"
        whole.__enter__()

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        if self._recorder is not None:
            self._change(None)
        super().shutdown(wait, cancel_futures=cancel_futures)


_loop_pools: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, WorkPool] = weakref.WeakKeyDictionary()


def install_loop_pool(loop: asyncio.AbstractEventLoop) -> WorkPool | None:
    """The pool of asyncio.to_thread and run_in_executor(None, …), one for a loop's whole life: a loop that is
    given another pool forgets the first, and stops only the last one's threads when it ends.

    A pool somebody else gave the loop is left alone (None): whoever made it may still be using it, so it
    is not ours to stop, and its jobs are only not measured. uvloop does not show the pool it has; there the
    server is the first to ask, and a pool the loop made for itself ends its threads when it is let go."""
    pool = _loop_pools.get(loop)
    if pool is None and getattr(loop, "_default_executor", None) is None:
        # Under the name the loop would give its own.
        pool = WorkPool(thread_name_prefix="uvloop" if type(loop).__module__.startswith("uvloop") else "asyncio")
        loop.set_default_executor(pool)
        _loop_pools[loop] = pool
    return pool


_plain_run_sync: Callable[..., Any] | None = None
_anyio_measured = False


def measure_anyio_jobs() -> None:
    """The pool of anyio, which starlette and fastapi use, is not a ThreadPoolExecutor: the one function they
    all go through is replaced, as the ultra-log replaces ``subprocess.Popen``, and put back by the first call
    that finds the ultra-log off."""
    global _plain_run_sync, _anyio_measured
    if not _anyio_measured:
        import anyio.to_thread

        _plain_run_sync, _anyio_measured = anyio.to_thread.run_sync, True
        anyio.to_thread.run_sync = _run_sync


async def _run_sync(func: Callable[..., Any], *args: Any, **options: Any) -> Any:
    global _anyio_measured
    plain = _plain_run_sync
    assert plain is not None
    recorder = ultralog.current_recorder()
    if recorder is None:
        import anyio.to_thread

        if anyio.to_thread.run_sync is _run_sync:
            anyio.to_thread.run_sync = plain
            _anyio_measured = False
        return await plain(func, *args, **options)
    job = _Job(functools.partial(func, *args) if args else func, recorder)
    try:
        return await plain(job, **options)
    finally:
        job.drop()


async def timed_worker(fn: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs) -> T:
    # Capture hooks import this module through file_safety without server dependencies.
    from starlette.concurrency import run_in_threadpool

    profile = counts.get() if ultralog.trace_id.get() and ultralog.enabled() else None
    if profile is None or profile.sealed:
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

    @wraps(fn)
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
            if not profile.sealed:
                profile.worker = WorkerTimings(queued, started, returned, resumed, loop_ready_at, cpu_ms)
        callback.cancel()


def terminal_timings() -> TerminalTimings | None:
    profile = counts.get()
    return profile.terminal if profile is not None and not profile.sealed else None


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
    """Hold a lock of the views. How long is counted once, for the outermost this thread holds in the same
    work. The wait for it is counted by the lock itself, for every one (worklocks.py)."""
    with lock:
        profile, outer = current(), getattr(_threads, "views_of", None)
        if profile is None or profile is outer:
            yield
            return
        acquired = time.perf_counter()
        _threads.views_of = profile
        try:
            yield
        finally:
            _threads.views_of = outer
            profile.charge("view_hold_ms", (time.perf_counter() - acquired) * 1000)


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
        if scope["type"] != "http" or not (detailed or archive):
            await self.app(scope, receive, send)
            return
        start = time.perf_counter()
        count = Counts(started=start)
        if archive:
            count.work, count.scope = uuid.uuid4().hex, scope
            measure_anyio_jobs()
        token = counts.set(count)
        trace = ultralog.trace_id.set(count.work) if archive else None
        steps = _loop_thread() if archive else None
        before = None
        if steps is not None and steps.stepping:        # else its task was made before the ultra-log was switched on
            steps.will_count(count, steps=1)        # the one it begins in
            before = steps.switch(count)
        result: Result = "ok"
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
            elif message["type"] == "http.response.body":
                size += len(message.get("body", b""))
                if not message.get("more_body", False):
                    complete = True
                    end = time.perf_counter()

        try:
            await self.app(scope, receive, measured)
        except BaseException as exc:
            result = _result_of(exc)
            raise
        finally:
            counts.reset(token)
            identity = {}
            if steps is not None and steps.work is count:
                steps.switch(before)
            if trace is not None:
                if (handler := scope.get("endpoint")) is not None:
                    count.owner = ultralog.function_name(handler)
                count.scope = None
                identity = count.seal("error" if result == "ok" and status >= 500 else result)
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
            if trace is not None:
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
                    ultralog.emit("request", **profile, **identity, **count.measured(), **extra)
                finally:
                    ultralog.trace_id.reset(trace)
