"""One workspace handover inside the replacement transaction. Never stop a process."""
from typing import get_args

from fastapi import HTTPException

from .. import hookshared, tablink, termlib
from . import access, contract as c, mode, pool, registry_environment as environment, registry_lifetime as lifetime, slots
from .graph import name
from .store import Store, refuse


def uncertain(reason):
    refuse(c.ErrorCode.RECONCILIATION_REQUIRED, reason, 409)


def workspace(store: Store, seat: c.Participation) -> c.Workspace | None:
    if not seat.workspace_id:
        return None
    place = store.find(c.Workspace, seat.workspace_id)
    if place is None:
        uncertain("Missing workspace")
    return place


def checked(store, seat, version):
    place = workspace(store, seat)
    if place is None:
        uncertain("Missing workspace")
    assert place
    store.expect(place, version)
    current = store.get(c.Participation, seat.id)
    store.expect(current, seat.version)
    if current != seat or current.left_at or not current.session_ref or store.needs_reconciliation(place):
        uncertain("Participation or workspace changed")
    if not mode.flags(store.view_store.data_root, place.project, store=store).registry:
        refuse(c.ErrorCode.FORBIDDEN, "Registry is off")
    if place.writer_id not in (None, seat.agent_id):
        refuse(c.ErrorCode.OCCUPIED, "Another writer", 409)
    return place


OPERATOR_INPUT, WRITER_STOPPED, TERMINAL_CLOSED = "operator_input", "writer_stopped", "terminal_closed"


def last_seen(store, seat):
    # Multiple observations can have the same timestamp. Publication order is authoritative.
    facts = {o.id: o for o in store.all(c.Observation) if o.source == "cli" and o.external_id == seat.id
             and o.fact in (OPERATOR_INPUT, WRITER_STOPPED, TERMINAL_CLOSED)}
    return next((facts[event.object_id] for event in reversed(store.events()) if event.object_id in facts), None)


def latest(store, seat):
    seen = last_seen(store, seat)
    return seen and seen.fact


def edit(store, data):
    action = data.get("action")
    handler = HANDLERS.get(action) if isinstance(action, str) else None
    if not handler:
        raise HTTPException(422, {"reason": "Unknown resource action",
                                  "detail": f"Unknown resource action: {action}",
                                  "fields": ["action"]})
    return handler(store, data)


def participant(store, agent, project, session=None):
    member = access.member(store.view_store, agent, project)
    if not member or member.get("helper") or (session is not None and member.get("session_ref") != session):
        refuse(c.ErrorCode.NO_MEMBERSHIP, "Current project member required")
    return member


def check_actor(store, data):
    project = data["project"]
    if not mode.flags(store.view_store.data_root, project, store=store).registry:
        refuse(c.ErrorCode.TEAM_STOPPED, "Registry is off", 409)
    if store.actor != "operator":
        return participant(store, store.actor, project, name(data.get("session_id")))
    return None


def existing_writer(store, place):
    return place.workspace_type == "existing" and (place.writer_id or any(
        store.get(c.Workspace, place.id, v).writer_id for v in range(1, place.version)))


def release_writer(store, data):
    seat = pool.seat_of(store, data["project"], slots.needed(data, "slot", "participation_id"), team_id=data.get("team_id"))
    if store.actor != seat.agent_id:
        refuse(c.ErrorCode.FORBIDDEN, "Only the active writer can release this workspace")
    participant(store, seat.agent_id, data["project"], seat.session_ref)
    place = workspace(store, seat)
    if not place or place.project != data["project"]:
        refuse(c.ErrorCode.FORBIDDEN, "Workspace unavailable")
    place = checked(store, seat, data.get("expected_version"))
    if not place.writer_id and latest(store, seat) != OPERATOR_INPUT:
        refuse(c.ErrorCode.OCCUPIED, "No active writer", 409)
    if not place.owned and not existing_writer(store, place):
        refuse(c.ErrorCode.OCCUPIED, "No managed copy", 409)
    saved = store.edit(place, "stopped", writer_id=None)
    store.add(c.Observation, "stopped", source="cli", at=c.timestamp(), external_id=seat.id, fact=WRITER_STOPPED)
    return {"workspace_id": saved.id, "version": saved.version, "writer_id": None}


def chat_of(root, seat):
    """The chat that took this seat, as it is recorded now. None after another session or for a helper."""
    meta = tablink.chat_meta(root, seat.agent_id)
    if (not meta or meta.get("agent_id") != seat.agent_id or meta.get("helper")
            or meta.get("session_ref") != seat.session_ref):
        return None
    return meta


