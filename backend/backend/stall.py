"""Why an agent's tab stands still (tk_2a3fd762).

Guarantee: when an agent's tab stands still for a known reason — its program
is not running; it waits for sign-in; it waits for an answer to its own
question; the server has no network; it finished its turn with no work of
its own left while a message waits for it, or the background work it ended
its turn on finished and no new turn came — the tab, the terminal list and
the SP check say that reason and since when it holds. An agent that finished
its turn and waits for the operator, with nothing waiting for it, is not
standing still: ordinary waiting is never a stall.

One function, ``reason``, answers it for the tab list, the SP check and
message delivery alike. Its inputs are what the tab list already reads (the
foreground program, the screen probes of startup questions and Antigravity's
modals, the chat's Stop hook) plus three cheap facts: the messages waiting
for the agent (the message ledger), the processes the agent started in its
turn (psutil, the same on Linux, macOS and Windows) and the server's own
network check (netcheck.py).

Reasons, in the order one tab is told (the first that holds):

- ``not_running``: the tab belongs to an agent and a shell is in front;
- ``signin``: its screen asks for sign-in (termlib.startup_question «login»);
- ``question``: its program asks a question of its own — an update or trust
  question at start, or an Antigravity menu (permission, survey);
- ``offline``: the server's network check fails, and the agent is running;
- ``asleep``: its turn is over (the Stop hook) and no process it started in
  that turn is alive, and either a message has waited for it for
  ``QUIET_S`` with no movement in the tab, or background processes it left
  running at the end of its turn have all ended ``WOKE_S`` ago and no turn
  began since. Claude Code and Codex begin a turn themselves when their
  background work ends; an agent that does not, sleeps.

What is not promised: a reason read from the agent's own words («жду
тесты»), and any reason that needs the screen on a terminal tmux does not
keep (Windows' plain terminals): there only ``not_running``, ``offline`` and
``asleep`` are told.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime
from functools import partial
from typing import TYPE_CHECKING, Any, Callable, NamedTuple

if TYPE_CHECKING:
    from .terminal_limit import DisplayProcesses

REASONS = ("not_running", "signin", "question", "offline", "draft_stuck", "asleep")
#: A message waiting this long for an agent whose turn is over, with no
#: movement in its tab: the operator's rule in the task.
QUIET_S = 30 * 60
#: Background work an agent ended its turn on, all ended this long ago, and
#: no turn since.
WOKE_S = 10 * 60
#: Window after Stop in which a first inspection may still attribute a
#: process created inside [turn_start, stop] to that Stop even when no
#: inspection occurred during the turn itself.
STOP_OBSERVE_WINDOW_S = 60.0
#: Quiet duration (from both turn start and last terminal output) before an
#: open turn whose live prompt is idle with zero live child processes counts
#: as a missed Stop hook.
STOP_MISSED_QUIET_S = 60.0

_QUESTIONS = ("update", "trust", "survey")


def _epoch(stamp: str) -> float | None:
    """A hook's local ISO stamp as epoch seconds."""
    if not stamp:
        return None
    try:
        return datetime.fromisoformat(str(stamp)).timestamp()
    except ValueError:
        return None


def _iso(epoch: float | None) -> str:
    return datetime.fromtimestamp(epoch).isoformat(timespec="seconds") if epoch else ""


# Processes observed alive during an active turn: (began_mark, {pid: create_time}).
_TURN_SEEN: dict[tuple[str, str], tuple[str, dict[int, float]]] = {}
# What each tab's last Stop left running: (stop stamp, {pid: create_time}),
# and when the last of them was seen gone. In memory: after a restart the
# second kind of «asleep» is not told until the agent's next Stop.
_LEFT: dict[tuple[str, str], tuple[str, dict[int, float], float | None]] = {}
_LEFT_LOCK = threading.Lock()
# Tabs whose draft blocked delivery and could not be moved losslessly:
# (str(data_root), sid) -> {"agent_id", "since", "cause"}. Never stores draft text.
_DRAFT_STUCK: dict[tuple[str, str], dict[str, Any]] = {}


def note_draft_stuck(data_root: Any, sid: str, agent_id: str, cause: str, *, since: float | None = None) -> dict[str, Any]:
    """Record that a draft in ``sid`` blocks delivery for ``agent_id`` (never stores draft text)."""
    key = (str(data_root), str(sid))
    at = time.time() if since is None else float(since)
    with _LEFT_LOCK:
        prev = _DRAFT_STUCK.get(key)
        started = prev["since"] if (prev is not None and prev.get("agent_id") == agent_id) else at
        entry = {"agent_id": str(agent_id), "since": started, "cause": str(cause or "draft_stuck")}
        _DRAFT_STUCK[key] = entry
        return dict(entry)


