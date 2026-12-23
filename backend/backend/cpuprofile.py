"""Where the server's CPU goes, for the ultra-log. Runs only while the ultra-log is on.

A thread wakes 50 times a second, asks each thread's CPU clock what it spent
since the last look, and charges that to the stack the thread is on. Every
10 seconds the sums go to the log as one ``cpu`` record. Beside it, ``open``
counts files read again although nothing in them changed (``reread``).

In a ``cpu`` record, ``owners[].cpu_ms`` is the CPU of the span and
``max_call_span_cpu_ms`` the most that one call used inside it, while
``max_call_cpu_ms`` and ``running[].cpu_ms`` are the CPU of the whole call so
far. For a ``thread_root``, a thread's own target function, that is all its
thread spent since it was first seen.

On Linux a ``cpu`` record also says what the process moved to and from disk:
the kernel's own count per thread, read once per record. A thread's bytes are
shared among its owners by the CPU each spent on that thread: exact for the
thread, an estimate for the owner. ``disk_*`` is the sum over the threads there
are; bytes of native threads and of threads without an owner are unattributed.
``children_*`` is what the kernel's count for the process has beyond that: child
processes that ended (git, tmux) and threads that ended. Where the kernel gives
no such count the fields are left out. Written bytes count
when a page becomes dirty, so before any fsync, and not at all on a tmpfs.

Records hold function names, thread names, names of the store's and git's own files, counts and times:
no arguments, paths, chat ids or query values.

The owner "(no handler)" is a request before its route is found, or without one:
the same words as in the ``endpoint`` of its record.

Without a CPU clock per thread (mode "count": macOS, Windows) the threads whose
code moved between two looks share the CPU of that time, one core at most. When
none moved it is unattributed; native code beside a moving thread is not told
apart from it.

Known limits. Requests that were open when the ultra-log was switched on are not
in ``requests_open``. A call without a known start gets the CPU of the whole
look in which it is first seen, up to 20 ms too much. The sampler holds other
threads' frames for the length of one look: an object whose last reference goes
in that moment is finalised on the sampler's thread. The frame of a function
that a library's own thread calls, and before Python 3.13 what a pool thread's
last job held, stay until the next record at the latest. The CPU of native
threads (DuckDB's workers) and of threads shorter than one sample has no owner
and is written as unattributed. A call that spans two records has its CPU split
between them.
"""
from __future__ import annotations

import asyncio
import builtins
import ctypes
import gc
import inspect
import io
import itertools
import logging
import os
import stat
import sys
import sysconfig
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import Context, ContextVar
from functools import lru_cache
from pathlib import Path
from types import CodeType, FrameType
from typing import Any
from weakref import WeakKeyDictionary, ref

from . import ultralog

SAMPLE_EVERY_S = 0.02
CPU_EVERY_S = 10.0
REREAD_EVERY_S = 60.0
#: A call or a request this old is named in the record while it lasts.
LONG_CALL_S = 5.0
STACK_SHARE = 0.95
OWNER_STACKS_MAX = 20
STACK_FRAMES_MAX = 64
SEEN_FILES_MAX = 50_000
REREAD_ROWS_MAX = 200
STOP_WAIT_S = 15.0
#: A pool's own frame is among the first ones of its thread.
POOL_FRAMES_MAX = 8
CODE_NAMES_MAX = 20_000
OWNERS_MAX = 40
THREAD_ROWS_MAX = 20
RUNNING_ROWS_MAX = 50
OPEN_REQUEST_ROWS_MAX = 50
WARN_EVERY_S = 60.0
#: Kept in a full table by their disk bytes, however little CPU they used.
DISK_ROWS_MIN = 5
IO_FILE_BYTES = 1024
_TASKS_DIR = "/proc/self/task"
_PROCESS_IO = "/proc/self/io"

log = logging.getLogger("sp.cpuprofile")
#: Any other ending can be an id or a name (``x.ec685c49``).
_EXTENSIONS = frozenset({
    ".json", ".jsonl", ".csv", ".md", ".txt", ".log", ".lock", ".toml", ".yaml", ".yml", ".py", ".js", ".ts",
    ".html", ".css", ".png", ".jpg", ".gz", ".sqlite", ".db", ".tmp",
})
#: The names git gives its own files, the same in every repository.
_GIT_FILES = frozenset({"HEAD", "ORIG_HEAD", "FETCH_HEAD", "index", "config", "packed-refs", "description"})
_built_in_open = io.open

# What a frame is, as far as finding the owner goes.
_OWN, _WRAPPER, _LIBRARY, _STANDARD, _FRAMEWORK, _ROUTING, _LOOP = 0, 1, 2, 3, 4, 5, 6

_PACKAGE = __name__.rpartition(".")[0]
_WRAPPERS = frozenset({
    f"{_PACKAGE}.server:_run_storage_job", f"{_PACKAGE}.server:_run_background_write",
    f"{_PACKAGE}.server:_configure_root_switch.<locals>.run_background_write",
})
_WRAPPER_PREFIXES = (f"{_PACKAGE}.ultralog:measured.", f"{_PACKAGE}.request_profile:", f"{__name__}:_CountedOpen.")
_MEASURED = f"{_PACKAGE}.ultralog:measured.<locals>.decorator.<locals>.run"
NO_HANDLER = "(no handler)"
_LOOP_FRAMES = frozenset({
    "asyncio.runners:Runner.run", "asyncio.events:Handle._run", "asyncio.base_events:BaseEventLoop.run_until_complete",
    "asyncio.base_events:BaseEventLoop.run_forever", "asyncio.base_events:BaseEventLoop._run_once",
    "uvicorn.server:Server.run", "uvicorn._compat:asyncio_run",
})
_WAITING_MODULES = frozenset({"threading", "queue", "selectors", "concurrent.futures.thread"})
#: Whose worker threads run a job in the context of whoever handed it over.
_POOL_MODULES = frozenset({"anyio._backends._asyncio", "concurrent.futures.thread"})
_STANDARD_DIRS = tuple({
    path + os.sep for found in (sysconfig.get_path("stdlib"), os.path.dirname(os.__file__))
    for path in (found, os.path.realpath(found))
})


