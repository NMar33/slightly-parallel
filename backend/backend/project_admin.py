"""Removing a project — two different verbs.

*Disconnect* stops observing: the registry row, the capture hooks, the
OpenCode plugin, the fenced ``AGENTS.md`` block and the ``CLAUDE.md`` bridge
line go; the project's files are otherwise untouched and its data stays
(a project exists in Slightly Parallel by its data, not by its registration).

*Delete data* is the destructive one, so it archives instead of erasing:
``projects/<code>/`` and every row of the project in every ledger — with
their detail documents — move to ``<data_root>/.trash/<code>-<stamp>/``,
preserving relative paths, so one bad click is recoverable by moving the
folder back. Sprints spanning several projects only lose the membership.

Every folder and file goes to the trash by one ``os.rename`` (the trash is
inside the data root, so on its volume), never ``shutil.move``: its
fallback copies, then deletes, and a delete that stops partway (Windows, a
handle open inside the folder) leaves the live project half deleted behind
a full copy in the trash (tk_dc394600). The renames come first, before any
ledger row moves; the first that fails puts back what was moved, newest
first, and the delete is refused in one line naming the path and the state
(``DeleteRefused``), as the backup restore's swap does.
"""

from __future__ import annotations

import csv
import errno
import hashlib
import io
import json
import logging
import os
import re
import shutil
import stat
from collections import Counter
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from typing import Any, NoReturn

from . import chatstore
from .integration_text import remove_bridge
from .csvio import read_rows, rewrite_rows
from .db import ViewStore
from .docs_md import resolve_under
from .entities import (
    AGENT_LINK_COLUMNS, CALENDAR_ENTRY_COLUMNS, DOC_COLUMNS, DOC_ITEM_COLUMNS,
    DOC_VERSION_COLUMNS, ENTITIES, MILESTONE_COLUMNS, MILESTONE_TASK_COLUMNS,
    STORY_IMAGE_COLUMNS, STORY_REQUEST_COLUMNS, TASK_EVENT_COLUMNS, TASK_EVIDENCE_COLUMNS,
    TASK_LINK_COLUMNS, TASK_NOTE_COLUMNS,
)
from .file_safety import DURABLE, atomic_write, write_in_place
from .keeplib import VERSIONS_DIR

_SCAN_COLUMNS = (
    "id", "created_date", "created_time", "project", "agent_id",
    "l1", "files_n", "lines_add", "lines_del", "decisions_n",
    "scope", "md_ref",
)
TRASH_DIR = ".trash"
_DELETE_COMPLETE = ".delete-complete.json"
log = logging.getLogger(__name__)
_DELETE_PROGRESS: ContextVar[tuple[Path, dict[str, Any]] | None] = ContextVar("delete_progress", default=None)
_MESSAGE_STEP = "sqlite:messages"


# ---------------------------------------------------------------------------
# Disconnect helpers (file edits in the project folder)
# ---------------------------------------------------------------------------

def remove_block(existing: str, begin: str, end: str) -> tuple[str, str]:
    """Strip the fenced block; returns (new_text, action)."""
    if begin not in existing or end not in existing:
        return existing, "unchanged"
    start = existing.index(begin)
    stop = existing.index(end) + len(end)
    before, after = existing[:start].rstrip("\n"), existing[stop:].lstrip("\n")
    if before and after:
        new = before + "\n\n" + after
    else:
        new = before + after
    if new and not new.endswith("\n"):
        new += "\n"
    return new, "removed"


def strip_claude_bridge(path: Path) -> str:
    """Keep every pre-existing CLAUDE.md, including an empty file or a link."""
    try:
        before = path.read_bytes().decode()
    except FileNotFoundError:
        return "absent"
    except (OSError, UnicodeDecodeError):
        return "unreadable"
    after, action = remove_bridge(before)
    if after == before:
        return action
    try:
        if action == "deleted" and not path.is_symlink():
            path.unlink()
            return action
        write_in_place(path, after.encode())
    except OSError:
        return "unwritable"
    return "removed" if action == "deleted" else action


def strip_file(path: Path, transform) -> str:
    """Apply ``transform(text) -> (new, action)``; delete the file when it ends
    up blank (Setup created it, so nothing of the user's is lost)."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return "absent"
    new, action = transform(text)
    if action == "unchanged":
        return action
    try:
        if not new.strip():
            path.unlink()
            return "deleted"
        write_in_place(path, new)  # the operator's own file: never half written, links kept
    except (OSError, UnicodeDecodeError):
        return "unwritable"
    return action


# ---------------------------------------------------------------------------
# Delete data (archive to trash)
# ---------------------------------------------------------------------------

def trash_stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def _volume(path: Path) -> int:
    return os.lstat(path).st_dev


def _rename(src: Path, dst: Path) -> None:
    """One rename into the trash; raises ``OSError`` and moves nothing when
    it cannot. Never a copy: the trash is on the data root's volume, and a
    path that is not (a mount inside the data root) is refused, not copied."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if _volume(src) != _volume(dst.parent):
        raise OSError(errno.EXDEV, "it is on another volume than the trash", str(src))
    if dst.exists() or dst.is_symlink():
        raise FileExistsError(errno.EEXIST, "the trash holds that path already", str(dst))
    os.rename(src, dst)


def archive_file(data_root: Path, trash: Path, rel: str) -> bool:
    """A file that arrived after the delete's renames (a row written in
    between): one rename, or it stays whole where it is."""
    src = resolve_under(data_root, rel)
    if src is None or not src.exists():
        return False
    try:
        _rename(src, trash / rel)
    except OSError:
        return False
    return True


def split_rows(
    data_root: Path, trash: Path, csv_name: str, columns: tuple[str, ...],
    belongs, on_removed=None,
) -> int:
    """Move rows where ``belongs(row)`` into ``trash/<csv_name>``; return count."""
    csv_path = data_root / csv_name
    archived_path = trash / csv_name
    removed: list[dict[str, str]] = []

    def mutate(rows: list[dict[str, str]]) -> bool:
        keep = []
        for r in rows:
            (removed if belongs(r) else keep).append(r)
        if not removed:
            return False
        _expect_delete_state(csv_name, rows)
        # Into the trash first: a write that fails there raises before the
        # ledger is rewritten, so a row is never in neither place.
        _archive_rows(archived_path, columns, removed)
        _allow_delete_state(csv_name, keep)
        rows[:] = keep
        return True

    if csv_path.exists():
        rewrite_rows(csv_path, columns, mutate)
    archived = read_rows(archived_path)
    for row in archived:
        # Recover the owners of side records even when their live rows
        # were removed before the process stopped.
        if belongs(row) and on_removed is not None:
            on_removed(row)
    return len(archived)


_EXPLICIT_LEDGER_PK: dict[str, str] = {
    "task_events.csv": "event_id",
    "task_handover_items.csv": "event_id",
    "control_center_batches.csv": "event_id",
    "task_entries.csv": "entry_id",
    "task_item_comments.csv": "comment_id",
}


def _primary_key_column(csv_name: str, columns: tuple[str, ...]) -> str:
    """Authoritative row primary-key column for ``csv_name`` (never a foreign key)."""
    explicit = _EXPLICIT_LEDGER_PK.get(csv_name)
    if explicit is not None:
        return explicit if (not columns or explicit in columns) else ""
    for candidate in ("id", "event_id"):
        if candidate in columns:
            return candidate
    return ""


def _row_exact_key(row: dict[str, str]) -> tuple[tuple[str, str], ...]:
    return tuple(sorted((name, value) for name, value in row.items() if name and value))


def check_archive_conflicts(
    data_root: Path,
    trash: Path,
    plan: list[tuple[str, tuple[str, ...], Any]],
) -> None:
    """Validate before the first write that archiving ``plan`` into ``trash`` has no primary-key conflicts."""
    for csv_name, columns, belongs in plan:
        live_path = data_root / csv_name
        if not live_path.is_file():
            continue
        live_rows = [r for r in read_rows(live_path) if belongs(r)]
        if not live_rows:
            continue
        pk_col = _primary_key_column(csv_name, columns)
        if not pk_col:
            continue
        archived_path = trash / csv_name
        existing_archived = read_rows(archived_path) if archived_path.is_file() else []
        by_id: dict[str, tuple[tuple[str, str], ...]] = {}
        for arch_row in existing_archived:
            rid = str(arch_row.get(pk_col) or "")
            if rid:
                by_id[rid] = _row_exact_key(arch_row)
        for row in live_rows:
            rid = str(row.get(pk_col) or "")
            if not rid:
                continue
            exact = _row_exact_key(row)
            prev = by_id.get(rid)
            if prev is not None and prev != exact:
                raise DeleteRefused(
                    409,
                    f"{csv_name}: {rid} changed after it was copied to {trash}; the current row is still live.",
                )
            by_id[rid] = exact


