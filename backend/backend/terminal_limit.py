"""Read-only measurements and excerpts for Aqua's terminal limit panel."""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
import time as clock
from collections import defaultdict
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any

import psutil

from . import hookshared, request_profile, sessions, termlib
from .date_utils import format_yymm_dd, parse_yymm_dd
from .db import ViewStore

KINDS = (*hookshared.TERMINAL_AGENT_KINDS, "shell")
_PROGRAM_KINDS = {
    "claude": "claude",
    "codex": "codex",
    "opencode": "opencode",
    "cursor": "cursor",
    "agy": "antigravity",
    "antigravity": "antigravity",
}
_PROGRAM_RE = re.compile(r"\b(" + "|".join(_PROGRAM_KINDS) + r")(?:-code)?\b")
WEEK_SECONDS = 7 * 24 * 60 * 60
RUNNING_SECONDS = 10 * 60
EXCERPT_COUNT = 3
EXCERPT_CHARS = 800


def kind_of(row: dict[str, Any]) -> str:
    if kind := hookshared.agent_terminal_kind_of(str(row.get("agent_id") or "")):
        return kind
    for field in ("program", "command"):
        tool = _PROGRAM_RE.search(str(row.get(field) or ""))
        if tool:
            return _PROGRAM_KINDS[tool.group(1)]
    return "shell"


PS_TIMEOUT_S = 5


def _ps_parents() -> dict[int, int] | None:
    """pid → parent from one ``ps`` run, or None when it cannot be read.

    On Linux psutil builds the table in Python, one /proc file per process;
    each read gives up the GIL, and while another thread of the server runs
    Python (a view rebuild) every one of them waits to get it back. With 520
    processes that took 6.6 s instead of 16 ms, the whole of a slow terminal
    list. One child process waits for the GIL a few times instead.
    Windows reads the table in one C call (psutil 7.2.2: _pswindows.ppid_map
    = cext.ppid_map). macOS has no such call: psutil asks each process for
    its parent, one C call per process (__init__._ppid_map's fallback);
    whether that waits for the GIL like Linux is not measured, so macOS and
    Windows keep psutil.
    """
    try:
        child = subprocess.Popen(["ps", "-A", "-o", "pid=", "-o", "ppid="], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                                 encoding="ascii", errors="replace", env={**os.environ, "LC_ALL": "C"})
    except OSError:
        return None
    try:
        out, _ = child.communicate(timeout=PS_TIMEOUT_S)
    except subprocess.SubprocessError:
        child.kill()
        child.communicate()
        return None
    if child.returncode != 0:
        return None
    parents: dict[int, int] = {}
    for line in out.splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[0].isdecimal() and fields[1].isdecimal():
            parents[int(fields[0])] = int(fields[1])
    # Not the reader itself: it is gone by now.
    parents.pop(child.pid, None)
    return parents or None


@request_profile.terminal_stage("pid_walk")
def _process_parents(*, fallback: bool = True) -> dict[int, int]:
    # This is the snapshot used by psutil's own Process.children. On
    # Windows a call to Process.ppid would rescan the process table.
    snapshot = getattr(psutil, "_ppid_map", None)
    linux = sys.platform.startswith("linux")
    if (linux or snapshot is not None) and not fallback and (timing := request_profile.terminal_timings()) is not None:
        # One whole-table read per call, by ps or by psutil's snapshot.
        timing.full_map_attempts += 1
    if linux and (table := _ps_parents()) is not None:
        return table
    if snapshot is not None:
        try:
            return snapshot()
        except (psutil.Error, OSError):
            pass  # Use the public per-process reads if a snapshot fails.
    if not fallback:
        return {}
    parents = {}
    try:
        for process in psutil.process_iter():
            try:
                parents[process.pid] = process.ppid()
            except (psutil.Error, OSError):
                continue
    except (psutil.Error, OSError):
        return {}
    return parents


def child_index(parents: dict[int, int]) -> dict[int, list[int]]:
    children: dict[int, list[int]] = defaultdict(list)
    for pid, parent in parents.items():
        children[parent].append(pid)
    return children


