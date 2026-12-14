"""#done — the operator closes a task from the chat.

``#done`` in a message is the operator's verdict on a task, typed where the
work happened. The task is the one the message names (``#done tk_…``, several
ids close several), else the last task named in this chat since the previous
``#done``. None named: nothing moves, and the agent asks which one.

What it does, applied by the server like ``#important`` (the capture already
holds the message):

- **the move** — the task goes to *done*, written in its history as the
  operator's (``done_in_chat`` says where). The operator's verdict clears a
  pending agent report, as a move on the board does. A task already done or
  archived is not moved.
- **the stretch** — the messages that were the task's work: from the turn
  after the previous ``#done`` of this chat (or the turn after another task
  was last named before this one, or the chat's first turn; a task started
  by ``#now`` in that window, from its ``#now`` turn) up to and
  including the ``#done`` message. ``#done`` belongs to the task it closes.
  taskwork.py counts the task's files and commits over it.

The ledger ``done.csv`` keeps one row per (tag, task): a tag is applied once,
so moving the card back on the board is not undone by the old message. Tags
written before the feature existed are never applied: ``done.json`` holds the
moment it first ran, and older tags are history, not commands.

Turns are numbered per agent chat (chat.md), across sessions, so a stretch is
``(agent_id, start, end)`` in those numbers.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
from datetime import datetime
from pathlib import Path
from collections.abc import Sequence
from typing import Any, Callable

from . import nowlib
from .csvio import as_int, read_rows, rewrite_rows as _csv_rewrite_rows
from .db import ViewStore
from .entities import DONE_MOVE_COLUMN, DONE_MOVE_REOPENED, ENTITIES, is_done
from .date_utils import as_local, now_iso
from .file_safety import atomic_write_json
from .taskevents import append_prepared_history

DONE_CSV = "done.csv"
STATE = "done.json"
#: The moves a #done made whose ledger rows are not written yet (tk_4541b6c1).
PENDING = "done_pending.json"
DONE_COLUMNS: tuple[str, ...] = (
    "id", "task_id", "project", "agent_id", "session_id", "turn", "start_turn",
    "at", "applied_at", "result", "from_status", "excerpt",
)
# result: moved · already (done before) · archived · missing · unnamed (no task named)
RESOLVED = ("moved", "already", "archived")
DOUBT_REASONS = {
    "doubt_mentioned": "mentioned",
    "doubt_project": "other_project",
    "doubt_history": "history",
}

_adopt_lock = threading.RLock()
_lock = threading.RLock()


def rewrite_rows(
    path: Path,
    columns: Sequence[str],
    mutate: Callable[[list[dict[str, str]]], bool],
    **kwargs: Any,
) -> bool:
    from . import taskreview

    with taskreview.acquire_task_domain_lock(path.parent), _lock:
        return _csv_rewrite_rows(path, columns, mutate, **kwargs)




def since(store: ViewStore) -> str | None:
    """The moment #done became a command here; older tags are left alone."""
    return nowlib.since_stamp(store.data_root / STATE, "#done")

def rows(store: ViewStore) -> list[dict[str, str]]:
    return read_rows(store.data_root / DONE_CSV)


def _id(agent_id: str, turn: int, task_id: str) -> str:
    return "dn_" + hashlib.sha256(f"{agent_id}|{turn}|{task_id}".encode()).hexdigest()[:8]


def adopt(store: ViewStore) -> list[dict[str, str]]:
    """Apply every #done not applied yet. Idempotent; safe on every read."""
    with _adopt_lock:
        return _adopt_serialized(store)


