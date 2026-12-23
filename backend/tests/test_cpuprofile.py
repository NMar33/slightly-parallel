"""What the ultra-log says about the server's CPU. Every load here is invented."""
from __future__ import annotations

import ast
import asyncio
import builtins
import importlib
import gc
import io
import itertools
import logging
import os
import subprocess
import sys
import threading
import time
import weakref
from concurrent.futures import ThreadPoolExecutor
from contextvars import Context, copy_context
from functools import partial
from pathlib import Path
from types import FrameType, SimpleNamespace

import pytest

from backend import cpuprofile, logbook, request_profile, ultralog

ME = __name__
clocks = pytest.mark.skipif(sys.platform != "linux", reason="needs a CPU clock per thread")


@pytest.fixture(autouse=True)
def one_record(monkeypatch):
    """One record per run, written at its end, however slow the machine is."""
    monkeypatch.setattr(cpuprofile, "CPU_EVERY_S", 3600.0)
    monkeypatch.setattr(cpuprofile, "REREAD_EVERY_S", 3600.0)
    monkeypatch.setattr(cpuprofile, "_warned", {})


def spend(cpu_s: float) -> None:
    """Use this much of the thread's own CPU, however long the machine takes."""
    end = time.thread_time() + cpu_s
    while time.thread_time() < end:
        sum(i * i for i in range(500))


def burn_in_thread() -> None:
    spend(0.6)


def records(root: Path, kind: str) -> list[dict]:
    return [row for row in ultralog.read(root) if row["kind"] == kind]


def in_thread(target, *args) -> None:
    thread = threading.Thread(target=target, args=args, name="invented-worker")
    thread.start()
    thread.join()


def wait_for(ready) -> None:
    deadline = time.monotonic() + 30
    while not ready():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def sampler_threads() -> list[str]:
    return [t.name for t in threading.enumerate() if t.name == "sp-cpuprofile"]


@pytest.fixture
def client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from backend.server import create_app

    monkeypatch.setenv("SP_LOG_DIR", str(tmp_path / "logs"))
    with TestClient(create_app(data_root=tmp_path / "data", watch=False, run_monitor=False)) as opened:
        yield opened


def test_nothing_runs_while_the_ultra_log_is_off(tmp_path, client):
    assert client.get("/api/tasks").is_success
    assert not sampler_threads() and not cpuprofile._open_requests
    assert builtins.open is io.open and builtins.open is not cpuprofile._counted_open
    assert not (tmp_path / "logs" / "ultralog").exists()


def test_the_switch_at_run_time_starts_the_thread_and_puts_open_back(tmp_path, client):
    before = builtins.open
    assert client.post("/api/settings", json={"values": {ultralog.KEY: True}}).is_success
    assert sampler_threads() and builtins.open is io.open is cpuprofile._counted_open
    assert client.post("/api/settings", json={"values": {ultralog.KEY: False}}).is_success
    assert not sampler_threads() and builtins.open is before and io.open is before
    written = len(records(tmp_path / "logs" / "ultralog", "cpu"))
    assert written
    assert client.get("/api/tasks").is_success
    assert len(records(tmp_path / "logs" / "ultralog", "cpu")) == written


@clocks
def test_the_function_that_burns_cpu_in_a_thread_is_the_first_owner(tmp_path):
    with ultralog.Recorder(tmp_path) as recorder, ultralog.configured(recorder):
        in_thread(burn_in_thread)
    row, = records(tmp_path, "cpu")
    first = row["owners"][0]
    assert row["mode"] == "cpu" and first["owner"] == f"{ME}:burn_in_thread"
    assert first["cpu_ms"] >= 0.8 * row["attributed_cpu_ms"]
    assert first["calls_seen"] == first["calls_started"] == 1 and first["thread_root"]
    assert first["max_call_cpu_ms"] >= 0.8 * first["cpu_ms"]
    heaviest = [row["frames"][str(i)] for i in first["stacks"][0]["frames"]]
    assert heaviest[:2] == [f"{ME}:burn_in_thread", f"{ME}:spend"]
    assert row["threads"][0]["name"] == "invented-worker"


