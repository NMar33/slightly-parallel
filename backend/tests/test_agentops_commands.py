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
    assert conflict.json()["fields"] == ["name"]
    missing_team = post(page, "ops_graph", "no-team", team_id="aot_missing", expected_version=1, name="Atlas")
    assert missing_team.status_code in (403, 404)
    missing_hub = post(page, "ops_graph", "no-hub", team_id=team, expected_version=2,
                       changes=[{"op": "rename", "hub_id": "aoh_missing", "name": "Sol"}])
    assert missing_hub.status_code == 404
    assert missing_hub.json()["reason_code"] == "object_unavailable"
    assert "Hub aoh_missing not found" in missing_hub.json()["detail"]
    bad_param = post(page, "ops_work", "missing-key", action="create")
    assert bad_param.status_code == 422 and "participation_id" in bad_param.json()["detail"]
    assert bad_param.json()["fields"] == ["participation_id"]
    bad_launch = post(page, "ops_spawn", "bad-launch", team_id=team, items=[{}])
    assert bad_launch.status_code == 422
    assert bad_launch.json()["reason_code"] == "invalid_launch_parameters"
    assert "name" in bad_launch.json()["detail"] and "name" in bad_launch.json()["fields"]
    result = post(page, "ops_read", "read").json()
    assert set(result["actions"][team]["allowed"]) == {"spawn", "preview_spawn", "ops_graph", "ops_team", "pause", "archive", "replace", "ops_work", "ops_request"}
    assert "replace" not in result["actions"][team]["blocked"]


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
    # Explicit "grant": null assigns coordinator role without auto-issuing a coordinator grant,
    # and supersedes an existing auto-issued default coordinator grant when toggled off.
    no_grant_preview = post(page, "ops_access", "coord-null-preview", preview=True,
                            to=ATLAS, role_id="coordinator", grant=None)
    assert no_grant_preview.is_success, no_grant_preview.text
    assert no_grant_preview.json()["grants"] == []
    no_grant = post(page, "ops_access", "coord-null", to=ATLAS, role_id="coordinator", grant=None)
    assert no_grant.is_success, no_grant.text
    assert "grant_id" not in no_grant.json()
    atlas_grants = [r for r in post(page, "ops_read", "read").json()["objects"]
                    if r["type"] == "Grant" and r["agent_id"] == ATLAS]
    assert atlas_grants == []
    auto_coord = post(page, "ops_access", "coord-auto", to=ATLAS, role_id="coordinator")
    assert auto_coord.is_success and "grant_id" in auto_coord.json()
    cleared = post(page, "ops_access", "coord-clear", to=ATLAS, role_id="coordinator", grant=None)
    assert cleared.is_success and "grant_id" not in cleared.json()
    live_atlas_grants = [r for r in post(page, "ops_read", "read").json()["objects"]
                         if r["type"] == "Grant" and r["agent_id"] == ATLAS and not r["revoked_at"]]
    assert live_atlas_grants == []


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
    nova_read = translator.call("ops_read", {})
    assert nova_read["objects"]
    assert any(r["type"] == "Grant" and r["agent_id"] == NOVA for r in nova_read["objects"])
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
    assert current_role(root, NOVA, "app", "Nova")["name"] == "Sol"
    assert post(page, "ops_access", "patch", to=NOVA, overrides={"count": 0}, expected_version=1).is_success
    assert current_role(root, NOVA, "app", "Nova")["name"] == "Sol"
    assert post(page, "ops_access", "pin", to=ATLAS, role_id="worker").is_success
    assert current_role(root, ATLAS, "app", "Atlas")["name"] == "Sol"
    assert post(page, "ops_access", "restore", catalog={"role_id": "worker", "restore_version": 1},
                expected_version=2).is_success
    assert current_role(root, NOVA, "app", "Nova")["name"] == original["name"]
    assert current_role(root, ATLAS, "app", "Atlas")["name"] == original["name"]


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
    from backend.agentops import contract as c
    from backend.agentops.store import Store

    root = world.data_root
    path = "/api/roles/assign"
    with patch("backend.agent_roles.notify_chat") as notice:
        assert page.post(path, json={"to": NOVA, "role": "worker"}).status_code == 409
        assert page.post(path, json={"to": NOVA, "role": None}).is_success
        notice.assert_not_called()
        app_settings.save(root, {SETTING: True})
        assert page.post(path, json={"to": NOVA, "role": "worker"}).is_success
        assert current_role(root, NOVA, "app", "Nova")["role"] == "worker"
        assert notice.call_count == 1
        assert post(page, "ops_access", "pin", to=NOVA, role_id="critic", expected_version=1).is_success
        assert current_role(root, NOVA, "app", "Nova")["role"] == "critic"
        # /api/roles/assign updates and removes the role cleanly without 409.
        assert page.post(path, json={"to": NOVA, "role": "coordinator"}).is_success
        assert current_role(root, NOVA, "app", "Nova")["role"] == "coordinator"
        assert notice.call_count == 2
        with Store.open(root, "operator", page.app.state.store) as store:
            grants = [g for g in store.all(c.Grant) if g.agent_id == NOVA and not g.revoked_at]
            assert len(grants) == 1 and set(grants[0].actions) == set(c.COORDINATOR_ACTIONS)
            assert grants[0].expires_at is None
        assert page.post(path, json={"to": NOVA, "role": None}).is_success
        assert current_role(root, NOVA, "app", "Nova") == {}


