"""The sampled stacks of the ultra-log (backend/cpuprofile.py), on invented loads."""
from __future__ import annotations

import asyncio
import builtins
import gc
import itertools
import json
import os
import sys
import threading
import time
import types
import weakref
from collections import Counter
from types import SimpleNamespace
from typing import Any

import pytest

from backend import cpuprofile, logbook, request_profile, rereads, ultralog
from tests.test_task_steps import recorder
from tests.test_ultraindex import START
from tests.test_ultramarts import ask, index

ME = __name__
TRIES = 1200
#: So many looks of one weight tell a share of two thirds to within 0.12, with room.
LOOKS_WANTED = 150
#: How the stacks are weighed: by each thread's clock where there is one, else by what moved.
MODES = ["cpu", "count"] if cpuprofile.has_thread_clocks() else ["count"]
SECRET = "an invented secret"


@pytest.fixture
def rows(monkeypatch):
    """The records, in memory."""
    kept: list[dict] = []
    monkeypatch.setattr(ultralog, "_recorder", recorder(kept))
    monkeypatch.setattr(request_profile, "_long", {})
    monkeypatch.setattr(logbook, "_warned_at", {})
    return kept


def sampler(*, by_clock: bool | None = None) -> cpuprofile.Sampler:
    now = ultralog.current_recorder()
    assert now is not None
    return cpuprofile.Sampler(now, by_clock=by_clock)


def of(rows: list[dict], kind: str) -> list[dict]:
    return [row for row in rows if row["kind"] == kind]


def until(ready) -> None:
    for _ in range(TRIES):
        if ready():
            return
        time.sleep(0.05)
    raise AssertionError("it did not come")


def spend(cpu_ms: float) -> None:
    end = time.thread_time() + cpu_ms / 1000
    while time.thread_time() < end:
        sum(i * i for i in range(100))


def two_thirds() -> None:
    spend(100)


def one_third() -> None:
    spend(50)


#: Whether the sampler has looked often enough for the shares to be told: a test says so, the load asks after each round.
LOAD = SimpleNamespace(enough=lambda: True)
ROUNDS_MAX = 6
_turns = itertools.count()


def between() -> None:
    """Of another length each time, so that a sampler that wakes at a steady pace does not always land in the same part."""
    spend(7 + 31 * next(_turns) % 97)


def known_load() -> None:
    for _round in range(ROUNDS_MAX):
        for _ in range(10):
            two_thirds()
            one_third()
        if LOAD.enough():
            return
        between()


def sleeper() -> None:
    time.sleep(1)


def in_pool() -> None:
    pool = request_profile.WorkPool(2)
    jobs = [pool.submit(known_load), pool.submit(sleeper)]
    for job in jobs:
        job.result()
    pool.shutdown()


async def step() -> None:
    known_load()


def on_loop() -> None:
    async def main() -> None:
        request_profile.follow_ultra_log(asyncio.get_running_loop())
        await asyncio.gather(asyncio.create_task(step()), asyncio.to_thread(sleeper))
    asyncio.run(main())


@pytest.fixture
def servers_interval():
    before = sys.getswitchinterval()
    sys.setswitchinterval(0.0005)
    yield
    sys.setswitchinterval(before)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("where, owner, kind", [(in_pool, "known_load", "pool"), (on_loop, "step", "loop")])
