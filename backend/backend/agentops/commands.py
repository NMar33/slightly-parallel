"""Server-side checks shared by the page and identified MCP calls."""
from contextlib import nullcontext

from fastapi import HTTPException
from pydantic import ValidationError

from .. import mcp_args, memberships
from . import access, connections, context_use, graph, lifecycle, mode, naming, observations, permissions, pool, preview, replacement, requests, roles, slots, work
from . import contract as c
from .store import UNREADABLE, Store, refuse, unavailable


def config(store, body):
    project = body["project"]
    if store.actor != "operator":
        refuse(c.ErrorCode.FORBIDDEN, "Only the operator can change project settings")

    def apply():
        settings = body.get("settings")
        if not isinstance(settings, dict) or set(settings) - {
                "registry", "create_roots", "scan_roots", "base", "tiers", "model_defaults",
                "scan_interval_minutes", "escalation_minutes", "context_policy", *naming.TEMPLATES.values()}:
            raise HTTPException(422, "Invalid Registry settings")
        for field, key in naming.TEMPLATES.items():
            if settings.get(key):
                try:
                    naming.check(field, settings[key])
                except ValueError as exc:
                    raise HTTPException(422, str(exc)) from exc
        if {"tiers", "model_defaults"} & settings.keys() and not mode.team_enabled(store.view_store.data_root):
            refuse(c.ErrorCode.TEAM_STOPPED, "Team mode is off", 409)
        old = next((row for row in store.all(c.ProjectSettings) if row.project == project), None)
        if old:
            store.expect(old, body.get("expected_version"))
            saved = store.edit(old, "configured", **settings)
        else:
            saved = store.add(c.ProjectSettings, "configured", project=project, **settings)
        return {"id": saved.id, "version": saved.version}

    return store.once("ops_config", body, apply)


def catalog(store, body):
    card = body["catalog"]
    access.require(store, body["project"], "catalog", role_id=card.get("role_id") or "")

    def apply():
        if not isinstance(card, dict):
            raise HTTPException(422, "Choose a role")
        key = card.get("role_id")
        fields = card.get("fields", {})
        if key:
            old = store.find(c.Role, graph.name(key))
            if not old:
                original = next((r for r in roles.catalog(store) if r.id == key), None)
                if not original:
                    raise HTTPException(404, "Role unavailable")
                old = store._write(original, "original")
            store.expect(old, body.get("expected_version"))
            if card.get("restore_version"):
                if type(card["restore_version"]) is not int:
                    raise HTTPException(422, "Choose a version")
                source = store.get(c.Role, key, card["restore_version"])
                saved = store.edit(old, "restored", name=source.name, fields=source.fields)
            else:
                saved = store.edit(old, "updated", name=graph.name(card.get("name", old.name)), fields=fields)
        else:
            saved = store.add(c.Role, "catalog", name=graph.name(card.get("name")), fields=fields)
        return {"role_id": saved.id, "version": saved.version}

    return store.once("ops_access", body, apply)


def check_actor(store, body):
    if store.actor != "operator":
        meta = access.member(store.view_store, store.actor, body["project"])
        if not meta or meta["session_ref"] != body.get("session_id"):
            refuse(c.ErrorCode.NO_MEMBERSHIP, "Current captured session required")


def run(view, actor, operation, body, *, hub=None):
    result = execute(view, actor, operation, body, hub=hub)
    if operation == "ops_replace" and body.get("preview"):
        from .registry_transfer import last_seen
        with Store.open(view.data_root, actor, view) as store:
            previous = pool.seat_of(store, body["project"], slots.needed(body, "slot", "participation_id"),
                                    team_id=body.get("team_id"))
            seen = last_seen(store, previous)
        result.update(replacement.presence(view.data_root, hub, previous, seen))
        if actor == "operator":
            kept = replacement.tab(view.data_root, previous)
            # Elsewhere nothing says what a live terminal runs, so a press could only be refused.
            offered = not result["session_stopped"] and kept and kept.get("backend") == "tmux"
            result["stop_agent"] = {"participation_id": previous.id, "version": previous.version} if offered else None
        if result.get("workspace"):
            replacement.drop_copy_advice(result)
            from .workspace_recovery import preview as check_workspace
            result["workspace_check"] = check_workspace(view.data_root, result["workspace"]["id"])
    if operation in ("ops_graph", "ops_work", "ops_request", "ops_result", "ops_team", "ops_replace") and not body.get("preview"):
        from .delivery import flush
        flush(view, body["project"])
    return result


def admit(root, operation, body, *, store=None):
    if not mcp_args.valid_request_id(body.get("request_id")):
        raise HTTPException(422, mcp_args.REQUEST_ID_RULE)
    if operation == "ops_resource":
        if not mode.flags(root, body["project"], store=store).registry:
            refuse(c.ErrorCode.TEAM_STOPPED, "Registry is off", 409)
    elif operation != "ops_config" and not mode.team_enabled(root):
        refuse(c.ErrorCode.TEAM_STOPPED, "Team mode is off", 409)


