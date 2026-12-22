"""Taking a resource into inventory is not a launch or an active use."""
import pytest
from fastapi import HTTPException

from backend.agentops import contract as c, registry, registry_candidate as candidate, registry_scan
from backend.agentops.store import Store
from backend.agentops.workspace import git
from tests.test_agentops_registry_scan import setup_scan


def request(path, **extra):
    return dict(project="Atlas", action="register", request_id="Nova", kind="directory", address=str(path),
                purpose="Sol", expires_at=None) | extra


def test_register(tmp_path):
    view, root, scan = setup_scan(tmp_path)
    path = root / "Astra"
    path.mkdir()
    registry_scan.run(view, "operator", scan)
    body = request(path)
    before = candidate.run(view, "operator", body | {"preview": True})
    assert before["changes"][0]["type"] == "Resource"
    with Store.open(view.data_root, "operator") as store:
        assert len(registry.scan_state(store, "Atlas")["candidates"]) == 1
        assert not store.all(c.Resource)
    saved = candidate.run(view, "operator", body)
    assert candidate.run(view, "operator", body) == saved
    replay = candidate.run(view, "operator", body | {"preview": True})
    assert replay["preview"] and replay["changes"] == [] and replay["cursor"] > 0
    with Store.open(view.data_root, "operator") as store:
        assert registry.scan_state(store, "Atlas")["candidates"] == []
        assert len(store.all(c.Observation)) == len(store.all(c.Resource)) == 1
        assert not store.all(c.Use)
        resource = store.get(c.Resource, saved["resource_id"])
        assert resource.owner == resource.creator == "operator" and resource.purpose == "Sol"
    with pytest.raises(HTTPException) as error:
        candidate.run(view, "operator", body | {"request_id": "Vega"})
    assert error.value.detail["code"] == "occupied"
    assert not list(path.iterdir())
    path.rename(root / "Nova")
    with pytest.raises(HTTPException) as error:
        candidate.run(view, "operator", body | {"request_id": "Vega"})
    assert error.value.detail["code"] == "occupied"


def test_fresh_fact(tmp_path):
    view, root, scan = setup_scan(tmp_path)
    path = root / "Astra"
    path.mkdir()
    registry_scan.run(view, "operator", scan)
    path.rename(root / "Sol")
    for other in (path, root.parent, root / "../Sol"):
        with pytest.raises(HTTPException) as error:
            candidate.run(view, "operator", request(other))
        assert error.value.status_code == 422
    with Store.open(view.data_root, "operator") as store:
        assert not store.all(c.Resource)


def test_by_address_without_list(tmp_path, monkeypatch):
    view, root, scan = setup_scan(tmp_path)
    path = root / "Sol" / "Astra"
    path.mkdir(parents=True)
    registry_scan.run(view, "operator", scan)
    monkeypatch.setattr(candidate.registry_branch.access, "member", lambda *_: {"session_ref": "Vega"})
    data = request(path, session_id="Vega")
    with pytest.raises(HTTPException) as denied:
        candidate.run(view, "Vega", data)
    assert denied.value.status_code == 403
    checks = []

    def grant(store, project, action):
        checks.append((store.actor, project, action))

    monkeypatch.setattr(candidate.registry_branch.access, "require", grant)
    saved = candidate.run(view, "Vega", data)
    assert checks == [("Vega", "Atlas", "create_resource")] * 2
    with Store.open(view.data_root, "Vega", view) as store:
        assert "candidates" not in registry.scan_state(store, "Atlas")
        assert store.get(c.Resource, saved["resource_id"]).owner == "Vega"


def test_git(tmp_path):
    view, root, _ = setup_scan(tmp_path)
    repo, tree = root / "Nova", root / "Astra"
    repo.mkdir()
    git(repo, "init", "-b", "Sol")
    git(repo, "-c", "user.name=Atlas", "-c", "user.email=atlas@example.invalid",
        "commit", "--allow-empty", "-m", "Atlas")
    git(repo, "worktree", "add", "-b", "Vega", str(tree))
    git(tree, "symbolic-ref", "HEAD", "refs/heads/Sirius")
    before = git(repo, "worktree", "list", "--porcelain")
    branch = request("refs/heads/Vega", kind="branch", repository=str(repo))
    candidate.run(view, "operator", branch)
    with pytest.raises(HTTPException):
        candidate.run(view, "operator", branch | {"request_id": "Sol", "address": "refs/heads/Astra"})
    candidate.run(view, "operator", request(tree, request_id="Sirius", kind="worktree", repository=str(repo)))
    with Store.open(view.data_root, "operator") as store:
        from backend.agentops import registry_read
        objects = []
        registry_read.project_records(store, "Atlas", objects, {})
        saved, = [row for row in objects if row.get("kind") == "worktree"]
        assert saved["ref"] == "refs/heads/Sirius" and saved["base_sha"] is None
        assert {(r.kind, r.repository) for r in store.all(c.Resource)} == {
            ("branch", str(repo)), ("worktree", str(repo))}
    assert git(repo, "worktree", "list", "--porcelain") == before


