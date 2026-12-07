"""Instrumentation for wait_profile.py's disposable server only."""

import asyncio
import contextvars
import gc
import json
import os
import sys
import threading
import time
from collections import Counter, defaultdict
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import ModuleType
from typing import Any

import anyio.to_thread
from fastapi import routing
from starlette.responses import JSONResponse

root = Path(os.environ["SP_DATA_ROOT"]).resolve()
output = root.parent
if (
    os.environ.get("SP_SANDBOX") != "1"
    or not (output / "wait-profile.marker").is_file()
):
    raise RuntimeError("requires wait_profile.py scratch root")

from backend import db, file_safety, nowlib, searchlib

SAMPLE_INTERVAL_S = 0.025

clock = time.perf_counter
current: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar("request", default=None)
rows = []
ws_rows = []
active_http = {}
active_ws = {}
builds = []
stacks = Counter()
background = defaultdict(float)
lags = []
pool = []
enabled = False


class GCPauses:
    """One server's observation window on the process-wide collector."""

    def __init__(self):
        self.intervals: list[tuple[float, float, int]] = []
        self.started: float | None = None

    def record(self, phase: str, info: dict[str, int]) -> None:
        if phase == "start":
            self.started = clock()
        elif self.started is not None:
            self.intervals.append((self.started, clock(), info["generation"]))
            self.started = None

    def start(self):
        if self.record not in gc.callbacks:
            self.intervals.clear()
            gc.callbacks.append(self.record)

    def stop(self):
        if self.record in gc.callbacks:
            gc.callbacks.remove(self.record)
        self.started = None


def charge(key, elapsed):
    if enabled:
        row = current.get()
        bucket = background if row is None else row
        bucket[key] = bucket.get(key, 0) + elapsed * 1000


def waited(name, caller, start, end, ok=True):
    charge(name + ".wait", end - start)
    row = current.get()
    if enabled and row is not None:
        row.setdefault("lock_waits", []).append([name, caller, start, end, bool(ok)])


class Lock:
    def __init__(self, lock, name):
        self.lock = lock
        self.name = name
        self.local = threading.local()

    def acquire(self, *args, **kwargs):
        start = clock()
        ok = self.lock.acquire(*args, **kwargs)
        end = clock()
        caller = sys._getframe(1).f_code.co_name
        waited(self.name, caller, start, end, ok)
        if ok:
            if not hasattr(self.local, "holds"):
                self.local.holds = []
            self.local.holds.append((end, caller if self.name == "view" else ""))
            charge(self.name + ".count", 0.001)
        return ok

    def release(self):
        end = clock()
        self.lock.release()
        start, caller = self.local.holds.pop()
        charge(self.name + ".hold", end - start)
        if caller:
            charge("view_owner." + caller, end - start)

    __enter__ = acquire

    def locked(self):
        return self.lock.locked()

    def __exit__(self, *args):
        self.release()


original_rebuild = db.ViewStore.rebuild


def rebuild(self, **kwargs):
    # Keyword arguments pass through (ViewStore.rebuild's partial_ok).
    if not isinstance(self._lock, Lock):
        self._lock = Lock(self._lock, "view")
        self.source_files_lock = Lock(self.source_files_lock, "source")
        if hasattr(self, "task_sources_lock"):
            self.task_sources_lock = Lock(self.task_sources_lock, "task_sources")
        wait = self._build_cv.wait

        def timed_wait(*args, **kwargs):
            start = clock()
            try:
                return wait(*args, **kwargs)
            finally:
                waited("build_condition", "rebuild", start, clock())

        self._build_cv.wait = timed_wait
    return original_rebuild(self, **kwargs)


db.ViewStore.rebuild = rebuild
original_build = db.ViewStore._build_once


def published_mtime(store):
    # Reading the public property here could pin the writer's request to
    # its pre-rebuild snapshot. Measure the publication without a request.
    if hasattr(store, "_published"):
        return store._published.mtime
    return store._view_mtime


