"""HTTP requests read one published catalog and its metadata during a rebuild."""

import os
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from fastapi.testclient import TestClient

from backend import logbook, ultralog
from backend.db import ViewStore
from backend.routers.deps import etag_for
from backend.server import create_app


def test_blocked_reader_keeps_its_rows_and_etag_while_a_write_publishes(tmp_path):
    (tmp_path / "projects" / "alpha").mkdir(parents=True)
    app = create_app(data_root=tmp_path, watch=False, run_monitor=False)
    store = app.state.store
    entered, release = Event(), Event()

    class PausingConnection:
        def __init__(self, connection):
            self.connection = connection

        def cursor(self):
            return PausingConnection(self.connection.cursor())

        def execute(self, sql, params=()):
            if sql.startswith("/* slow */"):
                entered.set()
                assert release.wait(10)
            return self.connection.execute(sql, params)

        def __getattr__(self, name):
            return getattr(self.connection, name)

    store._reader = PausingConnection(store._reader)

    @app.get("/api/_test/slow-read")
    def slow_read():
        etag = etag_for("slow-read", store, "tasks")
        first = store.query_one("/* slow */ SELECT title FROM tasks_mutual")
        second = store.query_one("SELECT title FROM tasks_mutual")
        events = store.query("SELECT field FROM task_events_mutual")
        return {"first": first, "second": second, "events": events, "etag": etag,
                "after": etag_for("slow-read", store, "tasks")}

    @app.post("/api/_test/read-after-write")
    def read_after_write():
        old = store.query_one("SELECT title FROM tasks_mutual")
        path = tmp_path / "tasks.csv"
        path.write_text(path.read_text(encoding="utf-8").replace("Old task", "New task"), encoding="utf-8")
        (tmp_path / "task_events.csv").write_text("task_id,field\nexample,status\n", encoding="utf-8")
        store.rebuild()
        assert store.query("SELECT field FROM task_events_mutual") == [{"field": "status"}]
        new = store.query_one("SELECT title FROM tasks_mutual")
        return {"old": old, "new": new}

    # The app's HTML catch-all comes after any real API routes.
    app.router.routes[:] = app.router.routes[-2:] + app.router.routes[:-2]
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=3) as workers:
        created = client.post("/api/tasks", json={
            "project": "alpha", "agent_id": "operator", "title": "Old task",
        })
        assert created.status_code == 201, created.text
        tid = created.json()["metadata"]["id"]
        old = client.get(f"/api/tasks/{tid}")
        assert old.json()["metadata"]["title"] == "Old task"
        expected_etag = etag_for("slow-read", store, "tasks")

        read = workers.submit(client.get, "/api/_test/slow-read")
        try:
            assert entered.wait(5)
            quick = workers.submit(client.get, f"/api/tasks/{tid}").result(timeout=2)
            assert quick.json()["metadata"]["title"] == "Old task"

            write = workers.submit(client.post, "/api/_test/read-after-write")
            assert write.result(timeout=5).json() == {
                "old": {"title": "Old task"}, "new": {"title": "New task"},
            }
            newer = client.get(f"/api/tasks/{tid}", headers={"If-None-Match": old.headers["etag"]})
            assert newer.status_code == 200
            assert newer.json()["metadata"]["title"] == "New task"
            assert newer.headers["etag"] != old.headers["etag"]
        finally:
            release.set()
        assert read.result(timeout=5).json() == {
            "first": {"title": "Old task"}, "second": {"title": "Old task"}, "events": [],
            "etag": expected_etag, "after": expected_etag,
        }


