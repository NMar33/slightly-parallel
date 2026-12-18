"""The health page's data: the server's log, summed up and as a tail.

``GET /api/logs`` answers with the summary (uptime, data, rebuilds, requests
by path, errors) and the last lines; ``GET /api/logs/text`` is the same as
plain text, which is what the page's copy button hands to the clipboard and
what ``curl`` gives a person at a terminal.
"""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse

from .. import app_settings, chatstore, logbook, ultralog
from ..db import ViewStore
from .deps import get_store
from .terminal import enabled as terminal_on

router = APIRouter()

LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")


def summary(store: ViewStore, request: Request) -> dict[str, Any]:
    s = logbook.stats()
    log_file = logbook.active_log_file()
    log_root, log_root_source = logbook.active_log_place()
    try:
        size = log_file.stat().st_size if log_file else 0
    except OSError:
        size = 0
    # The archives beside it, by the list every reader of the log uses.
    kept = [path for path in logbook.log_files(log_file) if path != log_file] if log_file else []
    kept_bytes = 0
    for path in kept:
        try:
            kept_bytes += path.stat().st_size
        except OSError:
            continue
    limit_state = app_settings.server_log_limit_state(store.data_root)
    handler_state = logbook.retention_state()
    if handler_state is not None and handler_state.source == "uninitialized":
        limit_state = handler_state
    fs = store.view_mtime
    return {
        **s,
        "started_at": logbook.STARTED_AT,
        "uptime_s": int(time.time() - logbook.STARTED_AT),
        "data_root": str(store.data_root),
        "log_file": str(log_file) if log_file else "",
        "log_root": str(log_root) if log_root else "",
        "log_root_source": log_root_source,
        "log_file_bytes": size,
        "log_archives": len(kept),
        "log_archive_bytes": kept_bytes,
        # What the size limit counts is less than what is kept: only the compressed archives.
        "log_archive_counted_bytes": logbook.archives_counted(log_file)[1] if log_file else 0,
        # Not known (the settings could not be read): no archive is removed, and the page says so with the reason.
        "log_archive_limit_known": limit_state.known,
        "log_archive_limit_mb": limit_state.max_mb,
        "log_archive_limit_is_default": limit_state.known and limit_state.max_mb == logbook.DEFAULT_ARCHIVE_MAX_MB,
        "log_archive_limit_reason": limit_state.reason,
        "log_lines_dropped": logbook.lines_dropped(),
        "log_cut_failures": logbook.cut_failures(),
        "ultra_log": ultralog.status(),
        "view_age_ms": max(0, int((time.time() - fs) * 1000)) if fs else 0,
        "load_errors": list(getattr(store, "load_errors", [])),
        "stamps": store.stamps,
        **logbook.process_memory(),
        "slow_request_ms": logbook.SLOW_REQUEST_MS,
        # The answer /api/terminal/state gives: the variable or the switch.
        "terminal_enabled": terminal_on(request.app),
    }


@router.get("/api/logs")
def logs(
    request: Request,
    level: str = Query("INFO"),
    limit: int = Query(300, ge=1, le=logbook.RING_SIZE),
    store: ViewStore = Depends(get_store),
) -> dict[str, Any]:
    lvl = level.upper() if level.upper() in LEVELS else "INFO"
    return {"summary": summary(store, request), "records": logbook.RING.tail(limit, lvl)}


@router.get("/api/logs/text", response_class=PlainTextResponse)
def logs_text(
    request: Request,
    level: str = Query("INFO"),
    limit: int = Query(300, ge=1, le=logbook.RING_SIZE),
    store: ViewStore = Depends(get_store),
) -> str:
    lvl = level.upper() if level.upper() in LEVELS else "INFO"
    return logbook.text(summary(store, request), logbook.RING.tail(limit, lvl))


@router.get("/api/logs/ultra")
def ultra_log(
    start: float | None = Query(None, ge=0, le=253402300799),
    end: float | None = Query(None, ge=0, le=253402300799),
    slow_limit: int = Query(ultralog.DEFAULT_SLOW_REQUEST_LIMIT, ge=1, le=200),
) -> dict[str, Any]:
    """Retained request timings and the slowest requests in the given Unix time range."""
    through = time.time() if end is None else end
    since = max(0, through - 86400) if start is None else start
    if since >= through:
        raise HTTPException(status_code=422, detail="start must precede end")
    try:
        report = ultralog.request_stats(ultralog.directory(), since, through, slow_limit=slow_limit)
    except (OSError, ValueError, EOFError):
        raise HTTPException(status_code=503, detail="ultra-log history could not be read") from None
    return {"start": since, "end": through, "archive": ultralog.status(), **report}


