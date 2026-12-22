"""Prepared folders must be inspectable without altering a checkout."""
import os
from types import SimpleNamespace

import pytest

from backend.agentops import existing_folder as existing, registry_refs, workspace

OID = b"a" * 40
OTHER = b"B" * 64
INVALID = workspace.InvalidWorkspace


@pytest.fixture
def places(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    repo, tree = root / "Atlas", root / "Vega"
    git = repo / ".git"
    link = git / "worktrees/Vega"
    link.mkdir(parents=True)
    (git / "objects").mkdir()
    (git / "refs/heads").mkdir(parents=True)
    (git / "HEAD").write_bytes(b"ref: refs/heads/Nova\n")
    (git / "packed-refs").write_bytes(OID + b" refs/heads/Nova\n")
    (git / "refs/heads/Sol").write_bytes(OTHER)
    tree.mkdir()
    (tree / ".git").write_text(f"gitdir: {link}\n")
    (link / "gitdir").write_text(f"{tree / '.git'}\n")
    (link / "commondir").write_bytes(b"../..\n")
    (link / "HEAD").write_bytes(b"ref: refs/heads/Sol\n")
    monkeypatch.setattr(workspace, "git", lambda *_: pytest.fail("unexpected Git"))
    return root, repo, tree, link


def inspect(root, name, *, writer=False, scan=(), create=()):
    settings = SimpleNamespace(create_roots=create, scan_roots=scan)
    return existing.inspect(settings, root.parent, root, name, writer=writer)


def test_plain(places, monkeypatch):
    root, _, _, _ = places
    path = root / "Astra"
    path.mkdir()
    def check_access(path, handles, *, access, **kwargs):
        if access & 2:
            raise PermissionError

    if os.name == "nt":
        monkeypatch.setattr(existing.file_safety, "windows_open", check_access)
    else:
        monkeypatch.setattr(os, "access", lambda _, mode, **kw: not mode & os.W_OK)
    assert inspect(root, "Astra", create=[root]) == existing.Folder(
        path, existing.file_safety.file_number(path.stat()))
    with pytest.raises(INVALID):
        inspect(root, "Astra", writer=True, create=[root])
    assert not list(path.iterdir())


def test_repository(places):
    _, repo, _, _ = places
    packed = inspect(repo, ".", scan=[repo])
    assert (packed.repository, packed.ref, packed.sha) == (repo, "refs/heads/Nova", OID.decode())
    (repo / ".git/refs/heads/Nova").write_bytes(OTHER)
    assert inspect(repo, ".", scan=[repo]).sha == OTHER.decode().lower()


def test_linked(places):
    _, repo, tree, link = places
    (tree / "Astra").write_bytes(b"Nova")
    selected = inspect(tree, ".", writer=True, create=[tree], scan=[repo])
    assert selected.path == tree and selected.repository == repo
    assert selected.ref == "refs/heads/Sol" and selected.sha == OTHER.decode().lower()
    assert (tree / "Astra").read_bytes() == b"Nova"
    (link / "HEAD").write_bytes(OID)
    detached = inspect(tree, ".", scan=[tree, repo])
    assert detached.ref is None and detached.sha == OID.decode()


@pytest.mark.parametrize("name,value", [
    ("commondir", b"../Nova"), ("gitdir", b"Sol"), ("HEAD", b"ref: refs/heads/Astra"),
    ("HEAD", b"0" * 40), ("HEAD", b"invalid"), ("HEAD", b"ref: refs/heads/../Sol"),
])
def test_mismatch(places, name, value):
    root, _, _, link = places
    (link / name).write_bytes(value)
    with pytest.raises(INVALID):
        inspect(root, "Vega", scan=[root])


def test_external_repository_never_opened(places, monkeypatch):
    _, _, tree, _ = places
    reads = []
    metadata = registry_refs.metadata

    def record(path, *args):
        reads.append(path)
        return metadata(path, *args)

    monkeypatch.setattr(registry_refs, "metadata", record)
    with pytest.raises(INVALID):
        inspect(tree, ".", scan=[tree])
    assert reads == [tree / ".git"]


@pytest.mark.parametrize("name", ["", "../Sol", "Atlas/.git", "Nova", "Vega/.git"])
def test_bad_path(places, name):
    root, _, _, _ = places
    with pytest.raises(INVALID):
        inspect(root, name, create=[root])
    assert not (root / "Nova").exists()


def test_unapproved_root(places):
    root, repo, _, _ = places
    with pytest.raises(INVALID):
        inspect(root, "Atlas", create=[repo])


def test_link_boundary(places):
    root, repo, tree, _ = places
    alias = tree / "Sol"
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(repo), str(alias))
    else:
        alias.symlink_to(repo, target_is_directory=True)
    with pytest.raises(INVALID):
        inspect(root, "Vega/Sol", scan=[root])


def test_project_identity(places):
    root, repo, _, _ = places
    settings = SimpleNamespace(create_roots=[root], scan_roots=[])
    with pytest.raises(INVALID):
        existing.inspect(settings, repo, root, "Atlas", writer=False)


def test_relative_worktree(places):
    root, repo, tree, link = places
    (tree / ".git").write_bytes(b"gitdir: ../Atlas/.git/worktrees/Vega\n")
    (link / "gitdir").write_bytes(b"../../../../Vega/.git\n")
    assert inspect(root, "Vega", scan=[root]).repository == repo
    assert existing.facts.compare([str(root)], []).found[("directory", tree)].repository == str(repo)
    (tree / ".git").write_bytes(b"gitdir: Sol/../../Atlas/.git/worktrees/Vega\n")
    with pytest.raises(INVALID):
        inspect(root, "Vega", scan=[root])
    assert existing.facts.compare([str(root)], []).found[("directory", tree)].repository is None