def test_change_during_probe(tmp_path, monkeypatch):
    view, root, _ = setup_scan(tmp_path)
    path = root / "Sol"
    path.mkdir()
    confirm = candidate.confirm

    def change(item, cfg, shared):
        with Store.open(view.data_root, "operator", view, write=True) as store:
            store.edit(cfg, "changed", scan_roots=[str(root / "Astra")])
        return confirm(item, cfg, shared)

    monkeypatch.setattr(candidate, "confirm", change)
    with pytest.raises(HTTPException) as error:
        candidate.run(view, "operator", request(path))
    assert error.value.detail["code"] == "version_conflict"


def test_release_and_register_again(tmp_path):
    view, root, scan = setup_scan(tmp_path)
    path = root / "Astra"
    path.mkdir()
    body = request(path)
    first = candidate.run(view, "operator", body)
    with Store.open(view.data_root, "operator", view, write=True) as store:
        registry.edit(store, dict(action="release", project="Atlas", resource_id=first["resource_id"],
                                  expected_version=first["version"], reason="Sol"))
    registry_scan.run(view, "operator", scan)
    with Store.open(view.data_root, "operator") as store:
        assert registry.scan_state(store, "Atlas")["candidates"][0]["released_at"]
    new = candidate.run(view, "operator", body | {"request_id": "Vega"})
    assert new["resource_id"] != first["resource_id"]
    with Store.open(view.data_root, "operator") as store:
        assert store.get(c.Resource, first["resource_id"]).status == "released"
        assert registry.scan_state(store, "Atlas")["candidates"] == []


def test_other_owner_and_revocation(tmp_path, monkeypatch):
    view, root, _ = setup_scan(tmp_path)
    path = root / "Astra"
    path.mkdir()
    access = candidate.registry_branch.access
    monkeypatch.setattr(access, "member", lambda *_: {"session_ref": "Vega"})
    data = request(path, session_id="Vega", to="Sol")
    monkeypatch.setattr(registry, "scan_recipients", lambda *_: {"Vega"})
    with pytest.raises(HTTPException) as denied:
        candidate.run(view, "Vega", data)
    assert denied.value.status_code == 403
    monkeypatch.setattr(access, "require", lambda *_: None)
    saved = candidate.run(view, "Vega", data)
    with Store.open(view.data_root, "operator") as store:
        item = store.get(c.Resource, saved["resource_id"])
        assert (item.owner, item.creator) == ("Sol", "Vega")
    monkeypatch.setattr(access, "member", lambda *_: None)
    with pytest.raises(HTTPException) as revoked:
        candidate.run(view, "Vega", data)
    assert revoked.value.status_code == 403


def test_shared_directory(tmp_path, monkeypatch):
    view, root, scan = setup_scan(tmp_path)
    repo, tree = root / "Nova", root / "Astra"
    repo.mkdir()
    git(repo, "init", "-b", "Sol")
    git(repo, "-c", "user.name=Atlas", "-c", "user.email=atlas@example.invalid",
        "commit", "--allow-empty", "-m", "Atlas")
    git(repo, "worktree", "add", "-b", "Vega", str(tree))
    monkeypatch.setattr(registry.termlib, "registered_project_dirs", lambda _: {"Atlas": repo})
    registry_scan.run(view, "operator", scan)
    with Store.open(view.data_root, "operator", view) as store:
        assert all(item.address != str(repo) for item in registry.scan_candidates(store, "Atlas"))
    with pytest.raises(HTTPException) as error:
        candidate.run(view, "operator", request(repo))
    assert error.value.status_code == 422 and "project" in error.value.detail
    candidate.run(view, "operator", request("refs/heads/Sol", kind="branch", repository=str(repo)))
    monkeypatch.setattr(registry.termlib, "registered_project_dirs", lambda _: {"Atlas": tree})
    with Store.open(view.data_root, "operator", view) as store:
        assert all(item["address"] != str(tree) for item in registry.scan_state(store, "Atlas")["candidates"])
    with pytest.raises(HTTPException) as error:
        candidate.run(view, "operator", request(tree, kind="worktree", request_id="Vega"))
    assert error.value.status_code == 422 and "project" in error.value.detail


def test_shared_alias(tmp_path, monkeypatch):
    view, root, scan = setup_scan(tmp_path)
    path = root / "Nova"
    path.mkdir()
    alias = view.data_root / "Sol"
    try:
        alias.symlink_to(path, target_is_directory=True)
    except OSError:
        pytest.skip("Directory links unavailable")
    registry_scan.run(view, "operator", scan)
    monkeypatch.setattr(registry.termlib, "registered_project_dirs", lambda _: {"Atlas": alias})
    with Store.open(view.data_root, "operator", view) as store:
        assert registry.scan_state(store, "Atlas")["candidates"] == []
    registry_scan.run(view, "operator", scan | {"request_id": "Vega"})
    with Store.open(view.data_root, "operator", view) as store:
        assert registry.scan_candidates(store, "Atlas") == []
    with pytest.raises(HTTPException) as error:
        candidate.run(view, "operator", request(path))
    assert error.value.status_code == 422 and "project" in error.value.detail
