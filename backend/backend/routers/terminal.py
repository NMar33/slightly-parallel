"""Terminals — a real shell in Slightly Parallel's pages (termlib.py holds the model).

Security model: a terminal runs a shell on this computer, so

- it is **off** until the operator switches it on (setting
  ``terminal.enabled``, one click in the drawer; ``SP_ENABLE_TERMINAL``
  still forces it on);
- every socket must carry the token, and the token is handed out only to
  Slightly Parallel's own pages: ``GET /api/terminal/state`` refuses a request whose
  ``Origin`` is not one of Slightly Parallel's, or that a browser marks cross-site.
  The server makes the token at every start; nobody
  types it;
- a WebSocket carries no CORS, so the socket checks the Origin itself — any
  other page the operator visits cannot open one.

Routes:

- ``GET  /api/terminal/state`` — on or off, the token, tmux, the settings.
- ``GET  /api/terminal/sessions?project=`` — every terminal with its state
  (shell · working · waiting · ended), program and agent.
- ``POST /api/terminal/sessions`` — open one: ``{kind: shell|resume|start,
  project, cwd?, agent?, task_id?, label?, command?}``. Resume and start
  build their command here, from the agent's chat and the task.
- ``POST /api/terminal/sessions/{id}/type`` ``{text, enter}`` · ``/rename``
  ``{label}`` · ``/close``.
- ``WS   /ws/terminal/{id}?token=&project=&cols=&rows=`` — the screen.

The pty: a Unix pty (``PtySession``) on macOS and Linux; on Windows a ConPTY
through pywinpty (``WinPtySession``, conpty.py), plain terminals only.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
from contextlib import suppress
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any

from anyio import CapacityLimiter, to_thread
from fastapi import APIRouter, Body, Depends, FastAPI, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from .. import request_profile
from .. import (
    app_settings, codexdelivery, conpty, draftdelivery, msgdeliver, notelib,
    terminal_diagnostics, terminal_limit, termlib, termlog, timeauto,
)
from ..config import Settings
from ..db import ViewStore
from ..file_safety import FileSafetyError
from ..agentops.freeze import replacing
from ..agentops import mode as agentops_mode, restore_active
from ..agentops.wake_warning import warn_transfers
from ..terminal_hub import (
    MAX_TERMINAL_VIEWS, PLAIN_POLL_CACHE_S, TerminalHub, _NoScreen, _TooMany, _cfg, _confirm_folder, _group_or_422,
    _pending as _pending, _resume_agent, _resume_of, _resume_revision,
)
from ..terminal_pty import PtySession, WinPtySession, _size
from .deps import foreign_origin, get_read_store, get_store, not_found, operator_only, to_int

log = logging.getLogger("sp.terminal")

PLAIN_SHELL_COMMAND_DELAY_S = 0.4
TMUX_INPUT_READY_TIMEOUT_S = 10
TMUX_INPUT_MODE_POLL_S = 0.01
# Tmux 3.8 can defer applying a successive resize to the pane's tty by 250 ms.
TMUX_PANE_RESIZE_TIMEOUT_S = 0.4
TMUX_PANE_RESIZE_POLL_S = 0.015
_DisplayGen = tuple[Path, tuple[int, int, int] | None, int, int, str, float, bool]

# The folder rule moved to termlib; the old name stays for its callers.
resolve_terminal_cwd = termlib.resolve_cwd

# What a terminal asks the screen (who are you, where is the cursor): kept
# out of a replay, or the new screen answers into the shell as if typed.
_QUERIES = re.compile(rb"\x1b\[[>=?]?[0-9;]*c|\x1b\[[56]n")
# A left button press or release in xterm's SGR protocol, possibly with modifiers.
_LEFT_MOUSE = re.compile(rb"\x1b\[<(?:0|4|8|12|16|20|24|28);\d+;\d+[Mm]")
_REPLAY_BYTES = 65_536
_BUFFER_BYTES = 131_072


# A terminal is a Unix pty on macOS and Linux, a ConPTY on Windows (pywinpty,
# installed there by requirements.txt). Without it the server still starts
# (every other page works), and the terminal says what to install.
if os.name == "nt":  # pragma: no cover — Windows
    SUPPORTED = conpty.available()
    UNSUPPORTED = conpty.MISSING
else:
    import termios
    SUPPORTED = True
    UNSUPPORTED = ""
#: The socket's close reason when there is no terminal here (4403).
UNSUPPORTED_WS = "the terminal needs pywinpty"

def _wait_for_tmux_pane_size(root: Path, sid: str, size: tuple[int, int], deadline: float) -> None:
    """The client and tmux grid can resize before the tty that signals the shell."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return
    result = termlib.tmux_read(root, "display-message", "-p", "-t", termlib.PREFIX + sid,
                              "#{pane_tty}", timeout=remaining)
    tty = result.stdout.strip()
    if result.returncode or not tty.startswith("/dev/"):
        return
    try:
        fd = os.open(tty, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
    except OSError:
        return
    try:
        cols, rows = size
        while termios.tcgetwinsize(fd) != (rows, cols):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(remaining, TMUX_PANE_RESIZE_POLL_S))
    except (OSError, termios.error):
        pass  # A gone or inaccessible pane must not consume the operator's input.
    finally:
        os.close(fd)




def open_pty(session_id: str, argv: list[str], cwd: str, cols: int, rows: int, env: dict[str, str], *,
             strict_cwd: bool = False) -> PtySession:
    """A pty of this system's kind running `argv`."""
    if os.name == "nt":
        return WinPtySession(session_id, argv, cwd, cols, rows, env)
    return PtySession(session_id, argv, cwd, cols, rows, env, strict_cwd=strict_cwd)


def enabled(request_app: Any) -> bool:
    boot: Settings = request_app.state.settings
    return bool(boot.terminal_enabled) or bool(_cfg(boot.data_root).get("terminal.enabled"))


_token_lock = threading.Lock()


def token_of(app: Any) -> str:
    """This server's token, new at each start (create_app makes it before the
    first request; the lock keeps two first asks from making two)."""
    tok = getattr(app.state, "terminal_token", "")
    if not tok:
        with _token_lock:
            tok = getattr(app.state, "terminal_token", "") or secrets.token_urlsafe(24)
            app.state.terminal_token = tok
    return tok


def token_matches(app: Any, given: str) -> bool:
    """Compared as bytes: compare_digest refuses a str with non-ASCII in it,
    and a typed or mangled token must be a refusal, not an error."""
    if not given or len(given) > 256:
        return False
    return hmac.compare_digest(given.encode("utf-8"), token_of(app).encode("utf-8"))


def _trusted(headers: Any, settings: Settings) -> bool:
    """Only Slightly Parallel's own pages: no foreign Origin, not marked cross-site.
    The same rule the whole API keeps for writes (server.OwnPagesOnly); the
    terminal keeps it for reads too, because its state carries the token."""
    return not foreign_origin(headers, settings)


def _guard(request: Request) -> None:
    if not _trusted(request.headers, request.app.state.settings):
        raise HTTPException(status_code=403, detail="only Slightly Parallel's own pages can use the terminal")


def _operator_page(headers: Any, app: Any) -> bool:
    """The request carries the operator's cookie: the pages have it, a
    program on this computer that only knows the port does not."""
    from ..server import has_operator_cookie
    return has_operator_cookie(dict(headers.raw), app)


