"""Operator assignments of roles. An agent reads its own with team_status."""

from fastapi import APIRouter, Body, Depends, HTTPException, Request

from .. import agent_roles, app_settings, memberships, msgdeliver
from ..actors import operator_only
from ..agent_roles import BUILTINS, SETTING
from ..db import ViewStore
from .deps import get_store

router = APIRouter()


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

    agent_roles.assign_role(
        store,
        to,
        str(project or ""),
        str(session or ""),
        role,
    )
    return {"to": to, "role": role}