def test_failure_updating_a_view_alias_leaves_the_previous_catalog_and_etag(tmp_path):
    tasks = tmp_path / "tasks.csv"
    tasks.write_text("id,project,title,status\ntk_1,alpha,Old task,todo\n", encoding="utf-8")
    store = ViewStore(tmp_path)
    old_tag = etag_for("tasks", store, "tasks")
    con = store._con

    class FailingAlias:
        def execute(self, sql, params=()):
            if sql.startswith("CREATE OR REPLACE VIEW scans_mutual"):
                raise RuntimeError("unable to update the view alias")
            return con.execute(sql, params)

        def __getattr__(self, name):
            return getattr(con, name)

    tasks.write_text("id,project,title,status\ntk_1,alpha,New task,done\n", encoding="utf-8")
    store._con = FailingAlias()  # type: ignore[assignment]
    store.rebuild()
    with store.read_request():
        assert store.query("SELECT title FROM tasks_mutual") == [{"title": "Old task"}]
        assert etag_for("tasks", store, "tasks") == old_tag
        assert store.load_errors[0]["stage"] == "rebuild"

    store._con = con
    store.rebuild()
    assert store.query("SELECT title FROM tasks_mutual") == [{"title": "New task"}]
    assert etag_for("tasks", store, "tasks") != old_tag


def test_reader_can_pin_committed_catalog_before_writer_finishes_publication(tmp_path):
    tasks = tmp_path / "tasks.csv"
    tasks.write_text("id,project,title,status\ntk_1,alpha,Old task,todo\n", encoding="utf-8")
    store = ViewStore(tmp_path)
    old_tag = etag_for("tasks", store, "tasks")
    committed, release = Event(), Event()
    con = store._con

    class PausingCommit:
        def execute(self, sql, params=()):
            result = con.execute(sql, params)
            if sql == "COMMIT":
                committed.set()
                assert release.wait(10)
            return result

        def __getattr__(self, name):
            return getattr(con, name)

    def read():
        with store.read_request():
            tag = etag_for("tasks", store, "tasks")
            return tag, store.query("SELECT title FROM tasks_mutual")

    tasks.write_text("id,project,title,status\ntk_1,alpha,New task,done\n", encoding="utf-8")
    store._con = PausingCommit()  # type: ignore[assignment]
    with ThreadPoolExecutor(max_workers=2) as workers:
        rebuild = workers.submit(store.rebuild)
        try:
            assert committed.wait(5)
            tag, rows = workers.submit(read).result(timeout=2)
            assert rows == [{"title": "New task"}]
            assert tag != old_tag
        finally:
            release.set()
        rebuild.result(timeout=5)
    assert read() == (tag, rows)


def test_inherited_read_scope_releases_its_store_when_the_request_ends(tmp_path):
    from contextvars import copy_context

    store = ViewStore(tmp_path)
    with store.read_request():
        inherited = copy_context()
        assert inherited.run(store._read_request) is not None
        store.query("SELECT 1")
        scope = store._read_request()
        assert scope is not None and scope.snapshot is not None
    assert inherited.run(store._read_request) is None
    assert scope.store is None and scope.snapshot is None


def test_wait_probe_does_not_pin_the_writer_to_its_pre_rebuild_snapshot(tmp_path, monkeypatch):
    import subprocess
    import sys
    from pathlib import Path
    from textwrap import dedent

    root = tmp_path / "data"
    root.mkdir()
    (tmp_path / "wait-profile.marker").touch()
    monkeypatch.setenv("SP_DATA_ROOT", str(root))
    monkeypatch.setenv("SP_SANDBOX", "1")
    monkeypatch.setenv("SP_EXAMPLES", "0")
    monkeypatch.setenv("SP_LOG_DIR", str(tmp_path / "logs"))
    repo = Path(__file__).resolve().parents[2]
    command = dedent(r"""
        import sys
        from pathlib import Path

        from backend.db import ViewStore

        sys.path.insert(0, str(Path.cwd().parent / "scripts/perf"))
        path = Path(sys.argv[1]) / "tasks.csv"

        def write(title):
            path.write_text(f"id,project,title,status\ntk_1,alpha,{title},todo\n", encoding="utf-8")

        def check():
            write("Old")
            store = ViewStore(path.parent)

            def title():
                return store.query_one("SELECT title FROM tasks_mutual")["title"]

            with store.read_request():
                old = title()
                write("New")
                store.rebuild()
                own = title()
            with store.read_request():
                return old, own, title()

        control = check()
        import wait_probe
        wait_probe.enabled = True
        assert check() == control == ("Old", "New", "New")
        assert any(after > before for _, _, before, after in wait_probe.builds)
    """)
    subprocess.run([sys.executable, "-c", command, str(root)], cwd=repo / "backend", timeout=15, check=True)


