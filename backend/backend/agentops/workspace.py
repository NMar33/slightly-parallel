"""Single-launch workspace effects. Settings authorize roots and supply the default base."""
from __future__ import annotations

import os
import subprocess
import sys
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from .. import termlib

GIT_TIMEOUT_S = 120


class InvalidWorkspace(ValueError):
    pass


class UncertainWorkspace(OSError):
    """The path changed or an external effect could not be accounted for."""


class Occupied(InvalidWorkspace):
    pass


def git(directory: Path, *args: str, parent_fd: int | None = None) -> str:
    # In particular, never inherit a parent process's GIT_DIR or GIT_WORK_TREE.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    command = ["git", "-C", str(directory), *args]
    descriptors = ()
    if parent_fd is not None:
        # A separate interpreter keeps Python out of the threaded server's fork-to-exec gap.
        git_dir = git(directory, "rev-parse", "--absolute-git-dir")
        enter = ("import os,sys; fd=int(sys.argv[1]); os.fchdir(fd); os.close(fd); "
                 "os.execvp('git', sys.argv[2:])")
        command = [sys.executable, "-I", "-S", "-c", enter, str(parent_fd),
                   "git", "--git-dir=" + git_dir, *args]
        descriptors = (parent_fd,)
    result = subprocess.run(command, env=env, pass_fds=descriptors,
                            stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=GIT_TIMEOUT_S)
    return os.fsdecode(result.stdout).rstrip("\r\n")


def checked(path: Path) -> Path:
    try:
        return Path(termlib.confirm_folder(str(path)).path)
    except (termlib.CwdChangedError, termlib.CwdControlError) as exc:
        raise InvalidWorkspace("Directory changed or unavailable") from exc


