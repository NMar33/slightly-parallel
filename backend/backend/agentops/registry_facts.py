"""Compare an approved inventory with known addresses, without opening the Store."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from .. import gitmirror, termlib
from . import contract as c, registry, registry_folders as folders, registry_refs as refs

_FAILURES = (OSError, ValueError, RuntimeError, gitmirror.MirrorError)


def address_key(item) -> tuple:
    return registry.resource_key(item.kind, item.address, item.repository)


@dataclass
class Facts:
    inventory: folders.Inventory
    found: dict[tuple, c.ScanCandidate] = field(default_factory=dict)
    missing: set[tuple] = field(default_factory=set)

    def add(self, item: c.ScanCandidate):
        self.found[address_key(item)] = item


def git_path(source: Path, *, gitfile: bool = False) -> Path:
    """Fold only leading relative hops from the known directory, never a/../b."""
    raw = refs.metadata(source)
    line = raw if gitfile else b"gitdir: " + raw
    parent = source.parent
    target = gitmirror.parse_gitdir_bytes(line, parent, source=source)
    if ".." in target.parts and target.is_relative_to(parent):
        parts = target.relative_to(parent).parts
        while parts and parts[0] == "..":
            parent, parts = parent.parent, parts[1:]
        return parent.joinpath(*parts)
    return target


def linked(path: Path, *, repositories: set[Path] | None = None,
           roots: set[Path] | None = None) -> tuple[Path, Path] | None:
    target = git_path(path / ".git", gitfile=True)
    # Match the name only. Never dereference an address obtained from a gitfile.
    if ".." in target.parts or termlib.cwd_has_controls(str(target)):
        return None
    repo = target.parent.parent.parent
    if target.parent != repo / ".git/worktrees":
        return None
    if (repositories is not None and repo in repositories) or (roots and inside(repo, roots)):
        return repo, target
    return None


def inside(path: Path, roots: set[Path]) -> Path | None:
    if not path.is_absolute() or ".." in path.parts or termlib.cwd_has_controls(str(path)):
        return None
    return next((p for p in (path, *path.parents) if p in roots), None)


def _known(inventory, keys, roots):
    """Probe only tracked addresses below successful roots, never their siblings."""
    absent = set()
    for key in keys:
        if key[0] not in ("directory", "branch") or key[1] is None:
            continue
        path = key[1]
        root = inside(path, roots)
        if root is None or path in inventory.folders or path in absent:
            continue
        if any(part.lower() == ".git" for part in path.relative_to(root).parts):
            continue
        try:
            with folders.directory(path) as fd:
                inventory.folders[path] = folders.marker(path, fd)
        except FileNotFoundError:
            absent.add(path)
        except _FAILURES:
            inventory.failures[root] = "child_unavailable"
    return absent


def compare(roots: list[str], known) -> Facts:
    inventory = folders.inventory(roots)
    result = Facts(inventory)
    complete = inventory.complete.copy()
    keys = {address_key(item) for item in known}
    discoverable = set(inventory.folders)
    absent = _known(inventory, keys, complete)
    tracked_repos = {k[1] for k in keys if k[0] == "branch"}
    repositories: set[Path] = set()
    for path, marker in inventory.folders.items():
        root = inside(path, complete)
        if root is None:
            continue
        if marker == "directory" and (path in discoverable or path in tracked_repos):
            try:
                for ref in refs.branches(path):
                    result.add(c.ScanCandidate(kind="branch", address=ref, repository=str(path)))
                repositories.add(path)
            except _FAILURES:
                inventory.failures[root] = "git_unavailable"
        if marker != "file":
            result.add(c.ScanCandidate(kind="directory", address=str(path)))
    for path, marker in inventory.folders.items():
        if marker != "file":
            continue
        root = inside(path, complete)
        if root is None:
            continue
        try:
            link = linked(path, repositories=repositories) if path in discoverable else None
            result.add(c.ScanCandidate(kind="worktree", address=str(path),
                                       repository=str(link[0]) if link else None))
        except _FAILURES:
            inventory.failures[root] = "git_unavailable"
    # A targeted probe can establish a registered resource's existence, but
    # does not authorize discovery of other branches in that directory.
    result.found = {k: v for k, v in result.found.items() if k in keys or k[1] in discoverable}
    for root in complete:
        try:
            with folders.directory(root):
                pass
        except _FAILURES:
            inventory.failures[root] = "unavailable"
    inventory.complete.difference_update(inventory.failures)
    for key in keys - result.found.keys():
        if key[0] not in ("directory", "branch") or key[1] is None:
            continue
        path = key[1]
        if inside(path, complete) not in inventory.complete:
            continue
        if path in absent or (key[0] == "branch" and path in repositories):
            result.missing.add(key)
    return result
