"""A partial agent create keeps its #now turn across later conversation."""
import errno
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import entitylib, nowlib, taskevents, tasklib
from backend.csvio import read_rows, rewrite_rows
from backend.entities import CREATE_FOLLOWUPS_COLUMN, ENTITIES
from backend.server import create_app
from tests.test_agent_tasks import _chat


def open_client(root):
    return TestClient(create_app(data_root=root, watch=False, run_monitor=False), raise_server_exceptions=False)


def create_body(agent):
    return {"project": "alpha", "agent_id": agent, "title": "Review export", "tags": "ag_bug",
            "created_date": "2609-01", "created_time": "10:02"}


def follow(root, agent, turns):
    with (root / "projects" / "alpha" / "chats" / agent / "chat.md").open("a", encoding="utf-8") as chat:
        for number, text in enumerate(turns, start=3):
            chat.write(f"**Agent**: Working.\n\n## Turn {number} · 2026-09-01T10:03:00\n**User**: {text}\n")


def interrupt(patch, point):
    def full(*args, **kwargs):
        raise OSError(errno.ENOSPC, "test filesystem is full")

    if point == "row":
        patch.setattr(entitylib, "append_if_absent", full)
    elif point == "detail":
        patch.setattr(entitylib, "atomic_write", full)
    elif point == "text":
        patch.setattr(tasklib, "_write_task_doc", full)
    else:
        append = taskevents.append_rows_raw

        def torn(path, columns, rows, **kwargs):
            last = list(rows[-1])
            last[-1] = last[-1][:-12]
            append(path, columns, [last])
            full()

        patch.setattr(taskevents, "append_rows_raw", torn)


@pytest.mark.parametrize("point", ["row", "history", "detail", "text"])
@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("column,count", [("doing", 1), ("todo", 3)])
def test_partial_create_after_followups(tmp_path, monkeypatch, point, restart, column, count):
    root = tmp_path / "data"
    agent = "cc-a"
    command = "#now" if column == "doing" else "#now-todo"
    _chat(root, agent, command + " review exports")
    body = create_body(agent)
    tid = nowlib.task_id_for(agent, 2)
    with ExitStack() as clients:
        client = clients.enter_context(open_client(root))
        with monkeypatch.context() as failed:
            interrupt(failed, point)
            assert client.post("/api/tasks", json=body).status_code == 507
        follow(root, agent, ["How is it going?"] * count)
        if restart:
            clients.close()
            client = clients.enter_context(open_client(root))
        response = client.post("/api/tasks", json=body)
        assert response.status_code in (200, 201), response.text
        rows = read_rows(root / "tasks.csv")
        assert [(r["id"], r["status"]) for r in rows] == [(tid, column)]
        assert response.json()["description"] == command + " review exports"
        events = [r for r in read_rows(root / "task_events.csv") if r["field"] in ("started", "filed")]
        verb = "started" if column == "doing" else "filed"
        assert [(e["task_id"], e["field"], e["new_value"]) for e in events] == [
            (tid, verb, f"in the chat, with {command} ({agent}#2; written by {agent})")]
        ordinary = client.post("/api/tasks", json=body)
        assert ordinary.status_code == 201 and ordinary.json()["metadata"]["status"] == "agent"


def test_two_chats_recover_their_own_turn(tmp_path, monkeypatch):
    root = tmp_path / "data"
    agents = ("cc-a", "cc-b")
    for agent in agents:
        _chat(root, agent, "#now review exports")
    with open_client(root) as client, ThreadPoolExecutor(max_workers=2) as pool:
        def post(agent):
            return client.post("/api/tasks", json=create_body(agent))
        with monkeypatch.context() as failed:
            interrupt(failed, "row")
            assert [r.status_code for r in pool.map(post, agents)] == [507, 507]
        for agent in agents:
            follow(root, agent, ["Progress?"])
        assert [r.json()["metadata"]["id"] for r in pool.map(post, agents)] == [
            nowlib.task_id_for(agent, 2) for agent in agents]