def _private_read(request: Request, response: Response, what: str) -> None:
    _guard(request)
    if not _operator_page(request.headers, request.app):
        raise HTTPException(status_code=403, detail=f"only the operator's pages read {what}")
    response.headers["Cache-Control"] = "no-store"


def _need_on(request: Request) -> None:
    _guard(request)
    if not SUPPORTED:
        raise HTTPException(status_code=501, detail=UNSUPPORTED or "The terminal is not available on this system.")
    if not enabled(request.app):
        raise HTTPException(status_code=409, detail="the terminal is off: turn it on in the terminal drawer or in Settings › Terminal")


def _tmux_503(exc: "termlib.TmuxError", what: str) -> HTTPException:
    """A write tmux did not answer: the operator sees what did not happen."""
    return HTTPException(status_code=503, detail=f"{exc}: {what} Try again in a moment.")


def _run_plain(session: PtySession, pending: str, *, enter: bool) -> None:
    """On the event loop: read the shell and type its claimed command once."""
    if session.closed:
        return
    if session.pump_task is None or session.pump_task.done():
        session.pump_task = asyncio.create_task(_pump(session))
    if not pending or session.type_task is not None:
        return

    async def type_later() -> None:
        await asyncio.sleep(PLAIN_SHELL_COMMAND_DELAY_S)
        typed = termlib.session_command(pending, termlib.plain_shell()[0], session.confirmed_folder)
        await run_in_threadpool(session.write, (typed + ("\r" if enter else "")).encode())
    # Held on the session: a task nothing references can be collected before it runs.
    session.type_task = asyncio.create_task(type_later())


def build_router(app: FastAPI) -> APIRouter:
    router = APIRouter()
    hub = TerminalHub(lambda *args, **kwargs: open_pty(*args, **kwargs), _run_plain)
    app.state.terminal_hub = hub
    app.state.close_terminals = hub.close_all
    _register_terminal_state(router, hub)
    _register_terminal_sessions(router, hub)
    _register_terminal_restore(router, hub)
    _register_terminal_groups(router, hub)
    _register_terminal_typing(router)
    _register_terminal_socket(router, hub)
    return router


