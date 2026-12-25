"""The unit of work in the ultra-log: who a record belongs to, and that a closed one stays closed."""
from __future__ import annotations

import asyncio
import gc
import threading
import weakref
from collections import Counter
from contextvars import copy_context
from types import SimpleNamespace
from uuid import uuid4

import pytest

from backend import request_profile, ultralog

ME = __name__
CHARGED = ("sql_rows", "view_wait_ms", "view_hold_ms", "file_lock_wait_ms")


class Clock:
    """Time moves only when a test says so."""
    def __init__(self) -> None:
        self.now = 1000.0

    def pass_ms(self, ms: float) -> None:
        self.now += ms / 1000


@pytest.fixture
def clock(monkeypatch):
    held = Clock()
    monkeypatch.setattr(request_profile, "time", SimpleNamespace(
        perf_counter=lambda: held.now, monotonic=lambda: held.now, time=lambda: held.now,
        thread_time=lambda: 0.0, get_clock_info=lambda _name: SimpleNamespace(implementation="", resolution=1e-9)))
    # What a thread learnt from this clock goes with it: the next test in this process has the real one.
    monkeypatch.setattr(request_profile, "_threads", threading.local())
    return held


@pytest.fixture
def rows(monkeypatch):
    """The records, in memory: no writer's thread, so nothing is written that a test did not ask for."""
    kept: list[dict] = []
    recorder = SimpleNamespace(emit=lambda kind, **fields: kept.append({"kind": kind, **fields}))
    monkeypatch.setattr(ultralog, "_recorder", recorder)
    return kept


def of(rows: list[dict], kind: str) -> list[dict]:
    return [row for row in rows if row["kind"] == kind]


def hold(clock: Clock, ms: float) -> None:
    """Hold the views' lock, as a query does."""
    with request_profile.view_lock(threading.Lock()):
        clock.pass_ms(ms)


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


async def nothing() -> None:
    pass


@ultralog.measured("loop", "inner")
def inner_loop() -> None:
    pass


@ultralog.measured("loop", "outer")
def outer_loop() -> None:
    inner_loop()


def test_every_request_and_loop_record_says_whose_work_it_is(rows):
    async def body():
        outer_loop()

    asyncio.run(request(body))
    outer_loop()
    asked, = of(rows, "request")
    inner, outer, inner_alone, outer_alone = of(rows, "loop")
    assert asked["work"] and (asked["work_kind"], asked["owner"]) == ("request", f"{ME}:handler")
    assert {row["owner"] for row in (inner, inner_alone)} == {f"{ME}:inner_loop"}
    assert {row["owner"] for row in (outer, outer_alone)} == {f"{ME}:outer_loop"}
    assert {row["work_kind"] for row in of(rows, "loop")} == {"loop"}
    assert (outer["parent_work"], outer["root_work"]) == (asked["work"], asked["work"])
    assert (inner["parent_work"], inner["root_work"]) == (outer["work"], asked["work"])
    assert (inner_alone["parent_work"], inner_alone["root_work"]) == (outer_alone["work"], outer_alone["work"])
    assert outer["after_parent"] is inner["after_parent"] is False and "cause_work" not in outer
    for root in (asked, outer_alone):
        assert not {"parent_work", "root_work", "cause_work", "after_parent"} & root.keys()
    assert {row["schema"] for row in rows} == {1}
    for row in rows:
        assert (row["partial"], row["slice"], row["result"], row["children_open_count"]) == (False, 0, "ok", 0)
    assert len({row["work"] for row in rows}) == len(rows) == 5