def test_a_known_load_has_the_known_shares(rows, servers_interval, monkeypatch, mode, where, owner, kind):
    """By a thread's clock one round of the load is enough. By what moved, a look puts all that was used since the
    look before it where it finds the thread, so a share is as good as the looks are many and alike: on a busy machine
    the sampler is woken seldom and unevenly. There the load goes on until the looks tell enough, and the shares are
    held to what they can tell."""
    held = sampler(by_clock=mode == "cpu")
    given: list[float] = []         # what each look had to put somewhere

    def told() -> float:
        """As many looks of one weight as these are worth."""
        return sum(given) ** 2 / (sum(ms * ms for ms in given) or 1.0)

    if mode == "count":
        plain = held._look

        def look(used_ms: float | None) -> None:
            given.append(used_ms or 0.0)
            plain(used_ms)

        monkeypatch.setattr(held, "_look", look)
        monkeypatch.setattr(LOAD, "enough", lambda: told() >= LOOKS_WANTED)
    held.start()
    where()
    held.stop()
    records = of(rows, "cpu")       # one, unless the load went on for longer than a record is
    assert records and (mode == "count" or len(records) == 1)
    looks = sum(record["samples_count"] for record in records)
    parts: Counter[str] = Counter()
    works = set()
    for frames, stack in ((record["frames"], stack) for record in records for stack in record["stacks"]):
        names = [frames[str(number)] for number in stack["frames"]]
        if stack.get("owner") == f"{ME}:{owner}":
            works.add(stack["work"])
            assert stack["thread_kind"] == kind
            part = "two" if f"{ME}:two_thirds" in names else "one" if f"{ME}:one_third" in names else "between" if f"{ME}:between" in names else "rest"
            parts[part] += stack["weight_ms"]
        elif stack.get("owner") == f"{ME}:sleeper":
            parts["sleeper"] += stack["weight_ms"]
    whole = parts["two"] + parts["one"] + parts["rest"]
    # By the clock 0.12, as it always was. By what moved: three deviations of a share of 2/3 told by so many looks,
    # and never more exact than that 0.12, which it is from 139 looks on.
    near = 0.12 if mode == "cpu" else max(0.12, 3 * (2 / 9 / max(1.0, told())) ** 0.5)
    assert abs(parts["two"] / whole - 2 / 3) < near and abs(parts["one"] / whole - 1 / 3) < near, (looks, told(), near)
    # Without clocks a thread that wakes from its sleep gets a share of one look, once or twice.
    assert parts["sleeper"] < (5 if mode == "cpu" else 0.1 * whole)
    assert len(works) == 1 and all(record["mode"] == mode and record["switch_interval_ms"] == 0.5 for record in records)
    if mode == "cpu":
        assert 1200 < whole < 1550, "it burned 1500 ms, less what came before the first look"
        assert looks >= 20
    own, = [row for row in rows if row["kind"] == "work" and row["owner"] == f"{ME}:{owner}"] or [None]
    if own is not None:         # a task of no work is written by the writer's thread, which is not here
        assert works == {own["work"]}


FIELDS = {"kind", "schema", "mono_ns", "started_ts", "span_s", "samples_count", "mode", "switch_interval_ms", "lag_ms", "stacks",
          "stacks_cut_count", "frames", "weight_is_estimate"}


class Parked:
    """A thread that stands in a function until it is let go."""

    def __init__(self, stand, name: str = "sp-invented") -> None:
        self.read, self.write = os.pipe()
        self.end = threading.Event()
        self.thread = threading.Thread(target=stand, args=(self,), name=name)

    def __enter__(self) -> Parked:
        self.thread.start()
        until(lambda: self.names() is not None)
        return self

    def names(self) -> str | None:
        """Its innermost function, once it stands there."""
        frame = sys._current_frames().get(self.thread.ident or 0)
        name = frame.f_code.co_name if frame is not None else None
        return name if name in ("standing", "wait") else None

    def __exit__(self, *_exc: object) -> None:
        self.end.set()
        os.write(self.write, b"x")
        self.thread.join()
        os.close(self.read)
        os.close(self.write)


def standing(parked: Parked) -> None:
    secret = SECRET         # noqa: F841 — what a record must not hold
    os.read(parked.read, 1)


def waiting(parked: Parked) -> None:
    parked.end.wait()


class Clocks:
    """Invented CPU clocks, and which thread is in which work since when."""

    def __init__(self, monkeypatch, thread: threading.Thread) -> None:
        self.thread, self.ms = thread, 100.0
        self.work: request_profile.Counts | None = None
        self.since = 0.0
        monkeypatch.setattr(request_profile, "thread_cpu_ms", lambda tid: self.ms if tid == thread.native_id else 0.0)
        monkeypatch.setattr(request_profile, "measured_threads", lambda: [] if self.work is None else [
            SimpleNamespace(tid=thread.native_id, kind="own", work=self.work, work_since=lambda: (self.work, self.since))])


