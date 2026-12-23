"""The operator's programs (programs.py): Settings › Programs and
``sp.py program`` call these.

``GET /api/programs`` lists them; ``POST /api/programs`` (``{name, about}``)
connects one and answers its key once, the key file and the MCP config the
program needs; ``POST /api/programs/{name}/revoke`` revokes its key. The two
writes are the operator's: an agent is refused, and a request without the
operator's cookie never reaches here (server.AgentsViaMcp).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, HTTPException, Request

from .. import programs
from .deps import api_url, operator_only
from ..setup_commands import mcp_server_entry
from ..integration_text import MCP_SERVER

router = APIRouter()


def _config(request: Request, key_file: str) -> dict[str, Any]:
    """The MCP server block Setup writes for a project, with the key file."""
    entry = mcp_server_entry(api_url(request))
    entry["env"] = {**entry["env"], programs.KEY_FILE_ENV: key_file}
    return {"mcpServers": {MCP_SERVER: entry}}


@router.get("/api/programs")
def listing(request: Request) -> dict[str, Any]:
    """Every program: name, about, when connected and revoked, its last call
    and its key file. Never a key."""
    root = request.app.state.settings.data_root
    rows = programs.listing(root)
    return {"programs": [{**r, "config": _config(request, r["key_file"])} for r in rows],
            "limits": {"reply_window_days": programs.REPLY_WINDOW_DAYS,
                       "replies_per_message": programs.REPLIES_PER_MESSAGE,
                       "messages_per_minute": programs.MESSAGES_PER_MINUTE}}


@router.post("/api/programs", status_code=201)
def add(request: Request, body: dict = Body(...)) -> dict[str, Any]:
    """``{name, about}`` — connect ``prog-<name>``: its key (shown once), the
    key file (readable by the operator only) and its MCP config."""
    operator_only(body, "connecting a program")
    try:
        made = programs.add(request.app.state.settings.data_root,
                            str(body.get("name") or ""), str(body.get("about") or ""))
    except programs.ProgramError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return {**made, "config": _config(request, made["key_file"])}


@router.post("/api/programs/{name}/revoke")
def revoke(request: Request, name: str, body: dict = Body(default={})) -> dict[str, Any]:
    """Revoke a program's key: its next call is refused."""
    operator_only(body, "revoking a program")
    try:
        return programs.revoke(request.app.state.settings.data_root, name)
    except programs.ProgramError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
