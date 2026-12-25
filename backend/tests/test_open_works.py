"""Works that are still going on, and how long a terminal's connection waited for its first output: the ``open_works``
and ``ws`` records of the ultra-log."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

from backend import file_safety, request_profile, ultraindex, ultralog, ultramarts
from backend.request_profile import Counts, RequestProfile, WorkPool
from backend.worklocks import WorkCondition, WorkLock
from tests.test_task_steps import burn, request
from tests.test_terminal import _BOTH_KEEPS, _on, _open, env, unix_pty  # noqa: F401 — env is a fixture
from tests.test_ultraindex import rows as indexed, started, write
from tests.test_work_locks import EPOCH, Job, clock, holding, of, rows, until, waiting  # noqa: F401 — clock and rows are fixtures
from tests.test_work_records import Clock

LINUX = sys.platform.startswith("linux")
FROM_MS, AGED_MS = round(1000 * request_profile.OPEN_WORKS_FROM_S), ultramarts.AGE_MS
ROUTE = "/ws/terminal/{session_id}"


def told(kept: list[dict]) -> dict[str, dict]:
    """What the writer tells now, by the function's name; empty when it has nothing to tell."""
    before = len(kept)
    recorder = ultralog.current_recorder()
    assert recorder is not None
    request_profile.write_open_works(recorder)
    assert len(kept) <= before + 1
    works = kept[before]["works"] if len(kept) > before else []
    return {work["owner"].rpartition(":")[2].rpartition(".")[2]: work for work in works}


@pytest.fixture
def at_once(monkeypatch):
    """Every work is old enough to be told of: for the tests that run on the real clock."""
    monkeypatch.setattr(request_profile, "OPEN_WORKS_FROM_S", 0.0)


# ---------------------------------------------------------------- when


def test_a_work_is_in_the_log_within_five_seconds_of_any_age_it_reaches(tmp_path, monkeypatch):
    """The real writer on a clock of the test's own: each of its rounds takes a quarter of a second and a little."""
    now, ready, left = Clock(), threading.Event(), []
    begins = {1000 + 0.37 * n: f"m:long{n}" for n in range(30)} | {1001 + 6 * n: f"m:short{n}" for n in range(10)}
    live: dict[str, Counts] = {}
    began: dict[str, float] = {}

    class Rounds(threading.Event):
        def wait(self, timeout=None):
            assert ready.wait(30)
            left.append(recorder.events.qsize())
            now.now += timeout + 0.004
            for name in list(live):
                if now.now - began[name] >= (4 if "short" in name else 90):
                    request_profile._end_long(live.pop(name), "ok")
            for at in [at for at in begins if at <= now.now]:
                name = begins.pop(at)
                live[name], began[name] = work, _ = Counts.begin("start", name, recorder), now.now
                request_profile._long[work.work] = work
            if not live and not begins:
                self.set()
            return self.is_set()

    clocks = {"perf_counter": lambda: now.now, "monotonic": lambda: now.now, "time": lambda: EPOCH + now.now}
    for module in (ultralog, request_profile):
        monkeypatch.setattr(module, "time", SimpleNamespace(**{**vars(time), **clocks}))
    monkeypatch.setattr(ultralog, "threading", SimpleNamespace(**{**vars(threading), "Event": Rounds}))
    monkeypatch.setattr(request_profile, "_long", {})
    with ultralog.Recorder(tmp_path / "ultralog") as recorder:
        ready.set()
        recorder._worker.join(60)
        assert not recorder._worker.is_alive()
    records = [row for row in ultralog.read(recorder.root) if row["kind"] == "open_works"]
    assert not any(left), "what a round tells is written in the same round"
    aged: dict[str, float] = {}
    for row in records:
        for work in row["works"]:
            assert work["age_ms"] >= FROM_MS
            if work["age_ms"] >= AGED_MS:
                aged.setdefault(work["owner"], row["ts"])
    assert len(aged) == 30 == len([name for name in began if "long" in name])
    late = {name: at - EPOCH - began[name] - AGED_MS / 1000 for name, at in aged.items()}
    assert max(late.values()) <= 5, late
    assert len(records) <= (now.now - 1000) / 4, "every five seconds, not at every round"