@clocks
def test_nearly_all_cpu_of_the_process_has_an_owner(tmp_path):
    def many_short_jobs() -> None:
        for _ in range(60):
            spend(0.01)
            time.sleep(0.001)

    with ultralog.Recorder(tmp_path) as recorder, ultralog.configured(recorder):
        threads = [threading.Thread(target=target) for target in (burn_in_thread, many_short_jobs)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    row, = records(tmp_path, "cpu")
    assert row["sampler_cpu_ms"] > 0
    assert row["attributed_cpu_ms"] >= 0.9 * (row["process_cpu_ms"] - row["sampler_cpu_ms"])
    assert row["attributed_cpu_ms"] == pytest.approx(sum(o["cpu_ms"] for o in row["owners"]), abs=1)
    assert row["ts"] > logbook.STARTED_AT, "the scale record's started_ts is older than any cpu record"
    assert row["samples"] > 0 and row["lag_ms"]["max"] >= row["lag_ms"]["p50"] >= 0


def test_a_request_without_an_answer_is_named_with_its_route(tmp_path, monkeypatch):
    monkeypatch.setattr(cpuprofile, "LONG_CALL_S", 0.0)
    monkeypatch.setattr(cpuprofile, "CPU_EVERY_S", 0.05)
    store = SimpleNamespace(agent_snapshot=lambda: [], _rebuild_timings=None)
    owner = SimpleNamespace(state=SimpleNamespace(profile_requests=False, store=store))

    async def never_ready():
        pass

    async def app(scope, receive, send):
        scope.update(route=SimpleNamespace(path="/test/{thing}"), endpoint=never_ready)
        await asyncio.to_thread(wait_for, lambda: any(r["requests_open"] for r in records(tmp_path, "cpu")))
        await send({"type": "http.response.start", "status": 200, "headers": []})
        seen = len(records(tmp_path, "cpu"))
        await asyncio.to_thread(wait_for, lambda: len(records(tmp_path, "cpu")) > seen + 2)
        await send({"type": "http.response.body", "body": b""})

    async def transport(_message):
        pass

    with ultralog.Recorder(tmp_path) as recorder, ultralog.configured(recorder):
        scope = {"type": "http", "method": "GET", "path": "/test/private-value"}
        asyncio.run(request_profile.RequestProfile(app, owner=owner)(scope, None, transport))
    name = f"{ME}:test_a_request_without_an_answer_is_named_with_its_route.<locals>.never_ready"
    rows = records(tmp_path, "cpu")
    named = [r for row in rows for r in row["requests_open"]]
    assert named and {(r["route"], r["endpoint"]) for r in named} == {("/test/{thing}", name)}
    assert not rows[-1]["requests_open"], "an answered request is not waiting"
    assert records(tmp_path, "request")[0]["endpoint"] == name
    assert "private-value" not in str(rows)


def read_it(path: Path) -> None:
    path.read_text(encoding="utf-8")


def read_it_again(path: Path) -> None:
    path.read_text(encoding="utf-8")


def test_a_file_read_again_unchanged_is_counted_for_the_second_reader(tmp_path):
    same = tmp_path / "invented-0123abcd.json"
    changed = tmp_path / "changed.json"
    same.write_text("invented", encoding="utf-8")
    changed.write_text("one", encoding="utf-8")
    root = tmp_path / "log"
    with ultralog.Recorder(root) as recorder, ultralog.configured(recorder):
        for path in (same, changed):
            in_thread(read_it, path)
        changed.write_text("another", encoding="utf-8")
        for path in (same, changed):
            in_thread(read_it_again, path)
    row, = records(root, "reread")
    assert row["owners"] == [{"owner": f"{ME}:read_it_again", "file": "*.json", "files": 1, "opens": 2,
                              "unchanged_opens": 1, "unchanged_bytes": len("invented")}]
    assert str(tmp_path) not in str(row)


def test_no_reread_record_when_nothing_was_read_again(tmp_path):
    lock = tmp_path / "invented.lock"
    root = tmp_path / "log"
    with ultralog.Recorder(root) as recorder, ultralog.configured(recorder):
        for _ in range(2):
            with open(lock, "a", encoding="utf-8"):
                pass
    assert not records(root, "reread")


def decorated(fn):
    return ultralog.measured("loop", "invented")(fn)


@decorated
def measured_job() -> None:
    spend(0.3)


@clocks
def test_a_wrapper_is_not_the_owner_and_the_loop_record_joins_on_the_same_name(tmp_path):
    with ultralog.Recorder(tmp_path) as recorder, ultralog.configured(recorder):
        in_thread(measured_job)
    row, = records(tmp_path, "cpu")
    loop, = records(tmp_path, "loop")
    first = row["owners"][0]
    assert first["owner"] == loop["endpoint"] == f"{ME}:measured_job" and not first["thread_root"]


@clocks
def test_a_measured_round_owns_its_cpu_and_the_loop_around_it_only_the_rest(tmp_path):
    def background_loop() -> None:
        for _ in range(3):
            measured_job()
            spend(0.2)

    with ultralog.Recorder(tmp_path) as recorder, ultralog.configured(recorder):
        in_thread(background_loop)
    row, = records(tmp_path, "cpu")
    owners = {o["owner"]: o for o in row["owners"]}
    rounds, around = owners[f"{ME}:measured_job"], next(o for name, o in owners.items() if name.endswith(".background_loop"))
    assert {r["endpoint"] for r in records(tmp_path, "loop")} == {f"{ME}:measured_job"}
    assert (rounds["calls_started"], rounds["thread_root"]) == (3, False)
    assert (around["calls_started"], around["thread_root"]) == (1, True)
    assert rounds["cpu_ms"] > around["cpu_ms"] > 0


def test_a_request_without_a_handler_says_so(tmp_path):
    store = SimpleNamespace(agent_snapshot=lambda: [], _rebuild_timings=None)
    owner = SimpleNamespace(state=SimpleNamespace(profile_requests=False, store=store))

    async def app(_scope, _receive, send):
        await send({"type": "http.response.start", "status": 404, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def transport(_message):
        pass

    with ultralog.Recorder(tmp_path) as recorder, ultralog.configured(recorder):
        asyncio.run(request_profile.RequestProfile(app, owner=owner)({"type": "http", "method": "GET"}, None, transport))
    assert records(tmp_path, "request")[0]["endpoint"] == "(no handler)"


def test_the_first_scale_record_comes_at_start_and_every_cpu_record_names_the_same_run(tmp_path):
    from backend import server
    from backend.db import ViewStore

    app = SimpleNamespace(state=SimpleNamespace(store=ViewStore(tmp_path / "data")))

    async def first_round():
        loop = asyncio.create_task(server._memory_loop(app))
        await asyncio.to_thread(wait_for, lambda: records(tmp_path / "log", "scale"))
        loop.cancel()

    with ultralog.Recorder(tmp_path / "log") as recorder, ultralog.configured(recorder):
        asyncio.run(first_round())
    scale = records(tmp_path / "log", "scale")[0]
    cpu = records(tmp_path / "log", "cpu")[-1]
    assert (cpu["version"], cpu["started_ts"]) == (scale["version"], scale["started_ts"])


@clocks
def test_the_route_handler_pays_for_its_work_on_the_loop_and_in_worker_threads(tmp_path):
    from fastapi.testclient import TestClient
    from backend.server import create_app

    app = create_app(data_root=tmp_path / "data", watch=False, run_monitor=False)

    def helper():
        spend(0.2)

    @app.get("/test/plain")
    def plain():
        spend(0.2)

    @app.get("/test/on-loop")
    async def on_loop():
        spend(0.2)

    @app.get("/test/in-pool")
    async def in_pool():
        await asyncio.to_thread(helper)

    @app.get("/test/in-timed-worker")
    async def in_timed_worker():
        await request_profile.timed_worker(helper)

    # The SPA fallback matches every page when frontend/dist is present.
    routes = app.router.routes
    routes[:] = [*routes[-4:], *routes[:-4]]
    root = tmp_path / "log"
    with TestClient(app) as client, ultralog.Recorder(root) as recorder, ultralog.configured(recorder):
        for path in ("plain", "on-loop", "in-pool", "in-timed-worker"):
            assert client.get(f"/test/{path}").status_code == 200
    row, = records(root, "cpu")
    owners = {o["owner"]: o for o in row["owners"]}
    prefix = f"{ME}:test_the_route_handler_pays_for_its_work_on_the_loop_and_in_worker_threads.<locals>."
    joined = {r["route"]: r["endpoint"] for r in records(root, "request")}
    for route, fn in (("plain", plain), ("on-loop", on_loop), ("in-pool", in_pool), ("in-timed-worker", in_timed_worker)):
        assert joined[f"/test/{route}"] == prefix + fn.__name__
        # Its 200 ms and what the framework spent on the same request, one call.
        assert owners[prefix + fn.__name__]["cpu_ms"] >= 150
        assert owners[prefix + fn.__name__]["calls_seen"] == 1
        assert not owners[prefix + fn.__name__]["thread_root"]
    assert prefix + "helper" not in owners
    assert not [name for name in owners if "Middleware" in name or "OwnPagesOnly" in name or "RequestProfile" in name]


def test_a_call_that_lasts_is_running(tmp_path, monkeypatch):
    monkeypatch.setattr(cpuprofile, "LONG_CALL_S", 0.0)
    monkeypatch.setattr(cpuprofile, "CPU_EVERY_S", 0.05)
    done = threading.Event()

    def waits() -> None:
        done.wait(30)

    with ultralog.Recorder(tmp_path) as recorder, ultralog.configured(recorder):
        thread = threading.Thread(target=waits, name="invented-worker")
        thread.start()
        try:
            wait_for(lambda: any(r["thread"] == "invented-worker" for row in records(tmp_path, "cpu") for r in row["running"]))
        finally:
            done.set()
            thread.join()
    found = next(r for row in records(tmp_path, "cpu") for r in row["running"] if r["thread"] == "invented-worker")
    assert found["owner"] == f"{ME}:test_a_call_that_lasts_is_running.<locals>.waits"
    assert found["age_s"] >= 0 and found["thread_root"]


@clocks
def test_a_call_longer_than_a_record_starts_once_and_keeps_its_cpu(tmp_path, monkeypatch):
    monkeypatch.setattr(cpuprofile, "LONG_CALL_S", 0.0)
    monkeypatch.setattr(cpuprofile, "CPU_EVERY_S", 0.1)
    with ultralog.Recorder(tmp_path) as recorder, ultralog.configured(recorder):
        in_thread(burn_in_thread)
    name = f"{ME}:burn_in_thread"
    mine = [o for row in records(tmp_path, "cpu") for o in row["owners"] if o["owner"] == name]
    assert len(mine) > 1 and sum(o["calls_started"] for o in mine) == 1 and all(o["calls_seen"] == 1 for o in mine)
    # One call: its share of each record is that record's, its total keeps growing.
    assert all(o["max_call_span_cpu_ms"] == pytest.approx(o["cpu_ms"], abs=1) for o in mine)
    assert mine[-1]["max_call_span_cpu_ms"] < mine[-1]["max_call_cpu_ms"]
    assert mine[-1]["max_call_cpu_ms"] == pytest.approx(sum(o["cpu_ms"] for o in mine), abs=1)
    running = [r["cpu_ms"] for row in records(tmp_path, "cpu") for r in row["running"] if r["owner"] == name]
    assert running == sorted(running) and running[-1] > mine[0]["cpu_ms"]


@clocks
def test_a_timer_and_a_pool_job_are_not_their_threads_own_function(tmp_path):
    def job() -> None:
        spend(0.2)

    def by_timer() -> None:
        spend(0.2)

    with ultralog.Recorder(tmp_path) as recorder, ultralog.configured(recorder):
        timer = threading.Timer(0, by_timer)
        timer.start()
        with ThreadPoolExecutor(1) as pool:
            pool.submit(job).result()
        timer.join()
    row, = records(tmp_path, "cpu")
    owners = {o["owner"].rpartition(".")[2]: o for o in row["owners"]}
    assert not owners["job"]["thread_root"] and not owners["by_timer"]["thread_root"]


def test_without_thread_clocks_the_moving_threads_share_the_cpu(tmp_path, monkeypatch):
    monkeypatch.setattr(cpuprofile, "_has_thread_clocks", lambda: False)
    with ultralog.Recorder(tmp_path) as recorder, ultralog.configured(recorder):
        in_thread(burn_in_thread)
    row, = records(tmp_path, "cpu")
    assert row["mode"] == "count" and row["owners"][0]["owner"] == f"{ME}:burn_in_thread"
    assert 0 < row["attributed_cpu_ms"] <= row["process_cpu_ms"] + 1


def test_the_scale_record_counts_the_data_and_its_changes(tmp_path):
    from backend import __version__
    from backend.db import ViewStore

    chats = tmp_path / "projects" / "invented" / "chats"
    for name, text in (("cc-00000001", "short"), ("cc-00000002", "a longer chat")):
        (chats / name).mkdir(parents=True)
        (chats / name / "meta.json").write_text(f'{{"agent_id": "{name}", "project": "invented"}}', encoding="utf-8")
        (chats / name / "chat.md").write_text(text, encoding="utf-8")
    store = ViewStore(tmp_path)
    scale = cpuprofile.Scale()
    first = scale.sample(store)
    assert first["version"].startswith(__version__) and "started_ts" not in first
    assert (first["projects"], first["chats"], first["tabs"]) == (1, 2, 0)
    assert (first["chat_bytes_total"], first["chat_bytes_max"]) == (18, 13)
    assert first["writes"] >= 1 and first["span_s"] > 0
    second = scale.sample(store)
    assert second["writes"] == 0 and 0 <= second["span_s"] <= first["span_s"]
    (chats / "cc-00000001" / "chat.md").write_text("changed now", encoding="utf-8")
    store.rebuild()
    after = scale.sample(store)
    assert after["writes"] == 1 and after["chat_bytes_total"] == 24


def test_every_wrapper_named_in_the_module_exists():
    for name in cpuprofile._WRAPPERS:
        module, _, function = name.partition(":")
        tree = ast.parse(Path(importlib.import_module(module).__file__).read_text(encoding="utf-8"))
        nodes = tree.body
        for part in function.split(".<locals>."):
            node = next(n for n in nodes if isinstance(n, ast.FunctionDef) and n.name == part)
            nodes = node.body


def test_every_thread_of_the_server_has_a_name():
    package = Path(cpuprofile.__file__).parent
    unnamed = []
    for path in package.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and ast.unparse(node.func) in ("threading.Thread", "Thread") \
                    and not any(k.arg == "name" for k in node.keywords):
                unnamed.append(f"{path.relative_to(package)}:{node.lineno}")
    assert not unnamed


@clocks
def test_the_clock_of_an_ended_thread_is_refused():
    """The kernel says so; asking the thread library about an ended thread can crash the process."""
    ids: list[int] = []
    in_thread(lambda: ids.append(threading.get_native_id()))
    wait_for(lambda: cpuprofile.Sampler._read(cpuprofile._thread_clock(ids[0])) is None)


@clocks
def test_cpu_of_native_threads_is_reported_as_unattributed(tmp_path):
    import duckdb

    con = duckdb.connect()
    con.execute("SET threads TO 4")
    con.execute("CREATE TABLE invented AS SELECT range AS i FROM range(2000000)")

    def ask() -> None:
        until = time.process_time() + 1.0
        while time.process_time() < until:
            con.execute("SELECT sum(sin(i) * cos(i)) FROM invented").fetchall()

    with ultralog.Recorder(tmp_path) as recorder, ultralog.configured(recorder):
        in_thread(ask)
    row, = records(tmp_path, "cpu")
    gap = row["process_cpu_ms"] - row["attributed_cpu_ms"] - row["sampler_cpu_ms"]
    assert row["unattributed_cpu_ms"] == pytest.approx(gap, abs=1)
    assert row["unattributed_cpu_ms"] > 0.2 * row["process_cpu_ms"]


def refuse_to_start(monkeypatch) -> None:
    begin = threading.Thread.start

    def refused(self):
        if self.name == "sp-cpuprofile":
            raise RuntimeError("can't start new thread")
        begin(self)

    monkeypatch.setattr(threading.Thread, "start", refused)


def test_the_ultra_log_goes_on_when_the_sampler_cannot_start(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(ultralog, "directory", lambda: tmp_path)
    before = builtins.open
    with monkeypatch.context() as broken:
        refuse_to_start(broken)
        ultralog.configure(True)
        assert ultralog.enabled() and builtins.open is before and io.open is before
        ultralog.emit("invented")
    warned = [r for r in caplog.records if r.name == "sp.cpuprofile"]
    assert len(warned) == 1 and warned[0].levelno == logging.WARNING
    ultralog.configure(False)
    assert not ultralog.enabled() and records(tmp_path, "invented")
    try:
        ultralog.configure(True)
        assert sampler_threads(), "the next switch starts it"
    finally:
        ultralog.configure(False)
    assert not sampler_threads() and builtins.open is before


def test_a_sampler_that_fails_to_stop_does_not_keep_the_ultra_log_on(tmp_path, monkeypatch):
    before = builtins.open
    stop = cpuprofile.Sampler.stop

    def fails(self):
        stop(self)
        raise RuntimeError("invented")

    monkeypatch.setattr(cpuprofile.Sampler, "stop", fails)
    with ultralog.Recorder(tmp_path) as recorder, ultralog.configured(recorder):
        assert ultralog.enabled()
    assert not ultralog.enabled() and builtins.open is before
    assert cpuprofile._sampler is None and cpuprofile._opens is None


def test_open_never_calls_itself_when_patches_are_undone_out_of_order(tmp_path, monkeypatch):
    path = tmp_path / "invented.txt"
    path.write_text("invented", encoding="utf-8")
    built_in = builtins.open
    monkeypatch.setattr(builtins, "open", built_in)     # both put back whatever happens below
    monkeypatch.setattr(io, "open", built_in)

    cpuprofile.start(lambda *_a, **_k: None)
    try:
        ours = builtins.open

        def another(*args, **kwargs):
            return ours(*args, **kwargs)

        builtins.open = io.open = another
    finally:
        cpuprofile.stop()
    assert builtins.open is another and io.open is another, "another's patch is not ours to undo"
    assert path.read_text(encoding="utf-8") == "invented"
    builtins.open = io.open = ours      # the other one puts back what it found
    assert path.read_text(encoding="utf-8") == "invented"
    cpuprofile.start(lambda *_a, **_k: None)
    try:
        assert path.read_text(encoding="utf-8") == "invented"
    finally:
        cpuprofile.stop()
    assert builtins.open is built_in and io.open is built_in


def test_open_kept_as_a_class_attribute_is_not_a_method(tmp_path):
    path = tmp_path / "invented.txt"
    path.write_text("invented", encoding="utf-8")
    with ultralog.Recorder(tmp_path / "log") as recorder, ultralog.configured(recorder):
        class Reader:
            opener = open

        with Reader().opener(path, encoding="utf-8") as stream:
            assert stream.read() == "invented"


def test_a_record_that_cannot_be_written_is_not_tried_at_every_sample(monkeypatch, caplog):
    monkeypatch.setattr(cpuprofile, "CPU_EVERY_S", 0.2)
    tried: list[float] = []

    def refuse(_kind, **_fields):
        tried.append(time.monotonic())
        raise ValueError("invented")

    cpuprofile.start(refuse)
    sampler = cpuprofile._sampler
    try:
        wait_for(lambda: len(tried) >= 4)
    finally:
        cpuprofile.stop()
    # The last one is written on stop, whenever that comes.
    assert all(b - a >= 0.15 for a, b in zip(tried[:-1], tried[1:-1]))
    assert not sampler._owners and not sampler._spent and not sampler._names
    assert len([r for r in caplog.records if r.name == "sp.cpuprofile"]) == 1


@pytest.mark.skipif(not hasattr(os, "fork"), reason="no fork on this system")
@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_a_forked_child_can_open_files_whoever_held_the_lock(tmp_path):
    path = tmp_path / "invented.txt"
    path.write_text("invented", encoding="utf-8")
    held, release = threading.Event(), threading.Event()

    def hold(lock) -> None:
        with lock:
            held.set()
            release.wait(30)

    with ultralog.Recorder(tmp_path / "log") as recorder, ultralog.configured(recorder):
        holder = threading.Thread(target=hold, args=(cpuprofile._opens._lock,), name="invented-holder")
        holder.start()
        held.wait(30)
        child = os.fork()
        if not child:
            try:
                open(path, encoding="utf-8").close()
                os._exit(0)
            finally:
                os._exit(1)
        ended: list[int] = []

        def finished() -> bool:
            pid, status = os.waitpid(child, os.WNOHANG)
            ended.extend([status] if pid else [])
            return bool(ended)

        try:
            wait_for(finished)
        finally:
            release.set()
            holder.join()
            if not ended:
                os.kill(child, 9)
                os.waitpid(child, 0)
    assert ended == [0]


def test_a_task_that_outlives_its_request_does_not_keep_the_headers():
    class Scope(dict):
        pass

    async def handler() -> None:
        pass

    async def request():
        scope = Scope(type="http", headers=[(b"cookie", b"invented")], endpoint=handler,
                      route=SimpleNamespace(path="/test/task"))
        with cpuprofile.tracked(scope) as opened:
            task = asyncio.create_task(asyncio.sleep(30))
        return weakref.ref(scope), task, opened

    async def main():
        scope, task, opened = await asyncio.create_task(request())
        await asyncio.sleep(0)
        gc.collect()
        try:
            assert scope() is None
            assert opened.label.endswith(".handler") and opened.route == "/test/task"
        finally:
            task.cancel()

    asyncio.run(main())


def test_only_the_file_names_of_the_store_and_of_git_are_written(tmp_path):
    names = ["Letter to an Invented Person.md", "ses_3fKjQ9xYzT7mNpLw.json", "2612-01-client-invented.PDF",
             "invented-project.not an extension", "x.0123abcd", "HEAD", "packed-refs", "Config", "no-extension", "meta.json", "tasks.csv", "sessions.json"]
    for name in names:
        (tmp_path / name).write_text("invented", encoding="utf-8")

    def read_all() -> None:
        for name in names * 2:
            read_it(tmp_path / name)

    with ultralog.Recorder(tmp_path / "log") as recorder, ultralog.configured(recorder):
        in_thread(read_all)
    row, = records(tmp_path / "log", "reread")
    assert {o["file"]: o["unchanged_opens"] for o in row["owners"]} == {
        "*.md": 1, "*.json": 1, "*": 5, "HEAD": 1, "packed-refs": 1, "meta.json": 1, "tasks.csv": 1, "sessions.json": 1}


def test_empty_files_and_files_without_a_size_are_not_rereads(tmp_path):
    empty = tmp_path / "empty.json"
    empty.touch()
    paths = [empty, *(p for p in (Path("/proc/self/stat"), Path(os.devnull)) if p.exists())]

    def read_all() -> None:
        for path in paths * 2:
            read_it(path)

    with ultralog.Recorder(tmp_path / "log") as recorder, ultralog.configured(recorder):
        in_thread(read_all)
    assert not records(tmp_path / "log", "reread")


def test_a_file_of_the_same_size_with_a_new_time_is_not_unchanged(tmp_path):
    path = tmp_path / "meta.json"
    path.write_text("one", encoding="utf-8")
    os.utime(path, ns=(1_000_000_000, 1_000_000_000))
    with ultralog.Recorder(tmp_path / "log") as recorder, ultralog.configured(recorder):
        read_it(path)
        path.write_text("two", encoding="utf-8")
        os.utime(path, ns=(2_000_000_000, 2_000_000_000))
        read_it(path)
    assert not records(tmp_path / "log", "reread")


@pytest.fixture
def held_clock(monkeypatch):
    """The module's monotonic clock, moved by hand."""
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(cpuprofile, "time", SimpleNamespace(**{**vars(time), "monotonic": lambda: clock.now}))
    return clock


def test_a_request_is_named_after_five_seconds_and_not_before(held_clock):
    out: list[dict] = []
    sampler = cpuprofile.Sampler(lambda _kind, **fields: out.append(fields), cpuprofile.OpenCounter())

    def scope(path: str) -> dict:
        return {"type": "http", "route": SimpleNamespace(path=path)}

    with cpuprofile.tracked(scope("/test/older")):
        held_clock.now = 102.0
        with cpuprofile.tracked(scope("/test/younger")):
            held_clock.now = 106.0
            sampler._write_cpu()
    assert [(r["route"], r["age_s"]) for r in out[0]["requests_open"]] == [("/test/older", 6.0)]


def test_a_record_has_a_largest_size(held_clock, monkeypatch):
    out: list[dict] = []
    sampler = cpuprofile.Sampler(lambda _kind, **fields: out.append(fields), cpuprofile.OpenCounter())
    for i in range(1, 101):
        row = sampler._owners[f"invented:f{i}"] = cpuprofile._Owner()
        row.cpu_ns = i * 1_000_000
        sampler._spent[f"invented-{i}"] = i * 1_000_000
    monkeypatch.setattr(sampler, "_disk_moved", lambda: None)
    running = [{"owner": f"invented:f{i}"} for i in range(100)]
    monkeypatch.setattr(sampler, "_look_for_long_calls", lambda: running)
    for i in range(100):
        held_clock.now = 100.0 + i / 100
        request = cpuprofile.OpenRequest({"route": SimpleNamespace(path=f"/test/{i}")})
        monkeypatch.setitem(cpuprofile._open_requests, i, request)
    held_clock.now = 200.0
    sampler._write_cpu()
    record, = out
    assert [o["owner"] for o in record["owners"]] == [f"invented:f{i}" for i in range(100, 60, -1)]
    assert record["other_cpu_ms"] == sum(range(1, 101)) == record["attributed_cpu_ms"]     # these have no stacks
    threads = [(t["name"], t["cpu_ms"]) for t in record["threads"]]
    assert len(threads) == 20 and threads[0] == ("invented-100", 100.0)
    assert threads[-1] == ("(other)", sum(range(1, 82)))
    assert record["running"] == running[:50] and record["running_cut"] == 50
    assert [r["route"] for r in record["requests_open"]] == [f"/test/{i}" for i in range(50)]


def test_a_row_says_how_many_files_stand_behind_it_and_which_run_it_is_from(tmp_path):
    for i in range(3):
        (tmp_path / f"invented-{i}.json").write_text("invented", encoding="utf-8")

    def many_files() -> None:
        for i in (0, 1, 2) * 2:
            read_it(tmp_path / f"invented-{i}.json")

    def one_file() -> None:
        for _ in range(3):
            read_it(tmp_path / "invented-0.json")

    for work, files in ((many_files, 3), (one_file, 1)):
        root = tmp_path / work.__name__
        with ultralog.Recorder(root) as recorder, ultralog.configured(recorder):
            in_thread(work)
        row, = records(root, "reread")
        cpu, = records(root, "cpu")
        assert [(o["files"], o["unchanged_opens"]) for o in row["owners"]] == [(files, 3 if files == 3 else 2)]
        assert (row["version"], row["started_ts"]) == (cpu["version"], cpu["started_ts"])
        assert cpu["switch_interval_ms"] == pytest.approx(1000 * sys.getswitchinterval()) and cpu["running_cut"] == 0


def test_running_names_requests_and_jobs_before_endless_loops(monkeypatch):
    monkeypatch.setattr(cpuprofile, "LONG_CALL_S", -1.0)
    sampler = cpuprofile.Sampler(lambda *_a, **_k: None, cpuprofile.OpenCounter())
    calls = {}
    for name, root, cpu_ms in (("loop", True, 900), ("cheap job", False, 1), ("costly job", False, 50)):
        call = cpuprofile._Call(name, 0.0, thread_root=root)
        call.cpu_ns = cpu_ms * 1_000_000
        calls[name] = call
    done = threading.Event()
    threads = {name: threading.Thread(target=done.wait, args=(30,), name=name) for name in calls}
    for thread in threads.values():
        thread.start()
    sampler._look_up_threads()

    def identify(known, _frame):
        call = calls.get(known.thread.name)
        return frames_of((cpuprofile._OWN, "invented:f"))[1], "" if call is None else call.owner, 0, call

    monkeypatch.setattr(sampler, "_identify", identify)
    try:
        assert [r["owner"] for r in sampler._look_for_long_calls()] == ["costly job", "cheap job", "loop"]
    finally:
        done.set()
        for thread in threads.values():
            thread.join()


def said(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "sp.cpuprofile"]


def test_an_error_in_the_counter_is_said_once_and_without_the_path(tmp_path, monkeypatch, caplog):
    path = tmp_path / "invented.json"
    path.write_text("invented", encoding="utf-8")

    def fails(*_args):
        raise OSError(2, "invented", str(path))

    monkeypatch.setattr(cpuprofile.OpenCounter, "note", fails)
    cpuprofile.start(lambda *_a, **_k: None)
    try:
        for _ in range(3):
            read_it(path)
    finally:
        cpuprofile.stop()
    assert len(said(caplog)) == 1 and "FileNotFoundError" in said(caplog)[0]
    assert "invented" not in caplog.text


def test_another_patch_of_open_is_left_and_said(monkeypatch, caplog):
    def another(*args, **kwargs):
        return cpuprofile._built_in_open(*args, **kwargs)

    monkeypatch.setattr(builtins, "open", another)
    cpuprofile.start(lambda *_a, **_k: None)
    try:
        assert builtins.open is another
    finally:
        cpuprofile.stop()
    assert len(said(caplog)) == 1 and "not counted" in said(caplog)[0]


def test_a_thread_that_does_not_end_in_time_is_said(monkeypatch, caplog):
    release = threading.Event()
    monkeypatch.setattr(cpuprofile, "STOP_WAIT_S", 0.01)
    monkeypatch.setattr(cpuprofile.Sampler, "_run", lambda _self: release.wait(30))
    cpuprofile.start(lambda *_a, **_k: None)
    try:
        cpuprofile.stop()
    finally:
        release.set()
    assert said(caplog) == ["the CPU profile's thread did not end in time"]


def test_a_request_leaves_the_registry_even_when_its_context_is_gone():
    opened = cpuprofile.tracked({"type": "http"})
    request = Context().run(opened.__enter__)
    assert id(request) in cpuprofile._open_requests
    with pytest.raises(ValueError):
        opened.__exit__(None, None, None)
    assert id(request) not in cpuprofile._open_requests and request.closed


MB = 1024 * 1024
DISK_FIELDS = {"disk_read_bytes", "disk_write_bytes", "unattributed_read_bytes", "unattributed_write_bytes",
               "other_read_bytes", "other_write_bytes", "children_read_bytes", "children_write_bytes"}


def needs_a_disk(folder: Path) -> None:
    probe = cpuprofile._io_bytes(cpuprofile._PROCESS_IO)
    if probe is None:
        pytest.skip("the kernel counts no disk bytes here")
    (folder / "probe").write_bytes(os.urandom(MB))
    if cpuprofile._io_bytes(cpuprofile._PROCESS_IO)[1] - probe[1] < MB:
        pytest.skip("the temp folder is not on a disk")


def write_fifty_mb(path: Path) -> None:
    block = os.urandom(MB)
    with open(path, "wb") as stream:
        for _ in range(50):
            stream.write(block)
    spend(0.2)


def only_spend(_path: Path) -> None:
    spend(0.2)


def test_the_thread_and_the_owner_that_write_to_disk_are_named(tmp_path):
    needs_a_disk(tmp_path)
    worked, leave = threading.Barrier(3), threading.Event()

    def stay(work, path) -> None:
        work(path)
        worked.wait(60)
        leave.wait(60)      # the kernel forgets a thread's count when it ends

    threads = [threading.Thread(target=stay, args=(work, tmp_path / work.__name__), name=work.__name__)
               for work in (write_fifty_mb, only_spend)]
    try:
        with ultralog.Recorder(tmp_path / "log") as recorder, ultralog.configured(recorder):
            for thread in threads:
                thread.start()
            worked.wait(60)
    finally:
        leave.set()
        for thread in threads:
            thread.join()
    row, = records(tmp_path / "log", "cpu")
    by_thread = {t["name"]: t for t in row["threads"]}
    assert by_thread["write_fifty_mb"]["write_bytes"] >= 40 * MB
    assert by_thread["only_spend"]["write_bytes"] == 0
    # Both threads run the same target: their bytes are one owner's.
    owner = next(o for o in row["owners"] if o["owner"].endswith(".stay"))
    assert owner["write_bytes"] == by_thread["write_fifty_mb"]["write_bytes"]
    assert row["disk_write_bytes"] >= owner["write_bytes"] and DISK_FIELDS <= row.keys()
    assert row["disk_write_bytes"] == (
        sum(o["write_bytes"] for o in row["owners"]) + row["other_write_bytes"] + row["unattributed_write_bytes"])


def invented_disk(sampler, *steps) -> None:
    """The next reads of the disk counts, each {thread or native id: (read, written)} and the total."""
    reads = iter(steps)

    def read() -> None:
        tasks, total = next(reads)
        sampler._disk = ({getattr(t, "native_id", t): moved for t, moved in tasks.items()}, total)

    sampler._read_disk_and_memory = read
    read()
    sampler._begin_span()


def test_bytes_are_shared_by_cpu_and_the_rest_is_said(monkeypatch):
    out: list[dict] = []
    sampler = cpuprofile.Sampler(lambda _kind, **fields: out.append(fields), cpuprofile.OpenCounter())
    monkeypatch.setattr(sampler, "_look_for_long_calls", lambda: [])
    done = threading.Event()
    busy, idle = (threading.Thread(target=done.wait, args=(60,), name=name) for name in ("busy", "idle"))
    busy.start()
    idle.start()
    try:
        sampler._look_up_threads()
        invented_disk(sampler, ({busy: (100, 1000), idle: (0, 0), -1: (5, 5)}, (105, 1005)),
                      ({busy: (110, 1101), idle: (0, 7), -1: (6, 45)}, (126, 1165)))
        for owner, ns in (("invented:a", 3_000_000), ("invented:b", 1_000_000)):
            sampler._owners.setdefault(owner, cpuprofile._Owner()).cpu_ns += ns
            sampler._threads[busy.ident].owners[owner] += ns
        sampler._write_cpu()
    finally:
        done.set()
        busy.join()
        idle.join()
    row, = out
    owners = {o["owner"]: (o["read_bytes"], o["write_bytes"]) for o in row["owners"]}
    assert owners["invented:a"] == (7, 75) and owners["invented:b"] == (3, 26), "3 to 1, and nothing lost"
    threads = {t["name"]: (t["read_bytes"], t["write_bytes"]) for t in row["threads"]}
    assert threads == {"busy": (10, 101), "idle": (0, 7), "(native)": (1, 40)}
    assert (row["disk_read_bytes"], row["disk_write_bytes"]) == (11, 148)
    assert (row["unattributed_read_bytes"], row["unattributed_write_bytes"]) == (1, 47), "the idle and the native thread's"
    assert (row["children_read_bytes"], row["children_write_bytes"]) == (10, 12)


def test_a_writer_with_little_cpu_keeps_its_place_in_a_full_table():
    cpu = {f"invented:f{i}": 1000 - i for i in range(100)}
    kept = cpuprofile._heaviest(cpu, {"invented:f99": (0, 1), "invented:f0": (0, 0)}, 40)
    assert kept == [*(f"invented:f{i}" for i in range(39)), "invented:f99"]


@pytest.mark.parametrize("refused", ["every file", "the tasks' files"])
def test_disk_fields_are_absent_where_the_kernel_counts_nothing(tmp_path, monkeypatch, refused):
    read = cpuprofile._io_bytes
    monkeypatch.setattr(cpuprofile, "_io_bytes", lambda path: (
        None if refused == "every file" or path != cpuprofile._PROCESS_IO else read(path)))
    with ultralog.Recorder(tmp_path) as recorder, ultralog.configured(recorder):
        in_thread(burn_in_thread)
    row, = records(tmp_path, "cpu")
    assert not DISK_FIELDS & row.keys()
    assert row["owners"] and row["threads"]
    assert not [r for r in (*row["owners"], *row["threads"]) if "read_bytes" in r or "write_bytes" in r]


def test_memory_and_its_growth_are_in_the_record(tmp_path):
    with ultralog.Recorder(tmp_path) as recorder, ultralog.configured(recorder):
        held = bytearray(os.urandom(64 * MB))
    row, = records(tmp_path, "cpu")
    assert len(held) == 64 * MB and row["rss_bytes"] > 64 * MB
    assert 32 * MB < row["rss_delta_bytes"] < row["rss_bytes"]


def invented_handler() -> None:
    pass


def pool_stack(shape: str, context: Context) -> list[tuple[str, dict]]:
    """A pool thread's frames, outermost first, as each version names them."""
    call = partial(context.run, invented_handler)
    pool = "concurrent.futures.thread"
    return [("threading:Thread._bootstrap", {}), ("threading:Thread._bootstrap_inner", {}), *{
        "Python 3.11 to 3.13": [
            ("threading:Thread.run", {}), (f"{pool}:_worker", {}),
            (f"{pool}:_WorkItem.run", {"self": SimpleNamespace(fn=call, args=(), kwargs={})})],
        "Python 3.14": [
            ("threading:Thread.run", {}), (f"{pool}:_worker", {"ctx": SimpleNamespace(initializer=None)}),
            (f"{pool}:_WorkItem.run", {"self": SimpleNamespace(task=(call, (), {}))}),
            (f"{pool}:WorkerContext.run", {"self": SimpleNamespace(initializer=None), "fn": call, "args": ()})],
        "anyio": [("anyio._backends._asyncio:WorkerThread.run", {"context": context, "func": invented_handler})],
        "a pool of a later version": [("threading:Thread.run", {}), (f"{pool}:_Later.go", {"item": call})],
    }[shape]]


def owner_in(stack: list[tuple[str, dict]]) -> tuple[str, bool]:
    """Who owns a hand-made stack with a function of the program on top."""
    codes, frames = [], []
    for name, held in [*stack, ("backend.invented:helper", {}), ("json:dumps", {})]:
        module = name.partition(":")[0]
        kind = (cpuprofile._OWN if module.startswith("backend.") else
                cpuprofile._LIBRARY if module.startswith("anyio.") else cpuprofile._STANDARD)
        codes.append(SimpleNamespace(name=name, module=module, kind=kind))
        frames.append(SimpleNamespace(f_locals=dict(held), f_code=burn_in_thread.__code__))
    context, _job = cpuprofile._pool_job(frames, codes)
    request = cpuprofile._live(context.get(cpuprofile._request)) if context is not None else None
    owner, _start, found = cpuprofile._owner(frames, codes, request, on_loop=False)
    return owner, found


@pytest.mark.parametrize("shape", ["Python 3.11 to 3.13", "Python 3.14", "anyio"])
def test_a_pools_job_belongs_to_its_request_in_every_shape_of_the_pool(shape):
    with cpuprofile.tracked({"type": "http", "endpoint": invented_handler}):
        inside = copy_context()
        assert owner_in(pool_stack(shape, inside)) == (f"{ME}:invented_handler", True)
    assert owner_in(pool_stack(shape, Context())) == ("backend.invented:helper", True), "no request: the job itself"


def test_a_pool_of_an_unknown_shape_leaves_the_job_to_the_programs_first_function():
    with cpuprofile.tracked({"type": "http", "endpoint": invented_handler}):
        stack = pool_stack("a pool of a later version", copy_context())
        assert owner_in(stack) == ("backend.invented:helper", True)


def test_this_versions_pool_carries_the_request_to_its_job():
    """The real frames of whatever Python runs this."""
    at_work, leave = threading.Event(), threading.Event()
    idents: list[int] = []

    def job() -> None:
        idents.append(threading.get_ident())
        at_work.set()
        leave.wait(30)

    with cpuprofile.tracked({"type": "http", "endpoint": invented_handler}) as opened, ThreadPoolExecutor(1) as pool:
        pool.submit(partial(copy_context().run, job))
        try:
            assert at_work.wait(30)
            frames, codes = cpuprofile._walk(sys._current_frames()[idents[0]])
            context, _job = cpuprofile._pool_job(frames, codes)
            assert context is not None and context.get(cpuprofile._request) is opened
        finally:
            leave.set()


@clocks
def test_a_handler_pays_for_what_its_request_does_after_it_returned(tmp_path):
    """Rendering the answer, on the loop, with no frame of the handler left:
    only the task's context knows the request, on Python 3.11 too."""
    from fastapi.testclient import TestClient
    from starlette.responses import PlainTextResponse
    from backend.server import create_app

    class Rendered(PlainTextResponse):
        async def __call__(self, scope, receive, send) -> None:
            spend(0.2)
            await super().__call__(scope, receive, send)

    app = create_app(data_root=tmp_path / "data", watch=False, run_monitor=False)

    @app.get("/test/rendered")
    async def rendered():
        await asyncio.to_thread(spend, 0.2)
        return Rendered("invented")

    app.router.routes.insert(0, app.router.routes.pop())
    root = tmp_path / "log"
    with TestClient(app) as client, ultralog.Recorder(root) as recorder, ultralog.configured(recorder):
        assert client.get("/test/rendered").status_code == 200
    row, = records(root, "cpu")
    owner = next(o for o in row["owners"] if o["owner"].endswith(".rendered"))
    assert owner["cpu_ms"] >= 300 and owner["calls_seen"] == 1, "both halves, one call"


def test_a_tasks_own_context_is_found_on_every_version():
    async def child() -> None:
        await asyncio.sleep(30)

    async def main() -> None:
        with cpuprofile.tracked({"type": "http"}) as opened:
            task = asyncio.create_task(child())
        with cpuprofile.tracked({"type": "http"}):
            task.add_done_callback(lambda _task: None)      # holds another context
            await asyncio.sleep(0)
            held = next(c for c in gc.get_referents(task) if isinstance(c, Context))
            assert held.get(cpuprofile._request) is opened
            assert cpuprofile._task_context(task).get(cpuprofile._request) is opened
        task.cancel()

    asyncio.run(main())


@pytest.fixture
def without_clocks(monkeypatch):
    """A sampler that cannot ask threads for their CPU, over clocks moved by hand."""
    now = SimpleNamespace(process=0, own=0, wall=100.0)
    monkeypatch.setattr(cpuprofile, "time", SimpleNamespace(**{
        **vars(time), "monotonic": lambda: now.wall, "process_time_ns": lambda: now.process,
        "thread_time_ns": lambda: now.own}))
    sampler = cpuprofile.Sampler(lambda *_a, **_k: None, cpuprofile.OpenCounter(), by_clock=False)
    first, other = (SimpleNamespace(f_lasti=0) for _ in range(2))
    sampler._threads = {1: cpuprofile._Thread(None, None, 0), 2: cpuprofile._Thread(None, None, 0)}

    def look(process_ms: float, own_ms: float = 0, moved=()) -> dict[int, int]:
        now.process += int(process_ms * 1e6)
        now.own += int(own_ms * 1e6)
        now.wall += 0.02
        for frame in moved:
            frame.f_lasti += 1
        return sampler._spent_by_movement({1: first, 2: other}, me=0)

    look(0)
    return look, first, other


def test_without_clocks_native_cpu_is_not_given_to_the_thread_that_moves_next(without_clocks):
    look, first, _other = without_clocks
    for _ in range(3):
        assert not look(100), "nobody moved: native code or one long call"
    assert look(8, moved=[first]) == {1: 8_000_000}
    assert look(100, moved=[first])[1] == pytest.approx(20_000_000), "Python code uses one core at most"


def test_without_clocks_a_coarse_tick_makes_nothing_negative_or_too_large(without_clocks):
    look, first, other = without_clocks
    given = []
    # The sampler's 15.6 ms tick is seen before the process's own.
    for process, own in ((0, 15.625), (15.625, 0), (15.625, 0), (0, 15.625), (31.25, 0)):
        given += look(process, own, moved=[first, other]).values()
    assert min(given) >= 0
    assert 0 < sum(given) <= (62.5 - 31.25) * 1e6


def run_as_library(work, times: int) -> None:
    """Calls ``work`` the way a library's own thread calls back into the program."""
    source = "def run(work, times):\n    for _ in range(times):\n        work()\n"
    names: dict = {"__name__": "invented_library"}
    exec(compile(source, "/invented/site-packages/library.py", "exec"), names)
    names["run"](work, times)


@pytest.mark.parametrize("how", ["measured", "pool", "library"])
def test_two_calls_in_a_row_are_two_calls(monkeypatch, how):
    """The frame of the next call often has the address of the last one: here always."""
    rounds = 10
    monkeypatch.setattr(cpuprofile, "id", lambda thing: 1 if isinstance(thing, FrameType) else id(thing), raising=False)
    sampler = cpuprofile.Sampler(lambda *_a, **_k: None, cpuprofile.OpenCounter())
    monkeypatch.setattr(ultralog, "_recorder", SimpleNamespace(emit=lambda *_a, **_k: None))
    here, leave = threading.Semaphore(0), threading.Semaphore(0)
    idents: list[int] = []

    def work() -> None:
        idents.append(threading.get_ident())
        here.release()
        leave.acquire(timeout=30)

    measured = ultralog.measured("loop", "invented")(work)

    def in_pool() -> None:
        with ThreadPoolExecutor(1) as pool:
            for _ in range(rounds):
                pool.submit(work)

    target = {"measured": lambda: [measured() for _ in range(rounds)], "pool": in_pool,
              "library": lambda: None}[how]
    thread = (threading.Thread(target=run_as_library, args=(work, rounds)) if how == "library"
              else threading.Thread(target=target))
    if how == "library":        # nothing of the program may stand above the library
        monkeypatch.setattr(cpuprofile, "_WRAPPERS", cpuprofile._WRAPPERS | {f"{ME}:run_as_library"})
    thread.start()
    calls = []
    try:
        for _ in range(rounds):
            assert here.acquire(timeout=30)
            sampler._look_up_threads()
            sampler._look_for_long_calls()
            calls.append(sampler._threads[idents[-1]].call)
            sampler._look_for_long_calls()
            assert sampler._threads[idents[-1]].call is calls[-1], "one call seen twice is one"
            leave.release()
    finally:
        for _ in range(rounds):
            leave.release()
        thread.join()
    assert None not in calls and len({id(call) for call in calls}) == rounds


def test_what_child_processes_wrote_is_told_apart(tmp_path):
    needs_a_disk(tmp_path)
    write = "import os, sys; open(sys.argv[1], 'wb').write(os.urandom(8 << 20))"
    with ultralog.Recorder(tmp_path / "log") as recorder, ultralog.configured(recorder):
        subprocess.run([sys.executable, "-c", write, str(tmp_path / "child")], check=True)
    row, = records(tmp_path / "log", "cpu")
    assert row["children_write_bytes"] >= 8 * MB
    assert row["disk_write_bytes"] < MB and row["unattributed_write_bytes"] < MB


def test_a_system_library_without_these_calls_costs_only_the_disk_fields(tmp_path, monkeypatch):
    def missing(*_args):
        raise AttributeError("undefined symbol: open")

    monkeypatch.setattr(cpuprofile, "_io_bytes", missing)
    with ultralog.Recorder(tmp_path) as recorder, ultralog.configured(recorder):
        in_thread(burn_in_thread)
    row, = records(tmp_path, "cpu")
    assert row["owners"] and not DISK_FIELDS & row.keys()


@pytest.mark.parametrize("every_s", [0.0, 3600.0], ids=["the last look was written", "it was not"])
def test_a_stop_writes_the_last_look_once(monkeypatch, every_s):
    ticks = itertools.count(100.0, 0.001)
    monkeypatch.setattr(cpuprofile, "time", SimpleNamespace(**{
        **vars(time), "monotonic": lambda: next(ticks), "sleep": lambda _s: None}))
    monkeypatch.setattr(cpuprofile, "CPU_EVERY_S", every_s)
    out: list[dict] = []
    sampler = cpuprofile.Sampler(
        lambda kind, **fields: out.append(fields) if kind == "cpu" else None, cpuprofile.OpenCounter())
    stopped = iter([False, True])
    sampler._stop = SimpleNamespace(is_set=lambda: next(stopped))
    sampler._run()
    assert [row["samples"] for row in out] == [1]


def test_the_loop_of_an_ended_thread_is_forgotten():
    sampler = cpuprofile.Sampler(lambda *_a, **_k: None, cpuprofile.OpenCounter())
    idents: list[int] = []

    async def note() -> None:
        idents.append(threading.get_ident())
        cpuprofile._note_loop()

    in_thread(lambda: asyncio.run(note()))
    assert idents[0] in cpuprofile._loops
    sampler._look_for_long_calls()
    assert idents[0] not in cpuprofile._loops


@clocks
def test_short_work_of_a_thread_that_ended_is_not_lost():
    out: list[dict] = []
    sampler = cpuprofile.Sampler(lambda _kind, **fields: out.append(fields), cpuprofile.OpenCounter())
    with ThreadPoolExecutor(1, thread_name_prefix="invented-pool") as pool:
        pool.submit(spend, 0.05).result()

        def waiting() -> int:
            sampler._sample()
            return sum(t.waiting_ns for t in sampler._threads.values() if t.thread.name.startswith("invented-pool"))

        wait_for(waiting)
        ms = waiting() / 1e6
    sampler._write_cpu()
    assert ms >= 40 and sum(o["cpu_ms"] for o in out[0]["owners"]) >= ms - 1


def test_the_standard_library_is_told_by_name_and_generated_code_is_nobodys():
    def kind(module: str, file: str) -> int:
        code = burn_in_thread.__code__.replace(co_filename=file)
        return cpuprofile._Code(SimpleNamespace(f_code=code, f_globals={"__name__": module}), 1).kind

    assert kind("threading", "/invented/link/python/threading.py") == cpuprofile._STANDARD
    assert kind("concurrent.futures.thread", "/invented/link/python/thread.py") == cpuprofile._STANDARD
    assert kind("invented_program", "<string>") == cpuprofile._STANDARD
    assert kind("backend.invented", "<string>") == cpuprofile._STANDARD
    assert kind("backend.invented", "/invented/backend/invented.py") == cpuprofile._OWN


def test_opens_are_the_owners_own(tmp_path):
    path = tmp_path / "tasks.csv"

    def change(text: str, at: int) -> None:
        path.write_text(text, encoding="utf-8")
        os.utime(path, ns=(at, at))

    with ultralog.Recorder(tmp_path / "log") as recorder, ultralog.configured(recorder):
        change("one", 1_000_000_000)
        in_thread(read_it, path)            # the first open: nobody's reread
        change("another", 2_000_000_000)
        in_thread(read_it_again, path)      # opened again, but changed
        in_thread(read_it, path)            # unchanged
        with open(path, "r+", encoding="utf-8"):
            pass                            # to change it, not to read it again
    row, = records(tmp_path / "log", "reread")
    assert row["owners"] == [{"owner": f"{ME}:read_it", "file": "tasks.csv", "files": 1, "opens": 1,
                              "unchanged_opens": 1, "unchanged_bytes": len("another")}]


def frames_of(*kinds_and_names: tuple[int, str]):
    codes = [SimpleNamespace(kind=kind, name=name, module=name.partition(":")[0], number=number)
             for number, (kind, name) in enumerate(kinds_and_names)]
    return [SimpleNamespace(f_locals={}, f_code=burn_in_thread.__code__) for _ in codes], codes


def test_middleware_before_the_route_is_known_is_not_an_owner():
    c = cpuprofile
    frames, codes = frames_of(
        (c._LOOP, "asyncio.events:Handle._run"),
        (c._FRAMEWORK, "starlette.middleware.base:BaseHTTPMiddleware.__call__.<locals>.call_next.<locals>.coro"),
        (c._OWN, "backend.server:OwnPagesOnly.__call__"))
    assert c._owner(frames, codes, None, on_loop=True) == ("(no handler)", 1, False)


def test_a_loop_with_nothing_on_it_still_has_a_place_in_the_stack():
    c = cpuprofile
    frames, codes = frames_of((c._STANDARD, "threading:Thread.run"), (c._LOOP, "asyncio.runners:Runner.run"))
    request = c.OpenRequest({"endpoint": invented_handler})
    for of in (None, request):
        _name, start, _found = c._owner(frames, codes, of, on_loop=True)
        assert start == 1


def test_one_torn_look_does_not_restart_the_threads_own_call(monkeypatch):
    """The sampler can lose the interpreter lock while it walks a stack, and then miss a frame of it."""
    sampler = cpuprofile.Sampler(lambda *_a, **_k: None, cpuprofile.OpenCounter())
    known = cpuprofile._Thread(threading.Thread(name="invented"), None, 0)
    c, calls = cpuprofile, []
    for own in (["backend.invented:target", "backend.invented:step"], ["backend.invented:step"],
                ["backend.invented:target"]):
        stack = frames_of((c._STANDARD, "threading:Thread.run"), *((c._OWN, name) for name in own))
        monkeypatch.setattr(cpuprofile, "_walk", lambda _frame, stack=stack: stack)
        calls.append(sampler._identify(known, None)[3])
    assert calls[0] is calls[2] is not calls[1] and calls[0].thread_root


def test_a_measured_call_begins_when_its_clock_does(monkeypatch):
    sampler = cpuprofile.Sampler(lambda *_a, **_k: None, cpuprofile.OpenCounter())
    known = cpuprofile._Thread(threading.Thread(name="invented"), None, 0)
    c = cpuprofile
    for held, owner, begun in (({}, "backend.invented:loop", True), ({"endpoint": "backend.invented:job"}, "backend.invented:job", False),
                               ({"endpoint": "backend.invented:job", "start": 1.5}, "backend.invented:job", True)):
        frames, codes = frames_of((c._STANDARD, "threading:Thread.run"), (c._OWN, "backend.invented:loop"),
                                  (c._WRAPPER, c._MEASURED))
        frames[-1] = SimpleNamespace(f_locals=dict(held), f_code=burn_in_thread.__code__)
        monkeypatch.setattr(cpuprofile, "_walk", lambda _frame, stack=(frames, codes): stack)
        _codes, name, _start, call = sampler._identify(known, None)
        assert name == owner and (call is not None) == begun


def test_a_look_that_lost_the_outer_frames_is_nobodys_call(monkeypatch):
    sampler = cpuprofile.Sampler(lambda *_a, **_k: None, cpuprofile.OpenCounter())
    known = cpuprofile._Thread(threading.Thread(name="invented"), None, 0)
    c = cpuprofile
    looks = iter([frames_of((c._OWN, "backend.invented:target.<locals>.<genexpr>")),
                  frames_of((c._STANDARD, "threading:Thread.run"), (c._OWN, "backend.invented:target"))])
    monkeypatch.setattr(cpuprofile, "_walk", lambda _frame: next(looks))
    for _ in range(2):
        sampler._charge(known, None, 5_000_000)
    assert {name: row.cpu_ns for name, row in sampler._owners.items()} == {"backend.invented:target": 10_000_000}


def test_every_record_names_the_server_process_it_is_from(tmp_path):
    with ultralog.Recorder(tmp_path) as recorder:
        recorder.emit("invented")
        with ultralog.configured(recorder):
            ultralog.emit("request", route="/test/invented", ms=1)
            measured_job()
            logging.getLogger("invented").warning("invented")
    rows = {row["kind"]: row for row in ultralog.read(tmp_path)}
    assert {"request", "loop", "log", "cpu"} <= rows.keys()
    assert {row.get("started_ts") for kind, row in rows.items() if kind != "invented"} == {logbook.STARTED_AT}
    assert "started_ts" not in rows["invented"], "nothing is added before the ultra-log is switched on"


@pytest.mark.parametrize("shape", ["module", "class body"])
def test_a_look_takes_nothing_from_a_namespace_that_is_still_being_made(shape):
    """There a frame's locals are the module or the class itself, not a copy."""
    source = "context, fn, kept = 1, 2, 3\npark()\ntotal = context + fn + kept\n"
    if shape == "class body":
        source = "class Made:\n" + "".join(f"    {line}\n" for line in source.splitlines())
    parked, leave = threading.Event(), threading.Event()

    def park() -> None:
        parked.set()
        leave.wait(30)

    names: dict = {"__name__": "concurrent.futures.thread", "park": park}
    sampler = cpuprofile.Sampler(lambda *_a, **_k: None, cpuprofile.OpenCounter())
    thread = threading.Thread(target=exec, args=(compile(source, "<invented>", "exec"), names))
    thread.start()
    try:
        assert parked.wait(30)
        sampler._look_up_threads()
        for _ in range(20):
            sampler._look_for_long_calls()
    finally:
        leave.set()
        thread.join()
    made = vars(names["Made"]) if shape == "class body" else names
    assert (made["context"], made["fn"], made["kept"], made["total"]) == (1, 2, 3, 6)


def test_an_idle_worker_does_not_keep_its_last_job_past_a_record():
    class Payload:
        pass

    sampler = cpuprofile.Sampler(lambda *_a, **_k: None, cpuprofile.OpenCounter())
    parked, leave = threading.Event(), threading.Event()

    def job(_payload) -> None:
        parked.set()
        leave.wait(30)

    payload = Payload()
    held = weakref.ref(payload)
    with ThreadPoolExecutor(1) as pool:
        done = pool.submit(job, payload)
        del payload
        assert parked.wait(30)
        sampler._look_up_threads()
        sampler._look_for_long_calls()
        leave.set()
        done.result()
        pool.submit(int).result()       # the worker is past the first job
        sampler._look_for_long_calls()
        gc.collect()
        assert held() is None


def spans_of(monkeypatch, *looks) -> tuple:
    """A sampler over one thread whose looks are given: each a stack, or None for a torn one."""
    c, out = cpuprofile, []
    sampler = c.Sampler(lambda kind, **fields: out.append(fields), c.OpenCounter())
    known = c._Thread(threading.Thread(name="invented"), None, 0)
    sampler._threads = {-1: known}
    stacks = iter([frames_of((c._OWN, "backend.invented:part.<locals>.<genexpr>")) if look is None else
                   frames_of((c._STANDARD, "threading:Thread.run"), *look) for look in looks])
    monkeypatch.setattr(c, "_walk", lambda _frame: next(stacks))
    monkeypatch.setattr(c, "sys", SimpleNamespace(**{**vars(sys), "_current_frames": lambda: {-1: None}}))

    def spend_ms(ms: float) -> None:
        sampler._process_ns += int(ms * 1e6)
        sampler._charge(known, None, int(ms * 1e6))

    def write() -> dict:
        sampler._next_from = sampler._process_ns, sampler._own_ns
        sampler._write_cpu()
        return out[-1]

    return sampler, spend_ms, write


JOB = (cpuprofile._OWN, "backend.invented:job")
IDLE = ((cpuprofile._LIBRARY, "invented_pool:Worker.run"), (cpuprofile._STANDARD, "queue:Queue.get"))


def test_cpu_no_look_could_place_stays_in_its_own_record(monkeypatch):
    sampler, spend_ms, write = spans_of(monkeypatch, None, (JOB,))
    monkeypatch.setattr(sampler, "_look_for_long_calls", lambda: [])
    spend_ms(80)
    first = write()
    assert (first["process_cpu_ms"], first["attributed_cpu_ms"], first["unattributed_cpu_ms"]) == (80, 0, 80)
    spend_ms(2)
    second = write()
    assert (second["process_cpu_ms"], second["attributed_cpu_ms"], second["unattributed_cpu_ms"]) == (2, 2, 0)


def test_a_torn_look_goes_to_the_owner_the_next_look_finds_not_to_an_old_idle_place(monkeypatch):
    # Idle once; then a long job: a torn look, and the record's own look finds it.
    _sampler, spend_ms, write = spans_of(monkeypatch, IDLE, None, (JOB,))
    spend_ms(1)
    spend_ms(50)
    row = write()
    assert {o["owner"]: o["cpu_ms"] for o in row["owners"]} == {"backend.invented:job": 51}


def test_cpu_of_a_thread_that_ended_after_a_torn_look_is_said_to_be_unplaced(monkeypatch):
    _sampler, spend_ms, write = spans_of(monkeypatch, IDLE, None)
    spend_ms(1)
    spend_ms(80)
    monkeypatch.setattr(cpuprofile.sys, "_current_frames", lambda: {})
    row = write()
    assert (row["attributed_cpu_ms"], row["unattributed_cpu_ms"]) == (0, 81)


def test_a_task_on_the_loop_is_its_own_whatever_started_the_loop():
    c = cpuprofile
    frames, codes = frames_of(
        (c._FRAMEWORK, "starlette.testclient:TestClient.run"), (c._LOOP, "asyncio.events:Handle._run"),
        (c._OWN, "backend.invented:loop"))
    assert c._owner(frames, codes, None, on_loop=True) == ("backend.invented:loop", 2, True)


def test_a_file_is_known_by_what_it_is_not_by_how_it_is_written(tmp_path):
    path, other = tmp_path / "meta.json", tmp_path / "other"
    path.write_text("one", encoding="utf-8")
    other.write_text("two", encoding="utf-8")
    for file in (path, other):
        os.utime(file, ns=(1_000_000_000, 1_000_000_000))

    def spelled() -> None:
        for file in (path, str(path), os.fsencode(path)):
            open(file, encoding="utf-8").close()

    with ultralog.Recorder(tmp_path / "log") as recorder, ultralog.configured(recorder):
        in_thread(spelled)
        os.replace(other, path)         # as long as the first and of the same moment
        in_thread(read_it, path)
    row, = records(tmp_path / "log", "reread")
    owner, = row["owners"]
    assert owner["owner"].endswith(".spelled")
    assert (owner["files"], owner["opens"], owner["unchanged_opens"]) == (1, 2, 2)


def test_the_process_is_named_in_one_place(tmp_path):
    out: list[dict] = []
    sampler = cpuprofile.Sampler(lambda _kind, **fields: out.append(fields), cpuprofile.OpenCounter())
    sampler._write_cpu()
    assert out[0]["version"] and "started_ts" not in out[0], "the recorder adds it to every record"
