"""Explicit grants, delegation bounds and global role assignments."""
from datetime import timedelta

from fastapi import HTTPException

from .. import clocktime
from . import access, roles
from . import contract as c
from .graph import name
from .store import missing, refuse


def subset(child: c.Scope, parent: c.Scope):
    for key in ("projects", "team_ids", "role_ids", "models"):
        limit = getattr(parent, key)
        value = getattr(child, key)
        if limit is not None and (value is None or not set(value) <= set(limit)):
            return False
    return all(k in child.limits and child.limits[k] <= n for k, n in parent.limits.items())


def propose(store, project, target, session, spec):
    """The grant an issuer may give, before anybody checks that its holder is there."""
    now = clocktime.now()
    seconds = spec.get("duration_seconds")
    if seconds is not None and (type(seconds) is not int or seconds <= 0):
        raise HTTPException(422, "Choose a positive duration")
    until = now + timedelta(seconds=seconds) if seconds is not None else None
    raw_scope = spec.get("scope")
    if isinstance(raw_scope, dict) and "answer_classes" in raw_scope:
        raise ValueError("answer_classes is no longer supported")
    scope = c.Scope.model_validate(raw_scope)
    if scope.projects != [project] or any(n < 0 for n in scope.limits.values()):
        raise HTTPException(422, "Choose this project and nonnegative limits")
    for key in scope.team_ids or []:
        if project not in store.get(c.Team, key).projects:
            missing(f"Team {key} is not in project {project}", fields=["team_id"])
    grant = c.Grant.model_validate(dict(
        id="preview", agent_id=target, session_ref=session, issuer=store.actor, scope=scope,
        actions=spec.get("actions"), delegable=spec.get("delegable", []), expires_at=until,
        parent_id=spec.get("parent_id"), participation_id=spec.get("participation_id")))
    if not grant.actions or not set(grant.delegable) <= set(grant.actions):
        raise HTTPException(422, "Choose actions to grant")
    if store.actor != "operator":
        parent = store.get(c.Grant, name(grant.parent_id))
        if (target == store.actor or parent.agent_id != store.actor or not subset(scope, parent.scope)
                or not set(grant.actions) <= set(parent.actions)
                or not set(grant.actions) <= set(parent.delegable)):
            refuse(c.ErrorCode.FORBIDDEN, "Delegation exceeds the parent grant")
        if parent.expires_at and (not until or until > parent.expires_at):
            grant = grant.model_copy(update={"expires_at": parent.expires_at})
    elif grant.parent_id:
        raise HTTPException(422, "Operator issues direct grants")
    return grant


def issue(store, project, target, session, spec, *, transition: str = "granted"):
    grant = propose(store, project, target, session, spec)
    if not access.live(store, grant, project, clocktime.now(), proposed=True):
        refuse(c.ErrorCode.FORBIDDEN, "Inactive grant or participation")
    return store.add(c.Grant, transition, **grant.model_dump(exclude={"id", "version"}))


def coordinator_spec(project: str, *, participation_id: str | None = None) -> dict:
    actions = list(c.COORDINATOR_ACTIONS)
    spec: dict = {"actions": actions, "delegable": actions, "scope": {"projects": [project]}}
    if participation_id:
        spec["participation_id"] = participation_id
    return spec


def has_coordinator_grant(store, project: str, target: str) -> c.Grant | None:
    now = clocktime.now()
    needed = set(c.COORDINATOR_ACTIONS)
    for grant in store.all(c.Grant):
        if (grant.agent_id == target and grant.expires_at is None
                and grant.scope.team_ids is None and grant.scope.role_ids is None
                and grant.scope.models is None and not grant.scope.limits
                and needed <= set(grant.actions) and needed <= set(grant.delegable)
                and access.live(store, grant, project, now)):
            return grant
    return None


def ensure_coordinator_grant(store, project: str, target: str, session: str, *,
                             participation_id: str | None = None,
                             respect_existing: bool = False) -> c.Grant | None:
    if store.actor != "operator":
        return None
    now = clocktime.now()
    if respect_existing and any(g.agent_id == target and access.live(store, g, project, now)
                                for g in store.all(c.Grant)):
        return None
    existing = has_coordinator_grant(store, project, target)
    if existing is not None:
        return existing
    return issue(store, project, target, session,
                 coordinator_spec(project, participation_id=participation_id),
                 transition="coordinator defaults")


def supersede_default_grants(store, project: str, target: str, session: str) -> None:
    if store.actor != "operator":
        return
    auto_ids = {key for _, key, version, _, _, reason in store._state.events
                if version == 1 and reason == "coordinator defaults"}
    auto_ids.update(row["id"] for _, kind, row, reason in store._pending
                    if kind == "Grant" and row["version"] == 1 and reason == "coordinator defaults")
    now = clocktime.now()
    for grant in store.all(c.Grant):
        if (grant.id in auto_ids and not grant.revoked_at
                and grant.agent_id == target and grant.session_ref == session
                and project in grant.scope.projects):
            store.edit(grant, "superseded", revoked_at=now)


