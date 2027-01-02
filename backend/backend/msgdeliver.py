"""Typing a message into the chat's terminal (tk_c1caab80).

A message waits in the ledger (msgledger.py) until a way takes it. The
quickest is the chat's own terminal: the capture hook fires only when a
prompt comes in, so an agent left idle would never hear of it otherwise.
The server types a short notice there as one prompt that opens with the
marker, and presses Enter — only when all of this holds:

- the chat has a live terminal in Slightly Parallel's tmux. Claude's meta
  records the terminal. Codex uses the unique tab proven by the hook's
  process breadcrumb after the app-server connection fails;
- the program in front is not a shell (the agent has not quit), and the
  pane is not in copy mode;
- the chat is the one running in that pane now (``occupant_why``): the
  terminal a chat's meta names is only where it was last seen starting, and
  a terminal is reused — a newer chat started there, or a tool that serves
  every session from one shared process (Codex's app-server daemon) handed
  its own terminal to chats that run elsewhere. The hook's breadcrumb (the
  processes above it at the chat's last prompt) must hold the pane's shell,
  the program under it must be the same process still, and no newer chat
  may have prompted from that program since;
- the tool is one whose input line can be read: Claude Code (``❯`` on a
  row inside a framed composer) or Codex (``›`` on the last
  such row, nothing typed under it);
- the active pane has no unregistered tmux client and its window belongs
  to this session alone. The operator's SP views and direct SP terminal
  writes share an input lock with automatic delivery;
- that input line is empty. A faint placeholder counts as empty. Claude
  Code also treats whitespace in its framed composer as empty. Ordinary
  non-space input blocks delivery. Codex keeps its whitespace draft check.
  Codex must also be idle to receive a notice through its terminal.

When in doubt, nothing is typed. A message that waits is tried again on the
server's next round (``retry_waiting``) and is handed over by the hook on the
chat's next prompt, whichever comes first (each takes it once, under the
ledger's lock).

The Stop hook asks the same check before it blocks a Claude Code Stop
(``stop_leaves``, ``GET /api/messages/terminal``): where this server types
into the chat's terminal, now or once the operator's line is empty, the
message is left for that typed prompt, and Claude Code shows no "Stop hook
reported a problem" for it (tk_40450bfa).
"""

from __future__ import annotations

import functools
import logging
import math
import re
import threading
import time
import unicodedata
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator, Literal
from uuid import uuid4

from . import ultralog
from .agentops.freeze import replacing, socket_delivery
from . import app_settings, chatstore, codexdelivery, draftdelivery, drafteditor, msgledger, pingstate, stall, tablink, termlib
from .file_safety import FileSafetyError, acquire_flock, file_stamp
from .hookshared import agent_tool_of, epoch_of, process_started

log = logging.getLogger("sp.messages")

#: Tools whose input line this module can read.
TOOLS = ("claude-code", "codex", "antigravity", "opencode")
_PING_SUBMIT_MARGIN_S = 10
_PING_SUBMIT_TIMEOUT_S = 1.5
from .termlib import (
    _ANTIGRAVITY_PROMPT as _ANTIGRAVITY_PROMPT,
    _CLAUDE_PROMPT as _CLAUDE_PROMPT,
    _CODEX_COLOR as _CODEX_COLOR,
    _CODEX_PROMPT as _CODEX_PROMPT,
    _CODEX_SHORTCUTS as _CODEX_SHORTCUTS,
    _CODEX_STATUS_ROW as _CODEX_STATUS_ROW,
    _INPUT_START_COLUMN as _INPUT_START_COLUMN,
    _OPENCODE_BAR as _OPENCODE_BAR,
    _OPENCODE_INPUT_OFFSET as _OPENCODE_INPUT_OFFSET,
    _RULE as _RULE,
    _SCREEN_PARSE_ERRORS as _SCREEN_PARSE_ERRORS,
    _after_prompt as _after_prompt,
    _antigravity_bottom_rule as _antigravity_bottom_rule,
    _antigravity_busy as _antigravity_busy,
    _antigravity_error as _antigravity_error,
    _antigravity_modal as _antigravity_modal,
    _antigravity_permission as _antigravity_permission,
    _blank as _blank,
    _cells as _cells,
    _claude_draft_frame as _claude_draft_frame,
    _codex_between_rules as _codex_between_rules,
    _codex_bottom_rule as _codex_bottom_rule,
    _codex_composer_end as _codex_composer_end,
    _codex_rule as _codex_rule,
    _codex_rule_like as _codex_rule_like,
    _framed_draft_frame as _framed_draft_frame,
    _input_state as _input_state,
    _is_int as _is_int,
    _is_rule as _is_rule,
    _opencode_bar_col as _opencode_bar_col,
    _opencode_busy as _opencode_busy,
    _opencode_composer_bounds as _opencode_composer_bounds,
    _opencode_draft_frame as _opencode_draft_frame,
    _opencode_input_state as _opencode_input_state,
    _prompt_glyph as _prompt_glyph,
    _styled_cells as _styled_cells,
    _styled_text as _styled_text,
    _text as _text,
    _typed as _typed,
    _valid_cursor as _valid_cursor,
    draft_matches as draft_matches,
    input_empty as input_empty,
    screen_busy as screen_busy,
)


def _display_width(text: str) -> int:
    total = 0
    for ch in text:
        if unicodedata.combining(ch):
            continue
        total += _WIDE_CELL_WIDTH if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return total


def _has_unsafe_draft_chars(text: str) -> bool:
    raw = text.encode("utf-8", errors="replace")
    return bool(drafteditor._CONTROL.search(raw) or drafteditor._MARKER.search(raw))


def _strip_continuation_indent(line: str) -> str:
    prefix = " " * _CONTINUATION_INDENT
    return line[len(prefix):] if line.startswith(prefix) else line


def _screen_draft(screen: str, tool: str, row: int, column: int, width: int) -> tuple[str, bool] | None:
    """Extract the composer draft from physical ``capture-pane -pe`` output.

    Returns ``(text, complete)`` where ``complete`` is True ONLY when the field is
    one row high and shows its line in full, wherever the cursor is (no dim
    placeholder cells, no wrap/scroll near the right edge, and no control chars
    or attachment markers). Spaces at the line's end are not seen, and a tab is
    seen as spaces; when spaces are all that was typed, the cursor tells how many.
    When ``complete`` is False, ``text``
    is the best-effort visible composer text for force-delivery only.
    Uses ``_styled_cells`` so tool suggestions/placeholders are never treated as drafts.
    """
    if not (isinstance(screen, str) and isinstance(tool, str)
            and _is_int(row) and _is_int(column) and _is_int(width) and width > _INPUT_START_COLUMN):
        return None
    raw_lines = screen.splitlines()
    if not raw_lines or not 0 <= row < len(raw_lines):
        return None
    styled_rows = [_styled_cells(line) for line in raw_lines]
    rows = [tuple((ch, dim) for ch, dim, _ in sr) for sr in styled_rows]

    if tool in ("claude-code", "antigravity"):
        glyph = _prompt_glyph(tool)
        if not glyph or row == 0:
            return None
        top = next((i for i in range(row, 0, -1)
                    if _after_prompt(rows[i], glyph) is not None and _is_rule(rows[i - 1])), None)
        if top is None:
            return None
        top_width = len(_text(rows[top - 1]).strip())
        if tool == "antigravity":
            bottom = _antigravity_bottom_rule(rows, top, top_width)
        else:
            bottom = next((i for i in range(len(rows) - 1, row, -1)
                           if len(rule := _text(rows[i]).strip()) >= top_width and all(ch == _RULE for ch in rule)), None)
        if bottom is None or not (top <= row < bottom):
            return None
        if _input_state(screen, tool, cursor_row=top, cursor_column=column) is not False:
            return None
        body0 = _after_prompt(rows[top], glyph)
        if body0 is None:
            return None
        text0 = _text(body0).rstrip(" ")
        has_dim0 = any(dim and not _blank(ch) for ch, dim in body0)
        end_col = _INPUT_START_COLUMN + _display_width(text0)
        if (bottom == top + 1 and row == top and (text0 or column > _INPUT_START_COLUMN) and not has_dim0
                and not _has_unsafe_draft_chars(text0)
                and max(column, end_col) < width - _RIGHT_MARGIN_CELLS):
            return text0 or " " * (column - _INPUT_START_COLUMN), True
        lines = [text0] + [_strip_continuation_indent(_text(r).rstrip(" ")) for r in rows[top + 1:bottom]]
        while len(lines) > 1 and not lines[-1]:
            lines.pop()
        joined = "\n".join(lines).rstrip("\n")
        return (joined, False) if joined.strip() else None

    if tool == "opencode":
        bounds = _opencode_composer_bounds(styled_rows)
        if bounds is None:
            return None
        top, bottom, bar_col, box_end = bounds
        input_end = bottom - 1
        if not (top <= row < input_end):
            return None
        if _opencode_input_state(styled_rows, cursor_row=row, cursor_column=column) is not False:
            return None
        start_col = bar_col + _OPENCODE_INPUT_OFFSET
        right_edge = min(width, box_end)
        non_empty: list[tuple[int, tuple[tuple[str, bool, str], ...], str]] = []
        for idx in range(top, input_end):
            cells = styled_rows[idx][start_col:box_end]
            txt = _styled_text(cells).rstrip(" ")
            if txt:
                non_empty.append((idx, cells, txt))
        # OpenCode draws an empty row above the text and one below it, in a window
        # of any size: one line is a field of three rows, and nothing else is.
        if row == top + 1 and input_end == top + 3 and all(idx == row for idx, _, _ in non_empty):
            cells0 = styled_rows[row][start_col:box_end]
            text0 = _styled_text(cells0).rstrip(" ")
            has_dim0 = any(dim and not _blank(ch) for ch, dim, _ in cells0)
            end_col = start_col + _display_width(text0)
            if ((text0 or column > start_col) and not has_dim0 and not _has_unsafe_draft_chars(text0)
                    and max(column, end_col) < right_edge - _RIGHT_MARGIN_CELLS):
                return text0 or " " * (column - start_col), True
        if not non_empty:
            return None
        return "\n".join(txt for _, _, txt in non_empty), False

    if tool == "codex":
        top = next((i for i in range(len(rows) - 1, -1, -1)
                    if _after_prompt(rows[i], _CODEX_PROMPT) is not None), None)
        if top is None or row < top or column < _INPUT_START_COLUMN:
            return None         # left of the field the cursor marks a line of a menu
        # A first row that shows nothing can make the field unreadable here, though
        # text stands below it: that text is told, and is never called complete.
        state = _input_state(screen, "codex", cursor_column=column)
        if state is True:
            return None
        comp_end = _codex_composer_end(rows, raw_lines, top, cursor_row=row)
        if row >= comp_end:
            return None
        body0 = _after_prompt(rows[top], _CODEX_PROMPT)
        if body0 is None:
            return None
        text0 = _text(body0).rstrip(" ")
        has_dim0 = any(dim and not _blank(ch) for ch, dim in body0)
        end_col = _INPUT_START_COLUMN + _display_width(text0)
        # Without rules one empty row parts the field from the status line; one
        # more is a line of the draft that shows nothing. Under a rule that
        # nothing closes, the field's height is not known.
        parted = _codex_bottom_rule(rows, top) is not None or (
            not _codex_rule(_text(rows[top - 1]).rstrip() if top > 0 else "")
            and top + 2 < len(rows) and not _text(rows[top + 1]).strip() and bool(_text(rows[top + 2]).strip()))
        if (state is False and comp_end == top + 1 and parted and row == top
                and (text0 or column > _INPUT_START_COLUMN) and not has_dim0
                and not _has_unsafe_draft_chars(text0)
                and max(column, end_col) < width - _RIGHT_MARGIN_CELLS):
            return text0 or " " * (column - _INPUT_START_COLUMN), True
        if (text0 and not _blank(text0[0]) and all(dim or _blank(ch) for ch, dim in body0)
                and row == top and column == _INPUT_START_COLUMN and comp_end == top + 1):
            text0 = ""          # Codex's hint: the whole field, with the cursor before it
        lines = [text0] + [_strip_continuation_indent(_text(r).rstrip(" ")) for r in rows[top + 1:comp_end]]
        while len(lines) > 1 and not lines[-1]:
            lines.pop()
        joined = "\n".join(lines).rstrip("\n")
        return (joined, False) if joined.strip() else None

    return None



