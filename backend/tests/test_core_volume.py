"""The operator's volume through the served routes: 350 chats, 58 awake tabs and 2 500 tasks, beside a
folder a tenth of that size.

The terminal once said «Connection lost» for hours, and every cause had passed tests on five to ten
invented records. So each request here runs at both sizes, and its work is counted: files opened,
folders listed, paths looked at, process tables read, tmux asked, programs and SQLite connections started,
queries. What is judged is what one more chat costs, never how much one run did. The limits of the count
are in work_count.py. Red means that the work grows with the operator's data, or that the server does not
answer while its start's jobs run.

The tabs are real tmux sessions, each running a program called «claude» or «codex» that waits. The chats
are tied to them in every way the product does it (LINKS), an old chat to a tab that went to another or is
gone, and each has a breadcrumb, as the capture hook leaves them."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import shutil
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend import app_settings, chatstore, codexlimits, disk_catalogue, netcheck, rhythm, server, sysmon, tablink, termlib
from backend import gitwork, msgledger, stall, terminal_limit, timeauto, turntimes, usagelib
from backend.agent_roles import SETTING as TEAM_MODE
from backend.db import ViewStore
from backend.file_safety import STAMP_SETTLED_S
from backend.hookshared import PENDING_CAPTURE_DIR
from backend.routers import setup, terminal
from backend.server import create_app
from tests.conftest import need, own_tmux
from tests.test_bench_data import bench_data
from tests import work_count
from tests.work_count import Work, counted, inside, note

on_linux = pytest.mark.skipif(sys.platform != "linux", reason="the count of the process table reads /proc")

SMALL = {"chats": 35, "tabs": 6, "tasks": 250}
REAL = {"chats": 350, "tabs": 58, "tasks": 2_500}
#: Ends what would wait for good: a held job of the start. A request that waits for the job answers only then.
HOLD_S = 120.0

_SHAPE = bench_data.DEFAULT_SHAPE
_PROFILE = _SHAPE.profile
_CALLS = tuple(min(rows, 20) for rows in _PROFILE.usage_rows)
#: As many records as the operator has, each small: the count of records is what these requests may
#: not follow, and a folder of 48 MB is built in seconds.
LIGHT = replace(
    _SHAPE, commits=tuple(min(count, 20) for count in _SHAPE.commits),
    work_bytes=bench_data.pick(_SHAPE.work_bytes[:122], len(_SHAPE.work_bytes)),
    profile=replace(_PROFILE, turns=tuple(min(turns, 30) for turns in _PROFILE.turns), usage_rows=_CALLS,
                    chat_bytes=tuple(min(size, 12_000) for size in _PROFILE.chat_bytes), usage_bytes=260 * sum(_CALLS)))


@dataclass
class Ties:
    """How the chats of a folder are tied to its tabs, counted in its files."""
    live: int                         # chats that name a tab that is there, whoever has it now
    gone: int                         # chats found by a mark on the screen of a tab that is closed
    free: int                         # chats that lost their tab to one found on its screen
    marked: int                       # of the live ones, those found by a mark on the screen, their program running
    prompted: int                     # and those found by their prompt on it
    asking: int                       # tabs that ask for every chat found on a screen (MarkSnapshot.owners_of)

    @property
    def chats(self) -> int:
        return self.live + self.gone + self.free


@dataclass
class World:
    made: Any                         # bench_data's inventory
    client: TestClient

    @property
    def root(self) -> Path:
        return self.made.data

    @property
    def ties(self) -> Ties:
        tabs = {row["id"] for row in termlib.rows(self.root)}
        metas = [json.loads((chatstore.folder(self.root, project, agent) / "meta.json").read_text(encoding="utf-8"))
                 for agent, project in self.made.agents.items()]
        live = [meta for meta in metas if meta.get("terminal") in tabs]
        linked = {id(meta) for meta in metas if tablink.has_recorded_screen_link(meta)}
        # A chat of Codex is only believed in a tab when no other was found on its screen.
        asked_by = [meta for meta in live if meta["tool"] == "codex" or id(meta) in linked]
        by = [meta["terminal_by"] for meta in live if id(meta) in linked]
        gone = [meta for meta in metas if id(meta) in linked and meta["terminal"] not in tabs and meta["terminal_by"] == "mark"]
        ties = Ties(live=len(live), gone=len(gone), free=sum(not meta.get("terminal") for meta in metas),
                    marked=by.count("mark"), prompted=by.count("turn"), asking=len({meta["terminal"] for meta in asked_by}))
        # What the bounds are made of: every chat is one of these, and no kind is missing.
        assert ties.chats == len(metas) and min(vars(ties).values()) > 0, ties
        return ties

    @property
    def names(self) -> dict[str, str]:
        """What stands in a route's braces: the first chat, its project and its tab, there at both sizes."""
        return {"agent": self.made.agent, "project": self.made.agents[self.made.agent],
                "tab": termlib.rows(self.root)[0]["id"]}


def _breadcrumb(root: Path, index: int, agent: str, pid: int, **more: Any) -> None:
    """One chat's breadcrumb, written an hour ago. A folder that changed within the last seconds is read
    again on purpose (tablink._CRUMB_SETTLED_S; the last lines of test_breadcrumb_cache.py's
    test_new_replaced_and_removed_breadcrumbs_show_in_the_next_reading): without the ageing, a fresh
    fixture looks like growth."""
    crumb = root / ".sessions" / f"{index:012x}" / f"{agent}.json"
    crumb.parent.mkdir(parents=True)
    crumb.write_text(json.dumps({"agent_id": agent, "at": time.time(), "pids": [pid], **more}), encoding="utf-8")
    settled = time.time() - 3600
    for path in (crumb, crumb.parent):
        os.utime(path, (settled, settled))


#: How the chat of a tab is tied to it, one tab after the other, in the same shares at both sizes: Claude Code by
#: its hook; Codex, whose hooks run under one shared process, by a mark on the screen; Claude Code by a mark, in a
#: tab it moved to; Codex by its prompt read on the screen.
LINKS = (("claude-code", ""), ("codex", "mark"), ("claude-code", "mark"), ("codex", "turn"))
GONE = 2 ** 22                             # no process has so high a number


def _change(meta: Path, **fields: Any) -> dict[str, Any]:
    got = {**json.loads(meta.read_text(encoding="utf-8")), **fields}
    meta.write_text(json.dumps(got), encoding="utf-8")
    return got


def _link_by_screen(data: Path, meta: Path, tab: str, tool: str, by: str) -> None:
    """What a chat's mark, or its prompt, does when the server finds it on the screen of ``tab``."""
    program, now = _program_in(data, tab, tool), time.time()
    if by == "mark":
        _change(meta, tab_mark="0" * 64, tab_mark_at=now)
        token: Any = "0" * 64
    else:
        _change(meta, turns=[[1, now]])
        token = (1, now)
    assert tablink._change_owner(data, meta, token, tab, program, now, time.time, by=by) == tab


def _stand_ins(folder: Path) -> dict[str, str]:
    """For each tool the command of a program that waits, and that the product sees under the tool's name. It is this
    Python under another name, which it does not mind. ``sleep`` does where it is one program with many names
    (uutils, BusyBox): called «claude» it ends at once."""
    waits = folder / "waits.py"
    waits.write_text("import time\ntime.sleep(100_000)\n", encoding="utf-8")
    for name in ("claude", "codex"):
        (folder / name).symlink_to(sys.executable)
    return {tool: f"exec '{folder / name}' -I -S '{waits}'" for tool, name in (("claude-code", "claude"), ("codex", "codex"))}


