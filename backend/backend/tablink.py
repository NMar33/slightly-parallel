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
import threading
import time
from collections import deque
from contextlib import ExitStack
from pathlib import Path
from typing import Any, Callable, Mapping

from . import chatstore, hookshared
from .file_safety import atomic_write_json

log = logging.getLogger("backend.tablink")

#: Seconds after the meta changed at which the screens are read: the hook
#: writes the print before the tool draws the line, so the first looks are early.
LOOKS_AT_S = (0.15, 0.4, 0.8, 1.5, 3.0, 5.0, 8.0)
#: Lines of a tab's history read with its screen: a reply that streams fast
#: pushes the hook's line off the screen within the seconds a mark lives.
HISTORY_LINES = 200
#: A process's start is known to the second on some systems (Linux counts it from a boot time
#: kept in whole seconds): a mark is this run's only when it was made at least this long after.
PROGRAM_START_SLACK_S = 1.0
#: A mark the server first meets when it is already too old is said as not looked for — while
#: it is this young; an older one is history from before the server ran.
NOT_LOOKED_FOR_S = 3600.0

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


def waiting_mark(meta: Any, now: float) -> tuple[str, str] | None:
    """(tool, print) of the mark a chat's meta waits on, or None: none, too old, or a helper's."""
    if not isinstance(meta, dict) or meta.get("helper"):
        return None
    tool, mark = str(meta.get("tool") or ""), meta.get("tab_mark")
    at = meta.get("tab_mark_at")
    if isinstance(at, bool) or not isinstance(at, (int, float)):
        return None
    age = now - at
    if tool not in hookshared.TAB_MARK_TOOLS or not isinstance(mark, str) or len(mark) != 64:
        return None
    return (tool, mark) if -1.0 <= age <= hookshared.TAB_MARK_S else None


def _read(meta_path: Path) -> Any:
    try:
        return json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None


def tmux_screens(data_root: Path, tool: str) -> dict[str, str | None]:
    """The screen, with some history, of every live tmux tab that has ``tool`` in the foreground."""
    from . import termlib

    programs = hookshared.TAB_MARK_TOOLS[tool][1]
    out: dict[str, str | None] = {}
    for tid, pane in termlib.tmux_panes(data_root).items():
        program = str(pane.get("fg") or "").replace("\\", "/").split("/")[-1].lstrip("-").lower()
        if pane.get("dead") or program not in programs:
            continue
        got = termlib.tmux_read(data_root, "capture-pane", "-p", "-J", "-S", f"-{HISTORY_LINES}", "-t", termlib.PREFIX + tid)
        out[tid] = got.stdout if got.returncode == 0 else None     # not read is not "nothing on it"
    return out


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
                 if process.name().lower() in programs and "app-server" not in process.cmdline()]
        # A program that starts itself again (a launcher and its child of one name) is one program: the outermost.
        outer = [process for process in found if not any(parent in found for parent in process.parents())]
        return (outer[0].pid, outer[0].create_time()) if len(outer) == 1 else None
    except (psutil.Error, OSError, KeyError, ValueError):
        return None


def program_runs(meta: dict[str, Any]) -> bool:
    """Does the program that drew the chat's mark still run (the very process, not a later one with its number)?"""
    import psutil

    try:
        pid, started = meta["tab_program"]
        return abs(psutil.Process(int(pid)).create_time() - float(started)) < 0.01
    except (psutil.Error, OSError, KeyError, TypeError, ValueError):
        return False


