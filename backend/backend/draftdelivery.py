"""Drafts whose exact bytes SP has observed entering an empty composer."""

from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from . import termlib
from .file_safety import atomic_write

RESTORE_SETTLE_SECONDS = 10
DRAFT_MAX_CHARS = 200
_SID = re.compile(r"t[0-9a-f]{8}")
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


def observe_editor(root: Path, sid: str, revision: int, pane: dict[str, str], wait: int) -> bool:
    now = time.monotonic()
    frame = pane_identity(pane) + tuple(pane[key] for key in ("cursor_x", "cursor_y", "width", "draft_row"))
    key = root, sid
    with _lock:
        previous = _editors.get(key)
        if previous is None or previous[:2] != (revision, frame):
            _editors[key] = (revision, frame, now)
            return False
        return now - previous[2] >= wait


def _path(root: Path, sid: str) -> Path:
    if not _SID.fullmatch(sid):
        raise ValueError("invalid terminal ID")
    return root / termlib.FOLDER / _DIRECTORY / f"{sid}.json"


def saved(root: Path, sid: str) -> dict[str, Any] | None:
    try:
        record = json.loads(_path(root, sid).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(record, dict) or not isinstance(record.get("text"), str):
        raise ValueError("unreadable saved draft")
    return record


def save(root: Path, sid: str, candidate: Candidate, pane: dict[str, str], *, frame: str = "") -> None:
    path = _path(root, sid)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    record = {"id": sid, "agent_id": candidate.agent, "tool": candidate.tool, "text": candidate.text,
              "cursor": len(candidate.text) if candidate.tool == "claude-code" else None, "pane": list(pane_identity(pane))}
    if frame:
        record["frame"] = frame
        record["cursor"] = frame.split("\n", 1)[0]
    atomic_write(path, json.dumps(record) + "\n", mode=0o600)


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


def recoveries(root: Path) -> list[dict[str, str]]:
    pending = {sid for sid, _ in awaiting_automatic_restore(root)}
    directory = root / termlib.FOLDER / _DIRECTORY
    records = []
    for path in sorted(directory.glob("t*.json")):
        try:
            record = saved(root, path.stem)
        except (OSError, ValueError):
            continue
        if record and path.stem not in pending:
            records.append({"id": path.stem, "agent_id": str(record.get("agent_id") or "")})
    return records
