"""Git backup: where each repository's mirror is, how far behind it is, what it keeps; each project's switch.

The engine is ``backend.gitmirror``; the server's loop turns it. Nothing
here touches a repository: a kept version comes back by the ``restore``
command each row carries, run by the operator in a shell; the one write is
a project's own switch. Not cached — the mirror is outside the data root
and the store's clock says nothing about it.
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException

from .. import app_settings, gitmirror
from ..checkup import _folders
from ..db import ViewStore
from .deps import get_read_store, get_store, operator_only

router = APIRouter()


@router.get("/api/mirror")
async def mirror_state(store: ViewStore = Depends(get_read_store)) -> dict[str, Any]:
    """``enabled`` (the setting: on or off for every project), ``every_minutes``, the mirror folder, a row for each repository."""
    values = app_settings.load(store.data_root)
    general = bool(values.get("mirror.enabled", False))
    state = await asyncio.to_thread(gitmirror.overview, store.data_root, _folders(store), general=general,
                                    chosen=str(values.get("mirror.folder") or ""))
    return {"enabled": general, "every_minutes": int(values.get("mirror.every_minutes", 15)), **state}


@router.post("/api/mirror/projects/{project}")
async def set_project(project: str, body: dict = Body(...), store: ViewStore = Depends(get_store)) -> dict[str, Any]:
    """A project's own answer: body ``enabled`` — true, false, or null to follow the general setting again.

    The operator's to set. Answers the state as ``GET /api/mirror`` does.
    Turning a project off stops its copies; the mirror already made stays.
    """
    operator_only(body, "Changing a project's git backup")
    if "enabled" not in body or not (body["enabled"] is None or isinstance(body["enabled"], bool)):
        raise HTTPException(status_code=422, detail="enabled must be true, false or null")
    known = {code for code, _ in _folders(store)}
    if project not in known:
        raise HTTPException(status_code=404, detail=f"no connected project {project}")
    await asyncio.to_thread(gitmirror.set_project, store.data_root, project, body["enabled"])
    return await mirror_state(store)