@pytest.mark.parametrize("future_chat_stamp", [False, True])
def test_task_edit_publishes_while_a_full_build_has_staged_the_old_task(tmp_path, monkeypatch, future_chat_stamp):
    (tmp_path / "projects" / "alpha").mkdir(parents=True)
    if future_chat_stamp:
        membership = tmp_path / "agent_memberships.csv"
        membership.write_text("agent_id,project\n", encoding="utf-8")
        future = time.time() + 90
        os.utime(membership, (future, future))
    app = create_app(data_root=tmp_path, watch=False, run_monitor=False)
    store = app.state.store
    built, release = Event(), Event()
    build = store._build_views

    def pause_after_staging(cursor):
        staged = build(cursor)
        built.set()
        assert release.wait(15)
        return staged

    with TestClient(app) as client, ThreadPoolExecutor(max_workers=2) as workers:
        created = client.post("/api/tasks", json={
            "project": "alpha", "agent_id": "operator", "title": "Old task",
        })
        created.raise_for_status()
        route = f"/api/tasks/{created.json()['metadata']['id']}"
        first = client.get(route)
        first_list = client.get("/api/tasks?project=alpha")
        assert first.json()["metadata"]["title"] == "Old task"

        store._sigs.pop("tasks_mutual")
        monkeypatch.setattr(store, "_build_views", pause_after_staging)
        pending_build = workers.submit(store.rebuild)
        try:
            assert built.wait(5)
            update = workers.submit(client.post, route + "/update", json={"actor": "operator", "title": "New task"})
            receipt = update.result(timeout=3)
            receipt.raise_for_status()
            assert receipt.json()["task"]["title"] == "New task"
            edited = client.get(route, headers={"If-None-Match": first.headers["etag"]})
            assert edited.status_code == 200
            assert edited.json()["metadata"]["title"] == "New task"
            listing = client.get("/api/tasks?project=alpha", headers={"If-None-Match": first_list.headers["etag"]})
            assert listing.status_code == 200
            assert [row["title"] for row in listing.json()["tasks"]] == ["New task"]
            history = client.get(route + "/events").json()
            assert any(event["field"] == "title" and event["new_value"] == "New task" for event in history["events"])
            for result in (edited, listing):
                assert client.get(result.url, headers={"If-None-Match": result.headers["etag"]}).status_code == 304
        finally:
            release.set()
        pending_build.result(timeout=5)

        assert client.get(route).json()["metadata"]["title"] == "New task"
        assert [row["title"] for row in client.get("/api/tasks?project=alpha").json()["tasks"]] == ["New task"]


