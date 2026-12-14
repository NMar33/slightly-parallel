"""Task statistics — what each task took, from the chats and the repository.

One row per task on the board: its messages, the
chats and the active minutes they span, who worked it, the commits, files
and lines the repository saw, when it was created, first worked and done,
and how it was closed.

The messages of a task are its stretch of the chat. A task closed with
``#done`` has an exact one (donelib.py); for any other the stretch is
estimated the way taskwork.py always has — from where the task is named to
where the next task is — and the row says which (``stretch``: done ·
estimated · none).

Active minutes are the spread of each chat's turns inside the stretch, each
chat at least a minute: time in the conversation, not time on the clock.

Computed once per rebuild of the store (``view_mtime``): a board of 180
tasks costs about three seconds of git the first time, then nothing.
"""

from __future__ import annotations

import json
import threading
from datetime import datetime
from typing import Any

from . import gitwork
from . import donelib, taskwork
from .db import ViewStore
from .entities import is_done
from .taskwork_batch import BoardWork

ACTIVITY_DAYS = 91
_cache: dict[str, tuple[Any, list[dict[str, Any]]]] = {}
# Only compact turn metadata survives a rebuild, keyed by the source content.
_turns: dict[str, dict[tuple[str, str], list[dict[str, Any]]]] = {}
_lock = threading.Lock()
_root_locks: dict[str, Any] = {}


def _iso(day: str, hm: str) -> str:
    """A task's YYMM-DD and HH:MM as an ISO minute."""
    if len(day) == 7 and day[4] == "-":
        return f"20{day[:2]}-{day[2:4]}-{day[5:7]}T{(hm or '00:00')[:5]}"
    return ""


def _minutes(a: str, b: str) -> float | None:
    try:
        return (datetime.fromisoformat(b[:16]) - datetime.fromisoformat(a[:16])).total_seconds() / 60
    except ValueError:
        return None


def task_rows(store: ViewStore) -> list[dict[str, Any]]:
    key = str(store.data_root)
    # The day is part of the key: ages, days in a status and "stuck" move
    # with the calendar even when no file does.
    view = getattr(store, "view_mtime", None)
    stamp = (view, datetime.now().date().isoformat()) if view is not None else None
    with _lock:
        root_lock = _root_locks.setdefault(key, threading.Lock())
    with root_lock:
        hit = _cache.get(key)
        if hit and hit[0] == stamp and stamp is not None:
            return hit[1]
        with gitwork.history_request() as history:
            rows = _compute(store)
            if history.complete:
                _cache[key] = (stamp, rows)
            return rows