def _register_terminal_state(router: APIRouter, hub: TerminalHub) -> None:
    @router.get("/api/terminal/state")
    def terminal_state(request: Request, response: Response) -> dict[str, Any]:
        # The state carries a socket token that changes when the server restarts.
        _private_read(request, response, "the terminal's state")
        boot: Settings = request.app.state.settings
        cfg = _cfg(boot.data_root)
        on = enabled(request.app)
        return {
            "enabled": on,
            # False only on Windows without pywinpty (the page says what to install).
            "supported": SUPPORTED,
            # Windows: plain terminals only — none survives a server restart.
            "windows": termlib.WINDOWS,
            "forced": bool(boot.terminal_enabled),
            "token": token_of(request.app) if on else "",
            "tmux": termlib.tmux_path() is not None,
            "tmux_version": termlib.tmux_version(),
            "open_shell": True,
            "max_sessions": cfg[app_settings.TERMINAL_SESSION_LIMIT],
            "keep": cfg.get("terminal.keep", "tmux"),
            "launch": cfg.get("terminal.launch", "run"),
            "agent": cfg.get("terminal.agent", "claude"),
            "font_size": cfg.get("terminal.font_size", app_settings.DEFAULT_TERMINAL_FONT_SIZE_PX),
            "scrollback": termlib.scrollback_of(cfg),
            # Pixel scrolling of the history (Settings › Smooth scrolling).
            "smooth_scroll": bool(cfg.get("terminal.smooth_scroll", True)),
            # The editor a printed path opens in ("" = links off or none installed).
            "editor": termlib.editor_of(cfg),
            "projects": {k: str(v) for k, v in termlib.registered_project_dirs(boot.data_root).items()},
        }

    # (generation, when sampled, body, rows, the number of the read that made it)
    display_cache: tuple[_DisplayGen, float, bytes, int, int] | None = None
    display_reads = 0   # reads begun; their order is this count, never the clock (Windows' ticks are ~16 ms apart)

    def registry_signature(root: Path) -> tuple[int, int, int] | None:
        try:
            stamp = termlib.registry_path(root).stat()
        except OSError:
            return None
        return stamp.st_mtime_ns, stamp.st_size, stamp.st_ino

    def display_generation(root: Path, store: ViewStore, private: bool) -> _DisplayGen:
        return (
            root,
            registry_signature(root),
            termlib.registry_generation(),
            hub.display_revision,
            notelib.feed_stamp(store),
            float(getattr(store, "view_mtime", 0.0) or 0.0),
            private,
        )

    def read_sessions(root: Path, project: str, store: ViewStore, notes: str | None = None, *,
                      fresh: bool = False, private: bool = False) -> tuple[Response, int, bool]:
        display = None if fresh else terminal_limit.DisplayProcesses()
        items = hub.listing(root, polling=not fresh, fresh_links=fresh, display=display)
        if project:
            # The project's terminals and its member chats' (memberships.Listing).
            from .. import memberships
            listed = memberships.listing(store, project)
            items = [x for x in items if listed.has(x.get("project"), x.get("agent_id"))]
        if private:
            items = [dict(row) for row in items]
            restore_active.annotate(store, items, project=project)
        counts = {state: sum(1 for row in items if row["state"] == state)
                  for state in ("shell", "working", "waiting", "running", "ended", "asleep")}
        starting = any(row.get("starting") for row in items)
        # The server's own network check (netcheck.py): one band for every tab, not a word on each.
        from .. import netcheck
        down = netcheck.down_since()
        network = {"down_since": datetime.fromtimestamp(down).isoformat(timespec="seconds") if down else None}
        return JSONResponse({"sessions": items, "counts": counts, "network": network,
                             "notes_revision": notelib.feed_stamp(store) if notes is None else notes},
                            headers={"Cache-Control": "no-store"} if fresh or starting or private else None), len(items), starting

    async def refresh_display(
        root: Path, store: ViewStore, gen: _DisplayGen,
    ) -> tuple[bytes, dict[str, str], int]:
        nonlocal display_cache, display_reads
        display_reads += 1
        number = display_reads   # taken before the read begins: a read begun later has a larger one
        notes = gen[4]
        response, count, starting = await request_profile.timed_worker(read_sessions, root, "", store, notes, private=gen[-1])
        body = bytes(response.body)
        headers = {"Cache-Control": response.headers["Cache-Control"]} if "Cache-Control" in response.headers else {}
        # A starting label requires current liveness and has a deadline.
        # Of two reads of one generation the one begun later keeps the cache, whichever ends last.
        older = display_cache is not None and display_cache[0] == gen and display_cache[4] < number
        if not starting and display_generation(root, store, gen[-1]) == gen:
            if display_cache is None or display_cache[0] != gen or older:
                display_cache = (gen, time.monotonic(), body, count, number)
        elif starting and older:
            display_cache = None
        return body, headers, count

    @router.get("/api/terminal/sessions", response_model=dict[str, Any])
    async def terminal_sessions(request: Request, project: str = Query(""), fresh: bool = Query(False)) -> Response:
        _guard(request)
        root = request.app.state.settings.data_root
        store = request.app.state.store
        profile = request_profile.counts.get()
        if profile is not None and not fresh:
            profile.observe_terminal_display()
        private = _operator_page(request.headers, request.app) and agentops_mode.team_enabled(root)
        if fresh or project or PLAIN_POLL_CACHE_S <= 0:
            response, count, _ = await request_profile.timed_worker(
                read_sessions, root, project, store, fresh=fresh, private=private)
            if profile is not None:
                profile.response_rows = count
            return response
        gen = display_generation(root, store, private)
        now = time.monotonic()
        if display_cache is not None:
            cached_gen, sampled, body, count, _ = display_cache
            if cached_gen == gen and now - sampled < PLAIN_POLL_CACHE_S:
                if profile is not None:
                    profile.response_rows = count
                headers = {"Cache-Control": "no-store"} if private else None
                return Response(body, media_type="application/json", headers=headers)
        # Every poll past the cache reads for itself: a read that began before
        # an agent took a tab never answers a poll that began after it.
        body, headers, count = await refresh_display(root, store, gen)
        if profile is not None:
            profile.response_rows = count
        return Response(body, media_type="application/json", headers=headers or None)

    @router.get("/api/terminal/limit")
    def terminal_limit_status(request: Request, response: Response,
                              store: ViewStore = Depends(get_read_store)) -> dict[str, Any]:
        _private_read(request, response, "terminal recovery details")
        root = request.app.state.settings.data_root
        # One process-table snapshot for the idle shells and the memory sample alike.
        parents = terminal_limit._process_parents()
        live = hub.live_sessions(root, parents)
        memory, usage = terminal_limit.terminal_memory(root, live, hub.plain_pids(), parents)
        now = time.time()
        recent = terminal_limit.recent_turns(store, {row["agent_id"] for row in live if row.get("agent_id")}, now)
        items = hub.close_candidates(root, live)
        reports = terminal_limit.reported_inputs(root, set(usage))
        for item in items:
            turns, recorded = recent.get(item["agent_id"], (0, 0.0))
            typed = max(recorded, item["last_input"] or 0, reports.get(item["id"], 0))
            item["last_activity"] = max(item["last_activity"] or 0, typed) or None
            item["activity"] = turns + (max(0, 1 - (now - typed) / terminal_limit.WEEK_SECONDS) if typed else 0)
            item["memory_bytes"] = usage[item["id"]]
        return {"count": len(live), "limit": _cfg(root)[app_settings.TERMINAL_SESSION_LIMIT],
                "maximum": app_settings.MAX_TERMINAL_SESSIONS, "memory": memory, "sessions": items}

    @router.get("/api/terminal/usage")
    def terminal_usage(request: Request, response: Response) -> dict[str, Any]:
        """Memory and CPU per live terminal, heaviest first. Reads only: one
        process table and each tree's RSS now; CPU from the monitor's last
        scan, never read here."""
        _private_read(request, response, "terminal usage")
        root = request.app.state.settings.data_root
        parents = terminal_limit._process_parents()
        live = hub.live_sessions(root, parents)
        trees = terminal_limit.process_trees(terminal_limit.terminal_roots(root, live, hub.plain_pids()), parents)
        measured_at = time.time()
        memory = terminal_limit.tree_memory(trees)
        monitor = getattr(request.app.state, "monitor", None)
        scan = monitor.process_cpu() if monitor is not None else None
        cpu = terminal_limit.tree_cpu(trees, scan[0] if scan else None)
        items = [{
            "id": row["id"], "label": row.get("label") or row["id"], "project": row.get("project") or "",
            "agent_id": row.get("agent_id") or "", "role": row.get("role") or "", "state": row["state"],
            "memory_bytes": memory[row["id"]], "cpu_pct": cpu[row["id"]],
            # Processes in the table now; the root alone when the table could not be read.
            "procs_n": sum(pid in parents for pid in trees[row["id"]]) if parents else len(trees[row["id"]]),
        } for row in live]
        items.sort(key=lambda item: (item["memory_bytes"] is None, -(item["memory_bytes"] or 0), item["id"]))
        return {"sessions": items, "measured_at": measured_at, "cpu_measured_at": scan[1] if scan else None,
                "server": monitor.server_memory() if monitor is not None else None}

    @router.get("/api/terminal/sessions/{sid}/excerpts")
    def terminal_excerpts(sid: str, request: Request, response: Response,
                          store: ViewStore = Depends(get_read_store)) -> dict[str, Any]:
        _private_read(request, response, "terminal excerpts")
        root = request.app.state.settings.data_root
        row = termlib.get(root, sid)
        if row is None:
            raise not_found("terminal", sid)
        return terminal_limit.excerpts(root, store, row)

    @router.get("/api/terminal/sessions/{sid}/input-line")
    def terminal_input_line(sid: str, request: Request, response: Response) -> dict[str, Any]:
        """The cursor's line and column, and whether the shell runs nothing:
        «Close unneeded» calls a terminal empty only from these,
        read again right before each close. Reads only; the operator's pages only."""
        _private_read(request, response, "a terminal's input line")
        root = request.app.state.settings.data_root
        row = termlib.get(root, sid)
        if row is None:
            raise not_found("terminal", sid)
        if row.get("backend") != "tmux":
            return {"readable": False, "line": "", "x": 0, "idle_shell": False}
        try:
            return {"readable": True, **termlib.input_line(root, sid)}
        except termlib.TmuxError as exc:
            raise _tmux_503(exc, "the input line was not read.") from None


