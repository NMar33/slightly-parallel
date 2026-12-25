"""The stages a long work names: each a work inside it, and a short one counted in it to the last number."""
from __future__ import annotations

import asyncio
import json
import threading
import time
from collections import Counter
from contextvars import copy_context

import pytest

from backend import request_profile, ultraindex, ultralog
from backend.request_profile import FOLD_BELOW_MS, WAITS_MAX, WorkPool, stage, staged, start_job
from backend.worklocks import WorkLock
from tests.test_pool_counters import CPU_SLACK_MS, burn, in_thread, linux, write
from tests.test_work_locks import clock, holding, of, rows, until  # noqa: F401 — the fixtures
from tests.test_work_records import request

ME = __name__
#: Every counter a thread's reading can hold.
COUNTED = [*request_profile._IO_FIELDS.values(), "cpu_ms", "runq_ms", "vol_switches_count", "invol_switches_count", "minor_faults_count", "major_faults_count"]


def reads() -> None:
    """The invented name of a stage."""


def writes() -> None:
    """Another one."""


def stages(rows: list[dict]) -> list[dict]:  # noqa: F811
    return [row for row in rows if row["work_kind"] == "stage"]


@pytest.fixture
def ticks(monkeypatch):
    """Every reading of a thread finds each counter a step further, and no two counters have one step."""
    taken: Counter[int] = Counter()

    def read(_thread, *, here):
        me = threading.get_ident()
        taken[me] += here
        return request_profile._Reading({name: taken[me] * 10.0 ** (i % 8) * (i + 1) for i, name in enumerate(COUNTED)}, 0, 0)
    monkeypatch.setattr(request_profile._Thread, "read", read)
    return {name: 10.0 ** (i % 8) * (i + 1) - (name == "read_calls_count") for i, name in enumerate(COUNTED)}


# ---------------------------------------------------------------- a record of its own


@linux
def test_each_stage_has_what_it_burned_and_wrote_and_the_parent_the_rest(rows, tmp_path):  # noqa: F811
    spent = {}

    def job() -> None:
        begun = time.thread_time()
        spent["rest"] = burn(0.03)
        write(tmp_path / "rest", 500)
        with stage(reads):
            spent["reads"] = burn(0.06)
            write(tmp_path / "reads", 40_000, calls=4)
        with stage(writes):
            spent["writes"] = burn(0.12)
            write(tmp_path / "writes", 3_000_000, calls=3)
        spent["all"] = 1000 * (time.thread_time() - begun)

    with WorkPool(1) as pool:
        pool.submit(job).result()
    first, second, parent = rows
    assert [(row["kind"], row["work_kind"], row["thread_kind"], row["result"]) for row in stages(rows)] == [("work", "stage", "pool", "ok")] * 2
    assert (first["owner"], second["owner"], parent["owner"].rpartition(".")[2]) == (f"{ME}:reads", f"{ME}:writes", "job")
    for row, name, size, calls in ((first, "reads", 40_000, 4), (second, "writes", 3_000_000, 3), (parent, "rest", 500, 1)):
        assert (row["write_logical_bytes"], row["write_calls_count"]) == (size, calls)
        assert spent[name] <= row["cpu_ms"] + 0.001 <= spent[name] + CPU_SLACK_MS
        assert row["read_logical_bytes"] == row["read_calls_count"] == 0, "without the readings themselves"
    assert spent["all"] <= sum(row["cpu_ms"] for row in rows) + 0.003 <= spent["all"] + CPU_SLACK_MS
    assert parent["ms"] >= first["ms"] + second["ms"] and parent["children_open_count"] == 0


@pytest.mark.parametrize("ms, recorded", [(FOLD_BELOW_MS - 0.5, False), (FOLD_BELOW_MS + 0.5, True), (22_000, True)])
def test_the_time_that_passed_decides_and_not_the_cpu(rows, clock, ms, recorded):  # noqa: F811
    """The clock of the thread stands still: a stage that waits for the disk burns nothing."""
    @start_job
    def job() -> None:
        with stage(reads):
            clock.pass_ms(ms)

    in_thread(job)
    assert [(row["ms"], row["cpu_ms"]) for row in stages(rows)] == ([(ms, 0)] if recorded else [])