_warned: dict[str, float] = {}


def _warn(message: str, detail: str = "", *, trace: bool = False) -> None:
    """Each message at most once a minute, whoever it comes from."""
    now = time.monotonic()
    if now - _warned.get(message, float("-inf")) >= WARN_EVERY_S:
        _warned[message] = now      # first, so that an open made by the logging itself cannot come back here
        log.warning("%s%s", message, detail, exc_info=trace)


def code_version() -> str:
    """The release and the code it runs: two trains of one release differ."""
    from . import __version__
    from .disk_catalogue import code_fingerprint
    return f"{__version__}+{code_fingerprint()}"


class _Code:
    """One function as the records name it."""
    __slots__ = ("code", "kind", "name", "module", "number")

    def __init__(self, frame: FrameType, number: int) -> None:
        self.code: CodeType = frame.f_code      # held, so that its id() stays its own
        self.module = str(frame.f_globals.get("__name__") or "?")
        self.name = f"{self.module}:{self.code.co_qualname}"
        self.number = number
        self.kind = self._kind()

    def _kind(self) -> int:
        if self.name in _LOOP_FRAMES:
            return _LOOP
        if self.name in _WRAPPERS or self.name.startswith(_WRAPPER_PREFIXES):
            return _WRAPPER
        file = self.code.co_filename
        if file.startswith("<"):        # frozen, or generated: a named tuple's, a dataclass's
            return _STANDARD
        if self.module.startswith(_PACKAGE + "."):
            return _OWN
        if self.module in ("starlette.routing", "fastapi.routing"):
            return _ROUTING
        if self.module.startswith(("starlette.", "fastapi.")):
            return _FRAMEWORK
        if "site-packages" in file or "dist-packages" in file:
            return _LIBRARY
        # By name too: the library can be reached through a link this process does not know.
        if self.module.partition(".")[0] in sys.stdlib_module_names or file.startswith(_STANDARD_DIRS):
            return _STANDARD
        return _OWN


_codes: dict[int, _Code] = {}
_numbers = itertools.count(1)


def _walk(frame: FrameType | None) -> tuple[list[FrameType], list[_Code]]:
    """The frames of a stack and their functions, outermost first."""
    frames: list[FrameType] = []
    codes: list[_Code] = []
    while frame is not None:
        code = frame.f_code
        known = _codes.get(id(code))
        if known is None:
            known = _codes[id(code)] = _Code(frame, next(_numbers))
        frames.append(frame)
        codes.append(known)
        frame = frame.f_back
    frames.reverse()
    codes.reverse()
    return frames, codes


class OpenRequest:
    """One request or socket between its first byte and its end."""
    __slots__ = ("scope", "started", "answered", "closed", "call", "_endpoint", "_route")

    def __init__(self, scope: Any) -> None:
        self.scope = scope
        self.started = time.monotonic()
        self.answered = self.closed = False
        self.call: _Call | None = None
        self._endpoint = self._route = ""

    def close(self) -> None:
        """Keep the names only: a task started by the request holds this
        object, and through the scope it would hold headers and cookies."""
        self._endpoint, self._route = self.endpoint, self.route
        self.closed = True
        self.scope = None

    @property
    def endpoint(self) -> str:
        """The route handler's name; empty until the router found one."""
        scope = self.scope
        if not self._endpoint and scope is not None and (fn := scope.get("endpoint")) is not None:
            self._endpoint = ultralog.function_name(fn)
        return self._endpoint

    @property
    def label(self) -> str:
        """The endpoint as the records carry it: never empty."""
        return self.endpoint or NO_HANDLER

    @property
    def route(self) -> str:
        scope = self.scope
        found = getattr(scope.get("route"), "path", None) if scope is not None else self._route
        return found or "(unmatched)"


# Worker threads and tasks inherit the request's context, and with it this.
_request: ContextVar[OpenRequest | None] = ContextVar("cpuprofile_request", default=None)
_open_requests: dict[int, OpenRequest] = {}
_loops: dict[int, tuple[asyncio.AbstractEventLoop, threading.Thread]] = {}


def _note_loop() -> None:
    try:
        _loops[threading.get_ident()] = asyncio.get_running_loop(), threading.current_thread()
    except RuntimeError:
        pass


def _loop_of(thread: threading.Thread) -> asyncio.AbstractEventLoop | None:
    """The loop this thread runs. Another thread can have the ident of one that ended."""
    loop, of = _loops.get(thread.ident or 0, (None, None))
    return loop if of is thread and loop is not None and not loop.is_closed() else None


def _on_loop(thread: threading.Thread) -> bool:
    return _loop_of(thread) is not None or thread is threading.main_thread()


@contextmanager
def tracked(scope: Any) -> Iterator[OpenRequest]:
    """Know this request while it is open. Called only while the ultra-log is on."""
    _note_loop()
    request = OpenRequest(scope)
    if scope["type"] == "http":
        _open_requests[id(request)] = request
    token = _request.set(request)
    try:
        yield request
    finally:
        # The reset can raise, when the context is another one by now: last.
        _open_requests.pop(id(request), None)
        request.close()
        _request.reset(token)


def _live(request: OpenRequest | None) -> OpenRequest | None:
    # A task started by a request can outlive it, and is then its own work.
    return None if request is None or request.closed else request


def _locals(frame: FrameType, *names: str) -> tuple[Any, ...]:
    """Read, never write: the mapping can be the thread's own. At module level
    and in a class body it is the live namespace, so those are not even read."""
    if not frame.f_code.co_flags & inspect.CO_OPTIMIZED:
        return (None,) * len(names)
    # Before Python 3.13 a function's frame keeps the copy made here, and an
    # idle worker what its last job held, until the next look at that frame:
    # every record looks at every thread.
    held = frame.f_locals
    return tuple(held.get(name) for name in names)