def check_cursor(store, body):
    if "expected_cursor" in body:
        expected = body["expected_cursor"]
        if type(expected) is not int or expected != store.cursor:
            refuse(c.ErrorCode.VERSION_CONFLICT, "Refresh the preview", 409, fields=["cursor"])


def execute(view, actor, operation, body, *, hub=None):
    from . import registry, registry_transfer

    root = view.data_root
    admit(root, operation, body)
    preview.validate(operation, body)
    if not body.get("preview") and not Store.exists(root):
        # Validate first use before opening a write transaction, then check again under lock.
        run(view, actor, operation, body | {"preview": True})
    try:
        if operation == "ops_resource" and (outside := registry_transfer.outside(body)):
            from . import registry_branch, registry_candidate, registry_scan

            modules = {"registry_branch": registry_branch, "registry_candidate": registry_candidate,
                       "registry_scan": registry_scan}
            return modules[outside].run(view, actor, body)
        resolved_revisions = {}
        auto_revision = None
        if body.get("revision") is not None:
            pre_settings = None
            if Store.exists(root):
                with Store.open(root, actor, view) as reader:
                    pre_settings = registry.settings(reader, body["project"])
            pre_rev = requests.revision(body["revision"], view=view, project=body["project"], settings=pre_settings)
            if isinstance(pre_rev, c.Code) and isinstance(body["revision"], dict):
                resolved_revisions[("code", body["revision"].get("repository"), body["revision"].get("sha"))] = pre_rev
        elif operation == "ops_request" and body.get("action", "submit") in ("submit", "resubmit", "replace"):
            folders = []
            if Store.exists(root):
                with Store.open(root, actor, view) as reader:
                    folders = requests.sender_workspace_folders(reader, body["project"], body)
            auto_revision = requests.resolve_head_revision(folders)
        guard = (replacement.barrier(view, actor, body, hub)
                 if operation == "ops_replace" and not body.get("preview") else nullcontext())
        with guard as token, memberships.locked(root), Store.open(root, actor, view, write=not body.get("preview")) as current:
            current._resolved_revisions = resolved_revisions
            current._auto_revision = auto_revision
            if token is not None:
                current.input_guard = token
            check_actor(current, body)
            if body.get("preview"):
                current.check_receipt(operation, {k: v for k, v in body.items() if k != "preview"})
            store = preview.Preview(current) if body.get("preview") else current
            admit(root, operation, body, store=store)
            if operation in ("ops_resource", "ops_intent", "ops_work", "ops_request", "ops_result", "ops_team", "ops_replace"):
                handler = {"ops_resource": registry.edit, "ops_replace": lambda s, d: replacement.replace(s, d, hub, token[0] if token else None),
                           "ops_intent": observations.declare, "ops_team": lifecycle.transition,
                           "ops_work": work.edit, "ops_result": requests.report,
                           "ops_request": requests.submit if body.get("action", "submit") in ("submit", "resubmit")
                           else requests.withdraw}[operation]
                def perform():
                    cursor = store.cursor
                    check_cursor(store, body)
                    result = handler(store, body)
                    if body.get("preview") and operation in ("ops_replace", "ops_team", "ops_resource"):
                        result["cursor"] = cursor
                    return result

                result = store.once(operation, body, perform)
                return store.response(result, body["project"]) if isinstance(store, preview.Preview) else result
            handler = {"ops_config": config, "ops_graph": graph.graph,
                       "ops_access": catalog if "catalog" in body else permissions.change}[operation]
            result = handler(store, body)
            return store.response(result, body["project"]) if isinstance(store, preview.Preview) else result
    except (ValidationError, ValueError, TypeError, OverflowError, KeyError) as exc:
        raise HTTPException(422, preview.validation_problem("Invalid command parameters", exc)) from exc


