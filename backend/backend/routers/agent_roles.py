"""Operator assignments and current role reads for an identified chat."""

from uuid import uuid4

from fastapi import APIRouter, Body, Depends, HTTPException, Request

from .. import app_settings, memberships, msgdeliver
from ..actors import operator_only
from ..agent_roles import ASSIGNMENTS, BUILTINS, SETTING, current_role
from ..db import ViewStore
from ..file_safety import edit_json
from .deps import get_store
from .messages import send_message

router = APIRouter()


@router.post("/api/roles/current")
def read_current(request: Request, body: dict = Body(...), store: ViewStore = Depends(get_store)) -> dict:
    from ..server import mcp_marked

    if not mcp_marked(request.headers.raw):
        raise HTTPException(403, "a role read needs the calling chat's thread or tool process")
    agent, project = body.get("agent_id"), body.get("project")
    if not isinstance(agent, str) or not isinstance(project, str):
        return {}
    session = body.get("session_id")
    return current_role(store.data_root, agent, project, session) if isinstance(session, str) else {}


@router.post("/api/roles/assign")
def assign(request: Request, body: dict = Body(...), store: ViewStore = Depends(get_store)) -> dict:
    from ..server import has_operator_cookie, mcp_marked

    operator_only(body, "Assigning a role")
    if mcp_marked(request.headers.raw) or not has_operator_cookie(dict(request.headers.raw), request.app):
        raise HTTPException(403, "only the operator can assign a role")
    to, role = body.get("to"), body.get("role")
    if not isinstance(to, str):
        raise HTTPException(422, "choose an existing chat")
    meta = msgdeliver.chat_meta(store.data_root, to)
    if meta is None:
        raise HTTPException(422, "choose an existing chat")
    if "role" not in body or role is not None and (not isinstance(role, str) or role not in BUILTINS):
        raise HTTPException(422, "choose a built-in role or null to remove it")
    if role and not app_settings.load(store.data_root)[SETTING]:
        raise HTTPException(409, "multi-agent development is switched off")

    membership = memberships.agent_view(store, to)
    project = (membership.home if membership else "") or meta.get("project")
    if role and not project:
        raise HTTPException(422, "the chat needs a home project")

    session = meta.get("session_ref")
    if role and (not isinstance(session, str) or not session.strip()):
        raise HTTPException(422, "the chat needs a captured session reference")

    def change(rows):
        if role is None:
            rows.pop(to, None)
        else:
            binding = {"role": role, "project": project, "session_ref": session}
            if any(rows.get(to, {}).get(key) != value for key, value in binding.items()):
                rows[to] = {**binding, "notice": "role_" + uuid4().hex}

    if app_settings.load(store.data_root)[SETTING]:
        from ..agentops import roles
        from ..agentops.store import Store

        with memberships.locked(store.data_root), Store.open(store.data_root, "operator", store) as current:
            if roles.current(current, to, session):
                raise HTTPException(409, "Role pinned in AgentOps. Edit it there with its current version.")
            saved = edit_json(store.data_root / ASSIGNMENTS, change)
    else:
        saved = edit_json(store.data_root / ASSIGNMENTS, change)
    if role and app_settings.load(store.data_root)[SETTING]:
        send_message(request, {
            "to": to,
            "text": "Your role assignment changed. Call my_role {} to read your current assignment.",
        }, return_key=saved[to]["notice"])
    return {"to": to, "role": role}
