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
import re
import threading
import time
import unicodedata
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator, TypeGuard

from . import ultralog
from . import app_settings, codexdelivery, draftdelivery, drafteditor, msgledger, pingstate, stall, tablink, termlib
from .file_safety import FileSafetyError, acquire_flock
from .hookshared import agent_tool_of, epoch_of, process_started

log = logging.getLogger("sp.messages")

#: Tools whose input line this module can read.
TOOLS = ("claude-code", "codex", "antigravity", "opencode")
_PING_SUBMIT_MARGIN_S = 10
_PING_SUBMIT_TIMEOUT_S = 1.5
_RULE = "─"
_CLAUDE_PROMPT = "❯"
_ANTIGRAVITY_PROMPT = ">"
_OPENCODE_BAR = "┃"
_OPENCODE_BOTTOM_RE = re.compile(r"^╹▀{10,}$")
_OPENCODE_PLACEHOLDER_RE = re.compile(r'^Ask anything(?:\.{3}|…)(?:\s+(?:".*"|“.*”))?$')
_OPENCODE_INPUT_OFFSET = 3  # ┃ plus two inner padding spaces
_INPUT_START_COLUMN = 2  # one cell for the glyph and one for its separator
_CLAUDE_SUGGESTION = re.compile(r'Try (?:".+"|“.+”)')
_BRAILLE_SPINNER_RE = re.compile(r"^[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏⣾⣽⣻⢿⡿⣟⣯⣷]\s+\S")
_AGY_TASK_LINE_RE = re.compile(r"^\s*●\s+\[\d\d:\d\d:\d\d\]")
_AGY_ERROR_RE = re.compile(r"⚠\s+.*?\(code\s+[45]\d{2}\)", re.IGNORECASE)
_AGY_ERROR_TAIL_LINES = 5
_AGY_ERROR_MAX_CHARS = 240
_AGY_MODAL_OPT_RE = re.compile(r"^(>)?\s*([1-9])\.\s+(\S.*)$")
_AGY_BRACKET_OPT_START_RE = re.compile(r"^\[\d\]\s+\S")
_AGY_BRACKET_OPT_RE = re.compile(r"(?:^|\s)\[(\d)\]\s+")
_AGY_BRACKET_MAX_LINES = 4
_AGY_BRACKET_MAX_HEADING_LINES = 8
_AGY_BRACKET_MIN_RULE_WIDTH = 10
_AGY_BRACKET_MAX_WORDS = 6
_AGY_BRACKET_MAX_LABEL_CHARS = 60
_AGY_PERM_COLON_HEADER_RE = re.compile(
    r"^(?:requesting permission for|requested permission(?:\s*\([^)]*\))?):(.*)$",
    re.IGNORECASE,
)
_AGY_MODEL_STATUS_RE = re.compile(
    r"^(?:(?:claude|gemini|gpt)\b.*·|"
    r"(?:claude|gemini|gpt)(?:\s+[A-Za-z0-9.()/-]+){1,4}|"
    r".*·\s*(?:low|medium|high|minimal|max|auto|default|plan|accept-edits))\s*$",
    re.IGNORECASE,
)
_AGY_VIM_MODE_RE = re.compile(
    r"^--\s*(?:insert|normal|visual|v-line|v-block|replace)\s*--$",
    re.IGNORECASE,
)
_AGY_AI_CREDITS_RE = re.compile(r"^ai(?:\s+credits)?:\s*\d+", re.IGNORECASE)
_AGY_TURN_PREFIXES = ("● ", "○ ", "▸ ", "❯ ", "⚠ ")
_CODEX_PROMPT = "›"
_CODEX_COLOR = re.compile(
    r"\x1b\[(?:[34][0-9]|9[0-7]|10[0-7]|(?:38|48);(?:5;[0-9]+|2;[0-9]+;[0-9]+;[0-9]+))m"
)
_CODEX_SHORTCUTS = re.compile(
    r" {2}(?:\x1b\[1m←\x1b\[0m for agents · )?\x1b\[1m\?\x1b\[0m for shortcuts"
    r"(?: +⚠ [0-9]+ warnings? · \x1b\[1mf2\x1b\[0m to view)? *"
)
_CODEX_RULE_MIN = 20     # a rule of Codex's composer spans the pane; a shorter run of ─ is somebody's text
_SGR_RE = re.compile(r"\x1b\[([0-9;:]*)m")
_OTHER_ESC_RE = re.compile(r"\x1b(?:\[[0-9;?]*[A-Za-z]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[()][A-Za-z0-9]|.)")
#: Named parse faults caught at _check's screen-reading boundary (never TmuxError or OSError).
_SCREEN_PARSE_ERRORS = (IndexError, KeyError, TypeError, ValueError, AttributeError)


def _is_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _valid_cursor(value: object) -> TypeGuard[int | None]:
    return value is None or _is_int(value)


def _styled_cells(line: str) -> list[tuple[str, bool, str]]:
    """A captured row (``capture-pane -e``) as ``(char, dim, fg_sgr)`` triples."""
    out: list[tuple[str, bool, str]] = []
    dim = False
    fg = ""
    i = 0
    while i < len(line):
        if line[i] == "\x1b":
            m = _SGR_RE.match(line, i)
            if m:
                params = [p for p in re.split(r"[;:]", m.group(1))] or ["0"]
                j = 0
                while j < len(params):
                    p = params[j]
                    if p in ("", "0"):
                        dim = False
                        fg = ""
                    elif p == "2":
                        dim = True
                    elif p == "22":
                        dim = False
                    elif p == "39":
                        fg = ""
                    elif p in ("30", "31", "32", "33", "34", "35", "36", "37",
                               "90", "91", "92", "93", "94", "95", "96", "97"):
                        fg = p
                    elif p == "38":
                        kind = params[j + 1] if j + 1 < len(params) else ""
                        if kind == "5" and j + 2 < len(params):
                            fg = f"38;5;{params[j + 2]}"
                            j += 2
                        elif kind == "2" and j + 4 < len(params):
                            fg = f"38;2;{params[j + 2]};{params[j + 3]};{params[j + 4]}"
                            j += 4
                        else:
                            j += 1
                    elif p in ("48", "58"):
                        kind = params[j + 1] if j + 1 < len(params) else ""
                        j += 2 if kind == "5" else 4 if kind == "2" else 1
                    j += 1
                i = m.end()
                continue
            m = _OTHER_ESC_RE.match(line, i)
            i = m.end() if m else i + 1
            continue
        out.append((line[i], dim, fg))
        i += 1
    return out


def _cells(line: str) -> list[tuple[str, bool]]:
    """A captured row (with tmux's escapes, ``capture-pane -e``) as its
    visible characters, each with whether it was drawn dim (SGR 2)."""
    return [(ch, dim) for ch, dim, _ in _styled_cells(line)]


def _styled_text(cells: list[tuple[str, bool, str]]) -> str:
    return "".join(ch for ch, _, _ in cells)


def _text(cells: list[tuple[str, bool]]) -> str:
    return "".join(c for c, _ in cells)


def _blank(ch: str) -> bool:
    return ch.isspace() or ch == " "


def _typed(cells: list[tuple[str, bool]]) -> bool:
    """Written Codex cells count as a draft unless they contain dim placeholder text."""
    if not cells:
        return False
    return any(not dim for _, dim in cells) or all(_blank(ch) for ch, _ in cells)


def _is_rule(cells: list[tuple[str, bool]]) -> bool:
    """A rule of the input box. Claude Code writes the chat's name into its
    top rule (``──── name ─``): a row that opens with the rule is one."""
    return _text(cells).strip().startswith(_RULE * 3)