def build(self):
    before = published_mtime(self)
    start = clock()
    try:
        return original_build(self)
    finally:
        if enabled:
            builds.append([start, clock() - start, before, published_mtime(self)])
            charge("rebuild", clock() - start)


db.ViewStore._build_once = build

original_pin = getattr(db.ViewStore, "_pin_read", None)
if original_pin is not None:
    pin_read = original_pin

    def pin(self):
        start = clock()
        try:
            return pin_read(self)
        finally:
            charge("pin_catalog", clock() - start)

    db.ViewStore._pin_read = pin

original_flock = file_safety.acquire_flock


@contextmanager
def flock(path, **kwargs):
    start = clock()
    key = "flock." + Path(path).name
    caller = sys._getframe(2).f_code.co_name
    with ExitStack() as stack:
        try:
            handle = stack.enter_context(original_flock(path, **kwargs))
        except BaseException:
            waited(key, caller, start, clock(), False)
            charge(key + ".failed", 0.001)
            raise
        locked = clock()
        waited(key, caller, start, locked)
        charge(key + ".count", 0.001)
        try:
            yield handle
        finally:
            charge(key + ".hold", clock() - locked)


def replace(old, new):
    for name, module in list(sys.modules.items()):
        if name.startswith("backend.") and module:
            for k, value in list(vars(module).items()):
                if value is old:
                    setattr(module, k, new)


replace(original_flock, flock)
replace(nowlib.card_writes, Lock(nowlib.card_writes, "card"))
replace(searchlib._build_lock, Lock(searchlib._build_lock, "search"))

original_render = JSONResponse.render


def render(self, content):
    start = clock()
    try:
        return original_render(self, content)
    finally:
        charge("json", clock() - start)


JSONResponse.render = render
original_run = anyio.to_thread.run_sync


async def run(func, *args, **kwargs):
    start = clock()
    target = getattr(func, "func", func)
    name = getattr(target, "__qualname__", type(target).__name__)
    limiter = kwargs.get("limiter") or anyio.to_thread.current_default_thread_limiter()
    row = current.get()
    if enabled and row is not None:
        row["tokens"] = limiter.total_tokens
        row["borrowed"] = max(row.get("borrowed", 0), limiter.borrowed_tokens)

    def worker(*a):
        work = clock()
        charge("queue", work - start)
        row = current.get()
        if enabled and row is not None:
            row.setdefault("lock_waits", []).append(["worker_queue", name, start, work, True])
        try:
            return func(*a)
        finally:
            charge("worker", clock() - work)

    return await original_run(worker, *args, **kwargs)


anyio.to_thread.run_sync = run

# Install before the router factory captures its per-session locks.
from backend.routers import terminal  # noqa: F401 — instrument before build_router


class ThreadingFacade:
    def __getattr__(self, name):
        return getattr(threading, name)

    def _new(self, factory, frame):
        key = f"{frame.f_globals['__name__']}:{frame.f_lineno}"
        return Lock(factory(), key.removeprefix("backend."))

    def Lock(self):
        return self._new(threading.Lock, sys._getframe(1))

    def RLock(self):
        return self._new(threading.RLock, sys._getframe(1))


def instrument_modules():
    types = (type(threading.Lock()), type(threading.RLock()))
    for name, module in list(sys.modules.items()):
        if not name.startswith("backend.") or not isinstance(module, ModuleType):
            continue
        if module is not db and getattr(module, "threading", None) is threading:
            vars(module)["threading"] = ThreadingFacade()
        for key, value in list(vars(module).items()):
            if isinstance(value, types):
                replace(value, Lock(value, name.removeprefix("backend.") + "." + key))


instrument_modules()
from backend.server import app as backend_app

instrument_modules()

original_serialize = routing.serialize_response


async def serialize(*args, **kwargs):
    start = clock()
    try:
        return await original_serialize(*args, **kwargs)
    finally:
        charge("serialize", clock() - start)