def _register_terminal_sessions(router: APIRouter, hub: TerminalHub) -> None:


    @router.get("/api/terminal/resume/{agent_id}")
    def terminal_resume_preview(agent_id: str, request: Request, store: ViewStore = Depends(get_store)) -> dict[str, str]:
        _need_on(request)
        root = request.app.state.settings.data_root
        agent, command = _resume_agent(store, agent_id)
        project, cwd = str(agent.get("project") or ""), str(agent.get("cwd") or "")
        resolved = str(termlib.resolve_cwd(root, project, cwd).resolve())
        confirmed = _confirm_folder(resolved)
        out = {"cwd": confirmed.path, "resume_revision": _resume_revision(agent_id, command, project, cwd)}
        if _operator_page(request.headers, request.app):
            # The command names the chat's session: the operator's pages only.
            out["command"] = command
        return out

    @router.post("/api/terminal/sessions", status_code=201, response_model=None)
    def terminal_open(request: Request, body: dict = Body(default={}),
                      store: ViewStore = Depends(get_store)) -> dict[str, Any] | Response:
        _need_on(request)
        # Whoever the body names, in either field: an agent named in
        # agent_id is an agent opening a terminal, as everywhere else.
        operator_only(body, "Opening a terminal")
        root = request.app.state.settings.data_root
        kind = str(body.get("kind") or "shell")
        # A body naming an agent in agent_id reads as written by that agent.
        agent_id = str(body.get("agent") or "")
        return hub.open(root, body, store, kind, agent_id)


    def _tmux_row(root: Path, sid: str) -> dict[str, Any]:
        row = termlib.get(root, sid)
        if row is None:
            raise not_found("terminal", sid)
        if row.get("backend") != "tmux":
            raise HTTPException(status_code=409, detail="A plain terminal keeps its history in the page, not on the server.")
        return row

    @router.get("/api/terminal/sessions/{sid}/pos")
    def terminal_pos(sid: str, request: Request) -> dict:
        """The pane's place in its history — the page anchors clicked rows with it."""
        _guard(request)
        root = request.app.state.settings.data_root
        _tmux_row(root, sid)
        return termlib.pane_pos(root, sid)

    @router.post("/api/terminal/sessions/{sid}/open")
    def terminal_open_path(sid: str, request: Request, body: dict = Body(...)) -> dict:
        """Open a path the terminal printed in the operator's editor, at its
        line. A relative path resolves where the shell stands now."""
        _guard(request)
        _need_on(request)
        root = request.app.state.settings.data_root
        row = termlib.get(root, sid)
        if row is None:
            raise not_found("terminal", sid)
        editor = termlib.editor_of(_cfg(root))
        if not editor:
            raise HTTPException(status_code=409, detail="no editor to open paths in: choose one in Settings › Terminal, or install VS Code, Cursor, Windsurf, Zed or Sublime")
        raw = str(body.get("path") or "")
        path = termlib.resolve_printed(root, row, raw)
        if path is None:
            raise not_found("file", raw[:200])
        line = _to_int(body.get("line"), 0)
        col = _to_int(body.get("col"), 0)
        try:
            termlib.open_in_editor(editor, path, line, col)
        except OSError as exc:
            raise HTTPException(status_code=503, detail=f"the editor did not start: {exc}") from None
        return {"path": str(path), "line": line, "editor": editor}

    @router.post("/api/terminal/sessions/{sid}/bottom")
    def terminal_bottom(sid: str, request: Request) -> dict:
        """Back to the newest line: the pane leaves its scrolled-up copy mode."""
        _guard(request)
        root = request.app.state.settings.data_root
        _tmux_row(root, sid)
        try:
            termlib.to_bottom(root, sid)
        except termlib.TmuxError as exc:
            raise _tmux_503(exc, "the view did not jump to the newest line.") from None
        return {"ok": True, **termlib.pane_pos(root, sid)}

    @router.get("/api/terminal/drafts")
    def terminal_drafts(request: Request, response: Response) -> dict:
        _private_read(request, response, "saved drafts")
        root = request.app.state.settings.data_root
        out: dict[str, Any] = {"drafts": draftdelivery.recoveries(root)}
        notice = draftdelivery.force_delivery_notice(root)
        if notice is not None:
            out["force_delivery_notice"] = notice
        return out

    @router.post("/api/terminal/drafts/force-notice/dismiss")
    def terminal_dismiss_force_notice(request: Request, response: Response, body: dict = Body(default={})) -> dict:
        _private_read(request, response, "saved drafts")
        operator_only(body, "Dismissing the force-delivery notice")
        draftdelivery.dismiss_force_notice(request.app.state.settings.data_root)
        return {"dismissed": True}

    @router.get("/api/terminal/drafts/{sid}")
    def terminal_draft(sid: str, request: Request, response: Response) -> dict:
        _private_read(request, response, "saved drafts")
        try:
            record = draftdelivery.read_recovery(request.app.state.settings.data_root, sid)
        except (OSError, ValueError):
            raise not_found("draft", sid) from None
        if not record:
            raise not_found("draft", sid)
        return {"text": record["text"]}

    @router.post("/api/terminal/drafts/{sid}/restore")
    def terminal_restore_draft(sid: str, request: Request, response: Response, body: dict = Body(default={})) -> dict:
        _private_read(request, response, "saved drafts")
        operator_only(body, "Restoring a saved draft")
        root = request.app.state.settings.data_root
        _tmux_row(root, sid)
        if not msgdeliver.restore_saved_draft(root, sid):
            raise HTTPException(status_code=409, detail="The draft could not be restored to this terminal.")
        return {"restored": True}

    @router.post("/api/terminal/drafts/{sid}/dismiss")
    def terminal_dismiss_draft(sid: str, request: Request, response: Response, body: dict = Body(default={})) -> dict:
        _private_read(request, response, "saved drafts")
        operator_only(body, "Dismissing a saved draft")
        try:
            draftdelivery.dismiss_recovery(request.app.state.settings.data_root, sid, str(body.get("copy") or ""))
        except FileSafetyError:
            raise HTTPException(status_code=409, detail="This saved draft is being moved or has changed. Look at the list again.") from None
        except (OSError, ValueError):
            raise not_found("draft", sid) from None
        return {"dismissed": True}

    @router.post("/api/terminal/sessions/{sid}/capture")
    def terminal_capture(sid: str, request: Request, body: dict = Body(...)) -> dict:
        """Text out of the terminal: the visible screen, everything since the
        last command (mode "last"), or the lines between two absolute ids
        (mode "range", from, to). Wrapped lines come back joined."""
        _guard(request)
        root = request.app.state.settings.data_root
        row = _tmux_row(root, sid)
        mode = str(body.get("mode") or "screen")
        if mode == "selection":
            try:
                text = termlib.copy_selection(root, sid)
                return {"mode": mode, "copied": text is not None, "text": text}
            except termlib.TmuxError as exc:
                raise _tmux_503(exc, "the selection could not be copied.") from None
        if mode == "range":
            try:
                a, b = int(body["from"]), int(body["to"])
            except (KeyError, TypeError, ValueError):
                raise HTTPException(status_code=422, detail="mode range needs from and to, the absolute line ids the page computed from /pos") from None
            return {**termlib.capture(root, sid, a, b), "mode": mode}
        if mode == "last":
            start = hub.last_enter.get(sid)
            pos = termlib.pane_pos(root, sid)
            if start is None:
                # Nothing typed since the server started: the screen is the answer.
                return {**termlib.capture(root, sid), "mode": "screen"}
            return {**termlib.capture(root, sid, start + 1, pos["history"] + pos["rows"] - 1), "mode": mode}
        if mode == "history":
            # The smooth reader (Screen.tsx): rows as tmux shows them, colours kept.
            try:
                rows = int(body.get("rows", 2000))
            except (TypeError, ValueError):
                raise HTTPException(status_code=422, detail="mode history takes rows, a number") from None
            return {**termlib.history_rows(root, sid, rows), "mode": mode}
        if mode != "screen":
            raise HTTPException(status_code=422, detail="mode must be screen, last, range, history or selection")
        if row.get("restore_status") == "failed":
            return {**termlib.capture(root, sid, include_diagnostic_history=True), "mode": "screen"}
        return {**termlib.capture(root, sid), "mode": "screen"}

    @router.post("/api/terminal/sessions/{sid}/diagnostics", status_code=201)
    async def terminal_diagnostic(sid: str, request: Request) -> dict[str, str | bool]:
        _guard(request)
        if not _operator_page(request.headers, request.app):
            raise HTTPException(status_code=403, detail="only the operator can capture terminal diagnostics")
        if not termlib.SAFE_ID.fullmatch(sid):
            raise HTTPException(status_code=404, detail="no such terminal")
        browser = await terminal_diagnostics.read_browser(request)
        root = request.app.state.settings.data_root

        def capture() -> Path:
            row = termlib.get(root, sid)
            if not row:
                raise HTTPException(status_code=404, detail="no such terminal")
            backend = "tmux" if row.get("backend") == "tmux" else "plain"
            return terminal_diagnostics.save(root, sid, backend, browser, hub.plain_size(sid))

        try:
            path = await run_in_threadpool(capture)
        except OSError as exc:
            raise HTTPException(status_code=409, detail="the terminal snapshot could not be saved") from exc
        return {"path": str(path), "owner_only": os.name != "nt"}

    @router.post("/api/terminal/sessions/{sid}/type")
    def terminal_type(sid: str, request: Request, body: dict = Body(...)) -> dict[str, Any]:
        _need_on(request)
        operator_only(body, "Typing into a terminal")
        root = request.app.state.settings.data_root
        row = termlib.get(root, sid)
        if not row:
            raise not_found("terminal", sid)
        text, enter = str(body.get("text") or ""), bool(body.get("enter"))
        if row.get("backend") == "tmux":
            try:
                typed = termlib.type_into(root, row, text, enter=enter, on_enter=lambda pos: hub.remember_enter(sid, pos))
            except termlib.TmuxError as exc:
                raise _tmux_503(exc, "the text may not have been typed.") from None
            if not typed:
                raise HTTPException(status_code=409, detail="The terminal has closed. Nothing was typed.")
        else:
            s = hub.plain_session(sid)
            if s is None:
                raise HTTPException(status_code=409, detail="the terminal is not open")
            data = (text + ("\r" if enter else "")).encode()
            if replacing(root, sid):
                with termlib.operator_intent(root, sid, typed=bool(data)):
                    outcome = s.write(data)
            else:
                outcome = s.write(data)
            if outcome != "written":
                log.warning("terminal input %s: %s (%d bytes)", outcome, sid, len(data))
                raise HTTPException(status_code=409, detail=f"terminal input {outcome}")
        if text or enter:
            hub.mark_input(sid)
        return {"typed": True}

    @router.post("/api/terminal/sessions/{sid}/rename")
    def terminal_rename(sid: str, request: Request, body: dict = Body(...)) -> dict[str, Any]:
        _need_on(request)
        operator_only(body, "Renaming a terminal")
        root = request.app.state.settings.data_root
        updated = termlib.update(root, sid, {"label": str(body.get("label") or "").strip()[:80]})
        if updated is None:
            raise not_found("terminal", sid)
        return {"session": updated}

    @router.post("/api/terminal/sessions/{sid}/close")
    def terminal_close(sid: str, request: Request, body: dict = Body(default={})) -> dict[str, Any]:
        _guard(request)
        operator_only(body, "Closing a terminal")
        root = request.app.state.settings.data_root
        expected = body.get("expected")
        if "expected" in body and not isinstance(expected, dict):
            raise HTTPException(status_code=422, detail="Expected terminal state must be an object.")
        try:
            hub.close(root, sid, confirm=body.get("from_limit") is not True or body.get("confirmed") is True,
                      expected=expected)
        except termlib.TmuxError as exc:
            raise _tmux_503(exc, "the terminal was not closed.") from None
        except FileSafetyError:
            # What ran in it may have ended already; closing again takes it off the list.
            raise HTTPException(
                status_code=503, detail="The disk is busy: the terminal was not closed. Close it again in a moment.",
            ) from None
        return {"closed": sid}


