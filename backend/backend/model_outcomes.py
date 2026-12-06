"""Local task outcomes grouped by first observed start, with inspectable evidence."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from typing import Any

from . import donelib, nowlib, usagelib
from .csvio import as_int
from .db import ViewStore
from .entities import DONE_STATUSES


def _moment(value: Any) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(value))
        return moment.astimezone().replace(tzinfo=None) if moment.tzinfo else moment
    except ValueError:
        return None


def report(store: ViewStore, project: str | None, days: list[str], at: datetime) -> dict[str, Any]:
    """Report current outcomes of the cohort; seeing a model on a turn establishes participation."""
    scope = " WHERE t.project = ?" if project else ""
    args = (project,) if project else ()
    rows = store.query(
        "SELECT t.id,t.title,t.project,t.status,t.archived_at,t.tags,t.created_date,t.created_time,"
        "e.timestamp,e.event_id,e.actor,e.field,e.old_value,e.new_value FROM tasks_mutual t "
        "LEFT JOIN task_events_mutual e ON t.id=e.task_id AND e.field IN ('started','status')" + scope +
        " ORDER BY t.id,e.timestamp,e.event_id", args)
    cards: dict[str, dict] = {}
    history: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        tid = str(row["id"])
        cards.setdefault(tid, row)
        if row["event_id"]:
            history[tid].append(row)

    starts: dict[str, str] = {}
    observed: dict[str, dict[int, set[str]]] = defaultdict(lambda: defaultdict(set))
    for row in nowlib.rows(store):
        observed_at = _moment(row.get("at"))
        if row.get("column") == "doing" and observed_at is not None and observed_at <= at:
            tid = row["task_id"]
            starts[tid] = min(starts.get(tid, row["at"]), row["at"])
            observed[row["agent_id"]][as_int(row["turn"])].add(tid)
    for row in donelib.rows(store):
        observed_at = _moment(row.get("at"))
        if row.get("result") == "moved" and observed_at is not None and observed_at <= at:
            observed[row["agent_id"]][as_int(row["turn"])].add(row["task_id"])

    result = []
    before = missing = 0
    for card in cards.values():
        created = str(card["created_date"] or "")
        if created > days[-1] or (created == days[-1] and str(card["created_time"] or "") > at.strftime("%H:%M:%S")):
            continue
        tid = str(card["id"])
        evs = history.get(tid, [])
        transitions = []
        times = []
        for event in evs:
            moment = _moment(event["timestamp"])
            if moment is None or moment > at:
                continue
            old, new = event["old_value"], event["new_value"]
            if event["field"] == "started" or (new == "doing" and old not in (*DONE_STATUSES, "doing")):
                times.append(moment)
            if event["field"] == "status":
                transitions.append((moment, event))
        receipt = _moment(starts.get(tid))
        if receipt is not None and receipt <= at:
            times.append(receipt)
        start = min(times) if times else None
        if start is None or any(moment < start and (e["old_value"] in DONE_STATUSES or
                                e["new_value"] in DONE_STATUSES) for moment, e in transitions):
            missing += 1
            continue
        day = usagelib.yymm_dd(start.date())
        if day < days[0]:
            before += 1
            continue
        if day > days[-1]:
            continue
        states = [e for moment, e in sorted(transitions, key=lambda v: v[0]) if moment >= start]
        accepted = [e for e in states if e["actor"] == "operator" and e["old_value"] not in DONE_STATUSES
                    and e["new_value"] in DONE_STATUSES]
        reopened = [e for e in states if e["actor"] == "operator" and e["old_value"] in DONE_STATUSES and e["new_value"] not in DONE_STATUSES]
        first = _moment(accepted[0]["timestamp"]) if accepted else None
        elapsed = int(((first or at) - start).total_seconds())
        result.append({"id": tid, "title": card["title"], "project": card["project"], "status": card["status"],
                       "archived": bool(card["archived_at"]), "tags": card["tags"] or "",
                       "started_at": start.isoformat(), "first_accepted_at": accepted[0]["timestamp"] if accepted else None,
                       "elapsed_seconds": elapsed, "acceptances": len(accepted), "reopenings": len(reopened),
                       "events": [{"id": e["event_id"], "at": e["timestamp"], "actor": e["actor"],
                                   "from": e["old_value"], "to": e["new_value"]} for e in states],
                       "models": [], "linked_turns": 0})

    by_id = {row["id"]: row for row in result}
    book = usagelib.use_prices(store.data_root)
    for agent in store.agents():
        turns = observed.get(str(agent.get("agent_id")))
        if not turns:
            continue
        linked = {n: next(iter(ids)) for n, ids in turns.items() if n > 0 and len(ids) == 1 and ids & by_id.keys()}
        folder = usagelib.chat_folder(dict(agent))
        if not linked or folder is None:
            continue
        usage = usagelib.chat_usage(folder / usagelib.USAGE_FILE, book=book)
        for n, tid in linked.items():
            turn = usage["turns"].get(n)
            last_at = _moment(turn["at"]) if turn else None
            if turn and last_at is not None and last_at <= at:
                row = by_id[tid]
                row["linked_turns"] += 1
                row["models"] = sorted(set(row["models"]).union(m for m in turn["models"] if m))
    result.sort(key=lambda row: (row["started_at"], row["id"]), reverse=True)
    return {"as_of": at.isoformat(timespec="seconds"), "days": days, "without_start": missing,
            "started_before": before, "tasks": result}