def looked(rows: list[dict], monkeypatch, thread: threading.Thread, before) -> dict:
    """The record of two looks, with ``before`` between them."""
    clocks = Clocks(monkeypatch, thread)
    held = sampler(by_clock=True)
    held._look(None)
    before(clocks)
    held._look(20.0)
    held._lags.append(0.001)
    held._write()
    return of(rows, "cpu")[-1]


def test_a_stack_names_its_work_and_gets_no_more_than_was_used_in_it(rows, monkeypatch):
    work = request_profile.Counts(work="a" * 32, owner="invented:work")

    def went_in(clocks: Clocks) -> None:
        clocks.ms, clocks.work, clocks.since = 118.0, work, 113.0

    with Parked(standing) as parked:
        record = looked(rows, monkeypatch, parked.thread, went_in)
    [stack] = record["stacks"]
    assert (stack["work"], stack["owner"], stack["thread_kind"], stack["weight_ms"]) == ("a" * 32, "invented:work", "own", 5.0)
    assert record["threads"] == [{"name": "sp-invented", "thread_kind": "own", "cpu_ms": 18.0}], "the thread's own count is whole"
    assert work.named, "the work gets a record of its own: this one names it"
    assert [record["frames"][str(number)] for number in stack["frames"]][-1] == f"{ME}:standing"


def test_outside_a_work_there_is_no_work_and_no_owner(rows, monkeypatch):
    with Parked(standing) as parked:
        record = looked(rows, monkeypatch, parked.thread, lambda clocks: setattr(clocks, "ms", 107.0))
    [stack] = record["stacks"]
    assert stack.keys() == {"frames", "weight_ms"} and stack["weight_ms"] == 7.0


def test_a_stage_is_named_and_one_that_was_folded_meanwhile_is_its_work(rows):
    around = request_profile.Counts(work="a" * 32, owner="invented:work")
    stage = request_profile.Counts(work="b" * 32, owner="invented:stage", work_kind="stage", parent=around)
    held = sampler()
    held._lags.append(0.001)
    held._put("pool", stage, ("invented:before",), 5)
    assert stage.named, "so it is not folded any more"
    small = request_profile.Counts(work="c" * 32, owner="invented:small", work_kind="stage", parent=around, folded_into=around)
    held._put("pool", small, ("invented:after",), 4)
    held._write()
    [record] = of(rows, "cpu")
    assert [(stack["work"], stack["owner"]) for stack in record["stacks"]] == [("b" * 32, "invented:stage"), ("a" * 32, "invented:work")]


def test_a_thread_that_waits_is_in_no_stack(rows, monkeypatch):
    with Parked(waiting) as parked:
        record = looked(rows, monkeypatch, parked.thread, lambda clocks: setattr(clocks, "ms", 107.0))
    assert record["stacks"] == [] and record["threads"] == [{"name": "sp-invented", "cpu_ms": 7.0}]


def test_without_clocks_who_moved_pays_and_goes_on_paying_until_another_moves(rows):
    held = sampler(by_clock=False)

    def paid() -> dict[str, float]:
        held._look_by_movement(sys._current_frames(), [one.thread, other.thread], 20.0)
        found = {" ".join(stack): weight for (_, _, stack), weight in held._stacks.items()}
        held._stacks.clear()
        return found

    def first(parked: Parked) -> None:
        standing(parked)

    def second(parked: Parked) -> None:
        standing(parked)

    with Parked(first) as one, Parked(second) as other, Parked(waiting) as idle:
        held._look_by_movement(sys._current_frames(), [one.thread, other.thread], None)
        assert not paid(), "nobody has moved yet"
        held._places[one.thread] = 0, 0
        assert list(paid().values()) == [20.0] == list(paid().values())
        held._places[one.thread] = held._places[other.thread] = 0, 0
        assert list(paid().values()) == [10.0, 10.0]
        held._movers = {idle.thread}
        assert not paid(), "it waits: it was not the one"