def _open_tab(data: Path, tab: str, tool: str, command: str) -> None:
    """A tab with the tool's program in it. The pane of a program that ended stays, to be asked how it ended:
    without one the last session's end is the server's, and the next tab would fail in its place."""
    name = termlib.PREFIX + tab
    got = termlib.tmux(data, "new-session", "-d", "-s", name, command, ";", "set-option", "-w", "-t", name, "remain-on-exit", "on")
    assert got.returncode == 0, got.stderr
    _program_in(data, tab, tool)


def _program_in(data: Path, tab: str, tool: str) -> tuple[int, float]:
    """The program of the tab, once it is the one asked for: tmux answers while its shell still starts it."""
    until = time.monotonic() + HOLD_S
    while (program := tablink.tmux_program(data, tab, tool)) is None:
        shown = termlib.tmux_panes(data).get(tab)
        if shown and shown["dead"]:
            pane = termlib.PREFIX + tab
            ended = termlib.tmux(data, "display-message", "-p", "-t", pane, "#{pane_dead_status}").stdout.strip()
            said = termlib.tmux(data, "capture-pane", "-p", "-S", "-", "-t", pane).stdout.strip()
            raise AssertionError(f"{tool} ended in the tab {tab} with status {ended}: {said}")
        assert time.monotonic() < until, f"{tool} did not start in the tab {tab} in {HOLD_S:.0f} s: {shown}"
        time.sleep(0.05)
    return program


def _wake_tabs(made) -> None:
    """The generator's sleeping tabs, awake, and the chats' ties to them."""
    data, rows = made.data, termlib.rows(made.data)
    metas = {agent: chatstore.folder(data, project, agent) / "meta.json" for agent, project in made.agents.items()}
    tools = {agent: json.loads(meta.read_text(encoding="utf-8"))["tool"] for agent, meta in metas.items()}
    free = {tool: [agent for agent in made.agents if tools[agent] == tool] for tool in ("claude-code", "codex")}
    owners = [free[LINKS[slot % len(LINKS)][0]].pop(0) for slot in range(len(rows))]
    commands = _stand_ins(data.parent)
    for row, agent in zip(rows, owners, strict=True):
        _open_tab(data, row["id"], tools[agent], commands[tools[agent]])
    server, panes = termlib.tmux_server_pid(data), termlib.tmux_panes(data)
    assert len(panes) == len(rows)
    for row, agent in zip(rows, owners, strict=True):
        termlib.update(data, row["id"], {"asleep": False, "server": server, "agent_id": agent, "project": made.agents[agent]})
    old = [agent for agent in made.agents if agent not in owners]
    for index, agent in enumerate(old):
        if index % 3 == 1:                 # its tab was closed
            _change(metas[agent], terminal=f"tgone{index:05d}", terminal_by="mark", tab_program=[GONE + index, 1.0],
                    tab_mark="", terminal_mark_at=1.0, tab_mark_tries=0)
        else:                              # its tab went to another: one that comes by the screen takes it below
            _change(metas[agent], terminal=rows[index % len(rows)]["id"])
    for slot, (row, agent) in enumerate(zip(rows, owners, strict=True)):
        tool, by = LINKS[slot % len(LINKS)]
        _change(metas[agent], terminal="tgone" if (tool, by) == ("claude-code", "mark") else row["id"])
        if by:
            _link_by_screen(data, metas[agent], row["id"], tool, by)
    settled, tab_of = time.time() - 3600, dict(zip(owners, rows, strict=True))
    for index, (agent, meta) in enumerate(metas.items()):
        os.utime(meta, (settled, settled))
        # An old chat's processes are gone. The hooks of Codex run under its shared process, in no tab.
        here = agent in tab_of and tools[agent] != "codex"
        _breadcrumb(data, index, agent, int(panes[tab_of[agent]["id"]]["pid"]) if here else GONE + index,
                    shared_daemon=tools[agent] == "codex")


@pytest.fixture(scope="module")
def worlds(tmp_path_factory) -> Iterator[tuple[World, World]]:
    """The small and the real folder, each served; read only. Every tmux server is given up for closing
    before its first tab starts, and one failed close, of an app too, does not keep the others open."""
    if termlib.tmux_path() is None:
        need("tmux")
    with pytest.MonkeyPatch.context() as patch, ExitStack() as closing:
        # What the pages read of git and of the chats' rhythm is kept by module: the next file starts without it.
        closing.callback(gitwork.forget)
        closing.callback(rhythm.forget)
        patch.setenv("SHELL", "/bin/sh")
        patch.setenv("SP_EXAMPLES", "0")
        # A server clears or sets the ultra-log's marker at its start: not in this checkout.
        patch.setenv("SP_LOG_DIR", str(tmp_path_factory.mktemp("logs")))
        out: list[World] = []
        for size in (SMALL, REAL):
            made = bench_data.make_data(tmp_path_factory.mktemp("volume") / "w", **size, shape=LIGHT)
            closing.enter_context(own_tmux(made.data))
            _wake_tabs(made)
            app_settings.save(made.data, {"terminal.enabled": True, TEAM_MODE: False})
            client = closing.enter_context(TestClient(create_app(data_root=made.data, watch=False, run_monitor=False)))
            out.append(World(made, client))
        # A screen that changed within the last seconds is read again on purpose, by one tmux more.
        drawn = max(pane["activity"] for world in out for pane in termlib.tmux_panes(world.root).values())
        time.sleep(max(0.0, drawn + 1 + STAMP_SETTLED_S - time.time()))
        yield out[0], out[1]


@contextmanager
def _team_mode(worlds, on: bool) -> Iterator[None]:
    try:
        for world in worlds:
            app_settings.save(world.root, {TEAM_MODE: on})
        yield
    finally:
        for world in worlds:
            app_settings.save(world.root, {TEAM_MODE: False})


@contextmanager
def _watched(worlds) -> Iterator[None]:
    """Both servers with their file watcher, started as the served app starts it. What it asks for after a
    change is left out: here nothing changes, and a build would work beside the counted request."""
    with ExitStack() as stopping:
        for world in worlds:
            state = world.client.app.state
            for watcher in server._start_watchers(state.settings.data_root, state.store, lambda **_: None):
                stopping.callback(watcher.stop)
        yield


# ---------------------------------------------------------------------------
# One request's work, at both sizes
# ---------------------------------------------------------------------------


@dataclass
class Cost:
    opens: int                        # files of the data folder, without the states
    lists: int                        # folders of the data folder, without the spools
    chat_looks: int                   # looks at a chat's breadcrumb folder or its meta.json
    stats: int                        # looks at any other path of the data folder
    states: int                       # chats' status line files (usagelib.session_state)
    spools: int                       # chats' folders of waiting captures (stall._has_pending_spool)
    proc: int                         # files of /proc: a process looked at, or a whole table
    proc_looks: int                   # looks at a path of /proc: does this process still run
    tables: int                       # ``ps`` runs, each the whole process table
    tmux: int
    starts: int                       # every program, those two included
    queries: int
    rows: int                         # what the queries gave
    sqlite: int                       # connections opened


