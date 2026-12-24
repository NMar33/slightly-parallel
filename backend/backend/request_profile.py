"""Optional server timings. No body contents, query values or session IDs.

The unit of work begins and ends here. While the ultra-log is on, a request, a
turn of a background loop and a start-up job each are one: ``Counts`` holds what
it used, ``counts`` says which one the running code is in. A work is sealed when
its record is written. Code that still runs in its context after that, a task or
a pool job that outlived it, is charged to a work of its own, which names the
sealed one in ``parent_work`` and carries ``after_parent``.

``request`` and ``loop`` records hold a whole work each. The others are ``work``
records, and one that lasts longer than ``SLICE_EVERY_S`` is written in slices:
each holds what was added since the one before, the last has ``partial: false``.
``result`` of a slice that is not the last says that nothing has failed so far.

A job of a thread pool is a work too (``WorkPool``; the pool of anyio, where the
routes that are plain functions run, while the ultra-log is on). A work that runs
on a pool's thread or on a thread of its own carries what the kernel counted for
that thread between the work's two ends. A work inside it on the same thread has
its own part, which is not in the outer one's. What a job of a request does to
the request's own counters (``sql_rows``, the waits for locks) stays there.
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
from collections.abc import Callable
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

from . import logbook, ultralog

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
ThreadKind = Literal["pool", "own"]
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


def _this_thread() -> _Thread | None:
    """None on the thread of an event loop: there the works take turns, and the thread's counters are nobody's."""
    if asyncio._get_running_loop() is not None:
        return None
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
    view_depth: int = 0
    terminal: TerminalTimings | None = None
    worker: WorkerTimings | None = None
    work: str = ""
    work_kind: WorkKind = "request"
    owner: str = NO_HANDLER
    parent: Counts | None = None        # while both are open
    parent_work: str = ""
    root_work: str = ""
    after_parent: bool = False          # the parent was sealed first
    children_open: int = 0
    sealed: bool = False
    slices: _Slices | None = None
    #: What the kernel counted for it, up to the last boundary, and the thread it runs on now.
    used: dict[str, float] = field(default_factory=dict)
    thread: _Thread | None = None
    thread_kind: ThreadKind | None = None
    #: A request's pool job: what it is charged with is the request's.
    charges_request: bool = False
    lock: Lock = field(default_factory=Lock)

    @classmethod
    def begin(cls, kind: WorkKind, owner: str, recorder: ultralog.Recorder, *, outlived: _Origin | None = None,
              until_silent: bool = False, **fields: Any) -> Counts:
        """A work that writes its own record. Its parent is the sealed work it ``outlived``, else the one
        this code runs in. Nobody else knows the new work yet."""
        now = time.perf_counter()
        work = cls(started=now, work=uuid.uuid4().hex, work_kind=kind, owner=owner)
        if trace := ultralog.trace_id.get():
            fields["trace"] = trace         # the writer's thread, which writes the slices, does not have it
        work.slices = _Slices(recorder, "loop" if kind == "loop" else "work", fields, now,
                              charged_at=now if until_silent else None)
        parent = (_pool_work.get() or counts.get()) if outlived is None else None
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
        return fields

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
        if parent is not None:
            with parent.lock:
                if not parent.sealed:
                    parent.children_open -= 1
        return fields

    def write_slice(self, now: float, *, last: bool) -> bool:
        """On the writer's thread. True when the work ended by it."""
        with self.lock:
            slices = self.slices
            if self.sealed or slices is None:
                return False
            if slices.charged_at is not None and (last or now - slices.charged_at >= SLICE_EVERY_S):
                self.sealed = True
                self._write("ok", partial=False)
                return True
            if last or now - slices.at >= SLICE_EVERY_S:
                self._write("ok", partial=True)
            return False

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
            **(self.used if thread is None else thread.used_by(self)),
        }
        if now["ms"] < _thread_cpu_resolution_ms():     # Windows counts a thread's CPU in ticks of 15.6 ms
            now.pop("cpu_ms", None)
        since = {name: round(value - slices.written.get(name, 0), 3) for name, value in now.items()}
        if slices.record == "loop":
            since["failed"] = result != "ok"
        slices.recorder.emit(slices.record, **slices.fields, **since,
                             **self.identity(result, partial=partial, slice=slices.count))
        slices.written, slices.count = {**slices.written, **now}, slices.count + 1

    def observe_terminal_display(self) -> None:
        if ultralog.trace_id.get():
            self.terminal = TerminalTimings()


