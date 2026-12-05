"""An agent proposes; the captured operator turn is the approval."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request

from .. import duelib, sudolib, sudoplan
from ..actors import HOUSE_ACTORS, identity_of
from ..db import ViewStore
from .deps import get_store

router = APIRouter()


@router.post("/api/sudo/proposals")
def propose_changes(request: Request, body: dict = Body(...), store: ViewStore = Depends(get_store)) -> dict:
    from ..server import mcp_marked

    agent = identity_of(body)
    if agent in HOUSE_ACTORS or not mcp_marked(request.headers.raw):
        raise HTTPException(status_code=403, detail="A captured agent proposes changes through MCP.")
    store.rebuild()
    try:
        chat = sudolib.Chat(agent, str(body.get("chat_project") or ""), str(body.get("session_id") or ""))
        return sudolib.propose(store, chat, body.get("changes"))
    except sudoplan.Refused as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/api/tasks/due")
def task_due(request: Request, body: dict = Body(...), store: ViewStore = Depends(get_store)) -> dict:
    from ..server import mcp_marked

    agent = identity_of(body)
    if agent in HOUSE_ACTORS or not mcp_marked(request.headers.raw):
        raise HTTPException(status_code=403, detail="A captured agent uses #due through MCP.")
    turn = body.get("turn")
    if type(turn) is not int or turn < 1:
        raise HTTPException(status_code=422, detail="turn needs the number in the #due notice.")
    store.rebuild()
    try:
        chat = sudolib.Chat(agent, str(body.get("chat_project") or ""), str(body.get("session_id") or ""))
        return duelib.apply(store, chat, turn, body.get("changes"))
    except sudoplan.Refused as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/api/sudo/capture")
def captured_sudo(
    agent_id: str, project: str, session_id: str, capture_root: str, capture_turn: int = Query(ge=1),
    store: ViewStore = Depends(get_store),
) -> dict:
    if Path(capture_root).resolve() != store.data_root.resolve():
        raise HTTPException(status_code=409, detail="the hook and server use different data roots")
    store.rebuild()
    return sudolib.capture_outcome(store, sudolib.Chat(agent_id, project, session_id), capture_turn)
