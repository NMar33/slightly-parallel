"""Apply a team edit atomically. Local hub names are scoped to one command."""
from fastapi import HTTPException

from . import access, connections, lifecycle, pool, roles, slots
from . import contract as c
from .store import missing, refuse


def name(value):
    if not isinstance(value, str) or not value.strip():
        raise HTTPException(422, "Name required")
    return value.strip()


def graph(store, body):
    project = body["project"]
    key = body.get("team_id")
    if key is not None:
        name(key)
    # A shared team has one structure, so any edit touches the work of all its projects.
    if key is None:
        access.require(store, project, "graph")
    else:
        access.require(store, project, "graph", team_id=key)
    changes = body.get("changes", [])
    if not isinstance(changes, list) or any(not isinstance(change, dict) for change in changes):
        raise HTTPException(422, "Expected a list of changes")

    def apply():
        if key:
            current = store.get(c.Team, key)
            store.expect(current, body.get("expected_version"))
            team = current
        else:
            team = store.add(c.Team, "created", projects=[project],
                             name=lifecycle.claim_name(store, [project], name(body.get("name"))),
                             language=body.get("language"), model_defaults=body.get("model_defaults", {}))
        start = len(store._pending)
        ids = {}
        for change in changes:
            op = change.get("op")
            change = slots.translated(change)
            if op in connections.OPERATIONS:
                saved = connections.change(store, project, team, change, ids)
                if "key" in change:
                    local = name(change["key"])
                    if local in ids:
                        raise HTTPException(422, "Duplicate local key")
                    ids[local] = saved.id
                continue
            if op == "hub":
                local = name(change.get("key"))
                if local in ids or store.find(c.Hub, local):
                    raise HTTPException(422, "Duplicate hub key")
                hub = slots.create(store, team.id, name=name(change.get("name") or local), root=True,
                                   for_what=name(change.get("purpose") or "work"), role_ids=change.get("role_ids", ()))
                ids[local] = hub.id
                if change.get("manager_id"):
                    set_manager(store, hub, change["manager_id"], ids, project)
                continue
            if op in ("add_project", "remove_project"):
                team = lifecycle.change_projects(store, project, team, op, name(change.get("project")))
                continue
            target = change.get("hub_id")
            if op == "join" and not target:
                role = role_of(store, project, name(change.get("to") or change.get("agent_id")))
                target = slots.create(store, team.id, role, name=name(change["name"]) if change.get("name") else "",
                                      for_what=name(change["purpose"]) if change.get("purpose") else "",
                                      role_ids=change.get("role_ids", ())).id
            hub = slots.find(store, project, ids.get(name(target), target), team_id=team.id)
            if hub.team_id != team.id:
                missing(f"Hub {hub.id} belongs to another team", fields=["hub_id"])
            if op == "join":
                join(store, hub, project, name(change.get("to") or change.get("agent_id")))
            elif op == "manager" and "manager_id" in change:
                set_manager(store, hub, change["manager_id"], ids, project)
            elif op == "rename":
                store.edit(hub, "renamed", name=slots.claim(store, team.id, name(change.get("name")), besides=hub.id))
            else:
                raise HTTPException(422, "Unknown graph change")
        if key:
            reasons = [field for field in ("name", "language", "model_defaults") if field in body]
            reasons.extend(f"{reason} {kind} {row['id']}" for _, kind, row, reason in store._pending[start:])
            wanted = name(body.get("name", team.name))
            if wanted != team.name:
                lifecycle.claim_name(store, team.projects, wanted, besides=team.id)
            team = store.edit(team, ", ".join(reasons) or "graph", name=wanted,
                              language=body.get("language", team.language),
                              model_defaults=body.get("model_defaults", team.model_defaults))
        pool.dispatch(store, project)
        return {"team_id": team.id, "version": team.version, "ids": ids}

    return store.once("ops_graph", body, apply)


def set_manager(store, hub, value, ids, project):
    parent = None if value is None else slots.find(store, project, ids.get(name(value), value), team_id=hub.team_id).id
    seen = {hub.id}
    cursor = parent
    while cursor:
        if cursor in seen:
            raise HTTPException(409, "Reporting cycle")
        seen.add(cursor)
        manager = store.get(c.Hub, cursor)
        if manager.team_id != hub.team_id:
            access.require(store, project, "graph", team_id=manager.team_id)
        cursor = manager.manager_id
    store.edit(hub, "manager", manager_id=parent)


def role_of(store, project, agent):
    meta = access.member(store.view_store, agent, project)
    role = roles.visible(store, project, agent, meta["session_ref"]) if meta else None
    return role.role_id if role else ""


def join(store, hub, project, agent):
    meta = access.member(store.view_store, agent, project)
    if not meta:
        refuse(c.ErrorCode.NO_MEMBERSHIP, "Existing project membership required")
    session = meta["session_ref"]
    role = roles.visible(store, project, agent, session)
    access.require(store, project, "graph", team_id=hub.team_id, role_id=role.role_id if role else "")
    if hub.role_ids and (not role or role.role_id not in hub.role_ids):
        raise HTTPException(409, "Role incompatible with hub")
    for participant in store.all(c.Participation):
        if participant.hub_id == hub.id and not participant.left_at:
            if participant.agent_id == agent:
                raise HTTPException(409, "Already participating")
            if hub.purpose == "coordinate" and not hub.manager_id:
                raise HTTPException(409, "Replace the coordinator explicitly")
    now = c.timestamp()
    seat = store.add(c.Participation, "joined", hub_id=hub.id, agent_id=agent,
                     session_ref=session, joined_at=now, availability="available", idle_since=now)
    if hub.purpose == "coordinate" and not hub.manager_id:
        from . import permissions

        permissions.ensure_coordinator_grant(store, project, agent, session,
                                             participation_id=seat.id, respect_existing=True)