# A worker thread inherits the request context and updates this request's own counters.
counts: ContextVar[Counts | None] = ContextVar("request_counts", default=None)
# The work of the pool job this code runs in, where ``counts`` stays the request's.
_pool_work: ContextVar[Counts | None] = ContextVar("pool_work", default=None)

# The works that write ``work`` records and have not ended, and by the sealed work those of the pool jobs that
# outlived it. The writer's thread sees a work from the moment it is here: it is put in complete.
_long: dict[str, Counts] = {}
_long_pool: dict[str, Counts] = {}
_long_lock = Lock()


def current() -> Counts | None:
    """The work this code is in: never a sealed one."""
    work = counts.get()
    return _outlived(work) if work is not None and work.sealed else work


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
            self.in_pool = _pool_work.set(work)
        else:
            self.found, self.in_pool = counts.set(work), _pool_work.set(None)
        self.was: Counts | None = None
        self.thread = _this_thread()
        if self.thread is not None:
            self.was = self.thread.switch(work)
            work.thread, work.thread_kind = self.thread, self.thread.kind
        if work.slices is not None and work.slices.record == "work":
            with _long_lock:
                if not work.sealed:         # cut off while it was beginning
                    _long[work.work] = work
        return work

    def __exit__(self, _kind: object, exc: BaseException | None, _where: object) -> None:
        if self.thread is not None:
            self.thread.switch(self.was)
            self.work.thread = None
        _pool_work.reset(self.in_pool)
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
    for found in (_pool_work.get(), counts.get()):
        if found is not None and not found.sealed and found.parent_work == origin.work:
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
    coro = task.get_coro()
    frame = getattr(coro, "cr_frame", None)
    module = frame.f_globals.get("__name__") if frame is not None else type(coro).__module__
    return f"{module}:{getattr(coro, '__qualname__', type(coro).__qualname__)}"


def _task_ended(late: Counts, task: asyncio.Task[Any]) -> None:
    # Not exception(): that marks the failure as seen, and asyncio would no longer report it.
    _end_long(late, "cancelled" if task.cancelled() else _result_of(getattr(task, "_exception", None)))


def write_slices(recorder: ultralog.Recorder, last: bool) -> None:
    """Called by the ultra-log's writer between its batches."""
    if not _long:
        return
    now = time.perf_counter()
    with _long_lock:
        works = [work for work in _long.values() if work.slices is not None and work.slices.recorder is recorder]
    for work in works:
        if work.write_slice(now, last=last):
            with _long_lock:
                _long.pop(work.work, None)
                if _long_pool.get(work.parent_work) is work:
                    _long_pool.pop(work.parent_work)


ultralog.write_slices = write_slices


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
        work, asked = self.work, counts.get()
        work.charges_request = asked is not None and asked.work_kind == "request" and not asked.sealed
        work.used["pool_queue_ms"] = 1000 * (time.perf_counter() - work.started)
        if (thread := _this_thread()) is not None:
            thread.kind = "pool"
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
        if (thread := _this_thread()) is not None:
            thread.kind = "pool"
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
    profile = current()
    if profile is None or profile.view_depth:
        with lock:
            yield
        return
    start = time.perf_counter()
    with lock:
        acquired = time.perf_counter()
        profile.charge("view_wait_ms", (acquired - start) * 1000)
        profile.view_depth += 1
        try:
            yield
        finally:
            profile.charge("view_hold_ms", (time.perf_counter() - acquired) * 1000)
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
        if scope["type"] != "http" or not (detailed or archive):
            await self.app(scope, receive, send)
            return
        start = time.perf_counter()
        count = Counts(started=start)
        if archive:
            count.work = uuid.uuid4().hex
            measure_anyio_jobs()
        token = counts.set(count)
        trace = ultralog.trace_id.set(count.work) if archive else None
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
            if trace is not None:
                if (handler := scope.get("endpoint")) is not None:
                    count.owner = ultralog.function_name(handler)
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
                    ultralog.emit("request", **profile, **identity, **extra)
                finally:
                    ultralog.trace_id.reset(trace)
