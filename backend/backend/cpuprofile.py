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
thread, an estimate for the owner. Bytes of native threads, of threads that
ended before the record and of threads without an owner are unattributed. Where
the kernel gives no such count the fields are left out. Written bytes count
when a page becomes dirty, so before any fsync, and not at all on a tmpfs.

Records hold function names, thread names, names of the store's and git's own files, counts and times:
no arguments, paths, chat ids or query values.

Known limits. The sampler holds other threads' frames for the length of one
look: an object whose last reference goes in that moment is finalised on the
sampler's thread. The CPU of native threads (DuckDB's workers) and of threads
shorter than one sample has no owner and is written as unattributed. A call
that spans two records has its CPU split between them.
"""
from __future__ import annotations

import asyncio
import builtins
import ctypes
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
from weakref import WeakKeyDictionary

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
_ANYIO_WORKER = "anyio._backends._asyncio:WorkerThread.run"
_POOL_WORKER = "concurrent.futures.thread:_WorkItem.run"
_STANDARD_DIR = sysconfig.get_path("stdlib") + os.sep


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


def _this_run() -> dict[str, Any]:
    """Which server process and which code a record is from."""
    from . import logbook
    return {"version": code_version(), "started_ts": logbook.STARTED_AT}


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
        if self.module.startswith(_PACKAGE + "."):
            return _OWN
        if self.module in ("starlette.routing", "fastapi.routing"):
            return _ROUTING
        if self.module.startswith(("starlette.", "fastapi.")):
            return _FRAMEWORK
        file = self.code.co_filename
        if "site-packages" in file or "dist-packages" in file:
            return _LIBRARY
        return _STANDARD if file.startswith((_STANDARD_DIR, "<frozen")) else _OWN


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
_loops: dict[int, asyncio.AbstractEventLoop] = {}


def _note_loop() -> None:
    try:
        _loops[threading.get_ident()] = asyncio.get_running_loop()
    except RuntimeError:
        pass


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


def _locals(frame: FrameType, name: str) -> Any:
    held = frame.f_locals
    value = held.get(name)
    if type(held) is dict:
        # Before Python 3.13 the frame keeps this copy: an idle worker would
        # keep the last request's data alive through it.
        held.clear()
    return value


def _worker_context(frames: list[FrameType], codes: list[_Code]) -> Context | None:
    """The context a pool thread runs its job in, which names the request."""
    for frame, code in zip(frames[:POOL_FRAMES_MAX], codes):
        if code.name == _ANYIO_WORKER:
            found = _locals(frame, "context")
        elif code.name == _POOL_WORKER:
            # asyncio.to_thread submits partial(context.run, function, …).
            run = getattr(getattr(_locals(frame, "self"), "fn", None), "func", None)
            found = getattr(run, "__self__", None)
        else:
            continue
        return found if isinstance(found, Context) else None
    return None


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
        else:
            if library < 0:
                library = i
            if kind == _ROUTING:            # what is outside the router is middleware
                routed, own = True, -1
            elif kind == _FRAMEWORK:
                framework = True
    if request is not None and (endpoint := request.endpoint):
        return endpoint, next((i for i in range(start, len(codes)) if codes[i].name == endpoint), start), True
    if measured >= 0:
        return _locals(frames[measured], "endpoint"), measured, True
    if own >= 0 and (routed or not framework):
        return codes[own].name, own, True
    # Middleware before the router, the server's own parsing, an idle pool thread.
    if library >= 0:
        return codes[library].name, library, False
    return codes[-1].name, min(start, len(codes) - 1), False


def _starts_thread(outer: list[_Code]) -> bool:
    """Whether what these frames called is the target of threading.Thread:
    not a pool's job, a timer's function or a library thread's callback."""
    return all(code.kind == _WRAPPER or code.module == "threading" and code.name != "threading:Timer.run"
               for code in outer)


def _is_waiting(codes: list[_Code]) -> bool:
    return codes[-1].kind == _LOOP or codes[-1].module in _WAITING_MODULES


class _Call:
    """One live frame of an owner, or one request, with its CPU since it began."""
    __slots__ = ("owner", "started", "cpu_ns", "frame", "thread_root", "counted")

    def __init__(self, owner: str, started: float, frame: int = 0, *, thread_root: bool = False) -> None:
        self.owner, self.started, self.frame, self.cpu_ns = owner, started, frame, 0
        self.thread_root = thread_root
        self.counted = False