def test_a_stage_that_burns_much_in_a_short_time_is_counted_in_its_parent(rows, clock, ticks):  # noqa: F811
    @start_job
    def job() -> None:
        with stage(reads):
            clock.pass_ms(FOLD_BELOW_MS - 1)

    in_thread(job)
    row, = rows
    assert ticks["cpu_ms"] > FOLD_BELOW_MS and row["cpu_ms"] == 3 * ticks["cpu_ms"]


def test_a_stage_that_sleeps_has_a_record(rows):  # noqa: F811
    @start_job
    def job() -> None:
        with stage(reads):
            time.sleep(0.06)

    in_thread(job)
    slept, _parent = rows
    assert slept["owner"] == f"{ME}:reads"


@pytest.mark.parametrize("error, result", [(ValueError, "error"), (asyncio.CancelledError, "cancelled")])
def test_a_failed_stage_has_a_record_however_short_and_the_error_goes_on(rows, clock, error, result):  # noqa: F811
    @start_job
    def job() -> None:
        with pytest.raises(error), stage(reads):
            raise error

    in_thread(job)
    failed, parent = rows
    assert (failed["work_kind"], failed["ms"], failed["result"], parent["result"]) == ("stage", 0, result, "ok")
    assert failed["parent_work"] == parent["work"]


def test_a_wait_for_a_lock_is_the_stage_s(rows, clock):  # noqa: F811
    lock = WorkLock("view")
    holder = holding("holder", lock)

    @start_job
    def job() -> None:
        with stage(reads), lock:
            pass

    waiter = threading.Thread(target=job)
    waiter.start()
    until(lambda: lock._waiting)
    clock.pass_ms(40)
    holder.end()
    waiter.join(10)
    waited, parent = of(rows, "reads"), of(rows, "job")
    assert waited["lock_wait_ms"] == 40 and [edge["holder_owner"] for edge in waited["waits"]] == ["invented:holder"]
    assert parent["lock_wait_ms"] == 0 and parent["waits"] == []
    assert parent["view_wait_ms"] == 40 and "view_wait_ms" not in waited, "the old counter stays where it was"


def test_stages_nest_and_name_their_parent_and_root(rows, clock):  # noqa: F811
    @staged
    def inner() -> None:
        clock.pass_ms(30)

    @staged
    def outer(answer: int) -> int:
        inner()
        return answer

    async def body():
        assert await asyncio.to_thread(outer, 7) == 7

    async def main():
        with WorkPool(1) as pool:
            asyncio.get_running_loop().set_default_executor(pool)
            await request(body)

    asyncio.run(main())
    within, around, job, asked = rows
    assert [row["work_kind"] for row in rows] == ["stage", "stage", "pool", "request"]
    assert (within["parent_work"], around["parent_work"], job["parent_work"]) == (around["work"], job["work"], asked["work"])
    assert {row["root_work"] for row in (within, around, job)} == {asked["work"]}
    assert not any(row["after_parent"] or "cause_work" in row for row in (within, around, job))
    assert within["owner"].endswith(".inner") and around["owner"].endswith(".outer")


# ---------------------------------------------------------------- counted in the parent


def test_a_short_stage_gives_back_all_it_used_and_waited(rows, clock, ticks):  # noqa: F811
    """The same work with a stage and without one: its record is the same, but for the two readings more."""
    def waits(count: int, ms: float) -> None:
        for _ in range(count):
            for kind in ("lock", "notify", "file"):
                now = clock.now
                clock.pass_ms(ms)
                request_profile.waited(kind, "invented", now, clock.now)

    def body() -> None:
        waits(8, 0.25)
        profile = request_profile.current()
        assert profile is not None
        for name in request_profile._CHARGED:
            profile.charge(name, 3)

    @start_job
    def job(named: bool) -> None:
        waits(1, 1)
        if named:
            with stage(reads):
                body()
        else:
            body()
        waits(1, 3)

    in_thread(lambda: job(False))
    in_thread(lambda: job(True))
    plain, folded = rows
    assert (plain["lock_wait_ms"], plain["waits_cut_count"], len(plain["waits"])) == (6, 30 - WAITS_MAX, WAITS_MAX)
    differ = {"work", "ts", *COUNTED}
    assert {k: v for k, v in folded.items() if k not in differ} == {k: v for k, v in plain.items() if k not in differ}
    assert "folded_tasks_count" not in folded
    for name, step in ticks.items():
        assert (plain[name], folded[name]) == (step, 3 * step), name


