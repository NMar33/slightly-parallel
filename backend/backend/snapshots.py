"""The server's own state once a minute, as a ``snapshot`` record of the ultra-log: memory, what the interpreter
holds, the CPU of each thread and how much of it was spent in works, and how much data there is.

Only while the ultra-log is on: the loop that calls this (server.py) asks that first. Every number is one the server
or the system already has. Nothing walks the data folder for it; the one file read there is the list of tabs. A number
that this system does not give, or that is not known yet, is left out of the record. What is counted over the minute
is not in the first record after a start or after the ultra-log was switched on: it has ``span_s`` 0.

A thread's CPU that no work used is the difference of its two numbers. A thread that ended since the last snapshot is
in no row, and one that used nothing meanwhile has none.
"""
from __future__ import annotations

import gc
import re
import sys
import threading
import time
import weakref
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import census, logbook, request_profile, ultralog

SCHEMA = 1
#: Where the kernel tells a process of its swap, and of the machine's pressure. None where there is no such place.
_STATUS: Path | None = Path("/proc/self/status") if sys.platform.startswith("linux") else None
_PRESSURE: Path | None = Path("/proc/pressure") if sys.platform.startswith("linux") else None
_THREAD_CLOCKS = sys.platform.startswith("linux")
#: The threads of the ultra-log itself: its writer and the CPU profile.
OBSERVERS = frozenset({"sp-ultralog", "sp-cpuprofile"})


def code_version() -> str:
    """The release and the code it runs: two builds of one release differ."""
    from . import __version__
    from .disk_catalogue import code_fingerprint
    return f"{__version__}+{code_fingerprint()}"


def _memory() -> dict[str, int]:
    held = logbook.memory_info()
    found = {"rss_bytes": held.rss, "vm_bytes": held.vms}
    if _STATUS is not None:
        try:
            swap = re.search(r"^VmSwap:\s+(\d+) kB$", _STATUS.read_text(encoding="utf-8", errors="replace"), re.M)
        except OSError:
            swap = None
        if swap is not None:
            found["swap_bytes"] = 1024 * int(swap[1])
    return found


def _pressure() -> dict[str, float]:
    """How much of the last 60 s some process of the machine waited for each of them, in percent."""
    found: dict[str, float] = {}
    if _PRESSURE is None:
        return found
    for of in ("cpu", "io", "memory"):
        try:
            some = re.search(r"^some .*\bavg60=([\d.]+)", (_PRESSURE / of).read_text(encoding="utf-8"), re.M)
        except OSError:         # a kernel without it, or one that keeps it off
            continue
        if some is not None:
            found[f"psi_{of}_some_pct"] = float(some[1])
    return found


def _volume(store: Any) -> dict[str, int]:
    from . import termlib

    found = {"projects_count": len(store.projects), "chats_count": len(store.agent_snapshot())}
    sizes = store.chat_sizes()
    if sizes is not None:
        found.update(chat_bytes_total=sum(sizes), chat_bytes_max=max(sizes, default=0))
    try:
        found["tabs_count"] = len(termlib.rows(Path(store.data_root), require_readable=True))
    except (OSError, ValueError):
        pass
    return found


@dataclass(frozen=True)
class _Seen:
    """What had been counted at one snapshot, for the difference at the next."""
    recorder: ultralog.Recorder
    at: float
    store: weakref.ref[Any]             # a data folder that was left is not kept in memory for this
    revision: int
    steps: int
    threads: dict[threading.Thread, tuple[float, float]]        # its CPU, and that in works, in ms


