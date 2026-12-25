"""Locks that know their holder: who waited, how long, and for which work."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import time
from contextvars import copy_context
from types import SimpleNamespace

import pytest

from backend import analytics, disk_catalogue, file_safety, hookshared, request_profile, server, ultraindex, ultralog, worklocks
from backend.db import ViewStore, _ReadRequest
from backend.worklocks import WorkCondition, WorkLock, WorkRLock
from tests.test_task_steps import request
from tests.test_ultraindex import rows as indexed, write
from tests.test_work_records import Clock

EPOCH = 1_900_000_000.0


@pytest.fixture
def clock(monkeypatch):
    held = Clock()
    fake = SimpleNamespace(
        perf_counter=lambda: held.now, monotonic=lambda: held.now, time=lambda: EPOCH + held.now,
        thread_time=lambda: 0.0, get_clock_info=lambda _name: SimpleNamespace(implementation="", resolution=1e-9))
    for module in (request_profile, worklocks, file_safety, server):
        monkeypatch.setattr(module, "time", fake)
    # What a thread learnt from this clock goes with it: the next test in this process has the real one.
    monkeypatch.setattr(request_profile, "_threads", threading.local())
    return held


@pytest.fixture
def rows(monkeypatch):
    """The records, in memory, with the moment of each as the ultra-log stamps it."""
    kept: list[dict] = []
    recorder = SimpleNamespace(emit=lambda kind, **fields: kept.append({**fields, "kind": kind, "ts": request_profile.time.time()}))
    monkeypatch.setattr(ultralog, "_recorder", recorder)
    monkeypatch.setattr(request_profile, "_long", {})
    return kept


def until(true) -> None:
    for _ in range(2000):
        if true():
            return
        time.sleep(0.005)
    raise AssertionError("it did not come to that")


class Job:
    """A work in a thread of its own, that goes on when the test says so."""

    def __init__(self, name: str, body) -> None:
        self.go, self.there = threading.Event(), threading.Event()
        self.error: BaseException | None = None

        def work():
            body(self)
        work.__module__, work.__qualname__ = "invented", name

        def run():
            try:
                request_profile.start_job(work)()
            except BaseException as exc:
                self.error = exc
        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()

    def pause(self) -> None:
        self.there.set()
        assert self.go.wait(10)

    def end(self) -> None:
        self.go.set()
        self.thread.join(10)
        assert not self.thread.is_alive()
        if self.error is not None:
            raise self.error


def holding(name: str, lock) -> Job:
    def body(job):
        with lock:
            job.pause()
    job = Job(name, body)
    assert job.there.wait(10)
    return job


def waiting(name: str, lock, then=lambda: None) -> Job:
    """A work that is waiting for the lock when this returns."""
    before = len(lock._waiting)

    def body(_job):
        with lock:
            then()
    job = Job(name, body)
    until(lambda: len(lock._waiting) > before)
    return job


def of(rows: list[dict], owner: str) -> dict:
    row, = [row for row in rows if row["owner"].rpartition(":")[2].rpartition(".")[2] == owner]
    return row


def edge(kind: str, resource: str, holder: dict | None, started: float, wait: float) -> dict:
    held = {} if holder is None else {"holder_work": holder["work"], "holder_owner": holder["owner"]}
    return {"wait_kind": kind, "resource": resource, **held, "started_ms": started, "wait_ms": wait}


@pytest.mark.parametrize("make", [WorkLock, WorkRLock])
def test_a_wait_is_counted_and_names_the_holder(rows, clock, make):
    lock = make("view")
    holder = holding("holder", lock)
    waiter = waiting("waiter", lock)
    clock.pass_ms(40)
    holder.end()
    waiter.end()
    waited, held = of(rows, "waiter"), of(rows, "holder")
    assert waited["lock_wait_ms"] == waited["ms"] == waited["view_wait_ms"] == 40
    assert waited["waits"] == [edge("lock", "view", held, 0, 40)] and waited["waits_cut_count"] == 0
    assert held["waits"] == [] and held["lock_wait_ms"] == held["notify_wait_ms"] == held["file_wait_ms"] == 0
    assert held["owner"] == "invented:holder"


def test_a_wait_behind_several_holders_is_divided_among_them(rows, clock):
    lock = WorkLock("build")
    first = holding("first", lock)
    ends = []

    def hold():
        ends.append(threading.current_thread())
        until(lambda: len(ends) == 2 or len(lock._waiting) == 1 and moved.is_set())

    moved = threading.Event()
    both = [waiting(name, lock, hold) for name in ("one", "other")]
    clock.pass_ms(20)
    first.end()
    until(lambda: len(ends) == 1 and len(lock._waiting) == 1)
    clock.pass_ms(10)
    moved.set()
    for job in both:
        job.end()
    sooner, later = sorted((of(rows, name) for name in ("one", "other")), key=lambda row: row["lock_wait_ms"])
    assert sooner["waits"] == [edge("lock", "build", of(rows, "first"), 0, 20)]
    assert later["waits"] == [edge("lock", "build", of(rows, "first"), 0, 20), edge("lock", "build", sooner, 20, 10)]
    assert later["lock_wait_ms"] == 30 and "view_wait_ms" in later and later["view_wait_ms"] == 0


def test_a_chain_of_waits_leads_to_its_end_in_the_index(rows, clock, tmp_path):
    """A waits for B, which waits for C: from A the index comes to C."""
    near, far = WorkLock("read"), WorkLock("source_files")
    c = holding("c", far)
    clock.pass_ms(5)

    def body(_job):
        with near:
            clock.pass_ms(2)
            with far:
                pass
    b = Job("b", body)
    until(lambda: far._waiting)
    clock.pass_ms(5)
    a = waiting("a", near)
    clock.pass_ms(100)
    c.end()
    b.end()
    a.end()
    assert of(rows, "b")["waits"] == [edge("lock", "source_files", of(rows, "c"), 2, 105)]
    assert of(rows, "a")["waits"] == [edge("lock", "read", of(rows, "b"), 0, 100)]

    logs, index = tmp_path / "logs", tmp_path / "out" / "index.duckdb"
    write(logs, 1, 11, [{"kind": "resources", "ts": EPOCH, "source": "monitor"}, *rows])
    ultraindex.rebuild(logs, index)
    found = indexed(index, """
        WITH RECURSIVE walk AS (
          SELECT e.*, 1 AS step FROM wait_edges e JOIN work_events w USING (work_id) WHERE w.owner_key='invented:a'
          UNION ALL SELECT e.*, step+1 FROM walk JOIN wait_edges e ON e.work_id=walk.holder_work_id
            AND e.wait_started_us<walk.wait_started_us+CAST(walk.wait_ms*1000 AS BIGINT)
            AND e.wait_started_us+CAST(e.wait_ms*1000 AS BIGINT)>walk.wait_started_us)
        SELECT step, holder_owner, wait_ms, wait_started_us FROM walk ORDER BY step""")
    began = round((EPOCH + 1000) * 1e6)
    assert [row[:3] for row in found] == [(1, "invented:b", 100), (2, "invented:c", 105)]
    assert [abs(row[3] - at) <= 2 for row, at in zip(found, (began + 12_000, began + 7_000), strict=True)] == [True, True]


def test_a_wait_for_a_condition_names_who_notified_and_then_who_held_the_lock(rows, clock):
    condition = WorkCondition("build")
    told, over = threading.Event(), threading.Event()

    def waits(_job):
        with condition:
            condition.wait()

    def notifies(_job):
        with condition:
            condition.notify_all()
            told.set()
            assert over.wait(10)
    waiter = Job("waiter", waits)
    until(lambda: condition._waiters)
    clock.pass_ms(80)
    builder = Job("builder", notifies)
    assert told.wait(10)
    until(lambda: condition._own._waiting)      # awake, and the lock is not free yet
    clock.pass_ms(20)
    over.set()
    builder.end()
    waiter.end()
    row, by = of(rows, "waiter"), of(rows, "builder")
    assert row["waits"] == [edge("notify", "build", by, 0, 80), edge("lock", "build", by, 80, 20)]
    assert (row["notify_wait_ms"], row["lock_wait_ms"], row["ms"]) == (80, 20, 100)
    assert not condition._told


def test_a_condition_nobody_notified_in_time_has_a_wait_without_a_name(rows, clock):
    condition = WorkCondition("build")
    condition_lock = condition._own
    time_is_up = threading.Event()

    class UntilTold(float):
        """Seconds that are over when the test says so: Condition.wait() asks if any are left, and then does not wait."""
        def __gt__(self, _none):
            assert time_is_up.wait(10)
            return False

    def waits(job):
        with condition, condition:      # twice: a wait lets go of both
            assert condition.wait(UntilTold(1)) is False
            assert condition_lock._depth == 2 and condition_lock._holder is not None

    def late(job):
        with condition:
            job.pause()
            clock.pass_ms(5)
            condition.notify()          # its time is up already, and it waits for the lock
    waiter = Job("waiter", waits)
    until(lambda: condition._waiters)
    other = Job("late", late)
    assert other.there.wait(10)
    time_is_up.set()
    until(lambda: condition_lock._waiting)
    other.end()
    waiter.end()
    row = of(rows, "waiter")
    assert row["lock_wait_ms"] == 5
    by_kind = {wait["wait_kind"]: wait for wait in row["waits"]}
    assert by_kind == {"lock": edge("lock", "build", of(rows, "late"), 0, 5), "notify": edge("notify", "build", None, 0, 0)}
    assert not condition._told


def small_root(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    return root


def test_whoever_asks_for_a_rebuild_during_one_waits_for_the_builder(rows, tmp_path, monkeypatch):
    """The real ViewStore: the condition of its builds."""
    store = ViewStore(small_root(tmp_path))
    real, building, go_on = store._build_views, threading.Event(), threading.Event()

    def slow(con):
        building.set()
        assert go_on.wait(10)
        return real(con)

    monkeypatch.setattr(store, "_build_views", slow)
    builder = Job("builder", lambda _job: store.rebuild())
    assert building.wait(10)
    asker = Job("asker", lambda _job: store.rebuild())
    until(lambda: store._build_cv._waiters)
    writer = waiting("writer", store.source_files_lock)
    go_on.set()
    for job in (builder, asker, writer):
        job.end()
    by = of(rows, "builder")["work"]
    asked, wrote = of(rows, "asker"), of(rows, "writer")
    notices = [wait for wait in asked["waits"] if wait["wait_kind"] == "notify"]
    assert notices and {(wait["resource"], wait["holder_work"]) for wait in notices} == {("build", by)}
    assert asked["notify_wait_ms"] == pytest.approx(sum(wait["wait_ms"] for wait in notices), abs=0.01) and asked["notify_wait_ms"] > 0
    assert {(wait["resource"], wait["holder_work"]) for wait in wrote["waits"]} == {("source_files", by)}


def test_a_wait_inside_read_request_and_one_behind_another_lock_are_not_zero(rows, clock, tmp_path):
    """Both used to be recorded as nothing: read_request takes the lock itself, and a work had one depth for all."""
    store = ViewStore(small_root(tmp_path))
    holders: list[Job] = []

    def shares():
        with store.read_request():
            read = store._read_request()
            assert read is not None
            holders.append(holding("first", read.lock))
            inner = threading.Thread(target=copy_context().run, args=(scope,), daemon=True)
            inner.start()
            until(lambda: read.lock._waiting)
            clock.pass_ms(50)
            holders[-1].end()
            inner.join(10)

    def scope():
        with store.read_request(share_snapshot=True):
            pass

    def nested():
        with request_profile.view_lock(WorkLock("read")), request_profile.view_lock(store._lock):
            clock.pass_ms(4)

    async def reads():
        shares()

    async def nests():
        nested()

    asyncio.run(request(reads))
    first, = [row for row in rows if row["kind"] == "request"]
    assert first["view_wait_ms"] == first["lock_wait_ms"] == 50
    assert first["waits"] == [edge("lock", "read", of(rows, "first"), 0, 50)]

    rows.clear()
    second = holding("second", store._lock)
    asked = threading.Thread(target=lambda: asyncio.run(request(nests)), daemon=True)
    asked.start()
    until(lambda: store._lock._waiting)
    clock.pass_ms(30)
    second.end()
    asked.join(10)
    row, = [row for row in rows if row["kind"] == "request"]
    assert row["view_wait_ms"] == row["lock_wait_ms"] == 30 and row["waits"] == [edge("lock", "view", of(rows, "second"), 0, 30)]
    assert row["view_hold_ms"] == 34, "held once, not once for each lock"


def test_a_request_that_holds_a_lock_is_named_with_the_function_that_answers_it(rows, clock):
    lock = WorkLock("read")
    waiters: list[Job] = []

    async def body():
        with lock:
            waiters.append(waiting("waiter", lock))
            clock.pass_ms(7)

    asyncio.run(request(body))
    waiters[0].end()
    asked, = [row for row in rows if row["kind"] == "request"]
    assert asked["owner"].endswith(":handler")
    assert of(rows, "waiter")["waits"] == [edge("lock", "read", asked, 0, 7)]


def converted(tmp_path) -> dict[str, tuple[object, bool]]:
    """Every lock that was changed, and whether its thread could take it twice before."""
    store = ViewStore(small_root(tmp_path), build=False)
    return {"read": (_ReadRequest(store).lock, False), "source_files": (store.source_files_lock, False),
            "task_sources": (store.task_sources_lock, False), "startup": (server._startup_work, False),
            "analytics": (analytics._lock, False), "view": (store._lock, True), "build": (store._build_cv._own, True)}


@pytest.mark.parametrize("log", [True, False], ids=["log on", "log off"])
def test_what_could_not_be_taken_twice_still_cannot(rows, monkeypatch, tmp_path, log):
    if not log:
        monkeypatch.setattr(ultralog, "_recorder", None)
    for name, (lock, again) in converted(tmp_path).items():
        assert lock.resource == name
        plain = threading.RLock() if again else threading.Lock()

        def tries(lock):
            """What each call answers, refusals included."""
            said = []
            for call in (lambda: lock.release(), lambda: lock.acquire(), lambda: lock.acquire(False), lambda: lock.acquire(True, 0.01),
                         lambda: lock.acquire(timeout=0), lambda: lock.acquire(False, 1), lambda: lock.acquire(True, -5)):
                try:
                    said.append(call())
                except (RuntimeError, ValueError) as exc:
                    said.append(type(exc))
            elsewhere = []
            thread = threading.Thread(target=lambda: elsewhere.append(lock.acquire(False)))
            thread.start()
            thread.join(10)
            taken = 0
            with contextlib.suppress(RuntimeError):
                while taken < 10:
                    lock.release()
                    taken += 1
            thread = threading.Thread(target=lambda: elsewhere.append(lock.acquire(False) and lock.release() is None))
            thread.start()
            thread.join(10)
            return said, elsewhere, taken

        answers = tries(lock)
        assert answers == tries(plain), name
        assert answers[0][2] is again and answers[1] == [False, True] and answers[2] == (4 if again else 1)


@pytest.mark.parametrize("log", [True, False], ids=["log on", "log off"])
def test_a_condition_answers_every_count_as_the_standard_one(rows, monkeypatch, log):
    if not log:
        monkeypatch.setattr(ultralog, "_recorder", None)

    def tries(condition):
        woken = []

        def waits():
            with condition:
                woken.append(condition.wait(10))
        waiter = threading.Thread(target=waits, daemon=True)
        waiter.start()
        until(lambda: condition._waiters)
        said = []
        with condition:
            for count in (-1, 0):
                said.append((condition.notify(count), len(condition._waiters)))
            condition.notify(5)
        waiter.join(10)
        with pytest.raises(RuntimeError):
            condition.notify(-1)        # not ours to call without the lock
        return said, woken

    assert tries(WorkCondition("build")) == tries(threading.Condition()) == ([(None, 1), (None, 1)], [True])


def test_who_comes_while_the_last_wait_is_being_kept_finds_the_new_holder(rows, clock, monkeypatch):
    """The lock is taken by then, and the work that took it has still to write down its own wait."""
    for make in (WorkLock, WorkRLock):
        rows.clear()
        lock, real, inside = make("view"), WorkLock._keep, []

        def keep(self, *args, lock=lock, real=real, inside=inside):
            if not inside:
                inside.append(True)
                second = Job("second", lambda _job: lock.acquire(timeout=0.01))
                second.end()
            real(self, *args)

        first = holding("first", lock)
        monkeypatch.setattr(WorkLock, "_keep", keep)
        taker = waiting("taker", lock)
        clock.pass_ms(5)
        with monkeypatch.context() as moving:       # the second's wait gets a length: each look at the clock is 1 ms
            moving.setattr(worklocks, "time", SimpleNamespace(perf_counter=lambda: clock.pass_ms(1) or clock.now))
            first.end()
            taker.end()
        monkeypatch.setattr(WorkLock, "_keep", real)
        wait, = of(rows, "second")["waits"]
        assert (wait.get("holder_work"), wait.get("holder_owner")) == (of(rows, "taker")["work"], "invented:taker")


@pytest.fixture
def quiet_start(monkeypatch):
    monkeypatch.setattr(server.gitwork, "load_histories_from_disk", lambda _stop: None)
    monkeypatch.setattr(server.gitwork, "end_history_discovery", lambda _stop: None)
    monkeypatch.setattr(server, "_warm_git", lambda _store, _stop: True)


def test_the_start_s_stage_has_its_work_and_its_wait_apart(rows, clock, monkeypatch, quiet_start, caplog):
    monkeypatch.setattr(analytics, "schema", lambda _store: clock.pass_ms(21_500))
    caplog.set_level(logging.INFO, logger="sp.server")
    backfill = holding("backfill", server._startup_work)
    warm = threading.Thread(target=server._warm_startup, args=(None, threading.Event(), threading.Event()), daemon=True)
    warm.start()
    until(lambda: server._startup_work._waiting)
    clock.pass_ms(100_000)
    backfill.end()
    warm.join(10)
    stage, whole = of(rows, "_warm_task_statistics"), of(rows, "_warm_startup")
    assert (stage["ms"], stage["lock_wait_ms"], stage["waits"]) == (21_500, 0, [])
    assert stage["parent_work"] == whole["work"] and stage["work_kind"] == "start"
    assert whole["lock_wait_ms"] == 100_000 and whole["waits"] == [edge("lock", "startup", of(rows, "backfill"), 0, 100_000)]
    said, = [record for record in caplog.records if record.message == "task statistics warm"]
    assert vars(said)["ms"] == whole["lock_wait_ms"] + stage["ms"] == 121_500


def test_the_start_s_backfills_are_a_work_inside_the_one_that_waits(rows, clock, monkeypatch, tmp_path):
    from backend import helperbackfill
    monkeypatch.setattr(helperbackfill, "run_once", lambda *_a, **_k: None)
    monkeypatch.setattr(server, "_backfill_turn_times", lambda _root, _rest: clock.pass_ms(30))
    monkeypatch.setattr(server, "_backfill_usage", lambda _root, _rest: clock.pass_ms(12))
    server._backfill_from_logs(tmp_path)
    stage, whole = of(rows, "_backfill_times_and_usage"), of(rows, "_backfill_from_logs")
    assert stage["ms"] == 42 and stage["parent_work"] == whole["work"] and not server._startup_work.locked()


def test_the_warm_build_is_a_work_others_can_wait_for(rows, monkeypatch):
    monkeypatch.setattr(disk_catalogue, "_warm_delay", lambda: False)
    disk_catalogue.warm_in_background(SimpleNamespace(warm=lambda: None)).join(10)
    row, = rows
    assert (row["kind"], row["work_kind"]) == ("work", "start")


def test_with_the_log_off_nothing_is_asked_or_kept(monkeypatch):
    monkeypatch.setattr(ultralog, "_recorder", None)
    asked = []
    monkeypatch.setattr(request_profile, "innermost", lambda *_a: asked.append("work"))
    monkeypatch.setattr(request_profile, "named", lambda _work: asked.append("name"))
    condition = WorkCondition("build")
    for lock in (WorkLock("view"), WorkRLock("view"), condition):
        with lock:
            pass
        assert lock.acquire() and lock.release() is None
    with condition:
        condition.notify_all()
        assert condition.wait(0) is False
    assert not asked and not condition._told
    assert condition._own._holder is None and not condition._own._past


def test_the_old_profile_counts_the_waits_for_views_without_the_log(monkeypatch, clock):
    """``monitor.request_profile`` without the ultra-log: a request's plain counters."""
    monkeypatch.setattr(ultralog, "_recorder", None)
    lock, asked = WorkRLock("view"), request_profile.Counts()
    lock.acquire()

    def reads():
        request_profile.counts.set(asked)
        with request_profile.view_lock(lock):
            clock.pass_ms(3)
    reader = threading.Thread(target=reads, daemon=True)
    reader.start()
    until(lambda: lock._waiting)
    clock.pass_ms(9)
    lock.release()
    reader.join(10)
    assert (asked.view_wait_ms, asked.view_hold_ms, asked.waits) == (pytest.approx(9), pytest.approx(3), [])


