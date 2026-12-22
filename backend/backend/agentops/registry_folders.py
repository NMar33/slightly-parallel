"""Bounded inventory of approved folders. A .git marker is never opened here."""
from __future__ import annotations

import os
import stat
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from .. import file_safety, termlib
from . import workspace

NAME_LIMIT = 4096


@dataclass
class Inventory:
    folders: dict[Path, str] = field(default_factory=dict)
    complete: set[Path] = field(default_factory=set)
    failures: dict[Path, str] = field(default_factory=dict)
    identities: dict[Path, os.stat_result] = field(default_factory=dict)

    @property
    def status(self):
        if self.failures:
            return "partial" if self.complete or self.folders or "limit" in self.failures.values() else "error"
        return "ok" if self.complete else "not_run"


@contextmanager
def directory(path: Path):
    if os.name == "nt":
        with workspace.hold_windows(path):
            yield None
        return
    fd = workspace.open_directory(path)
    try:
        yield fd
    finally:
        os.close(fd)


def marker(path: Path, fd: int | None) -> str:
    try:
        info = os.lstat(path / ".git" if fd is None else ".git", dir_fd=fd)
    except FileNotFoundError:
        return "absent"
    if fd is None and file_safety.cleanup_boundary(path / ".git"):
        raise OSError("Unsafe Git marker")
    if stat.S_ISDIR(info.st_mode):
        return "directory"
    if stat.S_ISREG(info.st_mode):
        return "file"
    raise OSError("Unsafe Git marker")


def children(root, fd, folders, identities):
    device = os.fstat(fd).st_dev if fd is not None else None
    failure = ""
    with os.scandir(root if fd is None else fd) as entries:
        for index, entry in enumerate(entries):
            if index >= NAME_LIMIT:
                return "limit"
            try:
                child = root / entry.name
                # Windows DirEntry.stat may omit the inode, so ask the filesystem.
                info = child.lstat() if fd is None else entry.stat(follow_symlinks=False)
                if not stat.S_ISDIR(info.st_mode):
                    continue
                boundary = file_safety.cleanup_boundary(child) if fd is None else info.st_dev != device
                if boundary or termlib.cwd_has_controls(entry.name):
                    failure = "boundary"
                    continue
                entry.name.encode("utf-8")  # Reject undecodable filesystem bytes before persistence.
                with directory(child) as child_fd:
                    actual = os.fstat(child_fd) if child_fd is not None else child.lstat()
                    if not os.path.samestat(info, actual):
                        raise OSError("Directory changed")
                    folders[child] = marker(child, child_fd)
                    identities[child] = actual
            except (OSError, ValueError, RuntimeError):
                failure = "child_unavailable"
    return failure


def inspect_root(result: Inventory, root: Path):
    if not root.is_absolute() or ".." in root.parts or termlib.cwd_has_controls(str(root)):
        raise OSError("Invalid root")
    with directory(root) as fd:
        if file_safety.contains_linux_mount(root, canonical=fd is not None):
            result.failures[root] = "mount"
            return
        kind = marker(root, fd)
        folders = {}
        if kind == "absent":
            failure = children(root, fd, folders, result.identities)
            if failure:
                result.failures[root] = failure
        else:
            folders[root] = kind
            result.identities[root] = os.fstat(fd) if fd is not None else root.lstat()
        if fd is not None:
            with directory(root) as current:
                if current is None or not os.path.samestat(os.fstat(fd), os.fstat(current)):
                    raise OSError("Root changed")
        result.folders.update(folders)


def inventory(roots: list[str]) -> Inventory:
    result = Inventory()
    for root in dict.fromkeys(map(Path, roots)):
        try:
            inspect_root(result, root)
        except (OSError, ValueError, RuntimeError):
            result.failures[root] = "unavailable"
        if root not in result.failures:
            result.complete.add(root)
    return result
