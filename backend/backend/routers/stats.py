"""Task statistics (statslib.py).

``GET /api/stats/tasks?project=`` — one row per task worked in a chat or
finished: messages, chats, active minutes, agents, commits, files, lines,
created → first message → done, how it was closed (#done · board), whether
its stretch of the chat is exact (#done) or estimated, reopened, reports.
The pages aggregate in the browser; the rows are few.
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, Query

from .. import statslib
from ..db import ViewStore
from .deps import get_store

router = APIRouter()
_pending: dict[tuple, asyncio.Task] = {}


async def _rows(store: ViewStore):
    # The worker scope owns a reference to the request's exact publication.
    with store.read_request(share_snapshot=True):
        key = (asyncio.get_running_loop(), store, store.view_mtime)
        pending = _pending.get(key)
        if pending is not None:
            return await asyncio.shield(pending)
        pending = asyncio.current_task()
        assert pending is not None
        _pending[key] = pending
        try:
            return await asyncio.to_thread(statslib.task_rows, store)
        finally:
            _pending.pop(key, None)


@router.get("/api/stats/tasks")
async def stats_tasks(project: str = Query(""), store: ViewStore = Depends(get_store)) -> dict[str, Any]:
    worker = asyncio.create_task(_rows(store))
    worker.add_done_callback(lambda task: None if task.cancelled() else task.exception())
    rows = await asyncio.shield(worker)
    if project:
        rows = [r for r in rows if r["project"] == project]
    return {"total": len(rows), "tasks": rows}