def test_no_record_is_written_by_a_lock(rows, clock):
    """Not when it is taken, not when it is let go: the wait stays in the work until that ends."""
    lock = WorkLock("view")
    seen: list[int] = []
    holder = holding("holder", lock)

    def body(job):
        with lock:
            seen.append(len([row for row in rows if row["owner"].endswith("waiter")]))
        job.pause()
    waiter = Job("waiter", body)
    until(lambda: lock._waiting)
    clock.pass_ms(1)
    holder.end()
    assert waiter.there.wait(10)
    assert seen == [0] and [row["owner"] for row in rows] == ["invented:holder"] and not lock.locked()
    waiter.end()
    assert of(rows, "waiter")["lock_wait_ms"] == 1


def test_a_wait_that_ran_out_names_who_still_holds_it(rows, clock):
    lock, turned_away = WorkLock("task_sources"), []
    holder = holding("holder", lock)
    waiter = Job("waiter", lambda _job: turned_away.append(lock.acquire(timeout=0.2)))
    until(lambda: lock._waiting)
    clock.pass_ms(200)
    waiter.end()
    holder.end()
    assert turned_away == [False] and not lock._waiting
    assert of(rows, "waiter")["waits"] == [edge("lock", "task_sources", of(rows, "holder"), 0, 200)]


