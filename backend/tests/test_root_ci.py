"""Public candidates start independent Git histories."""

from pathlib import Path
import runpy

GUARD = Path(__file__).resolve().parents[2] / "scripts" / "ci" / "refactoring_budget.py"


def test_root_budget_compares_to_independent_public_main(tmp_path, monkeypatch):
    import json
    import subprocess

    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True).strip()

    git("init", "-q", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    script = tmp_path / "scripts/ci/refactoring_budget.py"
    script.parent.mkdir(parents=True)
    script.write_bytes(GUARD.read_bytes())
    budget = script.with_suffix(".json")
    budgets = json.loads(GUARD.with_suffix(".json").read_text())
    budget.write_text(json.dumps(budgets))
    git("add", ".")
    git("commit", "-qm", "release")
    git("switch", "--orphan", "candidate")
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_bytes(GUARD.read_bytes())
    budgets["_public"]["backend"]["numeric_settings"] += 1
    budget.write_text(json.dumps(budgets))
    dist = tmp_path / "frontend/dist/index.html"
    dist.parent.mkdir(parents=True)
    dist.touch()
    git("add", ".")
    git("commit", "-qm", "candidate root")
    git("remote", "add", "origin", str(tmp_path))
    main = runpy.run_path(str(script))["main"]
    monkeypatch.setitem(main.__globals__, "measure", lambda: budgets["_public"])
    monkeypatch.setattr("sys.argv", [str(script), "--base", "0" * 40])
    assert main() == 1
    budgets["_public"]["backend"]["numeric_settings"] -= 1
    budget.write_text(json.dumps(budgets))
    assert main() == 0


def test_upgrade_pulls_candidate_tree_from_unrelated_public_release(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts/fresh_user"))
    import stages

    git = stages.upgrade_git
    public, source, installed = (tmp_path / name for name in ("public", "source", "installed"))
    git(tmp_path, "init", "-b", "main", str(public))
    git(public, "config", "user.name", "Test")
    git(public, "config", "user.email", "test@example.invalid")
    git(public, "commit", "--allow-empty", "-m", "older")
    git(public, "tag", "v0.1.0")
    git(public, "commit", "--allow-empty", "-m", "release")
    git(public, "tag", "-a", "v0.2.0", "-m", "release tag")
    previous = git(public, "rev-parse", "HEAD")
    git(public, "switch", "--orphan", "candidate")
    index = public / "frontend/dist/index.html"
    index.parent.mkdir(parents=True)
    index.write_text("candidate")
    git(public, "add", ".")
    git(public, "commit", "-m", "candidate root")
    git(tmp_path, "clone", "--single-branch", "--no-tags", str(public), str(source))
    git(source, "checkout", "--detach")
    assert not git(source, "tag")
    assert stages.upgrade_base(source) == previous
    remote = tmp_path / "release.git"
    base, target, tree = stages.upgrade_remote(source, remote, previous)
    git(tmp_path, "clone", str(remote), str(installed))
    git(installed, "reset", "--hard", base)
    assert git(installed, "rev-parse", "HEAD") == previous
    git(installed, "pull", "--ff-only")
    assert git(installed, "rev-parse", "HEAD") == target
    assert git(installed, "rev-parse", "HEAD^{tree}") == tree == git(source, "rev-parse", "HEAD^{tree}")
