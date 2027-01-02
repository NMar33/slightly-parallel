"""One step of a team on a task's card: who works on it now, the column that follows, and a line in its thread.

Written as every other operation of a card is (taskreview.py): one record under ``op_id``, then the files. The same
``op_id`` again changes nothing."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from . import taskretry, taskreview, taskteam, writekeys
from .actors import is_agent
from .date_utils import now_iso
from .entities import is_done
from .file_safety import atomic_write_json

if TYPE_CHECKING:  # pragma: no cover
    from .db import ViewStore

TEAM_OP = "op_ao_"
STAGES = ("working", "verifying", "integrating")
BALL = {"working": "agent", "verifying": "critic", "integrating": "coordinator"}


def stage_of(people: list[dict[str, Any]]) -> str:
    """Where the work stands: somebody still works, else it is checked, else it waits to be merged."""
    at = {str(one.get("substage") or "") for one in people if one.get("active") == "yes" and one.get("role") == "working"}
    return next((stage for stage in STAGES if stage in at), "")


def record(store: "ViewStore", task_id: str, op_id: str, *, people: list[taskteam.Change], actor: str, ball: str = "",
           sha: str = "", kind: str = "progress", headline: str = "", body: str = "", resumes: bool = False,
           escalates: bool = False) -> None:
    known = {one.agent_id: taskteam.runs_on(store.data_root, one.agent_id) for one in people if is_agent(one.agent_id)}
    # What the last reply ran on, over what the launch asked for.
    people = [one._replace(fields={**one.fields, **{key: value for key, value in zip(("model", "effort"), known.get(one.agent_id, ()))
                                                    if value}}) for one in people]
    digest = writekeys.digest({"op": "team_step", "task_id": task_id, "op_id": op_id})
    with taskreview._marks_write_guard(store):
        taskreview.resume_task_ops(store, task_id)
        prior = taskreview._read_existing_op(store.data_root, task_id, op_id, digest)
        if prior is not None and prior.get("stage") == "projected":
            return
        taskreview._adopt_pending_chat_marks(store)     # A #think just typed counts before the card carries it.
        ctx = taskreview._load_task_disk_context(store, task_id)
        row, base = ctx["task_row"], ctx["base_state"]
        # The team is agents, whoever's word started the step: a #think card is not theirs to move.
        taskreview._check_agent_writable(task_id, row, "cc-team", "moving it on the agent board")
        if is_done(row.get("status")):
            raise HTTPException(409, f"{task_id} is done")
        at = now_iso()
        rows = taskteam.rows_for(task_id, op_id, at, ctx["people_rows"], people)
        entries = taskreview._fold_task_entries(ctx["entry_rows"])
        asked = [e for e in entries if e["entry_class"] == "decision" and e["status"] == "open"]
        on_desk = any(e["ball"] == "operator" for e in asked)
        stage = stage_of(taskteam.newest([*ctx["people_rows"], *rows]))
        answers = next((one.agent_id for one in people if one.fields.get("role") == "working"), "")
        state = {**base, "id": taskreview.state_id_for(task_id, op_id), "task_id": task_id,
                 "seq": str(ctx["max_state_seq"] + 1), "op_id": op_id, "at": at, "actor": actor, "transition_kind": "move",
                 "reason": (headline or "The team moved the work")[:taskreview.MAX_REASON_CHARS],
                 "owner_agent": answers or str(base.get("owner_agent") or ""), "role": "working",
                 "sha": sha or str(base.get("sha") or ""), "waiting_on": "",
                 **{key: value for one in people if one.agent_id == answers for key in ("worktree", "branch")
                    if (value := one.fields.get(key))}}
        states: list[dict[str, str]] = []
        made: list[dict[str, str]] = []
        items: list[dict[str, str]] = []
        was, submission = (str(base.get("agent_status") or ""), str(base.get("agent_substage") or "")), str(base.get("submission_id") or "")
        entry = {"entry_id": taskreview.entry_id_for(task_id, op_id), "task_id": task_id, "seq": str(ctx["max_entry_seq"] + 1),
                 "op_id": op_id, "at": at, "actor": actor, "actor_role": "", "headline": headline[:taskreview.MAX_HEADLINE_CHARS],
                 "body_md": body[:taskreview.MAX_BODY_MD_CHARS], "choices_json": "[]", "evidence_json": "[]"}
        if on_desk:
            pass    # The operator was asked. Their answer moves the card, not the team beside it.
        elif escalates:
            opened = taskreview.submission_id_for(task_id, op_id)
            states.append({**state, "transition_kind": "ask_human", "agent_status": "review", "agent_substage": "doing_blocked",
                           "ball": "coordinator", "waiting_on": "coordinator", "submission_id": opened,
                           "closed_submission_id": submission})
            entry |= {"entry_class": "decision", "kind": "blocker", "stage": "doing_blocked", "ball": "coordinator", "status": "open"}
            made.append(entry)
        elif stage and (not asked or resumes):
            states.append({**state, "agent_status": "doing", "agent_substage": stage,
                           "ball": ball if ball and (people and people[-1].fields.get("substage") == stage) else BALL[stage],
                           "submission_id": "", "closed_submission_id": submission})
            if submission:
                items = taskreview._close_open_items_rows(
                    ctx["item_rows"], cur_sub=submission, valid_subs=taskreview._active_review_submissions(ctx["state_rows"], submission),
                    op_id=op_id, task_id=task_id, start_ev_seq=ctx["max_item_event_seq"], at=at, actor=actor)
            if asked:       # The coordinator was asked and the work goes on: that is the answer.
                entry |= {"entry_class": "decision", "kind": "verdict", "stage": "doing_blocked", "ball": "", "status": "logged"}
                entry["headline"] = entry["headline"] or "The work goes on"
                made.append(entry)
            if was == ("doing", stage) and states[0]["ball"] == base.get("ball") and states[0]["owner_agent"] == base.get("owner_agent") \
                    and states[0]["sha"] == str(base.get("sha") or "") and not submission:
                states = []
        if headline and not made:
            made.append(entry | {"entry_class": "progress", "kind": kind, "stage": "", "ball": "", "status": "logged"})
        if sha and made:
            made[0]["evidence_json"] = json.dumps([{"label": "Commit", "value": sha, "kind": "commit"}])
        op = {"op_id": op_id, "op_kind": "team_step", "task_id": task_id, "seq": ctx["max_state_seq"] + len(states),
              "accepted_at_ns": taskretry.now_ns(), "at": at, "payload_hash": digest, "stage": "committed_intent",
              "state_rows": states, "handover_item_rows": items, "entry_rows": made, "participant_rows": rows,
              "assessment_rows": [], "spawned_tasks": [], "task_changes": {}, "event_rows": [], "response": {"task_id": task_id}}
        atomic_write_json(taskreview._op_path(store.data_root, task_id, op_id), op)
        taskreview._apply_op_projections(store.data_root, op, store=store)
        store.rebuild_tasks()