def test_a_wait_broken_off_by_an_exception_is_kept(rows, clock):
    lock = WorkLock("view")

    class Broken:
        def acquire(self, blocking, timeout=-1):
            if blocking:
                clock.pass_ms(11)
                raise KeyboardInterrupt
            return False
    lock._inner = Broken()
    with pytest.raises(KeyboardInterrupt):
        Job("waiter", lambda _job: lock.acquire()).end()
    row = of(rows, "waiter")
    assert row["lock_wait_ms"] == 11 and row["waits"] == [edge("lock", "view", None, 0, 11)] and not lock._waiting


def test_the_wait_of_a_request_s_job_is_the_job_s_and_the_old_field_stays_the_request_s(rows, clock):
    lock = WorkLock("view")
    holder = holding("holder", lock)

    def reads():
        with lock:
            pass

    async def main():
        request_profile.install_loop_pool(asyncio.get_running_loop())
        asked = asyncio.create_task(request(lambda: asyncio.to_thread(reads)))
        for _ in range(2000):
            if lock._waiting:
                break
            await asyncio.sleep(0.005)
        clock.pass_ms(12)
        holder.end()
        await asked

    asyncio.run(main())
    asked, = [row for row in rows if row["kind"] == "request"]
    job, = [row for row in rows if row.get("work_kind") == "pool"]
    assert (asked["view_wait_ms"], asked["lock_wait_ms"], asked["waits"]) == (12, 0, [])
    assert job["parent_work"] == asked["work"] and job["lock_wait_ms"] == 12
    assert job["waits"] == [edge("lock", "view", of(rows, "holder"), 0, 12)] and "view_wait_ms" not in job


