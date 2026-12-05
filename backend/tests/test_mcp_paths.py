"""A write marked as the MCP server's goes only where the MCP tools write
(server.mcp_may_write). The mark is a header anyone can send: before, an
agent body with it reached settings, setup, backup and terminals."""

from __future__ import annotations

import re
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from backend import app_settings, server as _server
from backend.routers import deps
from backend.server import create_app, mcp_may_write
from tests.conftest import make_chat

MARK = {"x-sp-via": "mcp"}
AGENT = "cc-alpha123"
RECORDED = "cc-aaaa1111"
REAL_ENFORCED = _server.AgentsViaMcp._enforced


@pytest.fixture()
def gated(data_root: Path, monkeypatch):
    monkeypatch.setattr(_server.AgentsViaMcp, "_enforced", lambda self: True)
    (data_root / "projects" / "alpha").mkdir(exist_ok=True)
    with TestClient(create_app(data_root=data_root, watch=False, run_monitor=False)) as c:
        yield c


@pytest.mark.parametrize("path", ["/api/settings", "/api/backup/run", "/api/setup/integrate",
                                  "/api/terminal/sessions", "/api/prefs"])
def test_a_marked_agent_write_outside_the_tools_is_refused(gated, path) -> None:
    r = gated.post(path, json={"agent_id": AGENT, "values": {}}, headers=MARK)
    assert r.status_code == 403, r.text
    assert "MCP tools do not write here" in r.json()["detail"]


def test_a_marked_agent_write_the_tools_make_passes(gated) -> None:
    body = {"created_date": "2609-17", "created_time": "12:00", "project": "alpha",
            "agent_id": AGENT, "l1": "chose sqlite", "l2": "why"}
    r = gated.post("/api/decisions", json=body, headers=MARK)
    assert r.status_code in (200, 201), r.text
    r = gated.post("/api/tasks/tk_none/report", json={"agent_id": AGENT, "summary": "x"}, headers=MARK)
    assert r.status_code != 403, r.text
    # #undo: refused for want of a request in the chat (409), not by the gate.
    r = gated.post("/api/undo/propose", json={"agent_id": AGENT, "ids": ["vs_1"]}, headers=MARK)
    assert r.status_code == 409, r.text


def test_the_list_holds_every_path_the_translator_posts_to() -> None:
    for path in ("/api/decisions", "/api/decisions/d_1/update", "/api/tasks", "/api/tasks/tk_1/update",
                 "/api/tasks/tk_1/report", "/api/tasks/tk_1/evidence", "/api/tasks/tk_1/story",
                 "/api/standups/claim", "/api/standups/postpone", "/api/architecture/page",
                 "/api/map", "/api/docs/dc_1/versions", "/api/artifacts/ar_1/write",
                 "/api/skills/sk_1/draft", "/api/visions/v_1/interpretation", "/api/scans",
                 "/api/undo/propose", "/api/undo/apply", "/api/undo/restore"):
        assert mcp_may_write(path), path
    # MCP publish_write posts to /write.
    for path in ("/api/settings", "/api/backup/run", "/api/tasks/tk_1/delete",
                 "/api/decisions/x/y/update", "/api/terminal/sessions", "/api/publishing/cards/pu_1/attach"):
        assert not mcp_may_write(path), path


@pytest.fixture()
def relaxed_http(data_root: Path, monkeypatch):
    monkeypatch.setattr(_server.AgentsViaMcp, "_enforced", REAL_ENFORCED)
    make_chat(data_root, "ALPHA", RECORDED, [("2026-11-20T10:00:00", "Check the lamp", "Recorded")])
    (data_root / "projects" / "GAMMA").mkdir(exist_ok=True)
    app_settings.save(data_root, {"agents.mcp_only": False})
    app = create_app(data_root=data_root, watch=False, run_monitor=False)
    with TestClient(app) as operator:
        yield app, operator


@pytest.mark.strict_membership
@pytest.mark.parametrize("headers", [{}, MARK], ids=["plain-http", "mcp-marked"])
def test_operator_only_writes_still_require_the_cookie(relaxed_http, headers) -> None:
    app, operator = relaxed_http
    # Use the real gate and the app's route inventory. The downstream
    # sentinel counts admissions without running any write handler.
    sink = JSONResponse({"forwarded": True})
    gate = _server.AgentsViaMcp(sink, app)
    routes = operator.get("/openapi.json").json()["paths"]
    paths = {
        re.sub(r"\{[^}]+\}", "sample", p)
        for p, methods in routes.items()
        if "post" in methods and p.startswith("/api/")
    }
    checked = {p for p in paths if not mcp_may_write(p)}
    assert {"/api/settings", "/api/setup/delete-data", "/api/setup/data-root",
            "/api/setup/integrate", "/api/setup/codex"} <= checked
    agent_body = {"agent_id": RECORDED}
    with closing(TestClient(gate)) as agent:
        agent.cookies.clear()
        failed = []
        for path in sorted(checked):
            r = agent.post(path, json=agent_body, headers=headers)
            if r.status_code != 403 or r.json().get("detail") != _server.OPERATOR_REFUSAL:
                failed.append((path, r.status_code))
        assert not failed
        assert agent.post("/api/decisions", json=agent_body, headers=headers).json() == {"forwarded": True}

    # The operator's pages are still admitted by the same policy.
    with closing(TestClient(gate)) as browser:
        browser.cookies.set(*_server.operator_cookie(app))
        assert browser.post("/api/settings", json={}).json() == {"forwarded": True}
        assert browser.post("/api/setup/delete-data", json={}).json() == {"forwarded": True}


@pytest.mark.strict_membership
def test_membership_gate_reads_project_code(relaxed_http) -> None:
    app, _ = relaxed_http
    store = app.state.store
    body = {"project": "ALPHA", "project_code": " GAMMA "}
    refused = _server.membership_refusal(store, "/api/setup/delete-data", body, RECORDED)
    assert refused
    assert "not a member of GAMMA" in refused.lines()[0]
    assert not _server.membership_refusal(store, "/api/setup/delete-data", {"project_code": "ALPHA"}, RECORDED)
    invalid = _server.membership_refusal(store, "/api/setup/delete-data", {"project_code": ["ALPHA"]}, RECORDED)
    assert invalid.lines() == ["project_code is one project code, as text"]


@pytest.mark.strict_membership
def test_agent_identity_cannot_change_the_gate_setting_even_with_a_cookie(relaxed_http, monkeypatch) -> None:
    _, operator = relaxed_http
    saved = []

    def save(root, updates):
        saved.append(updates)
        return updates

    monkeypatch.setattr(app_settings, "save", save)
    r = operator.post(
        "/api/settings",
        json={"actor": "operator", "agent_id": RECORDED, "values": {"agents.mcp_only": True}},
    )
    assert r.status_code == deps.AGENT_REFUSED
    assert "agents.mcp_only" in r.json()["detail"]
    assert not saved


def test_operator_can_change_the_gate_setting(relaxed_http, data_root: Path) -> None:
    _, operator = relaxed_http
    for only in (True, False):
        r = operator.post("/api/settings", json={"values": {"agents.mcp_only": only}})
        assert r.status_code == 200
        assert app_settings.load(data_root)["agents.mcp_only"] is only
