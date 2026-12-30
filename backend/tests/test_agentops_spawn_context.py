"""New identities, fork access and the actual SP handover packet."""
import json

import pytest

from backend import app_settings, memberships
from backend.agentops import contract as c, spawn, spawn_context as context
from backend.agentops.access import member
from backend.agentops.store import Store
from backend.db import ViewStore
from tests.conftest import make_chat
from tests.test_agentops_spawn import ATLAS, VEGA, setup  # noqa: F401


def source(e, monkeypatch, tool="claude-code"):
    e.spec.update(source_agent_id=ATLAS, cli=tool)
    meta = dict(agent_id=ATLAS, session_ref="session-Atlas", tool=tool, project="app")
    monkeypatch.setattr(spawn.access, "member", lambda _, aid, project:
                        meta if aid == ATLAS else {"agent_id": VEGA, "session_ref": "session-Vega"})
    transcript = e.root / "Atlas.jsonl"
    transcript.write_text(json.dumps({"type": "user", "sessionId": meta["session_ref"]}), encoding="utf-8")
    monkeypatch.setattr(context.usagebackfill, "find_transcript", lambda *_: transcript)
    return meta


@pytest.mark.parametrize("case", ["copy", "historical", "unsupported", "unsafe", "same", "ancestor", "missing"])
def test_fork(setup, monkeypatch, case):  # noqa: F811
    e = setup
    e.spec.update(mode="fork")
    meta = source(e, monkeypatch, "opencode" if case == "unsupported" else "claude-code")
    if case == "unsafe":
        e.spec["source_agent_id"] = "ag-00000003"
        monkeypatch.setattr(spawn.access, "member", lambda _, aid, project:
                            meta if aid == ATLAS else {**meta, "agent_id": aid, "session_ref": "Sol\n"})
    if case == "ancestor":
        (e.root / "Atlas.jsonl").write_text(json.dumps({"forkedFrom": {"sessionId": "Sol"}}))
    if case == "missing":
        monkeypatch.setattr(context.usagebackfill, "find_transcript", lambda *_: None)
    if case == "historical":
        monkeypatch.setattr(memberships, "read_ledger", lambda _: ([dict(agent_id=ATLAS, project="Sol")], 0))
    monkeypatch.setattr(memberships, "agent_view", lambda *a, **k:
                        memberships.AgentView(ATLAS, ["app"], "app", 1, ("app",)))
    if case == "same":
        monkeypatch.setattr(e.cli, "identify", lambda *_: c.Agent(agent_id=ATLAS, session_ref="session-Atlas", home="app"))
    commands = []

    def start(sid, project, name, directory, command):
        commands.append(command)
        e.cli.opened.append((sid, directory))

    monkeypatch.setattr(e.cli, "start", start, raising=False)
    preview = e.run(preview=True)
    assert not commands
    item = e.run()
    if case in ("unsupported", "historical", "unsafe", "ancestor", "missing"):
        assert not commands and not e.records(c.Workspace)
        assert item["error"] == preview["error"] == "cli_unavailable"
    else:
        assert commands == ["claude -r session-Atlas --fork-session"]
        if case == "copy":
            assert item["stage"] == "ready" and "Fork" in e.cli.briefs[0]
            assert "Память SP не передана" in item["parameters"]["context_reason"] in e.cli.briefs[0]
        else:
            assert item["stage"] == "failed" and not e.cli.briefs


@pytest.mark.parametrize("expected", ["inherited", "empty", "denied", "unknown"])
def test_inherit(setup, monkeypatch, expected):  # noqa: F811
    e = setup
    e.spec.update(mode="inherit")
    source(e, monkeypatch)
    turns = [] if expected == "empty" else [("2026-09-01T10:00:00", "Astra", "Sirius")]
    make_chat(e.root, "app", ATLAS, turns, session_ref="session-Atlas")
    make_chat(e.root, "app", VEGA, [], session_ref="session-Vega")
    project = e.root / "projects" / "app"
    (project / "goals.csv").write_text("id,goal_text\n", encoding="utf-8")
    (e.root / "settings.json").write_text(json.dumps({"memory": {"enabled": expected != "denied"}}))
    view = ViewStore(data_root=e.root)
    load = app_settings.load
    monkeypatch.setattr(app_settings, "load", lambda root: load(root) | {"agents.multi_agent_development": True})
    if expected == "unknown":
        def fail(*args, **kwargs):
            raise OSError("Sirius")
        monkeypatch.setattr(context.chatmemory, "assemble_memory_context", fail)
    lineage = project / "chats" / VEGA / "memory" / "lineage.json"
    assert not spawn.run(view, "operator", e.body | {"preview": True}, hub=None)["items"][0].get("error")
    assert not lineage.exists()
    item = spawn.run(view, "operator", e.body, hub=None)["items"][0]
    assert item["stage"] == "ready" and item["inherit"] == expected, item
    assert item["reason"] == item["parameters"]["context_reason"]
    assert item["reason"] in e.cli.briefs[0] and "Inherit" in e.cli.briefs[0]
    assert "Sirius" not in e.cli.briefs[0] and "Sirius" not in json.dumps(item)
    assert lineage.exists() == (expected in ("inherited", "unknown"))
    if lineage.exists():
        link = json.loads(lineage.read_text())["inherited_from"][0]
        assert link["chat"] == ATLAS and link["up_to_turn"] == 1
    assert spawn.run(view, "operator", e.body, hub=None)["items"][0] == item
    assert len(e.cli.briefs) == 1