def _task_context(task: asyncio.Task | None) -> Context | None:
    if task is None:
        return None
    if (get_context := getattr(task, "get_context", None)) is not None:     # from Python 3.12
        return get_context()
    # Python 3.11 keeps it to itself. The task's own comes before those of its callbacks.
    return next((held for held in gc.get_referents(task) if isinstance(held, Context)), None)


def _context_of(job: Any) -> Context | None:
    """The context in what a pool holds of a job: itself, the ``context.run``
    of asyncio.to_thread's partial, or the item that carries the partial."""
    if isinstance(job, Context):
        return job
    for held in (job, getattr(job, "fn", None), getattr(job, "task", None)):     # up to Python 3.13, from 3.14
        if isinstance(held, tuple) and held:
            held = held[0]
        run = getattr(held, "func", None)
        if isinstance(found := getattr(run, "__self__", None), Context):
            return found
    return None


def _pool_job(frames: list[FrameType], codes: list[_Code]) -> tuple[Context | None, Any]:
    """The context a pool thread runs its job in, which names the request,
    and an object that lives as long as the job: its future or its context.

    Looked for in every frame of the pool, not in one function by its name:
    those are private and change between versions. Not found, the stack still
    has an owner, the program's first function on it."""
    context = job = None
    for frame, code in zip(frames[:POOL_FRAMES_MAX], codes):
        if code.module in _POOL_MODULES:
            for value in _locals(frame, "context", "self", "fn"):
                context = _context_of(value) if context is None else context
                job = getattr(value, "future", None) if job is None else job
    return context, context if job is None else job


def _owner(frames: list[FrameType], codes: list[_Code], request: OpenRequest | None, *,
           on_loop: bool) -> tuple[str, int, bool]:
    """Who pays for this stack, where its part of the stack starts, and
    whether a function of the program was found (False: only library code).

    A request's route handler; else the outermost function measured by the
    ultra-log, by the name its own record carries; else the program's first
    function on the stack: a thread's target, a pool's job."""
    start, own, measured, library = 0, -1, -1, -1
    routed = framework = False
    for i, code in enumerate(codes):
        kind = code.kind
        if kind == _STANDARD:
            continue
        if kind == _OWN:
            if own < 0:
                own = i
        elif kind == _WRAPPER:
            if measured < 0 and code.name == _MEASURED:
                measured = i
        elif kind == _LOOP and on_loop:     # what is outside the loop started the server
            start, own, measured, library = i + 1, -1, -1, -1
            routed = framework = False
        else:
            if library < 0:
                library = i
            if kind == _ROUTING:            # what is outside the router is middleware
                routed, own = True, -1
            elif kind == _FRAMEWORK:
                framework = True
    start = min(start, len(codes) - 1)      # a loop with nothing on it
    if request is not None and (endpoint := request.endpoint):
        return endpoint, next((i for i in range(start, len(codes)) if codes[i].name == endpoint), start), True
    # Without a name yet in the wrapper's very first step.
    if measured >= 0 and (name := _locals(frames[measured], "endpoint")[0]):
        return name, measured, True
    if own >= 0 and (routed or not framework):
        return codes[own].name, own, True
    if framework or routed:     # middleware before a route is found, or a request without one
        return NO_HANDLER, start, False
    # The server's own parsing, an idle pool thread.
    if library >= 0:
        return codes[library].name, library, False
    return codes[-1].name, start, False


def _starts_thread(outer: list[_Code]) -> bool:
    """Whether what these frames called is the target of threading.Thread:
    not a pool's job, a timer's function or a library thread's callback."""
    return all(code.kind == _WRAPPER or code.module == "threading" and code.name != "threading:Timer.run"
               for code in outer)


def _fills_thread(outer: list[_Code]) -> bool:
    """Whether what these frames called runs once in the thread's life."""
    return all(code.kind == _WRAPPER or code.module == "threading" for code in outer)


def _is_torn(thread: threading.Thread, codes: list[_Code]) -> bool:
    """Whether the walk lost the outer frames: the sampler can lose the
    interpreter lock half way, and a generator that yields meanwhile has
    nobody above it."""
    started_here = thread is not threading.main_thread() and not isinstance(thread, threading._DummyThread)
    return started_here and codes[0].module != "threading"


def _is_waiting(codes: list[_Code]) -> bool:
    return codes[-1].kind == _LOOP or codes[-1].module in _WAITING_MODULES


class _Call:
    """One call of an owner, or one request, with its CPU since it began.

    ``token`` tells it from the next call of the same function. The address of
    a frame does not: the next call's frame often gets the same one."""
    __slots__ = ("owner", "started", "cpu_ns", "token", "thread_root", "counted", "since_start")

    def __init__(self, owner: str, started: float, token: Any = None, *, thread_root: bool = False,
                 since_start: bool = False) -> None:
        self.owner, self.started, self.token, self.cpu_ns = owner, started, token, 0
        self.thread_root = thread_root
        self.counted = False
        self.since_start = since_start      # ``started`` is the call's start, not the first look at it

    def is_of(self, owner: str, token: Any) -> bool:
        held = self.token() if isinstance(self.token, ref) else self.token
        return self.owner == owner and held is token


class _Thread:
    __slots__ = ("thread", "clock", "last_ns", "waiting_ns", "idle", "call", "roots", "top", "owners")

    def __init__(self, thread: threading.Thread, clock: int | None, last_ns: int) -> None:
        self.thread, self.clock, self.last_ns = thread, clock, last_ns
        self.waiting_ns = 0     # spent, but the thread was idle again when looked at
        self.idle: tuple[str, _Code] | None = None      # as what it was seen idle
        self.call: _Call | None = None
        # The thread's own function, which outlives the measured calls inside it.
        # By name: a torn walk can miss that function once.
        self.roots: dict[str, _Call] = {}
        self.top: tuple[int, int] | None = None
        self.owners: Counter[str] = Counter()       # the CPU each spent here in this span