def test_a_request_cancelled_while_its_job_waits_leaves_the_wait_in_the_job(rows, clock):
    lock = WorkLock("source_files")
    holder = holding("holder", lock)

    def writes():
        with lock:
            pass

    async def main():
        request_profile.install_loop_pool(asyncio.get_running_loop())
        asked = asyncio.create_task(request(lambda: asyncio.to_thread(writes)))
        for _ in range(2000):
            if lock._waiting:
                break
            await asyncio.sleep(0.005)
        asked.cancel()
        await asyncio.gather(asked, return_exceptions=True)
        clock.pass_ms(60)
        holder.end()

    asyncio.run(main())
    until(lambda: any(row["kind"] == "work" and row["work_kind"] == "pool" for row in rows))
    asked, = [row for row in rows if row["kind"] == "request"]
    job, = [row for row in rows if row.get("work_kind") == "pool"]
    assert asked["result"] == "cancelled" and asked["lock_wait_ms"] == 0 and asked["waits"] == []
    assert job["lock_wait_ms"] == 60 and job["root_work"] == asked["work"]
    assert job["waits"] == [edge("lock", "source_files", of(rows, "holder"), 0, 60)]


def test_a_wait_that_ends_after_its_work_goes_to_the_one_that_outlived_it(rows, clock):
    lock = WorkLock("view")
    holder = holding("holder", lock)
    asked: list[threading.Thread] = []

    def leaves(_job):
        thread = threading.Thread(target=copy_context().run, args=(lambda: lock.acquire() and lock.release(),), daemon=True)
        thread.start()
        asked.append(thread)
        until(lambda: lock._waiting)
    Job("sealed", leaves).end()
    clock.pass_ms(25)
    holder.end()
    asked[0].join(10)
    request_profile.write_slices(ultralog._recorder, True)
    sealed, late = [row for row in rows if row["owner"] == "invented:sealed"]
    assert sealed["lock_wait_ms"] == 0 and sealed["waits"] == []
    assert late["after_parent"] and late["parent_work"] == sealed["work"] and late["lock_wait_ms"] == 25
    assert late["waits"][0]["holder_work"] == of(rows, "holder")["work"]


