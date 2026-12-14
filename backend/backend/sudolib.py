"""Chat-scoped operator approval for an agent's proposed task changes."""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

from fastapi import HTTPException

from . import memberships, sudoplan
from .csvio import read_rows, rewrite_rows
from .date_utils import now_iso
from .db import ViewStore
from .entities import ENTITIES, is_done
from .entitylib import project_codes
from .file_safety import FileSafetyError, acquire_flock, atomic_write_json, lock_path, read_with_windows_retry
from .hookshared import standalone_operator_tag
from .sessions import Turn, operator_text, is_helper, parse_turns
from .taskevents import append_prepared_history

STATE = "sudo.json"
TRANSACTION = "sudo_transaction"
log = logging.getLogger("sp.sudo")


class ChatBusy(HTTPException):
    def __init__(self) -> None:
        super().__init__(status_code=503, detail="The chat capture is busy. Wait a moment and try again.")


@dataclass(frozen=True)
class Chat:
    agent: str
    project: str
    session_ref: str


def _chat_of(proposal: dict) -> Chat:
    return Chat(str(proposal.get("agent") or ""), str(proposal.get("project") or ""),
                str(proposal.get("session_ref") or ""))


def _ledger(path: Path) -> list[dict]:
    try:
        rows = json.loads(read_with_windows_retry(lambda: path.read_text(encoding="utf-8-sig")))
    except FileNotFoundError:
        return []
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise sudoplan.Refused("The #sudo ledger could not be read.")
    return rows


def _save(path: Path, rows: list[dict]) -> None:
    atomic_write_json(path, rows, indent=0)


@contextmanager
def captured_turns(store: ViewStore, chat: Chat) -> Iterator[tuple[list[Turn], dict]]:
    """Resolve the live chat and hold its capture lock across a grant check."""
    binding = (chat.agent, chat.project, chat.session_ref)
    if not all(binding):
        yield [], {}
        return
    paths = [Path(item["_chat_path"]) for item in store.agents()
             if item.get("_chat_path") and (item.get("agent_id"), item.get("project"), item.get("session_ref")) == binding]
    if len(paths) != 1:
        yield [], {}
        return
    path = paths[0]
    meta_path = path.with_name("meta.json")
    try:
        with acquire_flock(lock_path(meta_path), mode="a"):
            turns, meta = _read_captured_turns(path, meta_path, chat)
            yield turns, meta
    except FileSafetyError as exc:
        raise ChatBusy() from exc


def _read_captured_turns(path: Path, meta_path: Path, chat: Chat) -> tuple[list[Turn], dict]:
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8-sig"))
        if not isinstance(meta, dict) or is_helper(meta):
            return [], {}
        if (meta.get("agent_id"), meta.get("project"), meta.get("session_ref")) != (chat.agent, chat.project, chat.session_ref):
            return [], {}
        start = int(meta.get("live_from") or 0) if meta.get("capture") == "import" else 1
        if start < 1:
            return [], {}
        turns = [turn for turn in parse_turns(path)
                 if turn.number >= start and turn.session_ref == chat.session_ref and operator_text(turn).strip()]
        return turns, meta
    except (OSError, ValueError, TypeError):
        return [], {}


def _turns(store: ViewStore, chat: Chat) -> list[Turn]:
    with captured_turns(store, chat) as (turns, _meta):
        return turns


def _matches(turn: Turn, tag: str) -> bool:
    # Approval is a command on its own. A quote, explanation or pasted
    # transcript containing the word cannot approve a write.
    return standalone_operator_tag(operator_text(turn), tag)


def _summary(changes: list[sudoplan.Change]) -> list[dict]:
    return [{"number": index, **change} for index, change in enumerate(changes, 1)]


