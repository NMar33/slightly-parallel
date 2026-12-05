"""The detailed log is opt-in per data root; existing slow-request logging remains independent."""
import json
import logging

from fastapi.testclient import TestClient

from backend import request_profile
from backend.server import create_app


def test_detailed_request_log_is_opt_in_and_counts_only_the_current_request(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="sp.profile")
    root = tmp_path / "data"
    with TestClient(create_app(data_root=root, watch=False, run_monitor=False)) as client:
        path = "/api/tasks?limit=30&project=unique-query-value"
        assert client.get(path).status_code == 200
        assert not any(r.name == "sp.profile" for r in caplog.records)
        on = {"values": {request_profile.KEY: True}}
        assert client.post("/api/settings", json=on).status_code == 200
        r = client.get(path, headers={"Accept-Encoding": "identity"})
        assert r.status_code == 200
        record = next(rec.profile for rec in reversed(caplog.records) if rec.name == "sp.profile")
        assert record["route"] == "/api/tasks" and record["method"] == "GET"
        assert record["status"] == 200 and record["complete"]
        assert record["body_bytes"] == len(r.content) and record["response_rows"] == 0
        assert record["ms"] >= record["headers_ms"] >= 0
        assert record["sql_rows"] >= 0 and record["known_agents"] == 0
        assert "unique-query-value" not in json.dumps(record)
        assert client.get(path, headers={"If-None-Match": r.headers["etag"]}).status_code == 304
        record = next(rec.profile for rec in reversed(caplog.records) if rec.name == "sp.profile")
        assert record["status"] == 304 and record["body_bytes"] == record["response_rows"] == 0
    with TestClient(create_app(data_root=root, watch=False, run_monitor=False)) as client:
        caplog.clear()
        assert client.get("/api/tasks").status_code == 200
        assert any(r.name == "sp.profile" for r in caplog.records)
        assert client.post("/api/settings", json={"values": {request_profile.KEY: False}}).status_code == 200
        caplog.clear()
        assert client.get("/api/tasks").status_code == 200
        assert not any(r.name == "sp.profile" for r in caplog.records)


def test_counts_recent_chats_and_returned_task_rows(tmp_path, caplog):
    from datetime import datetime, timedelta

    root = tmp_path / "data"
    for i, age in enumerate((0, 600)):
        aid = f"cc-{i:08x}"
        folder = root / "projects" / "bench" / "chats" / aid
        folder.mkdir(parents=True)
        at = (datetime.now() - timedelta(seconds=age)).isoformat(timespec="seconds")
        (folder / "meta.json").write_text(json.dumps({"agent_id": aid, "project": "bench", "last_active": at}))
    (root / "tasks.csv").write_text("id,project,title,status\ntk_12345678,bench,Secret title,todo\n")
    caplog.set_level(logging.INFO, logger="sp.profile")
    with TestClient(create_app(data_root=root, watch=False, run_monitor=False)) as client:
        client.post("/api/settings", json={"values": {request_profile.KEY: True}}).raise_for_status()
        response = client.get("/api/tasks?project=bench")
        response.raise_for_status()
        count = len(response.json()["tasks"])
        profile = next(rec.profile for rec in reversed(caplog.records) if rec.name == "sp.profile")
        assert profile["response_rows"] == count == 1
        assert profile["sql_rows"] >= count
        assert (profile["known_agents"], profile["active_agents_60s"]) == (2, 1)
        assert "Secret title" not in json.dumps(profile)


