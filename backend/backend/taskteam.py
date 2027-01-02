"""Who works on a task, and which tasks are steps of another one.

``task_participants.csv`` holds one row for each change: an agent in a place, its role, model and effort, its copy
and commit, and the review round it is in. The newest row of an agent in a place is how it stands now; the rows
before it stay. ``part_of`` on a task names the task it is a step of. There is one level: a step has no steps."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable, NamedTuple

from fastapi import HTTPException

from . import chatstore, hookshared, usagelib
from .csvio import as_int
from .entities import TASK_PARTICIPANT_COLUMNS, is_done

PARTICIPANTS_CSV = "task_participants.csv"
DROPPED = "done-archived"
ROLES = ("working", "coordinating", "reviewing", "integrating")
_TEXTS = ("agent_id", "slot", "role", "model", "effort", "substage", "worktree", "branch", "sha")


def newest(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """The newest row of each agent in each place, the earliest participant first."""
    held: dict[tuple[str, str], dict[str, Any]] = {}
    for row in sorted(rows, key=lambda r: as_int(r.get("seq"))):
        held[str(row.get("agent_id") or ""), str(row.get("slot") or "")] = row
    return list(held.values())


class Change(NamedTuple):
    """What is new about one agent in one place. What is not named stays as it stood."""
    agent_id: str
    slot: str
    fields: dict[str, str]


def rows_for(task_id: str, op_id: str, at: str, held: list[dict[str, Any]], changes: Iterable[Change]) -> list[dict[str, str]]:
    """The rows one operation adds. The same operation always makes the same rows."""
    stands = {(str(r.get("agent_id") or ""), str(r.get("slot") or "")): r for r in newest(held)}
    seq = max((as_int(r.get("seq")) for r in held), default=0)
    made: list[dict[str, str]] = []
    for one in changes:
        seq += 1
        before = stands.get((one.agent_id, one.slot), {})
        mark = hashlib.sha256(f"{op_id}:{one.agent_id}:{one.slot}".encode()).hexdigest()[:12]
        row = {key: str(before.get(key) or "") for key in TASK_PARTICIPANT_COLUMNS}
        row |= {"active": "yes", **one.fields, "id": "tp_" + mark, "task_id": task_id, "seq": str(seq), "op_id": op_id,
                "at": at, "agent_id": one.agent_id, "slot": one.slot}
        made.append(row)
    return made


def leaving(held: list[dict[str, Any]], *, role: str = "") -> list[Change]:
    """Everybody at work, or everybody in this role, stops."""
    return [Change(row["agent_id"], row["slot"], {"active": "", "substage": ""}) for row in newest(held)
            if row.get("active") == "yes" and role in ("", row.get("role"))]


def rounds(rows: Iterable[dict[str, Any]]) -> int:
    """How often a critic sent this task back, over all the work given for it."""
    stood: dict[tuple[str, str], int] = {}
    count = 0
    for row in sorted(rows, key=lambda r: as_int(r.get("seq"))):
        if row.get("role") != "working":
            continue
        who, number = (str(row.get("agent_id") or ""), str(row.get("slot") or "")), as_int(row.get("critic_round"))
        count += bool(number) and number != stood.get(who, 0)
        stood[who] = number
    return count


def view(row: dict[str, Any]) -> dict[str, Any]:
    return {
        **{key: str(row.get(key) or "") for key in _TEXTS},
        "critic_round": as_int(row.get("critic_round")),
        "active": str(row.get("active") or "") == "yes",
        "updated_at": str(row.get("at") or ""),
    }


def views(rows: Iterable[dict[str, Any]], *, closed: bool = False) -> list[dict[str, Any]]:
    """Every participant as it stands, those at work before those who left. Nobody works on a closed task."""
    shown = [view(row) for row in newest(rows)]
    if closed:
        shown = [{**one, "active": False} for one in shown]
    return sorted(shown, key=lambda one: not one["active"])


def runs_on(root: Path, agent: str) -> tuple[str, str]:
    """The model and effort of the chat's last recorded reply, each "" when its tool does not say."""
    for _, folder in chatstore.folders_of(root, agent, has=usagelib.USAGE_FILE):
        for line in reversed(hookshared.tail_lines(folder / usagelib.USAGE_FILE)):
            try:
                raw = json.loads(line)
            except ValueError:
                continue
            reply = usagelib._record(raw) if isinstance(raw, dict) else None    # None for a line no model wrote.
            if reply and reply["model"] and not reply["helper"]:
                return reply["model"], reply["effort"]
    return "", ""


def parent_refusal(rows: list[dict[str, str]], task_id: str, parent: str) -> str:
    """Why ``parent`` cannot be what ``task_id`` is a step of, or "". ``task_id`` is "" for a task being made."""
    if not parent:
        return ""
    if parent == task_id:
        return "a task is not a step of itself"
    found = next((row for row in rows if row.get("id") == parent), None)
    if found is None:
        return f"part_of names no task: {parent}"
    if str(found.get("archived_at") or "").strip():
        return f"{parent} is archived"
    if above := str(found.get("part_of") or "").strip():
        return f"{parent} is itself a step of {above}: name {above} instead"
    if task_id and any(row.get("part_of") == task_id for row in rows):
        return f"{task_id} has steps of its own, so it cannot be a step"
    return ""


def check_parent(rows: list[dict[str, str]], task_id: str, parent: object) -> str:
    if parent is None:
        return ""
    if not isinstance(parent, str):
        raise HTTPException(status_code=422, detail="part_of is one task id, as text")
    if why := parent_refusal(rows, task_id, parent.strip()):
        raise HTTPException(status_code=422, detail=why)
    return parent.strip()


def steps_of(rows: Iterable[dict[str, str]], parents: set[str]) -> dict[str, list[dict[str, str]]]:
    """The steps of each of ``parents`` that still count: not archived and not dropped."""
    found: dict[str, list[dict[str, str]]] = defaultdict(list)
    for row in rows:
        parent = str(row.get("part_of") or "")
        if (parent and parent in parents and not str(row.get("archived_at") or "").strip()
                and str(row.get("status") or "").strip().lower() != DROPPED):
            found[parent].append(row)
    return found


def stands(row: dict[str, str], states: dict[str, str]) -> str:
    """The step's column on the Agent board, as far as the count needs it."""
    return states.get(str(row.get("id") or "")) or ("doing" if str(row.get("easy_taken_by") or "").strip() else "todo")


def summary(steps: list[dict[str, str]], states: dict[str, str]) -> dict[str, int] | None:
    """``{total, done, active}`` of a task's steps. ``states``: the newest Agent board status by task."""
    if not steps:
        return None
    done = [row for row in steps if is_done(str(row.get("status") or "")) or stands(row, states) == "done"]
    active = [row for row in steps if row not in done and stands(row, states) in ("doing", "review")]
    return {"total": len(steps), "done": len(done), "active": len(active)}
