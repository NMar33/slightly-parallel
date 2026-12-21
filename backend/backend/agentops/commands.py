"""Server-side checks shared by the page and identified MCP calls."""
from fastapi import HTTPException
from pydantic import ValidationError

from .. import mcp_args, memberships
from . import access, graph, mode, permissions, preview, roles
from . import contract as c
from .store import Store, refuse


def config(store, body):
    project = body["project"]
    if store.actor != "operator":
        refuse(c.ErrorCode.FORBIDDEN, "Only the operator can change project settings")

    def apply():
        settings = body.get("settings")
        if not isinstance(settings, dict) or set(settings) - {"registry", "create_roots", "scan_roots", "base", "tiers", "model_defaults"}:
            raise HTTPException(422, "Invalid Registry settings")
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


def run(view, actor, operation, body):
    if not mcp_args.valid_request_id(body.get("request_id")):
        raise HTTPException(422, mcp_args.REQUEST_ID_RULE)
    root = view.data_root
    if operation != "ops_config" and not mode.team_enabled(root):
        refuse(c.ErrorCode.TEAM_STOPPED, "Team mode is off", 409)
    preview.validate(operation, body)
    if not body.get("preview") and not Store.exists(root):
        # Validate first use before opening a write transaction, then check again under lock.
        run(view, actor, operation, body | {"preview": True})
    try:
        with memberships.locked(root), Store.open(root, actor, view, write=not body.get("preview")) as current:
            check_actor(current, body)
            if body.get("preview"):
                current.check_receipt(operation, {k: v for k, v in body.items() if k != "preview"})
            store = preview.Preview(current) if body.get("preview") else current
            if operation != "ops_config" and not mode.team_enabled(root):
                refuse(c.ErrorCode.TEAM_STOPPED, "Team mode is off", 409)
            handler = {"ops_config": config, "ops_graph": graph.graph,
                       "ops_access": catalog if "catalog" in body else permissions.change}[operation]
            result = handler(store, body)
            return store.response(result) if isinstance(store, preview.Preview) else result
    except (ValidationError, TypeError, OverflowError) as exc:
        raise HTTPException(422, "Invalid command parameters") from exc


def read_own(view, actor, body):
    project, team = body["project"], body.get("team_id")
    with Store.open(view.data_root, actor, view) as store:
        check_actor(store, body)
        enabled, registry = mode.flags(view.data_root, project, store=store)
        if not enabled and not registry:
            refuse(c.ErrorCode.TEAM_STOPPED, "Team mode and Registry are off", 409)
        records = []
        if enabled:
            teams = {t.id: t for t in store.all(c.Team) if project in t.projects and (not team or team == t.id)}
            hubs = {h.id: h for h in store.all(c.Hub) if h.team_id in teams}
            seats = [p for p in store.all(c.Participation) if not p.left_at and p.agent_id == actor
                     and p.session_ref == body["session_id"] and p.hub_id in hubs]
            visible = {hubs[p.hub_id].team_id for p in seats}
            records.extend(t.model_copy(update={"projects": [project]}) for t in teams.values() if t.id in visible)
            records.extend(h for h in hubs.values() if h.team_id in visible)
            records.extend(seats)
            own = {p.id for p in seats}
            works = {w.id: w for w in store.all(c.Work) if w.project == project}
            jobs = [j for j in store.all(c.Assignment) if j.participation_id in own and j.work_id in works]
            records.extend(jobs)
            records.extend(works[j.work_id] for j in jobs)
            role = roles.visible(store, project, actor, body["session_id"])
            if role:
                records.append(role)
        return c.Snapshot(project=project, version=max(1, store.cursor), team_mode=enabled, registry=registry,
                          cursor=store.cursor, objects=[{"type": type(r).__name__, **r.model_dump(mode="json")}
                                                       for r in records]).model_dump(mode="json")