def test_coordinator_default_and_narrowed_grants(page, world):  # noqa: F811
    from backend.agentops import contract as c
    from backend.agentops.store import Store

    root = world.data_root
    app_settings.save(root, {SETTING: True})
    # Narrowed explicit grant on role_id="coordinator" is respected as requested.
    narrow = post(page, "ops_access", "narrow", to=NOVA, role_id="coordinator",
                  grant={"actions": ["graph"], "scope": {"projects": ["app"]}})
    assert narrow.is_success, narrow.text
    with Store.open(root, "operator", page.app.state.store) as store:
        nova_grants = [g for g in store.all(c.Grant) if g.agent_id == NOVA]
        assert len(nova_grants) == 1 and nova_grants[0].actions == ["graph"]

    # Default role_id="coordinator" without explicit grant issues perpetual coordinator grant.
    preview = post(page, "ops_access", "coord-preview", to=ATLAS, role_id="coordinator", preview=True)
    assert preview.is_success and len(preview.json()["grants"]) == 1
    assert set(preview.json()["grants"][0]["actions"]) == set(c.COORDINATOR_ACTIONS)
    assert preview.json()["grants"][0]["expires_at"] is None

    assigned = post(page, "ops_access", "coord", to=ATLAS, role_id="coordinator")
    assert assigned.is_success and assigned.json()["grant_id"]
    with Store.open(root, "operator", page.app.state.store) as store:
        atlas_grants = [g for g in store.all(c.Grant) if g.agent_id == ATLAS]
        assert len(atlas_grants) == 1
        assert set(atlas_grants[0].actions) == set(c.COORDINATOR_ACTIONS)
        assert atlas_grants[0].expires_at is None

    # Reject dead actions and answer_classes on new grant requests.
    for dead in ({"actions": ["manage"], "scope": {"projects": ["app"]}},
                 {"actions": ["cli_answer"], "scope": {"projects": ["app"]}},
                 {"actions": ["graph"], "scope": {"projects": ["app"], "answer_classes": ["trust"]}}):
        assert post(page, "ops_access", "dead", to=NOVA, grant=dead).status_code == 422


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


