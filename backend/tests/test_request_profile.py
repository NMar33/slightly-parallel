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
