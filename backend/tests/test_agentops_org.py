import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from backend import app_settings, clocktime
from backend.agent_roles import SETTING
from backend.agentops import access, roles
from backend.agentops import contract as c
from backend.agentops.store import Store
from backend.db import ViewStore
from backend.server import create_app, operator_cookie

ATLAS = "ag-00000001"
NOVA = "ag-00000003"


@pytest.fixture
def world(tmp_path):
    for agent, name in [(ATLAS, "Atlas"), (NOVA, "Nova")]:
        folder = tmp_path / "projects" / "app" / "chats" / agent
        folder.mkdir(parents=True)
        (folder / "meta.json").write_text(json.dumps({
            "agent_id": agent, "project": "app", "session_ref": name, "name": name, "tool": "codex",
        }), encoding="utf-8")
    (tmp_path / "projects/app/goals.csv").write_text("id,goal_text\n", encoding="utf-8")

    # Its chats are read by the real store, so a row here has every field the program relies on.
    chats = ViewStore(tmp_path, build=False)
    return SimpleNamespace(data_root=tmp_path, captured_agents=chats.captured_agents, agents=chats.captured_agents)


def test_snapshot(world):
    root = world.data_root
    app = create_app(data_root=root, watch=False, run_monitor=False)
    with TestClient(app, base_url="http://127.0.0.1:8123") as client:
        path = "/api/agentops/ops_read"
        client.cookies.clear()
        body = {"project": "app"}
        assert client.post(path, json=body).status_code == 403
        client.cookies.set(*operator_cookie(app))
        assert client.post(path, json={**body, "agent_id": ATLAS}).status_code in (403, 422)
        off = client.post(path, json=body).json()
        assert not off["team_mode"] and off["objects"] == []
        app_settings.save(root, {SETTING: True})
        empty = client.post(path, json=body).json()
        assert "spawn" in empty["actions"]["project"]["blocked"]
        with Store.open(root, "operator", app.state.store, write=True) as store:
            team = store.add(c.Team, "create", projects=["app"], name="Atlas")
            other = store.add(c.Team, "create", projects=["app"], name="Nova")
            hub = store.add(c.Hub, "hub", team_id=team.id, name="Atlas", purpose="coordinate")
            store.add(c.Participation, "join", agent_id=ATLAS, session_ref="Atlas",
                      joined_at=c.timestamp(), hub_id=hub.id)
            roles.assign(store, ATLAS, "Atlas", "coordinator", {})
        data = client.post(path, json=body).json()
        assert "spawn" in data["actions"][team.id]["allowed"], data
        assert "spawn" in data["actions"][other.id]["blocked"]
        with Store.open(root, "operator", app.state.store, write=True) as store:
            launch = store.add(c.Launch, "spawn", request_id="create", project="app",
                               team_id=team.id, initiator="operator")
            item = store.add(c.Item, "brief", launch_id=launch.id, hub_id=hub.id, name="Vega", key="Vega",
                             parameters={}, coordinator_id=ATLAS, mode="new", start="wait",
                             stage="ready", delivery_status="pending")
        (root / "agentops" / "agentops.sqlite").rename(root / "lost")
        recovered = client.post(path, json=body).json()
        assert recovered["actions"][item.id]["blocked"]["retry"]["code"] == "reconciliation_required"
        app_settings.save(root, {SETTING: False})
        assert client.post(path, json=body).json() == off


def test_atomic_history_and_replay(world):
    with Store.open(world.data_root, ATLAS, world, write=True) as store:
        def add():
            return {"id": store.add(c.Team, "create", name="Atlas", projects=["app"]).id}
        body = {"request_id": "create"}
        result = store.once("ops_graph", body, add)
    with Store.open(world.data_root, ATLAS, world, write=True) as store:
        assert store.once("ops_graph", body, add) == result
        with pytest.raises(HTTPException) as conflict:
            store.once("ops_graph", {**body, "name": "Nova"}, add)
        assert conflict.value.detail["code"] == "request_conflict"
        original, = store.all(c.Team)
        store.edit(original, "renamed", name="Nova")
        with pytest.raises(HTTPException) as stale:
            store.edit(original, "stale", name="Atlas")
        assert stale.value.detail["version"] == 2
        assert store.get(c.Team, result["id"], 1) == original
    with Store.open(world.data_root, ATLAS, world) as store:
        assert [r.reason for r in store.events()] == ["create", "renamed"]


