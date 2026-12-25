"""Locks that know which work holds them.

They take the place of ``threading.Lock``, ``RLock`` and ``Condition`` where a unit of
work (request_profile.py) can wait for another one, and are used the same way. Each
keeps what the one it replaces allows: ``WorkLock`` cannot be taken twice by one thread,
``WorkRLock`` can.

While the ultra-log is on, whoever waited gets the wait: its length in ``lock_wait_ms``
or ``notify_wait_ms``, and in ``waits`` an edge to each work that held the lock
meanwhile, one after the other, or to the work whose ``notify`` ended the wait. A lock
nobody waits for only remembers its holder, and nothing here writes a record: the wait
is kept in the waiting work until that one ends.
"""
from __future__ import annotations

import itertools
import threading
import time
from typing import Any

from . import request_profile, ultralog

#: The locks a page's reads take: a wait for them is also in ``view_wait_ms``.
_OF_VIEWS = frozenset({"view", "read"})
#: Holders remembered for those who wait. Past it the older half becomes one part without a name.
_PAST_MAX = 1024

_Holder = tuple[str, str] | None


class WorkLock:
    """``threading.Lock``: taken once, by one thread at a time."""
    __slots__ = ("resource", "_inner", "_holder", "_waiting", "_past")
    #: Made with no arguments. A plain function here would be a method, and be given the lock itself.
    _make: Any = staticmethod(threading.Lock)

    def __init__(self, resource: str) -> None:
        self.resource = resource
        self._inner = self._make()
        self._holder: request_profile.Counts | None = None      # written by the thread that holds the lock
        self._waiting: list[object] = []
        self._past: list[tuple[_Holder, float]] = []            # who let it go while somebody waited, and when

    def __enter__(self) -> bool:
        if not self._inner.acquire(False):
            self._wait(-1)
        if ultralog._recorder is not None:
            self._holder = request_profile.innermost()
        return True

    def __exit__(self, *_exc: object) -> None:
        self.release()

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        if blocking and timeout == -1:
            return self.__enter__()
        if blocking and timeout > 0:
            taken = self._inner.acquire(False) or self._wait(timeout)
        else:       # only a look, or arguments that a lock refuses
            taken = self._inner.acquire(blocking, timeout)
        if taken and ultralog._recorder is not None:
            self._holder = request_profile.innermost()
        return taken

    def release(self) -> None:
        self._left()
        self._inner.release()

    def locked(self) -> bool:
        return self._inner.locked()

    def _left(self) -> None:
        holder, self._holder = self._holder, None
        if self._waiting:
            past = self._past
            past.append((request_profile.named(holder), time.perf_counter()))
            if len(past) > _PAST_MAX:
                half = _PAST_MAX // 2
                past[:half] = [(None, past[half - 1][1])]

    def _held_by(self) -> _Holder:
        return request_profile.named(self._holder)

    def _wait(self, timeout: float) -> bool:
        """Somebody else has it. The wait is kept however it ends."""
        me, taken, before = object(), False, self._holder
        start = time.perf_counter()
        self._waiting.append(me)
        try:
            with request_profile.waiting_for("lock", self._held_by):
                taken = self._inner.acquire(True, timeout)
            return taken
        finally:
            end = time.perf_counter()
            past = self._past[:]
            # Not taken: it is still held. Taken: the moment after the last release is the last holder's too.
            now = before if taken else self._holder
            if taken and ultralog._recorder is not None:
                self._holder = request_profile.innermost()      # before the rest: whoever comes meanwhile waits for us
            self._waiting.remove(me)
            if taken and not self._waiting:
                self._past.clear()
            self._keep(start, end, past, now, taken)

    def _keep(self, start: float, end: float, past: list[tuple[_Holder, float]],
              now: request_profile.Counts | None, taken: bool) -> None:
        if self.resource in _OF_VIEWS and (reader := request_profile.current()) is not None:
            reader.charge("view_wait_ms", 1000 * (end - start))
        if ultralog._recorder is None:
            return
        parts: list[tuple[_Holder, float]] = []     # each holder, and until when it was waited for
        for holder, until in past:
            if start < until <= end:
                if parts and parts[-1][0] == holder:
                    parts.pop()
                parts.append((holder, until))
        if taken and parts:
            parts[-1] = parts[-1][0], end
        else:
            parts.append((request_profile.named(now), end))
        for holder, until in parts:
            request_profile.waited("lock", self.resource, start, until, holder)
            start = until


