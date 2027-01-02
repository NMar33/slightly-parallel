"""Exercise batch defaults through MCP translation, HTTP and server preflight."""
import pytest

from backend import agent_roles, app_settings, mcp, msgledger
from backend.agentops import spawn
from tests.agentops_agent import AgentOps
from tests.test_agentops_commands import page, post  # noqa: F401
from tests.test_agentops_org import ATLAS, world  # noqa: F401
from tests.test_codex_identity import _Api


def test_mcp_batch(page, world, monkeypatch):  # noqa: F811
    app_settings.save(world.data_root, {agent_roles.SETTING: True})
    team = post(page, "ops_graph", "team", name="Atlas", changes=[
        {"op": "hub", "key": "lead", "purpose": "coordinate", "name": "Atlas"},
        {"op": "join", "hub_id": "lead", "to": ATLAS},
        {"op": "hub", "key": "work", "purpose": "work", "name": "Vega", "manager_id": "lead"}]).json()
    grant, = [row["id"] for row in post(page, "ops_read", "grants").json()["objects"]
              if row["type"] == "Grant" and row["agent_id"] == ATLAS]
    client = AgentOps(_Api(page), cwd=str(world.data_root))
    monkeypatch.setattr(client, "_ask_identity", lambda: {
        "agent_id": ATLAS, "session_id": "Atlas", "project": "app", "identity_source": "thread"})
    monkeypatch.setattr(spawn.Runner, "prepare", lambda _: pytest.fail("Unexpected workspace operation"))
    defaults = {"hub_id": team["ids"]["work"], "role_id": "worker", "mode": "new", "cli": "codex",
                "tier": "Sol", "start": "wait", "workspace": {"type": "project"}}
    args = {"team_id": team["team_id"], "request_id": "Vega", "defaults": defaults,
            "items": [{"key": name, "name": name} for name in ("Vega", "Nova")]}
    snapshot = post(page, "ops_read", "read").json()
    assert "preview_spawn" in snapshot["actions"][team["team_id"]]["allowed"]
    journal = world.data_root / "agentops" / "commands.csv"
    before = journal.read_bytes()
    valid = args | {"defaults": {k: v for k, v in defaults.items() if k != "tier"}}
    monkeypatch.setattr(spawn.Terminal, "check", lambda *args: None)
    response = post(page, "ops_spawn", "preview", team_id=team["team_id"],
                    defaults=valid["defaults"], items=valid["items"], preview=True)
    assert response.is_success, response.text
    for checked in (response.json(), client.call("ops_spawn", valid | {"preview": True})):
        assert checked["preview"] and checked["changes"] == [] and checked["objects"] == []
        assert len(checked["items"]) == 2
        assert checked["items"][0]["parameters"]["model_source"] == "cli_default"
    for typo in (True, None):
        assert post(page, "ops_spawn", "typo", team_id=team["team_id"], defaults=valid["defaults"],
                    items=valid["items"], preveiw=typo).status_code == 422
        with pytest.raises(mcp.ApiError):
            client.call("ops_spawn", valid | {"preveiw": typo})
    assert journal.read_bytes() == before and not msgledger.read_rows(world.data_root)
    assert not any(row["type"] in {"Item", "Launch", "Workspace", "Effect"}
                   for row in post(page, "ops_read", "after").json()["objects"])
    launch = client.call("ops_spawn", args)
    assert post(page, "ops_access", "revoke", to=ATLAS, revoke_id=grant, expected_version=1).is_success
    assert client.call("ops_spawn", args) == launch
    with pytest.raises(mcp.ApiError, match="403:.*spawn grant"):
        client.call("ops_spawn", args | {"request_id": "Sirius"})
    assert [item["error"] for item in launch["items"]] == ["cli_unavailable"] * 2