def closed_since(meta, seen):
    """The chat's terminal was closed with its exit confirmed, and the chat has done nothing after that."""
    if not seen or seen.fact != TERMINAL_CLOSED:
        return False
    turns = [at for at in (meta.get("last_active"), meta.get("pending_started")) if at]
    # A time that cannot be read may be a later turn.
    return all((moment := hookshared.epoch_of(at)) is not None and moment <= seen.at.timestamp() for at in turns)


def stopped(root, hub, seat, project, seen=None):
    meta = chat_of(root, seat)
    if not hub or not meta or meta.get("project") != project:
        return False
    if termlib.running_resume_refs({seat.session_ref}):  # Continued elsewhere, perhaps before its first prompt.
        return False
    if closed_since(meta, seen):
        return True
    sid = meta.get("terminal")
    return isinstance(sid, str) and hub.confirmed_stopped(
        root, sid, agent_id=seat.agent_id, project=project)


def stop_writer(store: Store, seat: c.Participation, *, expected_version: int, hub) -> c.Workspace:
    place = checked(store, seat, expected_version)
    if not place.owned and not existing_writer(store, place) and not place.writer_id:
        return place
    seen = last_seen(store, seat)
    fact = seen and seen.fact
    if fact == OPERATOR_INPUT:
        uncertain("Confirm writer shutdown after operator input")
    if not place.writer_id and fact == WRITER_STOPPED:
        return place
    if not stopped(store.view_store.data_root, hub, seat, place.project, seen):
        uncertain("Stop unconfirmed")
    return store.edit(place, "stopped", writer_id=None)


def transfer(store: Store, old_seat: c.Participation, new_seat: c.Participation, *,
             expected_version: int) -> c.Workspace:
    place = checked(store, old_seat, expected_version)
    if place.writer_id is not None:
        refuse(c.ErrorCode.OCCUPIED, "Writer still active", 409)
    if not place.owned and place.workspace_type != "existing":
        return place
    if (new_seat.hub_id != old_seat.hub_id or new_seat.agent_id == old_seat.agent_id or new_seat.left_at
            or new_seat.workspace_id or store.get(c.Participation, new_seat.id) != new_seat
            or len(set(place.owned)) != len(place.owned) or set(place.owned).intersection(place.shared)):
        uncertain("Workspace transfer changed")
    if any(p.id != old_seat.id and not p.left_at and p.workspace_id == place.id for p in store.all(c.Participation)):
        refuse(c.ErrorCode.OCCUPIED, "Separate shared workspace before transfer", 409)
    from .registry import active_uses

    active = active_uses(store)
    if place.workspace_type == "existing":
        from .spawn_existing import replace_user
        return replace_user(store, place, old_seat, new_seat, active, bool(existing_writer(store, place)))
    moves = []
    for key in place.owned:
        resource = store.find(c.Resource, key)
        uses = [u for u in active if u.resource_id == key]
        if (not resource or resource.project != place.project or resource.status not in c.LIVE_STATUSES
                or resource.owner != old_seat.agent_id or resource.discrepancy or store.needs_reconciliation(resource)
                or len(uses) != 1 or uses[0].agent_id != old_seat.agent_id or uses[0].workspace_id != place.id):
            uncertain("Resource ownership or use changed")
        if resource.kind in ("directory", "worktree"):
            from .spawn_existing import transfer_free
            transfer_free(store, resource, place)
        moves.append((resource, uses[0]))
    for resource, use in moves:
        store.edit(use, "transferred", ended_at=c.timestamp())
        store.add(c.Use, "transferred", resource_id=resource.id, workspace_id=place.id, agent_id=new_seat.agent_id)
        store.edit(resource, "transferred", owner=new_seat.agent_id, status="active", notification_key=None)
    return store.edit(place, "transferred", writer_id=new_seat.agent_id)


# These read folders or run Git, so their modules open the journal only for short steps.
OUTSIDE = {"scan": "registry_scan", "create_branch": "registry_branch"}
HANDLERS = {"extend": lifetime.change, "release": lifetime.change, "transfer": lifetime.change,
            "stop_writer": release_writer, "register": environment.record,
            "use": environment.usage, "stop_use": environment.usage}


def outside(data):
    """The module of a command that reads folders or runs Git. None: one journal transaction is enough."""
    if data["action"] == "register" and data.get("kind") in get_args(c.ScanKind):
        return "registry_candidate"
    return OUTSIDE.get(data["action"])
