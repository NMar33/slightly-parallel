"""Run actual HTTP commands on invented, captured sessions."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

from backend import app_settings, mcp
from backend.agent_roles import SETTING
from backend.server import create_app, operator_cookie
from tests.test_agentops_org import ATLAS, NOVA, world  # noqa: F401


@pytest.fixture
def page(world):  # noqa: F811
    app = create_app(data_root=world.data_root, watch=False, run_monitor=False)
    with TestClient(app, base_url="http://127.0.0.1:8123") as client:
        client.cookies.set(*operator_cookie(app))
        yield client


def post(client, op, key, **body):
    return client.post("/api/agentops/" + op, json={"project": "app", "request_id": key, **body})


def test_switches(page, world):  # noqa: F811
    root = world.data_root
    assert post(page, "ops_graph", "off", name="Atlas").status_code == 409
    assert not (root / "agentops").exists()
    assert post(page, "ops_config", "enable", settings={"registry": True}).is_success
    assert post(page, "ops_read", "read").json()["registry"]
    schema = page.get("/api/schema").json()
    assert schema["registry_available"]
    assert post(page, "ops_graph", "off", name="Atlas").status_code == 409
    app_settings.save(root, {SETTING: True})
    tools = {t["name"] for t in page.get("/api/schema").json()["tools"]}
    assert set(mcp.OPTIONAL_TOOLS) <= tools


def test_graph_race_and_cycle(page, world):  # noqa: F811
    app_settings.save(world.data_root, {SETTING: True})
    body = {"name": "Atlas", "changes": [
        {"op": "hub", "key": "lead", "name": "Atlas", "purpose": "coordinate"},
        {"op": "join", "hub_id": "lead", "agent_id": ATLAS},
        {"op": "hub", "key": "work", "name": "Vega", "purpose": "work", "manager_id": "lead"}]}
    response = post(page, "ops_graph", "new", **body)
    assert response.is_success, response.text
    first = response.json()
    assert post(page, "ops_graph", "new", **body).json() == first
    error = post(page, "ops_graph", "new", name="Sol")
    assert error.status_code == 409
    assert error.json()["reasons"][0]["code"] == error.json()["code"] == "request_conflict"
    assert "request_id" in error.json()["detail"]
    team = first["team_id"]
    ids = first["ids"]
    cycle = [{"op": "manager", "hub_id": ids["lead"], "manager_id": ids["work"]}]
    assert post(page, "ops_graph", "loop", team_id=team, expected_version=1, changes=cycle).status_code == 409
    gate = Barrier(2)

    def edit(value):
        gate.wait()
        return post(page, "ops_graph", value, team_id=team, expected_version=1, name=value).status_code

    with ThreadPoolExecutor(max_workers=2) as workers:
        assert sorted(workers.map(edit, ["Vega", "Sol"])) == [200, 409]
    conflict = post(page, "ops_graph", "stale", team_id=team, expected_version=1, name="Atlas")
    assert conflict.status_code == 409 and conflict.json()["changed"] == ["name"]
    result = post(page, "ops_read", "read").json()
    assert set(result["actions"][team]["allowed"]) == {"spawn", "ops_graph"}
    assert "replace" in result["actions"][team]["blocked"]


def test_access_preview_and_revocation(page, world):  # noqa: F811
    app_settings.save(world.data_root, {SETTING: True})
    body = {"to": NOVA, "role_id": "worker", "overrides": {"count": 0, "enabled": False},
            "grant": {"actions": ["graph", "spawn"], "duration_seconds": 3600, "scope": {"projects": ["app"]}}}
    preview = post(page, "ops_access", "preview", preview=True, **body).json()
    assert preview["effective"]["count"] == 0
    assert preview["effective"]["enabled"] is False
    assert preview["sources"]["enabled"] == "agent"
    response = post(page, "ops_access", "assign", **body)
    assert response.is_success, response.text
    saved = response.json()
    assert post(page, "ops_access", "assign", **body).json() == saved
    assert post(page, "ops_access", "revoke", to=NOVA, revoke_id=saved["grant_id"], expected_version=1).is_success
    objects = post(page, "ops_read", "read").json()["objects"]
    assert next(row for row in objects if row["id"] == saved["grant_id"])["revoked_at"]


def test_role_source_and_exact_session(page, world, monkeypatch):  # noqa: F811
    import json
    from backend import agent_roles

    root = world.data_root
    app_settings.save(root, {SETTING: True})
    path = root / agent_roles.ASSIGNMENTS
    path.write_text("{")
    assert not agent_roles.current_role(root, ATLAS, "app", "Atlas")
    old = json.dumps({ATLAS: {"role": "worker", "project": "app", "session_ref": "Atlas"}})
    path.write_text(old)
    assert not agent_roles.current_role(root, ATLAS, "app", "Atlas2")
    assert agent_roles.current_role(root, ATLAS, "app", "Atlas")["role"] == "worker"
    assert post(page, "ops_access", "change", to=ATLAS, role_id="critic", expected_version=1).is_success
    assert path.read_text() == old
    assert post(page, "ops_access", "stale", to=ATLAS, role_id="worker", expected_version=1).status_code == 409
    monkeypatch.setattr(agent_roles, "safe_read_json", lambda _: pytest.fail("legacy read"))
    assert agent_roles.current_role(root, ATLAS, "app", "Atlas")["role"] == "critic"


def test_mcp_grants_and_stale_tools(page, world, monkeypatch):  # noqa: F811
    from tests.test_codex_identity import _Api

    root = world.data_root
    app_settings.save(root, {SETTING: True})
    translator = mcp.Translator(_Api(page), cwd=str(root))
    who = {"agent_id": ATLAS, "session_id": "Atlas", "project": "app", "identity_source": "thread"}
    monkeypatch.setattr(translator, "_ask_identity", lambda: who)
    with pytest.raises(mcp.ApiError):
        translator.call("ops_graph", {"name": "Atlas"})
    proposal = {"to": ATLAS, "grant": {"actions": ["spawn"], "scope": {"projects": ["app"]}}}
    for identity in ({"issuer": "operator"}, {"actor": "operator"}, {"agent_id": NOVA},
                     {"agent_id": "operator"}, {"session_id": "Nova"}, {}):
        with pytest.raises(mcp.ApiError):
            translator.call("ops_access", proposal | identity)
        if identity:
            assert post(page, "ops_access", "forged", **proposal, **identity).is_error
    forged = proposal | {"grant": {**proposal["grant"], "issuer": "operator"}}
    with pytest.raises(mcp.ApiError):
        translator.call("ops_access", forged)
    assert post(page, "ops_access", "forged", **forged).status_code == 422
    page.cookies.clear()
    for identity in ({"actor": "operator"}, {"agent_id": NOVA}, {}):
        assert post(page, "ops_access", "forged", **proposal, **identity).is_error
    page.cookies.set(*operator_cookie(page.app))
    response = post(page, "ops_access", "grant", to=ATLAS, grant={
        "actions": ["graph", "delegate"], "delegable": ["graph"], "scope": {"projects": ["app"]}})
    assert response.is_success, response.text
    grant = response.json()["grant_id"]
    body = {"name": "Atlas", "changes": [{"op": "join", "to": NOVA}], "request_id": "team"}
    first = translator.call("ops_graph", body)
    assert translator.call("ops_graph", body) == first
    with pytest.raises(mcp.ApiError):
        translator.call("ops_graph", {**body, "agent_id": NOVA})
    with pytest.raises(mcp.ApiError):
        translator.call("ops_access", {"to": ATLAS, "grant": {
            "parent_id": grant, "actions": ["graph"], "scope": {"projects": ["app"]}}})
    translator.call("ops_access", {"to": NOVA, "grant": {
        "parent_id": grant, "actions": ["graph"], "scope": {"projects": ["app"]}}})
    who.update(agent_id=NOVA, session_id="Nova")
    assert translator.call("ops_read", {})["objects"]
    assert translator.call("ops_graph", {"name": "Vega"})["team_id"]
    assert post(page, "ops_access", "revoke", to=ATLAS, revoke_id=grant, expected_version=1).is_success
    with pytest.raises(mcp.ApiError):
        translator.call("ops_graph", {"name": "Sol"})
    who["session_id"] = "Atlas"
    with pytest.raises(mcp.ApiError):
        translator.call("ops_read", {})
    who["session_id"] = "Nova"
    app_settings.save(root, {SETTING: False})
    with pytest.raises(mcp.ApiError):
        translator.call("ops_read", {})


def test_pinned_catalog_edit_and_restore(page, world):  # noqa: F811
    from backend.agent_roles import current_role
    root = world.data_root
    app_settings.save(root, {SETTING: True})
    assert post(page, "ops_access", "initial", to=NOVA, role_id="worker").is_success
    original = current_role(root, NOVA, "app", "Nova")
    assert post(page, "ops_access", "preview", catalog={"role_id": "worker", "name": "Sol"},
                preview=True, expected_version=1).json()["preview"]
    changed = post(page, "ops_access", "edit", catalog={"role_id": "worker", "name": "Sol"},
                   expected_version=1)
    assert changed.json()["version"] == 2
    assert post(page, "ops_access", "patch", to=NOVA, overrides={"count": 0}, expected_version=1).is_success
    assert current_role(root, NOVA, "app", "Nova") == original
    assert post(page, "ops_access", "pin", to=ATLAS, role_id="worker").is_success
    assert current_role(root, ATLAS, "app", "Atlas")["name"] == "Sol"
    assert post(page, "ops_access", "restore", catalog={"role_id": "worker", "restore_version": 1},
                expected_version=2).is_success
    assert current_role(root, ATLAS, "app", "Atlas")["name"] == "Sol"


@pytest.mark.parametrize(("op", "payload"), [
    ("ops_graph", {"name": "Vega", "changes": [{"op": "join", "to": NOVA}]}),
    ("ops_config", {"settings": {"registry": True}}),
    ("ops_access", {"to": NOVA, "role_id": "worker", "grant": {
        "actions": ["graph"], "scope": {"projects": ["app"]}}}),
    ("ops_access", {"catalog": {"name": "Sol"}}),
])
def test_preview_never_commits(page, world, op, payload):  # noqa: F811
    root = world.data_root
    app_settings.save(root, {SETTING: True})
    folder = root / "agentops"
    first = post(page, op, "preview", preview=True, **payload)
    assert first.is_success and first.json()["changes"], first.text
    assert not folder.exists()
    assert post(page, "ops_graph", "team", name="Atlas").is_success
    before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in folder.iterdir()}
    simulated = post(page, op, "repeat", preview=True, **payload)
    assert simulated.json()["preview"] is True
    assert post(page, op, "unknown", preveiw=True, **payload).status_code == 422
    assert before == {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in folder.iterdir()}
    assert post(page, op, "repeat", **payload).is_success


def test_pinned_role_refuses_legacy_changes(page, world):  # noqa: F811
    from unittest.mock import patch

    from backend.agent_roles import current_role

    root = world.data_root
    path = "/api/roles/assign"
    with patch("backend.routers.agent_roles.send_message") as notice:
        assert page.post(path, json={"to": NOVA, "role": "worker"}).status_code == 409
        assert page.post(path, json={"to": NOVA, "role": None}).is_success
        notice.assert_not_called()
        app_settings.save(root, {SETTING: True})
        assert page.post(path, json={"to": NOVA, "role": "worker"}).is_success
        assert current_role(root, NOVA, "app", "Nova")["role"] == "worker"
        notice.assert_called_once()
        assert post(page, "ops_access", "pin", to=NOVA, role_id="critic", expected_version=1).is_success
        for role in ("worker", None):
            refused = page.post(path, json={"to": NOVA, "role": role})
            assert refused.status_code == 409 and "AgentOps" in refused.text
        notice.assert_called_once()
        assert current_role(root, NOVA, "app", "Nova")["role"] == "critic"


def test_revoke_absent_target(page, world):  # noqa: F811
    from backend import clocktime, memberships
    from backend.agentops import access
    from backend.agentops import contract as c
    from backend.agentops.store import Store

    root = world.data_root
    app_settings.save(root, {SETTING: True})
    folder = root / "projects" / "Vega"
    folder.mkdir()
    (folder / "goals.csv").write_text("id,goal_text\n")
    memberships.write(root, NOVA, "join", "Vega")
    issued = post(page, "ops_access", "grant", project="Vega", to=NOVA,
                  grant={"actions": ["graph"], "scope": {"projects": ["Vega"]}})
    assert issued.is_success, issued.text
    key = issued.json()["grant_id"]
    memberships.write(root, NOVA, "leave", "Vega")
    assert post(page, "ops_access", "revoke", project="Vega", revoke_id=key, expected_version=1).is_success
    memberships.write(root, NOVA, "join", "Vega")
    with Store.open(root, NOVA, page.app.state.store) as store:
        assert not access.live(store, store.get(c.Grant, key), "Vega", clocktime.now())


def test_mcp_scoped_catalog(page, world, monkeypatch):  # noqa: F811
    from tests.test_codex_identity import _Api

    root = world.data_root
    app_settings.save(root, {SETTING: True})
    translator = mcp.Translator(_Api(page), cwd=str(root))
    who = {"agent_id": ATLAS, "session_id": "Atlas", "project": "app", "identity_source": "thread"}
    monkeypatch.setattr(translator, "_ask_identity", lambda: who)
    with pytest.raises(mcp.ApiError):
        translator.call("ops_graph", {"name": "Atlas", "request_id": "denied"})
    assert not (root / "agentops").exists()
    assert post(page, "ops_access", "assign", to=NOVA, role_id="coordinator").is_success
    assert post(page, "ops_access", "grant", to=ATLAS, grant={
        "actions": ["catalog", "graph"], "scope": {"projects": ["app"], "role_ids": ["worker"]}}).is_success
    with pytest.raises(mcp.ApiError):
        translator.call("ops_access", {"catalog": {"role_id": "coordinator", "name": "Sol"}, "expected_version": 1})
    with pytest.raises(mcp.ApiError):
        translator.call("ops_access", {"to": NOVA, "role_id": "worker", "expected_version": 1})
    assert post(page, "ops_graph", "graph", name="Atlas").is_success
    assert post(page, "ops_graph", "graph", name="Sol", preview=True).status_code == 409
