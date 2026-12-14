"""Validate a #sudo proposal and plan its changes to the task ledger."""

from __future__ import annotations

from typing import TypedDict

from . import memberships, taskreview
from .db import ViewStore
from .entitylib import project_codes, task_membership
from .tasklib import RESURFACE_EVERY_MAX, after_status_change, refresh_lane_kind
from .vocab import enum_problems

FIELDS = (
    "projects", "status", "lane", "assignee", "priority", "due_date",
    "resurface_on", "resurface_to", "resurface_every_days", "today_on",
    "sprint_id", "archive",
)

Change = TypedDict("Change", {"task": str, "field": str, "from": str | bool, "to": str | bool, "reason": str})


class Refused(ValueError):
    """A proposed change has no valid operator action."""


def parse_changes(value: object) -> list[Change]:
    if not isinstance(value, list) or not value:
        raise Refused("Send a list of task changes.")
    changes: list[Change] = []
    seen: set[tuple[str, str]] = set()
    for number, item in enumerate(value, 1):
        if not isinstance(item, dict) or set(item) != {"task", "field", "from", "to", "reason"}:
            raise Refused(f"Change {number} needs task, field, from, to and reason.")
        task, field, reason = item["task"], item["field"], item["reason"]
        before, after = item["from"], item["to"]
        if not isinstance(task, str) or not task.strip() or not isinstance(reason, str) or not reason.strip():
            raise Refused(f"Change {number} needs a task ID and a reason in text.")
        if field not in FIELDS:
            raise Refused(f"Change {number} cannot set {field}.")
        kind = bool if field == "archive" else str
        if not isinstance(before, kind) or not isinstance(after, kind):
            raise Refused(f"Change {number} needs {'booleans' if field == 'archive' else 'text'} for from and to.")
        key = task.strip(), field
        if key in seen:
            raise Refused(f"Change {number} repeats {field} on {task}.")
        seen.add(key)
        problems = enum_problems("task", {field: after})
        if problems:
            raise Refused(f"Change {number}: {problems[0][1]}")
        if field == "priority" and isinstance(after, str) and after.strip():
            after = taskreview.PRIORITY_INPUT_MAP.get(after.strip().lower(), after.strip())
        if field == "resurface_every_days" and isinstance(after, str) and after.isdigit() and int(after) > RESURFACE_EVERY_MAX:
            raise Refused(f"Change {number}: resurface_every_days is at most {RESURFACE_EVERY_MAX} days.")
        changes.append({"task": key[0], "field": field, "from": before, "to": after, "reason": reason.strip()})
    return changes


def normalize_projects(change: Change, row: dict[str, str], known: set[str]) -> Change:
    home = str(row.get("project") or "")
    projects = set(project_codes([home, row.get("projects") or ""]))
    if not home or projects - known:
        raise Refused(f"{change['task']} belongs to an unknown project.")
    if change["field"] != "projects":
        return change
    before = task_membership(home, project_codes(str(change["from"])))
    after = task_membership(home, project_codes(str(change["to"])))
    unknown = set(project_codes([before, after])) - known
    if unknown:
        raise Refused(f"{change['task']} names unknown projects: {', '.join(sorted(unknown))}.")
    return {**change, "from": before, "to": after}


def current(row: dict[str, str], field: str) -> str | bool:
    if field == "archive":
        return bool(row.get("archived_at"))
    if field == "projects":
        return task_membership(row.get("project", ""), project_codes(row.get("projects")))
    return row.get(field) or ""


def same(field: str, expected: str | bool, actual: str | bool) -> bool:
    if field == "projects":
        return set(project_codes(str(expected))) == set(project_codes(str(actual)))
    if field == "priority" and expected != "" and actual != "":
        norm_exp = taskreview.PRIORITY_INPUT_MAP.get(str(expected).strip().lower(), str(expected))
        norm_act = taskreview.PRIORITY_INPUT_MAP.get(str(actual).strip().lower(), str(actual))
        return norm_exp == norm_act
    return expected == actual


def apply_fields(
    store: ViewStore, rows: list[dict[str, str]], changes: list[Change], at: str, *, status_effects: bool = True,
) -> tuple[dict[str, dict[str, list[str]]], list[dict]]:
    """Preflight the whole proposal before changing any rows.

    Return every changed raw field, including derived effects, so undo can
    restore exactly what this write changed. The file's caller owns its lock.
    """
    by_id = {row.get("id", ""): row for row in rows}
    known = memberships.existing_codes(store.data_root)
    stale: list[dict] = []
    ready = []
    for change in changes:
        task, field = change["task"], change["field"]
        row = by_id.get(task)
        if row is None:
            stale.append({"task": task, "field": field, "reason": "The task no longer exists."})
            continue
        try:
            ready.append(normalize_projects(change, row, known))
        except Refused as exc:
            stale.append({"task": task, "field": field, "reason": str(exc)})
            continue
        actual = current(row, field)
        if not same(field, change["from"], actual):
            stale.append({"task": task, "field": field, "expected": change["from"], "actual": actual})
    if stale:
        return {}, stale

    before = {task: row.copy() for task, row in by_id.items()}
    changed_fields: dict[str, set[str]] = {}
    for change in ready:
        task, field, to = change["task"], change["field"], change["to"]
        row = by_id[task]
        changed_fields.setdefault(task, set()).add(field)
        if field == "archive":
            row["archived_at"] = (row.get("archived_at") or at) if to else ""
        else:
            row[field] = str(to)

    for task, fields in changed_fields.items():
        row = by_id[task]
        if any(row.get(field) != before[task].get(field) for field in fields & {"lane", "assignee"}):
            refresh_lane_kind(store, rows, row)
        old_status = None
        if "status" in fields:
            previous = before[task].get("status") or ""
            if previous != row.get("status"):
                old_status = previous
            for key in ("agent_done_at", "agent_done_by", "agent_done_note"):
                if row.get(key):
                    row[key] = ""
        # Side effects are part of the resulting ledger delta and journal.
        if status_effects:
            after_status_change(store, rows, row, old_status, [], deferred=[])

    delta: dict[str, dict[str, list[str]]] = {}
    for task, row in by_id.items():
        diff = {field: [before[task].get(field) or "", row.get(field) or ""]
                for field in row if (before[task].get(field) or "") != (row.get(field) or "")}
        if diff:
            delta[task] = diff
    return delta, []