@pytest.mark.strict_membership
@pytest.mark.parametrize("action", ["create", "move", "status"])
def test_agent_task_write_does_not_join_a_transcript_rebuild(tmp_path, monkeypatch, action):
    import json
    from datetime import datetime

    agent = "cc-policy01"
    alpha = tmp_path / "projects" / "alpha"
    alpha.mkdir(parents=True)
    (tmp_path / "projects" / "beta").mkdir()
    (tmp_path / "think.json").write_text('{"since":"2000-01-01T00:00:00"}', encoding="utf-8")
    # Older captures can keep their original folder after the recorded ID changes.
    chat = alpha / "chats" / ("cc-legacy-folder" if action == "create" else agent)
    chat.mkdir(parents=True)
    (chat / "meta.json").write_text(json.dumps({"agent_id": agent, "project": "alpha"}), encoding="utf-8")
    app = create_app(data_root=tmp_path, watch=False, run_monitor=False)
    store = app.state.store
    entered, release = Event(), Event()
    original = store._build_views

    def paused(con):
        entered.set()
        assert release.wait(15)
        return original(con)

    with TestClient(app) as client, ThreadPoolExecutor(max_workers=2) as workers:
        made = client.post("/api/tasks", json={
            "project": "alpha", "actor": "operator", "title": "Before", "status": "todo", "auto_manage": "yes",
        })
        assert made.status_code == 201, made.text
        tid = made.json()["metadata"]["id"]
        route = f"/api/tasks/{tid}"
        old = client.get(route)
        if action == "move":
            for body in ({"op": "join", "project": "beta"}, {"op": "level", "value": 3}):
                response = client.post(f"/api/agents/{agent}/membership", json=body)
                assert response.status_code == 200, response.text
        monkeypatch.setattr(store, "_build_views", paused)
        build = workers.submit(store.rebuild)
        try:
            assert entered.wait(5)
            text = "#now-todo #think Fresh command" if action == "create" else f"#think {tid}"
            clock = datetime.now().isoformat(timespec="seconds")
            path = chat / "chat.md"
            path.write_text(f"## Turn 1 · {clock}\n**User**: {text}\n", encoding="utf-8")
            if action == "create":
                body = {"project": "alpha", "agent_id": agent, "title": "Fresh title", "tags": "ag_bug", "status": "todo"}
                metadata = {"agent_id": agent, "project": "alpha"}
                (chat / "meta.json").write_text(json.dumps({**metadata, "helper": True}), encoding="utf-8")
                denied = workers.submit(client.post, "/api/tasks", json=body).result(timeout=3)
                assert denied.status_code == 422 and "marked a helper chat" in denied.text, denied.text
                imported = {**metadata, "capture": "import", "live_from": 2}
                (chat / "meta.json").write_text(json.dumps(imported), encoding="utf-8")
                denied = workers.submit(client.post, "/api/tasks", json=body).result(timeout=3)
                assert denied.status_code == 422 and denied.json()["reasons"][0]["code"] == "status", denied.text
                imported["live_from"] = 1
                (chat / "meta.json").write_text(json.dumps(imported), encoding="utf-8")
                result = workers.submit(client.post, "/api/tasks", json=body).result(timeout=3)
                assert result.status_code == 201, result.text
                meta = result.json()["metadata"]
                assert meta["status"] == "todo" and meta["think_at"]
                assert client.get(f"/api/tasks/{meta['id']}").json()["description"] == text
            else:
                target, body = (route + "/move", {"to": "beta"}) if action == "move" else (route + "/update", {"status": "doing"})
                body["agent_id"] = agent
                refused = workers.submit(client.post, target, json=body).result(timeout=3)
                assert refused.status_code in (409, 422) and "«think»" in refused.text, refused.text
                with path.open("a", encoding="utf-8") as log:
                    log.write(f"\n## Turn 2 · {clock}\n**User**: #think-off {tid}\n")
                result = workers.submit(client.post, target, json=body).result(timeout=3)
                assert result.status_code == 200, result.text
                newer = client.get(route, headers={"If-None-Match": old.headers["etag"]})
                assert newer.status_code == 200, newer.text
                meta = newer.json()["metadata"]
                assert not meta["think_at"]
                if action == "move":
                    assert meta["project"] == "beta"
                else:
                    assert meta["status"] == "doing"
        finally:
            release.set()
        build.result(timeout=5)


