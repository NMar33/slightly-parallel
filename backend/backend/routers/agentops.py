"""AgentOps HTTP entry points. The MCP translator stamps the captured session."""
from uuid import uuid4

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response

from ..actors import is_agent, operator_only
from ..agentops import commands, snapshot
from ..db import ViewStore
from .deps import api_url, get_store, known_project, maybe_304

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
    if code is None and isinstance(reason, str):
        detail = data["detail"] if isinstance(data.get("detail"), str) and data["detail"] else reason
        body = Refused([Reason(detail, status=status)]).body() | {"reason": reason, **reasons.of(reason)}
        if isinstance(data.get("fields"), list) and all(isinstance(f, str) for f in data["fields"]):
            body["fields"] = data["fields"]
        return JSONResponse(body, status_code=status)
    if code not in {c.value for c in ErrorCode} or not isinstance(reason, str):
        return None
    body = {"code": code, "reason": reason, "detail": reason,
            "reasons": [Reason(reason, status=status, code=code).wire()], **reasons.of(reason)}
    if code == ErrorCode.OCCUPIED and status == 409 and data.get("owner_id") and is_agent(data["owner_id"]):
        body["owner_id"] = data["owner_id"]
    if code == ErrorCode.VERSION_CONFLICT:
        body.update({k: data[k] for k in ("version", "changed") if k in data})
        if isinstance(data.get("fields"), list) and all(isinstance(f, str) for f in data["fields"]):
            body["fields"] = data["fields"]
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


@router.post("/api/agentops/ops_read", response_model=dict)
def ops_read(request: Request, response: Response, body: dict = Body(...),
             store: ViewStore = Depends(get_store)) -> dict | Response:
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
    # The page asks again every five seconds. The overview and a terminal's own facts are looked up each time.
    etag = None if terminal or finish or body.get("overview") else snapshot.tag(store, project, team)
    if etag:
        if (same := maybe_304(request, etag)) is not None:
            return same
        response.headers["ETag"] = etag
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


@router.get("/api/agentops/team_tools")
def team_tools(agent_id: str = "", terminal: str = "", store: ViewStore = Depends(get_store)) -> dict:
    """Which team tools the MCP translator lists for one chat. Null: all of them."""
    from ..agentops import mode, team_digest

    return {"tools": team_digest.tools(store, agent_id, terminal) if mode.team_enabled(store.data_root) else None}


@router.post("/api/agentops/team_status")
def team_status(request: Request, body: dict = Body(...), store: ViewStore = Depends(get_store)) -> dict:
    from ..agentops import team_digest

    actor = caller(request, body)
    if actor == "operator":
        raise HTTPException(403, "The page reads ops_read. This is an agent's own view")
    if body.keys() - {"project", "agent_id", "session_id", "team_id", "full"}:
        raise HTTPException(422, "Unknown read parameter")
    if type(body.get("full", False)) is not bool:
        raise HTTPException(422, "full is true or false")
    return team_digest.read(store, actor, body | {"project": known_project(store, body.get("project"))})


@router.post("/api/agentops/team_spawn")
@router.post("/api/agentops/team_replace")
@router.post("/api/agentops/team_control")
@router.post("/api/agentops/ops_control")
def team_command(request: Request, body: dict = Body(...), store: ViewStore = Depends(get_store)) -> dict:
    from ..agentops import team_actions, team_control, tools

    actor = caller(request, body)
    operation = request.url.path.rsplit("/", 1)[-1]
    project = known_project(store, body.get("project"))
    body = {key: value for key, value in body.items() if value is not None or key == "expires_at"} | {"project": project}
    named = "team_control" if operation == "ops_control" else operation
    if actor == "operator":
        body.setdefault("request_id", uuid4().hex)      # The page sends each press once.
    if named != "team_control" and (unknown := sorted(
            body.keys() - tools.SHAPES[named].keys() - {"project", "request_id", "agent_id", "session_id"})):
        raise HTTPException(422, f"Unknown command parameter: {', '.join(unknown)}")
    admitted = "ops_resource" if body.get("op") == "resource" else "ops_graph"
    if body.get("op") != "help":
        commands.admit(store.data_root, admitted, body)
    run = {"team_spawn": team_actions.run_spawn, "team_replace": team_actions.run_replace}.get(named, team_control.run)
    return run(store, actor, body, hub=request.app.state.terminal_hub, api_url=api_url(request))


@router.post("/api/agentops/capture_tag")
def capture_tag(request: Request, body: dict = Body(...), store: ViewStore = Depends(get_store)) -> dict:
    from pathlib import Path
    from .. import msgledger
    from ..agentops import team_tags
    from ..server import HOOK_TEAM_TAG_REFUSAL

    agent_id = body.get("agent_id")
    if not isinstance(agent_id, str) or not is_agent(agent_id):
        raise HTTPException(403, HOOK_TEAM_TAG_REFUSAL)
    owned_projs = msgledger.hook_projects_of(request, store.data_root, agent_id)
    if not owned_projs:
        raise HTTPException(403, HOOK_TEAM_TAG_REFUSAL)
    if body.keys() - {"agent_id", "project", "session_id", "turn", "text", "capture_root", "quote_spans"}:
        raise HTTPException(422, "Unknown capture tag parameter")
    capture_root = body.get("capture_root")
    if not isinstance(capture_root, str) or not capture_root.strip():
        raise HTTPException(422, "capture_root is required")
    try:
        same_root = Path(capture_root).resolve() == store.data_root.resolve()
    except OSError:
        same_root = False
    if not same_root:
        raise HTTPException(409, "the hook and server use different data roots")
    project = known_project(store, body.get("project"))
    if project not in owned_projs:
        raise HTTPException(403, HOOK_TEAM_TAG_REFUSAL)
    turn = body.get("turn")
    if type(turn) is not int or turn < 1:
        raise HTTPException(422, "turn must be a positive integer")
    text = body.get("text")
    if not isinstance(text, str):
        raise HTTPException(422, "text must be a string")
    session_id = body.get("session_id")
    if session_id is not None and not isinstance(session_id, str):
        raise HTTPException(422, "session_id must be a string")
    raw_spans = body.get("quote_spans") or []
    if not isinstance(raw_spans, list):
        raise HTTPException(422, "quote_spans must be a list")
    spans: list[tuple[int, int]] = []
    for item in raw_spans:
        if (not isinstance(item, list) or len(item) != 2
                or type(item[0]) is not int or type(item[1]) is not int):
            raise HTTPException(422, "quote_spans entries must be integer pairs")
        spans.append((item[0], item[1]))
    return team_tags.handle_capture_tag(
        store,
        project=project,
        agent_id=agent_id,
        session_ref=session_id or "",
        turn=turn,
        text=text,
        quote_spans=tuple(spans),
    )