def test_nothing_is_told_while_no_work_is_old(rows, clock):  # noqa: F811
    job = Job("young", lambda job: job.pause())
    assert job.there.wait(10)
    clock.pass_ms(FROM_MS - 1)
    assert not told(rows) and not rows
    clock.pass_ms(1)
    assert told(rows)["young"]["age_ms"] == FROM_MS
    work, = request_profile._long.values()
    job.end()
    assert work.still_open(clock.now) is None, "it ended while the record was being made"
    before = len(rows)
    assert not told(rows) and len(rows) == before


def test_a_request_is_told_of_while_it_hangs_and_its_own_record_does_not_change(rows, clock):  # noqa: F811
    seen = {}

    async def hangs():
        clock.pass_ms(AGED_MS + 1000)
        seen.update(told(rows))

    asyncio.run(request(hangs))
    asked, = [row for row in rows if row["kind"] == "request"]
    assert seen["handler"] == {"work": asked["work"], "owner": asked["owner"], "work_kind": "request", "age_ms": AGED_MS + 1000, "waiting_kind": "none"}
    assert (asked["partial"], asked["slice"]) == (False, 0) and not request_profile._long


def test_works_of_another_recording_are_not_told_of(rows, clock, monkeypatch):  # noqa: F811
    job = Job("before", lambda job: job.pause())
    assert job.there.wait(10)
    clock.pass_ms(FROM_MS)
    kept: list[dict] = []
    monkeypatch.setattr(ultralog, "_recorder", SimpleNamespace(emit=lambda kind, **fields: kept.append(fields)))
    assert not told(kept)
    job.end()


# ---------------------------------------------------------------- which


def test_the_oldest_are_named_and_the_rest_counted(rows, clock, monkeypatch):  # noqa: F811
    recorder = ultralog.current_recorder()
    assert recorder is not None
    monkeypatch.setattr(request_profile, "_long", {})
    for n in range(request_profile.OPEN_WORKS_MAX + 3):
        work = Counts.begin("start", f"m:f{n}", recorder)
        request_profile._long[work.work] = work
        clock.pass_ms(1000)
    clock.pass_ms(FROM_MS)
    works = told(rows)
    assert request_profile.OPEN_WORKS_MAX == 32 and list(works) == [f"f{n}" for n in range(32)]
    assert rows[-1]["works_cut_count"] == 3 and rows[-1]["schema"] == 1
    ages = [work["age_ms"] for work in works.values()]
    assert ages == sorted(ages, reverse=True)


def test_what_is_meant_to_last_does_not_hide_a_work_that_hangs(rows, clock):  # noqa: F811
    """Terminals' readers and connections, and the server's own loops, are older than any request."""
    pools = [WorkPool(one_work=burn) for _ in range(request_profile.OPEN_WORKS_MAX)]
    for pool in pools:
        pool.submit(lambda: None).result(10)
    seen = {}

    async def main():
        request_profile.follow_ultra_log(asyncio.get_running_loop())
        over = asyncio.Event()

        async def endless():
            await over.wait()

        async def connected(scope, receive, send):
            await over.wait()
        own = [asyncio.create_task(endless()), asyncio.create_task(profiled(connected)({"type": "websocket"}, silent, silent))]
        await asyncio.sleep(0)
        clock.pass_ms(1000)

        async def hangs():
            clock.pass_ms(AGED_MS)
            seen.update(told(rows))
        await request(hangs)
        assert len(request_profile._long) >= len(pools) + 2, "they are there, and not told of"
        over.set()
        await asyncio.gather(*own)

    asyncio.run(main())
    for pool in pools:
        pool.shutdown()
    assert list(seen) == ["handler"]