def test_slow_turns_record_worker_and_overlapping_rebuild(client, data_root, tmp_path, monkeypatch):
    from backend.routers import sessions_api

    store = client.app.state.store
    chat = data_root / "projects" / "alpha" / "chats" / "cc-12345678"
    chat.mkdir(parents=True, exist_ok=True)
    (chat / "meta.json").write_text('{"agent_id":"cc-12345678"}', encoding="utf-8")
    log = chat / "chat.md"
    text = "# Chat log\n\n## Turn 1 · 2026-12-03T10:00:00\n**User**: Before\n**Agent**: Answer\n"
    log.write_text(text, encoding="utf-8")
    store.rebuild()
    sid = store.query_one("SELECT id FROM sessions WHERE agent_id = 'cc-12345678'")["id"]
    url = f"/api/sessions/turns?ids={sid}"
    baseline = client.get(url)
    baseline.raise_for_status()
    assert store._rebuild_timings is None

    entered, done = Event(), Event()
    build = sessions_api._turns_with_work

    def pause(*args, **kwargs):
        entered.set()
        assert done.wait(10)
        return build(*args, **kwargs)

    monkeypatch.setattr(sessions_api, "_turns_with_work", pause)
    monkeypatch.setattr(logbook, "SLOW_REQUEST_MS", 0)
    archive = tmp_path / "turn-timings"
    with ultralog.Recorder(archive) as recorder, ultralog.configured(recorder), ThreadPoolExecutor(1) as pool:
        pending = pool.submit(client.get, url)
        try:
            assert entered.wait(10)
            log.write_text(text.replace("Before", "After the rebuild"), encoding="utf-8")
            store.rebuild()
        finally:
            done.set()
        observed = pending.result(timeout=10)
    assert (observed.content, observed.headers.get("ETag")) == (baseline.content, baseline.headers.get("ETag"))
    row, = [r for r in ultralog.read(archive) if r["kind"] == "request" and r["route"] == "/api/sessions/turns"]
    worker = row["worker"]
    assert 0 <= worker["queued_ms"] <= worker["entered_ms"] <= worker["returned_ms"]
    assert worker["returned_ms"] <= worker["resumed_ms"] <= row["headers_ms"]
    assert worker["loop_ready_delay_ms"] >= 0
    derive, materialize = row["rebuild_stages"]
    assert [derive["stage"], materialize["stage"]] == ["derive", "materialize"]
    assert worker["entered_ms"] <= derive["started_ms"] <= derive["finished_ms"] <= materialize["started_ms"]
    assert materialize["started_ms"] <= materialize["finished_ms"] <= worker["returned_ms"]
    resolution = row["thread_cpu_resolution_ms"]
    assert resolution > 0
    for span in (worker, derive, materialize):
        if span["thread_cpu_ms"] is None:
            assert span["wall_ms"] <= resolution
        else:
            assert span["wall_ms"] + 0.001 >= resolution
            assert 0 <= span["thread_cpu_ms"] <= span["wall_ms"] + resolution + 0.01


def test_cancelled_ultra_request_keeps_its_worker_snapshot(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from starlette import concurrency

    from backend import request_profile

    entered, release, exited = Event(), Event(), Event()
    run_in_threadpool = concurrency.run_in_threadpool

    async def observe_exit(fn, *args, **kwargs):
        def run():
            try:
                return fn(*args, **kwargs)
            finally:
                exited.set()
        return await run_in_threadpool(run)

    def worker():
        entered.set()
        assert release.wait(5)

    def agent_snapshot():
        # The request has ended, but its worker can finish while the row is formatted.
        release.set()
        assert exited.wait(5)
        return []

    async def app(scope, receive, send):
        await request_profile.timed_worker(worker)

    async def cancel_request():
        owner = SimpleNamespace(state=SimpleNamespace(profile_requests=False,
                                store=SimpleNamespace(agent_snapshot=agent_snapshot)))
        profile = request_profile.RequestProfile(app, owner=owner)
        pending = asyncio.create_task(profile({"type": "http", "method": "GET"}, None, None))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
        finally:
            release.set()

    archive = tmp_path / "cancelled-ultra"
    monkeypatch.setattr(concurrency, "run_in_threadpool", observe_exit)
    monkeypatch.setattr(logbook, "SLOW_REQUEST_MS", 0)
    with ultralog.Recorder(archive) as recorder, ultralog.configured(recorder):
        asyncio.run(cancel_request())
    row, = [r for r in ultralog.read(archive) if r["kind"] == "request"]
    assert row["complete"] is False
    timing = row["worker"]
    assert 0 <= timing["queued_ms"] <= timing["entered_ms"] <= timing["resumed_ms"]
    assert (timing["returned_ms"], timing["wall_ms"], timing["thread_cpu_ms"]) == (None, None, None)