def _after_prompt(cells: list[tuple[str, bool]], glyph: str) -> list[tuple[str, bool]] | None:
    """The cells after the prompt glyph when the row opens with it (spaces
    before it allowed), else None."""
    k = 0
    while k < len(cells) and _blank(cells[k][0]):
        k += 1
    # Codex indents continuation rows. A draft that starts one with › is
    # text inside the composer, not a new composer.
    if k >= len(cells) or cells[k][0] != glyph or (k and glyph == _CODEX_PROMPT):
        return None
    rest = cells[k + 1:]
    # The prompt draws its own separator before the editable cells.
    return rest[1:] if rest and _blank(rest[0][0]) else rest


def _prompt_glyph(tool: str) -> str:
    if tool == "claude-code":
        return _CLAUDE_PROMPT
    if tool == "codex":
        return _CODEX_PROMPT
    if tool == "antigravity":
        return _ANTIGRAVITY_PROMPT
    return ""


def _antigravity_busy(display: str) -> bool:
    """True when Antigravity CLI shows active turn work (esc to cancel or Braille spinner)."""
    if not isinstance(display, str):
        return False
    for line in display.split("\n"):
        plain = _text(_cells(line))
        if "esc to cancel" in plain.lower():
            return True
        if _BRAILLE_SPINNER_RE.match(plain.strip()):
            return True
    return False


def _agy_is_rule(line: str) -> bool:
    return len(line) >= 3 and all(ch == _RULE for ch in line)


def _agy_bracket_options(line: str) -> list[tuple[int, str]] | None:
    """Parse one stripped row of bracketed single-digit choices like
    ``[1] Good  [2] Fine  [3] Bad  [0] Skip``; None if not a pure choice row."""
    if not line or line.startswith(_AGY_TURN_PREFIXES) or _agy_is_rule(line):
        return None
    if not _AGY_BRACKET_OPT_START_RE.match(line):
        return None
    matches = list(_AGY_BRACKET_OPT_RE.finditer(line))
    if not matches:
        return None
    items: list[tuple[int, str]] = []
    for idx, m in enumerate(matches):
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(line)
        label = line[m.end():end].strip()
        low_label = label.lower()
        if (not label or len(label) > _AGY_BRACKET_MAX_LABEL_CHARS
                or len(label.split()) > _AGY_BRACKET_MAX_WORDS
                or "http://" in low_label or "https://" in low_label):
            return None
        items.append((int(m.group(1)), label))
    return items


def _agy_status_line_ok(ln: str) -> bool:
    """True for known Antigravity CLI bottom status/hint lines (including wrapped
    unjoined StatusLineModel rows captured without tmux -J)."""
    low = ln.lower()
    return (
        "? for shortcuts" in low
        or bool(_AGY_MODEL_STATUS_RE.match(ln))
        or bool(_AGY_VIM_MODE_RE.match(ln))
        or bool(_AGY_AI_CREDITS_RE.match(ln))
        or low.startswith("mcp:")
        or "(initializing" in low
        or any(tok in low for tok in ("/tasks", "task(s)", "press up", "subagent(s)", "/agents", "/credits"))
    )


def _agy_bracket_tail_ok(tail: list[str]) -> int | None:
    """Validate lines below a bracketed-choice block: must start with a horizontal
    bottom border rule (>= _AGY_BRACKET_MIN_RULE_WIDTH) followed only by rules,
    background task bar rows, and idle agy status lines (no Navigate/esc, composer,
    spinner, error, or chat). Returns the bottom rule width, else None."""
    width: int | None = None
    for ln in tail:
        if not ln:
            continue
        if width is None:
            if len(ln) >= _AGY_BRACKET_MIN_RULE_WIDTH and all(ch == _RULE for ch in ln):
                width = len(ln)
                continue
            return None
        if _agy_is_rule(ln) or _AGY_TASK_LINE_RE.match(ln):
            continue
        if _BRAILLE_SPINNER_RE.match(ln) or _AGY_ERROR_RE.search(ln):
            return None
        if ln.startswith(_ANTIGRAVITY_PROMPT) or ln.startswith(_AGY_TURN_PREFIXES):
            return None
        low = ln.lower()
        if "esc to cancel" in low or ("↑/↓" in low and "navigate" in low):
            return None
        if _agy_status_line_ok(ln):
            continue
        return None
    return width


def _agy_is_chrome_boundary(line: str) -> bool:
    """True for lines that cannot be part of a bracketed-choice prompt heading."""
    if not line or line.startswith(_AGY_TURN_PREFIXES) or _BRAILLE_SPINNER_RE.match(line):
        return True
    low = line.lower()
    return ("esc to cancel" in low or "? for shortcuts" in low
            or ("↑/↓" in low and "navigate" in low)
            or bool(_AGY_MODEL_STATUS_RE.match(line)))


def _agy_bracket_choice_block(plain: list[str]) -> tuple[int, int, int] | None:
    """Find the bottom-most active bracketed-choice card (``top_rule`` / prompt /
    ``[1] ... [2] ... [0] ...`` / matching-width ``bottom_rule``) in the input area,
    without Navigate/esc and without an active composer. Returns
    ``(top_rule_idx, start_idx, end_idx)``."""
    opt_rows = [(i, opts) for i, ln in enumerate(plain) if (opts := _agy_bracket_options(ln)) is not None]
    if not opt_rows:
        return None
    end_idx, _ = opt_rows[-1]
    width = _agy_bracket_tail_ok(plain[end_idx + 1:])
    if width is None:
        return None
    start_idx = end_idx
    collected: list[list[tuple[int, str]]] = [opt_rows[-1][1]]
    pos = len(opt_rows) - 2
    while pos >= 0 and len(collected) < _AGY_BRACKET_MAX_LINES and opt_rows[pos][0] == start_idx - 1:
        start_idx = opt_rows[pos][0]
        collected.append(opt_rows[pos][1])
        pos -= 1
    collected.reverse()
    digits = [d for row in collected for d, _ in row]
    if len(digits) < 2 or len(digits) != len(set(digits)):
        return None
    nonzero = sorted(d for d in digits if d != 0)
    if nonzero != list(range(1, len(nonzero) + 1)):
        return None
    # ProactiveFeedbackModel.View renders inside matching-width top/bottom rules,
    # with only the prompt heading (no turn output, chrome, or '>' composer) inside.
    top_rule_idx: int | None = None
    limit = max(0, start_idx - _AGY_BRACKET_MAX_HEADING_LINES - 1)
    for idx in range(start_idx - 1, limit - 1, -1):
        prev = plain[idx]
        if len(prev) == width and all(ch == _RULE for ch in prev):
            top_rule_idx = idx
            break
        if prev.startswith(_ANTIGRAVITY_PROMPT):
            return None
        if prev and _agy_is_chrome_boundary(prev):
            return None
    if top_rule_idx is None:
        return None
    return top_rule_idx, start_idx, end_idx


def _agy_bracket_choice_modal(plain: list[str]) -> tuple[str, str] | None:
    """Detect an active bracketed-choice agy card (such as the feedback survey)
    as ``('action', title)``."""
    block = _agy_bracket_choice_block(plain)
    if block is None:
        return None
    top_rule_idx, start_idx, end_idx = block
    prompt_lines = [ln for ln in plain[top_rule_idx + 1:start_idx] if ln and not _agy_is_rule(ln)]
    title = " ".join(prompt_lines) if prompt_lines else " ".join(plain[start_idx:end_idx + 1])
    return "action", title[:_AGY_ERROR_MAX_CHARS]