def propose(store: ViewStore, chat: Chat, changes: object) -> dict:
    proposed = sudoplan.parse_changes(changes)
    state = store.data_root / STATE
    path = store.data_root / ENTITIES["task"].csv
    with acquire_flock(lock_path(state), mode="a"):
        rows = _ledger(state)
        turns = _turns(store, chat)
        if not turns:
            raise sudoplan.Refused("Start from an operator message in this captured chat before proposing changes.")
        anchor = turns[-1].number
        _reconcile(store, state, rows, chat)
        tasks = {row["id"]: row for row in read_rows(path)}
        known = memberships.existing_codes(store.data_root)
        checked = []
        for change in proposed:
            target = tasks.get(change["task"])
            if target is None:
                raise sudoplan.Refused(f"No task {change['task']}.")
            ok, reason = memberships.may_write_row(
                store, chat.agent, target.get("project", ""), "task", project_codes(target.get("projects")),
            )
            if not ok:
                raise sudoplan.Refused(reason)
            checked.append(sudoplan.normalize_projects(change, target, known))

        # A reply with only #sudo approves the summary already shown
        # for this turn. A retry may reuse it, and a different proposal
        # has to wait for the next operator message.
        proposal = next((row for row in rows if _chat_of(row) == chat and row.get("state") == "pending"), None)
        if proposal is None:
            proposal = {"id": "p_" + uuid.uuid4().hex[:12], "agent": chat.agent, "project": chat.project,
                        "session_ref": chat.session_ref, "anchor": anchor, "changes": checked,
                        "state": "pending", "at": now_iso()}
            rows.append(proposal)
            _save(state, rows)
        elif proposal["changes"] != checked:
            raise sudoplan.Refused(f"Proposal {proposal['id']} is already waiting for this chat's next operator message.")
    return {"id": proposal["id"], "summary": _summary(checked), "confirmation": "#sudo", "state": "pending"}


def _history(store: ViewStore, proposal: dict, plan: dict, reverse: bool) -> None:
    wording = (
        f"reverted by the operator's #undo-yes on {proposal['agent']}'s proposal {proposal['id']}, turn {plan['turn']}"
        if reverse else
        f"applied by the operator's #sudo on {proposal['agent']}'s proposal {proposal['id']}, turn {plan['turn']}"
    )
    actor, command = "operator", "sudo"
    if proposal.get("command") == "due":
        actor, command = proposal["agent"], "due"
        wording = f"scheduled with the operator's #due in turn {plan['turn']}"
    events = []
    for task in plan["tasks"]:
        changes = plan["delta"].get(task, {})
        lines = [(field, before, after) for field, (before, after) in changes.items()]
        lines.append((command, "", wording))
        for index, (field, before, after) in enumerate(lines):
            fingerprint = hashlib.sha256(f"{plan['token']}|{task}|{index}".encode()).hexdigest()[:16]
            events.append((
                "ev_" + fingerprint, task, plan["at"], actor, field, before, after,
            ))

    append_prepared_history(store, events)


def _reverse(tasks: list[dict[str, str]], delta: dict) -> tuple[dict, list[dict]]:
    by_id = {task.get("id", ""): task for task in tasks}
    changed = []
    for task_id, fields in delta.items():
        task = by_id.get(task_id)
        for field, (_old, expected) in fields.items():
            actual = (task.get(field) or "") if task is not None else None
            if actual != expected:
                changed.append({"task": task_id, "field": field, "expected": expected, "actual": actual})
    if changed:
        return {}, changed
    reverted = {}
    for task_id, fields in delta.items():
        reverted[task_id] = {field: [after, before] for field, (before, after) in fields.items()}
        for field, (before, _after) in fields.items():
            by_id[task_id][field] = before
    return reverted, []


