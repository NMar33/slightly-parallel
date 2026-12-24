"""Backups — a rotating copy of the data root, kept outside the data root.

Slightly Parallel's database is a folder of text files. That is what makes it
readable, greppable and diffable by anything; it is also what makes it
deletable by one wrong command. This module takes the whole folder, tars
it, and keeps a dated ladder of the results.

Three properties, in order of how much they matter:

1. **The archive does not need Slightly Parallel.** It is a plain ``.tar.gz`` whose
   single top-level directory is ``sp-data``. Recovery
   is ``tar -xzf`` — no server, no Python, no schema, no version match. A
   backup only this program can read is a second thing that can fail at
   exactly the worst moment.
2. **The archives live outside the data root.** Inside it they would be
   swept into the next archive, rebuilt through the file watcher on every
   write, and deleted by the very accident they exist for.
3. **Rotation is bounded and by age.** Six rungs — a day, three days, a
   week, two weeks, a month, three months — cut the past into intervals, and
   one archive is kept in each, plus the newest. So there are never more than
   seven automatic archives on disk, and there is always a restore point at
   roughly each of those ages. The one kept in an interval is the *oldest*
   there, so it is the one about to cross into the next rung: every rung is
   fed by the one below it instead of starving behind the boundary.

Machine-local folders are left out (``EXCLUDE_DIRS``): ``.catalogue``, the
server's catalogue on disk (rebuilt from the files); ``tour_shots``, the tour's
page photographs — two thirds of the archive, and two minutes to regenerate —
and ``monitor``, ``terminal`` and ``diagnostics``, the machine's samples, terminal
registry and local snapshots. Everything else goes in.

Manual archives are the operator's own bookmarks: kept by count rather than
by date. A pin overrules the ladder outright — on any archive, of either
kind — and is the one thing rotation will not touch.

Everything here is import-safe and framework-free — the router calls it, and
so does ``scripts/backup.py``, which is what you reach for when the server
is the thing that is broken.
"""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
import errno
import hashlib
import json
import logging
import math
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import threading
import time
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any, Iterator, Literal

from . import chatstore, limits, messagedb
from .agentops.runtime import runtime_file
from .file_safety import (
    APPEND_RECEIPT_GLOB,
    DATA_BACKUP_FOLDER,
    GIT_BACKUP_FOLDER,
    acquire_flock,
    append_receipt_path,
    append_receipt_target_name,
    atomic_write,
    atomic_write_json,
    confirmed_append_size,
    is_link,
    lock_path,
    path_touches,
    replace_file,
    store_folder,
    read_with_windows_retry,
)
from .terminal_diagnostic_name import is_snapshot_filename

log = logging.getLogger("sp.backup")

ARCHIVE_SUFFIX = ".tar.gz"
ARCHIVE_ROOT = "sp-data"
SIDECAR_SUFFIX = ".json"
PART_SUFFIX = ".part"

# Lock files are ``fcntl.flock`` handles: zero bytes, meaningless the moment
# they leave this machine.
# ``operator.token`` is this machine's cookie secret for the operator's pages
# (server.OperatorCookie): a restore elsewhere makes its own.
EXCLUDE_GLOBS: tuple[str, ...] = ("*.lock", "operator.token")
_CHAT_MOVE_CONTROL_GLOBS = (".sp-chat-move.json", "..sp-chat-move.json.*.tmp")
_APPEND_CONTROL_GLOBS = (".*.append.tmp", "..*.append.tmp.*.tmp", "*.csv.tmp", ".*.csv.*.tmp")

# Folders left out wholesale. ``tour_shots`` is the tour's page photographs:
# two thirds of the archive by size, PNGs that gzip barely touches, and
# regenerable in about two minutes by re-running the capture. ``monitor`` is
# the system monitor's samples of this machine and ``terminal`` the registry
# of its open terminals. `diagnostics` holds local terminal snapshots,
# which can contain private terminal output. `.catalogue` is the server's
# catalogue on disk (disk_catalogue.py): rebuilt from the files, and its
# unchanged tables are hard links an archive must not hold (the operator, 7
# Dec: «не включать в бэкапы»). `program-keys` holds the keys of the
# connected programs when the data folder is the default one
# (programs.keys_dir): secrets of this machine, like operator.token.
# `git-backup` holds the copies of the projects' git repositories
# (gitmirror.FOLDER): hundreds of megabytes, remade from the repositories by
# the next turn, and of no use on another machine. Nothing else
# belongs here — a backup that quietly leaves things out is the class of bug
# this feature exists against, so both lists are reported by the API and
# shown on the page rather than living only in this file.
DIAGNOSTICS_DIR = "diagnostics"
EXCLUDE_DIRS: tuple[str, ...] = ("tour_shots", "monitor", "terminal", DIAGNOSTICS_DIR, ".catalogue", "program-keys", GIT_BACKUP_FOLDER, DATA_BACKUP_FOLDER, messagedb.REGISTRY_WORK_DIR)
EXCLUDE_SUBPATHS: tuple[str, ...] = ("projects/*/memory/memory_replay/",)
_RESTORE_WORK_PREFIX = ".sp-restore-"
_ACTIVE_RESTORE = ".active-restore"

KINDS = ("auto", "manual")

# One backup operation at a time in this process: the schedule, Back up now,
# a restore and a prune all read or rewrite the same folders. Re-
# entrant, because a restore takes its safety archive inside its own hold.
# Callers wait; the scheduled run does not wait — it skips a turn (BUSY).
BUSY = threading.RLock()

# A trial restore lasts minutes and only reads a finished archive, so it runs
# without BUSY, which task writes need too. Named here are the archives under
# trial and the folder one unpacks into: a prune leaves them, a delete waits.
# Replaced as a whole, only while BUSY is held, so it can be read without it.
_ON_TRIAL: tuple[tuple[Path, str], ...] = ()
_TRIAL_ENDED = threading.Condition(BUSY)
_TRIAL_TURN = threading.Lock()      # one trial at a time

# Folders a restore leaves beside the archives. ``sp-restore-`` and
# ``sp-trial-`` are unpacking space, removed once stale; ``sp-replaced-``
# holds the data a failed restore could not put back, and ``sp-arrived-``
# what was written into the data root while a failed restore ran: those two
# are the operator's data and are listed, never deleted.
SCRATCH_PREFIXES = ("sp-restore-", "sp-trial-")
KEPT_PREFIXES = ("sp-replaced-", "sp-arrived-")
STALE_SECONDS = 3600

_NAME_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(\d{2})(\d{2})__(auto|manual)$")


# ---------------------------------------------------------------------------
# The ladder
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Rung:
    """One restore point: "the oldest backup younger than this age"."""

    name: str
    age: timedelta


# The ages the operator asked for, and the only ones this feature promises.
# Consecutive rungs cut the past into intervals — [0, a day), [a day, 3 days),
# … — and rotation keeps exactly one archive in each.
RUNGS: tuple[Rung, ...] = (
    Rung("a day", timedelta(days=1)),
    Rung("3 days", timedelta(days=3)),
    Rung("a week", timedelta(days=7)),
    Rung("2 weeks", timedelta(days=14)),
    Rung("a month", timedelta(days=30)),
    Rung("3 months", timedelta(days=90)),
)

DEFAULT_KEEP: dict[str, int] = {"horizon_days": 90, "manual": 10}


def _read_backup_section(data_root: Path) -> dict[str, Any]:
    """Strictly read the ``backup`` object from ``settings.json`` via ``app_settings.strict_section``.

    Distinguishes a genuinely absent ``settings.json`` or absent ``backup`` key
    (returns ``{}``) from any read error, symlink, broken JSON, or explicit
    non-object value such as ``{"backup": null}`` (raises ``BackupError``).
    """
    from . import app_settings

    known, _present, section, reason = app_settings.strict_section(
        data_root,
        "backup",
        retry_absent=False,
        lock_held=True,
        forbid_symlink=True,
    )
    if not known:
        raise BackupError(f"{app_settings.SETTINGS_FILENAME}: {reason}")
    return section


def strict_keep_budget(data_root: Path) -> dict[str, int]:
    """Strictly read ``backup.horizon_days`` and ``backup.keep_manual`` without default fallback on error/null."""
    from . import app_settings

    section = _read_backup_section(data_root)
    raw_horizon = section.get("horizon_days", DEFAULT_KEEP["horizon_days"])
    raw_manual = section.get("keep_manual", DEFAULT_KEEP["manual"])
    try:
        horizon = int(app_settings.coerce("backup.horizon_days", raw_horizon))
        manual = int(app_settings.coerce("backup.keep_manual", raw_manual))
    except ValueError as exc:
        raise BackupError(f"{app_settings.SETTINGS_FILENAME} is invalid: {exc}") from exc
    return {"horizon_days": horizon, "manual": manual}


def strict_auto_settings(data_root: Path) -> tuple[bool, int]:
    """Strictly read ``backup.enabled`` and ``backup.every_hours`` without default fallback on error/null."""
    from . import app_settings

    section = _read_backup_section(data_root)
    raw_enabled = section.get("enabled", True)
    raw_every = section.get("every_hours", 6)
    try:
        enabled = bool(app_settings.coerce("backup.enabled", raw_enabled))
        every = int(app_settings.coerce("backup.every_hours", raw_every))
    except ValueError as exc:
        raise BackupError(f"{app_settings.SETTINGS_FILENAME} is invalid: {exc}") from exc
    return enabled, every