def test_pinned_role_and_session(world):
    from backend.agent_roles import current_role

    app_settings.save(world.data_root, {SETTING: True})
    with Store.open(world.data_root, "operator", world, write=True) as store:
        role = store.add(c.Role, "role", name="Worker", fields={"tier": "dev", "count": 2})
        pinned = roles.assign(store, ATLAS, "Atlas", role.id, {"count": 0, "enabled": False})
        store.edit(role, "template", name="Worker v2", fields={"tier": "new", "purpose": "Ship"})
        latest = store.get(c.Role, role.id)
        fields, sources = roles.effective(latest, pinned.overrides)
        assert fields == {"tier": "new", "purpose": "Ship", "count": 0, "enabled": False}
        assert sources["count"] == "agent" and sources["tier"] == "role"
        with pytest.raises(HTTPException):
            roles.assign(store, ATLAS, "Nova", role.id, {})
        assert roles.current(store, ATLAS, "Nova") is None
        reset = roles.assign(store, ATLAS, "Atlas", role.id, {"count": None}, expected_version=1)
        assert reset.id == pinned.id and reset.overrides == {"enabled": False} and reset.role_version == 2
        for expected in (None, 1):
            with pytest.raises(HTTPException) as exc:
                roles.assign(store, ATLAS, "Atlas", role.id, {"enabled": True}, expected_version=expected)
            assert exc.value.status_code == 409
        assert store.all(c.Grant) == []
    card = current_role(world.data_root, ATLAS, "app", "Atlas")
    assert card["name"] == "Worker v2" and card["purpose"] == "Ship"