def test_other_sources_are_not_proof():
    packet = {"packet": "Sol", "meta": {"transfer": {
        "transferred": [{"chat_id": VEGA, "messages": 1}], "not_transferred": []}}}
    assert context.outcome(packet, ATLAS) == context.UNKNOWN


def test_changed_source_stops_before_start(setup, monkeypatch):  # noqa: F811
    e = setup
    e.spec.update(mode="fork")
    meta = source(e, monkeypatch)
    monkeypatch.setattr(memberships, "agent_view", lambda *a, **k:
                        memberships.AgentView(ATLAS, ["app"], "app", 1, ("app",)))
    monkeypatch.setattr(e.cli, "check", lambda *_: meta.update(session_ref="Sol"))
    result = e.run()
    assert result["stage"] == "failed" and not e.cli.opened and not e.records(c.Workspace)


@pytest.mark.parametrize("mode", ["fork", "inherit"])
@pytest.mark.parametrize("case", ["self", "subordinate", "other_team", "other_project", "outside", "off"])
def test_agent_scope(setup, monkeypatch, mode, case):  # noqa: F811
    e = setup
    e.spec.update(mode=mode)
    meta = source(e, monkeypatch)
    aid = ATLAS if case in ("self", "off") else "ag-00000003"
    e.spec["source_agent_id"] = aid
    child = dict(meta, session_ref="session-Nova", agent_id=aid,
                 project="Sol" if case == "other_project" else "app")
    monkeypatch.setattr(spawn.access, "member", lambda _, key, project: meta if key == ATLAS else child)
    monkeypatch.setattr(memberships, "agent_view", lambda _, key, **k:
                        memberships.AgentView(key, ["app"], "app", 1, ("app",)))
    if aid != ATLAS:
        (e.root / "Atlas.jsonl").write_text(json.dumps({"type": "user", "sessionId": child["session_ref"]}))
    (e.root / "settings.json").write_text(json.dumps({"memory": {"enabled": case != "off"}}))
    with Store.open(e.root, "operator", write=True) as store:
        team = e.body["team_id"]
        store.add(c.Grant, "grant", issuer="operator", agent_id=ATLAS, session_ref="session-Atlas",
                  actions=["spawn", "connect", "graph"], scope=c.Scope(projects=["app"], team_ids=[team]))
        if case in ("other_team", "subordinate", "other_project"):
            hub = e.spec["hub_id"]
            if case == "other_team":
                other = store.add(c.Team, "team", name="Sol", projects=["app"])
                hub = store.add(c.Hub, "hub", team_id=other.id, name="Sol", purpose="work").id
            store.add(c.Participation, "join", hub_id=hub, agent_id=aid,
                      session_ref=child["session_ref"], joined_at=c.timestamp())
    preview = spawn.run(e.view, ATLAS, e.body | {"preview": True}, hub=None)["items"][0]
    if case in ("self", "subordinate", "other_team", "outside"):
        assert not preview.get("error"), preview
    else:
        failed = spawn.run(e.view, ATLAS, e.body, hub=None)["items"][0]
        assert failed["error"] == preview["error"] == "forbidden"
        assert failed["reason"] == ("Memory is off at the source" if case == "off" else "Context source unavailable")
        assert not e.records(c.Workspace) and not e.cli.opened


