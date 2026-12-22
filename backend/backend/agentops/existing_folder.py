"""Read the identity and Git facts of a selected workspace without running Git."""
from __future__ import annotations

import os
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from .. import file_safety, gitmirror
from . import registry_facts as facts, registry_folders as folders, registry_refs as refs, workspace


@dataclass(frozen=True)
class Folder:
    path: Path
    identity: tuple[int, int]
    repository: Path | None = None
    ref: str | None = None
    sha: str | None = None


def check_path(path: Path, roots: set[Path]):
    root = facts.inside(path, roots)
    if root is None or any(part.lower() == ".git" for part in path.parts):
        raise workspace.InvalidWorkspace("Choose a directory under a creation or scan root")
    if file_safety.contains_linux_mount(root, canonical=True):
        raise workspace.InvalidWorkspace("Mount boundary in workspace root")


def _worktree(path: Path, roots: set[Path]) -> tuple[Path, Path]:
    link = facts.linked(path, roots=roots)
    if not link:
        raise workspace.InvalidWorkspace("Worktree repository outside the allowed roots or invalid link")
    repository, git = link
    check_path(repository, roots)
    # These are path lines, without the gitfile prefix. Compare names only.
    back = facts.git_path(git / "gitdir")
    common = facts.git_path(git / "commondir")
    if back != path / ".git" or common != repository / ".git":
        raise workspace.InvalidWorkspace("Worktree does not match its repository")
    return repository, git


def _access(path: Path, fd: int | None, writer: bool):
    if fd is None:
        # os.access(W_OK) ignores Windows ACLs. Request FILE_ADD_FILE without creating anything.
        win = file_safety.WindowsFile
        add_file = 0x0002
        with ExitStack() as handles:
            file_safety.windows_open(
                path, handles, access=win.LIST_DIRECTORY | (add_file if writer else 0),
                share=win.SHARE_READ_WRITE, disposition=win.OPEN_EXISTING,
                flags=win.BACKUP_SEMANTICS | win.OPEN_REPARSE_POINT,
            )
    elif not os.access(".", os.R_OK | os.X_OK | (os.W_OK if writer else 0), dir_fd=fd):
        raise workspace.InvalidWorkspace("Cannot confirm workspace access")


def is_project(path: Path, project: Path | None, info=None, project_info=None) -> bool:
    # Saved candidates only carry a name. Never reopen a path from the journal.
    if project is None:
        return False
    return path == project or (info is not None and os.path.samestat(info, project_info or project.stat()))


def inspect_path(path: Path, roots: set[Path], project: Path | None, writer: bool, *,
                 require_commit: bool = True) -> Folder:
    check_path(path, roots)
    with folders.directory(path) as fd:
        info = os.fstat(fd) if fd is not None else path.lstat()
        if not info.st_ino or is_project(path, project, info):
            raise workspace.InvalidWorkspace("Select a directory distinct from the project")
        _access(path, fd, writer)
        identity = file_safety.file_number(info)
        marker = folders.marker(path, fd)
        result = Folder(path, identity)
        if marker != "absent":
            repository, git = _worktree(path, roots) if marker == "file" else (path, path / ".git")
            revisions = refs.revisions(repository)
            head = gitmirror.parse_head_bytes(refs.metadata(git / "HEAD"))
            if not head:
                raise workspace.InvalidWorkspace("Invalid workspace HEAD")
            kind, value = head
            sha = value if kind == "oid" else revisions.get(value)
            # An unborn branch can identify a linked directory, but cannot supply a launch base.
            unborn = kind == "ref" and value.startswith("refs/heads/") and sha is None
            if (not sha or not sha.strip("0")) and (require_commit or not unborn):
                raise workspace.InvalidWorkspace("Cannot confirm the workspace branch revision")
            result = Folder(path, identity, repository, value if kind == "ref" else None, sha)
        with folders.directory(path) as current:
            now = os.fstat(current) if current is not None else path.lstat()
            if not os.path.samestat(info, now):
                raise workspace.InvalidWorkspace("Workspace changed during inspection")
        return result


def allowed_roots(settings) -> set[Path]:
    return set(map(Path, [*settings.create_roots, *settings.scan_roots])) if settings else set()


def inspect(settings, project: Path, root: Path, relative: str, *, writer: bool) -> Folder:
    roots = allowed_roots(settings)
    if root not in roots:
        raise workspace.InvalidWorkspace("Select a creation or scan root")
    path = root if relative == "." else root / workspace.relative_directory(relative)
    try:
        return inspect_path(path, roots, project, writer)
    except workspace.InvalidWorkspace:
        raise
    except (OSError, ValueError, RuntimeError, gitmirror.MirrorError) as error:
        raise workspace.InvalidWorkspace("Cannot verify the directory or Git metadata") from error
