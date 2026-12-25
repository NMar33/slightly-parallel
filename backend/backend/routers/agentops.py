"""AgentOps HTTP entry points. The MCP translator stamps the captured session."""
from fastapi import APIRouter, Body, Depends, HTTPException, Request

from ..actors import is_agent, operator_only
from ..agentops import commands, snapshot
from ..db import ViewStore
from .deps import api_url, get_store, known_project

router = APIRouter()


def refusal(status: int, data: dict | str):
    """Preserve the stable AgentOps code and only the public conflict fields."""
    from fastapi.responses import JSONResponse
    from ..agentops import reasons
    from ..agentops.contract import ErrorCode
    from ..refusals import Reason, Refused

    if isinstance(data, str):
        named = reasons.of(data)
        return JSONResponse(Refused([Reason(data, status=status)]).body() | named, status_code=status) if named else None
    code, reason = data.get("code"), data.get("reason")
    if code not in {c.value for c in ErrorCode} or not isinstance(reason, str):
        return None
    body = {"code": code, "reason": reason, "detail": reason,
            "reasons": [Reason(reason, status=status, code=code).wire()], **reasons.of(reason)}
    if code == ErrorCode.OCCUPIED and status == 409 and data.get("owner_id") and is_agent(data["owner_id"]):
        body["owner_id"] = data["owner_id"]
    if code == ErrorCode.VERSION_CONFLICT:
        body.update({k: data[k] for k in ("version", "changed") if k in data})
        if data.get("fields") == ["cursor"]:
            body["fields"] = ["cursor"]
    if data.get("separate_copy") is True:
        body["separate_copy"] = True
        if isinstance(data.get("next_step"), str):
            body["next_step"] = data["next_step"]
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
    terminal = body.get("terminal_id")
    finish = body.get("finish_terminal_id")
    if "terminal_id" in body or "finish_terminal_id" in body:
        if actor != "operator":
            raise HTTPException(403, "Operator access required")
        selected = [body[k] for k in ("terminal_id", "finish_terminal_id") if k in body]
        if len(selected) != 1 or not isinstance(selected[0], str) or not selected[0]:
            raise HTTPException(422, "Choose a terminal")
    if body.keys() - {"project", "agent_id", "session_id", "team_id", "request_id", "terminal_id", "finish_terminal_id",
                    "overview"}:
        raise HTTPException(422, "Unknown read parameter")
    if type(body.get("overview", False)) is not bool:
        raise HTTPException(422, "overview must be a boolean")
    team = body.get("team_id")
    if team is not None and not isinstance(team, str):
        raise HTTPException(422, "Choose a team")
    if actor != "operator":
        return commands.read_own(store, actor, body | {"project": project})
    return snapshot.read(store, project, team, terminal_id=terminal,
                         terminal_hub=request.app.state.terminal_hub, finish_terminal_id=finish,
                         overview=body.get("overview", False)).model_dump(mode="json")


@router.post("/api/agentops/ops_resource")
@router.post("/api/agentops/ops_intent")
@router.post("/api/agentops/ops_team")
@router.post("/api/agentops/ops_replace")
@router.post("/api/agentops/ops_work")
@router.post("/api/agentops/ops_request")
@router.post("/api/agentops/ops_result")
@router.post("/api/agentops/ops_graph")
@router.post("/api/agentops/ops_access")
@router.post("/api/agentops/ops_config")
def command(request: Request, body: dict = Body(...), store: ViewStore = Depends(get_store)) -> dict:
    actor = caller(request, body)
    project = known_project(store, body.get("project"))
    operation = request.url.path.rsplit("/", 1)[-1]
    return commands.run(store, actor, operation, body | {"project": project}, hub=request.app.state.terminal_hub)


@router.post("/api/agentops/ops_stop")
def stop_agent(request: Request, body: dict = Body(...), store: ViewStore = Depends(get_store)) -> dict:
    from ..agentops import replacement

    if caller(request, body) != "operator":
        raise HTTPException(403, "Operator access required")
    if body.keys() - {"project", "participation_id", "expected_version", "request_id"}:
        raise HTTPException(422, "Unknown command parameter")
    if not isinstance(body.get("participation_id"), str):
        raise HTTPException(422, "Choose a participant")
    project = known_project(store, body.get("project"))
    commands.admit(store.data_root, "ops_stop", body)
    return replacement.stop(store, body | {"project": project}, request.app.state.terminal_hub)


@router.post("/api/agentops/ops_spawn")
def launch(request: Request, body: dict = Body(...), store: ViewStore = Depends(get_store)) -> dict:
    from ..agentops import spawn
    from ..agentops.store import Store

    actor = caller(request, body)
    project = known_project(store, body.get("project"))
    commands.admit(store.data_root, "ops_spawn", body)
    with Store.open(store.data_root, actor, store) as current:
        commands.check_actor(current, body | {"project": project})
    payload = {k: v for k, v in body.items() if k not in ("agent_id", "session_id")}
    return spawn.run(store, actor, payload | {"project": project}, hub=request.app.state.terminal_hub,
                     api_url=api_url(request))
