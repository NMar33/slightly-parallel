"""Pinned templates and field overrides. Role text never grants permissions."""
from dataclasses import asdict

from .. import msgdeliver
from ..agent_roles import BUILTINS
from fastapi import HTTPException

from . import access, contract as c
from .store import Store


def catalog(store: Store) -> list[c.Role]:
    roles = {r.id: r for r in store.all(c.Role)}
    for key, card in BUILTINS.items():
        fields = asdict(card)
        name = fields.pop("name")
        for k, v in fields.items():
            if isinstance(v, tuple):
                fields[k] = list(v)
        roles.setdefault(key, c.Role(id=key, name=name, fields=fields))
    return list(roles.values())


def effective(role: c.Role, overrides: c.Fields):
    fields = {k: v for k, v in role.fields.items() if v is not None and v != ""}
    sources = dict.fromkeys(fields, "role")
    for key, value in overrides.items():
        if value is not None:
            fields[key] = value
            sources[key] = "agent"
    return fields, sources


def _record(store, agent_id, session_ref):
    return next((r for r in store.all(c.AgentRole)
                 if r.agent_id == agent_id and r.session_ref == session_ref), None)


def current(store, agent_id, session_ref):
    found = _record(store, agent_id, session_ref)
    return found if found and found.role_id else None


def unassign(store: Store, agent_id: str, session_ref: str) -> c.AgentRole | None:
    old = _record(store, agent_id, session_ref)
    if old and old.role_id:
        return store.edit(old, "role_removed", role_id="")
    return None


def assign(store: Store, agent_id: str, session_ref: str, role_id: str, overrides: c.Fields,
           *, pinned_version=None, expected_version: int | None = None,
           check_expected: bool = True) -> c.AgentRole:
    meta = msgdeliver.chat_meta(store.view_store.data_root, agent_id) if store.view_store else None
    if (not session_ref or not meta or meta.get("agent_id") != agent_id
            or meta.get("session_ref") != session_ref):
        raise HTTPException(422, "A captured session is required")
    role = next((role for role in catalog(store) if role.id == role_id), None)
    if role is None:
        raise HTTPException(404, "Role unavailable")
    for seat in access.active_seats(store, agent_id, session_ref):
        hub = store.get(c.Hub, seat.hub_id)
        if hub.role_ids and role_id not in hub.role_ids:
            raise HTTPException(409, "Role incompatible with an active hub")
    old = _record(store, agent_id, session_ref)
    values = old.overrides.copy() if old and old.role_id else {}
    for key, value in overrides.items():
        if value is None:
            values.pop(key, None)
        else:
            values[key] = value
    if old:
        if check_expected and (old.role_id or expected_version is not None):
            store.expect(old, expected_version)
        return store.edit(old, "role_changed", role_id=role_id, role_version=role.version, overrides=values)
    if check_expected and expected_version is not None:
        raise HTTPException(409, "Assignment unavailable")
    return store.add(c.AgentRole, "role_assigned", agent_id=agent_id, session_ref=session_ref,
                     role_id=role_id, role_version=role.version, overrides=values)


def visible(store, project, agent_id, session):
    """Expose a legacy card only to the exact original session until it is pinned."""
    from ..agent_roles import current_role
    from . import mode

    if not session or not project or not mode.team_enabled(store.view_store.data_root, store):
        return None
    record = _record(store, agent_id, session)
    if record is not None:
        return record if record.role_id else None
    card = current_role(store.view_store.data_root, agent_id, project, session, store=store)
    if not card:
        return None
    return c.AgentRole(
        id="legacy_" + agent_id, agent_id=agent_id, session_ref=session, role_id=card["role"], role_version=1)