def test_a_small_task_gives_its_waits_to_its_parent_and_one_that_was_waited_for_keeps_its_record(rows, monkeypatch):
    lock = WorkLock("read")
    monkeypatch.setattr(request_profile, "FOLD_BELOW_MS", 10_000)
    jobs: list[Job] = []

    async def waited_for():
        with lock:
            jobs.append(waiting("outside", lock))

    async def waits():
        now = request_profile.time.perf_counter()
        request_profile.waited("lock", "read", now - 0.005, now)

    async def body():
        await asyncio.create_task(waits())
        await asyncio.create_task(waited_for())

    async def main():
        request_profile.follow_ultra_log(asyncio.get_running_loop())
        await asyncio.create_task(request(body))

    asyncio.run(main())
    for job in jobs:
        job.end()
    asked, = [row for row in rows if row["kind"] == "request"]
    assert asked["folded_tasks_count"] == 1 and asked["lock_wait_ms"] == 5 and asked["waits"][0]["wait_ms"] == 5
    held = of(rows, "waited_for")
    assert of(rows, "outside")["waits"][0]["holder_work"] == held["work"], "a name in an edge has a record"


def test_the_longest_waits_are_told_and_all_are_counted(rows, clock):
    def body(_job):
        for ms in [*range(20, 0, -1), 50]:
            began = clock.now
            clock.pass_ms(ms)
            request_profile.waited("lock", "view", began, clock.now)
    Job("many", body).end()
    row = of(rows, "many")
    assert row["lock_wait_ms"] == 260 and row["waits_cut_count"] == 5
    assert [wait["wait_ms"] for wait in row["waits"]] == [*range(20, 5, -1), 50]
    assert [wait["started_ms"] for wait in row["waits"]] == sorted(wait["started_ms"] for wait in row["waits"])