def _adopt_serialized(store: ViewStore) -> list[dict[str, str]]:
    from . import taskreview

    with taskreview.acquire_task_domain_lock(store.data_root), _lock:
        taskreview.resume_board_sync_ops_if_pending(store)
        plan = _plan_adopt_locked(store)
        if plan is None:
            return []
        added, moves, moving, finishing, plans, journal_rows, journal_had_rows, wrote = plan
        if not moves:
            _finish_adopt_locked(
                store,
                added=added,
                moving=moving,
                finishing=finishing,
                plans=plans,
                wrote=wrote,
                journal_had_rows=journal_had_rows,
            )
            return added

    def keep_and_stage() -> None:
        _keep_pending(store.data_root, journal_rows, plans)
        for tid, row in moving.items():
            rid = row["id"]
            if row.get("result") != "moved" or rid not in plans:
                continue
            sync_op_id = "op_done_" + taskreview._hex_sha(f"{tid}:{rid}", 19)
            where = f"{row.get('agent_id', '')}#{row.get('turn', '')}"
            taskreview.stage_board_operator_sync_intent(
                store,
                tid,
                closing=True,
                is_send_back=False,
                reason=f"closed via #done ({where})",
                sync_op_id=sync_op_id,
                actor="operator",
                board_sync_guard={"done_move": rid},
            )

    _move(store, moves, moving, plans, keep_and_stage)

    with taskreview.acquire_task_domain_lock(store.data_root), _lock:
        _finish_adopt_locked(
            store,
            added=added,
            moving=moving,
            finishing=finishing,
            plans=plans,
            wrote=wrote,
            journal_had_rows=journal_had_rows,
        )
    return added