def _register_terminal_restore(router: APIRouter, hub: TerminalHub) -> None:
    restore_change = threading.Lock()
    restoring: dict[str, Any] | None = None



    @router.post("/api/terminal/sessions/{sid}/sleep")
    def terminal_sleep(sid: str, request: Request, body: dict = Body(default={}),
                       store: ViewStore = Depends(get_store)) -> dict[str, Any]:
        """Stop what runs in a terminal and keep its tab: a chat's agent is
        resumed when it is woken, a server runs its command again."""
        _need_on(request)
        operator_only(body, "Putting a terminal to sleep")
        root = request.app.state.settings.data_root
        try:
            return {"session": hub.sleep(root, sid, store)}
        except termlib.TmuxError as exc:
            raise _tmux_503(exc, "the terminal was not put to sleep.") from None

    @router.post("/api/terminal/sessions/{sid}/resume-agent")
    def resume_tab_agent(sid: str, request: Request, body: dict = Body(default={}),
                         store: ViewStore = Depends(get_store)) -> dict[str, str]:
        _need_on(request)
        operator_only(body, "Resuming a tab's agent")
        root = request.app.state.settings.data_root
        aid = str(body.get("agent") or "")
        try:
            result = hub.resume_tab_agent(root, sid, aid, store)
            if result["status"] != "failed":
                warn_transfers(store, [(aid, result)])
            return result
        except termlib.TmuxError as exc:
            raise _tmux_503(exc, "the agent could not be resumed.") from None

    @router.post("/api/terminal/sessions/{sid}/wake")
    def terminal_wake(sid: str, request: Request, body: dict = Body(default={}),
                      store: ViewStore = Depends(get_store)) -> dict[str, Any]:
        _need_on(request)
        operator_only(body, "Waking a terminal")
        root = request.app.state.settings.data_root
        session = hub.wake(root, sid, store, body)
        result = {"session": session}
        if termlib.role_of(session) != "server" and session.get("restore_status") != "failed":
            warn_transfers(store, [(session.get("agent_id") or session.get("remembered_agent"), result)])
        return result

    @router.get("/api/terminal/services")
    def terminal_services(request: Request) -> dict[str, Any]:
        """The control socket and the processes in saved server tabs."""
        _guard(request)
        root = request.app.state.settings.data_root
        state, reason, fallback = codexdelivery.control_status()
        services = [{"id": "codex-app-server", "label": "Codex app-server", "kind": "codex",
                     "state": state, "reason": reason, "terminal_fallback": fallback}]
        servers = [row for row in termlib.rows(root) if termlib.role_of(row) == "server"]
        uses_tmux = any(row.get("backend") == "tmux" for row in servers)
        panes = termlib.tmux_panes(root) if uses_tmux else {}
        server_pid = termlib.tmux_server_pid(root) if uses_tmux else ""
        plain, _ = hub._plain_snapshot(None) if any(row.get("backend") != "tmux" for row in servers) else ({}, set())
        for row in servers:
            sid = row["id"]
            is_tmux = row.get("backend") == "tmux"
            pane = (panes if is_tmux else plain).get(sid, {})
            up = False
            if pane and not pane.get("dead") and not row.get("asleep"):
                foreground, pid = str(pane.get("fg") or ""), str(pane.get("pid") or "")
                if not is_tmux and (termlib.WINDOWS or not pid.isdecimal()):
                    # ConPTY reports its live foreground program without Unix job control.
                    up = bool(foreground and Path(foreground).name.lstrip("-").lower() not in termlib.SHELLS)
                else:
                    up = termlib.service_process(foreground, pid) is not None
            error = str(row.get("restore_reason") or "") if row.get("restore_status") == "failed" else ""
            if up:
                reason = "process_running"
            elif row.get("asleep"):
                reason = "sleeping"
            elif error:
                reason = "restore_failed"
            elif is_tmux and not pane and row.get("server") and str(row["server"]) != server_pid:
                reason = "terminal_lost" if termlib.wake_command(row) else "no_command"
            else:
                reason = "process_stopped"
            services.append({"id": sid, "label": row.get("label") or sid, "kind": "server",
                             "state": "up" if up else "down", "reason": reason,
                             **({"error": error} if reason == "restore_failed" else {})})
        return {"services": services}

    @router.get("/api/terminal/restore")
    def terminal_restore_state(request: Request, store: ViewStore = Depends(get_store)) -> dict[str, Any]:
        """Lost terminals and the progress of the current restore, if any."""
        _guard(request)
        root = request.app.state.settings.data_root
        private = _operator_page(request.headers, request.app)
        with restore_change:
            progress = ({key: restoring[key] for key in ("total", "current")}
                        | {"results": list(restoring["results"])}) if restoring is not None else None
            if restoring is not None and restoring["active_only"] and not private:
                progress = None
        refs = restore_active.session_refs(store)
        items = [{**r, "wake": termlib.wake_command(r, "" if termlib.role_of(r) == "server" else _resume_of(store, r))}
                 for r in hub.lost(root, refs)]
        if private:
            restore_active.annotate(store, items, refs, places=True)
        return {"needed": len(items), "sessions": items, "progress": progress}

    def _restore_one(root: Path, cfg: dict[str, Any], store: ViewStore, refs: dict[str, str],
                     row: dict[str, Any], active_only: bool) -> dict:
        sid = row["id"]
        label = row.get("label") or ""
        try:
            if active_only:
                got = hub.restore(root, cfg, row, store, refs, active_only=True)
                if got and got.get("status") == "skipped":
                    return got
            else:
                got = hub.restore(root, cfg, row, store, refs)
            if got is None:
                return {"id": sid, "label": label, "ok": True, "status": "already_open", "error": "", "command": ""}
            status = got.get("restore_status") or "restored"
            reason = got.get("restore_reason") or ""
            command = got.get("wake") or ""
        except HTTPException as exc:
            status, reason, command = "failed", str(exc.detail), ""
        if status == "failed":
            # The tab keeps the diagnostic screen. Log the first sentence,
            # not the screen excerpt that may follow it.
            log.warning("terminal restore failed for %s: %s", sid, reason.split(". ", 1)[0])
        return {"id": sid, "label": label, "ok": status == "restored",
                "status": status, "error": reason, "command": command}

    @router.post("/api/terminal/restore")
    def terminal_restore(request: Request, body: dict = Body(default={}),
                         store: ViewStore = Depends(get_store)) -> dict[str, Any]:
        nonlocal restoring
        _need_on(request)
        operator_only(body, "Restoring terminals")
        root = request.app.state.settings.data_root
        ids = body.get("ids", [])
        if not isinstance(ids, list) or any(not isinstance(sid, str) for sid in ids):
            raise HTTPException(status_code=422, detail="ids must be a list of strings")
        only = frozenset(ids)
        active_only = restore_active.requested(body, root)
        if active_only and not _operator_page(request.headers, request.app):
            raise HTTPException(403, "Only the operator can restore active team members")
        batch: dict[str, Any]
        while True:
            with restore_change:
                if restoring is None:
                    batch = {"done": threading.Event(), "total": 0, "current": "", "results": [], "only": only}
                    batch["active_only"] = active_only
                    restoring = batch
                    lead = True
                    break
                batch = restoring
            batch["done"].wait()
            if batch["only"] == only and batch["active_only"] == active_only:
                if "error" in batch:
                    raise HTTPException(status_code=503, detail="The shared restore did not finish.")
                lead = False
                break
        if lead:
            try:
                cfg = _cfg(root)
                refs = restore_active.session_refs(store)
                rows = [r for r in hub.lost(root, refs) if not only or r["id"] in only]
                with restore_change:
                    batch["total"] = len(rows)
                for row in rows:
                    with restore_change:
                        batch["current"] = row.get("label") or row["id"]
                    skip = restore_active.skipped(store, row, refs) if active_only else None
                    result = skip or _restore_one(root, cfg, store, refs, row, active_only)
                    with restore_change:
                        batch["results"].append(result)
                warn_transfers(store, [(row.get("agent_id"), result)
                                       for row, result in zip(rows, batch["results"])
                                       if result["status"] == "restored" and termlib.role_of(row) != "server"])
            except Exception as exc:
                batch["error"] = exc
                raise
            finally:
                with restore_change:
                    restoring = None
                    batch["done"].set()
        return {"results": batch["results"], "restored": sum(r["status"] == "restored" for r in batch["results"])}