def _archive_rows(path: Path, columns: tuple[str, ...], records: list[dict[str, str]]) -> None:
    _copy_missing_rows(path, columns, records, reject_conflicts=True)


def _copy_missing_rows(path: Path, columns: tuple[str, ...], records: list[dict[str, str]],
                       *, reject_conflicts: bool) -> int:
    if not records:
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)

    pk_col = _primary_key_column(path.name, columns)

    def identity(row: dict[str, str]) -> str:
        return str(row.get(pk_col) or "") if pk_col else ""

    missing: list[dict[str, str]] = []

    def add_missing(rows: list[dict[str, str]]) -> bool:
        archived = Counter(_row_exact_key(row) for row in rows)
        by_id = {identity(row): row for row in rows if identity(row)}
        for row in records:
            rid = identity(row)
            exact = _row_exact_key(row)
            if rid:
                previous = by_id.get(rid)
                if previous is not None:
                    if reject_conflicts and _row_exact_key(previous) != exact:
                        raise DeleteRefused(409, f"{path.name}: {rid} changed after it was copied to {path.parent}; "
                                            "the current row is still live.")
                    continue
                by_id[rid] = row
            elif archived[exact]:
                archived[exact] -= 1
                continue
            missing.append(row)
        rows.extend(missing)
        return bool(missing)

    rewrite_rows(path, columns, add_missing)
    return len(missing)


def _header(path: Path) -> tuple[str, ...]:
    import csv as _csv
    try:
        with open(path, encoding="utf-8-sig", newline="") as fh:
            return tuple(c.strip() for c in next(_csv.reader(fh), []))
    except (OSError, UnicodeDecodeError):
        return ()


def _archive_folder(data_root: Path, trash: Path, rel: str) -> bool:
    """``archive_file`` for a folder."""
    src = data_root / rel
    if not src.is_dir():
        return False
    try:
        _rename(src, trash / rel)
    except OSError:
        return False
    return True


