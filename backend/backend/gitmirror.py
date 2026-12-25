"""Git backup: a mirror of every branch of a project's git repository, outside it.

Agents work in many folders of one repository at once; a branch deleted,
renamed or rebuilt by mistake is gone from it. The setting
``mirror.enabled`` (Settings › Backups › Git backup, off by default) is the
answer for every project; a project may have an answer of its own, on or
off, in ``settings.json`` under ``projects.<code/>.git_backup``, and then
that one counts (``on_for``). For a project that is on, the server
copies all branches of its repository into a bare repository inside the
data folder (its subfolder ``git-backup``, or the folder chosen in
``mirror.folder``) every ``mirror.every_minutes`` — unfinished branches too, from
every work folder (they share one set of refs). A mirror belongs to one
repository: its folder is named after it (``mirror_name``) and its state
says which; a project connected to another repository gets another mirror.
What Slightly Parallel stores is inside the data folder by default: the
copies have a subfolder of their own there, which the data's backups, the
file watcher and the other walkers of that folder leave out by name. The
turns are taken by the server's own loop, off the request path.

What is stored: ``settings.json`` at the data root (each project's own
answer under ``projects.<code>.git_backup``, true or false; legacy
``git_backup.json`` is migrated automatically); in the copies' folder a bare
repository for each repository, a lock file ``<mirror>.lock`` beside it, and inside it
``sp-mirror.json`` — whose mirror it is, the last good turn, the last try,
a turn that is running, the latest moment on record, the last packing.

What the mirror promises:

* A commit on any branch is in the mirror at the next turn, while the
  server runs. Uncommitted work is not in git and is not mirrored.
* A version that left its branch — the branch was deleted or renamed, or
  rebuilt so that the new tip does not continue the old one — is kept under
  ``refs/kept/<YYYYMMDD-HHMMSS>.<second>/<branch>`` for ``KEPT_DAYS`` days from that
  moment, and comes back as a new branch ``restored/<branch>-<when>`` with
  two lines of git (``restore_command``); an existing branch is never moved.
* A turn is one transaction under the mirror's lock (``sync``): one look at
  the repository, every leaving version named before its branch moves.
* The working repository is only read: ``git for-each-ref`` and the
  ``upload-pack`` a fetch by path starts take no lock there and write
  nothing. Nothing here packs, prunes or collects it. The mirror itself is
  packed after its first copy and once a day (``git gc`` in the mirror);
  a kept version has a ref, so that leaves it whole. The mirror has no
  remote of its own and is not a place anything is published from.
* ``fresh`` answers, for a deletion that wants to be sure first, whether a
  version is in the mirror and the mirror is known to be current. Unknown
  is no.

The same disk holds the repository and its mirror: this is not a defence
against a failed disk.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shlex
import stat
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from . import hookshared, ultralog
from .file_safety import (GIT_BACKUP_FOLDER, FileSafetyError, acquire_flock, atomic_write_json, is_link,
                          path_touches, safe_read_json as safe_read_json, store_folder, walk_path_hops)

log = logging.getLogger(__name__)

#: A kept version stays this long after it left its branch.
KEPT_DAYS = 30
#: A mirror whose last good turn is older than this is behind: the check-up
#: says so, and ``fresh`` answers no.
STALE_SECONDS = 3600
KEPT_TURNS = 2            # good turns that must start after a version was set aside before it may go
#: One git call on one project may take this long; a project that hangs is
#: cut off and the others go on.
GIT_TIMEOUT_SECONDS = 120
#: The server's loop looks at the clock this often; the interval itself is
#: the setting ``mirror.every_minutes``.
TICK_SECONDS = 60
#: Legacy file name for per-project overrides, now unified into ``settings.json["projects"][code]["git_backup"]``.
CHOICES_FILE = hookshared.LEGACY_GIT_BACKUP_FILE
#: The mirror is packed this often (and after its first copy); the working repository never.
GC_EVERY_SECONDS = 86400
GC_TIMEOUT_SECONDS = 900
#: What a turn wrote about itself, inside the mirror.
STATE_FILE = "sp-mirror.json"
KEPT = "refs/kept/"
HEADS = "refs/heads/"
#: Where a turn reads the repository into, before anything of the mirror's own changes.
INCOMING = "refs/incoming/"
#: A second turn on the same mirror waits this long for the first, then leaves.
LOCK_WAIT_SECONDS = 5.0

Run = Callable[..., "subprocess.CompletedProcess[Any]"]


class MirrorError(Exception):
    """A turn that could not be made; the text is for the check-up."""


FOLDER = GIT_BACKUP_FOLDER      # the copies' own subfolder of the data folder; what walks that folder asks file_safety.own_store


def _picked_source(chosen: str = "") -> tuple[str, str]:
    """Read ``SP_MIRROR_ROOT`` once and return ``(picked_text, source)``."""
    env = os.environ.get("SP_MIRROR_ROOT", "").strip()
    if env:
        return env, "SP_MIRROR_ROOT"
    setting = chosen.strip()
    if setting:
        return setting, "setting"
    return "", "data folder"


def root_source(chosen: str = "") -> str:
    """Where the copies' folder comes from: ``SP_MIRROR_ROOT`` (the variable, which goes first, as with the
    data's backups), ``setting`` (the operator chose a path), or ``data folder``."""
    return _picked_source(chosen)[1]


def resolve_place(data_root: Path, chosen: str = "") -> tuple[Path, str]:
    """The one place that decides where the copies live and which rule chose it: ``(path, source)``.

    What Slightly Parallel stores is inside the folder the operator chose
    for its data, by default. Another place by their word: the variable
    ``SP_MIRROR_ROOT`` (it goes first, and the page says so), or the
    setting ``mirror.folder`` (``chosen``; a full path).
    """
    picked, source = _picked_source(chosen)
    try:
        # One answer for the folder of a store (file_safety.store_folder): whatever keeps it from being a
        # place is a refusal with its reason, never an exception that stops a loop or a page.
        return store_folder(data_root, picked, FOLDER), source
    except ValueError as exc:
        raise MirrorError(f"the folder of the git backup cannot be used — {exc}") from exc


def mirror_root_for(data_root: Path, chosen: str = "") -> Path:
    """The folder of the copies: inside the data folder, in its own subfolder, unless another place was chosen."""
    return resolve_place(data_root, chosen)[0]


def _strip_line_end(raw: bytes) -> bytes:
    """Drop a single trailing LF or CRLF without stripping spaces, tabs or inner newlines."""
    if raw.endswith(b"\r\n"):
        return raw[:-2]
    if raw.endswith(b"\n"):
        return raw[:-1]
    return raw


def _inside(child: Path, parent: Path) -> bool:
    try:
        resolved_child = child.resolve()
        resolved_parent = parent.resolve()
    except (OSError, ValueError, RuntimeError) as exc:
        raise MirrorError(f"cannot resolve path to verify the mirror's place: {exc}") from exc
    try:
        resolved_child.relative_to(resolved_parent)
        return True
    except ValueError:
        return False


def _verb(args: list[str]) -> str:
    """The git command among its options, for a message: ``fetch`` in ``--git-dir X -c a=b fetch …``."""
    skip = False
    for arg in args:
        if skip:
            skip = False
        elif arg in ("--git-dir", "-c", "-C"):
            skip = True
        elif not arg.startswith("-"):
            return arg
    return args[0] if args else ""