def _register_terminal_groups(router: APIRouter, hub: TerminalHub) -> None:
    @router.get("/api/terminal/groups")
    def terminal_groups(request: Request) -> dict[str, Any]:
        _guard(request)
        return {"groups": termlib.groups(request.app.state.settings.data_root)}

    def _group_fields(body: dict) -> tuple[str | None, int | None]:
        name = body.get("name")
        name = str(name).strip()[:60] if name is not None else None
        if name == "":
            raise HTTPException(status_code=422, detail="a group needs a name")
        color = body.get("color")
        if color is not None:
            if not isinstance(color, int) or isinstance(color, bool) or not 1 <= color <= 8:
                raise HTTPException(status_code=422, detail="color is a number from 1 to 8")
        return name, color

    @router.post("/api/terminal/groups", status_code=201)
    def terminal_group_new(request: Request, body: dict = Body(default={})) -> dict[str, Any]:
        _need_on(request)
        operator_only(body, "Making a group of terminals")
        name, color = _group_fields(body)
        project = body.get("project")
        if project is not None and not isinstance(project, str):
            raise HTTPException(status_code=422, detail="project must be a string")
        root = request.app.state.settings.data_root
        tabs = _tab_selection(body) if "tabs" in body else None
        if tabs is not None and project is None:
            raise HTTPException(status_code=422, detail="a tab selection needs a project")
        with hub.group_change:
            try:
                g = (termlib.group_selected_tabs(root, tabs, project, name, color) if tabs is not None and project is not None
                     else termlib.group_put(root, "", name, color, project=project))
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from None
        return {"group": g}

    def _tab_selection(body: dict) -> set[str]:
        tabs = body.get("tabs")
        if not isinstance(tabs, list) or not tabs or not all(isinstance(s, str) and s for s in tabs):
            raise HTTPException(status_code=422, detail="tabs must be a non-empty list of terminal IDs")
        return set(tabs)

    @router.post("/api/terminal/groups/move")
    def terminal_group_move(request: Request, body: dict = Body(default={})) -> dict[str, Any]:
        _need_on(request)
        operator_only(body, "Grouping several terminals")
        root = request.app.state.settings.data_root
        tabs = _tab_selection(body)
        project, gid = body.get("project"), body.get("group")
        if not isinstance(project, str) or not isinstance(gid, str):
            raise HTTPException(status_code=422, detail="project and group must be strings")
        with hub.group_change:
            if gid and not any(g.get("id") == gid and g.get("project") == project for g in termlib.groups(root)):
                raise HTTPException(status_code=422, detail="choose a tab group in this project")
            try:
                termlib.set_tab_groups(root, tabs, project, gid)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from None
        return {"ok": True}

    @router.post("/api/terminal/groups/{gid}")
    def terminal_group_edit(gid: str, request: Request, body: dict = Body(default={})) -> dict[str, Any]:
        _need_on(request)
        operator_only(body, "Changing a group of terminals")
        name, color = _group_fields(body)
        g = termlib.group_put(request.app.state.settings.data_root, gid, name, color)
        if g is None:
            raise not_found("group", gid)
        return {"group": g}

    @router.post("/api/terminal/groups/{gid}/remove")
    def terminal_group_remove(gid: str, request: Request, body: dict = Body(default={})) -> dict[str, Any]:
        _need_on(request)
        operator_only(body, "Removing a group of terminals")
        with hub.group_change:
            removed = termlib.group_remove(request.app.state.settings.data_root, gid)
        if not removed:
            raise not_found("group", gid)
        return {"removed": gid}

    @router.post("/api/terminal/sessions/{sid}/group")
    def terminal_set_group(sid: str, request: Request, body: dict = Body(default={})) -> dict[str, Any]:
        """Move a terminal into a group, or with "" back to its project: it
        is in exactly one place."""
        _need_on(request)
        operator_only(body, "Moving a terminal")
        root = request.app.state.settings.data_root
        with hub.group_change:
            session = termlib.get(root, sid)
            if not session:
                raise not_found("terminal", sid)
            project = str(session.get("project") or "")
            group = _group_or_422(root, body.get("group"), project)
            try:
                termlib.set_tab_groups(root, {sid}, project, group)
            except ValueError:
                raise not_found("terminal", sid) from None
        return {"session": hub.listed(root, sid)}