class _Thread:
    __slots__ = ("thread", "clock", "last_ns", "waiting_ns", "call", "root", "top", "owners")

    def __init__(self, thread: threading.Thread, clock: int | None, last_ns: int) -> None:
        self.thread, self.clock, self.last_ns = thread, clock, last_ns
        self.waiting_ns = 0     # spent, but the thread was idle again when looked at
        self.call: _Call | None = None
        self.root: _Call | None = None      # outlives the measured calls inside it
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
        self._unshared_ns = 0
        self._own_ns = 0
        self._look_up_threads(first=True)
        self._process_ns = time.process_time_ns()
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
        self._span_process_ns, self._span_own_ns = self._process_ns, self._own_ns
        self._lags: list[float] = []
        self._owners: dict[str, _Owner] = {}
        self._spent: Counter[str] = Counter()
        self._span_disk, self._span_rss = self._disk, self._rss
        for known in self._threads.values():
            known.owners.clear()
        self._names.clear()
        if len(_codes) > CODE_NAMES_MAX:
            _codes.clear()

    def _look_up_threads(self, *, first: bool = False) -> None:
        for thread in threading.enumerate():
            if thread.ident is None or thread.native_id is None:
                continue
            known = self._threads.get(thread.ident)
            if known is not None and known.thread is thread:
                continue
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
            self._guarded(self._sample)
            if now - self._span_at >= CPU_EVERY_S:
                self._guarded(self._write_cpu)
            if now - self._reread_at >= REREAD_EVERY_S:
                self._guarded(self._write_reread)
        self._guarded(self._sample)
        self._guarded(self._write_cpu)
        self._guarded(self._write_reread)

    def _guarded(self, step: Callable[[], None]) -> None:
        try:
            step()
        except Exception:  # noqa: BLE001 — a measurement must not end over one odd stack
            _warn("the CPU profile missed a sample or a record", trace=True)

    def _sample(self) -> None:
        current = sys._current_frames()
        me = threading.get_ident()
        if not current.keys() <= self._threads.keys():
            self._look_up_threads()
        spent = self._spent_by_clock(current) if self.by_clock else self._spent_by_movement(current, me)
        for ident, ns in spent.items():
            known = self._threads[ident]
            self._spent[known.thread.name] += ns
            if ident != me:
                self._charge(ident, known, current[ident], ns)

    def _spent_by_clock(self, current: dict[int, FrameType]) -> dict[int, int]:
        spent = {}
        threads, clock_ns = self._threads, time.clock_gettime_ns
        for ident in current:
            known = threads.get(ident)
            if known is None or known.clock is None:
                continue
            try:
                total = clock_ns(known.clock)
            except OSError:     # another thread took its ident
                del self._threads[ident]
                self._look_up_threads()
                known = self._threads.get(ident)
                total = self._read(known.clock) if known is not None else None
                if known is None or total is None:
                    continue
            if total > known.last_ns:
                spent[ident] = total - known.last_ns
                known.last_ns = total
        return spent

    def _read_totals(self) -> None:
        """Runs in the sampler's thread, whose own cost is told apart."""
        self._process_ns, self._own_ns = time.process_time_ns(), time.thread_time_ns()

    def _spent_by_movement(self, current: dict[int, FrameType], me: int) -> dict[int, int]:
        """No clock per thread here: the threads that moved share the process's CPU."""
        process_ns, own_ns = self._process_ns, self._own_ns
        self._read_totals()
        self._unshared_ns += self._process_ns - process_ns - (self._own_ns - own_ns)
        moved = []
        for ident, frame in current.items():
            known = self._threads.get(ident)
            if known is None or ident == me:
                continue
            top = (id(frame), frame.f_lasti)
            if known.top is not None and known.top != top:
                moved.append(ident)
            known.top = top
        if not moved:
            return {}
        share = self._unshared_ns // len(moved)
        self._unshared_ns = 0
        return dict.fromkeys(moved, share)

    def _identify(self, ident: int, known: _Thread, frame: FrameType) -> tuple[list[_Code], str, int, _Call | None]:
        """Whose stack this is, and which of the owner's calls."""
        frames, codes = _walk(frame)
        loop = _loops.get(ident)
        task = None
        if loop is not None:
            try:
                task = asyncio.current_task(loop)
            except RuntimeError:
                pass
            get_context = getattr(task, "get_context", None)        # Python 3.12
            context = get_context() if get_context is not None else None
        else:
            context = _worker_context(frames, codes)
        request = _live(context.get(_request)) if context is not None else None
        on_loop = loop is not None or ident == threading.main_thread().ident
        owner, start, found = _owner(frames, codes, request, on_loop=on_loop)
        if not found:
            known.call = None
            return codes, owner, start, None
        if request is not None and owner == request.endpoint:
            known.call = None
            if request.call is None:
                request.call = _Call(owner, request.started)
            return codes, owner, start, request.call
        if task is not None:
            call = self._tasks.get(task)
            if call is None or call.owner != owner:
                call = self._tasks[task] = _Call(owner, time.monotonic())
            return codes, owner, start, call
        root = not on_loop and codes[start].kind != _WRAPPER and _starts_thread(codes[:start])
        call = known.root if root else known.call
        if call is None or call.owner != owner or call.frame != id(frames[start]):
            call = _Call(owner, time.monotonic(), id(frames[start]), thread_root=root)
        if root:
            known.root, known.call = call, None
        else:
            known.call = call
        return codes, owner, start, call

    def _charge(self, ident: int, known: _Thread, frame: FrameType, ns: int) -> None:
        codes, owner, start, call = self._identify(ident, known, frame)
        if call is None and _is_waiting(codes):
            # The work ended before this look. It goes to whoever this thread
            # is next seen working for; over many looks that is its share.
            known.waiting_ns += ns
            return
        row = self._owners.setdefault(owner, _Owner())
        if call is not None:
            call.cpu_ns += ns
            row.calls[call] += ns
            if not call.counted:
                call.counted = True
                row.calls_started += 1
        ns += known.waiting_ns
        known.waiting_ns = 0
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
            codes, owner, start, call = self._identify(ident, known, frame)
            if known.waiting_ns:
                row = self._owners.setdefault(owner, _Owner())
                row.cpu_ns += known.waiting_ns
                known.owners[owner] += known.waiting_ns
                self._names[codes[start].number] = codes[start].name
                row.stacks[(codes[start].number,)] += known.waiting_ns
                known.waiting_ns = 0
            if call is not None and now - call.started > LONG_CALL_S:
                running.append({"owner": owner, "thread": known.thread.name, "thread_root": call.thread_root,
                                "age_s": round(now - call.started, 1), "cpu_ms": _ms(call.cpu_ns)})
        for ident in [i for i in self._threads if i not in current]:
            del self._threads[ident]
        # Requests, jobs and tasks before the endless loops, then the costly ones.
        return sorted(running, key=lambda row: (row["thread_root"], -row["cpu_ms"]))

    def _write_cpu(self) -> None:
        try:
            self._emit_cpu()
        finally:        # a record that cannot be written is lost, not tried again at every sample
            self._begin_span()

    def _read_disk_and_memory(self) -> None:
        self._disk = _disk_use()
        self._rss: int | None = None
        try:
            if self._me is None:
                import psutil
                self._me = psutil.Process()
            self._rss = self._me.memory_info().rss
        except Exception:  # noqa: BLE001 — a size we cannot read is left out
            pass

    def _disk_moved(self) -> tuple[dict[str, _Bytes], dict[str, _Bytes], _Bytes, _Bytes] | None:
        """In this span: bytes by thread name, by owner, of native threads and of the process."""
        if self._disk is None or self._span_disk is None:
            return None
        (tasks, total), (tasks_before, total_before) = self._disk, self._span_disk
        python = {known.thread.native_id: known for known in self._threads.values()}
        by_thread: dict[str, _Bytes] = {}
        by_owner: dict[str, _Bytes] = {}
        native = (0, 0)
        for task, now in tasks.items():
            moved = _since(now, tasks_before.get(task, (0, 0)))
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
        return by_thread, by_owner, native, _since(total, total_before)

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
        if self.by_clock:
            self._read_totals()
        self._read_disk_and_memory()
        running = self._look_for_long_calls()
        now = time.monotonic()
        owners, other_ns, used = [], 0, set()
        disk = self._disk_moved()
        by_thread, by_owner, native, total = disk if disk is not None else ({}, {}, None, None)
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
        if total is not None:
            owned, listed = (0, 0), (0, 0)
            for name, bytes_ in by_owner.items():
                owned = _plus(owned, bytes_)
                if name in kept:
                    listed = _plus(listed, bytes_)
            sizes = {**_bytes_fields(total, "disk_"),
                     **_bytes_fields((owned[0] - listed[0], owned[1] - listed[1]), "other_"),
                     **_bytes_fields((max(0, total[0] - owned[0]), max(0, total[1] - owned[1])), "unattributed_")}
        if self._rss is not None:
            sizes["rss_bytes"] = self._rss
            if self._span_rss is not None:
                sizes["rss_delta_bytes"] = self._rss - self._span_rss
        lags = sorted(self._lags) or [0.0]
        waiting = [r for r in list(_open_requests.values()) if not r.answered and now - r.started > LONG_CALL_S]
        process_ns, own_ns = self._process_ns - self._span_process_ns, self._own_ns - self._span_own_ns
        attributed_ns = sum(row.cpu_ns for row in self._owners.values())
        self.emit(
            "cpu", **_this_run(), switch_interval_ms=round(1000 * sys.getswitchinterval(), 3),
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
            self.emit("reread", **_this_run(), span_s=round(span, 3), owners=rows)


def _store_files() -> frozenset[str]:
    """The names the server and git give their own files: the same in every folder."""
    from . import entities, membership_fold, termlib
    from .db import ViewStore
    return _GIT_FILES | frozenset({
        *(entity.csv for entity in entities.ENTITIES.values()), *(csv for _, csv, _ in entities.LEDGERS),
        membership_fold.LEDGER, termlib.REGISTRY, *ViewStore._SIGNED_CHAT_FILES, *ViewStore._STAMPED_CHAT_FILES,
    })


class _Reread:
    __slots__ = ("opens", "bytes", "files", "paths")

    def __init__(self) -> None:
        self.opens = self.bytes = 0
        self.files: set[tuple[int, int]] = set()
        self.paths: set[str] = set()        # counted, never written


class OpenCounter:
    """Counts files opened for reading again with the size and time they had before."""

    def __init__(self) -> None:
        self._own_names = _store_files()
        # Taken again by the same thread when a collection inside it closes over a file.
        self._lock = threading.RLock()
        self._seen: dict[tuple[int, int], tuple[int, int]] = {}
        self._fresh: dict[tuple[int, int], int] = {}
        self._rereads: dict[tuple[str, str], _Reread] = {}

    def note(self, file: Any, stream: Any, caller: FrameType) -> None:
        if isinstance(file, int):
            return
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or not info.st_size:      # a pipe, a device, /proc
            return
        key, now = (info.st_dev, info.st_ino), (info.st_size, info.st_mtime_ns)
        with self._lock:
            unchanged = self._seen.get(key) == now
            if not unchanged:
                if key not in self._seen and len(self._seen) >= SEEN_FILES_MAX:
                    del self._seen[next(iter(self._seen))]
                self._seen[key] = now
                self._fresh[key] = self._fresh.get(key, 0) + 1
        if not unchanged:
            return
        path = os.path.abspath(os.fsdecode(file))
        name = self._label(os.path.basename(path))
        frames, codes = _walk(caller)
        ident = threading.get_ident()
        on_loop = ident in _loops or ident == threading.main_thread().ident
        owner, _, _ = _owner(frames, codes, _live(_request.get()), on_loop=on_loop)
        with self._lock:
            row = self._rereads.setdefault((owner, name), _Reread())
            row.opens += 1
            row.bytes += info.st_size
            row.files.add(key)
            row.paths.add(path)

    def _label(self, name: str) -> str:
        """A file of the store or of git by its name; any other may be named after a person, a project or a chat."""
        if name in self._own_names:
            return name
        extension = os.path.splitext(name)[1].lower()
        return "*" + extension if extension in _EXTENSIONS else "*"

    def take(self) -> list[dict[str, Any]]:
        with self._lock:
            rereads, self._rereads = self._rereads, {}
            fresh, self._fresh = self._fresh, {}
        rows = [{"owner": owner, "file": name, "files": len(row.paths),
                 "opens": row.opens + sum(fresh.get(key, 0) for key in row.files),
                 "unchanged_opens": row.opens, "unchanged_bytes": row.bytes}
                for (owner, name), row in rereads.items()]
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
        if opens is not None and "r" in mode:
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
        return {**_this_run(), "span_s": round(span, 3),
                "projects": len(store.projects), "chats": len(store.agent_snapshot()),
                "chat_bytes_total": self._sizes[0], "chat_bytes_max": self._sizes[1],
                "tabs": len(termlib.rows(Path(store.data_root))), "writes": writes}