def open_directory(parent: Path) -> int:
    """Open every component without following links, keeping the parent pinned for mkdirat."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(parent.anchor, flags)
    try:
        for part in parent.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


@contextmanager
def hold_windows(directory: Path):
    """Deny renames of the directory and its ancestors until the operation exits."""
    import ctypes
    import stat
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                  wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    attributes, list_directory, share_read_write, existing = 0x80, 0x01, 3, 3
    backup_semantics, open_reparse_point = 0x02000000, 0x00200000
    with ExitStack() as handles:
        for parent in (*reversed(directory.parents), directory):
            if parent == Path(directory.anchor):
                continue
            handle = kernel.CreateFileW(str(parent), attributes | list_directory, share_read_write, None, existing,
                                        backup_semantics | open_reparse_point, None)
            if handle in (None, wintypes.HANDLE(-1).value):
                raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
            handles.callback(kernel.CloseHandle, handle)
            if getattr(parent.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise InvalidWorkspace("Parent changed")
        checked(directory)
        yield


def reserve_windows(path: Path) -> os.stat_result:
    with hold_windows(path.parent):
        try:
            path.mkdir()
        except FileExistsError:
            raise Occupied("Directory already exists") from None
        return checked(path).stat()


def reserve(path: Path) -> os.stat_result:
    try:
        if os.name == "nt":
            return reserve_windows(path)
        fd = open_directory(path.parent)
        try:
            parent = os.fstat(fd)
            if not os.path.samestat(checked(path.parent).stat(), parent):
                raise InvalidWorkspace("Parent changed")
            try:
                os.mkdir(path.name, dir_fd=fd)
            except FileExistsError:
                raise Occupied("Directory already exists") from None
            created = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
            if (not os.path.samestat(checked(path.parent).stat(), parent)
                    or not os.path.samestat(checked(path).stat(), created)):
                raise InvalidWorkspace("Directory changed")
            return created
        finally:
            os.close(fd)
    except Occupied:
        raise
    except (InvalidWorkspace, OSError) as exc:
        raise UncertainWorkspace(f"Verify the directory and its parent: {path}") from exc


def destination(root: Path, relative: str) -> Path:
    child = Path(relative)
    if (not child.parts or child.anchor or ".." in child.parts or ":" in relative
            or termlib.cwd_has_controls(relative) or "\x00" in relative):
        raise InvalidWorkspace("Choose a relative directory under the creation root")
    parent = checked(root)
    for part in child.parts[:-1]:
        parent = checked(parent / part)
    target = parent / child.name
    if os.path.lexists(target):
        raise Occupied("Directory already exists")
    return target


@dataclass(frozen=True)
class Worktree:
    repository: Path
    root: Path
    relative: str
    branch: str
    sha: str

    @property
    def ref(self) -> str:
        return "refs/heads/" + self.branch

    @property
    def path(self) -> Path:
        return self.root / self.relative

    @classmethod
    def plan(cls, repository: Path, root: Path, relative: str, branch: str, base: str) -> Worktree:
        destination(root, relative)
        if os.name != "nt" and (os.mkdir not in os.supports_dir_fd or not hasattr(os, "O_NOFOLLOW")
                                or not hasattr(os, "O_DIRECTORY")):
            raise InvalidWorkspace("Secure worktree creation is unavailable on this platform")
        if not branch or branch.startswith("-") or branch == "HEAD" or not base or base.startswith("-"):
            raise InvalidWorkspace("Invalid branch or base")
        try:
            if Path(git(checked(repository), "rev-parse", "--show-toplevel")) != repository:
                raise InvalidWorkspace("Select the repository root")
            git(repository, "check-ref-format", "refs/heads/" + branch)
            sha = git(repository, "rev-parse", "--verify", "--end-of-options", base + "^{commit}")
        except (subprocess.CalledProcessError, ValueError) as exc:
            raise InvalidWorkspace("Invalid repository, branch or base") from exc
        return cls(repository, root, relative, branch, sha)

    def create_branch(self) -> None:
        destination(self.root, self.relative)
        try:
            git(checked(self.repository), "branch", "--no-track", "--", self.branch, self.sha)
        except subprocess.CalledProcessError:
            refs = git(self.repository, "for-each-ref", "--format=%(refname)", self.ref).splitlines()
            if refs:
                reason = "Branch already exists" if self.ref in refs else "Branch conflicts with nested refs"
                raise Occupied(reason) from None
            raise

    def reserve_directory(self) -> os.stat_result:
        if git(checked(self.repository), "rev-parse", "--verify", self.ref) != self.sha:
            raise InvalidWorkspace("Branch has changed")
        path = destination(self.root, self.relative)
        # Git accepts existing empty folders. Reserve the leaf exclusively first.
        return reserve(path)

    def create_tree(self, reserved: os.stat_result) -> None:
        path = checked(self.path)
        if not os.path.samestat(path.stat(), reserved) or any(path.iterdir()):
            raise InvalidWorkspace("Reserved directory changed")
        parent = checked(path.parent).stat()
        repository = checked(self.repository)
        if os.name == "nt":
            with hold_windows(path):
                if (not os.path.samestat(path.parent.stat(), parent)
                        or not os.path.samestat(path.stat(), reserved) or any(path.iterdir())):
                    raise UncertainWorkspace("Reserved directory changed")
                git(repository, "worktree", "add", "--", str(path), self.branch)
        else:
            fd = open_directory(path.parent)
            try:
                if (not os.path.samestat(os.fstat(fd), parent)
                        or not os.path.samestat(os.stat(path.name, dir_fd=fd, follow_symlinks=False), reserved)):
                    raise UncertainWorkspace("Reserved directory changed")
                git(repository, "worktree", "add", "--", path.name, self.branch, parent_fd=fd)
            finally:
                os.close(fd)
        try:
            if not os.path.samestat(checked(path).stat(), reserved):
                raise InvalidWorkspace("Directory replaced")
            self.verify()
        except (InvalidWorkspace, OSError, subprocess.SubprocessError) as exc:
            raise UncertainWorkspace(f"Verify worktree after checkout: {path}") from exc

    def verify(self) -> None:
        directory = checked(self.path)
        if (Path(git(directory, "rev-parse", "--show-toplevel")) != directory
                or git(directory, "symbolic-ref", "HEAD") != self.ref
                or git(directory, "rev-parse", "--verify", "HEAD") != self.sha
                or git(directory, "rev-parse", "--path-format=absolute", "--git-common-dir")
                != git(checked(self.repository), "rev-parse", "--path-format=absolute", "--git-common-dir")):
            raise InvalidWorkspace("Worktree, branch or base changed")
