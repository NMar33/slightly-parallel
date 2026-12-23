"""The scanner must distinguish absence from an incomplete Git inventory."""
import os

import pytest

from backend import gitmirror, gitwork
from backend.agentops import registry_refs as scan

OID = b"a" * 40
OTHER = b"B" * 64


@pytest.fixture
def repo(tmp_path):
    root = tmp_path.resolve() / "Atlas"
    git = root / ".git"
    (git / "objects").mkdir(parents=True)
    (git / "refs/heads").mkdir(parents=True)
    (git / "HEAD").write_bytes(b"ref: refs/heads/Vega\n")
    return root


def test_branches(repo, monkeypatch):
    monkeypatch.setattr(gitwork, "git", lambda *_: pytest.fail("unexpected Git"))
    assert scan.branches(repo) == set()
    git = repo / ".git"
    (git / "refs/heads/Sol").mkdir()
    (git / "refs/heads/Sol/Nova").write_bytes(OID)
    (git / "packed-refs").write_bytes(
        b"# pack-refs with: peeled\n" + OTHER + b" refs/heads/Vega\n"
        + OID + b" refs/tags/Sirius\n^" + OID + b"\n" + OID + b" refs/heads/Sol/Nova\n"
    )
    assert scan.branches(repo) == {"refs/heads/Sol/Nova", "refs/heads/Vega"}
    assert gitwork._fast_head(repo) == OTHER.decode().lower()
    (git / "refs/heads/Vega").write_bytes(OID)
    assert gitwork._fast_head(repo) == OID.decode()


# Named, because pytest would make the 4 MB of content a part of the name, and Windows
# keeps the name of the running test in an environment variable of at most 32767 characters.
@pytest.mark.parametrize("path,data", [
    ("HEAD", b""),
    ("refs/heads/Vega", OID + b"\n" * gitmirror.MAX_REF_BYTES),
    ("refs/heads/Vega.lock", OID),
    ("packed-refs", b"bad refs/heads/Sol\n"),
    ("packed-refs", OID + b" refs/heads/../Nova\n"),
    ("packed-refs", b"X" * (scan.PACKED_LIMIT + 1)),
    ("reftable", b""),
], ids=["empty head", "long ref", "lock file", "bad packed ref", "parent in packed ref", "long packed refs", "reftable"])
def test_incomplete(repo, path, data):
    (repo / ".git" / path).write_bytes(data)
    with pytest.raises((OSError, ValueError)):
        scan.branches(repo)


def test_limit(repo, monkeypatch):
    monkeypatch.setattr(scan.folders, "NAME_LIMIT", 1)
    for name in ("Vega", "Sol"):
        (repo / ".git/refs/heads" / name).write_bytes(OID)
    with pytest.raises(ValueError):
        scan.branches(repo)


def test_directory_link(repo):
    outside = repo.parent / "Sirius"
    outside.mkdir()
    (outside / "Sol").write_bytes(OID)
    path = repo / ".git/refs/heads/Nova"
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(outside), str(path))
    else:
        path.symlink_to(outside, target_is_directory=True)
    with pytest.raises((OSError, ValueError)):
        scan.branches(repo)


def test_file_link(repo):
    outside = repo.parent / "Sirius"
    outside.write_bytes(OID)
    path = repo / ".git/refs/heads/Nova"
    if os.name == "nt":
        os.link(outside, path)
    else:
        path.symlink_to(outside)
    with pytest.raises((OSError, ValueError)):
        scan.branches(repo)


def test_unsafe_tag_blocks_only_a_check_of_all_refs(tmp_path):
    """An inventory reads branches. Creating a branch must also trust the refs around it."""
    from backend.agentops.workspace import git
    from tests.conftest import symlink_or_need

    repo = tmp_path.resolve() / "Vega"
    repo.mkdir()
    git(repo, "init", "-b", "trunk")
    git(repo, "-c", "user.name=Atlas", "-c", "user.email=atlas@example.invalid", "commit", "--allow-empty", "-m", "Atlas")
    sha = git(repo, "rev-parse", "HEAD")
    assert scan.revisions(repo, all_refs=True) == scan.revisions(repo) == {"refs/heads/trunk": sha}
    symlink_or_need(repo / ".git/refs/tags/Nova", repo / ".git/HEAD")
    assert scan.branches(repo) == {"refs/heads/trunk"}
    with pytest.raises((ValueError, OSError)):
        scan.branches(repo, all_refs=True)