#: The app's own threads in these fixtures: the dots of the tabs, and the file watcher where a test starts
#: it. The start's jobs are off.
OWN_THREADS = ("sp-terminal-rhythm", "sp-watch")


def _cost(world: World, path: str, body: dict | None, patch: pytest.MonkeyPatch, *,
          check: Callable[[World, Any], None] | None = None, cold_links: bool = False) -> Cost:
    """What a warmed request costs, on its own path: the third of three. The server's own threads work
    beside it, and their work is not the request's. One of them, the dots of the tabs (rhythm.TabRhythm),
    reads the chats' logs and asks git the first time a tab list is asked for; counted in the whole
    process, that once made the tab list look as if it grew.

    Work that the request hands to a thread without its context is a stray, and red: a query, a connection,
    a program the server asks, a file or a look in the data folder, in /proc or in a repository. What a stray
    does elsewhere (in PATH, in the home folder) is not looked for."""
    fetch = ViewStore._fetch

    def fetched(*args, **kwargs):
        got = fetch(*args, **kwargs)
        note("query", str(len(got[1])))
        return got

    patch.setattr(world.client.app.state.store, "_fetch", fetched)
    # A poll reads by recency; every half a minute one looks at all chats (``cold_links``).
    patch.setattr(tablink.WatchedReads, "COLD_S", -math.inf if cold_links else math.inf)
    # Two answers are kept for a time and not until a change: what a week's turns were, until the minute ends, and
    # which messages wait, for some seconds. The three requests are one moment to them.
    recent_turns, now = terminal_limit.recent_turns, time.time()
    patch.setattr(terminal_limit, "recent_turns", lambda store, agents, _now: recent_turns(store, agents, now))
    patch.setattr(stall, "_WAITING_TTL_S", math.inf)
    route = path.format(**world.names)
    if body is not None:
        body = {key: value.format(**world.names) for key, value in body.items()}
    answers: list[Any] = []

    def ask() -> None:
        # A poll comes after these few seconds' caches have run out.
        patch.setattr(termlib, "_link_cache", (None, 0, {}))
        patch.setattr(termlib, "_link_recent_cache", (None, 0, {}))
        answer = world.client.get(route) if body is None else world.client.post(route, json=body)
        assert answer.status_code == 200, answer.text
        answers.append(answer.json())

    ask()
    ask()
    work = counted(ask, own=True)
    # Work that left the request's own path would count as none.
    # The test runner has threads too: only the server's kinds of work are looked for.
    places = (world.root, "/proc", *world.made.project_dirs.values())
    lost = {(who, kind) for who, kind, what in work.strays if not who.startswith(OWN_THREADS) and (
        kind in ("query", "sqlite") or any(inside(what, place) for place in places) or Path(what).name in ("ps", "tmux", "git"))}
    assert not lost, f"work of the request, or of a thread this test does not know, outside its path: {lost}"
    if check is not None:
        check(world, answers[-1])
    states = work.paths("open", world.root / usagelib.USAGE_DIR / usagelib.SESSIONS_DIR)
    spools = [folder for folder in work.paths("list", world.root) if Path(folder).name == PENDING_CAPTURE_DIR]
    rows = [int(count) for count in work.paths("query")]
    looks = work.paths("stat", world.root)
    crumbs = f"{world.root / '.sessions'}/"
    chat_looks = sum(look.startswith(crumbs) or Path(look).name == "meta.json" for look in looks)
    return Cost(
        opens=len(work.paths("open", world.root)) - len(states), lists=len(work.paths("list", world.root)) - len(spools),
        chat_looks=chat_looks, stats=len(looks) - chat_looks, states=len(states), spools=len(spools),
        proc=len(work.paths("open", "/proc")), proc_looks=len(work.paths("stat", "/proc")), tables=work.starts("ps"), tmux=work.starts("tmux"), starts=work.starts(),
        queries=len(rows), rows=sum(rows), sqlite=len(work.paths("sqlite")))


def _both(worlds, path: str, body: dict | None, patch, known: tuple[str, ...], **more) -> tuple[Cost, Cost]:
    """``known``: the work this request is known to do. Without a trace of it the counter is blind."""
    small, large = (_cost(world, path, body, patch, **more) for world in worlds)
    print(f"{path}\n  {SMALL['chats']} chats, {SMALL['tabs']} tabs: {small}\n  {REAL['chats']} chats, {REAL['tabs']} tabs: {large}")
    unseen = [name for name in known for cost in (small, large) if not getattr(cost, name)]
    assert not unseen, f"{path} did none of its known work, so the counter did not see it: {unseen}"
    return small, large


def _tabs_in(key: str) -> Callable[[World, Any], None]:
    def check(world: World, answer: Any) -> None:
        size = SMALL if len(world.made.agents) == SMALL["chats"] else REAL
        assert len(answer[key]) == size["tabs"]
    return check


def _of_project(world: World, owned: dict[str, str]) -> int:
    return list(owned.values()).count(world.names["project"])


def _in_project(world: World) -> int:
    return _of_project(world, world.made.agents)


def _team_in(world: World, answer: Any) -> None:
    assert len(answer["agents"]) == _in_project(world) and answer["sessions"]


#: The polls, the work each is known to do, and what its answer must hold. The last four answer from memory.
POLLS: dict[str, tuple[tuple[str, ...], Callable[[World, Any], None] | None]] = {
    "/api/terminal/tabs": (("opens", "chat_looks", "states", "tmux"), _tabs_in("tabs")),
    "/api/terminal/sessions": (("opens", "chat_looks", "spools", "tmux", "tables", "proc"), _tabs_in("sessions")),
    "/api/terminal/sessions?fresh=true": (("opens", "chat_looks", "spools", "tmux", "proc"), _tabs_in("sessions")),
    "/api/terminal/limit": (("opens", "chat_looks", "spools", "tmux", "tables", "proc"), _tabs_in("sessions")),
    "/api/terminal/usage": (("opens", "chat_looks", "spools", "tmux", "tables", "proc"), _tabs_in("sessions")),
    "/api/terminal/restore": (("opens", "chat_looks", "spools", "tmux", "proc"), None),
    "/api/terminal/state": (("opens", "tmux"), None),
    "/api/terminal/services": (("opens",), None),
    "/api/terminal/drafts": (("opens",), None),
    "/api/terminal/sessions/{tab}/excerpts": (("opens", "chat_looks", "tmux"), None),
    "/api/messages/waiting": (("opens", "sqlite"), None),
    "/api/sessions?agent_id={agent}": (("queries", "rows"), None),
    "/api/time/running": (("queries",), None),
    "/api/time/summary": (("queries",), None),
    "/api/usage/limits": (("opens",), None),
    "/api/terminal/groups": ((), None),
    "/api/agents/{agent}/membership": ((), None),
    "/api/agents/ping-status": ((), None),
    "/api/health": ((), None),
}
TEAM_READ = "/api/agentops/ops_read"
#: The polls of an open window that also run in team mode, with the body each sends.
TEAM_POLLS: dict[str, tuple[dict[str, str] | None, tuple[str, ...], Callable[[World, Any], None] | None]] = {
    "/api/terminal/tabs": (None, *POLLS["/api/terminal/tabs"]),
    "/api/terminal/sessions": (None, *POLLS["/api/terminal/sessions"]),
    TEAM_READ: ({"project": "{project}"}, ("chat_looks", "tmux"), _team_in),
}
MORE_CHATS, MORE_TABS = REAL["chats"] - SMALL["chats"], REAL["tabs"] - SMALL["tabs"]
#: The limits below are the work that one more chat, or one more tab, may add: the difference between the two
#: sizes, divided by the chats between them. A read of every chat is 1. A cache that ran out in one of the two
#: runs is a few files among 315 chats, and is not growth.
NOISE_A_CHAT = 0.02
def _every(ties: Ties) -> int:
    return 2 * ties.chats


