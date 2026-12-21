"""Real Git, with a parent replacement at the process boundary."""
import os
import subprocess

import pytest

from backend.agentops.workspace import UncertainWorkspace, Worktree, git


@pytest.mark.parametrize("replace", [False, True])
def test_checkout_parent(tmp_path, monkeypatch, replace):
    if replace and os.name == "nt":
        pytest.skip("POSIX descriptor path")
    repo, parent, outside = (tmp_path.resolve() / name for name in ("Atlas", "Vega", "Nova"))
    for folder in (repo, parent, outside):
        folder.mkdir()
    git(repo, "init", "-b", "trunk")
    (repo / "Sol").write_text("Sirius")
    git(repo, "add", "Sol")
    git(repo, "-c", "user.name=Atlas", "-c", "user.email=atlas@example.invalid", "commit", "-m", "Sol")
    plan = Worktree.plan(repo, parent, "-Astra Sol", "feat/vega", "trunk")
    plan.create_branch()
    reserved = plan.reserve_directory()
    if not replace:
        plan.create_tree(reserved)
        assert (plan.path / "Sol").read_text() == "Sirius"
        return

    original = subprocess.run
    moved = parent.with_name("Sirius")

    def swap(command, **options):
        if "worktree" in command and "add" in command:
            parent.rename(moved)
            parent.symlink_to(outside, target_is_directory=True)
        return original(command, **options)

    monkeypatch.setattr(subprocess, "run", swap)
    with pytest.raises(UncertainWorkspace):
        plan.create_tree(reserved)
    assert not list(outside.iterdir())
    assert (moved / plan.relative / "Sol").read_text() == "Sirius"