def clear_draft_stuck(data_root: Any, sid: str) -> None:
    with _LEFT_LOCK:
        _DRAFT_STUCK.pop((str(data_root), str(sid)), None)


def draft_stuck_for(data_root: Any, sid: str) -> dict[str, Any] | None:
    with _LEFT_LOCK:
        entry = _DRAFT_STUCK.get((str(data_root), str(sid)))
        return dict(entry) if entry is not None else None


def draft_stuck_entries(data_root: Any) -> list[tuple[str, str]]:
    """Return ``(sid, agent_id)`` pairs currently marked ``draft_stuck`` for ``data_root``."""
    prefix = str(data_root)
    with _LEFT_LOCK:
        return [
            (sid, str(entry.get("agent_id") or ""))
            for (root_key, sid), entry in _DRAFT_STUCK.items()
            if root_key == prefix
        ]


def turn_processes(
    pane_pid: int,
    since: float,
    *,
    until: float | None = None,
    agent_pid: int | None = None,
    display: DisplayProcesses | None = None,
) -> dict[int, float] | None:
    """The live processes under a tab's pane started within ``[since, until]``
    (or at/after ``since`` when ``until`` is None), excluding the agent's own
    process: the work of the turn. MCP servers started with the session are
    older; processes started after Stop are newer. Returns None when the
    process table (or any child's creation time) cannot be read."""
    try:
        import psutil
    except ImportError:
        return None
    try:
        if display is not None:
            births = display.births(int(pane_pid))
            if births is None:
                return None
        else:
            births = {}
            for child in psutil.Process(int(pane_pid)).children(recursive=True):
                try:
                    births[child.pid] = child.create_time()
                except psutil.NoSuchProcess:
                    continue
        return {pid: created for pid, created in births.items()
                if pid != agent_pid and created >= since - 1 and (until is None or created <= until + 1)}
    except (psutil.NoSuchProcess, psutil.AccessDenied, ValueError, IndexError, OSError):
        return None


def _alive(left: dict[int, float], display: DisplayProcesses | None = None) -> bool:
    try:
        import psutil
    except ImportError:
        return True
    for pid, created in left.items():
        try:
            if abs((psutil.Process(pid).create_time() if display is None else display.born(pid)) - created) < 1:
                return True
        except psutil.NoSuchProcess:
            continue
        except (psutil.AccessDenied, OSError, ValueError, IndexError):
            # Cannot prove this process ended: treat conservatively as alive.
            return True
    return False


def _probe_processes(
    processes: Callable[..., dict[int, float] | None] | None,
    since: float,
    until: float | None = None,
) -> dict[int, float] | None:
    if processes is None:
        return None
    if until is not None:
        try:
            return processes(since, until)
        except TypeError:
            return processes(since)
    return processes(since)


def _has_pending_spool(data_root: Any, link: dict[str, Any] | None) -> bool | None:
    """True when undrained capture spool files exist, False when absent or
    empty, and None when the spool cannot be checked (fail closed)."""
    if not data_root or not link:
        return None
    project = str(link.get("project") or "")
    agent = str(link.get("agent_id") or "")
    if not project or not agent:
        return None
    from pathlib import Path
    from . import chatstore, hookshared
    try:
        folder = chatstore.folder(Path(data_root), project, agent)
    except ValueError:
        return None
    return hookshared.has_pending_spool(folder)


def stop_missed(
    item: dict[str, Any],
    *,
    link: dict[str, Any] | None,
    now: float,
    processes: Callable[..., dict[int, float] | None] | None = None,
    has_pending_spool: bool | None = False,
) -> dict[str, Any] | None:
    """Positive proof that an agent's open turn missed its Stop hook.

    Every «unknown» fails closed (returns None): unreadable process table,
    missing screen probe (Windows plain terminals), active busy/modal/question
    screen, helper chats, pending or unreadable capture spool, recent output,
    or any live child process started since the turn began.
    """
    agent = str(item.get("agent_id") or item.get("remembered_agent") or "")
    state = str(item.get("state") or "")
    if not agent or state != "waiting" or not link or link.get("helper") or has_pending_spool is not False:
        return None
    pending_turn = link.get("pending_turn")
    if pending_turn is None:
        return None
    if item.get("startup_question") or item.get("agent_permission") or item.get("agent_error"):
        return None
    if item.get("prompt_idle") is not True:
        return None
    started_raw = str(link.get("pending_started") or "")
    began = _epoch(started_raw or str(link.get("last_active") or ""))
    stopped = _epoch(str(link.get("last_stop") or ""))
    if began is None or (stopped is not None and stopped >= began):
        return None
    moved = float(item.get("last_output") or 0) or None
    if moved is None or now - began < STOP_MISSED_QUIET_S or now - moved < STOP_MISSED_QUIET_S:
        return None
    raw_live = _probe_processes(processes, began, None)
    if raw_live is None:
        return None
    turn_live = {pid: ct for pid, ct in raw_live.items() if began - 1 <= ct <= now + 1}
    if turn_live:
        return None
    return {
        "agent_id": agent,
        "project": str(link.get("project") or item.get("project") or ""),
        "turn": int(pending_turn),
        "started": started_raw,
        "since": _iso(max(began, moved)),
        "sid": str(item.get("id") or ""),
    }


