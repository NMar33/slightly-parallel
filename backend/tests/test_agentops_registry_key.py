"""A legacy branch reservation must still stop a new launch before Git creates a branch."""
import pytest

from backend.agentops import contract as c, registry
from backend.agentops.store import Store
from backend.agentops.workspace import Occupied, git
from tests.test_agentops_spawn import ATLAS, setup, worktree  # noqa: F401


def test_legacy_reservation(setup):  # noqa: F811
    e = setup
    worktree(e)
    ref = "refs/heads/feat/vega"
    with Store.open(e.root, "operator", write=True) as store:
        before = store.add(c.Resource, "registered", project="app", kind="branch", creator=ATLAS,
                           address=f"{e.repo}:{ref}", purpose="Sol", owner=ATLAS, created_at=c.timestamp(),
                           status="active")
    assert e.run()["error"] == "occupied"
    assert e.records(c.Resource) == [before]
    assert not git(e.repo, "for-each-ref", "--format=%(refname)", ref)


def test_launch_keys(setup):  # noqa: F811
    e = setup
    worktree(e)
    assert e.run()["stage"] == "ready"
    resources = {r.kind: r for r in e.records(c.Resource)}
    branch, tree = resources["branch"], resources["worktree"]
    assert branch.address == "refs/heads/feat/vega"
    assert branch.repository == tree.repository == str(e.repo)
    assert tree.address == str(e.trees / "Vega")
    with Store.open(e.root, "operator") as store:
        assert registry.existing(store, "branch", f"{e.repo}:{branch.address}") == branch
        registry.check_free(store, "branch", branch.address, str(e.trees))
        with pytest.raises(Occupied):
            registry.check_free(store, "directory", tree.address)


def test_colon_in_path_and_opaque_address():
    ref = "refs/heads/feat/vega"
    repo = "Atlas:Sol"
    assert registry.resource_key("branch", f"{repo}:{ref}") == registry.resource_key("branch", ref, repo)
    assert registry.resource_key("environment", "Sol") != registry.resource_key("environment", "./Sol")
