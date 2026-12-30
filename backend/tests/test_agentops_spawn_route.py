"""Launch from an operator graph through the same route used by the MCP caller."""
import json

import pytest

from backend import agent_roles, app_settings, mcp, termlib
from backend.agentops import commands, spawn
from backend.agentops import contract as c
from backend.agentops.store import Store
from tests.test_agentops_commands import post, page  # noqa: F401
from tests.test_agentops_org import ATLAS, world  # noqa: F401
from tests.test_agentops_spawn import CLI, VEGA
from tests.test_codex_identity import _Api


@pytest.mark.parametrize(("via_mcp", "given", "shown"), [(True, "", "Vega"), (False, "Sirius", "Sirius")])
def test_launch_from_team(page, world, monkeypatch, via_mcp, given, shown):  # noqa: F811
    root = world.data_root
    app_settings.save(root, {agent_roles.SETTING: True})
    folder = root / "projects" / "app"
    monkeypatch.setattr(termlib, "registered_project_dirs", lambda _: {"app": folder})

    class Capture(CLI):
        def identify(self, sid, project, cli):
            agent = super().identify(sid, project, cli)
            chat = folder / "chats" / VEGA
            chat.mkdir()
            (chat / "meta.json").write_text(json.dumps({
                "agent_id": VEGA, "session_ref": agent.session_ref, "project": project, "tool": cli,
                "agent_name": given or VEGA, "pending_turn": 3}))
            return agent

    adapter = Capture()
    monkeypatch.setattr(spawn, "Terminal", lambda *_: adapter)
    graph = post(page, "ops_graph", "team", name="Atlas", changes=[
        {"op": "hub", "key": "lead", "purpose": "coordinate", "name": "Atlas"},
        {"op": "join", "hub_id": "lead", "to": ATLAS},
        {"op": "hub", "key": "work", "purpose": "work", "name": "Vega", "manager_id": "lead"}])
    assert graph.is_success, graph.text
    team = graph.json()
    item = {"key": "v", "name": "Vega", "hub_id": team["ids"]["work"], "role_id": "worker",
            "mode": "new", "cli": "codex", "start": "wait", "workspace": {"type": "project"}}
    if not via_mcp:
        item.update(goal="Sirius", start="go")
    args = {"team_id": team["team_id"], "items": [item]}
    translator = mcp.Translator(_Api(page), cwd=str(root))
    monkeypatch.setattr(translator, "_ask_identity", lambda: {
        "agent_id": ATLAS, "project": "app", "session_id": "Atlas", "identity_source": "thread"})

    def launch():
        if via_mcp:
            return translator.call("ops_spawn", args | {"request_id": "launch"})
        response = post(page, "ops_spawn", "launch", **args)
        assert response.is_success, response.text
        return response.json()

    with Store.open(root, "operator", world) as store:
        auto_grant, = [g for g in store.all(c.Grant) if g.agent_id == ATLAS and not g.revoked_at]
    assert post(page, "ops_access", "revoke-auto", to=ATLAS, revoke_id=auto_grant.id, expected_version=1).is_success
    with pytest.raises(mcp.ApiError):
        translator.call("ops_spawn", args)
    assert not adapter.opened
    # spawn alone is sufficient without duplicate connect permission.
    assert post(page, "ops_access", "rights", to=ATLAS, grant={
        "actions": ["spawn"], "scope": {"projects": ["app"]}}).is_success
    result = launch()
    assert result["items"][0]["stage"] == "ready", result
    assert launch() == result
    # The chat takes the launch's name unless somebody has named it, and keeps the hook's own fields.
    meta = json.loads((folder / "chats" / VEGA / "meta.json").read_text())
    assert (meta["agent_name"], meta["pending_turn"]) == (shown, 3)
    page.app.state.store.rebuild()  # this page runs without the file watcher
    assert next(a for a in page.get("/api/snapshot").json()["agents"] if a["agent_id"] == VEGA)["agent_name"] == shown
    assert len(adapter.opened) == len(adapter.briefs) == 1
    assert ("Wait" if via_mcp else "Accept, then start now") in adapter.briefs[0]
    if not via_mcp:
        # What the brief says works: the newcomer accepts and starts without another go.
        with Store.open(root, "operator", world) as store:
            job, = store.all(c.Assignment)
            assert not store._state.work_notices  # the brief was the message
        for version, action in enumerate(("accept", "start"), 1):
            commands.run(world, VEGA, "ops_work", {
                "project": "app", "request_id": action, "session_id": "session-Vega", "action": action,
                "assignment": job.id, "expected_version": version + (job.version - 1)})
        with Store.open(root, "operator", world) as store:
            assert store.get(c.Assignment, job.id).status == "started"
    assert agent_roles.current_role(root, VEGA, "app", "session-Vega")["role"] == "worker"
    app_settings.save(root, {agent_roles.SETTING: False})
    with pytest.raises(mcp.ApiError):
        translator.call("ops_spawn", args)
    assert len(adapter.opened) == 1


