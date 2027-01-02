"""Task board mutations: field updates with an append-only event history."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable
from datetime import datetime
from typing import Any

import time

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse

from .. import easychat, easylib, hookshared, limits, mcp_args, taskdesk, taskretry, taskreview, taskteam, thinklib, titlelib, writekeys
from ..answers import create_answer
from ..csvio import read_rows, read_task_row, rewrite_rows
from ..date_utils import now_iso
from ..db import ViewStore
from ..entities import (
    CONTROL_CENTER_BATCH_COLUMNS, DONE_MOVE_COLUMN, DONE_STATUSES, DOC_ITEM_COLUMNS, ENTITIES,
    TASK_AGENT_STATE_COLUMNS, TASK_ASSESSMENT_COLUMNS, TASK_ENTRY_COLUMNS, TASK_EVENT_COLUMNS,
    TASK_HANDOVER_ITEM_COLUMNS, TASK_ITEM_COMMENT_COLUMNS, TASK_LINK_COLUMNS, TASK_NOTE_COLUMNS, TASK_PARTICIPANT_COLUMNS, is_done,
)
from ..project_admin import (
    TRASH_DIR,
    DeleteRefused,
    _archive_folder,
    _discard_marker,
    _marker,
    archive_file,
    check_archive_conflicts,
    split_rows,
    trash_stamp,
)
from ..turns import Turn, append_turn, description_of, replace_turn, turn_ref
from .deps import (
    AGENT_REFUSED, etag_for, get_read_store, get_store, iso_moment, json_response, known_project, maybe_304,
    not_found, refuse_agent, operator_only,
)
from .lenses import doc_path, task_membership
from ..refusals import Reasons
from ..vocab import enum_problems
# What a task's status, archive and comeback date set off — whoever moves it:
# the board, an agent, #done, #undo (tasklib.py; the libraries call it there).
from ..tasklib import (  # noqa: F401
    AGENT_TAGS, AGENT_TAGS_MAX, AGENT_TITLE_MAX, agent_tags, DESCRIPTION_MAX, TASK_STATUSES, TITLE_MAX, board_lanes,
    gate_agent_create, lane_for, operator_command, set_archived, task_doc, write_task_doc,
    after_status_change, choose_lane, create_task, promote_lane, save_board_lane,
    require_current_projects, resurface_sweep, OWN_CARD_FIELDS, own_card_refusal, RESURFACE_EVERY_MAX, refresh_lane_kind,
)


router = APIRouter()

_MUTABLE_FIELDS = {
    "status", "position", "assignee", "priority", "lane", "title", "tags",
    "due_date", "impact", "effort", "tokens", "novelty", "projects",
    "sprint_id", "resurface_on", "resurface_to", "resurface_every_days",
    "remember", "today_on", "stack_id",
    "auto_manage", "evidence_required", "evidence_prompt", "part_of",
}

# Switches only the operator throws. auto_manage lets a card move on an
# agent's report; resurface_* moves it on a date; evidence_* decides what a
# report must carry; stack_id chains cards. An agent that could set these
# could move its own card by a side door. sprint_id is planning: the
# contract says sprints are the operator's, and the create gate already
# drops it — the update gate used to let it through.
_OPERATOR_FIELDS = frozenset({
    "auto_manage", "evidence_required", "evidence_prompt",
    "resurface_on", "resurface_to", "resurface_every_days", "stack_id",
    "sprint_id", "priority", "due_date",
    # Planning and placing (contract 44-task: the operator's): the lane and
    # the assignee, the value axes, the projects a card shows on, its
    # position in the column, and the operator's own note.
    "lane", "assignee", "impact", "effort", "novelty", "tokens", "position", "projects", "remember", "part_of",
})
# Keys an update body may carry that are not task columns.
_UPDATE_META_KEYS = frozenset({"actor", "agent_id", "description", "turn", "comment", "think", "projects_from", "request_id"})
#: Above an agent's comment, after the operator's text (the operator's wording).
COMMENT_MARK = "--- comment from agent:"
_COMMENT_RECEIPTS = "sp_comment_receipts: "
_KEYED_COMMENT = "request:"


def _saved_receipts(fm: str, now: int) -> dict[str, taskretry.Receipt]:
    """The receipts of accepted comments and rounds, kept in the document they were written with."""
    stored = next((line[len(_COMMENT_RECEIPTS):] for line in fm.split("\n") if line.startswith(_COMMENT_RECEIPTS)), "")
    return taskretry.recent(stored, now, keep_prefix=_KEYED_COMMENT)


def _with_receipts(task_id: str, fm: str, receipts: dict[str, taskretry.Receipt]) -> str:
    lines = (fm or f"---\nid: {task_id}\n---").split("\n")
    head = [line for line in lines[:-1] if not line.startswith(_COMMENT_RECEIPTS)]
    return "\n".join([*head, _COMMENT_RECEIPTS + taskretry.dump(receipts), lines[-1]])


# Server-side actors that are not agents (the board writes as "operator";
# stack promotion and resurfacing stamp their own names).
from .deps import identity_of  # the one reading, for every task gate
from ..taskevents import DEFAULT_ACTOR as _DEFAULT_ACTOR, append_events as _append_events  # noqa: E402
from ..taskevents import append_history, events_for  # noqa: E402
from .deps import HOUSE_ACTORS as _HOUSE_ACTORS  # noqa: E402 — the one list of house actors
from ..actors import is_agent as actors_is_agent  # noqa: E402


# Task status belongs to the operator. An agent may move a card only when the
# task opts in (auto_manage) — and the honest path even then is POST
# /api/tasks/{id}/report, which moves it to review and stamps the badge.
STATUS_REFUSAL = ("task status belongs to the operator: this task does not "
                  "allow auto-manage. Report your result instead: "
                  "MCP tool task {{op: \"done\", id: \"{task_id}\", summary}}.")

# Even with auto on, an agent moves a card at most to review: the verdict
# past it is the operator's. The
# vocabulary has no order, so the statuses past review are named: the
# finished ones and "review later" (the board's column after Review).
PAST_REVIEW = frozenset((*DONE_STATUSES, "review-later"))
AGENT_AUTO_STATUSES = TASK_STATUSES - PAST_REVIEW
PAST_REVIEW_REFUSAL = "done is the operator's: hand it over with task op done"
PAST_REVIEW_INSTEAD = "MCP tool task {{op: \"done\", id: \"{task_id}\", summary}} moves it to review."


def _past_review(body: dict, row: dict, actor: str) -> bool:
    """An agent on an auto card asking for a status past review (its own
    drop aside). A value outside the vocabulary is the vocabulary's."""
    status = body.get("status")
    return (isinstance(status, str) and status in TASK_STATUSES and status not in AGENT_AUTO_STATUSES
            and not _own_drop(body, row, actor))


def _own_drop(body: dict, row: dict, actor: str) -> bool:
    """"Drop it": an agent may archive a card it created in the ``agent``
    column (/task) when the user waves it off — the one status it sets."""
    return (str(body.get("status") or "") == "done-archived"
            and str(row.get("status") or "") == "agent"
            and str(row.get("agent_id") or "") == actor)


def _lane_action(body: dict, *, promote: bool = False) -> tuple[str, str]:
    if identity_of(body) not in _HOUSE_ACTORS:
        refuse_agent("choosing a board lane is the operator's action")
    lane = body.get("lane")
    project = body.get("project", "")
    if not isinstance(lane, str) or not lane.strip() or len(lane) > 80 or not lane.isprintable():
        raise HTTPException(status_code=422, detail="send a lane name of at most 80 characters")
    if promote and (not isinstance(project, str) or not project.strip()):
        raise HTTPException(status_code=422, detail="send the lane's project")
    return lane.strip(), project


@router.get("/api/tasks/lanes")
def tasks_saved_lanes(project: str = Query(...), store: ViewStore = Depends(get_store)) -> dict:
    return {"lanes": hookshared.saved_board_lanes(store.data_root, project)}


@router.post("/api/tasks/lanes")
def tasks_save_lane(body: dict = Body(...), store: ViewStore = Depends(get_store)) -> dict:
    lane, project = _lane_action(body, promote=True)
    op = body.get("op")
    previous = body.get("previous", "")
    if op not in ("add", "remove", "rename") or not isinstance(previous, str) or (op == "rename" and not previous):
        raise HTTPException(status_code=422, detail="send add, remove, or rename with its previous lane name")
    return {"lanes": save_board_lane(store, project, lane, op, previous)}