def test_each_slice_has_its_own_waits_placed_where_the_index_looks(rows, clock):
    """An index knows of a slice when it was written and what it covers: ``started_ms`` counts from there."""
    began = clock.now

    def body(job):
        for ms in (10, 20):
            at = clock.now
            clock.pass_ms(ms)
            request_profile.waited("notify", "build", at, clock.now)
            clock.pass_ms(1000 * request_profile.SLICE_EVERY_S)
            request_profile.write_slices(ultralog._recorder, False)
    Job("long", body).end()
    first, second, last = rows
    assert [(row["notify_wait_ms"], len(row["waits"])) for row in rows] == [(10, 1), (20, 1), (0, 0)]
    starts = [row["ts"] - EPOCH - began + (row["waits"][0]["started_ms"] - row["ms"]) / 1000 for row in (first, second)]
    assert starts == pytest.approx([0, 60.01], abs=1e-5)
    assert last["partial"] is False


def test_a_wait_for_a_lock_file_has_an_edge_and_an_ordinary_opening_has_none(rows, clock, monkeypatch, tmp_path):
    took = iter([1, 30, 2000])

    @contextlib.contextmanager
    def lock_file(path, **_options):
        clock.pass_ms(took_now := next(took))
        with open(path, "a", encoding="utf-8") as fh:
            yield fh, took_now < 2000

    monkeypatch.setattr(hookshared, "lock_file", lock_file)

    def body(_job):
        with file_safety.acquire_flock(tmp_path / "tasks.csv.lock"):
            pass
        with file_safety.acquire_flock(tmp_path / "tasks.csv.lock"):
            pass
        with pytest.raises(file_safety.FileSafetyError), file_safety.acquire_flock(tmp_path / "An invented title 7.md.lock"):
            pass
    Job("writer", body).end()
    row = of(rows, "writer")
    assert row["waits"] == [edge("file", "tasks.csv", None, 1, 30), edge("file", "other", None, 31, 2000)]
    assert row["file_wait_ms"] == 2030 and row["file_lock_wait_ms"] == 2031
    assert "title" not in repr(row)


