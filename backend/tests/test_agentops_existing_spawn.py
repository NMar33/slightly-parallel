"""A selected existing folder never falls back to the project directory."""
import pytest
from fastapi import HTTPException

from backend.agentops import contract as c, spawn
from tests.test_agentops_spawn import setup  # noqa: F401


def test_missing_selection(setup):  # noqa: F811
    setup.spec["workspace"] = {"type": "existing"}
    with pytest.raises(HTTPException) as error:
        setup.run()
    assert error.value.status_code == 422 and not setup.cli.opened


def select(e, access="writer"):
    path = e.trees / "Nova"
    path.mkdir()
    e.spec["workspace"] = dict(type="existing", root=str(e.trees), path="Nova", access=access, purpose="Sol")
    return path


def test_launch(setup):  # noqa: F811
    e = setup
    path = select(e)
    assert "error" not in e.run(preview=True)
    assert not e.records(c.Resource)
    first = e.run()
    assert first["stage"] == "ready" and first == e.run()
    assert e.cli.opened[0][1] == path and not list(path.iterdir())
    resource, = e.records(c.Resource)
    assert resource.purpose == "Sol" and resource.owner == "operator"
    place, = e.records(c.Workspace)
    assert place.shared == [resource.id] and not place.owned and place.writer_id == first["agent_id"]
    assert "directory_identity" not in str(first)
    e.spec["workspace"] = dict(type="existing", access="writer", resource_id=resource.id,
                               resource_version=resource.version)
    assert e.run(request_id="Atlas", preview=True)["error"] == "occupied"
    assert e.run(request_id="Atlas")["error"] == "occupied"
    assert len(e.records(c.Use)) == 1
    e.spec["workspace"]["access"] = "reader"
    assert e.run(request_id="Astra", preview=True)["remaining_users"] == 1


def test_reader(setup):  # noqa: F811
    e = setup
    select(e, "reader")
    assert e.run()["stage"] == "ready"
    assert not e.records(c.Workspace)[0].writer_id and len(e.records(c.Use)) == 1
    assert "Read-only" in e.cli.briefs[0]


def test_failure_releases_writer(setup):  # noqa: F811
    e = setup
    select(e)
    e.cli.fail = "open"
    first = e.run()
    assert first["retry"] and not e.records(c.Use)
    e.cli.fail = ""
    assert e.run(request_id="Astra")["stage"] == "ready"
    assert len(e.records(c.Resource)) == len(e.records(c.Use)) == 1


def test_concurrent_writers(setup, monkeypatch):  # noqa: F811
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    e = setup
    select(e)
    entered, proceed = Event(), Event()
    original = e.cli.open

    def pause(*args):
        entered.set()
        assert proceed.wait(15)
        original(*args)

    monkeypatch.setattr(e.cli, "open", pause)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(e.run)
        try:
            assert entered.wait(15)
            assert e.run(request_id="Astra")["error"] == "occupied"
        finally:
            proceed.set()
        assert first.result()["stage"] == "ready"
    assert len(e.records(c.Use)) == len(e.cli.opened) == 1


def test_previous_parameters(setup):  # noqa: F811
    e = setup
    item = e.run()
    saved = e.records(c.Item)[0]
    assert item["parameters"]["workspace"] == dict(type="project", branch="", base="", path="", root="")
    assert spawn.Runner.saved_spec(saved).workspace == spawn.Place(type="project")


@pytest.mark.parametrize("access", ["reader", "writer"])
def test_transfer_keeps_owner(setup, access):  # noqa: F811
    e = setup
    select(e, access)
    launch = e.run()
    with spawn.Store.open(e.root, "operator", e.view, write=True) as store:
        seat = store.get(c.Participation, launch["participation_id"])
        place = store.get(c.Workspace, seat.workspace_id)
        if place.writer_id:
            place = store.edit(place, "stopped", writer_id=None)
        successor = store.add(c.Participation, "join", hub_id=seat.hub_id, agent_id="ag-00000003",
                              session_ref="Nova", joined_at=c.timestamp())
        updated = spawn.registry.transfer(store, seat, successor, expected_version=place.version)
        assert updated.writer_id == (successor.agent_id if access == "writer" else None)
        assert [u.agent_id for u in spawn.registry.active_uses(store)] == [successor.agent_id]
        assert store.get(c.Resource, place.shared[0]).owner == "operator"