@router.post("/api/tasks/lanes/promote")
def tasks_promote_lane(body: dict = Body(...), store: ViewStore = Depends(get_store)) -> dict:
    lane, project = _lane_action(body, promote=True)
    return promote_lane(store, project, lane)


@router.post("/api/tasks/{task_id}/lane-choice")
def tasks_choose_lane(task_id: str, body: dict = Body(...), store: ViewStore = Depends(get_store)) -> dict:
    lane, _ = _lane_action(body)
    return choose_lane(store, task_id, lane)


@router.get("/api/tasks/easy")
def easy_tasks(project: str, store: ViewStore = Depends(get_read_store)) -> dict:
    code = known_project(store, project)
    return {"project": code, "tasks": easylib.available(store, code)}


@router.post("/api/tasks/{task_id}/easy")
def easy_mark(task_id: str, body: dict = Body(...), store: ViewStore = Depends(get_read_store)) -> dict:
    operator_only(body, "Changing #easy or clearing its claim")
    fields = body.keys() - {"actor", "agent_id"}
    if fields == {"marked"} and isinstance(body["marked"], bool):
        return {"task": easylib.mark(store, task_id, body["marked"])}
    if fields == {"release"} and body["release"] is True:
        return {"task": easylib.mark(store, task_id, None)}
    raise HTTPException(status_code=422, detail="send marked as true or false, or release as true")


@router.post("/api/tasks/{task_id}/easy-take")
def easy_take(task_id: str, body: dict = Body(...), store: ViewStore = Depends(get_read_store)) -> dict:
    agent = identity_of(body)
    if agent in _HOUSE_ACTORS:
        raise HTTPException(status_code=422, detail="an agent claims #easy by starting it: task op start")
    if body.keys() - {"actor", "agent_id"}:
        raise HTTPException(status_code=422, detail="the claim takes only the calling agent's identity")
    return {"task": easylib.take(store, task_id, agent)}


def _projects_from(body: dict) -> tuple[str, str]:
    expected = body.get("projects_from")
    if "projects" not in body or not isinstance(expected, dict) or not (
        isinstance(expected.get("project"), str) and expected["project"].strip()
        and isinstance(expected.get("projects"), str)
    ):
        raise HTTPException(status_code=422, detail="Send projects with projects_from naming its previous project and projects")
    return expected["project"], expected["projects"]


@router.post("/api/tasks/{task_id}/update", status_code=200)
def tasks_update(
    task_id: str,
    body: dict = Body(...),
    store: ViewStore = Depends(get_store),
) -> dict:
    return _update_task(task_id, body, store)