def _plan_adopt_locked(
    store: ViewStore,
) -> tuple[
    list[dict[str, str]],
    list[tuple[str, str, int]],
    dict[str, dict[str, str]],
    list[str],
    dict[str, dict[str, Any]],
    dict[str, dict[str, str]],
    bool,
    bool,
] | None:
    start = since(store)
    if start is None:
        return None
    tags = store.query(
        "SELECT project, agent_id, session_id, turn, at_ts, excerpt, tasks, direct_tasks FROM done_tags "
        "WHERE at_ts >= ? ORDER BY agent_id, turn", (start,))
    if not tags:
        return None
    path = store.data_root / DONE_CSV
    ledger = read_rows(path)
    known = {r.get("id") for r in ledger}
    # A tag with a row in the ledger is settled, whatever it closed: only the
    # new ones are worked out, and only their chats are read. Without this
    # every captured turn read every chat that ever typed #done.
    settled = {(r.get("agent_id") or "", as_int(r.get("turn"))) for r in ledger}
    tags = [t for t in tags if (str(t["agent_id"] or ""), as_int(t["turn"])) not in settled]
    if not tags:
        return None
    from . import taskreview

    taskreview.resume_task_ops(store)
    # A #done whose writes failed midway: its decisions, kept before the
    # board was written, are applied as they were and never made again.
    journal = _pending(store.data_root)
    kept_rows = {rid: r for rid, r in journal["rows"].items() if rid not in known}
    plans = {rid: p for rid, p in journal["plans"].items() if rid in kept_rows}
    kept: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for r in kept_rows.values():
        kept.setdefault((str(r.get("agent_id") or ""), as_int(r.get("turn"))), []).append(r)
    finishing: list[str] = []
    moving: dict[str, dict[str, str]] = {}
    seen: dict[str, Any] = {}
    # A settled #done ends the window for the next bare command.
    bounds: dict[str, list[int]] = {}
    for r in ledger:
        bounds.setdefault(r.get("agent_id") or "", []).append(as_int(r.get("turn")))
    tasks = {str(t["id"]): t for t in store.query(
        "SELECT id, project, projects, title, status, archived_at FROM tasks_mutual")}
    # A task is local to the chat when it is in one of the chat's projects,
    # by its project or its projects (tk_d1d25a4d step 3, note nt_258a7ed7
    # §3 «#done»). An id next to the tag closes in any project (answer 2).
    from . import memberships
    from .entitylib import project_codes
    member_of: dict[str, set[str]] = {}

    def is_local(agent: str, tid: str, home: str) -> bool:
        if agent not in member_of:
            view = memberships.agent_view(store, agent)
            member_of[agent] = set(view.members) if view is not None and view.members else {home}
        t = tasks[tid]
        return bool({str(t.get("project") or ""), *project_codes(t.get("projects"))} & member_of[agent])
    mentions: dict[str, list[tuple[int, str, str]]] = {}
    # A tool or incoming SP message can be stored in the chat's User block.
    # Only real operator turns have a fingerprint in turn_prints.
    for m in store.query(
            "SELECT m.agent_id, m.turn, m.task_id, m.role FROM task_mentions m "
            "WHERE m.task_id LIKE 'tk_%' AND (m.role <> 'user' OR EXISTS ("
            "SELECT 1 FROM turn_prints p WHERE p.project = m.project AND p.agent_id = m.agent_id "
            "AND p.session_id = m.session_id AND p.turn = m.turn)) ORDER BY m.turn, m.rowid"):
        if str(m["task_id"]) in tasks:
            mentions.setdefault(str(m["agent_id"]), []).append(
                (int(m["turn"]), str(m["task_id"]), str(m["role"] or "")))
    # A task the operator started with #now is named by that message, though
    # the message carries no id: the agent wrote the card in that turn.
    for agent, turn, tid in nowlib.card_turns(store, {str(t["agent_id"] or "") for t in tags}, ("started",), skip_server=True):
        if tid in tasks:
            mentions.setdefault(agent, []).append((turn, tid, "user"))
    # The same for a #now card the server wrote because the agent did not.
    for r in nowlib.rows(store):
        if r.get("column") == "doing" and r.get("task_id") in tasks:
            mentions.setdefault(r.get("agent_id") or "", []).append(
                (as_int(r.get("turn")), str(r["task_id"]), "user"))
    origin = _now_turns(store)
    for ms in mentions.values():
        ms.sort(key=lambda m: m[0])

    added: list[dict[str, str]] = []
    moves: list[tuple[str, str, int]] = []
    for tag in tags:
        agent, turn = str(tag["agent_id"] or ""), as_int(tag["turn"])
        if (agent, turn) in kept:
            for kept_row in kept[(agent, turn)]:
                row = {k: str(v) for k, v in kept_row.items()}
                rid, tid = row["id"], row["task_id"]
                known.add(rid)
                added.append(row)
                if row["result"] != "moved":
                    continue
                task = _board(store, seen).get(tid)
                if task is None:
                    row["result"] = "missing"
                    plans.pop(rid, None)
                    continue
                if rid in plans and _landed(store, rid, plans[rid], seen):
                    # The board took the move: it is finished, never made
                    # again — a task the operator reopened since stays open.
                    finishing.append(rid)
                    row["applied_at"] = str(plans[rid].get("at") or row["applied_at"])
                else:
                    plans.pop(rid, None)
                    now = str(task.get("status") or "")
                    if is_done(now):
                        # The board did not take it, and the operator closed
                        # it by hand since: theirs, not a #done move.
                        row["result"], row["from_status"] = "already", now
                        continue
                    moves.append((tid, row["from_status"], turn))
                    moving[tid] = row
                    tasks[tid] = {**(tasks.get(tid) or task), "status": "done"}
            bounds.setdefault(agent, []).append(turn)
            continue
        prev = max((b for b in bounds.get(agent, []) if b < turn), default=0)
        project = tag["project"]
        direct = [x for x in str(tag["direct_tasks"] or "").split(",") if x]
        mentioned = [x for x in str(tag["tasks"] or "").split(",") if x]
        named = [x for x in direct if x in tasks]
        window = [m for m in mentions.get(agent, []) if prev < m[0] <= turn]
        before = [tid for at, tid, role in window if at < turn and role == "user"]
        local = next((tid for tid in reversed(before) if is_local(agent, tid, project)), "")
        foreign = {tid for tid in mentioned if tid in tasks and not is_local(agent, tid, project)}
        # Foreign examples do not change which local task the chat was on.
        # In the DNS report, the paste repeated that same local task as well.
        fallback = not direct and (not mentioned or bool(foreign) and set(mentioned) <= foreign | {local})
        if fallback and any(prev < t < turn for t in nowlib.pending(store.data_root, agent)):
            # A preceding #now card may still be taking shape.
            continue
        if fallback and local:
            named = [local]
        doubtful = {
            tid: "doubt_project" if tid in foreign else "doubt_mentioned"
            for tid in mentioned if tid in tasks and tid not in named and tid not in direct
        }
        for tid in before:
            if tid not in named and tid != local:
                reason = "doubt_history" if is_local(agent, tid, project) else "doubt_project"
                doubtful.setdefault(tid, reason)
        if not named:
            rid = _id(agent, turn, "")
            if rid not in known:
                row = _row(rid, "", tag, turn, "unnamed", "")
                known.add(rid)
                added.append(row)
        for tid in named:
            rid = _id(agent, turn, tid)
            if rid in known:
                continue
            first = min((m[0] for m in window if m[1] == tid), default=turn)
            # The turn after another task was last named by the operator,
            # before this one was: the stretch does not reach into that task.
            other = max((m[0] for m in window if m[1] != tid and m[2] == "user" and m[0] < first), default=prev)
            t = tasks[tid]
            status = str(t.get("status") or "")
            result = ("archived" if str(t.get("archived_at") or "") or status.lower() == "done-archived"
                      else "already" if is_done(status) else "moved")
            start_turn = max(prev, other) + 1
            # A task started by #now in this window: its work begins at that
            # turn, when the card's history holds it exactly (tk_a5dc8b0c).
            now_turn = origin.get((agent, tid), 0)
            if prev < now_turn <= turn:
                start_turn = now_turn
            row = _row(rid, tid, tag, turn, result, status, start_turn=start_turn)
            known.add(rid)
            added.append(row)
            if result == "moved":
                moves.append((tid, status, turn))
                moving[tid] = row
                tasks[tid] = {**t, "status": "done"}
        for tid, reason in doubtful.items():
            added.append(_row(_id(agent, turn, tid), tid, tag, turn, reason, ""))
        bounds.setdefault(agent, []).append(turn)
    # The tasks move first, their history follows and the ledger is written
    # last: a write that fails leaves no row, and the tag is tried again at
    # the next read. Each step checks its own mark (tk_4541b6c1): every
    # decision of this read, and the plan of each move, is kept before the
    # board is written (done_pending.json), so a retry applies the same
    # decisions; the move writes its exact mark into the board row.
    # History events carry IDs made from the plan, so each is written once.
    journal_rows = {r["id"]: r for r in added}
    wrote = False
    if moving or finishing:
        _keep_pending(store.data_root, journal_rows, plans)
        wrote = True
    return added, moves, moving, finishing, plans, journal_rows, bool(journal["rows"]), wrote


