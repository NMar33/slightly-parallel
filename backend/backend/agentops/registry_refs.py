"""Read local branch names in a repository found by registry_folders."""
from __future__ import annotations

import os
import stat
from contextlib import ExitStack, contextmanager
from pathlib import Path

from .. import file_safety, gitmirror, gitwork, termlib
from ..file_safety import WindowsFile as Win
from . import registry_folders as folders

PACKED_LIMIT = 4 * 1024 * 1024
DEPTH_LIMIT = 32


def _open(path: Path, fd: int | None) -> int:
    if fd is not None:
        return file_safety.open_nofollow(path.name, os.O_RDONLY | os.O_NONBLOCK, dir_fd=fd)
    import msvcrt

    with ExitStack() as handles:
        handle = file_safety.windows_open(
            path, handles, access=Win.GENERIC_READ, share=Win.SHARE_READ_WRITE,
            disposition=Win.OPEN_EXISTING, flags=Win.OPEN_REPARSE_POINT,
        )
        result = msvcrt.open_osfhandle(handle, os.O_RDONLY | getattr(os, "O_BINARY", 0))  # type: ignore[attr-defined]
        handles.pop_all()
        return result


@contextmanager
def _pinned(path: Path):
    with folders.directory(path.parent) as fd:
        before = os.lstat(path if fd is None else path.name, dir_fd=fd)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise OSError("Unsafe Git metadata")
        if fd is None and file_safety.cleanup_boundary(path):
            raise OSError("Unsafe Git metadata")
        with os.fdopen(_open(path, fd), "rb") as source:
            opened = os.fstat(source.fileno())
            if before.st_ino != opened.st_ino or (fd is not None and before.st_dev != opened.st_dev):
                raise OSError("Git metadata replaced")
            yield source
            after = os.fstat(source.fileno())
            if after.st_size != before.st_size or after.st_mtime_ns != before.st_mtime_ns:
                raise OSError("Git metadata changed")


def metadata(path: Path, limit: int = gitmirror.MAX_REF_BYTES) -> bytes:
    data = gitmirror.read_ref_bytes(path, opener=_pinned, limit=limit)
    if data is None:
        raise ValueError("Oversized Git metadata")
    return data


def _ref(name: str) -> str:
    if not gitmirror._is_valid_full_refname(name.encode()) or termlib.cwd_has_controls(name):
        raise ValueError("Invalid Git ref")
    return name


def _packed(git: Path) -> dict[str, str]:
    with folders.directory(git) as fd:
        try:
            os.lstat(git / "packed-refs" if fd is None else "packed-refs", dir_fd=fd)
        except FileNotFoundError:
            return {}
    data = metadata(git / "packed-refs", PACKED_LIMIT)
    names: dict[str, str] = {}
    for name, oid in gitwork.packed_refs(data.decode().split("\n"), strict=True):
        _ref(name)
        if name.startswith("refs/heads/"):
            names[name] = oid
            if len(names) > folders.NAME_LIMIT:
                raise ValueError("Too many branches")
    return names


def _loose(git: Path, *, all_refs=False) -> dict[str, str]:
    names: dict[str, str] = {}
    remaining = folders.NAME_LIMIT
    pending = [git / "refs" if all_refs else git / "refs" / "heads"]
    while pending:
        path = pending.pop()
        with folders.directory(path) as fd, os.scandir(path if fd is None else fd) as entries:
            for entry in entries:
                remaining -= 1
                child = path / entry.name
                relative = child.relative_to(git)
                if remaining < 0 or len(relative.parts) > DEPTH_LIMIT:
                    raise ValueError("Too many Git entries")
                info = child.lstat() if fd is None else entry.stat(follow_symlinks=False)
                if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    raise ValueError("Unsafe Git ref")
                if stat.S_ISDIR(info.st_mode):
                    pending.append(child)
                elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("Unsafe Git ref")
                elif all_refs and relative.parts[:2] != ("refs", "heads"):
                    continue
                elif value := gitmirror.parse_head_bytes(metadata(child)):
                    names[_ref(relative.as_posix())] = value[1] if value[0] == "oid" else ""
                else:
                    raise ValueError("Invalid loose ref")
    return names


def branches(repository: Path, *, all_refs=False) -> set[str]:
    """Return a complete set or raise. An error cannot establish absence."""
    return set(revisions(repository, all_refs=all_refs))


def revisions(repository: Path, *, all_refs=False) -> dict[str, str]:
    """Loose refs override packed ones. Symbolic branches have no direct OID.
    ``all_refs`` also checks that tags and remote refs are safe to read."""
    git = repository / ".git"
    if not repository.is_absolute() or ".." in repository.parts:
        raise ValueError("Invalid repository")
    with folders.directory(git) as fd:
        if file_safety.contains_linux_mount(repository, canonical=fd is not None):
            raise ValueError("Nested mount")
        with folders.directory(git / "objects"):
            pass
        if not gitmirror.parse_head_bytes(metadata(git / "HEAD")):
            raise ValueError("Invalid HEAD")
        for name in ("reftable", "commondir"):
            try:
                os.lstat(git / name if fd is None else name, dir_fd=fd)
            except FileNotFoundError:
                continue
            raise ValueError("Unsupported ref storage")
        names = _packed(git) | _loose(git, all_refs=all_refs)
        with folders.directory(git) as current:
            if fd is not None and (current is None or not os.path.samestat(os.fstat(fd), os.fstat(current))):
                raise OSError("Repository changed")
        return names