def test_grants_checked_again_after_reopen(world, monkeypatch):
    root = world.data_root
    app_settings.save(root, {SETTING: True})
    now = datetime(2030, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(clocktime, "now", lambda: now)
    scope = c.Scope(projects=["app"], models=["dev"], limits={"spawn": 1})
    with Store.open(root, "operator", world, write=True) as s:
        parent = s.add(c.Grant, "grant", agent_id=ATLAS, session_ref="Atlas", issuer="operator",
                       scope=scope, actions=["spawn", "delegate"], delegable=["spawn"],
                       expires_at=now+timedelta(hours=5))
    with Store.open(root, ATLAS, world, write=True) as s:
        s.add(c.Grant, "delegate", agent_id=NOVA, session_ref="Nova", issuer=ATLAS,
              scope=scope, actions=["spawn"], parent_id=parent.id)
    with Store.open(root, NOVA, world) as s:
        access.require(s, "app", "spawn", model="dev")
    with Store.open(root, "operator", world, write=True) as s:
        narrower = s.edit(parent, "restrict", scope=c.Scope(projects=["app"], models=[]))
    with Store.open(root, NOVA, world) as s:
        with pytest.raises(HTTPException):
            access.require(s, "app", "spawn", model="dev")
    with Store.open(root, "operator", world, write=True) as s:
        s.edit(narrower, "restore", scope=scope)
    with Store.open(root, NOVA, world) as s:
        for params in ({"model": "dev", "count": 2}, {"model": "other"}):
            with pytest.raises(HTTPException):
                access.require(s, "app", "spawn", **params)
    with Store.open(root, "operator", world, write=True) as s:
        revoked = s.edit(s.get(c.Grant, parent.id), "revoke", revoked_at=now)
        s.edit(revoked, "restore", revoked_at=None)
    with Store.open(root, NOVA, world, write=True) as s:
        with pytest.raises(HTTPException):
            access.require(s, "app", "spawn", model="dev")
        s.add(c.Grant, "forged", agent_id=NOVA, session_ref="Nova", issuer="operator",
              scope=scope, actions=["spawn"])
        with pytest.raises(HTTPException):
            access.require(s, "app", "spawn", model="dev")
    with Store.open(root, "operator", world, write=True) as s:
        s.add(c.Grant, "grant", agent_id=NOVA, session_ref="Nova", issuer="operator",
              scope=scope, actions=["spawn"], expires_at=now+timedelta(hours=5, microseconds=500000))
    now += timedelta(hours=5)
    with Store.open(root, NOVA, world, write=True) as s:
        with pytest.raises(HTTPException):
            access.require(s, "app", "spawn", model="dev")
    with Store.open(root, "operator", world, write=True) as s:
        direct = s.add(c.Grant, "grant", agent_id=NOVA, session_ref="Nova", issuer="operator",
                       scope=scope, actions=["spawn"])
    with Store.open(root, NOVA, world) as s:
        assert access.require(s, "app", "spawn", model="dev") == direct
    with Store.open(root, "operator", world, write=True) as s:
        s.edit(direct, "revoke", revoked_at=now)
    with Store.open(root, NOVA, world) as s:
        with pytest.raises(HTTPException):
            access.require(s, "app", "spawn", model="dev")


def test_claim_result_exactly_once(world):
    effect = c.Effect(id=c.new_id(c.Effect, set()), object_id="Atlas", operation="branch",
                      status="claimed", lease_owner=ATLAS, lease_until=clocktime.now() + timedelta(minutes=1))
    with Store.open(world.data_root, ATLAS, world, write=True) as store:
        store.claim(effect)
    with Store.open(world.data_root, ATLAS, world, write=True) as store:
        assert store.finish(effect, "done", "Vega")
        assert not store.finish(effect, "done", "Nova")


def test_registry_independent(world):
    from backend.agentops.mode import flags
    root = world.data_root
    assert flags(root, "app") == (False, False)
    assert not (root / "agentops").exists()
    with Store.open(root, "operator", write=True) as store:
        store.add(c.ProjectSettings, "configured", project="app", registry=True)
        assert flags(root, "app", store=store) == (False, True)
    assert flags(root, "app") == (False, True)
    with Store.open(root, "operator", world, write=True) as store:
        grant = store.add(c.Grant, "grant", agent_id=ATLAS, session_ref="Atlas", issuer="operator",
                          scope=c.Scope(projects=["app"]), actions=["create_resource", "transfer", "spawn"])
    with Store.open(root, ATLAS, world) as store:
        for action in ("create_resource", "transfer"):
            assert access.require(store, "app", action) == grant
        with pytest.raises(HTTPException):
            access.require(store, "app", "spawn")
    assert flags(root, "other") == (False, False)
    app_settings.save(root, {SETTING: True})
    assert flags(root, "app") == (True, True)


def test_server_recovers_working_state(world):
    root = world.data_root
    app_settings.save(root, {SETTING: True})
    with Store.open(root, "operator", write=True) as store:
        team = store.add(c.Team, "created", name="Vega", projects=["app"])
        store.add(c.Role, "created", name="Sol")
    folder = root / "agentops"
    (folder / "agentops.sqlite").write_bytes(b"damaged")
    (folder / "roles.json").write_text("{}")
    with TestClient(create_app(data_root=root, watch=False, run_monitor=False)):
        assert (folder / "agentops.sqlite").read_bytes().startswith(b"SQLite format")
        assert "Sol" in (folder / "roles.json").read_text()
        with Store.open(root, "operator") as store:
            assert store.get(c.Team, team.id) == team


def test_chat_roles_are_read_once(world, monkeypatch):
    """The cost of the shared role file must not grow with the team."""
    from backend import agent_roles
    from backend.agentops import commands, snapshot
    from tests.conftest import make_chat

    root = world.data_root
    people = [ATLAS, NOVA, *(f"ag-000001{n:02d}" for n in range(10))]
    sessions = {ATLAS: "Atlas", NOVA: "Nova"}
    for agent in people[2:]:
        make_chat(root, "app", agent, [], session_ref=agent)
    world.view_mtime, world.projects = 1, [SimpleNamespace(code="app")]
    app_settings.save(root, {SETTING: True})

    def edit(key, changes, **team):
        return commands.run(world, "operator", "ops_graph", {
            "project": "app", "request_id": key, "changes": changes, **team})

    def answers():
        result = [snapshot.read(world, "app").model_dump(mode="json")]
        for agent in (ATLAS, NOVA):
            result.append(commands.read_own(world, agent, {"project": "app", "session_id": sessions[agent]}))
        return result

    reads = []
    original = agent_roles.safe_read_json
    monkeypatch.setattr(agent_roles, "safe_read_json", lambda path: reads.append(path.name) or original(path))
    made = edit("team", [{"op": "hub", "key": "lead", "purpose": "coordinate", "name": "Lead"},
                         {"op": "join", "hub_id": "lead", "to": ATLAS},
                         {"op": "hub", "key": "work", "purpose": "work", "name": "Work", "manager_id": "lead"},
                         {"op": "join", "hub_id": "work", "to": NOVA}], name="Atlas")

    def counted():
        reads.clear()
        got = answers()
        return got, len(reads)

    _, few = counted()
    edit("grow", [{"op": "join", "hub_id": made["ids"]["work"], "to": agent} for agent in people[2:]],
         team_id=made["team_id"], expected_version=1)
    fresh, many = counted()
    assert few == many == 3  # one for each of the three answers

    with monkeypatch.context() as patch:
        # The same answers with a separate read for each question, as before.
        shared = agent_roles.assignments
        patch.setattr(agent_roles, "assignments", lambda root, store=None: shared(root))
        assert answers() == fresh and len(reads) > len(people)

    file = root / agent_roles.ASSIGNMENTS
    for role in ("critic", "worker"):
        file.write_text(json.dumps({NOVA: {"role": role, "project": "app", "session_ref": "Nova"}}), encoding="utf-8")
        operator, _, own = answers()
        for answer in (operator, own):
            bound, = (r for r in answer["objects"] if r["type"] == "AgentRole")
            assert (bound["agent_id"], bound["role_id"]) == (NOVA, role)
    file.write_text("{", encoding="utf-8")
    assert answers() == fresh


def test_added_duties_follow_the_role(world):
    """A personal value replaces the role's field. Added instructions come after it and keep the role current."""
    from backend.agent_roles import current_role

    app_settings.save(world.data_root, {SETTING: True})

    def duties():
        return current_role(world.data_root, ATLAS, "app", "Atlas")["duties"]

    with Store.open(world.data_root, "operator", world, write=True) as store:
        role = store.add(c.Role, "role", name="Vega", fields={"duties": ["Read", "Write"], "added_duties": "Sol"})
        bound = roles.assign(store, ATLAS, "Atlas", role.id, {"added_duties": ["Ask Nova", " ", 7]})
    assert duties() == ("Read", "Write", "Ask Nova")
    with Store.open(world.data_root, "operator", world, write=True) as store:
        store.edit(store.get(c.Role, role.id), "role", fields={"duties": ["Read twice"]})
        bound = roles.assign(store, ATLAS, "Atlas", role.id, {"added_duties": "Ask Sol"}, expected_version=bound.version)
    assert duties() == ("Read twice", "Ask Sol")
    with Store.open(world.data_root, "operator", world, write=True) as store:
        fields, sources = roles.effective(store.get(c.Role, role.id), bound.overrides)
        assert fields["duties"] == ["Read twice"] and sources["added_duties"] == "agent"
        bound = roles.assign(store, ATLAS, "Atlas", role.id, {"duties": "Only this"}, expected_version=bound.version)
    assert duties() == ("Only this", "Ask Sol")
    with Store.open(world.data_root, "operator", world, write=True) as store:
        roles.assign(store, ATLAS, "Atlas", role.id, {"added_duties": None, "duties": None}, expected_version=bound.version)
    assert duties() == ("Read twice",)


def test_legacy_dead_actions_in_journal_stay_readable(world):
    import csv
    from typing import get_args
    from backend.agentops.journal import COLUMNS, encode, journal

    assert "manage" not in get_args(c.Action)
    assert "cli_answer" not in get_args(c.Action)
    assert "answer_classes" not in c.Scope.model_fields

    path = world.data_root / "agentops" / "commands.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    legacy_grant = {
        "id": "aog_00000001", "version": 1, "agent_id": ATLAS, "session_ref": "Atlas",
        "issuer": "operator",
        "scope": {"projects": ["app"], "answer_classes": ["trust", "permission"]},
        "actions": ["manage", "spawn", "cli_answer"],
        "delegable": ["manage", "cli_answer"],
    }
    only_dead = {
        "id": "aog_00000002", "version": 1, "agent_id": NOVA, "session_ref": "Nova",
        "issuer": "operator",
        "scope": {"projects": ["app"], "answer_classes": []},
        "actions": ["manage", "cli_answer"],
        "delegable": [],
    }
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(COLUMNS)
        changes = [
            ["aoe_00000001", "Grant", legacy_grant, "granted"],
            ["aoe_00000002", "Grant", only_dead, "granted"],
        ]
        writer.writerow(("operator", "2030-01-01T00:00:00+00:00", "ops_access", "legacy", "a" * 64,
                         encode({"grant_id": "aog_00000001"}), encode(changes), "granted"))
    journal.cache_clear()
    app_settings.save(world.data_root, {SETTING: True})
    with Store.open(world.data_root, ATLAS, world) as store:
        first = store.get(c.Grant, "aog_00000001")
        second = store.get(c.Grant, "aog_00000002")
        assert first.actions == ["spawn"] and first.delegable == []
        assert "answer_classes" not in first.scope.model_dump()
        assert second.actions == []
        assert access.require(store, "app", "spawn") == first