def _agy_modal_tail_ok(tail: list[str]) -> bool:
    """Validate the structural footer below the last numbered option of an agy modal:
    must contain '↑/↓' + 'navigate' and 'esc to cancel' (allowing wrapping at any width),
    and must not contain subsequent turn output, errors, spinners, surveys, or a composer."""
    esc_idx: int | None = None
    for i, ln in enumerate(tail):
        if not ln:
            continue
        if _BRAILLE_SPINNER_RE.match(ln) or _AGY_ERROR_RE.search(ln):
            return False
        if ln.startswith(_AGY_TURN_PREFIXES) and not _AGY_TASK_LINE_RE.match(ln):
            return False
        if i > 0 and ln.startswith(_ANTIGRAVITY_PROMPT) and _agy_is_rule(tail[i - 1]):
            return False
        if _agy_bracket_options(ln) is not None:
            return False
        low = ln.lower()
        if "esc to cancel" in low:
            esc_idx = i
    if esc_idx is None:
        return False
    joined = " ".join(ln for ln in tail if ln).lower()
    if "↑/↓" not in joined or "navigate" not in joined:
        return False
    for ln in tail[esc_idx + 1:]:
        if not ln:
            continue
        if _AGY_TASK_LINE_RE.match(ln) or _agy_is_rule(ln) or _agy_status_line_ok(ln):
            continue
        return False
    return True


def _agy_modal_option_block(plain: list[str]) -> list[tuple[int, int, bool, str]] | None:
    """Find the bottom-most sequential numbered choice list (1..N, N>=2) with exactly
    one '>' cursor and no horizontal rule or turn prefix inside the list."""
    opt_indices = [i for i, ln in enumerate(plain) if _AGY_MODAL_OPT_RE.match(ln)]
    if len(opt_indices) < 2:
        return None
    for end_pos in range(len(opt_indices) - 1, 0, -1):
        end_idx = opt_indices[end_pos]
        m_end = _AGY_MODAL_OPT_RE.match(plain[end_idx])
        assert m_end is not None
        want = int(m_end.group(2))
        if want < 2:
            continue
        items: list[tuple[int, int, bool, str]] = [(end_idx, want, bool(m_end.group(1)), m_end.group(3).strip())]
        cur_idx = end_idx
        pos = end_pos - 1
        while want > 1 and pos >= 0:
            prev_idx = opt_indices[pos]
            m_prev = _AGY_MODAL_OPT_RE.match(plain[prev_idx])
            assert m_prev is not None
            between = plain[prev_idx + 1:cur_idx]
            if (int(m_prev.group(2)) != want - 1
                    or len(between) > 4
                    or any(not ln or ln.startswith(_AGY_TURN_PREFIXES)
                           or (len(ln) >= 3 and all(ch == _RULE for ch in ln)) for ln in between)):
                break
            items.append((prev_idx, want - 1, bool(m_prev.group(1)), m_prev.group(3).strip()))
            cur_idx = prev_idx
            want -= 1
            pos -= 1
        if want != 1:
            continue
        items.reverse()
        first_idx = items[0][0]
        if first_idx > 0 and len(plain[first_idx - 1]) >= 3 and all(ch == _RULE for ch in plain[first_idx - 1]):
            continue
        if sum(1 for _, _, cur, _ in items if cur) != 1:
            continue
        if _agy_modal_tail_ok(plain[end_idx + 1:]):
            return items
    return None


def _antigravity_modal(display: str) -> tuple[str, str] | None:
    """Detect an active Antigravity CLI modal by structure: either a numbered 1..N
    choice list with '>' cursor + '↑/↓ Navigate' + 'esc to cancel' below, or a
    bracketed numbered choice row (``[1] … [2] … [0] …``) in the input area without
    Navigate/esc. Returns ``(kind, title)`` where ``kind`` is ``'permission'`` for
    Yes/No confirmation prompts and ``'action'`` for any other/unknown agy modal."""
    if not isinstance(display, str):
        return None
    plain = [_text(_cells(line)).strip() for line in display.split("\n")]
    items = _agy_modal_option_block(plain)
    if items is None:
        if _input_state(display, "antigravity") is not None:
            return None
        return _agy_bracket_choice_modal(plain)
    first_idx = items[0][0]
    is_yes_no = bool(
        re.match(r"^yes\b", items[0][3], re.IGNORECASE)
        and any(re.match(r"^no\b", txt, re.IGNORECASE) for _, _, _, txt in items[1:])
    )
    kind = "permission" if is_yes_no else "action"
    top = first_idx
    rule_idx: int | None = None
    while top > 0:
        prev = plain[top - 1]
        if len(prev) >= 3 and all(ch == _RULE for ch in prev):
            rule_idx = top - 1
            break
        if prev.startswith(_AGY_TURN_PREFIXES):
            break
        top -= 1
    context = [ln for ln in plain[top:first_idx] if ln]
    # Extract the most helpful display line above the list (never used for detection).
    for idx, ln in enumerate(context):
        colon = _AGY_PERM_COLON_HEADER_RE.match(ln)
        if colon:
            inline = colon.group(1).strip()
            if inline:
                return kind, inline[:_AGY_ERROR_MAX_CHARS]
            if idx + 1 < len(context):
                return kind, context[idx + 1][:_AGY_ERROR_MAX_CHARS]
            return kind, ln[:_AGY_ERROR_MAX_CHARS]
    for ln in context:
        if ln.lower().startswith("new file:"):
            return kind, ln[:_AGY_ERROR_MAX_CHARS]
    if rule_idx is not None and rule_idx > 0:
        heading = plain[rule_idx - 1]
        if (heading and heading.lower() not in ("command", "edit", "file", "create")
                and not heading.startswith(_AGY_TURN_PREFIXES)):
            return kind, heading[:_AGY_ERROR_MAX_CHARS]
    if context:
        return kind, context[-1][:_AGY_ERROR_MAX_CHARS]
    return kind, items[0][3][:_AGY_ERROR_MAX_CHARS]


def _antigravity_permission(display: str) -> str:
    """Return the display title/first command line when Antigravity CLI shows an
    active modal waiting for operator input, else ``''``."""
    modal = _antigravity_modal(display)
    return modal[1] if modal is not None else ""


def _antigravity_error(display: str) -> str:
    """Return the trailing ``⚠ … (code 4xx/5xx)`` error line when Antigravity stopped on it."""
    if not isinstance(display, str) or _antigravity_busy(display):
        return ""
    plain = [_text(_cells(line)).strip() for line in display.split("\n")]
    cutoff = len(plain)
    bracket = _agy_bracket_choice_block(plain) if _input_state(display, "antigravity") is None else None
    if bracket is not None:
        cutoff = bracket[0]
    else:
        for idx in range(len(plain) - 1, -1, -1):
            line = plain[idx]
            if line.startswith(_ANTIGRAVITY_PROMPT) and idx > 0 and _agy_is_rule(plain[idx - 1]):
                cutoff = idx - 1
                break
    above = [line for line in plain[:cutoff] if line]
    if not above:
        return ""
    tail = above[-_AGY_ERROR_TAIL_LINES:]
    for pos in range(len(tail) - 1, -1, -1):
        line = tail[pos]
        if _AGY_ERROR_RE.search(line):
            return " ".join(tail[pos:])[:_AGY_ERROR_MAX_CHARS]
        if line.startswith(("● ", "▸ ", "❯ ", "> ", "? for shortcuts")):
            return ""
    return ""


def _opencode_busy(display: str) -> bool:
    if not isinstance(display, str):
        return False
    for line in display.split("\n"):
        low = _text(_cells(line)).lower()
        if "esc" in low and "interrupt" in low:
            return True
    return False


def _opencode_bar_col(row: list[tuple[str, bool, str]], glyph: str) -> int | None:
    k = 0
    while k < len(row) and _blank(row[k][0]):
        k += 1
    return k if k < len(row) and row[k][0] == glyph else None


