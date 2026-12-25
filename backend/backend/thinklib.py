"""#think — a task the operator thinks through himself.

A task with the think mark is the operator's to think about. An agent never
picks it up, starts it or finishes it: the server refuses an agent's status
change, lane or assignee change, its report of done, its archive and moving
it to another project while the mark is on (``refusal``). An agent may still
read it, comment, write notes, attach evidence and links, propose options and
ask.

The mark is two task columns: ``think_at`` (when it was set) and
``think_by`` (who set it: the operator). Only the operator sets or removes
it:

- ``#think`` in the operator's message, beside ``#now`` / ``#now-todo`` /
  ``#task``: the task that message makes gets the mark when it is written
  (tasklib.create_task for the agent's card, nowlib for the server's);
- ``#think tk_…`` (several ids allowed): those tasks get it;
- ``#think-off tk_…``: those tasks lose it;
- the board and the task window: the badge's ×, or ``think`` in an update.

The chat tags are applied by the server like ``#done`` (``adopt``): the
capture already holds the message. The ledger ``think.csv`` keeps one row
per (tag, task), so a tag is applied once and the mark the operator removed
on the board does not come back from the old message; tags written before
the feature existed are never applied (``think.json`` holds the moment it
first ran).
"""

from __future__ import annotations

import csv
import hashlib
import json
import logging
import os
import threading
from typing import TYPE_CHECKING, Any, Mapping, NamedTuple

from .csvio import as_int, read_rows, read_task_row, rewrite_rows
from .date_utils import as_local, now_iso
from .hookshared import THINK_OFF_TAG_RE, THINK_TAG_RE  # noqa: F401 — one copy, the hook reads it too

if TYPE_CHECKING:  # pragma: no cover
    from .db import ViewStore
    from .sessions import ReadChats

THINK_CSV = "think.csv"
STATE = "think.json"
THINK_COLUMNS: tuple[str, ...] = (
    "id", "task_id", "kind", "project", "agent_id", "session_id", "turn", "at", "applied_at", "result",
)
# result: set · cleared · already (the mark was as asked) · unknown (no such
# task) · unnamed (no task named and no task made by the message) ·
# skipped_older (an older tag, found after a newer one of the same task was applied)

#: What the operator sees in a refusal and in the task's history.
MARK = "think"
WHO = "operator"

_lock = threading.Lock()
log = logging.getLogger("sp.think")


def marked(row: dict[str, Any] | None) -> bool:
    return bool(row) and bool(str((row or {}).get("think_at") or "").strip())


def wants_mark(message: str) -> bool:
    """Whether an operator's message (as the commands read it) asks for the
    mark: ``#think`` in it, ``#think-off`` not counted."""
    return bool(THINK_TAG_RE.search(message or ""))


def mark_fields(at: str | None = None) -> dict[str, str]:
    return {"think_at": at or now_iso(), "think_by": WHO}


# ---------------------------------------------------------------------------
# The gate: one helper every task write path asks
# ---------------------------------------------------------------------------


def refusal(store: "ViewStore", task_id: str, actor: str, what: str,
            asked: dict[str, Any] | None = None) -> None:
    """Refuse an agent's ``what`` on a task with the think mark; the operator
    and the server's own hands pass. With ``asked`` (field → value), only a
    write that changes one of those fields is refused. A #think the operator
    just typed is applied first, so the mark is on before the agent's next
    call."""
    from .actors import refuse_agent

    got = reason(store, task_id, actor, what, asked)
    if got is not None:
        refuse_agent(*got)


def reason(store: "ViewStore", task_id: str, actor: str, what: str,
           asked: dict[str, Any] | None = None) -> tuple[str, str] | None:
    """``refusal``'s ``(reason, instead)``, or None: for a check that names
    every reason at once (refusals.Reasons)."""
    from .actors import is_agent

    if not is_agent(actor):
        return None
    # The chat the operator just typed in may not be in the store yet. A
    # failure here (an unreadable think.csv) is logged, never the agent's
    # error: the mark on the row is checked all the same.
    # Without the since-stamp no list was ever read here: every tag would be
    # history (the stamp would be made now), so there is nothing to apply,
    # and an agent's write must not be the read that writes it.
    from . import taskreview

    taskreview.read_command_tags(store)
    # Busy with a backup, a restore or another write is an answer to the agent: it sends its write again. Let
    # through, that write could pass a mark nobody has looked for. The ledger is looked for inside: a restore
    # moves the files away for a moment.
    with taskreview.task_write_guard(store):
        try:
            if (store.data_root / STATE).exists():
                with _lock:
                    _adopt_locked(store, from_files=True)
        except Exception:  # noqa: BLE001 — as deps.adopt_when_changed
            log.warning("the #think adoption failed; the mark on the row decides", exc_info=True)
    if (row := _row_now(store, task_id)) is None:
        # No such task, or a restore began just now and has tasks.csv away: then this is refused as busy.
        with taskreview.task_write_guard(store):
            row = _row_now(store, task_id)
    return marked_reason(task_id, row, what, asked)


