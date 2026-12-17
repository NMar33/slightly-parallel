"""Git backup: a mirror of every branch of a project's git repository, outside it.

Agents work in many folders of one repository at once; a branch deleted,
renamed or rebuilt by mistake is gone from it. The setting
``mirror.enabled`` (Settings › Backups › Git backup, off by default) is the
answer for every project; a project may have an answer of its own, on or
off, in ``git_backup.json`` at the data root, and then that one counts
(``on_for``). For a project that is on, the server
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

What is stored: ``git_backup.json`` at the data root (each project's own
answer, true or false); in the copies' folder a bare repository for each
repository, a lock file ``<mirror>.lock`` beside it, and inside it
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
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .file_safety import (GIT_BACKUP_FOLDER, FileSafetyError, acquire_flock, atomic_write_json, edit_json, is_link,
                          safe_read_json, store_folder)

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
#: The projects' own answers, at the data root: {"projects": {"<code>": true | false}}. Only
#: answers the operator gave are written; a project not named follows the general setting.
CHOICES_FILE = "git_backup.json"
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


def root_source(chosen: str = "") -> str:
    """Where the copies' folder comes from: ``SP_MIRROR_ROOT`` (the variable, which goes first, as with the
    data's backups), ``setting`` (the operator chose a path), or ``data folder``."""
    if os.environ.get("SP_MIRROR_ROOT", "").strip():
        return "SP_MIRROR_ROOT"
    return "setting" if chosen.strip() else "data folder"


def mirror_root_for(data_root: Path, chosen: str = "") -> Path:
    """The folder of the copies: inside the data folder, in its own subfolder, unless another place was chosen.

    What Slightly Parallel stores is inside the folder the operator chose
    for its data, by default. Another place by their word: the variable
    ``SP_MIRROR_ROOT`` (it goes first, and the page says so), or the
    setting ``mirror.folder`` (``chosen``; a full path).
    """
    picked = os.environ.get("SP_MIRROR_ROOT", "").strip() or chosen.strip()
    try:
        # One answer for the folder of a store (file_safety.store_folder): whatever keeps it from being a
        # place is a refusal with its reason, never an exception that stops a loop or a page.
        return store_folder(data_root, picked, FOLDER)
    except ValueError as exc:
        raise MirrorError(f"the folder of the git backup cannot be used — {exc}") from exc