def _named(ties: Ties) -> int:
    return ties.chats + ties.live + ties.gone


#: How often a request looks at the chats, by their ties. Every chat's breadcrumb folder is looked at once
#: (tablink.process_breadcrumbs). Its meta.json (termlib._scan_agent_links) is looked at by a request that is asked
#: for once. A poll leaves out the chats that name no tab, and the terminal list, which has just read tmux's panes,
#: those of a closed tab too. With the watcher a poll looks at none. The number is exact: one look more at any
#: kind of chat is red.
LOOKS: dict[str, Callable[[Ties], int]] = {
    "/api/terminal/tabs": _named, "/api/terminal/sessions": lambda ties: ties.chats + ties.live, TEAM_READ: _named,
    **dict.fromkeys(("/api/terminal/sessions?fresh=true", "/api/terminal/limit", "/api/terminal/usage",
                     "/api/terminal/restore", "/api/terminal/sessions/{tab}/excerpts"), _every),
}
#: A request about one chat may look at that one.
FEW_LOOKS = 5
#: What a list of live tabs may do for each tab, and nothing else may: the folder of its chat's waiting captures
#: (stall._has_pending_spool): cheap, so it was left per tab.
SPOOLS_A_TAB = 1
#: In the tab list only, and as cheap: the chat's status line file (usagelib.session_state).
STATES_A_TAB = 1


def _owner_reads(ties: Ties) -> dict[str, tuple[int, int]]:
    """What the two questions of tablink.MarkSnapshot read of /proc in one request: the files, and the looks. Each
    asks of every chat of its kind whether its program runs, and only then whether it is in this tab: the work
    grows with the tabs times those chats. That is today's rate and not wanted: when the product asks for the tab
    first, these fall, and the numbers here with them."""
    return {
        # A tab that has Codex, or a chat found on its screen, asks this of every chat found by a mark. A program
        # that runs is a look and two files, one that is gone a look; the chat of the tab itself is read once more.
        "owners_of": (ties.asking * 2 * ties.marked + ties.marked, ties.asking * (ties.marked + ties.gone)),
        # A tab whose chat was found by its prompt asks this of the others found so.
        "turn_owners_of": (ties.prompted * 2 * ties.prompted + ties.prompted, ties.prompted * ties.prompted),
    }


def _link_reads(ties: Ties) -> tuple[int, int]:
    """The files of /proc, and the looks, that a request needs to say which chat is in which tab: exact."""
    linked = ties.marked + ties.prompted
    # tablink.recorded_tab_holds proves each chat found on a screen twice, and reads its program. A tab that asks
    # and has no chat with a mark has its command read (tablink.occupant_from_breadcrumbs).
    each, command = (5 * linked, 2 * linked + ties.gone), ties.asking - ties.marked
    opens, looks = (sum(kind) for kind in zip(each, *_owner_reads(ties).values(), strict=True))
    return opens + command, looks + command


#: What a request may read of /proc besides, for each tab: its process, the program in front, their memory; the
#: files and the looks. A ceiling, since it hangs on the programs of the tabs: 1.5, 4.5 and 6.5 files were
#: measured. Reading the whole table for each tab was about 740.
PROC_A_TAB = {"/api/terminal/tabs": (2, 1), **dict.fromkeys(("/api/terminal/limit", "/api/terminal/usage"), (7, 1)),
              **dict.fromkeys(("/api/terminal/sessions", "/api/terminal/sessions?fresh=true", "/api/terminal/restore"), (5, 1))}


def _assert_proc(path: str, costs: tuple[Cost, Cost], ties: list[Ties]) -> None:
    """At each size: growth between the two would not show what both do too often."""
    wrong = []
    for cost, each, size in zip(costs, ties, (SMALL, REAL), strict=True):
        exact = _link_reads(each) if path in LOOKS else (0, 0)
        for name, links, a_tab in zip(("proc", "proc_looks"), exact, PROC_A_TAB.get(path, (0, 0)), strict=True):
            if not links <= getattr(cost, name) <= links + a_tab * size["tabs"]:
                wrong.append(f"{name} at {size['chats']} chats: {getattr(cost, name)}, not {links} and up to {a_tab} for each of {size['tabs']} tabs")
    assert not wrong, f"what {path} reads of /proc: {'; '.join(wrong)}"


def _grown(small: Cost, large: Cost, name: str) -> float:
    return (getattr(large, name) - getattr(small, name)) / MORE_CHATS


def _assert_flat(path: str, worlds, costs: tuple[Cost, Cost], *, looks: Callable[[Ties], int] | None = None) -> None:
    """``looks``: how often this request looks at the chats; without it at none, but for a few of its own."""
    small, large = costs
    ties = [world.ties for world in worlds]
    print(f"  ties: {ties}")
    lists_tabs = path in LOOKS
    a_tab = {"spools": SPOOLS_A_TAB if lists_tabs else 0, "states": STATES_A_TAB if path == "/api/terminal/tabs" else 0}
    allowed = {name: a_tab.get(name, 0) * MORE_TABS / MORE_CHATS + (NOISE_A_CHAT if name in ("opens", "lists", "stats") else 0)
               for name in vars(small) if name not in ("chat_looks", "proc", "proc_looks")}
    allowed["sqlite"] = 1 / MORE_CHATS       # one connection more is a cache that ran out
    grown = [f"{name}: {getattr(small, name)} -> {getattr(large, name)}, {_grown(small, large, name):.2f} for each chat more, not {limit:.2f}"
             for name, limit in allowed.items() if _grown(small, large, name) > limit]
    assert not grown, f"the work of {path} grows with the operator's chats and tabs: {'; '.join(grown)}"
    # Growth between the sizes would not show what both do too often.
    seen = [cost.chat_looks for cost in costs]
    if looks is None:
        assert max(seen) <= FEW_LOOKS, f"{path} looks at chats: {seen}"
    else:
        assert seen == [looks(each) for each in ties], f"the looks of {path} at the chats, for {ties}"
    _assert_proc(path, costs, ties)
    for cost, size in ((small, SMALL), (large, REAL)):
        assert cost.spools <= a_tab["spools"] * size["tabs"], f"{cost.spools} spool listings for {size['tabs']} tabs"
        assert cost.states <= a_tab["states"] * size["tabs"], f"{cost.states} status files read for {size['tabs']} tabs"


@on_linux
@pytest.mark.parametrize("path", POLLS)
def test_a_poll_costs_the_same_at_the_operators_volume(worlds, monkeypatch, path: str) -> None:
    """Red when a list of tabs reads the whole process table for each tab (43,000 files of /proc in place of a
    few hundred), or lists each chat's breadcrumb folder again."""
    monkeypatch.setattr(terminal, "PLAIN_POLL_CACHE_S", 0)      # each poll reads for itself
    known, check = POLLS[path]
    _assert_flat(path, worlds, _both(worlds, path, None, monkeypatch, known, check=check), looks=LOOKS.get(path))