def test_registry_intervals(page, world):  # noqa: F811
    import json
    from backend.agentops import contract as c

    import csv
    from backend.agentops.journal import journal

    path = world.data_root / "agentops" / "settings.json"
    enabled = post(page, "ops_config", "enable", settings={"registry": True})
    key = enabled.json()["id"]
    data = json.loads(path.read_text())
    old = data[key][0]
    del old["scan_interval_minutes"], old["escalation_minutes"]
    path.write_text(json.dumps(data))
    ledger = path.with_name("commands.csv")
    with ledger.open(encoding="utf-8-sig", newline="") as stream:
        header, entry = csv.reader(stream)
    events = json.loads(entry[header.index("changes")])
    events[0][2] = old
    entry[header.index("changes")] = json.dumps(events)
    with ledger.open("w", encoding="utf-8-sig", newline="") as stream:
        csv.writer(stream).writerows([header, entry])
    journal.cache_clear()
    original = post(page, "ops_read", "read").json()["objects"][0]
    assert original["scan_interval_minutes"] == original["escalation_minutes"] == 60
    legacy = c.ProjectSettings.model_validate(json.loads(path.read_text())[key][0])
    assert legacy.scan_interval_minutes == legacy.escalation_minutes == 60
    assert not legacy.scan_active
    assert legacy.model_copy(update={"scan_roots": ["Vega"]}).scan_active
    for field, bad in (("scan_interval_minutes", -1), ("escalation_minutes", 0),
                       ("scan_interval_minutes", False), ("escalation_minutes", "60")):
        assert post(page, "ops_config", "bad", expected_version=1, settings={field: bad}).status_code == 422
    assert post(page, "ops_config", "stop", expected_version=1, settings={
        "scan_interval_minutes": 0, "escalation_minutes": 30, "scan_roots": ["Vega"]}).is_success
    assert post(page, "ops_config", "edit", expected_version=2, settings={"base": "Sol"}).is_success
    latest = c.ProjectSettings.model_validate(json.loads(path.read_text())[key][-1])
    assert not latest.scan_active and latest.scan_interval_minutes == 0 and latest.escalation_minutes == 30


def test_environment_receipts(page, world, monkeypatch):  # noqa: F811
    from backend.agentops import contract as c
    from backend.agentops.store import Store
    from tests.test_codex_identity import _Api

    root = world.data_root
    translator = mcp.Translator(_Api(page), cwd=str(root))
    monkeypatch.setattr(translator, "_ask_identity", lambda: {
        "agent_id": ATLAS, "project": "app", "session_id": "Atlas", "identity_source": "thread", "registry": True})
    args = {"action": "register", "kind": "environment", "address": "Sol", "purpose": "Vega",
            "work_ids": [], "expires_at": None}
    assert post(page, "ops_resource", "off", to=ATLAS, **args).status_code == 409
    assert post(page, "ops_config", "enable", settings={"registry": True}).is_success
    translator.schema = page.get("/api/schema").json()
    schema = next(t["inputSchema"] for t in translator._tool_definitions() if t["name"] == "ops_resource")
    assert "register" in schema["properties"]["action"]["enum"]
    assert schema["properties"]["expires_at"]["type"] == ["string", "null"]
    assert post(page, "ops_resource", "extra", to=ATLAS, resource_id="Nova", **args).status_code == 422
    for expiry in (12, "2030-01-01T01:02:03"):
        assert post(page, "ops_resource", "bad", to=ATLAS, **(args | {"expires_at": expiry})).status_code == 422

    def replay(body):
        body = {**body, "request_id": body["action"]}
        preview = translator.call("ops_resource", body | {"preview": True})
        body["expected_cursor"] = preview["cursor"]
        saved = translator.call("ops_resource", body)
        assert translator.call("ops_resource", body) == saved
        return saved

    saved = replay(args)
    for expiry in ("T", "2030-01-01T01:02:03"):
        assert post(page, "ops_resource", "repeat", to=ATLAS, **(args | {"expires_at": expiry})).status_code == 422
    other = post(page, "ops_resource", "occupied", to=NOVA, **args)
    assert other.status_code == 409 and other.json()["owner_id"] == ATLAS
    for action in ("stop_use", "use"):
        saved = replay({"action": action, "resource_id": saved["resource_id"], "expected_version": saved["version"]})
    with Store.open(root, "operator", world) as store:
        assert len(list(store.all(c.Resource))) == 1
        assert len([u for u in store.all(c.Use) if not u.ended_at]) == 1

    from backend.agentops import access
    current = access.member
    monkeypatch.setattr(access, "member", lambda v, a, p: None if a == ATLAS else current(v, a, p))
    conflict = post(page, "ops_resource", "hidden", to=NOVA, **args)
    assert conflict.status_code == 409 and "owner_id" not in conflict.json()
    preview = post(page, "ops_resource", "share", action="use", to=NOVA, preview=True,
                   resource_id=saved["resource_id"], expected_version=saved["version"])
    assert preview.is_success and ATLAS not in preview.text
    resource, = [r["after"] for r in preview.json()["changes"] if r["type"] == "Resource"]
    assert "owner" not in resource and "creator" not in resource


