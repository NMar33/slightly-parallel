"""One Soft reminder per owner and deadline revision, then a timed coordinator summary."""
from collections import defaultdict
import logging

from .. import clocktime, memberships, msgledger
from . import access, contract as c, expiry_gate, journal, lifecycle, mode, registry
from .store import Store

log = logging.getLogger(__name__)

MAX_REVISIONS = 100
REASONS = {
    "owner": "Your Registry resources need review.",
    "gone": "The owner has left with Registry resources still open.",
    "unread": "Registry review overdue. The owner reminder was not delivered.",
    "delivered": "Registry review overdue. The reminder was delivered without a response.",
}


def membership_exits(root):
    rows, cut = memberships.read_ledger(root)
    if cut:
        return set()
    latest = {(r["project"], r["agent_id"]): r["op"] for r in rows if r["op"] in ("leave", "join")}
    return {key for key, action in latest.items() if action == "leave"}


def departures(store, project, order):
    teams = {t.id for t in store.all(c.Team) if access.serves(t, project)}
    hubs = {h.id for h in store.all(c.Hub) if h.team_id in teams}
    left, active = {}, set()
    for seat in store.all(c.Participation):
        if seat.hub_id not in hubs:
            continue
        if seat.left_at:
            # The journal can record a handover and a departure in the same second.
            version = seat.version
            while version > 1 and store.get(c.Participation, seat.id, version - 1).left_at:
                version -= 1
            left[seat.agent_id] = max(order[seat.id, version], left.get(seat.agent_id, -1))
        else:
            active.add(seat.agent_id)
    return {owner: at for owner, at in left.items() if owner not in active}


def plan(store, now):
    state = store._state
    groups = defaultdict(list)
    configs = {cfg.project: cfg for cfg in store.all(c.ProjectSettings) if cfg.registry}
    departures_by_project, recipients, owners, deliveries = {}, {}, {}, {}
    root = store.view_store.data_root
    team = mode.team_enabled(root)
    exits = membership_exits(root) if team else set()
    order = {(e[1], e[2]): i for i, e in enumerate(state.events)} if team else {}
    # Recompute unsent groups after interruption. A lost acknowledgement
    # is different: the stable message key already exists in the ledger.
    reset = set()
    for notice in state.expiry_notices:
        if msgledger.find_return(root, notice) is None:
            reset.add(notice)
        else:
            store.add(c.Observation, "notice recorded", source="timer", at=now,
                      fact="notice_recorded", notification_key=notice)
    for key, (revision, known, project) in state.reviews.items():
        sent = {to: value for to, value in known.items() if value not in reset}
        item = store.get(c.Resource, key)
        owner = item.owner
        cfg = configs.get(project)
        if not cfg or not owner or not item.expires_at or owner == "operator":
            continue
        if project not in departures_by_project:
            departures_by_project[project] = departures(store, project, order) if team else {}
            recipients[project] = registry.scan_recipients(store, project)
        if (project, owner) not in owners:
            owners[project, owner] = access.member(store.view_store, owner, project)
        member = owners[project, owner]
        gone = not member and (project, owner) in exits
        left = departures_by_project[project].get(owner)
        if left is not None and left > order[key, state.owners[key][-1][2]]:
            gone = True
        if gone:
            reason = "gone"
        else:
            notice = sent.get(owner)
            if not notice and member:
                groups[project, owner, owner, "owner"].append(revision)
            if not recipients[project] - sent.keys() - {owner}:
                continue
            if notice and notice not in deliveries:
                row = msgledger.find_return(store.view_store.data_root, notice) or {}
                deliveries[notice] = clocktime.parse(row.get("delivered_at") or row.get("read_at"))
            delivered = deliveries.get(notice)
            if (now - (delivered or item.expires_at)).total_seconds() < cfg.escalation_minutes * 60:
                continue
            reason = "delivered" if delivered else "unread"
        for target in recipients[project] - sent.keys() - {owner}:
            groups[project, None, target, reason].append(revision)

    # Bound one CSV transaction, including a backlog restored from backup.
    remaining = MAX_REVISIONS
    for address, revisions in groups.items():
        batch = sorted(revisions)[:remaining]
        key = journal.EXPIRY_PREFIX + journal.encode([*address, batch])
        if key in reset:
            reset.remove(key)
        else:
            store.add(c.Observation, "expiry notice", source="timer", at=now,
                      fact="expiry_due", notification_key=key)
        remaining -= len(batch)
        if remaining <= 0:
            break
    for key in reset:
        store.add(c.Observation, "expiry changed", source="timer", at=now,
                  fact="expiry_reset", notification_key=key)


def deliver(store):
    state = store._state
    recipients = {}
    remaining = MAX_REVISIONS
    for key, group in state.expiry_notices.items():
        if remaining <= 0:
            break
        project, owner, target, reason, _ = group
        if not expiry_gate.current(state, group):
            remaining -= len(group[4])
            store.add(c.Observation, "obsolete expiry", source="timer", at=c.timestamp(),
                      fact="scan_notice_skipped", notification_key=key)
            continue
        if target != owner:
            if project not in recipients:
                recipients[project] = registry.scan_recipients(store, project)
            if target not in recipients[project]:
                continue
        if not expiry_gate.allowed(store.view_store.data_root, state, group, target):
            continue
        text = (REASONS[reason] + " Check Registry with team_status. "
                "Use team_control with op resource to extend or release resources.")
        remaining -= len(group[4])
        lifecycle.record(store, project, target, text, key, delivery="soft")


def send(view, now, root):
    try:
        with memberships.locked(root):
            with Store.open(root, "operator", view, write=True) as store:
                if not store._state.reviews and not store._state.expiry_notices:
                    return
                plan(store, now)
            with Store.open(root, "operator", view, write=True) as store:
                deliver(store)
    except Exception:  # noqa: BLE001 — retry committed groups on the next minute
        log.warning("Registry reminder interrupted, retrying next minute")