@on_linux
def test_the_two_questions_about_a_tabs_owner_read_what_the_bound_says(worlds, monkeypatch) -> None:
    """The terms of the bound above, each counted apart in the function it is named after."""
    read: dict[str, Work] = {}
    for name in ("owners_of", "turn_owners_of"):
        def asked(self, *args, _real=getattr(tablink.MarkSnapshot, name), _name=name, **kwargs):
            answer: list[list[str]] = []
            read[_name].extend(counted(lambda: answer.append(_real(self, *args, **kwargs)), own=True))
            return answer[0]
        monkeypatch.setattr(tablink.MarkSnapshot, name, asked)
    for world in worlds:
        read.update(owners_of=Work(), turn_owners_of=Work())
        termlib.agent_links(world.root, fresh=True)
        got = {name: (len(work.paths("open", "/proc")), len(work.paths("stat", "/proc"))) for name, work in read.items()}
        print(f"{world.ties}: {got}")
        assert got == _owner_reads(world.ties)


@contextmanager
def _undelivered(worlds) -> Iterator[None]:
    """One message for each tab that no way has taken yet, among thousands that arrived."""
    ids = "SELECT id FROM messages ORDER BY rowid LIMIT ?"
    try:
        for world in worlds:
            with msgledger.transaction(world.root) as db:
                db.execute(f"UPDATE messages SET delivered_via='' WHERE id IN ({ids})", (len(termlib.rows(world.root)),))
        yield
    finally:
        for world in worlds:
            with msgledger.transaction(world.root) as db:
                db.execute("UPDATE messages SET delivered_via='hook' WHERE delivered_via=''")


@on_linux
def test_more_waiting_messages_are_read_at_once(worlds, monkeypatch) -> None:
    """Red with a file or a connection for each message that waits."""
    path = "/api/messages/waiting"
    with _undelivered(worlds):
        _assert_flat(path, worlds, _both(worlds, path, None, monkeypatch, POLLS[path][0], check=_tabs_in("messages")))


@on_linux
@pytest.mark.parametrize("path", ["/api/terminal/tabs", "/api/terminal/sessions"])
def test_the_half_minutes_look_at_every_chat_is_a_look_a_chat(worlds, monkeypatch, path: str) -> None:
    """The read that makes up for a lost event may look at each chat's meta.json and breadcrumb folder, and
    opens none that did not change."""
    monkeypatch.setattr(terminal, "PLAIN_POLL_CACHE_S", 0)
    known, check = POLLS[path]
    with _watched(worlds):
        costs = _both(worlds, path, None, monkeypatch, known, check=check, cold_links=True)
    _assert_flat(path, worlds, costs, looks=_every)


@on_linux
@pytest.mark.parametrize("path", TEAM_POLLS)
def test_a_poll_in_team_mode_costs_the_same_at_the_operators_volume(worlds, monkeypatch, path: str) -> None:
    """Red when the team's page opens each chat's meta.json: 700 files a poll."""
    monkeypatch.setattr(terminal, "PLAIN_POLL_CACHE_S", 0)
    body, known, check = TEAM_POLLS[path]
    with _team_mode(worlds, True):
        _assert_flat(path, worlds, _both(worlds, path, body, monkeypatch, known, check=check), looks=LOOKS[path])


@on_linux
@pytest.mark.parametrize("path, team", [
    ("/api/terminal/tabs", False), ("/api/terminal/sessions", False),
    ("/api/terminal/tabs", True), ("/api/terminal/sessions", True), (TEAM_READ, True),
])
def test_while_the_watcher_runs_a_poll_looks_at_no_chat_that_did_not_change(worlds, monkeypatch, path: str, team: bool) -> None:
    """How the operator's server runs: its file watcher tells which chat changed. Beside a busy thread each look
    waits for the interpreter, so a look a chat is seconds of a frozen window. Red with one look a chat."""
    monkeypatch.setattr(terminal, "PLAIN_POLL_CACHE_S", 0)
    body, known, check = TEAM_POLLS[path]
    # The settings are written before the watcher begins: it has nothing to report.
    with _team_mode(worlds, team), _watched(worlds):
        small, large = _both(worlds, path, body, monkeypatch, tuple(name for name in known if name != "chat_looks"), check=check)
    assert (small.chat_looks, large.chat_looks) == (0, 0), "an idle poll looks at chats the watcher did not report"
    _assert_flat(path, worlds, (small, large), looks=lambda ties: 0)


@on_linux
def test_the_servers_own_work_is_not_counted_as_the_requests(worlds, monkeypatch) -> None:
    """The dots of the tabs are read again, from nothing, while the tab list is being answered."""
    world, path = worlds[0], "/api/terminal/tabs"
    alone = _cost(world, path, None, monkeypatch)
    assert alone.states == SMALL["tabs"] and alone.tmux, "the count did not see the request"
    for_tabs = rhythm.TabRhythm.for_tabs

    def meanwhile(self, store, subjects):
        rhythm.forget()
        batch = {(tab, "", ""): subject for tab, subject in subjects.items()}
        beside = threading.Thread(target=self._calculate, args=(store, batch), name="sp-terminal-rhythm")
        beside.start()
        beside.join()
        return for_tabs(self, store, subjects)

    monkeypatch.setattr(rhythm.TabRhythm, "for_tabs", meanwhile)
    assert _cost(world, path, None, monkeypatch) == alone
    everything = counted(lambda: world.client.get(path)).paths("open", world.root)
    assert len(everything) > alone.opens + alone.states, "the dots were not read beside the request"


@on_linux
@pytest.mark.parametrize("which, size", list(enumerate((SMALL, REAL))), ids=["small", "real"])
def test_one_refresh_of_the_dots_reads_nothing_that_did_not_change(worlds, which: int, size: dict[str, int]) -> None:
    """The thread that a tab list wakes every five seconds, for all tabs at once: with no new message and no
    new commit it opens no file of a chat and starts no git."""
    world = worlds[which]
    store = world.client.app.state.store
    dots = rhythm.TabRhythm(store)
    wanted = {str(row["agent_id"]) for row in termlib.rows(world.root)}
    batch = {(str(agent["agent_id"]), "", ""): (agent, set()) for agent in store.agents() if agent["agent_id"] in wanted}
    assert len(batch) == size["tabs"]
    got: list = []

    def refresh() -> None:
        got.append(dots._calculate(store, batch))

    rhythm.forget()
    first, again = counted(refresh, own=True), counted(refresh, own=True)
    values, failed = got[1]
    assert len(values) == size["tabs"] and not failed
    files, looks = again.paths("open", world.root), again.paths("stat", world.root)
    print(f"dots, {size['tabs']} tabs: first {len(first.paths('open', world.root))} files, {first.starts()} programs; "
          f"again {len(files)} files, {again.starts()} programs, {len(looks)} looks")
    assert len(first.paths("open", world.root)) >= size["tabs"], "the count did not see the first read"
    assert not files and not again.starts()
    # Five a tab: a chat's four files (rhythm._version) and one more.
    assert size["tabs"] <= len(looks) <= 6 * size["tabs"]


