"""The CPU of an event loop's thread, given to works by the steps of their tasks."""
from __future__ import annotations

import asyncio
import contextvars
import gc
import inspect
import subprocess
import sys
import threading
import time
from collections import Counter
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from backend import request_profile, ultralog

ME = __name__
CPU = request_profile._thread_cpu_resolution_ms() < 1       # Windows counts a thread's CPU in ticks of 15.6 ms
#: What a step costs beside the code of its coroutine: the loop's own work inside it (``sleep`` makes a
#: timer or a handle) and the reading of the clock. Far above the measured 1-20 us, far below a mix-up.
STEP_SLACK_MS = 0.1


def loop_factories():
    """The loops the server runs on. uvloop is not there on Windows."""
    try:
        import uvloop
    except ImportError:
        return [asyncio.new_event_loop]
    return [asyncio.new_event_loop, uvloop.new_event_loop]


@pytest.fixture(params=loop_factories(), ids=lambda factory: factory.__module__.partition(".")[0])
def run(request):
    """Run a coroutine function on a loop of each kind, its tasks measured if the ultra-log is on."""
    def on_loop(main):
        async def following():
            request_profile.follow_ultra_log(asyncio.get_running_loop())
            return await asyncio.create_task(main())
        with asyncio.Runner(loop_factory=request.param) as runner:
            return runner.run(following())
    return on_loop


@pytest.fixture
def rows(monkeypatch):
    """The records, in memory: no writer's thread, so nothing is written that a test did not ask for."""
    kept: list[dict] = []
    monkeypatch.setattr(ultralog, "_recorder", recorder(kept))
    monkeypatch.setattr(request_profile, "_long", {})
    return kept


def recorder(kept: list[dict]):
    return SimpleNamespace(emit=lambda kind, **fields: kept.append({"kind": kind, **fields}))


def flush() -> None:
    now = ultralog.current_recorder()
    assert now is not None
    request_profile.write_slices(now, True)


def named(rows: list[dict], name: str) -> dict:
    row, = [row for row in rows if row["owner"].rpartition(".")[2].rpartition(":")[2] == name]
    return row


def burn(cpu_ms: float) -> float:
    """Use this much of the thread's CPU, however long the machine takes. Returns what it was."""
    begun = time.thread_time()
    while time.thread_time() < begun + cpu_ms / 1000:
        sum(i * i for i in range(100))
    return 1000 * (time.thread_time() - begun)


def charged(row: dict, burned: float) -> bool:
    """Never less than was burned, and no more than its steps can cost on top."""
    return not CPU or burned <= row["cpu_ms"] + 0.001 <= burned + 1 + STEP_SLACK_MS * row["steps_count"]


async def handler() -> None:
    """The invented route's own function."""


