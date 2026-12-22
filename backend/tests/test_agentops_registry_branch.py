"""Standalone branch creation does not switch a working copy or claim an existing ref."""
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from fastapi import HTTPException

from backend.agentops import contract as c, registry_branch as branch, workspace
from tests.test_agentops_spawn import setup, worktree  # noqa: F401


@pytest.fixture
def repo(setup):  # noqa: F811
    e = setup
    worktree(e)
    e.body = dict(action="create_branch", project="app", request_id="Sol", branch="Vega",
                  purpose="Nova", expires_at=None)
    e.run = lambda **changes: branch.run(e.view, "operator", e.body | changes)
    (e.repo / "Astra").write_text("Sol")
    return e


def state(e):
    return (workspace.git(e.repo, "symbolic-ref", "HEAD"), workspace.git(e.repo, "rev-parse", "HEAD"),
            workspace.git(e.repo, "worktree", "list", "--porcelain"), (e.repo / "Astra").read_bytes())


def test_create_and_replay(repo):
    e = repo
    before = state(e)
    preview = e.run(preview=True)
    assert not e.records(c.Resource) and not e.records(c.Effect)
    assert workspace.git(e.repo, "branch", "--list", "Vega") == ""
    first = e.run()
    assert first == e.run()
    resource, = e.records(c.Resource)
    assert first == {"resource_id": resource.id, "version": 1}
    assert (resource.owner, resource.purpose, resource.address) == ("operator", "Nova", "refs/heads/Vega")
    assert resource.repository == str(e.repo) and resource.kind == "branch"
    assert workspace.git(e.repo, "rev-parse", "Vega") == before[1]
    assert state(e) == before and preview
    assert len(e.records(c.Effect)) == 1 and e.records(c.Effect)[0].status == "done"


def test_existing_ref(repo):
    e = repo
    workspace.git(e.repo, "branch", "Vega")
    workspace.git(e.repo, "-c", "user.name=Sol", "-c", "user.email=sol@example.invalid",
                  "commit", "--allow-empty", "-m", "Sol")
    before = state(e)
    old = workspace.git(e.repo, "rev-parse", "Vega")
    assert old != before[1]
    with pytest.raises(HTTPException) as error:
        e.run()
    assert error.value.detail["code"] == "occupied"
    assert not e.records(c.Resource) and state(e) == before
    assert workspace.git(e.repo, "rev-parse", "Vega") == old


def test_while_running(repo, monkeypatch):
    e = repo
    entered, proceed = Event(), Event()
    create = workspace.create_branch

    def pause(*args):
        entered.set()
        assert proceed.wait(20)
        create(*args)

    monkeypatch.setattr(workspace, "create_branch", pause)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(e.run)
        try:
            assert entered.wait(20)
            assert e.run()["status"] == "pending"
            with pytest.raises(HTTPException) as error:
                e.run(request_id="Atlas")
            assert error.value.detail["code"] == "occupied"
            assert not e.records(c.Resource)
        finally:
            proceed.set()
        assert first.result() == e.run()


def test_disputed_outcome(repo, monkeypatch):
    create = workspace.create_branch

    def interrupt(*args):
        create(*args)
        raise OSError()

    monkeypatch.setattr(workspace, "create_branch", interrupt)
    for _ in range(2):
        with pytest.raises(HTTPException) as error:
            repo.run()
        assert error.value.detail["code"] == "reconciliation_required"
    assert not repo.records(c.Resource)
    assert workspace.git(repo.repo, "branch", "--list", "Vega").strip() == "Vega"


@pytest.mark.parametrize("changes", [
    {"purpose": ""}, {"branch": "-f"}, {"branch": "Sol/../Vega"}, {"base": "--help"},
    {"branch": "refs/heads/Vega"}, {"branch": "Nova", "repository": "Astra"},
])
def test_invalid(repo, changes):
    with pytest.raises(HTTPException):
        repo.run(**changes)
    assert not repo.records(c.Resource) and not repo.records(c.Effect)


def test_link(repo):
    path = repo.trees / "Atlas"
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(repo.repo), str(path))
    else:
        path.symlink_to(repo.repo, target_is_directory=True)
    with pytest.raises(HTTPException):
        repo.run(repository=str(path))
    assert not repo.records(c.Resource) and not repo.records(c.Effect)


