"""What the kernel counted for a work: jobs of the server's pools and works on threads of their own."""
from __future__ import annotations

import ast
import asyncio
import gc
import os
import sys
import threading
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend import request_profile, ultralog
from backend.request_profile import WorkPool

ME = __name__
PACKAGE = Path(request_profile.__file__).parent
linux = pytest.mark.skipif(sys.platform != "linux", reason="reads /proc")
KERNEL = {
    "runq_ms", "vol_switches_count", "invol_switches_count", "minor_faults_count", "major_faults_count",
    "read_logical_bytes", "write_logical_bytes", "read_calls_count", "write_calls_count",
    "read_physical_bytes", "write_physical_bytes", "write_cancelled_bytes",
}
#: CPU a work is charged with beside what its code burned: its own start and end.
CPU_SLACK_MS = 20


@pytest.fixture
def rows(monkeypatch):
    """The records, in memory: no writer's thread, so nothing is written that a test did not ask for."""
    kept: list[dict] = []
    recorder = SimpleNamespace(emit=lambda kind, **fields: kept.append({"kind": kind, **fields}))
    monkeypatch.setattr(ultralog, "_recorder", recorder)
    return kept


def owned(rows: list[dict], name: str) -> dict:
    row, = [row for row in rows if row["owner"].rpartition(".")[2].rpartition(":")[2] == name]
    return row


def burn(cpu_s: float) -> float:
    """Use this much of the thread's CPU, however long the machine takes. Returns what it was, in ms."""
    begun = time.thread_time()
    while time.thread_time() < begun + cpu_s:
        sum(i * i for i in range(200))
    return 1000 * (time.thread_time() - begun)