def _row_now(store: "ViewStore", task_id: str) -> dict[str, Any] | None:
    try:
        return read_task_row(store.data_root, task_id)
    except (OSError, ValueError, csv.Error):
        return store.query_one("SELECT * FROM tasks_mutual WHERE id = ?", (task_id,))


def marked_reason(task_id: str, row: dict[str, Any] | None, what: str,
                  asked: dict[str, Any] | None = None) -> tuple[str, str] | None:
    """Check the current task row, including while a task writer holds its lock."""
    if asked is not None and row is not None and all(
            str(v if v is not None else "") == str(row.get(k) or "") for k, v in asked.items()):
        return None
    if not marked(row):
        return None
    return (
        f"{task_id} carries the operator's «{MARK}» mark: {what} is refused while it is on",
        "the operator thinks this task through himself. You may comment (task_update {id, comment}), "
        "add notes, evidence and links, propose options and ask the operator; only the operator "
        "removes the mark",
    )


# ---------------------------------------------------------------------------
# The chat tags, applied
# ---------------------------------------------------------------------------


def since(store: "ViewStore") -> str | None:
    from .nowlib import since_stamp
    return since_stamp(store.data_root / STATE, "#think")


def rows(store: "ViewStore") -> list[dict[str, str]]:
    return read_rows(store.data_root / THINK_CSV)


def _id(agent_id: str, turn: int, kind: str, task_id: str) -> str:
    return "th_" + hashlib.sha256(f"{agent_id}|{turn}|{kind}|{task_id}".encode()).hexdigest()[:8]


def adopt(store: "ViewStore", *, from_files: bool = False,
          chats: ReadChats | None = None) -> list[dict[str, str]]:
    """Apply every #think / #think-off not applied yet. Idempotent. ``from_files``: read from the chats
    themselves, for a write that must not pass a mark typed a moment ago; ``chats``: already read under this
    lock (sessions.command_tags_of_chats)."""
    from . import taskreview

    if not from_files:
        # Every read of the task list comes here. Only when the tables show a new tag are the chats read, and
        # after a start all of them: before the lock, as for a write.
        start = since(store)
        if start is None or not _not_settled(_published_tags(store, start), rows(store)):
            return []
        taskreview.read_command_tags(store)
    with taskreview.acquire_task_domain_lock(store.data_root), _lock:
        return _adopt_locked(store, from_files=from_files, chats=chats)


def _source_tags(start: str, chats: ReadChats) -> list[dict[str, Any]]:
    from .sessions import first_operator_turn

    floors = {str(meta["agent_id"]): first for meta, _tags in chats.tags if (first := first_operator_turn(meta))}
    tags = [t for meta, found in chats.tags for t in found[0]
            if t["at_ts"] >= start and t["turn"] >= floors.get(str(meta["agent_id"]), 0)]
    return sorted(tags, key=lambda t: (t["at_ts"], t["capture_order"], t["agent_id"], t["turn"]))


def tag_key(tag: Mapping[str, Any]) -> tuple[str, int, str]:
    """What a tag and its row in a ledger have in common."""
    return str(tag.get("agent_id") or ""), as_int(tag.get("turn")), str(tag.get("kind") or "")


class Applied(NamedTuple):
    """The newest tag already applied to a task. The ledgers keep whole seconds; the order within one comes
    from the chats: 0 when the message has none, None when its chat was not among those looked at."""
    at: str
    order: int | None


def newest_applied(ledger: list[dict[str, str]], tags: list[dict[str, Any]],
                   unread: set[str] | None = None) -> dict[str, Applied]:
    """Task → its newest applied tag, from a ledger of tags (think.csv, p_queue.csv) and the chats' tags.
    ``unread``: ``tags`` are all there are but for these agents' chats, so a tag found in neither is of a
    chat that is gone, and has no order any more."""
    orders = {tag_key(tag): as_int(tag.get("capture_order")) for tag in tags}
    newest: dict[str, Applied] = {}
    for r in ledger:
        if r.get("result") not in ("set", "cleared", "already"):
            continue
        key, at, task_id = tag_key(r), str(r.get("at") or ""), str(r.get("task_id") or "")
        order = orders.get(key, None if unread is None or key[0] in unread else 0)
        was = newest.get(task_id)
        if was is not None and was.at == at:
            order = None if order is None or was.order is None else max(order, was.order)
        if was is None or was.at <= at:
            newest[task_id] = Applied(at, order)
    return newest