@linux
def test_the_kernel_s_numbers_of_a_short_stage_are_in_the_parent(rows, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(request_profile, "FOLD_BELOW_MS", 60_000)       # however slow the machine is
    spent = []

    def job() -> None:
        for name in ("one", "two"):
            with stage(reads):
                spent.append(burn(0.03))
                write(tmp_path / name, 7_000, calls=7)

    with WorkPool(1) as pool:
        pool.submit(job).result()
    row, = rows
    assert (row["write_logical_bytes"], row["write_calls_count"], row["read_calls_count"]) == (14_000, 14, 0)
    assert sum(spent) <= row["cpu_ms"] + 0.001 <= sum(spent) + CPU_SLACK_MS and "folded_tasks_count" not in row
    assert row["children_open_count"] == 0 and not request_profile._long


def test_a_short_stage_with_a_record_inside_keeps_its_own(rows, clock):  # noqa: F811
    @start_job
    def job() -> None:
        with stage(writes), stage(reads):       # both are counted in the job
            pass
        with stage(writes), pytest.raises(ValueError), stage(reads):
            raise ValueError

    in_thread(job)
    failed, around, parent = rows
    assert failed["parent_work"] == around["work"] and around["parent_work"] == parent["work"]


def test_a_stage_written_in_slices_ends_with_a_record_and_nothing_is_lost(rows, clock, ticks):  # noqa: F811
    recorder = ultralog.current_recorder()
    assert recorder is not None

    @start_job
    def job() -> None:
        with stage(reads):
            request_profile.write_slices(recorder, True)
        with stage(writes):
            pass

    in_thread(job)
    assert [(row["slice"], row["partial"]) for row in stages(rows)] == [(0, True), (1, False)]
    assert sum(row.get("write_logical_bytes", 0) for row in rows) == 5 * ticks["write_logical_bytes"], "six readings"


def test_only_the_work_of_the_same_thread_takes_a_stage_in(rows, clock, ticks):  # noqa: F811
    def job() -> None:
        with stage(reads):
            pass

    @start_job
    def outer() -> None:
        in_thread(lambda context=copy_context(): context.run(job))

    in_thread(outer)
    alone, parent = rows
    assert alone["parent_work"] == parent["work"] and alone["write_logical_bytes"] == parent["write_logical_bytes"] == ticks["write_logical_bytes"]


def test_what_names_a_stage_without_a_record_names_the_work_that_has_it(rows, clock):  # noqa: F811
    """A lock the stage left held, and code that goes on in its context."""
    lock, kept = WorkLock("read"), []

    @start_job
    def later() -> None:
        pass

    @start_job
    def job() -> None:
        with stage(reads):
            lock.acquire()
            kept.append(copy_context())
        waiter = threading.Thread(target=waits)
        waiter.start()
        until(lambda: lock._waiting)
        kept[0].run(later)
        clock.pass_ms(5)
        lock.release()
        waiter.join(10)

    @start_job
    def waits() -> None:
        with lock:
            pass

    in_thread(job)
    in_thread(lambda: kept[0].run(later))
    first, waited, parent, last = rows
    assert waited["waits"][0]["holder_work"] == parent["work"] and not stages(rows)
    assert first["parent_work"] == last["parent_work"] == parent["work"]
    assert (first["after_parent"], last["after_parent"]) == (False, True)


def test_a_stage_somebody_waited_for_has_a_record(rows, clock):  # noqa: F811
    lock, there = WorkLock("read"), threading.Event()

    @start_job
    def waits() -> None:
        assert there.wait(10)
        with lock:
            pass

    waiter = threading.Thread(target=waits)
    waiter.start()

    @start_job
    def job() -> None:
        with stage(reads), lock:
            there.set()
            until(lambda: lock._waiting)

    in_thread(job)
    waiter.join(10)
    assert of(rows, "waits")["waits"][0]["holder_work"] == of(rows, "reads")["work"]


# ---------------------------------------------------------------- whose the old counters are


def test_the_rows_a_stage_read_stay_with_the_request_and_so_does_the_name_of_who_asks(rows, clock):  # noqa: F811
    asked_by = []

    @staged
    def job() -> None:
        clock.pass_ms(30)
        asked_by.append(request_profile.asked_by())
        profile = request_profile.current()
        assert profile is not None
        profile.charge("sql_rows", 4)

    async def body():
        await asyncio.to_thread(job)

    async def main():
        with WorkPool(1) as pool:
            asyncio.get_running_loop().set_default_executor(pool)
            await request(body)

    asyncio.run(main())
    in_thread(start_job(job))
    named, pooled, asked, alone, started = rows
    assert (asked["sql_rows"], started["sql_rows"]) == (4, 4)
    assert not any("sql_rows" in row for row in (named, pooled, alone))
    assert asked_by == [asked["work"], started["work"]], "a name with a record, whatever becomes of the stage"


# ---------------------------------------------------------------- where there are none


def test_on_the_event_loop_s_thread_there_is_no_stage(rows, clock):  # noqa: F811
    async def body():
        with stage(reads):
            clock.pass_ms(30)
            now = request_profile.innermost()
            assert now is not None and now.work_kind == "request"

    asyncio.run(request(body))
    row, = rows
    assert row["kind"] == "request" and row["children_open_count"] == 0 and row["ms"] == 30


def test_outside_a_work_there_is_no_stage(rows, clock):  # noqa: F811
    def alone() -> None:
        with stage(reads):
            clock.pass_ms(30)

    in_thread(alone)
    assert not rows and not request_profile._long


def test_with_the_log_off_a_stage_is_one_question(monkeypatch):
    calls = []
    for owner, name in ((request_profile, "Counts"), (request_profile, "current_work"), (request_profile, "innermost"),
                        (request_profile, "_this_thread"), (ultralog, "function_name")):
        monkeypatch.setattr(owner, name, lambda *_a, _name=name, **_k: calls.append(_name))
    assert not ultralog.enabled()

    @staged
    def answer(value: int) -> int:
        return value

    with WorkPool(1) as pool:
        assert pool.submit(answer, 3).result() == 3
    assert stage(reads) is stage(writes) and calls == []


# ---------------------------------------------------------------- what may be in a record


def test_a_record_holds_the_name_of_the_function_and_nothing_it_was_given(rows, clock, tmp_path):  # noqa: F811
    @staged
    def opens(path: str, *, title: str) -> None:
        raise FileNotFoundError(f"{path} {title}")

    @start_job
    def job() -> None:
        with pytest.raises(FileNotFoundError):
            opens(str(tmp_path / "My private file.md"), title="A private title")

    in_thread(job)
    row, parent = rows
    assert row["owner"] == f"{ME}:{opens.__qualname__}" and row["result"] == "error"
    assert "private" not in json.dumps(rows, default=str) and str(tmp_path) not in json.dumps(rows, default=str)
    assert row.keys() <= parent.keys() | {"parent_work", "root_work", "after_parent"}, "no field that other works do not have"


def test_the_writer_and_the_index_know_a_stage(tmp_path, monkeypatch):
    logs = tmp_path / "logs"
    monkeypatch.setattr("backend.logbook.log_dir", lambda: logs)
    monkeypatch.setattr(request_profile, "FOLD_BELOW_MS", 0)
    ultralog.configure(True, data_root=tmp_path / "data")
    try:
        in_thread(start_job(staged(reads)))
    finally:
        ultralog.configure(False)
    path = tmp_path / "analytics/index.duckdb"
    ultraindex.update(ultralog.directory(), path)
    with ultraindex.reader(path) as db:
        assert db.execute("SELECT s.record_kind, s.owner_key, s.thread_kind, p.work_kind, s.root_work_id=p.work_id FROM work_events s "
                          "JOIN work_events p ON s.parent_work_id=p.work_id WHERE s.work_kind='stage'").fetchall() == [("work", f"{ME}:reads", "own", "start", True)]