@pytest.mark.parametrize("chats", [SMALL["chats"], REAL["chats"]])
def test_breadcrumbs_that_did_not_change_are_not_listed_again(tmp_path: Path, chats: int) -> None:
    """The walk under the polls above, on every system. Red with one listing a chat."""
    for index in range(chats):
        _breadcrumb(tmp_path, index, f"chat-{index}", 2 ** 22 + index)
    read: list[list] = []
    first, listed = (counted(lambda: read.append(tablink.process_breadcrumbs(tmp_path))).paths("list", tmp_path) for _ in range(2))
    assert read[0] == read[1] and len(read[0]) == chats
    assert len(first) == 1 + chats, "the count did not see the first reading"
    # Windows does not promise a folder's time for a replaced file: there each folder is listed, once.
    assert len(listed) <= 1 + (0 if os.name == "posix" else chats)


@on_linux
def test_a_tab_whose_program_ends_at_once_says_how_it_ended(tmp_path: Path) -> None:
    """And not the next tab, with tmux's «server exited unexpectedly»."""
    if termlib.tmux_path() is None:
        need("tmux")
    refuses = tmp_path / "claude"
    refuses.write_text("#!/bin/sh\necho \"unknown program '${0##*/}'\"\nexit 3\n", encoding="utf-8")
    refuses.chmod(0o755)
    data, good = tmp_path / "data", tmp_path / "good"
    good.mkdir()
    with own_tmux(data):
        with pytest.raises(AssertionError, match="claude-code ended in the tab one with status 3: unknown program 'claude'"):
            _open_tab(data, "one", "claude-code", f"exec '{refuses}'")
        for tool, command in _stand_ins(good).items():
            _open_tab(data, tool, tool, command)


def test_the_root_is_a_folder_too() -> None:
    assert Work([("open", "/etc/one"), ("open", "beside"), ("open", "")]).paths("open", "/") == ["/etc/one"]


@pytest.mark.parametrize("path, there", [("/proc", True), ("/proc/1/stat", True), ("/processes", False), ("", False)])
def test_a_folder_ends_at_its_name(path: str, there: bool) -> None:
    assert inside(path, "/proc") is there and inside(path, "/proc/") is there
    assert not inside(path, "")


def test_the_work_of_an_inner_count_is_the_outer_ones_too() -> None:
    inner: list[Work] = []

    def run() -> None:
        note("open", "before")
        inner.append(counted(lambda: note("open", "within"), own=True))
        note("open", "after")
    outer = counted(run, own=True)
    assert [what for _, what in outer] == ["before", "within", "after"] and not outer.strays
    assert list(inner[0]) == [("open", "within")] and not inner[0].strays


def test_a_count_within_a_function_leaves_out_the_loops_it_begins() -> None:
    """As a server's start does: the task has the context of the start, and works while the start still runs."""
    async def loop_of_the_server() -> None:
        note("open", "by the loop")
        await asyncio.to_thread(note, "open", "by its thread")

    async def start() -> None:
        note("open", "by the start")
        await asyncio.create_task(loop_of_the_server())

    by_place = counted(lambda: asyncio.run(start()), within=(start,))
    by_context = counted(lambda: asyncio.run(start()), own=True)
    mine = [what for work in (by_place, by_context) for _, what in work if what.startswith("by ")]
    assert mine == ["by the start", "by the start", "by the loop", "by its thread"] and len(by_place.threads) == 1


def test_a_count_within_a_function_has_what_is_written_inside_it_and_with_own_no_other_threads() -> None:
    def work() -> None:
        def inner() -> None:
            note("open", threading.current_thread().name)
        inners.append(inner)
        inner()

    def run() -> None:
        work()
        beside = threading.Thread(target=work, name="beside")
        beside.start()
        beside.join()
        inners[0]()                      # after work() has returned, as an app's start is after create_app()

    inners: list[Callable[[], None]] = []
    here = threading.current_thread().name
    assert [what for _, what in counted(run, within=(work,))] == [here, "beside", here]
    mine = counted(run, own=True, within=(work,))
    assert [what for _, what in mine] == [here, here] and mine.strays == [("beside", "open", "beside")]


def test_a_count_keeps_its_looks_when_another_ends_meanwhile(monkeypatch) -> None:
    """The other count has just found itself the last, and puts the real functions back."""
    other_began, began = threading.Event(), threading.Event()

    class Looks(dict[str, Any]):
        def items(self):
            other_began.set()
            began.wait(0.5)              # with a lock around the end nobody begins now
            return super().items()

    first = Work()
    work_count._begin(first)
    monkeypatch.setattr(work_count, "_LOOKS", Looks(work_count._LOOKS))
    end = threading.Thread(target=work_count._end, args=(first,))
    end.start()
    assert other_began.wait(HOLD_S)
    second = Work()
    work_count._begin(second)
    began.set()
    end.join()
    try:
        os.stat(__file__)
    finally:
        monkeypatch.undo()
        work_count._end(second)
    assert ("stat", __file__) in second and os.stat is work_count._LOOKS["stat"]


@pytest.mark.parametrize("path, under", [
    ("/data/chats/one", "/data/"), ("/data/chats/one", "/data"), ("C:\\data\\chats\\one", "C:\\data"),
    ("C:\\data/chats/one", "C:\\data\\"),
], ids=["trailing slash", "plain", "backslashes", "both"])
def test_the_count_finds_a_path_under_its_folder_with_either_separator(path: str, under: str) -> None:
    beside = under.rstrip("/\\") + "-old/chats/one"
    assert Work([("open", path), ("open", beside)]).paths("open", under) == [path]


@pytest.mark.parametrize("event, args, seen", [
    ("open", (b"/data/one", "r", 0), [("open", "/data/one")]), ("open", (Path("/data/one"), "r", 0), [("open", str(Path("/data/one")))]),
    ("open", (), []), ("open", (7, "r", 0), []), ("os.listdir", (None,), []),
    ("subprocess.Popen", (None, '"C:\\Program Files\\git.exe" log', None, None), [("start", "C:\\Program Files\\git.exe")]),
    ("subprocess.Popen", (None, "git log", None, None), [("start", "git")]),
    ("subprocess.Popen", ("/usr/bin/git", ["git", "log"], None, None), [("start", "/usr/bin/git")]),
], ids=["bytes", "path", "no arguments", "a file's number", "the working folder", "Windows, quoted", "Windows", "a program's path"])
def test_the_count_takes_every_form_of_a_name(event: str, args: tuple, seen: list[tuple[str, str]]) -> None:
    work = counted(lambda: work_count._seen(event, args), own=True)      # another thread may work meanwhile
    assert list(work) == seen
    if event == "subprocess.Popen":
        assert work.starts("git") == work.starts() == 1 and not work.starts("gi")


# ---------------------------------------------------------------------------
# The pages
# ---------------------------------------------------------------------------

FOLDER_RATIO = REAL["chats"] // SMALL["chats"]


def _rows_in(key: str, count: Callable[[World], int]) -> Callable[[World, Any], None]:
    def check(world: World, answer: Any) -> None:
        assert len(answer[key]) == count(world)
    return check


def _project_tasks(world: World) -> int:
    return min(2_000, _of_project(world, world.made.tasks))