def _compute(store: ViewStore) -> list[dict[str, Any]]:
    root = str(store.data_root)
    cached_turns = _turns.setdefault(root, {})
    tasks = store.query(
        "SELECT id, title, project, projects, status, created_date, created_time, archived_at, tags, sprint_id, "
        "priority, assignee, impact, effort, agent_id, lane, due_date, remember FROM tasks_mutual")
    metadata = store.query("SELECT id, agent_id, created_date, end_time, md5(turns_json) AS digest FROM sessions")
    missing = [r["id"] for r in metadata if (r["id"], r["digest"]) not in cached_turns]
    new_turns = {}
    if missing:
        for row in store.query("SELECT id, turns_json FROM sessions WHERE id IN (SELECT unnest(?))", (missing,)):
            try:
                turns = json.loads(row["turns_json"] or "[]")
            except ValueError:
                turns = []
            filing = taskwork._filing_numbers(turns)
            new_turns[row["id"]] = [{"n": t.get("n"), "at": t.get("at"), "filing": int(t.get("n") or 0) in filing}
                                    for t in turns]
    sessions = {}
    for row in metadata:
        sid, digest = row["id"], row["digest"]
        turns = cached_turns.setdefault((sid, digest), new_turns.get(sid, []))
        sessions[sid] = {**row, "agent": row["agent_id"], "day": row["created_date"], "turns": turns,
                         "filing": {int(t["n"] or 0) for t in turns if t["filing"]}}
    mentions = store.query("SELECT task_id, agent_id, session_id, turn, role, at_ts FROM task_mentions")
    events: dict[str, list[dict[str, Any]]] = {}
    for e in store.query(
            "SELECT task_id, timestamp, actor, field, old_value, new_value FROM task_events_mutual "
            "ORDER BY timestamp"):
        events.setdefault(str(e["task_id"]), []).append(e)
    # Chats a task was named in, and the days it was, for the activity strip.
    named_in: dict[str, set[str]] = {}
    days: dict[str, list[str]] = {}
    for m in mentions:
        named_in.setdefault(str(m["task_id"]), set()).add(str(m["session_id"]))
        days.setdefault(str(m["task_id"]), []).append(str(m["at_ts"] or "")[:10])
    today = datetime.now().date()
    done_rows = donelib.rows(store)
    closed_in_chat = {r["task_id"] for r in done_rows if r.get("result") == "moved"}
    exact = {r["task_id"] for r in done_rows if r.get("result") in donelib.RESOLVED}
    batch = BoardWork(store, tasks, sessions, mentions, events, done_rows)

    out: list[dict[str, Any]] = []
    for t in tasks:
        tid = str(t["id"])
        done = is_done(t.get("status"))
        evs = events.get(tid, [])
        done_at = next((str(e["timestamp"]) for e in reversed(evs)
                        if e["field"] == "status" and is_done(e["new_value"])), "") if done else ""
        created = _iso(str(t.get("created_date") or ""), str(t.get("created_time") or ""))
        if done and not done_at:
            # Done with no move in its history (imported, or older than the history).
            done_at = str(t.get("archived_at") or "") or created
        reopened = sum(1 for e in evs if e["field"] == "status" and is_done(e["old_value"]) and not is_done(e["new_value"]))
        reports = sum(1 for e in evs if e["field"] == "agent_report")
        moves = [e for e in evs if e["field"] == "status"]
        edits = sum(1 for e in evs if e["field"] not in ("status", "agent_report", "done_in_chat")
                    and not str(e["field"]).startswith("agent_"))
        # The last 91 days (13 weeks), oldest first: board events and chat
        # mentions per day — the task table draws them as a week grid.
        strip = [0] * ACTIVITY_DAYS
        for d in [str(e["timestamp"])[:10] for e in evs] + days.get(tid, []):
            try:
                back = (today - datetime.fromisoformat(d).date()).days
            except ValueError:
                continue
            if 0 <= back < ACTIVITY_DAYS:
                strip[ACTIVITY_DAYS - 1 - back] += 1

        spans = batch.with_done(tid, batch.estimated.get(tid, {}).copy())
        messages = minutes = 0
        chats = 0
        agents: set[str] = set()
        first = ""
        for sid, ranges in spans.items():
            s = sessions.get(sid)
            if not s:
                continue
            inside = [x for x in s["turns"] if any(lo <= int(x.get("n") or 0) <= hi for lo, hi in ranges)]
            if not inside:
                continue
            chats += 1
            messages += len(inside)
            agents.add(s["agent"])
            ats = [str(x.get("at") or "") for x in inside if len(str(x.get("at") or "")) >= 5]
            mins = [int(a[:2]) * 60 + int(a[3:5]) for a in ats if a[:2].isdigit()]
            if mins:
                minutes += max(1, max(mins) - min(mins) + 1)
            start = _iso(s["day"], min(ats)) if ats else ""
            if start and (not first or start < first):
                first = start
        if spans or batch.has_repo_commits(tid):
            detail = taskwork.task_work(store, tid, batch)
            if batch.git_incomplete(tid):
                work = {"files": None, "commits": None, "add": None, "del": None}
            else:
                work = {"files": len(detail["files"]), "commits": detail["commits"],
                        "add": detail["add"], "del": detail["del"]}
        elif batch.git_incomplete(tid):
            work = {"files": None, "commits": None, "add": None, "del": None}
        else:
            work = {"files": 0, "commits": 0, "add": 0, "del": 0}

        lead = _minutes(created, done_at) if created and done_at else None
        since = str(moves[-1]["timestamp"]) if moves else created
        now_iso = datetime.now().isoformat(timespec="minutes")
        age = _minutes(created, now_iso) if created else None
        in_status = _minutes(since, now_iso) if since else None
        worked = _minutes(first, done_at) if first and done_at else None
        out.append({
            "id": tid, "title": t.get("title") or "", "project": t.get("project") or "",
            "status": t.get("status") or "", "done": done, "sprint_id": t.get("sprint_id") or "",
            "created": created, "first": first, "done_at": done_at,
            "lead_hours": round(lead / 60, 2) if lead is not None and lead >= 0 else None,
            "work_hours": round(worked / 60, 2) if worked is not None and worked >= 0 else None,
            "messages": messages, "chats": chats, "minutes": minutes, "agents": sorted(agents),
            "commits": work["commits"], "files": work["files"], "add": work["add"], "del": work["del"],
            # "#done" only when the last move to done was that #done: a task
            # reopened and closed again on the board was closed on the board.
            "closed": ("#done" if tid in closed_in_chat and any(
                e["field"] == "done_in_chat" and str(e["timestamp"])[:19] == done_at[:19] for e in evs)
                else "board") if done else "",
            "stretch": "done" if tid in exact else "estimated" if spans else "none",
            "reopened": reopened, "reports": reports,
            "priority": t.get("priority") or "", "assignee": t.get("assignee") or "",
            "impact": t.get("impact") or "", "effort": t.get("effort") or "",
            "tags": [x.strip() for x in str(t.get("tags") or "").split(",") if x.strip()],
            "lane": t.get("lane") or "", "due": t.get("due_date") or "",
            "starred": str(t.get("remember") or "") == "yes", "archived": bool(t.get("archived_at")),
            "age_days": round(age / 1440, 1) if age is not None and age >= 0 else None,
            "in_status_days": round(in_status / 1440, 1) if in_status is not None and in_status >= 0 else None,
            "status_since": since, "moves": len(moves), "edits": edits,
            "named_in": len(named_in.get(tid, ())), "activity": strip,
        })
    live = {(sid, s["digest"]) for sid, s in sessions.items()}
    for k in [k for k in cached_turns if k not in live]:
        del cached_turns[k]
    out.sort(key=lambda r: (r["done_at"] or r["first"] or r["created"]), reverse=True)
    return out
