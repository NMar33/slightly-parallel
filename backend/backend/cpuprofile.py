"""Where in the code a busy server spends its time, for the ultra-log: sampled stacks (``cpu`` records).

Only while the ultra-log is on. One thread asks for the CPU time of the process every ``IDLE_S``. While that says that
somebody computes, a tenth of a core or more, it looks every ``LOOK_S`` at what each thread has used since the look
before and at the stack it is in, and gives the one to the other. A server that computes nothing is not looked at, and
has no record. So a step or a work is seen when it computes for longer than those first moments, and a short one is not.

``weight_ms`` is an estimate: all that a thread used between two looks is put where the second one found it. Each stack
names the work that ran on the thread at that moment, as request_profile.py has it, and never gets more than the thread
used in that work. The CPU of a work is in the work's own record: from the stacks only the share of a function inside a
work can be told. What was used before a look that finds the thread waiting is in no stack, only in ``threads``.

Where the system has no CPU clock for each thread (``mode`` "count": macOS, Windows) the threads whose code moved since
the last look share what the process used, and there are no ``threads``. If none has, those that moved last do: a short
loop is often found at the same place twice.

A record holds names of functions of the code and of threads, never a path, a line, an argument or a variable. While
one look lasts it holds the frames of the other threads: an object whose last use ends in that moment ends on this thread.
"""
from __future__ import annotations

import heapq
import inspect
import logging
import math
import os
import sys
import threading
import time
from collections import defaultdict
from collections.abc import Callable
from types import CodeType, FrameType
from typing import Any

from . import logbook, request_profile, rereads, ultralog

SCHEMA = 1
IDLE_S, LOOK_S = 0.05, 0.02
#: The part of one core from which on the server is busy.
BUSY = 0.1
#: It is looked at for so many looks more, so that a short wait inside a work does not end it.
QUIET_LOOKS = 10
CPU_EVERY_S, REREAD_EVERY_S = 10.0, 60.0
STACKS_MAX, FRAMES_MAX = 100, 64
CODES_MAX = 20_000
#: A stop normally waits for one sleep and one look. sp.py kills a server that takes 10 s, and most of that is for others.
STOP_WAIT_S = 1.0
UNNAMED = "(unnamed)"
#: Of an event loop: what is outside of them started the server, and nothing inside means that it waits.
_LOOP_FRAMES = frozenset({
    "asyncio.events:Handle._run", "asyncio.base_events:BaseEventLoop._run_once", "asyncio.base_events:BaseEventLoop.run_forever",
    "asyncio.runners:Runner.run",
})
#: A thread whose innermost function is one of theirs waits for something.
_WAITING = frozenset({"threading", "queue", "selectors", "concurrent.futures.thread"})
#: No thread begins in one of these: somebody above it runs it, step by step.
_STEPPED = inspect.CO_GENERATOR | inspect.CO_COROUTINE | inspect.CO_ITERABLE_COROUTINE | inspect.CO_ASYNC_GENERATOR
log = logging.getLogger("sp.cpuprofile")


def has_thread_clocks() -> bool:
    return sys.platform.startswith("linux") and request_profile.thread_cpu_ms(threading.get_native_id()) is not None


