"""Lifecycle and in-memory state of one application's terminals."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
import threading
import time
from contextlib import nullcontext
from contextvars import Context
from pathlib import Path
from typing import Any, Callable
from weakref import WeakValueDictionary

from anyio import from_thread as anyio_from_thread
from fastapi import HTTPException, Response, WebSocket
from fastapi.responses import JSONResponse

from . import app_settings, hookshared, tablink, terminal_diagnostics, terminal_limit, termlib
from .file_safety import FileSafetyError
from .answers import not_found
from .db import ViewStore
from .tasklib import task_doc
from .terminal_pty import PtySession
from .turns import description_of

log = logging.getLogger("sp.terminal")
MAX_TERMINAL_VIEWS = 128
PLAIN_POLL_CACHE_S = 0.25
PLAIN_DISPLAY_STARTING_S = 5.0
LAST_OPENED_BATCH_S = 0.05


def _cfg(data_root: Path) -> dict[str, Any]:
    try:
        return app_settings.load(data_root)
    except Exception:  # noqa: BLE001 — a bad settings file must not open a shell
        return app_settings.defaults()


def _group_or_422(root: Path, value: Any, project: str) -> str:
    """Resolve a group allowed for this terminal's project, or "" for no group."""
    gid = str(value or "")
    if not gid:
        return ""
    group = next((g for g in termlib.groups(root) if g.get("id") == gid), None)
    if group is None:
        raise HTTPException(status_code=422, detail=f"no group {gid}")
    if "project" in group and group["project"] != project:
        raise HTTPException(status_code=422, detail="the tab group belongs to another project")
    return gid


def _pending(row: dict[str, Any]) -> str:
    """What a plain terminal types when its shell starts: the command it was
    opened with; once woken, what it wakes with ("" for a shell woken empty)."""
    if row.get("woken_at"):
        return str(row.get("wake") or "")
    return str(row.get("command") or "")


class _NoScreen(Exception):
    """A terminal went to sleep or ended before its view could attach."""


class _TooMany(Exception):
    """Every plain terminal the server may hold is open."""


def _resume_agent(store: ViewStore, agent_id: str) -> tuple[dict[str, Any], str]:
    agent = next((dict(a) for a in store.agents() if str(a.get("agent_id")) == agent_id), None)
    if not agent:
        raise not_found("agent", agent_id)
    tool = str(agent.get("tool") or "") or hookshared.agent_tool_of(agent_id)
    command = termlib.resume_command(tool, str(agent.get("session_ref") or ""))
    if not command:
        raise HTTPException(status_code=422, detail="This chat cannot be resumed: its tool or session id was not recorded.")
    return agent, command


def _resume_revision(agent: str, command: str, project: str, cwd: str) -> str:
    return hashlib.sha256(json.dumps([agent, command, project, cwd]).encode()).hexdigest()


def _folder_error(exc: termlib.CwdChangedError | termlib.CwdControlError) -> HTTPException:
    return HTTPException(status_code=422 if isinstance(exc, termlib.CwdControlError) else 409, detail=str(exc))


def _confirm_folder(value: object) -> termlib.ConfirmedFolder:
    try:
        return termlib.confirm_folder(value)
    except (termlib.CwdChangedError, termlib.CwdControlError) as exc:
        raise _folder_error(exc) from None


def _resume_of(store: ViewStore, row: dict[str, Any]) -> str:
    """The command that brings this terminal's agent back, "" for none."""
    agent_id = str(row.get("agent_id") or "")
    if not agent_id:
        return ""
    agent = next((dict(a) for a in store.agents() if str(a.get("agent_id")) == agent_id), None)
    if not agent:
        return ""
    tool = str(agent.get("tool") or "") or hookshared.agent_tool_of(agent_id)
    return termlib.resume_command(tool, str(agent.get("session_ref") or ""))


def _running_resume_pane(root: Path, agent: str) -> tuple[str, str] | None:
    """Find a verified direct launch even in a background window of its SP tab."""
    if not termlib.tmux_server_pid(root):
        return None
    panes = termlib.tmux_read(root, "list-panes", "-a", "-F",
                              "#{session_name} #{pane_id} #{pane_dead} #{@sp_resumed_agent}")
    if panes.returncode:
        raise HTTPException(status_code=503, detail="Could not check the running agent windows.")
    for line in panes.stdout.splitlines():
        fields = line.split()
        if len(fields) == 4 and fields[0].startswith(termlib.PREFIX) and fields[2:] == ["0", agent]:
            sid = fields[0][len(termlib.PREFIX):]
            row = termlib.get(root, sid)
            if row is not None and termlib.role_of(row) != "server":
                return sid, fields[1]
    return None


def _disk_busy(exc: FileSafetyError) -> HTTPException:
    if isinstance(exc, termlib.CommandMayHaveRun):
        return HTTPException(status_code=503, detail=(
            "The disk is busy: the terminal did not stay open, but its command may have run. "
            "Check what it did before you open the terminal again."))
    return HTTPException(status_code=503, detail="The disk is busy: the terminal did not open. Open it again in a moment.")