def test_visible_registry_owner_in_mcp_error(monkeypatch):
    import io
    import json
    import urllib.error
    from email.message import Message

    def conflict(req, **kwargs):
        wire = json.dumps({"detail": "Occupied", "owner_id": ATLAS}).encode()
        raise urllib.error.HTTPError(req.full_url, 409, "Conflict", Message(), io.BytesIO(wire))

    monkeypatch.setattr(mcp._DIRECT, "open", conflict)
    with pytest.raises(mcp.ApiError, match=f"owner_id: {ATLAS}"):
        mcp.Api("http://127.0.0.1").post("/api/agentops/ops_resource", {})


def test_registry_lifetime_routes(page, world, monkeypatch):  # noqa: F811
    from tests.test_codex_identity import _Api

    assert post(page, "ops_config", "enable", settings={"registry": True}).is_success
    translator = mcp.Translator(_Api(page), cwd=str(world.data_root))
    monkeypatch.setattr(translator, "_ask_identity", lambda: {
        "agent_id": ATLAS, "project": "app", "session_id": "Atlas", "identity_source": "thread", "registry": True})
    translator.schema = page.get("/api/schema").json()

    def command(**args):
        return translator.call("ops_resource", args)

    def preview_and_save(action, key, resource, **kwargs):
        args = {"action": action, "request_id": key, "resource_id": resource["resource_id"],
                "expected_version": resource["version"], **kwargs}
        draft = command(**args, preview=True)
        args["expected_cursor"] = draft["cursor"]
        saved = command(**args)
        assert command(**args) == saved
        return saved

    for action in ("transfer", "release"):
        item = command(action="register", request_id=f"add-{action}", address=action,
                       kind="environment", purpose="Atlas", expires_at=None)
        common = {"resource_id": item["resource_id"], "expected_version": item["version"]}
        no_zone = post(page, "ops_resource", "bad", action="extend", expires_at="2030-01-01T01:02:03", **common)
        assert no_zone.status_code == 422
        extra = {"to": NOVA} if action == "transfer" else {"reason": "Vega"}
        before = command(action=action, request_id=f"old-{action}", preview=True, **common, **extra)
        dated = preview_and_save("extend", f"dated-{action}", item, expires_at="2030-01-01T01:02:03Z")
        assert dated["version"] == item["version"] + 1
        stale = post(page, "ops_resource", f"conflict-{action}", action=action, expected_cursor=before["cursor"],
                     resource_id=item["resource_id"], expected_version=dated["version"], **extra)
        assert stale.status_code == 409 and stale.json()["fields"] == ["cursor"]
        assert stale.json()["code"] == "version_conflict"
        forever = preview_and_save("extend", f"forever-{action}", dated, expires_at=None)
        changed = preview_and_save(action, f"save-{action}", forever, **extra)
        assert changed["version"] == forever["version"] + 1
        assert changed["status"] == ("active" if action == "transfer" else "released")
        if action == "transfer":
            with pytest.raises(mcp.ApiError):
                command(action="extend", request_id="former", resource_id=item["resource_id"],
                        expected_version=changed["version"], expires_at=None)


