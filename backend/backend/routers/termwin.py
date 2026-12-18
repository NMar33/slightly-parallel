"""The terminal window's tab strip (tk_a9306fb1): light reads for each tab.

The window at /term draws a tab per terminal. Three things it needs that the
terminal list does not carry, read here in one call for the whole strip:

* the title the program in the terminal set for itself (OSC 0/2 — Claude
  Code sets the chat's name there). tmux keeps it as ``pane_title``; a
  pane whose program set none answers with the computer's name, which is
  not a title. Plain terminals: only the page sees it (xterm.js).
* the chat behind the terminal, from what Slightly Parallel recorded: its
  name, its tool, the tasks it worked on (closed / all — tasks named in its
  turns, as the agent profile counts them), its branches (chats branched
  from it: ``branch`` links from it and the chats it started, helpers left
  out), and the context it uses — Claude Code's own figure from its status
  line (``.usage/sessions``); a tool without a status line has none — and
  its rhythm: messages, commits, tasks closed and tokens in each of the last
  six clock hours (rhythm.py; the tab's six dots, tk_d2e11125).
* the agents this computer has (the "+" menu offers only those), the chats
  of a project that can be resumed, and the command that branches a chat.
* the «Agents» page (tk_9eaeace2): every chat of a project with its turn
  times, and the first and last messages of one (agentlist.py). Operator
  pages only, like the terminal's other private reads.

Reads only. Nothing here starts a terminal: the window opens one through
``POST /api/terminal/sessions`` as it always did.
"""

from __future__ import annotations

import re
import shlex
import socket
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse

from .. import agentlist, hookshared, memberships, request_profile, rhythm, sessions, tablink, terminal_limit, termlib, usagelib
from ..db import ViewStore
from ..entities import DONE_STATUSES
from ..sessions import is_helper
from .deps import get_store, not_found, rows_or_empty
from .terminal import _guard, _private_read

router = APIRouter()

#: A resumable chat list is short: the newest few of a project.
RESUMABLE_MAX = 12
_SAFE_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")


def pane_titles(
    data_root: Path,
    tui_agents: dict[str, str] | None = None,
    display: terminal_limit.DisplayProcesses | None = None,
    *,
    links: dict[str, dict[str, Any]] | None = None,
) -> dict[str, str]:
    """terminal id → the title its program set (tmux's pane_title); none for
    a pane whose title is still the computer's name (nothing set one)."""
    if termlib.tmux_path() is None:
        return {}
    layout = "#{session_name}\t#{pane_title}"
    if tui_agents is not None:
        layout = "#{session_name}\t#{window_active}\t#{pane_active}\t#{pane_current_command}\t#{pane_dead}\t#{pane_pid}\t#{pane_title}"
    got = termlib.tmux_read(data_root, "list-panes", "-a", "-F", layout)
    host = {socket.gethostname(), socket.gethostname().split(".")[0]}
    marks = tablink.mark_snapshot(data_root) if tui_agents is not None else None
    out: dict[str, str] = {}
    for line in got.stdout.splitlines():
        fields = line.split("\t", 6)
        if tui_agents is not None and len(fields) == 7:
            name, window_active, pane_active, fg, dead, pid, title = fields
            if name.startswith(termlib.PREFIX) and window_active == pane_active == "1":
                sid = name[len(termlib.PREFIX):]
                raw = termlib._codex_tui_agent({"fg": fg, "dead": dead == "1", "pid": pid}, display)
                agent = tablink.accept_writer_lock(data_root, sid, raw, links=links, marks=marks) if raw else ""
                if agent:
                    tui_agents[sid] = agent
        else:
            name, _, title = line.partition("\t")
        title = title.strip()
        if not name.startswith(termlib.PREFIX) or not title or title in host:
            continue
        out.setdefault(name[len(termlib.PREFIX):], title)
    return out


