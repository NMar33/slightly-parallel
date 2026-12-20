"""Chat memory routes — read depths, batch fragment session writes, operator fragment edits, and 3-level switches.

Routes:
  GET    /api/chats/{agent_id}/memory                      read topics, fragments, depths, state, and expanded items (P10-pure)
  POST   /api/chats/{agent_id}/memory/context              assemble budget-bounded memory context packet and operational read_id
  POST   /api/chats/{agent_id}/memory/ack                  capture-hook delivery ack and Stop/problem observation (X-SP-Stop-Proof only)
  POST   /api/chats/{agent_id}/memory/observe              MCP read-tool telemetry sidecar for expand and bypass events
  POST   /api/chats/{agent_id}/memory/mark                 batch fragment & topic session write (MCP chat_mark)
  POST   /api/chats/{agent_id}/memory/mode                 operator-only chat memory switch (true / false / null)
  PATCH  /api/chats/{agent_id}/memory/fragments/{frag_id}  operator-only edit of turns, importance/weight_override, tasks, cores, revoked_invalidations
  GET    /api/chats/{agent_id}/memory/lineage              read chat inheritance lineage and effective cutoffs (P10-pure)
  PATCH  /api/chats/{agent_id}/memory/lineage              operator-only edit of chat inheritance lineage (inherited_from)
  GET    /api/projects/memory                              per-project chat memory overview (P10-pure)
  GET    /api/projects/{project}/memory                    one project's chat memory state (P10-pure)
  POST   /api/projects/{project}/memory                    operator-only project memory switch (true / false / null)
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request

from .. import chatmemory as CM, chatstore, msgledger
from ..db import ViewStore
from .deps import get_store, not_found, operator_only

router = APIRouter()


def operator_viewer(request: Request) -> bool:
    from ..server import has_operator_cookie, mcp_marked

    headers = request.headers.raw
    return not mcp_marked(headers) and has_operator_cookie(dict(headers), request.app)


def _refused(exc: CM.ChatMemoryRefused) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=str(exc))


@router.get(f"{chatstore.CHATS_API}/{{agent_id}}/memory")
def chat_memory_read(
    request: Request,
    agent_id: str,
    project: str = Query(""),
    depth: str = Query(""),
    topic: str = Query(""),
    fragment: str = Query(""),
    expand: str = Query(""),
    read_id: str = Query(""),
    caller_chat: str = Query(""),
    include_markup: int = Query(0, ge=0, le=1),
    store: ViewStore = Depends(get_store),
) -> dict[str, Any]:
    expand_list = [x.strip() for x in expand.split(",") if x.strip()] if expand else []
    try:
        return CM.read_chat_memory(
            store,
            agent_id,
            project=project,
            depth=depth,
            topic=topic,
            fragment=fragment,
            expand=expand_list,
            read_id=read_id,
            caller_chat=caller_chat,
            include_markup=bool(include_markup),
            operator_view=operator_viewer(request),
        )
    except LookupError:
        raise not_found("chat", agent_id) from None
    except CM.ChatMemoryRefused as exc:
        raise _refused(exc) from None


def _hook_projects_of(request: Request, store: ViewStore, agent_id: str) -> tuple[str, ...]:
    from ..server import mcp_marked

    if mcp_marked(request.headers.raw):
        return ()
    cached = getattr(request.state, "sp_hook_memory_projects", None)
    if isinstance(cached, tuple) and cached:
        return cached
    proof = request.headers.get(msgledger.STOP_PROOF_HEADER, "").strip()
    if not proof:
        return ()
    return msgledger.stop_proof_projects(store.data_root, agent_id, proof)


@router.post(f"{chatstore.CHATS_API}/{{agent_id}}/memory/context")
def chat_memory_context(
    agent_id: str,
    request: Request,
    body: Any = Body(...),
    store: ViewStore = Depends(get_store),
) -> dict[str, Any]:
    hook_projs = _hook_projects_of(request, store, agent_id)
    try:
        from .. import memory_delivery
        from ..server import mcp_marked

        if isinstance(body, dict):
            if "read_id" in body:
                if not mcp_marked(request.headers.raw):
                    raise HTTPException(status_code=403, detail="restore packets require MCP chat_memory")
                return memory_delivery.fetch(store, agent_id, body)
            if hook_projs:
                return memory_delivery.offer(store, agent_id, body, hook_projs)
        return CM.assemble_memory_context(store, agent_id, body, hook_projects=hook_projs)
    except LookupError as exc:
        what, _, target = str(exc).partition(":")
        if what in ("chat", "task", "core", "project") and target.strip():
            raise not_found(what, target.strip()) from None
        raise not_found("chat", agent_id) from None
    except CM.ChatMemoryRefused as exc:
        raise _refused(exc) from None


@router.post(f"{chatstore.CHATS_API}/{{agent_id}}/memory/ack")
def chat_memory_ack(
    agent_id: str,
    request: Request,
    body: Any = Body(...),
    store: ViewStore = Depends(get_store),
) -> dict[str, Any]:
    hook_projs = _hook_projects_of(request, store, agent_id)
    if not hook_projs:
        raise HTTPException(status_code=403, detail="a chat memory hook call is for its own capture hook")
    try:
        return CM.ack_chat_memory_hook(store, agent_id, body, hook_projects=hook_projs)
    except CM.chatmarkup_core.MemoryStorageError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except LookupError:
        raise not_found("chat", agent_id) from None
    except CM.ChatMemoryRefused as exc:
        raise _refused(exc) from None


@router.post(f"{chatstore.CHATS_API}/{{agent_id}}/memory/observe")
def chat_memory_observe(
    agent_id: str,
    body: Any = Body(...),
    store: ViewStore = Depends(get_store),
) -> dict[str, Any]:
    try:
        return CM.observe_chat_memory_mcp(store, agent_id, body)
    except CM.chatmarkup_core.MemoryStorageError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except LookupError:
        raise not_found("chat", agent_id) from None
    except CM.ChatMemoryRefused as exc:
        raise _refused(exc) from None


@router.post(f"{chatstore.CHATS_API}/{{agent_id}}/memory/mark")
def chat_memory_mark(
    agent_id: str,
    body: Any = Body(...),
    store: ViewStore = Depends(get_store),
) -> dict[str, Any]:
    try:
        return CM.mark_chat_memory(store, agent_id, body)
    except LookupError:
        raise not_found("chat", agent_id) from None
    except CM.ChatMemoryRefused as exc:
        raise _refused(exc) from None


@router.post(f"{chatstore.CHATS_API}/{{agent_id}}/memory/mode")
def chat_memory_mode(
    agent_id: str,
    body: Any = Body(...),
    store: ViewStore = Depends(get_store),
) -> dict[str, Any]:
    operator_only(body, "changing a chat's memory switch")
    try:
        return CM.set_chat_memory_mode_operator(store, agent_id, body)
    except LookupError:
        raise not_found("chat", agent_id) from None
    except CM.ChatMemoryRefused as exc:
        raise _refused(exc) from None


@router.patch(f"{chatstore.CHATS_API}/{{agent_id}}/memory/fragments/{{fragment_id}}")
def chat_memory_patch_fragment(
    agent_id: str,
    fragment_id: str,
    project: str = Query(""),
    body: Any = Body(...),
    store: ViewStore = Depends(get_store),
) -> dict[str, Any]:
    operator_only(
        body,
        "editing an existing chat fragment",
        "add tasks or cores retrospectively with chat_mark {link_fragments: [...]}",
    )
    try:
        return CM.patch_fragment_operator(store, agent_id, fragment_id, project, body)
    except LookupError as exc:
        what = "fragment" if "fragment" in str(exc) else "chat"
        target = fragment_id if what == "fragment" else agent_id
        raise not_found(what, target) from None
    except CM.ChatMemoryRefused as exc:
        raise _refused(exc) from None


@router.get(f"{chatstore.CHATS_API}/{{agent_id}}/memory/lineage")
def chat_memory_lineage_read(
    request: Request,
    agent_id: str,
    project: str = Query(""),
    store: ViewStore = Depends(get_store),
) -> dict[str, Any]:
    try:
        return CM.get_chat_lineage(store, agent_id, project=project, operator_view=operator_viewer(request))
    except LookupError:
        raise not_found("chat", agent_id) from None
    except CM.ChatMemoryRefused as exc:
        raise _refused(exc) from None


@router.patch(f"{chatstore.CHATS_API}/{{agent_id}}/memory/lineage")
def chat_memory_lineage_patch(
    agent_id: str,
    project: str = Query(""),
    body: Any = Body(...),
    store: ViewStore = Depends(get_store),
) -> dict[str, Any]:
    operator_only(body, "editing a chat's inherited memory lineage")
    try:
        return CM.patch_chat_lineage_operator(store, agent_id, project, body)
    except LookupError:
        raise not_found("chat", agent_id) from None
    except CM.ChatMemoryRefused as exc:
        raise _refused(exc) from None


@router.get("/api/projects/memory")
def projects_memory_list(store: ViewStore = Depends(get_store)) -> dict[str, Any]:
    return CM.project_memory_overview(store)


@router.get("/api/projects/{project}/memory")
def project_memory_get(project: str, store: ViewStore = Depends(get_store)) -> dict[str, Any]:
    try:
        return CM.project_memory_state(store, project)
    except LookupError:
        raise not_found("project", project) from None
    except CM.ChatMemoryRefused as exc:
        raise _refused(exc) from None


@router.post("/api/projects/{project}/memory")
def project_memory_set(
    project: str,
    body: Any = Body(...),
    store: ViewStore = Depends(get_store),
) -> dict[str, Any]:
    operator_only(body, "changing a project's chat memory switch")
    try:
        return CM.set_project_memory_mode_operator(store, project, body)
    except LookupError:
        raise not_found("project", project) from None
    except CM.ChatMemoryRefused as exc:
        raise _refused(exc) from None