class _Owner:
    __slots__ = ("cpu_ns", "calls", "calls_started", "stacks")

    def __init__(self) -> None:
        self.cpu_ns = 0
        self.calls: Counter[_Call] = Counter()      # with the CPU of each in this span
        self.calls_started = 0
        self.stacks: Counter[tuple[int, ...]] = Counter()


def _thread_clock(native_id: int) -> int:
    # The kernel's number for a thread's CPU clock. pthread_getcpuclockid
    # gives the same, but may crash the process for a thread that just ended.
    return (~native_id << 3) | 6


def _has_thread_clocks() -> bool:
    try:
        clock = _thread_clock(threading.get_native_id())
        return sys.platform == "linux" and clock == time.pthread_getcpuclockid(threading.get_ident())
    except (AttributeError, OSError):
        return False


_Bytes = tuple[int, int]        # read, written


@lru_cache(maxsize=1)
def _system_calls() -> ctypes.PyDLL:
    libc = ctypes.PyDLL(None)
    libc.read.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t)
    libc.read.restype = ctypes.c_ssize_t
    return libc


def _io_bytes(path: str) -> _Bytes | None:
    """The disk counts in a /proc io file.

    Through PyDLL, which keeps the interpreter lock: Python's own file calls
    let it go, and with busy threads each of them then waits a switch interval
    to get it back. For fifty tasks that added up to a second without samples.
    The kernel answers these reads from memory."""
    if sys.platform != "linux":
        return None
    libc = _system_calls()
    fd = libc.open(os.fsencode(path), os.O_RDONLY | os.O_CLOEXEC)
    if fd < 0:      # the thread ended, or nothing is counted here
        return None
    held = ctypes.create_string_buffer(IO_FILE_BYTES)
    size = libc.read(fd, held, IO_FILE_BYTES)
    libc.close(fd)
    found = dict(line.split(b": ", 1) for line in held.raw[:max(0, size)].splitlines() if b": " in line)
    try:
        return int(found[b"read_bytes"]), int(found[b"write_bytes"])
    except (KeyError, ValueError):
        return None


def _disk_use() -> tuple[dict[int, _Bytes], _Bytes] | None:
    """Disk bytes of every task by its native id, and of the whole process."""
    try:
        ids = [int(name) for name in os.listdir(_TASKS_DIR)]
    except OSError:
        return None
    tasks = {task: found for task in ids if (found := _io_bytes(f"{_TASKS_DIR}/{task}/io")) is not None}
    total = _io_bytes(_PROCESS_IO)      # after the tasks: never less than their sum
    return (tasks, total) if tasks and total is not None else None


def _since(now: _Bytes, before: _Bytes) -> _Bytes:
    # Less than before: another task has the id of one that ended.
    return now if now[0] < before[0] or now[1] < before[1] else (now[0] - before[0], now[1] - before[1])


def _plus(a: _Bytes, b: _Bytes) -> _Bytes:
    return a[0] + b[0], a[1] + b[1]


def _bytes_fields(moved: _Bytes, prefix: str = "") -> dict[str, int]:
    return {f"{prefix}read_bytes": moved[0], f"{prefix}write_bytes": moved[1]}


def _heaviest(cpu: dict[str, int], moved: dict[str, _Bytes], limit: int) -> list[str]:
    """The names a table of ``limit`` rows keeps: by CPU, with a few places for the most bytes."""
    kept = set(sorted((n for n in cpu if sum(moved.get(n, (0, 0)))), key=lambda n: -sum(moved[n]))[:DISK_ROWS_MIN])
    by_cpu = sorted(cpu, key=lambda n: -cpu[n])
    for name in by_cpu:
        if len(kept) >= limit:
            break
        kept.add(name)
    return [name for name in by_cpu if name in kept]


def _ms(ns: float) -> float:
    return round(ns / 1e6, 1)