def test_fork_settings(setup, monkeypatch):  # noqa: F811
    e = setup
    e.spec.update(mode="fork")
    source(e, monkeypatch)
    monkeypatch.setattr(memberships, "agent_view", lambda *a, **k:
                        memberships.AgentView(ATLAS, ["app"], "app", 1, ("app",)))
    with Store.open(e.root, "operator", write=True) as store:
        store.edit(store.all(c.ProjectSettings)[0], "defaults", model_defaults={"model": "Astra", "cli": "codex"})
    preview = e.run(preview=True)
    assert not preview.get("error") and preview["parameters"]["model_source"] == "cli_default"
    e.spec.pop("cli")
    assert e.run(preview=True)["parameters"]["cli"] == "claude-code"
    assert e.run(preview=True, defaults={"model": "Astra"})["error"] == "cli_unavailable"
    e.spec["overrides"] = {"model": "Astra"}
    assert e.run(preview=True)["error"] == "cli_unavailable"


@pytest.mark.parametrize("case", ["ok", "outside", "off", "mixed", "mismatch", "incomplete"])
def test_native_parent(setup, monkeypatch, case):  # noqa: F811
    e = setup
    e.spec.update(mode="fork", source_agent_id=ATLAS)
    nova = "ag-00000003"
    make_chat(e.root, "app", ATLAS, [], session_ref="session-Atlas")
    make_chat(e.root, "app", nova, [("2026-09-01T10:00:00", "Nova", "Sol")], session_ref="session-Nova")
    (e.root / "settings.json").write_text(json.dumps({"memory": {"enabled": True},
                                                       "chats": {nova: {"memory": case != "off"}}}))
    view = ViewStore(data_root=e.root)
    context.memory_lineage.apply_inherit(e.root, self_agent_id=ATLAS, self_project="app",
                                         specs=[(nova, 1)], source="command", command_key="Atlas")
    if case == "outside":
        make_chat(e.root, "Sol", nova, [], session_ref="session-Nova")
    rows = [{"type": "user", "forkedFrom": {"sessionId": "session-Nova"}}]
    if case == "mixed":
        rows.append({"type": "user", "forkedFrom": {"sessionId": "session-Sol"}})
    if case != "incomplete":
        rows.append({"type": "user", "sessionId": "session-Sol" if case == "mismatch" else "session-Atlas"})
    (e.root / ATLAS).write_text("\n".join(json.dumps(row) for row in rows))
    (e.root / nova).write_text(json.dumps({"type": "user", "sessionId": "session-Nova"}))
    monkeypatch.setattr(context.usagebackfill, "find_transcript", lambda meta, *_: e.root / meta["agent_id"])
    monkeypatch.setattr(spawn.access, "member", member)
    monkeypatch.setattr(spawn.access.msgdeliver, "chat_meta", lambda _, key: dict(
        agent_id=key, session_ref="session-Atlas" if key == ATLAS else "session-Nova",
        project="app", tool="claude-code"))
    with Store.open(e.root, "operator", write=True) as store:
        store.add(c.Grant, "grant", issuer="operator", agent_id=ATLAS, session_ref="session-Atlas",
                  actions=["spawn", "connect", "graph"], scope=c.Scope(projects=["app"]))
        store.add(c.Participation, "join", hub_id=e.spec["hub_id"], agent_id=nova,
                  session_ref="session-Nova", joined_at=c.timestamp())
    preview = spawn.run(view, ATLAS, e.body | {"preview": True}, hub=None)["items"][0]
    if case == "ok":
        assert not preview.get("error"), preview
    elif case == "off":
        assert preview["reason"] == "Memory is off at the source"
    else:
        assert preview["error"]


def test_fork_confirmation(setup, monkeypatch):  # noqa: F811
    e = setup
    e.spec.update(mode="fork")
    source(e, monkeypatch)
    e.spec.pop("cli")
    monkeypatch.setattr(memberships, "agent_view", lambda *a, **k:
                        memberships.AgentView(ATLAS, ["app"], "app", 1, ("app",)))
    expected = e.run(preview=True)["expected"]
    assert expected["cli"] == "claude-code" and expected["cli_source"] == "fork"
    with Store.open(e.root, "operator", write=True) as store:
        store.edit(store.all(c.Team)[0], "edit", model_defaults={"cli": "codex", "model": "Astra"})
    invalid = e.run(preview=True, items=[e.spec | {"source_agent_id": None}])
    assert invalid["error"] and invalid["expected"]["cli"] == invalid["expected"]["model"] == ""
    assert expected["model_source"] == "cli_default" and not expected["model"]
    e.spec["expected"] = expected
    assert not e.run(preview=True).get("error")
    e.spec["expected"]["cli"] = "codex"
    assert e.run()["fields"] == ["cli"]
    assert not e.records(c.Workspace) and not e.cli.opened