def _transact(
    store: ViewStore, path: Path, rows: list[dict], proposal: dict, turn: int, *, reverse: bool = False,
    prepare: Callable[[list[dict[str, str]]], list[sudoplan.Change]] | None = None,
) -> None:
    ent = ENTITIES["task"]
    plan_key = "reverse_plan" if reverse else "plan"
    token = f"{proposal['id']}/{'undo' if reverse else 'apply'}"
    active = "reverting" if reverse else "applying"

    from . import taskreview

    staged_sync_ops: list[tuple[str, str]] = []

    def mutate(tasks: list[dict[str, str]]) -> bool:
        plan = proposal.get(plan_key) or {}
        if plan:
            marked = {task.get("id") for task in tasks if task.get(TRANSACTION) == token}
            if set(plan["tasks"]) <= marked:
                return False  # The task rows landed before history was recorded.
            if marked:
                raise sudoplan.Refused("The task ledger holds only part of a #sudo transaction.")
        prior_by_id = {str(t.get("id") or ""): dict(t) for t in tasks if t.get("id")}
        at = now_iso()
        due = proposal.get("command") == "due"
        if reverse:
            delta, stale = _reverse(tasks, proposal["plan"]["delta"])
        else:
            if prepare is not None:
                proposal["changes"] = prepare(tasks)
            delta, stale = sudoplan.apply_fields(store, tasks, proposal["changes"], at, status_effects=not due)
        if stale:
            if due and not plan:
                raise HTTPException(status_code=409, detail="The task values changed before #due could apply.")
            proposal["state"] = "applied" if reverse else "stale"
            proposal["undo" if reverse else "outcome"] = {"state": "stale", "turn": turn, "stale": stale}
            _save(path, rows)
            return False
        # Even a no-op proposal has a history line on each named task.
        selected = {change["task"] for change in proposal["changes"]}
        touched = sorted(selected | delta.keys())
        if reverse:
            touched = sorted(delta)
        proposal[plan_key] = {"token": token, "tasks": touched, "delta": delta, "turn": turn, "at": at}
        proposal["state"] = active
        _save(path, rows)  # Recovery knows the transaction before its rows replace the ledger.
        for tid in touched:
            t_changes = delta.get(tid) or {}
            if "status" not in t_changes:
                continue
            old_st, new_st = t_changes["status"]
            status_idx = next(i for i, f in enumerate(t_changes) if f == "status")
            status_ev_id = "ev_" + hashlib.sha256(f"{token}|{tid}|{status_idx}".encode()).hexdigest()[:16]
            sync_op_id = f"op_{status_ev_id}"
            reason_txt = (
                f"reverted via #undo-yes ({proposal['id']})"
                if reverse
                else f"applied via #sudo ({proposal['id']})"
            )
            staged_id = taskreview.stage_board_operator_sync_intent(
                store,
                tid,
                closing=is_done(str(new_st)),
                is_send_back=False,
                old_board_status=str(old_st),
                new_board_status=str(new_st),
                always_record_state=True,
                prior_row=prior_by_id.get(tid),
                reason=reason_txt,
                sync_op_id=sync_op_id,
                actor="operator",
                board_sync_guard={TRANSACTION: token},
            )
            if staged_id:
                staged_sync_ops.append((tid, staged_id))
        for task in tasks:
            if task.get("id") in touched:
                task[TRANSACTION] = token
        return bool(touched)

    with taskreview.acquire_task_domain_lock(store.data_root), store.source_files_lock:
        taskreview.resume_task_ops(store)
        rewrite_rows(store.data_root / ent.csv, ent.columns, mutate)
        for tid, op_id in staged_sync_ops:
            taskreview.project_staged_op(store, tid, op_id)
        if proposal["state"] == active:
            _history(store, proposal, proposal[plan_key], reverse)
            proposal["state"] = "reverted" if reverse else "applied"
            proposal["undo" if reverse else "outcome"] = {"state": proposal["state"], "turn": turn}
            _save(path, rows)


def finish_transactions(store: ViewStore, path: Path, rows: list[dict]) -> bool:
    changed = False
    # Complete every interrupted transaction before any new write can
    # replace its marker, even when a single chat requested this result.
    for proposal in rows:
        state = proposal.get("state")
        if state in ("applying", "reverting"):
            reverse = state == "reverting"
            plan = proposal["reverse_plan" if reverse else "plan"]
            _transact(store, path, rows, proposal, int(plan["turn"]), reverse=reverse)
            changed = True
    return changed


def _reconcile(store: ViewStore, path: Path, rows: list[dict], only_chat: Chat | None = None) -> bool:
    changed = finish_transactions(store, path, rows)
    for proposal in rows:
        chat = _chat_of(proposal)
        if only_chat is not None and chat != only_chat:
            continue
        state = proposal.get("state")
        undo = proposal.get("undo") or {}
        if state == "pending":
            anchor = proposal["anchor"]
        elif state == "applied" and undo.get("state") == "proposed":
            anchor = undo["anchor"]
        else:
            continue
        try:
            nxt = next((turn for turn in _turns(store, chat) if turn.number > anchor), None)
        except ChatBusy:
            if only_chat is not None:
                raise
            continue
        if nxt is None:
            continue
        if state == "pending":
            if _matches(nxt, "#sudo"):
                _transact(store, path, rows, proposal, nxt.number)
                changed = True
            else:
                proposal["state"] = "expired"
                proposal["expired_turn"] = nxt.number
                _save(path, rows)
        else:
            if _matches(nxt, "#undo-yes"):
                _transact(store, path, rows, proposal, nxt.number, reverse=True)
                changed = True
            else:
                proposal["undo"] = {"state": "expired", "anchor": undo["anchor"]}
                _save(path, rows)
    return changed