@router.get("/api/checkup")
def checkup(
    request: Request,
    cwd: str = Query("", description="the folder the agent or the command runs in"),
    agent_id: str = Query("", description="the chat asking, when an agent asks"),
    identity: str = Query("", description="how agent_id was found: process (its tool), shared-parent or folder (guesses); empty: named by the caller"),
    store: ViewStore = Depends(get_store),
) -> dict[str, Any]:
    """#sp: is Slightly Parallel working for this chat and folder (checkup.py).
    Each finding: ok, note, concern or unknown, its evidence and the next
    step. Through the MCP tool the call itself proves MCP from that chat."""
    from .. import checkup as lib
    via_mcp = request.headers.get("x-sp-via", "").lower() == "mcp"
    # Through MCP the chat was looked up, so its source must come with it: an
    # MCP server from before the source was sent is a guess, not a name.
    identity = identity or ("unsaid" if via_mcp else "given")
    return lib.run(store, cwd=cwd, agent_id=agent_id, identity=identity, via_mcp=via_mcp)


@router.get("/api/checkup/fix/{reason}")
def checkup_fix(reason: str) -> dict[str, Any]:
    """The recipe for one reason a #sp check gives (checkup_fixes.md): how to
    confirm, who acts, the steps, how to verify — with the rules every
    recipe carries."""
    from .. import checkup as lib
    book = lib.recipes()
    if reason not in book or reason.startswith("_"):
        raise HTTPException(status_code=404, detail=f"no recipe for {reason!r}; reasons: {', '.join(k for k in book if not k.startswith('_'))}")
    return {"reason": reason, "recipe": book[reason], "rules": book["_rules"]}


@router.get("/api/diagnostics/report", response_class=PlainTextResponse)
def diagnostics_report(request: Request, store: ViewStore = Depends(get_store)) -> PlainTextResponse:
    """One file to send when something is wrong (backend/diagnostics.py):
    the machine, memory over a day, the log's warnings, the monitor's
    events, the hook's errors, the data's size. No chat text, no .env."""
    from pathlib import Path

    from .. import diagnostics
    text = diagnostics.report(
        app_root=Path(__file__).resolve().parents[3],
        data_root=store.data_root,
        log_file=logbook.LOG_FILE or logbook.log_dir() / "sp.log",
        supervisor_file=logbook.log_dir() / "server.log",
        live=logbook.text(summary(store, request), logbook.RING.tail(200, "WARNING")),
        server=logbook.process_memory(),
    )
    name = time.strftime("slightly-parallel-report-%y%m%d-%H%M%S.md")
    return PlainTextResponse(text, media_type="text/markdown; charset=utf-8",
                             headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.post("/api/capture/ignore")
def capture_ignore(body: dict = Body(...), store: ViewStore = Depends(get_store)) -> dict[str, Any]:
    """The operator says a tool needs no recording in a project (``ignored``
    true), or takes that back: its lost sessions and its Connect line stop
    asking for attention."""
    from .. import capturewatch
    project, tool = str(body.get("project") or "").strip(), str(body.get("tool") or "").strip()
    if not chatstore.is_code(project) or tool not in ("claude", "codex", "opencode", "cursor"):
        raise HTTPException(status_code=422, detail="project (one project code), and tool one of claude, codex, opencode, cursor")
    pairs = capturewatch.set_ignored(store.data_root, project, tool, bool(body.get("ignored", True)))
    return {"ignored": sorted(pairs)}


@router.get("/api/capture/import")
def capture_import_preview(project: str = Query(...), tool: str = Query(...),
                           store: ViewStore = Depends(get_store)) -> dict[str, Any]:
    """The sessions of a project and tool that nothing recorded and that can
    be read from the tool's own log (sessionimport.py): what an import would
    write. Nothing is written."""
    from .. import sessionimport
    if not chatstore.is_code(project):
        raise HTTPException(status_code=422, detail="project is one project code")
    if tool not in ("claude", "codex"):
        raise HTTPException(status_code=422, detail="tool must be claude or codex")
    return {"project": project, "tool": tool, "sessions": sessionimport.preview(store, project, tool)}


@router.post("/api/capture/import")
def capture_import(body: dict = Body(...), store: ViewStore = Depends(get_store)) -> dict[str, Any]:
    """Import them as chats: the operator's click. Only the chat is written —
    no command in an old message is carried out. ``sessions`` narrows it to
    the ids given; a session recorded meanwhile is skipped."""
    from .. import sessionimport
    project, tool = str(body.get("project") or "").strip(), str(body.get("tool") or "").strip()
    if not chatstore.is_code(project) or tool not in ("claude", "codex"):
        raise HTTPException(status_code=422, detail="project (one project code), and tool one of claude, codex")
    ids = body.get("sessions")
    return sessionimport.run(store, project, tool, [str(x) for x in ids] if isinstance(ids, list) else None)


@router.get("/api/capture/health")
def capture_health(store: ViewStore = Depends(get_store)) -> dict[str, Any]:
    """Is capture working: turns of active Claude Code sessions in registered
    folders that were not recorded, and hook failures of the last day
    (capturewatch.py). ``ok`` false is what the top bar warns about."""
    from .. import capturewatch
    return capturewatch.check(store)
