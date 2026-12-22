"""Only an explicit launch reference can associate a helper with its parent's declaration."""
from fastapi import HTTPException

from . import pool, requests
from . import contract as c
from .store import refuse


def declare(store, data):
    project = data["project"]
    work = requests.work_in(store, project, data["work"])
    jobs = [j for j in store.all(c.Assignment) if j.work_id == work.id and j.status in ("started", "waiting")]
    seats = [store.get(c.Participation, j.participation_id) for j in jobs]
    addresses = [p.hub_id for p in seats if p.agent_id == store.actor and pool.valid(store, project, p)]
    for request in store.all(c.Request):
        if request.work_id != work.id or request.status != "assigned":
            continue
        attempt = pool.active(store, request)
        if attempt and attempt.executor == store.actor and attempt.status in ("started", "waiting"):
            hub = pool.address(store, project, request.to_hub, issuing=False)
            if pool.eligible(store, project, hub, store.actor):
                addresses.append(hub.id)
    if not addresses or work.status != "open":
        refuse(c.ErrorCode.FORBIDDEN, "Only the current executor can declare helpers")
    pool.address(store, project, addresses[0], issuing=False)
    if data.get("intent_id"):
        intent = store.get(c.Intent, data["intent_id"])
        if intent.work != work.id or intent.parent_id != store.actor:
            refuse(c.ErrorCode.FORBIDDEN, "Not your declaration")
        confirm(store, intent, data["external_id"])
    else:
        if any(type(data.get(k, 1)) is not int for k in ("count", "round")):
            raise HTTPException(422, "Use positive integers")
        intent = store.add(c.Intent, "declared", parent_id=store.actor, work=work.id, purpose=data["purpose"],
                           role=data["role"], round=data["round"], count=data.get("count", 1), model=data.get("model"))
        if "external_id" in data:
            confirm(store, intent, data["external_id"])
    return {"intent_id": intent.id}


def confirm(store, intent, key):
    if not isinstance(key, str) or not key.strip():
        raise HTTPException(422, "Provide a launch ID")
    linked = [row for row in store.all(c.Observation) if row.source == "parent" and row.intent_id == intent.id]
    if any(row.external_id == key for row in linked):
        return
    if len(linked) >= intent.count:
        raise HTTPException(409, "All declared launches already linked")
    project = store.get(c.Work, intent.work).project
    for row in store.all(c.Observation):
        if row.source == "cli" and row.notification_key == f"helper:{intent.parent_id}:{project}:{key}":
            if row.intent_id and row.intent_id != intent.id:
                raise HTTPException(409, "Launch already linked")
            store.edit(row, "linked", intent_id=intent.id)
    store.add(c.Observation, "confirmed", source="parent", fact="confirmed", at=c.timestamp(),
              intent_id=intent.id, external_id=key)


def records(store, work_ids, agents):
    intents = [i for i in store.all(c.Intent) if i.work in work_ids and i.parent_id in agents]
    keys = {i.id for i in intents}
    yield from intents
    yield from (o for o in store.all(c.Observation) if o.intent_id in keys)


def attach(view, parent, inbox):
    """Group observed launches on an existing incoming turn. Never start a new turn."""
    from .. import memberships, sessions
    from . import mode
    from .store import Store

    root = view.data_root
    if not inbox.get("unread") or not Store.exists(root) or not mode.team_enabled(root):
        return
    projects = {row["project"] for row in inbox["unread"]}
    try:
        helpers = [a for a in view.agents() if sessions.is_helper(a) and a.get("helper_of") == parent
                   and a.get("helper_of_by") != "time" and a.get("project") in projects and a.get("session_ref")]
        if not helpers:
            return
        with memberships.locked(root), Store.open(root, parent, view, write=True) as store:
            if not mode.team_enabled(root):
                return
            summary = observe(store, parent, helpers)
    except (HTTPException, OSError, ValueError):
        # A damaged observation journal cannot prevent delivery of the user's messages.
        return
    if summary:
        inbox["agentops"] = summary


def observe(store, parent, helpers):
    seats = [p for p in store.all(c.Participation) if p.agent_id == parent and not p.left_at]
    intents = {i.id: i for i in store.all(c.Intent) if i.parent_id == parent}
    rows = store.all(c.Observation)
    seen = {r.notification_key for r in rows if r.source == "cli"}
    summaries = {}
    for helper in helpers:
        project, external = helper["project"], helper["session_ref"]
        key = f"helper:{parent}:{project}:{external}"
        if key in seen:
            continue
        if not any(pool.valid(store, project, seat)
                   and project in (team := store.get(c.Team, store.get(c.Hub, seat.hub_id).team_id)).projects
                   and team.status != "archived" for seat in seats):
            continue
        matches = {o.intent_id for o in rows if o.source == "parent" and o.external_id == external
                   and o.intent_id in intents and store.get(c.Work, intents[o.intent_id].work).project == project}
        intent = next(iter(matches)) if len(matches) == 1 else None
        store.add(c.Observation, "observed", source="cli", external_id=external, at=c.timestamp(),
                  intent_id=intent, notification_key=key, fact=helper.get("helper_kind") or "helper")
        seen.add(key)
        if not intent:
            summaries[project] = summaries.get(project, 0) + 1
    return [{"project": project, "observed": count, "work": "unknown"} for project, count in summaries.items()]