def test_session_facts(page, world, monkeypatch):  # noqa: F811
    import json
    from backend import termlib
    from backend.agentops import session_facts, terminal_cwd

    root = world.data_root
    path = root / "projects/app/chats" / ATLAS / "meta.json"
    stamp = "2030-01-01T01:02:03"
    meta = json.loads(path.read_text()) | {"message_count": 2, "last_active": stamp,
                                          "last_answer_at": stamp, "cwd": "ignored"}
    path.write_text(json.dumps(meta))
    page.app.state.store.rebuild()  # As the server's watcher does: the page shows the chats in memory.
    links = {"Atlas": {"agent_id": ATLAS}, "Nova": {"agent_id": NOVA}}
    monkeypatch.setattr(termlib, "agent_links", lambda *a, **kw: links)
    seen = []
    folder = root / "Nova"
    folder.mkdir()
    monkeypatch.setattr(terminal_cwd, "observed",
                        lambda root, hub, sid, agent: seen.append((sid, agent)) or str(folder))
    assert post(page, "ops_read", "off", terminal_id="Atlas").json()["sessions"] == []
    app_settings.save(root, {SETTING: True})
    denied = page.post("/api/agentops/ops_read", headers={"x-merkhet-via": "mcp"},
                       json={"project": "app", "agent_id": ATLAS, "session_id": "Atlas", "terminal_id": "Atlas"})
    assert denied.status_code == 403
    assert post(page, "ops_read", "bad", terminal_id=1).status_code == 422
    initial = post(page, "ops_read", "read").json()
    atlas = initial["sessions"][0]
    assert not seen and atlas["cwd"] is None and atlas["working_project"] is None
    assert atlas["last_write_project"] == "app" and atlas["last_write_source"] == "capture"
    assert atlas["last_write_at"].startswith(stamp)
    for delta in ({"message_count": 0}, {"pending_turn": 3}, {"last_ping_turn": 2},
                  {"pending_chat_gap": True}, {"synthetic_closes": [{"turn": 2}]},
                  {"capture_warnings": ["Turn 2: chat.md unconfirmed"]},
                  {"last_answer_at": ""}, {"project": "Nova"}, {"last_active": "T", "last_answer_at": "T"}):
        assert not session_facts.capture(meta | delta, {"app"})

    assert session_facts.capture(meta | {"synthetic_closes": [{"turn": 1}]}, {"app"})

    def read():
        return post(page, "ops_read", "focus", terminal_id="Atlas").json()["sessions"]

    integrations = root / "integrations.csv"
    integrations.write_text(f"project,path\napp,{root}\nNova,{folder}\n")
    atlas, nova = read()
    assert seen == [("Atlas", ATLAS)] and nova["cwd"] is None
    assert atlas["cwd"] == str(folder) and atlas["working_project"] is None
    integrations.write_text(f"project,path\napp,{root}\n")
    assert read()[0]["working_project"] == "app"
    monkeypatch.setattr(terminal_cwd, "observed",
                        lambda *args: path.write_text(json.dumps(meta | {"session_ref": "Vega"})) and str(folder))
    assert [session["agent_id"] for session in read()] == [NOVA]


