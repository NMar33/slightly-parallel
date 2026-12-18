"""One scheduling transaction granted by the operator's current message."""

from __future__ import annotations

import hashlib
import json
from datetime import date
from typing import Any

from fastapi import HTTPException

from . import hookshared, memberships, nowlib, sudolib, sudoplan
from .db import ViewStore
from .entitylib import project_codes
from .file_safety import acquire_flock, lock_path
from .sessions import operator_text, task_command
from .task_refs import task_ids
from .tasklib import RESURFACE_EVERY_MAX

FIELDS = ("due_date", "resurface_on", "resurface_every_days")


def _value(field: str, value: object) -> str:
    if value == "":
        return ""
    if field == "resurface_every_days":
        if type(value) is int and 1 <= value <= RESURFACE_EVERY_MAX:
            return str(value)
        raise sudoplan.Refused(f"{field} needs a whole number from 1 to {RESURFACE_EVERY_MAX}, or empty text to clear.")
    if isinstance(value, str) and len(value) == 10:
        try:
            if date.fromisoformat(value).isoformat() == value:
                return value
        except ValueError:
            pass
    raise sudoplan.Refused(f"{field} needs a YYYY-MM-DD date, or empty text to clear.")


def _patches(changes: object) -> dict[str, dict[str, str]]:
    if not isinstance(changes, list) or not changes:
        raise sudoplan.Refused("Send at least one task and the scheduling fields to set.")
    patches: dict[str, dict[str, str]] = {}
    for item in changes:
        if not isinstance(item, dict) or not set(item) <= {"id", *FIELDS} or len(item) < 2:
            raise sudoplan.Refused("Each change needs id and at least one scheduling field. #due only grants scheduling.")
        task = item.get("id")
        if not isinstance(task, str) or task_ids(task) != [task] or task in patches:
            raise sudoplan.Refused("Each change needs a distinct task ID.")
        patches[task] = {field: _value(field, item[field]) for field in FIELDS if field in item}
    return patches


def _scope(store: ViewStore, chat: sudolib.Chat, turn: int, text: str) -> set[str]:
    named = set(task_ids(text))
    command = task_command(text)[0]
    if command == "now":
        named.add(nowlib.task_id_for(chat.agent, turn))
        named.update(row["task_id"] for row in nowlib.rows(store)
                     if row.get("agent_id") == chat.agent and row.get("turn") == str(turn))
    elif command == "task":
        made = store.query(
            "SELECT task_id FROM task_events_mutual WHERE field = 'created_with_due' AND actor = ? AND new_value = ?",
            (chat.agent, f"{chat.agent}#{turn}"),
        )
        named.update(str(row["task_id"]) for row in made)
    return named


def _plan(store: ViewStore, chat: sudolib.Chat, rows: list[dict[str, str]],
          patches: dict[str, dict[str, str]]) -> list[sudoplan.Change]:
    tasks = {row["id"]: row for row in rows}
    plan: list[sudoplan.Change] = []
    for task_id, fields in patches.items():
        row = tasks.get(task_id)
        if row is None:
            raise HTTPException(status_code=404, detail=f"No task {task_id}.")
        ok, reason = memberships.may_write_row(
            store, chat.agent, row.get("project", ""), "task", project_codes(row.get("projects")),
        )
        if not ok:
            raise HTTPException(status_code=403, detail=reason)
        for field, value in fields.items():
            plan.append({"task": task_id, "field": field, "from": row.get(field) or "",
                         "to": value, "reason": "The operator's #due"})
    return plan


def apply(store: ViewStore, chat: sudolib.Chat, number: int, changes: Any) -> dict:
    patches = _patches(changes)
    state = store.data_root / sudolib.STATE
    identity = json.dumps([chat.agent, chat.project, chat.session_ref, number])
    token = "due_" + hashlib.sha256(identity.encode()).hexdigest()[:24]
    with acquire_flock(lock_path(state), mode="a"):
        with sudolib.captured_turns(store, chat) as (turns, meta):
            active = (turns and turns[-1].number == number and meta.get("pending_turn") == number
                      and meta.get("pending_session_ref") == chat.session_ref)
            text = hookshared.command_text(operator_text(turns[-1]), quote_spans=turns[-1].quote_spans) if active else ""
            if not hookshared.DUE_TAG_RE.search(text):
                raise HTTPException(status_code=403, detail="No active #due grant from this operator message.")
            if outside := patches.keys() - _scope(store, chat, number, text):
                raise HTTPException(status_code=403, detail="Outside this #due grant: " + ", ".join(sorted(outside)))
            rows = sudolib._ledger(state)
            sudolib.finish_transactions(store, state, rows)
            if any(row.get("id") == token for row in rows):
                raise HTTPException(status_code=409, detail="This operator message's #due grant was already used.")
            grant = {"id": token, "command": "due", "agent": chat.agent, "project": chat.project,
                     "session_ref": chat.session_ref}
            rows.append(grant)
            sudolib._transact(store, state, rows, grant, number,
                              prepare=lambda tasks: _plan(store, chat, tasks, patches))
            if grant.get("state") != "applied":
                raise HTTPException(status_code=409, detail="#due could not apply the batch. The task values changed.")
    store.rebuild()
    return {"turn": number, "changes": changes}
