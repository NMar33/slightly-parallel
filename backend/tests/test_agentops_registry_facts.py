"""Compare only scoped facts. Failed checks preserve uncertainty."""
from types import SimpleNamespace

from backend.agentops import registry_facts as scan


def known(kind, path, repository=None):
    return SimpleNamespace(kind=kind, address=str(path), repository=repository)


def test_compare(tmp_path):
    root = tmp_path.resolve()
    repo = root / "Atlas"
    tree = root / "Sol"
    tree.mkdir()
    (tree / ".git").write_text("gitdir: " + (repo / ".git/worktrees/Sol").as_posix() + "\n")
    git = repo / ".git"
    (git / "objects").mkdir(parents=True)
    (git / "refs/heads").mkdir(parents=True)
    (git / "HEAD").write_bytes(b"ref: refs/heads/Vega\n")
    (git / "refs/heads/Vega").write_bytes(b"a" * 40)
    (root / "Sirius/Nova").mkdir(parents=True)
    old = known("branch", str(repo) + ":refs/heads/Vega")
    missing = known("branch", "refs/heads/Astra", str(repo))
    facts = scan.compare([str(root)], [old, missing, known("directory", root / "Sirius/Nova"),
                                        known("directory", root / "Sirius/Sol")])
    assert facts.inventory.status == "ok"
    assert facts.found[("directory", tree)].repository == str(repo)
    assert ("branch", repo, "refs/heads/Vega") in facts.found
    assert ("directory", root / "Sirius/Nova") in facts.found
    assert facts.missing == {("branch", repo, missing.address), ("directory", root / "Sirius/Sol")}


def test_unavailable(tmp_path):
    root = tmp_path.resolve()
    atlas = root / "Atlas"
    (atlas / ".git").mkdir(parents=True)
    sol = root / "Sol"
    sol.mkdir()
    nova = root / "Nova"
    known_items = [known("worktree", p / "Vega") for p in (atlas, sol, nova)]
    assert scan.compare([], known_items).inventory.status == "not_run"
    facts = scan.compare([str(atlas), str(sol), str(nova)], known_items)
    assert facts.inventory.status == "partial"
    assert facts.missing == {("directory", sol / "Vega")}


def test_scope(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "Atlas"
    tree = root / "Sol"
    tree.mkdir(parents=True)
    outside = root.parent / "Nova"
    (tree / ".git").write_text("gitdir: " + (outside / ".git/worktrees/Sol").as_posix())
    directory = scan.folders.directory

    def guard(path):
        assert path.is_relative_to(root) and ".." not in path.parts
        return directory(path)

    monkeypatch.setattr(scan.folders, "directory", guard)
    facts = scan.compare([str(root)], [known("directory", outside), known("worktree", root / "../Nova"),
                                        known("environment", root / "Vega"), known("branch", "refs/heads/Sol", str(outside))])
    assert facts.inventory.status == "ok"
    assert not facts.missing
    assert facts.found[("directory", tree)].repository is None


def test_broken_ref(tmp_path):
    repo = tmp_path.resolve()
    git = repo / ".git"
    (git / "objects").mkdir(parents=True)
    (git / "refs/heads").mkdir(parents=True)
    (git / "HEAD").write_bytes(b"ref: refs/heads/Sol\n")
    (git / "packed-refs").write_bytes(b"a" * 40 + b" refs/heads/Sol\r\n")
    facts = scan.compare([str(repo)], [known("branch", "refs/heads/Sol", str(repo))])
    assert repo in facts.inventory.failures
    assert not facts.missing


def test_nested_link(tmp_path):
    import os

    root = tmp_path.resolve() / "Atlas"
    path = root / "Nova/Sol"
    path.parent.mkdir(parents=True)
    outside = root.parent / "Sirius"
    outside.mkdir()
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(outside), str(path))
    else:
        path.symlink_to(outside, target_is_directory=True)
    facts = scan.compare([str(root)], [known("directory", path / "Vega")])
    assert root in facts.inventory.failures
    assert not facts.missing