def came_before(tag: Mapping[str, Any], applied: Applied | None) -> bool | None:
    """Whether a tag found now is older than the newest one applied: recorded, not applied. None: they are of
    one second and the order of the applied one is not known; nothing may be done with the tag yet."""
    if applied is None or (at := str(tag["at_ts"] or "")) > applied.at:
        return False
    if at < applied.at:
        return True
    order = as_int(tag.get("capture_order"))
    if not order:
        return False
    return None if applied.order is None else order < applied.order


def decidable(
    store: "ViewStore", ledger: list[dict[str, str]], tags: list[dict[str, Any]], pending: list[dict[str, Any]],
    chats: ReadChats | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Applied]]:
    """The ``pending`` tags that can be applied or skipped now, and ``newest_applied``; under the lock the
    ledger was read under. Where the ``tags`` at hand do not tell an order, the chats themselves are asked.
    A tag for which even they do not (a chat that cannot be read) waits, with all the tasks it names."""
    from .sessions import command_tags_of_chats

    def ready(tag: dict[str, Any]) -> bool:
        return all(came_before(tag, applied.get(tid)) is not None for tid in str(tag["tasks"] or "").split(","))

    applied = newest_applied(ledger, tags)
    if chats is None and all(map(ready, pending)):
        return pending, applied
    chats = command_tags_of_chats(store) if chats is None else chats
    every = chats.every_tag()
    unread = chats.unread | _not_listed(store, ledger, chats.listed, {str(tag["at_ts"] or "") for tag in pending})
    applied = newest_applied(ledger, every, unread)
    return [tag for tag in pending if ready(tag)], applied


def _not_listed(store: "ViewStore", ledger: list[dict[str, str]], listed: set[str], moments: set[str]) -> set[str]:
    """The agents with an applied tag of one of these moments whose chat is on disk and was missing in the
    list of chats just read: its description could not be read, and the chat is not gone. The description is
    not read again here: that it can be read now does not say what the list was made from."""
    from . import chatstore
    from .sessions import maybe_there

    missing = {tag_key(r)[0] for r in ledger if str(r.get("at") or "") in moments} - listed
    if not missing:
        return set()
    try:
        projects = os.listdir(store.data_root / chatstore.PROJECTS)
    except OSError:
        return missing   # nothing can be said of any chat now
    return {agent for agent in missing if any(
        maybe_there(chat / "chat.md") and maybe_there(chat / "meta.json")
        for chat in (chatstore.folder(store.data_root, project, agent) for project in projects)
    )}


def _published_tags(store: "ViewStore", start: str) -> list[dict[str, Any]]:
    """The tags of the last publication of the chats: enough to see whether there is anything new."""
    from .sessions import helper_ids

    # The shared Easy capture marker orders turns within a second.
    helpers = helper_ids(store)
    return [tag for tag in store.query(
        "SELECT kind, project, agent_id, session_id, turn, at_ts, tasks, creates, capture_order FROM think_tags "
        "WHERE at_ts >= ? ORDER BY at_ts, capture_order, agent_id, turn", (start,))
        if str(tag["agent_id"] or "") not in helpers]


def _not_settled(tags: list[dict[str, Any]], ledger: list[dict[str, str]]) -> list[dict[str, Any]]:
    settled = {tag_key(r) for r in ledger}
    return [tag for tag in tags if tag_key(tag) not in settled]


def pending_marks(store: "ViewStore") -> dict[str, bool]:
    """Project pending operator commands without initializing or writing a ledger."""
    with _lock:
        try:
            state = json.loads((store.data_root / STATE).read_text(encoding="utf-8-sig"))
            start = state.get("since") if isinstance(state, dict) else None
            if not isinstance(start, str) or as_local(start) is None:
                return {}
            published = _published_tags(store, start)
            ledger = rows(store) if published else []
            tags, applied = _not_settled(published, ledger), newest_applied(ledger, published)
        except (OSError, ValueError, csv.Error):
            # A missing projection leaves the persisted task marks in charge.
            return {}
        return {task_id: tag["kind"] == "think"
                for tag in tags for task_id in str(tag["tasks"] or "").split(",")
                if task_id and came_before(tag, applied.get(task_id)) is False}