@pytest.mark.parametrize("state", ["missing", "unreadable", "damaged", "legacy"])
def test_row_recovers_even_without_readable_attempt(tmp_path, monkeypatch, state):
    root = tmp_path / "data"
    agent = "cc-a"
    _chat(root, agent, "#now review exports")
    body = create_body(agent)
    directory = root / "write_requests" / "now-create"
    if state == "unreadable":
        directory.parent.mkdir(parents=True)
        directory.write_text("unavailable", encoding="utf-8")
    with open_client(root) as client:
        with monkeypatch.context() as failed:
            interrupt(failed, "history")
            assert client.post("/api/tasks", json=body).status_code == 507
        if state != "unreadable":
            (receipt,) = directory.glob("*.json")
            if state in ("missing", "legacy"):
                receipt.unlink()
            else:
                receipt.write_text("{", encoding="utf-8")
        if state == "legacy":
            def old_plan(rows):
                plan = json.loads(rows[0][CREATE_FOLLOWUPS_COLUMN])
                plan.pop("now_payload", None)
                rows[0][CREATE_FOLLOWUPS_COLUMN] = json.dumps(plan)
                return True

            rewrite_rows(root / "tasks.csv", ENTITIES["task"].columns, old_plan)
        follow(root, agent, ["Progress?"])
        other = client.post("/api/tasks", json={**body, "lane": "Followup"})
        assert other.status_code == 201 and other.json()["metadata"]["status"] == "agent"
        retry = client.post("/api/tasks", json=body)
        assert retry.status_code == 200 and retry.json()["metadata"]["id"] == nowlib.task_id_for(agent, 2)


def test_next_now_replaces_the_failed_attempt_and_finishes_its_receipt(tmp_path, monkeypatch):
    root = tmp_path / "data"
    agent = "cc-a"
    body = create_body(agent)
    _chat(root, agent, "#now review exports")
    with open_client(root) as client:
        with monkeypatch.context() as failed:
            interrupt(failed, "history")
            assert client.post("/api/tasks", json=body).status_code == 507
        follow(root, agent, ["#now-todo another export"])
        with monkeypatch.context() as failed:
            interrupt(failed, "row")
            assert client.post("/api/tasks", json=body).status_code == 507
        directory = root / "write_requests" / "now-create"
        assert len(list(directory.glob("*.json"))) == 1
        retry = client.post("/api/tasks", json=body)
        assert retry.status_code == 201 and retry.json()["metadata"]["id"] == nowlib.task_id_for(agent, 3)
        assert not list(directory.glob("*.json"))
        assert {r["status"] for r in read_rows(root / "tasks.csv")} == {"doing", "todo"}


def test_full_receipt_storage_still_allows_the_task_write(tmp_path, monkeypatch):
    root = tmp_path / "data"
    agent = "cc-a"
    _chat(root, agent, "#now review exports")
    write = nowlib.atomic_write_json

    def no_space(path, data, **kwargs):
        if path.parent.name == "now-create":
            raise OSError(errno.ENOSPC, "receipt store full")
        return write(path, data, **kwargs)

    with open_client(root) as client:
        monkeypatch.setattr(nowlib, "atomic_write_json", no_space)
        response = client.post("/api/tasks", json=create_body(agent))
        assert response.status_code == 201 and response.json()["metadata"]["id"] == nowlib.task_id_for(agent, 2)

def test_retry_keeps_the_operators_edit(tmp_path, monkeypatch):
    root = tmp_path / "data"
    agent = "cc-a"
    body = create_body(agent)
    tid = nowlib.task_id_for(agent, 2)
    _chat(root, agent, "#now review exports")
    with open_client(root) as client:
        with monkeypatch.context() as failed:
            interrupt(failed, "history")
            assert client.post("/api/tasks", json=body).status_code == 507
        edit = {"actor": "operator", "title": "Edited on the board"}
        assert client.post(f"/api/tasks/{tid}/update", json=edit).status_code == 200
        follow(root, agent, ["Progress?"])
    with open_client(root) as client:
        retry = client.post("/api/tasks", json=body)
        assert retry.status_code == 200
        assert [(r["id"], r["title"]) for r in read_rows(root / "tasks.csv")] == [(tid, edit["title"])]
        assert [e["new_value"] for e in read_rows(root / "task_events.csv") if e["field"] == "started"] == [
            "in the chat, with #now (cc-a#2; written by cc-a)"]


def test_deleted_card_ends_a_receipt_even_if_cleanup_failed(tmp_path, monkeypatch):
    root = tmp_path / "data"
    agent = "cc-a"
    body = create_body(agent)
    _chat(root, agent, "#now review exports")
    unlink = Path.unlink

    def busy(path, **kwargs):
        if path.parent.name == "now-create":
            raise PermissionError("receipt still open")
        return unlink(path, **kwargs)

    with open_client(root) as client:
        with monkeypatch.context() as failed:
            failed.setattr(Path, "unlink", busy)
            original = client.post("/api/tasks", json=body)
            assert original.status_code == 201
        tid = original.json()["metadata"]["id"]
        assert client.post(f"/api/tasks/{tid}/delete").status_code == 200
        follow(root, agent, ["What's next?"])
    with open_client(root) as client:
        other = client.post("/api/tasks", json=body)
        assert other.status_code == 201
        assert other.json()["metadata"]["id"] != tid and other.json()["metadata"]["status"] == "agent"