def _name_of(a: dict[str, Any]) -> str:
    aid = str(a.get("agent_id") or "")
    name = str(a.get("agent_name") or "")
    if name and name != aid:
        return name
    return str(a.get("chat_title") or "")


def _tab_relations(store: ViewStore, targets: dict[str, tuple[str, str]], ids: list[str]) -> tuple:
    # Only the facts from the materialized view belong in this cache.
    cache_key = (store.view_mtime, tuple(targets.items()))
    cached = store._tab_relations
    if cached and cached[0] == cache_key:
        return cached[1]
    agents = store.agents()
    wanted = set(ids)
    by_id: dict[str, list[dict[str, Any]]] = {}
    for a in agents:
        aid = str(a.get("agent_id") or "")
        if aid in wanted:
            by_id.setdefault(aid, []).append(a)
    shared = {aid for aid, chats in by_id.items() if len(chats) > 1}

    def scope(aid: str, project: str) -> tuple[str, str]:
        return aid, project if aid in shared else ""

    selected: dict[str, dict[str, Any]] = {}
    for sid, (aid, project) in targets.items():
        chats = by_id.get(aid, [])
        if aid in shared:
            chats = [a for a in chats if project and a.get("project") == project]
            if len(chats) > 1:
                chats = [a for a in chats if a.get("terminal") == sid]
        if len(chats) == 1:
            selected[sid] = chats[0]
    ph = ",".join("?" * len(ids))
    tasks: dict[tuple[str, str], dict[str, str]] = {}
    for r in rows_or_empty(
        store,
        "SELECT DISTINCT m.agent_id AS aid, m.project, m.task_id AS tid, COALESCE(t.status, '') AS status "
        f"FROM task_mentions m JOIN tasks_mutual t ON t.id = m.task_id WHERE m.agent_id IN ({ph})",
        tuple(ids),
    ):
        key = scope(str(r["aid"]), str(r["project"] or ""))
        tasks.setdefault(key, {})[str(r["tid"])] = str(r["status"] or "")
    branched: dict[tuple[str, str], set[str]] = {}
    for r in rows_or_empty(
        store, f"SELECT from_id, to_id, project FROM agent_links_mutual WHERE kind = 'branch' AND from_id IN ({ph})", tuple(ids),
    ):
        key = scope(str(r["from_id"]), str(r["project"] or ""))
        branched.setdefault(key, set()).add(str(r["to_id"]))
    for a in agents:
        parent = str(a.get("parent_agent_id") or "")
        if parent in wanted and not is_helper(a):
            key = scope(parent, str(a.get("project") or ""))
            branched.setdefault(key, set()).add(str(a.get("agent_id") or ""))
    scoped_tasks = {
        sid: scope(targets[sid][0], str(a.get("project") or "")) for sid, a in selected.items()
    }
    result = selected, scoped_tasks, tasks, branched
    store._tab_relations = cache_key, result
    return result


def chat_facts(
    store: ViewStore, targets: dict[str, tuple[str, str]], history: rhythm.TabRhythm,
) -> dict[str, dict[str, Any]]:
    """Per tab: name, tool, tasks closed and all, branches, context used, rhythm."""
    ids = list(dict.fromkeys(aid for aid, _ in targets.values() if aid))
    if not ids:
        return {}
    selected, scoped_tasks, tasks, branched = _tab_relations(store, targets, ids)
    cached_rhythm = history.for_tabs(store, {
        sid: (a, set(tasks.get(scoped_tasks[sid], {}))) for sid, a in selected.items()
    })
    out: dict[str, dict[str, Any]] = {}
    for sid, a in selected.items():
        key = scoped_tasks[sid]
        aid = key[0]
        tool = str(a.get("tool") or "")
        mine = tasks.get(key, {})
        state = usagelib.session_state(store.data_root, tool, str(a.get("session_ref") or ""))
        ctx = state.get("context") if isinstance(state.get("context"), dict) else {}
        used = ctx.get("used_pct")
        out[sid] = {
            "name": _name_of(a),
            "tool": tool,
            "tasks_done": sum(1 for s in mine.values() if s.strip().lower() in DONE_STATUSES),
            "tasks_all": len(mine),
            "branches": len(branched.get(key, set()) - {aid}),
            # Claude Code's status line: the share of the window in use. None: not known.
            "ctx_pct": float(used) if isinstance(used, (int, float)) and not isinstance(used, bool) else None,
            "ctx_size": int(ctx["size"]) if isinstance(ctx.get("size"), (int, float)) and not isinstance(ctx.get("size"), bool) else None,
            "ctx_at": str(state.get("at") or ""),
        }
        if sid in cached_rhythm:
            out[sid]["rhythm"] = cached_rhythm[sid]
    return out


