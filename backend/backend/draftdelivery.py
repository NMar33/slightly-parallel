"""Drafts whose exact bytes SP has observed entering an empty composer."""

from __future__ import annotations

import json
import re
import secrets
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from . import termlib
from .file_safety import atomic_write

RESTORE_SETTLE_SECONDS = 10
DRAFT_MAX_CHARS = 200
_SID = re.compile(r"t[0-9a-f]{8}")
_LOSSY_ID = re.compile(r"lossy-(t[0-9a-f]{8})-[0-9]+-[0-9a-f]{4}")
_FORCE_NOTICE_FILE = "force-notice.json"
_PRINTABLE = re.compile(rb"[ -~]+")
_START = re.compile(r"[A-Za-z0-9]")
_PANE_FIELDS = ("id", "session", "pid", "fg", "clients")
_DIRECTORY = "draft-recovery"
_lock = threading.Lock()


@dataclass(frozen=True)
class Candidate:
    agent: str
    tool: str
    pane: tuple[str, ...]
    revision: int
    text: str
    since: float
    observation: tuple[str, ...] = ()
    observed_at: float = 0


@dataclass(frozen=True)
class AutomaticRestore:
    revision: int
    pane: tuple[str, ...]
    settle_until: float
    verifying: bool = False


_candidates: dict[tuple[Path, str], Candidate] = {}
_automatic: dict[tuple[Path, str], AutomaticRestore] = {}
_editors: dict[tuple[Path, str], tuple[int, tuple[str, ...], float]] = {}


def pane_identity(pane: dict[str, str]) -> tuple[str, ...]:
    return tuple(pane[key] for key in _PANE_FIELDS)


def start_input(root: Path, sid: str, data: bytes) -> Candidate | None:
    """Called under SP's input lock. An unrecognised edit discards provenance."""
    key = root, sid
    with _lock:
        previous = _candidates.pop(key, None)
    if len(data) > DRAFT_MAX_CHARS or not _PRINTABLE.fullmatch(data):
        return None
    text = data.decode("ascii")
    revision = termlib.operator_revision(root, sid)
    now = time.monotonic()
    if previous and previous.revision + 1 == revision:
        combined = previous.text + text
        if len(combined) <= DRAFT_MAX_CHARS:
            return replace(previous, revision=revision, text=combined, since=now, observation=(), observed_at=0)
        return None
    if not _START.match(text):
        return None
    from . import msgdeliver

    row = termlib.get(root, sid) or {}
    agent = str(row.get("agent_id") or "")
    if not agent:
        agent = str(termlib.agent_links(root).get(sid, {}).get("agent_id") or "")
    if not agent.startswith("cc-"):
        return None
    current, pane, why = msgdeliver._check(root, agent, idle_only=True, recording=True)
    if current != sid or pane is None or why:
        return None
    return Candidate(agent, "claude-code", pane_identity(pane), revision, text, now)


def wrote_input(root: Path, sid: str, candidate: Candidate | None) -> None:
    if candidate is not None:
        with _lock:
            _candidates[root, sid] = candidate


def candidate_for(root: Path, sid: str, agent: str) -> Candidate | None:
    with _lock:
        candidate = _candidates.get((root, sid))
    if candidate and candidate.agent == agent and candidate.revision == termlib.operator_revision(root, sid):
        return candidate
    return None


def observe(root: Path, sid: str, candidate: Candidate, pane: dict[str, str], wait: int) -> bool:
    now = time.monotonic()
    observation = tuple(pane[key] for key in ("cursor_x", "cursor_y", "width", "draft_row"))
    if observation != candidate.observation:
        wrote_input(root, sid, replace(candidate, observation=observation, observed_at=now))
        return False
    return now - max(candidate.observed_at, candidate.since) >= wait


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


def carry_editor_frame(
    root: Path,
    sid: str,
    revision: int,
    old_pane: dict[str, str],
    new_pane: dict[str, str],
) -> None:
    """Carry the idle timer across an internal cursor probe that did not alter draft text."""
    old_frame = pane_identity(old_pane) + tuple(old_pane[key] for key in ("cursor_x", "cursor_y", "width", "draft_row"))
    new_frame = pane_identity(new_pane) + tuple(new_pane[key] for key in ("cursor_x", "cursor_y", "width", "draft_row"))
    key = root, sid
    with _lock:
        previous = _editors.get(key)
        if previous is not None and previous[:2] == (revision, old_frame):
            _editors[key] = (revision, new_frame, previous[2])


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
    path = _path(root, sid)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    record: dict[str, Any] = {
        "id": sid, "agent_id": candidate.agent, "tool": candidate.tool, "text": candidate.text,
        "cursor": len(candidate.text) if candidate.tool == "claude-code" else None,
        "pane": list(pane_identity(pane)),
    }
    if frame:
        record["frame"] = frame
        record["cursor"] = frame.split("\n", 1)[0]
    if method:
        record["method"] = method
    if lossy:
        record["lossy"] = True
    atomic_write(path, json.dumps(record) + "\n", mode=0o600)


def archive_lossy(root: Path, sid: str, *, restored: bool) -> str | None:
    """Move a completed lossy force-delivery copy to a unique archive entry so
    it stays visible for the operator without blocking future draft moves or
    overwriting earlier unseen lossy copies."""
    try:
        record = saved(root, sid)
    except (OSError, ValueError):
        return None
    if not record or not record.get("lossy"):
        return None
    directory = _directory(root)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    archive_id = f"lossy-{sid}-{int(time.time() * 1000)}-{secrets.token_hex(2)}"
    archived = {**record, "id": archive_id, "terminal_id": sid, "lossy": True, "restored": bool(restored)}
    atomic_write(directory / f"{archive_id}.json", json.dumps(archived) + "\n", mode=0o600)
    discard_saved(root, sid)
    manual(root, sid)
    return archive_id


def dismiss_recovery(root: Path, draft_id: str) -> bool:
    path = _recovery_path(root, draft_id)
    existed = path.is_file()
    path.unlink(missing_ok=True)
    if _SID.fullmatch(draft_id):
        manual(root, draft_id)
    return existed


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


def verify_when_ready(root: Path, sid: str, automatic: AutomaticRestore) -> None:
    with _lock:
        if _automatic.get((root, sid)) == automatic:
            _automatic[root, sid] = replace(automatic, verifying=True, settle_until=time.monotonic() + RESTORE_SETTLE_SECONDS)


def awaiting_automatic_restore(root: Path) -> list[tuple[str, AutomaticRestore]]:
    with _lock:
        return [(sid, state) for (owner, sid), state in _automatic.items() if owner == root]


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
        _candidates.pop((root, sid), None)
        _editors.pop((root, sid), None)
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
            entry: dict[str, Any] = {"id": path.stem, "agent_id": str(record.get("agent_id") or "")}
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
                "lossy": True,
                "restored": bool(record.get("restored")),
            })
    return records