class DeleteRefused(Exception):
    """A rename into the trash failed: the delete stopped and put back what
    it had moved. 409 when everything is back in place, 500 when not."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


class _Renames:
    """The first phase of a delete: every folder and file of the project,
    each by one rename into the trash. The first that fails puts the others
    back, newest first, and raises ``DeleteRefused``."""

    def __init__(self, trash: Path, code: str) -> None:
        self.trash = trash
        self.code = code
        self.done: list[tuple[Path, Path, str]] = []   # (where it was, where it is, rel)

    def move(self, src: Path | None, rel: str) -> bool:
        if src is None or not (src.exists() or src.is_symlink()):
            return False
        dst = self.trash / rel
        try:
            _rename(src, dst)
        except BaseException as e:
            # Any exception, KeyboardInterrupt too: a rename that went
            # through is recorded first, so the rollback puts it back.
            if not (src.exists() or src.is_symlink()) and (dst.exists() or dst.is_symlink()):
                self.done.append((src, dst, rel))
            if isinstance(e, OSError):
                self.refuse(rel, e.strerror or str(e))
            raise
        self.done.append((src, dst, rel))
        return True

    def back(self) -> list[tuple[Path, Path, str]]:
        """Put back what moved, newest first; returns what could not go back."""
        left = []
        for src, dst, rel in reversed(self.done):
            try:
                if src.exists() or src.is_symlink():
                    # Something was written there since: never rename over it.
                    raise FileExistsError(errno.EEXIST, "written again since", str(src))
                os.rename(dst, src)
            except OSError:
                left.append((src, dst, rel))
        self.done = []
        if not left:
            for folder, _dirs, _files in os.walk(self.trash, topdown=False):
                try:
                    os.rmdir(folder)   # only the empty folders the delete made
                except OSError:
                    pass
        return left

    def refuse(self, rel: str, reason: str) -> NoReturn:
        left = self.back()
        head = f"Delete of {self.code} refused: {rel} could not move to the trash ({reason})"
        if not left:
            raise DeleteRefused(409, f"{head}; nothing deleted, everything is where it was. "
                                     "Close what holds it open (a running agent) and try again.")
        where = "; ".join(f"{r} is at {d}" for _s, d, r in left)
        raise DeleteRefused(500, f"{head}, and {len(left)} of what had moved could not be put back: "
                                 f"{where}. Move those back by hand; everything else is where it was.")


def _rename_all(data_root: Path, code: str, r: _Renames) -> dict[str, int]:
    """Every folder and file the delete takes, renamed into the trash in the
    order the ledgers name them, before any ledger row moves. Returns the
    counts by kind (the keys of the delete's ``moved``)."""
    counts: dict[str, int] = {}

    def bump(key: str) -> None:
        counts[key] = counts.get(key, 0) + 1

    def is_project(row: dict[str, str]) -> bool:
        return str(row.get("project") or "") == code

    def doc(row: dict[str, str], key: str = "detail_docs", col: str = "md_ref") -> None:
        rel = str(row.get(col) or "")
        if r.move(resolve_under(data_root, rel), rel):
            bump(key)

    def versions(row: dict[str, str]) -> None:
        rid = str(row.get("id") or "")
        if not rid:
            return
        for rel in (f"{VERSIONS_DIR}/{rid}.md", f"{VERSIONS_DIR}/{rid}"):
            if r.move(data_root / rel, rel):
                bump("kept_versions")

    def folder(rel: str, key: str) -> None:
        if (data_root / rel).is_dir() and r.move(data_root / rel, rel):
            bump(key)

    from . import msgarchive
    copy = Path("message-exports") / msgarchive.export_filename(code)
    r.move(data_root / copy, copy.as_posix())
    if r.move(data_root / "projects" / code, f"projects/{code}"):
        bump("projects_folder")
    for row in read_rows(data_root / "scans.csv"):
        if is_project(row):
            doc(row)
    owned: dict[str, set[str]] = {}
    for ent in ENTITIES.values():
        if ent.name == "sprint":
            continue
        for row in read_rows(data_root / ent.csv):
            if is_project(row):
                owned.setdefault(ent.name, set()).add(str(row.get("id") or ""))
                doc(row)
                versions(row)
    tasks = sorted(owned.get("task", set()) - {""})
    for tid in tasks:
        folder(f"task_evidence/{tid}", "task_evidence_folders")
    for tid in tasks:
        folder(f"task_story/{tid}", "task_story_folders")
    for tid in tasks:
        folder(f"write_requests/task_ops/{tid}", "task_ops_folders")
    for row in read_rows(data_root / "story_images.csv"):
        if is_project(row):
            doc(row, "story_image_files", "path")
    for row in read_rows(data_root / ENTITIES["sprint"].csv):
        members = [p.strip() for p in str(row.get("projects") or "").split(",") if p.strip()]
        if members and set(members) == {code}:
            doc(row)
            versions(row)
    cards = sorted(owned.get("publish", set()) - {""})
    notes = sorted(owned.get("note", set()) - {""})
    eps = sorted(owned.get("entrypoint", set()) - {""})
    for rel in ([f"note_details/{i}" for i in notes] + [f"note_images/{i}" for i in notes]
                + [f"entrypoint_shots/{i}" for i in eps] + [f"publish_images/{i}" for i in cards]
                + [f"publish_files/{i}" for i in cards] + [f"publish_context/{i}" for i in cards]):
        folder(rel, "side_folders")
    return counts


def _side_ledger_plan(data_root: Path, trash: Path, code: str, owned: dict[str, set[str]],
                      task_ids: set[str]) -> list[tuple[str, Any]]:
    notes = owned.get("note", set())
    eps = owned.get("entrypoint", set())
    cards = owned.get("publish", set())

    def project_ids(name: str) -> set[str]:
        return {str(r.get("id") or "") for folder in (data_root, trash) for r in read_rows(folder / name)
                if str(r.get("project") or "") == code}

    publish_docs = project_ids("publish_docs.csv")
    cores = project_ids("cores.csv")
    is_project = lambda r: str(r.get("project") or "") == code  # noqa: E731

    def by(key: str, ids: set[str]):
        return lambda r: str(r.get(key) or "") in ids

    return [
        ("note_versions.csv", by("note_id", notes)),
        ("note_images.csv", by("note_id", notes)),
        ("note_marks.csv", by("note_id", notes)),
        ("note_comments.csv", by("note_id", notes)),
        ("notes-delivery/subscriptions.csv", by("note_id", notes)),
        ("notes-delivery/dispatches.csv", by("note_id", notes)),
        ("entrypoint_ways.csv", by("entrypoint_id", eps)),
        ("entrypoint_stops.csv", by("entrypoint_id", eps)),
        ("entrypoint_shots.csv", by("entrypoint_id", eps)),
        ("entrypoint_versions.csv", by("entrypoint_id", eps)),
        ("entrypoint_names.csv", by("entrypoint_id", eps)),
        ("task_topics.csv", lambda r: str(r.get("task_id") or "") in task_ids
         or str(r.get("entrypoint_id") or "") in eps),
        ("entrypoint_commands.csv", is_project),
        ("entrypoint_asks.csv", is_project),
        ("publish_docs.csv", is_project),
        ("publish_versions.csv", by("doc_id", publish_docs)),
        ("publish_items.csv", lambda r: str(r.get("doc_id") or "") in publish_docs
         or str(r.get("card_id") or "") in cards),
        ("publish_attachments.csv", by("card_id", cards)),
        ("publish_sources.csv", by("card_id", cards)),
        ("publish_writes.csv", by("card_id", cards)),
        ("cores.csv", is_project),
        ("core_notes.csv", by("core_id", cores)),
        ("core_links.csv", by("core_id", cores)),
        ("core_events.csv", by("core_id", cores)),
        ("commit_links.csv", by("task_id", task_ids)),
        ("carry_briefs.csv", is_project),
        ("task_titles.csv", by("task_id", task_ids)),
        ("task_agent_state.csv", by("task_id", task_ids)),
        ("task_assessments.csv", by("task_id", task_ids)),
        ("task_handover_items.csv", by("task_id", task_ids)),
        ("task_entries.csv", by("task_id", task_ids)),
        ("task_item_comments.csv", by("task_id", task_ids)),
        ("control_center_batches.csv", is_project),
        ("p_queue.csv", is_project),
        ("now.csv", is_project),
        ("next_tasks.csv", is_project),
    ]


def _sweep_side_ledgers(data_root: Path, trash: Path, code: str, owned: dict[str, set[str]],
                        task_ids: set[str], moved: dict[str, int]) -> None:
    """The ledgers that hang off a note, an entry point, a publish card or
    document, or a core, and the project's own rows of the newer ledgers,
    go with the project: left behind, a restored archive (the example
    project is built that way) lost every note's text and pictures, every
    topic's ways in and stops, and a deleted project's rows stayed on disk.
    The ledgers are read with their own header, so a column added later
    travels too."""
    notes = owned.get("note", set())
    eps = owned.get("entrypoint", set())
    cards = owned.get("publish", set())
    plan = _side_ledger_plan(data_root, trash, code, owned, task_ids)
    from . import msgledger
    if msgledger.ledger_path(data_root).exists():
        with msgledger.transaction(data_root) as db:
            records, state = _message_rows(db, code)
            _expect_delete_state(_MESSAGE_STEP, (records, state))
            if records:
                trash.mkdir(parents=True, exist_ok=True)
                # Preserve attempt and archive metadata for a later project restore.
                destination = trash / "messages.csv"
                # A failed or interrupted deletion may already have preserved a
                # batch here. Merge it by ID before removing the live rows.
                preserved = {}
                if destination.exists():
                    with destination.open(encoding="utf-8", newline="") as fh:
                        preserved = {row["id"]: row for row in csv.DictReader(fh, strict=True)}
                preserved.update((row["id"], row) for row in records)
                buf = io.StringIO(newline="")
                writer = csv.DictWriter(buf, fieldnames=list(records[0]))
                writer.writeheader()
                writer.writerows(preserved.values())
                atomic_write(destination, buf.getvalue(), mode=0o600)
                db.execute("DELETE FROM messages WHERE project=?", (code,))
                moved["messages"] = len(records)
            if state:
                metadata = dict(state)
                metadata["pending"] = metadata["pending"].hex()
                atomic_write(trash / "message-export-state.json", json.dumps(metadata), mode=0o600)
                db.execute("DELETE FROM csv_exports WHERE project=?", (code,))
            _allow_delete_state(_MESSAGE_STEP, ([], None))
    for name, belongs in plan:
        cols = _header(data_root / name)
        if not cols:
            continue
        n = split_rows(data_root, trash, name, cols, belongs)
        if n:
            moved[name.removesuffix(".csv")] = n
    folders = 0
    for rel in ([f"note_details/{i}" for i in sorted(notes)] + [f"note_images/{i}" for i in sorted(notes)]
                + [f"entrypoint_shots/{i}" for i in sorted(eps)] + [f"publish_images/{i}" for i in sorted(cards)]
                + [f"publish_files/{i}" for i in sorted(cards)] + [f"publish_context/{i}" for i in sorted(cards)]):
        if _archive_folder(data_root, trash, rel):
            folders += 1
    if folders:
        moved["side_folders"] = folders


class ProjectHeld(Exception):
    """Rule 1 of a project delete (tk_d1d25a4d, note nt_9de63b9e §5): the
    project holds the chat folder of an agent that is a member elsewhere."""

    def __init__(self, code: str, held: list[dict[str, Any]]) -> None:
        self.code = code
        self.held = held
        listed = ", ".join(f"{h['agent_id']} (also in {', '.join(h['also_in'])})" for h in held)
        first = held[0]
        self.detail = (
            f"Project {code} holds chats of agents that are members elsewhere: {listed}. "
            f"Move the chat of {first['agent_id']} to {first['also_in'][0]}? / "
            "Make them leave the other projects first?"
        )
        super().__init__(self.detail)


def memberships_unreadable() -> type[Exception]:
    from .memberships import LedgerUnreadable
    return LedgerUnreadable


def held_by_project(data_root: Path) -> dict[str, list[dict[str, Any]]]:
    """Per project, the agents whose chat folder is there and that joined
    other projects, each with those projects (rule 1 of a delete). One read
    of the ledger and one walk of the chats for every project; only the
    metas of agents the ledger names are read."""
    from . import membership_fold as mf
    from . import memberships
    rows, cut = memberships.read_ledger(data_root)
    named = {str(r.get("agent_id") or "") for r in rows} - {""}
    if not named:
        return {}
    existing = memberships.existing_codes(data_root)
    folders: dict[str, list[str]] = {}      # agent → the projects of its folders
    origins: dict[str, list[str]] = {}      # agent → the projects its metas name
    for proj, agent, folder in chatstore.iter_chats(data_root, has="meta.json"):
        if agent in named:
            folders.setdefault(agent, []).append(proj)
            origin = chatstore.project_of(folder)
            if origin not in origins.setdefault(agent, []):
                origins[agent].append(origin)
    out: dict[str, list[dict[str, Any]]] = {}
    for agent, projs in folders.items():
        fold = mf.fold([r for r in rows if r.get("agent_id") == agent], existing,
                       {agent: tuple(origins[agent])}, cut)
        for code in dict.fromkeys(projs):
            also = [c for c in fold.joined(agent) if c != code]
            if also:
                out.setdefault(code, []).append({"agent_id": agent, "also_in": also})
    return out


def held_elsewhere(data_root: Path, code: str) -> list[dict[str, Any]]:
    """``held_by_project`` for one project (the delete calls it under the
    ledger's lock)."""
    return held_by_project(data_root).get(code, [])


def members_from_elsewhere(data_root: Path, code: str) -> list[str]:
    """The agents that joined ``code`` from another origin."""
    from . import membership_fold as mf
    from . import memberships
    rows, cut = memberships.read_ledger(data_root)
    existing = memberships.existing_codes(data_root)
    out = []
    for agent in dict.fromkeys(str(r.get("agent_id") or "") for r in rows):
        if not agent:
            continue
        origins = tuple(dict.fromkeys(o for o, _f, _m in memberships.chats_on_disk(data_root, agent)))
        if code in origins:
            continue
        fold = mf.fold([r for r in rows if r.get("agent_id") == agent], existing, {agent: origins}, cut)
        if fold.home(agent) == code:
            raise DeleteRefused(409, f"{code} is the home of {agent}: move the home first")
        if code in fold.joined(agent):
            out.append(agent)
    return out


def delete_project_data(store: ViewStore, code: str) -> dict[str, Any]:
    """Archive everything the project owns; returns what moved and where.

    The membership ledger's lock is held from the check through the move to
    the trash (tk_d1d25a4d): a join of this project waits, then finds it
    gone; a join elsewhere by one of its chats either lands first, and the
    delete is refused, or finds the chat gone. Rule 1 refuses the delete
    while the project holds the chat of an agent that is a member elsewhere
    (``ProjectHeld``); rule 2 writes a ``leave`` for each member from
    elsewhere, value «project deleted». The ledger keeps its rows: a
    restored project re-joins nobody. A leave needs the project to exist,
    so the leaves come before the renames; a delete then refused
    (``DeleteRefused``) writes each of those agents a ``join`` back, value
    «project delete refused»; so does any other failure before the ledger
    phase, a 500 naming what is left in the trash (tk_12279f82). A failure
    after the renames, in the ledger
    phase, is a 500 naming the trash folder and what is where; the folder is
    marked unfinished, and the next delete of the project finishes into it
    rather than starting a second archive."""
    from . import membership_fold as mf
    from . import memberships
    data_root = store.data_root
    from . import backup, taskreview
    with backup.BUSY, memberships.locked(data_root), taskreview.acquire_task_domain_lock(data_root):
        try:
            previous = _unfinished(data_root, code)
        except (OSError, RuntimeError) as exc:
            raise DeleteRefused(500, _failed(code, exc, [], None, [], [], None, None)) from exc
        if previous is not None and (progress := _published_delete(previous, code)) is not None:
            return _finish_published_delete(store, code, previous, progress)
        taskreview.resume_task_ops_root(data_root, store=store)
        held = held_elsewhere(data_root, code)
        if held:
            raise ProjectHeld(code, held)
        _preflight_project_settings_slice(data_root, code)
        left: list[str] = []
        candidates = members_from_elsewhere(data_root, code)
        unfinished: Path | None = None
        trash: Path | None = None
        marker: Path | None = None
        made = False
        renames: _Renames | None = None
        try:
            for agent in candidates:
                memberships.write(data_root, agent, "leave", code, mf.DELETED, held=True)
                left.append(agent)
            # Then the files, all or nothing (DeleteRefused names a failure),
            # then the ledger rows.
            # A delete that stopped in its ledger phase is finished into its own
            # folder: one archive holds the whole project.
            unfinished = _unfinished(data_root, code)
            trash = unfinished or data_root / TRASH_DIR / f"{code}-{trash_stamp()}"
            made = not trash.exists()
            trash.mkdir(parents=True, exist_ok=True)
            marker = _marker(trash)
            marker.touch()
            renames = _Renames(trash, code)
            counts = _rename_all(data_root, code, renames)
            progress = _prepare_delete(data_root, code, counts)
            _write_delete_progress(marker, progress)
        except DeleteRefused as refused:
            if made and trash is not None and not trash.exists():
                _discard_marker(marker)
            _gone, missed, unsure = _give_back(data_root, code, candidates)
            if missed:
                refused.detail += f" {', '.join(missed)} left {code} and could not join it again."
            if unsure:
                refused.detail += f" {_unsure(code, unsure)}"
            if made and trash is not None and (trash.exists() or trash.is_symlink()) and unfinished is None:
                refused.detail = (refused.detail.replace("everything is where it was", "every file is where it was")
                                  + f" The trash folder it made could not be removed: {trash}.")
            if unfinished is not None:
                refused.detail += (f" An earlier delete of {code} stopped halfway: what it moved is "
                                   f"in {trash}.")
            refused.args = (refused.detail,)
            raise
        except BaseException as e:
            # Any other failure (tk_12279f82): what moved goes back, every
            # agent the ledger shows as left joins again (an append can
            # write its row and still raise), and the line says what is left
            # in the trash. Nothing written at all: the error goes on as it was.
            moved = renames is not None and bool(renames.done)
            back = renames.back() if renames is not None else []
            if renames is None and trash is not None and made:
                try:
                    trash.rmdir()   # the empty folder this delete made
                except OSError:
                    pass
            if made and trash is not None and not trash.exists():
                _discard_marker(marker)
            gone, missed, unsure = _give_back(data_root, code, candidates)
            kept = (trash if made and unfinished is None and trash is not None
                    and (trash.exists() or trash.is_symlink()) else None)
            if not isinstance(e, Exception) or not (gone or unsure or made or moved or unfinished is not None):
                raise
            raise DeleteRefused(500, _failed(code, e, back, kept, missed, unsure, unfinished, trash)) from e
        try:
            out = _finish_published_delete(store, code, trash, progress)
        except DeleteRefused:
            raise
        except Exception as e:  # noqa: BLE001 - the files are in the trash: say what is where
            moved = sorted(p.stem for p in trash.glob("*.csv"))
            why = " ".join(f"{type(e).__name__}: {e}".split())
            raise DeleteRefused(500, (
                f"Delete of {code} stopped after its files went to {trash}: moving its ledger rows "
                f"failed ({why}). Rows already in that folder: {', '.join(moved) or 'none'}; "
                f"the other rows of {code} are still live.")) from None
        _discard_marker(marker)
    if left:
        out["left"] = left
    return out


def _left_now(data_root: Path, code: str, agents: list[str]) -> list[str] | None:
    """Of ``agents``, those whose last ledger row for ``code`` is a leave,
    read back from the disk; None when the ledger cannot be read."""
    from . import memberships
    try:
        rows, _cut = memberships.read_ledger(data_root)
    except Exception:  # noqa: BLE001 - said as uncertain instead
        return None
    last: dict[str, str] = {}
    for r in rows:
        if str(r.get("project") or "") == code and r.get("agent_id") in agents:
            last[str(r.get("agent_id"))] = str(r.get("op") or "")
    return [a for a in agents if last.get(a) == "leave"]


def _give_back(data_root: Path, code: str, agents: list[str]) -> tuple[list[str], list[str], list[str]]:
    """Every agent the ledger shows as having left ``code`` joins it again;
    returns (those that had left, those still left after, those whose state
    could not be read). Read from the ledger, not from what the writes
    returned: an append can write its row and still raise."""
    gone = _left_now(data_root, code, agents)
    if gone is None:
        return [], [], list(agents)
    _rejoin(data_root, code, gone)
    after = _left_now(data_root, code, gone)
    if after is None:
        return gone, [], gone
    return gone, after, []


def _unsure(code: str, agents: list[str]) -> str:
    return (f"The membership ledger could not be read back: {', '.join(agents)} may have left {code}; "
            "check the agent card.")


def _failed(code: str, e: BaseException, back: list[tuple[Path, Path, str]], kept: Path | None,
            missed: list[str], unsure: list[str], unfinished: Path | None, trash: Path | None) -> str:
    """The line of a delete stopped before its ledger phase by an error
    other than a refused rename, from the state read back: what is left in
    the trash, who could not join again."""
    why = " ".join(f"{type(e).__name__}: {getattr(e, 'detail', None) or e}".split())
    head = f"Delete of {code} failed ({why})"
    if back:
        where = "; ".join(f"{r} is at {d}" for _s, d, r in back)
        line = (f"{head}, and {len(back)} of what had moved could not be put back: {where}. "
                "Move those back by hand.")
    elif kept is not None:
        line = (f"{head}; nothing deleted, but the trash folder it made could not be removed: {kept}. "
                f"{_holds(kept)}")
    else:
        line = f"{head}; nothing deleted, nothing of it is left in the trash."
    if missed:
        line += f" {', '.join(missed)} left {code} and could not join it again."
    if unsure:
        line += f" {_unsure(code, unsure)}"
    if not (missed or unsure):
        line += (" Everything else is where it was." if back or kept is not None
                 else " Everything is where it was.")
    if unfinished is not None:
        line += f" An earlier delete of {code} stopped halfway: what it moved is in {trash}."
    return line


def _holds(folder: Path, shown: int = 10) -> str:
    """What a trash folder holds, listed from the disk, never assumed: a
    walk error (``rglob`` would swallow it) is said, never taken for empty."""
    def fail(e: OSError) -> None:
        raise e

    try:
        files = []
        for top, dirs, names in os.walk(folder, onerror=fail):
            for name in names + [d for d in dirs if os.path.islink(os.path.join(top, d))]:
                files.append(Path(top, name).relative_to(folder).as_posix())
        files.sort()
    except OSError as e:
        return f"What it holds could not be listed ({e.strerror or e})."
    if not files:
        return "It holds no files."
    more = f" and {len(files) - shown} more" if len(files) > shown else ""
    return f"It holds {len(files)} file(s): {', '.join(files[:shown])}{more}."


def _marker(trash: Path) -> Path:
    """Beside the trash folder (inside, a restore would copy it back): the
    delete has begun and not finished."""
    return trash.with_name(trash.name + ".unfinished")


def _discard_marker(marker: Path | None) -> None:
    if marker is not None:
        try:
            marker.unlink(missing_ok=True)
        except OSError:
            pass  # Cleanup must not hide the delete outcome or interrupt rollback.


def _unfinished(data_root: Path, code: str) -> Path | None:
    """The trash folder of a delete of ``code`` that stopped in its ledger
    or file phase, the newest if several."""
    found = sorted(m for m in (data_root / TRASH_DIR).glob(f"{code}-*.unfinished")
                   if m.with_suffix("").is_dir()
                   and re.fullmatch(r"\d{8}-\d{6}", m.with_suffix("").name[len(code) + 1:]))
    return found[-1].with_suffix("") if found else None


def project_delete_pending(data_root: Path, code: str) -> bool:
    return chatstore.is_code(code) and _unfinished(data_root, code) is not None


def project_delete_result(data_root: Path, code: str) -> dict[str, Any] | None:
    if not chatstore.is_code(code):
        return None
    for folder in sorted((data_root / TRASH_DIR).glob(f"{code}-*"), reverse=True):
        if folder.is_symlink() or not re.fullmatch(r"\d{8}-\d{6}", folder.name[len(code) + 1:]):
            continue
        if report := _completed_delete(folder, code):
            return report
    return None


def _completed_delete(folder: Path, code: str) -> dict[str, Any] | None:
    receipt = folder / _DELETE_COMPLETE
    if receipt.is_symlink():
        return None
    try:
        report = json.loads(receipt.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(report, dict) and report.get("project") == code and isinstance(report.get("moved"), dict):
        return {**report, "trash": str(folder)}
    return None


def _root_identity(root: Path) -> str:
    stat = root.stat()
    return _row_digest((str(root.resolve()), stat.st_dev, stat.st_ino))


def _row_digest(rows: Any) -> str:
    data = json.dumps(rows, sort_keys=True, ensure_ascii=True, default=lambda value: value.hex()).encode()
    return hashlib.sha256(data).hexdigest()


def _write_delete_progress(marker: Path, progress: dict[str, Any]) -> None:
    atomic_write(marker, json.dumps(progress, ensure_ascii=True) + "\n", mode=0o600)


def _published_delete(trash: Path, code: str) -> dict[str, Any] | None:
    marker = _marker(trash)
    if marker.is_symlink() or trash.is_symlink():
        return None
    try:
        text = marker.read_text(encoding="utf-8")
        progress = json.loads(text) if text else None
    except (OSError, ValueError):
        return None
    if (not isinstance(progress, dict) or progress.get("version") != 1 or progress.get("project") != code
            or not isinstance(progress.get("counts"), dict) or not isinstance(progress.get("ledgers"), dict)
            or progress.get("root") != _root_identity(trash.parent.parent)):
        return None
    return progress


def _message_rows(db, code: str) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    rows = [dict(row) for row in db.execute("SELECT * FROM messages WHERE project=? ORDER BY id", (code,))]
    export = db.execute("SELECT * FROM csv_exports WHERE project=?", (code,)).fetchone()
    return rows, dict(export) if export else None


def _prepare_delete(data_root: Path, code: str, counts: dict[str, int]) -> dict[str, Any]:
    from . import msgledger

    from .donelib import DONE_CSV
    from .marklib import MARKS_CSV
    from .thinklib import THINK_CSV

    names = {
        "scans.csv", "task_events.csv", "task_links.csv", "task_notes.csv", "task_evidence.csv",
        "calendar_entries.csv", "agent_links.csv", "story_requests.csv", "docs.csv", "milestones.csv",
        "doc_items.csv", "doc_versions.csv", "milestone_tasks.csv", "story_images.csv",
        DONE_CSV, MARKS_CSV, THINK_CSV,
        *(entity.csv for entity in ENTITIES.values()),
        *(name for name, _ in _side_ledger_plan(data_root, data_root, code, {}, set())),
    }
    ledgers = {name: [_row_digest(read_rows(data_root / name))] for name in sorted(names)
               if (data_root / name).is_file()}
    ledgers[_MESSAGE_STEP] = [_row_digest(([], None))]
    if msgledger.ledger_path(data_root).is_file():
        with msgledger.transaction(data_root) as db:
            ledgers[_MESSAGE_STEP] = [_row_digest(_message_rows(db, code))]
    sprints = read_rows(data_root / ENTITIES["sprint"].csv)
    shared_sprints = 0
    for sprint in sprints:
        members = {part.strip() for part in sprint.get("projects", "").split(",")} - {""}
        if code in members and len(members) > 1:
            shared_sprints += 1
    return {"version": 1, "project": code, "root": _root_identity(data_root),
            "counts": counts, "ledgers": ledgers, "shared_sprints": shared_sprints}


def _expect_delete_state(name: str, rows: Any) -> None:
    pending = _DELETE_PROGRESS.get()
    if pending is not None:
        marker, progress = pending
        if _row_digest(rows) not in progress["ledgers"].get(name, ()):
            archive = marker.with_suffix("")
            changed = ""
            if isinstance(rows, list):
                pk_col = _primary_key_column(
                    name,
                    tuple(rows[0].keys()) if rows and isinstance(rows[0], dict) else (),
                ) or "id"
                originals = {r.get(pk_col): r for r in read_rows(archive / name) if r.get(pk_col)}
                for row in rows:
                    old = originals.get(row.get(pk_col))
                    if old is not None and old != row:
                        changed = f"{row[pk_col]} changed. "
                        break
            raise DeleteRefused(409, f"{changed}{name} changed after the project delete was published; "
                                f"live rows were kept. The unfinished archive is at {archive}.")


def _allow_delete_state(name: str, rows: Any) -> None:
    pending = _DELETE_PROGRESS.get()
    if pending is not None:
        marker, progress = pending
        permitted = progress["ledgers"][name]
        digest = _row_digest(rows)
        if digest not in permitted:
            permitted.append(digest)
            _write_delete_progress(marker, progress)


def _finish_published_delete(store: ViewStore, code: str, trash: Path, progress: dict[str, Any]) -> dict[str, Any]:
    data_root = store.data_root
    if (data_root / "projects" / code).exists():
        raise DeleteRefused(409, f"{code} has live files again; the unfinished archive at {trash} was kept")
    if result := _completed_delete(trash, code):
        _discard_marker(_marker(trash))
        return result
    token = _DELETE_PROGRESS.set((_marker(trash), progress))
    try:
        for name in progress["ledgers"]:
            if name == _MESSAGE_STEP:
                continue
            p = Path(name)
            valid_name = (
                p.suffix == ".csv"
                and not p.is_absolute()
                and ".." not in p.parts
                and (len(p.parts) == 1 or (len(p.parts) == 2 and p.parts[0] == "notes-delivery"))
            )
            if not valid_name:
                raise DeleteRefused(409, f"invalid ledger in the unfinished archive at {trash}")
            _expect_delete_state(name, read_rows(data_root / name))
        result = _delete_project_data(store, code, trash, progress["counts"])
        if progress.get("shared_sprints"):
            result["moved"]["sprints_membership_stripped"] = progress["shared_sprints"]
    finally:
        _DELETE_PROGRESS.reset(token)
    _write_delete_progress(trash / _DELETE_COMPLETE, {k: v for k, v in result.items() if k != "trash"})
    _discard_marker(_marker(trash))
    return result


def resume_published_deletes(store: ViewStore) -> None:
    from . import backup, memberships

    root = store.data_root
    directory = root / TRASH_DIR
    if not directory.is_dir() or directory.is_symlink():
        return
    for marker in sorted(directory.glob("*.unfinished")):
        match = re.fullmatch(r"(.+)-\d{8}-\d{6}\.unfinished", marker.name)
        if not match or not chatstore.is_code(match[1]):
            continue
        code, trash = match[1], marker.with_suffix("")
        try:
            with backup.BUSY, memberships.locked(root):
                if progress := _published_delete(trash, code):
                    _finish_published_delete(store, code, trash, progress)
        except (DeleteRefused, OSError):
            log.warning("a published project delete needs review in Setup")


#: The value of the join that undoes a leave of a delete that was refused.
REJOINED = "project delete refused"


def _rejoin(data_root: Path, code: str, agents: list[str]) -> list[str]:
    """The members from elsewhere that left ``code`` for a delete that was
    then refused join it again (the ledger is append-only: a leave, then a
    join). Returns the agents whose join could not be written."""
    from . import memberships
    missed = []
    for agent in agents:
        try:
            memberships.write(data_root, agent, "join", code, REJOINED, held=True)
        except Exception:  # noqa: BLE001 - named in the refusal instead
            missed.append(agent)
    return missed


def _delete_project_data(store: ViewStore, code: str, trash: Path,
                         renamed: dict[str, int]) -> dict[str, Any]:
    """The ledger rows, after ``_rename_all`` moved the files (``renamed``
    counts them); the caller holds the membership ledger's lock. A file that
    a row written in between names goes by one rename too, or stays whole
    where it is."""
    data_root = store.data_root
    moved: dict[str, int] = {
        k: n for k, n in renamed.items()
        if k in ("projects_folder", "task_evidence_folders", "task_story_folders", "task_ops_folders")
    }
    docs = renamed.get("detail_docs", 0)
    versions = renamed.get("kept_versions", 0)

    def keep_doc(row: dict[str, str]) -> None:
        nonlocal docs
        if archive_file(data_root, trash, str(row.get("md_ref") or "")):
            docs += 1

    is_project = lambda r: str(r.get("project") or "") == code  # noqa: E731

    def keep_versions(row: dict[str, str]) -> None:
        """The kept versions of an entry go with the entry.

        They live flat at the data root (``kept_versions/<id>.md`` and the
        skill's files under ``kept_versions/<id>/``), not inside
        ``projects/<code>/``, so archiving the project folder never took
        them. A deleted project used to leave every interpretation of its
        rules and problems on disk forever, with nothing pointing at them.
        """
        nonlocal versions
        rid = str(row.get("id") or "")
        if not rid:
            return
        if archive_file(data_root, trash, f"{VERSIONS_DIR}/{rid}.md"):
            versions += 1
        if _archive_folder(data_root, trash, f"{VERSIONS_DIR}/{rid}"):
            versions += 1

    def keep_all(row: dict[str, str]) -> None:
        keep_doc(row)
        keep_versions(row)

    # The chats folder — capture's home — went first, in _rename_all.

    # Scans have their own ledger and detail folder.
    moved["scans"] = split_rows(
        data_root, trash, "scans.csv", _SCAN_COLUMNS, is_project, keep_doc
    )

    task_ids: set[str] = set()
    # The ids of the rows moved, by entity: their side ledgers follow them (below).
    owned_ids: dict[str, set[str]] = {}
    for ent in ENTITIES.values():
        if ent.name == "sprint":
            continue  # membership only, below

        def belongs(r, _ent=ent):
            if is_project(r):
                owned_ids.setdefault(_ent.name, set()).add(str(r.get("id") or ""))
                if _ent.name == "task":
                    task_ids.add(str(r.get("id") or ""))
            return is_project(r)

        n = split_rows(data_root, trash, ent.csv, ent.columns, belongs, keep_all)
        if n:
            moved[ent.list_key] = n

    if task_ids:
        moved["task_events"] = split_rows(
            data_root, trash, "task_events.csv", TASK_EVENT_COLUMNS,
            lambda r: str(r.get("task_id") or "") in task_ids,
        )
        # Everything else that hangs off a task goes with it: links either
        # way, notes, and evidence rows with their image files.
        moved["task_links"] = split_rows(
            data_root, trash, "task_links.csv", TASK_LINK_COLUMNS,
            lambda r: str(r.get("from_id") or "") in task_ids or str(r.get("to_id") or "") in task_ids,
        )
        moved["task_notes"] = split_rows(
            data_root, trash, "task_notes.csv", TASK_NOTE_COLUMNS,
            lambda r: str(r.get("task_id") or "") in task_ids,
        )
        moved["task_evidence"] = split_rows(
            data_root, trash, "task_evidence.csv", TASK_EVIDENCE_COLUMNS,
            lambda r: str(r.get("task_id") or "") in task_ids,
        )
        # Their evidence images and the story prompts and images kept per
        # task (story_release.STORY_DIR) went in _rename_all; a task written
        # since takes its folders here, or leaves them whole in place.
        for key, base in (
            ("task_evidence_folders", "task_evidence"),
            ("task_story_folders", "task_story"),
            ("task_ops_folders", "write_requests/task_ops"),
        ):
            n = sum(_archive_folder(data_root, trash, f"{base}/{tid}") for tid in sorted(task_ids))
            if n:
                moved[key] = moved.get(key, 0) + n

    # The side ledgers that carry the project: the operator's dates and
    # milestones, agent links, story requests and storyboard documents,
    # with the rows that hang off a milestone or a document. Left behind,
    # they stayed on the pages, and the project dropped out of the list a
    # second delete is made from.
    for name, cols in (("calendar_entries.csv", CALENDAR_ENTRY_COLUMNS),
                       ("agent_links.csv", AGENT_LINK_COLUMNS),
                       ("story_requests.csv", STORY_REQUEST_COLUMNS)):
        n = split_rows(data_root, trash, name, cols, is_project)
        if n:
            moved[name.removesuffix(".csv")] = n
    doc_ids: set[str] = set()
    milestone_ids: set[str] = set()

    def owned(ids: set[str]):
        def belongs(r: dict[str, str]) -> bool:
            if is_project(r):
                ids.add(str(r.get("id") or ""))
                return True
            return False
        return belongs

    for name, cols, ids in (("docs.csv", DOC_COLUMNS, doc_ids),
                            ("milestones.csv", MILESTONE_COLUMNS, milestone_ids)):
        n = split_rows(data_root, trash, name, cols, owned(ids))
        if n:
            moved[name.removesuffix(".csv")] = n
    for name, cols in (("doc_items.csv", DOC_ITEM_COLUMNS), ("doc_versions.csv", DOC_VERSION_COLUMNS)):
        if doc_ids:
            split_rows(data_root, trash, name, cols, lambda r: str(r.get("doc_id") or "") in doc_ids)
    if milestone_ids or task_ids:
        split_rows(data_root, trash, "milestone_tasks.csv", MILESTONE_TASK_COLUMNS,
                    lambda r: str(r.get("milestone_id") or "") in milestone_ids
                    or str(r.get("task_id") or "") in task_ids)

    # Story images live flat too (``task_story/<task_id>/`` named by each
    # row's ``path``), so the ledger rows and their files are swept by
    # project rather than carried along by the project folder.
    images = renamed.get("story_image_files", 0)

    def keep_image(row: dict[str, str]) -> None:
        nonlocal images
        if archive_file(data_root, trash, str(row.get("path") or "")):
            images += 1

    moved["story_images"] = split_rows(
        data_root, trash, "story_images.csv", STORY_IMAGE_COLUMNS, is_project, keep_image
    )
    if images:
        moved["story_image_files"] = images

    # Sprints: strip the code from the membership list; a sprint that
    # belonged only to this project is archived like everything else.
    sprint = ENTITIES["sprint"]
    stripped = 0

    def mutate_sprints(rows: list[dict[str, str]]) -> bool:
        nonlocal stripped
        original = [dict(row) for row in rows]
        changed = False
        keep = []
        removed = []
        for r in rows:
            members = [p.strip() for p in str(r.get("projects") or "").split(",") if p.strip()]
            if code not in members:
                keep.append(r)
                continue
            rest = [p for p in members if p != code]
            changed = True
            if rest:
                r["projects"] = ",".join(rest)
                keep.append(r)
                stripped += 1
            else:
                removed.append(r)
        if changed:
            _expect_delete_state(sprint.csv, original)
        _archive_rows(trash / sprint.csv, sprint.columns, removed)
        if changed:
            _allow_delete_state(sprint.csv, keep)
        rows[:] = keep
        return changed

    if (data_root / sprint.csv).exists():
        rewrite_rows(data_root / sprint.csv, sprint.columns, mutate_sprints)
    archived_sprints = read_rows(trash / sprint.csv)
    for row in archived_sprints:
        keep_all(row)
    if archived_sprints:
        moved["sprints"] = len(archived_sprints)
    if stripped:
        moved["sprints_membership_stripped"] = stripped

    # The operator's marks and #done records name the project too; left
    # behind, a starred message pointed at a chat that was gone.
    from .donelib import DONE_COLUMNS, DONE_CSV
    from .marklib import MARK_COLUMNS, MARKS_CSV
    from .thinklib import THINK_COLUMNS, THINK_CSV
    for name, cols in ((MARKS_CSV, MARK_COLUMNS), (DONE_CSV, DONE_COLUMNS), (THINK_CSV, THINK_COLUMNS)):
        n = split_rows(data_root, trash, name, cols, is_project)
        if n:
            moved[name.removesuffix(".csv")] = n

    _sweep_side_ledgers(data_root, trash, code, owned_ids, task_ids, moved)
    if renamed.get("side_folders"):
        moved["side_folders"] = moved.get("side_folders", 0) + renamed["side_folders"]
    _archive_project_settings_slice(data_root, trash, code, moved)

    moved["detail_docs"] = docs
    moved["kept_versions"] = versions
    from . import memory_index

    memory_index.bump_access_epoch(data_root)
    store.rebuild()
    return {"project": code, "trash": str(trash), "moved": moved}


def restore_project_archive(store: ViewStore, archive: Path) -> dict[str, Any]:
    """Put an archived project back: the reverse of ``delete_project_data``.

    The archive holds the project's rows in ledgers named as at the data
    root, and its files at their relative paths. Rows are appended (a header
    that lacks a column is widened); files are copied where nothing is yet,
    and a file already there is left as it is and counted. The example
    project is built this way: played in a folder of its own, archived
    there, and restored here.
    """
    from . import backup, taskreview
    with backup.BUSY, taskreview.acquire_task_domain_lock(store.data_root):
        taskreview.resume_task_ops_root(store.data_root, store=store)
        return _restore_project_archive(store, archive)


def _restore_project_archive(store: ViewStore, archive: Path) -> dict[str, Any]:
    import csv as _csv
    import tempfile

    data_root = store.data_root
    archive = Path(archive)
    rows_in: dict[str, int] = {}
    files = 0
    kept = 0
    for path in sorted(archive.rglob("*")):
        if not path.is_file() or path.suffix == ".lock":
            continue
        rel = path.relative_to(archive)
        if len(rel.parts) == 1 and (rel.name == _DELETE_COMPLETE or rel.match(f".{_DELETE_COMPLETE}.*.tmp")):
            continue
        if rel.as_posix() == "settings-slice.json":
            _restore_project_settings_slice(data_root, path)
            continue
        if rel.as_posix() == "message-export-state.json":
            from . import msgledger
            state = json.loads(path.read_text(encoding="utf-8"))
            with msgledger.transaction(data_root) as db:
                db.execute("INSERT OR IGNORE INTO csv_exports(project,written,pending,rewrite,removed,cutoff) "
                           "VALUES (?,?,?,?,?,?)", (state["project"], state["written"], bytes.fromhex(state["pending"]),
                                                    state["rewrite"], state["removed"], state["cutoff"]))
            continue
        if rel.as_posix() == "messages.csv" or (rel.parts[0] == "messages-archive" and path.suffix == ".csv"):
            from . import msgledger
            with msgledger.transaction(data_root) as db, path.open(encoding="utf-8-sig", newline="") as fh:
                count = 0
                for record in _csv.DictReader(fh, strict=True):
                    added = db.execute(msgledger.messagedb.INSERT + " ON CONFLICT(id) DO NOTHING",
                                       tuple(record.get(key, "") for key in msgledger._STORAGE_COLUMNS))
                    if added.rowcount:
                        db.execute("UPDATE messages SET attempt=?, archived=?, exported=? WHERE id=?",
                                   (int(record.get("attempt", 0)), int(record.get("archived", len(rel.parts) > 1)),
                                    int(record.get("exported", 0)), record["id"]))
                        count += 1
                rows_in["messages"] = rows_in.get("messages", 0) + count
            continue
        if (len(rel.parts) == 1 or (len(rel.parts) == 2 and rel.parts[0] == "notes-delivery")) and path.suffix == ".csv":
            with open(path, encoding="utf-8-sig", newline="") as fh:
                reader = _csv.reader(fh)
                header = [c.strip() for c in next(reader, [])]
                rows = [r for r in reader if any(r)]
            if not header or not rows:
                continue
            records = [{key: value for key, value in zip(header, row)} for row in rows]
            added = _copy_missing_rows(data_root / rel, tuple(header), records, reject_conflicts=False)
            if added:
                rows_in[rel.name.removesuffix(".csv")] = added
            continue
        dest = data_root / rel
        if dest.exists():
            kept += 1
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        # An interrupted copy must never appear to be an existing live file.
        with tempfile.TemporaryDirectory(prefix=".restore-", dir=dest.parent) as stage:
            staged = Path(stage) / dest.name
            shutil.copyfile(path, staged)
            if DURABLE:
                with staged.open("r+b") as copied:
                    os.fsync(copied.fileno())
            shutil.copystat(path, staged)
            try:
                # Windows rename refuses an existing destination. On POSIX,
                # publishing by hard link has the same no-overwrite guarantee.
                if os.name == "nt":
                    staged.rename(dest)
                else:
                    os.link(staged, dest)
            except FileExistsError:
                kept += 1
                continue
        files += 1
    from . import memory_index

    memory_index.bump_access_epoch(data_root)
    store.rebuild()
    return {"rows": rows_in, "files": files, "already_there": kept}


_SETTINGS_SLICE_FILE = "settings-slice.json"


def _read_strict_settings_slice(slice_path: Path) -> tuple[bool, dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Strictly read ``trash/settings-slice.json``: ``(present, projects_map, chats_map)``.

    Distinguishes positive absence from any read, permission, symlink, JSON, or type error so
    neither archive retry nor restore silently treats a broken or unreadable slice as empty.
    """
    from . import hookshared

    try:
        parent_st = os.lstat(slice_path.parent)
    except FileNotFoundError:
        return False, {}, {}
    if not stat.S_ISDIR(parent_st.st_mode):
        raise OSError(f"{slice_path.parent} is not a directory")
    found, _lock_present, scan_reason = hookshared.settings_entry_present(
        slice_path.parent,
        hookshared.lock_path(slice_path).name,
        filename=slice_path.name,
    )
    if found is None:
        raise OSError(scan_reason)
    if hookshared.is_link(slice_path):
        raise OSError(f"{slice_path.name} is a symbolic link")
    if not found:
        return False, {}, {}
    loaded = json.loads(slice_path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError(f"{slice_path.name} is not a JSON object")
    raw_projects = loaded.get("projects", {})
    raw_chats = loaded.get("chats", {})
    out_projects, out_chats = hookshared.validate_settings_slice(
        raw_projects, raw_chats, source=slice_path.name
    )
    return True, out_projects, out_chats


def _strict_chat_names_in(chats_dir: Path) -> set[str]:
    """Return chat folder names under ``chats_dir``, distinguishing confirmed absence from OS errors."""
    try:
        st = os.lstat(chats_dir)
    except FileNotFoundError:
        return set()
    if not stat.S_ISDIR(st.st_mode):
        raise OSError(f"{chats_dir} is not a directory")
    names: set[str] = set()
    for name in sorted(os.listdir(chats_dir)):
        if name.startswith("."):
            continue
        cst = os.stat(chats_dir / name)
        if stat.S_ISDIR(cst.st_mode):
            names.add(name)
    return names


def _strict_exclusive_archived_agents(
    data_root: Path,
    source_root: Path,
    code: str,
    *,
    exclude_project: str | None,
) -> set[str]:
    """Chat agent IDs under ``source_root/projects/<code>/chats`` that have no live folder in any
    other project under ``data_root/projects``. Raises OSError on any unreadable directory rather
    than treating unknown ownership as absent."""
    candidates = _strict_chat_names_in(chatstore.chats_root(source_root, code))
    if not candidates:
        return set()
    projects_dir = data_root / chatstore.PROJECTS
    try:
        pst = os.lstat(projects_dir)
    except FileNotFoundError:
        return candidates
    if not stat.S_ISDIR(pst.st_mode):
        raise OSError(f"{projects_dir} is not a directory")
    with os.scandir(projects_dir) as it:
        proj_entries = list(it)
    for entry in proj_entries:
        if exclude_project is not None and entry.name == exclude_project:
            continue
        if not entry.is_dir(follow_symlinks=True):
            continue
        for aid in list(candidates):
            other_chat = chatstore.folder(data_root, entry.name, aid)
            try:
                cst = os.stat(other_chat)
            except (FileNotFoundError, NotADirectoryError):
                continue
            if stat.S_ISDIR(cst.st_mode):
                candidates.discard(aid)
        if not candidates:
            break
    return candidates


def _preflight_project_settings_slice(data_root: Path, code: str) -> None:
    """Validate ``settings.json`` entries that deleting ``code`` would archive, before moving any files."""
    from . import app_settings, hookshared

    settings_path = data_root / hookshared.SETTINGS_FILENAME
    found, _lock_present, scan_reason = hookshared.settings_entry_present(
        data_root,
        hookshared.lock_path(settings_path).name,
        filename=hookshared.SETTINGS_FILENAME,
    )
    if found is None:
        raise DeleteRefused(409, f"cannot archive {hookshared.SETTINGS_FILENAME} for {code}: {scan_reason}")
    if not found and not hookshared.is_link(settings_path):
        return

    try:
        archived_agents = _strict_exclusive_archived_agents(
            data_root, data_root, code, exclude_project=code
        )
        with app_settings._SETTINGS_WRITE_LOCK:
            with hookshared.locked(settings_path, timeout_s=hookshared.SETTINGS_LOCK_TIMEOUT_S) as held:
                if not held:
                    raise TimeoutError(f"could not lock {hookshared.SETTINGS_FILENAME}")
                s_res, live_doc = hookshared._strict_read_settings_doc(
                    data_root,
                    ("projects", "chats"),
                    lock_held=True,
                    forbid_symlink=True,
                )
                if not s_res.known:
                    hookshared._raise_strict_settings_error(s_res.reason)
                if s_res.present and live_doc is not None:
                    raw_proj = live_doc.get("projects")
                    if isinstance(raw_proj, dict) and code in raw_proj:
                        hookshared.validate_project_settings_entry(code, raw_proj[code])
                    if archived_agents:
                        raw_chats = live_doc.get("chats")
                        if isinstance(raw_chats, dict):
                            for aid in sorted(archived_agents):
                                if aid in raw_chats:
                                    hookshared.validate_chat_settings_entry(aid, raw_chats[aid])
    except (OSError, ValueError, TimeoutError) as exc:
        raise DeleteRefused(409, f"cannot archive {hookshared.SETTINGS_FILENAME} for {code}: {exc}") from exc


def _archive_project_settings_slice(data_root: Path, trash: Path, code: str, moved: dict[str, int]) -> None:
    """Move ``settings.json["projects"][code]`` and archived chats' ``settings.json["chats"][agent_id]`` to ``trash/settings-slice.json``.

    Validates all extracted entries with ``hookshared.validate_settings_slice`` BEFORE writing either
    ``settings-slice.json`` or live ``settings.json`` under one lock, so invalid entries refuse with
    both files untouched and a failed slice write never strips ``settings.json``.
    """
    from . import app_settings, hookshared

    archived_agents = _strict_exclusive_archived_agents(
        data_root, trash, code, exclude_project=None
    )

    settings_path = data_root / hookshared.SETTINGS_FILENAME
    slice_path = trash / _SETTINGS_SLICE_FILE

    with app_settings._SETTINGS_WRITE_LOCK:
        with hookshared.locked(settings_path, timeout_s=hookshared.SETTINGS_LOCK_TIMEOUT_S) as held:
            if not held:
                raise TimeoutError(f"could not lock {hookshared.SETTINGS_FILENAME}")
            _slice_present, taken_projects, taken_chats = _read_strict_settings_slice(slice_path)
            s_res, live_doc = hookshared._strict_read_settings_doc(
                data_root,
                ("projects", "chats"),
                lock_held=True,
                forbid_symlink=True,
            )
            if not s_res.known:
                hookshared._raise_strict_settings_error(s_res.reason)
            if s_res.present and live_doc is not None:
                before = json.dumps(live_doc, ensure_ascii=False)
                new_doc: dict[str, Any] = json.loads(before)
                raw_proj = new_doc.get("projects")
                if isinstance(raw_proj, dict) and code in raw_proj:
                    proj_copy = dict(raw_proj)
                    val = hookshared.validate_project_settings_entry(code, proj_copy.pop(code))
                    if val:
                        merged_p = dict(taken_projects.get(code) or {})
                        merged_p.update(val)
                        taken_projects[code] = merged_p
                    if proj_copy:
                        new_doc["projects"] = proj_copy
                    else:
                        new_doc.pop("projects", None)
                if archived_agents:
                    raw_chats = new_doc.get("chats")
                    if isinstance(raw_chats, dict):
                        chats_copy = dict(raw_chats)
                        for aid in sorted(archived_agents):
                            if aid in chats_copy:
                                cval = hookshared.validate_chat_settings_entry(aid, chats_copy.pop(aid))
                                if cval:
                                    merged_c = dict(taken_chats.get(aid) or {})
                                    merged_c.update(cval)
                                    taken_chats[aid] = merged_c
                        if chats_copy:
                            new_doc["chats"] = chats_copy
                        else:
                            new_doc.pop("chats", None)

                taken_projects, taken_chats = hookshared.validate_settings_slice(
                    taken_projects, taken_chats, source=_SETTINGS_SLICE_FILE
                )
                if taken_projects or taken_chats:
                    payload = {"projects": taken_projects, "chats": taken_chats}
                    atomic_write(slice_path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n", mode=0o600)
                if json.dumps(new_doc, ensure_ascii=False) != before:
                    hookshared._atomic_write_settings_doc(settings_path, new_doc)

    if taken_projects or taken_chats:
        moved["settings_entries"] = len(taken_projects) + len(taken_chats)


def _restore_project_settings_slice(data_root: Path, slice_path: Path) -> None:
    """Restore ``trash/settings-slice.json`` into ``settings.json`` without overwriting newer live entries."""
    from . import app_settings, hookshared

    slice_present, rest_projects, rest_chats = _read_strict_settings_slice(slice_path)
    if not slice_present or (not rest_projects and not rest_chats):
        return

    def merge_back(doc: dict[str, Any]) -> dict[str, Any]:
        if rest_projects:
            raw_proj = doc.get("projects")
            cur_proj: dict[str, Any] = dict(raw_proj) if isinstance(raw_proj, dict) else {}
            for pcode, pcfg in rest_projects.items():
                existing = cur_proj.get(pcode)
                merged = dict(pcfg)
                if existing is not None:
                    merged.update(hookshared.validate_project_settings_entry(pcode, existing))
                cur_proj[pcode] = merged
            if cur_proj:
                doc["projects"] = cur_proj
        if rest_chats:
            raw_chats = doc.get("chats")
            cur_chats: dict[str, Any] = dict(raw_chats) if isinstance(raw_chats, dict) else {}
            for aid, ccfg in rest_chats.items():
                existing = cur_chats.get(aid)
                merged = dict(ccfg)
                if existing is not None:
                    merged.update(hookshared.validate_chat_settings_entry(aid, existing))
                cur_chats[aid] = merged
            if cur_chats:
                doc["chats"] = cur_chats
        return doc

    with app_settings._SETTINGS_WRITE_LOCK:
        hookshared.edit_settings_doc(data_root, merge_back, required_sections=("projects", "chats"))


def known_projects(store: ViewStore) -> list[dict[str, Any]]:
    """Every project code Slightly Parallel knows about — from data folders and from
    ledger rows — with a rough size, so the UI can offer deletion for
    projects that were never registered (test leftovers, imports)."""
    codes: dict[str, dict[str, Any]] = {}

    def bump(code: str, key: str, n: int = 1) -> None:
        if not code:
            return
        entry = codes.setdefault(code, {"code": code, "chats": 0, "rows": 0})
        entry[key] += n

    for pf in store.projects:
        bump(pf.code, "chats", 0)
        chats = pf.chats_root
        if chats is not None:
            bump(pf.code, "chats", len(chatstore.folders_in(chats)))
    for csv_name in [e.csv for e in ENTITIES.values()] + ["scans.csv"]:
        for r in read_rows(store.data_root / csv_name):
            for code in str(r.get("project") or "").split(","):
                bump(code.strip(), "rows")
    # The agents whose chat holds a project back from a delete (rule 1,
    # tk_d1d25a4d), each with the projects its chat can move to.
    try:
        held = held_by_project(store.data_root)
    except memberships_unreadable():
        held = {}
    for entry in codes.values():
        entry["held"] = held.get(entry["code"], [])
    return sorted(codes.values(), key=lambda c: c["code"])