def _git_bytes(args: list[str], *, cwd: Path | None = None, run: Run = subprocess.run, check: bool = True,
               timeout: int = GIT_TIMEOUT_SECONDS) -> bytes:
    """One git call returning raw stdout bytes so paths with newlines, spaces or non-UTF-8 bytes survive intact."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C"}
    try:
        out = run(["git", *args], cwd=str(cwd) if cwd else None, env=env, capture_output=True,
                  timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        raise MirrorError(f"git {_verb(args)} did not answer in {timeout} s") from exc
    except OSError as exc:
        raise MirrorError(f"git could not be started: {exc}") from exc
    raw_out = out.stdout.encode("utf-8", "surrogateescape") if isinstance(out.stdout, str) else (out.stdout or b"")
    raw_err = out.stderr.encode("utf-8", "surrogateescape") if isinstance(out.stderr, str) else (out.stderr or b"")
    if check and out.returncode != 0:
        msg = (raw_err or raw_out).decode("utf-8", "replace").strip()[:300]
        raise MirrorError(f"git {_verb(args)} failed: {msg}")
    return raw_out


def _git(args: list[str], *, cwd: Path | None = None, run: Run = subprocess.run, check: bool = True,
         timeout: int = GIT_TIMEOUT_SECONDS, input: str | None = None) -> str:  # noqa: A002 — subprocess's own name
    """One git call, without a prompt, a pager or the developer's hooks.

    Uses raw bytes rather than ``text=True`` so stdin (``update-ref --stdin``)
    always sends LF even on Windows, where text mode turns ``\\n`` into
    ``\\r\\n`` and git rejects ``start\\r`` as an unknown command.
    """
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C"}
    try:
        out = run(["git", *args], cwd=str(cwd) if cwd else None, env=env, capture_output=True,
                  timeout=timeout, check=False,
                  **({} if input is None else {"input": input.encode("utf-8")}))
    except subprocess.TimeoutExpired as exc:
        raise MirrorError(f"git {_verb(args)} did not answer in {timeout} s") from exc
    except OSError as exc:
        raise MirrorError(f"git could not be started: {exc}") from exc
    stdout = out.stdout if isinstance(out.stdout, str) else (out.stdout or b"").decode("utf-8", "replace")
    stderr = out.stderr if isinstance(out.stderr, str) else (out.stderr or b"").decode("utf-8", "replace")
    if check and out.returncode != 0:
        raise MirrorError(f"git {_verb(args)} failed: {(stderr or stdout).strip()[:300]}")
    return stdout


def common_dir(folder: Path, *, run: Run = subprocess.run) -> Path | None:
    """The repository a folder belongs to (the git dir its work folders share); None when it is not one."""
    if not folder.is_dir():
        return None
    try:
        raw = _strip_line_end(_git_bytes(["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=folder, run=run))
    except MirrorError:
        return None
    try:
        return Path(os.fsdecode(raw)).resolve() if raw else None
    except (OSError, ValueError, RuntimeError):
        return None


def _refs(git_dir: Path, prefix: str, *, run: Run) -> dict[str, str]:
    out = _git(["--git-dir", str(git_dir), "for-each-ref", "--format=%(objectname) %(refname)", prefix], run=run)
    found: dict[str, str] = {}
    for line in out.splitlines():
        sha, _, ref = line.partition(" ")
        if sha and ref.startswith(prefix):
            found[ref[len(prefix):]] = sha
    return found


def _kept_id(now: float, taken: set[str]) -> str:
    """The name of one turn's kept versions: the local time for a reader, the exact second for the count
    of days, and a number when that second already has one — ``20261217-104059.1797500459``.

    Never one that exists: a second change of a branch within the same
    second (or minute, as it once was) must not write over the first.
    """
    second = int(now) + (1 if now > int(now) else 0)      # rounded up: thirty days are never cut short
    base = f"{datetime.fromtimestamp(second).strftime('%Y%m%d-%H%M%S')}.{second}"
    name, n = base, 1
    while name in taken:
        n += 1
        name = f"{base}.{n}"
    return name


def _kept_ids(mirror: Path, *, run: Run) -> set[str]:
    return {k.split("/", 1)[0] for k in _refs(mirror, KEPT, run=run)}


def _kept_time(kept_id: str) -> int | None:
    """The second a kept version was set aside, from its name; None for a name this module did not write."""
    parts = kept_id.split(".")
    return int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else None


@dataclass
class Turn:
    """What one turn on one repository did."""

    source: str
    mirror: str
    branches: int = 0
    kept: list[str] = field(default_factory=list)       # refs written under refs/kept this turn
    dropped: list[str] = field(default_factory=list)    # kept refs past their days, removed
    error: str = ""


def work_folders(source_git: Path, *, run: Run = subprocess.run) -> list[Path]:
    """Every folder a repository's files are checked out in, as git itself lists them, and its own git folder.

    Uses ``--porcelain -z`` (NUL-separated raw bytes) so paths with newlines,
    Unicode line separators, tabs, trailing spaces or non-UTF-8 bytes are not
    split or mangled. A repository that cannot be asked is an error: a place
    is not allowed on a guess.
    """
    out = _git_bytes(["--git-dir", str(source_git), "worktree", "list", "--porcelain", "-z"], run=run)
    found = [source_git]
    if source_git.name == ".git":
        found.append(source_git.parent)
    for rec in out.split(b"\x00"):
        if rec.startswith(b"worktree "):
            found.append(Path(os.fsdecode(rec[len(b"worktree "):])))
    return found


def _resolve_strict(path: Path) -> Path:
    """Resolve ``path`` strictly: every component must exist, loops and unreadable links raise OSError."""
    return Path(os.path.realpath(path, strict=True))


def _same_dir(a: Path, b: Path) -> bool:
    """Whether two existing paths name the same directory on disk."""
    return os.path.samefile(a, b)


def _decode_fs_path(raw: bytes, label: str) -> str:
    """Decode raw path bytes from a git metadata file, refusing empty or NUL-bearing values."""
    if not raw or b"\x00" in raw:
        raise MirrorError(f"invalid path bytes in {label}")
    return os.fsdecode(raw)


_HEX_BYTES = frozenset(b"0123456789abcdefABCDEF")
_BAD_REF_BYTES = frozenset(b" ~^:?*[\\")
MAX_REF_BYTES = 4096


def read_ref_bytes(path: Path, *, opener=None, limit: int = MAX_REF_BYTES) -> bytes | None:
    """Bound a Git metadata read, optionally using a caller-pinned file."""
    with (path.open("rb") if opener is None else opener(path)) as fh:
        chunk = fh.read(limit + 1)
    return None if len(chunk) > limit else chunk


def _is_valid_full_refname(ref: bytes) -> bool:
    """Validate a full git refname under ``refs/`` per git-check-ref-format rules.

    Git forbids ``"@"`` as the entire refname (excluded by the ``refs/``
    prefix) and ``"@{"`` anywhere, while allowing ``"@"`` as a path component
    such as ``refs/heads/feature/@/fix``.
    """
    if not ref.startswith(b"refs/") or len(ref) <= 5:
        return False
    if ref.endswith((b"/", b".")) or b"//" in ref or b".." in ref or b"@{" in ref:
        return False
    if any(b < 0x20 or b == 0x7F or b in _BAD_REF_BYTES for b in ref):
        return False
    for part in ref.split(b"/"):
        if not part or part.startswith(b".") or part.endswith(b".lock"):
            return False
    return True


def parse_head_bytes(raw: bytes) -> tuple[str, str] | None:
    """Parse raw ``HEAD`` (or loose ref) bytes into ``("ref", refname)`` or ``("oid", sha)``, or ``None``.

    Accepts ``ref:`` followed by optional spaces/tabs and a valid full refname
    under ``refs/``, or a 40/64-character hex commit OID (normalized to
    lowercase). Strips a single trailing LF or CRLF without stripping inner
    whitespace.
    """
    head_raw = _strip_line_end(raw)
    if not head_raw or b"\x00" in head_raw:
        return None
    if head_raw.startswith(b"ref:"):
        ref_bytes = head_raw[4:].lstrip(b" \t")
        if _is_valid_full_refname(ref_bytes):
            return ("ref", os.fsdecode(ref_bytes))
        return None
    if len(head_raw) in (40, 64) and all(b in _HEX_BYTES for b in head_raw):
        return ("oid", head_raw.decode("ascii").lower())
    return None


def _require_valid_gitdir(git_dir: Path, commondir: Path, label: str) -> None:
    """Verify ``git_dir`` / ``commondir`` looks like a real git directory (HEAD + objects + refs/reftable).

    Prevents a broken or spoofed ``.git`` entry (e.g. ``gitdir: empty_folder`` or
    ``HEAD = ref: nope``) from passing as a harmless foreign repository: unknown
    ownership is refusal.
    """
    head = git_dir / "HEAD"
    try:
        head_st = os.stat(head)
        if not stat.S_ISREG(head_st.st_mode):
            raise MirrorError(f"not a valid git directory ({label}): HEAD is missing or not a file in {git_dir}")
        chunk = read_ref_bytes(head)
        if chunk is None:
            raise MirrorError(f"not a valid git directory ({label}): HEAD too large in {git_dir}")
    except MirrorError:
        raise
    except (OSError, ValueError, RuntimeError) as exc:
        raise MirrorError(f"not a valid git directory ({label}): cannot read HEAD in {git_dir}: {exc}") from exc
    if parse_head_bytes(chunk) is None:
        raise MirrorError(f"not a valid git directory ({label}): invalid HEAD in {git_dir}")
    try:
        has_objects = stat.S_ISDIR(os.stat(commondir / "objects").st_mode)
    except (OSError, ValueError, RuntimeError):
        has_objects = False
    has_refs = False
    for ref_store in ("refs", "reftable"):
        try:
            if stat.S_ISDIR(os.stat(commondir / ref_store).st_mode):
                has_refs = True
                break
        except (OSError, ValueError, RuntimeError):
            continue
    if not (has_objects and has_refs):
        raise MirrorError(f"not a valid git directory ({label}): missing objects or refs in {commondir}")


def _commondir_of_gitdir(git_dir: Path) -> Path:
    """Common git directory of an existing ``git_dir`` by reading ``commondir`` directly (no git subprocess)."""
    commondir_file = git_dir / "commondir"
    try:
        os.lstat(commondir_file)
    except FileNotFoundError:
        return git_dir
    except (OSError, ValueError) as exc:
        raise MirrorError(f"cannot inspect {commondir_file}: {exc}") from exc
    try:
        raw = _strip_line_end(commondir_file.read_bytes())
    except (OSError, ValueError) as exc:
        raise MirrorError(f"cannot read {commondir_file}: {exc}") from exc
    target_text = _decode_fs_path(raw, str(commondir_file))
    target = Path(target_text) if os.path.isabs(target_text) else (git_dir / target_text)
    try:
        resolved = _resolve_strict(target)
    except (OSError, ValueError) as exc:
        raise MirrorError(f"cannot follow commondir in {commondir_file}: {exc}") from exc
    if not resolved.is_dir():
        raise MirrorError(f"commondir in {commondir_file} is not a folder: {resolved}")
    return resolved


def parse_gitdir_bytes(raw: bytes, folder: Path, *, source: Path | None = None) -> Path:
    """Parse a gitfile target without resolving or inspecting it."""
    dot_git = source if source is not None else folder / ".git"
    raw = _strip_line_end(raw)
    if not raw.startswith(b"gitdir: "):
        raise MirrorError(f"invalid gitfile format in {dot_git}")
    target_text = _decode_fs_path(raw[8:], str(dot_git))
    return Path(target_text) if os.path.isabs(target_text) else (folder / target_text)


def resolve_git_entry(folder: Path) -> tuple[Path, Path] | None:
    """If ``folder`` has a ``.git`` entry (folder, gitdir file or link), return ``(git_dir, commondir)``.

    Requires git's exact ``gitdir: `` prefix (with space) and verifies that the
    resolved gitdir/commondir is a valid git directory. Any format, NUL-byte,
    validity, or read error raises ``MirrorError`` (unknown is no).
    """
    dot_git = folder / ".git"
    try:
        st = os.lstat(dot_git)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise MirrorError(f"cannot inspect {dot_git}: {exc}") from exc
    if stat.S_ISLNK(st.st_mode):
        try:
            dot_git = _resolve_strict(dot_git)
            st = os.stat(dot_git)
        except (OSError, ValueError) as exc:
            raise MirrorError(f"cannot follow .git link in {folder}: {exc}") from exc
    if stat.S_ISDIR(st.st_mode):
        try:
            git_dir = _resolve_strict(dot_git)
        except (OSError, ValueError) as exc:
            raise MirrorError(f"cannot resolve {dot_git}: {exc}") from exc
        commondir = _commondir_of_gitdir(git_dir)
        _require_valid_gitdir(git_dir, commondir, str(dot_git))
        return git_dir, commondir
    if stat.S_ISREG(st.st_mode):
        try:
            raw = dot_git.read_bytes()
        except (OSError, ValueError) as exc:
            raise MirrorError(f"cannot read {dot_git}: {exc}") from exc
        target = parse_gitdir_bytes(raw, folder, source=dot_git)
        try:
            git_dir = _resolve_strict(target)
        except (OSError, ValueError) as exc:
            raise MirrorError(f"cannot follow gitdir in {dot_git}: {exc}") from exc
        if not git_dir.is_dir():
            raise MirrorError(f"gitdir in {dot_git} is not a folder: {git_dir}")
        commondir = _commondir_of_gitdir(git_dir)
        _require_valid_gitdir(git_dir, commondir, str(dot_git))
        return git_dir, commondir
    raise MirrorError(f"unrecognized .git entry in {folder}")


def _chain_up(path: Path) -> list[Path]:
    """``path`` followed by each parent up to the filesystem root."""
    out: list[Path] = []
    cur = path
    while True:
        out.append(cur)
        if cur.parent == cur:
            break
        cur = cur.parent
    return out


def _check_ancestors_against_source(mirror: Path, source_git: Path) -> None:
    """Decide from the filesystem itself whether ``mirror`` stands inside ``source_git`` or any of its work trees.

    Walks from ``mirror`` up to the filesystem root (logical, every symlink hop,
    and strictly resolved ancestors). Every existing folder's ``.git`` entry
    (directory, ``gitdir: `` file — separate-git-dir, linked worktree, submodule
    — or link) is resolved to its commondir directly from disk and validated as
    a real git directory. Matching the source's commondir (by ``os.path.samefile``),
    nesting in either direction (submodule and superproject), or any read/link/
    format/NUL/validity error along the way is a refusal.
    """
    try:
        source_real = _resolve_strict(source_git)
    except (OSError, ValueError) as exc:
        raise MirrorError(f"the repository's git folder cannot be inspected: {exc}") from exc
    source_common = _commondir_of_gitdir(source_real)

    if "\0" in str(mirror):
        raise MirrorError("the mirror's path holds a NUL character")
    abs_mirror = mirror if mirror.is_absolute() else Path(os.path.abspath(mirror))
    to_inspect: list[Path] = []
    seen_str: set[str] = set()

    def queue_dir(d: Path) -> None:
        key = str(d)
        if key not in seen_str:
            seen_str.add(key)
            to_inspect.append(d)

    # Also inspect every directory visited across symlink hops (e.g. alias -> work/link_out -> outside).
    try:
        for candidate, _is_final in walk_path_hops(abs_mirror):
            try:
                c_st = os.lstat(candidate)
            except FileNotFoundError:
                break
            except (OSError, ValueError) as exc:
                raise MirrorError(f"cannot inspect {candidate} to verify the mirror's place: {exc}") from exc
            if stat.S_ISDIR(c_st.st_mode):
                for r_anc in _chain_up(candidate):
                    queue_dir(r_anc)
    except MirrorError:
        raise
    except (OSError, ValueError) as exc:
        raise MirrorError(f"cannot follow links in {mirror} to verify the mirror's place: {exc}") from exc

    for anc in _chain_up(abs_mirror):
        try:
            st = os.lstat(anc)
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as exc:
            raise MirrorError(f"cannot inspect {anc} to verify the mirror's place: {exc}") from exc
        if stat.S_ISLNK(st.st_mode):
            try:
                real = _resolve_strict(anc)
                real_st = os.stat(real)
            except (OSError, ValueError) as exc:
                raise MirrorError(f"cannot follow link {anc} to verify the mirror's place: {exc}") from exc
            if not stat.S_ISDIR(real_st.st_mode):
                if anc != abs_mirror:
                    raise MirrorError(f"{anc} is not a folder")
                continue
            for r_anc in _chain_up(real):
                queue_dir(r_anc)
        elif stat.S_ISDIR(st.st_mode):
            try:
                real = _resolve_strict(anc)
            except (OSError, ValueError) as exc:
                raise MirrorError(f"cannot resolve {anc} to verify the mirror's place: {exc}") from exc
            queue_dir(anc)
            for r_anc in _chain_up(real):
                queue_dir(r_anc)
        elif anc != abs_mirror:
            raise MirrorError(f"{anc} is not a folder")

    for folder in to_inspect:
        try:
            if _same_dir(folder, source_common) or _same_dir(folder, source_real):
                raise MirrorError(f"the mirror {mirror} would be inside the repository it copies; "
                                  "choose another folder (Settings, Git backup folder)")
        except MirrorError:
            raise
        except (OSError, ValueError) as exc:
            raise MirrorError(f"cannot inspect {folder} to verify the mirror's place: {exc}") from exc
        found = resolve_git_entry(folder)
        if found is None:
            continue
        found_git, found_common = found
        try:
            belongs = (
                _same_dir(found_common, source_common)
                or _same_dir(found_git, source_real)
                or _inside(found_common, source_common)
                or _inside(source_common, found_common)
            )
        except MirrorError:
            raise
        except (OSError, ValueError, RuntimeError) as exc:
            raise MirrorError(f"cannot compare {found_common} with {source_common}: {exc}") from exc
        if belongs:
            raise MirrorError(f"the mirror {mirror} would be inside the repository it copies; "
                              "choose another folder (Settings, Git backup folder)")


def check_place(mirror: Path, source_git: Path, data_root: Path | None, *, run: Run = subprocess.run) -> None:
    """Where a mirror may stand. One rule, asked before every turn and by everyone who shows or trusts a mirror.

    * Never in the repository it copies: decided from the filesystem itself by
      walking up from ``mirror`` to root and checking every ``.git`` entry
      (directory or ``gitdir: `` file, including ``--separate-git-dir``, linked
      worktrees and submodules) against the source's commondir, with
      ``work_folders`` (``git worktree list --porcelain -z``) as a second net,
      plus never containing the repository itself. Any read, format, NUL-byte,
      validity, or link error along the way is a refusal.
    * In the data folder only in the copies' own subfolder, ``FOLDER``, and
      only when that is a real folder there: the data's backups and the
      file watcher leave out that name at the top of the data folder, so a
      link of that name to another place (the records, a repository) is
      refused — even when reached through an outer alias link — the place is
      the physical tree ``<data folder>/FOLDER``, not whatever a link calls so.
    * Anywhere else — a folder the user chose outside the data folder — is
      allowed, as long as it does not come to lie in the data folder by
      another road.
    """
    try:
        if is_link(mirror):
            raise MirrorError(f"the mirror {mirror} is a symbolic link; a real folder is needed")
    except MirrorError:
        raise
    except (OSError, ValueError, RuntimeError) as exc:
        raise MirrorError(f"cannot inspect {mirror} to verify the mirror's place: {exc}") from exc
    try:
        folders = work_folders(source_git, run=run)
    except (MirrorError, subprocess.TimeoutExpired, OSError, ValueError, RuntimeError) as exc:
        raise MirrorError(f"the repository's work folders could not be listed, so no place is known to be outside them: {exc}") from exc
    if data_root is not None:
        try:
            own = data_root.resolve() / FOLDER              # the name itself, not what it may link to
            if is_link(own) or (os.path.lexists(own) and not own.is_dir()):
                if path_touches(mirror, own) or _inside(mirror, data_root):
                    raise MirrorError(f"{own} is a link or not a folder; the copies need a real folder of that name in the data folder")
            if _inside(mirror, data_root):
                try:
                    mirror.resolve().relative_to(own)
                except ValueError:
                    raise MirrorError(f"the mirror {mirror} would be among the records of the data folder; "
                                      f"inside it only its subfolder {FOLDER} is for copies") from None
        except MirrorError:
            raise
        except (OSError, ValueError, RuntimeError) as exc:
            raise MirrorError(f"cannot inspect {data_root} to verify the mirror's place: {exc}") from exc
    _check_ancestors_against_source(mirror, source_git)
    try:
        in_repo = (
            any(_inside(mirror, folder) for folder in folders)
            or _inside(source_git, mirror)
            or any(_inside(folder, mirror) for folder in folders)
        )
    except MirrorError:
        raise
    except (OSError, ValueError, RuntimeError) as exc:
        raise MirrorError(f"cannot verify the mirror's place against the repository: {exc}") from exc
    if in_repo:
        raise MirrorError(f"the mirror {mirror} would be inside the repository it copies; "
                          "choose another folder (Settings, Git backup folder)")


def _transaction(mirror: Path, lines: list[str], *, run: Run) -> None:
    """Change refs of the mirror in one git transaction: every line or none (``git update-ref --stdin``).

    Each line names the value it expects to replace, so a ref that is not
    what this turn read is an error, not a silent overwrite.
    """
    if lines:
        _git(["--git-dir", str(mirror), "update-ref", "--stdin"], run=run,
             input="start\n" + "\n".join(lines) + "\nprepare\ncommit\n")


def sync(source_git: Path, mirror: Path, *, now: float | None = None, data_root: Path | None = None,
         run: Run = subprocess.run) -> Turn:
    """One turn: bring the mirror up to the repository's branches, keeping what left them.

    Reads ``source_git``; writes only under ``mirror`` (and its lock file
    beside it), and not even a line of state when the mirror's place is
    refused. A turn is one transaction in everything that counts:

    * One turn at a time on a mirror, between processes too (the lock). A
      second one leaves with an error and changes nothing.
    * Before any ref moves the state says a turn is running; if that cannot
      be written the turn does not start. Success is written last. So a
      turn that was killed, or whose end could not be recorded, leaves the
      mirror "not known to be current" (``fresh``).
    * The repository is read once: a fetch into ``refs/incoming/*``. What
      changed is worked out from that one snapshot against the mirror's own
      branches — never from a second look at the repository, which may have
      moved in between.
    * Every version about to leave its branch gets a name under
      ``refs/kept/`` in the same git transaction that takes it off the
      branch; then the new tips are set, each against the value this turn
      read. (Two transactions, not one: git cannot replace ``topic`` by
      ``topic/sub`` inside a single one. After the first, nothing is
      unnamed.)
    * The snapshot in ``refs/incoming/*`` stays until the turn's success is
      on record. A turn that finds one left behind — the turn before it was
      cut — first gives a kept name to every version in it that is neither
      a branch nor kept; so a version this mirror has fetched once is never
      left without a name, whatever the repository does meanwhile.
    * Removing is the one dangerous thing here, so every doubt keeps: a
      kept version goes only after ``KEPT_DAYS`` by the latest clock on
      record, seen past them by two good turns in a row, and not before two
      good turns have started after it was set aside; a turn that sees the
      clock behind removes nothing.
    """
    now = time.time() if now is None else now
    turn = Turn(source=str(source_git), mirror=str(mirror))
    try:
        check_place(mirror, source_git, data_root, run=run)
        mirror.parent.mkdir(parents=True, exist_ok=True)
        # Asked again with the folder made: a link put there since the first look is seen before the lock file is.
        check_place(mirror, source_git, data_root, run=run)
    except MirrorError as exc:
        turn.error = str(exc)           # refused: no mirror is made, nothing recorded there
        return turn
    except OSError as exc:
        turn.error = f"{type(exc).__name__}: {exc}"
        return turn
    try:
        with acquire_flock(lock_path(mirror), timeout_s=LOCK_WAIT_SECONDS):
            try:
                check_place(mirror, source_git, data_root, run=run)     # and once more under the lock, before any git write
            except MirrorError as exc:
                turn.error = str(exc)
                return turn
            _turn(source_git, mirror, now, turn, run)
    except FileSafetyError:
        turn.error = "another turn of this mirror is running"
    except OSError as exc:
        turn.error = f"{type(exc).__name__}: {exc}"
    return turn


def _turn(source_git: Path, mirror: Path, now: float, turn: Turn, run: Run) -> None:
    """The turn itself, under the mirror's lock."""
    made = not (mirror / "HEAD").is_file()
    if made:
        try:
            mirror.mkdir(parents=True, exist_ok=True)
            _git(["init", "--bare", "--quiet", str(mirror)], run=run)
        except (MirrorError, OSError) as exc:
            turn.error = str(exc)
            return
    state = read_state(mirror)
    # A mirror that holds branches and has lost the record of whose they are is nobody's to write
    # into: a guess here could put one repository's branches over another's.
    if not made and not state.get("source"):
        try:
            holds = bool(_refs(mirror, HEADS, run=run) or _refs(mirror, KEPT, run=run))
        except (MirrorError, subprocess.TimeoutExpired, OSError) as exc:
            turn.error = f"the mirror could not be read: {exc}"
            return
        if holds:
            turn.error = "this mirror has no record of its repository; nothing was copied into it"
            return
    # A mirror is one repository's, for good: its folder is named after that repository, and its
    # state says which. Another repository's branches never go into it.
    if state.get("source") not in (None, str(source_git)):
        turn.error = f"this mirror belongs to another repository ({state.get('source')}); nothing was copied into it"
        return
    # The latest moment this mirror has ever recorded: a clock that went back is seen against it.
    clock_max = max([float(v) for v in (state.get("clock_max"), state.get("ok_at"), state.get("tried_at"))
                     if isinstance(v, (int, float))], default=0.0)
    behind = now < clock_max
    previous_ok = state.get("ok_at") if isinstance(state.get("ok_at"), (int, float)) else None
    state.update({"source": turn.source, "running_at": now, "tried_at": now, "clock_max": max(clock_max, now)})
    try:
        atomic_write_json(mirror / STATE_FILE, state)
    except OSError as exc:
        turn.error = f"the mirror's state cannot be written, the turn did not start: {exc}"
        return
    upper = max(clock_max, now)        # no kept version is dated before a moment this mirror has seen
    seen = {k: int(v) for k, v in (state.get("kept_turns") or {}).items() if isinstance(v, int)}
    incoming: dict[str, str] = {}
    try:
        held = _refs(mirror, HEADS, run=run)
        # A snapshot left behind: the turn before this one was cut. What it fetched and no branch holds
        # gets a kept name now, with its full days, before the snapshot goes — also when an older kept
        # name holds the same version: that one may run out today. (The snapshot must go before the
        # fetch: a branch `topic` there would not let today's `topic/sub` in.)
        named = set(held.values())
        left = _refs(mirror, INCOMING, run=run)
        if left:
            left_id = _kept_id(upper, _kept_ids(mirror, run=run))
            orphans = {n: sha for n, sha in left.items() if sha not in named}
            _transaction(mirror, [f"create {KEPT}{left_id}/{n} {sha}" for n, sha in orphans.items()]
                         + [f"delete {INCOMING}{n} {sha}" for n, sha in left.items()], run=run)
            turn.kept += [f"{KEPT}{left_id}/{n}" for n in orphans]
        # The one look at the repository.
        _git(["--git-dir", str(mirror), "-c", "gc.auto=0", "fetch", "--quiet", "--no-tags", "--force",
              str(source_git), f"+{HEADS}*:{INCOMING}*"], run=run)
        incoming = _refs(mirror, INCOMING, run=run)
        kept_id = _kept_id(upper, _kept_ids(mirror, run=run))
        leave: list[str] = []      # kept names, and the branches those versions leave
        arrive: list[str] = []     # the new tips
        for name, old in held.items():
            new = incoming.get(name)
            if new == old:
                continue
            if new is not None and _is_ancestor(mirror, old, new, run=run):
                arrive.append(f"update {HEADS}{name} {new} {old}")     # the branch only grew: the old version is in it
                continue
            leave += [f"create {KEPT}{kept_id}/{name} {old}", f"delete {HEADS}{name} {old}"]
            turn.kept.append(f"{KEPT}{kept_id}/{name}")
            if new is not None:
                arrive.append(f"create {HEADS}{name} {new}")
        arrive += [f"create {HEADS}{name} {new}" for name, new in incoming.items() if name not in held]
        _transaction(mirror, leave, run=run)
        _transaction(mirror, arrive, run=run)
        # Kept versions past their days go — see the rules in `sync`. Every doubt keeps.
        if not behind and previous_ok is not None:
            limit = KEPT_DAYS * 86400
            gone = [(k, sha) for k, sha in _refs(mirror, KEPT, run=run).items()
                    if (at := _kept_time(k.split("/", 1)[0])) is not None
                    and now - at > limit and float(previous_ok) - at > limit
                    and seen.get(k.split("/", 1)[0], 0) >= KEPT_TURNS]
            _transaction(mirror, [f"delete {KEPT}{k} {sha}" for k, sha in gone], run=run)
            turn.dropped = [f"{KEPT}{k}" for k, _ in gone]
        turn.branches = len(incoming)
        if behind:
            turn.error = (f"the clock is behind this mirror's record ({datetime.fromtimestamp(clock_max):%Y-%m-%d %H:%M:%S}): "
                          "the copy was made, it does not count as current, and nothing was removed")
    except subprocess.TimeoutExpired:
        turn.error = f"git did not answer in {GIT_TIMEOUT_SECONDS} s"
    except MirrorError as exc:
        turn.error = str(exc)
    except OSError as exc:
        turn.error = f"{type(exc).__name__}: {exc}"
    # Last: what happened. A turn that cannot write this stays "running", which is "not known".
    state = read_state(mirror) or state
    state.update({"error": turn.error, "branches": turn.branches})
    if not turn.error:
        state["ok_at"] = now
        # One more good turn for every kept version that was there when this turn started; the ones it
        # set aside itself start at none. A record that is lost starts every count again.
        try:
            ids = _kept_ids(mirror, run=run)
            fresh_ids = {k[len(KEPT):].split("/", 1)[0] for k in turn.kept}
            state["kept_turns"] = {k: (0 if k in fresh_ids else seen.get(k, 0) + 1) for k in sorted(ids)}
        except (MirrorError, subprocess.TimeoutExpired, OSError):
            state["kept_turns"] = {}
    state.pop("running_at", None)
    try:
        atomic_write_json(mirror / STATE_FILE, state)
    except OSError:
        log.exception("could not write the mirror's state in %s", mirror)
        turn.error = turn.error or "the turn's end could not be recorded"
        return
    if not turn.error:
        # Only now, with the success on record, the snapshot goes. Cut here, the next turn finds it
        # equal to the branches and has nothing to keep from it.
        try:
            _transaction(mirror, [f"delete {INCOMING}{n} {sha}" for n, sha in incoming.items()], run=run)
        except (MirrorError, subprocess.TimeoutExpired, OSError):
            log.warning("the mirror's snapshot stays until the next turn in %s", mirror)
        _pack(mirror, now, run=run)


def _is_ancestor(mirror: Path, old: str, new: str, *, run: Run) -> bool:
    out = run(["git", "--git-dir", str(mirror), "merge-base", "--is-ancestor", old, new],
              capture_output=True, timeout=GIT_TIMEOUT_SECONDS, check=False)
    return out.returncode == 0


def keep_version(mirror: Path, name: str, sha: str, now: float, *, run: Run = subprocess.run) -> str:
    """Give a version a name of its own in the mirror — ``refs/kept/<id>/<name>`` — and return it.

    The name is new or the call fails: a kept version is never written
    over. (A version known only by its id — one whose branch was deleted
    before the mirror existed — could be kept through here once its objects
    are in the mirror; nothing does that yet.)
    """
    ref = f"{KEPT}{_kept_id(now, _kept_ids(mirror, run=run))}/{name}"
    _transaction(mirror, [f"create {ref} {sha}"], run=run)
    return ref


def _pack(mirror: Path, now: float, *, run: Run) -> None:
    """Pack the mirror after its first copy and then once a day. Never the working repository.

    ``git gc`` keeps everything a ref reaches, and every kept version has
    one; what no ref reaches goes by git's own two-week rule. A pack that
    fails is logged and tried again the next day: the copy itself is done.
    """
    state = read_state(mirror)
    last = state.get("gc_at")
    if isinstance(last, (int, float)) and 0 <= now - float(last) < GC_EVERY_SECONDS:
        return
    try:
        _git(["--git-dir", str(mirror), "gc", "--quiet"], run=run, timeout=GC_TIMEOUT_SECONDS)
    except MirrorError as exc:
        log.warning("the mirror %s was not packed: %s", mirror, exc)
    state["gc_at"] = now
    try:
        atomic_write_json(mirror / STATE_FILE, state)
    except OSError:
        log.exception("could not write the mirror's state in %s", mirror)


def read_state(mirror: Path) -> dict[str, Any]:
    try:
        got = json.loads((mirror / STATE_FILE).read_text(encoding="utf-8"))
        return got if isinstance(got, dict) else {}
    except (OSError, ValueError):
        return {}


# ---------------------------------------------------------------------------
# Which repositories, and where each one's mirror is
# ---------------------------------------------------------------------------

def choices(data_root: Path) -> dict[str, bool]:
    """Each project's own answer in ``settings.json["projects"][code]["git_backup"]`` (plus unmigrated legacy ``git_backup.json``)."""
    return hookshared.project_feature_choices(data_root, "git_backup")


def on_for(own: dict[str, bool], project: str, general: bool) -> bool:
    """Whether a project is copied: its own answer when it has one, the general setting otherwise.

    The general switch is "on for all" or "off for all"; a project's own
    answer is the exception to it, in either direction, and changing the
    general switch never touches it.
    """
    return own.get(project, general)


def set_project(data_root: Path, project: str, on: bool | None) -> dict[str, bool]:
    """Give one project its own answer in ``settings.json["projects"][project]["git_backup"]``, or with None reset to general."""
    return hookshared.set_project_feature_choice(data_root, project, "git_backup", on)


def migrate_legacy_choices(data_root: Path) -> bool:
    """Migrate legacy ``git_backup.json`` into ``settings.json["projects"][code]["git_backup"]`` once."""
    return hookshared.migrate_legacy_git_backup_settings(data_root)


def any_on(data_root: Path, general: bool, projects: list[str]) -> bool:
    """Whether there is anything to copy at all: the loop asks before it looks at a repository."""
    own = choices(data_root)
    return any(on_for(own, p, general) for p in projects)


@dataclass(frozen=True)
class Target:
    project: str
    folder: str
    source_git: Path | None      # None: the folder is missing or is not a git repository
    mirror: Path | None
    missing: bool = False        # the registered folder is not there
    refused: str = ""            # why no mirror may be made at that place; empty when it may


def mirror_name(source_git: Path) -> str:
    """The folder of a repository's mirror: a name to read and a short hash of the repository's place.

    Named after the repository, not after a project: a project connected
    to another repository gets another mirror (the earlier one stays, with
    what it keeps), and two projects on one repository share one mirror
    whichever of them is connected, on, or gone.
    """
    work = source_git.parent if source_git.name == ".git" else source_git
    readable = "".join(c if c.isalnum() or c in "-_." else "-" for c in work.name).strip("-.") or "repository"
    return f"{readable[:60]}-{hashlib.sha256(os.fsencode(source_git)).hexdigest()[:8]}.git"


def _place_with_source(data_root: Path, chosen: str = "") -> tuple[Path, str, str]:
    picked, source = _picked_source(chosen)
    try:
        return store_folder(data_root, picked, FOLDER), source, ""
    except ValueError as exc:
        return (Path(picked) if picked else data_root / FOLDER), source, f"the folder of the git backup cannot be used — {exc}"


def place(data_root: Path, chosen: str = "") -> tuple[Path, str]:
    """The folder of the copies and, when it cannot be used, why (then the folder is only a name to show).

    Whether the folder is fit is a matter of the folder alone
    (file_safety.store_folder): said once, of the folder, with or without a
    repository connected. That a mirror may not stand in the repository it
    copies is asked for each repository on top of this (``check_place``).
    """
    root, _source, error = _place_with_source(data_root, chosen)
    return root, error


def _targets_for_place(
    data_root: Path,
    folders: list[tuple[str, str]],
    root: Path,
    unusable: str,
    *,
    run: Run = subprocess.run,
) -> list[Target]:
    out: list[Target] = []
    for project, folder in folders:
        path = Path(folder)
        if not path.is_dir():
            out.append(Target(project, folder, None, None, missing=True))
            continue
        git_dir = common_dir(path, run=run)
        if git_dir is None:
            out.append(Target(project, folder, None, None))
            continue
        mirror = root / mirror_name(git_dir)
        refused = unusable
        if not refused:
            try:
                check_place(mirror, git_dir, data_root, run=run)
            except MirrorError as exc:
                refused = str(exc)
        out.append(Target(project, folder, git_dir, mirror, refused=refused))
    return out


def targets(data_root: Path, folders: list[tuple[str, str]], *, chosen: str = "",
            run: Run = subprocess.run) -> list[Target]:
    """Each connected folder with its repository and that repository's mirror.

    Folders that are work folders of one repository share its mirror.
    """
    root, unusable = place(data_root, chosen)
    return _targets_for_place(data_root, folders, root, unusable, run=run)


@ultralog.measured("loop", "mirror")
def sync_all(data_root: Path, folders: list[tuple[str, str]], *, general: bool, chosen: str = "",
             now: float | None = None, run: Run = subprocess.run) -> list[Turn]:
    """One turn on the repository of every project that is on (``on_for``); ``general`` is the setting.

    A repository that fails does not stop the next. A repository two
    projects share is copied when either of them is on.
    """
    own = choices(data_root)
    found = targets(data_root, folders, chosen=chosen, run=run)
    wanted = {t.mirror for t in found if t.mirror is not None and on_for(own, t.project, general)}
    done: set[Path] = set()
    turns: list[Turn] = []
    for target in found:
        if target.source_git is None or target.mirror is None or target.mirror in done or target.mirror not in wanted:
            continue
        done.add(target.mirror)
        if target.refused:          # no place for it: nothing is made, and the turn says why
            turns.append(Turn(source=str(target.source_git), mirror=str(target.mirror), error=target.refused))
            continue
        try:
            turns.append(sync(target.source_git, target.mirror, now=now, data_root=data_root, run=run))
        except Exception as exc:  # noqa: BLE001 — one repository's surprise is not the others'
            log.exception("the mirror of %s failed", target.source_git)
            turns.append(Turn(source=str(target.source_git), mirror=str(target.mirror), error=f"{type(exc).__name__}: {exc}"))
    return turns


# ---------------------------------------------------------------------------
# Reading a mirror
# ---------------------------------------------------------------------------

def restore_argv(source_git: Path, mirror: Path, kept_ref: str, sha: str) -> list[list[str]]:
    """The two git commands that bring a kept version back, as argument lists — exact on every system.

    The first takes the version's objects from the mirror and moves no
    branch (git's ``FETCH_HEAD`` only). The second makes the branch
    ``restored/<name>-<when it was kept>`` at that very version, and git
    refuses it when a branch of that name is already there: a living
    branch — of the old name or of this one — is never moved, whatever it
    points at.
    """
    kept_id, name = kept_ref[len(KEPT):].split("/", 1)
    parts = kept_id.split(".")
    when = parts[0] + (f"-{parts[2]}" if len(parts) > 2 else "")
    work = source_git.parent if source_git.name == ".git" else source_git
    return [["git", "-C", str(work), "fetch", "--no-tags", str(mirror), kept_ref],
            ["git", "-C", str(work), "branch", "--no-track", f"restored/{name}-{when}", sha]]


# PowerShell ends a single-quoted text at any of these: the plain apostrophe and the four typographic
# single quotes (U+2018, U+2019, U+201A, U+201B). Inside such a text each is written twice.
_POWERSHELL_QUOTES = str.maketrans({q: q * 2 for q in "'\u2018\u2019\u201a\u201b"})


def _powershell(argv: list[str]) -> str:
    """One command for PowerShell, every argument in single quotes: nothing in them is expanded there
    (``$name``, ``%NAME%``); every kind of single quote inside is doubled."""
    return " ".join("'" + a.translate(_POWERSHELL_QUOTES) + "'" if a != "git" else a for a in argv)


def restore_command(argv: list[list[str]], *, windows: bool | None = None) -> tuple[str, str]:
    """The same two commands as lines to paste, and the shell they are written for.

    On POSIX: ``sh`` and its kin, quoted so that a ``$``, a space or a
    quote reaches git as written. On Windows: PowerShell, in single quotes
    — no one line is right for both PowerShell and cmd.exe (cmd expands
    ``%NAME%`` inside any quotes), so cmd is not served; the argument lists
    are the exact form.
    """
    windows = os.name == "nt" if windows is None else windows
    if windows:
        return "\n".join(_powershell(line) for line in argv), "powershell"
    return "\n".join(shlex.join(line) for line in argv), "sh"


def kept(source_git: Path, mirror: Path, *, now: float | None = None, run: Run = subprocess.run) -> list[dict[str, Any]]:
    """The versions kept aside: the branch, when, how to bring it back, and where the version still lives."""
    now = time.time() if now is None else now
    try:
        aside = _refs(mirror, KEPT, run=run)
        heads = _refs(mirror, HEADS, run=run)
    except MirrorError:
        return []
    by_sha: dict[str, list[str]] = {}
    for name, sha in heads.items():
        by_sha.setdefault(sha, []).append(name)
    rows = []
    for name, sha in sorted(aside.items()):
        kept_id, _, branch = name.partition("/")
        at = _kept_time(kept_id)
        argv = restore_argv(source_git, mirror, f"{KEPT}{name}", sha)
        line, shell = restore_command(argv)
        rows.append({
            "ref": f"{KEPT}{name}", "branch": branch, "sha": sha, "kept_at": kept_id.split(".", 1)[0],
            "days_left": None if at is None else max(0, KEPT_DAYS - int((now - at) // 86400)),
            # A rename (to del/…) leaves the same version reachable under the new name.
            "alive_as": sorted(by_sha.get(sha, [])),
            "restore_argv": argv, "restore": line, "restore_shell": shell,
        })
    return rows


def size_bytes(mirror: Path) -> int:
    total = 0
    for base, _dirs, files in os.walk(mirror):
        for name in files:
            try:
                total += os.lstat(os.path.join(base, name)).st_size
            except OSError:
                pass
    return total


def fresh(mirror: Path, sha: str, source_git: Path, *, now: float | None = None,
          run: Run = subprocess.run) -> tuple[bool, str]:
    """Whether ``sha`` of the repository ``source_git`` is in its mirror under a ref, and the mirror is known to be current.

    For a deletion that must be sure first: every doubt — no mirror, a
    mirror of another repository, a turn that did not finish, no record of
    a good turn, a turn older than ``STALE_SECONDS``, a clock that went
    back, a last turn that failed, a version no ref reaches — answers no,
    with the reason.
    """
    now = time.time() if now is None else now
    try:
        if is_link(mirror):
            return False, f"the mirror {mirror} is a symbolic link; a real folder is needed"
        if not (mirror / "HEAD").is_file():
            return False, NO_MIRROR
    except (OSError, ValueError, RuntimeError) as exc:
        return False, f"the mirror could not be read: {type(exc).__name__}"
    try:
        check_place(mirror, source_git, None, run=run)
    except MirrorError as exc:
        return False, str(exc)
    try:
        # The turn's own lock, from the reading of the state to the look at the refs: the answer is of
        # the mirror before a turn or after a finished one, never of its middle. Taken, it is a no.
        with acquire_flock(lock_path(mirror), timeout_s=0):
            return fresh_locked(mirror, sha, source_git, now=now, run=run)
    except FileSafetyError:
        return False, RUNNING
    except OSError as exc:
        return False, f"the mirror could not be read: {type(exc).__name__}"


RUNNING = "a turn of the mirror is running"
NO_MIRROR = "there is no mirror"
NO_GOOD_TURN = "the mirror has no record of a good turn"


def _standing(state: dict[str, Any], source_git: Path, now: float) -> str:
    """Why this state does not show a mirror known to be current; empty when it does.

    The one place that decides it: ``fresh``, the check-up and
    ``GET /api/mirror`` all ask here, so they cannot say different things.
    """
    if state.get("source") != str(source_git):
        return "the mirror is not this repository's"
    if "running_at" in state:
        return "a turn of the mirror did not finish"
    ok_at = state.get("ok_at")
    if not isinstance(ok_at, (int, float)):
        return NO_GOOD_TURN
    age = now - float(ok_at)
    latest = state.get("clock_max")
    if age < 0 or (isinstance(latest, (int, float)) and now < float(latest)):
        return "the mirror's last turn is in the future: the clock moved"
    if age > STALE_SECONDS:
        return f"the mirror's last good turn was {int(age // 60)} min ago"
    if state.get("error"):
        return f"the mirror's last turn failed: {state['error']}"
    return ""


def reading(mirror: Path, source_git: Path, *, now: float | None = None) -> tuple[dict[str, Any], bool, str]:
    """One reading of a mirror's state, with what it says: the record, whether the mirror is known
    to be current for ``source_git``, and if not, why — as ``fresh`` would say it.

    The record is read once, under the mirror's lock, without waiting (as
    ``fresh`` reads it); whoever shows a mirror takes every figure from
    this one record, so a turn that ends meanwhile cannot leave an answer
    sewn from two. While a turn holds the lock the answer is no,
    ``RUNNING``, with the record as it stands.
    """
    now = time.time() if now is None else now
    try:
        if is_link(mirror):
            return {}, False, f"the mirror {mirror} is a symbolic link; a real folder is needed"
        if not (mirror / "HEAD").is_file():
            return {}, False, NO_MIRROR
    except (OSError, ValueError, RuntimeError) as exc:
        return {}, False, f"the mirror could not be read: {type(exc).__name__}"
    try:
        with acquire_flock(lock_path(mirror), timeout_s=0):
            state = read_state(mirror)
    except FileSafetyError:
        return read_state(mirror), False, RUNNING
    except OSError as exc:
        return {}, False, f"the mirror could not be read: {type(exc).__name__}"
    why = _standing(state, source_git, now)
    return state, not why, why


def standing(mirror: Path, source_git: Path, *, now: float | None = None) -> tuple[bool, str]:
    """Whether the mirror is known to be current for ``source_git``, and if not, why (``reading`` without the record)."""
    _, current, why = reading(mirror, source_git, now=now)
    return current, why


def lock_path(mirror: Path) -> Path:
    """The lock file of a mirror, beside it: a turn holds it whole, and so does whoever must not meet a turn half way."""
    return mirror.with_name(mirror.name + ".lock")


def fresh_locked(mirror: Path, sha: str, source_git: Path, *, now: float | None = None,
                 run: Run = subprocess.run) -> tuple[bool, str]:
    """``fresh`` for a caller that already holds the mirror's lock (``lock_path``) and goes on holding it.

    For a deletion that must stay sure until it is done: take the lock
    without waiting, ask here, delete, release — no turn of the mirror can
    come between the answer and the deletion. The same checks as ``fresh``
    (which is this, under the lock it takes itself); called without the
    lock it promises nothing.
    """
    now = time.time() if now is None else now
    try:
        check_place(mirror, source_git, None, run=run)      # a mirror inside the repository it copies proves nothing
    except MirrorError as exc:
        return False, str(exc)
    try:
        if not (mirror / "HEAD").is_file():
            return False, NO_MIRROR
    except (OSError, ValueError, RuntimeError) as exc:
        return False, f"the mirror could not be read: {type(exc).__name__}"
    return _fresh(mirror, sha, source_git, now, run)


def _fresh(mirror: Path, sha: str, source_git: Path, now: float, run: Run) -> tuple[bool, str]:
    why = _standing(read_state(mirror), source_git, now)
    if why:
        return False, why
    try:
        # Asked first: a version the mirror does not hold at all is an error to the question below.
        there = run(["git", "--git-dir", str(mirror), "cat-file", "-e", f"{sha}^{{commit}}"],
                    capture_output=True, timeout=GIT_TIMEOUT_SECONDS, check=False)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, f"the mirror could not be read: {type(exc).__name__}"
    if there.returncode != 0:
        return False, "the version is not in the mirror"
    try:
        reached = _git(["--git-dir", str(mirror), "for-each-ref", "--contains", sha, "--count=1",
                        "--format=%(refname)", HEADS, KEPT], run=run).strip()
    except MirrorError as exc:
        return False, f"the mirror could not be read: {exc}"
    if not reached:
        return False, "the version is not in the mirror"
    return True, reached


def overview(data_root: Path, folders: list[tuple[str, str]], *, general: bool, chosen: str = "",
             now: float | None = None, run: Run = subprocess.run) -> dict[str, Any]:
    """Every mirror with the projects it serves, as the check-up, ``GET /api/mirror`` and Settings show it.

    One row for each repository: its mirror's place, age and size, and
    ``members`` — every project connected to that repository with its own
    answer and what follows from it. The one mirror is copied when any of
    them is on (``copied``).
    """
    now = time.time() if now is None else now
    rows: dict[Path, dict[str, Any]] = {}
    missing: list[dict[str, Any]] = []
    own = choices(data_root)
    # One read of SP_MIRROR_ROOT / chosen for both connected mirrors and former mirrors.
    root, source, unusable = _place_with_source(data_root, chosen)
    for target in _targets_for_place(data_root, folders, root, unusable, run=run):
        # The project's own answer (true, false) or None when it follows the setting; and what that makes.
        member = {"project": target.project, "own": own.get(target.project), "on": on_for(own, target.project, general)}
        if target.missing:
            missing.append({**member, "folder": target.folder})
        if target.source_git is None or target.mirror is None:
            continue
        row = rows.get(target.mirror)
        if row is None:
            # One reading: every figure of the row is of the same record as `current` and `why`.
            if target.refused:      # no place for this mirror: nothing is read there, and the row says why
                state, current, why, there = {}, False, target.refused, False
            else:
                state, current, why = reading(target.mirror, target.source_git, now=now)
                there = (target.mirror / "HEAD").is_file()
            ok_at = state.get("ok_at")
            row = rows[target.mirror] = {
                "members": [], "copied": False,
                "source": str(target.source_git), "mirror": str(target.mirror), "exists": there,
                "ok_at": ok_at if isinstance(ok_at, (int, float)) else None,
                "behind_seconds": None if not isinstance(ok_at, (int, float)) else max(0, int(now - float(ok_at))),
                "error": str(state.get("error") or ""),
                # What `fresh` goes by, asked of the same function: known to be current, or why not.
                "current": current, "why": why, "refused": target.refused,
                "branches": int(state.get("branches") or 0),
                "bytes": size_bytes(target.mirror) if there and target.mirror.is_dir() else 0,
                "kept": kept(target.source_git, target.mirror, now=now, run=run) if there else [],
            }
        if all(m["project"] != target.project for m in row["members"]):
            row["members"].append(member)
            row["copied"] = row["copied"] or member["on"]
    seen = set(rows)
    # Mirrors no connected folder points at any more: a project was connected to another repository, or
    # disconnected. They are not written to and not removed; what they keep runs out its days.
    former: list[dict[str, Any]] = []
    try:
        on_disk = [] if unusable else sorted(
            p for p in root.iterdir() if not is_link(p) and p.is_dir() and p.name.endswith(".git")
        )
    except (OSError, ValueError, RuntimeError):
        on_disk = []
    for path in on_disk:
        if path in seen or not (path / "HEAD").is_file():
            continue
        state = read_state(path)
        src = state.get("source")
        ok_at = state.get("ok_at")
        # A record without its repository names no place: nothing is read for it (never the server's own folder).
        if not isinstance(src, str) or not src:
            former.append({"source": "", "mirror": str(path), "bytes": size_bytes(path),
                           "ok_at": ok_at if isinstance(ok_at, (int, float)) else None, "kept": []})
            continue
        former.append({
            "source": src, "mirror": str(path), "bytes": size_bytes(path),
            "ok_at": ok_at if isinstance(ok_at, (int, float)) else None,
            "kept": kept(Path(src), path, now=now, run=run),
        })
    try:
        default_root = str(data_root.resolve() / FOLDER)
    except (OSError, ValueError, RuntimeError):
        default_root = str(data_root / FOLDER)
    return {"root": str(root), "root_source": source, "root_error": unusable,
            "default_root": default_root,
            "kept_days": KEPT_DAYS, "stale_seconds": STALE_SECONDS,
            "general": general, "total_bytes": sum(r["bytes"] for r in rows.values()) + sum(f["bytes"] for f in former),
            "mirrors": list(rows.values()), "former": former, "missing_folders": missing}