def _opencode_composer_bounds(rows: list[list[tuple[str, bool, str]]]) -> tuple[int, int, int] | None:
    """Return ``(top, bottom, bar_col)`` indices of OpenCode's ``┃ … / ╹▀▀▀`` input box."""
    bottom = next(
        (i for i in range(len(rows) - 1, -1, -1) if _OPENCODE_BOTTOM_RE.fullmatch(_styled_text(rows[i]).strip())),
        None,
    )
    if bottom is None or bottom < 2:
        return None
    bar_col = _opencode_bar_col(rows[bottom], "╹")
    if bar_col is None or _opencode_bar_col(rows[bottom - 1], _OPENCODE_BAR) != bar_col:
        return None
    top = bottom - 1
    while top > 0 and _opencode_bar_col(rows[top - 1], _OPENCODE_BAR) == bar_col:
        top -= 1
    if bottom - top < 2:
        return None
    return top, bottom, bar_col


def _opencode_placeholder_state(
    input_cells: list[tuple[str, bool, str]],
    footer_cells: list[tuple[str, bool, str]],
) -> bool | None:
    """True when ``input_cells`` is styled as OpenCode's muted/dim placeholder,
    False when distinct theme styling proves it is normal typed text, None when ambiguous."""
    non_blank = [(dim, fg) for ch, dim, fg in input_cells if not _blank(ch)]
    if not non_blank:
        return True
    if all(dim for dim, _ in non_blank):
        return True
    dot = next((i for i, (ch, _, _) in enumerate(footer_cells) if ch == "·"), None)
    if dot is None:
        return None
    muted = (footer_cells[dot][1], footer_cells[dot][2])
    model = next(((dim, fg) for ch, dim, fg in footer_cells[dot + 1:] if not _blank(ch)), None)
    if muted == (False, "") or model is None or muted == model:
        return None
    return True if all(style == muted for style in non_blank) else False


def _opencode_input_state(rows: list[list[tuple[str, bool, str]]], *, cursor_row: int | None = None,
                          cursor_column: int | None = None) -> bool | None:
    if not (_valid_cursor(cursor_row) and _valid_cursor(cursor_column)):
        return None
    bounds = _opencode_composer_bounds(rows)
    if bounds is None:
        return None
    top, bottom, bar_col = bounds
    input_end = bottom - 1  # rows[bottom - 1] is the mode/model footer inside the box
    if cursor_row is not None and not (top <= cursor_row < input_end):
        return None
    start_col = bar_col + _OPENCODE_INPUT_OFFSET
    if cursor_column is not None and cursor_column < start_col:
        return None
    if cursor_column is not None and cursor_column > start_col:
        return False
    texts: list[tuple[int, str]] = []
    for r in range(top, input_end):
        text = _styled_text(rows[r][bar_col + 1:]).strip()
        if text:
            texts.append((r, text))
    if not texts:
        return True
    if (len(texts) == 1 and _OPENCODE_PLACEHOLDER_RE.fullmatch(texts[0][1])
            and (cursor_row is None or texts[0][0] == cursor_row)):
        return _opencode_placeholder_state(rows[texts[0][0]][bar_col + 1:], rows[input_end][bar_col + 1:])
    return False


def _antigravity_bottom_rule(rows: list[list[tuple[str, bool]]], at: int, width: int) -> int | None:
    full_rules = [
        i for i in range(at + 1, len(rows))
        if len(rule := _text(rows[i]).strip()) >= width and all(ch == _RULE for ch in rule)
    ]
    if not full_rules:
        return None
    bottom = full_rules[-1]
    if len(full_rules) >= 2:
        between = [_text(r).strip() for r in rows[full_rules[-2] + 1:full_rules[-1]] if _text(r).strip()]
        footer = "\n".join(_text(r).lower() for r in rows[full_rules[-1] + 1:])
        if (between and all(_AGY_TASK_LINE_RE.match(line) for line in between)
                and ("/tasks" in footer or "task(s)" in footer)):
            bottom = full_rules[-2]
    return bottom


def _input_state(screen: str, tool: str, *, cursor_row: int | None = None,
                 cursor_column: int | None = None) -> bool | None:
    """True for an empty composer, False for a draft, None when unreadable."""
    if not (isinstance(screen, str) and isinstance(tool, str)
            and _valid_cursor(cursor_row) and _valid_cursor(cursor_column)):
        return None
    raw_rows = screen.split("\n")
    if tool == "opencode":
        return _opencode_input_state([_styled_cells(r) for r in raw_rows], cursor_row=cursor_row, cursor_column=cursor_column)
    rows = [_cells(r) for r in raw_rows]
    glyph = _prompt_glyph(tool)
    if not glyph:
        return None
    at = next((i for i in range(len(rows) - 1, -1, -1) if _after_prompt(rows[i], glyph) is not None), None)
    if at is None or (cursor_row is not None and at != cursor_row):
        return None
    rest = _after_prompt(rows[at], glyph) or []
    if tool in ("claude-code", "antigravity"):
        if at == 0 or not rows[at] or rows[at][0][0] != glyph or not _is_rule(rows[at - 1]):
            return None
        top_rule = _text(rows[at - 1]).strip()
        width = len(top_rule)
        if tool == "claude-code":
            if any(_is_rule(rows[i - 1]) and _after_prompt(rows[i], glyph) is not None for i in range(1, at)):
                return None
            # The bottom is a full rule. A draft continuation may itself start
            # with box-drawing characters, or even include a whole line of them.
            bottom = next((i for i in range(len(rows) - 1, at, -1)
                           if len(rule := _text(rows[i]).strip()) >= width and all(ch == _RULE for ch in rule)), None)
        else:
            if not all(ch == _RULE for ch in top_rule):
                return None
            if any(len(rule := _text(rows[i - 1]).strip()) >= width and all(ch == _RULE for ch in rule)
                   and _after_prompt(rows[i], glyph) is not None for i in range(1, at)):
                return None
            bottom = _antigravity_bottom_rule(rows, at, width)
        if bottom is None:
            return None
        if tool == "antigravity" and cursor_column is not None and cursor_column != _INPUT_START_COLUMN:
            return False
        # Claude can fill the first row with a contextual suggestion, in
        # one or more dim runs, while the cursor is at the empty input start.
        text = _text(rest).strip()
        if text:
            if any(not dim and not _blank(ch) for ch, dim in rest):
                return False
            if cursor_column is None:
                if tool != "claude-code" or not _CLAUDE_SUGGESTION.fullmatch(text):
                    return False
            elif cursor_column != _INPUT_START_COLUMN:
                return False
        return all(_blank(ch) for row in rows[at + 1:bottom] for ch, _ in row)
    end = len(rows)
    while end > at + 1 and not rows[end - 1]:
        end -= 1
    if _codex_rule_like(rows, at - 1) or at + 1 < end and _codex_rule_like(rows, at + 1):
        # A rule next to the composer: the look Codex draws where it cannot
        # learn the terminal's background. It is taken whole or not at all,
        # and never reaches the looser reading below.
        return _codex_between_rules(rows, raw_rows, at, end, cursor_column)
    # Codex may put a blank row before a later line of the draft. A footer
    # that the TUI did not draw dim is ambiguous, so we leave it alone.
    if _text(rest).strip():
        if (any(not dim and not _blank(ch) for ch, dim in rest)
                or cursor_column is not None and cursor_column != _INPUT_START_COLUMN):
            return False
        # A dim placeholder at the input start can precede a spacer and the
        # status area. Codex wraps the status across indented rows and can
        # color the shortcut keys. Keep their bold styling as proof of the
        # footer. tmux can keep plain padding after the dim hint when a
        # draft was erased. Multiline input omits the empty placeholder.
        if end > at + 2 and not _text(rows[at + 1]).strip():
            shortcuts = _CODEX_COLOR.sub("", raw_rows[end - 1])
            status = [_text(row) for row in rows[at + 2:end - 1]]
            if (_CODEX_SHORTCUTS.fullmatch(shortcuts)
                    and (not status or " · " in status[0]
                         and all(row.startswith("  ") and row.strip() for row in status))):
                return True
    if _typed(rest):
        return False
    for row in rows[at + 1:]:
        # The dim Codex footer can have an unstyled margin. A row made
        # only of spaces lacks the footer and may be a draft continuation.
        visible = next((i for i, (ch, _) in enumerate(row) if not _blank(ch)), None)
        if _typed(row if visible is None else row[visible:]):
            return False
    return True


