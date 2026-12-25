"""How many objects of each type the server holds, counted by the server itself when its memory grows.

``GrowthWatch`` looks at the ``snapshot`` records of this life of the server (snapshots.py) and says when to count:
memory grew at least ``CENSUS_MB_PER_H`` an hour over the last ``CENSUS_WINDOW_MINUTES`` and close to a straight
line, or it is at ``CENSUS_CEILING_MB`` or above. The first minutes of a life are its start and do not count, and
after a census there is none for ``CENSUS_REST_S``. The mart ``census_fires`` (ultramarts.py) asks the index the same
question with the same limits.

``take`` counts and writes one ``census`` record. While the interpreter lists the objects no other thread of the
server runs: 0.2 to 0.5 s with 2 GB of objects, about a fifth of one full garbage collection, which the interpreter
makes on its own. The record says how long it was (``listing_ms``). The counting goes in pieces, with a turn for the
others after each.

A type is named only as the code that defines it does, ``module:class``. A class that is not found in its module by
that name was made while the program ran, maybe from data: it is counted without a name. No object is looked into.
"""
from __future__ import annotations

import gc
import statistics
import sys
import threading
import time
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from . import logbook, ultralog
from .ultraindex_schema import SETTLE_S

SCHEMA = 1
CENSUS_MB_PER_H, CENSUS_R2, CENSUS_WINDOW_MINUTES, CENSUS_MIN_MINUTES, CENSUS_CEILING_MB = 200, 0.7, 120, 100, 4096
CENSUS_REST_S = 2 * 3600
#: The types with the most objects have a row each; of the others the record says how many there are.
TYPES_MAX = 100
#: Counted between two turns for the other threads: two or three milliseconds.
PIECE = 20_000
UNNAMED = "(unnamed)"
_MB = 1024 * 1024
_HEAP_TYPE = 1 << 9         # Py_TPFLAGS_HEAPTYPE: made while the program runs. The others are compiled in.


@dataclass(frozen=True)
class Growth:
    """Why a census is due. Without a slope: too few minutes to have one."""
    rule: str                           # slope | ceiling
    minutes: int
    mb_per_h: float | None = None
    r2: float | None = None

    def fields(self) -> dict[str, Any]:
        found = {"rule": self.rule, "slope_minutes_count": self.minutes}
        return found if self.mb_per_h is None or self.r2 is None else {
            **found, "slope_mb_per_h": round(self.mb_per_h, 1), "slope_r2": round(self.r2, 3)}


class GrowthWatch:
    """The memory of one life of the server, a mean for each minute of the clock, as the mart has it."""

    def __init__(self, started: float) -> None:
        self.started = started
        self.minutes: dict[int, list[float]] = {}
        self.fired_at: float | None = None

    def add(self, at: float, rss_bytes: float) -> Growth | None:
        """Take in a snapshot of the moment ``at``. The answer is the reason for a census, once in a while."""
        if at < self.started + SETTLE_S:
            return None
        now = int(at // 60)
        self.minutes.setdefault(now, []).append(rss_bytes / _MB)
        self.minutes = {minute: held for minute, held in self.minutes.items() if now - CENSUS_WINDOW_MINUTES < minute <= now}
        growth = self._judge(now)
        if growth is None or self.fired_at is not None and at - self.fired_at < CENSUS_REST_S:
            return None
        self.fired_at = at              # a census that fails is not tried again every minute
        return growth

    def _judge(self, now: int) -> Growth | None:
        hours = [minute / 60 for minute in self.minutes]
        held = [statistics.fmean(found) for found in self.minutes.values()]
        slope = r2 = None
        if len(hours) > 1:
            slope = statistics.linear_regression(hours, held).slope
            r2 = statistics.correlation(hours, held) ** 2 if len(set(held)) > 1 else 1.0        # flat: a straight line too
            if len(hours) >= CENSUS_MIN_MINUTES and slope >= CENSUS_MB_PER_H and r2 >= CENSUS_R2:
                return Growth("slope", len(hours), slope, r2)
        if statistics.fmean(self.minutes[now]) >= CENSUS_CEILING_MB:
            return Growth("ceiling", len(hours), slope, r2)
        return None


def _of_type(kind: type, name: str) -> Any:
    return type.__dict__[name].__get__(kind)        # past a metaclass, which can run code of its own


def _names_in(found: Any) -> Any:
    """What a module or a class defines. Looked up, not asked for: a module can import something when it is asked."""
    try:
        return _of_type(found, "__dict__") if issubclass(type(found), type) else object.__getattribute__(found, "__dict__")
    except AttributeError:
        return {}


def type_name(kind: type) -> str:
    try:
        module, name = _of_type(kind, "__module__"), _of_type(kind, "__qualname__")
    except AttributeError:
        return UNNAMED
    if type(module) is not str or type(name) is not str:
        return UNNAMED
    if not _of_type(kind, "__flags__") & _HEAP_TYPE:
        return f"{module}:{name}"
    found: Any = sys.modules.get(module)
    for part in name.split("."):
        found = _names_in(found).get(part)
    return f"{module}:{name}" if found is kind else UNNAMED


def _rows(counted: Counter[type]) -> tuple[list[dict[str, Any]], int]:
    named: Counter[str] = Counter()
    for kind, count in counted.items():
        named[type_name(kind)] += count
    # Of equal counts the same ones first, whatever order they came in.
    ordered: Iterable[tuple[str, int]] = sorted(named.items(), key=lambda item: (-item[1], item[0]))
    rows = [{"type": name, "objects_count": count} for name, count in ordered]
    return rows[:TYPES_MAX], max(0, len(rows) - TYPES_MAX)


@ultralog.measured("loop", "census")
def take(recorder: ultralog.Recorder, growth: Growth, rss_bytes: int, stopping: threading.Event) -> None:
    """``stopping``: the server stops, and a census under way ends without a record."""
    if stopping.is_set():
        return
    began = time.perf_counter()
    objects = gc.get_objects()
    listing_ms, total = ultralog.elapsed(began), len(objects)
    counted: Counter[type] = Counter()
    while objects:
        piece = objects[-PIECE:]
        del objects[-PIECE:]
        counted.update(map(type, piece))
        del piece
        if stopping.is_set():
            return
        time.sleep(0)
    types, cut = _rows(counted)
    recorder.emit("census", schema=SCHEMA, mono_ns=time.monotonic_ns(), started_ts=logbook.STARTED_AT, **growth.fields(),
                  rss_bytes=rss_bytes, listing_ms=listing_ms, ms=ultralog.elapsed(began), objects_count=total,
                  types=types, types_cut_count=cut)