def keep_budget(data_root: Path) -> dict[str, int]:
    """The operator's rotation budget from Settings (non-raising display helper).

    Destructive pruners call ``strict_keep_budget`` under the settings lock so
    unreadable, malformed, or explicit-``null`` retention values refuse pruning
    instead of falling back to shorter defaults.
    """
    try:
        return strict_keep_budget(data_root)
    except BackupError:
        return dict(DEFAULT_KEEP)


# ---------------------------------------------------------------------------
# What one archive is
# ---------------------------------------------------------------------------


SidecarState = Literal["ok", "missing", "unreadable"]


@dataclass
class Archive:
    """One ``.tar.gz`` and the sidecar that describes it.

    The sidecar is a convenience, not a dependency: a listing still works
    from the filename and ``stat`` alone, so losing it costs the checksum,
    never the archive.
    """

    name: str                       # 2609-07-1518__manual
    at: datetime
    kind: str                       # auto | manual
    bytes: int = 0
    label: str = ""
    files: int = 0
    sha256: str = ""
    source_bytes: int = 0
    source_files: int = 0
    source_mtime: float = 0.0
    skipped_links: int = 0          # symbolic links in the data root, left out
    pinned: bool | None = False     # None when the sidecar does not establish a pin state
    path: Path | None = None
    # Filled in by ``plan_prune``: why this one is being kept.
    reasons: list[str] = field(default_factory=list)
    sidecar_state: SidecarState = "ok"

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "at": self.at.isoformat(timespec="seconds"),
            "kind": self.kind,
            "bytes": self.bytes,
            "label": self.label,
            "files": self.files,
            "sha256": self.sha256,
            "source_bytes": self.source_bytes,
            "source_files": self.source_files,
            "source_mtime": self.source_mtime,
            "skipped_links": self.skipped_links,
            "pinned": self.pinned is True,
            "reasons": list(self.reasons),
            "sidecar_state": self.sidecar_state,
        }


def archive_name(at: datetime, kind: str) -> str:
    """``2609-07-151833__manual`` — Slightly Parallel's YYMM-DD stamp, plus the clock.

    Down to the second: a restore takes a safety archive and then reads the
    one it is restoring, both inside the same call. At minute resolution
    those two collide, and the second one silently becomes the first.
    """
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}")
    return f"{at.year % 100:02d}{at.month:02d}-{at.day:02d}-{at:%H%M%S}__{kind}"


def parse_name(name: str) -> tuple[datetime, str] | None:
    """``2609-07-151833__auto`` → (datetime, kind). None when it is not ours."""
    m = _NAME_RE.match(name)
    if not m:
        return None
    ym, day, hh, mm, ss, kind = m.groups()
    try:
        at = datetime(
            2000 + int(ym[:2]), int(ym[2:]), int(day), int(hh), int(mm), int(ss)
        )
    except ValueError:
        return None
    return at, kind


# ---------------------------------------------------------------------------
# Where they live
# ---------------------------------------------------------------------------

FOLDER = DATA_BACKUP_FOLDER  # default subfolder inside data_root for new installs


def default_subfolder(data_root: Path) -> Path:
    """Default backup folder inside the data root for new installations.

    Resolves ``data_root`` (e.g. macOS ``/var -> /private/var``) without
    following a link at ``backups`` itself, so a symlink loop there never
    raises ``RuntimeError`` before safety checks run.
    """
    return data_root.resolve() / FOLDER


def sibling_folder(data_root: Path) -> Path:
    """Legacy backup folder beside the data root (never follows a link at ``<name>-backups``)."""
    root = data_root.resolve()
    return root.parent / f"{root.name}-backups"


def _configured_folder(data_root: Path) -> str:
    """Strictly read ``backup.folder`` from ``settings.json`` in one read with no fallback.

    Distinguishes a genuinely absent ``settings.json`` or absent ``backup`` / ``folder``
    keys (returns ``""``) from any read error, symlink, broken JSON, explicit JSON ``null``,
    or wrong type (raises ``BackupError``).
    """
    from . import app_settings

    section = _read_backup_section(data_root)
    raw = section.get("folder", "")
    if not isinstance(raw, str):
        raise BackupError(f"{app_settings.SETTINGS_FILENAME} is invalid: 'backup.folder' must be text")
    text = raw.strip()
    if "\n" in raw or len(text) > 200:
        raise BackupError(f"{app_settings.SETTINGS_FILENAME} is invalid: 'backup.folder' must be one line of text")
    return text


def _sibling_has_archives(sibling: Path) -> bool:
    """Whether the legacy sibling backup folder exists and holds at least one archive.

    A symlink or an unreadable sibling (permissions, broken mount, I/O error) is NOT
    treated as empty: it raises ``BackupError`` so a link or transient failure never
    silently redirects or splits backups into the new subfolder.
    """
    try:
        if is_link(sibling):
            raise BackupError(f"existing backup folder {sibling} is a symbolic link — refusing")
        st = os.stat(sibling)
    except BackupError:
        raise
    except FileNotFoundError:
        return False
    except (OSError, ValueError, RuntimeError) as exc:
        raise BackupError(f"cannot read existing backup folder {sibling}: {exc}") from exc
    if not stat.S_ISDIR(st.st_mode):
        return False
    try:
        entries = list(sibling.iterdir())
    except OSError as exc:
        raise BackupError(f"cannot read existing backup folder {sibling}: {exc}") from exc
    for entry in entries:
        if not entry.name.endswith(ARCHIVE_SUFFIX):
            continue
        name = entry.name[: -len(ARCHIVE_SUFFIX)]
        if parse_name(name) is None:
            continue
        try:
            if entry.is_file():
                return True
        except OSError as exc:
            raise BackupError(f"cannot read existing backup folder {sibling}: {exc}") from exc
    return False


def _parse_chosen_path(data_root: Path, raw: str) -> Path:
    try:
        return store_folder(data_root, raw, FOLDER)
    except ValueError as exc:
        raise BackupError(f"the folder of the data backups cannot be used — {exc}") from exc


def _place_status(data_root: Path) -> tuple[Path, str, str]:
    """Single source of truth for where data backups live: ``(path, source, error)``.

    Reads ``SP_BACKUP_ROOT`` once and tracks the exact source that succeeded or failed.
    """
    env = os.environ.get("SP_BACKUP_ROOT", "").strip()
    if env:
        try:
            dest = _parse_chosen_path(data_root, env)
            check_roots(data_root, dest)
            return dest, "SP_BACKUP_ROOT", ""
        except BackupError as exc:
            return Path(env), "SP_BACKUP_ROOT", str(exc)

    try:
        chosen = _configured_folder(data_root)
    except BackupError as exc:
        from . import app_settings

        return data_root / app_settings.SETTINGS_FILENAME, "setting", str(exc)
    if chosen:
        try:
            dest = _parse_chosen_path(data_root, chosen)
            check_roots(data_root, dest)
            return dest, "setting", ""
        except BackupError as exc:
            return Path(chosen), "setting", str(exc)

    try:
        sibling = sibling_folder(data_root)
    except (OSError, ValueError, RuntimeError) as exc:
        return data_root.parent / f"{data_root.name}-backups", "sibling", f"the folder of the data backups cannot be used — {exc}"
    try:
        has_sibling = _sibling_has_archives(sibling)
    except BackupError as exc:
        return sibling, "sibling", str(exc)
    if has_sibling:
        try:
            check_roots(data_root, sibling)
            return sibling, "sibling", ""
        except BackupError as exc:
            return sibling, "sibling", str(exc)

    default_path = data_root / FOLDER
    try:
        dest = _parse_chosen_path(data_root, "")
        check_roots(data_root, dest)
        return dest, "data folder", ""
    except BackupError as exc:
        return default_path, "data folder", str(exc)


def resolve_place(data_root: Path) -> tuple[Path, str]:
    """Resolve the active backup root and its source: ``SP_BACKUP_ROOT``, ``setting``,
    ``sibling`` (existing sibling with archives), or ``data folder`` (subfolder ``backups``).

    Raises ``BackupError`` when an explicitly configured path is unusable or when
    an existing sibling folder cannot be read.
    """
    dest, source, error = _place_status(data_root)
    if error:
        raise BackupError(error)
    return dest, source


def backup_root_for(data_root: Path) -> Path:
    """The one place that decides where data backups live for ``data_root``.

    Order: ``SP_BACKUP_ROOT`` -> ``backup.folder`` setting -> existing sibling
    ``<data_root>-backups`` if it already contains at least one archive ->
    subfolder ``<data_root>/backups``.
    """
    return resolve_place(data_root)[0]


def place(data_root: Path) -> tuple[Path, str, str]:
    """Non-raising view of the backup folder for UI/API: ``(path, source, error)``."""
    return _place_status(data_root)


def former_places(data_root: Path, active: Path | None) -> list[dict[str, Any]]:
    """Other known default locations (sibling / subfolder) that still hold archives.

    Does not keep a history of custom paths; never moves, modifies, or prunes them.
    """
    active_resolved: Path | None = None
    if active is not None:
        try:
            active_resolved = active.resolve()
        except (OSError, ValueError, RuntimeError):
            active_resolved = None
    candidates: list[Path] = []
    for builder in (sibling_folder, default_subfolder):
        try:
            candidates.append(builder(data_root))
        except (OSError, ValueError, RuntimeError):
            continue
    out: list[dict[str, Any]] = []
    seen: set[Path] = set()
    for candidate in candidates:
        try:
            if is_link(candidate):
                continue
            cand_resolved = candidate.resolve()
        except (OSError, ValueError, RuntimeError):
            continue
        if cand_resolved == active_resolved or cand_resolved in seen:
            continue
        seen.add(cand_resolved)
        try:
            archives = list_archives(cand_resolved)
        except OSError:
            continue
        if archives:
            out.append({
                "path": str(cand_resolved),
                "count": len(archives),
                "bytes": sum(a.bytes for a in archives),
            })
    return out