class Sampler:
    def __init__(self, recorder: ultralog.Recorder, *, by_clock: bool | None = None) -> None:
        self.recorder = recorder
        self.by_clock = has_thread_clocks() if by_clock is None else by_clock
        self._stop = threading.Event()
        self._names: dict[int, tuple[CodeType, str]] = {}       # by id(code), which stays its own while it is held
        self._looking, self._quiet = False, 0
        self._used_ms: dict[threading.Thread, float] = {}       # each thread's clock at the last look
        self._places: dict[threading.Thread, tuple[int, int]] = {}
        self._movers: set[threading.Thread] = set()
        self._begin()
        self._reread_at = self._at = time.monotonic()
        self._others_ms = self._cpu_of_others()
        self._thread = threading.Thread(target=self._run, name="sp-cpuprofile", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self, timeout_s: float = math.inf) -> None:
        self._stop.set()
        if self._thread.ident is not None:
            self._thread.join(timeout=min(STOP_WAIT_S, timeout_s))
            if self._thread.is_alive():
                log.warning("the CPU profile's thread did not end in time")

    def _begin(self) -> None:
        self._span_at = time.monotonic()
        self._lags: list[float] = []
        self._worked = False            # a look of this record found the server busy
        self._stacks: defaultdict[tuple[str, str, tuple[str, ...]], float] = defaultdict(float)     # by work, kind of thread and functions
        self._owners: dict[str, str] = {}
        self._threads: defaultdict[tuple[str, str], float] = defaultdict(float)
        if len(self._names) > CODES_MAX:
            self._names.clear()

    def _run(self) -> None:
        # Sleeping costs half of a timed wait on the event. A stop waits for one sleep.
        due = time.monotonic() + IDLE_S
        while not self._stop.is_set():
            time.sleep(max(0.0, due - time.monotonic()))
            self._guarded(self._turn, time.monotonic() - due)
            due = max(due, time.monotonic()) + (LOOK_S if self._looking else IDLE_S)
        self._guarded(self._write)

    @staticmethod
    def _guarded(step: Callable[..., None], *args: Any) -> None:
        try:
            step(*args)
        except Exception:  # noqa: BLE001 — a measurement must not end over one odd stack
            logbook.warn_rarely(log, "the CPU profile missed a look or a record", exc_info=True)

    @staticmethod
    def _cpu_of_others() -> float:
        return 1000 * (time.process_time() - time.thread_time())        # without this thread

    def _turn(self, late_s: float) -> None:
        now, others_ms = time.monotonic(), self._cpu_of_others()
        used_ms, elapsed_ms = max(0.0, others_ms - self._others_ms), 1000 * (now - self._at)
        self._others_ms, self._at = others_ms, now
        began = not self._looking
        self._quiet = 0 if used_ms >= BUSY * elapsed_ms else self._quiet + 1
        self._looking = not self._quiet or not began and self._quiet <= QUIET_LOOKS
        try:
            if self._looking:
                if not began:
                    self._lags.append(late_s)
                elif not self._lags:
                    self._span_at = now         # the silence before it is no part of the record
                self._worked = self._worked or not began and not self._quiet
                self._look(None if began else min(used_ms, elapsed_ms))
            elif self._lags and not self._worked:
                self._begin()       # only the end of what the record before this one told
        finally:
            if now - self._span_at >= CPU_EVERY_S:
                self._write()
            if now - self._reread_at >= REREAD_EVERY_S:
                self._reread_at = now
                if (opens := rereads._opens) is not None:
                    opens.write()

    def _look(self, used_ms: float | None) -> None:
        """``used_ms``: by all the others since the last look, one core at most. None: this is the first one, and
        only finds where the threads are."""
        frames = sys._current_frames()
        frames.pop(threading.get_ident(), None)         # or this frame would hold itself, and all the others with it
        threads = [thread for thread in threading.enumerate() if thread.native_id is not None]
        if self.by_clock:
            self._look_by_clock(frames, threads, first=used_ms is None)
        else:
            self._look_by_movement(frames, threads, used_ms)

    def _look_by_clock(self, frames: dict[int, FrameType], threads: list[threading.Thread], *, first: bool) -> None:
        before = self._used_ms
        now = {thread: ms for thread in threads if (ms := request_profile.thread_cpu_ms(thread.native_id or 0)) is not None}
        self._used_ms = now
        # One that is new used all of it since then; a foreign one is known only from its first Python code on.
        spent = {} if first else {
            thread: used for thread, ms in now.items()
            if (used := ms - before.get(thread, ms if isinstance(thread, threading._DummyThread) else 0.0)) > 0}
        works = self._works() if spent else {}
        for thread, used in spent.items():
            kind, work, since_ms = works.get(thread.native_id or 0, ("", None, None))
            self._threads[thread.name, kind] += used
            if (stack := self._stack(thread, frames)) is not None:
                self._put(kind, work, stack, used if since_ms is None else max(0.0, min(used, now[thread] - since_ms)))

    def _look_by_movement(self, frames: dict[int, FrameType], threads: list[threading.Thread], used_ms: float | None) -> None:
        before = self._places
        self._places = {thread: (id(frame), frame.f_lasti) for thread in threads if (frame := frames.get(thread.ident or 0)) is not None}
        if not used_ms:
            self._movers = set()
            return
        self._movers = {thread for thread, place in self._places.items() if before.get(thread, place) != place} or self._movers
        moved = [(thread, stack) for thread in self._movers if (stack := self._stack(thread, frames)) is not None]
        works = self._works() if moved else {}
        for thread, stack in moved:
            kind, work, _ = works.get(thread.native_id or 0, ("", None, None))
            self._put(kind, work, stack, used_ms / len(moved))

    @staticmethod
    def _works() -> dict[int, tuple[str, request_profile.Counts | None, float | None]]:
        """By the thread's number: its kind, the work it is in and its CPU clock when it went into it."""
        found: dict[int, tuple[str, request_profile.Counts | None, float | None]] = {}
        for held in request_profile.measured_threads():
            # The thread of a loop has a second one of these if a work ran on it outside the loop.
            work, since_ms = held.work_since()
            if work is not None or held.tid not in found:
                found[held.tid] = held.kind, work, since_ms
        return found

    def _put(self, kind: str, work: request_profile.Counts | None, stack: tuple[str, ...], weight_ms: float) -> None:
        if weight_ms <= 0:
            return
        who = request_profile.named(work)       # so it gets a record of its own, for this one to name
        if who is not None:
            self._owners[who[0]] = who[1]       # a request's is known when its route is
        self._stacks[who[0] if who is not None else "", kind, stack] += weight_ms

    def _name(self, frame: FrameType) -> str:
        code = frame.f_code
        known = self._names.get(id(code))
        if known is None:
            module = frame.f_globals.get("__name__")
            # Code made from a text while the program runs can be called anything.
            of_the_code = type(module) is str and getattr(sys.modules.get(module), "__dict__", None) is frame.f_globals
            known = self._names[id(code)] = code, f"{module}:{code.co_qualname}" if of_the_code else UNNAMED
        return known[1]

    def _stack(self, thread: threading.Thread, frames: dict[int, FrameType]) -> tuple[str, ...] | None:
        """The functions the thread is in, outermost first. None: it waits, or its stack was not whole."""
        names: list[str] = []
        frame, outermost = frames.get(thread.ident or 0), 0
        while frame is not None:
            names.append(self._name(frame))
            outermost = frame.f_code.co_flags
            frame = frame.f_back
        if not names or names[0].partition(":")[0] in _WAITING:
            return None
        if outermost & _STEPPED:
            return None         # the thread went on during the walk, out of a generator that has nobody above it now
        ours = thread is not threading.main_thread() and not isinstance(thread, threading._DummyThread)
        if ours and not names[-1].startswith("threading:"):
            return None         # the frame is of another thread, which got the number of this one
        inside = next((i for i, name in enumerate(names) if name in _LOOP_FRAMES), len(names))
        if not inside:
            return None
        names = names[inside - 1::-1]
        return tuple(names if len(names) <= FRAMES_MAX else [names[0], *names[1 - FRAMES_MAX:]])

    def _write(self) -> None:
        span_s, lags = time.monotonic() - self._span_at, sorted(self._lags)
        stacks, owners, threads = self._stacks, self._owners, self._threads
        self._begin()           # first: a record that cannot be written is lost, not tried again at every look
        if not lags:
            return
        numbers: dict[str, int] = {}
        rows = []
        for (work, kind, stack), weight_ms in heapq.nlargest(STACKS_MAX, stacks.items(), key=lambda item: item[1]):
            rows.append({**({"work": work, "owner": owners[work]} if work else {}), **({"thread_kind": kind} if kind else {}),
                         "frames": [numbers.setdefault(name, len(numbers) + 1) for name in stack], "weight_ms": round(weight_ms, 3)})
        by_thread: defaultdict[tuple[str, str], float] = defaultdict(float)
        for (name, kind), used in threads.items():
            by_thread[logbook.thread_name(name), kind] += used
        clocks = {"threads": [{"name": name, **({"thread_kind": kind} if kind else {}), "cpu_ms": round(used, 3)}
                              for (name, kind), used in sorted(by_thread.items(), key=lambda item: -item[1])]} if self.by_clock else {}
        self.recorder.emit(
            "cpu", schema=SCHEMA, mono_ns=time.monotonic_ns(), started_ts=logbook.STARTED_AT, span_s=round(span_s, 3),
            samples_count=len(lags), mode="cpu" if self.by_clock else "count", switch_interval_ms=round(1000 * sys.getswitchinterval(), 3),
            lag_ms={"p50": round(1000 * lags[len(lags) // 2], 3), "p95": round(1000 * lags[int(len(lags) * .95)], 3), "max": round(1000 * lags[-1], 3)},
            **clocks, stacks=rows, stacks_cut_count=len(stacks) - len(rows), frames={str(number): name for name, number in numbers.items()},
            weight_is_estimate=True)


_sampler: Sampler | None = None


def start(recorder: ultralog.Recorder) -> None:
    """Never raises: without the profile the ultra-log goes on."""
    global _sampler
    stop()
    try:
        sampler = Sampler(recorder)
        sampler.start()
        _sampler = sampler
        rereads.start(recorder)
    except Exception:  # noqa: BLE001 — see above
        log.warning("the CPU profile did not start whole; the ultra-log runs without the rest", exc_info=True)


def stop(timeout_s: float = math.inf) -> None:
    """Give ``open`` back, end the thread and write what is held. Never raises, and waits no longer than
    ``STOP_WAIT_S`` or ``timeout_s``."""
    global _sampler
    sampler, _sampler = _sampler, None
    for step in (rereads.stop, *((lambda: sampler.stop(timeout_s),) if sampler is not None else ())):
        try:
            step()
        except Exception:  # noqa: BLE001 — the ultra-log must still be able to stop
            log.warning("the CPU profile did not stop cleanly", exc_info=True)


def _after_fork() -> None:      # the child does not have the thread
    global _sampler
    _sampler = None


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)