# ---------------------------------------------------------------------------
# The chat's terminal
# ---------------------------------------------------------------------------


def chat_meta(data_root: Path, agent_id: str) -> dict[str, Any] | None:
    return tablink.chat_meta(data_root, agent_id)


def terminal_of(data_root: Path, agent_id: str) -> str:
    """The terminal the chat's hook last said it started in (its id), ''
    when none. Only a claim: several chats can name one terminal (a reused
    one, a shared Codex daemon), and the page's link (termlib.agent_links)
    gives it to the one active last (a Codex chat only when occupant_why
    proves it there). Who is in the pane now is checked against the
    processes (occupant_why)."""
    return _tab_of(data_root, agent_id, chat_meta(data_root, agent_id) or {})


def _tab_of(data_root: Path, agent_id: str, meta: dict[str, Any]) -> str:
    """The tab the chat's hook named. When it names none (a hook that could
    not see its tab), the one live tab SP itself keeps for this chat, if the
    chat's own program runs in it: a message there runs the hook, and the hook
    names the tab again. Codex has its own search (_codex_terminal)."""
    named = str(meta.get("terminal") or "")
    if named or not meta or meta.get("helper") or meta.get("tool") == "codex":
        return named
    kept = [row["id"] for row in termlib.rows(data_root) if row.get("backend") == "tmux" and not row.get("asleep")
            and termlib.row_agent(row, wake=True) == agent_id]
    panes = termlib.tmux_panes(data_root) if kept else {}
    proved = [sid for sid in kept if (pane := panes.get(sid)) and not pane["dead"] and str(pane["pid"]).isdecimal()
              and not occupant_why(data_root, agent_id, int(pane["pid"]))]
    return proved[0] if len(proved) == 1 else ""


def _client_ids_format(name: str) -> str:
    # Use client_session, not session_id: a non-attached command client
    # can inherit the command's session context.
    return "#{L:#{?#{==:#{client_session}," + name + "},#{client_pid}|,}}"


def _pane(data_root: Path, sid: str) -> dict[str, str] | None:
    name = termlib.PREFIX + sid
    fields = {
        "fg": "#{pane_current_command}", "in_mode": "#{pane_in_mode}", "dead": "#{pane_dead}",
        "pid": "#{pane_pid}", "id": "#{pane_id}", "session": "#{session_id}",
        "active": "#{pane_active}", "window_active": "#{window_active}",
        "linked": "#{window_linked}", "attached": "#{session_attached}",
        "clients": _client_ids_format(name), "cursor_y": "#{cursor_y}", "cursor_x": "#{cursor_x}",
        "width": "#{pane_width}", "sync": "#{synchronize-panes}", "input_off": "#{pane_input_off}",
    }
    got = termlib.tmux_read(data_root, "display-message", "-p", "-t", f"={name}:",
                            "\t".join(fields.values()))
    parts = (got.stdout or "").rstrip("\n").split("\t")
    return dict(zip(fields, parts)) if got.returncode == 0 and len(parts) == len(fields) else None


def _clients_owned(data_root: Path, sid: str, pane: dict[str, str]) -> bool:
    attached, ids = pane["attached"], pane["clients"]
    if not attached.isdecimal() or not re.fullmatch(r"(?:[0-9]+\|)*", ids):
        return False
    pids = {int(pid) for pid in ids.split("|") if pid}
    if len(pids) != int(attached) or not termlib.owns_clients(data_root, sid, pids):
        return False
    if not pids:
        return True
    clients = termlib.tmux_read(data_root, "list-clients", "-t", termlib.PREFIX + sid, "-F", "#{client_pid}")
    listed = (clients.stdout or "").split()
    return clients.returncode == 0 and set(listed) == {str(pid) for pid in pids}


_SAME_PROCESS_S = tablink._SAME_PROCESS_S
_CRUMB_SETTLED_S = tablink._CRUMB_SETTLED_S
_crumb_clock = tablink._crumb_clock
_crumb_cache = tablink._crumb_cache
_HELPER_CHECK: ContextVar[Callable[[str], bool] | None] = tablink._HELPER_CHECK
_pane_is_agent_process = tablink._pane_is_agent_process

linked_by_mark = tablink.linked_by_mark
proved_by_mark = tablink.proved_by_mark
WHY_MARKED_ELSEWHERE = tablink.WHY_MARKED_ELSEWHERE


def process_breadcrumbs(data_root: Path) -> list[dict[str, Any]]:
    """Every chat's own breadcrumb (``.sessions/<folder>/<session>.json``),
    delegated to ``tablink`` while honouring module-level cache/clock overrides."""
    return tablink.process_breadcrumbs(data_root, cache=_crumb_cache, clock=_crumb_clock)


def occupant_from_breadcrumbs(crumbs: list[dict[str, Any]], agent_id: str, pane_pid: int, *,
                              is_helper: Callable[[str], bool] | None = None) -> str:
    return tablink.occupant_from_breadcrumbs(
        crumbs,
        agent_id,
        pane_pid,
        is_helper=is_helper,
        started=process_started,
        pane_is_agent=_pane_is_agent_process,
    )


def occupant_why(data_root: Path, agent_id: str, pane_pid: int,
                 crumbs: list[dict[str, Any]] | None = None) -> str:
    """'' when the chat is the one running in the pane whose shell is
    ``pane_pid``; else why that cannot be said (nothing is typed then)."""
    return tablink.occupant_why(
        data_root,
        agent_id,
        pane_pid,
        crumbs,
        meta_fn=chat_meta,
        crumbs_fn=process_breadcrumbs,
        verdict_fn=occupant_from_breadcrumbs,
    )


def _codex_terminal(data_root: Path, agent: str) -> str:
    """The one tab the chat is proved to run in — by a mark on its screen or
    by the processes above its hook. A conflicting or missing proof cannot
    select a tab."""
    return tablink.proved_codex_tab(
        data_root,
        agent,
        meta_fn=chat_meta,
        crumbs_fn=process_breadcrumbs,
        verdict_fn=occupant_from_breadcrumbs,
    )


#: Why nothing is typed now that passes: the server's next round types it.
WHY_INPUT = "the input line is not empty"
WHY_BUSY = "terminal input is busy"
WHY_UNREADABLE_INPUT = "the input line cannot be read"
WHY_STARTUP = "the agent is waiting for an answer to its startup question"
WHY_PERMISSION = "the agent is waiting for operator permission"
WHY_ACTION = "the agent is waiting for action in agy"
WHY_COPY_MODE = "the terminal is in copy mode"
WHY_FOREIGN = "terminal input is not controlled by Slightly Parallel"
WHY_NO_TERMINAL = "the chat has no live terminal in Slightly Parallel"
WHY_WORKING = "the agent is working or is a helper"
_PASSING = (WHY_INPUT, WHY_COPY_MODE, WHY_BUSY)


# All synchronous draft probes must share the exact same safety policy.
_hard_target = ContextVar("hard_target", default="")


def _close_missed_stop(data_root: Path, agent_id: str, meta: dict[str, Any]) -> bool:
    """Close the chat's open turn when its Stop was missed. Reads every tab and its
    processes, seconds on a busy server: never under a terminal's input lock,
    where the operator's next key waits."""
    if meta.get("pending_turn") is None or meta.get("helper"):
        return False
    stuck = stall.stuck_turn(data_root, agent_id)
    if stuck is None:
        return False
    # A replacement may have begun during the search. It and the close exclude each other.
    with socket_delivery(data_root, str(stuck["sid"])) as available:
        return available and close_stuck_turn(data_root, stuck)


def _check(data_root: Path, agent_id: str, *, idle_only: bool = False,
           columns: int = 0, terminal_sid: str = "",
           draft_text: str | None = None, reject_stash: bool = False,
           draft_probe: bool = False, input_locked: bool = False) -> tuple[str, dict[str, str] | None, str]:
    if termlib.tmux_path() is None:
        return "", None, "no tmux"
    meta = chat_meta(data_root, agent_id)
    if meta is None:
        return "", None, "no such chat"
    tool = str(meta.get("tool") or "")
    if agent_id and _hard_target.get() == agent_id:
        # Ignore only a stale capture flag. Require a readable idle screen on
        # every probe and never close an outstanding turn based on its age.
        # Without a pending turn, the check for a missed Stop below has nothing to close.
        idle_only = True
        meta = {**meta, "pending_turn": None}
    if terminal_sid and tool != "codex":
        return "", None, WHY_NO_TERMINAL
    if not input_locked and _close_missed_stop(data_root, agent_id, meta):
        meta = chat_meta(data_root, agent_id)
        if meta is None:
            return "", None, "no such chat"
    if idle_only and (meta.get("pending_turn") is not None or meta.get("helper")):
        return "", None, WHY_WORKING
    if idle_only and tool == "codex" and not meta.get("prompt_hook"):
        return "", None, WHY_UNREADABLE_INPUT
    if tool not in TOOLS:
        return "", None, f"the chat's tool ({tool or 'unknown'}) has no input line this server can read"
    sid = terminal_sid or _tab_of(data_root, agent_id, meta)
    row = termlib.get(data_root, sid) if sid else None
    if row is None or row.get("backend") != "tmux":
        return "", None, WHY_NO_TERMINAL
    pane = _pane(data_root, sid)
    if pane is None or pane["dead"] != "0":
        return sid, None, "the terminal is gone"
    name = pane["fg"].split("/")[-1].lstrip("-")
    if not name or name in termlib.SHELLS:
        return sid, None, "a shell is in front: the agent is not running there"
    if not pane["pid"].isdecimal():
        return sid, None, "the pane's process cannot be read"
    why = occupant_why(data_root, agent_id, int(pane["pid"]))
    if why:
        return sid, None, why
    if not (re.fullmatch(r"%[0-9]+", pane["id"]) and re.fullmatch(r"\$[0-9]+", pane["session"])
            and re.fullmatch(r"[A-Za-z0-9_./:+-]+", pane["fg"])):
        return sid, None, WHY_FOREIGN
    if pane["active"] != "1" or pane["window_active"] != "1":
        return sid, None, WHY_FOREIGN
    if (not all(re.fullmatch(r"[0-9]+", pane[k]) for k in ("cursor_x", "cursor_y", "width"))
            or int(pane["width"]) <= int(pane["cursor_x"]) or int(pane["width"]) < columns):
        return sid, None, WHY_UNREADABLE_INPUT
    if pane["linked"] != "0" or not _clients_owned(data_root, sid, pane):
        return sid, None, WHY_FOREIGN
    if pane["sync"] != "0":
        return sid, None, "the terminal has synchronized panes"
    if pane["input_off"] != "0":
        return sid, None, "the pane does not accept input"
    if pane["in_mode"] == "1":
        return sid, None, WHY_COPY_MODE
    if pane["in_mode"] != "0":
        return sid, None, WHY_FOREIGN
    if termlib.operator_editing(data_root, sid):
        return sid, None, WHY_BUSY
    try:
        return _check_screen(
            data_root, sid, pane, meta, tool,
            idle_only=idle_only, draft_text=draft_text,
            reject_stash=reject_stash, draft_probe=draft_probe,
        )
    except _SCREEN_PARSE_ERRORS:
        log.warning("screen of %s (%s) could not be parsed; refusing input", sid, agent_id, exc_info=True)
        return sid, None, WHY_UNREADABLE_INPUT


