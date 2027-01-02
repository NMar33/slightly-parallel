"""With auto on, an agent's update moves a card at most to review.
Done is the operator's; the
operator, auto off, an agent's own drop and task_report are as before."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import mcp
from backend import server as _server
from backend.routers.tasks_extra import (
    AGENT_AUTO_STATUSES, PAST_REVIEW, PAST_REVIEW_REFUSAL, STATUS_REFUSAL,
)
from backend.server import create_app
from backend.tasklib import TASK_STATUSES

AGENT = "cc-test"
#: Pinned by hand: a status added to the vocabulary must be placed on one side.
BELOW_REVIEW = {"unclassified", "backlog", "next", "todo", "parked", "doing", "review", "agent"}
STATUSES = sorted(TASK_STATUSES)


def _mk_task(client: TestClient, title: str, **fields) -> str:
    r = client.post("/api/tasks", json={
        "created_date": "2608-31", "created_time": "12:00",
        "project": "ALPHA", "agent_id": "operator", "title": title,
        "status": "doing", **fields,
    })
    assert r.status_code in (200, 201), r.text
    return r.json()["metadata"]["id"]


def _status(client: TestClient, tid: str) -> str:
    return client.get(f"/api/tasks/{tid}").json()["metadata"]["status"]


def _snapshot(root: Path) -> tuple[bytes, bytes]:
    events = root / "task_events.csv"
    return (root / "tasks.csv").read_bytes(), events.read_bytes() if events.exists() else b""


def test_the_allowed_set() -> None:
    assert AGENT_AUTO_STATUSES == BELOW_REVIEW
    assert PAST_REVIEW == {"review-later", "done", "done-archived"}
    assert AGENT_AUTO_STATUSES | PAST_REVIEW == TASK_STATUSES


def test_agent_with_auto_cannot_set_done(client: TestClient) -> None:
    tid = _mk_task(client, "auto on")
    client.post(f"/api/tasks/{tid}/update", json={"auto_manage": "yes"})
    r = client.post(f"/api/tasks/{tid}/update", json={"status": "done", "actor": AGENT})
    assert r.status_code == 422, (r.status_code, r.text)
    assert r.json()["detail"].startswith(PAST_REVIEW_REFUSAL)


# ------------------------------------------------- the class, over HTTP ---


@pytest.mark.parametrize("status", STATUSES)
@pytest.mark.parametrize("auto", ["yes", ""])
@pytest.mark.parametrize("actor", ["operator", AGENT])
def test_every_status_auto_and_actor(client: TestClient, data_root: Path, status: str, auto: str,
                                     actor: str) -> None:
    tid = _mk_task(client, f"{status} {auto} {actor}")
    if auto:
        assert client.post(f"/api/tasks/{tid}/update", json={"auto_manage": "yes"}).status_code == 200
    before = _snapshot(data_root)
    body: dict = {"status": status} if actor == "operator" else {"status": status, "actor": actor}
    r = client.post(f"/api/tasks/{tid}/update", json=body)
    if actor == "operator" or (auto and status in BELOW_REVIEW):
        assert r.status_code == 200, r.text
        assert _status(client, tid) == status
        return
    assert r.status_code == 422, r.text
    want = PAST_REVIEW_REFUSAL if auto else STATUS_REFUSAL.format(task_id=tid)
    assert r.json()["detail"].startswith(want), r.json()["detail"]
    assert _snapshot(data_root) == before          # nothing written
    assert _status(client, tid) == "doing"


# ---------------------------------------- the class, over the live MCP ---


class _Api(mcp.Api):
    def __init__(self, client: TestClient) -> None:
        super().__init__("http://testserver")
        self.client = client

    def _call(self, method: str, path: str, body: dict | None = None):
        r = self.client.request(method, path, json=body, headers={mcp.VIA_HEADER: mcp.VIA_VALUE})
        if r.status_code >= 400:
            raise mcp.ApiError(f"{r.status_code}: {r.json().get('detail', '')}")
        return r.json()


@pytest.fixture()
def live(data_root: Path, monkeypatch):
    monkeypatch.setattr(_server.AgentsViaMcp, "_enforced", lambda self: True)
    monkeypatch.setattr(mcp.Translator, "identity", lambda self: {"project": "ALPHA", "agent_id": AGENT})
    with TestClient(create_app(data_root=data_root, watch=False, run_monitor=False)) as c:
        yield c, mcp.Translator(_Api(c), cwd=str(data_root))


@pytest.mark.parametrize("status", STATUSES)
@pytest.mark.parametrize("auto", ["yes", ""])
def test_an_agents_update_of_every_status(live, data_root: Path, status: str, auto: str) -> None:
    c, tr = live
    tid = _mk_task(c, f"mcp {status} {auto}")
    if auto:
        assert c.post(f"/api/tasks/{tid}/update", json={"auto_manage": "yes"}).status_code == 200
    before = _snapshot(data_root)
    if auto and status in BELOW_REVIEW:
        tr.api.post(f"/api/tasks/{tid}/update", {"agent_id": tr.identity()["agent_id"], "status": status})
        assert _status(c, tid) == status
        return
    with pytest.raises(mcp.ApiError) as err:
        tr.api.post(f"/api/tasks/{tid}/update", {"agent_id": tr.identity()["agent_id"], "status": status})
    assert str(err.value).startswith("422: " + (PAST_REVIEW_REFUSAL if auto else "task status belongs"))
    assert _snapshot(data_root) == before
    assert _status(c, tid) == "doing"


# ------------------------------------------------ unchanged neighbours ---


def _agent_card(client: TestClient) -> str:
    r = client.post("/api/tasks", json={
        "created_date": "2609-01", "created_time": "21:10", "project": "alpha",
        "agent_id": AGENT, "title": "An agent's own card", "tags": "ag_followup",
    })
    assert r.status_code == 201, r.text
    assert r.json()["metadata"]["status"] == "agent"
    return r.json()["metadata"]["id"]


@pytest.mark.parametrize("auto", ["yes", ""])
def test_own_drop_unchanged(client: TestClient, auto: str) -> None:
    tid = _agent_card(client)
    if auto:
        client.post(f"/api/tasks/{tid}/update", json={"auto_manage": "yes"})
    r = client.post(f"/api/tasks/{tid}/update", json={"status": "done-archived", "actor": AGENT})
    assert r.status_code == 200, r.text
    assert _status(client, tid) == "done-archived"


def test_another_agent_cannot_drop_an_auto_agent_card(client: TestClient) -> None:
    tid = _agent_card(client)
    client.post(f"/api/tasks/{tid}/update", json={"auto_manage": "yes"})
    r = client.post(f"/api/tasks/{tid}/update", json={"status": "done-archived", "actor": "cc-other"})
    assert r.status_code == 422
    assert r.json()["detail"].startswith(PAST_REVIEW_REFUSAL)


def test_task_report_still_moves_to_review(client: TestClient) -> None:
    tid = _mk_task(client, "report smoke")
    client.post(f"/api/tasks/{tid}/update", json={"auto_manage": "yes"})
    r = client.post(f"/api/tasks/{tid}/report", json={"agent_id": AGENT, "summary": "done"})
    assert r.status_code == 200 and r.json()["moved"] is True
    assert _status(client, tid) == "review"
    # the operator's verdict after it
    assert client.post(f"/api/tasks/{tid}/update", json={"status": "done"}).status_code == 200
    assert _status(client, tid) == "done"
