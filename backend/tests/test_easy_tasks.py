from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from backend import mcp, server
from tests.conftest import make_chat, make_task
from tests.test_membership_tools import A, world  # noqa: F401 — fixture

B = "cc-bbbb2222"
VIA = {mcp.VIA_HEADER: mcp.VIA_VALUE}


def _mark(client, task_id: str, marked: bool = True):
    return client.post(f"/api/tasks/{task_id}/easy", json={"marked": marked})


def _available(translator, **args):
    return {task["id"] for task in translator.call("task_read", {"ready": True, **args})["tasks"]}


def test_easy_operator_mark_and_clear_are_refused_to_agents(world, monkeypatch) -> None:  # noqa: F811
    translator, client, _root = world
    task_id = make_task(client, "An easy card", project="ALPHA")
    path = f"/api/tasks/{task_id}/easy"
    monkeypatch.setattr(server.AgentsViaMcp, "_enforced", lambda self: False)
    for body in ({"marked": True}, {"marked": False}, {"release": True}):
        refused = client.post(path, json={"agent_id": A, **body})
        assert refused.status_code in (403, 422)
        assert "operator" in refused.text

    with pytest.raises(mcp.ApiError, match="easy"):
        translator.call("task", {"op": "update", "id": task_id, "easy": True})

    cookie_name, cookie = server.operator_cookie(client.app)
    client.cookies.clear()
    assert _mark(client, task_id).status_code == 403
    client.cookies.set(cookie_name, cookie)
    assert _mark(client, task_id).json()["task"]["easy_at"]
    assert task_id in _available(translator)
    assert _mark(client, task_id, False).json()["task"]["easy_at"] == ""
    assert task_id not in _available(translator)


@pytest.mark.parametrize("status", ["done", "done-archived", "review", "todo"])
def test_easy_tasks_are_project_scoped_and_exclude_finished(world, status) -> None:  # noqa: F811
    translator, client, _root = world
    task_id = make_task(client, "A card with status " + status, status=status, project="BETA")
    assert _mark(client, task_id).status_code == 200
    assert task_id not in _available(translator)
    assert (task_id in _available(translator, project="BETA")) == (not status.startswith("done"))
    if status.startswith("done"):
        with pytest.raises(mcp.ApiError, match="409: .*done"):
            translator.call("task", {"op": "start", "id": task_id})


def test_easy_take_is_atomic_retryable_and_operator_releasable(world) -> None:  # noqa: F811
    translator, client, root = world
    make_chat(root, "ALPHA", B, [("2026-11-20T10:01:00", "work", "ok")])
    client.app.state.store.rebuild()
    task_id = make_task(client, "Competing claims", project="ALPHA")
    assert _mark(client, task_id).status_code == 200
    start = Barrier(2)

    def take(agent):
        start.wait(timeout=5)
        return agent, client.post(f"/api/tasks/{task_id}/easy-take", json={"agent_id": agent}, headers=VIA)

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = dict(pool.map(take, (A, B)))
    assert sorted(result.status_code for result in outcomes.values()) == [200, 409]
    winner = next(agent for agent, result in outcomes.items() if result.status_code == 200)
    loser = next(result for result in outcomes.values() if result.status_code == 409)
    assert winner in loser.text
    taken_at = outcomes[winner].json()["task"]["easy_taken_at"]
    retry = client.post(f"/api/tasks/{task_id}/easy-take", json={"agent_id": winner}, headers=VIA)
    assert retry.json()["task"]["easy_taken_at"] == taken_at
    assert task_id not in _available(translator)
    release = client.post(f"/api/tasks/{task_id}/easy", json={"release": True})
    assert release.json()["task"]["easy_taken_by"] == ""
    assert task_id in _available(translator)
    translator.call("task", {"op": "start", "id": task_id})
    assert client.get(f"/api/tasks/{task_id}").json()["metadata"]["easy_taken_by"] == A


def test_think_prevents_an_easy_take(world) -> None:  # noqa: F811
    translator, client, _root = world
    task_id = make_task(client, "Both marks", project="ALPHA")
    assert _mark(client, task_id).status_code == 200
    assert client.post(f"/api/tasks/{task_id}/update", json={"think": True}).status_code == 200
    assert task_id not in _available(translator)
    with pytest.raises(mcp.ApiError, match="409: .*#think"):
        translator.call("task", {"op": "start", "id": task_id})