def test_launch_transport_allows_workspace_and_capture(monkeypatch):
    from backend.agentops.spawn_terminal import IDENTITY_TIMEOUT_S
    from backend.agentops.workspace import GIT_TIMEOUT_S
    seen = []

    def timeout(request, *, timeout):
        seen.append(timeout)
        raise TimeoutError()

    monkeypatch.setattr(mcp._DIRECT, "open", timeout)
    api = mcp.Api("http://testserver")
    with pytest.raises(mcp.UncertainWrite, match=str(mcp.SPAWN_REQUEST_TIMEOUT_S)):
        api.post("/api/agentops/ops_spawn", {})
    assert seen[0] > GIT_TIMEOUT_S + IDENTITY_TIMEOUT_S
    with pytest.raises(mcp.UncertainWrite, match=str(mcp.API_REQUEST_TIMEOUT_S)):
        api.post("/api/agentops/ops_read", {})
    assert seen[1] == mcp.API_REQUEST_TIMEOUT_S


def test_reconcile_at_startup(world):  # noqa: F811
    from datetime import timedelta

    from backend import clocktime
    from backend.agentops import contract as c
    from backend.agentops import mode
    from backend.agentops.store import Store

    root = world.data_root
    app_settings.save(root, {agent_roles.SETTING: True})
    with Store.open(root, "operator", world, write=True) as store:
        item = store.add(c.Item, "start", launch_id="Atlas", name="Nova", key="Nova", coordinator_id=ATLAS,
                         parameters={}, mode="new", start="wait", stage="starting")
        effect = c.Effect(id="Vega", object_id=item.id, operation="session", status="claimed",
                          lease_owner="Atlas", lease_until=clocktime.now() - timedelta(seconds=1))
        store.claim(effect)
    mode.recover(root, world)
    mode.recover(root, world, startup=False)
    with Store.open(root, "operator", world) as store:
        assert store.get(c.Effect, effect.id).status == "reconcile"
        recovered = store.get(c.Item, item.id)
        assert recovered.version == 2 and recovered.error == c.ErrorCode.RECONCILIATION_REQUIRED
        assert recovered.reason == "session: terminal unknown"


def test_mcp_retry_controls(page, world, monkeypatch):  # noqa: F811
    from backend.agentops import contract as c, snapshot
    from backend.agentops.store import Store

    root = world.data_root
    app_settings.save(root, {agent_roles.SETTING: True})
    monkeypatch.setattr(termlib, "registered_project_dirs", lambda _: {"app": root / "projects/app"})
    cli = CLI()
    cli.fail = "open"
    monkeypatch.setattr(spawn, "Terminal", lambda *_: cli)
    team = post(page, "ops_graph", "team", name="Atlas", changes=[
        {"op": "hub", "key": "lead", "purpose": "coordinate", "name": "Atlas"},
        {"op": "join", "hub_id": "lead", "to": ATLAS},
        {"op": "hub", "key": "work", "purpose": "work", "name": "Vega", "manager_id": "lead"}]).json()
    with Store.open(root, "operator", world) as store:
        auto_grant, = [g for g in store.all(c.Grant) if g.agent_id == ATLAS and not g.revoked_at]
    assert post(page, "ops_access", "revoke-auto", to=ATLAS, revoke_id=auto_grant.id, expected_version=1).is_success
    spec = {"key": "v", "name": "Vega", "hub_id": team["ids"]["work"], "role_id": "worker",
            "mode": "new", "cli": "codex", "start": "wait", "workspace": {"type": "project"}}
    args = {"team_id": team["team_id"], "items": [spec]}
    item = post(page, "ops_spawn", "launch", **args).json()["items"][0]
    assert item["retry"]
    key = item["id"]
    assert post(page, "ops_read", "read").json()["actions"][key]["allowed"] == ["retry"]
    with Store.open(root, ATLAS, world) as store:
        refusal = snapshot.retry_actions(store, store.get(c.Item, key)).blocked["retry"]
    client = mcp.Translator(_Api(page), cwd=str(root))
    monkeypatch.setattr(client, "_ask_identity", lambda: {
        "agent_id": ATLAS, "project": "app", "session_id": "Atlas", "identity_source": "thread"})
    with pytest.raises(mcp.ApiError) as error:
        client.call("ops_spawn", args | {"retry": key, "expected_version": item["version"], "request_id": "again"})
    assert refusal.code == c.ErrorCode.FORBIDDEN and refusal.reason in str(error.value)
    with Store.open(root, "operator", world, write=True) as store:
        store.edit(store.get(c.Team, team["team_id"]), "pause", status="paused")
    blocked = post(page, "ops_read", "again").json()["actions"][key]["blocked"]["retry"]
    denied = post(page, "ops_spawn", "retry", **args, retry=key, expected_version=item["version"])
    assert denied.status_code == 403 and denied.json()["detail"] == blocked["reason"]
    assert not cli.opened


def test_a_launch_survives_a_chat_it_cannot_name(world, monkeypatch, caplog):  # noqa: F811
    from types import SimpleNamespace

    from backend import chatstore

    chat = world.data_root / "projects" / "app" / "chats" / VEGA
    chat.mkdir()
    (chat / "meta.json").write_text(json.dumps({"agent_id": VEGA, "session_ref": "session-Vega", "project": "app"}))

    def busy(*_, **__):
        raise TimeoutError("busy")

    monkeypatch.setattr(chatstore, "set_name", busy)
    runner = SimpleNamespace(root=world.data_root, spec=SimpleNamespace(name="Vega"), item=SimpleNamespace(id="Sol"))
    spawn.Runner.name_chat(runner, SimpleNamespace(agent_id=VEGA, session_ref="session-Vega"))
    assert "stays unnamed: busy" in caplog.text
