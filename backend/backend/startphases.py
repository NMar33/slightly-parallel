"""One start of the served app, as a ``start`` record of the ultra-log and its phases, each a work of the kind ``start``.

A phase begins where the one before it ended (``step``), so nothing of the start lies between two of them, and their
times add up to that of the record: from the start of the process until the app is ready. The first two are over before
any code of ours can ask: the interpreter's own start, up to the first line of this module, and the imports.

Whether the log is on is known only when the settings have been read. Until then a phase is a pair of looks at the
kernel's counters, kept in memory. ``hand_over`` gives them to the recorder, or drops them all where the log is off:
from there on ``step`` is one check. A phase before that is counted for the whole process (``thread_kind`` ``process``)
if no other thread of ours did anything meanwhile: only the start ran then, and what DuckDB's own threads did, they did
for it. Whether one did, its CPU clock says, so with another thread there this is known on Linux only. Else a phase is
counted for its own thread (``own``). After ``hand_over`` a phase is a work like any other on the event loop's thread.

What was before this process, sp.py tells in two variables of the environment. They are taken out of it, or every
terminal would hand them on, and a server started from one would count from an old stop.

This module is the first the server imports, so on its own it imports nothing heavy.
"""
from __future__ import annotations

import mmap
import os
import sys
import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, NamedTuple

try:
    import resource
except ImportError:     # Windows
    resource = None

if TYPE_CHECKING:
    from . import request_profile, ultralog

SCHEMA = 1
#: From sp.py, in seconds of the epoch: when it asked the old server to stop, and when that one was gone, or when
#: ``up`` began where there was none.
STOP_AT, LAUNCH_AT = "SP_SUPERVISOR_STOP_AT", "SP_SUPERVISOR_LAUNCH_AT"
INTERPRETER, IMPORTS = "start:interpreter", "start:imports"
_IO_BYTES = 1024
#: A thread that used less in a phase was asleep: the one that keeps the archives of the server's log is there from the imports on.
_ASLEEP_MS = 1.0
#: The system keeps the start of a process in ticks of a hundredth of a second: it can seem to be before its launch.
_TICK_S = 0.01


class Counted(NamedTuple):
    """What had been counted for the process or for this thread, as the system gave it. It is taken here, before
    request_profile.py is there (its import alone takes 0.1 s), and understood there, beside the reading of a thread."""
    cpu_s: float = 0.0
    io: bytes = b""
    usage: Any = None


class _Look(NamedTuple):
    at: float
    ts: float
    others: dict[int | None, float | None]      # the other threads of ours and their CPU; None: not known
    process: Counted
    thread: Counted


def _io(of: str) -> bytes:
    try:
        with open(f"/proc/{of}/io", "rb", buffering=0) as counted:
            return counted.read(_IO_BYTES)
    except OSError:             # Linux only
        return b""


def _others() -> dict[int | None, float | None]:
    here = threading.get_ident()
    tids = [thread.native_id for thread in threading.enumerate() if thread.ident != here]
    if not tids or not sys.platform.startswith("linux"):
        return dict.fromkeys(tids)
    from .request_profile import thread_cpu_ms

    return {tid: None if tid is None else thread_cpu_ms(tid) for tid in tids}


def _look() -> _Look:
    # RUSAGE_THREAD is Linux's; elsewhere the faults and switches are left out, as in every work.
    who = getattr(resource, "RUSAGE_THREAD", None)
    usage = (None, None) if resource is None or who is None else (resource.getrusage(resource.RUSAGE_SELF), resource.getrusage(who))
    return _Look(time.perf_counter(), time.time(), _others(),
                 Counted(time.process_time(), _io("self"), usage[0]), Counted(time.thread_time(), _io("thread-self"), usage[1]))


_FIRST = _look()
#: Before the process there was nothing: what the first look finds is all the first phase's.
_NOTHING = _Look(0.0, 0.0, {}, Counted(), Counted())


def _ran_alone(before: _Look, after: _Look) -> bool:
    return before.others.keys() <= after.others.keys() and all(
        ms is not None and ms - (before.others.get(tid) or 0) < _ASLEEP_MS for tid, ms in after.others.items())


def _spent(before: _Look, after: _Look) -> tuple[request_profile.ThreadKind, dict[str, float]]:
    from .request_profile import readings

    kind, which = ("process", 0) if _ran_alone(before, after) else ("own", 1)
    now = readings(after.process, after.thread)[which]
    return kind, now.values if before is _NOTHING else now.since(readings(before.process, before.thread)[which])