def _codex_rule(text: str) -> bool:
    """A rule of Codex's composer: a long run of ─ and nothing else."""
    return len(text) >= _CODEX_RULE_MIN and set(text) == {_RULE}


def _codex_rule_like(rows: list[list[tuple[str, bool]]], i: int) -> bool:
    """Is row ``i`` a rule of Codex's composer, wherever in the row it stands?
    Loose on purpose: it only sends the screen to the strict reading."""
    return 0 <= i < len(rows) and _codex_rule(_text(rows[i]).strip())


_CODEX_STATUS_ROW = re.compile(r" {2}\S.*")


def _codex_between_rules(rows: list[list[tuple[str, bool]]], raw_rows: list[str], at: int, end: int,
                         cursor_column: int | None) -> bool | None:
    """Is this exactly Codex's empty composer between two rules? A list of
    what must be there, each thing in its place; nothing is allowed for.
    To call a draft empty is to type over it.

        ────────────────   a rule from the first column, nothing but ─
        › hint             the glyph, one space, a dim hint from the input start; the cursor there
        ────────────────   the same rule, in the same columns
          model · folder   Codex's status: one row or more, each two spaces in
          ? for shortcuts  Codex's shortcuts, the last thing on the screen

    Only spaces to the right of a row are free. Frames too short or missing
    the composer prompt prefix return None (unreadable)."""
    if (cursor_column is None or not _is_int(cursor_column) or cursor_column < _INPUT_START_COLUMN
            or at < 1 or end < at + 4 or end > len(rows) or end > len(raw_rows)):
        return None
    if cursor_column != _INPUT_START_COLUMN:
        return False
    row = rows[at]
    if len(row) < _INPUT_START_COLUMN or row[0][0] != _CODEX_PROMPT or row[1][0] != " ":
        return None
    rule = _text(rows[at - 1]).rstrip(" ")
    if not _codex_rule(rule) or _text(rows[at + 1]).rstrip(" ") != rule:
        return False
    hint = _text(row[_INPUT_START_COLUMN:]).rstrip(" ")
    if (not hint or _blank(hint[0])
            or not all(dim for _, dim in row[_INPUT_START_COLUMN:_INPUT_START_COLUMN + len(hint)])):
        return False

    def shortcuts(i: int) -> bool:
        return 0 <= i < len(raw_rows) and _CODEX_SHORTCUTS.fullmatch(_CODEX_COLOR.sub("", raw_rows[i])) is not None

    status = [_text(r) for r in rows[at + 2:end - 1]]
    return (bool(status) and " · " in status[0] and all(_CODEX_STATUS_ROW.fullmatch(r) for r in status)
            and shortcuts(end - 1) and not any(shortcuts(i) for i in range(at + 2, end - 1)))


def draft_matches(screen: str, tool: str, row: int, column: int, text: str, *, reject_stash: bool = False) -> bool:
    """A plain, unwrapped line must equal the operator bytes and have no hidden continuation."""
    if not (isinstance(screen, str) and isinstance(tool, str) and isinstance(text, str)
            and _is_int(row) and _is_int(column)):
        return False
    lines = screen.split("\n")
    if not 0 <= row < len(lines) or column != _INPUT_START_COLUMN + len(text):
        return False
    glyph = _prompt_glyph(tool)
    if not glyph:
        return False
    body = _after_prompt(_cells(lines[row]), glyph)
    if body is None or _text(body).rstrip(" ") != text.rstrip(" ") or any(dim for _, dim in body):
        return False
    if reject_stash and "draft stashed" in screen.lower():
        return False
    if tool in ("claude-code", "antigravity"):
        if row == 0 or row + 1 >= len(lines) or not _is_rule(_cells(lines[row + 1])):
            return False
        lines[row] = glyph + " "
    else:
        lines[row] = f"{glyph} \x1b[2mAsk Codex to do anything\x1b[0m"
    return _input_state("\n".join(lines), tool, cursor_row=row, cursor_column=_INPUT_START_COLUMN) is True


def _framed_draft_frame(screen: str, column: int, row: int, *, tool: str = "claude-code") -> str:
    """Capture only the composer, relative to its cursor, independent of chat output."""
    if not (isinstance(screen, str) and isinstance(tool, str) and _is_int(row) and _is_int(column)):
        return ""
    raw = screen.splitlines()
    rows = [_cells(line) for line in raw]
    glyph = _prompt_glyph(tool)
    if not glyph or not 0 < row < len(rows):
        return ""
    top = next((i for i in range(row, 0, -1)
                if _after_prompt(rows[i], glyph) is not None and _is_rule(rows[i - 1])), None)
    if top is None:
        return ""
    width = len(_text(rows[top - 1]).strip())
    if tool == "antigravity":
        bottom = _antigravity_bottom_rule(rows, top, width)
    else:
        bottom = next((i for i in range(len(rows) - 1, row, -1)
                       if len(rule := _text(rows[i]).strip()) >= width and all(ch == _RULE for ch in rule)), None)
    if bottom is None or _input_state(screen, tool, cursor_row=top, cursor_column=column) is not False:
        return ""
    return "\n".join([f"{row - top}:{column}", *(_text(cells) for cells in rows[top:bottom])])


def _claude_draft_frame(screen: str, column: int, row: int) -> str:
    return _framed_draft_frame(screen, column, row, tool="claude-code")


def _opencode_draft_frame(screen: str, column: int, row: int) -> str:
    if not (isinstance(screen, str) and _is_int(row) and _is_int(column)):
        return ""
    raw = screen.splitlines()
    rows = [_styled_cells(line) for line in raw]
    bounds = _opencode_composer_bounds(rows)
    if bounds is None:
        return ""
    top, bottom, _bar_col = bounds
    if not top <= row < bottom - 1:
        return ""
    if _opencode_input_state(rows, cursor_row=row, cursor_column=column) is not False:
        return ""
    return "\n".join([f"{row - top}:{column}", *(_styled_text(cells) for cells in rows[top:bottom - 1])])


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


def _codex_composer_end(rows: list[list[tuple[str, bool]]], raw_rows: list[str], top: int) -> int:
    if _codex_rule_like(rows, top - 1):
        bottom = next((i for i in range(top + 1, len(rows)) if _codex_rule_like(rows, i)), None)
        if bottom is not None:
            return bottom
    end = len(rows)
    while end > top + 1 and not _text(rows[end - 1]).strip():
        end -= 1
    if end > top + 1 and _CODEX_SHORTCUTS.fullmatch(_CODEX_COLOR.sub("", raw_rows[end - 1])):
        end -= 1
        while end > top + 1:
            row = rows[end - 1]
            txt = _text(row)
            if not txt.strip():
                end -= 1
                break
            non_blank = [(ch, dim) for ch, dim in row if not _blank(ch)]
            if non_blank and (all(dim for _, dim in non_blank) or _CODEX_STATUS_ROW.fullmatch(txt)):
                end -= 1
                continue
            break
    while end > top + 1 and not _text(rows[end - 1]).strip():
        end -= 1
    return end