def reason(item: dict[str, Any], *, link: dict[str, Any] | None, now: float,
           offline_since: float | None, waiting_since: float | None,
           processes: Callable[..., dict[int, float] | None] | None = None,
           root: str = "", has_pending_spool: bool | None = False,
           display: DisplayProcesses | None = None) -> dict[str, Any] | None:
    """The reason the agent's tab ``item`` (a row of termlib.listing) stands
    still, or None. ``link``: the chat's link (last_active, last_stop);
    ``waiting_since``: when the oldest message waiting for the agent was
    sent (None: none waits); ``processes(since[, until])``: live processes
    started in that window (turn_processes); ``offline_since``: when the
    server's network check began to fail (None: it does not); ``display``:
    the process table of the list this row is in."""
    agent = str(item.get("agent_id") or item.get("remembered_agent") or "")
    state = str(item.get("state") or "")
    if not agent or state in ("ended", "asleep"):
        return None
    # Observe in-turn processes while the turn is active so Stop later has
    # positive proof of which processes the turn actually started.
    key = (root, str(item.get("id") or ""))
    began_mark = str((link or {}).get("last_active") or "")
    stop_mark = str((link or {}).get("last_stop") or "")
    began = _epoch(began_mark)
    stopped = _epoch(stop_mark)
    if state != "shell" and began is not None and (stopped is None or stopped < began):
        active_procs = _probe_processes(processes, began, None)
        if active_procs is not None:
            in_turn = {pid: ct for pid, ct in active_procs.items() if began - 1 <= ct <= now + 1}
            with _LEFT_LOCK:
                prev = _TURN_SEEN.get(key)
                merged = dict(prev[1]) if prev is not None and prev[0] == began_mark else {}
                merged.update(in_turn)
                _TURN_SEEN[key] = (began_mark, merged)

    moved = float(item.get("last_output") or 0) or None
    if state == "shell":
        return {"code": "not_running", "since": _iso(moved), "screen": "", "agent_id": agent}
    question = str(item.get("startup_question") or "")
    if question == "login":
        return {"code": "signin", "since": _iso(moved), "screen": "", "agent_id": agent}
    permission = item.get("agent_permission") or {}
    if question in _QUESTIONS or permission:
        said = str(permission.get("text") or "") if isinstance(permission, dict) else ""
        kind = question if question in _QUESTIONS else (
            str(permission.get("kind") or "permission") if isinstance(permission, dict) else ""
        )
        out: dict[str, Any] = {"code": "question", "since": _iso(moved), "screen": said, "agent_id": agent}
        if kind:
            out["question"] = kind
        return out
    if offline_since is not None:
        return {"code": "offline", "since": _iso(offline_since), "screen": str((item.get("agent_error") or {}).get("text") or ""),
                "agent_id": agent}
    stuck = draft_stuck_for(root, str(item.get("id") or "")) if root else None
    if stuck is not None and stuck.get("agent_id") == agent:
        return {"code": "draft_stuck", "since": _iso(stuck.get("since")), "screen": "",
                "agent_id": agent, "why": str(stuck.get("cause") or "draft_stuck")}
    if state != "waiting" or not link:
        return None
    if began is None or stopped is None or stopped < began:
        if stop_missed(item, link=link, now=now, processes=processes, has_pending_spool=has_pending_spool) is None:
            return None  # the turn is not over (or cannot be proved finished)
        if waiting_since is not None and now - waiting_since >= QUIET_S and (moved is None or now - moved >= QUIET_S):
            return {"code": "asleep", "since": _iso(max(waiting_since, moved or 0)), "screen": "", "agent_id": agent,
                    "why": "message_waits"}
        return None
    # Positive proof rule: if we cannot read live processes, we do not know
    # whether work of the turn is still running -> never say «asleep».
    raw_live = _probe_processes(processes, began, stopped)
    if raw_live is None:
        return None
    # Only processes created INSIDE [began, stopped] can belong to the finished turn.
    turn_live = {pid: ct for pid, ct in raw_live.items() if began - 1 <= ct <= stopped + 1}
    with _LEFT_LOCK:
        known = _LEFT.get(key)
        if known is None or known[0] != stop_mark:
            # First look after this Stop: only claim processes were left by the turn
            # when we observed them during the turn OR this look is right at Stop.
            seen_turn = _TURN_SEEN.get(key)
            observed_in_turn = seen_turn[1] if seen_turn is not None and seen_turn[0] == began_mark else None
            if observed_in_turn is not None:
                left_at_stop = {
                    pid: ct for pid, ct in turn_live.items()
                    if pid in observed_in_turn or (now - stopped <= STOP_OBSERVE_WINDOW_S)
                }
            elif now - stopped <= STOP_OBSERVE_WINDOW_S:
                left_at_stop = dict(turn_live)
            else:
                left_at_stop = {}
            known = (stop_mark, left_at_stop, None)
        left, gone = known[1], known[2]
        if left and gone is None and not (_alive(left) if display is None else _alive(left, display)):
            gone = now
        _LEFT[key] = (stop_mark, left, gone)
    if turn_live or (left and gone is None):
        return None  # work of the finished turn still runs (or cannot be proved ended): not asleep
    if left and gone is not None and now - gone >= WOKE_S:
        return {"code": "asleep", "since": _iso(gone), "screen": "", "agent_id": agent, "why": "background_ended"}
    if waiting_since is not None and now - waiting_since >= QUIET_S and (moved is None or now - moved >= QUIET_S):
        return {"code": "asleep", "since": _iso(max(waiting_since, moved or 0)), "screen": "", "agent_id": agent,
                "why": "message_waits"}
    return None


