"""Record an existing environment. Its address is an opaque identifier."""
from fastapi import HTTPException

from . import access, contract as c
from .graph import name
from .store import refuse


def target(store, data):
    from .registry_transfer import check_actor, participant

    project = data["project"]
    actor = store.actor
    meta = check_actor(store, data)
    agent = name(data.get("to", actor if actor != "operator" else None))
    if actor != "operator" and agent != actor:
        if data["action"] != "register":
            refuse(c.ErrorCode.FORBIDDEN, "Only the user can change their use")
        access.require(store, project, "create_resource")
    if agent != actor:
        meta = participant(store, agent, project)
    if not meta:
        refuse(c.ErrorCode.NO_MEMBERSHIP, "Choose a project member")
    return agent, meta["session_ref"]


def registration(store, data):
    project = data["project"]
    purpose = name(data.get("purpose"))
    work_ids = data.get("work_ids", [])
    if not isinstance(work_ids, list) or not all(isinstance(key, str) for key in work_ids):
        raise HTTPException(422, "Choose work in this project")
    for key in work_ids:
        work = store.find(c.Work, key)
        if not work or work.project != project:
            refuse(c.ErrorCode.FORBIDDEN, "Work unavailable")
    return purpose, work_ids


def record(store, data):
    from . import registry

    project = data["project"]
    owner, _ = target(store, data)
    if data.get("kind") != "environment" or "expires_at" not in data:
        raise HTTPException(422, "Choose an environment and its expiry or null")
    address = name(data.get("address"))
    purpose, work_ids = registration(store, data)
    other = registry.existing(store, "environment", address)
    if other:
        if other.project == project and other.owner == owner and other.status in c.LIVE_STATUSES:
            return {"resource_id": other.id, "version": other.version}
        details = {}
        if other.project == project and access.visible_agent(store.view_store, other.owner, project):
            details["owner_id"] = other.owner
        refuse(c.ErrorCode.OCCUPIED, "Already registered. Use the existing environment.", 409, **details)
    resource = registry.register(store, None, "environment", address, project=project, owner=owner,
                                 creator=store.actor, purpose=purpose, expires_at=data["expires_at"], work_ids=work_ids)
    store.add(c.Use, "using", resource_id=resource.id, agent_id=owner)
    return {"resource_id": resource.id, "version": resource.version}


def end_use(store, own, place, *, last):
    use = store.edit(own, "stopped", ended_at=c.timestamp())
    if place and last and own.resource_id in place.shared:
        store.edit(place, "detached", shared=[r for r in place.shared if r != own.resource_id])
    return use


def usage_place(store, resource, agent, session, key):
    from .registry_transfer import uncertain

    place = None
    if key is not None:
        key = name(key)
        place = store.find(c.Workspace, key)
        if (not place or place.project != resource.project or resource.id in place.owned
                or not any(s.workspace_id == place.id for s in access.active_seats(store, agent, session))):
            refuse(c.ErrorCode.FORBIDDEN, "Active workspace required")
        if store.needs_reconciliation(place):
            uncertain("Check workspace before use")
    return place


def usage(store, data):
    from .registry import active_uses
    from .registry_lifetime import available

    agent, session = target(store, data)
    resource = store.find(c.Resource, name(data.get("resource_id")))
    if not resource or resource.project != data["project"] or resource.kind != "environment":
        refuse(c.ErrorCode.FORBIDDEN, "Environment unavailable")
    store.expect(resource, data.get("expected_version"))
    available(store, resource)
    place = usage_place(store, resource, agent, session, data.get("workspace_id"))
    key = place.id if place else None
    uses = [u for u in active_uses(store, resource.id) if u.workspace_id == key]
    own = next((u for u in uses if u.agent_id == agent), None)
    if data["action"] == "stop_use":
        if not own:
            refuse(c.ErrorCode.VERSION_CONFLICT, "No current use", 409)
        use = end_use(store, own, place, last=len(uses) == 1)
    elif own:
        return {"resource_id": resource.id, "version": resource.version, "use_id": own.id}
    else:
        use = store.add(c.Use, "using", resource_id=resource.id, agent_id=agent, workspace_id=key)
        if place and resource.id not in place.shared:
            store.edit(place, "attached", shared=[*place.shared, resource.id])
    saved = store.edit(resource, data["action"])
    return {"resource_id": saved.id, "version": saved.version, "use_id": use.id}