_ASKS = ("queries",)
#: The pages' requests, the work each is known to do, and what its answer must hold.
PAGES: dict[str, tuple[tuple[str, ...], Callable[[World, Any], None] | None]] = {
    # the board
    "/api/boards": (("opens",), None),
    "/api/tasks?project={project}&limit=2000": (("queries", "rows"), _rows_in("tasks", _project_tasks)),
    "/api/tasks/lanes?project={project}": (("opens",), None),
    "/api/tasks/mentions/summary?project={project}": (("queries", "rows"), None),
    "/api/tasks/status-since?project={project}": (("queries", "rows"), None),
    "/api/tasks/notes/summary?project={project}": (_ASKS, None),
    "/api/tasks/evidence/summary?project={project}": (_ASKS, None),
    "/api/tasks/links?project={project}": (_ASKS, None),
    # the chats
    "/api/snapshot": (("queries", "rows", "opens"), None),
    "/api/sessions?limit=100": (("queries", "rows"), _rows_in("sessions", lambda world: min(100, len(world.made.agents)))),
    # the agents
    "/api/agents/profiles?project={project}": (("queries", "rows"), _rows_in("profiles", _in_project)),
    "/api/agents/links?project={project}": (_ASKS, None),
    "/api/agents/groups?project={project}": ((), None),
    "/api/agents/{agent}/profile": (("queries", "rows"), None),
    "/api/agent/{agent}": (("queries", "opens"), None),
    # the project
    "/api/project/{project}": (("queries", "rows"), None),
    "/api/projects/folders": (("opens",), None),
    "/api/tasks/timeline?project={project}&window=7d&limit=0": (("queries", "rows"), None),
    "/api/tasks/mentions/by-agent?project={project}": (("queries", "rows"), None),
    "/api/time-entries?project={project}&limit=1000": (_ASKS, None),
}


@on_linux
@pytest.mark.parametrize("path", PAGES)
def test_a_page_asks_the_same_of_the_disk_and_the_store_at_the_operators_volume(worlds, monkeypatch, path: str) -> None:
    known, check = PAGES[path]
    small, large = _both(worlds, path, None, monkeypatch, known, check=check)
    assert _grown(small, large, "opens") <= NOISE_A_CHAT and _grown(small, large, "lists") <= NOISE_A_CHAT
    # The agents' list looks once at each chat of the project; the others at none.
    looks = (_in_project(worlds[1]) - _in_project(worlds[0])) / MORE_CHATS if path.startswith("/api/agents/profiles") else 0
    assert _grown(small, large, "chat_looks") + _grown(small, large, "stats") <= looks + NOISE_A_CHAT
    assert large.sqlite <= small.sqlite + 1
    assert large.queries <= small.queries + 1
    assert {(cost.starts, cost.proc, cost.states, cost.spools) for cost in (small, large)} == {(0, 0, 0, 0)}
    # A list is as long as the folder has records for it: ten times, never chats times tasks.
    assert large.rows <= small.rows * FOLDER_RATIO * 1.15 + 20


# ---------------------------------------------------------------------------
# A restart
# ---------------------------------------------------------------------------

class _Off:
    """A part of the served app that reads this machine or the network."""
    def __init__(self, *args, **kwargs) -> None: ...
    def start(self) -> None: ...
    def stop(self) -> None: ...


def test_a_held_job_stops_its_own_thread_and_no_other(monkeypatch) -> None:
    class Job:
        done: list[str] = []

        def step(self) -> None:
            self.done.append(threading.current_thread().name)

    monkeypatch.setitem(globals(), "HOLD_S", 2.0)
    late = threading.Event()
    left_over = threading.Thread(target=lambda: late.wait() and Job().step(), name="the job")
    left_over.start()                    # an earlier server's, still on its way
    with _Held(monkeypatch) as held:
        held.hold("the job", Job, "step")
        Job().step()
        late.set()
        left_over.join()
        assert (held.reached, held.gave_up, Job.done) == (set(), [], [threading.current_thread().name, "the job"])
        job = threading.Thread(target=Job().step, name="the job")
        job.start()
        held.wait()
        assert held.reached == {"step"} and len(Job.done) == 2
    job.join()
    assert len(Job.done) == 3


def test_the_threads_and_the_history_of_a_start_end_with_it(tmp_path: Path) -> None:
    ended: list[str] = []
    with _the_start_ends_here():
        gitwork.keep_history_on_disk(tmp_path)
        threading.Thread(target=lambda: (time.sleep(0.3), ended.append("warm")), name="sp-catalogue-warm", daemon=True).start()
    assert ended == ["warm"] and gitwork._history_disk is None


#: The threads a start leaves to go on by themselves; a server's stop waits for some of them, and not for long.
START_THREADS = ("sp-start-", "sp-catalogue")


@contextmanager
def _the_start_ends_here() -> Iterator[None]:
    """The threads of a server's start end with the block, and what the start tells gitwork is forgotten: another
    server, or the next test, meets neither. The jobs held inside must be let go before."""
    before = set(threading.enumerate())
    try:
        yield
    finally:
        until = time.monotonic() + HOLD_S
        started = [thread for thread in threading.enumerate() if thread not in before and thread.name.startswith(START_THREADS)]
        for thread in started:
            thread.join(max(0.0, until - time.monotonic()))
        gitwork.forget()
        left = [thread.name for thread in started if thread.is_alive()]
        assert not left, f"threads of the server's start still run {HOLD_S:.0f} s after its stop: {left}"


def _before_a_restart(world: World, data: Path) -> Any:
    """The folder of a server that ran and was stopped: a copy of ``world``'s, with its catalogue on disk."""
    shutil.copytree(world.root, data, ignore=shutil.ignore_patterns("*.lock"))
    with _the_start_ends_here(), TestClient(create_app(data_root=data, run_monitor=False)) as before:
        assert before.get("/api/health").status_code == 200
    assert disk_catalogue.pointed(data) is not None
    return replace(world.made, data=data)


@contextmanager
def _started(data: Path) -> Iterator[tuple[TestClient, Work]]:
    """The server started on ``data``, and the work its first answer waited for: what is done under the making of
    the app and under its start, which is written inside create_app. Its loops and threads are in the strays. So
    would be a read of another module that the start hands to a pool and waits for: that growth is not seen here.
    Today the start awaits nothing before it is ready."""
    clients: list[TestClient] = []
    work = counted(lambda: clients.append(TestClient(create_app(data_root=data)).__enter__()),
                   within=(create_app,))
    try:
        assert clients[0].portal is not None
        waited_for = {threading.get_ident(), clients[0].portal.call(threading.get_ident)}
        assert work.threads == waited_for, "the start's work is not that of the caller and of the server's loop alone"
        yield clients[0], work
    finally:
        clients[0].__exit__(None, None, None)


def _start_opens(work: Work, data: Path) -> dict[str, int]:
    opened = work.paths("open", data)
    chats = sum(Path(path).name == "meta.json" for path in opened)
    tasks = len(work.paths("open", data / "task_details"))
    return {"meta.json": chats, "task_details": tasks, "other files": len(opened) - chats - tasks}


