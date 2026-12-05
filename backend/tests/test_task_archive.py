"""Archive (reversible) and delete (to .trash) for tasks."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.server import create_app


@pytest.fixture()
def client(tmp_path: Path):
    root = tmp_path / "data"
    (root / "projects" / "alpha").mkdir(parents=True)
    app = create_app(data_root=root, watch=False)
    with TestClient(app) as c:
        yield c


def _task(client: TestClient, title: str, t: str = "10:00") -> str:
    r = client.post("/api/tasks", json={
        "created_date": "2608-19", "created_time": t, "project": "alpha",
        "agent_id": "operator", "title": title, "status": "todo", "description": "body",
    })
    assert r.status_code == 201
    return r.json()["metadata"]["id"]


def test_archive_and_restore_keep_everything(client: TestClient) -> None:
    a = _task(client, "Archive me")
    r = client.post(f"/api/tasks/{a}/archive", json={"actor": "operator"})
    assert r.status_code == 200 and r.json()["archived_at"]
    row = client.get("/api/tasks?project=alpha").json()["tasks"][0]
    assert row["archived_at"]
    ev = client.get(f"/api/tasks/{a}/events").json()["events"]
    assert any(e["field"] == "archived" and e["new_value"] == "yes" for e in ev)
    assert client.post(f"/api/tasks/{a}/restore", json={}).json()["archived_at"] == ""
    assert not client.get("/api/tasks?project=alpha").json()["tasks"][0]["archived_at"]
    assert client.post("/api/tasks/tk_nope/archive", json={}).status_code == 404


def test_delete_moves_the_task_and_its_satellites_to_trash(client: TestClient, tmp_path: Path) -> None:
    a = _task(client, "Doomed")
    b = _task(client, "Neighbour", t="10:01")
    client.post(f"/api/tasks/{a}/link", json={"to": b, "kind": "blocks"})
    n = client.post(f"/api/tasks/{a}/notes", json={"type": "release", "body": "shipped"}).json()["note"]
    d = client.post("/api/docs", json={"project": "alpha", "kind": "release", "title": "notes"}).json()["doc"]
    client.post(f"/api/docs/{d['id']}/items", json={"note_id": n["id"]})

    out = client.post(f"/api/tasks/{a}/delete").json()
    assert out["deleted"] == a and out["moved"]["task"] == 1 and out["moved"]["notes"] == 1 and out["moved"]["links"] == 1
    trash = Path(out["trash"])
    assert (trash / "tasks.csv").exists() and (trash / "task_notes.csv").exists() and (trash / "task_links.csv").exists()
    assert (trash / "task_details").exists()

    titles = [t["title"] for t in client.get("/api/tasks?project=alpha").json()["tasks"]]
    assert titles == ["Neighbour"]
    assert client.get(f"/api/tasks/{b}/links").json()["total"] == 0
    items = client.get(f"/api/docs/{d['id']}").json()["items"]
    assert not items[0]["note_id"] and "removed" in items[0]["text"]
    assert client.post(f"/api/tasks/{a}/delete").status_code == 404


def test_resurfacing_brings_tasks_back(client) -> None:
    """Bring it back: a due date returns the task to its target status,
    logged as actor `resurface`; a repeating task re-arms on done."""
    import datetime as dt
    from backend.routers import tasks_extra

    tid = client.post("/api/tasks", json={
        "created_date": "2608-20", "created_time": "10:00", "project": "alpha",
        "agent_id": "operator", "title": "monthly backup check", "status": "done",
        "resurface_on": (dt.date.today() - dt.timedelta(days=1)).isoformat(),
        "resurface_to": "review",
    }).json()["metadata"]["id"]
    moved = tasks_extra.resurface_sweep(client.app.state.store)
    assert moved == 1
    row = next(t for t in client.get("/api/tasks?project=alpha").json()["tasks"] if t["id"] == tid)
    assert row["status"] == "review" and not row["resurface_on"] and row["resurfaced_at"]
    ev = client.get(f"/api/tasks/{tid}/events").json()["events"]
    assert any(e["actor"] == "resurface" and e["field"] == "status" for e in ev)

    # Re-arm: done + every-days sets the next comeback automatically.
    client.post(f"/api/tasks/{tid}/update", json={"resurface_every_days": "30", "status": "done", "actor": "operator"})
    row = next(t for t in client.get("/api/tasks?project=alpha").json()["tasks"] if t["id"] == tid)
    assert row["resurface_on"] == (dt.date.today() + dt.timedelta(days=30)).isoformat()
    # Sweep again: nothing due — the future date stays armed.
    assert tasks_extra.resurface_sweep(client.app.state.store) == 0



def test_resurfacing_runs_at_start_and_on_schedule_without_requests(client, monkeypatch):
    from backend import csvio, server
    from backend.entities import ENTITIES

    store = client.app.state.store
    path = store.data_root / "tasks.csv"
    monkeypatch.setattr(server, "RESURFACE_INTERVAL_SECONDS", 0.02)

    def add_due(tid):
        csvio.append_row(path, ENTITIES["task"].columns, {
            "id": tid, "project": "alpha", "title": "Return to board",
            "status": "done", "resurface_on": "2000-01-01", "resurface_to": "todo",
        })

    async def wait_moved(tid):
        async with asyncio.timeout(5):
            while True:
                row = next(r for r in csvio.read_rows(path) if r["id"] == tid)
                if row["status"] == "todo" and row["resurfaced_at"]:
                    assert row["resurface_on"] == ""
                    return
                await asyncio.sleep(0.01)

    async def scenario():
        add_due("tk_due_start")
        stop = asyncio.Event()
        loop = asyncio.create_task(server._resurface_loop(client.app, stop))
        try:
            await wait_moved("tk_due_start")
            add_due("tk_due_next")
            await wait_moved("tk_due_next")
        finally:
            stop.set()
            await loop

    asyncio.run(scenario())


def test_resurfacing_follows_a_live_root_swap(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from backend import csvio, server, tasklib
    from backend.entities import ENTITIES

    old_root, new_root = tmp_path / "old", tmp_path / "new"
    for root in (old_root, new_root):
        (root / "projects" / "alpha").mkdir(parents=True)

    def add_due(root, tid):
        csvio.append_row(root / "tasks.csv", ENTITIES["task"].columns, {
            "id": tid, "project": "alpha", "title": "Return to board",
            "status": "done", "resurface_on": "2000-01-01", "resurface_to": "todo",
        })

    add_due(old_root, "tk_old")
    add_due(new_root, "tk_new")
    old_started, release, new_finished = Event(), Event(), Event()
    swapping = Event()
    sweep = tasklib.resurface_sweep

    def observe(store):
        if store.data_root == old_root and not old_started.is_set():
            old_started.set()
            assert release.wait(5)
        result = sweep(store)
        if store.data_root == new_root:
            new_finished.set()
        return result

    monkeypatch.setenv("SP_EXAMPLES", "0")
    monkeypatch.setenv("SP_SMART_TIMER", "0")
    monkeypatch.setenv("SP_BACKUP_ROOT", str(tmp_path / "backups"))
    monkeypatch.setattr(server, "_start_watchers", lambda *_: [])
    monkeypatch.setattr(server, "_warm_git", lambda *_: None)
    monkeypatch.setattr(server, "RESURFACE_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(tasklib, "resurface_sweep", observe)
    app = server.create_app(data_root=old_root, watch=True, run_monitor=False)

    def swap():
        swapping.set()
        app.state.swap_data_root(new_root)

    with TestClient(app), ThreadPoolExecutor() as pool:
        try:
            assert old_started.wait(5)
            pending = pool.submit(swap)
            assert swapping.wait(5)
            assert not pending.done()
            assert app.state.store.data_root == old_root
        finally:
            release.set()
        pending.result(timeout=5)
        add_due(old_root, "tk_old_late")
        assert new_finished.wait(5)

    def statuses(root):
        return {row["id"]: row["status"] for row in csvio.read_rows(root / "tasks.csv")}

    assert statuses(old_root) == {"tk_old": "todo", "tk_old_late": "done"}
    assert statuses(new_root) == {"tk_new": "todo"}


def test_a_restore_waits_for_sweep_history_before_replacing_files(client, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from backend import csvio, tasklib
    from backend.entities import ENTITIES
    from backend.routers import backup as routes

    store = client.app.state.store
    path = store.data_root / "tasks.csv"
    csvio.append_row(path, ENTITIES["task"].columns, {
        "id": "tk_due_restore", "project": "alpha", "title": "Due",
        "status": "done", "resurface_on": "2000-01-01", "resurface_to": "todo",
    })
    at_history, release, at_restore, request_started = (Event() for _ in range(4))
    append = tasklib._append_events
    roots = routes._roots

    def append_history(*args, **kwargs):
        at_history.set()
        assert release.wait(5)
        return append(*args, **kwargs)

    def get_roots(store):
        request_started.set()
        return roots(store)

    def restore(*_):
        at_restore.set()
        return {"restored": {"name": "2611-25-080000__manual"}}

    monkeypatch.setattr(tasklib, "_append_events", append_history)
    monkeypatch.setattr(routes, "_roots", get_roots)
    monkeypatch.setattr(routes, "_restore", restore)
    name = "2611-25-080000__manual"
    with ThreadPoolExecutor() as pool:
        sweep = pool.submit(tasklib.resurface_sweep, store)
        try:
            assert at_history.wait(5)
            response = pool.submit(client.post, f"/api/backup/{name}/restore", json={"confirm": name})
            assert request_started.wait(5)
            assert not at_restore.wait(0.1)
        finally:
            release.set()
        assert sweep.result(timeout=5) == 1
        assert response.result(timeout=5).status_code == 200
    assert at_restore.is_set()