@router.get("/api/terminal/tabs", response_model=dict[str, Any])
def terminal_tabs(request: Request, store: ViewStore = Depends(get_store)) -> JSONResponse:
    """``{tabs: {sid: {title, agent_id, chat}}}`` for every terminal: the title
    its program set (tmux only), the chat linked to it and that chat's facts."""
    _guard(request)
    root = store.data_root
    profile = request_profile.counts.get()
    if profile is not None:
        profile.observe_terminal_display()
    rows = termlib.rows(root)
    links = termlib.agent_links(root, recent=True) if rows else {}
    observed: dict[str, str] = {}
    display = terminal_limit.DisplayProcesses()
    titles = pane_titles(root, observed, display, links=links) if any(r.get("backend") == "tmux" for r in rows) else {}
    if any(r.get("backend") != "tmux" and not r.get("asleep") for r in rows):
        observed.update(request.app.state.terminal_hub.plain_tab_agents(display, root, links))
    live_ids = {str(r.get("id")) for r in rows if not r.get("asleep")}
    owner_of: dict[str, str] = {}
    for r in rows:
        sid = str(r.get("id"))
        live = sid in live_ids
        chosen = tablink.tab_current_agent(links.get(sid), observed.get(sid, ""), live=live)
        if chosen and (observed.get(sid) or live):
            owner_of[chosen] = sid
    targets = {}
    for r in rows:
        sid = str(r.get("id"))
        link = links.get(sid, {})
        linked = link.get("agent_id")
        chosen = tablink.tab_current_agent(link, observed.get(sid, ""), live=sid in live_ids)
        fallback = r.get("agent_id") or (r.get("wake_agent_id") if r.get("asleep") else "")
        if fallback and owner_of.get(str(fallback)) not in (None, sid):
            fallback = ""
        aid = chosen or fallback
        project = (link.get("project") if aid == linked else "") or r.get("project")
        targets[sid] = (str(aid or ""), str(project or ""))
    facts = chat_facts(store, targets, request.app.state.tab_rhythm)
    if profile is not None:
        profile.response_rows = len(targets)
    return JSONResponse({"tabs": {
        sid: {"title": titles.get(sid, ""), "agent_id": aid, "chat": facts.get(sid)}
        for sid, (aid, _) in targets.items()
    }})


@router.get("/api/terminal/agents")
def terminal_agents(request: Request) -> dict[str, Any]:
    """The agents this computer has, for the window's "+" menu."""
    _guard(request)
    from .setup import tools_installed
    got = tools_installed()
    return {"agents": {k: bool(got.get(k)) for k in ("claude", "codex", "opencode")}}