def test_the_first_look_gives_nobody_what_was_used_before_it(rows, monkeypatch):
    with Parked(standing) as parked:
        record = looked(rows, monkeypatch, parked.thread, lambda clocks: None)
    assert record["stacks"] == [] and record["threads"] == []


def test_a_record_holds_names_of_the_code_only(rows, monkeypatch, tmp_path):
    space: dict = {"__name__": SECRET}
    exec(compile("def standing(parked):\n    read(parked.read, 1)\n", str(tmp_path / SECRET), "exec"), space)
    space["read"] = os.read
    with Parked(space["standing"], name=SECRET) as parked:
        record = looked(rows, monkeypatch, parked.thread, lambda clocks: setattr(clocks, "ms", 107.0))
    [stack] = record["stacks"]
    assert [record["frames"][str(number)] for number in stack["frames"]][-1] == cpuprofile.UNNAMED
    assert record["threads"][0]["name"] == "other"
    text = json.dumps(record)
    assert SECRET not in text and str(tmp_path) not in text and os.sep + "backend" not in text and ".py" not in text
    assert record.keys() == FIELDS | {"threads"} and record["weight_is_estimate"] is True and record["lag_ms"].keys() == {"p50", "p95", "max"}
    assert None not in record.values()


def test_a_stack_without_its_outer_part_is_left_out(rows):
    def generator():
        yield

    async def coroutine():
        await asyncio.sleep(0)

    async def of_both():
        yield

    @types.coroutine
    def old_coroutine():
        yield

    held = sampler()
    alone: Any = [generator(), coroutine(), of_both(), old_coroutine()]
    frames = [alone[0].gi_frame, alone[1].cr_frame, alone[2].ag_frame, alone[3].gi_frame]
    here, inside = threading.main_thread(), []
    try:
        for frame in frames:
            assert held._stack(here, {here.ident or 0: frame}) is None
    finally:
        alone[1].close()

    def whole():
        inside.append(held._stack(threading.current_thread(), sys._current_frames()))
        yield

    next(whole())
    assert inside[0] and inside[0][-1].endswith("whole"), "a generator with its caller above it is no torn stack"
    with Parked(standing) as parked:
        assert held._stack(parked.thread, sys._current_frames())
        assert held._stack(parked.thread, {parked.thread.ident or 0: sys._getframe()}) is None, "another thread's frame"


def test_a_deep_stack_keeps_its_two_ends(rows, monkeypatch):
    monkeypatch.setattr(cpuprofile, "FRAMES_MAX", 4)

    def deeper(parked: Parked, left: int = 20) -> None:
        standing(parked) if not left else deeper(parked, left - 1)

    with Parked(deeper) as parked:
        names = sampler()._stack(parked.thread, sys._current_frames())
    assert names is not None and len(names) == 4 and names[0].startswith("threading:") and names[-1] == f"{ME}:standing"


def test_a_record_has_a_largest_size_and_says_what_is_missing(rows, monkeypatch):
    monkeypatch.setattr(cpuprofile, "STACKS_MAX", 2)
    held = sampler()
    held._lags.append(0)
    for i in range(5):
        held._put("own", None, (f"invented:f{i}",), 1 + i)
    held._write()
    [record] = of(rows, "cpu")
    assert [stack["weight_ms"] for stack in record["stacks"]] == [5, 4] and record["stacks_cut_count"] == 3
    assert set(record["frames"].values()) == {"invented:f4", "invented:f3"}


@pytest.fixture
def turns(monkeypatch, rows):
    """A sampler on an invented clock: ``turns(used_ms)`` is one turn later, with so much used by the others."""
    held = sampler()
    clock = SimpleNamespace(s=held._at, used=held._others_ms)
    looks: list[float | None] = []
    monkeypatch.setattr(cpuprofile, "time", SimpleNamespace(monotonic=lambda: clock.s, monotonic_ns=time.monotonic_ns))
    monkeypatch.setattr(held, "_cpu_of_others", lambda: clock.used)
    monkeypatch.setattr(held, "_look", looks.append)

    def turn(used_ms: float, after_s: float = 0.05) -> list[float | None]:
        clock.s, clock.used = clock.s + after_s, clock.used + used_ms
        held._turn(0.0)
        found = looks[:]
        looks.clear()
        return found
    return turn