def read_own(view, actor, body):
    from .snapshot import said_name, seated, summarize, wire, with_membership
    from .overview import Overview, coordinated_teams
    project, team = body["project"], body.get("team_id")
    facts = None
    # Files and tables before the lock, as the page reads them: every command waits for that lock. On 500 chats
    # this read held it for half a second, and for 15 s beside a rebuild of the tables.
    disk, view = view, access.OneReading(view)
    team_mode = mode.shown(view.data_root)
    try:
        binding = memberships.agent_view(disk, actor, for_write=True) if team_mode else None
        view.ahead(seated(view.data_root) | {actor})
    except UNREADABLE as exc:
        unavailable(exc)
    with Store.open(view.data_root, actor, view) as store:
        store.team_mode(lambda: team_mode)
        view.settle(frozenset(p.agent_id for p in store.all(c.Participation) if not p.left_at) | {actor})
        check_actor(store, body)
        enabled, registry = mode.flags(view.data_root, project, store=store)
        if not enabled and not registry:
            refuse(c.ErrorCode.TEAM_STOPPED, "Team mode and Registry are off", 409)
        records = []
        actions = {}
        agents = []
        if enabled:
            if not binding or project not in binding.members:
                refuse(c.ErrorCode.NO_MEMBERSHIP, "Current project member required")
            actor_meta = access.member(view, actor, project)
            current = c.Agent(agent_id=actor, session_ref=body["session_id"], home=binding.home,
                              name=said_name(actor_meta) if actor_meta else None)
            agents.append(with_membership(store, project, current))
            seen_agents = {actor}
            teams = {t.id: t for t in store.all(c.Team) if project in t.projects and (not team or team == t.id)}
            hubs = {h.id: h for h in store.all(c.Hub) if h.team_id in teams}
            seats = [p for p in access.active_seats(store, actor, body["session_id"]) if p.hub_id in hubs]
            visible = {hubs[p.hub_id].team_id for p in seats}
            leading = coordinated_teams(store, project, actor) & visible
            records.extend(t.model_copy(update={"projects": [project]}) for t in teams.values() if t.id in visible)
            records.extend(h for h in hubs.values() if h.team_id in visible)
            records.extend(seats)
            records.extend(g for g in store.all(c.Grant)
                           if g.agent_id == actor and g.session_ref == body["session_id"]
                           and project in g.scope.projects)
            own = {p.id for p in seats}
            works = {w.id: w for w in store.all(c.Work) if w.project == project}
            jobs = [j for j in store.all(c.Assignment) if j.participation_id in own and j.work_id in works]
            records.extend(jobs)
            records.extend(observations.records(store, {j.work_id for j in jobs}, {actor}))
            records.extend(works[j.work_id] for j in jobs)
            addresses = {seat.hub_id for seat in seats} | {h.id for h in hubs.values() if h.team_id in leading}
            records.extend(review_records(store, project, addresses, works, actor, leading=leading))
            role = roles.visible(store, project, actor, body["session_id"])
            if role:
                records.append(role)
            objects = context_use.shown(store, project, [wire(r) for r in records])
            from . import pool
            shown = list(seats)
            team_seats = set(own)
            for peer in store.all(c.Participation):
                hub = hubs.get(peer.hub_id)
                if (hub and hub.team_id in visible and peer.agent_id != actor
                        and pool.valid(store, project, peer)):
                    if teams[hub.team_id].status != "archived":
                        team_seats.add(peer.id)
                    if body.get("overview") and hub.team_id in leading:
                        shown.append(peer)
                    objects.append({"type": "Participation", **peer.model_dump(
                        mode="json", exclude={"session_ref"})})
                    if peer.agent_id not in seen_agents:
                        seen_agents.add(peer.agent_id)
                        peer_binding = access.member_binding(view, peer.agent_id, project)
                        peer_meta = peer_binding[0] if peer_binding else None
                        home = (peer_meta.get("project") if peer_meta else None) or project
                        agents.append(c.Agent(agent_id=peer.agent_id, session_ref="", home=home,
                                              name=said_name(peer_meta) if peer_meta else None,
                                              active_member=True))
            if body.get("overview"):
                facts = Overview(store, project, shown, hubs)
                known = {str(row["id"]) for row in objects}
                for job in store.all(c.Assignment):
                    if job.participation_id in team_seats and job.work_id in works and job.id not in known:
                        objects.append(wire(job))
                        if job.work_id not in known:
                            known.add(job.work_id)
                            objects.append(wire(works[job.work_id]))
            summarize(store, objects, actions)
        else:
            objects = []
        scan = None
        if registry:
            from . import registry_read
            from .snapshot import writer_places
            objects.extend(writer_places(store, project, body["session_id"], team))
            scan = registry_read.project_records(store, project, objects, actions)
        cursor = store.cursor
    if facts:
        facts.complete(view, objects)
    return c.Snapshot(project=project, scan=scan, version=max(1, cursor), team_mode=enabled, registry=registry,
                      cursor=cursor, actions=actions, objects=objects, agents=agents).model_dump(mode="json")


def review_records(store, project, hubs, works, actor=None, *, leading: set[str] | frozenset[str] = frozenset()):
    routes = [edge for edge in store.all(c.Connection) if edge.from_hub in hubs or edge.to_hub in hubs]
    types = {edge.type_id for edge in routes}
    types.update(key for hub in hubs for key in store.get(c.Hub, hub).inbound)
    yield from routes
    for rule in connections.catalog(store):
        visible = connections.visible_rule(store, project, rule, addresses=hubs)
        if visible and (rule.id in types or rule.project in (None, project)):
            yield visible
    from . import pool
    tried = pool.attempts_by_request(store)
    for request in pool.in_order(store):
        if request.work_id not in works:
            continue
        if not hubs.intersection((request.from_hub, request.to_hub, request.rules.escalation_hub_id)):
            continue
        attempts = tried.get(request.id, [])
        in_target = request.to_hub in hubs
        coordinated = in_target and store.get(c.Hub, request.to_hub).team_id in leading
        queued_for_hub = in_target and (request.status == "queued" or not attempts)
        if (actor and request.from_hub not in hubs and request.rules.escalation_hub_id not in hubs
                and not coordinated and not queued_for_hub
                and not any(a.executor == actor for a in attempts)):
            continue
        visible = connections.visible_rule(store, project, request.rules, addresses=hubs, route=request)
        if visible:
            yield request.model_copy(update={"rules": visible})
            yield from attempts