def _screen_draft(screen: str, tool: str, row: int, column: int, width: int) -> tuple[str, bool] | None:
    """Extract the composer draft from physical ``capture-pane -pe`` output.

    Returns ``(text, complete)`` where ``complete`` is True ONLY when a single
    non-empty input line is provably visible in full (no dim placeholder cells,
    no wrap/scroll near the right edge, no trailing invisible spaces, and no
    control chars or attachment markers). When ``complete`` is False, ``text``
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
    rows = [[(ch, dim) for ch, dim, _ in sr] for sr in styled_rows]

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
        if (bottom == top + 1 and row == top and text0 and not has_dim0
                and not _has_unsafe_draft_chars(text0)
                and column == end_col
                and end_col < width - _RIGHT_MARGIN_CELLS):
            return text0, True
        lines = [text0] + [_strip_continuation_indent(_text(r).rstrip(" ")) for r in rows[top + 1:bottom]]
        while len(lines) > 1 and not lines[-1]:
            lines.pop()
        joined = "\n".join(lines).rstrip("\n")
        return (joined, False) if joined.strip() else None

    if tool == "opencode":
        bounds = _opencode_composer_bounds(styled_rows)
        if bounds is None:
            return None
        top, bottom, bar_col = bounds
        input_end = bottom - 1
        if not (top <= row < input_end):
            return None
        if _opencode_input_state(styled_rows, cursor_row=row, cursor_column=column) is not False:
            return None
        start_col = bar_col + _OPENCODE_INPUT_OFFSET
        right_edge = min(width, len(_styled_text(styled_rows[bottom]).rstrip(" ")))
        non_empty: list[tuple[int, list[tuple[str, bool, str]], str]] = []
        for idx in range(top, input_end):
            cells = styled_rows[idx][start_col:]
            txt = _styled_text(cells).rstrip(" ")
            if txt:
                non_empty.append((idx, cells, txt))
        if not non_empty:
            return None
        if len(non_empty) == 1 and non_empty[0][0] == row:
            _, cells0, text0 = non_empty[0]
            has_dim0 = any(dim and not _blank(ch) for ch, dim, _ in cells0)
            end_col = start_col + _display_width(text0)
            if (not has_dim0 and not _has_unsafe_draft_chars(text0)
                    and column == end_col
                    and end_col < right_edge - _RIGHT_MARGIN_CELLS):
                return text0, True
        return "\n".join(txt for _, _, txt in non_empty), False

    if tool == "codex":
        top = next((i for i in range(len(rows) - 1, -1, -1)
                    if _after_prompt(rows[i], _CODEX_PROMPT) is not None), None)
        if top is None or row < top:
            return None
        if _input_state(screen, "codex", cursor_column=column) is not False:
            return None
        comp_end = _codex_composer_end(rows, raw_lines, top)
        if row >= comp_end:
            return None
        body0 = _after_prompt(rows[top], _CODEX_PROMPT)
        if body0 is None:
            return None
        text0 = _text(body0).rstrip(" ")
        has_dim0 = any(dim and not _blank(ch) for ch, dim in body0)
        end_col = _INPUT_START_COLUMN + _display_width(text0)
        extra_non_empty = [r for r in rows[top + 1:comp_end] if _text(r).strip()]
        if (not extra_non_empty and row == top and text0 and not has_dim0
                and not _has_unsafe_draft_chars(text0)
                and column == end_col
                and end_col < width - _RIGHT_MARGIN_CELLS):
            return text0, True
        lines = [text0] + [_strip_continuation_indent(_text(r).rstrip(" ")) for r in rows[top + 1:comp_end]]
        while len(lines) > 1 and not lines[-1]:
            lines.pop()
        joined = "\n".join(lines).rstrip("\n")
        return (joined, False) if joined.strip() else None

    return None


def input_empty(screen: str, tool: str, *, cursor_row: int | None = None,
                cursor_column: int | None = None) -> bool:
    """An input line is safe to type into only when known empty."""
    return _input_state(screen, tool, cursor_row=cursor_row, cursor_column=cursor_column) is True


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
    meta = chat_meta(data_root, agent_id) or {}
    return str(meta.get("terminal") or "")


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


def _check(data_root: Path, agent_id: str, *, idle_only: bool = False,
           columns: int = 0, terminal_sid: str = "", recording: bool = False,
           draft_text: str | None = None, reject_stash: bool = False,
           draft_probe: bool = False) -> tuple[str, dict[str, str] | None, str]:
    if termlib.tmux_path() is None:
        return "", None, "no tmux"
    meta = chat_meta(data_root, agent_id)
    if meta is None:
        return "", None, "no such chat"
    tool = str(meta.get("tool") or "")
    if terminal_sid and tool != "codex":
        return "", None, WHY_NO_TERMINAL
    if idle_only and (meta.get("pending_turn") is not None or meta.get("helper")):
        return "", None, WHY_WORKING
    if idle_only and tool == "codex" and not meta.get("prompt_hook"):
        return "", None, WHY_UNREADABLE_INPUT
    if tool not in TOOLS:
        return "", None, f"the chat's tool ({tool or 'unknown'}) has no input line this server can read"
    sid = terminal_sid or str(meta.get("terminal") or "")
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
    if not recording and termlib.operator_editing(data_root, sid):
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
        if _antigravity_busy(display):
            return sid, None, WHY_WORKING
    elif tool == "opencode":
        if meta.get("pending_turn") is not None or _opencode_busy(display):
            return sid, None, WHY_WORKING
    elif idle_only and any("esc to interrupt" in _text(_cells(line)).lower() for line in display.split("\n")):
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
                    submit: Callable[[dict[str, str]], bool | None] | None = None) -> tuple[bool | None, str]:
    # A message fallback pins the tab found by process proof. Keep-alive
    # already selected its tab through its own idle-only check.
    codex_fallback = not idle_only and agent.startswith("codex-")
    current, pane, why = _check(data_root, agent, idle_only=idle_only or codex_fallback, columns=columns,
                              terminal_sid=sid if codex_fallback else "")
    if current != sid or pane is None or any(pane[k] != pinned[k] for k in ("id", "session", "pid")):
        return False, why if current == sid else ""
    try:
        with acquire_flock(termlib.input_lock(data_root, sid), timeout_s=0):
            if termlib.operator_editing(data_root, sid):
                return False, WHY_BUSY
            result = _submit(data_root, sid, pane, buf) if submit is None else submit(pane)
            return result, ""
    except FileSafetyError:
        return False, WHY_BUSY


def _type(data_root: Path, sid: str, pinned: dict[str, str], row: dict[str, str]) -> tuple[bool | None, str]:
    """Type one message into the pane we hold the lock of: its text goes
    into a tmux buffer first (no input reaches the pane), then one ledger
    write claims it and marks a resend unsafe, then the paste and Enter.
    A cut between any two steps leaves the message retried (nothing typed)
    or uncertain (possibly typed), as with a separate claim and begin."""
    buf = "sp-" + row["id"]
    try:
        loaded = _in_stage("tmux", termlib.tmux)(data_root, "load-buffer", "-b", buf, "-",
                                                 input=msgledger.terminal_text(row)).returncode == 0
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
            sent, why = _submit_checked(data_root, sid, pinned, claimed["to_agent"], buf)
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
    current, pane, _ = _check(root, agent, idle_only=True, terminal_sid=sid if agent.startswith("codex-") else "", **kwargs)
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


def _screen_draft_start_col(pane: dict[str, str], tool: str) -> int | None:
    if tool in ("claude-code", "antigravity", "codex"):
        return _INPUT_START_COLUMN
    if tool == "opencode":
        phys = pane.get("draft_physical")
        if not isinstance(phys, str) or not phys:
            return None
        bounds = _opencode_composer_bounds([_styled_cells(line) for line in phys.splitlines()])
        return None if bounds is None else bounds[2] + _OPENCODE_INPUT_OFFSET
    return None


def _prove_screen_draft_end(
    root: Path,
    sid: str,
    agent: str,
    pane: dict[str, str],
    identity: tuple[str, ...],
    revision: int,
    tool: str,
    text: str,
) -> tuple[dict[str, str] | None, dict[str, str]]:
    """Prove via C-a -> C-e that no invisible trailing whitespace sits past ``text``.

    Returns ``(proved_pane, latest_pane)``. ``proved_pane`` is non-None ONLY when
    C-a moves the cursor to ``start_col`` and C-e moves it back to exactly ``end_col``.
    If C-e lands past ``end_col`` (invisible trailing spaces/tabs), the draft is left
    untouched on screen and the idle timer carries onto the updated cursor frame.
    """
    start_col = _screen_draft_start_col(pane, tool)
    if start_col is None:
        return None, pane
    end_col = start_col + _display_width(text)
    if end_col <= start_col or int(pane.get("cursor_x") or -1) != end_col:
        return None, pane
    if _guarded_pane_action(root, sid, pane, f"send-keys -t {pane['id']} C-a") is not True:
        return None, pane
    at_start: dict[str, str] | None = None
    for _ in range(_DRAFT_REDRAW_ATTEMPTS):
        if termlib.operator_revision(root, sid) != revision or termlib.operator_editing(root, sid):
            return None, pane
        cur = _draft_check(root, sid, agent, draft_probe=True)
        if (cur is not None and draftdelivery.pane_identity(cur) == identity
                and int(cur["cursor_x"]) == start_col):
            got = _extract_pane_screen_draft(cur, tool)
            if got is not None and got[0] == text:
                at_start = cur
                break
        time.sleep(_DRAFT_REDRAW_WAIT_S)
    if at_start is None:
        return None, pane
    if _guarded_pane_action(root, sid, at_start, f"send-keys -t {at_start['id']} C-e") is not True:
        draftdelivery.carry_editor_frame(root, sid, revision, pane, at_start)
        return None, at_start
    at_end: dict[str, str] | None = None
    for _ in range(_DRAFT_REDRAW_ATTEMPTS):
        if termlib.operator_revision(root, sid) != revision or termlib.operator_editing(root, sid):
            return None, at_start
        cur = _draft_check(root, sid, agent, draft_probe=True)
        if (cur is not None and draftdelivery.pane_identity(cur) == identity
                and int(cur["cursor_x"]) >= end_col):
            at_end = cur
            break
        time.sleep(_DRAFT_REDRAW_WAIT_S)
    if at_end is None:
        draftdelivery.carry_editor_frame(root, sid, revision, pane, at_start)
        return None, at_start
    if termlib.operator_revision(root, sid) != revision or termlib.operator_editing(root, sid):
        return None, at_end
    got_end = _extract_pane_screen_draft(at_end, tool)
    if got_end == (text, True) and int(at_end["cursor_x"]) == end_col:
        return at_end, at_end
    draftdelivery.carry_editor_frame(root, sid, revision, pane, at_end)
    return None, at_end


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
       - Screen-copy (primary for all 4 tools, works without SP_DRAFT_EDITOR) when a
         single-line draft is provably visible in full;
       - External editor (SP_DRAFT_EDITOR) when connected and screen is incomplete.
    3. When lossless move is impossible: emit stall ``draft_stuck`` + throttled warning.
       If ``agent.draft_force_delivery`` is enabled and the same draft stays unchanged for
       ``agent.draft_force_minutes`` (default 45 min), copy what is visible to draft-recovery
       with ``lossy=True``, clear the composer, and deliver (restoring best-effort afterwards).
    """
    try:
        with acquire_flock(termlib.input_lock(root, sid), timeout_s=0):
            if draftdelivery.saved(root, sid):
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
            stuck_cause = "no_editor_connection"

            # Path A: Claude Code native stash (lossless even for multi-line/images).
            if tool == "claude-code" and _claude_stash_present(root, pane) is False:
                moved_claude = _move_claude_native_stash(root, sid, agent, pane, identity, revision, extracted, connection)
                if moved_claude is not None:
                    _clear_draft_stuck(root, sid)
                    return moved_claude
                stuck_cause = "stash_failed"

            # Path B: Primary lossless screen-copy (all 4 tools, no SP_DRAFT_EDITOR needed).
            if extracted is not None and extracted[1] is True:
                text = extracted[0]
                proved, latest = _prove_screen_draft_end(root, sid, agent, pane, identity, revision, tool, text)
                pane = latest
                if termlib.operator_editing(root, sid) or termlib.operator_revision(root, sid) != revision:
                    return None, None
                if proved is not None:
                    candidate = draftdelivery.Candidate(agent, tool or "codex", identity, revision, text, 0)
                    draftdelivery.save(root, sid, candidate, proved, frame=proved["draft_row"], method="screen")
                    fresh = _draft_check(root, sid, agent, draft_probe=True)
                    if (fresh != proved or termlib.operator_editing(root, sid)
                            or termlib.operator_revision(root, sid) != revision):
                        draftdelivery.discard_saved(root, sid)
                        return None, None
                    cleared = _guarded_pane_action(root, sid, proved, _single_line_clear_action(tool, proved["id"]))
                    if cleared is True:
                        empty = _wait_for_empty_composer(root, sid, agent, identity, revision)
                        if empty is not None:
                            _clear_draft_stuck(root, sid)
                            return empty, candidate
                    after_clear = _draft_check(root, sid, agent, draft_probe=True)
                    if cleared is False or (after_clear is not None and after_clear.get("draft_row") == proved["draft_row"]):
                        draftdelivery.discard_saved(root, sid)
                    stuck_cause = "clear_failed"
                else:
                    stuck_cause = "trailing_whitespace"

            # Path C: Secondary lossless external editor (multi-line / wrapped / markers).
            if connection is not None and not (tool == "claude-code" and _claude_stash_present(root, pane) is not False):
                moved_editor = _transfer_via_editor(root, sid, agent, pane, identity, revision, tool, connection)
                if moved_editor is not None:
                    _clear_draft_stuck(root, sid)
                    return moved_editor
                stuck_cause = "transfer_failed"

            # Lossless move was impossible: check hard delivery threshold (same observe_editor clock).
            force_on = bool(cfg.get("agent.draft_force_delivery", True))
            force_minutes = int(cfg.get("agent.draft_force_minutes", app_settings.DRAFT_FORCE_DEFAULT_MINUTES))
            force_wait = max(idle_wait, force_minutes * _SECONDS_PER_MINUTE)
            if not force_on or not draftdelivery.observe_editor(root, sid, revision, pane, force_wait):
                _note_draft_stuck(root, sid, agent, stuck_cause)
                return None, None

            # Hard delivery after threshold: save best-effort visible text, clear composer, deliver.
            best_text = extracted[0] if extracted is not None else _fallback_visible_text(pane)
            candidate = draftdelivery.Candidate(agent, tool or "codex", identity, revision, best_text, 0)
            draftdelivery.save(root, sid, candidate, pane, frame=pane["draft_row"], method="force", lossy=True)
            empty = _clear_composer_force(root, sid, agent, pane, identity, revision, tool)
            if empty is not None:
                draftdelivery.note_force_delivery(root, agent, force_minutes)
                _clear_draft_stuck(root, sid)
                log.warning("force-moved unmovable draft in %s (%s) after %d min (%s)",
                            sid, agent, force_minutes, stuck_cause)
                return empty, candidate
            after_force = _draft_check(root, sid, agent, draft_probe=True)
            if after_force is not None and after_force.get("draft_row") == pane["draft_row"]:
                draftdelivery.discard_saved(root, sid)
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
            if not _stash_exported_claude(root, sid, agent, pane, revision):
                draftdelivery.discard_saved(root, sid)
                return None
            empty = _wait_for_empty_composer(root, sid, agent, identity, revision, require_claude_stash=True)
            if empty is not None:
                return empty, candidate
            still = _draft_check(root, sid, agent, draft_probe=True)
            if still is not None and still.get("draft_row") == pane["draft_row"] and _claude_stash_present(root, still) is False:
                draftdelivery.discard_saved(root, sid)
            return None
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
) -> tuple[dict[str, str], draftdelivery.Candidate] | None:
    native = tool == "claude-code"
    opencode = tool == "opencode"
    if native and _claude_stash_present(root, pane) is not False:
        return None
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
            frame=pane["draft_row"] if native else "",
            method="claude_stash" if native else "editor",
        )
        return termlib.operator_revision(root, sid) == revision and not termlib.operator_editing(root, sid)

    mode = "verify" if (native or opencode) else "stash"
    if not drafteditor.transfer(*connection, mode, "",
                                lambda: _draft_editor_key(root, sid, agent, pane), accept,
                                publish=lambda grant: termlib.commit_operator_action(root, sid, revision, grant)):
        return None
    if native and not _stash_exported_claude(root, sid, agent, pane, revision):
        return None
    if opencode:
        cleared = _clear_exported_opencode(root, sid, agent, pane, revision)
        if cleared is False:
            draftdelivery.discard_saved(root, sid)
        if cleared is not True:
            return None
    empty = _wait_for_empty_composer(root, sid, agent, identity, revision, require_claude_stash=native)
    if empty is not None and candidate is not None:
        return empty, candidate
    return None