def _check_screen(
    data_root: Path, sid: str, pane: dict[str, str], meta: dict[str, Any], tool: str,
    *, idle_only: bool, draft_text: str | None, reject_stash: bool, draft_probe: bool,
) -> tuple[str, dict[str, str] | None, str]:
    # -J joins wrapped rows and keeps trailing spaces for Codex's draft check.
    screen = termlib.tmux_read(data_root, "capture-pane", "-peJ", "-t", pane["id"])
    display = screen.stdout or ""
    if tool == "antigravity":
        # Check active modals before busy: live agy shows "esc to cancel" in the
        # footer of permission/choice modals too, while bracketed-choice prompts
        # (such as the feedback survey) have no Navigate/esc footer.
        modal = _antigravity_modal(display)
        if modal is not None:
            return sid, None, WHY_PERMISSION if modal[0] == "permission" else WHY_ACTION
        if screen_busy(display, tool):
            return sid, None, WHY_WORKING
    elif tool == "opencode":
        if meta.get("pending_turn") is not None or screen_busy(display, tool):
            return sid, None, WHY_WORKING
    elif idle_only and screen_busy(display, tool):
        return sid, None, WHY_WORKING
    column = int(pane["cursor_x"])
    if draft_text is not None:
        physical = termlib.tmux_read(data_root, "capture-pane", "-pe", "-t", pane["id"])
        y = int(pane["cursor_y"])
        frame = (physical.stdout or "").rstrip("\n")
        lines = frame.split("\n")
        if (physical.returncode or column + 1 >= int(pane["width"]) or not 0 <= y < len(lines)
                or not draft_matches(frame, tool, y, column, draft_text, reject_stash=reject_stash)):
            return sid, None, WHY_INPUT
        return sid, {**pane, "draft_row": lines[y]}, ""
    state = _input_state(display, tool, cursor_column=column) if screen.returncode == 0 else None
    if draft_probe:
        if tool in ("claude-code", "antigravity"):
            physical = termlib.tmux_read(data_root, "capture-pane", "-pe", "-t", pane["id"])
            phys_out = physical.stdout or ""
            composer = _framed_draft_frame(phys_out, int(pane["cursor_x"]), int(pane["cursor_y"]), tool=tool)
            if composer and not physical.returncode:
                return sid, {**pane, "draft_row": composer, "draft_physical": phys_out}, ""
            return sid, None, WHY_INPUT
        if tool == "opencode":
            physical = termlib.tmux_read(data_root, "capture-pane", "-pe", "-t", pane["id"])
            phys_out = physical.stdout or ""
            composer = _opencode_draft_frame(phys_out, int(pane["cursor_x"]), int(pane["cursor_y"]))
            if composer and not physical.returncode:
                return sid, {**pane, "draft_row": composer, "draft_physical": phys_out}, ""
            return sid, None, WHY_INPUT
        if state is not False:
            return sid, None, WHY_INPUT
        physical = termlib.tmux_read(data_root, "capture-pane", "-pe", "-t", pane["id"])
        phys_out = physical.stdout or "" if not physical.returncode else display
        rows = display.split("\n")
        top = next((i for i in range(len(rows) - 1, -1, -1)
                    if _after_prompt(_cells(rows[i]), _CODEX_PROMPT) is not None), None)
        if top is None:
            return sid, None, WHY_UNREADABLE_INPUT
        return sid, {**pane, "draft_row": "\n".join(rows[top:]), "draft_physical": phys_out}, ""
    if state is True and tool in ("claude-code", "antigravity"):
        prompt_glyph = _prompt_glyph(tool)
        # Count joined rows from the physical cursor to the bottom. Wrapped
        # history or frame rules above the cursor can shift its joined index.
        cursor = termlib.tmux_read(data_root, "capture-pane", "-peJ", "-t", pane["id"], "-S", pane["cursor_y"])
        tail = (cursor.stdout or "").split("\n")
        first = _cells(tail[0]) if tail else []
        at = display.count("\n") + 1 - len(tail)
        if (cursor.returncode != 0 or at < 0 or not first or first[0][0] != prompt_glyph
                or _input_state(display, tool, cursor_row=at, cursor_column=column) is not True):
            state = None
    elif state is True and tool == "opencode":
        cursor = termlib.tmux_read(data_root, "capture-pane", "-peJ", "-t", pane["id"], "-S", pane["cursor_y"])
        tail = (cursor.stdout or "").split("\n")
        at = display.count("\n") + 1 - len(tail)
        if (cursor.returncode != 0 or at < 0
                or _input_state(display, tool, cursor_row=at, cursor_column=column) is not True):
            state = None
    elif state is True and idle_only and tool == "codex":
        # The joined screen above can contain wrapped history. Verify the
        # actual cursor row independently of the logical capture indices —
        # read from the row above it, where the composer's top rule is when
        # Codex draws it between two rules.
        above = 1 if int(pane["cursor_y"]) else 0
        cursor = termlib.tmux_read(data_root, "capture-pane", "-peJ", "-t", pane["id"], "-S", str(int(pane["cursor_y"]) - above))
        if (cursor.returncode != 0
                or _input_state(cursor.stdout or "", tool, cursor_row=above, cursor_column=column) is not True):
            state = None
    if state is None:
        return sid, None, WHY_UNREADABLE_INPUT
    if state and _hard_target.get():
        pane = {**pane, "checked_screen": str(hash(display))}
    return (sid, pane, "") if state else (sid, None, WHY_INPUT)


def check(data_root: Path, agent_id: str) -> tuple[str, str]:
    """The chat's terminal and why automatic typing must defer, if anything."""
    sid, _, why = _check(data_root, agent_id)
    return sid, why


def stop_leaves(data_root: Path, agent_id: str) -> tuple[str, str]:
    """(terminal id, why not) for leaving this chat's waiting messages to
    its terminal instead of a Stop hook's block: why is '' when this server
    types them there, now or on a later round. Drafts, recent input and copy
    mode delay it. Every other reason the terminal is
    refused (no live terminal, another chat in the pane, a shell in front)
    keeps the block."""
    if not msgledger.AGENT_RE.match(agent_id or "") or agent_id.startswith("codex-"):
        # This is the Claude Stop hook's blocking-delivery path.
        return "", "not a chat whose terminal this server types into"
    if msgledger.stop_needs_wake(data_root, agent_id):
        return "", "a waiting message cannot be retried in the terminal"
    try:
        sid, why = check(data_root, agent_id)
    except termlib.TmuxError as exc:
        return "", str(exc)
    return sid, "" if why in _PASSING else why


def _submit(data_root: Path, sid: str, pane: dict[str, str], buf: str, *,
            deadline: int | None = None) -> bool | None:
    """True if submitted, False if tmux refused before writing, else uncertain."""
    target = pane["id"]
    return _guarded_pane_action(data_root, sid, pane, f"paste-buffer -p -d -b {buf} -t {target} ; send-keys -t {target} Enter",
                                deadline=deadline)


def _guarded_pane_action(data_root: Path, sid: str, pane: dict[str, str], action: str, *,
                         deadline: int | None = None) -> bool | None:
    target = pane["id"]
    # An immediate format test and synchronous command list in tmux. Native
    # client changes and selection changes cannot get between paste and Enter.
    guards = {
        "#{session_id}": pane["session"], "#{pane_pid}": pane["pid"],
        "#{pane_current_command}": pane["fg"], "#{window_active}": "1", "#{pane_active}": "1",
        "#{window_linked}": "0", "#{pane_dead}": "0", "#{pane_in_mode}": "0", "#{synchronize-panes}": "0", "#{pane_input_off}": "0",
        "#{cursor_y}": pane["cursor_y"], "#{cursor_x}": pane["cursor_x"], "#{pane_width}": pane["width"],
        "#{session_attached}": pane["attached"], _client_ids_format(termlib.PREFIX + sid): pane["clients"],
    }
    condition = "1"
    options = {}
    if deadline is not None:
        # Killing the tmux client does not cancel a command already queued by
        # the server. Have the server check the deadline before pasting too.
        epoch = "#{T:#{l:%s}}"
        condition = f"#{{&&:#{{m/r:^[0-9]+$,{epoch}}},#{{e|<|:{epoch},{deadline}}}}}"
        options["timeout"] = _PING_SUBMIT_TIMEOUT_S
    for key, value in guards.items():
        condition = f"#{{&&:{condition},#{{==:{key},{value}}}}}"
    out = termlib.tmux(data_root, "if-shell", "-F", "-t", target, condition,
                       f"{action} ; display-message -p sent", "display-message -p deferred", **options)
    if out.returncode != 0:
        return None
    result = (out.stdout or "").strip()
    return {"sent": True, "deferred": False}.get(result)


def _submit_checked(data_root: Path, sid: str, pinned: dict[str, str], agent: str, buf: str, *,
                    idle_only: bool = False, columns: int = 0,
                    guard: msgledger.WakeGuard | None = None,
                    submit: Callable[[dict[str, str]], bool | None] | None = None) -> tuple[bool | None, str]:
    # A message fallback pins the tab found by process proof. Keep-alive
    # already selected its tab through its own idle-only check.
    codex_fallback = not idle_only and agent.startswith("codex-")
    current, pane, why = _check(data_root, agent, idle_only=idle_only or codex_fallback, columns=columns,
                              terminal_sid=sid if codex_fallback else "")
    if current != sid or pane is None or any(pane[k] != pinned[k] for k in ("id", "session", "pid")):
        return False, why if current == sid else ""
    if guard and guard.delivery == "hard" and ("checked_screen" not in pane or pane != pinned):
        return False, "the pane or its input changed before submission"
    try:
        with acquire_flock(termlib.input_lock(data_root, sid), timeout_s=0):
            if replacing(data_root, sid) or termlib.operator_editing(data_root, sid):
                return False, WHY_BUSY
            if guard and not guard.allowed(data_root):
                return False, "hard delivery unavailable" if guard.delivery == "hard" else "request no longer available"
            result = _submit(data_root, sid, pane, buf) if submit is None else submit(pane)
            return result, ""
    except FileSafetyError:
        return False, WHY_BUSY


def _type(data_root: Path, sid: str, pinned: dict[str, str], row: dict[str, str],
          guard: msgledger.WakeGuard | None = None) -> tuple[bool | None, str]:
    """Type one message into the pane we hold the lock of: its text goes
    into a tmux buffer first (no input reaches the pane), then one ledger
    write claims it and marks a resend unsafe, then the paste and Enter.
    A cut between any two steps leaves the message retried (nothing typed)
    or uncertain (possibly typed), as with a separate claim and begin."""
    buf = "sp-" + row["id"]
    try:
        loaded = _in_stage("tmux", termlib.tmux)(data_root, "load-buffer", "-b", buf, "-",
                                                 input=msgledger.terminal_text(row, data_root)).returncode == 0
    except termlib.TmuxError as exc:
        return None, str(exc)
    if not loaded:
        return False, ""
    sent: bool | None = None
    try:
        claimed = _in_stage("ledger", msgledger.claim_terminal)(data_root, row["id"], sid, "sending")
        if claimed is None:
            sent = False
            return False, "taken by another way meanwhile"
        try:
            options: dict[str, Any] = {"guard": guard} if guard else {}
            sent, why = _submit_checked(data_root, sid, pinned, claimed["to_agent"], buf, **options)
        except termlib.TmuxError as exc:
            sent, why = None, str(exc)
        _in_stage("ledger", msgledger.finish_terminal)(data_root, row["id"], sent=sent is True, untouched=sent is False)
        return sent, why
    finally:
        if sent is not True:
            _in_stage("tmux", termlib.tmux)(data_root, "delete-buffer", "-b", buf)


def try_terminal(data_root: Path, msg_id: str) -> tuple[bool, str]:
    """Type one waiting message into its chat's terminal, when that is safe.
    (typed, why not)."""
    row = _in_stage("ledger", msgledger.find)(data_root, msg_id)
    if row is None:
        return False, "no such message"
    if row["delivered_via"]:
        return False, f"already delivered ({row['delivered_via']})"
    if row["codex_thread"]:
        return False, codexdelivery.AWAITING_CONFIRMATION
    if row["strayed"]:
        return False, "typed once into a terminal another chat held: its own chat's next prompt or inbox takes it"
    agent = row["to_agent"]
    sid = row["terminal_sid"] or (
        _codex_terminal(data_root, agent) if agent.startswith("codex-") else terminal_of(data_root, agent)
    )
    if not re.fullmatch(r"t[0-9a-f]{8}", sid):
        return False, WHY_NO_TERMINAL
    try:
        with acquire_flock(termlib.delivery_lock(data_root, sid), timeout_s=0):
            return _try_in_pane(data_root, sid, msg_id)
    except FileSafetyError:
        return False, WHY_BUSY