class DisplayProcesses:
    """One lazy process table owned by a terminal display request."""

    def __init__(self) -> None:
        self._children: dict[int, list[int]] | None = None
        self._started_at = clock.time()

    @property
    def children(self) -> dict[int, list[int]]:
        if self._children is None:
            try:
                self._children = child_index(_process_parents(fallback=False))
            except Exception:  # noqa: BLE001 — an unreadable table cannot confirm a relationship
                self._children = {}
        return self._children

    def current(self, process: psutil.Process) -> bool:
        return process.create_time() <= self._started_at and process.is_running()

    def descendants(self, root: psutil.Process, *, recursive: bool, strict: bool = False) -> list[tuple[psutil.Process, ...]]:
        children = self.children
        if root.create_time() > self._started_at:
            return []
        result: list[tuple[psutil.Process, ...]] = []
        pending: list[tuple[psutil.Process, ...]] = [(root,)]
        seen = {root.pid}
        while pending:
            path = pending.pop()
            parent = path[-1]
            for pid in children.get(parent.pid, ()):
                if pid in seen:
                    continue
                seen.add(pid)
                try:
                    child = psutil.Process(pid)
                    if not parent.create_time() <= child.create_time() <= self._started_at:
                        if strict:
                            raise ValueError("process identity changed during the display snapshot")
                        continue
                except psutil.NoSuchProcess:
                    continue
                except (psutil.AccessDenied, OSError):
                    if strict:
                        raise
                    continue
                branch = (*path, child)
                result.append(branch)
                if recursive:
                    pending.append(branch)
        return result


def process_trees(roots: dict[str, int], parents: dict[int, int] | None = None) -> dict[str, list[int]]:
    """Each terminal's processes: its root pid and everything under it, from
    one process index (`parents`, when the caller has read it already).

    The trees never share a process. A walk stops at another terminal's root
    (a terminal started from inside another one belongs to itself, not to
    both), and two terminals that name the same root pid give it to the
    first. A root that is gone keeps itself: reading it then fails, and the
    caller counts it unmeasured."""
    if not roots:
        return {}
    children = child_index(parents if parents is not None else _process_parents())
    owner: dict[int, str] = {}
    for sid, pid in roots.items():
        if pid:
            owner.setdefault(pid, sid)
    trees: dict[str, list[int]] = {}
    for sid, root in roots.items():
        if not root or owner[root] != sid:
            trees[sid] = []
            continue
        tree: list[int] = []
        pending = [root]
        seen: set[int] = set()
        while pending:
            pid = pending.pop()
            if pid in seen:
                continue
            seen.add(pid)
            tree.append(pid)
            pending.extend(child for child in children.get(pid, ()) if child not in owner)
        trees[sid] = tree
    return trees


def tree_memory(trees: dict[str, list[int]]) -> dict[str, int | None]:
    """RSS summed over each tree, read now; None when no process of it could be read."""
    usage: dict[str, int | None] = {}
    for sid, tree in trees.items():
        total, measured = 0, False
        for pid in tree:
            try:
                total += psutil.Process(pid).memory_info().rss
                measured = True
            except (psutil.Error, OSError):
                continue
        usage[sid] = total if measured else None
    return usage


def terminal_roots(root: Path, rows: list[dict[str, Any]], plain_pids: dict[str, int]) -> dict[str, int]:
    """Terminal id → the pid its tree starts from: the tmux pane's shell, or
    the pid this server holds for a plain terminal (Windows, no tmux); 0 when
    neither is known."""
    panes = termlib.tmux_panes(root) if any(row.get("backend") == "tmux" for row in rows) else {}
    pids = {}
    for row in rows:
        sid = row["id"]
        pane_pid = str(panes.get(sid, {}).get("pid") or "")
        pids[sid] = int(pane_pid) if pane_pid.isdecimal() else plain_pids.get(sid, 0)
    return pids


def terminal_memory(
    root: Path, rows: list[dict[str, Any]], plain_pids: dict[str, int], parents: dict[int, int] | None = None,
) -> tuple[dict[str, Any], dict[str, int | None]]:
    usage = tree_memory(process_trees(terminal_roots(root, rows, plain_pids), parents))
    kinds = {kind: {"count": 0, "bytes": 0, "measured": 0} for kind in KINDS}
    for row in rows:
        rss = usage.get(row["id"])
        kind = kinds[kind_of(row)]
        kind["count"] += 1
        if rss is not None:
            kind["bytes"] += rss
            kind["measured"] += 1
    try:
        host = psutil.virtual_memory()
    except (psutil.Error, OSError):
        host = None
    return {"total": host.total if host else None, "available": host.available if host else None,
            "used": sum(kind["bytes"] for kind in kinds.values()), "kinds": kinds}, usage