def look(data_root: Path, meta_path: Path, *, screens: Screens = tmux_screens, program: Program = tmux_program,
         now: Callable[[], float] = time.time, faults: list[str] | None = None) -> str | None:
    """One look for the mark ``meta_path`` waits on. The tab it was accepted
    for; "" when there is nothing more to wait for (no mark, too old, or
    refused — the mark is then spent); None when nothing can be said yet
    (not on a screen, a screen could not be read, or the tab's program is
    changing): look again. ``faults`` gets a line for each tab whose screen
    could not be read."""
    waiting = waiting_mark(_read(meta_path), now())
    if waiting is None:
        return ""
    tool, mark = waiting
    if not _tabs_showing(_read_screens(screens, data_root, tool, faults), mark, tool):
        return None
    # Who a tab names is decided by one at a time, for all tabs: the lock of the
    # tabs' owners first, a chat's meta lock inside it, never the other way.
    from . import termlib

    owners = termlib.registry_path(data_root).with_name("tablink")
    if not owners.parent.is_dir():
        return ""           # no tab was ever opened here
    with hookshared.locked(owners) as held:
        return _decide(data_root, meta_path, mark, screens, program, now, faults) if held else None


def _read_screens(screens: Screens, data_root: Path, tool: str, faults: list[str] | None) -> Mapping[str, str | None]:
    """One snapshot of the screens; a tab that could not be read is said in ``faults``."""
    shown = screens(data_root, tool)
    if faults is not None:
        faults.extend(f"the screen of tab {tid} could not be read" for tid, screen in sorted(shown.items()) if screen is None)
    return shown


def _decide(data_root: Path, meta_path: Path, mark: str, screens: Screens, program: Program,
            now: Callable[[], float], faults: list[str] | None = None) -> str | None:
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
        return _spent(meta_path, mark, f"on {len(first)} screens")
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
        return _spent(meta_path, mark, f"on other screens now: {', '.join(last)}")
    if not last or runs is None or again != runs:
        return None
    if runs[1] + PROGRAM_START_SLACK_S > made:
        return _spent(meta_path, mark, f"older than the program now in tab {tab}")
    return _change_owner(data_root, meta_path, mark, tab, runs, made, now)


def _tabs_showing(shown: Mapping[str, str | None], mark: str, tool: str) -> list[str]:
    """Every tab of one snapshot of the screens whose hook line shows the mark."""
    return sorted(tid for tid, screen in shown.items() if screen is not None and mark in hookshared.tab_marks_on(screen, tool))


def _spent(meta_path: Path, mark: str, why: str) -> str | None:
    """The mark was seen and refused: it is not to be looked for again. ""
    when it is spent (or is not the waiting mark any more); None when the
    meta could not be locked — the look is made again, and the mark dies of
    age in any case."""
    with hookshared.locked(meta_path) as held:
        if not held:
            return None
        meta = _read(meta_path)
        if isinstance(meta, dict) and meta.get("tab_mark") == mark:
            meta["tab_mark"] = ""
            atomic_write_json(meta_path, meta)
    log.info("tab link by mark: the mark of %s is %s, not accepted", meta_path.parent.name, why)
    return ""


def _change_owner(data_root: Path, meta_path: Path, mark: str, tab: str, runs: tuple[int, float], made: float,
                  now: Callable[[], float]) -> str | None:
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
    with ExitStack() as locks:
        for path in sorted([meta_path, *named], key=str):
            if not locks.enter_context(hookshared.locked(path)):
                return None
        meta = _read(meta_path)
        waiting = waiting_mark(meta, now())
        if waiting is None or waiting[1] != mark:
            return ""
        before = {path: read for path in named if _names(read := _read(path), tab)}
        for other in before.values():
            # A chat proved in this tab, for this run of the program, by a later prompt keeps it:
            # the look for an older mark may come second, the older prompt never wins.
            at = other.get("terminal_mark_at")
            later = isinstance(at, (int, float)) and not isinstance(at, bool) and at >= made
            if later and other.get("terminal_by") == "mark" and other.get("tab_program") == list(runs):
                meta["tab_mark"] = ""
                atomic_write_json(meta_path, meta)
                log.info("tab link by mark: tab %s names a chat with a later prompt, the mark of %s is not accepted",
                         tab, meta_path.parent.name)
                return ""
        at = hookshared.now_dt().isoformat(timespec="microseconds")
        for path, other in before.items():
            for key in ("terminal", "codex_tab"):
                if other.get(key) == tab:
                    other[key], other[key + "_at"] = "", at
            other["terminal_by"] = ""
            atomic_write_json(path, other)
        was = str(meta.get("terminal") or "").strip()
        meta.update({"tab_mark": "", "terminal": tab, "terminal_at": at, "terminal_by": "mark", "terminal_mark_at": made,
                     "tab_mark_tries": 0, "tab_program": list(runs)})
        if meta.get("tool") == "codex":
            meta.update({"codex_tab": tab, "codex_tab_at": at})
        if was and was != tab:
            meta.update({"moved_from": was, "moved_at": at})
        elif meta.get("moved_from") == tab:
            meta.update({"moved_from": "", "moved_at": ""})
        atomic_write_json(meta_path, meta)
    log.info("tab link by mark: %s is in tab %s", meta_path.parent.name, tab)
    return tab


