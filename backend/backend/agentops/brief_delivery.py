"""Confirm delayed Spawn briefs and work notices from their committed messages, without resending."""
from fastapi import HTTPException

from .. import memberships, msgledger
from . import contract as c, pool, work as assignments


def received(row):
    return bool(row.get("landed_at") or row.get("read_at") or row.get("delivered_via") in ("hook", "stop"))


def _can_start(store, job, seat, project):
    try:
        assignments.require_writer(store, job, seat, project)
    except HTTPException:
        return False
    return True


def _active_assignment(store, assignment):
    member_seat = store.find(c.Participation, assignment.participation_id)
    task_work = store.find(c.Work, assignment.work_id)
    if member_seat is None or task_work is None or task_work.status != "open":
        return None
    owner_hub = store.get(c.Hub, member_seat.hub_id)
    if store.get(c.Team, owner_hub.team_id).status != "active":
        return None
    if not pool.valid(store, task_work.project, member_seat):
        return None
    return member_seat, task_work


def _may_begin(store, assignment, member_seat, task_work, launch_item=None):
    if launch_item is not None:
        if launch_item.start == "wait" or launch_item.parameters.get("start") == "wait":
            return False
    if not assignment.go_at:
        return False
    return _can_start(store, assignment, member_seat, task_work.project)


def _team_paused(store, item):
    launch = store.find(c.Launch, item.launch_id)
    if launch and (team := store.find(c.Team, launch.team_id)) and team.status == "paused":
        return True
    if item.participation_id and (seat := store.find(c.Participation, item.participation_id)):
        hub = store.find(c.Hub, seat.hub_id)
        if hub and (team := store.find(c.Team, hub.team_id)) and team.status == "paused":
            return True
    return False


def _work_status(root, store, job, entries):
    if job.status not in (*c.UNTAKEN, "accepted") or not entries:
        return None
    context = _active_assignment(store, job)
    if context is None:
        return None
    seat, work = context
    can_start = _may_begin(store, job, seat, work)
    if job.status == "accepted" and not can_start:
        return None
    got_accept = False
    for notice_key, target in entries:
        if job.status == "accepted" and target != "started":
            continue
        row = msgledger.find_return(root, notice_key)
        if (row and row["to_agent"] == seat.agent_id and row["project"] == work.project
                and row["from_agent"] == msgledger.TEAM_SENDER and received(row)):
            if target == "started" and can_start:
                return "started"
            if job.status in c.UNTAKEN:
                got_accept = True
    return "accepted" if got_accept else None


def confirmations(store):
    root = store.view_store.data_root
    confirmed = []
    pending = store._state.pending_briefs
    if pending:
        effects = [store.get(c.Effect, key) for key, _ in pending.values()]
        rows = msgledger.find_many(root, [e.result_id for e in effects])
        for effect in effects:
            item = store.get(c.Item, effect.object_id)
            if _team_paused(store, item):
                continue
            row = rows.get(effect.result_id or "")
            if row:
                launch = store.get(c.Launch, item.launch_id)
                transitions = store.transitions(effect.id)
                sender = transitions[0][1] if transitions else launch.initiator
                if (row["to_agent"] != item.agent_id or row["project"] != launch.project
                        or row["from_agent"] != sender):
                    continue
            job = store.find(c.Assignment, item.assignment_id) if item.assignment_id else None
            if job and job.participation_id != item.participation_id:
                continue
            if (row and received(row)) or (job and job.accepted_at):
                confirmed.append(("brief", item, effect))
    for job_id, entries in store._state.sent_work_notices.items():
        job = store.find(c.Assignment, job_id)
        if job and (status := _work_status(root, store, job, entries)):
            confirmed.append(("work", job_id, status))
    return confirmed


def record(view, confirmed):
    from .mode import team_enabled
    from .store import Store

    if not confirmed:
        return
    root = view.data_root
    with memberships.locked(root), Store.open(root, "operator", view, write=True) as store:
        if not team_enabled(root):
            return
        for entry in confirmed:
            if entry[0] == "brief":
                _, item, effect = entry
                if store.find(c.Item, item.id) != item or store.find(c.Effect, effect.id) != effect:
                    continue
                if _team_paused(store, item):
                    continue
                current = store._state.pending_briefs.get(item.id)
                if current == (effect.id, item.participation_id):
                    mark(store, item)
            else:
                _, job_id, _ = entry
                job = store.find(c.Assignment, job_id)
                if not job:
                    continue
                status = _work_status(root, store, job, store._state.sent_work_notices.get(job_id, ()))
                if not status:
                    continue
                now = c.timestamp()
                changes = ({"status": "started", "accepted_at": job.accepted_at or now,
                            "started_at": job.started_at or now}
                           if status == "started" else {"status": "accepted", "accepted_at": job.accepted_at or now})
                store.edit(job, c.DELIVERED, **changes)


def mark(store, item):
    assignment = store.find(c.Assignment, item.assignment_id) if item.assignment_id else None
    if assignment and assignment.status == "sent" and assignment.participation_id == item.participation_id:
        context = _active_assignment(store, assignment)
        if context is not None:
            begin_now = _may_begin(store, assignment, *context, launch_item=item)
            at = c.timestamp()
            fields = ({"status": "started", "accepted_at": at, "started_at": at}
                      if begin_now else {"status": "delivered"})
            store.edit(assignment, c.DELIVERED, **fields)
    return store.edit(item, "brief", delivery_status="delivered")