def _claude_stash_present(root: Path, pane: dict[str, str]) -> bool | None:
    frame = termlib.tmux_read(root, "capture-pane", "-p", "-t", pane["id"])
    if frame.returncode or not frame.stdout:
        return None
    return "draft stashed" in frame.stdout.lower()


def _stash_exported_claude(root: Path, sid: str, agent: str, before: dict[str, str], revision: int) -> bool:
    for _ in range(_DRAFT_REDRAW_ATTEMPTS):
        if termlib.operator_revision(root, sid) != revision or termlib.operator_editing(root, sid):
            return False
        current = _draft_check(root, sid, agent, draft_probe=True)
        if (current and draftdelivery.pane_identity(current) == draftdelivery.pane_identity(before)
                and current["draft_row"] == before["draft_row"] and _claude_stash_present(root, current) is False):
            return _guarded_pane_action(root, sid, current, f"send-keys -t {current['id']} C-s") is True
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
    if record.get("lossy"):
        draftdelivery.archive_lossy(root, sid, restored=False)
    else:
        draftdelivery.manual(root, sid)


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
        with acquire_flock(termlib.input_lock(root, sid), timeout_s=0):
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
            current, pane, why = _check(root, agent, idle_only=True, terminal_sid=sid if agent.startswith("codex-") else "")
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
                    draftdelivery.archive_lossy(root, sid, restored=ok_screen)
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
            mode = "verify_keep" if _tool_of_agent(agent) == "antigravity" else "verify"
            return connection is not None and drafteditor.transfer(
                *connection, mode, "", lambda pinned=current: _draft_editor_key(root, sid, agent, pinned),
                lambda before: before == text and unchanged(),
                publish=lambda grant: termlib.commit_operator_action(root, sid, revision, grant),
            )
        if attempt + 1 < attempts:
            time.sleep(_DRAFT_REDRAW_WAIT_S)
    return False


