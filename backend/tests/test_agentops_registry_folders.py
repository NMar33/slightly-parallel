"""Only inspect approved roots and the Git markers of immediate children."""
import os

import pytest

from backend.agentops import registry_folders as scan


def link(path, target):
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(path))
    else:
        path.symlink_to(target, target_is_directory=True)


def test_names(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    atlas, vega, nova = (root / n for n in ("Atlas", "Vega", "Nova"))
    (atlas / ".git").mkdir(parents=True)
    (atlas / "Sol").mkdir()
    vega.mkdir()
    (vega / ".git").write_text("Sirius")
    (nova / "Astra").mkdir(parents=True)
    (root / "Sol").write_text("Sirius")
    monkeypatch.setattr(scan.workspace, "git", lambda *_: pytest.fail("Git probe"))
    result = scan.inventory([str(root), str(root)])
    assert result.status == "ok" and result.complete == {root}
    assert result.folders == {atlas: "directory", vega: "file", nova: "absent"}
    assert scan.inventory([str(atlas)]).folders == {atlas: "directory"}
    assert scan.inventory([]).status == "not_run"


def test_links(tmp_path, monkeypatch):
    root, outside = (tmp_path.resolve() / n for n in ("Atlas", "Nova"))
    root.mkdir()
    (outside / "Sol").mkdir(parents=True)
    link(root / "Sirius", outside)
    visited = []
    marker = scan.marker

    def check(path, fd):
        visited.append(path)
        return marker(path, fd)

    monkeypatch.setattr(scan, "marker", check)
    result = scan.inventory([str(root), str(root / "Sirius" / "Sol")])
    assert not result.folders and visited == [root]
    assert root / "Sirius" / "Sol" in result.failures
    link(root / ".git", outside)
    result = scan.inventory([str(root)])
    assert result.status == "error" and not result.complete


def test_limit(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    (root / "Sol").mkdir()
    (root / "Vega").mkdir()
    monkeypatch.setattr(scan, "NAME_LIMIT", 1)
    result = scan.inventory([str(root)])
    assert result.status == "partial" and result.failures[root] == "limit"
    assert len(result.folders) == 1 and root not in result.complete


def test_unavailable(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    other = root / "Sol"
    result = scan.inventory([str(root), str(other)])
    assert result.status == "partial" and result.complete == {root}
    assert result.failures == {other: "unavailable"}
    monkeypatch.setattr(scan.file_safety, "contains_linux_mount", lambda _, **kw: True)
    assert scan.inventory([str(root)]).failures == {root: "mount"}


def test_partial_children(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    for name in ("Atlas", "Vega", "Nova"):
        (root / name).mkdir()
    seen = []

    def marker(path, fd):
        if path != root:
            seen.append(path)
            if len(seen) == 1:
                raise PermissionError
        return "absent"

    monkeypatch.setattr(scan, "marker", marker)
    result = scan.inventory([str(root)])
    assert result.status == "partial" and not result.complete
    assert len(seen) == 3 and set(result.folders) == set(seen[1:])


def test_changed_root(tmp_path, monkeypatch):
    root, moved, outside = (tmp_path.resolve() / name for name in ("Atlas", "Nova", "Sol"))
    root.mkdir()
    outside.mkdir()
    original = scan.file_safety.contains_linux_mount

    def replace(path, **kwargs):
        try:
            root.rename(moved)
        except PermissionError:
            assert os.name == "nt"
        else:
            link(root, outside)
        return original(path, **kwargs)

    monkeypatch.setattr(scan.file_safety, "contains_linux_mount", replace)
    result = scan.inventory([str(root)])
    assert not result.folders
    if os.name == "nt":
        assert result.complete == {root}
    else:
        assert not result.complete and result.status == "error"