class Snapshots:
    """The snapshots of one life of the server, which began at ``started``. Made on the event loop's thread."""

    def __init__(self, started: float) -> None:
        self.loop, self.loop_thread = request_profile._loop_thread(), threading.current_thread()
        self.watch = census.GrowthWatch(started)
        #: The server stops: a census is cut short.
        self.stopping = threading.Event()
        self._before: _Seen | None = None
        self._own_ms = 0.0              # spent here after the last record was made

    @ultralog.measured("loop", "snapshot")
    def take(self, store: Any, sample: dict[str, Any] | None) -> None:
        """``sample``: what ``logbook.resource_sample`` has just found, if it could; a 0 there was not read."""
        recorder = ultralog.current_recorder()
        if recorder is None:
            return
        began = time.thread_time()
        memory, collected = _memory(), gc.get_stats()
        known = {name: sample[key] for name, key in (("threads_count", "threads"), ("fds_count", "open_files"))
                 if sample is not None and sample.get(key)}
        fields = {
            "schema": SCHEMA, "mono_ns": time.monotonic_ns(), "started_ts": logbook.STARTED_AT, "version": code_version(),
            **memory, "allocated_blocks_count": sys.getallocatedblocks(),
            "gc_collections_count": [of["collections"] for of in collected], "gc_collected_count": [of["collected"] for of in collected],
            **known, "dropped_records_count": recorder.dropped, **_volume(store), **_pressure(),
        }
        so_far = time.thread_time()
        at = time.time()
        recorder.emit("snapshot", **fields, **self._since_the_last(recorder, store, self._own_ms + 1000 * (so_far - began)))
        growth = self.watch.add(at, memory["rss_bytes"])
        if growth is not None:
            census.take(recorder, growth, memory["rss_bytes"], self.stopping)
        self._own_ms = 1000 * (time.thread_time() - so_far)

    def _since_the_last(self, recorder: ultralog.Recorder, store: Any, own_ms: float) -> dict[str, Any]:
        """What was used and done since the snapshot before this one, in the same recording."""
        before = self._before
        kinds, threads = self._look(before.threads if before is not None else {})
        self._before = now = _Seen(recorder, time.monotonic(), weakref.ref(store), store.published_revision, self.loop.steps, threads)
        if before is None or before.recorder is not recorder:
            return {"span_s": 0.0}
        found: dict[str, Any] = {"span_s": round(now.at - before.at, 3), "loop_steps_count": now.steps - before.steps}
        if before.store() is store:       # another data folder counts from its own beginning
            found["data_changes_count"] = now.revision - before.revision
        if not _THREAD_CLOCKS:
            return found
        found["threads"], observer_ms = [], own_ms
        for thread, (cpu, in_work) in threads.items():
            cpu_before, in_work_before = before.threads.get(thread, (0.0, 0.0))
            cpu_ms, in_work_ms = round(cpu - cpu_before, 3), round(in_work - in_work_before, 3)
            if thread is self.loop_thread:
                found.update(loop_cpu_ms=cpu_ms, loop_named_cpu_ms=in_work_ms)
            if thread.name in OBSERVERS:
                observer_ms += cpu_ms
            if cpu_ms:
                kind = {"thread_kind": kinds[thread]} if thread in kinds else {}
                found["threads"].append({"name": logbook.thread_name(thread.name), **kind, "cpu_ms": cpu_ms, "in_work_cpu_ms": in_work_ms})
        found["observer_cpu_ms"] = round(observer_ms, 3)
        return found

    @staticmethod
    def _look(
        before: dict[threading.Thread, tuple[float, float]],
    ) -> tuple[dict[threading.Thread, str], dict[threading.Thread, tuple[float, float]]]:
        """Of every thread that was in a work what kind it is; of every thread its CPU so far, and that in works."""
        if not _THREAD_CLOCKS:
            return {}, {}
        measured: dict[int, list[Any]] = {}
        for held in request_profile.measured_threads():
            measured.setdefault(held.tid, []).append(held)
        kinds: dict[threading.Thread, str] = {}
        found: dict[threading.Thread, tuple[float, float]] = {}
        for thread in threading.enumerate():
            tid = thread.native_id
            cpu_ms = request_profile.thread_cpu_ms(tid) if tid is not None else None
            if tid is None or cpu_ms is None:
                continue
            # The thread of a loop has a second one of these if a work ran on it outside the loop.
            here = measured.get(tid, [])
            in_work = min(cpu_ms, sum(held.in_work(cpu_ms) for held in here))
            # A step that ended while we looked can be missing this time. It is in the next one.
            found[thread] = cpu_ms, max(in_work, before.get(thread, (0.0, 0.0))[1])
            if here:
                kinds[thread] = "loop" if any(held.kind == "loop" for held in here) else here[0].kind
        return kinds, found