_DRAFT_REDRAW_WAIT_S = 0.04
_DRAFT_REDRAW_ATTEMPTS = 25
_DRAFT_STUCK_LOG_INTERVAL_S = 300.0
_FORCE_CLEAR_MAX_STEPS = 25
_SECONDS_PER_MINUTE = 60
_WIDE_CELL_WIDTH = 2
_CONTINUATION_INDENT = 2
_RIGHT_MARGIN_CELLS = 1

_draft_stuck_log_lock = threading.Lock()
_draft_stuck_logged: dict[tuple[str, str], tuple[str, float]] = {}


def _note_draft_stuck(root: Path, sid: str, agent: str, cause: str) -> None:
    """Record draft_stuck in stall.py and write a throttled warning (never draft text)."""
    stall.note_draft_stuck(root, sid, agent, cause)
    key = (str(root), sid)
    now = time.monotonic()
    should_log = False
    with _draft_stuck_log_lock:
        prev = _draft_stuck_logged.get(key)
        if prev is None or prev[0] != cause or now - prev[1] >= _DRAFT_STUCK_LOG_INTERVAL_S:
            _draft_stuck_logged[key] = (cause, now)
            should_log = True
    if should_log:
        log.warning("draft blocks delivery in %s (%s): %s", sid, agent, cause)


def _clear_draft_stuck(root: Path, sid: str) -> None:
    stall.clear_draft_stuck(root, sid)
    with _draft_stuck_log_lock:
        _draft_stuck_logged.pop((str(root), sid), None)


def _draft_check(root: Path, sid: str, agent: str, **kwargs: Any) -> dict[str, str] | None:
    """The pane for a draft's next step. Its callers hold the input lock."""
    current, pane, _ = _check(root, agent, idle_only=True, terminal_sid=sid if agent.startswith("codex-") else "",
                              input_locked=True, **kwargs)
    return pane if current == sid else None


def _tool_of_agent(agent: str) -> str:
    return agent_tool_of(agent)


def _extract_pane_screen_draft(pane: dict[str, str], tool: str) -> tuple[str, bool] | None:
    physical = pane.get("draft_physical")
    if not isinstance(physical, str) or not physical:
        return None
    try:
        col = int(pane["cursor_x"])
        row = int(pane["cursor_y"])
        width = int(pane["width"])
    except (KeyError, TypeError, ValueError):
        return None
    return _screen_draft(physical, tool, row, col, width)


def _single_line_clear_action(tool: str, target: str) -> str:
    if tool == "codex":
        return f"send-keys -t {target} C-a ; send-keys -t {target} C-k"
    return f"send-keys -t {target} C-e ; send-keys -t {target} C-u"


def _wait_for_empty_composer(root: Path, sid: str, agent: str, identity: tuple[str, ...], revision: int, *,
                             require_claude_stash: bool = False) -> dict[str, str] | None:
    for _ in range(_DRAFT_REDRAW_ATTEMPTS):
        if termlib.operator_revision(root, sid) != revision or termlib.operator_editing(root, sid):
            break
        empty = _draft_check(root, sid, agent)
        if (empty and draftdelivery.pane_identity(empty) == identity
                and (not require_claude_stash or _claude_stash_present(root, empty) is True)):
            return empty
        time.sleep(_DRAFT_REDRAW_WAIT_S)
    return None


def _clear_composer_force(root: Path, sid: str, agent: str, pane: dict[str, str],
                          identity: tuple[str, ...], revision: int, tool: str) -> dict[str, str] | None:
    """Clear a multi-line or unmovable draft strictly after proving it is still present.

    Antigravity treats a second Ctrl+C as process exit, so it is cleared bottom-up
    with guarded Down / Ctrl+E Ctrl+U Backspace steps instead of Ctrl+C.
    """
    if tool != "antigravity":
        if termlib.operator_revision(root, sid) != revision or termlib.operator_editing(root, sid):
            return None
        fresh = _draft_check(root, sid, agent, draft_probe=True)
        if fresh is None or draftdelivery.pane_identity(fresh) != identity:
            return None
        if _guarded_pane_action(root, sid, fresh, f"send-keys -t {fresh['id']} C-c") is not True:
            return None
        return _wait_for_empty_composer(root, sid, agent, identity, revision)

    for _ in range(_FORCE_CLEAR_MAX_STEPS):
        if termlib.operator_revision(root, sid) != revision or termlib.operator_editing(root, sid):
            return None
        empty = _draft_check(root, sid, agent)
        if empty and draftdelivery.pane_identity(empty) == identity:
            return empty
        current = _draft_check(root, sid, agent, draft_probe=True)
        if current is None or draftdelivery.pane_identity(current) != identity:
            return None
        target = current["id"]
        # Move to the bottom composer line when cursor is above it, then clear line + join up.
        phys = current.get("draft_physical") or ""
        cur_y = int(current["cursor_y"])
        at_bottom = True
        if phys:
            rows = [_cells(ln) for ln in phys.splitlines()]
            top = next((i for i in range(cur_y, 0, -1)
                        if _after_prompt(rows[i], _ANTIGRAVITY_PROMPT) is not None and _is_rule(rows[i - 1])), None)
            if top is not None:
                bottom = _antigravity_bottom_rule(rows, top, len(_text(rows[top - 1]).strip()))
                if bottom is not None and cur_y < bottom - 1:
                    at_bottom = False
        action = (f"send-keys -t {target} Down" if not at_bottom
                  else f"send-keys -t {target} C-e ; send-keys -t {target} C-u ; send-keys -t {target} BSpace")
        if _guarded_pane_action(root, sid, current, action) is not True:
            return None
        time.sleep(_DRAFT_REDRAW_WAIT_S)
    return _wait_for_empty_composer(root, sid, agent, identity, revision)


def _move_draft(root: Path, sid: str, agent: str) -> tuple[dict[str, str] | None, draftdelivery.Candidate | None]:
    """Move an idle draft out of the input line before delivery.

    Order:
    1. Wait ``agent.draft_idle_seconds`` (default 60 s) with unchanged screen and revision.
    2. Lossless move first:
       - Claude Code native stash (C-s) when no stash is already present (lossless for
         single-line, multi-line and attachments alike);
       - Screen-copy (primary for all 4 tools, works without SP_DRAFT_EDITOR) when the
         field is one row high and shows its line in full. Spaces at its end may be lost,
         a tab comes back as spaces, and the cursor stands at the end; a line of nothing
         but spaces is cleared and not brought back;
       - External editor (SP_DRAFT_EDITOR) when connected and screen is incomplete.
    3. When lossless move is impossible: emit stall ``draft_stuck`` + throttled warning.
       If ``agent.draft_force_delivery`` is enabled and the same draft stays unchanged for
       ``agent.draft_force_minutes`` (default 45 min), copy the field's visible text to the
       saved drafts with ``lossy=True``, clear the composer, and deliver. That copy is not
       pasted back: the operator takes it from the saved drafts.
    """
    try:
        with acquire_flock(termlib.input_lock(root, sid), timeout_s=0):
            if replacing(root, sid):
                return None, None
            if draftdelivery.holds_tab(root, sid):
                _note_draft_stuck(root, sid, agent, "saved_draft_pending")
                return None, None
            pane = _draft_check(root, sid, agent, draft_probe=True)
            if pane is None:
                return None, None
            revision = termlib.operator_revision(root, sid)
            identity = draftdelivery.pane_identity(pane)
            cfg = app_settings.load(root)
            idle_wait = int(cfg["agent.draft_idle_seconds"])
            if not draftdelivery.observe_editor(root, sid, revision, pane, idle_wait):
                _clear_draft_stuck(root, sid)
                return None, None
            if (_draft_check(root, sid, agent, draft_probe=True) != pane
                    or termlib.operator_revision(root, sid) != revision
                    or termlib.operator_editing(root, sid)):
                return None, None

            tool = _tool_of_agent(agent)
            extracted = _extract_pane_screen_draft(pane, tool)
            connection = _draft_connection(root, sid, agent, pane)
            if connection is not None:
                draftdelivery.make_room(root, sid)      # an editor's key comes before the save
            stuck_cause = "no_editor_connection"

            # Path A: Claude Code native stash (lossless even for multi-line/images).
            if tool == "claude-code" and _claude_stash_present(root, pane) is False:
                moved_claude = _move_claude_native_stash(root, sid, agent, pane, identity, revision, extracted, connection)
                if moved_claude is not None:
                    _clear_draft_stuck(root, sid)
                    return moved_claude
                stuck_cause = "stash_failed"
                if draftdelivery.holds_tab(root, sid):
                    _note_draft_stuck(root, sid, agent, stuck_cause)
                    return None, None       # the stash is in doubt: its copy stays, and nothing more is pressed

            # Path B: Primary lossless screen-copy (all 4 tools, no SP_DRAFT_EDITOR needed).
            if extracted is not None and extracted[1] is True:
                text = extracted[0]
                candidate = draftdelivery.Candidate(agent, tool or "codex", identity, revision, text, 0)
                draftdelivery.save(root, sid, candidate, pane, frame=pane["draft_row"], method="screen")
                fresh = _draft_check(root, sid, agent, draft_probe=True)
                if (fresh != pane or termlib.operator_editing(root, sid)
                        or termlib.operator_revision(root, sid) != revision):
                    draftdelivery.discard_saved(root, sid)
                    return None, None
                cleared = _guarded_pane_action(root, sid, pane, _single_line_clear_action(tool, pane["id"]))
                if cleared is True:
                    empty = _wait_for_empty_composer(root, sid, agent, identity, revision)
                    if empty is not None:
                        _clear_draft_stuck(root, sid)
                        if text.strip():
                            return empty, candidate
                        draftdelivery.discard_saved(root, sid)      # spaces are not brought back
                        return empty, None
                after_clear = _draft_check(root, sid, agent, draft_probe=True)
                if cleared is not False and after_clear != pane:
                    # Some of the line may be gone: what is left on the screen is
                    # no draft to move, and the copy is the only whole one.
                    _note_draft_stuck(root, sid, agent, "clear_failed")
                    return None, None
                draftdelivery.discard_saved(root, sid)
                stuck_cause = "clear_failed"

            # Path C: Secondary lossless external editor (multi-line / wrapped). Claude Code's
            # own stash, path A, has used it already.
            force_on = _hard_target.get() != agent and bool(cfg.get("agent.draft_force_delivery", True))
            force_minutes = int(cfg.get("agent.draft_force_minutes", app_settings.DRAFT_FORCE_DEFAULT_MINUTES))
            force_wait = max(idle_wait, force_minutes * _SECONDS_PER_MINUTE)
            if connection is not None and tool != "claude-code":
                if (draftdelivery.editor_refused(root, sid, revision, connection[1])
                        and not (force_on and draftdelivery.observe_editor(root, sid, revision, pane, force_wait))):
                    # Each editor flickers and moves the cursor. The round of the forced way asks it once more.
                    _note_draft_stuck(root, sid, agent, "transfer_failed")
                    return None, None
                moved_editor = _transfer_via_editor(root, sid, agent, pane, identity, revision, tool, connection)
                if moved_editor is False:
                    # The editor read all of the draft and it stays in the field: the forced way below
                    # would keep only the rows on the screen. Another round may take it whole.
                    if termlib.operator_revision(root, sid) == revision:
                        _note_draft_stuck(root, sid, agent, "transfer_failed")
                    return None, None
                if moved_editor is not None:
                    _clear_draft_stuck(root, sid)
                    return moved_editor
                stuck_cause = "transfer_failed"
                if draftdelivery.holds_tab(root, sid):
                    _note_draft_stuck(root, sid, agent, stuck_cause)
                    return None, None       # the editor took the text: its copy stays, and nothing more is pressed

            # Lossless move was impossible: check hard delivery threshold (same observe_editor clock).
            if not force_on or not draftdelivery.observe_editor(root, sid, revision, pane, force_wait):
                _note_draft_stuck(root, sid, agent, stuck_cause)
                return None, None

            # Hard delivery after threshold: keep the field's text as far as it is seen (nothing
            # of the frame around it), clear the composer, deliver. The operator asked for this
            # delivery even where the copy may be incomplete, so no key waits for one here; and
            # such a copy is never pasted back by itself: it stands among the saved drafts.
            best_text = extracted[0] if extracted is not None else ""
            kept = bool(best_text.strip())       # else a copy in the tab is of an earlier draft: not touched below
            if kept:
                candidate = draftdelivery.Candidate(agent, tool or "codex", identity, revision, best_text, 0)
                draftdelivery.save(root, sid, candidate, pane, frame=pane["draft_row"], method="force", lossy=True)
            empty = _clear_composer_force(root, sid, agent, pane, identity, revision, tool)
            if empty is not None:
                draftdelivery.note_force_delivery(root, agent, force_minutes)
                _clear_draft_stuck(root, sid)
                log.warning("force-moved unmovable draft in %s (%s) after %d min (%s)",
                            sid, agent, force_minutes, stuck_cause)
                if kept:
                    draftdelivery.archive(root, sid, restored=False)
                return empty, None
            if kept and _draft_check(root, sid, agent, draft_probe=True) == pane:
                draftdelivery.discard_saved(root, sid)
            elif kept:
                draftdelivery.archive(root, sid, restored=False)
            _note_draft_stuck(root, sid, agent, "force_clear_failed")
    except (OSError, ValueError, termlib.TmuxError):
        log.warning("could not move the saved terminal draft in %s", sid)
        _note_draft_stuck(root, sid, agent, "draft_error")
    return None, None


