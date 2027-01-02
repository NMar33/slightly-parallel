"""Create only under a configured root and never claim a replacement on retry."""
import json

import pytest

from backend import agent_roles, app_settings, termlib
from backend.agentops import contract as c, spawn, workspace
from backend.agentops.store import Store
from tests.agentops_agent import AgentOps
from tests.test_agentops_commands import page, post  # noqa: F401
from tests.test_agentops_org import world  # noqa: F401
from tests.test_codex_identity import _Api
from tests.test_agentops_spawn import ATLAS, CLI, VEGA, link_directory, setup  # noqa: F401


def new_folder(env, monkeypatch):
    def no_git(*args, **kwargs):
        pytest.fail("unexpected Git command")

    monkeypatch.setattr(workspace, "git", no_git)
    monkeypatch.setattr(spawn, "git", no_git)
    env.spec.update(start="wait", workspace=dict(type="directory", path="Vega"))
    return env.trees / "Vega"


def again(env, first):
    return env.run(request_id="Sol", retry=first["id"], expected_version=first["version"])


@pytest.mark.parametrize("case", ["outside", "symlink", "occupied", "registered", "branch", "unknown_root", "free"])
def test_directory_preview_matches_launch(setup, monkeypatch, case):  # noqa: F811
    e = setup
    path = new_folder(e, monkeypatch)
    request = e.spec["workspace"]
    if case == "outside":
        request["path"] = "../Nova"
    elif case == "symlink":
        link_directory(e.trees / "Astra", e.repo, "symlink")
        request["path"] = "Astra/Vega"
    elif case == "occupied":
        path.mkdir()
    elif case == "registered":
        with Store.open(e.root, "operator", write=True) as store:
            spawn.registry.register(store, None, "directory", str(path), project="app",
                                    creator="operator", owner="operator", purpose="Astra")
    elif case == "branch":
        request["branch"] = "Nova"
    elif case == "unknown_root":
        request["root"] = str(e.repo)
    with Store.open(e.root, "operator") as store:
        before = store.cursor
    preview = e.run(preview=True)
    with Store.open(e.root, "operator") as store:
        assert store.cursor == before
    assert not e.cli.opened and path.exists() == (case == "occupied")
    assert not (e.repo / "Vega").exists() and not (e.trees.parent / "Nova").exists()
    result = e.run()
    if case == "free":
        assert not preview.get("error") and not preview.get("failure")
        assert result["stage"] == "ready" and path.is_dir()
    else:
        if case in ("occupied", "registered"):
            assert preview["error"] == result["error"] == "occupied"
        else:
            assert preview["failure"] == result["failure"] == "invalid_workspace"
        assert preview["reason"] == result["reason"] and preview["reason_code"] == result["reason_code"]
        assert not e.cli.opened


def test_directory(setup, monkeypatch):  # noqa: F811
    e = setup
    path = new_folder(e, monkeypatch)
    e.cli.fail = "open"
    first = e.run()
    assert first["retry"] and e.run() == first and path.is_dir()
    assert e.records(c.Resource)[0].owner == ATLAS
    e.cli.fail = ""
    result = again(e, first)
    assert result["stage"] == "ready" and result["id"] == first["id"]
    assert again(e, first) == result and len(e.cli.opened) == 1 and e.cli.opened[0][1] == path
    assert [(r.kind, r.owner) for r in e.records(c.Resource)] == [("directory", VEGA)]
    assert e.records(c.Workspace)[0].writer_id == VEGA
    assert e.records(c.Item)[0].parameters["directory_identity"]
    assert "directory_identity" not in str([first, result])


def test_move(setup, monkeypatch):  # noqa: F811
    e = setup
    path = new_folder(e, monkeypatch)
    e.cli.fail = "open"
    first = e.run()
    path.rename(e.trees / "Nova")
    path.mkdir()
    e.cli.fail = ""
    result = again(e, first)
    assert result["error"] == "reconciliation_required" and result["reconciliation"]
    assert "restore" in result["reason"] and not result["retry"] and not e.cli.opened
    assert path.is_dir() and e.records(c.Resource)[0].owner == ATLAS


def test_missing_identity(setup, monkeypatch):  # noqa: F811
    e = setup
    new_folder(e, monkeypatch)
    e.cli.fail = "open"
    first = e.run()
    with Store.open(e.root, "operator", write=True) as store:
        old = store.get(c.Item, first["id"])
        store.edit(old, "restore", parameters=first["parameters"])
    result = again(e, e.run())
    assert result["reconciliation"] and not result["retry"]


def test_race(setup, monkeypatch):  # noqa: F811
    e = setup
    path = new_folder(e, monkeypatch)
    reserve = workspace.reserve

    def race(folder):
        folder.mkdir()
        (folder / "Nova").write_text("Sol")
        return reserve(folder)

    monkeypatch.setattr(workspace, "reserve", race)
    first = e.run()
    assert first["error"] == "occupied" and first["retry"] and not e.records(c.Resource)
    monkeypatch.setattr(workspace, "reserve", reserve)
    e.spec["workspace"]["path"] = "Astra"
    assert again(e, first)["stage"] == "ready"
    assert (path / "Nova").read_text() == "Sol" and e.cli.opened[0][1] == e.trees / "Astra"


def test_escape(setup, monkeypatch):  # noqa: F811
    e = setup
    path = new_folder(e, monkeypatch)
    path.symlink_to(e.repo, target_is_directory=True)
    for key, kwargs in [("Atlas", {"path": "Vega/Nova"}), ("Sol", {"path": "../Nova"}),
                        ("Sirius", {"path": "Nova", "root": str(e.repo)})]:
        e.spec["workspace"].update(kwargs)
        assert e.run(request_id=key)["failure"] == "invalid_workspace"
    assert not (e.repo / "Nova").exists() and not e.cli.opened and not e.records(c.Resource)