def _register_terminal_typing(router: APIRouter) -> None:
    @router.post("/api/terminal/typing")
    def terminal_typing(request: Request, body: dict = Body(default={})) -> dict[str, Any]:
        """The operator typed into a terminal: how many keys since the last
        report. The time they spend, never the text."""
        _need_on(request)
        operator_only(body, "Reporting typing")
        root = request.app.state.settings.data_root
        row = termlib.get(root, str(body.get("sid") or ""))
        keys = body.get("keys")
        if row is None or not isinstance(keys, int) or isinstance(keys, bool) or keys <= 0:
            return {"noted": False}
        termlib.note_typing(root, row, min(keys, 20000))
        return {"noted": True}

    @router.get("/api/terminal/typing")
    def terminal_typing_day(request: Request, day: str = Query("")) -> dict[str, Any]:
        _guard(request)
        day = day if re.match(r"^\d{4}-\d{2}-\d{2}$", day) else time.strftime("%Y-%m-%d")
        minutes = termlib.typing_minutes(request.app.state.settings.data_root, day)
        return {"day": day, "minutes": minutes, "total": sum(minutes.values())}


def _register_terminal_socket(router: APIRouter, hub: TerminalHub) -> None:
    # Input and reconnect attaches each have their own bound. A burst from
    # connected or reconnecting views cannot starve independent HTTP requests,
    # and requests that hold every HTTP worker cannot delay a view. Closing
    # takes an attach place: a blocked write it would end may hold a write one.
    from ..agentops.mirrors import Mirrors, Peer, StaleInput

    write_workers = CapacityLimiter(MAX_TERMINAL_VIEWS)
    attach_workers = CapacityLimiter(MAX_TERMINAL_VIEWS)
    views = Mirrors(hub, MAX_TERMINAL_VIEWS, attach_workers)

    @router.websocket("/ws/terminal/{session_id}")
    async def terminal_ws(websocket: WebSocket, session_id: str) -> None:
        app = websocket.app
        boot: Settings = app.state.settings
        # Another site's page is turned away at the handshake: it learns nothing.
        if not _trusted(websocket.headers, boot):
            await websocket.close(code=4403, reason="origin not allowed")
            return
        # Every other refusal comes after the handshake, so the page reads its
        # code. Closed before it, a socket fails with HTTP 403 and the browser
        # reports 1006: a page holding the token of a server before a restart
        # never saw 4401, never asked for the new token, and reconnected with
        # the old one for good.
        await websocket.accept()
        if not SUPPORTED:
            # 4403 is a refusal the screen shows and does not retry.
            await websocket.close(code=4403, reason=UNSUPPORTED_WS)
            return
        if not enabled(app):
            await websocket.close(code=4409, reason="the terminal is off")
            return
        if not token_matches(app, websocket.query_params.get("token", "")):
            await websocket.close(code=4401, reason="invalid token")
            return
        if not _operator_page(websocket.headers, app):
            await websocket.close(code=4403, reason="only the operator's pages open a terminal")
            return
        if not termlib.SAFE_ID.match(session_id):
            await websocket.close(code=4400, reason="bad terminal id")
            return
        await views.serve(websocket, session_id, stream)

    async def stream(websocket: Any, session_id: str) -> None:
        app = websocket.app
        root = app.state.settings.data_root
        mirror = isinstance(websocket, Peer)
        attachment = websocket if mirror else hub
        cols = _to_int(websocket.query_params.get("cols"), 100)
        rows = _to_int(websocket.query_params.get("rows"), 30)

        # Registry and PTY work share the terminal's lifecycle lock and stay
        # off the event loop, including when two views attach together.
        try:
            row, key, session, fresh, pending = await to_thread.run_sync(
                attachment.attach, root, session_id, cols, rows, websocket, limiter=attach_workers,
            )
            hub.note_opened(root, session_id)
        except asyncio.CancelledError:
            hub.abandon_attachment(websocket)
            raise
        except _NoScreen as exc:
            await websocket.close(code=4000, reason=str(exc))
            return
        except _TooMany as exc:
            await websocket.close(code=4429, reason=str(exc) or "too many terminals")
            return
        except FileSafetyError as exc:
            log.warning("terminal %s was not attached: %s", session_id, exc)
            await websocket.close(code=4500, reason="the disk is busy: open this terminal again in a moment")
            return
        except Exception as exc:  # noqa: BLE001 — Windows: no shell, no pseudo console
            failed = str(exc) or type(exc).__name__
            log.warning("terminal %s did not open: %s", session_id, failed)
            await websocket.close(code=4500, reason=f"the shell did not start: {failed}"[:120])
            return
        in_tmux = row.get("backend") == "tmux"
        async def resize_view(width: int, height: int) -> None:
            if isinstance(session, WinPtySession):
                # A resize shares the host pipe with potentially blocking input.
                await to_thread.run_sync(session.resize, width, height, limiter=write_workers)
            else:
                session.resize(width, height)

        if not fresh and not mirror:
            await resize_view(cols, rows)
        live, replay = hub.subscribe(
            key, session, websocket, in_tmux=in_tmux,
            read_replay=None if fresh or mirror else lambda: _QUERIES.sub(b"", bytes(session.buffer[-_REPLAY_BYTES:])),
        )
        if not live:
            await websocket.close(code=4000, reason="ended")
            return
        if replay:
            try:
                await websocket.send_bytes(replay)
            except Exception:  # noqa: BLE001 — reconnect replay is best-effort
                pass
        tmux_ready = asyncio.Event() if in_tmux else None
        if tmux_ready is not None:
            if mirror:
                tmux_ready = websocket.room.ready
            if fresh:
                session.pump_task = asyncio.create_task(_pump(session, tmux_ready))
        else:
            _run_plain(session, pending, enter=row.get("launch") == "run")

        # Typing in a project's terminal is working on it (the smart timer).
        timer = timeauto.of(app)
        selection_possible = False
        tmux_input_started = False
        view_size = _size(cols, rows)
        pane_resize_deadline = 0.0
        # Only what the operator typed or pasted: a click (a mouse report,
        # with tmux's mouse on), focus in/out and xterm's answers to a
        # program's questions come through here too, and are not typing. The
        # page says which is which (`typed` on an input message); a message
        # that does not say is read by its bytes.
        async def write(b: bytes, marked: Any = None) -> None:
            typed = bool(b) and (marked is True or (marked is not False and not termlib.is_terminal_reply(b)))
            if in_tmux or replacing(root, session_id):
                with termlib.operator_intent(root, session_id, typed=typed):
                    try:
                        outcome = await write_input(b, typed)
                    except StaleInput:
                        return
            else:
                try:
                    outcome = await write_input(b, typed)
                except StaleInput:
                    return
            if outcome != "written":
                log.warning("terminal input %s: %s (%d bytes)", outcome, session_id, len(b))
                # A close can race the pump or a remote disconnect. This
                # frame belongs to this view and is never sent again.
                with suppress(RuntimeError, OSError):
                    await websocket.close(code=1011, reason=f"terminal input {outcome}")
                raise WebSocketDisconnect(code=1011)

        async def write_input(b: bytes, typed: bool) -> termlib.InputWrite:
            nonlocal selection_possible, tmux_input_started, pane_resize_deadline
            if tmux_ready is not None and not tmux_input_started:
                # Accepting the socket forks the tmux client, whose tty setup
                # can print a query and then flush input before going raw.
                deadline = time.monotonic() + TMUX_INPUT_READY_TIMEOUT_S
                try:
                    if not tmux_ready.is_set():
                        await asyncio.wait_for(tmux_ready.wait(), TMUX_INPUT_READY_TIMEOUT_S)
                    # The client may finish drawing before entering raw
                    # mode and stay quiet until its first key arrives.
                    while not session.in_raw_mode():
                        if session.closed or not session.buffer or (session.pump_task and session.pump_task.done()):
                            return "failed"
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError
                        await asyncio.sleep(min(remaining, TMUX_INPUT_MODE_POLL_S))
                except TimeoutError:
                    log.warning("terminal input failed: %s (tmux did not become ready)", session_id)
                    await websocket.close(code=4500, reason="tmux did not become ready for input")
                    raise WebSocketDisconnect(code=4500) from None
                if session.closed or not session.buffer or (session.pump_task and session.pump_task.done()):
                    return "failed"  # the pump ended before terminal input was ready
                tmux_input_started = True
            if in_tmux:
                if typed and pane_resize_deadline:
                    deadline, pane_resize_deadline = pane_resize_deadline, 0.0
                    if deadline > time.monotonic():
                        await to_thread.run_sync(
                            _wait_for_tmux_pane_size, root, session_id, view_size, deadline, limiter=write_workers)
                # An ordinary click may go to a mouse-aware app. Ask tmux only
                # before the first text after a left click, and only cancel a
                # real selection. Wheels, replies and navigation retain their routes.
                if not typed and _LEFT_MOUSE.fullmatch(b):
                    selection_possible = True
                if selection_possible and typed and (
                    b.startswith((b"\r", b"\x1b[200~")) or b[:1] >= b" "
                ):
                    selection_possible = False
                    try:
                        await to_thread.run_sync(termlib.cancel_selection, root, session_id, limiter=write_workers)
                    except termlib.TmuxError as exc:
                        log.warning("terminal %s could not cancel its selection: %s", session_id, exc)
                # Stamp before the shell sees Enter, while the cursor is still on its input line.
                if b"\r" in b:
                    await to_thread.run_sync(hub.stamp_enter, root, session_id, limiter=write_workers)
            # Timed for the terminal log (termlog.py): a slow write is a stall.
            with termlog.timed("write", session_id, len(b)):
                writer = websocket.guarded(session.write) if mirror else session.write
                try:
                    if in_tmux:
                        write = partial(termlib.write_operator, root, session_id, writer, b)
                        outcome = await to_thread.run_sync(write, limiter=write_workers)
                    else:
                        outcome = await to_thread.run_sync(writer, b, limiter=write_workers)
                except WebSocketDisconnect:
                    await websocket.close(code=4403, reason="membership required")
                    raise
            if typed and outcome == "written":
                hub.mark_input(session_id)
                timer.beat(str(row.get("project") or ""), str(row.get("task_id") or ""), "terminal")
            return outcome

        # A write to the terminal waits while the program in it reads no
        # input and the tty's queue is full (a long paste into a running
        # build): on a worker thread, never on the event loop.
        try:
            if websocket.query_params.get("input_ready") == "1":
                await websocket.send_json({"type": "terminal-ready"})
            while True:
                msg = await websocket.receive()
                if msg.get("type") == "websocket.disconnect":
                    break
                if msg.get("bytes") is not None:
                    await write(msg["bytes"])
                elif msg.get("text"):
                    try:
                        payload = json.loads(msg["text"])
                        if not isinstance(payload, dict):
                            raise ValueError  # "5", "null", "[]": typed text, not a message
                    except ValueError:
                        await write(msg["text"].encode())
                        continue
                    kind = payload.get("type")
                    if kind == "resize":
                        size = _size(_to_int(payload.get("cols"), 100), _to_int(payload.get("rows"), 30))
                        if in_tmux and size != view_size:
                            pane_resize_deadline = time.monotonic() + TMUX_PANE_RESIZE_TIMEOUT_S
                        view_size = size
                        await resize_view(*size)
                    elif kind == "input":
                        data = str(payload.get("data") or "")
                        await write(data.encode(), payload.get("typed"))
                    elif kind == "close":
                        # Off the event loop: ending a shell's tree takes a while on Windows.
                        try:
                            await to_thread.run_sync(hub.close, root, session_id, session, limiter=attach_workers)
                        except (termlib.TmuxError, FileSafetyError) as exc:
                            log.warning("terminal %s did not close: %s", session_id, exc)
                        break
        except WebSocketDisconnect:
            pass
        finally:
            attachment.detach(key, session, websocket, in_tmux=in_tmux)