def tree_cpu(trees: dict[str, list[int]], scan: dict[int, float] | None) -> dict[str, float | None]:
    """CPU summed over each tree from the monitor's last scan (no process
    read here). A process the scan did not see (started after it) adds
    nothing; one that ended since is no longer in any tree. None without a
    scan, and for a tree none of whose processes the scan saw (a tab opened
    since): its CPU is unknown, not 0."""
    if scan is None:
        return dict.fromkeys(trees)
    return {sid: round(sum(scan[pid] for pid in seen), 2) if (seen := [pid for pid in tree if pid in scan]) else None
            for sid, tree in trees.items()}


def reported_inputs(root: Path, ids: set[str]) -> dict[str, float]:
    """Recent operator typing reports also survive a server restart."""
    latest: dict[str, float] = {}
    if ids:
        for line in reversed(hookshared.tail_lines(root / termlib.FOLDER / termlib.TYPING)):
            columns = line.split(",", 2)
            if len(columns) < 3 or columns[1] not in ids or columns[1] in latest:
                continue
            try:
                latest[columns[1]] = datetime.fromisoformat(columns[0]).timestamp()
            except ValueError:
                continue
            if len(latest) == len(ids):
                break
    return latest


def recent_turns(store: ViewStore, agent_ids: set[str], now: float) -> dict[str, tuple[int, float]]:
    """Recent recorded operator turns per agent, with the timestamp of the last."""
    if not agent_ids:
        return {}
    start = datetime.fromtimestamp(now) - timedelta(days=8)
    # Session turns have minute precision. The inclusive week cutoff moves
    # past another possible turn only when its ceiling minute changes.
    key = store.view_mtime, frozenset(agent_ids), start.date(), math.ceil(now / 60)
    cached = store._terminal_recent_turns
    if cached and cached[0] == key:
        return cached[1]
    placeholders = ",".join("?" for _ in agent_ids)
    rows = store.query(
        f"SELECT agent_id, created_date, turns_json FROM sessions WHERE created_date >= ? AND agent_id IN ({placeholders})",  # noqa: S608
        (format_yymm_dd(start), *sorted(agent_ids)),
    )
    recent: dict[str, tuple[int, float]] = {}
    for row in rows:
        agent = str(row["agent_id"])
        count, latest = recent.get(agent, (0, 0.0))
        try:
            day = parse_yymm_dd(row["created_date"])
            turns = json.loads(row["turns_json"] or "[]")
            # The session builder splits at midnight and stores only HH:MM for each turn.
            stamps = [datetime.combine(day, time.fromisoformat(turn["at"])).timestamp()
                      for turn in turns if turn.get("user")]
        except (ValueError, KeyError, TypeError):
            continue
        count += sum(at >= now - WEEK_SECONDS for at in stamps)
        recent[agent] = count, max(latest, max(stamps, default=0.0))
    store._terminal_recent_turns = key, recent
    return recent


def excerpts(root: Path, store: ViewStore, row: dict[str, Any]) -> dict[str, Any]:
    sid = row["id"]
    agent = str(termlib.agent_links(root).get(sid, {}).get("agent_id") or row.get("agent_id") or "")
    if agent or kind_of(row) != "shell":
        path = sessions.chat_path(store, agent) if agent else None
        first, last = sessions.user_turn_edges(path, EXCERPT_COUNT) if path else ([], [])
        def shown(turns: list[sessions.Turn]) -> list[dict[str, str]]:
            return [{"at": t.at.isoformat(), "text": t.user_summary[:EXCERPT_CHARS]} for t in turns]
        return {"kind": "messages", "first": shown(first), "last": shown(last)}
    if row.get("backend") != "tmux":
        return {"kind": "lines", "first": [], "last": []}
    pos = termlib.pane_pos(root, sid)
    end = pos["history"] + pos["cursor"]

    def read(start: int, stop: int) -> list[dict[str, str]]:
        if start > stop:
            return []
        result = termlib.capture(root, sid, start, stop)
        return [{"text": line[:EXCERPT_CHARS]} for line in result["text"].split("\n") if line]

    return {"kind": "lines", "first": read(0, min(end, EXCERPT_COUNT - 1)),
            "last": read(max(EXCERPT_COUNT, end - EXCERPT_COUNT + 1), end)}