def test_changed_before_start(setup, monkeypatch):  # noqa: F811
    e = setup
    path = new_folder(e, monkeypatch)
    begin = spawn.Runner.begin

    def move(runner, operation, **changes):
        begin(runner, operation, **changes)
        if operation == "session":
            path.rename(e.trees / "Nova")
            path.mkdir()

    monkeypatch.setattr(spawn.Runner, "begin", move)
    result = e.run()
    assert result["reconciliation"] and not e.cli.opened
    assert e.records(c.Resource)[0].owner == ATLAS


def test_routes(page, world, monkeypatch):  # noqa: F811
    root = world.data_root
    folder = root / "projects/app"
    app_settings.save(root, {agent_roles.SETTING: True})
    monkeypatch.setattr(termlib, "registered_project_dirs", lambda _: {"app": folder})
    cli = CLI()
    cli.fail = "open"
    monkeypatch.setattr(spawn, "Terminal", lambda *_: cli)
    client = AgentOps(_Api(page), cwd=str(root))
    monkeypatch.setattr(client, "_ask_identity", lambda: {
        "agent_id": ATLAS, "project": "app", "session_id": "Atlas", "identity_source": "thread"})
    team = post(page, "ops_graph", "Atlas", name="Atlas", changes=[
        {"op": "hub", "key": "lead", "purpose": "coordinate", "name": "Atlas"},
        {"op": "join", "hub_id": "lead", "to": ATLAS},
        {"op": "hub", "key": "work", "purpose": "work", "name": "Vega", "manager_id": "lead"}]).json()
    assert post(page, "ops_config", "Vega", settings={"registry": True, "create_roots": [str(folder)]}).is_success
    assert post(page, "ops_access", "Nova", to=ATLAS, grant={
        "actions": ["spawn", "connect", "create_resource"], "scope": {"projects": ["app"]}}).is_success
    spec: dict = dict(key="Vega", name="Vega", hub_id=team["ids"]["work"], role_id="worker", mode="new",
                cli="codex", start="wait", workspace={"type": "directory", "path": "Vega"})
    args = {"team_id": team["team_id"], "items": [spec]}
    answers = [team]
    answers.append(post(page, "ops_spawn", "Nova", **args, preview=True).json())
    assert not (folder / "Vega").exists()
    for via_mcp, name in [(True, "Sol"), (False, "Astra")]:
        spec["workspace"]["path"] = name

        def launch(key, via_mcp=via_mcp, **other):
            if via_mcp:
                value = client.call("ops_spawn", args | {"request_id": key} | other)
            else:
                value = post(page, "ops_spawn", key, **args, **other).json()
            answers.append(value)
            return value

        first = launch(name)
        assert first["items"][0]["retry"] and (folder / name).is_dir()
        with Store.open(root, "operator", world, write=True) as store:
            item = store.get(c.Item, first["items"][0]["id"])
            item = store.edit(item, "marker", parameters=item.parameters | {"terminal_identity": {"backend": "tmux"}})
            assert "terminal_identity" not in spawn.Runner.saved_spec(item).model_dump()
        replay = launch(name)
        assert replay["items"][0]["version"] == item.version
        assert replay["items"][0] == first["items"][0] | {"version": item.version}
        launch(name, preview=True)
        conflict = post(page, "ops_spawn", name, **args, defaults={"start": "go"})
        if not via_mcp:
            assert conflict.status_code == 409
        answers.append(conflict.json())
        assert launch(name + "Vega")["items"][0]["error"] == "occupied"
        answers.extend([post(page, "ops_read", "Sol").json(), client.call("ops_read", {})])
        assert any(r["type"] == "Item" for r in answers[-2]["objects"])
        assert any(r["type"] == "Team" for r in answers[-1]["objects"])
    with Store.open(root, "operator", world) as store:
        assert sum("directory_identity" in r.parameters for r in store.all(c.Item)) == 2
    for key in ("directory_identity", "scan_notice", "terminal_identity"):
        assert key not in json.dumps(answers)


def test_temporary(setup, monkeypatch):  # noqa: F811
    from datetime import datetime

    e = setup
    new_folder(e, monkeypatch)
    expiry = "2031-01-01T12:00:00+02:00"
    e.spec["workspace"].update(temporary=True, expires_at=expiry)
    assert e.run(preview=True)["parameters"]["workspace"]["temporary"]
    assert not e.records(c.Resource)
    e.cli.fail = "open"
    first = e.run()
    assert e.records(c.Workspace)[0].temporary
    assert e.records(c.Resource)[0].owner == ATLAS
    e.cli.fail = ""
    assert again(e, first)["stage"] == "ready"
    resource, = e.records(c.Resource)
    assert resource.owner == VEGA and resource.expires_at == datetime.fromisoformat(expiry)


def test_invalid_lifetime(setup, monkeypatch):  # noqa: F811
    from fastapi import HTTPException

    e = setup
    path = new_folder(e, monkeypatch)
    for kind, expiry in (("directory", None), ("worktree", "2031-01-01T12:00:00"),
                         ("project", "2031-01-01T12:00:00Z"), ("existing", None)):
        e.spec["workspace"].update(type=kind, temporary=True, expires_at=expiry)
        for preview in (True, False):
            with pytest.raises(HTTPException) as error:
                e.run(preview=preview)
            assert error.value.status_code == 422 and error.value.detail != "Invalid launch parameters"
    assert not e.records(c.Item) and not e.cli.opened and not path.exists()