def reconcile(store: ViewStore, only_chat: Chat | None = None) -> bool:
    from . import taskreview

    path = store.data_root / STATE
    if not path.is_file():
        return False
    with taskreview.acquire_task_domain_lock(store.data_root), acquire_flock(lock_path(path), mode="a"):
        changed = _reconcile(store, path, _ledger(path), only_chat)
    if changed:
        store.rebuild()
    return changed


def outcome(store: ViewStore, chat: Chat, turn: int) -> dict[str, Any]:
    """The capture notice reads the recorded result of an operator command."""
    for proposal in reversed(_ledger(store.data_root / STATE)):
        if proposal.get("command") == "due" or _chat_of(proposal) != chat or proposal["anchor"] >= turn:
            continue
        result = proposal.get("outcome") or {}
        if result.get("turn") == turn:
            if result["state"] == "applied":
                delta = proposal["plan"]["delta"]
                fields = []
                for change in proposal["changes"]:
                    task, field = change["task"], change["field"]
                    value = change["to"]
                    if field in delta.get(task, {}):
                        value = delta[task][field][1]
                    fields.append({"task": task, "field": field, "value": value})
                return {"id": proposal["id"], **result, "fields": fields}
            return {"id": proposal["id"], **result}
        if proposal["state"] == "expired":
            when = proposal.get("expired_turn")
            reply = f"turn {when}" if when else "the next operator turn"
            return {"id": proposal["id"], "state": "refused", "turn": turn,
                    "reason": f"Proposal {proposal['id']} expired because {reply} was not a standalone #sudo."}
        break
    return {}


def capture_outcome(store: ViewStore, chat: Chat, number: int) -> dict:
    try:
        turn = next((item for item in _turns(store, chat) if item.number == number), None)
        if turn is None or not _matches(turn, "#sudo"):
            return {"state": "refused", "turn": number, "reason": "The operator did not type #sudo in this turn."}
        reconcile(store, chat)
    except ChatBusy as exc:
        return {"state": "busy", "turn": number, "reason": exc.detail, "retryable": True}
    return outcome(store, chat, number) or {
        "state": "refused", "turn": number, "reason": "No pending proposal could be approved in this turn.",
    }


def undo_find(store: ViewStore, chat: Chat) -> dict | None:
    """A bare #undo in this chat offers the whole latest applied proposal."""
    from . import taskreview

    path = store.data_root / STATE
    if not path.is_file():
        return None
    reconcile(store, chat)
    with taskreview.acquire_task_domain_lock(store.data_root), acquire_flock(lock_path(path), mode="a"):
        rows = _ledger(path)
        turns = _turns(store, chat)
        if not turns or not _matches(turns[-1], "#undo"):
            return None
        proposal = next((row for row in reversed(rows)
                         if row.get("command") != "due" and _chat_of(row) == chat
                         and row.get("state") in ("applied", "reverted")), None)
        if proposal is None or proposal["state"] != "applied":
            return None
        tasks = {row["id"]: row for row in read_rows(store.data_root / ENTITIES["task"].csv)}
        summary = []
        for task, fields in proposal["plan"]["delta"].items():
            for field, (restore, _applied) in fields.items():
                current = tasks[task].get(field) or "" if task in tasks else None
                summary.append({"number": len(summary) + 1, "task": task, "field": field,
                                "current": current, "restore": restore})
        proposal["undo"] = {"state": "proposed", "anchor": turns[-1].number}
        _save(path, rows)
    return {"sudo_batch": proposal["id"], "summary": summary, "confirmation": "#undo-yes"}


def undo_outcome(store: ViewStore, chat: Chat) -> dict | None:
    """Read the #sudo undo result for this chat's current confirmation."""
    path = store.data_root / STATE
    if not path.is_file():
        return None
    reconcile(store, chat)
    turns = _turns(store, chat)
    if not turns or not _matches(turns[-1], "#undo-yes"):
        return None
    for proposal in reversed(_ledger(path)):
        undo = proposal.get("undo") or {}
        if _chat_of(proposal) == chat and undo.get("turn") == turns[-1].number:
            return {"sudo_batch": proposal["id"], **undo}
    return None