def _update_task(
    task_id: str, body: dict, store: ViewStore,
    *, return_review: Callable[[dict[str, str]], str] | None = None,
    accept_review: Callable[[dict[str, str]], None] | None = None,
) -> dict:
    """Update mutable fields and/or the L2/L3/L4 body of one task.

    Every changed field appends one row to the ``task_events.csv`` history
    log. The CSV rewrite happens under the table's sidecar lock, so
    concurrent updates cannot lose each other's changes.
    """
    ent = ENTITIES["task"]
    csv_path = store.data_root / ent.csv
    # Every reason at once, all before anything moves. A task
    # that is not there is the only reason; then who may change what (the
    # mark, the operator's switches, the card's owner), then the values.
    # The row read here decides the owner and the status; the same checks
    # run again in mutate, under the lock, for a card changed meanwhile.
    current = read_task_row(store.data_root, task_id, for_write=True)
    if current is None:
        raise not_found("task", task_id)
    why = Reasons()
    if "sudo_transaction" in body:
        why.add("the server records #sudo transactions", code="operator_field", field="sudo_transaction")
    if DONE_MOVE_COLUMN in body:
        why.add("the server records #done moves", code="operator_field", field=DONE_MOVE_COLUMN)

    actor = identity_of(body)
    is_agent = actor not in _HOUSE_ACTORS
    request_id = body.get("request_id")
    automatic = body.pop(mcp_args.AUTOMATIC_REQUEST, False) is True and bool(request_id)
    # Keep the submitted values even if a first-time edit normalizes them
    # below. A retry must match what the caller originally sent.
    submitted = dict(body) if request_id else {}
    if {"easy", *easylib.MARK_FIELDS, *easylib.CLAIM_FIELDS, easychat.SEEN, easychat.LAST_CAPTURE} & body.keys():
        why.add("the operator sets #easy or clears its claim in the task window", code="operator_field", field="easy")
    moving = {k: body[k] for k in ("status", "lane", "assignee") if k in body} if is_agent else {}
    if is_agent:
        if "think" in body:
            why.add(f"the «{thinklib.MARK}» mark is the operator's", "only the operator sets or removes it",
                    code="operator_field", field="think")
        if moving:
            why.add_pair(thinklib.reason(store, task_id, actor, f"changing its {', '.join(moving)}", moving),
                         code="think")
        held = sorted(
            k for k in body
            if k in _OPERATOR_FIELDS
            and not (k == "priority" and str(current.get("agent_id") or "").strip() == actor)
        )
        if held:
            why.add(
                f"{', '.join(held)} is the operator's switch",
                "an agent does not set it. Report your result instead: "
                f"MCP tool task {{op: \"done\", id: \"{task_id}\", summary}}.",
                code="operator_field",
            )
        if "turn" in body:
            # The rounds after the first are the operator's, added on the
            # card; an agent adds its own words after the text as a comment.
            why.add("a task's later rounds are the operator's",
                    f"add your words after the text: task {{op: \"update\", id: \"{task_id}\", note}}.",
                    code="operator_field", field="turn")
        if "description" in body and store.query_one(
                "SELECT task_id FROM task_events_mutual WHERE task_id = ? AND field IN ('started', 'filed') "
                "AND new_value LIKE '%#now%'", (task_id,)):
            # The operator's #now message is the card's text, kept as written.
            why.add("a #now task's text is the operator's message, kept as it was written",
                    f"add yours after it: task {{op: \"update\", id: \"{task_id}\", note}}",
                    code="own_card", field="description")
    # A task made from a message (titlelib): its title waits for the source
    # chat's agent, who sets it once; no other agent, and none after the
    # operator renamed it. A task with no such row keeps the usual rules.
    title_wait = titlelib.state_of(store.data_root, task_id) if "title" in body else None
    title_refused = None
    if title_wait is not None and is_agent:
        title_refused = titlelib.agent_refusal(title_wait, actor, task_id)
        why.add_pair(title_refused, code="own_card", field="title")
    # The title, the text and the day of a card are its creator's: an agent
    # changes them only on a card it created (tasklib.own_card_refusal). The
    # waiting title above is the exception.
    own_fields = [f for f in OWN_CARD_FIELDS
                  if f in body and f != "priority" and not (f == "title" and title_wait is not None)] if is_agent else []
    if own_fields:
        why.add_pair(own_card_refusal(current, actor, task_id, own_fields), code="own_card")
    if is_agent and "status" in body and not _own_drop(body, current, actor) \
            and str(current.get("auto_manage") or "") != "yes":
        why.add(STATUS_REFUSAL.format(task_id=task_id), code="operator_field", field="status")
    elif is_agent and _past_review(body, current, actor):
        why.add(PAST_REVIEW_REFUSAL, PAST_REVIEW_INSTEAD.format(task_id=task_id),
                code="operator_field", field="status")
    # The values.
    for field, line in enum_problems("task", body):
        why.add(line, code="vocabulary", field=field)
    if "priority" in body and isinstance(body["priority"], str) and body["priority"].strip():
        mapped_prio = taskreview.PRIORITY_INPUT_MAP.get(body["priority"].strip().lower())
        if mapped_prio is not None:
            body["priority"] = mapped_prio
    if is_agent and "tags" in body:
        tags = agent_tags(body.get("tags"))
        bad = [t for t in tags if t not in AGENT_TAGS]
        if bad or len(tags) > AGENT_TAGS_MAX:
            why.add(
                ("unknown tag(s) " + ", ".join(bad) + ": " if bad else "")
                + f"an agent's tags are {', '.join(AGENT_TAGS)}, at most {AGENT_TAGS_MAX}",
                "the operator's tags stay as they are; set yours from that list.",
                code="vocabulary", field="tags",
            )
        else:
            body["_agent_tags"] = tags
    if "title" in body and len(str(body.get("title") or "")) > TITLE_MAX:
        why.add(f"title is at most {TITLE_MAX} characters", code="length", field="title")
    elif title_wait is not None and is_agent and title_refused is None:
        given = str(body.get("title") or "").strip()
        if not given or len(given) > AGENT_TITLE_MAX:
            why.add(f"the title is 1–{AGENT_TITLE_MAX} characters ({len(given)} sent)", code="length", field="title")
        body["title"] = given
    every = str(body.get("resurface_every_days") or "").strip()
    if every.isdigit() and int(every) > RESURFACE_EVERY_MAX:
        # A day count past the calendar raised OverflowError: a 500. Text
        # that is not a number is stored and never acted on, as before.
        why.add(f"resurface_every_days is at most {RESURFACE_EVERY_MAX} days", code="length",
                field="resurface_every_days")
    comment = str(body.get("comment") or "").strip()
    if "comment" in body and not comment:
        why.add("a comment needs its text", code="empty", field="comment")
    elif len(comment) > limits.MAX_TEXT:
        why.add(f"a comment is at most {limits.MAX_TEXT} characters", code="length", field="comment")
    if "request_id" in body:
        if "comment" not in body:
            why.add("request_id needs a comment", code="shape", field="request_id")
        elif not mcp_args.valid_request_id(request_id):
            why.add(mcp_args.REQUEST_ID_RULE, code="shape", field="request_id")
    if any(k in body for k in ("l2", "l3", "l4", "body")):
        # Whoever sent it: a task has no levels. Said before anything moves.
        why.add("a task holds a title and a description: send `description` "
                "(the task's text). Adding the next round is the operator's act.", status=AGENT_REFUSED,
                code="shape")
    for k, v in body.items():
        if k in _MUTABLE_FIELDS and isinstance(v, (list, dict)) and not (k == "tags" and is_agent) \
                and not any(r.field == k for r in why.items):
            # A list would be stored as its Python text ("['ag_bug']"); a
            # field the vocabulary already refused is not said twice.
            why.add(f"{k} is text, not a list or an object", code="shape", field=k)
    # An exact keyed replay can outlive a first-write permission, such as a
    # title that the agent may set once. Shape checks still run before lookup.
    if not request_id or any(r.code in {"shape", "empty", "length", "vocabulary"} for r in why.items):
        why.raise_if_any()
    projects_from = _projects_from(body) if "projects_from" in body else None
    ignored = sorted(
        k for k in body
        if k not in _MUTABLE_FIELDS and k not in _UPDATE_META_KEYS and k not in ("l2", "l3", "l4", "body")
    )
    changes: list[tuple[str, str, str]] = []
    # What the status change sets off on other cards. Written after the
    # rewrite lands: a refused update used to leave a stack event behind.
    side_events: list[tuple[str, str, list[tuple[str, str, str]]]] = []
    # The task's document, held until tasks.csv is replaced.
    doc_write: list[tuple[str, str, list]] = []
    comment_key = patch_key = document_patch = request_key = keyed_comment = keyed_patch = ""
    if request_id:
        keyed_comment = _KEYED_COMMENT + taskretry.fingerprint(actor or _DEFAULT_ACTOR, request_id)
        payload = {k: v for k, v in submitted.items() if k not in ("actor", "agent_id", "request_id")}
        payload["comment"] = comment.replace("\r\n", "\n").replace("\r", "\n")
        keyed_patch = taskretry.fingerprint("", json.dumps(payload, sort_keys=True))
        comment_key, patch_key = keyed_comment, keyed_patch
    if comment and (not request_id or automatic):
        comment_key = taskretry.fingerprint(actor or _DEFAULT_ACTOR, comment)
        patch = {key: value for key, value in body.items()
                 if key not in ignored and key not in ("actor", "agent_id", "comment", "request_id")}
        patch_key = taskretry.fingerprint("", json.dumps(patch, sort_keys=True))
        text_fields = {key: body[key] for key in ("description", "turn") if key in body}
        document_patch = taskretry.fingerprint("", json.dumps(text_fields, sort_keys=True))
        request_key = taskretry.fingerprint(comment_key, patch_key)
    history_to_replay: dict[str, taskretry.Receipt] = {}
    saved_history = False
    replayed_comment = False
    staged_sync_op_id = ""
    board_history_receipt: tuple[str, int] | None = None
    replay_board_sync: tuple[bool, str] | None = None

    def _receipt_status_event_id(events: list[tuple[str, str, str, str, str]], r_key: str, r_at: int) -> str:
        nonce = f"{r_key}:{r_at}"
        for idx, (ev_tid, ev_act, ev_field, _old_v, new_v) in enumerate(events):
            if ev_tid == task_id and ev_field == "status":
                seed = f"{ev_tid}{nonce}{idx}{ev_act or _DEFAULT_ACTOR}{ev_field}{new_v}".encode()
                return "ev_" + hashlib.sha256(seed).hexdigest()[:10]
        return ""

    def _note_replay_board_sync(target: dict[str, str]) -> None:
        nonlocal replay_board_sync
        if is_agent:
            return
        cur_st = str(target.get("status") or "")
        cur_done_by = str(target.get("agent_done_by") or "")
        req_st = str(body.get("status") or "")
        if (accept_review is not None or ("status" in body and is_done(req_st))) and is_done(cur_st):
            replay_board_sync = (
                True,
                "accepted on board" if accept_review is not None else "moved by operator on board",
            )
        elif (return_review is not None or req_st == "doing") and cur_st == "doing" and not cur_done_by:
            replay_board_sync = (False, "moved by operator on board")

    def keep_alias(receipts: dict[str, taskretry.Receipt], key: str, receipt: taskretry.Receipt) -> None:
        if automatic:
            receipts[keyed_comment] = receipt._replace(result=keyed_patch, document_patch="history:" + key)

    def check_current_permissions(target: dict[str, str]) -> None:
        # Asked again on the row under the lock: the card may have changed
        # since the checks above read it.
        if moving and (refusal := thinklib.marked_reason(task_id, target, f"changing its {', '.join(moving)}", moving)):
            refuse_agent(*refusal)
        if is_agent and "priority" in body and str(target.get("agent_id") or "").strip() != actor:
            refuse_agent(
                "priority is the operator's switch",
                f"an agent does not set it. Report your result instead: MCP tool task {{op: \"done\", id: \"{task_id}\", summary}}.",
            )
        not_yours = own_card_refusal(target, actor, task_id, own_fields) if own_fields else None
        if not_yours:
            refuse_agent(*not_yours)
        if is_agent and "status" in body and not _own_drop(body, target, actor) \
                and str(target.get("auto_manage") or "") != "yes":
            refuse_agent(STATUS_REFUSAL.format(task_id=task_id))
        if is_agent and _past_review(body, target, actor):
            refuse_agent(PAST_REVIEW_REFUSAL, PAST_REVIEW_INSTEAD.format(task_id=task_id))

    def mutate(rows: list[dict[str, str]]) -> bool:
        nonlocal saved_history, replayed_comment, staged_sync_op_id, board_history_receipt
        target = next((r for r in rows if r.get("id") == task_id), None)
        if target is None:
            raise not_found("task", task_id)
        if not request_id:
            check_current_permissions(target)
        accepted_at = 0
        receipts: dict[str, taskretry.Receipt] = {}
        saved_doc = None
        original_comment = None
        if comment:
            accepted_at = taskretry.now_ns()
            md_ref, path = doc_path(store, ent, target, task_id)
            if path.is_file():
                saved_doc = task_doc(store, md_ref, target, task_id, for_write=True)
                receipts = _saved_receipts(saved_doc[0], accepted_at)
                if keyed_comment and (exact := receipts.get(keyed_comment)) is not None:
                    if exact.result != keyed_patch:
                        raise HTTPException(status_code=409, detail="request_id was already used for a different comment update")
                    alias = exact.document_patch.removeprefix("history:") if exact.document_patch.startswith("history:") else ""
                    history_to_replay[alias or keyed_comment] = exact
                    replayed_comment = True
                    _note_replay_board_sync(target)
                    return False
                original_comment = receipts.get(comment_key)
                if original_comment is not None:
                    history_to_replay[comment_key] = original_comment
                if original_comment is not None and original_comment.result == patch_key:
                    replay_key, replay = comment_key, original_comment
                else:
                    replay_key, replay = request_key, receipts.get(request_key)
                if replay is not None:
                    history_to_replay[replay_key] = replay
                    _note_replay_board_sync(target)
                    if automatic:
                        keep_alias(receipts, replay_key, replay)
                        fm, turns = saved_doc
                        doc_write.append((md_ref, _with_receipts(task_id, fm, receipts), turns))
                        replayed_comment = True
                    return False
        if request_id:
            why.raise_if_any()
            check_current_permissions(target)
        # The membership can differ because the exact write already landed.
        # Compare it only before a new mutation.
        require_current_projects(target, projects_from)
        prior_snapshot = dict(target)
        had_pending_report = taskreview.can_review(target) or any(
            str(target.get(f) or "").strip() for f in ("agent_done_at", "agent_done_by", "agent_done_note")
        )
        if accept_review is not None:
            accept_review(target)
        if return_review is not None:
            changes.append(("review_return", "", return_review(target)))
        if not is_agent and "status" in body:
            # The operator's verdict clears the agent's pending report.
            for stamp_field in ("agent_done_at", "agent_done_by", "agent_done_note"):
                old = str(target.get(stamp_field) or "")
                if old:
                    target[stamp_field] = ""
                    changes.append((stamp_field, old, ""))
        if "think" in body:
            # The operator's think mark: on (stamped now) or off.
            was = str(target.get("think_at") or "")
            if body["think"] in (True, "yes", "1", "true") and not was:
                target.update(thinklib.mark_fields())
                changes.append(("think", "", "set on the board"))
            elif body["think"] in (False, "", "no", "0", "false", None) and was:
                target["think_at"] = target["think_by"] = ""
                changes.append(("think", was, ""))
        if "part_of" in body:
            body["part_of"] = taskteam.check_parent(rows, task_id, body["part_of"])
        if "_agent_tags" in body:
            # The agent's tags replace its own (ag_*) on the card; the
            # operator's stay.
            kept = [t for t in str(target.get("tags") or "").split(",") if t.strip() and t.strip() not in AGENT_TAGS]
            body["tags"] = ",".join(kept + list(body.pop("_agent_tags")))
        for k, v in body.items():
            if k not in _MUTABLE_FIELDS:
                continue
            if isinstance(v, (list, dict)):
                # A list would be stored as its Python text ("['ag_bug']").
                raise HTTPException(status_code=422, detail=f"{k} is text, not a list or an object")
            new_v = str(v) if v is not None else ""
            if k == "projects":
                # Membership can grow or shrink but never loses the home project.
                new_v = task_membership(str(target.get("project") or ""), v)
            old_v = target.get(k, "") or ""
            if new_v != old_v:
                changes.append((k, old_v, new_v))
            target[k] = new_v

        if any(field in ("lane", "assignee") for field, _old, _new in changes):
            refresh_lane_kind(store, rows, target)

        old_status = next((old for f, old, _new in changes if f == "status"), None)
        after_status_change(store, rows, target, old_status, changes, deferred=side_events)

        doc_minted = False
        pending_comment = bool(comment and original_comment is None)
        same_document_patch = original_comment is not None and original_comment.document_patch == document_patch
        edit_description = "description" in body and not same_document_patch
        edit_turn = "turn" in body and not same_document_patch
        if edit_description or edit_turn or comment:
            md_ref, _ = doc_path(store, ent, target, task_id)
            doc_minted = md_ref != str(target.get("md_ref") or "")
            target["md_ref"] = md_ref
            fm, turns = saved_doc if saved_doc is not None else task_doc(store, md_ref, target, task_id, for_write=True)
            try:
                if edit_description:
                    new_text = str(body.get("description") or "")
                    was = description_of(turns)
                    if len(new_text) > DESCRIPTION_MAX and (is_agent or len(was) <= DESCRIPTION_MAX):
                        # Over the limit: an agent never makes a card longer; the
                        # operator's own words are kept whole on a card that is
                        # already over it (the server's #now card), and only a
                        # card under the limit is held to it.
                        raise HTTPException(status_code=422, detail=(
                            f"description is at most {DESCRIPTION_MAX} characters"
                            if len(was) <= DESCRIPTION_MAX else
                            f"this text is already over {DESCRIPTION_MAX} characters; an agent edits it, it does not make it longer"))
                    if new_text.strip() != was.strip():
                        # The window sends the text with every save; the history
                        # notes an edit only when the text changed.
                        turns = replace_turn(turns, new_text, 1)
                        changes.append(("description", "", "(updated)"))
                if pending_comment:
                    # Each comment goes after the text and the comments before it.
                    text = description_of(turns).rstrip()
                    mark = COMMENT_MARK if is_agent else "--- comment:"
                    grown = f"{text}\n\n{mark}\n{comment}" if text else f"{mark}\n{comment}"
                    if len(grown) > DESCRIPTION_MAX and len(text) <= DESCRIPTION_MAX:
                        raise HTTPException(status_code=422, detail=(
                            f"the text with this comment is over {DESCRIPTION_MAX} characters: write it shorter"))
                    turns = replace_turn(turns, grown, 1)
                    changes.append(("comment", "", "(added)"))
                if edit_turn:
                    spec = body.get("turn") if isinstance(body.get("turn"), dict) else {"text": body.get("turn")}
                    n = spec.get("n")
                    try:
                        at = int(n) if n else None
                    except (TypeError, ValueError):
                        raise HTTPException(status_code=422, detail="turn.n must be a whole number") from None
                    turns = replace_turn(turns, str(spec.get("text") or ""), at)
                    changes.append(("turn", str(n or (turns[-1].n if turns else 1)), "(edited)"))
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc))
            if comment:
                # Record accepted no-ops too. Repeating one after a newer
                # edit must still leave the task as it is.
                history = [event for batch in side_events for event in events_for(*batch)]
                history.extend(events_for(task_id, actor, changes))
                key = comment_key if pending_comment else request_key
                history_to_replay[key] = receipts[key] = taskretry.Receipt(
                    accepted_at, patch_key, history, document_patch,
                )
                keep_alias(receipts, key, receipts[key])
                saved_history = True
                fm = _with_receipts(task_id, fm, receipts)
            # The comment and receipt are stored together, after tasks.csv.
            doc_write.append((md_ref, fm, turns))
        # A document minted for a task that had none is a change of the row
        # (its md_ref), even when the text itself did not change.
        will_write = bool(changes) or doc_minted
        if will_write:
            status_change = next(((old, new) for f, old, new in changes if f == "status"), None)
            closing_board = not is_agent and (
                (status_change is not None and is_done(status_change[1])) or (accept_review is not None)
            )
            operator_board_transition = not is_agent and (
                status_change is not None or accept_review is not None or return_review is not None
            )
            if operator_board_transition:
                if saved_history and history_to_replay:
                    r_key, rec_obj = next(iter(history_to_replay.items()))
                    r_at = rec_obj.at
                    all_events = list(rec_obj.events)
                else:
                    r_at = taskretry.now_ns()
                    r_key = f"brd:{taskreview._hex_sha(f'{task_id}:{r_at}', 16)}"
                    all_events = [event for batch in side_events for event in events_for(*batch)]
                    all_events.extend(events_for(task_id, actor, changes))
                ev_ts = datetime.fromtimestamp(r_at // 10**9).strftime("%Y-%m-%dT%H:%M:%S")
                nonce = f"{r_key}:{r_at}"
                planned_event_rows: list[dict[str, str]] = []
                for idx, (ev_tid, ev_act, ev_field, old_v, new_v) in enumerate(all_events):
                    act_val = ev_act or _DEFAULT_ACTOR
                    seed = f"{ev_tid}{nonce}{idx}{act_val}{ev_field}{new_v}".encode()
                    planned_event_rows.append({
                        "event_id": "ev_" + hashlib.sha256(seed).hexdigest()[:10],
                        "task_id": ev_tid,
                        "timestamp": ev_ts,
                        "actor": act_val,
                        "field": ev_field,
                        "old_value": old_v,
                        "new_value": new_v,
                    })
                status_ev_id = _receipt_status_event_id(all_events, r_key, r_at)
                sync_op_id = (
                    f"op_{status_ev_id}"
                    if status_ev_id
                    else ("op_brd_" + taskreview._hex_sha(f"{task_id}:{r_key}:{r_at}", 20))
                )
                return_note = next((new for f, _old, new in changes if f == "review_return"), "")
                reason_text = return_note or (
                    "accepted on board" if accept_review is not None else "moved by operator on board"
                )
                guard = {
                    "status": str(target.get("status") or ""),
                    "agent_done_by": str(target.get("agent_done_by") or ""),
                }
                old_st_val = status_change[0] if status_change is not None else str(prior_snapshot.get("status") or "")
                new_st_val = status_change[1] if status_change is not None else str(target.get("status") or "")
                staged_sync_op_id = taskreview.stage_board_operator_sync_intent(
                    store,
                    task_id,
                    closing=closing_board,
                    is_send_back=(return_review is not None),
                    old_board_status=old_st_val,
                    new_board_status=new_st_val,
                    had_pending_report=had_pending_report,
                    prior_row=prior_snapshot,
                    event_rows=planned_event_rows,
                    reason=reason_text,
                    sync_op_id=sync_op_id,
                    actor=actor or _DEFAULT_ACTOR,
                    board_sync_guard=guard,
                )
                if staged_sync_op_id and not saved_history:
                    board_history_receipt = (r_key, r_at)
        return will_write

    def write_doc() -> None:
        for md_ref, fm, turns in doc_write:
            write_task_doc(store, md_ref, fm, turns)

    with taskreview.task_write_guard(store):
        taskreview.resume_task_ops(store, task_id)
        rewrite_rows(csv_path, ent.columns, mutate, then=write_doc)
        if staged_sync_op_id:
            taskreview.project_staged_op(store, task_id, staged_sync_op_id)
        elif replay_board_sync is not None:
            rb_closing, rb_reason = replay_board_sync
            rb_seed = keyed_comment or request_key or comment_key or str(time.time_ns())
            rb_op_id = "op_brd_" + taskreview._hex_sha(f"{task_id}:{rb_seed}", 20)
            taskreview.sync_board_operator_transition(
                store,
                task_id,
                closing=rb_closing,
                is_send_back=(return_review is not None),
                reason=rb_reason,
                sync_op_id=rb_op_id,
                actor=actor or _DEFAULT_ACTOR,
            )

    if not saved_history and not staged_sync_op_id:
        for other_id, other_actor, other_changes in side_events:
            _append_events(store, other_id, other_actor, other_changes)
    if title_wait is not None and title_wait.get("state") == hookshared.TITLE_WAITING:
        if is_agent:
            titlelib.close_wait(store.data_root, title_wait, hookshared.TITLE_BY_AGENT, actor)
        elif any(f == "title" for f, _old, _new in changes):
            # The operator's own name for it: the agent no longer gives one.
            titlelib.close_wait(store.data_root, title_wait, hookshared.TITLE_BY_OPERATOR, actor or _DEFAULT_ACTOR)
    if changes and not saved_history and not staged_sync_op_id:
        if board_history_receipt is not None:
            append_history(store, events_for(task_id, actor, changes), receipt=board_history_receipt)
        else:
            _append_events(store, task_id, actor, changes)
    for key, recorded in history_to_replay.items():
        if recorded.events:
            append_history(store, recorded.events, receipt=(key, recorded.at))

    store.rebuild_tasks()
    updated = store.query_one(
        "SELECT * FROM tasks_mutual WHERE id = ?", (task_id,)
    )
    out: dict[str, Any] = {"task": updated or {}}
    if replayed_comment:
        out["existing"] = True
    if ignored:
        # Named, so a misspelt field is not a silent no-op.
        out["ignored"] = ignored
    return out


def _review_operator(request: Request, body: dict, action: str) -> None:
    from ..server import has_operator_cookie, mcp_marked

    operator_only(body, action)
    headers = request.headers.raw
    if mcp_marked(headers) or not has_operator_cookie(dict(headers), request.app):
        raise HTTPException(status_code=403, detail="only the operator's pages can decide a handover")


@router.post("/api/tasks/{task_id}/accept")
def task_accept(task_id: str, request: Request, body: dict = Body(...),
                store: ViewStore = Depends(get_store)) -> dict:
    """Accept the same pending report or open task the operator selected."""
    _review_operator(request, body, "Accepting a handover")
    expected = body.get("report")
    status = body.get("status")
    batch = body.get("batch", False)
    if not taskreview.valid_stamp(expected) or not isinstance(status, str) or not isinstance(batch, bool):
        raise HTTPException(status_code=422, detail="the selected task status and report are required")

    def accept_review(row: dict[str, str]) -> None:
        current = row.get("status") or ""
        if row.get("archived_at") or is_done(current):
            raise HTTPException(status_code=409, detail="the task is already closed")
        if not batch and not taskreview.can_review(row):
            raise HTTPException(status_code=409, detail="the task is no longer waiting for review")
        if current != status or not taskreview.matches(row, expected):
            raise HTTPException(status_code=409, detail="the selected task or handover changed; reopen it before accepting")

    return _update_task(task_id, {"actor": "operator", "status": "done"}, store, accept_review=accept_review)


@router.post("/api/tasks/{task_id}/send-back")
def task_send_back(task_id: str, request: Request, body: dict = Body(...),
                   store: ViewStore = Depends(get_store)) -> dict:
    """Return the operator's current handover to Doing and notify its author."""
    _review_operator(request, body, "Returning a handover")
    if "resend" in body:
        return_id = body["resend"]
        if not isinstance(return_id, str) or not taskreview.RETURN_ID_RE.fullmatch(return_id):
            raise HTTPException(status_code=422, detail="resend requires a return id")
        return _send_review_message(task_id, return_id, request, store)
    expected = body.get("report")
    if not taskreview.valid_stamp(expected, legacy=True):
        raise HTTPException(status_code=422, detail="the handover being returned is required")
    reason, comment = body.get("reason", ""), body.get("comment", "")
    if not isinstance(reason, str) or not isinstance(comment, str):
        raise HTTPException(status_code=422, detail="reason and comment must be text")
    reason, comment = reason.strip(), comment.strip()
    if len(reason) > 500 or len(comment) > 4000:
        raise HTTPException(status_code=422, detail="use at most 500 characters of reason and 4000 of comment")
    if not reason and body.get("confirm_empty") is not True:
        raise HTTPException(status_code=422, detail="confirm returning without a reason")
    note = reason or "Returned without a reason."
    if comment:
        note += "\n\n" + comment
    return_id = ""

    def return_review(row: dict[str, str]) -> str:
        nonlocal return_id
        if not taskreview.can_review(row) or not taskreview.matches(row, expected):
            raise HTTPException(status_code=409, detail="the handover changed; reopen the task before returning it")
        agent = taskreview.pending_agent(row)
        if agent:
            pending = taskreview.pending_messages(row)
            return_id = taskreview.new_return_id()
            pending.append({
                "id": return_id,
                "to": agent,
                "project": str(row.get("project") or ""),
                "text": f"Task {task_id} was sent back to Doing.\n\n{note}",
            })
            taskreview.set_pending_messages(row, pending)
        return note

    result = _update_task(task_id, {"actor": "operator", "status": "doing"}, store, return_review=return_review)
    return _send_review_message(task_id, return_id, request, store) if return_id else result


def _send_review_message(task_id: str, return_id: str, request: Request, store: ViewStore) -> dict:
    from ..msgledger import LedgerDamaged, LedgerReadUnavailable
    from .messages import send_message

    task = ENTITIES["task"]
    csv_path = store.data_root / task.csv
    row = read_task_row(store.data_root, task_id, for_write=True)
    if row is None:
        raise not_found("task", task_id)
    pending = next((p for p in taskreview.pending_messages(row) if p["id"] == return_id), None)
    result: dict[str, Any] = {
        "task": store.query_one("SELECT * FROM tasks_mutual WHERE id = ?", (task_id,)) or row,
        "return_id": return_id,
    }
    if pending is None:
        # A concurrent resend may already have cleared the pending message.
        return result
    try:
        outgoing = send_message(request, {"to": pending["to"], "text": pending["text"]}, return_key=return_id)
    except HTTPException as exc:
        result["message_error"] = str(exc.detail)
        return result
    except (LedgerDamaged, LedgerReadUnavailable) as exc:
        result["message_error"] = str(exc)
        return result
    except (OSError, ValueError) as exc:
        logging.getLogger(__name__).warning("Could not record task return %s: %s", return_id, exc)
        result["message_error"] = "Could not write the message."
        return result

    def clear_pending(rows: list[dict[str, str]]) -> bool:
        current = next((r for r in rows if r["id"] == task_id), None)
        if current is None:
            return False
        before = taskreview.pending_messages(current)
        after = [p for p in before if p["id"] != return_id]
        if after == before:
            return False
        taskreview.set_pending_messages(current, after)
        return True

    try:
        rewrite_rows(csv_path, task.columns, clear_pending)
        store.rebuild()
    except OSError as exc:
        logging.getLogger(__name__).warning("Could not clear task return %s: %s", return_id, exc)
        return {**result, "message_error": "Could not save the message status."}
    updated = store.query_one("SELECT * FROM tasks_mutual WHERE id = ?", (task_id,))
    return {**result, "task": updated or {}, "message_id": outgoing["message"]["id"], "waiting": outgoing["waiting"]}


@router.post("/api/tasks/{task_id}/turn", status_code=201)
def tasks_add_turn(
    task_id: str,
    response: Response,
    body: dict = Body(...),
    store: ViewStore = Depends(get_store),
) -> dict:
    """Add the next round of instruction to a task.

    The same task, worked on again: the text is appended to the
    description behind a turn marker (see ``backend/turns.py``) rather
    than replacing what is there, and the reference it will be copied
    under — ``tk_….2`` — comes back in ``ref``. A ``turn`` row lands in the
    task's event log, so the rounds are visible in its history. A round
    sent again under its ``request_id`` is the round it already made.
    """
    # Line ends as the document keeps them: a repeat with the other kind is the same round.
    text = str(body.get("text") or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        raise HTTPException(status_code=422, detail="a turn needs text: send text")
    if identity_of(body) not in _HOUSE_ACTORS:
        # The same rule as `turn` on /update: the rounds are the operator's.
        refuse_agent("a task's later rounds are the operator's",
                     f"add your words after the text: task {{op: \"update\", id: \"{task_id}\", note}}.")
    # Who writes it, read the one way (deps.identity_of): an agent's write
    # names itself in agent_id, and was logged as the operator's.
    actor = identity_of(body) or _DEFAULT_ACTOR
    # Beside the comments' receipts, never the same: a comment's fingerprint has two parts.
    request = writekeys.key(body, actor)
    key = _KEYED_COMMENT + taskretry.fingerprint(actor, "turn", request) if request else ""
    said = taskretry.fingerprint("", text)
    date = str(body.get("created_date") or "").strip() or time.strftime("%y%m-%d")
    stamp = str(body.get("created_time") or "").strip() or time.strftime("%H:%M")
    ent = ENTITIES["task"]
    receipt: taskretry.Receipt | None = None
    existing = False
    turns: list[Turn] = []
    write: list[tuple[str, str]] = []

    def add_round(rows: list[dict[str, str]]) -> bool:
        """Every check, on the files as they are now, before anything is written; True when the row changed too."""
        nonlocal receipt, existing, turns
        target = next((r for r in rows if r.get("id") == task_id), None)
        if target is None:
            raise not_found("task", task_id)
        # A task without text may have no document yet, or its row may point
        # outside the data root: then the row gets the document's own place.
        md_ref, _path = doc_path(store, ent, target, task_id)
        fm, turns = task_doc(store, md_ref, target, task_id, for_write=True)
        now = taskretry.now_ns()
        receipts = _saved_receipts(fm, now) if key else {}
        receipt = receipts.get(key)
        if receipt is not None:
            if receipt.result != said:
                raise writekeys.conflict()
            existing = True
            return False
        before = len(turns)
        try:
            turns = append_turn(turns, text, date, stamp)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        n = turns[-1].n
        receipt = taskretry.Receipt(now, said, events_for(task_id, actor, [("turn", str(before), str(n))]), str(n))
        if key:
            # The round, its number and its event are one write of the document.
            fm = _with_receipts(task_id, fm, {**receipts, key: receipt})
        write.append((md_ref, fm))
        minted = md_ref != str(target.get("md_ref") or "")
        target["md_ref"] = md_ref
        return minted

    def write_round() -> None:
        for md_ref, fm in write:
            write_task_doc(store, md_ref, fm, turns)

    # One hold for the whole round. Two turns at once each read the document,
    # and the second write dropped the first one's turn.
    with taskreview.task_write_guard(store):
        taskreview.resume_task_ops(store, task_id)
        rewrite_rows(store.data_root / ent.csv, ent.columns, add_round, then=write_round)
        assert receipt is not None
        # A repeat finishes what a stopped request left: an event already in the history is not added twice.
        append_history(store, receipt.events, receipt=(key, receipt.at) if key else None)
        store.rebuild()
    n = int(receipt.document_patch)
    updated = store.query_one("SELECT * FROM tasks_mutual WHERE id = ?", (task_id,))
    return create_answer({
        "task": updated or {},
        "turn": n,
        "ref": turn_ref(task_id, n),
        "description": description_of(turns),
        "turns": [t.as_dict() for t in turns],
    }, response, existing=existing)


@router.get("/api/tasks/{task_id}/events")
def tasks_events(
    task_id: str,
    request: Request,
    limit: int = Query(200, ge=1, le=2000),
    store: ViewStore = Depends(get_store),
) -> Response:
    """History log for one task — every field change appended by /update."""
    etag = etag_for(f"tasks:events:{task_id}:{limit}", store, "tasks", "chats")
    if (r := maybe_304(request, etag)) is not None:
        return r
    rows = store.query(
        "SELECT * FROM task_events_mutual WHERE task_id = ? "
        "ORDER BY timestamp DESC LIMIT ?",
        (task_id, limit),
    )
    # Rows written before ids carried their batch position could share an
    # id (the same body edit twice in one second). The log keeps them;
    # the timeline gets one line per id.
    seen: set[str] = set()
    events = []
    for r in rows:
        rid = str(r.get("event_id") or r.get("id") or "")
        if rid and rid in seen:
            continue
        seen.add(rid)
        events.append(r)
    return json_response({"total": len(events), "events": events}, etag)


# ---------------------------------------------------------------------------
# Archive (reversible) and delete (to .trash)
# ---------------------------------------------------------------------------


@router.post("/api/tasks/{task_id}/archive")
def tasks_archive(task_id: str, body: dict = Body(default={}), store: ViewStore = Depends(get_store)) -> dict:
    """Hide the task from the board, keep everything; reversible."""
    thinklib.refusal(store, task_id, identity_of(body), "archiving it")
    return set_archived(store, task_id, now_iso(), identity_of(body) or _DEFAULT_ACTOR)


@router.post("/api/tasks/{task_id}/restore")
def tasks_restore(task_id: str, body: dict = Body(default={}), store: ViewStore = Depends(get_store)) -> dict:
    return set_archived(store, task_id, "", identity_of(body) or _DEFAULT_ACTOR)


_TASK_TRASH_STAMP_RE = re.compile(r"\d{8}-\d{6}")


def _unfinished_task_trash(data_root: Any, task_id: str) -> Any:
    from pathlib import Path

    tasks_trash = Path(data_root) / TRASH_DIR / "tasks"
    if not tasks_trash.is_dir():
        return None
    prefix = f"{task_id}-"
    found = sorted(
        m for m in tasks_trash.glob(f"{task_id}-*.unfinished")
        if m.with_suffix("").is_dir()
        and m.with_suffix("").name.startswith(prefix)
        and _TASK_TRASH_STAMP_RE.fullmatch(m.with_suffix("").name[len(prefix):])
    )
    return found[-1].with_suffix("") if found else None


@router.post("/api/tasks/{task_id}/delete")
def tasks_delete(task_id: str, store: ViewStore = Depends(get_store)) -> dict:
    """Move the task — row, detail doc, events, links, story notes, 4D state
    and task_ops journal — to ``<data_root>/.trash/tasks/<id>-<stamp>/``,
    recoverable by moving back. Doc blocks that used its notes keep a placeholder."""
    ent = ENTITIES["task"]
    try:
        with taskreview.task_write_guard(store):
            taskreview.resume_task_ops(store, task_id)
            root = store.data_root
            unfinished = _unfinished_task_trash(root, task_id)
            live_row = read_task_row(root, task_id, for_write=True)
            if live_row is None and unfinished is None:
                raise not_found("task", task_id)
            row = live_row
            if row is None and unfinished is not None:
                archived_tasks = [r for r in read_rows(unfinished / ent.csv) if r.get("id") == task_id]
                row = archived_tasks[0] if archived_tasks else {"id": task_id, "md_ref": ""}

            trash = unfinished if unfinished is not None else (root / TRASH_DIR / "tasks" / f"{task_id}-{trash_stamp()}")
            by_tid = lambda r: r.get("task_id") == task_id  # noqa: E731
            by_link = lambda r: task_id in (r.get("from_id"), r.get("to_id"))  # noqa: E731
            by_pk = lambda r: r.get("id") == task_id  # noqa: E731

            def by_single_task_batch(r: dict[str, str]) -> bool:
                try:
                    tids = [str(x).strip() for x in json.loads(str(r.get("task_ids_json") or "[]")) if str(x).strip()]
                except (TypeError, ValueError):
                    return False
                return bool(tids) and set(tids) == {task_id}

            # Pre-validate every ledger before touching disk so a conflict refuses before the first write.
            check_archive_conflicts(
                root,
                trash,
                [
                    ("task_events.csv", TASK_EVENT_COLUMNS, by_tid),
                    (taskreview.TASK_AGENT_STATE_CSV, TASK_AGENT_STATE_COLUMNS, by_tid),
                    (taskreview.TASK_ASSESSMENTS_CSV, TASK_ASSESSMENT_COLUMNS, by_tid),
                    (taskreview.TASK_HANDOVER_ITEMS_CSV, TASK_HANDOVER_ITEM_COLUMNS, by_tid),
                    (taskreview.TASK_ENTRIES_CSV, TASK_ENTRY_COLUMNS, by_tid),
                    (taskreview.TASK_ITEM_COMMENTS_CSV, TASK_ITEM_COMMENT_COLUMNS, by_tid),
                    (taskteam.PARTICIPANTS_CSV, TASK_PARTICIPANT_COLUMNS, by_tid),
                    (taskreview.CONTROL_CENTER_BATCHES_CSV, CONTROL_CENTER_BATCH_COLUMNS, by_single_task_batch),
                    (taskreview.PRIORITY_CSV, taskreview.PRIORITY_COLUMNS, by_tid),
                    ("task_links.csv", TASK_LINK_COLUMNS, by_link),
                    ("task_notes.csv", TASK_NOTE_COLUMNS, by_tid),
                    (ent.csv, ent.columns, by_pk),
                ],
            )

            trash.mkdir(parents=True, exist_ok=True)
            marker = _marker(trash)
            marker.touch()

            moved: dict[str, int] = {}
            moved["events"] = split_rows(root, trash, "task_events.csv", TASK_EVENT_COLUMNS, by_tid)
            moved["agent_state"] = split_rows(
                root, trash, taskreview.TASK_AGENT_STATE_CSV, TASK_AGENT_STATE_COLUMNS, by_tid,
            )
            moved["assessments"] = split_rows(
                root, trash, taskreview.TASK_ASSESSMENTS_CSV, TASK_ASSESSMENT_COLUMNS, by_tid,
            )
            moved["handover_items"] = split_rows(
                root, trash, taskreview.TASK_HANDOVER_ITEMS_CSV, TASK_HANDOVER_ITEM_COLUMNS, by_tid,
            )
            moved["task_entries"] = split_rows(
                root, trash, taskreview.TASK_ENTRIES_CSV, TASK_ENTRY_COLUMNS, by_tid,
            )
            moved["task_item_comments"] = split_rows(
                root, trash, taskreview.TASK_ITEM_COMMENTS_CSV, TASK_ITEM_COMMENT_COLUMNS, by_tid,
            )
            moved["task_participants"] = split_rows(
                root, trash, taskteam.PARTICIPANTS_CSV, TASK_PARTICIPANT_COLUMNS, by_tid,
            )
            moved["control_center_batches"] = split_rows(
                root, trash, taskreview.CONTROL_CENTER_BATCHES_CSV, CONTROL_CENTER_BATCH_COLUMNS, by_single_task_batch,
            )
            moved["priority_tags"] = split_rows(
                root, trash, taskreview.PRIORITY_CSV, taskreview.PRIORITY_COLUMNS, by_tid,
            )
            moved["links"] = split_rows(root, trash, "task_links.csv", TASK_LINK_COLUMNS, by_link)
            note_ids: set[str] = set()
            moved["notes"] = split_rows(
                root, trash, "task_notes.csv", TASK_NOTE_COLUMNS, by_tid,
                lambda r: note_ids.add(str(r.get("id") or "")),
            )
            items_csv = root / "doc_items.csv"
            if note_ids and items_csv.exists():
                def strip(rows: list[dict[str, str]]) -> bool:
                    changed = False
                    for it in rows:
                        if it.get("note_id") in note_ids:
                            it["note_id"] = ""
                            it["text"] = it.get("text") or "(note removed with its task)"
                            changed = True
                    return changed
                rewrite_rows(items_csv, DOC_ITEM_COLUMNS, strip)

            md_ref = str((row or {}).get("md_ref") or "")
            if md_ref and (archive_file(root, trash, md_ref) or (trash / md_ref).is_file()):
                moved["detail_doc"] = 1
            ops_rel = f"{taskreview.TASK_OPS_REL}/{task_id}"
            if _archive_folder(root, trash, ops_rel) or (trash / ops_rel).is_dir():
                moved["task_ops_folder"] = 1

            # Remove the task row from tasks.csv LAST so an interrupted delete never hides live side rows behind 404.
            moved["task"] = split_rows(root, trash, ent.csv, ent.columns, by_pk)
            _discard_marker(marker)
            store.rebuild()
    except DeleteRefused as refused:
        store.rebuild()
        raise HTTPException(status_code=refused.status, detail=refused.detail) from None
    return {"deleted": task_id, "trash": str(trash), "moved": moved}


def restore_deleted_task(store: ViewStore, trash: Any) -> dict[str, Any]:
    """Restore a task archive created by ``tasks_delete`` back into ``store.data_root``."""
    from pathlib import Path
    from ..project_admin import restore_project_archive

    return restore_project_archive(store, Path(trash))


@router.get("/api/control-center")
def control_center_snapshot(
    project: str = Query(default=""),
    store: ViewStore = Depends(get_read_store),
) -> dict[str, Any]:
    """Snapshot of the Control Center 3x3 matrix (cards, coordinator batches, and counts)."""
    code = project.strip()
    if code:
        known_project(store, code)
    return taskreview.get_control_center_snapshot(store, project=code)


@router.post("/api/control-center/batches")
def control_center_batches_create(
    request: Request,
    body: dict = Body(...),
    store: ViewStore = Depends(get_store),
) -> dict[str, Any]:
    """Create a coordinator batch summary note (nt_...) and pack matching Control Center cards."""
    if not actors_is_agent(identity_of(body)):
        _review_operator(request, body, "Creating a Control Center batch")
    return taskreview.create_control_center_batch(store, body)


@router.post("/api/control-center/undo")
def control_center_undo(
    request: Request,
    body: dict = Body(...),
    store: ViewStore = Depends(get_store),
) -> dict[str, Any]:
    """Operator-only compensation of a Control Center batch verdict, single verdict, or batch creation."""
    _review_operator(request, body, "Undoing a Control Center operation")
    return taskreview.undo_control_center_op(store, body)


@router.get("/api/tasks/{task_id}/thread")
def tasks_thread(
    request: Request,
    task_id: str,
    store: ViewStore = Depends(get_read_store),
) -> dict[str, Any]:
    """Task Thread entries, clean batch note slices (nt_batch#tk_i), item comments, and active card."""
    from .chat_memory import operator_viewer

    return taskreview.get_task_thread(store, task_id, operator_view=operator_viewer(request))


@router.post("/api/tasks/{task_id}/entries")
def tasks_entry_write(
    task_id: str,
    body: dict = Body(...),
    store: ViewStore = Depends(get_store),
) -> dict[str, Any]:
    """Append a progress or decision entry to a task's thread (decision entries project onto Control Center)."""
    return taskreview.write_task_entry(store, task_id, body)


@router.post("/api/tasks/{task_id}/comments")
def tasks_item_comments(
    task_id: str,
    request: Request,
    body: dict = Body(...),
    store: ViewStore = Depends(get_store),
) -> dict[str, Any]:
    """Operator-only per-node inline comments and/or detail request without changing task stage."""
    _review_operator(request, body, "Commenting on a handover item")
    return taskreview.comment_task_items(store, task_id, body)


@router.post("/api/tasks/batch-verdict")
def tasks_batch_verdict(
    request: Request,
    body: dict = Body(...),
    store: ViewStore = Depends(get_store),
) -> dict[str, Any]:
    """Apply operator verdicts across a Control Center batch."""
    _review_operator(request, body, "Applying a batch handover verdict")
    return taskreview.batch_verdict_tasks(store, body)


def _from_agent(body: dict) -> None:
    if not actors_is_agent(identity_of(body)):
        raise HTTPException(status_code=422, detail="agent_id names the chat that works on the task")


@router.get("/api/tasks/board")
def tasks_board(
    project: str = Query(...), layer: str = Query(""), status: str = Query(""), priority: str = Query(""),
    ready: bool = Query(False), part_of: str = Query(""), q: str = Query(""),
    limit: int = Query(taskdesk.LIST_DEFAULT, ge=1, le=taskdesk.LIST_MAX), store: ViewStore = Depends(get_read_store),
) -> dict[str, Any]:
    """A slice of a project's board for an agent, one line a card (MCP task_read without an id)."""
    known_project(store, project)
    if layer not in ("", *taskdesk.LAYERS):
        raise HTTPException(status_code=422, detail="layer is agent or my")
    return taskdesk.board(store, project, layer=layer, status=status, priority=priority, only_ready=ready,
                          part_of=part_of, q=q, limit=limit)


@router.get("/api/tasks/{task_id}/pack")
def tasks_pack(task_id: str, store: ViewStore = Depends(get_read_store)) -> dict[str, Any]:
    """One task whole: its text, steps, board, participants, open card, thread, notes and files (MCP task_read)."""
    return taskdesk.pack(store, task_id)


@router.post("/api/tasks/{task_id}/start")
def tasks_start(task_id: str, body: dict = Body(...), store: ViewStore = Depends(get_store)) -> dict[str, Any]:
    """A chat starts on a task or takes it over; the answer is the task whole (MCP task, op start)."""
    _from_agent(body)
    return taskdesk.start(store, task_id, body)


@router.post("/api/tasks/{task_id}/progress")
def tasks_progress(task_id: str, body: dict = Body(...), store: ViewStore = Depends(get_store)) -> dict[str, Any]:
    """A milestone in the task's thread, and a higher human attention (MCP task, op update)."""
    _from_agent(body)
    return taskdesk.progress(store, task_id, body, edit=_update_task)


@router.post("/api/tasks/{task_id}/park")
def tasks_park(task_id: str, body: dict = Body(...), store: ViewStore = Depends(get_store)) -> dict[str, Any]:
    """The agents stop on a task, or drop a card of their own (MCP task, op park)."""
    _from_agent(body)
    return taskdesk.park(store, task_id, body, edit=_update_task)


@router.post("/api/tasks/{task_id}/agent-move")
def tasks_agent_move(
    task_id: str,
    body: dict = Body(...),
    store: ViewStore = Depends(get_store),
) -> dict[str, Any]:
    """Record an agent-layer board transition (looping Review enforced on operator ball/questions)."""
    return taskreview.agent_move_task(store, task_id, body)


@router.post("/api/tasks/{task_id}/takeover")
def tasks_takeover(
    task_id: str,
    body: dict = Body(...),
    store: ViewStore = Depends(get_store),
) -> Any:
    """Compare-and-swap ownership takeover on the agent board."""
    try:
        return taskreview.takeover_task(store, task_id, body)
    except taskreview.TakeoverConflictError as exc:
        return JSONResponse(
            status_code=409,
            content={
                "detail": exc.detail,
                "current_seq": exc.current_seq,
                "owner_agent": exc.owner_agent,
                "agent_status": exc.agent_status,
            },
        )


@router.post("/api/tasks/{task_id}/assess")
def tasks_assess(
    task_id: str,
    body: dict = Body(...),
    store: ViewStore = Depends(get_store),
) -> dict[str, Any]:
    """Append an assessment along complexity, clarity, user_impact, and human_attention."""
    return taskreview.assess_task(store, task_id, body)


@router.post("/api/tasks/{task_id}/verdict")
def tasks_verdict(
    task_id: str,
    request: Request,
    body: dict = Body(...),
    store: ViewStore = Depends(get_store),
) -> dict[str, Any]:
    """Operator-only Control Center verdict on one task."""
    _review_operator(request, body, "Deciding a handover")
    return taskreview.verdict_task(store, task_id, body)


@router.post("/api/tasks/{task_id}/undo-verdict")
def tasks_undo_verdict(
    task_id: str,
    request: Request,
    body: dict = Body(...),
    store: ViewStore = Depends(get_store),
) -> dict[str, Any]:
    """Operator-only compensation of a previously committed handover verdict."""
    _review_operator(request, body, "Undoing a handover verdict")
    verdict_op = body.get("verdict_op_id") or body.get("op_id")
    if not isinstance(verdict_op, str) or not verdict_op.strip():
        raise HTTPException(status_code=422, detail="verdict_op_id is required")
    req_id = body.get("request_id", "")
    if req_id is not None and not isinstance(req_id, str):
        raise HTTPException(status_code=422, detail="request_id must be a string")
    return taskreview.undo_verdict_task(
        store,
        task_id,
        verdict_op.strip(),
        request_id=(req_id or "").strip(),
    )


@router.get("/api/tasks/status-since")
def tasks_status_since(
    request: Request,
    project: str = Query(...),
    store: ViewStore = Depends(get_store),
) -> Response:
    """Per task: when it entered its current column — the last status change
    from the event log, else its creation moment. Feeds the aging corner."""
    etag = etag_for(f"tasks:status-since:{project}", store, "tasks", "chats")
    if (r := maybe_304(request, etag)) is not None:
        return r
    tasks = store.query("""
        WITH selected AS (
            SELECT id, created_date, created_time FROM tasks_mutual
            WHERE project = ? OR list_contains(string_split(COALESCE(projects, ''), ','), ?)
        ), moves AS (
            SELECT task_id, MAX(timestamp) AS ts
            FROM task_events_mutual
            WHERE field = 'status' AND task_id IN (SELECT id FROM selected)
            GROUP BY task_id
        )
        SELECT t.id, t.created_date, t.created_time, m.ts
        FROM selected t LEFT JOIN moves m ON m.task_id = t.id
        """, (project, project))
    since = {
        t["id"]: t["ts"] or iso_moment(t.get("created_date"), t.get("created_time"))
        for t in tasks
    }
    return json_response({"since": {k: v for k, v in since.items() if v}}, etag)


# ---------------------------------------------------------------------------
# Bring it back — scheduled resurfacing
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# The task's own create and detail — tasks speak `description` and `turns`,
# not the generic l2/l3/l4. On a router of their own (``detail_router``)
# that server.py includes after every literal /api/tasks/… route (this
# file's and story.py's notes) and before the generic lens router, so
# ``/api/tasks/{task_id}`` neither shadows a literal path nor loses to
# the generic detail.
# ---------------------------------------------------------------------------

detail_router = APIRouter()

@detail_router.post("/api/tasks", status_code=201)
def tasks_create(
    response: Response,
    body: dict = Body(...),
    store: ViewStore = Depends(get_store),
) -> dict:
    """Create a task. Text goes in `description`; turns come later via
    POST /api/tasks/{id}/turn. Idempotent on the minted id: the same
    payload again answers 200 with ``existing: true``. An agent's create
    goes through the /task gate (tasklib.create_task)."""
    out = create_task(store, body)
    if out["existing"]:
        response.status_code = 200
    return out


@detail_router.get("/api/tasks/{task_id}")
def tasks_detail(
    task_id: str,
    request: Request,
    store: ViewStore = Depends(get_store),
) -> Response:
    """One task: its row, its description (turn 1) and every round."""
    taskreview.resume_board_sync_ops_if_pending(store, task_id)
    etag = etag_for(f"tasks:detail:{task_id}", store, "tasks", "chats")
    if (r := maybe_304(request, etag)) is not None:
        return r
    row = store.query_one("SELECT * FROM tasks_mutual WHERE id = ?", (task_id,))
    if row is None:
        raise not_found("task", task_id)
    meta = dict(row)
    taskreview.enrich_task_rows(store, [meta])
    _fm, turns = task_doc(store, str(meta.get("md_ref") or ""), meta, task_id)
    return json_response({
        "metadata": meta,
        "description": description_of(turns),
        "turns": [t.as_dict() for t in turns],
        "turns_n": len(turns),
    }, etag)


@router.post("/api/tasks/{task_id}/move")
def task_move(task_id: str, body: Any = Body(...), store: ViewStore = Depends(get_store)) -> dict:
    """``{to}``: the task moves to project ``to``, keeping its id
    (tasklib.move_task). The operator can also set the resulting membership
    with ``projects``. An agent at task level 3 that's a member of both projects
    can move it through MCP ``task_control {op: move}``."""
    from ..tasklib import move_task
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail=f"the body is one object {{to}}, not a {type(body).__name__}")
    to = body.get("to")
    if not isinstance(to, str):
        raise HTTPException(status_code=422, detail="to is one project code, as text")
    projects = None
    projects_from = None
    if "projects" in body or "projects_from" in body:
        operator_only(body, "Choosing the task's projects while moving it")
        projects_from = _projects_from(body)
        projects = body["projects"]
        if not isinstance(projects, str):
            raise HTTPException(status_code=422, detail="projects is a comma-separated list of project codes")
    return move_task(store, task_id, to, identity_of(body), projects=projects, projects_from=projects_from)