class _Held:
    """Jobs of the start that stand still inside their work until ``release``, holding what they hold there."""

    def __init__(self, patch: pytest.MonkeyPatch) -> None:
        self.release, self.jobs = threading.Event(), {}
        self.reached: set[str] = set()
        self.gave_up: list[str] = []
        #: What went wrong in a thread, uncaught or logged: some jobs catch their own errors.
        self.failures: dict[threading.Thread | None, tuple[float, BaseException | None]] = {}
        self.patch = patch
        patch.setattr(threading, "excepthook", lambda ended: self._failed(ended.thread, ended.exc_value))
        self.log = logging.Handler(logging.ERROR)
        self.log.emit = lambda record: record.exc_info and self._failed(  # type: ignore[method-assign]
            threading.current_thread(), record.exc_info[1])
        # The servers stopped before this one may still end theirs, under the same names.
        self.earlier = set(threading.enumerate())

    def _failed(self, thread: threading.Thread | None, error: BaseException | None) -> None:
        self.failures.setdefault(thread, (time.monotonic(), error))

    def __enter__(self) -> _Held:
        logging.getLogger().addHandler(self.log)
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release.set()
        logging.getLogger().removeHandler(self.log)

    def hold(self, thread: str, owner: Any, name: str) -> None:
        """``owner.name`` stands still in the server's ``thread``, whose job calls it, and in no other: not in
        one of the same name that an earlier server left."""
        real, self.jobs[name] = getattr(owner, name), thread

        def held(*args, **kwargs):
            here = threading.current_thread()
            if here.name == thread and here not in self.earlier and not self.release.is_set():
                self.reached.add(name)
                if not self.release.wait(HOLD_S):
                    self.gave_up.append(name)
            return real(*args, **kwargs)
        self.patch.setattr(owner, name, held)

    def wait(self) -> None:
        """Until every job stands still. One that failed or whose thread ended before that is told at once,
        with its own error."""
        began = time.monotonic()
        while missing := self.jobs.keys() - self.reached:
            failed = {thread.name: error for thread, error in self.failures.copy().items() if thread and thread not in self.earlier}
            alive = {thread.name for thread in set(threading.enumerate()) - self.earlier}
            for name in sorted(missing):
                if (thread := self.jobs[name]) in failed or thread not in alive and name not in self.reached:
                    at, error = failed.get(thread, (time.monotonic(), None))
                    raise AssertionError(f"{name} never began: {thread} failed or ended {time.monotonic() - at:.2f} s ago") from error
            assert time.monotonic() - began < HOLD_S, f"{missing} never began"
            time.sleep(0.02)


@on_linux
def test_a_restarted_server_answers_while_its_start_jobs_run(worlds, tmp_path: Path, monkeypatch) -> None:
    """Three jobs of the start stand still in the middle: the build of every chat with the build's lock, the walk
    of the repositories with each of them reserved, and the timing of an old chat with the gate of background
    writes. The operator's window, a terminal, the list of chats and a task wait for none of them. What the start
    itself opens is compared with the same start on the small folder."""
    for part, name in ((sysmon, "Monitor"), (codexlimits, "Poller")):
        monkeypatch.setattr(part, name, _Off)
    monkeypatch.setattr(timeauto, "of", _Off)
    monkeypatch.setattr(setup, "ensure_statuslines", lambda root: [])
    monkeypatch.setattr(netcheck, "loop", lambda *args: None)
    monkeypatch.setattr(server, "_when_quiet", lambda stop: not stop.is_set())
    monkeypatch.setattr(disk_catalogue, "WARM_DELAY_S", 0.0)
    few = _before_a_restart(worlds[0], tmp_path / "few" / "data")
    with own_tmux(few.data), _the_start_ends_here(), _started(few.data) as (client, work):
        assert client.get("/api/health").status_code == 200
    small = _start_opens(work, few.data)
    made = _before_a_restart(worlds[1], tmp_path / "data")

    names, answered = worlds[1].names, []
    # An answer of the first chat to be timed from its transcript, in a home of this test's own.
    home = tmp_path / "home"
    transcripts = home / ".claude" / "projects" / "old"
    transcripts.mkdir(parents=True)
    meta = json.loads((chatstore.folder(made.data, names["project"], names["agent"]) / "meta.json").read_text(encoding="utf-8"))
    (transcripts / f"{meta['session_ref']}.jsonl").write_text(json.dumps({"type": "user"}) + "\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    # As a first start on these repositories: no history of theirs is kept, and a request finds them reserved.
    shutil.rmtree(disk_catalogue.folder(made.data) / "git-history", ignore_errors=True)
    with own_tmux(made.data), _the_start_ends_here(), _Held(monkeypatch) as held:
        held.hold("sp-catalogue-warm", ViewStore, "_derive")
        held.hold("sp-start-warm", gitwork, "_warm_history")
        held.hold("sp-start-backfill", turntimes, "_backfill_chat")
        termlib.tmux(made.data, "new-session", "-d", "-s", termlib.PREFIX + names["tab"], "exec cat").check_returncode()
        termlib.update(made.data, names["tab"], {"server": termlib.tmux_server_pid(made.data)})
        with _started(made.data) as (client, work), ExitStack() as closing:
            closing.callback(held.release.set)        # before the server is closed: its stop waits for the held jobs
            held.wait()
            # Each job stands where it holds what a request could wait for.
            state = client.app.state  # type: ignore[attr-defined]
            taken = {"the build's lock": state.store.source_files_lock.locked(), "the repositories": bool(gitwork._warming_logs),
                     "the gate of background writes": state.data_root_swap_lock.locked()}
            assert all(taken.values()), f"a start job was held before it took what it holds: {taken}"
            if client.get("/api/health").status_code == 200:
                answered.append("health")
            if len(client.get("/api/terminal/tabs").json()["tabs"]) == REAL["tabs"]:
                answered.append("tabs")
            token = client.get("/api/terminal/state").json()["token"]
            with client.websocket_connect(f"/ws/terminal/{names['tab']}?token={token}&cols=80&rows=24") as screen:
                if screen.receive_bytes():
                    answered.append("terminal")
            # The list tells of each chat's commits, or that the server has not read them yet.
            chats = client.get("/api/sessions?limit=100").json()
            if len(chats["sessions"]) == 100 and chats.get("git_pending"):
                answered.append("chats")
            task = client.post("/api/tasks", json={
                "project": names["project"], "title": "Written during the start", "status": "todo", "agent_id": "operator",
                "created_date": "2401-15", "created_time": "12:00"})
            if task.status_code == 201 and "Written during the start" in (made.data / "tasks.csv").read_text(encoding="utf-8"):
                answered.append("task")
            assert not held.gave_up, f"answered only after {held.gave_up} ended: {answered}"
            assert answered == ["health", "tabs", "terminal", "chats", "task"]
    opened = [*work.paths("open"), *(what for _, kind, what in work.strays if kind == "open")]
    assert not [path for path in opened if path.startswith(str(made.data)) and path.endswith("chat.md")], "a start with nothing changed reads the chats again"
    large = _start_opens(work, made.data)
    print(f"opened by the start: {SMALL['chats']} chats {small}; {REAL['chats']} chats {large}")
    assert min(small.values()) > 0, f"the count did not see the start: {small}"
    # Today a start reads each chat's meta.json once (db._load_agents) and each task's document once
    # (turns.migrate_task_docs, which looks for documents in an old form at every start). That is growth, and not
    # wanted: these two are ceilings, and when the product stops reading so, they go to zero.
    assert large["meta.json"] - small["meta.json"] <= MORE_CHATS, "a start opens a chat's meta.json more than once"
    assert large["task_details"] - small["task_details"] <= REAL["tasks"] - SMALL["tasks"], "a start opens a task's document more than once"
    assert large["other files"] - small["other files"] <= NOISE_A_CHAT * MORE_CHATS, "a start opens more files with more chats"
