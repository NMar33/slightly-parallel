"""Chat memory routes — read depths, batch fragment session writes, and operator fragment edits.

Routes:
  GET    /api/chats/{agent_id}/memory                      read topics, fragments, depths, and expanded items (P10-pure)
  POST   /api/chats/{agent_id}/memory/mark                 batch fragment & topic session write (MCP chat_mark)
  PATCH  /api/chats/{agent_id}/memory/fragments/{frag_id}  operator-only edit of turns, importance, tasks, cores
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query

from .. import chatmemory as CM, chatstore
from ..db import ViewStore
from .deps import get_store, not_found, operator_only

router = APIRouter(prefix=chatstore.CHATS_API)


def _refused(exc: CM.ChatMemoryRefused) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=str(exc))


@router.get("/{agent_id}/memory")
def chat_memory_read(
    agent_id: str,
    project: str = Query(""),
    depth: str = Query(""),
    topic: str = Query(""),
    fragment: str = Query(""),
    expand: str = Query(""),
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
            include_markup=bool(include_markup),
        )
    except LookupError:
        raise not_found("chat", agent_id) from None
    except CM.ChatMemoryRefused as exc:
        raise _refused(exc) from None


@router.post("/{agent_id}/memory/mark")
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


@router.patch("/{agent_id}/memory/fragments/{fragment_id}")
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
