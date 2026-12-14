"""The operator's easy mark and a chat's claim on an unfinished task."""

from __future__ import annotations

from fastapi import HTTPException

from . import memberships, thinklib
from .date_utils import now_iso
from .db import ViewStore
from .entities import ENTITIES, is_done
from .entitylib import project_codes
from .rowedit import rewrite_one

MARK_FIELDS = ("easy_at", "easy_by")
CLAIM_FIELDS = ("easy_taken_at", "easy_taken_by")


def _unavailable(row: dict, pending: bool | None) -> str:
    if is_done(row.get("status")):
        return "is done"
    if row.get("archived_at"):
        return "is archived"
    has_think = thinklib.marked(row) if pending is None else pending
    if has_think:
        return "has #think and cannot be taken"
    if not row.get("easy_at"):
        return "does not have #easy"
    return ""


def available(store: ViewStore, project: str) -> list[dict]:
    pending = thinklib.pending_marks(store)
    fold = memberships.folds_case(store.data_root)
    if fold:
        project = project.casefold()
    rows = store.query(
        "SELECT id, title, project, projects, status, easy_at, easy_taken_by, think_at, archived_at "
        "FROM tasks_mutual WHERE COALESCE(easy_at, '') <> '' AND COALESCE(easy_taken_by, '') = '' "
        "ORDER BY created_date, created_time, id",
    )
    out = []
    for row in rows:
        codes = (row["project"] or "", *project_codes(row["projects"]))
        if project in (code.casefold() if fold else code for code in codes) and not _unavailable(row, pending.get(row["id"])):
            out.append({key: row[key] for key in ("id", "title", "project", "status")})
    return out


def mark_row(row: dict[str, str], marked: bool, *, at: str | None = None) -> bool:
    if marked == bool(row.get("easy_at")):
        return False
    if marked:
        row.update(easy_at=at or now_iso(), easy_by="operator")
    else:
        row.update(dict.fromkeys((*MARK_FIELDS, *CLAIM_FIELDS), ""))
    return True


def mark(store: ViewStore, task_id: str, marked: bool | None) -> dict[str, str]:
    def change(_rows: list[dict[str, str]], row: dict[str, str]) -> bool:
        if marked is not None:
            return mark_row(row, marked)
        if not row.get("easy_taken_by"):
            return False
        row.update(dict.fromkeys(CLAIM_FIELDS, ""))
        return True

    from . import taskreview

    ent = ENTITIES["task"]
    with taskreview.task_write_guard(store):
        taskreview.resume_task_ops(store, task_id)
        return rewrite_one(store, ent.csv, ent.columns, task_id, change, "task")


def take(store: ViewStore, task_id: str, agent: str) -> dict[str, str]:
    # Apply a just-captured #think before entering the CSV lock. The check
    # inside the mutation also sees changes from another request.
    thinklib.reason(store, task_id, agent, "taking this task")
    # A pending set can protect a not-yet-updated row. A clear becomes
    # authoritative for a write once it has been applied to the ledger.
    pending = thinklib.pending_marks(store).get(task_id) or None

    def claim(_rows: list[dict[str, str]], row: dict[str, str]) -> bool:
        ok, detail = memberships.may_write_row(
            store, agent, row.get("project", ""), "task", project_codes(row.get("projects")),
        )
        if not ok:
            raise HTTPException(status_code=403, detail=detail)
        if detail := _unavailable(row, pending):
            raise HTTPException(status_code=409, detail=f"{task_id} {detail}")
        owner = row.get("easy_taken_by")
        if owner == agent:
            return False
        if owner:
            raise HTTPException(status_code=409, detail=f"{task_id} is already taken by {owner}")
        row.update(easy_taken_at=now_iso(), easy_taken_by=agent)
        return True

    from . import taskreview

    ent = ENTITIES["task"]
    with taskreview.task_write_guard(store):
        taskreview.resume_task_ops(store, task_id)
        return rewrite_one(store, ent.csv, ent.columns, task_id, claim, "task")