def _finish_adopt_locked(
    store: ViewStore,
    *,
    added: list[dict[str, str]],
    moving: dict[str, dict[str, str]],
    finishing: list[str],
    plans: dict[str, dict[str, Any]],
    wrote: bool,
    journal_had_rows: bool,
) -> None:
    from . import taskreview

    path = store.data_root / DONE_CSV
    for r in moving.values():
        if r["id"] in plans:
            r["applied_at"] = str(plans[r["id"]].get("at") or r["applied_at"])
    taskreview.resume_task_ops_if_pending(store)
    if finishing:
        board_now = _board(store, {})
        finished_done = [
            r for r in added
            if r["id"] in finishing
            and r.get("result") == "moved"
            and r.get("task_id")
            and is_done(str((board_now.get(r["task_id"]) or {}).get("status") or ""))
        ]
        if finished_done:
            taskreview.sync_done_from_chat(store, finished_done)
    owed = {rid: plans[rid] for rid in [*finishing, *(r["id"] for r in moving.values())] if rid in plans}
    if owed:
        _history(store, owed)
    if added:
        def record(ledger: list[dict[str, str]]) -> bool:
            recorded = {row["id"] for row in ledger}
            new = [row for row in added if row["id"] not in recorded]
            ledger.extend(new)
            return bool(new)

        rewrite_rows(path, DONE_COLUMNS, record)
        store.rebuild()
    if wrote or journal_had_rows:
        # The rows are in: the decisions are done. A journal left by a
        # failure here is dropped at the next #done (its rows are in the ledger).
        try:
            _keep_pending(store.data_root, {}, {})
        except OSError:
            pass