def _fallback_visible_text(pane: dict[str, str]) -> str:
    raw = str(pane.get("draft_row") or "")
    lines = raw.splitlines()
    if lines and re.fullmatch(r"\d+:\d+", lines[0].strip()):
        lines = lines[1:]
    return "\n".join(lines).strip()


def _move_claude_native_stash(
    root: Path,
    sid: str,
    agent: str,
    pane: dict[str, str],
    identity: tuple[str, ...],
    revision: int,
    extracted: tuple[str, bool] | None,
    connection: tuple[Path, str] | None,
) -> tuple[dict[str, str], draftdelivery.Candidate] | None:
    if connection is not None:
        exported: list[str] = []

        def accept_export(before: str) -> bool:
            if termlib.operator_editing(root, sid) or termlib.operator_revision(root, sid) != revision or not before:
                return False
            current = _pane(root, sid)
            if current is None or draftdelivery.pane_identity(current) != identity:
                return False
            exported.append(before)
            return True

        if drafteditor.transfer(
            *connection, "verify", "",
            lambda: _draft_editor_key(root, sid, agent, pane), accept_export,
            publish=lambda grant: termlib.commit_operator_action(root, sid, revision, grant),
        ) and exported:
            text = exported[0]
            candidate = draftdelivery.Candidate(agent, "claude-code", identity, revision, text, 0)
            draftdelivery.save(root, sid, candidate, pane, frame=pane["draft_row"], method="claude_stash")
            stashed = _stash_exported_claude(root, sid, agent, pane, revision)
            if stashed is False:
                draftdelivery.discard_saved(root, sid)
            if stashed is not True:
                return None
            empty = _wait_for_empty_composer(root, sid, agent, identity, revision, require_claude_stash=True)
            if empty is not None:
                return empty, candidate
            still = _draft_check(root, sid, agent, draft_probe=True)
            if still is not None and still.get("draft_row") == pane["draft_row"] and _claude_stash_present(root, still) is False:
                draftdelivery.discard_saved(root, sid)
            return None
    if _hard_target.get() == agent:
        return None  # Hard requires a recoverable backup even if the CLI exits.
    # Native C-s stashes and restores losslessly inside Claude Code, but without an exact
    # editor export the fallback disk copy comes only from the screen (unproved end-of-line),
    # so mark it lossy=True in case the native stash is ever lost on restart.
    text = extracted[0] if extracted is not None else _fallback_visible_text(pane)
    candidate = draftdelivery.Candidate(agent, "claude-code", identity, revision, text, 0)
    draftdelivery.save(root, sid, candidate, pane, frame=pane["draft_row"], method="claude_stash", lossy=True)
    fresh = _draft_check(root, sid, agent, draft_probe=True)
    if (fresh is None or fresh != pane or termlib.operator_editing(root, sid)
            or termlib.operator_revision(root, sid) != revision
            or _claude_stash_present(root, fresh) is not False):
        draftdelivery.discard_saved(root, sid)
        return None
    moved = _guarded_pane_action(root, sid, pane, f"send-keys -t {pane['id']} C-s")
    if moved is False:
        draftdelivery.discard_saved(root, sid)
    if moved is not True:
        return None
    empty = _wait_for_empty_composer(root, sid, agent, identity, revision, require_claude_stash=True)
    if empty is not None:
        return empty, candidate
    still = _draft_check(root, sid, agent, draft_probe=True)
    if still is not None and still.get("draft_row") == pane["draft_row"] and _claude_stash_present(root, still) is False:
        draftdelivery.discard_saved(root, sid)
    return None


def _draft_connection(root: Path, sid: str, agent: str, pane: dict[str, str]) -> tuple[Path, str] | None:
    pid = str(pane.get("pid") or "")
    if not pid.isdecimal():
        return None
    for candidate_pid in tablink.draft_ancestry(
        root,
        sid,
        agent,
        int(pid),
        meta_fn=chat_meta,
        crumbs_fn=process_breadcrumbs,
        verdict_fn=occupant_from_breadcrumbs,
    ):
        if connection := drafteditor.connection(root, sid, candidate_pid):
            return connection
    return None


def _transfer_via_editor(
    root: Path,
    sid: str,
    agent: str,
    pane: dict[str, str],
    identity: tuple[str, ...],
    revision: int,
    tool: str,
    connection: tuple[Path, str],
) -> tuple[dict[str, str], draftdelivery.Candidate] | Literal[False] | None:
    """False: the whole draft was read and is still in the field, with no copy."""
    opencode = tool == "opencode"
    candidate = None

    def accept(text: str) -> bool:
        nonlocal candidate
        if termlib.operator_editing(root, sid) or termlib.operator_revision(root, sid) != revision:
            return False
        current = _pane(root, sid)
        if current is None or draftdelivery.pane_identity(current) != identity:
            return False
        if not text:
            return False
        candidate = draftdelivery.Candidate(agent, tool or "codex", identity, revision, text, 0)
        draftdelivery.save(
            root, sid, candidate, pane,
            method="editor",
        )
        return termlib.operator_revision(root, sid) == revision and not termlib.operator_editing(root, sid)

    mode = "verify" if opencode else "stash"
    taken = drafteditor.transfer(*connection, mode, "",
                                 lambda: _draft_editor_key(root, sid, agent, pane), accept,
                                 publish=lambda grant: termlib.commit_operator_action(root, sid, revision, grant),
                                 declined=_editor_declined(agent),
                                 refused=lambda: draftdelivery.refuse_editor(root, sid, revision, connection[1]))
    if taken is False and candidate is not None:
        draftdelivery.discard_saved(root, sid)      # the copy of this very try: the draft is still in the field
        return False
    if taken is not True:
        return None
    if opencode:
        cleared = _clear_exported_opencode(root, sid, agent, pane, revision)
        if cleared is False:
            draftdelivery.discard_saved(root, sid)
        if cleared is not True:
            return None
    empty = _wait_for_empty_composer(root, sid, agent, identity, revision)
    if empty is not None and candidate is not None:
        return empty, candidate
    return None


def _claude_stash_present(root: Path, pane: dict[str, str]) -> bool | None:
    frame = termlib.tmux_read(root, "capture-pane", "-p", "-t", pane["id"])
    if frame.returncode or not frame.stdout:
        return None
    return "draft stashed" in frame.stdout.lower()


def _stash_exported_claude(root: Path, sid: str, agent: str, before: dict[str, str], revision: int) -> bool | None:
    """Was the draft stashed? None: tmux did not tell whether the key went."""
    for _ in range(_DRAFT_REDRAW_ATTEMPTS):
        if termlib.operator_revision(root, sid) != revision or termlib.operator_editing(root, sid):
            return False
        current = _draft_check(root, sid, agent, draft_probe=True)
        if (current and draftdelivery.pane_identity(current) == draftdelivery.pane_identity(before)
                and current["draft_row"] == before["draft_row"] and _claude_stash_present(root, current) is False):
            return _guarded_pane_action(root, sid, current, f"send-keys -t {current['id']} C-s")
        time.sleep(_DRAFT_REDRAW_WAIT_S)
    return False


def _clear_exported_opencode(root: Path, sid: str, agent: str, before: dict[str, str], revision: int) -> bool | None:
    for _ in range(_DRAFT_REDRAW_ATTEMPTS):
        if termlib.operator_revision(root, sid) != revision or termlib.operator_editing(root, sid):
            return False
        current = _draft_check(root, sid, agent, draft_probe=True)
        if (current and draftdelivery.pane_identity(current) == draftdelivery.pane_identity(before)
                and current["draft_row"] == before["draft_row"]):
            return _guarded_pane_action(root, sid, current, f"send-keys -t {current['id']} C-c")
        time.sleep(_DRAFT_REDRAW_WAIT_S)
    return False


def _editor_declined(agent: str) -> int:
    """How SP's editor exits when it leaves the draft alone. After an error
    Antigravity shows the error in place of the draft until a key is pressed.
    After 0 it reads the draft again: a folded paste is unfolded, empty lines
    at the end are cut."""
    return 0 if _tool_of_agent(agent) == "antigravity" else 1


def _draft_editor_key(root: Path, sid: str, agent: str, pane: dict[str, str]) -> bool | None:
    if termlib.operator_editing(root, sid):
        return False
    if _tool_of_agent(agent) == "opencode":
        action = f"send-keys -t {pane['id']} C-x ; send-keys -t {pane['id']} e"
    else:
        action = f"send-keys -t {pane['id']} C-g"
    return _guarded_pane_action(root, sid, pane, action)


def _frame_body(frame: str) -> str:
    """Composer text rows without the leading ``row:col`` cursor line."""
    lines = frame.splitlines()
    if lines and re.fullmatch(r"\d+:\d+", lines[0].strip()):
        return "\n".join(lines[1:])
    return frame


def _retire_automatic(root: Path, sid: str, record: dict[str, Any]) -> None:
    """SP gives up bringing the draft back. Never raises: the round that calls
    it has other chats' messages to deliver, and the copy is safe where it is."""
    draftdelivery.manual(root, sid)
    if record.get("lossy"):
        try:
            draftdelivery.archive(root, sid, restored=False)
        except OSError:
            log.warning("the kept draft of %s stays the tab's: it could not be moved among the saved ones", sid)


def _paste_and_verify_screen(
    root: Path,
    sid: str,
    agent: str,
    pane: dict[str, str],
    identity: tuple[str, ...],
    text: str,
    revision: int,
    *,
    tool: str,
    lossy: bool,
) -> bool:
    if not text:
        return True
    buf = f"sp-draft-{sid}"
    target = pane["id"]
    if termlib.tmux(root, "load-buffer", "-b", buf, "-", input=text).returncode != 0:
        return False
    try:
        if (_draft_check(root, sid, agent) != pane or termlib.operator_editing(root, sid)
                or termlib.operator_revision(root, sid) != revision):
            return False
        if _guarded_pane_action(root, sid, pane, f"paste-buffer -p -d -b {buf} -t {target}") is not True:
            return False
        for _ in range(_DRAFT_REDRAW_ATTEMPTS):
            if termlib.operator_revision(root, sid) != revision:
                break
            verified = _draft_check(root, sid, agent, draft_probe=True)
            if verified and draftdelivery.pane_identity(verified) == identity:
                if lossy:
                    return True
                got = _extract_pane_screen_draft(verified, tool)
                if got is not None and got[1] is True and got[0] == text:
                    return True
            time.sleep(_DRAFT_REDRAW_WAIT_S)
        return False
    finally:
        termlib.tmux(root, "delete-buffer", "-b", buf)