async def request(body, *, status: int = 200) -> None:
    """One request through the real middleware, with ``body`` in the handler's place."""
    async def app(scope, receive, send):
        scope["endpoint"] = handler
        await body()
        await send({"type": "http.response.start", "status": status, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def transport(_message):
        pass

    store = SimpleNamespace(agent_snapshot=lambda: [])
    owner = SimpleNamespace(state=SimpleNamespace(profile_requests=False, store=store))
    await request_profile.RequestProfile(app, owner=owner)({"type": "http", "method": "GET"}, None, transport)


def test_two_tasks_that_take_turns_each_get_their_own_cpu(rows, run):
    spent: Counter[str] = Counter()

    async def heavy():
        for _ in range(200):
            spent["heavy"] += burn(1)
            await asyncio.sleep(0)

    async def light():
        for _ in range(200):
            spent["light"] += burn(0.1)
            await asyncio.sleep(0)

    async def main():
        await asyncio.gather(asyncio.create_task(heavy()), asyncio.create_task(light()))

    run(main)
    flush()
    for name in ("heavy", "light"):
        row = named(rows, name)
        assert (row["kind"], row["work_kind"], row["thread_kind"], row["steps_count"]) == ("work", "task", "loop", 201)
        assert charged(row, spent[name]), (name, spent[name], row)


def test_requests_that_take_turns_each_get_their_own_cpu_and_steps(rows, run):
    spent: Counter[int] = Counter()

    async def main():
        def asks(pieces: int, size: float):
            async def body():
                for _ in range(pieces):
                    spent[pieces] += burn(size)
                    await asyncio.sleep(0)
            return asyncio.create_task(request(body))
        await asyncio.gather(asks(20, 2), asks(10, 0.2))

    run(main)
    asked = {row["steps_count"]: row for row in rows if row["kind"] == "request"}
    assert asked.keys() == {21, 11} and {row["thread_kind"] for row in asked.values()} == {"loop"}
    assert charged(asked[21], spent[20]) and charged(asked[11], spent[10])


def test_small_tasks_are_counted_in_the_work_that_made_them(rows, run):
    spent: Counter[str] = Counter()

    async def inner():
        spent["small"] += burn(0.5)

    async def small():
        await asyncio.create_task(inner())

    async def large():
        spent["large"] += burn(request_profile.FOLD_BELOW_MS + 5)

    async def fails():
        raise RuntimeError("invented")

    async def body():
        await asyncio.gather(*(asyncio.create_task(small()) for _ in range(5)))
        if CPU:
            await asyncio.create_task(large())
        await asyncio.gather(asyncio.create_task(fails()), return_exceptions=True)

    run(lambda: request(body))
    asked, = [row for row in rows if row["kind"] == "request"]
    assert asked["folded_tasks_count"] == 10 and asked["children_open_count"] == 0
    assert charged(asked, spent["small"])
    works = [row for row in rows if row["kind"] == "work"]
    assert {row["owner"].rpartition(".")[2]: row["result"] for row in works} == (
        {"large": "ok", "fails": "error"} if CPU else {"fails": "error"})
    assert all(row["parent_work"] == asked["work"] and not row["after_parent"] for row in works)
    if CPU:
        assert charged(named(rows, "large"), spent["large"])


def test_a_small_task_that_started_a_child_has_the_record_the_child_names(rows, run, monkeypatch):
    monkeypatch.setattr(subprocess, "Popen", ultralog._MeasuredProcess)

    async def small(starts: bool):
        if starts:
            subprocess.run([sys.executable, "-I", "-S", "-c", "pass"], check=True)

    async def outer():
        recorder = ultralog.current_recorder()
        assert recorder is not None
        with request_profile._over_steps(request_profile.Counts.begin("start", "invented:outer", recorder)):
            await asyncio.create_task(small(False))
            await asyncio.create_task(small(True))

    monkeypatch.setattr(request_profile, "FOLD_BELOW_MS", 3_600_000)
    run(outer)
    task, = [row for row in rows if row["kind"] == "work" and row["owner"].endswith("small")]
    assert {row["work"] for row in rows if row["kind"] == "subprocess"} == {task["work"]}


def test_a_task_that_outlives_its_request_is_charged_to_its_own_work(rows, run):
    spent: Counter[str] = Counter()

    async def main():
        over, tasks = asyncio.Event(), []

        async def deeper():
            with request_profile.view_lock(threading.Lock()):
                spent["deeper"] += burn(1)

        async def outlives():
            spent["own"] += burn(3)
            await over.wait()
            spent["own"] += burn(5)
            with request_profile.view_lock(threading.Lock()):
                pass
            await asyncio.create_task(deeper())

        async def body():
            tasks.append(asyncio.create_task(outlives()))
            await asyncio.sleep(0)
            spent["request"] += burn(4)

        await asyncio.create_task(request(body))
        written = dict(rows[-1])
        over.set()
        await asyncio.wait(tasks)
        assert [row for row in rows if row["kind"] == "request"] == [written]

    run(main)
    asked, own = named(rows, "handler"), named(rows, "outlives")
    assert asked["children_open_count"] == 1 and charged(asked, spent["request"])
    assert charged(own, spent["own"] + spent["deeper"]) and own["folded_tasks_count"] == 1
    assert own["parent_work"] == own["cause_work"] == asked["work"] and own["after_parent"]
    assert own["view_hold_ms"] >= (spent["deeper"] if CPU else 0), "a folded task's waits and holds are its parent's too"
    assert len(rows) == 2


def test_the_works_never_have_more_than_the_thread_used(rows, run):
    async def child():
        burn(0.3)
        await asyncio.sleep(0)
        with request_profile.current_work(request_profile.Counts.begin("start", "invented:sync", ultralog.current_recorder())):
            burn(0.2)

    async def body():
        burn(0.2)
        async with asyncio.TaskGroup() as group:
            for _ in range(4):
                group.create_task(child())

    async def main():
        begun = time.thread_time()
        await asyncio.gather(*(asyncio.create_task(request(body)) for _ in range(20)))
        return 1000 * (time.thread_time() - begun)

    before = time.thread_time()
    burned = run(main)
    used = 1000 * (time.thread_time() - before)
    flush()
    if CPU:
        total = sum(row["cpu_ms"] for row in rows)
        assert 20 * (0.2 + 4 * 0.5) <= total <= used and total <= burned + 5
    assert len([row for row in rows if row["owner"] == "invented:sync"]) == 80


def test_a_work_on_the_loop_s_thread_that_never_waits_is_counted(rows, run):
    spent = {}

    @request_profile.start_job
    def recovers():
        spent["job"] = burn(3)
        turn()

    @ultralog.measured("loop", "invented")
    def turn():
        spent["turn"] = burn(2)

    async def main():
        spent["main"] = burn(1)
        recovers()
        spent["main"] += burn(2)

    run(main)
    flush()
    for name, owner in (("job", "recovers"), ("turn", "turn"), ("main", "main")):
        row = named(rows, owner)
        assert row["thread_kind"] == "loop" and charged(row, spent[name]), (name, row)
    assert named(rows, "recovers")["steps_count"] == 0, "it is a part of a step of the task that called it"


def test_the_factory_is_there_only_while_the_ultra_log_is_on(run, monkeypatch):
    seen, kept = [], []
    monkeypatch.setattr(request_profile, "_long", {})

    def another(loop, coro, **options):
        seen.append("another")
        return asyncio.Task(coro, loop=loop, **options)

    async def nothing():
        pass

    async def switched(to, loop):
        monkeypatch.setattr(ultralog, "_recorder", to)
        await asyncio.to_thread(request_profile.ultra_log_switched)
        await asyncio.sleep(0)
        return loop.get_task_factory()

    async def main():
        loop = asyncio.get_running_loop()
        assert loop.get_task_factory() is None, "off: the loop is as it was"
        first = await switched(recorder(kept), loop)
        assert isinstance(first, request_profile._TaskFactory) and first.before is None
        assert await switched(ultralog._recorder, loop) is first, "on twice is on once"
        assert await switched(None, loop) is None
        second = await switched(recorder(kept), loop)
        assert second is not first and second.before is None
        # Switched off with nobody told: the next task finds out.
        monkeypatch.setattr(ultralog, "_recorder", None)
        await loop.create_task(nothing())
        assert loop.get_task_factory() is None
        # Somebody else's factory is used while ours is there, and is put back.
        loop.set_task_factory(another)
        ours = await switched(recorder(kept), loop)
        seen.clear()
        await loop.create_task(nothing())
        assert ours.before is another and seen == ["another"]
        assert await switched(None, loop) is another
        # One set above ours stays, and nothing is measured twice or left on.
        loop.set_task_factory(None)
        log = recorder(kept)
        ours = await switched(log, loop)
        loop.set_task_factory(above := lambda loop, coro, **options: ours(loop, coro, **options))
        assert await switched(None, loop) is above
        task = loop.create_task(nothing())
        assert inspect.iscoroutine(task.get_coro())
        await task
        again = await switched(log, loop)
        task = loop.create_task(nothing())
        assert again.before is above and inspect.iscoroutine(task.get_coro().coro), "wrapped once"
        await task
        await switched(None, loop)

    run(main)


def test_a_server_s_loop_that_never_ends_goes_on_under_the_next_log(run, monkeypatch):
    kept: list[list[dict]] = [[], []]
    monkeypatch.setattr(request_profile, "_long", {})

    async def main():
        loop, turns = asyncio.get_running_loop(), asyncio.Queue()

        async def endless():
            while True:
                (await turns.get()).set_result(burn(1))

        async def turn():
            done = loop.create_future()
            turns.put_nowait(done)
            return await done

        def switch(to):
            monkeypatch.setattr(ultralog, "_recorder", to)
            request_profile.follow_ultra_log(loop)

        switch(recorder(kept[0]))
        task = loop.create_task(endless())
        await turn()
        await turn()
        flush()
        switch(None)
        await turn()
        switch(recorder(kept[1]))
        await turn()
        monkeypatch.setattr(request_profile, "SLICE_EVERY_S", 0)
        for _ in range(3):
            request_profile.write_slices(ultralog._recorder, False)
        task.cancel()
        await asyncio.wait([task])
        switch(None)

    run(main)
    first, second = named(kept[0], "endless"), named(kept[1], "endless")
    assert first["steps_count"] == 2 and second["steps_count"] == 1, "nothing is written of a turn nobody took"
    assert first["partial"] and "parent_work" not in first


def test_nothing_of_it_runs_while_the_ultra_log_is_off(run, monkeypatch):
    calls: Counter[str] = Counter()
    for name in ("_Stepped", "_TaskFactory", "_loop_thread", "_LoopThread", "Counts"):
        monkeypatch.setattr(request_profile, name, lambda *_args, _name=name, **_options: calls.update([_name]))

    async def main():
        async def child():
            return asyncio.current_task()

        async def body():
            task = asyncio.create_task(child())
            assert await task is task and inspect.iscoroutine(task.get_coro())

        await body()
        assert asyncio.get_running_loop().get_task_factory() is None

    assert not ultralog.enabled()
    run(main)
    assert not calls


def test_a_measured_task_is_what_its_reader_expects(rows, run):
    """Everything the loops, asyncio, anyio and the server read of a task or its coroutine."""
    held = contextvars.ContextVar("held", default="outside")

    async def main():
        async def sleeps(event):
            held.set("inside")
            try:
                await event.wait()
            finally:
                order.append(held.get())

        order: list[str] = []
        event = asyncio.Event()
        coro = sleeps(event)
        task = asyncio.create_task(coro, name="invented")
        assert type(task) is asyncio.Task and task in asyncio.all_tasks()
        stepped = task.get_coro()
        assert inspect.getcoroutinestate(stepped) == inspect.CORO_CREATED
        await asyncio.sleep(0)
        assert inspect.getcoroutinestate(stepped) == inspect.CORO_SUSPENDED
        assert asyncio.iscoroutine(stepped) and inspect.isawaitable(stepped)
        for name in ("cr_frame", "cr_code", "cr_await", "cr_running", "__name__", "__qualname__"):
            assert getattr(stepped, name) is getattr(coro, name) or getattr(stepped, name) == getattr(coro, name)
        assert [frame.f_code.co_name for frame in task.get_stack()] == ["sleeps"]
        assert "sleeps" in repr(task) and task.get_name() == "invented"
        assert held.get() == "outside"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert task.cancelled() and order == ["inside"]

        async def fails():
            await asyncio.sleep(0)
            raise KeyError("invented")

        with pytest.raises(KeyError, match="invented") as caught:
            await asyncio.create_task(fails())
        assert caught.traceback[-1].name == "fails"

        async def answers():
            assert asyncio.current_task() is mine
            async with asyncio.timeout(30):
                return await asyncio.to_thread(lambda: 7)

        mine = asyncio.create_task(answers())
        assert await mine == 7

        async def stops_itself():
            asyncio.current_task().cancel()
            await asyncio.sleep(0)

        with pytest.raises(asyncio.CancelledError):
            await asyncio.create_task(stops_itself())

    run(main)


def test_anyio_can_cancel_measured_tasks(rows, run):
    anyio = pytest.importorskip("anyio")

    async def main():
        async with anyio.create_task_group() as group:
            group.start_soon(anyio.sleep_forever)
            await asyncio.sleep(0)
            group.cancel_scope.cancel()
        return "left"

    assert run(main) == "left"


def test_a_task_thrown_away_without_an_end_is_closed(rows, run):
    async def main():
        async def body():
            async def waits():
                await asyncio.get_running_loop().create_future()

            lost = asyncio.create_task(waits())
            await asyncio.sleep(0)
            lost._log_destroy_pending = False
            del lost

        await asyncio.create_task(request(body))
        gc.collect()
        flush()

    run(main)
    lost = named(rows, "waits")
    assert (lost["result"], lost["partial"]) == ("cancelled", False) and lost["work"] not in request_profile._long


class Interrupting:
    """A work's lock. Whoever takes it next after ``armed`` is set finds that the writer's thread came first."""

    def __init__(self, lock, writer) -> None:
        self.lock, self.writer, self.armed = lock, writer, False

    def __enter__(self):
        if self.armed:
            self.armed = False
            self.writer()
        return self.lock.__enter__()

    def __exit__(self, *exc):
        return self.lock.__exit__(*exc)


def test_a_task_the_writer_has_begun_to_write_is_not_folded_too(rows, run):
    """A small task of a request waited long, and the writer puts a slice of it just as it ends."""
    spent: Counter[str] = Counter()
    held = []

    async def waits():
        spent["waits"] += burn(1)
        await asyncio.sleep(0)
        spent["waits"] += burn(1)
        held[0].lock.armed = True       # the next to take the request's lock is the end of this task

    async def body():
        asked = request_profile.counts.get()
        assert asked is not None
        asked.lock = Interrupting(asked.lock, flush)
        held.append(asked)
        await asyncio.create_task(waits())
        assert not asked.lock.armed and asked.children_open == 0

    run(lambda: request(body))
    asked, = [row for row in rows if row["kind"] == "request"]
    own = [row for row in rows if row["owner"].endswith(".waits")]
    assert [(row["slice"], row["partial"]) for row in own] == [(0, True), (1, False)], "a slice always gets its end"
    assert sum(row["steps_count"] for row in own) == 2 and asked["folded_tasks_count"] == 0
    if CPU:
        assert sum(row["cpu_ms"] for row in own) >= spent["waits"] - 0.001
        assert asked["cpu_ms"] < spent["waits"], "counted once: not in the request as well"


def test_a_task_thrown_away_leaves_a_parent_that_is_still_alive(rows, run):
    """The parent no longer waits for it, and is not folded: a record names it."""
    async def main():
        go_on, seen = asyncio.Event(), []

        async def parent():
            async def lost():
                await asyncio.get_running_loop().create_future()

            work = request_profile._inner.get()
            assert work is not None
            seen.append((work, work.children_open))
            task = asyncio.create_task(lost())
            await asyncio.sleep(0)
            assert work.children_open == 1
            task._log_destroy_pending = False
            del task
            await go_on.wait()

        async def body():
            task = asyncio.create_task(parent())
            for _ in range(3):
                await asyncio.sleep(0)
            gc.collect()
            request_profile.write_slices(ultralog._recorder, False)
            work, before = seen[0]
            assert not work.sealed and work.children_open == before == 0
            go_on.set()
            await task

        await asyncio.create_task(request(body))

    run(main)
    lost, alive = named(rows, "lost"), named(rows, "parent")
    assert (lost["result"], lost["partial"], lost["after_parent"]) == ("cancelled", False, False)
    assert lost["parent_work"] == alive["work"] and alive["children_open_count"] == 0
    assert named(rows, "handler")["folded_tasks_count"] == 0


def test_a_coroutine_that_fails_while_it_is_closed_ends_its_work_once(rows, run):
    async def main():
        async def fails_at_the_end():
            try:
                await asyncio.Event().wait()
            finally:
                raise KeyError("invented")

        async def body():
            task = asyncio.create_task(fails_at_the_end())
            await asyncio.sleep(0)
            stepped = task.get_coro()
            with pytest.raises(KeyError, match="invented"):
                stepped.close()
            assert stepped.own.sealed and stepped.own.work not in request_profile._long
            stepped.close()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        await asyncio.create_task(request(body))

    run(main)
    closed = named(rows, "fails_at_the_end")
    assert (closed["result"], closed["partial"]) == ("error", False)
    assert named(rows, "handler")["children_open_count"] == 0


def test_the_writer_never_sees_a_loop_s_work_get_a_new_key(rows, run, monkeypatch):
    """Its counters change on the loop's thread without a lock, while the writer's thread copies them."""
    every = {"steps_count", "folded_tasks_count"} | ({"cpu_ms"} if CPU else set())
    published = []

    class Watched(dict):
        def __setitem__(self, key, work):
            published.append((work, set(work.used)))        # what the writer would find
            super().__setitem__(key, work)

    monkeypatch.setattr(request_profile, "_long", Watched())

    @request_profile.start_job
    def at_once():
        burn(0.1)

    async def small():
        burn(0.1)

    async def body():
        await asyncio.create_task(small())
        at_once()

    async def main():
        await asyncio.create_task(request(body))

    run(main)
    owners = {work.owner.rpartition(".")[2] for work, _keys in published}
    assert owners >= {"small", "at_once", "main"}, "a child task, a work inside a step, a task of no work"
    for work, keys in published:
        assert keys == every == set(work.used), work.owner


def test_a_detached_task_is_no_part_of_the_work_that_started_it(rows, run):
    async def goes_on():
        await asyncio.sleep(0)
        return "done"

    async def body():
        assert await request_profile.detached_task(goes_on()) == "done"

    async def main():
        await asyncio.create_task(request(body))

    run(main)
    flush()
    asked, alone = named(rows, "handler"), named(rows, "goes_on")
    assert asked["folded_tasks_count"] == 0 and alone["steps_count"] == 2
    assert not {"parent_work", "root_work", "after_parent"} & alone.keys()


def test_a_task_of_an_anyio_group_has_the_name_of_its_own_function(rows, run):
    import anyio

    async def given():
        await asyncio.sleep(0)

    async def body():
        async with anyio.create_task_group() as group:
            group.start_soon(given)
            await asyncio.sleep(0)
            recorder = ultralog.current_recorder()
            assert recorder is not None
            request_profile.write_slices(recorder, True)        # so that a small one has a record
            await asyncio.sleep(0)

    async def main():
        await asyncio.create_task(request(body))
        async with anyio.create_task_group() as group:
            group.start_soon(given)

    run(main)
    flush()
    owners = {row["owner"].rpartition(".")[2] for row in rows if row["kind"] == "work"}
    assert "given" in owners and "_run_coro" not in owners


def test_only_the_frame_of_anyio_s_own_wrapper_is_looked_into():
    class Frame:
        f_globals = {"__name__": "m"}

        @property
        def f_locals(self):
            raise AssertionError("looked into")
    name = request_profile._coroutine_name
    for qualname in ("f", "TaskHandle._run_coro"):
        assert name(SimpleNamespace(cr_frame=Frame(), __qualname__=qualname)) == f"m:{qualname}"
    assert name(MagicMock()).endswith(":MagicMock")
    mock = MagicMock(__qualname__="TaskHandle._run_coro")
    mock.cr_frame.f_globals = {"__name__": "anyio.invented"}
    assert name(mock) == "anyio.invented:TaskHandle._run_coro"

    # One that holds itself has a name too.
    made: dict = {"__name__": "anyio.invented"}
    exec("async def wrapper(self): pass", made)
    made["wrapper"].__qualname__ = "TaskHandle._run_coro"
    handle = SimpleNamespace()
    handle._coro = made["wrapper"](handle)
    assert name(handle._coro) == "anyio.invented:TaskHandle._run_coro"
    handle._coro.close()


def test_whoever_switches_the_ultra_log_need_not_tell_the_loops(tmp_path, monkeypatch, run):
    monkeypatch.setenv("SP_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(request_profile, "_long", {})

    async def main():
        loop, seen = asyncio.get_running_loop(), []
        for switch in (lambda: ultralog.configure(True), lambda: ultralog.configure(True), lambda: ultralog.configure(False),
                       lambda: ultralog.configure(True), ultralog.shutdown):
            await asyncio.to_thread(switch)
            await asyncio.sleep(0)
            seen.append(isinstance(loop.get_task_factory(), request_profile._TaskFactory))
        return seen

    try:
        assert run(main) == [True, True, False, True, False]
    finally:
        ultralog.shutdown()


@pytest.mark.parametrize("fine", [True, False])
def test_a_loop_s_thread_does_not_remember_the_clock_of_the_loop_before(rows, run, monkeypatch, fine):
    """Another test of this process had a clock of its own, and the thread is the same."""
    monkeypatch.setattr(request_profile, "_threads", threading.local())

    async def main():
        await asyncio.create_task(request(nothing))

    async def nothing():
        pass

    for resolution_ms in (20.0, 1e-6) if fine else (1e-6, 20.0):
        monkeypatch.setattr(request_profile, "_thread_cpu_resolution_ms", lambda now=resolution_ms: now)
        rows.clear()
        run(main)
    assert ("cpu_ms" in named(rows, "handler")) is fine


def test_the_real_server_counts_its_requests_and_its_own_loops(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from backend.server import create_app

    monkeypatch.setenv("SP_LOG_DIR", str(tmp_path / "logs"))
    app = create_app(data_root=tmp_path / "data", watch=False, run_monitor=False)
    seen: dict[str, object] = {}

    @app.get("/test/loop")
    async def on_the_loop():
        seen["factory"] = asyncio.get_running_loop().get_task_factory()
        await asyncio.to_thread(int)        # so that the handler's task has a record of its own
        store = app.state.store
        return [burn(5), len(store.query("SELECT 1 AS one UNION ALL SELECT 2"))]

    app.router.routes.insert(0, app.router.routes.pop())        # before the page fallback
    with TestClient(app) as client:
        client.get("/test/loop").raise_for_status()
        assert seen["factory"] is None
        client.post("/api/settings", json={"values": {ultralog.KEY: True}}).raise_for_status()
        burned, count = client.get("/test/loop").json()
        assert isinstance(seen["factory"], request_profile._TaskFactory) and count == 2
        client.post("/api/settings", json={"values": {ultralog.KEY: False}}).raise_for_status()
        client.get("/test/loop").raise_for_status()
        assert seen["factory"] is None
    found = list(ultralog.read(tmp_path / "logs" / "ultralog"))
    asked, = [row for row in found if row["kind"] == "request" and row["route"] == "/test/loop"]
    assert asked["thread_kind"] == "loop" and asked["steps_count"] >= 1
    assert asked["sql_rows"] == 2, "what a child task reads is still the request's"
    if CPU:
        assert sum(row["cpu_ms"] for row in found if asked["work"] in (row.get("work"), row.get("root_work"))) >= burned