def test_racing_ref(repo, monkeypatch):
    e = repo
    create = workspace.create_branch

    def race(*args):
        create(*args)
        create(*args)

    monkeypatch.setattr(workspace, "create_branch", race)
    for _ in range(2):
        with pytest.raises(HTTPException) as error:
            e.run()
        assert error.value.detail["code"] == "occupied"
    assert not e.records(c.Resource)
    assert e.records(c.Effect)[0].status == "cancelled"


def test_unapproved_path(repo, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("outside allowed roots")

    monkeypatch.setattr(branch.registry_refs, "branches", unexpected)
    monkeypatch.setattr(workspace, "git", unexpected)
    with pytest.raises(HTTPException) as error:
        repo.run(repository=str(repo.repo.parent / "Nova"))
    assert error.value.status_code == 403


def test_reflog_link(repo):
    target = repo.trees / "Astra"
    target.mkdir()
    link = repo.repo / ".git/logs/refs/heads/Sol"
    link.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)
    with pytest.raises(HTTPException):
        repo.run(branch="Sol/Vega")
    assert not list(target.iterdir()) and not repo.records(c.Effect)


def test_tag_link(repo):
    target = repo.trees / "Astra"
    target.mkdir()
    (target / "Sol").write_text(workspace.git(repo.repo, "rev-parse", "HEAD"))
    link = repo.repo / ".git/refs/tags/Nova"
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)
    with pytest.raises(HTTPException):
        repo.run(base="refs/tags/Nova/Sol")
    assert not repo.records(c.Effect)


@pytest.mark.parametrize("outcome", ["absent", "same", "different"])
def test_interrupted_claim(repo, monkeypatch, outcome):
    from datetime import timedelta

    class Interrupted(BaseException):
        pass

    e = repo
    original = workspace.create_branch

    def halt(*args):
        raise Interrupted()

    monkeypatch.setattr(workspace, "create_branch", halt)
    with pytest.raises(Interrupted):
        e.run()
    monkeypatch.setattr(workspace, "create_branch", original)
    if outcome == "different":
        workspace.git(e.repo, "-c", "user.name=Sol", "-c", "user.email=sol@example.invalid",
                      "commit", "--allow-empty", "-m", "Astra")
    if outcome != "absent":
        workspace.git(e.repo, "branch", "Vega")
    later = branch.clocktime.now() + timedelta(hours=1)
    monkeypatch.setattr(branch.clocktime, "now", lambda: later)
    with pytest.raises(HTTPException) as disputed:
        e.run()
    assert disputed.value.detail["code"] == "reconciliation_required"
    assert e.records(c.Effect)[0].status == "cancelled" and not e.records(c.Resource)
    if outcome == "absent":
        assert e.run(request_id="Nova")["resource_id"] == e.records(c.Resource)[0].id
    else:
        sha = workspace.branch_head(e.repo, "refs/heads/Vega")
        with pytest.raises(HTTPException) as conflict:
            e.run(request_id="Nova")
        assert conflict.value.detail["code"] == "occupied" and not e.records(c.Resource)
        assert workspace.branch_head(e.repo, "refs/heads/Vega") == sha


def test_nested_ref_conflict(repo):
    workspace.git(repo.repo, "branch", "Vega/Sol")
    with pytest.raises(HTTPException) as error:
        repo.run()
    assert error.value.detail["code"] == "occupied"
    assert "nested" in error.value.detail["reason"]
    assert not repo.records(c.Effect)


@pytest.mark.parametrize("requested,racing", [("Vega", "Vega/Sol"), ("Vega/Sol", "Vega")])
def test_racing_nested_ref(repo, monkeypatch, requested, racing):
    create = workspace.create_branch

    def race(directory, name, sha):
        create(directory, racing, sha)
        create(directory, name, sha)

    monkeypatch.setattr(workspace, "create_branch", race)
    for _ in range(2):
        with pytest.raises(HTTPException) as error:
            repo.run(branch=requested)
        assert error.value.detail["code"] == "occupied"
        assert "nested" in error.value.detail["reason"]
    assert not repo.records(c.Resource)