def test_pool_jobs_that_outlived_a_request_are_as_old_as_their_last_sign(rows, clock):  # noqa: F811
    recorder = ultralog.current_recorder()
    assert recorder is not None
    late = Counts.begin("pool", "m:late", recorder, until_silent=True)
    request_profile._long[late.work] = late
    clock.pass_ms(FROM_MS - 1)
    late.charge("sql_rows", 1)
    clock.pass_ms(AGED_MS - 1)
    assert not told(rows), "nothing was heard of it since"
    late.charge("sql_rows", 1)
    assert told(rows)["late"]["age_ms"] == FROM_MS + AGED_MS - 2


def test_a_small_task_that_was_told_of_has_a_record_when_it_ends(rows, clock):  # noqa: F811
    """Counted in its parent it would never be closed, and the guard would call it open for ever."""
    seen = {}

    async def small(ms):
        clock.pass_ms(ms)
        if ms:
            seen.update(told(rows))

    async def body():
        await asyncio.create_task(small(0))
        await asyncio.create_task(small(FROM_MS))

    async def main():
        request_profile.follow_ultra_log(asyncio.get_running_loop())
        await asyncio.create_task(request(body))

    asyncio.run(main())
    ended, = [row for row in rows if row["kind"] == "work"]
    assert ended["work"] == seen["small"]["work"] and ended["partial"] is False and seen["small"]["thread_kind"] == "loop"
    assert next(row for row in rows if row["kind"] == "request")["folded_tasks_count"] == 1


# ---------------------------------------------------------------- what it is at


def test_who_waits_for_a_lock_names_the_work_that_holds_it_now(rows, clock):  # noqa: F811
    lock = WorkLock("view")
    first = holding("first", lock)
    jobs = [waiting("waiter", lock, then=lambda: jobs[0].pause())]
    clock.pass_ms(FROM_MS)
    works = told(rows)
    assert (works["waiter"]["waiting_kind"], works["waiter"]["waiting_on_work"]) == ("lock", works["first"]["work"])
    assert works["first"]["waiting_kind"] == "none" and "waiting_on_work" not in works["first"]
    first.end()
    assert jobs[0].there.wait(10)
    assert told(rows)["waiter"]["waiting_kind"] == "none"
    jobs[0].end()


def test_who_waits_for_a_notice_says_so_and_then_for_the_lock_it_needs_again(rows, clock):  # noqa: F811
    condition = WorkCondition("build")

    def waits(job):
        with condition:
            condition.wait()
        job.pause()
    waiter = Job("waiter", waits)
    until(lambda: condition._waiters)
    until(lambda: not condition._own.locked()) if hasattr(threading.RLock(), "locked") else None
    clock.pass_ms(FROM_MS)
    assert told(rows)["waiter"]["waiting_kind"] == "notify" and "waiting_on_work" not in told(rows)["waiter"]

    def tells(job):
        with condition:
            condition.notify()
            job.pause()
    teller = Job("teller", tells)
    assert teller.there.wait(10)
    until(lambda: condition._own._waiting)
    clock.pass_ms(FROM_MS)
    works = told(rows)
    assert (works["waiter"]["waiting_kind"], works["waiter"]["waiting_on_work"]) == ("lock", works["teller"]["work"])
    teller.end()
    assert waiter.there.wait(10)
    assert told(rows)["waiter"]["waiting_kind"] == "none"
    waiter.end()


def test_a_wait_for_a_notice_is_over_when_its_time_is_up(rows, at_once):  # noqa: F811
    condition = WorkCondition("build")

    def waits(job):
        with condition:
            condition.wait(0.01)
        job.pause()
    waiter = Job("waiter", waits)
    assert waiter.there.wait(10)
    assert told(rows)["waiter"]["waiting_kind"] == "none"
    waiter.end()


def test_who_waits_for_a_lock_file_says_so(rows, at_once, tmp_path):  # noqa: F811
    path = tmp_path / "tasks.csv.lock"

    def holds(job):
        with file_safety.acquire_flock(path):
            job.pause()

    def waits(job):
        with file_safety.acquire_flock(path, timeout_s=30):
            job.pause()
    holder = Job("holder", holds)
    assert holder.there.wait(10)
    waiter = Job("waiter", waits)
    until(lambda: told(rows).get("waiter", {}).get("waiting_kind") == "file")
    holder.end()
    assert waiter.there.wait(10)
    assert told(rows)["waiter"]["waiting_kind"] == "none"
    waiter.end()


