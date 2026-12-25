"""Drafts moved out of a terminal's composer for a delivery, and put back."""

from __future__ import annotations

import json
import logging
import re
import secrets
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from . import termlib
from .file_safety import FileSafetyError, acquire_flock, atomic_write, replace_file

RESTORE_SETTLE_SECONDS = 10
_SID = re.compile(r"t[0-9a-f]{8}")
_LOSSY_ID = re.compile(r"lossy-(t[0-9a-f]{8})-[0-9]+-[0-9a-f]{4}")
_FORCE_NOTICE_FILE = "force-notice.json"
_PANE_FIELDS = ("id", "session", "pid", "fg", "clients")
_DIRECTORY = "draft-recovery"
_lock = threading.Lock()
log = logging.getLogger("backend.draftdelivery")


@dataclass(frozen=True)
class Candidate:
    agent: str
    tool: str
    pane: tuple[str, ...]
    revision: int
    text: str
    since: float


@dataclass(frozen=True)
class AutomaticRestore:
    revision: int
    pane: tuple[str, ...]
    settle_until: float
    verifying: bool = False


_automatic: dict[tuple[Path, str], AutomaticRestore] = {}
_editors: dict[tuple[Path, str], tuple[int, tuple[str, ...], float]] = {}
_refused: dict[tuple[Path, str], tuple[int, str, float]] = {}
#: An editor that refused a draft for its text is not opened on it again for this long.
REFUSED_PAUSE_S = 600.0


def pane_identity(pane: dict[str, str]) -> tuple[str, ...]:
    return tuple(pane[key] for key in _PANE_FIELDS)


def editor_idle_seconds(root: Path, sid: str, revision: int, pane: dict[str, str]) -> float:
    """Seconds the current pane frame and operator revision have stayed unchanged.

    Tracked in memory (monotonic clock): a server restart begins this wait again.
    Shared by both the lossless idle threshold and the force-delivery threshold.
    """
    now = time.monotonic()
    frame = pane_identity(pane) + tuple(pane[key] for key in ("cursor_x", "cursor_y", "width", "draft_row"))
    key = root, sid
    with _lock:
        previous = _editors.get(key)
        if previous is None or previous[:2] != (revision, frame):
            _editors[key] = (revision, frame, now)
            return 0.0
        return max(0.0, now - previous[2])


def observe_editor(root: Path, sid: str, revision: int, pane: dict[str, str], wait: int) -> bool:
    return editor_idle_seconds(root, sid, revision, pane) >= wait


def refuse_editor(root: Path, sid: str, revision: int, launch: str) -> None:
    """The editor may not take the text of this draft: see ``editor_refused``."""
    with _lock:
        _refused[root, sid] = revision, launch, time.monotonic()


def editor_refused(root: Path, sid: str, revision: int, launch: str) -> bool:
    """Did an editor of this ``launch`` of the tool refuse this draft a short
    while ago? Not told by the frame, as ``editor_idle_seconds`` is: a window's
    size changes it, and Antigravity draws the draft anew after each editor."""
    with _lock:
        refused = _refused.get((root, sid))
    return refused is not None and refused[:2] == (revision, launch) and time.monotonic() - refused[2] < REFUSED_PAUSE_S


def forget_refused_editor(root: Path, sid: str) -> None:
    """The field was seen empty, or SP emptied it: what stands in it next is
    another draft. Not told by ``_clear_draft_stuck``: each new frame calls
    that, and Antigravity draws the draft anew after each editor."""
    with _lock:
        _refused.pop((root, sid), None)


def _directory(root: Path) -> Path:
    return root / termlib.FOLDER / _DIRECTORY


def _path(root: Path, sid: str) -> Path:
    if not _SID.fullmatch(sid):
        raise ValueError("invalid terminal ID")
    return _directory(root) / f"{sid}.json"


def _recovery_path(root: Path, draft_id: str) -> Path:
    if _SID.fullmatch(draft_id) or _LOSSY_ID.fullmatch(draft_id):
        return _directory(root) / f"{draft_id}.json"
    raise ValueError("invalid draft recovery ID")


