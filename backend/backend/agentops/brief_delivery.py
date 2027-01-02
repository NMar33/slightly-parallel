"""Confirm delayed Spawn briefs from their committed message IDs, without resending."""
from .. import msgledger
from . import contract as c


def received(row):
    return bool(row.get("landed_at") or row.get("read_at") or row.get("delivered_via") in ("hook", "stop"))


def confirmations(store):
    pending = store._state.pending_briefs
    if not pending:
        return []
    effects = [store.get(c.Effect, key) for key, _ in pending.values()]
    rows = msgledger.find_many(store.view_store.data_root, [e.result_id for e in effects])
    confirmed = []
    for effect in effects:
        item = store.get(c.Item, effect.object_id)
        row = rows.get(effect.result_id or "")
        if row:
            launch = store.get(c.Launch, item.launch_id)
            if (row["to_agent"] != item.agent_id or row["project"] != launch.project
                    or row["from_agent"] != launch.initiator):
                continue
        job = store.find(c.Assignment, item.assignment_id) if item.assignment_id else None
        if job and job.participation_id != item.participation_id:
            continue
        if (row and received(row)) or (job and job.accepted_at):
            confirmed.append((item, effect))
    return confirmed


def record(view, confirmed):
    from .mode import team_enabled
    from .store import Store

    if not confirmed:
        return
    with Store.open(view.data_root, "operator", view, write=True) as store:
        if not team_enabled(view.data_root):
            return
        for item, effect in confirmed:
            if store.find(c.Item, item.id) != item or store.find(c.Effect, effect.id) != effect:
                continue
            current = store._state.pending_briefs.get(item.id)
            if current == (effect.id, item.participation_id):
                mark(store, item)


def mark(store, item):
    job = store.find(c.Assignment, item.assignment_id) if item.assignment_id else None
    if job and job.status == "sent" and job.participation_id == item.participation_id:
        # Nobody accepts a task by hand any more: an agent that has one and may start has started.
        now = c.timestamp()
        store.edit(job, c.DELIVERED, **({"status": "started", "accepted_at": now, "started_at": now} if job.go_at
                                        else {"status": "delivered"}))
    return store.edit(item, "brief", delivery_status="delivered")