def test_the_holder_of_a_lock_file_is_named_by_its_mark(rows, at_once):  # noqa: F811
    holders = file_safety._FileHolders(0.0)
    holders.seen = [(0.0, None), (1.0, (("a" * 32, "process:server"), 5))]

    def waits(job):
        with request_profile.waiting_for("file", holders.last):
            job.pause()
    waiter = Job("waiter", waits)
    assert waiter.there.wait(10)
    assert told(rows)["waiter"]["waiting_on_work"] == "a" * 32
    holders.seen.append((2.0, None))
    assert "waiting_on_work" not in told(rows)["waiter"]
    waiter.end()


def test_a_wait_for_a_lock_file_that_ends_by_an_error_is_over(rows, at_once, tmp_path, monkeypatch):  # noqa: F811
    """After the first sleep, and before the lock is taken."""
    tries = []

    def fails(_lock):
        tries.append(1)
        if len(tries) > 1:
            raise OSError("invented")
        return False
    monkeypatch.setattr(file_safety.hookshared, "try_lock", fails)

    def waits(job):
        with pytest.raises(OSError, match="invented"), file_safety.acquire_flock(tmp_path / "tasks.csv.lock", timeout_s=30):
            pass
        job.pause()
    waiter = Job("waiter", waits)
    assert waiter.there.wait(10)
    assert len(tries) == 2 and told(rows)["waiter"]["waiting_kind"] == "none"
    waiter.end()


def test_a_wait_inside_another_one_leaves_the_outer_as_it_was(rows, at_once):  # noqa: F811
    seen = []

    def waits(job):
        with request_profile.waiting_for("child"):
            with request_profile.waiting_for("lock", lambda: ("a" * 32, "m:holder")):
                seen.append(told(rows)["waits"])
            seen.append(told(rows)["waits"])
        seen.append(told(rows)["waits"])
    Job("waits", waits).end()
    assert [(work["waiting_kind"], work.get("waiting_on_work")) for work in seen] == [("lock", "a" * 32), ("child", None), ("none", None)]


