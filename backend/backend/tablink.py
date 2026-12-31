"""A chat is linked to its tab by a mark on the tab's screen (tk_d7f5c7e3).

The older proofs look at processes: the tab's shell is an ancestor of the
hook, or the program in the tab holds the chat's lock. A tool that moves its
work into one shared process (Codex 0.170 and later) breaks them all: the
hook runs under the shared process, which the FIRST tab started, and no
program in a tab holds a lock. The screen does not move: the program in the
tab is the one process that is certainly in that tab.

So the prompt hook of a chat that has no tab prints one line with a one-time
mark (``hookshared.tab_mark_line``) and keeps the mark's print and the time
in the chat's meta. The tool draws the line in the tab the chat is in. This
module, told that the meta changed, reads the screens of the live tabs with
that tool in the foreground and accepts the mark only when all of this holds:

- it stands in the tool's hook line (``hookshared.tab_marks_on``),
- on the screen of exactly one tab,
- its print is the one in the meta, not older than ``TAB_MARK_S`` seconds,
- it was not used: accepting or refusing it removes the print from the meta,
- the program now in that tab is one process, the same before and after its
  screen was read, and was started before the mark was made,
- and the tab does not already name a chat proved in it, for this run of the
  program, by a later prompt: the order is the prompts', by the time the
  hook made each mark, not the order the looks happen to come in.

Who a tab names is changed under one lock for all tabs (``tablink.lock``
beside the list of terminals), taken before any chat's meta lock, and the
change is all or nothing: the locks of every meta it touches are taken
before the first write, the chats the tab named lose it first and the new
one gets it last. One snapshot of all the screens decides, and the mark
must be on one screen of that snapshot.

The link is the program's that drew the mark: its process is recorded
(``tab_program``) and the link holds while that process runs — a tab whose
program quit, or was started again, names nobody until the next mark.

Then the chat's meta gets ``terminal`` — the field every reader of the link
reads — with ``terminal_by: "mark"`` and the time; a chat the tab named
before loses it. In every other case nothing is written about a tab, and
the next turn prints a new mark.

Nothing here is on the path of a keystroke: a screen is read only after a
chat's meta changed with a mark waiting in it, for a few seconds at most.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
import time
from collections import deque
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

from . import chatstore, hookshared, msgledger
from .file_safety import atomic_write_json

log = logging.getLogger("backend.tablink")

#: Seconds after the meta changed at which the screens are read: the hook
#: writes the print before the tool draws the line, so the first looks are early.
LOOKS_AT_S = (0.15, 0.4, 0.8, 1.5, 3.0, 5.0, 8.0)
#: Lines of a tab's history read with its screen: a reply that streams fast
#: pushes the hook's line off the screen within the seconds a mark lives.
HISTORY_LINES = 200
#: A process's start is known to the second plus a jiffy on Linux (/proc/stat keeps btime in whole
#: seconds, truncating up to 1.0 s of boottime.tv_nsec, and /proc/<pid>/stat keeps starttime in
#: USER_HZ=100 ticks, truncating another 0.01 s plus clock-read jitter): a mark or prompt is this
#: run's only when it was made at least this long after.
PROGRAM_START_SLACK_S = 1.1
#: A mark the server first meets when it is already too old is said as not looked for — while
#: it is this young; an older one is history from before the server ran.
NOT_LOOKED_FOR_S = 3600.0
#: Window (seconds) in which a submitted Codex operator prompt without a waiting mark may link
#: its tab from the screen (TAB_MARK_S + 2 s: covers hook latency and all LOOKS_AT_S retries).
TURN_LINK_S = 12.0
#: tmux keeps window_activity in whole seconds: a pane quiet longer than this before the turn
#: started did not draw this prompt.
TURN_ACTIVITY_SLACK_S = 2.0
#: A unique live turn can authorize input after mark and process checks.
TURN_ALLOWS_TYPING = True
BUSY_WRITE_RETRY_BUDGET_S = 15.0
BUSY_WRITE_RETRY_POLL_S = 0.1

#: The screens of the tabs that have the tool in front: tab → its text, or None for a tab
#: whose screen could not be read (not "read, and the mark is not there").
Screens = Callable[[Path, str], "Mapping[str, str | None]"]
Program = Callable[[Path, str, str], "tuple[int, float] | None"]

#: The chats a thread is looking for a mark of → whether their meta changed again meanwhile.
_settling: dict[str, bool] = {}
_settling_lock = threading.Lock()
#: The marks this server has met (looked for, or found too old to look for): each is dealt with once.
_met: deque[str] = deque(maxlen=2000)
#: The last marks that could not be looked for because the tabs' screens could not be read.
_unread: deque[dict[str, Any]] = deque(maxlen=50)
_WRITE_GATE: ContextVar[Any] = ContextVar("tablink_write_gate", default=None)


def _positive_epoch(value: Any) -> float | None:
    """A finite numeric Unix timestamp > 0 (built on hookshared._finite_or_none); None otherwise."""
    num = hookshared._finite_or_none(value)
    return num if num is not None and num > 0 else None


def waiting_mark(meta: Any, now: float) -> tuple[str, str] | None:
    """(tool, print) of the mark a chat's meta waits on, or None: none, too old, or a helper's."""
    if not isinstance(meta, dict) or meta.get("helper"):
        return None
    tool, mark = str(meta.get("tool") or ""), meta.get("tab_mark")
    at = _positive_epoch(meta.get("tab_mark_at"))
    if at is None:
        return None
    age = now - at
    if tool not in hookshared.TAB_MARK_TOOLS or not isinstance(mark, str) or len(mark) != 64:
        return None
    return (tool, mark) if -1.0 <= age <= hookshared.TAB_MARK_S else None


def _waiting_turn_meta(meta: Any, now: float) -> tuple[int, float] | None:
    """``(turn_number, turn_started_epoch)`` when a Codex chat without a live or waiting mark has
    a recent operator turn to look for on screen, else None."""
    if not isinstance(meta, dict) or meta.get("helper") or meta.get("tool") != "codex":
        return None
    if linked_by_mark(meta) or waiting_mark(meta, now) is not None:
        return None
    if meta.get("pending_ping") or meta.get("pending_operator") is False:
        return None
    turns = meta.get("turns")
    if not isinstance(turns, list) or not turns:
        return None
    last = turns[-1]
    if not isinstance(last, list) or len(last) < 2:
        return None
    turn_n, turn_at = last[0], last[1]
    quiet = bool(last[2]) if len(last) >= 3 else False
    if quiet or isinstance(turn_n, bool) or not isinstance(turn_n, int) or turn_n < 1:
        return None
    made = _positive_epoch(turn_at)
    if made is None:
        return None
    age = now - made
    if not (-1.0 <= age <= TURN_LINK_S):
        return None
    if linked_by_turn(meta) and meta.get("terminal_turn_at") == made:
        return None
    return turn_n, made


def _turn_user_text(meta_path: Path, turn_n: int) -> str:
    """Read turn ``turn_n``'s user text in memory via ``hookshared.chat_turns``; '' when absent
    or not written by the operator (system tags, keep-alive pings, or SP delivery notices)."""
    chat_md = meta_path.with_name("chat.md")
    if turn_n in hookshared.ping_turn_numbers(chat_md):
        return ""
    for num, _at, user_text, _agent in reversed(hookshared.chat_turns(chat_md, strip=False)):
        if num != turn_n:
            continue
        stripped = user_text.lstrip()
        if not stripped or not hookshared.operator_wrote(user_text):
            return ""
        if msgledger.MARKER_RE.match(stripped) or stripped.startswith("[SP · "):
            return ""
        return user_text
    return ""


def waiting_turn(meta_path: Path, meta: Any, now: float) -> tuple[int, float, str] | None:
    """``(turn_number, turn_started_epoch, user_text)`` in memory when ``meta_path`` awaits a
    screen check by submitted operator prompt, else None."""
    key = _waiting_turn_meta(meta, now)
    if key is None:
        return None
    text = _turn_user_text(meta_path, key[0])
    return (key[0], key[1], text) if text else None


def _read(meta_path: Path) -> Any:
    try:
        return json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None


def tmux_screens(data_root: Path, tool: str, *, escapes: bool = False) -> dict[str, str | None]:
    """The screen, with some history, of every live tmux tab that has ``tool`` in the foreground."""
    from . import termlib

    programs = hookshared.TAB_MARK_TOOLS[tool][1]
    flag = ("-e",) if escapes else ()
    out: dict[str, str | None] = {}
    for tid, pane in termlib.tmux_panes(data_root).items():
        program = str(pane.get("fg") or "").replace("\\", "/").split("/")[-1].lstrip("-").lower()
        if pane.get("dead") or program not in programs:
            continue
        got = termlib.tmux_read(
            data_root, "capture-pane", "-p", *flag, "-J", "-S", f"-{HISTORY_LINES}", "-t", termlib.PREFIX + tid,
        )
        out[tid] = got.stdout if got.returncode == 0 else None     # not read is not "nothing on it"
    return out


def _is_live_tool_process(process: Any, programs: tuple[str, ...]) -> bool:
    import psutil

    try:
        return (
            process.name().lower() in programs
            and "app-server" not in process.cmdline()
            and hookshared.process_runs(process.pid, process.create_time())
        )
    except (psutil.Error, OSError):
        return False


def tmux_program(data_root: Path, tab: str, tool: str) -> tuple[int, float] | None:
    """(pid, started) of the one process of ``tool`` under the tab's shell
    (or the tab's own process when the tool was started without a shell);
    None when there is none or more than one."""
    import psutil

    from . import termlib

    programs = hookshared.TAB_MARK_TOOLS[tool][1]
    try:
        top = psutil.Process(int(termlib.tmux_panes(data_root)[tab]["pid"]))
        found = [process for process in [top, *top.children(recursive=True)]
                 if _is_live_tool_process(process, programs)]
        # A program that starts itself again (a launcher and its child of one name) is one program: the outermost.
        outer = [process for process in found if not any(parent in found for parent in process.parents())]
        return (outer[0].pid, outer[0].create_time()) if len(outer) == 1 else None
    except (psutil.Error, OSError, KeyError, ValueError):
        return None


def program_runs(meta: dict[str, Any]) -> bool:
    """Does the program that drew the chat's mark still run (the very process, not a later one with its number)?"""
    try:
        pid, started = meta["tab_program"]
        started_at = _positive_epoch(started)
        return started_at is not None and hookshared.process_runs(int(pid), started_at)
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def look(data_root: Path, meta_path: Path, *, screens: Screens | None = None, program: Program | None = None,
         now: Callable[[], float] = time.time, faults: list[str] | None = None,
         write_gate: Callable[..., str] | None = None, busy_flag: list[bool] | None = None) -> str | None:
    """One look for the mark (or, for Codex without a mark, the submitted operator prompt)
    ``meta_path`` waits on. The tab it was accepted for; "" when there is nothing more to wait
    for (none, too old, or refused); None when nothing can be said yet (not on a screen, a
    screen could not be read, or the tab's program is changing): look again. ``faults`` gets a
    line for each tab whose screen could not be read."""
    from . import termlib

    read_fn = tmux_screens if screens is None else screens
    prog_fn = tmux_program if program is None else program
    meta = _read(meta_path)
    at_now = now()
    waiting = waiting_mark(meta, at_now)
    if waiting is not None:
        tool, mark = waiting
        if not _tabs_showing(_read_screens(read_fn, data_root, tool, faults), mark, tool):
            return None
        # Who a tab names is decided by one at a time, for all tabs: the lock of the
        # tabs' owners first, a chat's meta lock inside it, never the other way.
        owners = termlib.registry_path(data_root).with_name("tablink")
        if not owners.parent.is_dir():
            return ""           # no tab was ever opened here
        with hookshared.locked(owners) as held:
            return (
                _decide(data_root, meta_path, mark, read_fn, prog_fn, now, faults,
                        write_gate=write_gate, busy_flag=busy_flag)
                if held else None
            )

    w_turn = waiting_turn(meta_path, meta, at_now)
    if w_turn is None:
        return ""
    turn_n, made, prompt = w_turn
    shown = _read_screens(read_fn, data_root, "codex", faults, escapes=True)
    matched, _ = _tabs_showing_turn(shown, prompt)
    if not matched:
        return None
    owners = termlib.registry_path(data_root).with_name("tablink")
    if not owners.parent.is_dir():
        return ""
    with hookshared.locked(owners) as held:
        return (
            _decide_turn(data_root, meta_path, (turn_n, made), read_fn, prog_fn, now, faults,
                         write_gate=write_gate, busy_flag=busy_flag)
            if held else None
        )


def _read_screens(
    screens: Screens,
    data_root: Path,
    tool: str,
    faults: list[str] | None,
    *,
    escapes: bool = False,
) -> Mapping[str, str | None]:
    """One snapshot of the screens; a tab that could not be read is said in ``faults``."""
    if escapes:
        try:
            shown = screens(data_root, tool, escapes=True)  # type: ignore[call-arg]
        except TypeError:
            shown = screens(data_root, tool)
    else:
        shown = screens(data_root, tool)
    if faults is not None:
        faults.extend(f"the screen of tab {tid} could not be read" for tid, screen in sorted(shown.items()) if screen is None)
    return shown


def _tabs_showing_turn(
    shown: Mapping[str, str | None],
    prompt: str,
) -> tuple[list[str], dict[str, tuple[tuple[str, ...], int]]]:
    """Every tab in ``shown`` whose allowlisted last Codex user bubble matches ``prompt``."""
    from . import termlib

    matched: list[str] = []
    bubbles: dict[str, tuple[tuple[str, ...], int]] = {}
    for tid, screen in sorted(shown.items()):
        if screen is None:
            continue
        bubble = termlib.codex_last_user_turn(screen)
        if bubble is not None and termlib.codex_turn_matches(prompt, bubble):
            matched.append(tid)
            bubbles[tid] = bubble
    return matched, bubbles


def _holds_direct_process(data_root: Path, agent_id: str, pane_pid: int) -> bool:
    """True when ``agent_id`` has a live non-daemon direct process breadcrumb on ``pane_pid``."""
    if not agent_id or pane_pid <= 0:
        return False
    crumbs = process_breadcrumbs(data_root)
    cache: dict[str, bool] = {}
    return occupant_from_breadcrumbs(
        crumbs,
        agent_id,
        pane_pid,
        is_helper=lambda aid: _agent_is_helper(data_root, cache, aid),
    ) == ""


def _other_chat_conflicts_on_turn(
    data_root: Path,
    meta_path: Path,
    tab: str,
    runs: tuple[int, float],
    made: float,
    bubble: tuple[tuple[str, ...], int],
    pane_pid: int,
) -> bool:
    """True when another chat blocks linking ``tab`` by ``turn``: either by holding a live
    mark or direct process proof on ``tab``, by currently naming ``tab`` with the same latest
    prompt, or by having submitted a matching prompt within ``TURN_LINK_S``."""
    from . import termlib

    for _project, folder_agent, folder in chatstore.iter_chats(data_root, has="meta.json"):
        other_path = folder / "meta.json"
        if other_path == meta_path:
            continue
        other = _read(other_path)
        if not isinstance(other, dict) or other.get("helper"):
            continue
        other_agent = str(other.get("agent_id") or folder_agent)
        names_tab = _names(other, tab)
        if names_tab:
            if other.get("terminal_by") == "mark" and (other.get("tab_program") == list(runs) or linked_by_mark(other)):
                return True
            if pane_pid > 0 and _holds_direct_process(data_root, other_agent, pane_pid):
                return True
        turns = other.get("turns")
        if not isinstance(turns, list) or not turns:
            continue
        last = turns[-1]
        if not isinstance(last, list) or len(last) < 2:
            continue
        o_num, o_raw_at = last[0], last[1]
        if isinstance(o_num, bool) or not isinstance(o_num, int) or o_num < 1:
            continue
        o_at = _positive_epoch(o_raw_at)
        if not names_tab and o_at is not None and abs(o_at - made) > TURN_LINK_S:
            continue
        o_text = _turn_user_text(other_path, o_num)
        if o_text and termlib.codex_turn_matches(o_text, bubble):
            return True
    return False


def _run_write(
    data_root: Path,
    write_gate: Callable[..., str] | None,
    fn: Callable[[], str | None],
    busy_flag: list[bool] | None,
) -> str | None:
    """Run one short meta.json write under ``write_gate`` (never across screen waits)."""
    gate = write_gate if write_gate is not None else _WRITE_GATE.get()
    if gate is None:
        return fn()
    outcome: list[str | None] = [None]

    def run_under_lock(_root: Path) -> None:
        outcome[0] = fn()

    status = gate(run_under_lock, blocking=False, expected_root=data_root)
    if status == "busy":
        if busy_flag is not None:
            busy_flag[0] = True
        return None
    if status == "stopped":
        return ""
    return outcome[0]


def _decide_turn(
    data_root: Path,
    meta_path: Path,
    turn_key: tuple[int, float],
    screens: Screens,
    program: Program,
    now: Callable[[], float],
    faults: list[str] | None = None,
    write_gate: Callable[..., str] | None = None,
    busy_flag: list[bool] | None = None,
) -> str | None:
    """Under ``tablink.lock``: verify a Codex turn link by allowlisted user bubble, two-way
    uniqueness across tabs and chats, fresh pane activity, and stable ``tab_program``."""
    from . import termlib

    meta = _read(meta_path)
    w_turn = waiting_turn(meta_path, meta, now())
    if w_turn is None or (w_turn[0], w_turn[1]) != turn_key:
        return ""
    turn_n, made, prompt = w_turn
    first_shown = _read_screens(screens, data_root, "codex", faults, escapes=True)
    if any(screen is None for screen in first_shown.values()):
        return None
    first_tabs, _ = _tabs_showing_turn(first_shown, prompt)
    if not first_tabs:
        return None
    if len(first_tabs) > 1:
        log.info(
            "tab link by turn: turn %d of %s (len=%d) matched %d screens, not accepted",
            turn_n, meta_path.parent.name, len(prompt), len(first_tabs),
        )
        return ""
    tab = first_tabs[0]
    panes = termlib.tmux_panes(data_root)
    pane = panes.get(tab)
    if pane is None or pane.get("dead"):
        return None
    act = _positive_epoch(pane.get("activity"))
    if act is None or act + TURN_ACTIVITY_SLACK_S < made:
        return None
    raw_pid = str(pane.get("pid") or "")
    if not raw_pid.isdecimal() or (pane_pid := int(raw_pid)) <= 0:
        return None

    runs = program(data_root, tab, "codex")
    snapshot = _read_screens(screens, data_root, "codex", faults, escapes=True)
    last_tabs, bubbles = _tabs_showing_turn(snapshot, prompt)
    again = program(data_root, tab, "codex")
    if any(screen is None for screen in snapshot.values()):
        return None
    if last_tabs and last_tabs != [tab]:
        log.info(
            "tab link by turn: turn %d of %s (len=%d) matched other screens, not accepted",
            turn_n, meta_path.parent.name, len(prompt),
        )
        return ""
    if not last_tabs or runs is None or again != runs:
        return None
    if runs[1] + PROGRAM_START_SLACK_S > made:
        return ""
    if _other_chat_conflicts_on_turn(data_root, meta_path, tab, runs, made, bubbles[tab], pane_pid):
        log.info(
            "tab link by turn: turn %d of %s (len=%d) conflicts with another chat on tab %s, not accepted",
            turn_n, meta_path.parent.name, len(prompt), tab,
        )
        return ""
    return _change_owner(
        data_root, meta_path, turn_key, tab, runs, made, now,
        by="turn", pane_pid=pane_pid, write_gate=write_gate, busy_flag=busy_flag,
    )


def _decide(data_root: Path, meta_path: Path, mark: str, screens: Screens, program: Program,
            now: Callable[[], float], faults: list[str] | None = None,
            write_gate: Callable[..., str] | None = None, busy_flag: list[bool] | None = None) -> str | None:
    """Under the owners' lock: everything is read again, and the tab is given
    to this chat only when nothing speaks against it. Whatever is not certain
    leaves a proved link as it is."""
    meta = _read(meta_path)
    waiting = waiting_mark(meta, now())
    if waiting is None or waiting[1] != mark:
        return ""
    tool, made = waiting[0], float(meta["tab_mark_at"])
    first = _tabs_showing(_read_screens(screens, data_root, tool, faults), mark, tool)
    if not first:
        return None
    if len(first) > 1:
        return _spent(data_root, meta_path, mark, f"on {len(first)} screens",
                      write_gate=write_gate, busy_flag=busy_flag)
    tab = first[0]
    # One snapshot of every screen decides, taken between two reads of the program in the tab:
    # the mark is on that tab's screen and on no other, and one and the same process stood in
    # the tab all along. All the checks below are of this snapshot and these two reads.
    runs = program(data_root, tab, tool)
    snapshot = _read_screens(screens, data_root, tool, faults)
    last = _tabs_showing(snapshot, mark, tool)
    again = program(data_root, tab, tool)
    if any(screen is None for screen in snapshot.values()):
        return None        # a screen that could not be read may show the mark too: one tab is not proved
    if last and last != [tab]:
        return _spent(data_root, meta_path, mark, f"on other screens now: {', '.join(last)}",
                      write_gate=write_gate, busy_flag=busy_flag)
    if not last or runs is None or again != runs:
        return None
    if runs[1] + PROGRAM_START_SLACK_S > made:
        return _spent(data_root, meta_path, mark, f"older than the program now in tab {tab}",
                      write_gate=write_gate, busy_flag=busy_flag)
    return _change_owner(data_root, meta_path, mark, tab, runs, made, now,
                         write_gate=write_gate, busy_flag=busy_flag)


def _tabs_showing(shown: Mapping[str, str | None], mark: str, tool: str) -> list[str]:
    """Every tab of one snapshot of the screens whose hook line shows the mark."""
    return sorted(tid for tid, screen in shown.items() if screen is not None and mark in hookshared.tab_marks_on(screen, tool))


def _spent(data_root: Path, meta_path: Path, mark: str, why: str, *,
           write_gate: Callable[..., str] | None = None, busy_flag: list[bool] | None = None) -> str | None:
    """The mark was seen and refused: it is not to be looked for again. ""
    when it is spent (or is not the waiting mark any more); None when the
    meta could not be locked — the look is made again, and the mark dies of
    age in any case."""
    def do_write() -> str | None:
        with hookshared.locked(meta_path) as held:
            if not held:
                return None
            meta = _read(meta_path)
            if isinstance(meta, dict) and meta.get("tab_mark") == mark:
                meta["tab_mark"] = ""
                atomic_write_json(meta_path, meta)
        log.info("tab link by mark: the mark of %s is %s, not accepted", meta_path.parent.name, why)
        return ""

    return _run_write(data_root, write_gate, do_write, busy_flag)


def _change_owner(
    data_root: Path,
    meta_path: Path,
    token: str | tuple[int, float],
    tab: str,
    runs: tuple[int, float],
    made: float,
    now: Callable[[], float],
    *,
    by: str = "mark",
    pane_pid: int = 0,
    write_gate: Callable[..., str] | None = None,
    busy_flag: list[bool] | None = None,
) -> str | None:
    """The tab names this chat from now on: all of it or nothing.

    The locks of every meta the change touches — this chat's and each chat's
    that the tab names now — are taken first, in one order (by path); one
    that cannot be taken means nothing is written and the look is made again.
    Under them every meta is read again and the checks are made on what was
    read there. Then the chats the tab named lose it, and only after all of
    them does this chat get it: a write that fails on the way leaves a tab
    that names nobody — never two chats, and never an older chat back."""
    others = [folder / "meta.json" for _project, _agent, folder in chatstore.iter_chats(data_root, has="meta.json")]
    named = [path for path in others if path != meta_path and _names(_read(path), tab)]

    def do_write() -> str | None:
        with ExitStack() as locks:
            for path in sorted([meta_path, *named], key=str):
                if not locks.enter_context(hookshared.locked(path)):
                    return None
            meta = _read(meta_path)
            if by == "mark":
                waiting = waiting_mark(meta, now())
                if waiting is None or waiting[1] != token:
                    return ""
            else:
                if not isinstance(meta, dict) or linked_by_mark(meta) or waiting_mark(meta, now()) is not None:
                    return ""
                if _waiting_turn_meta(meta, now()) != token:
                    return ""
            before = {path: read for path in named if _names(read := _read(path), tab)}
            for path, other in before.items():
                if by == "mark":
                    # A chat proved in this tab, for this run of the program, by a later prompt keeps it:
                    # the look for an older mark may come second, the older prompt never wins;
                    # an unknown/corrupt timestamp on the current live mark owner also keeps it.
                    if other.get("terminal_by") == "mark" and other.get("tab_program") == list(runs):
                        other_at = _positive_epoch(other.get("terminal_mark_at"))
                        if other_at is None or other_at >= made:
                            meta["tab_mark"] = ""
                            atomic_write_json(meta_path, meta)
                            log.info("tab link by mark: tab %s names a chat with a later prompt, the mark of %s is not accepted",
                                     tab, meta_path.parent.name)
                            return ""
                else:
                    if other.get("terminal_by") == "mark" and (other.get("tab_program") == list(runs) or linked_by_mark(other)):
                        return ""
                    if pane_pid > 0 and _holds_direct_process(data_root, str(other.get("agent_id") or path.parent.name), pane_pid):
                        return ""
                    if other.get("terminal_by") == "turn" and other.get("tab_program") == list(runs):
                        if other.get("pending_turn") is not None:
                            return ""
                        t_at = _positive_epoch(other.get("terminal_turn_at"))
                        if t_at is None or t_at >= made:
                            return ""
            at = hookshared.now_dt().isoformat(timespec="microseconds")
            for path, other in before.items():
                for key in ("terminal", "codex_tab"):
                    if other.get(key) == tab:
                        other[key], other[key + "_at"] = "", at
                other["terminal_by"] = ""
                atomic_write_json(path, other)
            was = str(meta.get("terminal") or "").strip()
            updates: dict[str, Any] = {
                "terminal": tab,
                "terminal_at": at,
                "terminal_by": by,
                "tab_program": list(runs),
            }
            if by == "mark":
                updates.update({"tab_mark": "", "terminal_mark_at": made, "tab_mark_tries": 0})
            else:
                updates["terminal_turn_at"] = made
            meta.update(updates)
            if meta.get("tool") == "codex":
                meta.update({"codex_tab": tab, "codex_tab_at": at})
            if was and was != tab:
                meta.update({"moved_from": was, "moved_at": at})
            elif meta.get("moved_from") == tab:
                meta.update({"moved_from": "", "moved_at": ""})
            atomic_write_json(meta_path, meta)
        log.info("tab link by %s: %s is in tab %s", by, meta_path.parent.name, tab)
        return tab

    return _run_write(data_root, write_gate, do_write, busy_flag)


def _names(meta: Any, tab: str) -> bool:
    """Does a chat's meta say the tab is its own?"""
    return isinstance(meta, dict) and tab in (meta.get("terminal"), meta.get("codex_tab"))


def _still_waiting(meta_path: Path, now_t: float) -> bool:
    cur = _read(meta_path)
    return waiting_mark(cur, now_t) is not None or waiting_turn(meta_path, cur, now_t) is not None


def settle(data_root: Path, meta_path: Path, *, screens: Screens | None = None, program: Program | None = None,
           now: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep,
           write_gate: Callable[..., str] | None = None) -> str:
    """Look for the mark (or Codex operator prompt) until it is settled or too old. The tab, or "".

    However it ends without a tab, a mark that is still the chat's waiting
    one — not accepted, not refused, not replaced — was not found: when a
    look that did read the screens met a fault (a screen that could not be
    read, a look that broke) that is said, whatever ended the looking — the
    list of looks run out, or the mark grown too old on a slow machine."""
    initial = _read(meta_path)
    began = _mark_in(initial)
    began_turn = None if began else _waiting_turn_meta(initial, now())
    waited, faults = 0.0, []          # the faults of the last look that read the screens
    busy_write = [False]
    for at in LOOKS_AT_S:
        sleep(at - waited)
        waited = at
        met: list[str] = []
        busy_write[0] = False
        try:
            got = look(data_root, meta_path, screens=screens, program=program, now=now, faults=met,
                       write_gate=write_gate, busy_flag=busy_write)
        except Exception as exc:  # noqa: BLE001 — a look that breaks links nothing, and is said
            log.exception("tab link by mark: a look failed for %s", meta_path)
            faults, got = [f"a look failed ({type(exc).__name__})"], ""
        else:
            if got is None or met:
                faults = met
        if got:
            return got
        if got == "":
            break
    # If the final look found the mark (or operator prompt) on screen while the
    # shared write lock was temporarily held by another turn or restore, retry
    # briefly while the waiting mark or turn stays live.
    if busy_write[0] and (write_gate is not None or _WRITE_GATE.get() is not None):
        retry_deadline = time.monotonic() + BUSY_WRITE_RETRY_BUDGET_S
        while time.monotonic() < retry_deadline and _still_waiting(meta_path, now()):
            sleep(BUSY_WRITE_RETRY_POLL_S)
            busy_write[0] = False
            met = []
            try:
                got = look(data_root, meta_path, screens=screens, program=program, now=now, faults=met,
                           write_gate=write_gate, busy_flag=busy_write)
            except Exception as exc:  # noqa: BLE001
                log.exception("tab link by mark: a retry look failed for %s", meta_path)
                faults = [f"a look failed ({type(exc).__name__})"]
                break
            if got:
                return got
            if got == "":
                break
            if not busy_write[0]:
                break
    if began:
        if _mark_in(_read(meta_path)) != began:
            return ""         # spent by a refusal, or another mark is the chat's now: nothing was left unlooked for
        # The mark grew old unseen. That is the ordinary end for a chat that runs outside the
        # tabs; when the tabs' screens could not be read it is a fault, and is said.
        why = "; ".join(dict.fromkeys(faults)) or screens_unreadable(data_root)
        if why:
            _not_looked_for(data_root, meta_path, why)
        else:
            log.info("tab link by mark: the mark of %s was on no tab's screen", meta_path.parent.name)
        return ""
    if began_turn is not None and not has_recorded_screen_link(_read(meta_path)):
        why = "; ".join(dict.fromkeys(faults)) or screens_unreadable(data_root)
        if why:
            _not_looked_for(data_root, meta_path, why)
        else:
            log.info("tab link by turn: turn %d of %s was on no tab's screen", began_turn[0], meta_path.parent.name)
    return ""


def _not_looked_for(data_root: Path, meta_path: Path, why: str) -> None:
    """A mark the server could not look for: in the log, and kept for Checkup."""
    log.warning("tab link by mark: the mark of %s could not be looked for: %s", meta_path.parent.name, why)
    with _settling_lock:
        _unread.append({"at": time.time(), "data_root": str(Path(data_root)), "chat": meta_path.parent.name, "why": why})


def screens_unreadable(data_root: Path) -> str:
    """Why the screens of this data folder's tabs cannot be read, or "" when
    they can (also when there is no tab to read)."""
    from . import termlib

    if not Path(data_root).is_dir():
        return f"the data folder {data_root} is not there"
    if not termlib.registry_path(Path(data_root)).exists():
        return ""           # no tab was ever opened here
    try:
        kept = sum(1 for row in termlib.rows(Path(data_root), require_readable=True) if row.get("backend") == "tmux")
    except (OSError, ValueError) as exc:
        return f"the list of terminals cannot be read ({type(exc).__name__}: {exc})"
    if not kept:
        return ""
    if termlib.tmux_path() is None:
        return f"tmux is not installed, and {kept} tab(s) are kept by it"
    if not termlib.tmux_panes(Path(data_root)):
        return f"tmux answers with no tab of this data folder ({kept} are listed)"
    return ""


def unread_marks(data_root: Path, since: float) -> list[dict[str, Any]]:
    """The marks of this data folder that could not be looked for since ``since`` (Checkup says them)."""
    with _settling_lock:
        return [dict(row) for row in _unread if row["data_root"] == str(Path(data_root)) and row["at"] >= since]


def _mark_in(meta: Any) -> str:
    """The print of the mark a chat's meta carries, young or old, or ""."""
    if not isinstance(meta, dict) or meta.get("helper") or str(meta.get("tool") or "") not in hookshared.TAB_MARK_TOOLS:
        return ""
    mark = meta.get("tab_mark")
    return mark if isinstance(mark, str) and len(mark) == 64 else ""


def meta_changed(
    data_root: Path,
    path: str,
    *,
    write_gate: Callable[..., str] | None = None,
) -> None:
    """The file watcher of ``data_root`` saw a chat's meta.json change (its
    thread). When a mark is in it, deal with it — on a thread of its own, one
    per chat at a time.

    No change is lost: one that comes while the chat's thread is at work
    leaves a note under the lock the thread ends under, and the thread reads
    the meta again before it goes — so a new mark written meanwhile is looked
    for. Each mark is dealt with once."""
    data_root, meta_path = Path(data_root), Path(path)
    meta = _read(meta_path)
    if not _mark_in(meta) and _waiting_turn_meta(meta, time.time()) is None:
        return
    key = os.path.normcase(str(meta_path))
    with _settling_lock:
        if key in _settling:
            _settling[key] = True       # the thread at work looks again before it ends
            return
        _settling[key] = False

    def run() -> None:
        try:
            while True:
                try:
                    _deal_with(data_root, meta_path, write_gate=write_gate)
                except Exception as exc:  # noqa: BLE001 — one pass that breaks ends neither the thread nor what waits behind it
                    log.exception("tab link by mark: dealing with %s failed", meta_path)
                    _not_looked_for(data_root, meta_path, f"the look for it failed ({type(exc).__name__})")
                with _settling_lock:
                    if not _settling.get(key):
                        del _settling[key]
                        return
                    _settling[key] = False      # a change came meanwhile: read the meta again
        except BaseException:
            with _settling_lock:
                _settling.pop(key, None)
            raise

    try:
        threading.Thread(target=run, name="sp-tab-link", daemon=True).start()
    except Exception as exc:  # noqa: BLE001 — no thread to be had (the machine is out of them): the watcher goes on
        # Nothing works for this chat, so nothing may be left saying that something does:
        # the next change of its meta starts afresh.
        with _settling_lock:
            _settling.pop(key, None)
        log.exception("tab link by mark: no thread could be started for %s", meta_path)
        _not_looked_for(data_root, meta_path, f"no thread could be started to look for it ({type(exc).__name__})")


def _deal_with(
    data_root: Path,
    meta_path: Path,
    *,
    write_gate: Callable[..., str] | None = None,
) -> None:
    """Look for the mark (or Codex operator prompt) the meta carries now, once per item."""
    meta = _read(meta_path)
    mark = _mark_in(meta)
    if mark:
        seen_mark = False
        with _settling_lock:
            if mark in _met:
                seen_mark = True
            else:
                _met.append(mark)
        if not seen_mark:
            try:
                if waiting_mark(meta, time.time()) is not None:
                    token = _WRITE_GATE.set(write_gate)
                    try:
                        settle(data_root, meta_path)
                    finally:
                        _WRITE_GATE.reset(token)
                    meta = _read(meta_path)
                    if linked_by_mark(meta):
                        return
                else:
                    # Too old before it was ever looked for: the server was down or late when the hook made it.
                    at = _positive_epoch(meta.get("tab_mark_at"))
                    age = time.time() - at if at is not None else None
                    if age is not None and 0 <= age <= NOT_LOOKED_FOR_S:
                        _not_looked_for(data_root, meta_path, f"the server first saw it {age:.0f} s after it was made")
            except BaseException:
                with _settling_lock:           # not dealt with: a later change of the meta may try this mark again
                    if mark in _met:
                        _met.remove(mark)
                raise
            meta = _read(meta_path)

    tkey = _waiting_turn_meta(meta, time.time())
    if tkey is None:
        return
    dedup = f"turn:{os.path.normcase(str(meta_path))}:{tkey[0]}:{tkey[1]}"
    with _settling_lock:
        if dedup in _met:
            return
        _met.append(dedup)
    try:
        token = _WRITE_GATE.set(write_gate)
        try:
            settle(data_root, meta_path)
        finally:
            _WRITE_GATE.reset(token)
    except BaseException:
        with _settling_lock:
            if dedup in _met:
                _met.remove(dedup)
        raise


# ---------------------------------------------------------------------------
# Unified tab ownership: mark > direct process (breadcrumbs / writer-lock)
# ---------------------------------------------------------------------------

#: A process that started more than this after the breadcrumb was written
#: is not the one the breadcrumb names (process numbers come back).
_SAME_PROCESS_S = 2.0

_CrumbStamp = tuple[int, int, int, int]
#: A parsed breadcrumb is used again only when its file was last written this
#: long before it was read. A file system keeps times in steps (100 ns on
#: NTFS, 2 s on FAT) and the creation time on Windows does not move: a
#: rewrite of the same size right after a read can leave the stamp as it was.
#: A file written more recently is read on every call.
_CRUMB_SETTLED_S = 2.0
_crumb_clock = time.time
#: Each ``.sessions`` folder's parsed breadcrumbs by file path, with the file's
#: stamp and when it was read.
_crumb_cache: dict[str, dict[str, tuple[_CrumbStamp, float, dict[str, Any] | None]]] = {}
#: The same for the listing of each chat folder's own subfolder: its stamp,
#: when it was listed and the breadcrumbs in it.
_crumb_listings: dict[str, dict[str, tuple[tuple[int, int, int], float, list[str]]]] = {}
_crumb_lock = threading.Lock()


@dataclass(frozen=True)
class WatchedRead:
    """One read begun: complete, or only of what the file watcher reported."""

    generation: int
    began: float
    quick: bool
    touched: frozenset[str]


@dataclass
class WatchedReads:
    """What the reads of one set of files last saw. The file watcher reports
    changes into ``touched``, and a quick read looks at those only. A read that
    comes COLD_S after the last complete one is complete: it makes up for a
    lost event. The caller holds its own lock around each call."""

    generation: int = 0               # counts the reads whose view was kept
    complete_at: float | None = None  # monotonic time of the last read that looked at everything
    complete_due: bool = False        # the next read looks at everything
    touched: set[str] = field(default_factory=set)   # paths the watcher reported

    COLD_S = 30.0

    def begin(self, now: float, quick: bool, known: Any = None) -> WatchedRead:
        """``quick``: the caller would take a quick read. A report of a path
        that is not in ``known`` makes the read complete."""
        touched, self.touched = frozenset(self.touched), set()
        quick = (quick and not self.complete_due and self.complete_at is not None
                 and now - self.complete_at < self.COLD_S and (known is None or touched <= known))
        if not quick:
            self.complete_due = False
        return WatchedRead(self.generation, now, quick, touched)

    def keep(self, read: WatchedRead) -> bool:
        """May this read's view replace the kept one? Not when another read
        overtook it: it would put back what that one had just replaced."""
        if self.generation != read.generation:
            return False
        self.generation += 1
        if not read.quick:
            self.complete_at = read.began
        return True

    def give_back(self, read: WatchedRead) -> None:
        """The read was not kept: the next one looks at what this one was told of."""
        self.touched |= read.touched
        if not read.quick:
            self.complete_due = True


_crumb_reads: dict[str, WatchedReads] = {}


def crumb_file_changed(path: str) -> None:
    """The file watcher saw a file of ``.sessions/<folder>/`` change: the next
    poll looks into that folder. Called from the watcher's thread."""
    folder = os.path.dirname(path)
    with _crumb_lock:
        _crumb_reads.setdefault(os.path.dirname(folder), WatchedReads()).touched.add(folder)

WHY_MARKED_ELSEWHERE = "the chat does not run in this terminal (a mark on another tab's screen says where it runs)"
WHY_AMBIGUOUS_MARK = "more than one chat holds a live mark on this terminal"
WHY_TURN_UNTYPED = "the chat's tab was matched from a prompt on its screen, which is used for display only"
WHY_TURN_ELSEWHERE = "the chat does not run in this terminal (its last prompt was seen on another tab's screen)"
WHY_AMBIGUOUS_TURN = "more than one chat matched a prompt on this terminal's screen"
WHY_SHARED_DAEMON = "the chat's hook ran under Codex's shared daemon, which does not identify a terminal"

_MarkStamp = tuple[int, int, int, int, int]
_mark_meta_cache: dict[str, dict[str, tuple[_MarkStamp, float, dict[str, Any] | None]]] = {}
_mark_meta_lock = threading.Lock()

_HELPER_CHECK: ContextVar[Callable[[str], bool] | None] = ContextVar(
    "tablink_helper_check", default=None,
)
_ACTIVE_MARKS: ContextVar["MarkSnapshot | None"] = ContextVar(
    "tablink_active_marks", default=None,
)


def chat_meta(data_root: Path, agent_id: str) -> dict[str, Any] | None:
    """Read a chat's on-disk ``meta.json`` with its folder project filled in."""
    if not msgledger.AGENT_RE.match(agent_id or ""):
        return None
    for _project, folder in chatstore.folders_of(data_root, agent_id, has="meta.json"):
        try:
            got = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(got, dict):
            got.setdefault("project", chatstore.project_of(folder, got))
            return got
    return None


def _agent_is_helper(data_root: Path, cache: dict[str, bool], agent_id: str) -> bool:
    if not agent_id:
        return False
    hit = cache.get(agent_id)
    if hit is not None:
        return hit
    meta = chat_meta(data_root, agent_id)
    ans = bool(meta and meta.get("helper") is True)
    cache[agent_id] = ans
    return ans


def _read_breadcrumb(path: str) -> dict[str, Any] | None:
    with open(path, encoding="utf-8") as handle:
        text = handle.read()
    try:
        c = json.loads(text)
        if not isinstance(c, dict):
            return None
        pids = [int(x) for x in c.get("pids") or []]
        raw_at = c.get("at")
        at = _positive_epoch(float(raw_at) if isinstance(raw_at, str) else raw_at)
    except (ValueError, TypeError, AttributeError):
        return None
    return {**c, "pids": pids, "at": at} if pids and at is not None else None


def process_breadcrumbs(
    data_root: Path,
    *,
    cache: dict[str, dict[str, tuple[_CrumbStamp, float, dict[str, Any] | None]]] | None = None,
    clock: Callable[[], float] | None = None,
    watched: bool = False,
) -> list[dict[str, Any]]:
    """Every chat's own breadcrumb (``.sessions/<folder>/<session>.json``,
    written by the capture hook on each prompt): its agent, when, and the
    processes above the hook then, nearest first.

    The hooks replace a breadcrumb or remove it, never write into it, and on
    POSIX either one moves its folder's time: a folder that did not move is
    neither listed again nor its files looked at. The tab list asks for all
    of them every few seconds, and each look waits for the interpreter while
    another thread computes.

    ``watched``: a page's poll while the file watcher runs. It looks only at
    the folders the watcher reported, and at all of them as WatchedReads says."""
    store = _crumb_cache if cache is None else cache
    listings = _crumb_listings if store is _crumb_cache and os.name == "posix" else None
    now_fn = _crumb_clock if clock is None else clock
    base = os.path.join(data_root, ".sessions")
    with _crumb_lock:
        known = store.get(base, {})
        listed_before = listings.get(base, {}) if listings is not None else {}
        reads = _crumb_reads.setdefault(base, WatchedReads()) if listings is not None else WatchedReads()
        read = reads.begin(time.monotonic(), watched and listings is not None and base in listings)
    listed_now: dict[str, tuple[tuple[int, int, int], float, list[str]]] = {}
    seen: dict[str, tuple[_CrumbStamp, float, dict[str, Any] | None]] = {}
    out: list[dict[str, Any]] = []
    try:
        if read.quick:
            folders = [*listed_before, *(read.touched - listed_before.keys())]
        else:
            with os.scandir(base) as listed:
                folders = [entry.path for entry in listed if entry.is_dir()]
    except OSError:
        folders = []
    for folder in folders:
        if read.quick and folder not in read.touched and all(path in known for path in listed_before[folder][2]):
            listed_now[folder] = listed_before[folder]
            for path in listed_before[folder][2]:
                seen[path] = known[path]
                if (crumb := known[path][2]) is not None:
                    out.append({**crumb, "pids": list(crumb["pids"])})
            continue
        try:
            if listings is not None:
                at = os.stat(folder)
                mark = (at.st_dev, at.st_ino, at.st_mtime_ns)
                was = listed_before.get(folder)
                if (was is not None and was[0] == mark and at.st_mtime_ns / 1e9 + _CRUMB_SETTLED_S < was[1]
                        and all(path in known for path in was[2])):
                    listed_now[folder] = was
                    for path in was[2]:
                        seen[path] = known[path]
                        if (crumb := known[path][2]) is not None:
                            out.append({**crumb, "pids": list(crumb["pids"])})
                    continue
                listed_at = now_fn()
            with os.scandir(folder) as listed:
                paths = [entry.path for entry in listed if os.path.normcase(entry.name).endswith(".json")]
            if listings is not None:
                listed_now[folder] = (mark, listed_at, paths)
        except OSError:
            continue
        for path in paths:
            try:
                st = os.stat(path)
                stamp = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
                cached = known.get(path)
                if (cached is not None and cached[0] == stamp
                        and st.st_mtime_ns / 1e9 + _CRUMB_SETTLED_S < cached[1]):
                    read_at, crumb = cached[1], cached[2]
                else:
                    read_at = now_fn()
                    crumb = _read_breadcrumb(path)
            except OSError:
                continue
            seen[path] = (stamp, read_at, crumb)
            if crumb is not None:
                out.append({**crumb, "pids": list(crumb["pids"])})
    with _crumb_lock:
        if not reads.keep(read):
            reads.give_back(read)
        else:
            store[base] = seen
            if listings is not None:
                listings[base] = listed_now
    return out


def _pane_is_agent_process(pane_pid: int) -> bool:
    """True when the tmux pane root process is a known agent entrypoint itself
    (a shell-less restore or resume), never an arbitrary Node launcher."""
    import psutil

    from . import termlib

    def _node_script(args: list[str]) -> str:
        skip_next = False
        for arg in args:
            if skip_next:
                skip_next = False
                continue
            if arg in {"-e", "--eval", "-p", "--print", "-"}:
                return ""
            if arg in {"-r", "--require", "--import", "--loader", "-C", "--conditions"}:
                skip_next = True
                continue
            if arg.startswith("-"):
                continue
            return arg
        return ""

    try:
        proc = psutil.Process(pane_pid)
        name = proc.name()
        cmdline = proc.cmdline()
    except (psutil.Error, OSError):
        return False
    agents = termlib.AGENT_PROGRAMS
    if termlib.program_stem(name) in agents:
        return True
    if cmdline:
        first = termlib.program_stem(cmdline[0])
        if first in agents:
            return True
        if first == "node":
            script = _node_script(cmdline[1:])
            if not script:
                return False
            if termlib.program_stem(script) in agents:
                return True
            parts = [p.lower() for p in script.replace("\\", "/").split("/") if p]
            if len(parts) >= 2 and termlib.program_stem(parts[-1]) == "cli" and parts[-2] in {
                "claude-code", "codex", "opencode", "antigravity-cli",
            }:
                return True
    return False


def _cached_process_args(pid: int, cache: dict[int, list[str]]) -> list[str]:
    hit = cache.get(pid)
    if hit is not None:
        return hit
    ans = hookshared.process_args(pid)
    cache[pid] = ans
    return ans


def _shared_daemon_breadcrumb(
    crumb: Mapping[str, Any],
    agent_id: str,
    pids_to_pane: list[int],
    args_cache: dict[int, list[str]],
) -> bool:
    """True when a breadcrumb came from Codex's shared app-server daemon and
    therefore carries the daemon launcher's ancestry rather than the chat's tab."""
    if crumb.get("shared_daemon") is True:
        return True
    if "shared_daemon" not in crumb and agent_id.startswith("codex-"):
        return hookshared.codex_daemon_above(
            pids_to_pane,
            args_of=lambda pid: _cached_process_args(pid, args_cache),
        )
    return False


def _resumed_here(
    crumbs: list[dict[str, Any]], agent_id: str, pane_pid: int, *,
    helper_check: Callable[[str], bool] | None, started: Callable[[int], float | None], args_cache: dict[int, list[str]],
) -> dict[str, Any] | None:
    """The breadcrumb the pane's own program is, when it was started to resume
    this chat (``agy --conversation …``: a woken or restored tab). Codex,
    Antigravity and OpenCode run no hook before the first prompt, so no other
    says it, and a chat that waits for messages has no prompt to come. None
    once another chat has prompted in that program."""
    from . import termlib

    pids, argv = [pane_pid], _cached_process_args(pane_pid, args_cache)
    if not termlib.resumed_sessions(argv):
        # A restored tab runs the program itself, a woken one runs it from its shell.
        try:
            front = termlib._foreground_process_group(pane_pid) if argv and termlib.program_stem(argv[0]) in termlib.SHELLS else 0
        except (OSError, ValueError, IndexError, subprocess.SubprocessError):
            return None
        argv = _cached_process_args(front, args_cache) if front > 0 and front != pane_pid else []
        if not termlib.resumed_sessions(argv):
            return None
        pids = _program_chain_to_pane({"tab_program": [front]}, pane_pid)
    if not pids or any(arg == "fork" or arg.startswith("--fork") for arg in argv):
        return None             # a fork is a new conversation, that began as the old one
    names = {hookshared.agent_id_of(tool, ref) for tool, ref in termlib.resumed_sessions(argv)}
    began = started(pids[0]) if names == {agent_id} else None
    if began is None:
        return None
    # A tab woken right after its chat's last hook may look older than that
    # hook (PROGRAM_START_SLACK_S). The doubt goes to the program.
    at = began + PROGRAM_START_SLACK_S
    for c in crumbs:
        other = str(c.get("agent_id") or "")
        if (other != agent_id and c["at"] > began - PROGRAM_START_SLACK_S and pids[0] in c["pids"] and c.get("helper") is not True
                and not (other and helper_check is not None and helper_check(other))):
            return None
    return {"agent_id": agent_id, "pids": pids, "at": at}


def occupant_from_breadcrumbs(
    crumbs: list[dict[str, Any]],
    agent_id: str,
    pane_pid: int,
    *,
    is_helper: Callable[[str], bool] | None = None,
    started: Callable[[int], float | None] | None = None,
    pane_is_agent: Callable[[int], bool] | None = None,
    args_cache: dict[int, list[str]] | None = None,
) -> str:
    """'' when ``crumbs`` prove ``agent_id`` runs directly under ``pane_pid``;
    otherwise why process ancestry cannot prove it."""
    helper_check = is_helper if is_helper is not None else _HELPER_CHECK.get()
    started_fn = hookshared.process_started if started is None else started
    is_agent_fn = _pane_is_agent_process if pane_is_agent is None else pane_is_agent
    active = _ACTIVE_MARKS.get()
    pid_args_cache = (
        args_cache
        if args_cache is not None
        else (active.args_cache if active is not None else {})
    )
    own = [c for c in crumbs if str(c.get("agent_id") or "") == agent_id]
    if not any(pane_pid in c["pids"] for c in own):
        here = _resumed_here(crumbs, agent_id, pane_pid, helper_check=helper_check, started=started_fn, args_cache=pid_args_cache)
        own += [here] if here else []
    if not own:
        return "no breadcrumb says which processes the chat runs under"
    mine = max(own, key=lambda c: c["at"])
    pids, at = mine["pids"], mine["at"]
    if mine.get("shared_daemon") is True:
        return WHY_SHARED_DAEMON
    if pane_pid not in pids:
        return "the chat does not run in this terminal (its hook's processes do not include the pane's shell)"
    i = pids.index(pane_pid)
    if _shared_daemon_breadcrumb(mine, agent_id, pids[:i + 1], pid_args_cache):
        return WHY_SHARED_DAEMON
    direct_exec = i == 0 or (i == 1 and is_agent_fn(pane_pid))
    program = pane_pid if direct_exec else pids[i - 1]
    program_started: float | None = None
    for pid in {pane_pid, program}:
        proc_started = started_fn(pid)
        if proc_started is None or proc_started > at + _SAME_PROCESS_S:
            return "the program the chat ran in has quit; the terminal may hold another chat now"
        if pid == program:
            program_started = proc_started
    depth = i if direct_exec else i - 1
    for c in crumbs:
        if c is mine or str(c.get("agent_id") or "") == agent_id or c["at"] <= at:
            continue
        if c.get("helper") is True:
            continue
        other_id = str(c.get("agent_id") or "")
        other_tool_pid = c.get("tool_pid")
        if isinstance(other_tool_pid, int) and other_tool_pid > 0:
            if other_tool_pid != program:
                continue
            other_started = _positive_epoch(c.get("tool_started"))
            started_ok = (
                other_started is None
                or program_started is None
                or abs(other_started - program_started) <= _SAME_PROCESS_S
            )
            if started_ok and program in c["pids"]:
                if other_id and helper_check is not None and helper_check(other_id):
                    continue
                if _shared_daemon_breadcrumb(c, other_id, c["pids"], pid_args_cache):
                    continue
                return f"a newer chat ({other_id or '?'}) has prompted in that program since"
            continue
        if direct_exec:
            span = c["pids"][:2]
            if program not in span:
                continue
            j = span.index(program)
            if j == 1:
                if other_id and agent_id.partition("-")[0] != other_id.partition("-")[0]:
                    continue
                mid_pid = c["pids"][0]
                if started_fn(mid_pid) is not None and is_agent_fn(mid_pid):
                    continue
            if other_id and helper_check is not None and helper_check(other_id):
                continue
            if _shared_daemon_breadcrumb(c, other_id, c["pids"], pid_args_cache):
                continue
            return f"a newer chat ({other_id or '?'}) has prompted in that program since"
        elif len(c["pids"]) > depth and c["pids"][depth] == program:
            if other_id and helper_check is not None and helper_check(other_id):
                continue
            if _shared_daemon_breadcrumb(c, other_id, c["pids"], pid_args_cache):
                continue
            return f"a newer chat ({other_id or '?'}) has prompted in that program since"
    return ""


def has_recorded_screen_link(meta: Mapping[str, Any] | None) -> bool:
    """True when ``meta`` records a non-helper screen tab link (``'mark'`` or ``'turn'``)."""
    return bool(meta and meta.get("terminal_by") in hookshared.TAB_LINK_PROOFS and not meta.get("helper"))


def linked_by_mark(meta: Mapping[str, Any] | None) -> bool:
    """Does a mark on a tab's screen say now which tab the chat runs in?
    Its meta says the tab was proved by a mark, and the very program that drew
    the mark still runs. While that holds, the mark alone answers."""
    if not meta or meta.get("terminal_by") != "mark" or meta.get("helper"):
        return False
    return program_runs(dict(meta))


def linked_by_turn(meta: Mapping[str, Any] | None) -> bool:
    """Does a prompt matched on a tab's screen say now which tab the chat runs in?
    Its meta says ``terminal_by == 'turn'`` and the program that drew the prompt still runs."""
    if not meta or meta.get("terminal_by") != "turn" or meta.get("helper"):
        return False
    return program_runs(dict(meta))


def _screen_link_tid(meta: Mapping[str, Any] | None, by: str) -> str:
    """Recorded terminal id when ``meta`` is an eligible non-helper link of kind ``by``, else ``""``."""
    if by not in ("mark", "turn") or not meta or meta.get("terminal_by") != by or meta.get("helper"):
        return ""
    return str(meta.get("terminal") or "")


def _program_line(meta: Mapping[str, Any], by: str, *, match_pid: int | None = None) -> frozenset[int] | None:
    """PIDs of the live recorded program and its ancestors, or None if the link is not live.

    When ``match_pid`` matches ``program.pid``, returns ``{program.pid}`` without walking
    ``program.parents()`` so single-pane checks never open ancestor ``/proc`` files unnecessarily.
    """
    live = linked_by_mark(meta) if by == "mark" else linked_by_turn(meta)
    if not live:
        return None
    import psutil

    try:
        program = psutil.Process(int(meta["tab_program"][0]))
        if match_pid is not None and program.pid == match_pid:
            return frozenset((program.pid,))
        pids = {program.pid}
        try:
            pids.update(parent.pid for parent in program.parents())
        except (psutil.Error, OSError):
            pass
        return frozenset(pids)
    except (psutil.Error, OSError, KeyError, IndexError, TypeError, ValueError):
        return None


def _proved_by_program(
    meta: Mapping[str, Any] | None,
    pane_pid: int,
    *,
    by: str,
    data_root: Path | None = None,
    tid: str = "",
    panes: Mapping[str, Mapping[str, Any]] | None = None,
) -> bool:
    linked_tid = _screen_link_tid(meta, by)
    if not linked_tid or (tid and linked_tid != tid):
        return False
    assert meta is not None

    def _other_live_pane(panes_map: Mapping[str, Mapping[str, Any]]) -> bool:
        linked_pane = panes_map.get(linked_tid)
        if linked_pane and not linked_pane.get("dead"):
            linked_pid = str(linked_pane.get("pid") or "")
            return linked_pid.isdecimal() and int(linked_pid) != pane_pid
        return False

    if not tid and panes is not None and _other_live_pane(panes):
        return False
    line = _program_line(meta, by, match_pid=pane_pid)
    if line is None:
        return False
    if not tid and panes is None and data_root is not None:
        from . import termlib

        if _other_live_pane(termlib.tmux_panes(data_root)):
            return False
    return pane_pid in line


def proved_by_mark(
    meta: Mapping[str, Any] | None,
    pane_pid: int,
    *,
    data_root: Path | None = None,
    tid: str = "",
    panes: Mapping[str, Mapping[str, Any]] | None = None,
) -> bool:
    """Is the chat the one in the pane whose shell is ``pane_pid``, by a mark
    on the tab's screen?"""
    return _proved_by_program(meta, pane_pid, by="mark", data_root=data_root, tid=tid, panes=panes)


def proved_by_turn(
    meta: Mapping[str, Any] | None,
    pane_pid: int,
    *,
    data_root: Path | None = None,
    tid: str = "",
    panes: Mapping[str, Mapping[str, Any]] | None = None,
) -> bool:
    """Is the chat the one in ``pane_pid`` by a live ``terminal_by == 'turn'`` link?"""
    return _proved_by_program(meta, pane_pid, by="turn", data_root=data_root, tid=tid, panes=panes)


def _iter_mark_metas(data_root: Path) -> list[tuple[str, dict[str, Any]]]:
    """Every non-helper chat in ``data_root`` whose ``meta.json`` currently
    records a screen tab link (``'mark'`` or ``'turn'``), stat-cached once settled."""
    root_key = os.path.normcase(str(data_root))
    now = _crumb_clock()
    with _mark_meta_lock:
        known = _mark_meta_cache.get(root_key, {})
    seen: dict[str, tuple[_MarkStamp, float, dict[str, Any] | None]] = {}
    out: list[tuple[str, dict[str, Any]]] = []
    for _project, folder_agent, folder in chatstore.iter_chats(data_root, has="meta.json", sort=False):
        meta_path = str(folder / "meta.json")
        try:
            st = os.stat(meta_path)
            stamp = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
            cached = known.get(meta_path)
            if (
                cached is not None
                and cached[0] == stamp
                and st.st_mtime_ns / 1e9 + _CRUMB_SETTLED_S < cached[1]
            ):
                read_at, kept = cached[1], cached[2]
            else:
                read_at = now
                raw = _read(Path(meta_path))
                kept = (
                    raw
                    if isinstance(raw, dict) and has_recorded_screen_link(raw)
                    else None
                )
        except OSError:
            continue
        seen[meta_path] = (stamp, read_at, kept)
        if kept is not None:
            agent_id = str(kept.get("agent_id") or folder_agent)
            out.append((agent_id, dict(kept)))
    with _mark_meta_lock:
        _mark_meta_cache[root_key] = seen
    return out


class MarkSnapshot:
    """Per-call snapshot of screen-linked (``'mark'`` and ``'turn'``) chats and tmux panes
    so batch queries never walk chat folders quadratically."""

    def __init__(
        self,
        data_root: Path,
        *,
        candidates: list[tuple[str, dict[str, Any]]] | None = None,
        panes: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> None:
        self.data_root = data_root
        self._root_key = os.path.normcase(str(data_root))
        self._candidates = candidates
        self._panes = panes
        self._owners_cache: dict[tuple[int, str], tuple[str, ...]] = {}
        self._turn_owners_cache: dict[tuple[int, str], tuple[str, ...]] = {}
        self._by_agent: dict[str, dict[str, Any]] | None = None
        self._by_tid: dict[str, dict[str, list[tuple[str, dict[str, Any]]]]] = {}
        self._pid_buckets: dict[
            str,
            tuple[dict[int, list[tuple[str, dict[str, Any]]]], list[tuple[str, dict[str, Any]]]],
        ] = {}
        self._unpinned_ancestors: dict[tuple[str, int], frozenset[int] | None] = {}
        self.args_cache: dict[int, list[str]] = {}

    def matches_root(self, data_root: Path) -> bool:
        return os.path.normcase(str(data_root)) == self._root_key

    def candidates(self) -> list[tuple[str, dict[str, Any]]]:
        if self._candidates is None:
            self._candidates = _iter_mark_metas(self.data_root)
        return self._candidates

    def panes(self) -> Mapping[str, Mapping[str, Any]]:
        if self._panes is None:
            from . import termlib

            self._panes = termlib.tmux_panes(self.data_root)
        return self._panes

    def meta_of(self, agent_id: str) -> dict[str, Any] | None:
        if self._by_agent is None:
            self._by_agent = {aid: meta for aid, meta in self.candidates()}
        return self._by_agent.get(agent_id)

    def _tid_index(self, by: str) -> dict[str, list[tuple[str, dict[str, Any]]]]:
        idx = self._by_tid.get(by)
        if idx is None:
            idx = {}
            for agent_id, meta in self.candidates():
                linked_tid = _screen_link_tid(meta, by)
                if linked_tid:
                    idx.setdefault(linked_tid, []).append((agent_id, meta))
            self._by_tid[by] = idx
        return idx

    def _pid_index(
        self, by: str,
    ) -> tuple[dict[int, list[tuple[str, dict[str, Any]]]], list[tuple[str, dict[str, Any]]]]:
        cached = self._pid_buckets.get(by)
        if cached is not None:
            return cached
        panes_map = self.panes()
        by_pid: dict[int, list[tuple[str, dict[str, Any]]]] = {}
        unpinned: list[tuple[str, dict[str, Any]]] = []
        for linked_tid, entries in self._tid_index(by).items():
            linked_pane = panes_map.get(linked_tid)
            if linked_pane and not linked_pane.get("dead"):
                linked_pid = str(linked_pane.get("pid") or "")
                if linked_pid.isdecimal():
                    by_pid.setdefault(int(linked_pid), []).extend(entries)
                    continue
            unpinned.extend(entries)
        cached = (by_pid, unpinned)
        self._pid_buckets[by] = cached
        return cached

    def _unpinned_matches(self, by: str, meta: dict[str, Any], pane_pid: int) -> bool:
        key = (by, id(meta))
        if key not in self._unpinned_ancestors:
            self._unpinned_ancestors[key] = _program_line(meta, by)
        ancestors = self._unpinned_ancestors[key]
        return ancestors is not None and pane_pid in ancestors

    def _owners_for(
        self,
        pane_pid: int,
        tid: str,
        *,
        by: str,
        cache: dict[tuple[int, str], tuple[str, ...]],
    ) -> list[str]:
        if pane_pid <= 0:
            return []
        key = (pane_pid, tid)
        hit = cache.get(key)
        if hit is not None:
            return list(hit)
        cands = self.candidates()
        if not cands:
            cache[key] = ()
            return []
        prove = proved_by_mark if by == "mark" else proved_by_turn
        matched: set[str] = set()
        if tid:
            shortlist = self._tid_index(by).get(tid)
            if shortlist:
                panes_map = self._panes
                for agent_id, meta in shortlist:
                    if prove(meta, pane_pid, data_root=self.data_root, tid=tid, panes=panes_map):
                        matched.add(agent_id)
        else:
            panes_map = self.panes()
            by_pid, unpinned = self._pid_index(by)
            for agent_id, meta in by_pid.get(pane_pid, ()):
                if prove(meta, pane_pid, data_root=self.data_root, tid="", panes=panes_map):
                    matched.add(agent_id)
            for agent_id, meta in unpinned:
                if self._unpinned_matches(by, meta, pane_pid):
                    matched.add(agent_id)
        owners = tuple(sorted(matched))
        cache[key] = owners
        return list(owners)

    def owners_of(self, pane_pid: int, *, tid: str = "") -> list[str]:
        return self._owners_for(pane_pid, tid, by="mark", cache=self._owners_cache)

    def turn_owners_of(self, pane_pid: int, *, tid: str = "") -> list[str]:
        return self._owners_for(pane_pid, tid, by="turn", cache=self._turn_owners_cache)


def mark_snapshot(
    data_root: Path,
    *,
    candidates: list[tuple[str, dict[str, Any]]] | None = None,
    panes: Mapping[str, Mapping[str, Any]] | None = None,
) -> MarkSnapshot:
    return MarkSnapshot(data_root, candidates=candidates, panes=panes)


@contextmanager
def using_mark_snapshot(
    data_root: Path,
    *,
    candidates: list[tuple[str, dict[str, Any]]] | None = None,
    panes: Mapping[str, Mapping[str, Any]] | None = None,
):
    snap = MarkSnapshot(data_root, candidates=candidates, panes=panes)
    token = _ACTIVE_MARKS.set(snap)
    try:
        yield snap
    finally:
        _ACTIVE_MARKS.reset(token)


def _resolve_marks(
    data_root: Path,
    marks: MarkSnapshot | None = None,
    panes: Mapping[str, Mapping[str, Any]] | None = None,
) -> MarkSnapshot:
    if marks is not None and marks.matches_root(data_root):
        return marks
    active = _ACTIVE_MARKS.get()
    if active is not None and active.matches_root(data_root):
        return active
    return MarkSnapshot(data_root, panes=panes)


def mark_owners_of_pane(
    data_root: Path,
    pane_pid: int,
    *,
    tid: str = "",
    panes: Mapping[str, Mapping[str, Any]] | None = None,
    marks: MarkSnapshot | None = None,
) -> list[str]:
    """Sorted agent IDs of every chat currently proved in ``pane_pid`` by a live mark."""
    return _resolve_marks(data_root, marks, panes).owners_of(pane_pid, tid=tid)


def turn_owners_of_pane(
    data_root: Path,
    pane_pid: int,
    *,
    tid: str = "",
    panes: Mapping[str, Mapping[str, Any]] | None = None,
    marks: MarkSnapshot | None = None,
) -> list[str]:
    """Sorted agent IDs of every chat currently linked to ``pane_pid`` by a live ``turn`` link."""
    return _resolve_marks(data_root, marks, panes).turn_owners_of(pane_pid, tid=tid)


def _program_chain_to_pane(meta: Mapping[str, Any], pane_pid: int) -> list[int]:
    import psutil

    try:
        program = psutil.Process(int(meta["tab_program"][0]))
        chain = [program.pid]
        if program.pid != pane_pid:
            for parent in program.parents():
                chain.append(parent.pid)
                if parent.pid == pane_pid:
                    break
            else:
                return []
        return chain
    except (psutil.Error, OSError, KeyError, IndexError, TypeError, ValueError):
        return []


def _turn_input_why(
    root: Path, agent: str, meta: Mapping[str, Any] | None, pane_pid: int,
    tid: str, crumbs: list[dict[str, Any]], *, marks: MarkSnapshot | None = None,
) -> str:
    """Check the weakest proof against current owners at each input decision."""
    from . import termlib

    if not TURN_ALLOWS_TYPING:
        return WHY_TURN_UNTYPED
    if not meta or _positive_epoch(meta.get("terminal_turn_at")) is None:
        return WHY_TURN_ELSEWHERE
    sid = str(meta.get("terminal") or "")
    snap = _resolve_marks(root, marks)
    pane = snap.panes().get(sid)
    if (not sid or (tid and tid != sid) or not pane or pane.get("dead")
            or str(pane.get("pid")) != str(pane_pid) or not proved_by_turn(meta, pane_pid, tid=sid)):
        return WHY_TURN_ELSEWHERE
    if snap.owners_of(pane_pid, tid=sid) or snap.turn_owners_of(pane_pid, tid=sid) != [agent]:
        return WHY_AMBIGUOUS_TURN
    writer = termlib._codex_tui_agent(dict(pane))
    if writer and writer != agent:
        return WHY_TURN_ELSEWHERE
    candidates = {
        str(c["agent_id"]) for c in crumbs
        if c.get("agent_id") and c["agent_id"] != agent and pane_pid in c["pids"]
        and not c.get("helper") and not c.get("shared_daemon")
    }
    cache: dict[str, bool] = {}
    for other in candidates:
        if _agent_is_helper(root, cache, other):
            continue
        if not occupant_from_breadcrumbs(
            crumbs, other, pane_pid, is_helper=lambda aid: _agent_is_helper(root, cache, aid),
            args_cache=snap.args_cache,
        ):
            return WHY_TURN_ELSEWHERE
    return ""


def occupant_why(
    data_root: Path,
    agent_id: str,
    pane_pid: int,
    crumbs: list[dict[str, Any]] | Callable[[], list[dict[str, Any]]] | None = None,
    *,
    tid: str = "",
    meta_fn: Callable[[Path, str], dict[str, Any] | None] | None = None,
    crumbs_fn: Callable[[Path], list[dict[str, Any]]] | None = None,
    verdict_fn: Callable[..., str] | None = None,
) -> str:
    """'' when ``agent_id`` is proved to run in ``pane_pid``; else why not.
    Order of proof: ``mark > direct process > turn`` (with ``turn`` accepted for
    typing only when ``TURN_ALLOWS_TYPING`` is True)."""
    read_meta = chat_meta if meta_fn is None else meta_fn
    meta = read_meta(data_root, agent_id)
    other_marks = [aid for aid in mark_owners_of_pane(data_root, pane_pid, tid=tid) if aid != agent_id]
    if linked_by_mark(meta):
        if not proved_by_mark(meta, pane_pid, data_root=data_root, tid=tid):
            return WHY_MARKED_ELSEWHERE
        return WHY_AMBIGUOUS_MARK if other_marks else ""
    if other_marks:
        return f"another chat ({other_marks[0]}) is proved in this terminal by a mark on its screen"
    if callable(crumbs):
        loaded = crumbs()
    elif crumbs is not None:
        loaded = crumbs
    else:
        loaded = (process_breadcrumbs if crumbs_fn is None else crumbs_fn)(data_root)
    check = occupant_from_breadcrumbs if verdict_fn is None else verdict_fn
    cache: dict[str, bool] = {}
    token = _HELPER_CHECK.set(lambda aid: _agent_is_helper(data_root, cache, aid))
    try:
        why = check(loaded, agent_id, pane_pid)
    finally:
        _HELPER_CHECK.reset(token)
    if not why:
        return ""
    if linked_by_turn(meta):
        return _turn_input_why(data_root, agent_id, meta, pane_pid, tid, loaded)
    if TURN_ALLOWS_TYPING:
        other_turns = [aid for aid in turn_owners_of_pane(data_root, pane_pid, tid=tid) if aid != agent_id]
        if other_turns:
            return f"another chat ({other_turns[0]}) matched a prompt on this terminal's screen"
    return why


def proved_codex_tab(
    data_root: Path,
    agent: str,
    *,
    meta_fn: Callable[[Path, str], dict[str, Any] | None] | None = None,
    crumbs_fn: Callable[[Path], list[dict[str, Any]]] | None = None,
    verdict_fn: Callable[..., str] | None = None,
) -> str:
    """The one live tmux tab ``agent`` is proved to run in — by a mark on its
    screen when linked_by_mark holds, else by direct process breadcrumbs on a
    pane that no other chat's live mark owns (and by ``turn`` only when
    ``TURN_ALLOWS_TYPING`` is True)."""
    from . import termlib

    panes = termlib.tmux_panes(data_root)
    if not panes:
        return ""
    with using_mark_snapshot(data_root, panes=panes) as marks:
        read_meta = chat_meta if meta_fn is None else meta_fn
        meta = read_meta(data_root, agent)
        if linked_by_mark(meta):
            marked_tid = str((meta or {}).get("terminal") or "")
            pane = panes.get(marked_tid)
            pid = str((pane or {}).get("pid") or "")
            if pane and not pane.get("dead") and pid.isdecimal() and proved_by_mark(meta, int(pid), tid=marked_tid, panes=panes):
                other_marks = [
                    aid
                    for aid in marks.owners_of(int(pid), tid=marked_tid)
                    if aid != agent
                ]
                if other_marks:
                    return ""
                row = termlib.get(data_root, marked_tid)
                if row is not None and row.get("backend") == "tmux":
                    return marked_tid
            return ""
        read_crumbs = process_breadcrumbs if crumbs_fn is None else crumbs_fn
        check = occupant_from_breadcrumbs if verdict_fn is None else verdict_fn
        crumbs = read_crumbs(data_root)
        cache: dict[str, bool] = {}
        matches: list[str] = []
        token = _HELPER_CHECK.set(lambda aid: _agent_is_helper(data_root, cache, aid))
        try:
            for sid, pane in panes.items():
                pid = str(pane.get("pid") or "")
                if pane.get("dead") or not pid.isdecimal():
                    continue
                if marks.owners_of(int(pid), tid=sid):
                    continue
                if not check(crumbs, agent, int(pid)):
                    row = termlib.get(data_root, sid)
                    if row is not None and row.get("backend") == "tmux":
                        matches.append(sid)
        finally:
            _HELPER_CHECK.reset(token)
        if len(matches) == 1:
            return matches[0]
        if matches or not TURN_ALLOWS_TYPING or not linked_by_turn(meta):
            return ""
        turn_tid = str((meta or {}).get("terminal") or "")
        pane = panes.get(turn_tid)
        pid = str((pane or {}).get("pid") or "")
        if not (pane and not pane.get("dead") and pid.isdecimal()):
            return ""
        pid_int = int(pid)
        if _turn_input_why(data_root, agent, meta, pid_int, turn_tid, crumbs, marks=marks):
            return ""
        row = termlib.get(data_root, turn_tid)
        return turn_tid if row is not None and row.get("backend") == "tmux" else ""


def draft_ancestry(
    data_root: Path,
    sid: str,
    agent: str,
    pane_pid: int,
    *,
    meta_fn: Callable[[Path, str], dict[str, Any] | None] | None = None,
    crumbs_fn: Callable[[Path], list[dict[str, Any]]] | None = None,
    verdict_fn: Callable[..., str] | None = None,
) -> list[int]:
    """Process IDs from the chat's verified program up to ``pane_pid`` for
    ``SP_DRAFT_EDITOR`` lookup, or ``[]`` when ``agent`` is not proved in ``sid``."""
    read_meta = chat_meta if meta_fn is None else meta_fn
    meta = read_meta(data_root, agent)
    other_marks = [aid for aid in mark_owners_of_pane(data_root, pane_pid, tid=sid) if aid != agent]
    if linked_by_mark(meta):
        if other_marks or not proved_by_mark(meta, pane_pid, data_root=data_root, tid=sid):
            return []
        assert meta is not None
        return _program_chain_to_pane(meta, pane_pid)
    if other_marks:
        return []
    read_crumbs = process_breadcrumbs if crumbs_fn is None else crumbs_fn
    check = occupant_from_breadcrumbs if verdict_fn is None else verdict_fn
    crumbs = read_crumbs(data_root)
    cache: dict[str, bool] = {}
    token = _HELPER_CHECK.set(lambda aid: _agent_is_helper(data_root, cache, aid))
    try:
        unproved = bool(check(crumbs, agent, pane_pid))
    finally:
        _HELPER_CHECK.reset(token)
    if not unproved:
        own = [c for c in crumbs if str(c.get("agent_id") or "") == agent and pane_pid in c["pids"]]
        if not own:
            return [pane_pid]       # proved by the pane's own command (_resumed_here)
        ancestry = max(own, key=lambda c: c["at"])["pids"]
        return list(ancestry[:ancestry.index(pane_pid) + 1])
    if TURN_ALLOWS_TYPING and linked_by_turn(meta):
        if _turn_input_why(data_root, agent, meta, pane_pid, sid, crumbs):
            return []
        assert meta is not None
        return _program_chain_to_pane(meta, pane_pid)
    return []


def _is_codex(meta: Mapping[str, Any], agent_id: str) -> bool:
    return meta.get("tool") == "codex" or agent_id.startswith("codex-")


def believes_recorded_tab(meta: Mapping[str, Any], agent_id: str) -> bool:
    """Whether the chat's own words settle its tab in a live pane that no other chat marked. Codex and a chat
    found by its screen need the programs that run there to say so too."""
    return not _is_codex(meta, agent_id) and not has_recorded_screen_link(meta)


def recorded_tab_holds(
    meta: Mapping[str, Any],
    agent_id: str,
    tid: str,
    *,
    pane: Mapping[str, Any] | None,
    get_crumbs: Callable[[], list[dict[str, Any]]],
    data_root: Path | None = None,
    marks: MarkSnapshot | None = None,
    helper_cache: dict[str, bool] | None = None,
) -> str:
    """How ``meta``'s recorded ``terminal == tid`` holds now for ``agent_links``:
    ``'mark'``, ``'process'``, ``'terminal'``, ``'turn'``, ``'remembered'``, or ``''``.

    Strength order on a live pane: ``mark > process/terminal > turn``."""
    codex = _is_codex(meta, agent_id)
    was_screen_linked = has_recorded_screen_link(meta)
    live_mark = linked_by_mark(meta)
    live_pane = pane is not None and not pane.get("dead")

    if live_mark:
        if not live_pane:
            if codex:
                return "remembered" if meta.get("codex_tab") == tid else ""
            return "mark"
        assert pane is not None
        pid = str(pane.get("pid") or "")
        if pid.isdecimal() and int(pid) > 0:
            if not proved_by_mark(meta, int(pid), data_root=data_root, tid=tid):
                return ""
            if data_root is not None:
                others = [
                    aid
                    for aid in mark_owners_of_pane(data_root, int(pid), tid=tid, marks=marks)
                    if aid != agent_id
                ]
                if others:
                    return ""
            return "mark"
        return "mark" if not codex else ""

    if not live_pane:
        if codex:
            return "remembered" if meta.get("codex_tab") == tid else ""
        return "" if was_screen_linked else "terminal"

    assert pane is not None
    pid = str(pane.get("pid") or "")
    pid_int = int(pid) if pid.isdecimal() and int(pid) > 0 else 0
    if data_root is not None and pid_int > 0:
        if mark_owners_of_pane(data_root, pid_int, tid=tid, marks=marks):
            return ""
    if not believes_recorded_tab(meta, agent_id):
        if pid_int > 0:
            cache = {} if helper_cache is None else helper_cache
            helper_fn = (lambda aid: _agent_is_helper(data_root, cache, aid)) if data_root is not None else None
            p_cache = marks.args_cache if marks is not None else None
            if not occupant_from_breadcrumbs(get_crumbs(), agent_id, pid_int, is_helper=helper_fn, args_cache=p_cache):
                return "process"
        if linked_by_turn(meta) and pid_int > 0 and proved_by_turn(meta, pid_int, data_root=data_root, tid=tid):
            if data_root is not None:
                other_turns = [
                    aid
                    for aid in turn_owners_of_pane(data_root, pid_int, tid=tid, marks=marks)
                    if aid != agent_id
                ]
                if other_turns:
                    return ""
            return "turn"
        return ""
    return "terminal"


def accept_writer_lock(
    data_root: Path,
    sid: str,
    agent: str,
    *,
    links: Mapping[str, Mapping[str, Any]] | None = None,
    marks: MarkSnapshot | None = None,
) -> str:
    """Keep a process-level TUI writer-lock claim only when no live mark contradicts it:
    a live mark on ``sid`` owns ``sid``, and a chat with a live mark not proving ``sid``
    cannot be claimed on ``sid`` by a process lock."""
    if not agent:
        return ""
    snap = _resolve_marks(data_root, marks)
    meta = snap.meta_of(agent)
    if linked_by_mark(meta):
        panes = snap.panes()
        pane = panes.get(sid)
        pid_raw = str((pane or {}).get("pid") or "")
        if pane and not pane.get("dead") and pid_raw.isdecimal() and int(pid_raw) > 0:
            if not proved_by_mark(meta, int(pid_raw), data_root=data_root, tid=sid, panes=panes):
                return ""
        elif str((meta or {}).get("terminal") or "") != sid:
            return ""
    candidates = snap.candidates()
    if candidates:
        panes = snap.panes()
        pane = panes.get(sid)
        pid_raw = str((pane or {}).get("pid") or "")
        pid = int(pid_raw) if pane and not pane.get("dead") and pid_raw.isdecimal() and int(pid_raw) > 0 else 0
        sid_marks: list[str] = []
        for other_id, other_meta in candidates:
            if not linked_by_mark(other_meta):
                continue
            other_tid = str(other_meta.get("terminal") or "")
            if other_id == agent and other_tid != sid:
                return ""
            if other_tid == sid and (proved_by_mark(other_meta, pid, tid=sid, panes=panes) if pid else True):
                sid_marks.append(other_id)
        if sid_marks and sid_marks != [agent]:
            return ""
    if links is not None:
        here = links.get(sid) or {}
        if here.get("by") == "mark":
            return agent if str(here.get("agent_id") or "") == agent else ""
        if any(
            tid != sid and info.get("by") == "mark" and str(info.get("agent_id") or "") == agent
            for tid, info in links.items()
        ):
            return ""
    return agent


def tab_current_agent(link: Mapping[str, Any] | None, tui_agent: str, *, live: bool = True) -> str:
    """The chat currently shown on a tab, ordering live mark > writer-lock > other link."""
    linked = str((link or {}).get("agent_id") or "")
    if live and (link or {}).get("by") == "mark" and linked:
        return linked
    return tui_agent or linked