@router.get("/api/terminal/resumable")
def terminal_resumable(request: Request, project: str = Query(...), store: ViewStore = Depends(get_store)) -> dict[str, Any]:
    """The newest chats of a project that a terminal can resume (their tool
    and session are known) and that no open terminal holds now."""
    _guard(request)
    root = request.app.state.settings.data_root
    rows = [r for r in request.app.state.terminal_hub.listing(root, fresh_links=True)
            if termlib.role_of(r) != "server"]
    held = {r["agent_id"] for r in rows}
    live = {r["agent_id"] for r in rows if r["state"] not in ("ended", "shell")}
    out = []
    listed = memberships.listing(store, project)
    for a in store.agents():
        aid = str(a.get("agent_id") or "")
        tool = str(a.get("tool") or "") or hookshared.agent_tool_of(aid)
        if not listed.has(a.get("project"), aid) or is_helper(a) or aid in (live if tool == "codex" else held):
            continue
        if not termlib.resume_command(tool, str(a.get("session_ref") or "")):
            continue
        out.append({"agent_id": aid, "name": _name_of(a) or aid, "tool": tool,
                    "last_active": str(a.get("last_active") or a.get("created_date") or "")})
    out.sort(key=lambda x: x["last_active"], reverse=True)
    return {"chats": out[:RESUMABLE_MAX]}


@router.get("/api/terminal/project-agents")
def terminal_project_agents(request: Request, response: Response, project: str = Query(...),
                            store: ViewStore = Depends(get_store)) -> dict[str, Any]:
    """``{agents: [...]}``: every chat of the project for the window's
    «Agents» page — name, tool, resumable, last activity, the operator's
    turn times of the last two weeks (agentlist.project_agents)."""
    _private_read(request, response, "the project's chats")
    return {"agents": agentlist.project_agents(store, project), "days": agentlist.TIMES_DAYS}


@router.get("/api/terminal/project-agents/{agent_id}/preview")
def terminal_agent_preview(agent_id: str, request: Request, response: Response,
                           store: ViewStore = Depends(get_store)) -> dict[str, Any]:
    """``{first, last, more}``: the first and last messages of one chat,
    read from the ends of its chat.md only."""
    _private_read(request, response, "a chat's messages")
    if not any(str(a.get("agent_id") or "") == agent_id for a in store.agents()):
        raise not_found("agent", agent_id)
    return agentlist.preview(sessions.chat_path(store, agent_id))


def branch_command(tool: str, session_ref: str, cwd: str, family: str | None = None) -> str:
    """The command that opens a copy of a chat to go on from where it stands:
    Claude Code resumes the session into a new one (``--fork-session``),
    Codex forks it. "" for a tool that cannot or a chat with no session."""
    if not session_ref or not _SAFE_REF.match(session_ref):
        return ""
    if tool == "claude-code":
        run = f"claude -r {session_ref} --fork-session"
    elif tool == "codex":
        run = f"{termlib.codex_in_terminal()} fork {session_ref}"
    else:
        return ""
    if not cwd:
        return run
    family = family or termlib.command_family()
    if family == "powershell":
        return f"Set-Location -LiteralPath {termlib.ps_quote(cwd, literal=True)}; if ($?) {{ {run} }}"
    if family == "cmd":
        return f"cd /d {termlib.cmd_quote(cwd, literal=True)} && {run}"
    return f"cd {shlex.quote(cwd)} && {run}"


@router.get("/api/terminal/branch/{agent_id}")
def terminal_branch(agent_id: str, request: Request, store: ViewStore = Depends(get_store)) -> dict[str, Any]:
    """``{command, project, cwd, name}``: what the window types into a new
    terminal to branch this chat. 422 when its tool cannot branch."""
    _guard(request)
    a = next((x for x in store.agents() if str(x.get("agent_id") or "") == agent_id), None)
    if a is None:
        raise not_found("agent", agent_id)
    cmd = branch_command(str(a.get("tool") or ""), str(a.get("session_ref") or ""), str(a.get("cwd") or ""))
    if not cmd:
        raise HTTPException(status_code=422, detail="This chat cannot be branched: only Claude Code and Codex chats with a recorded session can.")
    return {"command": cmd, "project": str(a.get("project") or ""), "cwd": str(a.get("cwd") or ""), "name": _name_of(a) or agent_id}