@pytest.mark.parametrize("read", [True, False])
def test_who_waits_for_a_child_program_says_so(rows, at_once, monkeypatch, read):  # noqa: F811
    recorder = ultralog.current_recorder()
    recorder.git_projects, recorder.git_label_key = {}, b"test"  # type: ignore[union-attr]
    children = []

    def waits(job):
        # Read to its end it is waited for in communicate(), else in wait().
        child = ultralog._MeasuredProcess([sys.executable, "-I", "-S", "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE,
                                          stdout=subprocess.PIPE if read else None)
        children.append(child)
        pipe, child.stdin = child.stdin, None
        children.append(pipe)
        child.communicate() if read else child.wait()
        job.pause()
    waiter = Job("waiter", waits)
    until(lambda: told(rows).get("waiter", {}).get("waiting_kind") == "child")
    children[1].close()
    assert waiter.there.wait(30)
    assert told(rows)["waiter"]["waiting_kind"] == "none"
    waiter.end()


def test_the_cpu_of_a_work_on_a_thread_is_told_while_it_runs_and_on_the_loop_left_out(rows, at_once, monkeypatch):  # noqa: F811
    burned = []

    def burns(job):
        burned.append(burn(60))
        request_profile.start_job(handler)()        # what was used until here is known from now on, and not what follows
        job.pause()
    job = Job("burns", burns)
    assert job.there.wait(60)
    if LINUX:
        assert burned[0] <= told(rows)["burns"]["cpu_ms"] + 0.001 <= burned[0] + 30
    with monkeypatch.context() as patch:
        patch.setattr(next(iter(request_profile._long.values())).thread, "clock", None)       # as on macOS and Windows
        assert "cpu_ms" not in told(rows)["burns"]
    job.end()
    seen = {}

    async def body():
        burn(20)
        await asyncio.sleep(0)
        seen.update(told(rows))

    async def main():
        request_profile.follow_ultra_log(asyncio.get_running_loop())
        await asyncio.create_task(request(body))
    asyncio.run(main())
    assert seen["handler"]["thread_kind"] == "loop" and "cpu_ms" not in seen["handler"]


# ---------------------------------------------------------------- the connection


async def silent(*_message) -> Any:
    pass


def profiled(app) -> RequestProfile:
    return RequestProfile(app, owner=SimpleNamespace(state=SimpleNamespace(profile_requests=False, store=None)))


def handler() -> None:
    """The invented route's own function."""


class Page:
    """The other end of a connection, and the web server between."""

    def __init__(self, *messages: dict, queues=(), sending=lambda: None) -> None:
        self.messages, self.sent, sizes, self.sending = list(messages), [], list(queues), sending
        if sizes:
            self.transport = SimpleNamespace(get_write_buffer_size=lambda: sizes.pop(0))

    async def receive(self) -> dict:
        return self.messages.pop(0)

    async def send(self, message) -> None:
        self.sending()
        self.sent.append(message)


def connect(page: Page, body) -> None:
    async def app(scope, receive, send):
        scope.update(endpoint=handler, route=SimpleNamespace(path=ROUTE))
        await body(receive, send)
    asyncio.run(profiled(app)({"type": "websocket", "path": "/ws/terminal/private"}, page.receive, page.send))


def of_ws(kept: list[dict]) -> dict[str, dict]:
    found = [row for row in kept if row["kind"] == "ws"]
    assert len({row["phase"] for row in found}) == len(found)
    return {row["phase"]: {k: v for k, v in row.items() if k not in ("kind", "ts", "phase")} for row in found}


def test_a_connection_tells_when_its_first_output_came_and_what_went_through_it(rows, clock):  # noqa: F811
    async def body(receive, send):
        clock.pass_ms(3)
        await send({"type": "websocket.accept"})
        clock.pass_ms(20)
        await send({"type": "websocket.send", "text": "{\"notice\": \"é\"}"})      # no output yet: the page still shows nothing
        clock.pass_ms(13_000)
        await send({"type": "websocket.send", "bytes": b"12345"})
        clock.pass_ms(500)
        await send({"type": "websocket.send", "bytes": b"678", "text": None})
        while (await receive())["type"] != "websocket.disconnect":
            pass

    page = Page({"type": "websocket.receive", "text": "ab"}, {"type": "websocket.receive", "bytes": b"cde"},
                {"type": "websocket.disconnect", "code": 1001}, queues=(10, 70_000, 0),
                sending=lambda: clock.pass_ms(1))
    connect(page, body)
    said = of_ws(rows)
    work, = [row for row in rows if row["kind"] == "work"]
    same = {"schema": 1, "work": work["work"], "route": ROUTE}
    assert said == {
        "open": same, "first_frame": {**same, "first_frame_ms": 13_026},
        "close": {**same, "first_frame_ms": 13_026, "ms": 13_527, "frames_out_count": 3, "bytes_out": 16 + 5 + 3, "frames_in_count": 2,
                  "bytes_in": 5, "send_queue_max_bytes": 70_000, "close_code": 1001}}
    assert (work["owner"], work["work_kind"], work["partial"], work["ms"]) == (f"{__name__}:handler", "task", False, 13_527)
    assert [m.get("bytes") for m in page.sent] == [None, None, b"12345", b"678"], "the page gets what it got before"


def test_what_a_connection_did_not_have_is_left_out(rows, clock):  # noqa: F811
    async def refused(receive, send):
        await send({"type": "websocket.accept"})
        await send({"type": "websocket.close", "code": 4401, "reason": "a word of the server's"})
        await receive()

    async def cut_off(_receive, send):
        await send({"type": "websocket.accept"})
        raise asyncio.CancelledError

    async def never_accepted(_receive, send):
        await send({"type": "websocket.close", "code": 4403})

    connect(Page({"type": "websocket.disconnect", "code": 1006}), refused)
    close = of_ws(rows)["close"]
    assert close["close_code"] == 4401 and not {"first_frame_ms", "send_queue_max_bytes", "reason"} & close.keys()
    rows.clear()
    with pytest.raises(asyncio.CancelledError):
        connect(Page(), cut_off)
    assert "close_code" not in of_ws(rows)["close"] and [row["result"] for row in rows if row["kind"] == "work"] == ["cancelled"]
    rows.clear()
    connect(Page(), never_accepted)
    assert not of_ws(rows) and not request_profile._long
    assert [row["owner"] for row in rows if row["kind"] == "work"] == [f"{__name__}:handler"], "refused, and by whom is known"


def test_the_pool_jobs_of_a_connection_are_works_before_the_first_request(rows, monkeypatch):  # noqa: F811
    import anyio.to_thread
    # As in a new process: a test before this one may have measured a request.
    monkeypatch.setattr(anyio.to_thread, "run_sync", request_profile._plain_run_sync or anyio.to_thread.run_sync)
    monkeypatch.setattr(request_profile, "_anyio_measured", False)

    async def body(_receive, _send):
        await anyio.to_thread.run_sync(handler)
    connect(Page(), body)
    connection, = [row for row in rows if row.get("work_kind") == "task"]
    job, = [row for row in rows if row.get("work_kind") == "pool"]
    assert (job["owner"], job["parent_work"]) == (f"{__name__}:handler", connection["work"])


def test_the_cpu_and_the_waits_of_a_connection_are_its_own(rows):  # noqa: F811
    spent = []

    async def app(scope, receive, send):
        for _ in range(5):
            spent.append(burn(3))
            await asyncio.sleep(0)

    async def main():
        request_profile.follow_ultra_log(asyncio.get_running_loop())

        async def other():
            for _ in range(5):
                burn(10)
                await asyncio.sleep(0)
        await asyncio.gather(asyncio.create_task(profiled(app)({"type": "websocket"}, silent, silent)), asyncio.create_task(other()))

    asyncio.run(main())
    work, = [row for row in rows if row["kind"] == "work" and row["owner"] == request_profile.NO_HANDLER]
    assert work["thread_kind"] == "loop" and work["steps_count"] == 6
    if "cpu_ms" in work:        # not on Windows
        assert sum(spent) <= work["cpu_ms"] + 0.001 <= sum(spent) + 10


def test_a_connection_goes_on_unmeasured_when_the_log_is_switched_off(rows, clock, monkeypatch):  # noqa: F811
    async def body(receive, send):
        await send({"type": "websocket.accept"})
        monkeypatch.setattr(ultralog, "_recorder", None)
        await send({"type": "websocket.send", "bytes": b"1"})
        await receive()

    page = Page({"type": "websocket.disconnect"})
    connect(page, body)
    assert list(of_ws(rows)) == ["open"] and len(page.sent) == 2


def test_a_real_web_server_shows_how_much_waits_to_be_sent(rows):  # noqa: F811
    import uvicorn
    from websockets.asyncio.client import connect as dial

    async def app(scope, receive, send):
        await receive()
        await send({"type": "websocket.accept"})
        await send({"type": "websocket.send", "bytes": b"x" * 100})
        while (await receive())["type"] != "websocket.disconnect":
            pass

    async def main():
        server = uvicorn.Server(uvicorn.Config(profiled(app), host="127.0.0.1", port=0, lifespan="off", log_config=None))
        serving = asyncio.create_task(server.serve())
        for _ in range(2000):
            if server.started:
                break
            await asyncio.sleep(0.005)
        host, port = server.servers[0].sockets[0].getsockname()[:2]
        async with dial(f"ws://{host}:{port}/") as page:
            assert await page.recv() == b"x" * 100
        server.should_exit = True
        await serving

    asyncio.run(main())
    close = of_ws(rows)["close"]
    assert close["send_queue_max_bytes"] >= 0 and close["close_code"] == 1000 and close["bytes_out"] == 100


# ---------------------------------------------------------------- the real terminal


@pytest.fixture
def server(env, rows, monkeypatch):  # noqa: F811
    """The real server with the ultra-log on, its records in memory."""
    client, root, _work = env
    _on(client)
    monkeypatch.setattr(ultralog._recorder, "close", lambda: None, raising=False)

    async def follow():
        request_profile.ultra_log_switched()
        await asyncio.sleep(0)
    client.portal.call(follow)
    yield client, root
    monkeypatch.setattr(ultralog, "_recorder", None)
    client.portal.call(follow)


def test_a_page_with_an_old_token_opens_and_closes_without_output(server, rows):  # noqa: F811
    client, _root = server
    with client.websocket_connect("/ws/terminal/tprivate1?token=old-private-token&project=private-project") as page:
        assert page.receive()["code"] == 4401
    until(lambda: "close" in of_ws(rows))
    said = of_ws(rows)
    assert said.keys() == {"open", "close"} and said["close"]["close_code"] == 4401 and "first_frame_ms" not in said["close"]
    assert said["open"]["route"] == ROUTE and "private" not in json.dumps([row for row in rows if row["kind"] in ("ws", "work")])


@unix_pty
@_BOTH_KEEPS
def test_a_real_terminal_s_connection_from_the_open_to_the_close(server, rows, at_once, keep):  # noqa: F811
    client, _root = server
    assert client.post("/api/settings", json={"values": {"terminal.keep": keep}}).status_code == 200
    session = _open(client, title="private title")
    token = client.get("/api/terminal/state").json()["token"]
    with client.websocket_connect(f"/ws/terminal/{session['id']}?token={token}&project=alpha&cols=80&rows=24&input_ready=1") as page:
        page.send_json({"type": "input", "data": "echo private-$((6*7))\r", "typed": True})
        output = b""
        for _ in range(200):
            output += page.receive().get("bytes") or b""
            if b"private-42" in output:
                break
        assert b"private-42" in output
        meanwhile = told(rows)
        assert not {"_pump", "terminal_ws"} & meanwhile.keys(), "open by design, not hanging"
    until(lambda: "close" in of_ws(rows))
    said = of_ws(rows)
    assert said.keys() == {"open", "first_frame", "close"}
    close = said["close"]
    assert 0 < close["first_frame_ms"] == said["first_frame"]["first_frame_ms"] <= close["ms"]
    assert close["frames_out_count"] >= 2 and close["bytes_out"] >= len(output) and close["frames_in_count"] == 1 and close["bytes_in"] > 0
    assert "send_queue_max_bytes" not in close, "the test's web server has no such queue to show"
    recorder = ultralog.current_recorder()
    assert recorder is not None
    request_profile.write_slices(recorder, True)
    work = of([row for row in rows if row["kind"] == "work"], "terminal_ws")
    assert work["work"] == close["work"]
    # The reader of the terminal goes on for the next connection: it is no part of this one.
    assert not [row for row in rows if row["kind"] == "work" and row["owner"].endswith(":_pump") and "parent_work" in row]
    text = json.dumps([row for row in rows if row["kind"] in ("ws", "open_works", "work")])
    for private in (session["id"], token, "private", "alpha", str(_root)):
        assert private not in text, private


# ---------------------------------------------------------------- what the records hold, and who reads them


def test_a_record_holds_only_the_names_it_is_meant_to(rows, clock):  # noqa: F811
    lock = WorkLock("view")
    holder = holding("holder", lock)
    waiter = waiting("waiter", lock)
    clock.pass_ms(FROM_MS)
    told(rows)
    row, = [row for row in rows if row["kind"] == "open_works"]
    assert row.keys() == {"kind", "ts", "schema", "works", "works_cut_count"}
    for work in row["works"]:
        assert work.keys() <= {"work", "owner", "work_kind", "thread_kind", "age_ms", "cpu_ms", "waiting_kind", "waiting_on_work"}
        assert None not in work.values() and work["owner"].startswith("invented:")
    holder.end()
    waiter.end()


def test_nothing_of_it_runs_while_the_ultra_log_is_off(monkeypatch):
    def never(*_args, **_kwargs):
        raise AssertionError("the ultra-log is off")
    for name in ("_Connection", "write_open_works", "Counts"):
        monkeypatch.setattr(request_profile, name, never)
    given = []

    async def app(scope, receive, send):
        given.append((scope, receive, send, request_profile.counts.get()))
    scope = {"type": "websocket"}
    assert not ultralog.enabled()
    asyncio.run(profiled(app)(scope, silent, silent))
    assert given == [(scope, silent, silent, None)], "the app is called as it came, with nothing around it"
    lock = WorkLock("view")
    with lock:
        assert not lock.acquire(timeout=0.01)
    assert not request_profile._long


def test_the_index_and_the_age_guard_read_the_real_records(rows, clock, tmp_path):  # noqa: F811
    lock = WorkLock("view")
    stuck = holding("stuck", lock)
    waits, ends = waiting("waits", lock), Job("ends", lambda job: job.pause())
    assert ends.there.wait(10)
    clock.pass_ms(AGED_MS - 1000)
    told(rows)
    clock.pass_ms(4000)
    told(rows)
    clock.pass_ms(2000)
    ends.end()
    clock.pass_ms(3000)

    async def body(receive, send):
        await send({"type": "websocket.accept"})
        clock.pass_ms(700)
        await send({"type": "websocket.send", "bytes": b"123"})
        await send({"type": "websocket.close", "code": 4000})
    connect(Page(queues=(9,)), body)
    told(rows)

    root, path, data = tmp_path / "ultralog", tmp_path / "analytics/index.duckdb", tmp_path / "data"
    data.mkdir()
    write(root, 1, 11, [started(EPOCH), *rows])
    ultraindex.update(root, path)
    # 1000 s is where the clock of these tests begins.
    first = round((EPOCH + 1000 + (AGED_MS + 3000) / 1000) * 1e6)
    with ultraindex.fresh(root, path) as db:
        ultramarts.prepare(db, data, until_us=round((EPOCH + 5000) * 1e6))
        guard = next(mart for mart in ultramarts.GUARDS if mart.name == "age_guard")
        found = {row["owner_key"]: row for row in ultramarts.ask(db, guard)}
    assert {name: (row["works"], row["still_open"], row["waited_for_another"], row["oldest_s"], row["first_fired_us"]) for name, row in found.items()} == {
        "invented:stuck": (1, 1, 0, 68.7, first), "invented:waits": (1, 1, 1, 68.7, first), "invented:ends": (1, 0, 0, 63.0, first)}
    assert indexed(path, "SELECT count(*), count(DISTINCT at_us), min(works_cut_count), count(waiting_on_work_id) FROM open_works") == [(8, 3, 0, 3)]
    assert indexed(path, """SELECT w.owner, w.waiting_kind, h.owner FROM open_works w JOIN open_works h ON h.work_id=w.waiting_on_work_id AND h.at_us=w.at_us
        GROUP BY ALL""") == [("invented:waits", "lock", "invented:stuck")]
    assert indexed(path, """SELECT phase, s.route, first_frame_ms, s.ms, frames_out_count, bytes_out, frames_in_count, send_queue_max_bytes, close_code, e.owner
        FROM ws_events s JOIN work_events e USING (work_id) ORDER BY at_us, s.ms NULLS FIRST, s.first_frame_ms NULLS FIRST""") == [
        ("open", ROUTE, None, None, None, None, None, None, None, f"{__name__}:handler"),
        ("first_frame", ROUTE, 700.0, None, None, None, None, None, None, f"{__name__}:handler"),
        ("close", ROUTE, 700.0, 700.0, 1, 3, 0, 9, 4000, f"{__name__}:handler")]
    stuck.end()
    waits.end()