def test_registered_reader_alongside_writer(setup, monkeypatch):  # noqa: F811
    e = setup
    select(e)
    writer = e.run()
    resource, = e.records(c.Resource)
    e.spec["workspace"] = dict(type="existing", access="reader", resource_id=resource.id,
                               resource_version=resource.version)
    monkeypatch.setattr(e.cli, "identify", lambda *_: c.Agent(agent_id="ag-00000003", session_ref="Nova", home="app"))
    monkeypatch.setattr(spawn.roles.msgdeliver, "chat_meta",
                        lambda *_: {"agent_id": "ag-00000003", "session_ref": "Nova"})
    second = e.run(request_id="Nova")
    assert second["stage"] == "ready" and second["remaining_users"] == 1
    assert len(e.records(c.Use)) == 2 and e.records(c.Resource) == [resource]
    assert {p.writer_id for p in e.records(c.Workspace)} == {writer["agent_id"], None}


def test_existing_retry_identity(setup):  # noqa: F811
    e = setup
    path = select(e)
    e.cli.fail = "open"
    first = e.run()
    path.rename(e.trees / "Astra")
    path.mkdir()
    e.cli.fail = ""
    result = e.run(request_id="Sol", retry=first["id"], expected_version=first["version"])
    assert result["error"] == "reconciliation_required" and not e.cli.opened


def test_registered_version(setup):  # noqa: F811
    e = setup
    select(e)
    e.cli.fail = "open"
    e.run()
    resource, = e.records(c.Resource)
    e.spec["workspace"] = dict(type="existing", access="writer", resource_id=resource.id,
                               resource_version=resource.version + 1)
    assert e.run(request_id="Sol", preview=True)["error"] == "version_conflict"
    assert e.run(request_id="Sol")["error"] == "version_conflict"
    assert not e.records(c.Use)


def test_retry_created_folder_respects_existing_writer(setup):  # noqa: F811
    e = setup
    e.spec["workspace"] = dict(type="directory", path="Nova")
    e.cli.fail = "open"
    first = e.run()
    e.cli.fail = ""
    resource, = e.records(c.Resource)
    e.spec["workspace"] = dict(type="existing", access="writer", resource_id=resource.id,
                               resource_version=resource.version)
    assert e.run(request_id="Sol")["stage"] == "ready"
    e.spec["workspace"] = dict(type="directory", path="Nova")
    retry = e.run(request_id="Astra", retry=first["id"], expected_version=first["version"])
    assert retry["error"] == "occupied" and len(e.cli.opened) == 1


def test_unconfirmed_session_keeps_writer(setup, monkeypatch):  # noqa: F811
    e = setup
    path = select(e)
    moved = e.trees / "Sol"
    identify = e.cli.identify

    def change(*args):
        path.rename(moved)
        return identify(*args)

    monkeypatch.setattr(e.cli, "identify", change)
    assert e.run()["error"] == "reconciliation_required"
    moved.rename(path)
    assert e.run(request_id="Astra")["error"] == "occupied"
    assert len(e.cli.opened) == 1


def test_transfer_after_operator_input_requires_confirmation(setup):  # noqa: F811
    e = setup
    select(e)
    item = e.run()
    with spawn.Store.open(e.root, "operator", e.view, write=True) as store:
        place = store.get(c.Workspace, item["workspace_id"])
        place = store.edit(place, "stopped", writer_id=None)
        store.add(c.Observation, "input", source="cli", at=c.timestamp(), fact="operator_input",
                  external_id=item["participation_id"])
    with spawn.Store.open(e.root, "operator", e.view, write=True) as store:
        resource = store.get(c.Resource, place.shared[0])
        with pytest.raises(HTTPException) as error:
            spawn.registry.edit(store, dict(action="transfer", project="app", resource_id=resource.id,
                                             expected_version=resource.version, to=item["agent_id"]))
        assert error.value.detail["code"] == "reconciliation_required"


def test_existing_head_is_not_creation_base(setup):  # noqa: F811
    from backend.agentops import registry_read, workspace_recovery
    from backend.agentops.workspace import git

    e = setup
    repo, tree = e.trees / "Sol", e.trees / "Nova"
    repo.mkdir()
    git(repo, "init", "-b", "Sol")
    git(repo, "-c", "user.name=Atlas", "-c", "user.email=atlas@example.invalid",
        "commit", "--allow-empty", "-m", "Atlas")
    git(repo, "worktree", "add", "-b", "Vega", str(tree))
    e.spec["workspace"] = dict(type="existing", root=str(e.trees), path="Nova", access="writer", purpose="Sol")
    assert e.run()["stage"] == "ready"
    objects = []
    with spawn.Store.open(e.root, "operator", e.view) as store:
        registry_read.project_records(store, "app", objects, {})
    saved, = [row for row in objects if row.get("kind") == "worktree"]
    assert saved["ref"] == "refs/heads/Vega" and saved["base_sha"] is None
    place, = e.records(c.Workspace)
    assert next(row for row in objects if row["id"] == place.id)["base_sha"] is None
    assert place.base_sha == git(repo, "rev-parse", "HEAD")
    assert workspace_recovery.preview(e.root, place.id)["last_sha"] is None