def _inside(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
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
        out = _git(["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=folder, run=run).strip()
    except MirrorError:
        return None
    return Path(out).resolve() if out else None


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

    The folder beside ``.git`` is one of them; so is each one added with
    ``git worktree add``, wherever it stands. A repository that cannot be
    asked is an error: a place is not allowed on a guess.
    """
    out = _git(["--git-dir", str(source_git), "worktree", "list", "--porcelain"], run=run)
    found = [source_git]
    if source_git.name == ".git":
        found.append(source_git.parent)
    for line in out.splitlines():
        if line.startswith("worktree "):
            found.append(Path(line[len("worktree "):]))
    return found


def check_place(mirror: Path, source_git: Path, data_root: Path | None, *, run: Run = subprocess.run) -> None:
    """Where a mirror may stand. One rule, asked before every turn and by everyone who shows or trusts a mirror.

    * Never in the repository it copies: not in any of its work folders
      (``work_folders`` — the linked ones too), not in its git folder, and
      the repository not in it.
    * In the data folder only in the copies' own subfolder, ``FOLDER``, and
      only when that is a real folder there: the data's backups and the
      file watcher leave out that name at the top of the data folder, so a
      link of that name to another place (the records, a repository) is
      refused — the place is the physical tree ``<data folder>/FOLDER``,
      not whatever a link calls so.
    * Anywhere else — a folder the user chose outside the data folder — is
      allowed, as long as it does not come to lie in the data folder by
      another road.
    """
    try:
        folders = work_folders(source_git, run=run)
    except (MirrorError, subprocess.TimeoutExpired, OSError) as exc:
        raise MirrorError(f"the repository's work folders could not be listed, so no place is known to be outside them: {exc}") from exc
    if any(_inside(mirror, folder) for folder in folders) or _inside(source_git, mirror):
        raise MirrorError(f"the mirror {mirror} would be inside the repository it copies; "
                          "choose another folder (Settings, Git backup folder)")
    if data_root is None:
        return
    own = data_root.resolve() / FOLDER              # the name itself, not what it may link to
    if is_link(own) or (os.path.lexists(own) and not own.is_dir()):
        if _inside(mirror, own) or _inside(mirror, data_root) or mirror.parent == data_root / FOLDER:
            raise MirrorError(f"{own} is a link or not a folder; the copies need a real folder of that name in the data folder")
    if _inside(mirror, data_root):
        try:
            mirror.resolve().relative_to(own)
        except ValueError:
            raise MirrorError(f"the mirror {mirror} would be among the records of the data folder; "
                              f"inside it only its subfolder {FOLDER} is for copies") from None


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
    """Each project's own answer, where the operator gave one; a project not named follows the general setting."""
    try:
        got = safe_read_json(data_root / CHOICES_FILE)
    except (OSError, ValueError):
        return {}
    projects = got.get("projects") if isinstance(got, dict) else None
    return {str(k): v for k, v in projects.items() if isinstance(v, bool)} if isinstance(projects, dict) else {}


def on_for(own: dict[str, bool], project: str, general: bool) -> bool:
    """Whether a project is copied: its own answer when it has one, the general setting otherwise.

    The general switch is "on for all" or "off for all"; a project's own
    answer is the exception to it, in either direction, and changing the
    general switch never touches it.
    """
    return own.get(project, general)


def set_project(data_root: Path, project: str, on: bool | None) -> dict[str, bool]:
    """Give one project its own answer, or with None take it back to the general setting. The others stay."""
    def change(doc: dict) -> dict:
        projects = doc.get("projects")
        kept_ = {k: v for k, v in (projects if isinstance(projects, dict) else {}).items() if k != project}
        if on is not None:
            kept_[project] = bool(on)
        doc["projects"] = kept_
        return doc
    edit_json(data_root / CHOICES_FILE, change)
    return choices(data_root)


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
    return f"{readable[:60]}-{hashlib.sha256(str(source_git).encode()).hexdigest()[:8]}.git"


def place(data_root: Path, chosen: str = "") -> tuple[Path, str]:
    """The folder of the copies and, when it cannot be used, why (then the folder is only a name to show).

    Whether the folder is fit is a matter of the folder alone
    (file_safety.store_folder): said once, of the folder, with or without a
    repository connected. That a mirror may not stand in the repository it
    copies is asked for each repository on top of this (``check_place``).
    """
    try:
        return mirror_root_for(data_root, chosen), ""
    except MirrorError as exc:
        named = os.environ.get("SP_MIRROR_ROOT", "").strip() or chosen.strip()
        return (Path(named) if named else data_root / FOLDER), str(exc)


def targets(data_root: Path, folders: list[tuple[str, str]], *, chosen: str = "",
            run: Run = subprocess.run) -> list[Target]:
    """Each connected folder with its repository and that repository's mirror.

    Folders that are work folders of one repository share its mirror.
    """
    root, unusable = place(data_root, chosen)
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
    if not (mirror / "HEAD").is_file():
        return False, NO_MIRROR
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
    if not (mirror / "HEAD").is_file():
        return {}, False, NO_MIRROR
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
    if not (mirror / "HEAD").is_file():
        return False, NO_MIRROR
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
    for target in targets(data_root, folders, chosen=chosen, run=run):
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
    root, unusable = place(data_root, chosen)
    former: list[dict[str, Any]] = []
    try:
        on_disk = [] if unusable else sorted(p for p in root.iterdir() if p.is_dir() and p.name.endswith(".git"))
    except OSError:
        on_disk = []
    for path in on_disk:
        if path in seen or not (path / "HEAD").is_file():
            continue
        state = read_state(path)
        source = state.get("source")
        ok_at = state.get("ok_at")
        # A record without its repository names no place: nothing is read for it (never the server's own folder).
        if not isinstance(source, str) or not source:
            former.append({"source": "", "mirror": str(path), "bytes": size_bytes(path),
                           "ok_at": ok_at if isinstance(ok_at, (int, float)) else None, "kept": []})
            continue
        former.append({
            "source": source, "mirror": str(path), "bytes": size_bytes(path),
            "ok_at": ok_at if isinstance(ok_at, (int, float)) else None,
            "kept": kept(Path(source), path, now=now, run=run),
        })
    return {"root": str(root), "root_source": root_source(chosen), "root_error": unusable,
            "default_root": str((data_root / FOLDER).resolve()),
            "kept_days": KEPT_DAYS, "stale_seconds": STALE_SECONDS,
            "general": general, "total_bytes": sum(r["bytes"] for r in rows.values()) + sum(f["bytes"] for f in former),
            "mirrors": list(rows.values()), "former": former, "missing_folders": missing}
