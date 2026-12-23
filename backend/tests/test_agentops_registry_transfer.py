"""Only a proved stop or a recorded release allows handing over the managed copy."""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from backend import termlib
from backend.terminal_hub import TerminalHub
from backend.agentops import contract as c, registry, registry_transfer as handoff
from backend.agentops.preview import Preview
from backend.agentops.store import Store
from tests.test_agentops_org import ATLAS, NOVA, world  # noqa: F401


@pytest.fixture
def place(world):  # noqa: F811
    def opening(actor="operator"):
        return Store.open(world.data_root, actor, world, write=True)

    with opening() as store:
        store.add(c.ProjectSettings, "configure", project="app", registry=True)
        team = store.add(c.Team, "create", projects=["app"], name="Atlas")
        hub = store.add(c.Hub, "hub", team_id=team.id, name="Sol", purpose="work")
        resources = [store.add(c.Resource, "register", project="app", kind=kind, creator=ATLAS,
                               address=kind, purpose="Sol", owner=ATLAS, created_at=c.timestamp(), status="active")
                     for kind in ("branch", "worktree", "environment")]
        work = store.add(c.Workspace, "ready", project="app", directory="Vega", writer_id=ATLAS,
                         ref="refs/heads/Vega", base_sha="a" * 40,
                         owned=[r.id for r in resources[:2]], shared=[resources[-1].id])
        for resource in resources:
            store.add(c.Use, "using", workspace_id=work.id, resource_id=resource.id, agent_id=ATLAS)
        old = store.add(c.Participation, "join", agent_id=ATLAS, hub_id=hub.id, session_ref="Atlas",
                        workspace_id=work.id, joined_at=c.timestamp())
        new = store.add(c.Participation, "join", agent_id=NOVA, hub_id=hub.id, session_ref="Nova",
                        joined_at=c.timestamp())
    data = dict(action="stop_writer", project="app", participation_id=old.id, expected_version=work.version)
    return SimpleNamespace(opening=opening, old=old, new=new, place=work, data=data, shared=resources[-1])


def test_release_then_transfer(place):
    e = place
    with e.opening(NOVA) as store, pytest.raises(HTTPException) as error:
        registry.edit(store, e.data)
    assert error.value.status_code == 403
    with e.opening(ATLAS) as store:
        assert registry.edit(Preview(store), e.data)["version"] == 2
        assert store.get(c.Workspace, e.place.id) == e.place
        assert registry.edit(store, e.data)["writer_id"] is None
    with e.opening() as store:
        assert registry.stop_writer(store, e.old, hub=None, expected_version=2).writer_id is None
        result = registry.transfer(store, e.old, e.new, expected_version=2)
        assert result.writer_id == NOVA and result.version == 3
    with e.opening() as store:
        assert store.get(c.Resource, e.shared.id) == e.shared
        from backend.agentops import registry_read
        objects = []
        registry_read.project_records(store, "app", objects, {})
        tree, = [row for row in objects if row.get("kind") == "worktree"]
        assert tree["ref"] == "refs/heads/Vega" and tree["base_sha"] == "a" * 40
        for key in e.place.owned:
            assert store.get(c.Resource, key).owner == NOVA
            assert [u.agent_id for u in store.all(c.Use) if u.resource_id == key and not u.ended_at] == [NOVA]
        assert [u.agent_id for u in store.all(c.Use) if u.resource_id == e.shared.id and not u.ended_at] == [ATLAS]
        with pytest.raises(HTTPException) as error:
            registry.transfer(store, e.old, e.new, expected_version=2)
        assert error.value.status_code == 409


def test_operator_input_invalidates_stop(place):
    e = place
    with e.opening(ATLAS) as store:
        registry.edit(store, e.data)
    with e.opening() as store:
        store.add(c.Observation, "input", source="cli", at=c.timestamp(), fact="operator_input", external_id=e.old.id)
    with e.opening() as store, pytest.raises(HTTPException) as error:
        registry.stop_writer(store, e.old, expected_version=2, hub=None)
    assert error.value.status_code == 409 and "reconciliation_required" in str(error.value.detail)
    with e.opening(ATLAS) as store:
        registry.edit(store, e.data | {"expected_version": 2})
    with e.opening() as store:
        assert registry.stop_writer(store, e.old, expected_version=3, hub=None).writer_id is None


@pytest.mark.parametrize("case", ["active", "mismatch", "unproved", "conflict", "stopped"])
def test_stop_proof(place, monkeypatch, case):
    e = place
    monkeypatch.setattr(handoff.tablink, "chat_meta", lambda *_: dict(
        agent_id=ATLAS, terminal="Sol", session_ref="Vega" if case == "mismatch" else "Atlas", project="app"))
    hub = TerminalHub(lambda *_: pytest.fail(), lambda *_: None)
    monkeypatch.setattr(hub, "listed", lambda *a, **kw: dict(
        backend="tmux", server="42", agent_id=ATLAS, project="app", state="working" if case == "active" else "ended"))
    monkeypatch.setattr(termlib, "tmux_server_pid", lambda *_: "42")
    monkeypatch.setattr(termlib, "tmux_ended", lambda *_: case != "unproved")
    if case == "conflict":
        with e.opening() as store:
            store.add(c.Use, "using", resource_id=e.place.owned[-1], agent_id=NOVA)
    if case == "stopped":
        with e.opening() as store:
            stopped = registry.stop_writer(store, e.old, expected_version=1, hub=hub)
            assert registry.transfer(store, e.old, e.new, expected_version=stopped.version).writer_id == NOVA
        return
    with pytest.raises(HTTPException) as error, e.opening() as store:
        stopped = registry.stop_writer(store, e.old, expected_version=1, hub=hub)
        registry.transfer(store, e.old, e.new, expected_version=stopped.version)
    assert error.value.status_code == 409
    with e.opening() as store:
        assert store.get(c.Workspace, e.place.id) == e.place
        assert all(r.owner == ATLAS for r in store.all(c.Resource))