def _try_in_pane(data_root: Path, sid: str, msg_id: str) -> tuple[bool, str]:
    row = _in_stage("ledger", msgledger.find)(data_root, msg_id)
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
    agent = row["to_agent"]
    codex = agent.startswith("codex-")
    current, pane, why = _check(data_root, agent, idle_only=codex, terminal_sid=sid if codex else "")
    moved = None
    if current == sid and pane is None and why == WHY_INPUT:
        pane, moved = _move_draft(data_root, sid, agent)
    else:
        _clear_draft_stuck(data_root, sid)
    if pane is None:
        return False, why
    if current != sid:
        return False, "the chat's terminal changed"
    ok: bool | None = False
    try:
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
    row = _in_stage("ledger", msgledger.find)(data_root, msg_id)
    if row is not None and seen is not None:
        seen["agent"] = row["to_agent"]
    if row and not any(row[key] for key in ("delivered_via", "terminal_state", "codex_thread", "strayed")):
        if _in_stage("startup", termlib.startup_for_agent)(data_root, row["to_agent"]):
            return False, WHY_STARTUP
    if not row or not row["to_agent"].startswith("codex-") or row["terminal_state"]:
        return try_terminal(data_root, msg_id)
    if row["delivered_via"]:
        return False, "already delivered"
    try:
        return _in_stage("codex", codexdelivery.try_delivery)(data_root, row, chat_meta(data_root, row["to_agent"]) or {})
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


@dataclass
class _Backoff:
    reason: str
    fails: int
    next_at: float
    held_since: float = 0.0   # when the run first held the recipient back


_backoff: dict[tuple[str, str], _Backoff] = {}


def _end_backoff(key: tuple[str, str], why: str, now: float | None = None) -> None:
    """Forget a recipient's run; when it was holding messages back, the
    measurement log says so and for how long."""
    b = _backoff.pop(key, None)
    if b is not None and b.held_since:
        held = (time.monotonic() if now is None else now) - b.held_since
        ultralog.emit("backoff", event="release", agent=key[1], reason=b.reason, fails=b.fails,
                      held_s=round(max(0.0, held), 3), why=why)


def _held_back(data_root: Path, agent: str, now: float) -> bool:
    b = _backoff.get((str(data_root), agent))
    return b is not None and now < b.next_at


def _pause(reason: str, fails: int) -> float:
    """How long the loop leaves a recipient alone after its ``fails``-th
    failure in a row for ``reason``; 0 is «try at the next round»."""
    if reason in _GROWING:
        return min(UNREADABLE_MAX_PAUSE_S, UNREADABLE_FIRST_PAUSE_S * 2 ** min(fails - 1, 8))
    return BACKOFF_SECONDS if fails >= BACKOFF_AFTER else 0.0


def clear_backoff(data_root: Path, agent: str) -> None:
    """A message reached ``agent`` another way (typed when it was sent):
    its other waiting messages go back to the loop's usual rhythm."""
    _end_backoff((str(data_root), agent), "typed when sent")


def _note_round(data_root: Path, agent: str, sent: bool, reason: str, now: float) -> None:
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
    # Held from the first pause longer than the loop's own step.
    if pause > UNREADABLE_FIRST_PAUSE_S and not held_since:
        held_since = now
        ultralog.emit("backoff", event="hold", agent=agent, reason=reason, fails=fails, next_in_s=pause)
    _backoff[key] = _Backoff(reason, fails, now + pause, held_since)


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
    msgledger.reconcile(data_root)
    rows = msgledger.waiting(data_root)
    typed = 0
    reasons: dict[str, str] = {}
    now = time.monotonic()
    rounds: dict[str, tuple[bool, str]] = {}
    stalls: dict[str, dict[str, Any]] | None = None
    for r in rows:
        agent = r["to_agent"]
        if _held_back(data_root, agent, now):
            continue
        try:
            ok, why = try_delivery(data_root, r["id"])
        except Exception:  # noqa: BLE001 — one message must not stop the round
            log.exception("message %s not typed", r["id"])
            ok, why = False, ""
        typed += ok
        code = "" if ok else waiting_reason(agent, why)
        if not ok:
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
        # One count per recipient and round: a success wins, else the
        # first failure's reason. Backoff uses transport's own code except
        # stuck drafts which reuse _GROWING so retries keep going without spinning.
        backoff_code = "draft_stuck" if told == "stall_draft_stuck" else code
        if ok or agent not in rounds:
            rounds[agent] = (bool(ok), backoff_code)
    for agent, (sent, code) in rounds.items():
        _note_round(data_root, agent, sent, code, now)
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