def test_archived_easy_cards_are_unavailable(world) -> None:  # noqa: F811
    translator, client, _root = world
    task_id = make_task(client, "Archived claim", project="ALPHA")
    assert _mark(client, task_id).status_code == 200
    assert client.post(f"/api/tasks/{task_id}/archive", json={}).status_code == 200
    assert task_id not in _available(translator)
    with pytest.raises(mcp.ApiError, match="409: .*archived"):
        translator.call("task", {"op": "start", "id": task_id})


def test_clients_cannot_write_claim_columns_through_task_create_or_update(world) -> None:  # noqa: F811
    _translator, client, _root = world
    task_id = make_task(client, "Cannot forge a mark", project="ALPHA")
    for field in ("easy", "easy_at", "easy_by", "easy_taken_at", "easy_taken_by"):
        create = client.post("/api/tasks", json={"project": "ALPHA", "title": "Bad mark", field: A})
        assert create.status_code == 422
        update = client.post(f"/api/tasks/{task_id}/update", json={"agent_id": A, field: A}, headers=VIA)
        assert update.status_code == 422
    assert not client.get(f"/api/tasks/{task_id}").json()["metadata"].get("easy_at")


@pytest.mark.parametrize("folds", [False, True])
def test_easy_project_codes_follow_the_data_roots_case_rule(world, monkeypatch, folds) -> None:  # noqa: F811
    from backend import csvio, memberships
    from backend.entities import ENTITIES

    translator, client, root = world
    monkeypatch.setattr(memberships, "folds_case", lambda _root: folds)
    home = make_task(client, "Case home", project="ALPHA")
    shared = make_task(client, "Case shared", project="BETA", projects="ALPHA")
    for task_id in (home, shared):
        assert _mark(client, task_id).status_code == 200

    def different_casing(rows):
        for row in rows:
            if row["id"] == home:
                row["project"] = row["projects"] = "alpha"
            elif row["id"] == shared:
                row["projects"] = "BETA,alpha"
        return True

    ent = ENTITIES["task"]
    csvio.rewrite_rows(root / ent.csv, ent.columns, different_casing)
    client.app.state.store.rebuild()
    found = _available(translator, project="ALPHA")
    assert {home, shared} & found == ({home, shared} if folds else set())


def test_pending_think_is_reflected_in_easy_without_writing(world) -> None:  # noqa: F811
    from tests.test_membership_tools import tree

    translator, client, root = world
    task_id = make_task(client, "An indexed operator mark", project="ALPHA")
    assert _mark(client, task_id).status_code == 200
    (root / "think.json").write_text('{"since": "2000-01-01T00:00:00"}', encoding="utf-8")
    turns = [("2026-11-20T10:00:00", "work", "ok"),
             ("2026-11-20T10:01:00", f"Please #think {task_id}", "")]
    make_chat(root, "ALPHA", A, turns)
    client.app.state.store.rebuild()
    before = tree(root)
    assert task_id not in _available(translator)
    assert tree(root) == before
    with pytest.raises(mcp.ApiError, match="409: .*#think"):
        translator.call("task", {"op": "start", "id": task_id})

    turns.append(("2026-11-20T10:02:00", f"#think-off {task_id}", ""))
    make_chat(root, "ALPHA", A, turns)
    client.app.state.store.rebuild()
    before = tree(root)
    assert task_id in _available(translator)
    assert tree(root) == before
    translator.call("task", {"op": "start", "id": task_id})
    assert client.get(f"/api/tasks/{task_id}").json()["metadata"]["easy_taken_by"] == A


@pytest.mark.parametrize("operation", ["list", "take"])
def test_unreadable_think_journal_keeps_the_stored_mark(world, operation) -> None:  # noqa: F811
    translator, client, root = world
    task_id = make_task(client, "Keep the stored think mark", project="ALPHA")
    assert _mark(client, task_id).status_code == 200
    assert client.post(f"/api/tasks/{task_id}/update", json={"think": True}).status_code == 200
    (root / "think.json").write_text('{"since": "2000-01-01T00:00:00"}', encoding="utf-8")
    journal = root / "think.csv"
    journal.write_bytes(bytes((255,)))
    make_chat(root, "ALPHA", A, [("2026-11-20T10:00:00", f"#think-off {task_id}", "")])
    client.app.state.store.rebuild()
    before = journal.read_bytes(), journal.stat().st_mtime_ns
    if operation == "list":
        assert task_id not in _available(translator)
    else:
        with pytest.raises(mcp.ApiError, match="409: .*#think"):
            translator.call("task", {"op": "start", "id": task_id})
    assert (journal.read_bytes(), journal.stat().st_mtime_ns) == before
    assert client.get(f"/api/tasks/{task_id}").json()["metadata"]["think_at"]