def restore_draft(root: Path, sid: str, *, automatic: draftdelivery.AutomaticRestore | None = None) -> bool:
    """Recover into a proved empty editor, leaving the saved copy on any ambiguity."""
    record: dict[str, Any] | None = None
    try:
        if automatic is not None and replacing(root, sid):
            return False
        if waiting := draftdelivery.saved(root, sid):
            owner = str(waiting.get("agent_id") or "")
            _close_missed_stop(root, owner, chat_meta(root, owner) or {})
        with acquire_flock(termlib.input_lock(root, sid), timeout_s=0):
            if automatic is not None and replacing(root, sid):
                return False
            record = draftdelivery.saved(root, sid)
            if not record:
                draftdelivery.manual(root, sid)
                return False
            agent, text = str(record.get("agent_id") or ""), record["text"]
            tool = str(record.get("tool") or _tool_of_agent(agent))
            method = str(record.get("method") or "")
            is_lossy = bool(record.get("lossy")) or method == "force"
            revision = termlib.operator_revision(root, sid)
            if automatic is not None and automatic.revision != revision:
                _retire_automatic(root, sid, record)
                return False
            screen_restore = method in ("screen", "force") or (is_lossy and method != "claude_stash")
            editor_restore = (not screen_restore
                              and method != "claude_stash"
                              and record.get("tool") in ("codex", "antigravity", "opencode"))
            if editor_restore and automatic is not None and automatic.verifying:
                if _verify_codex_draft(root, sid, agent, automatic.pane, text, revision):
                    draftdelivery.forget(root, sid)
                    return True
                if time.monotonic() >= automatic.settle_until:
                    draftdelivery.manual(root, sid)
                return False
            if not screen_restore and not editor_restore and automatic is not None and record.get("frame"):
                restored = _draft_check(root, sid, agent, draft_probe=True)
                if (restored and draftdelivery.pane_identity(restored) == automatic.pane
                        and _frame_body(restored["draft_row"]) == _frame_body(record["frame"])
                        and _claude_stash_present(root, restored) is False):
                    draftdelivery.forget(root, sid)
                    return True
                if automatic.verifying:
                    if time.monotonic() >= automatic.settle_until:
                        _retire_automatic(root, sid, record)
                    return False
            current, pane, why = _check(root, agent, idle_only=True, terminal_sid=sid if agent.startswith("codex-") else "",
                                        input_locked=True)
            if pane is None or current != sid:
                if automatic is not None:
                    mapped = _pane(root, sid)
                    meta = chat_meta(root, agent) or {}
                    same_pane = mapped is not None and draftdelivery.pane_identity(mapped) == automatic.pane
                    settling = why in (WHY_INPUT, WHY_UNREADABLE_INPUT) and time.monotonic() < automatic.settle_until
                    busy = why in (WHY_WORKING, WHY_BUSY) or meta.get("pending_turn") is not None
                    if not (same_pane and (busy or settling)):
                        _retire_automatic(root, sid, record)
                return False
            identity = draftdelivery.pane_identity(pane)
            if automatic is not None and identity != automatic.pane:
                _retire_automatic(root, sid, record)
                return False
            if screen_restore:
                ok_screen = _paste_and_verify_screen(root, sid, agent, pane, identity, text, revision,
                                                     tool=tool, lossy=is_lossy)
                if is_lossy:
                    draftdelivery.archive(root, sid, restored=ok_screen)
                    return ok_screen
                if ok_screen:
                    draftdelivery.forget(root, sid)
                    return True
                draftdelivery.manual(root, sid)
                return False
            if editor_restore:
                restored = _restore_codex_draft(root, sid, agent, pane, text, revision)
                if restored is True:
                    if _verify_codex_draft(root, sid, agent, identity, text, revision, attempts=_DRAFT_REDRAW_ATTEMPTS):
                        draftdelivery.forget(root, sid)
                        return True
                    if automatic is not None:
                        # A confirmation on a later frame cannot insert the draft again.
                        draftdelivery.verify_when_ready(root, sid, automatic)
                        return False
                if restored is False or automatic is None or time.monotonic() >= automatic.settle_until:
                    draftdelivery.manual(root, sid)
                return False
            target = pane["id"]
            stash = _claude_stash_present(root, pane)
            if stash is None:
                if automatic is None or time.monotonic() >= automatic.settle_until:
                    _retire_automatic(root, sid, record)
                return False
            native = stash and record.get("tool") == "claude-code" and list(identity) == record.get("pane")
            if stash and not native:
                _retire_automatic(root, sid, record)
                return False
            if not native and is_lossy:
                _retire_automatic(root, sid, record)
                return False
            buf = f"sp-draft-{sid}"
            if native:
                action = f"send-keys -t {target} C-s"
            else:
                if termlib.tmux(root, "load-buffer", "-b", buf, "-", input=text).returncode != 0:
                    _retire_automatic(root, sid, record)
                    return False
                action = f"paste-buffer -p -d -b {buf} -t {target}"
            try:
                if (_draft_check(root, sid, agent) != pane or termlib.operator_editing(root, sid)
                        or termlib.operator_revision(root, sid) != revision):
                    _retire_automatic(root, sid, record)
                    return False
                if _guarded_pane_action(root, sid, pane, action) is not True:
                    _retire_automatic(root, sid, record)
                    return False
                if native and record.get("frame") and automatic is not None:
                    draftdelivery.verify_when_ready(root, sid, automatic)
                    return False
                for _ in range(_DRAFT_REDRAW_ATTEMPTS):
                    if termlib.operator_revision(root, sid) != revision:
                        break
                    frame = record.get("frame")
                    verified = (_draft_check(root, sid, agent, draft_probe=True) if frame
                                else _draft_check(root, sid, agent, draft_text=text))
                    if (verified and draftdelivery.pane_identity(verified) == identity
                            and (not frame or _frame_body(verified["draft_row"]) == _frame_body(frame))
                            and _claude_stash_present(root, verified) is False):
                        draftdelivery.forget(root, sid)
                        return True
                    time.sleep(_DRAFT_REDRAW_WAIT_S)
            finally:
                if not native:
                    termlib.tmux(root, "delete-buffer", "-b", buf)
            _retire_automatic(root, sid, record)
    except FileSafetyError:
        return False
    except (OSError, ValueError, termlib.TmuxError):
        if record is not None:
            _retire_automatic(root, sid, record)
        else:
            draftdelivery.manual(root, sid)
        log.warning("could not restore the saved terminal draft in %s", sid)
    return False


def restore_saved_draft(root: Path, sid: str) -> bool:
    try:
        with acquire_flock(termlib.delivery_lock(root, sid), timeout_s=0):
            return restore_draft(root, sid)
    except FileSafetyError:
        return False


def _restore_codex_draft(root: Path, sid: str, agent: str, pane: dict[str, str], text: str, revision: int) -> bool | None:
    connection = _draft_connection(root, sid, agent, pane)
    if connection is None:
        return False
    if _draft_check(root, sid, agent) != pane:
        return None

    def unchanged() -> bool:
        return termlib.operator_revision(root, sid) == revision and not termlib.operator_editing(root, sid)

    def accept(before: str) -> bool:
        return not before and unchanged()

    if text.rstrip() == text:
        restored = drafteditor.transfer(
            *connection, "restore", text, lambda: _draft_editor_key(root, sid, agent, pane), accept,
            publish=lambda grant: termlib.commit_operator_action(root, sid, revision, grant),
            declined=_editor_declined(agent),
        )
    else:
        # The external editor import trims trailing whitespace. Bracketed
        # paste can preserve it, and the editor then exports it for comparison.
        buf = f"sp-draft-{sid}"
        target = pane["id"]
        if termlib.tmux(root, "load-buffer", "-b", buf, "-", input=text).returncode != 0:
            return False
        try:
            if not unchanged() or _draft_check(root, sid, agent) != pane:
                return None
            restored = _guarded_pane_action(root, sid, pane, f"paste-buffer -p -d -b {buf} -t {target}")
            if restored is False:
                return None
        finally:
            termlib.tmux(root, "delete-buffer", "-b", buf)
    return restored is True


def _verify_codex_draft(root: Path, sid: str, agent: str, identity: tuple[str, ...], text: str, revision: int, *,
                        attempts: int = 1) -> bool:
    def unchanged() -> bool:
        return termlib.operator_revision(root, sid) == revision and not termlib.operator_editing(root, sid)

    for attempt in range(attempts):
        if not unchanged():
            return False
        current = _draft_check(root, sid, agent, draft_probe=True)
        if current and draftdelivery.pane_identity(current) == identity:
            connection = _draft_connection(root, sid, agent, current)
            return connection is not None and drafteditor.transfer(
                *connection, "verify", "", lambda pinned=current: _draft_editor_key(root, sid, agent, pinned),
                lambda before: before == text and unchanged(),
                publish=lambda grant: termlib.commit_operator_action(root, sid, revision, grant),
                declined=_editor_declined(agent),
            ) is True
        if attempt + 1 < attempts:
            time.sleep(_DRAFT_REDRAW_WAIT_S)
    return False


def _try_in_pane(data_root: Path, sid: str, msg_id: str) -> tuple[bool, str]:
    guard = msgledger.WakeGuard()
    row = _in_stage("ledger", msgledger.find)(data_root, msg_id, guard)
    if row is None or row["delivered_via"]:
        return False, "taken by another way meanwhile"
    if row["codex_thread"]:
        return False, codexdelivery.AWAITING_CONFIRMATION
    if row["terminal_sid"] == sid:
        # We hold the pane lock, so its previous sender is gone. The claim
        # itself tells us whether we can retry or may still see a prompt.
        _in_stage("ledger", msgledger.finish_terminal)(data_root, msg_id)
        row = _in_stage("ledger", msgledger.find)(data_root, msg_id)
        if row is None or row["delivered_via"] or not msgledger.retryable(row):
            return False, "the earlier terminal send may have landed; the inbox or next prompt takes it"
    if row["terminal_state"]:
        return False, "this message already has a terminal send"
    if guard.delivery == "soft":
        return False, "waiting for the next prompt or inbox read"
    if guard.delivery != "hard":
        return _send_in_pane(data_root, sid, row, guard)
    if not guard.allowed(data_root):
        return False, "hard delivery unavailable"
    token = _hard_target.set(row["to_agent"])
    try:
        return _send_in_pane(data_root, sid, row, guard)
    finally:
        _hard_target.reset(token)


def _send_in_pane(data_root, sid, row, guard):
    agent = row["to_agent"]
    codex = agent.startswith("codex-")
    current, pane, why = _check(data_root, agent, idle_only=codex, terminal_sid=sid if codex else "")
    moved = None
    if current == sid and pane is None and why == WHY_INPUT:
        if not guard.allowed(data_root):
            return False, "request no longer available"
        pane, moved = _move_draft(data_root, sid, agent)
    else:
        _clear_draft_stuck(data_root, sid)
    if pane is None:
        return False, why
    if current != sid:
        return False, "the chat's terminal changed"
    draftdelivery.forget_refused_editor(data_root, sid)
    ok: bool | None = False
    try:
        if guard.bound:
            ok, why = _type(data_root, sid, pane, row, guard)
        else:
            ok, why = _type(data_root, sid, pane, row)
    finally:
        if moved is not None:
            draftdelivery.keep_for_automatic_restore(data_root, sid, moved)
    if ok is True:
        return True, ""
    if ok is False:
        return False, why or "the pane or its input changed before submission"
    return False, why or "tmux did not confirm the submission"


# -- where a delivery attempt spends its time (the measurement log only) --

#: Per thread, while try_delivery measures: ms per named stage, each stage's
#: own time (a stage inside another is taken out of the outer one).
_stages = threading.local()


@contextmanager
def _stage(name: str) -> Iterator[None]:
    record = getattr(_stages, "record", None)
    if record is None:
        yield
        return
    opened: list[list[float]] = _stages.open
    frame = [time.perf_counter(), 0.0]     # started, time of stages inside
    opened.append(frame)
    try:
        yield
    finally:
        opened.pop()
        took = (time.perf_counter() - frame[0]) * 1000
        record[name] = record.get(name, 0.0) + took - frame[1]
        if opened:
            opened[-1][1] += took


def _in_stage(name: str, fn: Callable[..., Any]) -> Callable[..., Any]:
    def staged(*args: Any, **kwargs: Any) -> Any:
        with _stage(name):
            return fn(*args, **kwargs)
    return staged