def test_a_server_that_computes_nothing_is_not_looked_at_and_has_no_record(turns, rows):
    assert not any(turns(1.0) for _ in range(1000)) and not rows


def test_a_busy_server_is_looked_at_until_it_has_been_quiet_for_a_while(turns, rows):
    assert turns(10) == [None], "the first look only finds where everybody is"
    assert turns(20) == [20] and turns(500) == [pytest.approx(50)], "one core at most: the rest is native code"
    assert all(turns(0) for _ in range(cpuprofile.QUIET_LOOKS)) and not turns(0) and not turns(0)
    assert turns(10) == [None], "and begins anew"
    assert not rows
    turns(0, cpuprofile.CPU_EVERY_S)
    assert [row["samples_count"] for row in of(rows, "cpu")] == [2 + cpuprofile.QUIET_LOOKS + 1], "the first look of each time is no sample"


def test_silence_before_the_work_is_in_no_record(rows, monkeypatch):
    held = sampler()
    clock = SimpleNamespace(s=held._at, used=held._others_ms)
    monkeypatch.setattr(cpuprofile, "time", SimpleNamespace(monotonic=lambda: clock.s, monotonic_ns=time.monotonic_ns))
    monkeypatch.setattr(held, "_cpu_of_others", lambda: clock.used)
    monkeypatch.setattr(held, "_look", lambda used_ms: None if used_ms is None else held._put("own", None, ("invented:f",), used_ms))

    def turn(used_ms: float, after_s: float) -> None:
        clock.s, clock.used = clock.s + after_s, clock.used + used_ms
        held._turn(0.001)

    turn(0, cpuprofile.CPU_EVERY_S - 0.02)
    turn(20, 0.05)          # the work begins as the time of a record is over
    held._write()
    assert not rows, "one look has only found where everybody is"
    turn(0, 5)
    for _ in range(cpuprofile.QUIET_LOOKS):
        turn(0, 0.02)
    turn(20, 0.05)
    for _ in range(499):
        turn(20, 0.02)
    assert not rows
    turn(20, 0.03)
    [record] = of(rows, "cpu")
    assert record["stacks"] and record["samples_count"] == 500 and record["span_s"] == pytest.approx(499 * 0.02 + 0.03, abs=0.001)


def held_by_a_thread(kind: str):
    return request_profile._Thread() if kind == "pool" else request_profile._LoopThread()


@pytest.mark.parametrize("kind", ["pool", "loop"])
def test_the_work_of_a_thread_and_its_beginning_are_read_as_one(rows, kind):
    ready, end, made = threading.Event(), threading.Event(), []
    began: dict[int, float] = {}
    works: list[request_profile.Counts] = []        # held, so that no two have one id

    def switches() -> None:
        held: Any = held_by_a_thread(kind)
        made.append(held)
        while not end.is_set():
            work = request_profile.Counts(work="a", used={"cpu_ms": 0.0})
            works.append(work)
            # What the one that looks can see is written down before it can.
            held.switch(work)
            began[id(work)] = 1000 * held.since if kind == "loop" else held.last.values["cpu_ms"]
            ready.set()
            held.switch(None)

    before = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    thread = threading.Thread(target=switches)
    thread.start()
    try:
        assert ready.wait(60)
        seen = [made[0].work_since() for _ in range(20_000)]
    finally:
        end.set()
        thread.join()
        sys.setswitchinterval(before)
    pairs = [(work, since) for work, since in seen if work is not None]
    assert all(since == began[id(work)] for work, since in pairs)