def saved(root: Path, sid: str) -> dict[str, Any] | None:
    try:
        record = json.loads(_path(root, sid).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(record, dict) or not isinstance(record.get("text"), str):
        raise ValueError("unreadable saved draft")
    return record


def read_recovery(root: Path, draft_id: str) -> dict[str, Any] | None:
    try:
        record = json.loads(_recovery_path(root, draft_id).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(record, dict) or not isinstance(record.get("text"), str):
        raise ValueError("unreadable saved draft")
    return record


def save(root: Path, sid: str, candidate: Candidate, pane: dict[str, str], *,
         frame: str = "", method: str = "", lossy: bool = False) -> None:
    """Keep a draft before the first key that clears it: every way that brings
    a draft back presses such a key only after this. So it refuses, and no key
    is pressed, when nothing was read, and when the kept copy is in doubt: by
    then the screen may hold only a part of it. A copy of an earlier draft
    that had left the field whole makes room first."""
    if not candidate.text:
        raise ValueError("no draft was read from this terminal")
    make_room(root, sid)
    path = _path(root, sid)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    record: dict[str, Any] = {
        "id": sid, "agent_id": candidate.agent, "tool": candidate.tool, "text": candidate.text,
        "cursor": len(candidate.text) if candidate.tool == "claude-code" else None,
        "pane": list(pane_identity(pane)),
        # Names this copy among all the tab ever holds: its file has the tab's name.
        "copy": _copy_name(),
    }
    if frame:
        record["frame"] = frame
        record["cursor"] = frame.split("\n", 1)[0]
    if method:
        record["method"] = method
    if lossy:
        record["lossy"] = True
    atomic_write(path, json.dumps(record) + "\n", mode=0o600)


def _copy_name() -> str:
    return f"{int(time.time() * 1000)}-{secrets.token_hex(2)}"


def holds_tab(root: Path, sid: str) -> bool:
    """Must the tab's copy stay the tab's? Yes while SP brings it back, and
    when its draft was never seen to leave the field whole: what stands there
    now may be that draft, or the rest of it. An SP that did not name its
    copies yet said nothing of that: such a copy makes room, once, and stays
    among the saved drafts."""
    record = saved(root, sid)
    return record is not None and (awaits_restore(root, sid) or "copy" in record and not record.get("moved"))


def make_room(root: Path, sid: str) -> None:
    """Move the copy of an earlier draft out of the tab's way, or raise."""
    if _path(root, sid).exists() and (holds_tab(root, sid) or archive(root, sid, restored=False) is None):
        raise ValueError("a copy of this terminal's draft is already kept")


def archive(root: Path, sid: str, *, restored: bool) -> str | None:
    """Move the tab's copy, complete or not, to a name of its own among the
    saved drafts: the operator still sees it, the tab is free for the next
    draft, and earlier copies stay. One rename: the copy is never in two
    places or in none. The name begins with ``lossy-`` for a complete copy
    too: an SP one version back lists no other."""
    try:
        record = saved(root, sid)
    except (OSError, ValueError):
        return None
    if not record:
        return None
    if restored:
        atomic_write(_path(root, sid), json.dumps({**record, "restored": True}) + "\n", mode=0o600)
    archive_id = f"lossy-{sid}-{record.get('copy')}"
    if not _LOSSY_ID.fullmatch(archive_id):
        archive_id = f"lossy-{sid}-{_copy_name()}"
    replace_file(_path(root, sid), _recovery_path(root, archive_id))
    manual(root, sid)
    return archive_id


def dismiss_recovery(root: Path, draft_id: str, copy: str = "") -> bool:
    """Delete one copy at the operator's word. Raises FileSafetyError while a
    delivery holds the tab or SP still brings the draft back, and when the tab
    holds another copy than the one the operator saw (``copy``): it may be the
    only place where a text is."""
    path = _recovery_path(root, draft_id)
    if not _SID.fullmatch(draft_id):
        existed = path.is_file()
        path.unlink(missing_ok=True)
        return existed
    with acquire_flock(termlib.delivery_lock(root, draft_id), timeout_s=0):
        if awaits_restore(root, draft_id):
            raise FileSafetyError("the draft is being brought back")
        record = saved(root, draft_id)
        if record is None:
            return False
        if str(record.get("copy") or "") != copy:
            raise FileSafetyError("the terminal holds another draft by now")
        discard_saved(root, draft_id)
        return True


def _force_notice_path(root: Path) -> Path:
    return _directory(root) / _FORCE_NOTICE_FILE


def note_force_delivery(root: Path, agent_id: str, minutes: int) -> bool:
    """Record the one-time force-delivery notice on the first force-delivery ever.
    Once written (pending or dismissed), it is never armed a second time."""
    path = _force_notice_path(root)
    if path.exists():
        return False
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    payload = {
        "state": "pending",
        "agent_id": str(agent_id or ""),
        "minutes": int(minutes),
        "at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    atomic_write(path, json.dumps(payload) + "\n", mode=0o600)
    return True


def force_delivery_notice(root: Path) -> dict[str, Any] | None:
    try:
        obj = json.loads(_force_notice_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(obj, dict) or obj.get("state") != "pending":
        return None
    return {"agent_id": str(obj.get("agent_id") or ""), "minutes": int(obj.get("minutes") or 0)}


def dismiss_force_notice(root: Path) -> None:
    """Permanently mark the one-time force-delivery notice as acknowledged."""
    path = _force_notice_path(root)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic_write(path, json.dumps({"state": "dismissed"}) + "\n", mode=0o600)


def keep_for_automatic_restore(root: Path, sid: str, candidate: Candidate) -> None:
    with _lock:
        _automatic[root, sid] = AutomaticRestore(
            candidate.revision, candidate.pane, time.monotonic() + RESTORE_SETTLE_SECONDS,
        )
    # On disk, for the next start too: the field was seen empty after this copy.
    try:
        record = saved(root, sid)
        if record is not None:
            atomic_write(_path(root, sid), json.dumps({**record, "moved": True}) + "\n", mode=0o600)
    except (OSError, ValueError):
        log.warning("could not mark the kept draft of %s as moved out", sid)


def verify_when_ready(root: Path, sid: str, automatic: AutomaticRestore) -> None:
    with _lock:
        if _automatic.get((root, sid)) == automatic:
            _automatic[root, sid] = replace(automatic, verifying=True, settle_until=time.monotonic() + RESTORE_SETTLE_SECONDS)


def awaiting_automatic_restore(root: Path) -> list[tuple[str, AutomaticRestore]]:
    with _lock:
        return [(sid, state) for (owner, sid), state in _automatic.items() if owner == root]


def awaits_restore(root: Path, sid: str) -> bool:
    with _lock:
        return (root, sid) in _automatic


def manual(root: Path, sid: str) -> None:
    with _lock:
        _automatic.pop((root, sid), None)


def discard_saved(root: Path, sid: str) -> None:
    _path(root, sid).unlink(missing_ok=True)


def forget(root: Path, sid: str) -> None:
    discard_saved(root, sid)
    forget_input(root, sid)


def forget_input(root: Path, sid: str) -> None:
    with _lock:
        _editors.pop((root, sid), None)
        _refused.pop((root, sid), None)
        _automatic.pop((root, sid), None)


def recoveries(root: Path) -> list[dict[str, Any]]:
    pending = {sid for sid, _ in awaiting_automatic_restore(root)}
    directory = _directory(root)
    records: list[dict[str, Any]] = []
    for path in sorted(directory.glob("t*.json")):
        if not _SID.fullmatch(path.stem) or path.stem in pending:
            continue
        try:
            record = saved(root, path.stem)
        except (OSError, ValueError):
            continue
        if record:
            entry: dict[str, Any] = {"id": path.stem, "agent_id": str(record.get("agent_id") or ""),
                                     "copy": str(record.get("copy") or "")}
            if record.get("lossy"):
                entry["lossy"] = True
                entry["restored"] = bool(record.get("restored"))
                entry["terminal_id"] = path.stem
            records.append(entry)
    for path in sorted(directory.glob("lossy-t*.json")):
        m = _LOSSY_ID.fullmatch(path.stem)
        if not m:
            continue
        try:
            record = read_recovery(root, path.stem)
        except (OSError, ValueError):
            continue
        if record:
            records.append({
                "id": path.stem,
                "terminal_id": str(record.get("terminal_id") or m.group(1)),
                "agent_id": str(record.get("agent_id") or ""),
                "lossy": bool(record.get("lossy")),
                "restored": bool(record.get("restored")),
            })
    return records
