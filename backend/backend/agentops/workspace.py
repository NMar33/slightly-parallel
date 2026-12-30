"""Single-launch workspace effects. Settings authorize roots and supply the default base."""
from __future__ import annotations

import os
import subprocess
import sys
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from .. import file_safety, gitmirror, termlib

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
    flags = os.O_RDONLY | os.O_DIRECTORY
    fd = file_safety.open_nofollow(parent.anchor, flags)
    try:
        for part in parent.parts[1:]:
            child = file_safety.open_nofollow(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


@contextmanager
def hold_windows(directory: Path):
    """Deny renames of the directory and its ancestors until the operation exits."""
    import stat
    from ..file_safety import WindowsFile as win, windows_open

    with ExitStack() as handles:
        for parent in (*reversed(directory.parents), directory):
            if parent == Path(directory.anchor):
                continue
            windows_open(parent, handles, access=win.READ_ATTRIBUTES | win.LIST_DIRECTORY,
                         share=win.SHARE_READ_WRITE, disposition=win.OPEN_EXISTING,
                         flags=win.BACKUP_SEMANTICS | win.OPEN_REPARSE_POINT)
            if getattr(parent.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise InvalidWorkspace("Parent changed")
        checked(directory)
        yield


def reserve_windows(path: Path, *, exist_ok: bool = False) -> os.stat_result:
    with hold_windows(path.parent):
        try:
            path.mkdir(exist_ok=exist_ok)
        except FileExistsError:
            raise Occupied("Directory already exists") from None
        return checked(path).stat()


def reserve(path: Path, *, exist_ok: bool = False) -> os.stat_result:
    if exist_ok and os.path.lexists(path):
        return checked(path).stat()
    try:
        if os.name == "nt":
            return reserve_windows(path, exist_ok=exist_ok)
        fd = open_directory(path.parent)
        try:
            parent = os.fstat(fd)
            if not os.path.samestat(checked(path.parent).stat(), parent):
                raise InvalidWorkspace("Parent changed")
            try:
                os.mkdir(path.name, dir_fd=fd)
            except FileExistsError:
                if not exist_ok:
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
        if exist_ok:
            if isinstance(exc, InvalidWorkspace):
                raise
            raise InvalidWorkspace("Directory changed or unavailable") from exc
        raise UncertainWorkspace(f"Verify the directory and its parent: {path}") from exc


def relative_directory(relative: str) -> Path:
    child = Path(relative)
    if (not child.parts or child.anchor or ".." in child.parts or ":" in relative
            or termlib.cwd_has_controls(relative) or "\x00" in relative):
        raise InvalidWorkspace("Choose a relative directory under the creation root")
    return child


def destination(root: Path, relative: str, *, allow_missing_root: bool = False) -> Path:
    child = relative_directory(relative)
    if allow_missing_root and not os.path.lexists(root):
        checked(root.parent)
        return root / child
    parent = checked(root)
    for part in child.parts[:-1]:
        parent = checked(parent / part)
    target = parent / child.name
    if os.path.lexists(target):
        raise Occupied("Directory already exists")
    return target


def valid_branch(branch: str) -> bool:
    """A short branch name git takes: its own rules, and no option or HEAD."""
    if not branch or branch == "HEAD" or branch.startswith(("-", "refs/heads/")):
        return False
    try:
        return gitmirror._is_valid_full_refname(b"refs/heads/" + branch.encode())
    except UnicodeEncodeError:
        return False


def branch_sha(repository: Path, branch: str, base: str) -> str:
    if not valid_branch(branch) or not base or base.startswith("-"):
        raise InvalidWorkspace("Invalid branch or base")
    try:
        if Path(git(checked(repository), "rev-parse", "--show-toplevel")) != repository:
            raise InvalidWorkspace("Select the repository root")
        sha = git(repository, "rev-parse", "--verify", "--end-of-options", base + "^{commit}")
    except (subprocess.CalledProcessError, ValueError) as exc:
        raise InvalidWorkspace("Invalid repository, branch or base") from exc
    return sha


def branch_head(repository: Path, ref: str) -> str:
    return git(checked(repository), "rev-parse", "--verify", "--end-of-options", ref)


def check_branch(ref, refs):
    if ref in refs:
        raise Occupied("Branch already exists")
    if any(r.startswith(ref + "/") or ref.startswith(r + "/") for r in refs):
        raise Occupied("Branch conflicts with nested refs")


def create_branch(repository: Path, branch: str, sha: str) -> None:
    ref = "refs/heads/" + branch
    try:
        git(checked(repository), "branch", "--no-track", "--", branch, sha)
    except subprocess.CalledProcessError:
        # Include the top-level component: a racing parent ref also blocks a nested name.
        prefix = "refs/heads/" + branch.split("/", 1)[0]
        refs = git(repository, "for-each-ref", "--format=%(refname)", prefix).splitlines()
        check_branch(ref, refs)
        raise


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
    def plan(cls, repository: Path, root: Path, relative: str, branch: str, base: str,
             *, allow_missing_root: bool = False) -> Worktree:
        if allow_missing_root:
            destination(root, relative, allow_missing_root=True)
        else:
            destination(root, relative)
        if os.name != "nt" and (os.mkdir not in os.supports_dir_fd or not hasattr(os, "O_NOFOLLOW")
                                or not hasattr(os, "O_DIRECTORY")):
            raise InvalidWorkspace("Secure worktree creation is unavailable on this platform")
        sha = branch_sha(repository, branch, base)
        return cls(repository, root, relative, branch, sha)

    def create_branch(self) -> None:
        destination(self.root, self.relative)
        create_branch(self.repository, self.branch, self.sha)

    def reserve_directory(self) -> os.stat_result:
        if branch_head(self.repository, self.ref) != self.sha:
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