def _is_inside(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
    except ValueError:
        return False
    return True


class BackupError(RuntimeError):
    """Something that must stop a backup or a restore, with a reason to show."""


class BackupMetadataError(BackupError):
    """The archive exists but its metadata cannot be safely updated."""


def check_roots(data_root: Path, backup_root: Path) -> None:
    try:
        if is_link(backup_root):
            raise BackupError(
                f"the backup root ({backup_root}) is a symbolic link — refusing"
            )
        own = data_root.resolve() / FOLDER
        if is_link(own) and (path_touches(backup_root, own) or _is_inside(backup_root, data_root)):
            raise BackupError(
                f"the backup subfolder ({own}) is a symbolic link — refusing"
            )
        if _is_inside(data_root, backup_root):
            raise BackupError(
                f"the data root ({data_root}) is inside the backup root — refusing"
            )
        if _is_inside(backup_root, data_root):
            if FOLDER not in EXCLUDE_DIRS or not _is_inside(backup_root, own):
                raise BackupError(
                    f"the backup root ({backup_root}) is inside the data root outside an excluded {FOLDER}/ subfolder — "
                    "each archive would swallow the last one; choose another folder (Settings, Data backups folder)"
                )
            if is_link(own):
                raise BackupError(
                    f"the backup subfolder ({own}) is a symbolic link — refusing"
                )
    except BackupError:
        raise
    except (OSError, ValueError, RuntimeError) as exc:
        raise BackupError(f"the folder of the data backups cannot be used — {exc}") from exc


# ---------------------------------------------------------------------------
# Reading the source
# ---------------------------------------------------------------------------


def _is_diagnostics(name: str) -> bool:
    return name.casefold() == DIAGNOSTICS_DIR


def _excluded(rel: Path) -> bool:
    if runtime_file(rel):
        return True
    if rel.parts[:2] == ("write_requests", "chat_move"):
        return True
    parts = rel.parts[2:] if rel.parts[:1] == (".trash",) else rel.parts
    if chatstore.is_project_memory_replay_parts(parts):
        return True
    if parts and parts[0] in {"task_evidence", "task_story"}:
        if any(part.startswith(".sp-write-stage-") for part in parts[1:]):
            return True
    if rel.parts:
        folder = rel.parts[0]
        if _is_diagnostics(folder) or folder in EXCLUDE_DIRS or _is_restore_control(folder):
            return True
    return any(rel.match(g) for g in (*EXCLUDE_GLOBS, *_CHAT_MOVE_CONTROL_GLOBS, *_APPEND_CONTROL_GLOBS))


def _is_restore_control(name: str) -> bool:
    return name.startswith(_RESTORE_WORK_PREFIX) or (name.startswith("." + _RESTORE_WORK_PREFIX) and name.endswith(".tmp"))


def _left_out_whole(name: str) -> bool:
    """A top-level name the archive leaves out as a whole folder: by its name, never by a file pattern.

    ``docs.lock/`` or a folder called ``operator.token`` is not one: the
    patterns of ``EXCLUDE_GLOBS`` drop files, and what such a folder holds
    is archived.
    """
    return _is_diagnostics(name) or name in EXCLUDE_DIRS or _is_restore_control(name)


def _entries(data_root: Path) -> Iterator[Path]:
    """Everything under the data root in the order of ``sorted(data_root.rglob("*"))``, without
    going down into a top-level folder the archive leaves out whole.

    Such a folder may be large and busy (the git copies, the terminal
    logs); nothing in it is archived, so nothing in it is listed. The
    folder itself is still named, as before; ``_excluded`` drops it.
    Nothing else is cut: every other entry comes exactly as it did.
    """
    for top in sorted(data_root.iterdir()):
        yield top
        if top.is_symlink() or not top.is_dir() or _left_out_whole(top.name):
            continue
        yield from sorted(top.rglob("*"))


def walk_source(data_root: Path) -> Iterator[tuple[Path, str]]:
    """Every file to archive, as (absolute path, name inside the tar)."""
    for path in _entries(data_root):
        # Symlinks are followed by nothing here: a link is copied as neither
        # its target nor itself, because restoring one would either duplicate
        # data or point at a path that does not exist on the restoring
        # machine. Slightly Parallel data roots are plain trees; this is a corner.
        if not path.is_file() or path.is_symlink():
            continue
        rel = path.relative_to(data_root)
        # A plain file that only bears the name of a store folder is a file of the data like any other.
        if rel.parts not in ((GIT_BACKUP_FOLDER,), (FOLDER,)) and (
                _excluded(rel) or rel.as_posix() in ("sp.sqlite-wal", "sp.sqlite-shm", "sp.sqlite-journal")):
            continue
        yield path, f"{ARCHIVE_ROOT}/{rel.as_posix()}"


def walk_dirs(data_root: Path) -> Iterator[tuple[Path, str]]:
    """Every directory, so an empty one survives the round trip."""
    yield data_root, ARCHIVE_ROOT
    for path in _entries(data_root):
        if not path.is_dir() or path.is_symlink():
            continue
        rel = path.relative_to(data_root)
        if _excluded(rel):
            continue
        yield path, f"{ARCHIVE_ROOT}/{rel.as_posix()}"


def skipped_links(data_root: Path) -> list[str]:
    """The symbolic links ``walk_source`` leaves out, as paths inside the
    data root — counted and shown, so the operator knows they are not in
    the archive. Links inside the excluded folders are not counted. A link
    at the top that only bears the name of an excluded folder is counted:
    the exclusion is of the server's own folder of that name, and a link is
    another place, which nothing here vouches for."""
    out: list[str] = []
    for path in _entries(data_root):
        if not path.is_symlink():
            continue
        rel = path.relative_to(data_root)
        if not _excluded(rel) or (len(rel.parts) == 1 and rel.parts[0] in EXCLUDE_DIRS):
            out.append(rel.as_posix())
    return out


def _message_mtime(path: Path, default: float) -> float:
    try:
        return max(default, path.with_name("sp.sqlite-wal").stat().st_mtime)
    except FileNotFoundError:
        return default


def source_stats(data_root: Path) -> tuple[int, int, float]:
    """(files, bytes, newest mtime) over what would go into an archive."""
    files = 0
    total = 0
    newest = 0.0
    for path, _ in walk_source(data_root):
        try:
            st = path.stat()
        except OSError:
            continue
        files += 1
        total += st.st_size
        mtime = _message_mtime(path, st.st_mtime) if path == data_root / "sp.sqlite" else st.st_mtime
        newest = max(newest, mtime)
    return files, total, newest


# ---------------------------------------------------------------------------
# Listing
# ---------------------------------------------------------------------------


def _read_sidecar(path: Path) -> tuple[dict[str, Any], SidecarState]:
    try:
        # A trial reads while a pin may be replacing this file.
        data = json.loads(read_with_windows_retry(lambda: path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return {}, "missing"
    except (OSError, ValueError, RecursionError):
        return {}, "unreadable"
    if not isinstance(data, dict):
        return {}, "unreadable"

    for key in ("files", "source_bytes", "source_files", "skipped_links"):
        value = data.get(key, 0)
        if type(value) is not int or value < 0:
            return {}, "unreadable"
    mtime = data.get("source_mtime", 0.0)
    try:
        if type(mtime) not in (int, float) or not math.isfinite(mtime):
            return {}, "unreadable"
    except OverflowError:
        return {}, "unreadable"
    if not isinstance(data.get("label", ""), str) or not isinstance(data.get("sha256", ""), str):
        return {}, "unreadable"
    if "pinned" in data and not isinstance(data["pinned"], bool):
        return {}, "unreadable"
    return data, "ok"


def list_archives(backup_root: Path) -> list[Archive]:
    """Newest first. Built from the filenames, enriched by the sidecars."""
    if not backup_root.is_dir():
        return []
    out: list[Archive] = []
    for path in backup_root.iterdir():
        if not path.name.endswith(ARCHIVE_SUFFIX):   # a ``.part`` is not one yet
            continue
        name = path.name[: -len(ARCHIVE_SUFFIX)]
        parsed = parse_name(name)
        if parsed is None:
            continue
        at, kind = parsed
        try:
            size = path.stat().st_size
        except OSError:
            continue
        side, sidecar_state = _read_sidecar(path.with_name(name + SIDECAR_SUFFIX))
        out.append(Archive(
            name=name, at=at, kind=kind, bytes=size, path=path,
            label=str(side.get("label") or ""),
            files=int(side.get("files") or 0),
            sha256=str(side.get("sha256") or ""),
            source_bytes=int(side.get("source_bytes") or 0),
            source_files=int(side.get("source_files") or 0),
            source_mtime=float(side.get("source_mtime") or 0.0),
            skipped_links=int(side.get("skipped_links") or 0),
            pinned=side.get("pinned"), sidecar_state=sidecar_state,
        ))
    out.sort(key=lambda a: a.at, reverse=True)
    return out


def find(backup_root: Path, name: str) -> Archive | None:
    for a in list_archives(backup_root):
        if a.name == name:
            return a
    return None


# ---------------------------------------------------------------------------
# Rotation — pure, so it can be argued with in a test
# ---------------------------------------------------------------------------


def plan_prune(
    archives: list[Archive], now: datetime, keep: dict[str, int] | None = None,
) -> tuple[list[Archive], list[Archive]]:
    """(keep, drop) — the ladder applied to a listing. Nothing is touched.

    Consecutive rungs cut the past into intervals: younger than a day, one to
    three days, three days to a week, and so on out to the horizon. Rotation
    keeps **the oldest** automatic archive in each interval, plus the newest
    archive overall.

    The oldest, not the newest, and that is the whole trick. An archive ages
    across an interval and then arrives in the next one; keeping the oldest
    means the archive kept in "one to three days" is the one about to become
    the three-days-to-a-week restore point, so each rung is fed by the one
    below it. Keeping the newest in each interval instead looks identical on
    day one and quietly starves every deep rung — the archive that would have
    crossed the boundary is dropped the day before it gets there.

    ``reasons`` is set on every survivor, because "why is this one still
    here" is the question an operator actually asks of a backup list.
    """
    budget = {**DEFAULT_KEEP, **(keep or {})}
    horizon = timedelta(days=max(1, int(budget.get("horizon_days", 90))))
    ordered = sorted(archives, key=lambda a: a.at, reverse=True)
    for a in ordered:
        a.reasons = []

    kept: dict[str, Archive] = {}

    def hold(a: Archive, why: str) -> None:
        kept[a.name] = a
        if why not in a.reasons:
            a.reasons.append(why)

    # A pin is the operator overruling the ladder, and it means the same
    # thing on an automatic archive as on a manual one: this is the state I
    # want to be able to come back to, whatever the rotation thinks.
    for a in ordered:
        if a.path is not None and _is_on_trial(a.path.parent, a.name):
            hold(a, "on trial")
        if a.pinned is None:
            hold(a, "backup pin unknown")
        elif a.pinned:
            hold(a, "pinned")
        elif a.kind == "auto" and a.at > now:
            # Stamped in the future (a clock jump, a hand-copied file): not
            # evidence of anything, so keep it rather than reason about it.
            hold(a, "newer than the clock")

    autos = [a for a in ordered if a.kind == "auto" and a.at <= now and a.pinned is not None]
    if autos:
        hold(autos[0], "newest")

    floor = timedelta(0)
    # A horizon past the last rung gets one more: the setting goes to two
    # years, and every automatic backup older than three months was dropped
    # however far it reached.
    rungs = RUNGS + ((Rung("the horizon", horizon),) if horizon > RUNGS[-1].age else ())
    for rung in rungs:
        if floor >= horizon:
            break
        ceiling = min(rung.age, horizon)
        inside = [a for a in autos if floor <= now - a.at < ceiling]
        if inside:
            hold(inside[-1], rung.name)      # ordered newest first, so [-1] is oldest
        floor = rung.age

    room = int(budget.get("manual", 0))
    for a in ordered:
        if a.kind != "manual" or a.pinned is not False:
            continue
        if room > 0:
            room -= 1
            hold(a, "manual")

    drop = [a for a in ordered if a.name not in kept]
    return [a for a in ordered if a.name in kept], drop


def _active_matches(data_root: Path, backup_root: Path) -> bool:
    """Whether ``backup_root`` is still the active backup folder for ``data_root``.

    Called under the settings lock before pruning or cleaning leftovers so a
    concurrent change of ``backup.folder`` never deletes anything from a
    now-former folder.
    """
    try:
        active, _source = resolve_place(data_root)
        return active.resolve() == backup_root.resolve()
    except (BackupError, OSError, ValueError, RuntimeError):
        return False


def _settings_lock_path(data_root: Path) -> Path:
    from . import app_settings

    return lock_path(data_root / app_settings.SETTINGS_FILENAME)


def prune(
    backup_root: Path,
    now: datetime,
    keep: dict[str, int] | None = None,
    *,
    data_root: Path | None = None,
) -> list[str]:
    """Apply the ladder, and remove stale leftovers (``clean_leftovers``).
    Returns the archive names deleted.

    When ``data_root`` is supplied, holds the settings lock across the active-place
    check and deletions so a concurrent ``backup.folder`` change never prunes a
    former location.
    """
    def _do_prune(effective_keep: dict[str, int] | None) -> list[str]:
        _clean_leftovers_locked(backup_root)
        _, drop = plan_prune(list_archives(backup_root), now, effective_keep)
        gone: list[str] = []
        for a in drop:
            if a.path is None:
                continue
            try:
                a.path.unlink(missing_ok=True)
                a.path.with_name(a.name + SIDECAR_SUFFIX).unlink(missing_ok=True)
            except OSError as exc:
                log.warning("could not prune %s: %s", a.name, exc)
                continue
            gone.append(a.name)
        return gone

    with BUSY:
        if data_root is not None:
            with acquire_flock(_settings_lock_path(data_root)):
                if not _active_matches(data_root, backup_root):
                    return []
                try:
                    strict_keep = strict_keep_budget(data_root)
                except BackupError:
                    return []
                return _do_prune(strict_keep if keep is None else keep)
        return _do_prune(keep)


def _clean_leftovers_locked(backup_root: Path, now: float | None = None) -> list[str]:
    if not backup_root.is_dir():
        return []
    cutoff = (now if now is not None else time.time()) - STALE_SECONDS
    gone: list[str] = []
    for path in backup_root.iterdir():
        try:
            if path.is_symlink() or path.stat().st_mtime > cutoff:
                continue
            if path.is_file() and path.name.endswith(PART_SUFFIX):
                path.unlink()
            elif (
                path.is_file()
                and path.name.endswith(SIDECAR_SUFFIX)
                and parse_name(path.name[: -len(SIDECAR_SUFFIX)]) is not None
                and not (backup_root / (path.name[: -len(SIDECAR_SUFFIX)] + ARCHIVE_SUFFIX)).exists()
            ):
                path.unlink()
            elif path.is_dir() and path.name.startswith(SCRATCH_PREFIXES):
                if (path / _ACTIVE_RESTORE).exists():
                    continue
                if _is_on_trial(backup_root, path.name):
                    continue
                shutil.rmtree(path)
            else:
                continue
        except OSError as exc:
            log.warning("could not remove the leftover %s: %s", path.name, exc)
            continue
        gone.append(path.name)
    if gone:
        log.info("removed %d leftovers from %s: %s", len(gone), backup_root, ", ".join(sorted(gone)))
    return gone


def clean_leftovers(
    backup_root: Path,
    now: float | None = None,
    *,
    data_root: Path | None = None,
) -> list[str]:
    """Remove what an interrupted run left in the backup folder and nobody
    will finish: ``.part`` files (an archive or a sidecar being written) and
    the ``sp-restore-`` / ``sp-trial-`` unpacking folders, once older than
    an hour — younger ones may belong to a run still going (the command
    line runs in another process). ``sp-replaced-`` and ``sp-arrived-``
    folders are the operator's data and are left alone (``kept_aside``).
    Returns the names removed."""
    with BUSY:
        if data_root is not None:
            with acquire_flock(_settings_lock_path(data_root)):
                if not _active_matches(data_root, backup_root):
                    return []
                return _clean_leftovers_locked(backup_root, now)
        return _clean_leftovers_locked(backup_root, now)


def kept_aside(backup_root: Path) -> list[dict[str, Any]]:
    """The folders a failed restore left with the operator's data in them
    (``sp-replaced-``, ``sp-arrived-``), oldest first: shown, never deleted."""
    if not backup_root.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for path in backup_root.iterdir():
        if path.is_dir() and not path.is_symlink() and path.name.startswith(KEPT_PREFIXES):
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            out.append({"name": path.name, "path": str(path),
                        "at": datetime.fromtimestamp(mtime).isoformat(timespec="seconds")})
    return sorted(out, key=lambda d: d["at"])


# ---------------------------------------------------------------------------
# Making one
# ---------------------------------------------------------------------------


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


@contextmanager
def _maybe_hold_sidecar_lock(path: Path, *, hold_lock: bool = True) -> Iterator[None]:
    if not hold_lock:
        yield
        return
    receipt = append_receipt_path(path)
    if (path.suffix == ".csv" or receipt.exists() or receipt.is_symlink()) and os.access(
        path.parent, os.W_OK | os.X_OK
    ):
        with acquire_flock(lock_path(path), mode="a"):
            yield
        return
    yield


def _add_whole(
    tar: tarfile.TarFile,
    path: Path,
    arcname: str,
    *,
    check_receipt: bool = False,
    hold_lock: bool = True,
) -> tuple[int, float] | None:
    """Add one file of a live root, read whole before its header is written.

    ``tar.add`` stats the path, writes a header with that size, then opens
    the path and copies that many bytes. On a root the server is writing,
    the file can be replaced (an atomic write) or rewritten shorter between
    the two: the copy then ends early, ``tarfile`` raises with half a member
    already in the stream, and every member after it is unreadable — the
    archive is written, listed and offered as a restore point anyway.

    So the file is opened once, copied to a spool through that one handle,
    and the header is written from what was actually read. A replace after
    the open does not reach the handle; the member is always whole.
    """
    ctx = _maybe_hold_sidecar_lock(path, hold_lock=hold_lock) if check_receipt else ExitStack()
    with ctx:
        with open(path, "rb") as fh:
            info = tar.gettarinfo(arcname=arcname, fileobj=fh)
            with tempfile.SpooledTemporaryFile(max_size=32 << 20) as spool:
                shutil.copyfileobj(fh, spool, 1 << 20)
                if check_receipt:
                    confirmed, err = confirmed_append_size(path, spool, file_exists=True)
                    if err is not None:
                        raise BackupError(f"cannot archive {arcname}: {err}")
                    if confirmed is None:
                        return None
                    spool.truncate(confirmed)
                    info.size = confirmed
                else:
                    info.size = spool.tell()
                spool.seek(0)
                tar.addfile(info, spool)
        return info.size, float(info.mtime)


def create(
    data_root: Path,
    backup_root: Path,
    *,
    kind: str = "auto",
    label: str = "",
    now: datetime | None = None,
    whole: bool = False,
) -> Archive:
    """Tar the data root into ``backup_root``. Returns the finished archive.

    ``whole``: every file or none — a file that is there and cannot be read
    refuses the archive, naming it. The safety archive before a restore is
    taken so: it skipped such a file with a line in the log, and the restore
    then deleted the original.

    Written as ``<name>.tar.gz.part`` and renamed only once it is complete
    and hashed, so an interrupted run leaves no half archive that a later
    listing would offer as a restore point.
    """
    with BUSY:
        return _create(data_root, backup_root, kind=kind, label=label, now=now, whole=whole)


def _create(data_root: Path, backup_root: Path, *, kind: str, label: str, now: datetime | None,
            whole: bool = False) -> Archive:
    if not data_root.is_dir():
        raise BackupError(f"data root does not exist: {data_root}")
    check_roots(data_root, backup_root)
    if _chat_move_pending(data_root):
        raise BackupError("a chat move is unfinished; finish or abandon it before taking a backup")
    from . import taskreview

    at = now or datetime.now()
    try:
        if not whole:
            with taskreview.acquire_task_domain_lock(data_root):
                taskreview.resume_task_ops_root(data_root)
        backup_root.mkdir(parents=True, exist_ok=True)
        name, at, final, part, sidecar, part_fd = _reserve_archive_slot(backup_root, at, kind)
    except OSError as exc:
        raise BackupError(f"could not write the archive: {exc}") from exc

    files = 0
    total = 0
    newest = 0.0
    unreadable: list[str] = []
    try:
        with os.fdopen(part_fd, "wb") as part_fh, tarfile.open(fileobj=part_fh, mode="w:gz") as tar:
            for path, arcname in walk_dirs(data_root):
                try:
                    tar.add(path, arcname=arcname, recursive=False)
                except OSError as exc:
                    log.warning("skipping %s: %s", path, exc)
                for receipt in sorted(path.glob(APPEND_RECEIPT_GLOB)):
                    target_name = append_receipt_target_name(receipt)
                    if not target_name:
                        continue
                    target = path / target_name
                    with _maybe_hold_sidecar_lock(target, hold_lock=not whole):
                        if not target.exists() and (receipt.exists() or receipt.is_symlink()):
                            _, err = confirmed_append_size(target, None, file_exists=False)
                            if err is not None:
                                raise BackupError(f"cannot archive {arcname}/{target_name}: {err}")
            for path, arcname in walk_source(data_root):
                try:
                    if path == data_root / "sp.sqlite":
                        with tempfile.TemporaryDirectory() as temp:
                            snapshot = Path(temp) / messagedb.NAME
                            mtime = _message_mtime(path, path.stat().st_mtime)
                            messagedb.backup(path, snapshot)
                            added = _add_whole(tar, snapshot, arcname)
                    else:
                        added = _add_whole(tar, path, arcname, check_receipt=True, hold_lock=not whole)
                except OSError as exc:
                    if path == data_root / "sp.sqlite":
                        raise
                    if isinstance(exc, FileNotFoundError):
                        continue    # deleted mid-walk: normal on a live root
                    # A file that cannot be read is worth a line in the log.
                    log.warning("skipping %s: %s", path, exc)
                    unreadable.append(f"{arcname} ({exc.strerror or exc})")
                    continue
                if added is None:
                    continue
                size, mtime = added
                files += 1
                total += size
                newest = max(newest, mtime)
        digest = _sha256(part)
        size = part.stat().st_size
    except BackupError:
        _try_unlink(part)
        raise
    except (OSError, sqlite3.Error, messagedb.LedgerDamaged) as exc:
        _try_unlink(part)
        raise BackupError(f"could not write the archive: {exc}") from exc
    if _chat_move_pending(data_root):
        _try_unlink(part)
        raise BackupError("a chat move started during the backup; finish or abandon it before retrying")
    if whole and unreadable:
        _try_unlink(part)
        raise BackupError(
            f"cannot read {', '.join(unreadable[:5])}{' …' if len(unreadable) > 5 else ''}: "
            "a restore deletes what it replaces, so it waits until every file can be copied first"
        )

    archive = Archive(
        name=name, at=at, kind=kind, bytes=size, label=label[:limits.MAX_TITLE], files=files,
        sha256=digest, source_bytes=total, source_files=files,
        source_mtime=newest, skipped_links=len(skipped_links(data_root)), path=final,
    )
    wrote_sidecar = False
    try:
        _write_sidecar(backup_root, archive, exclusive=True)
        wrote_sidecar = True
        # The final archive name is how listings discover a backup. Publish it
        # only after the metadata is ready, so readers get both on the first look.
        if final.exists():
            raise FileExistsError(errno.EEXIST, "archive already exists", str(final))
        replace_file(part, final)
    except OSError as exc:
        if wrote_sidecar and not final.exists():
            _try_unlink(sidecar)
        _try_unlink(part)
        raise BackupError(f"could not publish the archive: {exc}") from exc
    log.info("backup %s — %d files, %d bytes", name, files, size)
    return archive


def _reserve_archive_slot(
    backup_root: Path, at: datetime, kind: str,
) -> tuple[str, datetime, Path, Path, Path, int]:
    """Reserve a free archive name directly in ``backup_root`` via ``O_EXCL`` and
    re-verify companion paths afterwards so processes with isolated ``TMPDIR``
    never share a ``.part`` or collide on an already-published name."""
    for _ in range(120):
        name = archive_name(at, kind)
        final = backup_root / (name + ARCHIVE_SUFFIX)
        part = backup_root / (name + ARCHIVE_SUFFIX + PART_SUFFIX)
        sidecar = backup_root / (name + SIDECAR_SUFFIX)
        sidecar_part = backup_root / (name + SIDECAR_SUFFIX + PART_SUFFIX)
        if not any(p.exists() for p in (final, part, sidecar, sidecar_part)):
            try:
                part_fd = os.open(part, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            except FileExistsError:
                at += timedelta(seconds=1)
                continue
            try:
                taken = any(p.exists() for p in (final, sidecar, sidecar_part))
            except BaseException:
                os.close(part_fd)
                _try_unlink(part)
                raise
            if not taken:
                return name, at, final, part, sidecar, part_fd
            os.close(part_fd)
            _try_unlink(part)
        at += timedelta(seconds=1)
    raise BackupError("could not find a free name for the archive")


def _try_unlink(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _chat_move_pending(data_root: Path) -> bool:
    return next((data_root / "write_requests" / "chat_move").glob("*.json"), None) is not None


def _write_sidecar(backup_root: Path, archive: Archive, *, exclusive: bool = False) -> None:
    payload = archive.as_dict()
    payload.pop("reasons", None)
    payload.pop("sidecar_state", None)
    target = backup_root / (archive.name + SIDECAR_SUFFIX)
    tmp = backup_root / (archive.name + SIDECAR_SUFFIX + PART_SUFFIX)
    if exclusive:
        if target.exists():
            raise FileExistsError(errno.EEXIST, "backup sidecar already exists", str(target))
        fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(payload, indent=2))
            if target.exists():
                raise FileExistsError(errno.EEXIST, "backup sidecar already exists", str(target))
            replace_file(tmp, target)
        except BaseException:
            _try_unlink(tmp)
            raise
        return
    try:
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        replace_file(tmp, target)
    except BaseException:
        _try_unlink(tmp)
        raise


def set_pinned(backup_root: Path, name: str, pinned: bool) -> Archive:
    with BUSY:
        archive = find(backup_root, name)
        if archive is None:
            raise BackupError(f"no such backup: {name}")
        if archive.sidecar_state != "ok" or not archive.sha256:
            raise BackupMetadataError(f"cannot change the pin for {name}: backup metadata or checksum unavailable")
        archive.pinned = pinned
        _write_sidecar(backup_root, archive)
        return archive


def delete(backup_root: Path, name: str) -> None:
    with BUSY:
        _TRIAL_ENDED.wait_for(lambda: not _is_on_trial(backup_root, name))
        archive = find(backup_root, name)
        if archive is None or archive.path is None:
            raise BackupError(f"no such backup: {name}")
        archive.path.unlink(missing_ok=True)
        (backup_root / (name + SIDECAR_SUFFIX)).unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Proving one is good, and using it
# ---------------------------------------------------------------------------


def verify(backup_root: Path, name: str) -> dict[str, Any]:
    """Re-hash the archive and read its table of contents.

    An unverified backup is a belief, not a backup — so this is a first-class
    button, not a debugging aid.
    """
    archive = find(backup_root, name)
    if archive is None or archive.path is None:
        raise BackupError(f"no such backup: {name}")
    problems: list[str] = []
    digest = _sha256(archive.path)
    if archive.sha256 and digest != archive.sha256:
        problems.append(
            f"checksum changed since it was written "
            f"({archive.sha256[:12]}… → {digest[:12]}…)"
        )
    members = 0
    try:
        with tarfile.open(archive.path, "r:gz") as tar:
            links: list[str] = []
            sqlite_files: set[str] = set()
            for member in tar:
                if member.isfile():
                    members += 1
                    parts = PurePosixPath(member.name).parts
                    if len(parts) <= 2 and parts and parts[-1] in (messagedb.NAME, messagedb.NAME + "-wal", messagedb.NAME + "-shm"):
                        sqlite_files.add(parts[-1])
                elif member.issym() or member.islnk():
                    links.append(member.name)
        if links:
            problems.append(_links_problem(links))
        if sqlite_files and (not archive.sha256 or not archive.files):
            problems.append("a message database needs a completed backup with a checksum and file count")
        if sqlite_files - {messagedb.NAME}:
            problems.append("a message database backup must contain a standalone snapshot without WAL or SHM files")
    except (OSError, EOFError, tarfile.TarError) as exc:   # EOFError: cut short
        problems.append(f"the archive will not read: {exc}")
    if archive.files and members and members != archive.files:
        problems.append(f"holds {members} files where it recorded {archive.files}")
    return {
        "name": name, "ok": not problems, "files": members,
        "sha256": digest, "problems": problems,
    }


def _links_problem(links: list[str]) -> str:
    return (f"it holds {len(links)} link{'s' if len(links) != 1 else ''} ({links[0]}"
            f"{', …' if len(links) > 1 else ''}); an archive this program writes holds none, "
            "so it is not unpacked")


NO_FILTER = "this Python cannot unpack a backup safely: Python 3.11.4 or newer is needed"


def _extract(archive_path: Path, dest: Path) -> Path:
    """Unpack into ``dest`` and return the archive's data root.

    ``filter="data"`` refuses absolute paths, ``..`` escapes and device
    nodes; it still lets through a link that points inside ``dest`` — and
    ``root/projects -> ..`` points at the unpacking folder itself. An
    archive this program writes holds no links (``walk_source`` skips
    them), so one that does is refused whole."""
    if not hasattr(tarfile, "data_filter"):
        raise BackupError(NO_FILTER)
    with tarfile.open(archive_path, "r:gz") as tar:
        members = tar.getmembers()
        links = [m.name for m in members if m.issym() or m.islnk()]
        if links:
            raise BackupError(_links_problem(links))
        # Decide whether this is a wrapped archive before omitting anything.
        # A flat archive can have only one directory left after filtering.
        entries = []
        for member in members:
            safe = tarfile.data_filter(member, str(dest))
            if safe is not None:
                parts = Path(os.path.normpath(safe.name)).parts
                entries.append((safe, parts))
        names = {parts[0] for _, parts in entries if parts}
        tops = {os.path.normcase(name) for name in names}
        reserved = bool(names) and all(_is_diagnostics(name) for name in names)
        if reserved and (len(names) != 1 or all(
            len(parts) == 2 and member.isfile() and is_snapshot_filename(parts[1])
            for member, parts in entries if len(parts) > 1
        )):
            raise BackupError("the reserved diagnostics folder cannot be a backup root when it contains only snapshots")
        wrapped = len(tops) == 1 and any(len(parts) > 1 or member.isdir() for member, parts in entries if parts)
        offset = int(wrapped)
        # Old archives can contain terminal transcripts. Never stage them.
        selected = [
            member for member, parts in entries
            if len(parts) <= offset or (
                not _is_diagnostics(parts[offset])
                and not (reserved and len(parts) == 2 and member.isfile() and is_snapshot_filename(parts[1]))
            )
        ]
        try:
            tar.extractall(dest, members=selected, filter="data")
        except TypeError as exc:          # an extractall without the filter
            raise BackupError(NO_FILTER) from exc
        source = dest / next(parts[0] for _, parts in entries if parts) if wrapped else dest
        return source if source.is_dir() else dest


CHECKED = "checked.json"


def _is_on_trial(backup_root: Path, name: str) -> bool:
    return (backup_root.resolve(), name) in _ON_TRIAL


@contextmanager
def on_trial(backup_root: Path, name: str) -> Iterator[None]:
    """Keep an archive, or the folder it unpacks into, from prune and delete
    until its trial has ended."""
    global _ON_TRIAL
    entry = (backup_root.resolve(), name)
    with BUSY:
        _ON_TRIAL += (entry,)
    try:
        yield
    finally:
        with BUSY:
            at = _ON_TRIAL.index(entry)     # one of them: a scheduled trial is named twice
            _ON_TRIAL = _ON_TRIAL[:at] + _ON_TRIAL[at + 1:]
            _TRIAL_ENDED.notify_all()


def trial(backup_root: Path, name: str) -> dict[str, Any]:
    """Restore an archive for real — into a temporary folder, never over the
    data — and read it as the dashboard would.

    ``verify`` proves the bytes are the ones written; this proves they are a
    data root: every file loads, the data check finds no error, and each
    ledger holds as many rows in the dashboard as in its file. The result is
    kept in ``checked.json`` beside the archives, for the Health and
    Backups pages. Writes to the data go on meanwhile: it does not hold BUSY.
    """
    with on_trial(backup_root, name), _TRIAL_TURN:
        return _trial(backup_root, name)


def _trial(backup_root: Path, name: str) -> dict[str, Any]:
    import csv

    from .db import ViewStore
    from .entities import ENTITIES
    from .doctorlib import check as doctor_check

    started = time.time()
    out = verify(backup_root, name)
    problems: list[str] = list(out["problems"])
    counts: dict[str, int] = {}
    archive = find(backup_root, name)
    if archive is not None and archive.path is not None and not problems:
        # Beside the archives, as a restore unpacks: the same disk, and not
        # the system temp folder, which may be small (a tmpfs) or shared.
        with (tempfile.TemporaryDirectory(prefix="sp-trial-", dir=str(backup_root)) as tmp,
              on_trial(backup_root, Path(tmp).name)):
            try:
                root = _extract(archive.path, Path(tmp))
            except BackupError as exc:
                problems.append(str(exc))
            except (OSError, EOFError, tarfile.TarError) as exc:
                problems.append(f"it does not unpack: {exc}")
            else:
                store = ViewStore(root)
                for e in store.load_errors:
                    problems.append(f"{Path(e.get('file', '')).name} does not load: {e.get('error', '')}")
                report = doctor_check(store)
                for issue in report.get("issues", []):
                    if issue.get("severity") == "error":
                        problems.append(f"data check: {issue.get('file', '')} — {issue.get('detail', '')}")
                for ent in ENTITIES.values():
                    path = root / ent.csv
                    if not path.exists():
                        continue
                    with open(path, encoding="utf-8", newline="") as fh:
                        in_file = sum(1 for _ in csv.DictReader(fh))
                    loaded = store.query_one(f"SELECT COUNT(*) AS n FROM {ent.view}")
                    n = int(loaded["n"]) if loaded else 0
                    counts[ent.name] = n
                    # Overlays add rows beyond the file; a view never holds fewer.
                    if n < in_file:
                        problems.append(f"{ent.csv}: {in_file} rows in the file, {n} readable")
    result = {"name": name, "ok": not problems, "problems": problems[:20], "counts": counts,
              "at": datetime.now().isoformat(timespec="seconds"), "seconds": round(time.time() - started, 1)}
    atomic_write_json(backup_root / CHECKED, result)
    return result


def last_trial(backup_root: Path) -> dict[str, Any] | None:
    try:
        return json.loads((backup_root / CHECKED).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def restore_with_safety(backup_root: Path, name: str, data_root: Path) -> tuple[dict[str, Any], Archive]:
    """A restore as the page and the command line make it: the state being
    replaced is archived first, since a restore to the wrong point is
    otherwise the one mistake this feature cannot undo.

    The archive is verified before the safety archive is taken. A refused
    restore that still took one left a "before restoring" bookmark per try,
    and manual archives are kept by count: a few tries of a broken archive
    pushed the operator's own oldest bookmarks out at the next rotation.
    """
    with BUSY:
        report, safety = _restore(backup_root, name, data_root, save_safety=True)
        assert safety is not None
        return report, safety


def restore(backup_root: Path, name: str, data_root: Path) -> dict[str, Any]:
    """Put an archive back, in place.

    The order matters and is the whole safety argument: the archive is
    verified, then extracted somewhere else entirely, and only once there is
    a complete tree on disk is the data root's content moved aside and the
    restored one moved in. A failure before that leaves the live data
    untouched; a failure during it puts back what was moved, and what was
    there before is deleted only after the last new piece is in place. If
    the swap fails, both folders stay beside the archives and the error
    names them.

    Emptied, not replaced: the running server holds an inotify watch on the
    data root itself, and swapping the directory out from under it leaves it
    watching a folder nobody writes to any more. Emptied of what an archive
    holds only: the excluded folders and the lock files stay in place.
    """
    with BUSY:
        report, _ = _restore(backup_root, name, data_root)
        return report


def _ledger_names(entries: list[Path]) -> set[Path]:
    # A first writer can already hold the sidecar while its ledger is absent.
    return {Path(entry.name.removesuffix(".lock")) for entry in entries
            if entry.name.endswith((".csv", ".csv.lock"))}


_STORE_FOLDER_NAMES: frozenset[str] = frozenset((GIT_BACKUP_FOLDER, FOLDER))


def _is_excluded_live_entry(path: Path) -> bool:
    """Whether a top-level entry in ``data_root`` is excluded from backup/restore swap.

    A plain file (not a real directory) bearing the name of a store folder
    (``backups`` or ``git-backup``) is ordinary user data — archived by
    ``walk_source`` and swapped/restored like any other file. Only a real
    directory of that name (or any other excluded directory/glob) is kept in place.
    """
    if path.name in _STORE_FOLDER_NAMES:
        return path.is_dir() and not is_link(path)
    return _excluded(Path(path.name))


def _is_excluded_recorded_part(piece: str, stamp: str) -> bool:
    if piece in _STORE_FOLDER_NAMES:
        return stamp.startswith("tree:")
    return _excluded(Path(piece))


def _restore_receipt(data_root: Path) -> Path:
    root = data_root.resolve()
    key = hashlib.sha256(os.fsencode(root)).hexdigest()[:24]
    name = f".sp-restore-{key}.json"
    inside = root / name
    if not root.name:
        return inside
    beside = root.with_name(name)
    if inside.exists() and beside.exists():
        raise BackupError("two restore receipts exist for the data folder")
    if beside.exists():
        return beside
    if inside.exists() or not os.access(root.parent, os.W_OK):
        return inside
    return beside


def _read_restore(receipt: Path) -> dict[str, Any] | None:
    try:
        plan = json.loads(receipt.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise BackupError(f"cannot read the restore receipt at {receipt}") from exc
    if not isinstance(plan, dict) or plan.get("version") != 1 or plan.get("phase") not in ("active", "done"):
        raise BackupError(f"unknown restore receipt at {receipt}")
    keys = ("archive", "archive_sha256", "backups", "safety", "safety_sha256", "staged", "aside")
    if (any(not isinstance(plan.get(key), str) for key in keys)
            or type(plan.get("work_in_data")) is not bool or not isinstance(plan.get("source"), list)
            or any(not isinstance(plan.get(key), dict) for key in ("old", "incoming"))
            or plan["phase"] == "done" and any(not isinstance(plan.get(key), dict) for key in ("report", "result_parts"))):
        raise BackupError(f"incomplete restore receipt at {receipt}")
    return plan


def resume_pending_restore(data_root: Path) -> None:
    """Finish a previously published swap before the server opens its store."""
    with BUSY:
        receipt = _restore_receipt(data_root)
        plan = _read_restore(receipt)
        if plan and plan["phase"] == "active":
            _restore(Path(plan["backups"]), plan["archive"], data_root, save_safety=bool(plan["safety"]))
        elif plan:
            with acquire_flock(lock_path(receipt)):
                plan = _read_restore(receipt)
                if plan and plan["phase"] == "done":
                    _discard_restore_work(data_root, receipt, plan)


def _fingerprint(path: Path) -> str:
    if path.is_symlink():
        return "link:" + os.readlink(path)
    if path.is_file():
        return "file:" + _sha256(path)
    if path.is_dir():
        entries = [(p.name, _fingerprint(p)) for p in sorted(path.iterdir()) if not p.name.endswith(".lock")]
        return "tree:" + hashlib.sha256(json.dumps(entries, ensure_ascii=True).encode()).hexdigest()
    if path.exists():
        raise BackupError(f"cannot verify a non-regular restore part at {path}")
    return ""


def _restore_parts(root: Path, names: list[str]) -> dict[str, str]:
    return {name: _fingerprint(root / name) for name in names}


def _record_restore(receipt: Path, plan: dict[str, Any]) -> None:
    atomic_write(receipt, json.dumps(plan, ensure_ascii=True) + "\n", mode=0o600)
    if os.name != "nt":
        fd = os.open(receipt.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _restore(backup_root: Path, name: str, data_root: Path, *,
             save_safety: bool = False) -> tuple[dict[str, Any], Archive | None]:
    if not hasattr(tarfile, "data_filter"):
        raise BackupError(NO_FILTER)
    check_roots(data_root, backup_root)
    data_root, backup_root = data_root.resolve(), backup_root.resolve()
    if not data_root.is_dir():
        if save_safety:
            raise BackupError(f"data root does not exist: {data_root}")
        report = verify(backup_root, name)
        if not report["ok"]:
            raise BackupError("; ".join(report["problems"]))
        data_root.mkdir(parents=True, exist_ok=True)
    receipt = _restore_receipt(data_root)
    with acquire_flock(lock_path(receipt)):
        plan = _read_restore(receipt)
        matching = plan and plan["archive"] == name and plan["backups"] == str(backup_root)
        if plan and plan["phase"] == "active":
            if not matching or save_safety and not plan["safety"]:
                raise BackupError(f"restore of {plan['archive']} is incomplete; retry that restore first")
            return _resume_restore(backup_root, data_root, receipt, plan)
        if matching and plan and (not save_safety or plan["safety"]):
            names = set(plan["result_parts"]) | {p.name for p in data_root.iterdir() if not _is_excluded_live_entry(p)}
            current = _restore_parts(data_root, sorted(names))
            if current == plan["result_parts"]:
                _verified_restore_archive(backup_root, plan)
                _discard_restore_work(data_root, receipt, plan)
                return plan["report"], _restore_safety(backup_root, plan)
        return _stage_restore(backup_root, name, data_root, receipt, save_safety)


def _restore_safety(backup_root: Path, plan: dict[str, Any]) -> Archive | None:
    name = plan["safety"]
    if not name:
        return None
    archive = find(backup_root, name)
    if archive is None or archive.sha256 != plan["safety_sha256"] or not verify(backup_root, name)["ok"]:
        raise BackupError(f"the safety archive {name} is missing or changed")
    return archive


def _verified_restore_archive(backup_root: Path, plan: dict[str, Any]) -> None:
    report = verify(backup_root, plan["archive"])
    if not report["ok"] or report["sha256"] != plan["archive_sha256"]:
        raise BackupError(f"the archive {plan['archive']} has changed since the restore was recorded")


def _stage_restore(backup_root: Path, name: str, data_root: Path, receipt: Path,
                   save_safety: bool) -> tuple[dict[str, Any], Archive | None]:
    report = verify(backup_root, name)
    if not report["ok"]:
        raise BackupError("; ".join(report["problems"]))
    archive = find(backup_root, name)
    assert archive is not None and archive.path is not None

    # A restore only renames live entries. shutil.move can copy, then fail
    # partway through deleting an open or read-only Windows directory.
    # Stage on the data volume even if SP_BACKUP_ROOT is on another disk.
    if save_safety and not data_root.is_dir():
        raise BackupError(f"data root does not exist: {data_root}")
    data_root.mkdir(parents=True, exist_ok=True)
    work = backup_root if backup_root.stat().st_dev == data_root.stat().st_dev else data_root
    prefix = _RESTORE_WORK_PREFIX if work == data_root else "sp-"
    staged = Path(tempfile.mkdtemp(prefix=f"{prefix}restore-", dir=work))
    try:
        source = _extract(archive.path, staged)
        if _sha256(archive.path) != report["sha256"]:
            raise BackupError(f"the archive {name} changed while it was being opened")
        if (source / "messages.csv").is_file() or (source / "messages-archive").is_dir():
            messagedb.initialize(source)
        if (source / messagedb.NAME).is_file():
            try:
                messagedb.check_snapshot(source)
            except (sqlite3.Error, messagedb.LedgerDamaged, OSError) as exc:
                raise BackupError(f"cannot restore {messagedb.NAME}: {exc}") from exc
            (source / messagedb.RESTORE_LOCK).touch(exist_ok=True)
    except BaseException:
        shutil.rmtree(staged, ignore_errors=True)   # nothing of the data was touched
        raise

    source_names = [p.name for p in sorted(source.iterdir(), key=lambda p: p.name == messagedb.NAME)
                    if p.name not in (messagedb.RESTORE_LOCK, messagedb.RESTORE_GATE_LOCK) and not _is_restore_control(p.name)]
    aside = Path(tempfile.mkdtemp(prefix=f"{prefix}replaced-", dir=work))
    published = False
    try:
        if save_safety and data_root.is_dir():
            from . import taskreview

            try:
                with taskreview.acquire_task_domain_lock(data_root):
                    taskreview.resume_task_ops_root(data_root)
            except OSError as exc:
                log.warning("task_ops replay before restore safety archive skipped: %s", exc)
        with _restore_handles(data_root, source_names) as open_replacement:
            safety = create(data_root, backup_root, kind="manual", label=f"before restoring {name}", whole=True) if save_safety else None
            if safety:
                safety = set_pinned(backup_root, safety.name, True)
                if not verify(backup_root, safety.name)["ok"]:
                    raise BackupError(f"could not verify the safety archive {safety.name}")
            live = [p.name for p in data_root.iterdir() if not _is_excluded_live_entry(p)]
            plan = {"version": 1, "phase": "active", "archive": name, "archive_sha256": report["sha256"],
                    "backups": str(backup_root), "safety": safety.name if safety else "",
                    "safety_sha256": safety.sha256 if safety else "", "work_in_data": work == data_root,
                    "staged": staged.name, "source": list(source.relative_to(staged).parts), "aside": aside.name,
                    "old": _restore_parts(data_root, live), "incoming": _restore_parts(source, source_names)}
            for folder in (staged, aside):
                atomic_write(folder / _ACTIVE_RESTORE, receipt.name, mode=0o600)
            _record_restore(receipt, plan)
            published = True
            return _finish_restore(data_root, receipt, plan, source, staged, aside, open_replacement, safety)
    except BaseException:
        current = _read_restore(receipt)
        if not published and (not current or current["phase"] != "active"):
            shutil.rmtree(staged, ignore_errors=True)
            shutil.rmtree(aside, ignore_errors=True)
        raise


@contextmanager
def _restore_handles(data_root: Path, incoming: list[str]):
    from . import msgledger

    with ExitStack() as held:
        open_replacement = held.enter_context(messagedb.restoring(data_root))
        if (data_root / messagedb.NAME).exists() or (data_root / messagedb.RESTORE_LOCK).exists():
            held.enter_context(msgledger.hook_restore_lock(data_root, timeout=None, exclusive=True))
        ledgers = _ledger_names([*data_root.iterdir(), *map(Path, incoming)])
        for ledger in sorted(ledgers):
            try:
                held.enter_context(acquire_flock(lock_path(data_root / ledger), timeout_s=0))
            except OSError as exc:
                raise BackupError(f"could not lock {ledger} for restore: {exc}") from exc
        if _ledger_names(list(data_root.iterdir())) - ledgers:
            raise BackupError("a ledger appeared while preparing the restore; try again")
        yield open_replacement


def _restore_name(name: str) -> str:
    if not isinstance(name, str) or not name or name in (".", "..") or Path(name).name != name:
        raise BackupError("restore receipt contains an invalid path")
    return name


def _restore_work_dirs(data_root: Path, plan: dict[str, Any]) -> tuple[Path, Path]:
    work = data_root if plan["work_in_data"] else Path(plan["backups"])
    prefix = _RESTORE_WORK_PREFIX if plan["work_in_data"] else "sp-"
    staged, aside = (work / _restore_name(plan[key]) for key in ("staged", "aside"))
    if (not staged.name.startswith(f"{prefix}restore-") or not aside.name.startswith(f"{prefix}replaced-")
            or staged.is_symlink() or aside.is_symlink()):
        raise BackupError("the restore receipt names invalid working folders")
    return staged, aside


def _discard_restore_work(data_root: Path, receipt: Path, plan: dict[str, Any]) -> None:
    for folder in _restore_work_dirs(data_root, plan):
        try:
            token = folder / _ACTIVE_RESTORE
            if not token.is_symlink() and token.read_text(encoding="utf-8") == receipt.name:
                shutil.rmtree(folder)
        except FileNotFoundError:
            pass
        except (OSError, UnicodeError):
            log.warning("could not clean up a completed restore's working directory")


def _resume_restore(backup_root: Path, data_root: Path, receipt: Path,
                    plan: dict[str, Any]) -> tuple[dict[str, Any], Archive | None]:
    _verified_restore_archive(backup_root, plan)
    safety = _restore_safety(backup_root, plan)
    staged, aside = _restore_work_dirs(data_root, plan)
    source = staged.joinpath(*map(_restore_name, plan["source"]))
    if (any(not p.is_dir() or p.is_symlink() for p in (staged, source, aside))
            or not source.resolve().is_relative_to(staged.resolve())):
        raise BackupError(f"the restore receipt at {receipt} has invalid or missing working folders")
    with _restore_handles(data_root, list(plan["old"]) + list(plan["incoming"])) as open_replacement:
        return _finish_restore(data_root, receipt, plan, source, staged, aside, open_replacement, safety, recovering=True)


def _finish_restore(data_root: Path, receipt: Path, plan: dict[str, Any], source: Path, staged: Path, aside: Path,
                    open_replacement, safety: Archive | None, *, recovering: bool = False
                    ) -> tuple[dict[str, Any], Archive | None]:
    name = plan["archive"]
    prefix = _RESTORE_WORK_PREFIX if plan["work_in_data"] else "sp-"
    work = aside.parent
    old = {_restore_name(piece): stamp for piece, stamp in plan["old"].items()}
    incoming = {_restore_name(piece): stamp for piece, stamp in plan["incoming"].items()}
    if (any(_is_excluded_recorded_part(piece, stamp) for piece, stamp in old.items())
            or messagedb.RESTORE_LOCK in incoming or messagedb.RESTORE_GATE_LOCK in incoming):
        raise BackupError(f"the restore receipt at {receipt} lists excluded entries")
    out: list[str] = []      # what left the data root, in order
    came: list[str] = []     # what arrived in it
    try:
        for piece, stamp in old.items():
            child, stored = data_root / piece, aside / piece
            if recorded := _fingerprint(stored):
                if recorded != stamp:
                    raise BackupError(f"the original restore part changed at {stored}")
            else:
                if _fingerprint(child) != stamp:
                    raise BackupError(f"the original restore part changed at {child}")
                child.rename(stored)
            out.append(piece)
        ready = source / messagedb.RESTORE_LOCK
        for piece, stamp in incoming.items():
            child, here = source / piece, data_root / piece
            staged_stamp = _fingerprint(child)
            if not staged_stamp:
                if _fingerprint(here) != stamp:
                    raise BackupError(f"the installed restore part changed at {here}")
                came.append(piece)
                continue
            if staged_stamp != stamp:
                raise BackupError(f"the prepared restore part changed at {child}")
            if here.exists() or here.is_symlink():
                if _is_excluded_live_entry(here):
                    # A kept entry (e.g. a real store folder or an archive from before it was excluded):
                    # the machine's own copy wins.
                    continue
                # Written into the data root after it was emptied — a hook
                # or an MCP write in the gap. Skipping it would drop the
                # archive's copy and still report success.
                raise BackupError(f"{piece} was written into the data root while the restore ran")
            child.rename(here)
            came.append(piece)
        for piece in old.keys() - incoming.keys():
            if _fingerprint(data_root / piece):
                raise BackupError(f"{piece} was written into the data root while the restore ran")
        # A first-time install admits hooks only once live WAL handles are
        # ready. On failure, close those handles before rolling back on Windows.
        with open_replacement():
            if ready.exists() and not (data_root / ready.name).exists():
                ready.rename(data_root / ready.name)
                came.append(ready.name)
    except Exception as exc:
        if recovering:
            raise BackupError(f"restore of {name} is paused: {exc}. The working copies are at {staged} and {aside}.") from exc
        # Back to how it was: the new pieces out again, the old ones in.
        back = True
        for piece in reversed(came):
            try:
                (data_root / piece).rename(source / piece)
            except OSError:
                back = False
        arrived: Path | None = None
        saved_arrivals = False
        for piece in reversed(out):
            try:
                target = data_root / piece
                if target.exists() or target.is_symlink():
                    # Something was written here in the gap. Moving the old
                    # piece onto it would nest one inside the other; keep
                    # the newcomer beside the archives instead.
                    if arrived is None:
                        arrived = Path(tempfile.mkdtemp(prefix=f"{prefix}arrived-", dir=work))
                    target.rename(arrived / piece)
                    saved_arrivals = True
                (aside / piece).rename(target)
            except OSError:
                back = False
        log.error("restore of %s failed during the swap", name)
        if back:
            try:
                receipt.unlink(missing_ok=True)
                (staged / _ACTIVE_RESTORE).unlink(missing_ok=True)
                (aside / _ACTIVE_RESTORE).unlink(missing_ok=True)
                aside.rmdir()             # empty again: everything went back
            except OSError:
                pass
        raise BackupError(
            f"could not put {name} in place: {exc}. "
            + ("The data is as it was before." if back
               else f"Not everything could be put back: what was there is in {aside}.")
            + (f" What was written during the restore is in {arrived}." if saved_arrivals else "")
            + f" The restored copy is in {staged}."
        ) from exc
    moved = len(came)
    files, total, _ = source_stats(data_root)
    report = {"name": name, "entries": moved, "files": files, "bytes": total}
    plan.update(phase="done", report=report, result_parts=_restore_parts(data_root, sorted(set(old) | set(incoming))))
    _record_restore(receipt, plan)
    _discard_restore_work(data_root, receipt, plan)
    log.warning("restored %s into %s — %d files", name, data_root, files)
    return report, safety


# ---------------------------------------------------------------------------
# Showing the operator where they are
# ---------------------------------------------------------------------------


def reveal(path: Path) -> tuple[bool, str]:
    """Open a folder — or the folder holding a file — in the file manager.

    A web page cannot open a local directory, so the server does it. Returns
    (opened, why) rather than raising, and never waits on the process: a file
    manager runs for as long as it is left open.
    """
    target = path if path.is_dir() else path.parent
    if not target.exists():
        return False, f"{target} does not exist"

    if sys.platform == "darwin":
        # -R selects the file in Finder instead of opening the folder blind.
        argv = ["open", "-R", str(path)] if path.is_file() else ["open", str(target)]
    elif sys.platform.startswith("win"):
        argv = (["explorer", f"/select,{path}"] if path.is_file()
                else ["explorer", str(target)])
    elif shutil.which("xdg-open") is None:
        return False, "xdg-open is not installed"
    else:
        # No portable way to select a file, so open the folder it is in.
        argv = ["xdg-open", str(target)]

    try:
        subprocess.Popen(
            argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except (OSError, ValueError) as exc:
        return False, f"could not run {argv[0]}: {exc}"
    return True, str(target)


# ---------------------------------------------------------------------------
# The schedule
# ---------------------------------------------------------------------------


def due_now(data_root: Path, backup_root: Path, now: datetime, every_hours: int) -> tuple[bool, str, list[Archive]]:
    """``due`` for the scheduler, asked every few minutes: the clock first,
    and the walk of the data root (``source_stats`` — every file of every
    chat) only once the interval has passed. With the interval at six hours,
    71 of 72 walks answered a question the clock had already closed."""
    archives = list_archives(backup_root)
    ready, why = due(archives, now, every_hours, 0.0)
    if ready and archives:
        _, _, mtime = source_stats(data_root)
        ready, why = due(archives, now, every_hours, mtime)
    return ready, why, archives


def due(
    archives: list[Archive], now: datetime, every_hours: int, source_mtime: float,
) -> tuple[bool, str]:
    """Should the scheduler take one now? Returns (yes/no, why).

    Two gates, both of which have to open. The clock says the interval has
    passed; the data says something actually changed since the last archive.
    Without the second gate an idle week produces seven identical archives
    and pushes the real history off the bottom of the ladder.
    """
    if every_hours <= 0:
        return False, "automatic backups are off"
    autos = [a for a in archives if a.kind == "auto"]
    if not autos:
        return True, "no automatic backup yet"
    last = max(autos, key=lambda a: a.at)
    waited = now - last.at
    if waited < timedelta(hours=every_hours):
        left = timedelta(hours=every_hours) - waited
        return False, f"next in {int(left.total_seconds() // 60)} min"
    if last.source_mtime and source_mtime and source_mtime <= last.source_mtime:
        return False, "nothing has changed since the last backup"
    return True, f"{int(waited.total_seconds() // 3600)}h since the last one"