def test_a_work_that_ends_while_it_is_looked_at_keeps_its_bound(rows, monkeypatch):
    class Leaves(request_profile._Thread):
        """Another thread takes it out of its work as soon as somebody has read which one it is in."""
        inside: Any = None

        @property
        def work(self):  # pyright: ignore[reportIncompatibleVariableOverride]
            if self.inside is not None and threading.current_thread() is here:
                leaver.start()
                leaver.join(0.2)        # under the lock it cannot
            return self.inside

        @work.setter
        def work(self, to) -> None:
            self.inside = to

    here, work = threading.current_thread(), request_profile.Counts(work="a" * 32, owner="invented:work")
    held = Leaves()
    leaver = threading.Thread(target=lambda: held.switch(None))
    with held.lock:
        held.inside, held.last = work, request_profile._Reading({"cpu_ms": 113.0}, 0, 0)
    monkeypatch.setattr(request_profile, "measured_threads", lambda: [held])
    found = sampler()._works()
    leaver.join()
    assert found[held.tid] == ("own", work, 113.0)


def test_a_record_that_cannot_be_written_is_lost_and_not_tried_at_every_look(turns, rows, monkeypatch, caplog):
    tried = []

    def refuse(_kind, **_fields):
        tried.append(1)
        raise ValueError(SECRET)

    now = ultralog.current_recorder()
    monkeypatch.setattr(now, "emit", refuse)
    turns(10)
    with pytest.raises(ValueError):
        turns(10, cpuprofile.CPU_EVERY_S)
    assert all(turns(10) for _ in range(5)) and len(tried) == 1


def test_a_look_that_fails_is_said_once_and_the_next_one_comes(rows, monkeypatch, caplog):
    tried = []

    def fails(_late):
        tried.append(1)
        raise ValueError("invented")

    held = sampler()
    monkeypatch.setattr(held, "_turn", fails)
    held.start()
    until(lambda: len(tried) > 3)
    held.stop()
    assert len([row for row in caplog.records if row.name == "sp.cpuprofile"]) == 1


def test_a_look_keeps_nobodys_frames(rows):
    class Held:
        pass

    held, seen = sampler(), []

    def looks() -> None:
        held._look(None)
        held._look(20.0)

    def job() -> None:
        inside = Held()
        seen.append(weakref.ref(inside))
        looking = threading.Thread(target=looks)
        looking.start()
        looking.join()

    gc.collect()
    gc.disable()
    try:
        job()
        assert seen[0]() is None
    finally:
        gc.enable()


@pytest.fixture
def client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from backend.server import create_app

    monkeypatch.setenv("SP_LOG_DIR", str(tmp_path / "logs"))
    with TestClient(create_app(data_root=tmp_path / "data", watch=False, run_monitor=False)) as opened:
        yield opened


def threads() -> list[str]:
    return [thread.name for thread in threading.enumerate() if thread.name == "sp-cpuprofile"]


def switch(client, on: bool) -> None:
    assert client.post("/api/settings", json={"values": {ultralog.KEY: on}}).is_success


def test_nothing_runs_while_the_log_is_off_and_the_switch_begins_and_ends_it(client, tmp_path, monkeypatch):
    made = []
    monkeypatch.setattr(cpuprofile, "start", lambda _recorder, begin=cpuprofile.start: made.append(1) or begin(_recorder))
    plain = builtins.open
    assert client.get("/api/tasks").is_success
    assert not made and not threads() and builtins.open is plain is rereads._built_in_open
    switch(client, True)
    assert made == [1] and threads() == ["sp-cpuprofile"] and builtins.open is rereads._counted_open
    switch(client, False)
    assert not threads() and builtins.open is plain and cpuprofile._sampler is None and rereads._opens is None