def test_the_real_server_names_the_route_s_function_and_a_request_s_trace(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from backend.server import create_app

    monkeypatch.setenv("SP_LOG_DIR", str(tmp_path / "logs"))
    app = create_app(data_root=tmp_path / "data", watch=False, run_monitor=False)

    @app.get("/test/failed")
    def failed():
        raise RuntimeError("invented")

    app.router.routes.insert(0, app.router.routes.pop())        # before the page fallback
    with TestClient(app, raise_server_exceptions=False) as client:
        client.post("/api/settings", json={"values": {ultralog.KEY: True}}).raise_for_status()
        client.get("/api/logs/text").raise_for_status()
        assert client.get("/test/failed").status_code == 500
    asked = {row["route"]: row for row in ultralog.read(tmp_path / "logs" / "ultralog") if row["kind"] == "request"}
    text = asked["/api/logs/text"]
    assert text["work"] == text["trace"] and text["owner"].startswith("backend.routers.logs:")
    assert (text["result"], asked["/test/failed"]["result"]) == ("ok", "error")


@pytest.mark.parametrize("end, result", [("return", "ok"), ("raise", "error"), ("cancel", "cancelled")])
def test_a_task_that_outlives_its_request_has_a_record_of_its_own(rows, clock, end, result):
    reported: list[dict] = []

    async def main():
        asyncio.get_running_loop().set_exception_handler(lambda _loop, context: reported.append(context))
        over, tasks = asyncio.Event(), []

        async def outlives():
            hold(clock, 3)
            await over.wait()
            hold(clock, 40)
            hold(clock, 2)
            if end == "raise":
                raise RuntimeError("invented")
            if end == "cancel":
                await asyncio.Event().wait()

        async def body():
            tasks.append(asyncio.create_task(outlives()))
            await asyncio.sleep(0)
            hold(clock, 5)

        await request(body)
        written = dict(of(rows, "request")[0])
        over.set()
        for _ in range(3):
            await asyncio.sleep(0)
        if end == "cancel":
            tasks[0].cancel()
        await asyncio.wait(tasks)
        await asyncio.sleep(0)
        tasks.clear()
        gc.collect()
        assert of(rows, "request") == [written], "the request's record is as it was written"

    asyncio.run(main())
    asked, own = of(rows, "request")[0], of(rows, "work")
    assert asked["view_hold_ms"] == 8       # what the task did before the request ended is the request's, as before
    assert len(own) == 1 and own[0]["view_hold_ms"] == 42 and own[0]["result"] == result
    assert (own[0]["work_kind"], own[0]["partial"], own[0]["after_parent"]) == ("task", False, True)
    assert own[0]["parent_work"] == own[0]["root_work"] == own[0]["cause_work"] == asked["work"] != own[0]["work"]
    assert own[0]["owner"].startswith(f"{ME}:") and own[0]["owner"].endswith(".outlives")
    assert bool(reported) is (end == "raise"), "asyncio still reports a failure nobody looked at"


def test_a_pool_job_that_outlives_its_request_is_closed_when_it_falls_silent(rows, clock):
    started, over = threading.Event(), threading.Event()
    recorder = ultralog.current_recorder()
    assert recorder is not None

    def job():
        lock = threading.Lock()
        with request_profile.view_lock(lock):       # taken while the request is open, let go after it
            started.set()
            assert over.wait(30)
            clock.pass_ms(7)
        for _ in range(3):
            hold(clock, 10)

    async def main():
        running = []

        async def body():
            running.append(asyncio.create_task(asyncio.to_thread(job)))
            assert await asyncio.to_thread(started.wait, 30)
            running[0].cancel()

        await request(body)
        over.set()
        await asyncio.get_running_loop().shutdown_default_executor()

    asyncio.run(main())
    assert of(rows, "request")[0]["view_hold_ms"] == 0 and not of(rows, "work")
    request_profile.write_slices(recorder, False)
    assert not of(rows, "work"), "it may still be at work"
    clock.pass_ms(1000 * request_profile.SLICE_EVERY_S + 1)
    request_profile.write_slices(recorder, False)
    late, = of(rows, "work")
    assert (late["work_kind"], late["view_hold_ms"], late["ms"]) == ("pool", 37, 30)
    assert late["parent_work"] == of(rows, "request")[0]["work"] and late["after_parent"] and not late["partial"]


def test_a_pool_job_with_long_pauses_never_counts_the_silence(rows, clock):
    """Its work is closed in a pause; what the job does next is another work of the same request."""
    recorder = ultralog.current_recorder()
    assert recorder is not None
    asked = closed_request(clock.now)
    every = 1000 * request_profile.SLICE_EVERY_S
    token = request_profile.counts.set(asked)
    try:
        hold(clock, 1)
        for pause in (every - 10, every / 2, every + 1):
            clock.pass_ms(pause)
            request_profile.write_slices(recorder, False)
            hold(clock, 5)
        clock.pass_ms(every + 1)
        request_profile.write_slices(recorder, False)
    finally:
        request_profile.counts.reset(token)
    assert {row["parent_work"] for row in rows} == {"invented"} and not request_profile._long
    works = {row["work"]: [r for r in rows if r["work"] == row["work"]] for row in rows}
    assert [[row["slice"] for row in own] for own in works.values()] == [[0, 1], [0]]
    assert [[row["partial"] for row in own] for own in works.values()] == [[True, False], [False]]
    first, second = works.values()
    assert sum(row["view_hold_ms"] for row in first) == 11 and second[0]["view_hold_ms"] == 5
    assert sum(row["ms"] for row in first) == pytest.approx(1.5 * every + 1) and all(row["ms"] >= 0 for row in rows)


def closed_request(started: float) -> request_profile.Counts:
    asked = request_profile.Counts(work="invented", started=started)
    asked.seal("ok")
    return asked


def in_its_context(work: request_profile.Counts, job):
    """Run ``job`` as a pool thread does that got its context from this work."""
    context = copy_context()
    context.run(request_profile.counts.set, work)
    return context.run(job)


def test_pool_threads_that_outlive_one_request_share_one_work(rows, clock, monkeypatch):
    recorder = ultralog.current_recorder()
    assert recorder is not None
    asked = closed_request(clock.now)
    start, making = threading.Barrier(4), threading.Barrier(4)

    def slow_id():
        try:        # all four meet here only if each of them is making a work
            making.wait(0.5)
        except threading.BrokenBarrierError:
            pass
        return uuid4()

    def charge():
        start.wait(30)
        asked.charge("view_hold_ms", 10)

    monkeypatch.setattr(request_profile, "uuid", SimpleNamespace(uuid4=slow_id))
    threads = [threading.Thread(target=in_its_context, args=(asked, charge)) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    request_profile.write_slices(recorder, True)
    late, = of(rows, "work")
    assert (late["work_kind"], late["view_hold_ms"], late["partial"]) == ("pool", 40, False)
    assert not request_profile._long and not request_profile._long_pool


def test_the_writer_never_meets_a_pool_work_that_is_not_ready(rows, clock, monkeypatch):
    seen = []

    class Watched(dict):
        def __setitem__(self, key, work):
            seen.append((work.work_kind, work.slices.charged_at))       # what the writer would find
            super().__setitem__(key, work)

    monkeypatch.setattr(request_profile, "_long", Watched())
    monkeypatch.setattr(request_profile, "_long_pool", {})
    asked = closed_request(clock.now)
    in_its_context(asked, lambda: asked.charge("sql_rows", 1))
    assert seen == [("pool", clock.now)]


def test_a_work_that_outlived_a_request_does_not_keep_it_in_memory(rows, clock):
    recorder = ultralog.current_recorder()
    assert recorder is not None
    asked = closed_request(clock.now)
    held = in_its_context(asked, lambda: (hold(clock, 5), request_profile.current())[1])
    assert held is not None and held.work_kind == "pool"
    request_profile.write_slices(recorder, True)
    assert held.sealed
    gone = weakref.ref(asked)
    del asked
    gc.collect()
    assert gone() is None
    # The job goes on after its work was closed for its silence: another work, of the same request.
    held.charge("view_hold_ms", 7)
    request_profile.write_slices(recorder, True)
    first, second = of(rows, "work")
    assert first["work"] != second["work"] and second["view_hold_ms"] == 7
    for name in ("parent_work", "root_work", "cause_work", "owner", "after_parent"):
        assert first[name] == second[name]
    assert first["parent_work"] == "invented" and first["after_parent"] is True


def test_a_long_work_is_written_in_slices_that_add_up(rows, clock):
    recorder = ultralog.current_recorder()
    assert recorder is not None
    every = 1000 * request_profile.SLICE_EVERY_S

    @request_profile.start_job
    def long_job():
        hold(clock, 5)
        clock.pass_ms(every - 6)
        request_profile.write_slices(recorder, False)
        assert not rows, "the interval has not passed"
        clock.pass_ms(1)
        request_profile.write_slices(recorder, False)
        hold(clock, every)
        request_profile.write_slices(recorder, False)
        request_profile.write_slices(recorder, False)
        hold(clock, 7)

    long_job()
    request_profile.write_slices(recorder, True)
    assert {row["kind"] for row in rows} == {"work"}
    assert [(row["slice"], row["partial"]) for row in rows] == [(0, True), (1, True), (2, False)]
    assert len({row["work"] for row in rows}) == 1 and {row["work_kind"] for row in rows} == {"start"}
    assert {row["owner"] for row in rows} == {ultralog.function_name(long_job)}
    assert [round(row["view_hold_ms"]) for row in rows] == [5, every, 7]
    assert sum(row["view_hold_ms"] for row in rows) == pytest.approx(every + 12)
    assert sum(row["ms"] for row in rows) == pytest.approx(2 * every + 7)
    assert all(set(CHARGED) <= row.keys() for row in rows)


def test_what_a_running_work_used_is_written_when_the_log_stops(tmp_path):
    begun, finish = threading.Event(), threading.Event()

    @request_profile.start_job
    def job():
        begun.set()
        assert finish.wait(30)

    with ultralog.Recorder(tmp_path) as recorder, ultralog.configured(recorder):
        thread = threading.Thread(target=job)
        thread.start()
        assert begun.wait(30)
    try:
        written = [row for row in ultralog.read(tmp_path) if row["kind"] == "work"]
        assert [(row["slice"], row["partial"], row["work_kind"]) for row in written] == [(0, True, "start")]
    finally:
        finish.set()
        thread.join()


def test_code_without_a_work_leaves_none_behind(rows, clock):
    seen = []

    @ultralog.measured("loop", "invented")
    def turn(fail: bool) -> None:
        seen.append(request_profile.counts.get())
        hold(clock, 1)
        if fail:
            raise RuntimeError("invented")

    hold(clock, 1)      # nobody's: neither recorded nor refused
    assert not rows and request_profile.counts.get() is None
    turn(False)
    assert request_profile.counts.get() is None
    with pytest.raises(RuntimeError, match="invented"):
        turn(True)
    assert request_profile.counts.get() is None
    assert [work.work for work in seen] == [row["work"] for row in rows]
    assert [(row["result"], row["failed"]) for row in rows] == [("ok", False), ("error", True)]

    @request_profile.start_job
    def around() -> None:
        before = request_profile.counts.get()
        turn(False)
        assert request_profile.counts.get() is before is not None

    around()
    assert request_profile.counts.get() is None and not request_profile._long
    turn_row, around_row = rows[-2:]
    assert turn_row["parent_work"] == around_row["work"] and around_row["view_hold_ms"] == 0
    assert turn_row["view_hold_ms"] == 1, "each work holds what it used itself"


def test_nothing_of_it_runs_while_the_ultra_log_is_off(monkeypatch):
    calls: Counter[str] = Counter()

    def counted(owner, name):
        plain = getattr(owner, name)

        def call(*args, **kwargs):
            calls[name] += 1
            return plain(*args, **kwargs)
        monkeypatch.setattr(owner, name, call)

    @request_profile.start_job
    def job() -> None:
        assert request_profile.counts.get() is None

    @ultralog.measured("loop", "invented")
    def turn() -> None:
        assert request_profile.counts.get() is None

    for name in ("Counts", "current_work", "write_slices", "_outlived"):
        counted(request_profile, name)
    counted(ultralog, "write_slices")
    given = []

    async def app(scope, receive, send):
        given.append((scope, receive, send, request_profile.counts.get(), ultralog.trace_id.get()))

    async def send(_message):
        pass

    owner = SimpleNamespace(state=SimpleNamespace(profile_requests=False, store=None))
    before = set(threading.enumerate())
    scope = {"type": "http", "method": "GET"}
    assert not ultralog.enabled()
    asyncio.run(request_profile.RequestProfile(app, owner=owner)(scope, None, send))
    job()
    turn()
    assert given == [(scope, None, send, None, "")], "the app is called as it came, with nothing around it"
    assert not calls and set(threading.enumerate()) <= before and not request_profile._long


def test_a_function_s_name_is_found_under_partials_and_ends_on_anything():
    """A test double answers any name with another double: the search for the function under it must end."""
    from functools import partial, wraps
    from unittest.mock import Mock

    def job() -> None:
        pass

    @wraps(job)
    def wrapped() -> None:
        pass

    own = ultralog.function_name(job)
    assert own.endswith(":test_a_function_s_name_is_found_under_partials_and_ends_on_anything.<locals>.job")
    assert ultralog.function_name(partial(partial(wrapped, 1), 2)) == own
    found: list[str] = []
    thread = threading.Thread(target=lambda: found.append(ultralog.function_name(Mock(__name__="maintain"))), daemon=True)
    thread.start()
    thread.join(5)
    assert found == ["unittest.mock:Mock"], "the name of its type, and at once"