def test_finish_teams(page, world, monkeypatch):  # noqa: F811
    from backend import termlib
    from backend.agentops import contract as c, terminal_cwd
    from backend.agentops.store import Store

    root = world.data_root
    links = {"Atlas": {"agent_id": ATLAS}, "Nova": {"agent_id": NOVA}}
    monkeypatch.setattr(termlib, "agent_links", lambda *a, **kw: links)
    monkeypatch.setattr(terminal_cwd, "observed", lambda *a: pytest.fail("unexpected cwd query"))
    app_settings.save(root, {SETTING: True})
    with Store.open(root, "operator", world, write=True) as store:
        def join(name, status="active", session="Atlas", left=False):
            team = store.add(c.Team, "create", name=name, projects=["app", "Sol"], status=status)
            hub = store.add(c.Hub, "open", team_id=team.id, name=name, purpose="work")
            store.add(c.Participation, "join", agent_id=ATLAS, hub_id=hub.id, session_ref=session,
                      joined_at=c.timestamp(), left_at=c.timestamp() if left else None)
            return team.id

        active = join("Atlas")
        paused = join("Nova", "paused")
        join("Sirius", "archived")
        join("Vega", session="Vega")
        join("Astra", left=True)
    query = {"finish_terminal_id": "Atlas"}
    assert post(page, "ops_read", "both", terminal_id="Atlas", **query).status_code == 422
    assert post(page, "ops_read", "read").json()["sessions"][0]["affected_teams"] is None
    atlas, nova = post(page, "ops_read", "confirm", team_id=active, **query).json()["sessions"]
    assert nova["affected_teams"] is None
    assert {tuple(x[k] for k in ("team_id", "name", "project")) for x in atlas["affected_teams"]} == {
        (active, "Atlas", "app"), (paused, "Nova", "app")}
    assert post(page, "ops_read", "empty", finish_terminal_id="Nova").json()["sessions"][1]["affected_teams"] == []
    body = {"project": "app", "agent_id": ATLAS, "session_id": "Atlas"}
    headers = {"x-merkhet-via": "mcp"}
    assert page.post("/api/agentops/ops_read", json=body | query, headers=headers).status_code == 403
    own = page.post("/api/agentops/ops_read", json=body, headers=headers)
    assert own.is_success and "affected_teams" not in own.text

    from backend import memberships
    (root / "projects/Sol").mkdir()
    memberships.write(root, ATLAS, "join", "Sol")
    affected = post(page, "ops_read", "joined", **query).json()["sessions"][0]["affected_teams"]
    assert {(t["team_id"], t["project"]) for t in affected} == {
        (team, project) for team in (active, paused) for project in ("app", "Sol")}
    memberships.write(root, ATLAS, "leave", "Sol")
    assert post(page, "ops_read", "left", **query).json()["sessions"][0] == atlas


def test_registry_snapshot(page, world, monkeypatch):  # noqa: F811
    from backend.agentops import access, contract as c
    from backend.agentops.store import Store
    from tests.test_codex_identity import _Api

    assert post(page, "ops_config", "enable", settings={"registry": True}).is_success
    translator = mcp.Translator(_Api(page), cwd=str(world.data_root))
    monkeypatch.setattr(translator, "_ask_identity", lambda: {
        "agent_id": NOVA, "project": "app", "session_id": "Nova", "identity_source": "thread", "registry": True})
    translator.schema = page.get("/api/schema").json()
    item = post(page, "ops_resource", "record", action="register", kind="environment",
                to=ATLAS, address="Vega", purpose="Sol", expires_at=None).json()
    key = item["resource_id"]
    with Store.open(world.data_root, "operator", world, write=True) as store:
        store.add(c.Workspace, "place", project="site", directory="Sirius")
        place = store.add(c.Workspace, "place", project="app", directory="Astra", shared=[key], writer_id=ATLAS)
        store.add(c.Use, "use", resource_id=key, agent_id=ATLAS, workspace_id=place.id)

    def check(snapshot):
        assert snapshot["scan"] == {"at": None, "errors": 0, "status": "not_run"}
        assert "register" in snapshot["actions"]["project"]["allowed"]
        rows = snapshot["objects"]
        resource, = [r for r in rows if r["type"] == "Resource"]
        workspace, = [r for r in rows if r["type"] == "Workspace"]
        assert workspace["directory"] == "Astra"
        assert "notification_key" not in resource and resource["remaining_users"] == 1
        assert resource["purpose"] == "Sol"
        assert resource["creator"] == "operator"
        assert resource["owner"] == workspace["writer_id"] == resource["history"][0]["owner"] == ATLAS
        assert len([r for r in rows if r["type"] == "Use"]) == 2
        assert "release" in snapshot["actions"][key]["blocked"]

    for enabled in (False, True):
        app_settings.save(world.data_root, {SETTING: enabled})
        operator = post(page, "ops_read", "read").json()
        check(operator)
        assert operator["objects"][0]["scan_active"] is False
        assert "extend" in operator["actions"][key]["allowed"]
        agent = translator.call("ops_read", {})
        check(agent)
        assert "extend" in agent["actions"][key]["blocked"]
        assert agent["cursor"] == operator["cursor"]
        with monkeypatch.context() as patch:
            member = access.member
            patch.setattr(access, "member", lambda v, a, p, member=member: None if a == ATLAS else member(v, a, p))
            check(translator.call("ops_read", {}))
            check(post(page, "ops_read", "read").json())
    with Store.open(world.data_root, "operator", world, write=True) as store:
        for use in store.all(c.Use):
            if not use.workspace_id:
                store.edit(use, "ended", ended_at=c.timestamp())
    stale = post(page, "ops_read", "read").json()
    assert "stop_use" not in stale["actions"][key]["allowed"]