def _adopt_locked(store: "ViewStore", *, from_files: bool = False,
                  chats: ReadChats | None = None) -> list[dict[str, str]]:
    start = since(store)
    if start is None:
        return []
    if not from_files and not _not_settled(_published_tags(store, start), rows(store)):
        return []
    # What is applied is always what the folders hold: a chat not published yet may carry a newer tag.
    from .sessions import command_tags_of_chats, with_session_ids

    chats = command_tags_of_chats(store) if chats is None else chats
    ledger = rows(store)
    tags, applied = decidable(store, ledger, [], _not_settled(_source_tags(start, chats), ledger), chats)
    if not (tags := with_session_ids(store, tags)):
        return []
    from . import taskreview

    try:
        taskreview.resume_task_ops(store)
    except OSError as exc:
        log.warning("resume_task_ops deferred during #think adoption: %s", exc)
    path = store.data_root / THINK_CSV
    from .entities import ENTITIES

    ent = ENTITIES["task"]
    known = {str(r.get("id") or "") for r in read_rows(store.data_root / ent.csv)}
    added: list[dict[str, str]] = []
    # task → each mark asked for it, in the order the tags were typed.
    final: dict[str, list[tuple[bool, dict]]] = {}
    for tag in tags:
        kind = str(tag["kind"] or "")
        agent, turn = str(tag["agent_id"] or ""), as_int(tag["turn"])
        ids = [x for x in str(tag["tasks"] or "").split(",") if x]
        if not ids:
            # #think beside #now / #task: the card carries it from its
            # creation (tasklib.create_task); nothing named, nothing to do.
            added.append(_row(_id(agent, turn, kind, ""), "", tag,
                              "made" if kind == "think" and str(tag["creates"] or "") else "unnamed"))
            continue
        for tid in ids:
            if tid not in known:
                added.append(_row(_id(agent, turn, kind, tid), tid, tag, "unknown"))
                continue
            if came_before(tag, applied.get(tid)):
                # Found late: its chat could not be read before.
                added.append(_row(_id(agent, turn, kind, tid), tid, tag, "skipped_older"))
                continue
            row = _row(_id(agent, turn, kind, tid), tid, tag, "")
            added.append(row)
            final.setdefault(tid, []).append((kind == "think", row))
    changed: dict[str, list[tuple[str, str, str]]] = {}
    if final:
        def mutate(rs: list[dict[str, str]]) -> bool:
            hit = False
            for r in rs:
                tid = r.get("id") or ""
                if tid not in final:
                    continue
                for on, led in final[tid]:
                    was = str(r.get("think_at") or "")
                    where = f"{led['agent_id']}#{led['turn']}"
                    if on and not was:
                        r.update(mark_fields())
                        changed.setdefault(tid, []).append(("think", "", f"set with #think in the chat ({where})"))
                        led["result"] = "set"
                        hit = True
                    elif not on and was:
                        r["think_at"] = r["think_by"] = ""
                        changed.setdefault(tid, []).append(("think", was, f"removed with #think-off in the chat ({where})"))
                        led["result"] = "cleared"
                        hit = True
                    else:
                        led["result"] = "already"
            return hit

        rewrite_rows(store.data_root / ent.csv, ent.columns, mutate)
    for r in added:
        r["result"] = r["result"] or "already"
    # The tasks first, the ledger after: a refused rewrite leaves no row
    # saying it happened, and the tag is tried again at the next read.
    from .taskevents import append_events
    for tid, ch in changed.items():
        append_events(store, tid, WHO, ch)

    def record(rs: list[dict[str, str]]) -> bool:
        have = {r.get("id") for r in rs}
        new = [r for r in added if r["id"] not in have]
        rs.extend(new)
        return bool(new)

    rewrite_rows(path, THINK_COLUMNS, record)
    store.rebuild_tasks()
    return added


def _row(rid: str, tid: str, tag: Any, result: str) -> dict[str, str]:
    return {
        "id": rid, "task_id": tid, "kind": str(tag["kind"] or ""), "project": str(tag["project"] or ""),
        "agent_id": str(tag["agent_id"] or ""), "session_id": str(tag["session_id"] or ""),
        "turn": str(as_int(tag["turn"])), "at": str(tag["at_ts"] or ""), "applied_at": now_iso(),
        "result": result,
    }
