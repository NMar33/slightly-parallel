"""The selected repository stays pinned when the first checkout fails."""

import pytest
from fastapi import HTTPException

from backend.agentops import contract as c, spawn, workspace_recovery
from tests.test_agentops_spawn import git, setup, worktree  # noqa: F401


def alternate(e):
    project = e.repo
    e.repo = e.trees / "Nova"
    e.repo.mkdir()
    worktree(e)
    selected, e.repo = e.repo, project
    e.spec["workspace"]["repository"] = str(selected)
    return selected


def retry(e, item):
    return e.run(request_id="Sol", retry=item["id"], expected_version=item["version"])


def test_selected(setup, monkeypatch):  # noqa: F811
    e = setup
    repo = alternate(e)
    preview = e.run(preview=True)
    assert preview["repository"] == str(repo) and preview["base_sha"] == git(repo, "rev-parse", "trunk")
    assert not e.records(c.Item) and not (e.trees / "Vega").exists()
    e.cli.fail = "open"
    failed = e.run()
    place, = e.records(c.Workspace)
    assert place.repository == str(repo) and not (e.repo / ".git").exists()
    assert {r.repository for r in e.records(c.Resource)} == {str(repo)}
    e.cli.fail = ""
    assert retry(e, failed)["stage"] == "ready"
    assert workspace_recovery.preview(e.root, place.id)["state"] == "present"
    assert not (e.repo / ".git").exists()


def test_branch_only(setup, monkeypatch):  # noqa: F811
    e = setup
    repo = alternate(e)
    create = spawn.Worktree.create_branch

    def race(plan):
        create(plan)
        plan.path.mkdir()

    monkeypatch.setattr(spawn.Worktree, "create_branch", race)
    first = e.run()
    assert first["retry"] and first["failed_step"] == "worktree"
    record, = e.records(c.Resource)
    assert record.kind == "branch" and record.repository == str(repo)
    with spawn.Store.open(e.root, "operator", e.view) as store:
        assert spawn.observed(store, store.get(c.Item, first["id"]), "branch") == "branch at planned SHA"
    e.spec["workspace"]["path"] = "Astra"
    assert retry(e, first)["stage"] == "ready"
    assert git(e.trees / "Astra", "rev-parse", "HEAD") == git(repo, "rev-parse", "trunk")
    assert not (e.repo / ".git").exists()


def test_unknown_root(setup, monkeypatch):  # noqa: F811
    e = setup
    alternate(e)
    e.spec["workspace"]["root"] = str(e.repo)
    preview = e.run(preview=True)
    assert preview["failure"] == "invalid_workspace"
    failed = e.run()
    assert preview["reason_code"] == failed["reason_code"]
    assert failed["failure"] == preview["failure"] and failed["reason"] == preview["reason"]
    assert not e.records(c.Resource) and not e.cli.opened


def test_unavailable_base(setup, monkeypatch):  # noqa: F811
    e = setup
    repo = alternate(e)
    e.spec["workspace"]["base"] = "Sirius"
    assert e.run(preview=True)["failure"] == "invalid_workspace"
    assert e.run()["stage"] == "failed"
    assert not e.records(c.Resource) and not e.cli.opened and not (e.trees / "Vega").exists()
    assert git(repo, "branch", "--list") == "* trunk"


def test_selection_boundaries(setup, monkeypatch):  # noqa: F811
    e = setup
    alternate(e)
    outside = e.repo.parent / "Astra"
    outside.mkdir()
    e.spec["workspace"]["repository"] = str(e.trees / ".." / "Astra")
    assert e.run(preview=True)["failure"] == "invalid_workspace"
    for path in (outside, e.trees / "Nova/.git"):
        e.spec["workspace"]["repository"] = str(path)
        assert e.run(preview=True)["error"] == "forbidden"
    for kind in ("project", "existing", "directory"):
        e.spec["workspace"]["type"] = kind
        with pytest.raises(HTTPException) as error:
            e.run(preview=True)
        assert error.value.status_code == 422
    assert not e.records(c.Item) and not e.cli.opened


def test_symlink(setup, monkeypatch):  # noqa: F811
    e = setup
    alternate(e)
    link = e.trees / "Atlas"
    try:
        link.symlink_to(e.repo, target_is_directory=True)
    except OSError:
        pytest.skip("Cannot create directory links")
    e.spec["workspace"]["repository"] = str(link)
    assert e.run(preview=True)["failure"] == "invalid_workspace"
    assert e.run()["stage"] == "failed" and not e.records(c.Resource)


def test_project_missing(setup, monkeypatch):  # noqa: F811
    e = setup
    alternate(e)
    e.repo.rename(e.repo.parent / "Sirius")
    assert e.run(preview=True)["failure"] == "invalid_workspace"
    assert not e.records(c.Item)


def test_registry_holds_name(setup, monkeypatch):  # noqa: F811
    e = setup
    repo = alternate(e)
    with spawn.Store.open(e.root, "operator", write=True) as store:
        spawn.registry.register(store, None, "branch", "refs/heads/feat/vega", str(repo),
                                project="app", creator="operator", owner="operator", purpose="Astra")
    assert e.run(preview=True)["error"] == "occupied"
    assert e.run()["error"] == "occupied"
    assert git(repo, "branch", "--list") == "* trunk"


def test_changed_base(setup, monkeypatch):  # noqa: F811
    e = setup
    repo = alternate(e)
    e.spec["expected"] = e.run(preview=True)["expected"]
    git(repo, "-c", "user.name=Atlas", "-c", "user.email=atlas@example.invalid",
        "commit", "--allow-empty", "-m", "Vega")
    failed = e.run()
    assert failed["error"] == "version_conflict" and failed["fields"] == ["base_sha"]
    assert not e.records(c.Resource) and not e.cli.opened
    assert git(repo, "branch", "--list") == "* trunk"


def test_matching_base(setup, monkeypatch):  # noqa: F811
    e = setup
    alternate(e)
    e.spec["expected"] = e.run(preview=True)["expected"]
    assert e.run()["stage"] == "ready"