class WorkRLock(WorkLock):
    """``threading.RLock``: the thread that holds it may take it again. Good for a ``Condition``."""
    __slots__ = ("_depth",)
    _make = staticmethod(threading.RLock)

    def __init__(self, resource: str) -> None:
        super().__init__(resource)
        self._depth = 0

    def __enter__(self) -> bool:
        if not self._inner.acquire(False):
            self._wait(-1)
        self._deeper()
        return True

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        if blocking and (timeout == -1 or timeout > 0):
            taken = self._inner.acquire(False) or self._wait(timeout)
        else:
            taken = self._inner.acquire(blocking, timeout)
        if taken:
            self._deeper()
        return taken

    def _deeper(self) -> None:
        if not self._depth and ultralog._recorder is not None:
            self._holder = request_profile.innermost()
        self._depth += 1

    def release(self) -> None:
        if not self._inner._is_owned():
            raise RuntimeError("cannot release un-acquired lock")
        self._depth -= 1
        if not self._depth:
            self._left()
        self._inner.release()

    # What Condition.wait() calls in place of release() and acquire(), so that it lets go of every level.
    def _is_owned(self) -> bool:
        return self._inner._is_owned()

    def _release_save(self) -> int:
        depth, self._depth = self._depth, 0
        self._left()
        self._inner._release_save()
        return depth

    def _acquire_restore(self, depth: int) -> None:
        if not self._inner.acquire(False):
            self._wait(-1)
        for _ in range(depth - 1):
            self._inner.acquire()
        self._deeper()
        self._depth = depth


class WorkCondition(threading.Condition):
    """``threading.Condition()``, with a ``WorkRLock``. A wait has two parts: until somebody notified,
    which that work answers for, and from there until the lock is free, which its holders do.

    ``wait`` is the standard one. It puts its waiter into ``_waiters``, then calls ``_release_save``, and
    ``_acquire_restore`` as soon as it is awake."""
    _waiters: Any

    def __init__(self, resource: str) -> None:
        self._own = WorkRLock(resource)
        super().__init__(self._own)     # pyright: ignore[reportArgumentType] — any lock with these methods will do
        self._release_save, self._acquire_restore = self._leave, self._return
        self._told: dict[Any, tuple[_Holder, float]] = {}      # by waiter: who notified it, and when

    def _leave(self) -> tuple[Any, float, request_profile.waiting_for, int]:
        waiting = request_profile.waiting_for("notify")
        waiting.__enter__()
        return self._waiters[-1], time.perf_counter(), waiting, self._own._release_save()

    def _return(self, state: tuple[Any, float, request_profile.waiting_for, int]) -> None:
        waiter, start, waiting, depth = state
        end = time.perf_counter()
        waiting.__exit__()
        self._own._acquire_restore(depth)
        by, told = self._told.pop(waiter, (None, end))
        # Told after the time was up, while it waited for the lock: nobody ended this wait.
        request_profile.waited("notify", self._own.resource, start, end, by if told <= end else None)

    def notify(self, n: int = 1) -> None:       # notify_all comes here too
        if n > 0 and self._waiters and ultralog._recorder is not None and self._own._is_owned():
            told = request_profile.named(request_profile.innermost()), time.perf_counter()
            for waiter in itertools.islice(self._waiters, n):
                self._told[waiter] = told
        super().notify(n)
