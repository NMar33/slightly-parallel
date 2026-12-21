"""AgentOps HTTP entry points. The MCP translator stamps the captured session."""
from fastapi import APIRouter, Body, Depends, HTTPException, Request

from ..actors import is_agent, operator_only
from ..agentops import commands, snapshot
from ..db import ViewStore
from .deps import get_store, known_project

router = APIRouter()


def refusal(status: int, data: dict):
    """Preserve the stable AgentOps code and only the public conflict fields."""
    from fastapi.responses import JSONResponse
    from ..agentops.contract import ErrorCode
    from ..refusals import Reason

    code, reason = data.get("code"), data.get("reason")
    if code not in {c.value for c in ErrorCode} or not isinstance(reason, str):
        return None
    body = {"code": code, "reason": reason, "detail": reason,
            "reasons": [Reason(reason, status=status, code=code).wire()]}
    if code == ErrorCode.VERSION_CONFLICT:
        body.update({k: data[k] for k in ("version", "changed") if k in data})
    return JSONResponse(body, status_code=status)


def caller(request: Request, body: dict) -> str:
    from ..server import has_operator_cookie, mcp_marked

    if {"issuer", "actor", "session_ref", "created_by", "identity_source"} & body.keys():
        raise HTTPException(422, "Identity is determined by the server")
    if mcp_marked(request.headers.raw):
        actor = body.get("agent_id")
        if not isinstance(actor, str) or not is_agent(actor) or not body.get("session_id"):
            raise HTTPException(403, "An identified chat is required")
        return actor
    if {"agent_id", "session_id"} & body.keys():
        raise HTTPException(403, "Operator access required")
    operator_only(body, "Managing teams")
    if not has_operator_cookie(dict(request.headers.raw), request.app):
        raise HTTPException(403, "Operator access required")
    return "operator"


@router.post("/api/agentops/ops_read")
def ops_read(request: Request, body: dict = Body(...), store: ViewStore = Depends(get_store)) -> dict:
    actor = caller(request, body)
    project = known_project(store, body.get("project"))
    if body.keys() - {"project", "agent_id", "session_id", "team_id", "request_id"}:
        raise HTTPException(422, "Unknown read parameter")
    team = body.get("team_id")
    if team is not None and not isinstance(team, str):
        raise HTTPException(422, "Choose a team")
    if actor != "operator":
        return commands.read_own(store, actor, body | {"project": project})
    return snapshot.read(store, project, team).model_dump(mode="json")


@router.post("/api/agentops/ops_graph")
@router.post("/api/agentops/ops_access")
@router.post("/api/agentops/ops_config")
def command(request: Request, body: dict = Body(...), store: ViewStore = Depends(get_store)) -> dict:
    actor = caller(request, body)
    project = known_project(store, body.get("project"))
    operation = request.url.path.rsplit("/", 1)[-1]
    return commands.run(store, actor, operation, body | {"project": project})


@router.post("/api/agentops/ops_spawn")
def launch(request: Request, body: dict = Body(...), store: ViewStore = Depends(get_store)) -> dict:
    from .. import mcp_args
    from ..agentops import mode, spawn
    from ..agentops.contract import ErrorCode
    from ..agentops.store import Store, refuse

    actor = caller(request, body)
    project = known_project(store, body.get("project"))
    if not mode.team_enabled(store.data_root):
        refuse(ErrorCode.TEAM_STOPPED, "Team mode is off", 409)
    if not mcp_args.valid_request_id(body.get("request_id")):
        raise HTTPException(422, mcp_args.REQUEST_ID_RULE)
    with Store.open(store.data_root, actor, store) as current:
        commands.check_actor(current, body | {"project": project})
    payload = {k: v for k, v in body.items() if k not in ("agent_id", "session_id")}
    return spawn.run(store, actor, payload | {"project": project}, hub=request.app.state.terminal_hub)