def test_scan_route(page, world):  # noqa: F811
    from backend.agentops import contract as c
    from backend.agentops.store import Store

    def actions():
        return post(page, "ops_read", "Atlas").json()["actions"]["project"]

    def scan(**kwargs):
        return post(page, "ops_resource", "Sol", action="scan", **kwargs)

    assert scan().status_code == 409
    assert post(page, "ops_config", "Vega", settings={"registry": True}).is_success
    assert "scan" in actions()["blocked"]
    assert scan().status_code == 409
    folder = world.data_root.resolve() / "Sirius"
    (folder / "Nova").mkdir(parents=True)
    assert post(page, "ops_config", "Astra", expected_version=1,
                settings={"scan_roots": [str(folder)], "scan_interval_minutes": 0}).is_success
    assert "scan" in actions()["allowed"]
    assert scan(address="Atlas").status_code == 422
    assert scan(expected_cursor=False).status_code == 409
    assert scan(preview=True).is_success
    with Store.open(world.data_root, "operator", world) as store:
        assert not store.all(c.Observation)
    result = scan()
    assert result.is_success and scan().json() == result.json()
    with Store.open(world.data_root, "operator", world) as store:
        assert len(store.all(c.Observation)) == 1
    row, = post(page, "ops_read", "Sol").json()["scan"]["candidates"]
    assert row["address"] == str(folder / "Nova")


