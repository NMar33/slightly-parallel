"""Read the published project Registry inside the caller's snapshot transaction."""
from collections import defaultdict
from functools import cache

from fastapi import HTTPException

from . import access, contract as c, registry, registry_lifetime as lifetime
from .registry_environment import usage_place
from .requests import action_block


def options(store, item, places, uses, count, can_stop):
    result = c.Actions()
    choices = ["extend", "transfer", "release"]
    if item.kind == "environment":
        choices.append("use")
        if can_stop:
            choices.append("stop_use")
    for action in choices:
        try:
            if action in ("use", "stop_use"):
                lifetime.available(store, item)
            else:
                lifetime.authorize(store, item, action, item.version)
                if action != "extend":
                    lifetime.movable(store, item, places)
                if action == "release":
                    lifetime.releasable(store, item.project, uses, count)
        except HTTPException as exc:
            result.blocked[action] = action_block(exc.detail)
        else:
            result.allowed.append(action)
    return result


def project_records(store, project, objects, actions):
    from .snapshot import wire
    from . import registry_branch, registry_scan

    @cache
    def visible(agent):
        return access.visible_agent(store.view_store, agent, project)

    operator = store.actor == "operator"
    resources = {r.id: r for r in store.all(c.Resource) if r.project == project}
    places = {p.id: p for p in store.all(c.Workspace) if p.project == project}
    uses = [u for u in registry.active_uses(store) if u.resource_id in resources]
    counts = registry.remaining_users(uses)
    active = defaultdict(list)
    stoppable = set()
    work = ({w.id for w in store.all(c.Work) if w.project == project} if operator
            else {r["id"] for r in objects if r["type"] == "Work"})
    project_actions = actions.setdefault("project", c.Actions())
    project_actions.allowed.append("register")
    try:
        registry_branch.authorize(store, project)
    except HTTPException as exc:
        project_actions.blocked["create_branch"] = action_block(exc.detail)
    else:
        project_actions.allowed.append("create_branch")
    try:
        registry_scan.authorize(store, project)
    except HTTPException as exc:
        project_actions.blocked["scan"] = action_block(exc.detail)
    else:
        project_actions.allowed.append("scan")
    existing = {r["id"]: r for r in objects if r["type"] == "Workspace"}
    managed = defaultdict(list)
    for place in places.values():
        for key in place.owned:
            managed[key].append(place)
        if place.workspace_type == "existing":
            for key in place.shared:
                if key in resources and resources[key].address == place.directory:
                    managed[key].append(place)
    for place in places.values():
        row = existing.get(place.id)
        if not operator and not any(k in resources for k in (*place.owned, *place.shared)):
            continue
        if row is None:
            row = wire(place)
            objects.append(row)
        elif not operator:
            row.update(wire(place))
        if place.workspace_type == "existing":
            for key in place.shared:
                resource = resources.get(key)
                if resource and resource.kind == "worktree":
                    row["base_sha"] = registry.worktree_facts(resource, managed[key])["base_sha"]
                    break
        row["writer_id"] = visible(place.writer_id)
        row["owned"] = [key for key in place.owned if key in resources]
        row["shared"] = [key for key in place.shared if key in resources]
    for use in uses:
        active[use.resource_id].append(use)
        if not visible(use.agent_id) or (use.workspace_id and use.workspace_id not in places):
            continue
        objects.append(wire(use))
        if operator or store.actor == use.agent_id:
            if use.workspace_id:
                meta = access.member(store.view_store, use.agent_id, project)
                if not meta:
                    continue
                try:
                    usage_place(store, resources[use.resource_id], use.agent_id, meta["session_ref"], use.workspace_id)
                except HTTPException:
                    continue
            stoppable.add(use.resource_id)
    for item in resources.values():
        row = wire(item)
        if item.kind == "worktree":
            row.update(registry.worktree_facts(item, managed[item.id]))
        row.pop("notification_key", None)
        if item.owner and not visible(item.owner):
            row["purpose"] = None
        count = counts.get(item.id, 0)
        row.update(owner=visible(item.owner), creator=visible(item.creator),
                   work_ids=[key for key in item.work_ids if key in work],
                   remaining_users=count, history=store.owner_history(item))
        objects.append(row)
        actions[item.id] = options(store, item, managed[item.id], active[item.id], count, item.id in stoppable)
    return registry.scan_state(store, project)