def _names(meta: Any, tab: str) -> bool:
    """Does a chat's meta say the tab is its own?"""
    return isinstance(meta, dict) and tab in (meta.get("terminal"), meta.get("codex_tab"))


def settle(data_root: Path, meta_path: Path, *, screens: Screens = tmux_screens, program: Program = tmux_program,
           now: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep) -> str:
    """Look for the mark until it is settled or too old. The tab, or "".

    However it ends without a tab, a mark that is still the chat's waiting
    one — not accepted, not refused, not replaced — was not found: when a
    look that did read the screens met a fault (a screen that could not be
    read, a look that broke) that is said, whatever ended the looking — the
    list of looks run out, or the mark grown too old on a slow machine."""
    began = _mark_in(_read(meta_path))
    waited, faults = 0.0, []          # the faults of the last look that read the screens
    for at in LOOKS_AT_S:
        sleep(at - waited)
        waited = at
        met: list[str] = []
        try:
            got = look(data_root, meta_path, screens=screens, program=program, now=now, faults=met)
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
    if not began or _mark_in(_read(meta_path)) != began:
        return ""             # spent by a refusal, or another mark is the chat's now: nothing was left unlooked for
    # The mark grew old unseen. That is the ordinary end for a chat that runs outside the
    # tabs; when the tabs' screens could not be read it is a fault, and is said.
    why = "; ".join(dict.fromkeys(faults)) or screens_unreadable(data_root)
    if why:
        _not_looked_for(data_root, meta_path, why)
    else:
        log.info("tab link by mark: the mark of %s was on no tab's screen", meta_path.parent.name)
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


def meta_changed(data_root: Path, path: str) -> None:
    """The file watcher of ``data_root`` saw a chat's meta.json change (its
    thread). When a mark is in it, deal with it — on a thread of its own, one
    per chat at a time.

    No change is lost: one that comes while the chat's thread is at work
    leaves a note under the lock the thread ends under, and the thread reads
    the meta again before it goes — so a new mark written meanwhile is looked
    for. Each mark is dealt with once."""
    data_root, meta_path = Path(data_root), Path(path)
    if not _mark_in(_read(meta_path)):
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
                    _deal_with(data_root, meta_path)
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


def _deal_with(data_root: Path, meta_path: Path) -> None:
    """Look for the mark the meta carries now, unless this server met it already."""
    meta = _read(meta_path)
    mark = _mark_in(meta)
    with _settling_lock:
        if not mark or mark in _met:
            return
        _met.append(mark)
    try:
        if waiting_mark(meta, time.time()) is not None:
            settle(data_root, meta_path)
            return
    except BaseException:
        with _settling_lock:           # not dealt with: a later change of the meta may try this mark again
            if mark in _met:
                _met.remove(mark)
        raise
    # Too old before it was ever looked for: the server was down or late when the hook made it.
    at = meta.get("tab_mark_at")
    age = time.time() - at if isinstance(at, (int, float)) and not isinstance(at, bool) else None
    if age is not None and age <= NOT_LOOKED_FOR_S:
        _not_looked_for(data_root, meta_path, f"the server first saw it {age:.0f} s after it was made")