def test_the_label_of_a_lock_file_is_a_name_of_the_server_s_own():
    label = file_safety._lock_label
    chats = {label(f"{prefix}-0a1b2c3d.lock") for prefix in hookshared.AGENT_PREFIXES}
    assert chats == {"chat"}
    for name in ("chat.md", "turns.jsonl", "usage.jsonl", "limits.jsonl", "log.csv", "programs.csv", "sp.sqlite", "meta.json", "settings.json",
                 "task_domain", "delivery", ".message-restore", "tasks.csv", "decisions.csv", "problems.csv", "scans.csv",
                 "files.csv", "standups.csv", "notes.csv", "entrypoints.csv", "artifacts.csv", "task_events.csv", "cores.csv"):
        assert label(name + ".lock") == name
    assert [label(name) for name in ("input-t0a1.lock", "deliver-t0a1.lock", "prog-invented.lock")] == ["input", "deliver", "prog"]
    for name in ("An invented title.md", "invented-title.csv", "tasks.csv.invented title", "my chat.md", "input title.md", "invented"):
        assert label(name + ".lock") == "other", name


def test_a_lock_is_made_with_no_arguments():
    """``threading.RLock`` given an argument is an error from Python 3.15 and a warning, which the tests refuse, from 3.13.
    A plain function kept in the class would be called as a method: with the lock itself."""
    import inspect

    given: list[tuple] = []

    class Seen(WorkRLock):
        __slots__ = ()
        _make = inspect.getattr_static(WorkRLock, "_make")

    for kind in (WorkLock, WorkRLock, Seen):
        made = inspect.getattr_static(kind, "_make")
        assert isinstance(made, staticmethod), f"{kind.__name__}._make would be given the lock"
        real = made.__func__
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(kind, "_make", staticmethod(lambda *args, real=real: given.append(args) or real()))
            with kind("made"):
                pass
    assert given == [(), (), ()]