class TerminalHub:
    """Own the held PTYs, attached views, and lifecycle locks for one app.

    Nest the agent resume lock, terminal lifecycle lock, capacity lock,
    and state lock in that order. Startup reserves capacity before waiting
    for a prompt and holds only the locks for that agent or terminal.
    Registry operations take their own file lock and group edits are separate.
    """

    def __init__(self, open_pty: Callable[..., PtySession], run_plain: Callable[..., None]) -> None:
        self._open_pty = open_pty
        self._run_plain = run_plain
        self.sessions: dict[str, PtySession] = {}
        self.clients: dict[str, PtySession] = {}
        self._pending_plain: set[str] = set()
        self._pending_clients: set[str] = set()
        self._poll_cache: tuple[tuple[tuple[str, PtySession], ...], float, termlib.PlainStatus] | None = None
        self._poll_refresh: tuple[tuple[str, PtySession], ...] | None = None
        self._opened: dict[Path, dict[str, float]] = {}
        self._opened_task: asyncio.Task | None = None
        self._starting_tmux_codex: dict[Path, dict[str, float]] = {}
        self.display_revision = 0
        self.lock = threading.Lock()
        self.changes: WeakValueDictionary[str, threading.Lock] = WeakValueDictionary()
        self.resume_changes: WeakValueDictionary[str, threading.Lock] = WeakValueDictionary()
        self.group_change = threading.Lock()
        self.capacity_change = threading.Lock()
        self.opening: set[str] = set()
        self.last_input: dict[str, float] = {}
        self.attaching_plain: dict[WebSocket, str] = {}
        self._plain_roots: dict[str, Path] = {}
        # Absolute history line, stamped before Enter crosses the socket.
        self.last_enter: dict[str, int] = {}

    def _change_lock(self, changes: WeakValueDictionary[str, threading.Lock], key: str) -> threading.Lock:
        # A holder or waiter retains the lock. Idle keys disappear on their own.
        with self.lock:
            change = changes.get(key)
            if change is None:
                change = threading.Lock()
                changes[key] = change
            return change

    def session_change(self, sid: str) -> threading.Lock:
        return self._change_lock(self.changes, sid)

    def plain_session(self, sid: str) -> PtySession | None:
        with self.lock:
            return self.sessions.get(sid)

    def plain_pids(self) -> dict[str, int]:
        with self.lock:
            return {sid: session.pid for sid, session in self.sessions.items()}

    def plain_size(self, sid: str) -> dict[str, int] | None:
        with self.lock:
            session = self.sessions.get(sid)
            return terminal_diagnostics.fd_size(session.fd) if session and not session.closed else None

    def mark_input(self, sid: str) -> None:
        with self.lock:
            self.last_input[sid] = time.time()

    def drop(self, sid: str) -> None:
        """Every pty of a terminal: its plain shell, and each view's tmux client."""
        with self.lock:
            self.last_input.pop(sid, None)
            self._plain_roots.pop(sid, None)
            for socket in [socket for socket, tid in self.attaching_plain.items() if tid == sid]:
                del self.attaching_plain[socket]
            gone = [self.sessions.pop(sid)] if sid in self.sessions else []
            if gone:
                self._poll_cache = None
            self.display_revision += 1
            gone += [self.clients.pop(k) for k in [k for k in self.clients if k.split("#")[0] == sid]]
        for g in gone:
            g.close()

    def close(self, root: Path, sid: str, sender: PtySession | None = None, *,
              confirm: bool = True, expected: dict[str, Any] | None = None) -> None:
        with self.session_change(sid):
            if sender is not None and sender.closed:
                return
            if not confirm:
                row = next((r for r in self.live_sessions(root) if r["id"] == sid), None)
                if row is None:
                    # A lost listing can be a transient observation failure.
                    with self.lock:
                        retained = sid in self.sessions or any(key.partition("#")[0] == sid for key in self.clients)
                    try:
                        needs_confirm = retained or termlib.get(root, sid, require_readable=True) is not None
                    except (OSError, ValueError):
                        needs_confirm = True
                else:
                    (candidate,) = self.close_candidates(root, [row])
                    needs_confirm = (not candidate["attachment_known"] or not candidate["foreground_known"]
                                     or candidate["attached"] or candidate["running"] or candidate["recent_output"])
                if needs_confirm:
                    raise HTTPException(
                        status_code=409,
                        detail="Confirm closing this terminal. It is active or its state could not be checked.",
                    )
            if expected is not None:
                row = self.listed(root, sid, fresh_links=True)
                observed = {field: row[field] for field in ("state", "program", "agent_id", "idle_shell")}
                if observed != expected:
                    raise HTTPException(status_code=409, detail="The terminal changed before it could close.")
                if row["state"] == "ended" and row.get("backend") == "tmux" and not termlib.tmux_ended(root, sid):
                    raise HTTPException(status_code=409, detail="Could not confirm the tmux terminal ended.")
            from .agentops.mode import team_enabled
            closing = termlib.get(root, sid) if team_enabled(root) else None
            session = self.plain_session(sid) if closing else None
            termlib.close(root, sid)
            self.drop(sid)
            if closing:
                from .agentops.spawn_reconcile import closed
                closed(self, root, sid, closing, session)

    def close_all(self) -> None:
        with self.lock:
            gone = list(self.sessions.values()) + list(self.clients.values())
            plain_roots = list(self._plain_roots.items())
            self._plain_roots.clear()
            self.sessions.clear()
            self._poll_cache = self._poll_refresh = None
            self.display_revision += 1
            self.clients.clear()
            self._pending_plain.clear()
            self._pending_clients.clear()
            self.last_input.clear()
            self.attaching_plain.clear()
        for g in gone:
            g.close()
        for dsid, root in plain_roots:
            try:
                termlib.update(root, dsid, {"shell_pid": 0, "shell_pid_started": 0.0})
            except OSError:
                pass

    def reap_dead(self, sid: str | None = None) -> None:
        with self.lock:
            if sid is None:
                candidates = list(self.sessions.items())
            else:
                session = self.sessions.get(sid)
                candidates = [] if session is None else [(sid, session)]
        dead = [(sid, session) for sid, session in candidates if not session.alive()]
        if not dead:
            return
        cleared_roots: list[tuple[str, Path]] = []
        with self.lock:
            removed = []
            for dsid, session in dead:
                if self.sessions.get(dsid) is session:
                    removed.append(self.sessions.pop(dsid))
                    root = self._plain_roots.pop(dsid, None)
                    if root is not None:
                        cleared_roots.append((dsid, root))
            if removed:
                self._poll_cache = None
                self.display_revision += 1
        for session in removed:
            session.close()
        for dsid, root in cleared_roots:
            try:
                termlib.update(root, dsid, {"shell_pid": 0, "shell_pid_started": 0.0})
            except OSError:
                pass

    def _plain_snapshot(
        self, parents: dict[int, int] | None, display: terminal_limit.DisplayProcesses | None = None,
    ) -> tuple[termlib.PlainStatus, set[str]]:
        self.reap_dead()
        with self.lock:
            live = list(self.sessions.items())
            pending = self.opening | self._pending_plain
        children = None
        if termlib.WINDOWS and live:
            if display is not None:
                children = display.children
            else:
                children = terminal_limit.child_index(parents if parents is not None else terminal_limit._process_parents())
        missing_map = display is not None and children is not None and not children
        status: termlib.PlainStatus = {}
        for sid, session in live:
            foreground = "" if missing_map else session.foreground(children)
            if foreground:
                session.display_starting_until = 0.0
            status[sid] = {"fg": foreground, "activity": session.last_output, "pid": session.pid}
        return status, pending

    def _held_plain(self) -> tuple[termlib.PlainStatus, set[str]]:
        """The plain terminals this hub holds, without reading their foreground programs."""
        self.reap_dead()
        with self.lock:
            return ({sid: {"fg": "", "activity": session.last_output, "pid": session.pid}
                     for sid, session in self.sessions.items()}, self.opening | self._pending_plain)

    def _poll_plain_snapshot(
        self, display: terminal_limit.DisplayProcesses | None = None,
    ) -> tuple[termlib.PlainStatus, set[str]]:
        """Refresh display observations after their TTL.

        Other polls may show the previous foreground during the refresh.
        Limit and lifecycle callers always request their own observation.
        """
        with self.lock:
            held = tuple(self.sessions.items())
            refreshing = self._poll_refresh == held
            cache = self._poll_cache
            if cache is not None:
                cached_ptys, sampled, cached_status = cache
                if cached_ptys == held and (refreshing or time.monotonic() - sampled < PLAIN_POLL_CACHE_S):
                    return ({
                        sid: {**cached_status[sid], "activity": session.last_output}
                        for sid, session in held if not session.closed
                    }, self.opening | self._pending_plain)
            self._poll_refresh = held
        try:
            status, pending = self._plain_snapshot(None) if display is None else self._plain_snapshot(None, display)
            with self.lock:
                if self._poll_refresh is held and tuple(self.sessions.items()) == held:
                    self._poll_cache = (held, time.monotonic(), status)
            return status, pending
        finally:
            with self.lock:
                if self._poll_refresh is held:
                    self._poll_refresh = None

    def plain_tab_agents(
        self,
        display: terminal_limit.DisplayProcesses,
        root: Path | None = None,
        links: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, str]:
        status, _ = self._poll_plain_snapshot(display)
        with self.lock:
            roots = dict(self._plain_roots)
        snapshots: dict[Path, tablink.MarkSnapshot] = {}
        out: dict[str, str] = {}
        for sid, pane in status.items():
            agent = termlib._codex_tui_agent(pane, display)
            if not agent:
                continue
            pane_root = root or roots.get(sid)
            if pane_root is not None:
                snap = snapshots.get(pane_root)
                if snap is None:
                    snap = tablink.mark_snapshot(pane_root)
                    snapshots[pane_root] = snap
                agent = tablink.accept_writer_lock(pane_root, sid, agent, links=links, marks=snap)
            if agent:
                out[sid] = agent
        return out

    def listing(
        self, root: Path, parents: dict[int, int] | None = None, *, polling: bool = False, fresh_links: bool = False,
        display: terminal_limit.DisplayProcesses | None = None,
    ) -> list[dict[str, Any]]:
        sample = (lambda: self._poll_plain_snapshot(display)) if polling else lambda: self._plain_snapshot(parents)
        with self.lock:
            opened = self._opened.get(root, {}).copy()
        # Only the page's poll reads the chat links by recency.
        rows = termlib.listing(root, sample, parents, fresh_links, display, polling)
        with self.lock:
            if starting := self._starting_tmux_codex.get(root):
                now = time.monotonic()
                observed = {row["id"]: row["state"] for row in rows}
                remaining = {sid: deadline for sid, deadline in starting.items()
                             if deadline > now and observed.get(sid) in (None, "shell", "unknown", "ended")}
                if remaining:
                    self._starting_tmux_codex[root] = remaining
                else:
                    self._starting_tmux_codex.pop(root, None)
        mirror_listing = getattr(self, "mirror_listing", None)
        for row in rows:
            sid = row["id"]
            if mirror_listing:
                mirror_listing(sid, row.get("agent_id"))
            if stamp := opened.get(sid):
                row["last_opened"] = stamp
            if (polling and row["state"] == "unknown" and row.get("backend") == "plain"
                    and self._plain_display_starting(sid, row.get("pid"))):
                row["starting"] = True
        return rows

    def _plain_display_starting(self, sid: str, recorded_pid: int | str | None) -> bool:
        # Keep the foreground state unknown. The label only describes the PTY
        # still held by this hub, so a stale registry PID cannot acquire it.
        session = self.plain_session(sid)
        if session is None or (recorded_pid not in (None, "") and str(recorded_pid) != str(session.pid)):
            return False
        if session.display_starting_until <= time.monotonic() or not session.alive():
            return False
        # Checking liveness can take long enough for the deadline to pass or
        # for the PTY to be dropped, replaced, or observed by another reader.
        with self.lock:
            return (self.sessions.get(sid) is session and not session.closed
                    and session.display_starting_until > time.monotonic())

    def live_sessions(self, root: Path, parents: dict[int, int] | None = None) -> list[dict[str, Any]]:
        return [row for row in self.listing(root, parents) if row["state"] not in ("ended", "asleep")]

    def _reserve_capacity(self, root: Path, sid: str, limit: int) -> tuple[list[dict[str, Any]], int]:
        with self.capacity_change:
            # The count needs which terminals are alive, not what each one runs.
            alive = termlib.live_ids(root, self._held_plain)
            with self.lock:
                # A session may already have a pane while its startup is pending.
                used = len(self.opening | alive)
                if not limit or used < limit:
                    self.opening.add(sid)
                    self.display_revision += 1
                    return [], used
            # At the limit the answer lists the terminals to close: count them from that list.
            live = self.live_sessions(root)
            with self.lock:
                used = len(self.opening | {row["id"] for row in live})
                if not limit or used < limit:
                    self.opening.add(sid)
                    self.display_revision += 1
            return live, used

    def _release_capacity(self, sid: str) -> None:
        with self.capacity_change, self.lock:
            self.opening.remove(sid)
            self.display_revision += 1

    def close_candidates(self, root: Path, live: list[dict[str, Any]]) -> list[dict[str, Any]]:
        now = time.time()
        tmux_status: dict[str, tuple[bool, float]] = {}
        if any(row.get("backend") == "tmux" for row in live):
            got = termlib.tmux_read(root, "list-sessions", "-F", "#{session_name}\t#{session_attached}\t#{session_activity}")
            if got.returncode == 0:
                for line in got.stdout.splitlines():
                    fields = line.split("\t")
                    if len(fields) == 3 and fields[0].startswith(termlib.PREFIX) and all(f.isdecimal() for f in fields[1:]):
                        tmux_status[fields[0][len(termlib.PREFIX):]] = (int(fields[1]) > 0, float(fields[2]))
        with self.lock:
            attached = {key.partition("#")[0] for key in self.clients}
            attached.update(self.attaching_plain.values())
            attached.update(sid for sid, session in self.sessions.items() if session.subscribers)
            inputs = self.last_input.copy()
        candidates = []
        for row in live:
            sid = row["id"]
            tmux_attached, tmux_activity = tmux_status.get(sid, (False, 0.0))
            output = row.get("last_output") or 0
            candidates.append({
                "id": sid, "label": row.get("label") or sid, "project": row.get("project") or "",
                "agent_id": row.get("agent_id") or "", "created": row.get("created") or "",
                "last_activity": max(tmux_activity, output, inputs.get(sid, 0)) or None,
                "last_opened": row.get("last_opened") or None,
                "last_input": inputs.get(sid),
                "recent_output": bool(output and now - output <= terminal_limit.RUNNING_SECONDS),
                "agent_kind": terminal_limit.kind_of(row),
                "attached": tmux_attached or sid in attached,
                "attachment_known": row.get("backend") != "tmux" or sid in tmux_status,
                "foreground_known": row["state"] != "unknown" and bool(row.get("program")),
                "running": row["state"] in ("working", "waiting", "running"),
            })
        from .agentops.workspace_recovery import closing
        closing(root, live, candidates)
        return sorted(candidates, key=lambda row: (
            row["last_activity"] is None, row["last_activity"] or 0, row["created"], row["id"],
        ))

    def limit_response(self, root: Path, live: list[dict[str, Any]], count: int,
                       limit: int, requested: dict[str, str]) -> JSONResponse:
        return JSONResponse(status_code=429, content={
            "detail": f"{count} terminals are open. The limit is {limit}.",
            "count": count, "limit": limit, "maximum": app_settings.MAX_TERMINAL_SESSIONS,
            "sessions": self.close_candidates(root, live), "requested": requested,
        })

    def hold_plain(self, root: Path, row: dict[str, Any], cols: int = 100, rows: int = 30,
                    *, limit: int | None = None, opencode_config: str = "") -> tuple[PtySession, bool]:
        """The pty of a plain terminal: the one the server holds, else a new
        shell (True). The caller holds the terminal's lifecycle lock.
        Reserve a slot before starting the shell outside the state lock.
        """
        sid = row["id"]
        with self.lock:
            found = self.sessions.get(sid)
        if found is not None:
            return found, False
        capacity = limit if limit is not None else int(_cfg(root)[app_settings.TERMINAL_SESSION_LIMIT])
        with self.lock:
            if capacity and len(self.sessions) + len(self._pending_plain) >= capacity:
                raise _TooMany
            self._pending_plain.add(sid)
            self.display_revision += 1
        session = None
        try:
            env = {"TERM": "xterm-256color", "COLORTERM": "truecolor", "SP_TERMINAL": sid}
            if opencode_config:
                env["OPENCODE_CONFIG"] = opencode_config
            confirmed = termlib.confirmed_folder_for(row)
            cwd = confirmed.path if confirmed is not None else str(row.get("cwd") or root)
            shell, launch_env = termlib.plain_shell_launch(confirmed)
            opts = {"strict_cwd": True} if confirmed is not None else {}
            session = self._open_pty(sid, shell, cwd, cols, rows, {**env, **launch_env}, **opts)
            session.confirmed_folder = confirmed
            with self.lock:
                if sid in self._pending_plain:
                    session.display_starting_until = time.monotonic() + PLAIN_DISPLAY_STARTING_S
                    self.sessions[sid] = session
                    self._poll_cache = None
                    self._pending_plain.remove(sid)
                    self.display_revision += 1
                    started_pid = int(session.pid) if getattr(session, "pid", 0) else 0
                else:
                    started_pid = -1
            if started_pid >= 0:
                if started_pid:
                    with self.lock:
                        self._plain_roots[sid] = root
                    self._note_shell(root, row, session)
                return session, True
            raise _NoScreen("ended")
        except BaseException:
            with self.lock:
                if sid in self._pending_plain:
                    self._pending_plain.remove(sid)
                    self.display_revision += 1
            if session is not None:
                session.close()
            raise

    @staticmethod
    def _unproved_shell(row: dict[str, Any], session: PtySession) -> dict[str, Any]:
        """The process that holds a plain tab, by pid and start, when ``row``
        does not prove it yet: AgentOps confirms a live agent by the pair.
        Empty when the start cannot be read, so that a known one stays."""
        pid = int(getattr(session, "pid", 0) or 0)
        known = row.get("shell_pid_started")
        if not pid or (row.get("shell_pid") == pid and known and hookshared.process_runs(pid, known)):
            return {}
        started = hookshared.process_run_start(pid)
        return {"shell_pid": pid, "shell_pid_started": started} if started else {}

    def _note_shell(self, root: Path, row: dict[str, Any], session: PtySession) -> None:
        # The row and its shell are both there: a note that could not be
        # written is no reason to take them away. The next view writes it.
        shell = self._unproved_shell(row, session)
        try:
            if shell:
                termlib.update(root, row["id"], shell)
        except FileSafetyError as exc:
            log.warning("terminal %s: its shell's pid was not recorded: %s", row["id"], exc)

    def _plain_command(self, root: Path, row: dict[str, Any], session: PtySession) -> str:
        pending = _pending(row)
        if row.get("typed") or not pending:
            return ""
        # Claim the pending command while the row and its PTY still belong
        # together. A late socket must not write a row after Close removed it.
        changed = termlib.update(root, row["id"], {"typed": True, **self._unproved_shell(row, session)}, opening=True)
        return pending if changed is not None else ""

    def note_opened(self, root: Path, sid: str) -> None:
        """Show the new time now and persist a reconnect wave in one write."""
        with self.lock:
            self._opened.setdefault(root, {})[sid] = time.time()
            self.display_revision += 1
        if self._opened_task is None or self._opened_task.done():
            self._opened_task = asyncio.create_task(self._persist_opened(), context=Context())

    async def _persist_opened(self) -> None:
        while True:
            await asyncio.sleep(LAST_OPENED_BATCH_S)
            with self.lock:
                batches = {root: stamps.copy() for root, stamps in self._opened.items()}
            if not batches:
                return
            failed = False
            for root, stamps in batches.items():
                try:
                    await asyncio.to_thread(termlib.record_opened, root, stamps)
                except (OSError, ValueError) as exc:
                    log.warning("could not record when terminal views opened: %s", exc)
                    failed = True
                    continue
                with self.lock:
                    pending = self._opened[root]
                    for sid, stamp in stamps.items():
                        if pending.get(sid) == stamp:
                            del pending[sid]
                    if not pending:
                        del self._opened[root]
            if failed:
                return  # a later attach can retry the still-visible times

    async def finish_opened(self) -> None:
        if self._opened_task is not None:
            await self._opened_task
        with self.lock:
            pending = bool(self._opened)
        if pending:
            await self._persist_opened()  # one retry for a failed batch at exit

    def attach(self, root: Path, sid: str, cols: int, rows: int,
                websocket: WebSocket) -> tuple[dict[str, Any], str, PtySession, bool, str]:
        with self.session_change(sid):
            row = termlib.get(root, sid)
            if row is None:
                raise _NoScreen("ended")
            if row.get("asleep"):
                raise _NoScreen("asleep")
            if row.get("backend") != "tmux":
                self.reap_dead(sid)
                session, fresh = self.hold_plain(root, row, cols, rows)
                pending = self._plain_command(root, row, session)
                if not fresh and not pending:
                    self._note_shell(root, row, session)
                # Count this attachment for Close as soon as it has claimed
                # the PTY. Subscribe to output only after taking the replay.
                with self.lock:
                    self.attaching_plain[websocket] = sid
                return row, sid, session, fresh, pending
            if not termlib.alive_tmux(root, sid):
                # Leave its command and creation order for Wake or Restore.
                raise _NoScreen("ended")
            # tmux draws its own view, so there is no old screen to replay.
            env = {"TERM": "xterm-256color", "COLORTERM": "truecolor", "SP_TERMINAL": sid}
            with self.lock:
                if len(self.clients) + len(self._pending_clients) >= MAX_TERMINAL_VIEWS:
                    raise _TooMany("too many views")
                key = f"{sid}#{secrets.token_hex(3)}"
                while key in self.clients or key in self._pending_clients:
                    key = f"{sid}#{secrets.token_hex(3)}"
                self._pending_clients.add(key)
            session = None
            try:
                session = self._open_pty(sid, termlib.attach_argv(root, sid), str(row.get("cwd") or root), cols, rows, env)
                session.release_client = termlib.register_client(root, sid, session.pid)
                with self.lock:
                    if key not in self._pending_clients:
                        raise _NoScreen("ended")
                    self.clients[key] = session
                    self._pending_clients.remove(key)
            except BaseException:
                with self.lock:
                    self._pending_clients.discard(key)
                if session is not None:
                    session.close()
                raise
            return row, key, session, True, ""

    def abandon_attachment(self, websocket: WebSocket) -> None:
        with self.lock:
            self.attaching_plain.pop(websocket, None)

    def subscribe(self, key: str, session: PtySession, websocket: WebSocket, *, in_tmux: bool,
                  read_replay: Callable[[], bytes] | None) -> tuple[bool, bytes]:
        """Capture replay and subscribe together on the same event-loop turn."""
        with self.lock:
            self.attaching_plain.pop(websocket, None)
            if (self.clients if in_tmux else self.sessions).get(key) is not session:
                return False, b""
            replay = read_replay() if read_replay is not None else b""
            session.subscribers.add(websocket)
            return True, replay

    def detach(self, key: str, session: PtySession, websocket: WebSocket, *, in_tmux: bool) -> None:
        session.subscribers.discard(websocket)
        # A tmux client goes with its view. The shell stays in tmux.
        if in_tmux:
            with self.lock:
                self.clients.pop(key, None)
            session.close()

    def start_plain(self, root: Path, sid: str, limit: int, *, opencode_config: str = "") -> None:
        """From a route's worker thread: the shell of a plain terminal just
        opened or woken, running now. A new terminal whose shell does not
        start is taken away again; either way the caller gets a 500 with why."""
        row = termlib.get(root, sid)
        if row is None or row.get("asleep") or row.get("backend") == "tmux":
            return
        try:
            options: dict[str, Any] = {"opencode_config": opencode_config} if opencode_config else {}
            session, _ = self.hold_plain(root, row, limit=limit, **options)
        except _TooMany:
            if not row.get("woken_at"):
                termlib.close(root, sid)
            raise HTTPException(status_code=429, detail="The open terminal limit was reached.")
        except (termlib.CwdChangedError, termlib.CwdControlError) as exc:
            if not row.get("woken_at"):
                termlib.close(root, sid)
            raise _folder_error(exc) from None
        except Exception as exc:  # noqa: BLE001 — Windows: no shell, no pseudo console
            log.warning("terminal %s did not open: %s", sid, exc)
            if not row.get("woken_at"):
                termlib.close(root, sid)
            raise HTTPException(status_code=500, detail=f"the shell did not start: {str(exc) or type(exc).__name__}"[:300])
        try:
            pending = self._plain_command(root, row, session)
        except FileSafetyError as exc:
            # Unclaimed, the command stays with the row: the first view of the tab runs it.
            log.warning("terminal %s: its command waits for the first view: %s", sid, exc)
            pending = ""
        anyio_from_thread.run_sync(lambda: self._run_plain(
            session, pending, enter=row.get("launch") == "run"))

    def _starting_resume_ids(self, root: Path) -> set[str]:
        with self.lock:
            pending_plain = {sid for sid, session in self.sessions.items()
                             if session.type_task and not session.type_task.done()}
            now = time.monotonic()
            pending_tmux = {sid for sid, until in self._starting_tmux_codex.get(root, {}).items() if until > now}
        return pending_plain | pending_tmux

    def open(self, root: Path, body: dict, store: ViewStore, kind: str, agent_id: str) -> dict[str, Any] | Response:
        if kind == "resume":
            # Keep the lookup, creation and startup in one agent's turn.
            with self._change_lock(self.resume_changes, agent_id):
                return self._open(root, body, store, kind, agent_id)
        return self._open(root, body, store, kind, agent_id)

    def open_agent(self, root: Path, store: ViewStore, sid: str, project: str, label: str,
                   folder: termlib.ConfirmedFolder, command: str, *, opencode_config: str = "") -> None:
        """Internal New launch with a reserved ID and a server-confirmed directory."""
        body = dict(project=project, label=label, cwd=folder.path, command=command, role="chat")
        result = self._open(root, body, store, "shell", "", reserved_sid=sid, confirmed=folder,
                            opencode_config=opencode_config)
        if isinstance(result, Response):
            raise HTTPException(status_code=429, detail="Terminal limit reached")

    def _open(self, root: Path, body: dict, store: ViewStore, kind: str, agent_id: str, *,
              reserved_sid: str = "", confirmed: termlib.ConfirmedFolder | None = None,
              opencode_config: str = "") -> dict[str, Any] | Response:
        cfg = _cfg(root)
        project = str(body.get("project") or "")
        cwd = str(body.get("cwd") or "")
        label = str(body.get("label") or "")
        task_id = str(body.get("task_id") or "")
        command = ""
        expected_cwd = confirmed
        if kind == "resume":
            agent, command = _resume_agent(store, agent_id)
            project = project or str(agent.get("project") or "")
            cwd = cwd or str(agent.get("cwd") or "")
            if "expected_cwd" in body or "resume_revision" in body:
                chosen = body.get("expected_cwd")
                if (not isinstance(chosen, str) or not chosen
                        or _resume_revision(agent_id, command, project, cwd) != body.get("resume_revision")):
                    raise HTTPException(status_code=409, detail="The chat changed. Select it again.")
                expected_cwd = _confirm_folder(chosen)
            # The name the pages show: a real name, else the chat's title, else the id.
            label = label or hookshared.agent_name(agent) or agent_id
            if marked := _running_resume_pane(root, agent_id):
                sid, pane = marked
                with self.session_change(sid):
                    if _running_resume_pane(root, agent_id) != marked:
                        raise HTTPException(status_code=409, detail="The agent window changed. Select it again.")
                    selected = termlib.tmux(root, "select-window", "-t", pane, ";", "select-pane", "-t", pane)
                    if selected.returncode:
                        raise HTTPException(status_code=409, detail="The agent window changed. Select it again.")
                    return {"session": self.listed(root, sid, fresh_links=True), "existing": True}
            # Match chat windows without treating a service association as ownership.
            rows = [r for r in self.listing(root, fresh_links=True) if termlib.role_of(r) != "server"]
            starting = self._starting_resume_ids(root)
            tmux_available = termlib.tmux_path() is not None
            for row in rows:
                if agent_id not in (row.get("agent_id"), row.get("remembered_agent")):
                    continue
                state = row["state"]
                if state == "unknown" and row["id"] not in starting:
                    raise HTTPException(status_code=409, detail="Could not verify the chat's terminal. Try again.")
                # An omitted pane alone cannot prove that a tmux terminal stopped.
                if (state in ("ended", "asleep") and row["backend"] == "tmux" and tmux_available
                        and not termlib.tmux_ended(root, row["id"])):
                    raise HTTPException(status_code=409, detail="Could not verify the chat's terminal. Try again.")
            held = [row for row in rows if row.get("agent_id") == agent_id]
            if agent.get("tool") == "codex":
                # A plain resume may be between opening the PTY and typing the command.
                held = [r for r in held if r["state"] != "shell" or r["id"] in starting or r.get("launch") == "type"]
            existing = next((r for r in held if r.get("kind") == "resume" and r["state"] != "ended"), None)
            if existing is None:
                existing = next((r for r in held if r["state"] in ("working", "waiting", "running")), None)
            if existing is not None:
                if expected_cwd is not None and existing.get("asleep"):
                    raise HTTPException(status_code=409, detail="The chat has a sleeping terminal. Select it again.")
                return {"session": existing, "existing": True}
        elif kind == "start":
            task = store.query_one("SELECT * FROM tasks_mutual WHERE id = ?", (task_id,))
            if not task:
                raise not_found("task", task_id)
            # The task's text lives in its own document, as the task window reads it.
            _, turns = task_doc(store, str(task.get("md_ref") or ""), dict(task), task_id)
            task = {**dict(task), "description": description_of(turns)}
            command = termlib.start_command(str(cfg.get("terminal.agent") or "claude"), task)
            project = project or str(task.get("project") or "")
            label = label or str(task.get("title") or task_id)
        elif kind == "shell":
            command = str(body.get("command") or "")
        else:
            raise HTTPException(status_code=422, detail="kind must be shell, resume or start")
        sid = reserved_sid or termlib.new_id()
        with self.session_change(sid):
            if reserved_sid and termlib.get(root, sid) is not None:
                raise HTTPException(status_code=409, detail="Terminal already exists")
            limit = _cfg(root)[app_settings.TERMINAL_SESSION_LIMIT]
            live, count = self._reserve_capacity(root, sid, limit)
            if limit and count >= limit:
                return self.limit_response(root, live, count, limit, {
                    "label": label, "project": project, "kind": kind,
                    "agent_kind": terminal_limit.kind_of({"agent_id": agent_id, "command": command}),
                })
            try:
                launch_options: dict[str, Any] = {"opencode_config": opencode_config} if opencode_config else {}
                group = _group_or_422(root, body.get("group"), project)
                try:
                    row = termlib.open_session(root, cfg, kind=kind, project=project, cwd=cwd, command=command,
                                               label=label, agent_id=agent_id, task_id=task_id, sid=sid,
                                               role=str(body.get("role") or ""), group=group, expected_cwd=expected_cwd,
                                               agent_folder=confirmed, **launch_options)
                except (termlib.CwdChangedError, termlib.CwdControlError) as exc:
                    raise _folder_error(exc) from None
                except FileSafetyError as exc:
                    raise _disk_busy(exc) from None
                except Exception as exc:  # noqa: BLE001 — tmux failing is the operator's to see
                    raise HTTPException(status_code=500, detail=f"the terminal could not open: {exc}")
                self.start_plain(root, sid, limit, **launch_options)
                if kind == "resume" and agent_id.startswith("codex-") and row.get("backend") == "tmux":
                    with self.lock:
                        self._starting_tmux_codex.setdefault(root, {})[sid] = (
                            time.monotonic() + termlib.RESTORE_VERIFY_SECONDS
                        )
            finally:
                self._release_capacity(sid)
        return {"session": {**row, "state": "working" if command else "shell"}, "existing": False}

    def stamp_enter(self, root: Path, sid: str) -> None:
        try:
            self.remember_enter(sid, termlib.pane_pos(root, sid))
        except Exception:  # noqa: BLE001 — a missed stamp only weakens a button
            pass

    def remember_enter(self, sid: str, pos: dict[str, int]) -> None:
        if not pos["rows"]:
            self.last_enter.pop(sid, None)
            return
        self.last_enter[sid] = pos["history"] - pos["scroll"] + pos["cursor"]
        if len(self.last_enter) > 256:
            self.last_enter.pop(next(iter(self.last_enter)))

    def listed(self, root: Path, sid: str, *, fresh_links: bool = False) -> dict[str, Any]:
        row = next((r for r in self.listing(root, fresh_links=fresh_links) if r["id"] == sid), None)
        if row is None:
            raise not_found("terminal", sid)
        return row

    def confirmed_stopped(self, root: Path, sid: str, *, agent_id: str, project: str) -> bool:
        """Require positive exit evidence before handing a workspace to another writer."""
        if not agent_id or not project or not termlib.SAFE_ID.fullmatch(sid):
            return False
        try:
            # listing reaps dead PTYs. Preserve the handle as evidence.
            session = self.plain_session(sid)
            row = self.listed(root, sid, fresh_links=True)
            if (row.get("agent_id") != agent_id or row.get("project") != project
                    or row.get("state") not in ("ended", "asleep")):
                return False
            return self.exit_confirmed(root, sid, row, session)
        except (HTTPException, OSError, RuntimeError, ValueError):
            return False

    def exit_confirmed(self, root: Path, sid: str, row: dict[str, Any], session: PtySession | None) -> bool:
        """Check process evidence after the caller verifies the session and state."""
        if row.get("backend") == "tmux":
            # tmux_ended alone also accepts a missing socket.
            server = row.get("server")
            return bool(server and termlib.tmux_ended(root, sid) and termlib.tmux_server_pid(root) == server)
        if row.get("backend") == "plain" and session is not None and not session.alive():
            current = self.plain_session(sid)
            return current is None or current is session
        return False

    def sleep(self, root: Path, sid: str, store: ViewStore) -> dict[str, Any]:
        with self.session_change(sid):
            row = self.listed(root, sid)
            if row["state"] == "asleep":
                return row
            command = termlib.wake_command(row, _resume_of(store, row))
            self.drop(sid)
            termlib.sleep(root, sid, command, agent_id=str(row.get("agent_id") or ""))
            return self.listed(root, sid)

    def wake(self, root: Path, sid: str, store: ViewStore, body: dict) -> dict[str, Any]:
        """Revalidate the sleeping row and wake it under the lifecycle lock."""
        with self.session_change(sid):
            row = self.listed(root, sid)
            shell = body.get("shell") is True
            expected_cwd = None
            if any(key in body for key in ("expected_agent", "wake_revision", "expected_cwd")):
                agent = body.get("expected_agent")
                saved = termlib.get(root, sid) or {}
                link = termlib.agent_links(root, fresh=True).get(sid, {})
                owners = {owner for owner in (
                    saved.get("agent_id"), saved.get("wake_agent_id"), link.get("agent_id")
                ) if owner}
                if (not isinstance(agent, str) or owners != {agent} or row["state"] != "asleep"
                        or shell or termlib.wake_revision(saved) != body.get("wake_revision")
                        or (not saved.get("wake_agent_id") and saved.get("wake")
                            and saved["wake"] != _resume_of(store, {"agent_id": agent}))):
                    raise HTTPException(status_code=409, detail="The saved terminal or its agent changed. Select it again.")
                expected_cwd = _confirm_folder(body.get("expected_cwd"))
                if expected_cwd.path != termlib.wake_cwd(saved):
                    raise HTTPException(status_code=409, detail=str(termlib.CwdChangedError()))
                row = {**row, **saved, "agent_id": agent}
            if shell and row.get("asleep"):
                raise HTTPException(status_code=409, detail="the terminal is asleep")
            if row["state"] not in ("asleep", "ended"):
                return row
            return self._wake_locked(root, _cfg(root), store, row, shell=shell, expected_cwd=expected_cwd)

    def _remembered_tab(self, root: Path, sid: str, aid: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        rows = self.listing(root, fresh_links=True)
        row = next((r for r in rows if r["id"] == sid), None)
        if row is None:
            raise not_found("terminal", sid)
        if not aid or termlib.role_of(row) == "server" or row.get("remembered_agent") != aid:
            raise HTTPException(status_code=409, detail="The agent remembered by this tab changed.")
        if row["backend"] != "tmux" or termlib.tmux_path() is None:
            raise HTTPException(status_code=409, detail="Verified resume requires tmux.")
        return row, rows

    def resume_tab_agent(self, root: Path, sid: str, aid: str, store: ViewStore) -> dict[str, str]:
        with self._change_lock(self.resume_changes, aid), self.session_change(sid):
            available = ("shell", "ended", "asleep")
            row, rows = self._remembered_tab(root, sid, aid)
            deadline = time.monotonic() + termlib.SHELL_PROMPT_TIMEOUT_S
            while row["state"] not in available and not _running_resume_pane(root, aid):
                # A login shell is in front for a moment and then runs its
                # profile: the tab read after the wait can meet one of the
                # profile's programs. Wait for the shell again, inside the same limit.
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not termlib.wait_for_tmux_shell(root, sid, remaining):
                    break
                # A shell can replace its login process while we wait. Recheck
                # the tab owner and all other tabs before starting anything.
                row, rows = self._remembered_tab(root, sid, aid)
            if row["state"] == "unknown":
                raise HTTPException(status_code=409, detail="Could not verify a shell in this live tab.")
            if row["state"] not in available:
                raise HTTPException(status_code=409, detail="There is already a program running in this tab.")
            starting = self._starting_resume_ids(root)
            if any(termlib.role_of(r) != "server" and r["agent_id"] == aid
                   and (r["id"] in starting or r["state"] not in available) for r in rows):
                raise HTTPException(status_code=409, detail="This agent is already starting or running in a tab.")
            if _running_resume_pane(root, aid):
                raise HTTPException(status_code=409, detail="This agent already has a running window.")
            agent, cmd = _resume_agent(store, aid)
            if termlib.alive_tmux(root, sid):
                if row["state"] != "shell":
                    raise HTTPException(status_code=409, detail="Could not verify a shell in this live tab.")
                status, reason = termlib.resume_in_window(root, row, cmd, agent["tool"], aid)
                try:
                    termlib.put(root, {"id": sid, "agent_id": aid})
                except FileSafetyError:
                    raise HTTPException(status_code=503, detail=(
                        "The agent was started in this tab, but the disk is busy and the tab did not record it. "
                        "Look at the tab before you resume this agent again.")) from None
            else:
                if not termlib.tmux_ended(root, sid):
                    raise HTTPException(status_code=409, detail="Could not verify a shell in this live tab.")
                cfg = _cfg(root)
                result = self._wake_locked(
                    root, {**cfg, "terminal.keep": "tmux"}, store, {**row, "agent_id": aid},
                    restore_agent=True, resume=cmd,
                )
                status, reason = result["restore_status"], result["restore_reason"]
            return {"status": status, "reason": reason}

    def restore(self, root: Path, cfg: dict[str, Any], row: dict[str, Any], store: ViewStore,
                refs: dict[str, str], *, active_only: bool = False) -> dict[str, Any] | None:
        sid = row["id"]
        agent_id = str(row.get("agent_id") or "")
        agent_change = self._change_lock(self.resume_changes, agent_id) if agent_id else nullcontext()
        with agent_change, self.session_change(sid):
            current = next((r for r in self.lost(root, refs) if r["id"] == sid), None)
            if current is None or (current.get("agent_id") or "") != agent_id:
                return None
            if active_only:
                from .agentops.restore_active import skipped
                if skip := skipped(store, current, refs):
                    return skip
            from .agentops.workspace_recovery import check_restore
            folder = check_restore(store, current, refs) if agent_id else None
            if isinstance(folder, dict):
                return folder
            role = termlib.role_of(current)
            service = role == "server"
            chat = not service and (bool(agent_id) or role == "chat")
            try:
                return self._wake_locked(root, cfg, store, current, restore_agent=chat, restore_server=service,
                                         agent_folder=folder)
            except HTTPException as exc:
                if exc.status_code >= 500:
                    try:
                        termlib.update(root, sid, {"restore_status": "failed", "restore_reason": str(exc.detail)})
                    except (OSError, ValueError):
                        log.exception("could not record failed restore for %s", sid)
                raise

    def _wake_locked(self, root: Path, cfg: dict[str, Any], store: ViewStore, row: dict[str, Any], *,
                     shell: bool = False, expected_cwd: termlib.ConfirmedFolder | None = None,
                     restore_agent: bool = False, restore_server: bool = False,
                     agent_folder: termlib.ConfirmedFolder | None = None,
                     resume: str | None = None) -> dict[str, Any]:
        sid = row["id"]
        limit = cfg[app_settings.TERMINAL_SESSION_LIMIT]
        _, awake = self._reserve_capacity(root, sid, limit)
        if limit and awake >= limit:
            raise HTTPException(status_code=429, detail=f"{awake} terminals are open. The limit is {limit}.")
        try:
            # What sleep kept; a terminal lost to a restart never slept, so its
            # command is worked out now.
            cmd = ""
            if resume is not None:
                cmd = resume
            elif not shell:
                chat_command = "" if restore_server else _resume_of(store, row)
                cmd = str(row.get("wake") or "") if row.get("asleep") else termlib.wake_command(row, chat_command)
            try:
                woken = termlib.wake(
                    root, cfg, sid, cmd, expected_cwd=expected_cwd, restore_agent=restore_agent,
                    restore_agent_id=str(row.get("agent_id") or "") if restore_agent else "",
                    restore_server=restore_server, **({"agent_folder": agent_folder} if agent_folder else {}),
                )
            except (termlib.CwdChangedError, termlib.CwdControlError) as exc:
                raise _folder_error(exc) from None
            except FileSafetyError as exc:
                raise _disk_busy(exc) from None
            except Exception as exc:  # noqa: BLE001 — tmux failing is the operator's to see
                raise HTTPException(status_code=500, detail=f"the terminal could not open: {exc}")
            self.start_plain(root, sid, limit)
        finally:
            self._release_capacity(sid)
        opened = self.listed(root, sid)
        if (restore_agent or restore_server) and woken:
            might_have_stopped = opened["state"] == "ended" or (restore_agent and opened["state"] == "shell")
            if might_have_stopped and woken["restore_status"] != "failed":
                # The listing can lose a pane on a failed read or misidentify
                # its foreground. Only a confirmed exit overrides verification.
                if termlib.tmux_ended(root, sid):
                    try:
                        termlib.update(root, sid, {"server": row.get("server") or ""})
                    except FileSafetyError as exc:
                        log.warning("terminal %s: its tmux server was not recorded: %s", sid, exc)
                    subject = "server command" if restore_server else "agent"
                    raise HTTPException(status_code=503, detail=f"The {subject} stopped before restore completed.")
                opened["state"] = "unknown"
            opened.update(restore_status=woken["restore_status"], restore_reason=woken["restore_reason"])
        if expected_cwd is not None and not cmd and opened.get("backend") == "tmux":
            if observed := termlib.observed_cwd(root, sid):
                opened["observed_cwd"] = observed
        return opened

    def lost(self, root: Path, refs: dict[str, str]) -> list[dict[str, Any]]:
        tabs = self.listing(root, fresh_links=True)
        live_agents = {tab["agent_id"] for tab in tabs
                       if termlib.role_of(tab) != "server" and tab.get("agent_id")
                       and tab["state"] in ("working", "waiting", "running", "unknown")}
        lost = termlib.lost(tabs, termlib.tmux_server_pid(root))
        # Services own their startup commands. An agent on a server row is
        # not proof that its chat or another service with that agent is open.
        check_refs = {ref for tab in lost if termlib.role_of(tab) != "server"
                      and tab.get("agent_id") not in live_agents and (ref := refs.get(tab.get("agent_id", "")))}
        live_refs = termlib.running_resume_refs(check_refs)
        return [tab for tab in lost if termlib.role_of(tab) == "server"
                or (tab.get("agent_id") not in live_agents and refs.get(tab.get("agent_id", "")) not in live_refs)]
