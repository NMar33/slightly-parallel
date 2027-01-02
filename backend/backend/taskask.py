"""A question an agent sends to the operator: ``message {to: "operator"}``.

It opens a card on the operator's desk in Control Center and is kept in the message ledger beside the other messages.
What the operator answers on the card goes back to the chat that asked, as a message with ``reply_to``."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import uuid4

from fastapi import HTTPException

from . import csvio, memberships, msgledger, task_refs, taskreview, writekeys
from .answers import not_found
from .entities import ENTITIES, is_done
from .entitylib import project_codes

if TYPE_CHECKING:  # pragma: no cover
    from .db import ViewStore

KEY = "ask:"     # Before the entry's id: the return key of its message.


def own_open_tasks(store: "ViewStore", agent: str) -> list[str]:
    """The tasks this chat works on now."""
    rows: list[dict[str, Any]] = [dict(r) for r in csvio.read_rows(store.data_root / ENTITIES["task"].csv)
                                  if not is_done(r.get("status")) and not str(r.get("archived_at") or "").strip()]
    taskreview.enrich_task_rows(store, rows)
    return [row["id"] for row in rows if (row["agent_state"] or {}).get("agent_status") in ("doing", "review")
            and (any(one["active"] and one["agent_id"] == agent for one in row["participants"])
                 or not row["participants"] and row["agent_state"]["owner_agent"] == agent)]


def task_for(store: "ViewStore", agent: str, text: str, named: str) -> str:
    """The one task the question is about. Several that fit are named and none is chosen."""
    if named:
        return named
    named_here = task_refs.task_ids(text)
    every = {row.get("id") for row in csvio.read_rows(store.data_root / ENTITIES["task"].csv)} if named_here else set()
    if unknown := [key for key in named_here if key not in every]:
        # A wrong ID is a mistake to correct. Another task never takes its place.
        raise HTTPException(422, f"no such task: {', '.join(unknown)}. Correct the text, or name the task in task_id")
    found = named_here or own_open_tasks(store, agent)
    if len(found) == 1:
        return found[0]
    if found:
        raise HTTPException(422, f"several tasks fit: {', '.join(found)}. Name the one in task_id")
    raise HTTPException(422, "no task fits this question. Name it in task_id, or make a card first with task "
                             '{op: "create", title}. In a chat the operator is reading, ask there')


def ask(store: "ViewStore", agent: str, *, text: str, task_id: str = "", choices: Any = None, blocker: bool = False,
        reply_to: str = "", request_id: Any = None) -> dict[str, Any]:
    root = store.data_root
    words = msgledger.clean_text(text)
    if not words:
        raise HTTPException(422, "text is the question, and it is empty")
    if len(words) > msgledger.TEXT_MAX:
        raise HTTPException(422, f"a message is at most {msgledger.TEXT_MAX} characters: put the long part in a note "
                                 "(note_write) and name its id")
    if reply_to and (not msgledger.ID_RE.match(reply_to) or msgledger.find(root, reply_to, for_write=True) is None):
        raise HTTPException(404, f"reply_to {reply_to!r} is no message (msg_…)")
    who = memberships.agent_view(store, agent, for_write=True)
    if who is None:
        raise HTTPException(403, memberships.UNINDEXED.format(agent=agent))
    sent = already(store, agent, request_id)
    chosen = sent or task_for(store, agent, words, task_id.strip())
    row = csvio.read_task_row(root, chosen)
    if row is None:
        raise not_found("task", chosen)
    ok, why = memberships.may_write_row(store, agent, row.get("project", ""), "task", project_codes(row.get("projects")), for_write=True)
    if not ok:
        raise HTTPException(403, why)
    if not sent and is_done(row.get("status")):
        raise HTTPException(409, f"{chosen} is done. Name an open task")
    first, _, rest = words.partition("\n")
    if len(first) > taskreview.MAX_HEADLINE_CHARS:
        first, rest = first[:taskreview.MAX_HEADLINE_CHARS - 1] + "…", words
    made = taskreview.write_task_entry(store, chosen, {
        "agent_id": agent, "request_id": request_id or uuid4().hex, "entry_class": "decision",
        "kind": "blocker" if blocker else "question", "ball": "operator", "headline": first.strip(), "body_md": rest.strip(),
        **({"choices": choices} if choices else {})})
    entry = made["entry"]
    message, _ = msgledger.record(root, project=who.home or str(row.get("project") or ""), from_agent=agent,
                                  to_agent=msgledger.OPERATOR, text=words, reply_to=reply_to, return_key=KEY + entry["entry_id"])
    waits = not sent or stands_open(store, chosen, entry["entry_id"])
    return {"message": message, "delivered_via": message["delivered_via"], "waiting": "", "typed": False, "task_id": chosen,
            "entry_id": entry["entry_id"], "stage": entry["stage"],
            "next": ("The answer comes as a message from the operator. Go on with what does not depend on it." if waits else
                     "The operator has settled this question. Read messages, and the thread with task_read."),
            **({"existing": True} if made.get("existing") else {})}


def already(store: "ViewStore", agent: str, request_id: Any) -> str:
    """The task a question with this request ID was asked about before, or ""."""
    key = writekeys.key({"request_id": request_id}, agent) if request_id is not None else ""
    if not key:
        return ""
    found = next(taskreview.task_ops_root(store.data_root).glob(f"tk_*/{taskreview.op_id_for_key(key)}.json"), None)
    return found.parent.name if found else ""


def stands_open(store: "ViewStore", task_id: str, entry_id: str) -> bool:
    rows = [row for row in csvio.read_rows(store.data_root / taskreview.TASK_ENTRIES_CSV) if row.get("task_id") == task_id]
    return any(e["entry_id"] == entry_id and e["status"] == "open" for e in taskreview._fold_task_entries(rows))


def asked(root: Any, entry_id: str) -> str:
    """The message this question was sent as, or ""."""
    found = msgledger.find_return(root, KEY + entry_id) if entry_id else None
    return str((found or {}).get("id") or "")