class Sampler:
    def __init__(self, emit: Callable[..., None], opens: OpenCounter, *, by_clock: bool | None = None) -> None:
        self.emit, self.opens = emit, opens
        self.by_clock = _has_thread_clocks() if by_clock is None else by_clock
        self._stop = threading.Event()
        self._threads: dict[int, _Thread] = {}
        self._tasks: WeakKeyDictionary[asyncio.Task, _Call] = WeakKeyDictionary()
        self._names: dict[int, str] = {}
        self._debt_ns = 0
        self._sampled_at = time.monotonic()
        # Read before the threads' clocks, and after them at the end of a span:
        # so the threads' sum is never above the process.
        self._next_from = self._process_ns, self._own_ns = time.process_time_ns(), 0
        self._look_up_threads(first=True)
        self._me: Any = None
        self._read_disk_and_memory()
        self._begin_span()
        self._reread_at = time.monotonic()
        self._thread = threading.Thread(target=self._run, name="sp-cpuprofile", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread.ident is not None:
            self._thread.join(timeout=STOP_WAIT_S)
            if self._thread.is_alive():
                _warn("the CPU profile's thread did not end in time")

    def _begin_span(self) -> None:
        self._span_at = time.monotonic()
        self._span_process_ns, self._span_own_ns = self._next_from
        self._lags: list[float] = []
        self._owners: dict[str, _Owner] = {}
        self._spent: Counter[str] = Counter()
        self._span_disk, self._span_rss = self._disk, self._rss
        for known in self._threads.values():
            known.owners.clear()
            known.waiting_ns, known.idle = 0, None      # not placed by now: the last span's unattributed
        self._names.clear()
        if len(_codes) > CODE_NAMES_MAX:
            _codes.clear()

    def _look_up_threads(self, *, first: bool = False) -> None:
        for thread in threading.enumerate():
            if thread.ident is None or thread.native_id is None:
                continue
            known = self._threads.get(thread.ident)
            if known is not None:
                if known.thread is thread:
                    continue
                self._settle(known)
            clock = _thread_clock(thread.native_id) if self.by_clock else None
            # A thread born since the last look spent all its CPU since then.
            old = first or isinstance(thread, threading._DummyThread)
            self._threads[thread.ident] = _Thread(thread, clock, (self._read(clock) or 0) if old else 0)

    @staticmethod
    def _read(clock: int | None) -> int | None:
        if clock is None:
            return None
        try:
            return time.clock_gettime_ns(clock)
        except OSError:     # the thread ended
            return None

    def _run(self) -> None:
        due = time.monotonic() + SAMPLE_EVERY_S
        while not self._stop.is_set():
            # Half the price of a timed wait on the event; a stop waits one look.
            time.sleep(max(0.0, due - time.monotonic()))
            now = time.monotonic()
            self._lags.append(now - due)
            due = max(due + SAMPLE_EVERY_S, now)
            last = now - self._span_at >= CPU_EVERY_S
            self._guarded(self._sample, last)
            if last:
                self._guarded(self._write_cpu)
            if now - self._reread_at >= REREAD_EVERY_S:
                self._guarded(self._write_reread)
        if self._lags:      # else the last look has just been written
            self._guarded(self._sample, True)
            self._guarded(self._write_cpu)
        self._guarded(self._write_reread)

    def _guarded(self, step: Callable[..., None], *args: Any) -> None:
        try:
            step(*args)
        except Exception:  # noqa: BLE001 — a measurement must not end over one odd stack
            _warn("the CPU profile missed a sample or a record", trace=True)

    def _sample(self, last: bool = False) -> None:
        """``last``: a record is written from this look."""
        current = sys._current_frames()
        me = threading.get_ident()
        if not current.keys() <= self._threads.keys():
            self._look_up_threads()
        spent = self._spent_by_clock(current, last) if self.by_clock else self._spent_by_movement(current, me)
        for ident, ns in spent.items():
            known = self._threads[ident]
            self._spent[known.thread.name] += ns
            if ident != me:
                self._charge(known, current[ident], ns)

    def _spent_by_clock(self, current: dict[int, FrameType], last: bool) -> dict[int, int]:
        if last:
            self._next_from = self._totals()
        spent = {}
        threads, clock_ns = self._threads, time.clock_gettime_ns
        for ident in current:
            known = threads.get(ident)
            if known is None or known.clock is None:
                continue
            try:
                total = clock_ns(known.clock)
            except OSError:     # another thread took its ident
                self._settle(self._threads.pop(ident))
                self._look_up_threads()
                known = self._threads.get(ident)
                total = self._read(known.clock) if known is not None else None
                if known is None or total is None:
                    continue
            if total > known.last_ns:
                spent[ident] = total - known.last_ns
                known.last_ns = total
        if last:
            self._process_ns, self._own_ns = self._totals()
        return spent

    @staticmethod
    def _totals() -> tuple[int, int]:
        """The process and, apart, the sampler's own cost: it runs in the sampler's thread."""
        return time.process_time_ns(), time.thread_time_ns()

    def _spent_by_movement(self, current: dict[int, FrameType], me: int) -> dict[int, int]:
        """No clock per thread here: the threads that moved since the last look
        share what the process used since then. Nobody moved, then it was
        native code or one long call, and it stays unattributed."""
        process_ns, own_ns = self._process_ns, self._own_ns
        self._next_from = self._process_ns, self._own_ns = self._totals()
        at, self._sampled_at = self._sampled_at, time.monotonic()
        # Two clocks that move in ticks, on Windows of 15.6 ms: the sampler's
        # tick can come before the process's, which then owes it.
        free_ns = self._debt_ns + self._process_ns - process_ns - (self._own_ns - own_ns)
        self._debt_ns = min(0, free_ns)
        moved = []
        for ident, frame in current.items():
            known = self._threads.get(ident)
            if known is None or ident == me:
                continue
            top = (id(frame), frame.f_lasti)
            if known.top is not None and known.top != top:
                moved.append(ident)
            known.top = top
        # Python code uses one core at most: the rest is native.
        share = min(max(0, free_ns), round(1e9 * (self._sampled_at - at))) // max(1, len(moved))
        return dict.fromkeys(moved, share) if share else {}

    def _settle(self, known: _Thread, now_in: tuple[str, _Code] | None = None) -> None:
        """CPU no look caught at work: to what the thread is in now, or was
        idle in. Neither is known, then it stays unattributed."""
        place = now_in or known.idle
        ns, known.waiting_ns, known.idle = known.waiting_ns, 0, None
        if not ns or place is None:
            return
        owner, code = place
        row = self._owners.setdefault(owner, _Owner())
        row.cpu_ns += ns
        known.owners[owner] += ns
        self._names[code.number] = code.name
        row.stacks[(code.number,)] += ns

    def _identify(self, known: _Thread, frame: FrameType) -> tuple[list[_Code], str, int, _Call | None] | None:
        """Whose stack this is, and which of the owner's calls. None: it cannot be told."""
        frames, codes = _walk(frame)
        if _is_torn(known.thread, codes):
            return None
        loop = _loop_of(known.thread)
        task = job = None
        if loop is not None:
            try:
                task = asyncio.current_task(loop)
            except RuntimeError:
                pass
            context = _task_context(task)
        else:
            context, job = _pool_job(frames, codes)
        request = _live(context.get(_request)) if context is not None else None
        on_loop = _on_loop(known.thread)
        owner, start, found = _owner(frames, codes, request, on_loop=on_loop)
        now = time.monotonic()
        if not found:
            known.call = None
            return codes, owner, start, None
        if request is not None and owner == request.endpoint:
            known.call = None
            if request.call is None:
                request.call = _Call(owner, request.started, since_start=True)
            return codes, owner, start, request.call
        began = None
        if codes[start].name == _MEASURED and (began := _locals(frames[start], "start")[0]) is None:
            known.call = None       # the wrapper has not begun to measure: no call yet
            return codes, owner, start, None
        if began is None and task is not None:
            call = self._tasks.get(task)
            if call is None or call.owner != owner:
                call = self._tasks[task] = _Call(owner, now)
            return codes, owner, start, call
        if began is None and job is None and not on_loop and _fills_thread(codes[:start]):
            if owner not in known.roots:
                known.roots[owner] = _Call(owner, now, thread_root=_starts_thread(codes[:start]))
            known.call = None
            return codes, owner, start, known.roots[owner]
        # The time a measured call began, the pool's future, or the frame
        # itself, which is then let go at the next record at the latest.
        token = next(held for held in (began, job, frames[start]) if held is not None)
        call = known.call
        if call is None or not call.is_of(owner, token):
            call = known.call = _Call(
                owner, now if began is None else now - (time.perf_counter() - began),
                ref(token) if token is job else token, since_start=began is not None)
        return codes, owner, start, call

    def _charge(self, known: _Thread, frame: FrameType, ns: int) -> None:
        seen = self._identify(known, frame)
        if seen is None:
            known.waiting_ns += ns      # to whoever the next look finds, not to where it was idle before
            known.idle = None
            return
        codes, owner, start, call = seen
        if call is None and _is_waiting(codes):
            # The work ended before this look. It goes to whoever this thread
            # is next seen working for; over many looks that is its share.
            known.waiting_ns += ns
            known.idle = owner, codes[start]
            return
        row = self._owners.setdefault(owner, _Owner())
        if call is not None:
            # What the thread spent since the last look can be from before this call.
            own_ns = min(ns, int(1e9 * (time.monotonic() - call.started))) if call.since_start else ns
            call.cpu_ns += own_ns
            row.calls[call] += own_ns
            if not call.counted:
                call.counted = True
                row.calls_started += 1
        ns += known.waiting_ns
        known.waiting_ns, known.idle = 0, None
        stack = [code for code in codes[start:] if code.kind != _WRAPPER] or codes[start:]
        if len(stack) > STACK_FRAMES_MAX:
            stack = [stack[0], *stack[-STACK_FRAMES_MAX + 1:]]
        for code in stack:
            self._names[code.number] = code.name
        row.cpu_ns += ns
        known.owners[owner] += ns
        row.stacks[tuple(code.number for code in stack)] += ns

    def _look_for_long_calls(self) -> list[dict[str, Any]]:
        """Every stack once: who is still running, and the CPU no look caught at work."""
        current = sys._current_frames()
        now = time.monotonic()
        running = []
        for ident, frame in current.items():
            known = self._threads.get(ident)
            if known is None or ident == threading.get_ident():
                continue
            seen = self._identify(known, frame)
            if seen is None:
                continue
            codes, owner, start, call = seen
            self._settle(known, (owner, next((c for c in codes[start:] if c.kind != _WRAPPER), codes[start])))
            if call is not None and now - call.started > LONG_CALL_S:
                running.append({"owner": owner, "thread": known.thread.name, "thread_root": call.thread_root,
                                "age_s": round(now - call.started, 1), "cpu_ms": _ms(call.cpu_ns)})
        for ident in [i for i in self._threads if i not in current]:
            self._settle(self._threads.pop(ident))
        for ident, (loop, thread) in list(_loops.items()):
            if loop.is_closed() or not thread.is_alive():
                _loops.pop(ident, None)
        # Requests, jobs and tasks before the endless loops, then the costly ones.
        return sorted(running, key=lambda row: (row["thread_root"], -row["cpu_ms"]))

    def _write_cpu(self) -> None:
        try:
            self._emit_cpu()
        finally:        # a record that cannot be written is lost, not tried again at every sample
            self._begin_span()

    def _read_disk_and_memory(self) -> None:
        self._rss: int | None = None
        try:
            self._disk = _disk_use()
        except Exception:  # noqa: BLE001 — a C library without these calls: left out
            self._disk = None
        try:
            if self._me is None:
                import psutil
                self._me = psutil.Process()
            self._rss = self._me.memory_info().rss
        except Exception:  # noqa: BLE001 — a size we cannot read is left out
            pass

    def _disk_moved(self) -> tuple[dict[str, _Bytes], dict[str, _Bytes], _Bytes, _Bytes, _Bytes] | None:
        """In this span: bytes by thread name, by owner, of native threads, of
        all threads, and what the process has beyond them."""
        if self._disk is None or self._span_disk is None:
            return None
        (tasks, total), (tasks_before, total_before) = self._disk, self._span_disk
        python = {known.thread.native_id: known for known in self._threads.values()}
        by_thread: dict[str, _Bytes] = {}
        by_owner: dict[str, _Bytes] = {}
        native = threads = (0, 0)
        for task, now in tasks.items():
            moved = _since(now, tasks_before.get(task, (0, 0)))
            threads = _plus(threads, moved)
            known = python.get(task)
            if known is None:
                native = _plus(native, moved)
                continue
            by_thread[known.thread.name] = _plus(by_thread.get(known.thread.name, (0, 0)), moved)
            left, left_ns = moved, sum(known.owners.values())
            for owner, ns in known.owners.items():
                # Of what is left, so that the parts add up to the thread's bytes.
                part = (left[0] * ns // left_ns, left[1] * ns // left_ns) if left_ns else (0, 0)
                left, left_ns = (left[0] - part[0], left[1] - part[1]), left_ns - ns
                by_owner[owner] = _plus(by_owner.get(owner, (0, 0)), part)
        whole = _since(total, total_before)
        return by_thread, by_owner, native, threads, (max(0, whole[0] - threads[0]), max(0, whole[1] - threads[1]))

    def _thread_rows(self, moved: dict[str, _Bytes], native: _Bytes | None) -> list[dict[str, Any]]:
        def row(name: str, bytes_: _Bytes, **cpu: float) -> dict[str, Any]:
            return {"name": name, **cpu, **(_bytes_fields(bytes_) if native is not None else {})}

        cpu = {**{name: 0 for name, bytes_ in moved.items() if any(bytes_)}, **self._spent}
        limit = THREAD_ROWS_MAX - (native is not None and any(native))
        kept = _heaviest(cpu, moved, limit if len(cpu) <= limit else limit - 1)
        rows = [row(name, moved.get(name, (0, 0)), cpu_ms=_ms(cpu[name])) for name in kept]
        if rest := cpu.keys() - set(kept):
            bytes_ = (0, 0)
            for name in rest:
                bytes_ = _plus(bytes_, moved.get(name, (0, 0)))
            rows.append(row("(other)", bytes_, cpu_ms=_ms(sum(cpu[name] for name in rest))))
        if native is not None and any(native):
            rows.append(row("(native)", native))        # their CPU is in unattributed_cpu_ms
        return rows

    def _emit_cpu(self) -> None:
        self._read_disk_and_memory()
        running = self._look_for_long_calls()
        now = time.monotonic()
        owners, other_ns, used = [], 0, set()
        disk = self._disk_moved()
        by_thread, by_owner, native, total, beyond = disk if disk is not None else ({}, {}, None, None, None)
        kept = _heaviest({name: row.cpu_ns for name, row in self._owners.items()}, by_owner, OWNERS_MAX)
        other_ns += sum(row.cpu_ns for row in self._owners.values()) - sum(self._owners[name].cpu_ns for name in kept)
        for name in kept:
            row = self._owners[name]
            stacks, kept_ns = [], 0
            for stack, ns in row.stacks.most_common(OWNER_STACKS_MAX):
                if kept_ns >= STACK_SHARE * row.cpu_ns:
                    break
                stacks.append({"cpu_ms": _ms(ns), "frames": list(stack)})
                used.update(stack)
                kept_ns += ns
            other_ns += row.cpu_ns - kept_ns
            owners.append({"owner": name, "cpu_ms": _ms(row.cpu_ns), "calls_seen": len(row.calls),
                           "calls_started": row.calls_started,
                           "thread_root": any(call.thread_root for call in row.calls),
                           "max_call_cpu_ms": _ms(max((call.cpu_ns for call in row.calls), default=0)),
                           "max_call_span_cpu_ms": _ms(max(row.calls.values(), default=0)),
                           **(_bytes_fields(by_owner.get(name, (0, 0))) if total is not None else {}),
                           "stacks": stacks})
        sizes: dict[str, int] = {}
        if total is not None and beyond is not None:
            owned, listed = (0, 0), (0, 0)
            for name, bytes_ in by_owner.items():
                owned = _plus(owned, bytes_)
                if name in kept:
                    listed = _plus(listed, bytes_)
            sizes = {**_bytes_fields(total, "disk_"),
                     **_bytes_fields((owned[0] - listed[0], owned[1] - listed[1]), "other_"),
                     **_bytes_fields((total[0] - owned[0], total[1] - owned[1]), "unattributed_"),
                     **_bytes_fields(beyond, "children_")}
        if self._rss is not None:
            sizes["rss_bytes"] = self._rss
            if self._span_rss is not None:
                sizes["rss_delta_bytes"] = self._rss - self._span_rss
        lags = sorted(self._lags) or [0.0]
        waiting = [r for r in list(_open_requests.values()) if not r.answered and now - r.started > LONG_CALL_S]
        process_ns, own_ns = self._process_ns - self._span_process_ns, self._own_ns - self._span_own_ns
        attributed_ns = sum(row.cpu_ns for row in self._owners.values())
        self.emit(
            "cpu", version=code_version(), switch_interval_ms=round(1000 * sys.getswitchinterval(), 3),
            span_s=round(now - self._span_at, 3), mode="cpu" if self.by_clock else "count",
            samples=len(self._lags),
            lag_ms={"p50": round(1000 * lags[len(lags) // 2], 1), "p95": round(1000 * lags[int(len(lags) * .95)], 1),
                    "max": round(1000 * lags[-1], 1)},
            process_cpu_ms=_ms(process_ns), attributed_cpu_ms=_ms(attributed_ns), sampler_cpu_ms=_ms(own_ns),
            # Native threads (DuckDB's workers) and threads that lived less than one sample.
            unattributed_cpu_ms=_ms(max(0, process_ns - attributed_ns - own_ns)),
            threads=self._thread_rows(by_thread, native), **sizes,
            owners=owners, other_cpu_ms=_ms(other_ns),
            frames={str(number): self._names[number] for number in sorted(used)},
            running=running[:RUNNING_ROWS_MAX], running_cut=max(0, len(running) - RUNNING_ROWS_MAX),
            requests_open=[{"route": r.route, "endpoint": r.label, "age_s": round(now - r.started, 1)}
                           for r in sorted(waiting, key=lambda r: r.started)[:OPEN_REQUEST_ROWS_MAX]],
        )

    def _write_reread(self) -> None:
        now = time.monotonic()
        span, self._reread_at = now - self._reread_at, now
        rows = self.opens.take()
        if rows:
            self.emit("reread", version=code_version(), span_s=max(0.001, round(span, 3)), owners=rows)


def _store_files() -> frozenset[str]:
    """The names the server and git give their own files: the same in every folder."""
    from . import entities, membership_fold, termlib
    from .db import ViewStore
    return _GIT_FILES | frozenset({
        *(entity.csv for entity in entities.ENTITIES.values()), *(csv for _, csv, _ in entities.LEDGERS),
        membership_fold.LEDGER, termlib.REGISTRY, *ViewStore._SIGNED_CHAT_FILES, *ViewStore._STAMPED_CHAT_FILES,
    })


class _Reread:
    __slots__ = ("opens", "unchanged", "bytes", "files")

    def __init__(self) -> None:
        self.opens = self.unchanged = self.bytes = 0
        self.files: set[tuple[int, int]] = set()        # of the unchanged ones


class OpenCounter:
    """Counts the opens for reading of files this server had opened before.

    ``opens`` are an owner's own ones in the span, ``unchanged_opens`` those
    of them that found the size and time of the open before. The first open of
    a file is in neither: it costs the counter a look and no walk."""

    def __init__(self) -> None:
        self._own_names = _store_files()
        # Taken again by the same thread when a collection inside it closes over a file.
        self._lock = threading.RLock()
        # Device and inode → size and time, the longest unused first.
        self._seen: dict[tuple[int, int], tuple[int, int]] = {}
        self._rereads: dict[tuple[str, str], _Reread] = {}

    def note(self, file: Any, stream: Any, caller: FrameType) -> None:
        if isinstance(file, int):
            return
        info = os.fstat(stream.fileno())
        # A pipe, a device, /proc; or a file system that does not tell files apart.
        if not stat.S_ISREG(info.st_mode) or not info.st_size or not info.st_ino:
            return
        key, now = (info.st_dev, info.st_ino), (info.st_size, info.st_mtime_ns)
        with self._lock:
            before = self._seen.pop(key, None)
            if before is None and len(self._seen) >= SEEN_FILES_MAX:
                del self._seen[next(iter(self._seen))]
            self._seen[key] = now
        if before is None:
            return
        name = self._label(os.path.basename(os.fsdecode(file)))
        frames, codes = _walk(caller)
        owner, _, _ = _owner(frames, codes, _live(_request.get()), on_loop=_on_loop(threading.current_thread()))
        with self._lock:
            row = self._rereads.setdefault((owner, name), _Reread())
            row.opens += 1
            if before == now:
                row.unchanged += 1
                row.bytes += info.st_size
                row.files.add(key)

    def _label(self, name: str) -> str:
        """A file of the store or of git by its name; any other may be named after a person, a project or a chat."""
        if name in self._own_names:
            return name
        extension = os.path.splitext(name)[1].lower()
        return "*" + extension if extension in _EXTENSIONS else "*"

    def take(self) -> list[dict[str, Any]]:
        with self._lock:
            rereads, self._rereads = self._rereads, {}
        rows = [{"owner": owner, "file": name, "files": len(row.files), "opens": row.opens,
                 "unchanged_opens": row.unchanged, "unchanged_bytes": row.bytes}
                for (owner, name), row in rereads.items() if row.unchanged]
        rows.sort(key=lambda row: (-row["unchanged_bytes"], -row["unchanged_opens"]))
        return rows[:REREAD_ROWS_MAX]


_opens: OpenCounter | None = None
_sampler: Sampler | None = None


class _CountedOpen:
    """``open`` while the counter runs, and plainly the built-in one after it:
    whoever took hold of this object may keep it. Not a function, which would
    bind as a method where a class keeps ``open`` as an attribute."""

    def __call__(self, file, mode="r", *args, **kwargs):
        stream = _built_in_open(file, mode, *args, **kwargs)
        opens = _opens
        if opens is not None and "r" in mode and "+" not in mode:
            try:
                opens.note(file, stream, sys._getframe(1))
            except Exception as exc:  # noqa: BLE001 — counting must never fail the open
                # The type only: the message of an OSError holds the path.
                _warn("an opened file could not be counted: ", type(exc).__name__)
        return stream


_counted_open = _CountedOpen()


def _swap_open(old: Any, new: Any) -> None:
    """Only where ``old`` is in place: another's patch stays."""
    for module in (builtins, io):
        if module.open is old:
            module.open = new  # type: ignore[assignment]


def start(emit: Callable[..., None]) -> None:
    """Never raises: without the profile the ultra-log goes on."""
    global _opens, _sampler
    stop()
    try:
        _note_loop()
        opens = OpenCounter()
        sampler = Sampler(emit, opens)
        sampler.start()
        _opens, _sampler = opens, sampler
        _swap_open(_built_in_open, _counted_open)
        if builtins.open is not _counted_open or io.open is not _counted_open:
            _warn("open was replaced by something else already: files read again are not counted")
    except Exception:  # noqa: BLE001 — see above
        log.warning("the CPU profile did not start; the ultra-log runs without it", exc_info=True)
        _loops.clear()


def stop() -> None:
    """Write what is held, end the thread and give ``open`` back. Never raises."""
    global _opens, _sampler
    sampler = _sampler
    _swap_open(_counted_open, _built_in_open)
    try:
        if sampler is not None:
            sampler.stop()
    except Exception:  # noqa: BLE001 — the ultra-log must still be able to stop
        log.warning("the CPU profile did not stop cleanly", exc_info=True)
    finally:
        _sampler = _opens = None
        _loops.clear()
        _open_requests.clear()
        _codes.clear()


def _after_fork() -> None:
    # The child has neither the sampler's thread nor whoever held the counter's lock.
    global _opens, _sampler
    _opens = _sampler = None


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


class Scale:
    """The size of the data, for the ``scale`` record: counts the server holds already."""

    def __init__(self) -> None:
        self._sizes: tuple[int | None, int | None] = (None, None)
        self._store: Any = None
        self._revision = 0
        self._at: float | None = None

    def sample(self, store: Any) -> dict[str, Any]:
        from . import logbook, termlib

        if store is not self._store:
            self._store, self._revision, self._sizes = store, 0, (None, None)
        now = time.time()
        # The first record counts from the server's start, as ``writes`` does.
        span, self._at = now - (self._at or logbook.STARTED_AT), now
        # Every chat write and every rebuild is one publication of the store.
        revision = store.published_revision
        writes, self._revision = revision - self._revision, revision
        entries = store.chat_entries()      # None while a build is under way: the last sizes stand
        if entries is not None:
            sizes = [size for _, _, file, _, _, size in entries.values() if file == "chat.md"]
            self._sizes = sum(sizes), max(sizes, default=0)
        return {"version": code_version(), "span_s": round(span, 3),
                "projects": len(store.projects), "chats": len(store.agent_snapshot()),
                "chat_bytes_total": self._sizes[0], "chat_bytes_max": self._sizes[1],
                "tabs": len(termlib.rows(Path(store.data_root))), "writes": writes}