def _staged(name: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    def wrap(fn: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(fn)
        def staged(*args: Any, **kwargs: Any) -> Any:
            with _stage(name):
                return fn(*args, **kwargs)
        return staged
    return wrap


def try_delivery(data_root: Path, msg_id: str) -> tuple[bool, str]:
    if not ultralog.enabled():
        return _try_delivery(data_root, msg_id)
    started = time.perf_counter()
    reason = "error"
    ok = False
    seen: dict[str, str] = {}
    _stages.record = {}
    _stages.open = []
    try:
        ok, why = _try_delivery(data_root, msg_id, seen)
        # The reason as the recipient's own kind of chat names it: a Claude
        # Code chat's refusals are not a Codex thread's.
        reason = "sent" if ok else waiting_reason(seen.get("agent", ""), why)
    finally:
        total = ultralog.elapsed(started)
        stages = {k: round(v, 3) for k, v in (_stages.record or {}).items()}
        stages["other"] = round(max(0.0, total - sum(stages.values())), 3)
        _stages.record = None
        ultralog.emit("delivery", ms=total, delivered=ok, reason=reason, agent=seen.get("agent", ""), stages=stages,
                      attempt=_attempt(data_root, msg_id, ok, reason))
    return ok, why


#: message → (the reason it last failed for, how many times in a row).
_failing: dict[tuple[str, str], tuple[str, int]] = {}


def _attempt(data_root: Path, msg_id: str, ok: bool, reason: str) -> int:
    """Which try in a row this is for the message and this outcome: a wait
    is one run of failures for one reason, and it starts at 1. A reader of
    the measurement log counts waits by ``attempt == 1``, not by events. A
    delivery says how many failures came before it, plus one."""
    key = (str(data_root), msg_id)
    was, n = _failing.get(key, ("", 0))
    if ok:
        _failing.pop(key, None)
        return n + 1
    n = n + 1 if was == reason else 1
    _failing[key] = (reason, n)
    return n


def _try_delivery(data_root: Path, msg_id: str, seen: dict[str, str] | None = None) -> tuple[bool, str]:
    guard = msgledger.WakeGuard()
    row = _in_stage("ledger", msgledger.find)(data_root, msg_id, guard)
    if guard.delivery == "soft":
        return False, "waiting for the next prompt or inbox read"
    if row is not None and seen is not None:
        seen["agent"] = row["to_agent"]
    if row and not any(row[key] for key in ("delivered_via", "terminal_state", "codex_thread", "strayed")):
        if _in_stage("startup", termlib.startup_for_agent)(data_root, row["to_agent"]):
            return False, WHY_STARTUP
    if not row or guard.delivery == "hard" or not row["to_agent"].startswith("codex-") or row["terminal_state"]:
        return try_terminal(data_root, msg_id)
    if row["delivered_via"]:
        return False, "already delivered"
    try:
        meta = chat_meta(data_root, row["to_agent"]) or {}
        with socket_delivery(data_root, meta.get("terminal")) as available:
            if not available:
                return False, WHY_BUSY
            return _in_stage("codex", codexdelivery.try_delivery)(data_root, row, meta)
    except codexdelivery.SocketUnavailable:
        sent, why = try_terminal(data_root, msg_id)
        return (False, codexdelivery.SOCKET_UNAVAILABLE) if why == WHY_NO_TERMINAL else (sent, why)


def waiting_reason(agent: str, why: str) -> str:
    """Translate a transport outcome into a public reason, without raw errors."""
    if agent.startswith("codex-"):
        if why == codexdelivery.AWAITING_CONFIRMATION:
            return "confirm"
        if why in ("unknown Codex thread", "unverified Codex thread", "thread absent or ambiguous"):
            return "codex_thread"
        if why == codexdelivery.SOCKET_UNAVAILABLE:
            return "codex_offline"
    if why == "hard delivery unavailable":
        return "hard_unavailable"
    if why == WHY_INPUT:
        return "draft"
    if why == WHY_STARTUP:
        return "startup"
    if why == WHY_PERMISSION:
        return "permission"
    if why == WHY_ACTION:
        return "action"
    if why == WHY_UNREADABLE_INPUT:
        return "unreadable"
    if why == WHY_COPY_MODE:
        return "copy"
    if why in (WHY_WORKING, WHY_BUSY, "the pane or its input changed before submission", "the chat's terminal changed"):
        return "busy"
    if why in ("no tmux", "no such chat", WHY_NO_TERMINAL,
               "the terminal is gone", "a shell is in front: the agent is not running there"):
        return "terminal"
    if why == WHY_FOREIGN or not agent.startswith("codex-"):
        return "unsafe"
    return "codex"


def refused_when_sent(data_root: Path, agent: str, why: str) -> tuple[str, str]:
    """(the wait reason to keep, what the sender is told) for a message its
    chat did not take when it was sent."""
    since = msgledger.undelivered_since(data_root, agent) if waiting_reason(agent, why) in _UNREACHABLE else ""
    if since:
        return msgledger.UNDELIVERED, f"{why}: out of reach since {since[:16].replace('T', ' ')}, earlier messages are undelivered"
    return delivery_wait_reason(data_root, agent, why), why


def track_waiting(data_root: Path, reasons: dict[str, str]) -> None:
    try:
        msgledger.remember_waiting(data_root, reasons)
    except Exception:  # noqa: BLE001 — a failed status write leaves delivery intact
        log.exception("waiting message reasons not recorded")


#: A recipient whose waiting messages failed this many rounds in a row for
#: the same reason is tried at most once per BACKOFF_SECONDS by the loop.
#: A success or another reason ends it; a new message is still tried at
#: once when it is sent (routers/messages.py), outside this loop.
BACKOFF_AFTER = 5
BACKOFF_SECONDS = 30.0
#: Reasons a person at the recipient's terminal clears by hand (a half-typed
#: line, copy mode): they never hold a message back, so it goes in at the
#: next round once the line is free, as before.
_NO_BACKOFF = ("draft", "copy")
#: An input line that cannot be read is an open menu, or a chat compacting
#: its context for minutes (tk_36ff26f2: a try every round was 20 failures a
#: minute). The pause between tries doubles from the first to the longest:
#: 3, 6, 12, 12 … seconds. A message goes in at most that long after the
#: menu closes, which a person at the terminal does not notice.
_GROWING = ("unreadable", "permission", "action", "draft_stuck")
UNREADABLE_FIRST_PAUSE_S = 3.0
UNREADABLE_MAX_PAUSE_S = 12.0
#: There is nobody to type to: the chat has no live tab, and Codex does not
#: answer. The pause doubles from the first failure: 30 s, 1, 2, 4, 5, 5 …
#: minutes. The chat's own hook, or any tab that opens, wakes or closes, ends
#: it at the loop's next round (_reach_stamp). Once a message to it is
#: undelivered (msgledger.undelivered_hours), the tries end where the pause
#: would stop growing, and only such a change begins them again.
_UNREACHABLE = ("codex_offline", "terminal")
UNREACHABLE_FIRST_PAUSE_S = 30.0
UNREACHABLE_MAX_PAUSE_S = 300.0
#: These refusals are the chat's, not one message's: within a round they
#: answer for its other messages too.
_WHOLE_CHAT = (*_UNREACHABLE, "draft")


@dataclass
class _Backoff:
    reason: str
    fails: int
    next_at: float
    held_since: float = 0.0   # when the run first held the recipient back
    reach: tuple[Any, ...] = ()     # _reach_stamp before the last try of a chat that could not be reached


_backoff: dict[tuple[str, str], _Backoff] = {}


def _end_backoff(key: tuple[str, str], why: str, now: float | None = None) -> None:
    """Forget a recipient's run; when it was holding messages back, the
    measurement log says so and for how long."""
    b = _backoff.pop(key, None)
    if b is not None and b.held_since:
        held = (time.monotonic() if now is None else now) - b.held_since
        ultralog.emit("backoff", event="release", agent=key[1], reason=b.reason, fails=b.fails,
                      held_s=round(max(0.0, held), 3), why=why)


def _reach_stamp(data_root: Path, agent: str) -> tuple[Any, ...]:
    """What changes when a chat out of reach may be back: its meta.json, which
    its hook writes, and the list of tabs."""
    files = [folder / "meta.json" for _project, folder in chatstore.folders_of(data_root, agent, has="meta.json")]
    stamps: list[Any] = []
    for path in (*files, termlib.folder(data_root) / termlib.REGISTRY):
        try:
            stamps.append(file_stamp(path))
        except OSError:
            stamps.append(None)
    return tuple(stamps)


def _held_back(data_root: Path, agent: str, now: float) -> bool:
    key = (str(data_root), agent)
    b = _backoff.get(key)
    if b is None or now >= b.next_at:
        return False
    if b.reason in _UNREACHABLE and b.reach != _reach_stamp(data_root, agent):
        _end_backoff(key, "the chat or the tabs changed", now)
        return False
    return True


def _pause(reason: str, fails: int) -> float:
    """How long the loop leaves a recipient alone after its ``fails``-th
    failure in a row for ``reason``; 0 is «try at the next round»."""
    if reason in _GROWING:
        return min(UNREADABLE_MAX_PAUSE_S, UNREADABLE_FIRST_PAUSE_S * 2 ** min(fails - 1, 8))
    if reason in _UNREACHABLE:
        return min(UNREACHABLE_MAX_PAUSE_S, UNREACHABLE_FIRST_PAUSE_S * 2 ** min(fails - 1, 8))
    return BACKOFF_SECONDS if fails >= BACKOFF_AFTER else 0.0


def clear_backoff(data_root: Path, agent: str) -> None:
    """A message reached ``agent`` another way (typed when it was sent):
    its other waiting messages go back to the loop's usual rhythm."""
    _end_backoff((str(data_root), agent), "typed when sent")


def _note_round(data_root: Path, agent: str, sent: bool, reason: str, now: float, reach: tuple[Any, ...] = (),
                given_up: bool = False) -> None:
    key = (str(data_root), agent)
    if sent:
        _end_backoff(key, "sent", now)
        return
    if reason in _NO_BACKOFF:
        _end_backoff(key, "cleared by hand: " + reason, now)
        return
    b = _backoff.get(key)
    if b is not None and b.reason != reason:
        _end_backoff(key, "another reason: " + reason, now)
        b = None
    fails = b.fails + 1 if b is not None else 1
    held_since = b.held_since if b is not None else 0.0
    pause = _pause(reason, fails)
    if given_up and reason in _UNREACHABLE and pause >= UNREACHABLE_MAX_PAUSE_S:
        pause = math.inf
    # Held from the first pause longer than the loop's own step.
    if pause > UNREADABLE_FIRST_PAUSE_S and not held_since:
        held_since = now
        ultralog.emit("backoff", event="hold", agent=agent, reason=reason, fails=fails, next_in_s=pause)
    _backoff[key] = _Backoff(reason, fails, now + pause, held_since, reach)


def delivery_wait_reason(
    data_root: Path,
    agent: str,
    why: str,
    *,
    stalls: dict[str, dict[str, Any]] | None = None,
) -> str:
    """Wait reason shown to senders and /messages for one failed delivery attempt.

    Transport's own specific prompt codes (``startup``, ``permission``, ``action``)
    are kept as-is (they distinguish permission vs agy action); otherwise, when
    the recipient's tab stands still (``stall.refresh`` — the single source
    shared with the tab list and SP checkup), report ``stall_<code>``.
    Backoff always uses ``waiting_reason(agent, why)`` directly, never this."""
    code = waiting_reason(agent, why)
    if code in ("startup", "permission", "action"):
        return code
    if stalls is None:
        try:
            stalls = stall.refresh(data_root)
        except Exception:  # noqa: BLE001 — never fail delivery reporting if listing fails
            stalls = {}
    got = stalls.get(agent)
    if got and got.get("code"):
        return "stall_" + str(got["code"])
    return code


@functools.lru_cache(maxsize=1)
def _capture_module():
    import importlib.util
    path = Path(__file__).resolve().parents[2] / "scripts" / "hooks" / "capture.py"
    spec = importlib.util.spec_from_file_location("sp_capture_for_server", path)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def drain_capture_spools(data_root: Path) -> int:
    """Replay any spooled hook capture events across chats in ``data_root``."""
    try:
        mod = _capture_module()
        return int(mod.drain_all_spools(data_root)) if mod is not None else 0
    except Exception:  # noqa: BLE001 — spool replay must never break message delivery
        log.exception("capture spool replay failed")
        return 0


def close_stuck_turn(data_root: Path, stuck: dict[str, Any]) -> bool:
    """Close an open turn that ``stall.stuck_turn`` proved missed its Stop hook."""
    project = str(stuck.get("project") or "")
    agent = str(stuck.get("agent_id") or "")
    turn = stuck.get("turn")
    started = str(stuck.get("started") or "")
    if not project or not agent or turn is None:
        return False
    try:
        mod = _capture_module()
        if mod is None:
            return False
        cap = mod.TurnCapture(data_root, project, agent, lock_timeout_s=mod.shared.HOOK_PROMPT_LOCK_TIMEOUT_S)
        return bool(
            cap.close_open_turn(
                reason="stop_missed",
                expected_turn=int(turn),
                expected_started=started or None,
            )
        )
    except Exception:  # noqa: BLE001 — never break delivery on a failed close attempt
        log.exception("failed to close stuck turn for %s", agent)
        return False


@ultralog.measured("loop", "retry_messages")
def retry_waiting(data_root: Path) -> int:
    """Import hook observations before attempting pending terminal deliveries."""
    drain_capture_spools(data_root)
    for sid, automatic in draftdelivery.awaiting_automatic_restore(data_root):
        try:
            with acquire_flock(termlib.delivery_lock(data_root, sid), timeout_s=0):
                restore_draft(data_root, sid, automatic=automatic)
        except FileSafetyError:
            continue
        except OSError:      # one tab's trouble holds up no other chat's messages
            log.warning("could not look after the kept draft of %s", sid, exc_info=True)
    msgledger.reconcile(data_root)
    rows = msgledger.waiting(data_root)
    typed = 0
    reasons: dict[str, str] = {}
    now = time.monotonic()
    rounds: dict[str, tuple[bool, str]] = {}
    refused: dict[str, str] = {}                # recipient → the reason that holds all its messages this round
    reach: dict[str, tuple[Any, ...]] = {}
    stalls: dict[str, dict[str, Any]] | None = None
    given_up = {r["to_agent"] for r in msgledger.long_waiting(data_root, rows)}
    for r in rows:
        agent = r["to_agent"]
        if _held_back(data_root, agent, now):
            continue
        # One already on its way (typed, or taken by Codex) is asked about by itself.
        if agent in refused and not (r["codex_thread"] or r["terminal_state"]):
            if r["wait_reason"] != refused[agent]:
                reasons[r["id"]] = refused[agent]
            continue
        if agent not in reach:
            reach[agent] = _reach_stamp(data_root, agent)       # before the try: a change during it counts
        try:
            ok, why = try_delivery(data_root, r["id"])
        except Exception:  # noqa: BLE001 — one message must not stop the round
            log.exception("message %s not typed", r["id"])
            ok, why = False, ""
        typed += ok
        code = "" if ok else waiting_reason(agent, why)
        if code in _UNREACHABLE and agent in given_up:
            told = msgledger.UNDELIVERED
        elif not ok:
            if code == "draft":
                stalls = None
            if stalls is None and code not in ("startup", "permission", "action"):
                try:
                    stalls = stall.refresh(data_root)
                except Exception:  # noqa: BLE001
                    stalls = {}
            told = delivery_wait_reason(data_root, agent, why, stalls=stalls)
        else:
            told = code
        if not ok and r["wait_reason"] != told:
            reasons[r["id"]] = told
        if code in _WHOLE_CHAT:
            refused[agent] = told
        # One count per recipient and round: a success wins, else the
        # first failure's reason. Backoff uses transport's own code except
        # stuck drafts which reuse _GROWING so retries keep going without spinning.
        backoff_code = "draft_stuck" if told == "stall_draft_stuck" else code
        if ok or agent not in rounds:
            rounds[agent] = (bool(ok), backoff_code)
    for agent, (sent, code) in rounds.items():
        _note_round(data_root, agent, sent, code, now, reach.get(agent, ()), agent in given_up)
    # A recipient with nothing waiting any more (its messages went another
    # way: a Stop or prompt hook, the inbox) starts from nothing next time.
    waiting_for = {r["to_agent"] for r in rows}
    for stale in [k for k in _backoff if k[0] == str(data_root) and k[1] not in waiting_for]:
        _end_backoff(stale, "nothing waiting", now)
    waiting_ids = {r["id"] for r in rows}
    for gone in [k for k in _failing if k[0] == str(data_root) and k[1] not in waiting_ids]:
        del _failing[gone]
    for stuck_sid, stuck_agent in stall.draft_stuck_entries(data_root):
        if stuck_agent in waiting_for:
            continue
        ping_file = data_root / pingstate.DIRECTORY / f"{stuck_agent}.json"
        if ping_file.is_file():
            pstate = pingstate.read(ping_file)
            if pstate.get("enabled") and pstate.get("draft_wait"):
                continue
        _clear_draft_stuck(data_root, stuck_sid)
    track_waiting(data_root, reasons)
    return typed


def _idle_since(root: Path, agent: str) -> float | None:
    meta = chat_meta(root, agent) or {}
    if not meta.get("message_count") or meta.get("pending_turn") is not None or meta.get("helper"):
        return None
    return epoch_of(meta.get("last_answer_at", meta.get("last_active")))


def _quiet_at(quiet_hours: str, now: datetime) -> bool:
    if not quiet_hours:
        return False
    start, end = quiet_hours.split("-")
    local = now.strftime("%H:%M")
    return start <= local < end if start <= end else local >= start or local < end


def _ping_one(root: Path, path: Path, clock: Callable[[], datetime], seconds: int) -> bool:
    agent = path.stem
    now = clock().timestamp()
    state = pingstate.read(path)
    if not pingstate.due(state, now, seconds):
        return False
    ended = _idle_since(root, agent)
    if ended is None or now - ended < seconds:
        return False
    sid = terminal_of(root, agent)
    if not re.fullmatch(r"t[0-9a-f]{8}", sid):
        return False
    nonce, text = pingstate.envelope()
    columns = len(text) + 5
    buf = "sp-" + nonce

    def submit(pane: dict[str, str]) -> bool | None:
        # A successful #ping off waits for this transaction. If another
        # operation has the lock, leave the pane free and defer this ping.
        with pingstate.edit(path, timeout=0) as state:
            quiet_hours = app_settings.load(root)["ping.quiet_hours"]
            current = clock()
            timestamp = current.timestamp()
            # Quiet hours start on a minute boundary. The endpoint is
            # excluded so exactly ten seconds of lead time is sufficient.
            end_of_margin = timestamp + _PING_SUBMIT_MARGIN_S
            last_safe = datetime.fromtimestamp(end_of_margin - 0.000001, current.tzinfo)
            if (_quiet_at(quiet_hours, current) or _quiet_at(quiet_hours, last_safe)
                    or not pingstate.reservation_live(state, nonce, sid, timestamp, margin=_PING_SUBMIT_MARGIN_S)):
                return False
            # tmux's clock has second granularity, so round down to keep
            # this deadline within the client timeout.
            return _submit(root, sid, pane, buf, deadline=int(timestamp + _PING_SUBMIT_TIMEOUT_S))

    with acquire_flock(termlib.delivery_lock(root, sid), timeout_s=0):
        current, pinned, why = _check(root, agent, idle_only=True, columns=columns)
        moved = None
        if current == sid and pinned is None and why == WHY_INPUT:
            emptied, moved = _move_draft(root, sid, agent)
            if emptied is not None and int(emptied.get("width") or 0) >= columns:
                pinned, why = emptied, ""
            else:
                if moved is not None:
                    draftdelivery.keep_for_automatic_restore(root, sid, moved)
                    moved = None
                pingstate.record_draft_wait(path, sid, ended, clock().timestamp(), seconds)
        else:
            _clear_draft_stuck(root, sid)
            if state.get("draft_wait") and why != WHY_BUSY:
                with pingstate.edit(path, timeout=0) as current_state:
                    current_state.pop("draft_wait", None)
        if current != sid or pinned is None:
            return False
        draftdelivery.forget_refused_editor(root, sid)
        if termlib.tmux(root, "load-buffer", "-b", buf, "-", input=text).returncode != 0:
            if moved is not None:
                draftdelivery.keep_for_automatic_restore(root, sid, moved)
            return False
        sent = None
        try:
            now = clock().timestamp()
            ended = _idle_since(root, agent)
            if ended is None or now - ended < seconds:
                return False
            previous = pingstate.reserve(path, nonce, sid, now, seconds)
            if previous is None:
                return False
            sent, why = _submit_checked(root, sid, pinned, agent, buf, idle_only=True, columns=columns,
                                        submit=submit)
            if sent is False:
                pingstate.release(path, nonce, previous)
                if why == WHY_INPUT:
                    pingstate.record_draft_wait(path, sid, ended, clock().timestamp(), seconds)
            return sent is True
        finally:
            if moved is not None:
                draftdelivery.keep_for_automatic_restore(root, sid, moved)
            if sent is not True:
                termlib.tmux(root, "delete-buffer", "-b", buf)


def type_command(data_root: Path, agent: str, text: str) -> tuple[bool | None, str]:
    """Type one line into the chat's idle, empty terminal and press Enter. (sent, why not): None when nobody can
    say whether it went. No draft is moved for it: whoever asked is told and asks again."""
    sid = _codex_terminal(data_root, agent) if agent.startswith("codex-") else terminal_of(data_root, agent)
    if not re.fullmatch(r"t[0-9a-f]{8}", sid):
        return False, WHY_NO_TERMINAL
    buf = "sp-command-" + uuid4().hex[:8]
    try:
        with acquire_flock(termlib.delivery_lock(data_root, sid), timeout_s=0):
            current, pinned, why = _check(data_root, agent, idle_only=True)
            if current != sid or pinned is None:
                return False, why or WHY_WORKING
            if termlib.tmux(data_root, "load-buffer", "-b", buf, "-", input=text).returncode != 0:
                return False, WHY_BUSY
            sent: bool | None = None
            try:
                sent, why = _submit_checked(data_root, sid, pinned, agent, buf, idle_only=True)
                return sent, why
            finally:
                if sent is not True:
                    termlib.tmux(data_root, "delete-buffer", "-b", buf)
    except FileSafetyError:
        return False, WHY_BUSY
    except termlib.TmuxError as exc:
        return None, str(exc)


@ultralog.measured("loop", "pings")
def ping_due(root: Path, *, now: datetime | None = None) -> int:
    """Try the enrolled chats once. The ordinary terminal proof still has to pass."""
    paths = sorted((root / pingstate.DIRECTORY).glob("*.json"))
    if not paths:
        return 0
    def clock() -> datetime:
        return now if now is not None else datetime.now()

    settings = app_settings.load(root)
    if _quiet_at(settings["ping.quiet_hours"], clock()):
        return 0
    seconds = int(settings["ping.interval_minutes"]) * 60
    sent = 0
    for path in paths:
        if not pingstate.AGENT_RE.fullmatch(path.stem):
            continue
        try:
            sent += _ping_one(root, path, clock, seconds)
        except FileSafetyError:
            continue  # another sender holds the pane
        except (OSError, ValueError, TypeError, termlib.TmuxError):
            log.warning("keep-alive could not be sent to %s", path.stem, exc_info=True)
    return sent


# The measurement log's stages of a delivery attempt (try_delivery): the
# functions rebound, so every call inside this module goes through them.
# Inside the ledger: waiting for its lock, reading it, writing it back.
msgledger.stage = _stage
_check = _staged("check")(_check)
_move_draft = _staged("draft")(_move_draft)
_submit = _staged("submit")(_submit)
terminal_of = _staged("locate")(terminal_of)
_codex_terminal = _staged("locate")(_codex_terminal)
chat_meta = _staged("meta")(chat_meta)