async def _pump(session: PtySession, ready: asyncio.Event | None = None) -> None:
    """Read a pty until it ends: keep its recent output for the next view,
    send it to every view now, and tell them when the shell has ended."""
    # A pump owns one blocking reader. Streaming a PTY can never grow its
    # worker count, and idle PTYs leave the default executor free for HTTP.
    reader = request_profile.WorkPool(thread_name_prefix="pty", one_work=_pump)
    loop = asyncio.get_running_loop()
    try:
        while not session.closed:
            try:
                data = await loop.run_in_executor(reader, session.read_chunk)
            except OSError:
                break
            if session.closed:
                break
            if not data:
                break
            session.last_output = time.time()
            session.buffer.extend(data)
            if ready is not None and not ready.is_set():
                ready.set()
            if len(session.buffer) > _BUFFER_BYTES:
                del session.buffer[: len(session.buffer) - _BUFFER_BYTES]
            for ws in list(session.subscribers):
                try:
                    # Timed for the terminal log: a slow view holds up every view's output.
                    with termlog.timed("send", session.session_id, len(data)):
                        await ws.send_bytes(data)
                except Exception:  # noqa: BLE001 — drop dead subscribers
                    session.subscribers.discard(ws)
    except asyncio.CancelledError:
        # Closing wakes a blocked read. Release its fd or ConPTY on the
        # same worker, after that read, even if shutdown cancels us again.
        session.close()
        await asyncio.shield(loop.run_in_executor(reader, session.release))
        raise
    finally:
        reader.shutdown(wait=False)
    if ready is not None:
        ready.set()
    if session.closed:
        session.release()
    # The shell ended (exit, or the tmux session was killed).
    for ws in list(session.subscribers):
        try:
            await ws.close(code=4000, reason="ended")
        except Exception:  # noqa: BLE001
            pass


_to_int = to_int  # a whole number, or the default (deps)
