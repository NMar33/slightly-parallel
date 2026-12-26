"""What is measured of a request is in the ultra-log and nowhere else; with that off nothing is measured."""
import asyncio
import json
import logging
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from backend import request_profile, ultralog
from backend.server import create_app

#: The setting there was: a line in the server's log for every request.
RETIRED = "monitor.request_profile"
#: What the record of every request says of the request itself.
PROFILE = {
    "method", "route", "status", "ms", "headers_ms", "body_bytes", "complete", "sql_rows", "response_rows",
    "known_agents", "active_agents_60s", "dispatch_ms", "view_wait_ms", "view_hold_ms", "file_lock_wait_ms",
}


@pytest.fixture
def logs(tmp_path, monkeypatch):
    monkeypatch.setenv("SP_LOG_DIR", str(tmp_path / "logs"))
    return tmp_path / "logs" / "ultralog"


def switch(client, on: bool) -> None:
    """Off also writes what is still in the queue, so the records can be read after it."""
    client.post("/api/settings", json={"values": {ultralog.KEY: on}}).raise_for_status()


def asked(logs, route: str) -> list[dict]:
    return [row for row in ultralog.read(logs) if row["kind"] == "request" and row["route"] == route]


def test_request_records_are_opt_in_and_count_only_the_current_request(tmp_path, logs):
    root = tmp_path / "data"
    with TestClient(create_app(data_root=root, watch=False, run_monitor=False)) as client:
        path = "/api/tasks?limit=30&project=unique-query-value"
        assert client.get(path).status_code == 200
        assert not logs.exists()
        switch(client, True)
        r = client.get(path, headers={"Accept-Encoding": "identity"})
        assert r.status_code == 200
        assert client.get(path, headers={"If-None-Match": r.headers["etag"]}).status_code == 304
        switch(client, False)
        record, unchanged = asked(logs, "/api/tasks")
        assert PROFILE <= record.keys() and PROFILE <= unchanged.keys()
        assert record["method"] == "GET" and record["status"] == 200 and record["complete"]
        assert record["body_bytes"] == len(r.content) and record["response_rows"] == 0
        assert record["ms"] >= record["headers_ms"] >= 0
        assert record["sql_rows"] >= 0 and record["known_agents"] == 0
        assert "unique-query-value" not in json.dumps([record, unchanged])
        assert unchanged["status"] == 304 and unchanged["body_bytes"] == unchanged["response_rows"] == 0
        switch(client, True)
    with TestClient(create_app(data_root=root, watch=False, run_monitor=False)) as client:
        assert client.get("/api/tasks").status_code == 200
        switch(client, False)
        assert len(asked(logs, "/api/tasks")) == 3, "the switch is kept with the data"
        assert client.get("/api/tasks").status_code == 200
        assert len(asked(logs, "/api/tasks")) == 3


def test_counts_recent_chats_and_returned_task_rows(tmp_path, logs):
    from datetime import datetime, timedelta

    root = tmp_path / "data"
    for i, age in enumerate((0, 600)):
        aid = f"cc-{i:08x}"
        folder = root / "projects" / "bench" / "chats" / aid
        folder.mkdir(parents=True)
        at = (datetime.now() - timedelta(seconds=age)).isoformat(timespec="seconds")
        (folder / "meta.json").write_text(json.dumps({"agent_id": aid, "project": "bench", "last_active": at}))
    (root / "tasks.csv").write_text("id,project,title,status\ntk_12345678,bench,Secret title,todo\n")
    with TestClient(create_app(data_root=root, watch=False, run_monitor=False)) as client:
        switch(client, True)
        response = client.get("/api/tasks?project=bench")
        response.raise_for_status()
        switch(client, False)
    count = len(response.json()["tasks"])
    record, = asked(logs, "/api/tasks")
    assert record["response_rows"] == count == 1
    assert record["sql_rows"] >= count
    assert (record["known_agents"], record["active_agents_60s"]) == (2, 1)
    assert "Secret title" not in json.dumps(record)


def test_complete_error_response_is_distinct_from_an_interrupted_stream(tmp_path, logs):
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

    with TestClient(app, raise_server_exceptions=False) as client:
        switch(client, True)
        response = client.get("/test/failed")
        assert response.status_code == 500
        with pytest.raises(OSError, match="client disconnected"):
            asyncio.run(request_profile.RequestProfile(interrupted, owner=app)(
                {"type": "http", "method": "GET"}, None, transport))
        switch(client, False)
    error, = asked(logs, "/test/failed")
    stream, = asked(logs, "(unmatched)")
    assert error["status"] == 500 and error["complete"]
    assert error["body_bytes"] == len(response.content) > 0
    assert error["headers_ms"] is not None
    assert stream["status"] == 200
    assert stream["body_bytes"] == len(b"part") and not stream["complete"]


def test_the_retired_setting_is_not_offered_and_is_refused_as_unknown(tmp_path):
    root = tmp_path / "data"
    with TestClient(create_app(data_root=root, watch=False, run_monitor=False)) as client:
        offered = {spec["key"] for group in client.get("/api/settings").json()["groups"] for spec in group["settings"]}
        assert ultralog.KEY in offered and RETIRED not in offered
        for value in (True, False):
            answer = client.post("/api/settings", json={"values": {RETIRED: value}})
            assert (answer.status_code, answer.json()["detail"]) == (422, f"unknown setting: {RETIRED}")
    assert not (root / "settings.json").exists()


def test_a_saved_value_of_the_retired_setting_does_nothing_and_stays_as_it_is(tmp_path, logs, caplog):
    root = tmp_path / "data"
    root.mkdir()
    saved = root / "settings.json"
    saved.write_text('{"monitor": {"request_profile": true,   "ping_seconds": "60"}}', encoding="utf-8")
    before = saved.read_bytes(), saved.stat().st_mtime_ns
    app = create_app(data_root=root, watch=False, run_monitor=False)
    with TestClient(app) as client:
        caplog.set_level(logging.DEBUG)
        caplog.clear()
        assert client.get("/api/tasks").status_code == 200
        told = [(r.name, r.getMessage()) for r in caplog.records
                if getattr(r, "path", "") == "/api/tasks" or "route" in (getattr(r, "profile", None) or ())]
        assert told == [("sp.server", "req")], "the server's log has its usual line of a request, and no other"
        settings = client.get("/api/settings").json()
        assert {spec["key"]: spec["value"] for group in settings["groups"] for spec in group["settings"]}["monitor.ping_seconds"] == "60"
        assert (saved.read_bytes(), saved.stat().st_mtime_ns) == before
        assert not hasattr(app.state, "profile_requests") and not logs.exists()
        switch(client, True)
        assert client.get("/api/tasks").status_code == 200
        switch(client, False)
    assert len(asked(logs, "/api/tasks")) == 1
    assert not [r for r in caplog.records if r.name == "sp.profile" or r.getMessage() == "request profile"]


@pytest.mark.parametrize("kind", ["http", "websocket", "lifespan"])
def test_with_the_log_off_a_request_goes_straight_through(monkeypatch, kind):
    monkeypatch.setattr(ultralog, "_recorder", None)
    given = []

    async def app(*args):
        given.append((*args, request_profile.counts.get()))

    async def receive():
        raise AssertionError("not asked for here")

    async def send(_message):
        raise AssertionError("not sent here")

    scope = {"type": kind}
    nothing_to_read = SimpleNamespace()     # no ``state``: reading it would fail
    asyncio.run(request_profile.RequestProfile(app, owner=nothing_to_read)(scope, receive, send))
    assert given == [(scope, receive, send, None)]
    assert scope == {"type": kind}