def write(path: Path, size: int, calls: int = 1) -> None:
    with path.open("wb", buffering=0) as stream:
        for _ in range(calls):
            stream.write(b"x" * (size // calls))


def in_thread(job) -> None:
    thread = threading.Thread(target=job)
    thread.start()
    thread.join()


@linux
def test_a_pool_job_is_charged_what_it_burned_wrote_and_read(rows, tmp_path):
    source = tmp_path / "source"
    write(source, 50_000)
    spent = []

    def job():
        spent.append(burn(0.1))
        write(tmp_path / "out", 3_000_000, calls=3)
        fd = os.open(source, os.O_RDONLY)
        for _ in range(5):
            os.read(fd, 10_000)
        os.close(fd)

    with WorkPool(2) as pool:
        pool.submit(job).result()
        pool.submit(job).result()
    for row, burned in zip(rows, spent, strict=True):
        assert (row["kind"], row["work_kind"], row["thread_kind"], row["result"]) == ("work", "pool", "pool", "ok")
        assert burned <= row["cpu_ms"] <= burned + CPU_SLACK_MS
        assert (row["write_logical_bytes"], row["write_calls_count"]) == (3_000_000, 3)
        assert (row["read_logical_bytes"], row["read_calls_count"]) == (50_000, 5), "without the readings themselves"
        assert row.keys() >= KERNEL and row["pool_queue_ms"] >= 0
        assert all(row[name] >= 0 for name in KERNEL)


@linux
def test_two_jobs_at_once_do_not_get_each_other_s_numbers(rows, tmp_path):
    together, spent = threading.Barrier(2), {}

    def job(name: str, cpu_s: float, size: int) -> None:
        together.wait(30)
        spent[size] = burn(cpu_s)
        write(tmp_path / name, size)
        together.wait(30)

    with WorkPool(2) as pool:
        for future in [pool.submit(job, "small", 0.02, 1_000), pool.submit(job, "large", 0.2, 700_000)]:
            future.result()
    got = {row["write_logical_bytes"]: row["cpu_ms"] for row in rows}
    assert got.keys() == {1_000, 700_000}
    for size, burned in spent.items():
        assert burned <= got[size] <= burned + CPU_SLACK_MS


@linux
def test_start_jobs_and_loops_on_their_own_threads_are_counted_each_its_own_part(rows, tmp_path):
    spent = {}

    @ultralog.measured("loop", "invented")
    def turn() -> None:
        spent["turn"] = burn(0.05)
        write(tmp_path / "turn", 2_000)

    @request_profile.start_job
    def start() -> None:
        spent["start"] = burn(0.03)
        write(tmp_path / "start", 500)
        turn()

    in_thread(start)
    inner, outer = rows
    assert (inner["kind"], inner["write_logical_bytes"]) == ("loop", 2_000)
    assert (outer["kind"], outer["write_logical_bytes"]) == ("work", 500), "the loop inside has its own record"
    assert spent["turn"] <= inner["cpu_ms"] <= spent["turn"] + CPU_SLACK_MS
    assert spent["start"] <= outer["cpu_ms"] <= spent["start"] + CPU_SLACK_MS
    for row in rows:
        assert row["thread_kind"] == "own" and row.keys() >= KERNEL and "pool_queue_ms" not in row
    rows.clear()
    in_thread(turn)
    assert rows[0]["write_logical_bytes"] == 2_000 and rows[0].keys() >= KERNEL | {"cpu_ms"}


@linux
def test_the_writer_s_thread_reads_a_job_that_is_still_running(rows, tmp_path):
    recorder = ultralog.current_recorder()
    assert recorder is not None
    wrote, go_on = threading.Event(), threading.Event()

    @request_profile.start_job
    def long_job() -> None:
        write(tmp_path / "first", 4_000)
        wrote.set()
        assert go_on.wait(30)
        write(tmp_path / "second", 600)

    thread = threading.Thread(target=long_job)
    thread.start()
    try:
        assert wrote.wait(30)
        request_profile.write_slices(recorder, True)
    finally:
        go_on.set()
        thread.join()
    first, last = rows
    assert [(row["slice"], row["partial"]) for row in rows] == [(0, True), (1, False)]
    assert (first["write_logical_bytes"], last["write_logical_bytes"]) == (4_000, 600)
    # The switches are in the closing record only. Their number is not asserted: whether the job was
    # already asleep when it was let go on is chance.
    assert first["cpu_ms"] > 0 and "vol_switches_count" not in first and last["vol_switches_count"] >= 0
    assert first["read_logical_bytes"] == first["read_calls_count"] == 0


def test_a_work_shorter_than_the_clock_s_tick_has_no_cpu_ms(rows, monkeypatch):
    """What Windows gives every short work: the field is absent, not zero."""
    monkeypatch.setattr(request_profile, "_thread_cpu_resolution_ms", lambda: 3_600_000.0)

    @request_profile.start_job
    def short() -> None:
        pass

    in_thread(short)
    row, = rows
    assert "cpu_ms" not in row and row["ms"] >= 0


def thread_files() -> int:
    """How many open descriptors of this process are a thread's counters."""
    found = 0
    for fd in os.listdir("/proc/self/fd"):
        try:
            found += os.readlink(f"/proc/self/fd/{fd}").endswith(("/schedstat", "/io"))
        except OSError:     # the listing's own
            pass
    return found


@linux
def test_a_hundred_dead_threads_leave_no_descriptor(rows):
    gc.collect()
    before, during = thread_files(), []

    @request_profile.start_job
    def job() -> None:
        during.append(thread_files())

    for _ in range(100):
        in_thread(job)
    with WorkPool(1) as pool:
        pool.submit(job).result()
    assert min(during) > before, "each thread did hold its files"
    assert thread_files() == before and len(rows) == 102


def test_without_the_kernel_s_files_the_fields_are_absent(rows, tmp_path, monkeypatch):
    monkeypatch.setattr(request_profile, "_THREAD_DIR", str(tmp_path / "none"))
    monkeypatch.setattr(request_profile, "resource", None)
    monkeypatch.setattr(request_profile, "_clock_of_thread", None)
    recorder = ultralog.current_recorder()
    assert recorder is not None

    @request_profile.start_job
    def job() -> int:
        request_profile.write_slices(recorder, True)
        return 7

    with WorkPool(1) as pool:
        assert pool.submit(job).result() == 7
    paused, partial, own, around = rows
    for row in rows:
        assert not KERNEL & row.keys() and None not in row.values()
    assert paused["partial"] and paused["work"] == around["work"]
    assert partial["partial"] and "cpu_ms" not in partial, "another thread's clock cannot be read here"
    assert (own["work_kind"], own["thread_kind"], around["work_kind"]) == ("start", "pool", "pool")
    assert own["parent_work"] == around["work"]


def test_a_boundary_puts_back_what_it_found(rows):
    def state():
        held = getattr(request_profile._threads, "held", None)
        return request_profile.counts.get(), request_profile._inner.get(), held and (held.work, held.last)

    @ultralog.measured("loop", "invented")
    def fails() -> None:
        raise RuntimeError("invented")

    seen = []

    def job() -> None:
        before = state()
        with pytest.raises(RuntimeError, match="invented"):
            fails()
        seen.append((before[0], state()[0], request_profile._threads.held.work))

    with WorkPool(1) as pool:
        pool.submit(job).result()
        seen.append(pool.submit(ultralog.function_name, job).result())
        ultralog._recorder, kept = None, ultralog._recorder
        try:
            seen.append(pool.submit(state).result())
        finally:
            ultralog._recorder = kept
    before, after, on_thread = seen[0]
    assert before is after is on_thread and before.work_kind == "pool"
    assert seen[2] == (None, None, (None, None))


def test_the_job_of_a_cancelled_request_has_its_record_when_it_ends(rows):
    from starlette.concurrency import run_in_threadpool
    from tests.test_work_records import request

    entered, release = threading.Event(), threading.Event()

    def worker() -> None:
        entered.set()
        assert release.wait(30)

    async def body() -> None:
        await run_in_threadpool(worker)

    async def cancel_it() -> list[dict]:
        pending = asyncio.create_task(request(body))
        try:
            assert await asyncio.to_thread(entered.wait, 30)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            return list(rows)
        finally:
            release.set()

    asked, = asyncio.run(cancel_it())
    assert (asked["kind"], asked["result"], asked["complete"], asked["children_open_count"]) == ("request", "cancelled", False, 1)
    for _ in range(3000):
        if len(rows) > 1:
            break
        time.sleep(0.01)
    job = owned(rows, "worker")
    assert (job["root_work"], job["work_kind"], job["result"], job["after_parent"]) == (asked["work"], "pool", "ok", True)
    assert 0 <= job["pool_queue_ms"] <= job["ms"]


def test_a_dropped_job_is_a_cancelled_work(rows):
    busy, free = threading.Event(), threading.Event()

    def holds() -> None:
        busy.set()
        assert free.wait(30)

    pool = WorkPool(1)
    first = pool.submit(holds)
    assert busy.wait(30)
    waiting = pool.submit(burn, 0)
    assert waiting.cancel()
    free.set()
    first.result()
    pool.shutdown()
    dropped = owned(rows, "burn")
    assert dropped["result"] == "cancelled" and "cpu_ms" not in dropped and not request_profile._long
    with pytest.raises(RuntimeError):
        pool.submit(burn, 0)
    assert not request_profile._long


@linux
def test_a_pool_of_one_work_writes_one_record_for_all_its_jobs(rows, tmp_path):
    async def reads_a_terminal():
        """The function the pool serves."""

    recorder = ultralog.current_recorder()
    assert recorder is not None
    pool = WorkPool(thread_name_prefix="pty", one_work=reads_a_terminal)
    for i in range(5):
        pool.submit(write, tmp_path / str(i), 100).result()
    assert not rows
    request_profile.write_slices(recorder, True)
    for i in range(3):
        pool.submit(write, tmp_path / str(i), 100).result()
    pool.shutdown()
    assert [(row["slice"], row["partial"], row["write_logical_bytes"]) for row in rows] == [(0, True, 500), (1, False, 300)]
    assert {row["owner"].rpartition(".")[2] for row in rows} == {"reads_a_terminal"}
    pool.shutdown()
    assert len(rows) == 2


@pytest.mark.parametrize("reading", [True, False])
def test_a_pool_of_one_work_that_is_cut_off_still_writes_its_end_once(rows, reading):
    """Its last job reads until the terminal is closed: what waits behind that job is cancelled with the rest."""
    begun, free = threading.Event(), threading.Event()

    def reads() -> None:
        begun.set()
        assert free.wait(30)

    pool = WorkPool(one_work=nothing)
    if reading:
        busy = pool.submit(reads)
        assert begun.wait(30)
    pool.submit(burn, 0)
    if reading:
        pool.shutdown(wait=False, cancel_futures=True)
        assert not request_profile._long, "closed at once, not when the job ends"
        free.set()
        busy.result()
    pool.shutdown(wait=True, cancel_futures=True)
    del pool
    gc.collect()
    row, = rows
    assert not request_profile._long and (row["partial"], row["slice"]) == (False, 0)
    if reading:
        assert row["result"] == "cancelled"


def loop_factories():
    """The loops the server runs on. uvloop is not there on Windows."""
    try:
        import uvloop
    except ImportError:
        return [asyncio.new_event_loop]
    return [asyncio.new_event_loop, uvloop.new_event_loop]


@pytest.mark.parametrize("loop_factory", loop_factories())
def test_a_loop_gets_one_pool_however_often_the_app_starts_on_it(loop_factory):
    made = []

    async def main():
        loop, together = asyncio.get_running_loop(), threading.Barrier(3)
        for _ in range(3):
            made.append(request_profile.install_loop_pool(loop))
            made.extend(await asyncio.gather(*(asyncio.to_thread(lambda: (together.wait(30), threading.current_thread())[1])
                                               for _ in range(3))))

    with asyncio.Runner(loop_factory=loop_factory) as runner:
        runner.run(main())
    pools = [one for one in made if isinstance(one, WorkPool)]
    threads = {one for one in made if isinstance(one, threading.Thread)}
    assert len(pools) == 3 and len(set(map(id, pools))) == 1 and len(threads) >= 3
    assert not [thread.name for thread in threads if thread.is_alive()], "the loop stopped all it was given"


def test_a_pool_somebody_else_gave_the_loop_is_left_alone():
    other = request_profile.ThreadPoolExecutor(1, thread_name_prefix="invented")

    async def main():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(other)
        assert request_profile.install_loop_pool(loop) is None
        return await asyncio.to_thread(lambda: threading.current_thread().name)

    with asyncio.Runner(loop_factory=asyncio.new_event_loop) as runner:
        assert runner.run(main()).startswith("invented")


def test_a_kernel_that_counts_less_than_the_readings_gives_no_negative_number():
    before = request_profile._Reading({"read_calls_count": 5, "read_logical_bytes": 100}, 30, 90)
    after = request_profile._Reading({"read_calls_count": 5, "read_logical_bytes": 100}, 30, 90)
    assert after.since(before) == {"read_calls_count": 0, "read_logical_bytes": 0}


def test_the_terminal_s_reader_is_one_work_of_its_pump(rows):
    from backend.routers import terminal

    pieces, on_thread = [b"one", b"two", b"three", b""], []

    def read_chunk() -> bytes:
        on_thread.append(threading.current_thread())
        return pieces.pop(0)

    session = SimpleNamespace(closed=False, read_chunk=read_chunk, buffer=bytearray(), subscribers=set(),
                              session_id="invented", last_output=0.0)
    asyncio.run(terminal._pump(session))
    on_thread[0].join(30)           # the work ends on the reader's thread, after its last job
    assert bytes(session.buffer) == b"onetwothree" and len(set(on_thread)) == 1
    row, = rows
    assert (row["owner"], row["work_kind"], row["thread_kind"]) == ("backend.routers.terminal:_pump", "pool", "pool")
    assert (row["partial"], row["slice"], row["result"]) == (False, 0, "ok") and not request_profile._long


def test_the_server_s_pools_name_their_jobs_and_a_request_keeps_its_own_counters(tmp_path, monkeypatch):
    from fastapi import Depends
    from fastapi.testclient import TestClient

    from backend.routers.deps import get_store
    from backend.server import create_app

    monkeypatch.setenv("SP_LOG_DIR", str(tmp_path / "logs"))
    app = create_app(data_root=tmp_path / "data", watch=False, run_monitor=False)

    def in_a_thread() -> str:
        return threading.current_thread().name

    @app.get("/test/plain")
    def plain(store=Depends(get_store)):
        return len(store.query("SELECT 1 AS one UNION ALL SELECT 2"))

    @app.get("/test/async")
    async def on_the_loop():
        return await asyncio.to_thread(in_a_thread)

    for _ in range(2):
        app.router.routes.insert(0, app.router.routes.pop())        # before the page fallback
    import anyio.to_thread
    # A test before this one may have measured a request; the first call with the log off would put it back.
    plain_run_sync = request_profile._plain_run_sync or anyio.to_thread.run_sync
    monkeypatch.setattr(anyio.to_thread, "run_sync", plain_run_sync)
    monkeypatch.setattr(request_profile, "_anyio_measured", False)
    with TestClient(app) as client:
        assert client.get("/test/plain").json() == 2
        assert anyio.to_thread.run_sync is plain_run_sync, "nothing is replaced while the ultra-log is off"
        client.post("/api/settings", json={"values": {ultralog.KEY: True}}).raise_for_status()
        assert client.get("/test/plain").json() == 2
        assert client.get("/test/async").json().startswith("asyncio")
        client.post("/api/settings", json={"values": {ultralog.KEY: False}}).raise_for_status()
        assert client.get("/test/plain").json() == 2
        assert anyio.to_thread.run_sync is plain_run_sync, "put back"
    found = list(ultralog.read(tmp_path / "logs" / "ultralog"))
    asked = {row["route"]: row for row in found if row["kind"] == "request"}
    jobs = [row for row in found if row["kind"] == "work"]
    for route, name in (("/test/plain", "plain"), ("/test/async", "in_a_thread")):
        job = owned(jobs, name)
        assert job["root_work"] == asked[route]["work"] and job["work_kind"] == job["thread_kind"] == "pool"
        # Windows counts a thread's CPU in ticks of 15.6 ms: a shorter work has no cpu_ms at all.
        assert "cpu_ms" in job or sys.platform == "win32"
        assert job.get("cpu_ms", 0) >= 0
    assert asked["/test/plain"]["sql_rows"] == 2 and "sql_rows" not in owned(jobs, "plain")


def test_every_pool_of_the_server_is_a_work_pool():
    found = []
    for path in sorted(PACKAGE.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call):
                name = getattr(node.func, "attr", getattr(node.func, "id", ""))
                if name in ("ThreadPoolExecutor", "ThreadPool"):
                    found.append(f"{path.relative_to(PACKAGE)}:{node.lineno}")
    assert not found, "use request_profile.WorkPool, so that the pool's jobs are works"


def test_nothing_of_it_runs_while_the_ultra_log_is_off(monkeypatch):
    calls: Counter[str] = Counter()

    def counted(owner, name):
        plain = getattr(owner, name)

        def call(*args, **kwargs):
            calls[name] += 1
            return plain(*args, **kwargs)
        monkeypatch.setattr(owner, name, call)

    for name in ("_Thread", "_Job", "_this_thread", "Counts", "measure_anyio_jobs", "current_work"):
        counted(request_profile, name)
    for name in ("open", "pread"):
        if hasattr(os, name):
            counted(os, name)
    assert not ultralog.enabled()
    handed = []
    submit = request_profile.ThreadPoolExecutor.submit
    monkeypatch.setattr(request_profile.ThreadPoolExecutor, "submit",
                        lambda self, fn, /, *args, **kwargs: (handed.append(fn), submit(self, fn, *args, **kwargs))[1])

    @request_profile.start_job
    def job(value: int) -> int:
        return value

    with WorkPool(1) as pool, WorkPool(one_work=nothing) as reader:
        assert pool.submit(job, 3).result() == reader.submit(job, value=3).result() == 3
    assert handed == [job, job] and not calls, "a pool hands its jobs on as they came"


async def nothing() -> None:
    pass
