"""Real Git, with a parent replacement at the process boundary."""
import os
import subprocess

import pytest

from backend.agentops.workspace import UncertainWorkspace, Worktree, git


@pytest.mark.parametrize("replace", [False, True])
def test_checkout_parent(tmp_path, monkeypatch, replace):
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

    blocked = []

    def swap(command, **options):
        if "worktree" in command and "add" in command:
            if os.name == "nt":
                import _winapi

                try:
                    parent.rename(moved)
                except PermissionError:
                    blocked.append(True)
                else:
                    _winapi.CreateJunction(str(outside), str(parent))
            else:
                parent.rename(moved)
                parent.symlink_to(outside, target_is_directory=True)
        return original(command, **options)

    monkeypatch.setattr(subprocess, "run", swap)
    if os.name == "nt":
        plan.create_tree(reserved)
        assert blocked == [True]
        parent.rename(moved)  # Git returned and the handles were released.
    else:
        with pytest.raises(UncertainWorkspace):
            plan.create_tree(reserved)
    assert not list(outside.iterdir())
    assert (moved / plan.relative / "Sol").read_text() == "Sirius"


@pytest.mark.parametrize("outcome", ["success", "exception", "killed", "timeout"])
def test_windows_handles_during_checkout(tmp_path, monkeypatch, outcome):
    import ctypes
    from types import SimpleNamespace
    from unittest.mock import Mock

    from backend.agentops import workspace

    repo, parent = (tmp_path.resolve() / name for name in ("Atlas", "Vega"))
    repo.mkdir()
    parent.mkdir()
    plan = Worktree(repo, parent, "Sol", "Nova", "Astra")
    held = {}

    def create(path, access, share, *args):
        assert access & 1  # FILE_LIST_DIRECTORY makes the open count for sharing.
        assert not share & 4  # FILE_SHARE_DELETE
        key = len(held) + 1
        held[key] = path
        return key

    kernel = SimpleNamespace(CreateFileW=Mock(side_effect=create), CloseHandle=Mock(side_effect=held.pop))
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **kw: kernel, raising=False)
    monkeypatch.setattr(workspace, "os", SimpleNamespace(name="nt", path=os.path))
    reserved = workspace.reserve_windows(plan.path)
    assert not held

    def checkout(*args):
        assert str(parent) in held.values() and str(plan.path) in held.values()
        if outcome == "exception":
            raise OSError("Sol")
        if outcome == "killed":
            raise subprocess.CalledProcessError(-9, "git")
        if outcome == "timeout":
            raise subprocess.TimeoutExpired("git", 1)

    monkeypatch.setattr(workspace, "git", checkout)
    monkeypatch.setattr(Worktree, "verify", lambda _: None)
    if outcome != "success":
        with pytest.raises((OSError, subprocess.SubprocessError)):
            plan.create_tree(reserved)
        assert not held
        outcome = "success"
    plan.create_tree(reserved)
    assert not held