def test_complete_error_response_is_distinct_from_an_interrupted_stream(tmp_path, caplog):
    import asyncio
    import pytest

    app = create_app(data_root=tmp_path / "data", watch=False, run_monitor=False)

    @app.get("/test/failed")
    def failed():
        raise RuntimeError("failure before headers")

    # The SPA fallback matches every page when frontend/dist is present.
    app.router.routes.insert(0, app.router.routes.pop())

    async def interrupted(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"part", "more_body": True})
        await send({"type": "http.response.body", "body": b"rest"})

    async def transport(message):
        if message.get("body") == b"rest":
            raise OSError("client disconnected")

    caplog.set_level(logging.INFO, logger="sp.profile")
    with TestClient(app, raise_server_exceptions=False) as client:
        client.post("/api/settings", json={"values": {request_profile.KEY: True}}).raise_for_status()
        response = client.get("/test/failed")
        assert response.status_code == 500
        with pytest.raises(OSError, match="client disconnected"):
            asyncio.run(request_profile.RequestProfile(interrupted, owner=app)(
                {"type": "http", "method": "GET"}, None, transport))
        samples = [r.profile for r in caplog.records if r.name == "sp.profile"]
        error, stream = samples
        assert error["route"] == "/test/failed" and error["status"] == 500 and error["complete"]
        assert error["body_bytes"] == len(response.content) > 0
        assert error["headers_ms"] is not None
        assert stream["status"] == 200
        assert stream["body_bytes"] == len(b"part") and not stream["complete"]


def test_ultra_cpu_timing_reports_a_coarse_thread_clock(tmp_path, monkeypatch):
    import asyncio
    import time
    from threading import Event, get_ident
    from types import SimpleNamespace

    from backend import logbook, ultralog

    wall = 100.0
    tick = 0.015625
    cpu = {get_ident(): 20.0}

    def thread_time():
        return cpu.setdefault(get_ident(), 2.0)

    def advance(wall_seconds, ticks):
        nonlocal wall
        wall += wall_seconds
        cpu[get_ident()] = thread_time() + ticks * tick

    def clock_info(name):
        assert name == "thread_time"
        # CPython reports the FILETIME unit for GetThreadTimes.
        return SimpleNamespace(implementation="GetThreadTimes()", resolution=1e-7)

    monkeypatch.setattr(request_profile, "time", SimpleNamespace(
        perf_counter=lambda: wall, thread_time=thread_time, get_clock_info=clock_info,
        monotonic=time.monotonic, time=time.time,
    ))
    monkeypatch.setattr(logbook, "SLOW_REQUEST_MS", 0)
    store = SimpleNamespace(agent_snapshot=lambda: [], _rebuild_timings=None)
    owner = SimpleNamespace(state=SimpleNamespace(profile_requests=False, store=store))
    entered, release = Event(), Event()

    async def transport(message):
        pass

    async def reply(send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def short(scope, receive, send):
        await request_profile.timed_worker(advance, 0.000625, 1)
        await reply(send)

    def wait_in_worker():
        entered.set()
        assert release.wait(5)
        advance(0.030, 1)

    async def overlap(scope, receive, send):
        worker = asyncio.create_task(request_profile.timed_worker(wait_in_worker))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            with request_profile.rebuild_stage(store, "derive"):
                advance(0.000625, 1)
            with request_profile.rebuild_stage(store, "materialize"):
                advance(0.017, 2)
        finally:
            release.set()
        await worker
        await reply(send)

    scope = {"type": "http", "method": "GET"}
    archive = tmp_path / "coarse-cpu"
    with ultralog.Recorder(archive) as recorder, ultralog.configured(recorder):
        asyncio.run(request_profile.RequestProfile(short, owner=owner)(scope, None, transport))
        asyncio.run(request_profile.RequestProfile(overlap, owner=owner)(scope, None, transport))
    short_row, overlap_row = [row for row in ultralog.read(archive) if row["kind"] == "request"]
    assert short_row["worker"]["wall_ms"] == 0.625
    assert short_row["worker"]["thread_cpu_ms"] is None
    assert short_row["thread_cpu_resolution_ms"] == overlap_row["thread_cpu_resolution_ms"] == 15.625

    worker = overlap_row["worker"]
    assert (worker["wall_ms"], worker["thread_cpu_ms"]) == (47.625, 15.625)
    derive, materialize = overlap_row["rebuild_stages"]
    assert derive["stage"] == "derive" and materialize["stage"] == "materialize"
    assert (derive["wall_ms"], derive["thread_cpu_ms"]) == (0.625, None)
    assert (materialize["wall_ms"], materialize["thread_cpu_ms"]) == (17, 31.25)
