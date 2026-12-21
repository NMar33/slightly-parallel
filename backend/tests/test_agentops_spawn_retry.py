"""A replacement coordinator can resume a failed item with its original resources."""
import pytest
from fastapi import HTTPException

from backend.agentops import contract as c, spawn
from backend.agentops.store import Store
from tests.test_agentops_spawn import ATLAS, VEGA, setup, worktree  # noqa: F401
from tests.test_agentops_spawn_model import configure

NOVA = "ag-00000003"


def test_replacement(setup, monkeypatch):  # noqa: F811
    e = setup
    worktree(e)
    refs = {NOVA: "session-Nova", ATLAS: "session-Atlas", VEGA: "session-Vega"}
    monkeypatch.setattr(spawn.access, "member", lambda _, aid, project: {"session_ref": refs[aid]})
    with Store.open(e.root, "operator", write=True) as store:
        for aid in (ATLAS, NOVA):
            store.add(c.Grant, "grant", issuer="operator", agent_id=aid, session_ref=refs[aid],
                      actions=["spawn", "connect", "create_resource"],
                      scope=c.Scope(projects=["app"], limits={"spawn": 1}))
    e.cli.fail = "open"
    failed = spawn.run(e.view, ATLAS, e.body, hub=None)["items"][0]
    assert failed["retry"] and len(failed["resource_ids"]) == 2
    with Store.open(e.root, "operator", write=True) as store:
        seat = store.all(c.Participation)[0]
        store.edit(seat, "leave", left_at=c.timestamp())
        store.add(c.Participation, "join", agent_id=NOVA, hub_id=seat.hub_id,
                  session_ref=refs[NOVA], joined_at=c.timestamp())
    retry = e.body | dict(request_id="Nova", retry=failed["id"], expected_version=failed["version"])
    with Store.open(e.root, ATLAS, e.view) as store, pytest.raises(HTTPException) as denied:
        spawn.retry_owner(store, store.get(c.Item, failed["id"]))
    with pytest.raises(HTTPException) as error:
        spawn.run(e.view, ATLAS, retry, hub=None)
    assert denied.value.detail == error.value.detail and error.value.status_code == 403
    for actor in ("operator", NOVA):
        with Store.open(e.root, actor, e.view) as store:
            assert spawn.retry_owner(store, store.get(c.Item, failed["id"])) == NOVA
    e.cli.fail = ""
    result = spawn.run(e.view, NOVA, retry, hub=None)
    assert result["items"][0]["stage"] == "ready"
    assert spawn.run(e.view, NOVA, retry, hub=None) == result
    assert e.records(c.Launch)[0].initiator == ATLAS
    assert [i.coordinator_id for i in e.records(c.Item)] == [NOVA]
    assert sorted(p.agent_id for p in e.records(c.Participation) if not p.left_at) == sorted([NOVA, VEGA])
    assert [r.owner for r in e.records(c.Resource)] == [VEGA, VEGA]
    with Store.open(e.root, NOVA, e.view) as store:
        assert [event.actor for event in store.events() if event.reason == "retry"] == [NOVA]
        assert spawn.occupancy(store) == 1


def test_expected_per_item(setup):  # noqa: F811
    e = setup
    configure(e, "team")
    expected = e.run(preview=True)["expected"]
    assert expected["model"] == "Nova" and expected["model_source"] == "team"
    with Store.open(e.root, "operator", write=True) as store:
        store.edit(store.all(c.ProjectSettings)[0], "edit", tiers={"Sol": {"model": "Atlas", "cli": "codex"}})
    second = e.spec | dict(key="a", name="Astra", expected=e.run(preview=True)["expected"])
    e.spec["expected"] = expected
    e.body["items"].append(second)
    result = spawn.run(e.view, "operator", e.body, hub=None)
    failed, ready = result["items"]
    assert failed["error"] == "version_conflict" and failed["fields"] == ["model", "project_version"]
    assert ready["stage"] == "ready" and len(e.cli.opened) == len(e.records(c.Workspace)) == 1
    assert e.run() == failed


def test_changed_source_version(setup):  # noqa: F811
    e = setup
    configure(e, "team")
    e.spec["expected"] = e.run(preview=True)["expected"]
    with Store.open(e.root, "operator", write=True) as store:
        store.edit(store.all(c.Team)[0], "edit", name="Sirius")
    assert e.run()["fields"] == ["team_version"]
    assert not e.records(c.Workspace) and not e.cli.opened


def test_settings_changed_after_reservation(setup, monkeypatch):  # noqa: F811
    e = setup
    configure(e, "team")
    e.spec["expected"] = e.run(preview=True)["expected"]
    launch = spawn.Runner.launch

    def change(runner):
        with Store.open(e.root, "operator", write=True) as store:
            store.edit(store.all(c.Team)[0], "edit", model_defaults={"model": "Atlas"})
        return launch(runner)

    monkeypatch.setattr(spawn.Runner, "launch", change)
    result = e.run()
    assert result["error"] == "version_conflict" and "model" in result["fields"]
    assert not e.cli.opened and not e.records(c.Workspace) and result == e.run()


def test_model_binding_changed(setup):  # noqa: F811
    e = setup
    e.body["defaults"] = {"model": "Atlas"}
    e.spec["expected"] = e.run(preview=True)["expected"]
    with Store.open(e.root, "operator", write=True) as store:
        store.edit(store.all(c.ProjectSettings)[0], "edit", tiers={"Sol": {"model": "Atlas", "cli": "codex"}})
    assert e.run()["fields"] == ["project_version"]
    assert not e.cli.opened