_WAITING: dict[str, tuple[float, dict[str, float]]] = {}
_WAITING_TTL_S = 5.0


def waiting_since(data_root: Any) -> dict[str, float]:
    """agent → when its oldest message still waiting for delivery was sent.
    Read from the message ledger at most every few seconds."""
    from . import msgledger
    key = str(data_root)
    at = time.time()
    cached = _WAITING.get(key)
    if cached is not None and at - cached[0] < _WAITING_TTL_S:
        return cached[1]
    out: dict[str, float] = {}
    try:
        rows = msgledger.waiting(data_root)
    except Exception:  # noqa: BLE001 — no ledger: nothing waits
        rows = []
    for row in rows:
        sent = _epoch(str(row.get("sent_at") or ""))
        agent = str(row.get("to_agent") or "")
        if agent and sent is not None:
            out[agent] = min(out.get(agent, sent), sent)
    _WAITING[key] = (at, out)
    return out


def _turn_probe(pid: int, display: DisplayProcesses | None):
    """Share the pane observation between reason and stop_missed in this listing."""
    from functools import cache

    @cache
    def live():
        return turn_processes(pid, 0, display=display)

    # Both callers filter the observation to their own turn window.
    return lambda since, until=None: live()


def annotate(data_root: Any, items: list[dict[str, Any]], links: dict[str, Any],
             pids: dict[str, Any], now_s: float, *, display: DisplayProcesses | None = None) -> None:
    """Put ``stall`` (reason()) on each agent tab of the tab list that stands still."""
    from . import netcheck
    if display is None:
        # One process table for the whole list. Without it psutil read every
        # process of the machine again for each tab: 16,000 files for 30 tabs.
        from .terminal_limit import DisplayProcesses
        display = DisplayProcesses()
    offline = netcheck.down_since()
    waits: dict[str, float] | None = None
    stuck_seen: dict[str, Callable[..., dict[str, Any] | None]] = {}
    for item in items:
        if not (item.get("agent_id") or item.get("remembered_agent")):
            continue
        if waits is None:
            waits = waiting_since(data_root)
        sid = str(item.get("id") or "")
        agent = str(item.get("agent_id") or item.get("remembered_agent") or "")
        pid = pids.get(sid)
        link = links.get(sid)
        proc_fn = _turn_probe(int(pid), display) if pid else None
        pending_spool = _has_pending_spool(data_root, link)
        got = reason(
            item, link=link, now=now_s, offline_since=offline, waiting_since=waits.get(agent),
            processes=proc_fn,
            root=str(data_root),
            has_pending_spool=pending_spool,
            display=display,
        )
        if got:
            item["stall"] = got
        if pid and stop_missed(item, link=link, now=now_s, processes=proc_fn, has_pending_spool=pending_spool):
            # The shared table does not show a process started after it was read:
            # whoever closes the turn asks again, and each time reads this tab's processes anew.
            stuck_seen[agent] = partial(stop_missed, dict(item), link=link, has_pending_spool=pending_spool,
                                        processes=partial(turn_processes, int(pid)))
    seen = {
        str(i.get("agent_id") or i.get("remembered_agent") or ""): i["stall"]
        for i in items
        if (i.get("agent_id") or i.get("remembered_agent")) and i.get("stall")
    }
    # An ended or sleeping tab was not judged: it must not read as «no stall».
    inspected = frozenset(str(i.get("agent_id") or i.get("remembered_agent")) for i in items
                          if (i.get("agent_id") or i.get("remembered_agent"))
                          and i.get("state") not in ("ended", "asleep"))
    # Replace the whole snapshot for this data_root: any agent absent from the
    # latest listing is removed immediately and never lingers for LAST_FRESH_S.
    with _LAST_LOCK:
        _LAST[str(data_root)] = Inspection(now_s, seen, inspected)
        _STUCK[str(data_root)] = (now_s, stuck_seen)


