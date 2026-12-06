"""The idle memory trim: only on Linux with glibc, once after rebuilds, when quiet."""
from __future__ import annotations

import time

import pytest

from backend import memtrim
from backend.memtrim import MIN_GAP_S, QUIET_S, Trimmer, choose


def _forbidden(*_args):
    raise AssertionError("an unsupported platform reached the native lookup")


def _missing(_name):
    raise ValueError("unknown confstr name")


@pytest.mark.parametrize("platform,confstr", [
    ("darwin", _forbidden), ("win32", _forbidden), ("linux", lambda _k: "musl 1.2"),
    ("linux", lambda _k: None), ("linux", _missing), ("linux", None),
])
def test_no_trim_off_glibc(platform, confstr):
    assert choose(platform, confstr, _forbidden) is None


def test_glibc_without_the_symbol():
    assert choose("linux", lambda _k: "glibc 2.39", lambda _h: object()) is None


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _Store:
    def __init__(self) -> None:
        self.state = (0, False, float("-inf"))

    def build_state(self):
        return self.state


def _trimmer():
    calls: list[int] = []
    clock = _Clock()
    return Trimmer(lambda pad: calls.append(pad) or 1, clock), calls, clock


def test_trims_once_after_quiet_rebuilds():
    trimmer, calls, clock = _trimmer()
    store = _Store()
    assert not trimmer.maybe_trim(store), "no rebuild yet: nothing to give back"
    store.state = (3, False, clock.now)
    assert not trimmer.maybe_trim(store), "the store is not quiet yet"
    clock.now += QUIET_S
    assert trimmer.maybe_trim(store)
    assert calls == [0]
    clock.now += MIN_GAP_S * 10
    assert not trimmer.maybe_trim(store), "no rebuild since the last trim"
    assert calls == [0]


def test_never_while_building_and_at_most_once_a_gap():
    trimmer, calls, clock = _trimmer()
    store = _Store()
    store.state = (1, False, clock.now - QUIET_S)
    assert trimmer.maybe_trim(store)
    store.state = (2, True, clock.now - QUIET_S)
    clock.now += MIN_GAP_S
    assert not trimmer.maybe_trim(store), "a build runs"
    store.state = (2, False, clock.now - QUIET_S)
    clock.now -= 1
    assert not trimmer.maybe_trim(store), "within the gap after the last trim"
    clock.now += 1
    assert trimmer.maybe_trim(store)
    assert calls == [0, 0]


def test_quiet_store_within_the_gap_is_not_trimmed():
    trimmer, calls, clock = _trimmer()
    store = _Store()
    store.state = (1, False, clock.now - QUIET_S)
    assert trimmer.maybe_trim(store)
    clock.now += MIN_GAP_S - 1
    store.state = (2, False, clock.now - QUIET_S * 2)
    assert not trimmer.maybe_trim(store), "quiet, rebuilt, but under a minute since the last trim"
    clock.now += 1
    assert trimmer.maybe_trim(store)
    assert calls == [0, 0]


def test_a_failing_trim_is_not_raised():
    def boom(_pad):
        raise OSError("no")
    store = _Store()
    store.state = (1, False, float("-inf"))
    assert Trimmer(boom, _Clock()).maybe_trim(store)


def test_off_by_environment(monkeypatch):
    monkeypatch.setenv("SP_MALLOC_TRIM", "0")
    assert not Trimmer.for_this_system().active
    monkeypatch.delenv("SP_MALLOC_TRIM")
    assert Trimmer.for_this_system().active == (choose() is not None)


def test_store_reports_its_builds(tmp_path):
    from backend.db import ViewStore
    store = ViewStore(tmp_path)
    before, building, _ = store.build_state()
    start = time.monotonic()
    store.rebuild()
    after, building, done_at = store.build_state()
    assert after == before + 1 and not building and done_at >= start
    assert memtrim.QUIET_S > 0


def test_server_loop_trims_a_quiet_store(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from backend import server
    calls: list[int] = []
    monkeypatch.setattr(server, "TRIM_TICK_SECONDS", 0.01)
    monkeypatch.setattr(memtrim.Trimmer, "for_this_system",
                        classmethod(lambda cls: cls(lambda pad: calls.append(pad) or 1)))
    store = _Store()
    store.state = (2, False, float("-inf"))
    app = SimpleNamespace(state=SimpleNamespace(store=store))

    async def run():
        task = asyncio.create_task(server._trim_loop(app))  # type: ignore[arg-type]
        for _ in range(200):
            await asyncio.sleep(0.01)
            if calls:
                break
        task.cancel()
    asyncio.run(run())
    assert calls == [0]


def test_server_loop_ends_where_there_is_no_trim(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from backend import server
    monkeypatch.setattr(memtrim.Trimmer, "for_this_system", classmethod(lambda cls: cls(None)))
    asyncio.run(asyncio.wait_for(server._trim_loop(SimpleNamespace()), 1))  # type: ignore[arg-type]