def _told_by_launcher(started_ts: float) -> dict[str, float]:
    """The time before this process, where sp.py started it. Taken out of the environment."""
    from .config import from_launcher       # loaded by now; at the top it would bring the database into the first phase

    stop, launch = from_launcher(STOP_AT, None), from_launcher(LAUNCH_AT, None)
    told: dict[str, float] = {}
    if launch is not None and launch <= started_ts + _TICK_S:
        told["launcher_ms"] = round(1000 * max(0.0, started_ts - launch), 3)
        if stop is not None and stop <= launch:
            told["supervisor_wait_ms"] = round(1000 * (launch - stop), 3)
    return told


class _CodeVersion:
    """Spelled out when the record is written, on the log's own thread: it reads every source file, which takes 80 ms."""

    def __str__(self) -> str:
        from . import snapshots

        return snapshots.code_version()


class _Start:
    def __init__(self) -> None:
        from .hookshared import process_age_s

        now, age_s = _look(), process_age_s(os.getpid())
        self.began = _FIRST.at if age_s is None else min(_FIRST.at, now.at - age_s)
        self.started_ts = now.ts - (now.at - self.began)
        self.outside = _told_by_launcher(self.started_ts)
        self.owners = [INTERPRETER, IMPORTS]
        self.looks = [_NOTHING, _FIRST]
        self.until = self.began                             # the end of the last phase that was recorded
        self.phases: list[str] = []
        self.recorder: ultralog.Recorder | None = None
        self.running: request_profile.current_work | None = None

    def record(self, recorder: ultralog.Recorder) -> None:
        """The phases so far. The one that runs ends here. Written here and not by the end of a work (``Counts._write``):
        that one ends now, and says 0 for the waits and rows, which nobody counted yet."""
        from . import request_profile

        self.recorder = recorder
        self.looks.append(_look())
        tick_ms = request_profile._thread_cpu_resolution_ms()
        for owner, before, after in zip(self.owners, self.looks, self.looks[1:]):
            work = request_profile.Counts.begin("start", owner, recorder)
            work.thread_kind, spent = _spent(before, after)
            ms = 1000 * (after.at - (self.began if before is _NOTHING else before.at))
            if ms < tick_ms:
                del spent["cpu_ms"]
            recorder.emit("work", ts=after.ts, ms=round(ms, 3), **{name: round(value, 3) for name, value in spent.items()},
                          **work.identity("ok"))
            self.phases.append(work.work)
        self.until = self.looks[-1].at
        self.owners, self.looks = [], []

    def next(self, owner: str, *, makes_tasks: bool) -> None:
        from . import request_profile

        self.end()
        assert self.recorder is not None
        work = request_profile.Counts.begin("start", owner, self.recorder)
        work.started = self.until
        self.running = request_profile.current_work(work)
        self.running.__enter__()
        if makes_tasks:         # a task takes the context along: the server's loops would be parts of its start for ever
            request_profile.counts.set(None)

    def end(self) -> None:
        running, self.running = self.running, None
        if running is not None:
            running.__exit__(None, None, None)
            slices = running.work.slices
            assert slices is not None
            self.until = slices.at
            self.phases.append(running.work.work)


_start: _Start | None = None
_begun = False


def begin() -> None:
    """The served app starts, not one made by a test or a script. Once for a process."""
    global _start, _begun
    if not _begun:
        _begun, _start = True, _Start()


def step(what: Callable[..., Any] | str, *, makes_tasks: bool = False) -> None:
    """What follows is the phase named after this function, or by a fixed word (``start:…``): never a name of the user's."""
    if _start is None:
        return
    from .ultralog import function_name

    owner = what if isinstance(what, str) else function_name(what)
    if _start.recorder is not None:
        _start.next(owner, makes_tasks=makes_tasks)
    else:
        _start.owners.append(owner)
        _start.looks.append(_look())


def hand_over() -> None:
    """The ultra-log is on or off now. A ``step`` follows: the next phase begins where the last one ends here."""
    global _start
    if _start is None:
        return
    from . import ultralog

    recorder = ultralog.current_recorder()
    if recorder is None:
        _start = None
    else:
        _start.record(recorder)


def ready() -> None:
    """The last phase is over, on the event loop's thread: the record of the whole start."""
    global _start
    start, _start = _start, None
    if start is None or start.recorder is None:
        return
    start.end()
    import asyncio

    from . import request_profile, ultralog

    cores = os.cpu_count()
    start.recorder.emit(
        "start", schema=SCHEMA, mono_ns=time.monotonic_ns(), started_ts=round(start.started_ts, 6), version=_CodeVersion(),
        python=sys.version.split()[0], platform=sys.platform, loop=ultralog.function_name(type(asyncio.get_running_loop())),
        switch_interval_ms=round(1000 * sys.getswitchinterval(), 6), **({"cpu_count": cores} if cores else {}),
        clock_tick_ms=request_profile._thread_cpu_resolution_ms(), page_bytes=mmap.PAGESIZE, linux_counters=bool(_FIRST.thread.io),
        ms=round(1000 * (start.until - start.began), 3), phases=start.phases, **start.outside)