def _pending(root: Path) -> dict[str, dict[str, dict[str, Any]]]:
    """The decisions (ledger rows) and move plans of a #done whose writes
    did not all land: ``{"rows": {rid: row}, "plans": {rid: plan}}``."""
    empty: dict[str, dict[str, dict[str, Any]]] = {"rows": {}, "plans": {}}
    try:
        got = json.loads((root / PENDING).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return empty
    if not isinstance(got, dict) or not isinstance(got.get("rows"), dict):
        return empty
    plans = got.get("plans") if isinstance(got.get("plans"), dict) else {}
    return {"rows": {str(k): v for k, v in got["rows"].items() if isinstance(v, dict)},
            "plans": {str(k): v for k, v in plans.items() if isinstance(v, dict)}}


def _keep_pending(root: Path, rows: dict[str, dict[str, str]], plans: dict[str, dict[str, Any]]) -> None:
    path = root / PENDING
    if rows:
        atomic_write_json(path, {"rows": rows, "plans": plans}, indent=0)
    else:
        path.unlink(missing_ok=True)


def _plan_events(rid: str, plan: dict[str, Any]) -> list[list[str]]:
    """The history rows of a planned move, each with an id made from the plan."""
    entries = [(str(plan.get("task") or ""), "operator", plan.get("changes") or [])]
    entries += [(str(e[0]), str(e[1]), e[2]) for e in plan.get("side") or []]
    out: list[list[str]] = []
    for k, (task, actor, changes) in enumerate(entries):
        for i, (field, old, new) in enumerate(changes):
            seed = f"{rid}|{k}|{i}|{task}|{field}|{new}".encode()
            eid = "ev_" + hashlib.sha256(seed).hexdigest()[:10]
            out.append([eid, task, str(plan.get("at") or now_iso()), actor, field, str(old), str(new)])
    return out


def _status_events(rows: list[dict[str, str]], tid: str) -> list[dict[str, str]]:
    return [e for e in rows if e.get("task_id") == tid and e.get("field") == "status"]


def _landed(store: ViewStore, rid: str, plan: dict[str, Any], seen: dict[str, Any]) -> bool:
    """A new plan lands only if the exact mark made it onto the task row."""
    tid = str(plan.get("task") or "")
    task = _board(store, seen).get(tid) or {}
    if "mark" in plan:
        mark = plan["mark"]
        return isinstance(mark, str) and bool(mark) and task.get(DONE_MOVE_COLUMN) in (mark, mark + DONE_MOVE_REOPENED)

    # Pre-upgrade journals have no board mark. Preserve their recovery
    # rule, using the original plan's history position and derived IDs.
    if "events" not in seen:
        seen["events"] = read_rows(store.data_root / "task_events.csv")
    ids = {e[0] for e in _plan_events(rid, plan)}
    if any(e.get("event_id") in ids for e in seen["events"] if e.get("task_id") == tid):
        return True
    after = _status_events(seen["events"], tid)[as_int(plan.get("events")):]
    if after:
        return is_done(after[0].get("old_value"))
    return is_done(task.get("status"))


def _board(store: ViewStore, seen: dict[str, Any]) -> dict[str, dict[str, str]]:
    """The board as the file holds it now, read once."""
    if "board" not in seen:
        seen["board"] = {r.get("id") or "": r for r in read_rows(store.data_root / ENTITIES["task"].csv)}
    return seen["board"]


def _history(store: ViewStore, plans: dict[str, dict[str, Any]]) -> None:
    """The history of each planned move, every event once: its id is made
    from the plan, and an event already in the file is not written again.
    Stamped with the moment of the move, so a reopening after it reads as
    after it."""
    append_prepared_history(store, (event for rid, plan in plans.items() for event in _plan_events(rid, plan)))


_NOW_TURN_RE = re.compile(r"with #now \(([^\s#();]+)#(\d+)[;)]")


def _now_turns(store: ViewStore) -> dict[tuple[str, str], int]:
    """(agent, task) → the exact turn of the #now that started the task, from
    the card's ``started`` event (``with #now (agent#turn; …``), written by
    the agent's create (tasklib) and by the server's card (nowlib). A card
    written before the turn was recorded has none: never estimated from the
    event's time, which can fall in a later turn."""
    out: dict[tuple[str, str], int] = {}
    for r in store.query("SELECT task_id, new_value FROM task_events_mutual WHERE field = 'started'"):
        m = _NOW_TURN_RE.search(str(r["new_value"] or ""))
        if m:
            out.setdefault((m.group(1), str(r["task_id"])), int(m.group(2)))
    return out


def _iso_minute(day: str, hm: str) -> str:
    """YYMM-DD and HH:MM as 2026-09-27T14:02 (other shapes as they came)."""
    if len(day) == 7 and day[4] == "-":
        return f"20{day[:2]}-{day[2:4]}-{day[5:7]}T{(hm or '00:00')[:5]}"
    return f"{day} {hm}".strip()


def _row(rid: str, tid: str, tag: dict, turn: int, result: str, status: str, start_turn: int = 0) -> dict[str, str]:
    return {
        "id": rid, "task_id": tid, "project": str(tag["project"] or ""),
        "agent_id": str(tag["agent_id"] or ""), "session_id": str(tag["session_id"] or ""),
        "turn": str(turn), "start_turn": str(start_turn), "at": str(tag["at_ts"] or ""),
        "applied_at": now_iso(), "result": result, "from_status": status,
        "excerpt": str(tag["excerpt"] or "")[:160],
    }


def _move(store: ViewStore, moves: list[tuple[str, str, int]], by_task: dict[str, dict[str, str]],
          plans: dict[str, dict[str, Any]], keep: Callable[[], None] | None = None) -> None:
    """Every task to done. The plan of each move (its history as the
    operator's, the stack and repeat events it sets off) is put in
    ``plans`` and kept (``keep``) before the board is written; _history
    writes it."""
    from .tasklib import after_status_change

    ent = ENTITIES["task"]
    ids = {tid for tid, _, _ in moves}

    def mutate(rs: list[dict[str, str]]) -> bool:
        changed = settled = False
        unseen = ids.copy()
        for r in rs:
            tid = r.get("id") or ""
            if tid not in unseen:
                continue
            unseen.remove(tid)
            old = r.get("status") or ""
            row = by_task[tid]
            rid = row["id"]
            if r.get(DONE_MOVE_COLUMN) in (rid, rid + DONE_MOVE_REOPENED):
                continue
            if is_done(old):
                # The task may have closed since the retry read the board.
                # Keep that decision before the report, even without a rewrite.
                row["result"], row["from_status"] = "already", old
                plans.pop(rid, None)
                settled = True
                continue
            where = f"{row['agent_id']}#{row['turn']}"
            ch = [("status", old, "done"), ("done_in_chat", "", where)]
            r["status"] = "done"
            # The operator's verdict clears a pending agent report, as a move on the board does.
            for stamp in ("agent_done_at", "agent_done_by", "agent_done_note"):
                if r.get(stamp):
                    ch.append((stamp, r[stamp], ""))
                    r[stamp] = ""
            # The operator closed it: the «think» mark is over, and the
            # agent's report after #done is not refused (thinklib).
            if r.get("think_at"):
                ch.append(("think", r["think_at"], "think mark cleared by #done"))
                r["think_at"] = r["think_by"] = ""
            # The stack advances and a repeating task re-arms, as on the board.
            # Their events wait for the rewrite to land: a refused rewrite
            # (a damaged file, a Windows replace that gave up) must not
            # leave history lines for moves that never happened.
            before = len(side_events)
            after_status_change(store, rs, r, old, ch, deferred=side_events)
            r[DONE_MOVE_COLUMN] = rid
            plans[rid] = {"task": tid, "from": old, "at": now_iso(), "changes": ch,
                          "side": side_events[before:], "mark": rid}
            changed = True
        for tid in unseen:
            row = by_task[tid]
            row["result"] = "missing"
            plans.pop(row["id"], None)
        if (changed or settled or unseen) and keep is not None:
            # Kept before the board is replaced: a move that lands is never
            # without its plan.
            keep()
        return changed

    side_events: list[tuple[str, str, list[tuple[str, str, str]]]] = []
    rewrite_rows(store.data_root / ent.csv, ent.columns, mutate)


# ---------------------------------------------------------------------------
# Reading: a task's stretches, and what they add up to
# ---------------------------------------------------------------------------


def stretches_raw(store: ViewStore, task_id: str) -> list[tuple[str, int, int]]:
    """(agent_id, first turn, #done turn) for each #done that closed this task."""
    return [(r["agent_id"], as_int(r.get("start_turn"), 1), as_int(r.get("turn")))
            for r in rows(store) if r.get("task_id") == task_id and r.get("result") in RESOLVED]


def stretches(store: ViewStore, task_id: str) -> list[dict[str, Any]]:
    """Each #done of this task: its stretch of the chat, counted."""
    out: list[dict[str, Any]] = []
    for r in rows(store):
        if r.get("task_id") != task_id or r.get("result") not in RESOLVED:
            continue
        agent, lo, hi = r["agent_id"], as_int(r.get("start_turn"), 1), as_int(r.get("turn"))
        turns: list[tuple[str, str, str]] = []   # (session, day, hh:mm)
        for s in store.query(
                "SELECT id, created_date, turns_json FROM sessions WHERE agent_id = ? ORDER BY chat_start_line",
                (agent,)):
            try:
                ts = json.loads(s.get("turns_json") or "[]")
            except ValueError:
                continue
            for t in ts if isinstance(ts, list) else []:
                if isinstance(t, dict) and lo <= as_int(t.get("n")) <= hi:
                    turns.append((str(s["id"]), str(s["created_date"]), str(t.get("at") or "")))
        minutes = 0
        by_session: dict[str, list[str]] = {}
        for sid, _, at in turns:
            by_session.setdefault(sid, []).append(at)
        for ats in by_session.values():
            mins = [int(a[:2]) * 60 + int(a[3:5]) for a in ats if len(a) >= 5 and a[:2].isdigit() and a[3:5].isdigit()]
            if mins:
                minutes += max(1, max(mins) - min(mins) + 1)
        out.append({
            "agent_id": agent, "project": r.get("project") or "", "start": lo, "end": hi,
            "turns": len(turns), "chats": len(by_session), "minutes": minutes,
            # ISO, as done_at is: one line must not carry two date formats.
            "first": _iso_minute(turns[0][1], turns[0][2]) if turns else "", "done_at": r.get("at") or "",
            "result": r.get("result") or "", "from_status": r.get("from_status") or "",
        })
    return out


# Every way a moment reaches here: ISO with or without seconds, a fraction
# or a zone, a T or a space, a one-digit hour, the YYMM-DD day form.
_MOMENT_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}|\d{4}-\d{2})[T ](\d{1,2}):(\d{2})(?::(\d{2})(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?$")


def _moment(value: object) -> datetime | None:
    """A ledger's or an event's time as naive local time; None when unreadable."""
    m = _MOMENT_RE.match(str(value or "").strip())
    if m is None:
        return None
    day, hour, minute, sec, frac, zone = m.groups()
    if len(day) == 7:
        day = f"20{day[:2]}-{day[2:4]}-{day[5:7]}"
    return as_local(f"{day}T{int(hour):02d}:{minute}:{sec or '00'}{frac or ''}{zone or ''}")


def reopened(store: ViewStore, task_id: str) -> bool:
    """Whether a task left done after its latest #done close.

    A marked move records a later reopening on the board itself.
    A historical close without a mark uses its timestamp and event order.
    """
    closed = [(m, r.get("id") or "") for r in rows(store)
              if r.get("task_id") == task_id and r.get("result") == "moved"
              if (m := _moment(r.get("applied_at"))) is not None]
    if not closed:
        return False
    # A #done moved it and the board does not hold it done: it left done,
    # whatever order its history lines were written in (a retry writes the
    # move's own late).
    board = store.query_one(f"SELECT status, {DONE_MOVE_COLUMN} FROM tasks_mutual WHERE id = ?", (task_id,))
    if board is not None and not is_done(board.get("status")):
        return True
    mark = str((board or {}).get(DONE_MOVE_COLUMN) or "")
    rid = mark.removesuffix(DONE_MOVE_REOPENED)
    if rid and any(rid == moved_id for _, moved_id in closed):
        return mark.endswith(DONE_MOVE_REOPENED)
    last, _ = max(closed)
    events = [(at, e) for e in store.query(
        "SELECT timestamp, old_value, new_value FROM task_events_mutual WHERE task_id = ? AND field = 'status' "
        "ORDER BY rowid", (task_id,)) if (at := _moment(e.get("timestamp"))) is not None]
    # In time order; within one second, in the order they were written (a
    # retry writes a move's history late, stamped with the move's moment).
    events.sort(key=lambda ev: ev[0])
    # The close itself: the first move to done at or after its moment. A
    # reopening counts after it; without it, any from its moment on.
    start = next((i for i, (at, e) in enumerate(events) if at >= last and is_done(e.get("new_value"))), None)
    later = events[start + 1:] if start is not None else [(at, e) for at, e in events if at >= last]
    return any(at >= last and is_done(e.get("old_value")) and not is_done(e.get("new_value")) for at, e in later)