def dependents(store, key):
    grants = store.all(c.Grant)
    seen = {key}
    while True:
        more = {g.id for g in grants if g.parent_id in seen and not g.revoked_at} - seen
        if not more:
            return sorted(seen - {key})
        seen.update(more)


def change(store, body):
    project = body["project"]
    if "expected_role_version" in body and not body.get("role_id"):
        raise HTTPException(422, "Choose a role to check its template version")
    revoke = body.get("revoke_id")
    old = store.get(c.Grant, name(revoke)) if revoke else None
    if old:
        if (body.get("to", old.agent_id) != old.agent_id or project not in old.scope.projects
                or store.actor not in ("operator", old.issuer)):
            missing(f"Grant {old.id} cannot be revoked in project {project}", fields=["revoke_id"])
        if {"grant", "role_id", "overrides"} & body.keys():
            raise HTTPException(422, "Revoke separately")

        def withdraw():
            store.expect(old, body.get("expected_version"))
            dependent_ids = dependents(store, old.id)
            revoked = store.edit(old, "revoked", revoked_at=clocktime.now())
            return {"dependent_ids": dependent_ids, "version": revoked.version}

        return store.once("ops_access", body, withdraw)

    target = name(body.get("to"))
    meta = access.member(store.view_store, target, project)
    if not meta:
        refuse(c.ErrorCode.NO_MEMBERSHIP, "Project membership required")
    session = meta["session_ref"]
    previous = roles.visible(store, project, target, session)
    role_id = body.get("role_id")
    if role_id or "overrides" in body:
        role_id = name(role_id or (previous and previous.role_id))
        team = body.get("team_id")
        access.require(store, project, "graph", team_id=team, role_id=role_id)
        if previous and previous.role_id != role_id:
            access.require(store, project, "graph", team_id=team, role_id=previous.role_id)
        if team and store.actor != "operator":
            hubs = {h.id for h in store.all(c.Hub) if h.team_id == team}
            if not any(p.hub_id in hubs for p in access.active_seats(store, target, session)):
                refuse(c.ErrorCode.FORBIDDEN, "Target outside team")
    spec = body.get("grant")
    if not isinstance(spec, (dict, type(None))) or not (role_id or spec):
        raise HTTPException(422, "Choose a grant or role")
    overrides = previous.overrides.copy() if previous else {}
    patch = body.get("overrides", {})
    if not isinstance(patch, dict):
        raise HTTPException(422, "Invalid role fields")
    overrides.update(patch)
    overrides = {k: v for k, v in overrides.items() if v is not None}

    def apply():
        result = {}
        if role_id:
            if body.get("expected_role_version") is not None:
                card = next((r for r in roles.catalog(store) if r.id == role_id), None)
                if not card:
                    raise HTTPException(404, "Role unavailable")
                store.expect(card, body["expected_role_version"])
            check_ver = "expected_version" in body
            if check_ver:
                if previous:
                    store.expect(previous, body.get("expected_version"))
                elif body.get("expected_version") is not None:
                    refuse(c.ErrorCode.VERSION_CONFLICT, "Assignment changed", 409)
            if previous and previous.id.startswith("legacy_"):
                # Keep the imported version so a stale editor cannot win again at v1.
                store.add(c.AgentRole, "imported", agent_id=target, session_ref=session,
                          role_id=previous.role_id, role_version=previous.role_version)
            pinned = roles.assign(store, target, session, role_id, patch,
                                  expected_version=body.get("expected_version"),
                                  check_expected=check_ver)
            result.update(role_id=pinned.role_id, version=pinned.version)
        if spec:
            if store.actor == "operator" and not spec.get("parent_id"):
                supersede_default_grants(store, project, target, session)
            result["grant_id"] = issue(store, project, target, session, spec).id
        elif "grant" in body:
            supersede_default_grants(store, project, target, session)
        elif role_id == "coordinator":
            auto = ensure_coordinator_grant(store, project, target, session)
            if auto is not None:
                result["grant_id"] = auto.id
        return result

    if body.get("preview"):
        granted = apply().get("grant_id")
        fields, sources = {}, {}
        if role_id:
            role = next((r for r in roles.catalog(store) if r.id == role_id), None)
            if not role:
                raise HTTPException(404, "Role unavailable")
            fields, sources = roles.effective(role, overrides)
        return c.AccessPreview.model_validate(dict(effective=fields, sources=sources,
                               grants=[store.get(c.Grant, granted)] if granted else [],
                               dependent_ids=[])).model_dump(mode="json")
    return store.once("ops_access", body, apply)