def test_the_stop_of_the_server_ends_the_thread_and_keeps_its_last_records(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from backend.server import create_app

    monkeypatch.setenv("SP_LOG_DIR", str(tmp_path / "logs"))
    again = tmp_path / "invented.md"
    again.write_text("invented", encoding="utf-8")
    with TestClient(create_app(data_root=tmp_path / "data", watch=False, run_monitor=False)) as opened:
        switch(opened, True)
        for _ in range(3):
            again.read_text(encoding="utf-8")
        spend(400)
    assert not threads() and not ultralog.enabled()
    kept = list(ultralog.read(tmp_path / "logs" / "ultralog"))
    assert of(kept, "cpu") and [row for record in of(kept, "reread") for row in record["rows"] if row["file"] == "other*.md"]
    assert str(tmp_path) not in json.dumps([row for row in kept if row["kind"] in ("cpu", "reread")])


def test_a_thread_that_does_not_end_does_not_hold_the_stop(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("SP_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(cpuprofile, "STOP_WAIT_S", 0.05)
    stuck, go_on = threading.Event(), threading.Event()

    def hangs(*_args) -> None:
        stuck.set()
        go_on.wait()

    monkeypatch.setattr(cpuprofile.Sampler, "_turn", hangs)
    ultralog.configure(True)
    held = cpuprofile._sampler
    assert held is not None and stuck.wait(60)
    ultralog.configure(False)
    try:
        assert held._thread.is_alive() and held._thread.daemon and not ultralog.enabled()
        assert "did not end in time" in caplog.text
    finally:
        go_on.set()
        held._thread.join()


@pytest.mark.parametrize("given, waits", [(5.0, cpuprofile.STOP_WAIT_S), (0.2, 0.2)])
def test_the_stop_waits_no_longer_than_it_was_told(rows, given, waits):
    held, waited = sampler(), []
    held._thread = SimpleNamespace(ident=1, join=lambda timeout: waited.append(timeout), is_alive=lambda: False)  # pyright: ignore[reportAttributeAccessIssue]
    cpuprofile._sampler = held
    cpuprofile.stop(given)
    assert waited == [waits] and cpuprofile._sampler is None


@pytest.mark.parametrize("breaks", ["the start", "the stop"])
def test_the_log_goes_on_without_the_profile_and_stops_without_it(tmp_path, monkeypatch, caplog, breaks):
    monkeypatch.setenv("SP_LOG_DIR", str(tmp_path / "logs"))

    def fails(self, *_args) -> None:
        raise RuntimeError("invented")

    stop = cpuprofile.Sampler.stop
    monkeypatch.setattr(cpuprofile.Sampler, "start" if breaks == "the start" else "stop", fails)
    ultralog.configure(True)
    held = cpuprofile._sampler
    ultralog.emit("invented", n=1)
    assert ultralog.enabled()
    ultralog.configure(False)
    assert not ultralog.enabled() and builtins.open is rereads._built_in_open
    assert of(list(ultralog.read(tmp_path / "logs" / "ultralog")), "invented")
    assert [row for row in caplog.records if row.name == "sp.cpuprofile"]
    if held is not None:
        stop(held)


def test_the_index_and_the_marts_read_both_records(rows, monkeypatch, tmp_path):
    work = request_profile.Counts(work="a" * 32, owner="invented:work")

    def went_in(clocks: Clocks) -> None:
        clocks.ms, clocks.work = 118.0, work

    with Parked(standing) as parked:
        looked(rows, monkeypatch, parked.thread, went_in)
    file = tmp_path / "chat.md"
    file.write_text("invented", encoding="utf-8")
    opens = rereads.Opens(SimpleNamespace(emit=ultralog.emit, _worker=SimpleNamespace(ident=None)))  # pyright: ignore[reportArgumentType]
    token = request_profile.counts.set(work)
    for _ in range(3):
        with file.open(encoding="utf-8") as stream:
            opens.note(file, stream)
    request_profile.counts.reset(token)
    opens.write()
    with index(tmp_path / "log", [{**row, "ts": START + 1} for row in rows]) as db:
        [stack] = ask(db, "stacks")
        [again] = ask(db, "rereads")
        [seen] = db.execute("SELECT work_id, thread_kind, weight_ms FROM now_cpu_stacks").fetchall()
        [window] = db.execute("SELECT samples_count, mode, lag_max_ms FROM now_cpu_windows").fetchall()
        [thread] = db.execute("SELECT record_kind, name, cpu_ms FROM now_thread_cpu").fetchall()
    assert (stack["owner_key"], stack["innermost"]) == ("invented:work", f"{ME}:standing") and stack["stack"].startswith("threading:")
    assert seen == (int("a" * 16, 16), "own", 18.0) and window == (1, "cpu", 1.0) and thread == ("cpu", "sp-invented", 18.0)
    assert (again["owner_key"], again["file"], again["opens"], again["unchanged_opens"]) == ("invented:work", "chat.md", 3, 2)
