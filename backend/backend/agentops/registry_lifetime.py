"""Change responsibility or expiry without touching the physical resource."""
from fastapi import HTTPException

from . import access, contract as c, reasons
from .graph import name
from .registry_environment import end_use
from .store import refuse


def available(store, item):
    from .registry_transfer import uncertain

    if item.status not in c.LIVE_STATUSES or store.needs_reconciliation(item):
        uncertain(reasons.text("check_resource_before_editing"))


def authorize(store, item, action, version):
    actor = store.actor
    if actor not in ("operator", item.owner):
        if action != "transfer":
            refuse(c.ErrorCode.FORBIDDEN, "Owner required")
        access.require(store, item.project, "transfer")
    store.expect(item, version)
    available(store, item)


def needs_stop(store, place, *, writer=True):
    from .registry_transfer import OPERATOR_INPUT, latest

    return writer and any(seat.workspace_id == place.id and not seat.left_at
                          and latest(store, seat) == OPERATOR_INPUT for seat in store.all(c.Participation))


def movable(store, item, places):
    from .registry_transfer import uncertain

    for place in places:
        if (place.workspace_type == "existing" and item.id in place.shared
                and item.kind in ("directory", "worktree") and item.address == place.directory):
            from .spawn_existing import pending
            if pending(store, place):
                refuse(c.ErrorCode.OCCUPIED, "Workspace in use", 409)
        elif item.id not in place.owned:
            continue
        if place.writer_id or store.needs_reconciliation(place):
            refuse(c.ErrorCode.OCCUPIED, "Hand over the managed workspace first", 409)
        if needs_stop(store, place):
            uncertain("Confirm writer shutdown after operator input")


def releasable(store, project, uses, count):
    from .registry_transfer import uncertain

    actor = store.actor
    if count and not any(u.agent_id == actor for u in uses):
        refuse(c.ErrorCode.OCCUPIED, "Other users remain", 409, remaining_users=count)
    own = []
    for use in uses:
        if use.agent_id != actor:
            continue
        place = store.find(c.Workspace, use.workspace_id) if use.workspace_id else None
        if use.workspace_id and (not place or place.project != project or store.needs_reconciliation(place)):
            uncertain("Check workspace before release")
        own.append((use, place))
    return own


def change(store, data):
    from .registry import active_uses, remaining_users
    from .registry_transfer import check_actor, participant

    check_actor(store, data)
    project, actor, action = data["project"], store.actor, data["action"]
    item = store.find(c.Resource, name(data.get("resource_id")))
    if not item or item.project != project:
        refuse(c.ErrorCode.FORBIDDEN, "Resource unavailable")
    authorize(store, item, action, data.get("expected_version"))
    uses = active_uses(store, item.id)
    count = remaining_users(uses).get(item.id, 0)
    if action == "extend":
        if "expires_at" not in data or (data["expires_at"] is not None and not isinstance(data["expires_at"], str)):
            raise HTTPException(422, "Choose expiry or null")
        saved = store.edit(item, "extended", expires_at=data["expires_at"], status="active", notification_key=None)
    else:
        movable(store, item, store.all(c.Workspace))
        if action == "transfer":
            target = name(data.get("to"))
            participant(store, target, project)
            if item.owner == target:
                raise HTTPException(422, "Choose another owner")
            saved = store.edit(item, "transferred", owner=target, status="active", notification_key=None)
        else:
            reason = name(data.get("reason"))
            own = releasable(store, project, uses, count)
            count = remaining_users(u for u in uses if u.agent_id != actor).get(item.id, 0)
            remaining = {u.workspace_id for u in uses if u.agent_id != actor}
            for use, place in own:
                end_use(store, use, place, last=use.workspace_id not in remaining)
            if count:
                saved = store.edit(item, "stopped " + reason)
            else:
                saved = store.edit(item, "released " + reason, status="released", notification_key=None)
    return {"resource_id": saved.id, "version": saved.version, "status": saved.status, "remaining_users": count}