class Inspection(NamedTuple):
    at: float
    stalls: dict[str, dict[str, Any]]
    inspected: frozenset[str]


# The latest tab-list snapshot per data_root.
_LAST: dict[str, Inspection] = {}
# The tabs whose open turn looked stuck, per data_root: (inspected_at, {agent: the same check, fresh}).
_STUCK: dict[str, tuple[float, dict[str, Callable[..., dict[str, Any] | None]]]] = {}
_LAST_LOCK = threading.Lock()
#: An answer older than this is not used without a fresh refresh.
LAST_FRESH_S = 120.0


def _inspect(data_root: Any, **options: Any) -> list[dict[str, Any]]:
    """The tab list, every tab read from one process table: a message send waits for it."""
    from . import termlib
    from .terminal_limit import DisplayProcesses
    return termlib.listing(data_root, display=DisplayProcesses(), **options)


def refresh(data_root: Any) -> dict[str, dict[str, Any]]:
    """Run one fresh tab-list inspection (the single source shared by the tab
    list, SP checkup, and message delivery) and return ``{agent_id: stall}``."""
    items = _inspect(data_root)
    return {
        str(item.get("agent_id") or item.get("remembered_agent") or ""): item["stall"]
        for item in items
        if (item.get("agent_id") or item.get("remembered_agent")) and item.get("stall")
    }


def recent(data_root: Any, now_s: float | None = None) -> Inspection | None:
    """The latest inspection while it is fresh, without a new one. None: nobody
    looked lately, so nothing is known about any agent."""
    now_s = time.time() if now_s is None else now_s
    with _LAST_LOCK:
        snap = _LAST.get(str(data_root))
    return snap if snap is not None and now_s - snap.at <= LAST_FRESH_S else None


def wait_code(data_root: Any, agent: str, now_s: float | None = None, *, refresh_now: bool = False) -> str:
    """The message wait reason of an agent whose tab stands still
    («stall_signin»…), or ''. When ``refresh_now`` is True, refreshes through
    ``refresh()`` first so delivery never depends on an open UI."""
    if refresh_now:
        got = refresh(data_root).get(agent)
        return ("stall_" + str(got.get("code") or "")) if got else ""
    snap = recent(data_root, now_s)
    got = snap.stalls.get(agent) if snap else None
    return "stall_" + str(got.get("code") or "") if got else ""


def for_agent(data_root: Any, agent: str) -> dict[str, Any] | None:
    """The stall of an agent's tab, as the tab list says it (delivery's reason)."""
    return refresh(data_root).get(agent)


def stuck_turn(data_root: Any, agent: str) -> dict[str, Any] | None:
    """Fresh positive-proof answer for whether ``agent`` has a stuck open turn
    whose Stop hook was missed. Runs through ``termlib.listing`` (single source)."""
    _inspect(data_root, fresh_links=True)
    with _LAST_LOCK:
        snap = _STUCK.get(str(data_root))
    confirm = snap[1].get(agent) if snap is not None else None
    return confirm(now=now()) if confirm else None


def forget() -> None:
    """Tests: what the Stops left running, and the last answers."""
    with _LEFT_LOCK:
        _TURN_SEEN.clear()
        _LEFT.clear()
        _DRAFT_STUCK.clear()
    with _LAST_LOCK:
        _LAST.clear()
        _STUCK.clear()
    _WAITING.clear()


def now() -> float:
    return time.time()
