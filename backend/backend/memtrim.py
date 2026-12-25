"""Give freed heap pages back to the system after the store's rebuilds.

The server's resident memory grows during rebuilds and reads and stays
there: glibc keeps the freed pages in its arenas. A ``malloc_trim(0)``
once the rebuilds have stopped returns them. On a copy of real data it
lowered the server's RSS after ten rebuilds from 1115 to 951 MiB (median
of three runs, the server memory night of 3 Dec, kept in debt/tails), at
about 0.6 CPU seconds more over the run and no measurable change in
response times.

The call holds each malloc arena's lock while it trims: about 0.2 s on a
1.2 GB heap. A malloc in any thread may wait that long, at most once a
minute and only after 10 s without a rebuild.

Linux with glibc only: macOS, Windows and musl have no such call, and
there the trimmer does nothing. ``SP_MALLOC_TRIM=0`` turns it off.
"""
from __future__ import annotations

import ctypes
import logging
import os
import sys
import time
from collections.abc import Callable
from typing import Any

from . import ultralog

log = logging.getLogger(__name__)

#: Seconds without a rebuild before the pages are given back.
QUIET_S = 10.0
#: At most one trim per this many seconds.
MIN_GAP_S = 60.0


def choose(platform: str = sys.platform, confstr: Callable[[str], str | None] | None = getattr(os, "confstr", None),
           load: Callable[[Any], Any] = ctypes.CDLL) -> Callable[[int], int] | None:
    """The libc ``malloc_trim``, or None where there is none.

    The platform and the libc are checked before any native lookup, so
    macOS and Windows never load anything here."""
    if platform != "linux" or confstr is None:
        return None
    try:
        version = confstr("CS_GNU_LIBC_VERSION") or ""
        if not version.startswith("glibc "):
            return None
        trim = getattr(load(None), "malloc_trim", None)
        if trim is not None:
            trim.argtypes = [ctypes.c_size_t]
            trim.restype = ctypes.c_int
        return trim
    except (ValueError, OSError, AttributeError):
        return None


class Trimmer:
    """Trims once after a series of rebuilds, when the store is quiet."""

    def __init__(self, trim: Callable[[int], int] | None = None, clock: Callable[[], float] = time.monotonic) -> None:
        self._trim = trim
        self._clock = clock
        self._trimmed_builds = 0
        self._last_trim = float("-inf")

    @property
    def active(self) -> bool:
        return self._trim is not None

    @classmethod
    def for_this_system(cls) -> Trimmer:
        if os.environ.get("SP_MALLOC_TRIM", "1") == "0":
            return cls(None)
        return cls(choose())

    def due(self, builds: int, building: bool, last_build_s: float) -> bool:
        if self._trim is None or building or builds == self._trimmed_builds:
            return False
        now = self._clock()
        return now - last_build_s >= QUIET_S and now - self._last_trim >= MIN_GAP_S

    @ultralog.measured("loop", "trim")
    def maybe_trim(self, store: Any) -> bool:
        """Trim if the store rebuilt since the last trim and is quiet now."""
        builds, building, last = store.build_state()
        if not self.due(builds, building, last):
            return False
        assert self._trim is not None
        try:
            self._trim(0)
        except Exception:  # noqa: BLE001 — a failed trim only leaves the pages where they were
            log.exception("malloc_trim failed")
        self._trimmed_builds = builds
        self._last_trim = self._clock()
        return True