def test_create_branch_route(page, world, tmp_path, monkeypatch):  # noqa: F811
    """The operator and an authorized agent make a branch. Nothing is checked out."""
    from backend import termlib
    from backend.agentops import registry_branch
    from backend.agentops.workspace import git
    from tests.test_codex_identity import _Api

    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "trunk")
    git(repo, "-c", "user.name=Atlas", "-c", "user.email=atlas@example.invalid", "commit", "--allow-empty", "-m", "Atlas")
    monkeypatch.setattr(termlib, "registered_project_dirs", lambda _: {"app": repo})
    app_settings.save(world.data_root, {SETTING: True})
    assert post(page, "ops_config", "enable", settings={"registry": True, "base": "trunk"}).is_success
    client = mcp.Translator(_Api(page), cwd=str(world.data_root))
    monkeypatch.setattr(client, "_ask_identity", lambda: {
        "agent_id": ATLAS, "project": "app", "session_id": "Atlas", "identity_source": "thread", "registry": True})
    fields = {"action": "create_branch", "purpose": "Search", "expires_at": None}
    refs = lambda: set(git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads").splitlines())  # noqa: E731

    assert post(page, "ops_resource", "typo", **fields, branch="feat/a", chekout=True).status_code == 422
    assert post(page, "ops_resource", "look", **fields, branch="feat/a", preview=True).is_success
    with pytest.raises(mcp.ApiError, match="403"):
        client.call("ops_resource", fields | {"branch": "feat/b", "request_id": "agent"})
    assert refs() == {"trunk"}

    made = post(page, "ops_resource", "operator", **fields, branch="feat/a")
    assert made.is_success, made.text
    assert post(page, "ops_access", "right", to=ATLAS, grant={
        "actions": ["create_resource"], "scope": {"projects": ["app"]}}).is_success
    assert "create_branch" in client.call("ops_read", {})["actions"]["project"]["allowed"]
    ours = client.call("ops_resource", fields | {"branch": "feat/b", "request_id": "agent"})
    monkeypatch.setattr(registry_branch.workspace, "create_branch", lambda *_: pytest.fail("Git ran twice"))
    assert client.call("ops_resource", fields | {"branch": "feat/b", "request_id": "agent"}) == ours
    assert refs() == {"trunk", "feat/a", "feat/b"} and git(repo, "symbolic-ref", "--short", "HEAD") == "trunk"
    owners = {r["address"]: r["owner"] for r in post(page, "ops_read", "read").json()["objects"] if r["type"] == "Resource"}
    assert owners == {"refs/heads/feat/a": "operator", "refs/heads/feat/b": ATLAS}
    mine, = (r for r in client.call("ops_read", {})["objects"] if r.get("address") == "refs/heads/feat/a")
    assert mine["owner"] == "operator" and [h["owner"] for h in mine["history"]] == ["operator"]
    taken = post(page, "ops_resource", "again", **fields, branch="feat/a")
    assert taken.status_code == 409 and taken.json()["code"] == "occupied"


def test_register_existing_route(page, world, tmp_path, monkeypatch):  # noqa: F811
    """What a check finds can be recorded without launching an agent."""
    from backend import termlib
    from backend.agentops.workspace import git
    from tests.test_codex_identity import _Api

    trees = tmp_path / "trees"
    repo = trees / "repo"
    repo.mkdir(parents=True)
    (trees / "Notes").mkdir()
    git(repo, "init", "-b", "trunk")
    git(repo, "-c", "user.name=Atlas", "-c", "user.email=atlas@example.invalid", "commit", "--allow-empty", "-m", "Atlas")
    monkeypatch.setattr(termlib, "registered_project_dirs", lambda _: {"app": repo})
    app_settings.save(world.data_root, {SETTING: True})
    assert post(page, "ops_config", "enable", settings={
        "registry": True, "scan_roots": [str(trees)], "scan_interval_minutes": 0}).is_success
    client = mcp.Translator(_Api(page), cwd=str(world.data_root))
    monkeypatch.setattr(client, "_ask_identity", lambda: {
        "agent_id": ATLAS, "project": "app", "session_id": "Atlas", "identity_source": "thread", "registry": True})
    common = {"action": "register", "purpose": "Search", "expires_at": None}
    folder = common | {"kind": "directory", "address": str(trees / "Notes")}
    branch = common | {"kind": "branch", "address": "refs/heads/trunk", "repository": str(repo)}

    def found():
        rows = post(page, "ops_read", "read").json()["scan"]["candidates"]
        return {(row["kind"], row["address"]) for row in rows}

    assert post(page, "ops_resource", "scan", action="scan").is_success
    before = found()
    assert {("directory", folder["address"]), ("branch", branch["address"])} <= before
    environment = common | {"kind": "environment", "address": "Sandbox", "to": ATLAS}
    assert post(page, "ops_resource", "odd", **environment, repository=str(repo)).status_code == 422
    assert post(page, "ops_resource", "plain", **environment).is_success
    assert post(page, "ops_resource", "none", **common, kind="unknown", address="Sandbox").status_code == 422
    assert post(page, "ops_resource", "gone", **folder | {"address": str(trees / "Absent")}).status_code == 422
    with pytest.raises(mcp.ApiError, match="403"):
        client.call("ops_resource", branch | {"request_id": "agent"})
    assert found() == before

    assert post(page, "ops_resource", "look", **folder, preview=True).is_success
    assert found() == before
    assert post(page, "ops_resource", "folder", **folder).is_success
    assert post(page, "ops_access", "right", to=ATLAS, grant={
        "actions": ["create_resource"], "scope": {"projects": ["app"]}}).is_success
    saved = client.call("ops_resource", branch | {"request_id": "agent"})
    assert client.call("ops_resource", branch | {"request_id": "agent"}) == saved
    assert found() == before - {("directory", folder["address"]), ("branch", branch["address"])}
    owners = {r["address"]: r["owner"] for r in post(page, "ops_read", "read").json()["objects"] if r["type"] == "Resource"}
    assert owners == {"Sandbox": ATLAS, folder["address"]: "operator", branch["address"]: ATLAS}
    assert post(page, "ops_resource", "twice", **folder).json()["code"] == "occupied"
    assert git(repo, "status", "--porcelain") == "" and git(repo, "symbolic-ref", "--short", "HEAD") == "trunk"