routing.serialize_response = serialize


def sample():
    me = threading.get_ident()
    while True:
        time.sleep(SAMPLE_INTERVAL_S)
        if not enabled:
            continue
        for tid, frame in sys._current_frames().items():
            if tid == me:
                continue
            stack = []
            while frame:
                code = frame.f_code
                stack.append(os.path.basename(code.co_filename) + ":" + code.co_name)
                frame = frame.f_back
            stacks[";".join(reversed(stack))] += 1


async def heartbeat():
    while True:
        start = clock()
        await asyncio.sleep(SAMPLE_INTERVAL_S)
        if enabled:
            lags.append(max(0, (clock() - start - 0.025) * 1000))
            stats = anyio.to_thread.current_default_thread_limiter().statistics()
            pool.append([stats.borrowed_tokens, stats.tasks_waiting])


async def app(scope, receive, send):
    global enabled
    if scope["type"] == "lifespan":
        pauses = scope["state"]["wait_profile_gc"] = GCPauses()
        try:
            return await backend_app(scope, receive, send)
        finally:
            pauses.stop()
    if scope["type"] == "websocket" and enabled:
        row = {"path": scope["path"], "start": clock(), "events": [], "complete": False}
        active_ws[id(row)] = row
        token = current.set(row)

        async def received():
            message = await receive()
            row["events"].append([message["type"], clock(), message.get("code")])
            return message

        async def sent_ws(message):
            row["events"].append([message["type"], clock(), message.get("code")])
            await send(message)

        try:
            result = await backend_app(scope, received, sent_ws)
            row["complete"] = True
            return result
        finally:
            row["ms"] = (clock() - row["start"]) * 1000
            ws_rows.append(row)
            active_ws.pop(id(row))
            current.reset(token)
    if scope["type"] != "http":
        return await backend_app(scope, receive, send)
    path = scope["path"]
    if path == "/__profile_start":
        scope["state"]["wait_profile_gc"].start()
        threading.Thread(target=sample, daemon=True).start()
        asyncio.create_task(heartbeat())
        enabled = True
        return await JSONResponse(True)(scope, receive, send)
    if path == "/__profile_pending":
        return await JSONResponse(len(active_http) + len(active_ws))(scope, receive, send)
    if path == "/__profile_stop":
        pauses = scope["state"]["wait_profile_gc"]
        pauses.stop()
        enabled = False
        stopped = clock()

        def unfinished(pending):
            return [{**row, "complete": False, "ms": (stopped - row["start"]) * 1000}
                    for row in pending.values()]

        (output / "trace.json").write_text(
            json.dumps(
                {
                    "rows": rows + unfinished(active_http),
                    "websockets": ws_rows + unfinished(active_ws),
                    "builds": builds,
                    "stacks": stacks,
                    "lags": lags,
                    "pool": pool,
                    "gc_pauses": pauses.intervals,
                    "background": background,
                }
            )
        )
        return await JSONResponse(True)(scope, receive, send)
    if not enabled:
        return await backend_app(scope, receive, send)
    row = {"path": path, "method": scope["method"], "query": scope["query_string"].decode("ascii"),
           "phase": dict(scope["headers"]).get(b"x-benchmark-phase", b"").decode("ascii")}
    token = current.set(row)
    start = clock()
    row["start"] = start
    row["complete"] = False
    row["status"] = None
    active_http[id(row)] = row

    async def sent(message):
        await send(message)
        if message["type"] == "http.response.start":
            row["status"] = message["status"]
        if message["type"] == "http.response.pathsend" or (
            message["type"] == "http.response.body"
            and not message.get("more_body", False)
        ):
            row["complete"] = True

    try:
        return await backend_app(scope, receive, sent)
    finally:
        row["ms"] = (clock() - start) * 1000
        rows.append(row)
        active_http.pop(id(row))
        current.reset(token)
