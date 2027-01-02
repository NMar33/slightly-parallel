"""What the capture hooks and the server both need — one copy of each.

The hooks (scripts/hooks/*.py) run with whatever Python the operator's tool
finds and cannot import the backend package, so they load this file by
path, the way they load ``turntimes.py``. That is the whole contract of
this module: standard library only, no relative imports, nothing that
costs time at import.

What still lives in two places (a regex the hook and sessions.py both
compile, the setting defaults) is held equal by tests/test_hook_parity.py.
"""

from __future__ import annotations

import base64
import binascii
import bisect
import errno
import hashlib
import json
import math
import os
import re
import shutil
import signal
import stat
import struct
import subprocess
import tempfile
import threading
import sys
import time
import zlib
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from functools import cache
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, NamedTuple, Sequence
from uuid import UUID


def agent_name(meta: dict[str, Any], *, use_title: bool = True) -> str:
    """Lists may fall back to a chat title. Notices use only an explicit text name."""
    value = meta.get("agent_name")
    if not use_title and not isinstance(value, str):
        return ""
    name = str(value or "")
    if name and name != str(meta.get("agent_id") or ""):
        return name
    return str(meta.get("chat_title") or "") if use_title else ""


def pasted_content_patterns(*, exact_name: bool, ignore_case: bool = False):
    """Build the block and tag matchers for a captured paste."""
    name = r"pasted_content\b" if exact_name else "pasted_content"
    flags = re.DOTALL | (re.IGNORECASE if ignore_case else 0)
    return (re.compile(rf"<{name}[^>]*>(.*?)</{name}[^>]*>", flags),
            re.compile(rf"</?{name}[^>]*>", flags))


PROCESS_LOOKUP_TIMEOUT_S = 2
WINDOWS_REPLACE_MAX_ATTEMPTS = 40
WINDOWS_REPLACE_RETRY_DELAY_S = 0.025
HOOK_LOCK_TIMEOUT_S = 2.0
HOOK_PROMPT_LOCK_TIMEOUT_S = 0.075
HOOK_STOP_LOCK_TIMEOUT_S = 3.0
HOOK_LOCK_POLL_INTERVAL_S = 0.01
PENDING_CAPTURE_DIR = "pending-capture"
QUOTE_INDEX_FILE = "quote-index.jsonl"
QUOTE_SPANS_FILE = "quote-spans.jsonl"
PROCESS_ANCESTOR_LIMIT = 12

try:  # pragma: no cover — non-Unix platforms
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]
try:  # pragma: no cover — Windows: the same lock, spelled msvcrt.locking
    import msvcrt
except ImportError:  # pragma: no cover
    msvcrt = None  # type: ignore[assignment]

# ---------------------------------------------------------------------------
# Who is speaking
# ---------------------------------------------------------------------------

#: What a tool hands in as the person's message that the person never typed:
#: a task notification, the harness's own notes, the echo of a command, a
#: helper agent's report. The hook does not capture these; the server reads
#: no command out of them.
NOT_OPERATOR: tuple[str, ...] = (
    "<task-notification",
    "<system-",
    "<local-command",
    "<command-",
    "Another Claude session sent a message",
    "<agent-message",
    # Another session's message (SendMessage across sessions), Claude Code
    # 2.1.3xx: a queued_command of origin "peer" whose prompt opens so. The
    # prompt hook fires for it as for a typed message, before any record
    # with its origin is written: only the prefix tells it.
    "<cross-session-message",
    # A helper stopped from the tasks panel (a queued_command with no origin,
    # commandMode "task-notification"; reached chat.md as a turn in 2.1.2xx).
    'Background agent "',
    # A message another agent sent through Slightly Parallel, as chat.md
    # keeps it once the hook has checked its marker against the ledger
    # (msgledger.py wrap): the sender's words, never the operator's command.
    "<sp-message",
)

#: The tool's own bookkeeping inside a Claude Code transcript — "user"
#: records that are no prompt. Only for reading transcripts: a person may
#: well open a message with "Caveat:", so the hook does not skip on it.
TRANSCRIPT_NOISE: tuple[str, ...] = ("<command-", "<local-command", "Caveat:")

# The full synthetic messages written when Claude Code interrupts a request.
_CLAUDE_INTERRUPTION_NOTES = frozenset({
    "[Request interrupted by user]",
    "[Request interrupted by user for tool use]",
    "[Request interrupted: the session ended before this agent finished. Nobody asked it to stop.]",
})
_CLAUDE_TRANSCRIPT_PREFIXES = NOT_OPERATOR + TRANSCRIPT_NOISE + ("<bash-",)


#: Where a Claude Code prompt came from, as its transcript record says
#: (``turnOrigin``, ``origin.kind``): the operator is "human"; ``claude -p``
#: and the Agent SDK are "sdk" (a helper chat, HELPER_KINDS). The rest the
#: tool wrote itself: a scheduled task's prompt (CronCreate, ScheduleWakeup),
#: a background task's notification, a message from another session or a
#: helper (SendMessage, a subagent's report), the "usage limit has reset,
#: continue" prompt.
OPERATOR_ORIGINS = frozenset({"human", "sdk"})
TOOL_ORIGINS = frozenset({"scheduled", "task_notification", "task-notification", "peer",
                          "auto_continuation", "auto-continuation"})
#: Origins seen only inside a subagent's own transcript (a coordinator's
#: brief): never at the prompt hook, and a sidechain the importer skips.
#: Not skipped by the rule — a coordinated session that did reach the hook
#: would otherwise record nothing — but known to the probe.
SUBAGENT_ORIGINS = frozenset({"coordinator"})
#: ``promptSource`` of the operator's prompts (typed, a suggestion taken, a
#: prompt queued while the agent worked) and of the rest.
OPERATOR_SOURCES = frozenset({"typed", "suggestion_accepted", "queued", "sdk"})


def _origin_kind(rec: dict[str, Any]) -> str:
    o = rec.get("origin")
    return str(o.get("kind") or "") if isinstance(o, dict) else ""


def is_claude_transcript_prompt(rec: dict[str, Any], text: str) -> bool:
    """Exclude transcript-only records, using text for unmarked interruption notes."""
    text = text.strip()
    if not text or text.startswith(_CLAUDE_TRANSCRIPT_PREFIXES):
        return False
    return (text not in _CLAUDE_INTERRUPTION_NOTES
            or str(rec.get("turnOrigin") or "") in OPERATOR_ORIGINS
            or _origin_kind(rec) in OPERATOR_ORIGINS
            or str(rec.get("promptSource") or "") in OPERATOR_SOURCES)


def tool_wrote(rec: Any) -> bool:
    """A Claude Code transcript "user" record (or a prompt hook's payload)
    the tool put in the chat itself, not the operator typing — as the record
    says: ``isMeta``, ``promptSource`` "system", an origin the tool names
    (TOOL_ORIGINS), a wake-up or a scheduled task's id, a queued
    notification (``commandMode``, queued_prompt). The one rule the
    prompt hook, the importer and the capture check read. A record with none
    of these (one with an origin this list does not know yet included) is
    the operator's: a message is never dropped on a guess, and the probe in
    tests/test_injected_prompts.py fails when the newest local transcript
    holds an origin or a source these lists do not know."""
    if not isinstance(rec, dict):
        return False
    if rec.get("isMeta") or str(rec.get("promptSource") or "") == "system":
        return True
    if rec.get("wakeupSource") or rec.get("scheduledTaskId"):
        return True
    if str(rec.get("commandMode") or "") == "task-notification":
        return True
    return str(rec.get("turnOrigin") or "") in TOOL_ORIGINS or _origin_kind(rec) in TOOL_ORIGINS


#: ``commandMode`` of a queued_command (QUEUED): the operator's message is
#: "prompt"; "task-notification" the tool's (a background task done, a
#: helper stopped). An older build wrote none.
QUEUED_MODES = frozenset({"prompt", "task-notification", ""})


def queued_prompt(rec: Any) -> dict[str, Any] | None:
    """A message Claude Code delivered into a running turn, as a "user"
    record — None for any other record.

    A message the operator types while the agent works is not written as a
    "user" record: it is an ``attachment`` of type ``queued_command`` (its
    text in ``prompt``, ``origin.kind`` "human", ``commandMode`` "prompt"),
    written when it reaches the model, with the time it was typed. The
    prompt hook fires earlier, as it is typed: then the transcript holds
    only a ``queue-operation`` "enqueue" with the words and no origin, so
    the hook tells the tool's messages by their prefix (NOT_OPERATOR). A
    message typed after the turn ended is sent as a "user" record with
    ``promptSource`` "queued", and no prompt event comes for it then.
    Another session's message, a background task's notification and a
    helper's report come as queued_command too, with their own origin. The record answered has the attachment's marks where
    tool_wrote and is_human_prompt read them, so every reader (the hook,
    the importer, the capture check) judges both shapes by one rule."""
    if not isinstance(rec, dict) or rec.get("type") != "attachment":
        return None
    a = rec.get("attachment")
    if not isinstance(a, dict) or a.get("type") != "queued_command":
        return None
    text = a.get("prompt")
    if isinstance(text, list):  # parts, in case a build sends them
        text = "\n".join(str(p.get("text") or "") for p in text if isinstance(p, dict) and p.get("type") == "text")
    if not isinstance(text, str):
        return None
    out: dict[str, Any] = {"type": "user", "message": {"role": "user", "content": text}, "queued": True,
                           "commandMode": str(a.get("commandMode") or "")}
    for key in ("uuid", "timestamp", "isSidechain", "forkedFrom", "sessionId"):
        if key in rec:
            out[key] = rec[key]
    for key in ("origin", "isMeta"):
        if key in a:
            out[key] = a[key]
    return out


def prompt_record(rec: Any) -> dict[str, Any] | None:
    """A transcript record as a prompt: a "user" record that is no tool
    result as it is, a queued message (queued_prompt) as a "user" record;
    None for anything else. Whose it is, tool_wrote says."""
    if not isinstance(rec, dict):
        return None
    if rec.get("type") == "user":
        return rec if is_human_prompt(rec) else None
    return queued_prompt(rec)


def operator_wrote(text: str) -> bool:
    """A prompt's text that may be the operator's: not one the tool hands in
    under a prefix of its own (NOT_OPERATOR). Every adapter's turn reads its
    commands only from such a text (capture.py open_turn), as the server
    does (sessions.operator_text)."""
    return not (text or "").lstrip().startswith(NOT_OPERATOR)


def standalone_operator_tag(text: str, tag: str) -> bool:
    """A command typed on its own by the operator."""
    return operator_wrote(text) and text.strip().casefold() == tag


# ---------------------------------------------------------------------------
# The ### suppressor
# ---------------------------------------------------------------------------

#: A command written with three hashes (``###now-todo``, ``###done``) is the
#: message's only command: every other tag in it is silenced — the ones in a
#: pasted reply, a log, a document. Every tag reader goes through
#: command_text, the hook's and the server's alike.
_LOUD_RE = re.compile(r"(?<![\w#])###(?=[A-Za-z])")
#: A tag's ``#``: the regexes of every command read ``(?<![\w#])#word``, so a
#: second ``#`` in front makes it read by none.
_TAG_HASH_RE = re.compile(r"(?<![\w#])#(?=[A-Za-z])")
#: Inside a confirmed SP quote span, both ``#word`` and ``###word`` are
#: silenced to ``##word`` before ``#mute`` and ``###`` run, so a quoted
#: ``#mute`` or ``###`` never suppresses real operator tags outside the quote.
_QUOTE_TAG_HASH_RE = re.compile(r"(?<![\w#])(?:#|###)(?=[A-Za-z])")


#: ``#mute`` anywhere in a message: no command in it runs, ``###`` ones too.
_MUTE_RE = re.compile(r"(?<![\w#])#mute(?![\w-])", re.IGNORECASE)
_MUTED_RE = re.compile(r"(?<![\w#])##mute(?![\w-])", re.IGNORECASE)


def _silence_quote_spans(text: str, quote_spans: Sequence[tuple[int, int]]) -> str:
    """Mask ``#tag`` and ``###tag`` strictly inside ``quote_spans`` to ``##tag``."""
    valid = sorted(
        (max(0, int(s)), min(len(text), int(e)))
        for s, e in quote_spans
        if int(s) < int(e) and int(s) < len(text) and int(e) > 0
    )
    if not valid:
        return text
    merged: list[tuple[int, int]] = [valid[0]]
    for s, e in valid[1:]:
        ps, pe = merged[-1]
        if s <= pe:
            if e > pe:
                merged[-1] = (ps, e)
        else:
            merged.append((s, e))

    def _mask(match: re.Match[str]) -> str:
        ms, me = match.start(), match.end()
        for s, e in merged:
            if ms < s:
                return match.group(0)
            if s <= ms and me <= e:
                return "##"
        return match.group(0)

    return _QUOTE_TAG_HASH_RE.sub(_mask, text)


def command_text(text: str, *, quote_spans: Sequence[tuple[int, int]] = ()) -> str:
    """The message as the commands read it. Tags inside confirmed SP
    ``quote_spans`` are silenced first (``#`` / ``###`` → ``##``) so a quoted
    ``#mute`` or ``###`` never suppresses the operator's own commands. Then
    with ``#mute`` in it, every tag is silenced (its ``#`` doubled) but
    ``#mute`` itself, so the notice can say so. Else, with a ``###`` command
    in it, that command reads as an ordinary one and every other tag is
    silenced; without one, the message as it is."""
    if not text:
        return text
    if quote_spans:
        text = _silence_quote_spans(text, quote_spans)
    if _MUTE_RE.search(text):
        return _MUTED_RE.sub("#mute", _TAG_HASH_RE.sub("##", _LOUD_RE.sub("#", text)))
    if not _LOUD_RE.search(text):
        return text
    return _LOUD_RE.sub("#", _TAG_HASH_RE.sub("##", text))


# ---------------------------------------------------------------------------
# #think — the operator's think mark (thinklib.py applies it)
# ---------------------------------------------------------------------------

#: ``#think`` and ``#think-off``; ``#thinking`` and ``##think`` are text.
THINK_TAG_RE = re.compile(r"(?<![\w#])#think(?![\w-])", re.IGNORECASE)
THINK_OFF_TAG_RE = re.compile(r"(?<![\w#])#think-off(?![\w-])", re.IGNORECASE)
EASY_TAG_RE = re.compile(r"(?<![\w#])#easy(?![\w-])", re.IGNORECASE)
EASY_OFF_TAG_RE = re.compile(r"(?<![\w#])#easy-off(?![\w-])", re.IGNORECASE)
DUE_TAG_RE = re.compile(r"(?<![\w#])#due(?![\w-])", re.IGNORECASE)
P1_TAG_RE = re.compile(r"(?<![\w#])#p1(?![\w-])", re.IGNORECASE)
P2_TAG_RE = re.compile(r"(?<![\w#])#p2(?![\w-])", re.IGNORECASE)
P3_TAG_RE = re.compile(r"(?<![\w#])#p3(?![\w-])", re.IGNORECASE)
EASY_ORDER_MARKER = "sp-easy-order"
#: A task id as the server reads one (task_refs.py); the parity test holds them equal.
_THINK_ID_RE = re.compile(r"\b(tk_[a-z0-9][a-z0-9_-]{2,40})(?:\.\d{1,3})?\b")
#: What may stand between the tag and its ids, and between two ids.
_THINK_GAP_RE = re.compile(r"[\s,;:/()\[\]{}]*(?:(?:and|и)[\s,;:/()\[\]{}]+)?", re.IGNORECASE)


def think_targets(command: str, creates: bool = False) -> dict[str, list[str]]:
    """The tasks each of ``#think`` and ``#think-off`` names in a message as
    the commands read it (command_text): only the ids written beside the
    tag — the list after it, else the one right before it — as #done reads
    them. An id elsewhere in the message (a pasted log, an earlier mention)
    is never taken: a tag with none beside it names no task, and the card a
    #now / #task in the message makes carries the mark instead (``creates``
    says so to the caller; it does not widen the ids). An id named by both
    tags goes to the one written later. A kind not in the message is not a
    key. The hook's notice and the server read the message by this one rule."""
    del creates  # the card's mark is the creator's business (tasklib, nowlib)
    return _mark_targets(command, (("think", THINK_TAG_RE), ("think-off", THINK_OFF_TAG_RE)))


def easy_targets(command: str) -> dict[str, list[str]]:
    """The task IDs adjacent to each Easy command, using the Think grammar."""
    return _mark_targets(command, (("easy", EASY_TAG_RE), ("easy-off", EASY_OFF_TAG_RE)))


def priority_targets(command: str) -> dict[str, list[str]]:
    """The task IDs adjacent to #p1, #p2 and #p3 queue tags, using the Think grammar."""
    return _mark_targets(command, (("p1", P1_TAG_RE), ("p2", P2_TAG_RE), ("p3", P3_TAG_RE)))


def _mark_targets(command: str, marks: tuple[tuple[str, re.Pattern[str]], ...]) -> dict[str, list[str]]:
    ids = list(_THINK_ID_RE.finditer(command or ""))
    found: dict[str, tuple[int, str]] = {}   # id → (position of its tag, kind)
    kinds: list[str] = []
    for kind, rx in marks:
        tags = list(rx.finditer(command or ""))
        if not tags:
            continue
        kinds.append(kind)
        for tag in tags:
            named: list[str] = []
            edge = tag.end()
            for m in ids:
                if m.start() < edge:
                    continue
                if not _THINK_GAP_RE.fullmatch(command[edge:m.start()]):
                    break
                named.append(m.group(1))
                edge = m.end()
            if not named:
                # The list after the tag is its list; else the ids right before it.
                edge = tag.start()
                for m in reversed(ids):
                    if m.end() > edge:
                        continue
                    if not _THINK_GAP_RE.fullmatch(command[m.end():edge]):
                        break
                    named.append(m.group(1))
                    edge = m.start()
            for tid in named:
                if tid not in found or found[tid][0] < tag.start():
                    found[tid] = (tag.start(), kind)
    out: dict[str, list[str]] = {k: [] for k in kinds}
    for tid, (_pos, kind) in sorted(found.items(), key=lambda kv: kv[1][0]):
        out[kind].append(tid)
    return out


# ---------------------------------------------------------------------------
# Braces after #task / #now: the project and the lane (tk_d1d25a4d step 3,
# note nt_258a7ed7 §3). The hook and the server read them here, both.
# ---------------------------------------------------------------------------

BRACE_MAX = 80
_BRACE_RE = re.compile(r"[ \t]*\{([^}\n]{1,%d})\}" % BRACE_MAX)
NEAR_MISS = 0.8
PROJECT_PREFIX, LANE_PREFIX = "project:", "lane:"


def task_braces(after_tag: str) -> list[str]:
    """The ``{…}`` groups right after a #task / #now tag, in order: each at
    most 80 characters on one line, spaces or tabs between them; its words
    with their spaces collapsed. The first thing that is not a group ends
    them (``#task {ui} fix {x}`` is one group)."""
    out: list[str] = []
    pos = 0
    text = after_tag or ""
    while True:
        m = _BRACE_RE.match(text, pos)
        if m is None:
            return out
        out.append(" ".join(m.group(1).split()))
        pos = m.end()


TEAM_COMMANDS: tuple[str, ...] = ("team", "team-role", "team-permissions")
MCP_VIA_HEADER = b"x-sp-via"
MCP_VIA_HEADERS = (MCP_VIA_HEADER, b"x-merkhet-via")


def mcp_marked(headers: Iterable[tuple[bytes, bytes]]) -> bool:
    """Recognize any MCP marker, even when the header name occurs more than once."""
    return any(k.lower() in MCP_VIA_HEADERS and v.lower() == b"mcp" for k, v in headers)
_TEAM_TAG_RE = re.compile(r"(?<![\w#])#(team-permissions|team-role|team)(?![\w-])", re.IGNORECASE)
_STANDALONE_TEAM_ARG_RE = re.compile(
    r"^\s*#team(?:[ \t]+\{([^}\n]{1,80})\}|[ \t]+([^\n#{}]{1,80}?))?\s*$",
    re.IGNORECASE,
)
_STANDALONE_TEAM_OTHER_RE = re.compile(r"^\s*#(team-role|team-permissions)\s*$", re.IGNORECASE)


def clean_team_name(raw: str) -> str:
    return " ".join((raw or "").split()).strip(" «»\"'")[:BRACE_MAX].strip()


def team_tag_only(
    text: str, *, quote_spans: Sequence[tuple[int, int]] = (),
) -> bool:
    """True when the operator's message consists solely of a #team* command."""
    if not operator_wrote(text):
        return False
    said = command_text(text or "", quote_spans=quote_spans)
    return bool(said and (_STANDALONE_TEAM_OTHER_RE.match(said) or _STANDALONE_TEAM_ARG_RE.match(said)))


def parse_team_tag(
    text: str, *, quote_spans: Sequence[tuple[int, int]] = (),
) -> dict[str, str] | None:
    """Extract the effective #team* tag from operator text, or None."""
    if not operator_wrote(text):
        return None
    said = command_text(text or "", quote_spans=quote_spans)
    if not said:
        return None
    solo_other = _STANDALONE_TEAM_OTHER_RE.match(said)
    if solo_other:
        return {"cmd": solo_other.group(1).lower(), "team_name": ""}
    solo_team = _STANDALONE_TEAM_ARG_RE.match(said)
    if solo_team:
        arg = solo_team.group(1) or solo_team.group(2) or ""
        return {"cmd": "team", "team_name": clean_team_name(arg)}
    matches = list(_TEAM_TAG_RE.finditer(said))
    if not matches:
        return None
    hit = matches[-1]
    cmd = hit.group(1).lower()
    team_name = ""
    if cmd == "team":
        braces = task_braces(said[hit.end():])
        if braces:
            team_name = clean_team_name(braces[0])
    return {"cmd": cmd, "team_name": team_name}


def pick_task_hit(hits: list[Any], kind: str = "") -> Any:
    """Of a message's #task / #now matches, the one its card is for: the
    #now when there is one (the task this chat starts on; the hook names
    both, and the agent writes the #task one as well), else the last.
    ``kind`` "now" or "task": that tag's own match (its own braces), or None."""
    if not hits:
        return None
    nows = [h for h in hits if h.group(1).lower().split("-")[0] == "now"]
    if kind == "now":
        return nows[0] if nows else None
    if kind == "task":
        return next((h for h in reversed(hits) if h.group(1).lower() == "task"), None)
    return nows[0] if nows else hits[-1]


#: A lane's numbered or suffixed sibling: «phase-2» beside «phase-1»,
#: «sprint2» beside «sprint1», «bugs-ux» beside «bugs-ui».
_LANE_STEM_RE = re.compile(r"^(.+?)(?:[-_. ]?[0-9]+|[-_. ][^-_. ]{1,3})$")


def _lane_variant(a: str, b: str) -> bool:
    """Two lane names that differ only in a trailing number or a short
    suffix after a separator: a sibling lane, never a typo of the other."""
    ma, mb = _LANE_STEM_RE.match(a), _LANE_STEM_RE.match(b)
    return ma is not None and mb is not None and ma.group(1) == mb.group(1)


_EN_KEYS = "`qwertyuiop[]asdfghjkl;'zxcvbnm,./"
_RU_KEYS = "ёйцукенгшщзхъфывапролджэячсмитьбю."
_EN_TO_RU = str.maketrans(_EN_KEYS, _RU_KEYS)
_RU_TO_EN = str.maketrans(_RU_KEYS, _EN_KEYS)


def fold_lane(name: str) -> str:
    """Compare lane names with Unicode canonical normalization and full case folding."""
    from unicodedata import normalize

    return normalize("NFC", normalize("NFC", name).casefold())


def lane_matches(name: str, lanes: list[str]) -> list[str]:
    """Rank nearby lane names, including keyboard-layout errors."""
    from difflib import SequenceMatcher

    name = fold_lane(name)
    layouts = (name.translate(_RU_TO_EN), name.translate(_EN_TO_RU))
    matches: list[tuple[float, str]] = []
    for lane in lanes:
        key = fold_lane(lane)
        if key == name or _lane_variant(name, key):
            continue
        if key in layouts:
            matches.append((1.0, lane))
            continue
        shortest = min(len(name), len(key))
        if shortest >= 2 and abs(len(name) - len(key)) <= 2:
            distance = _lane_distance(name, key)
            if distance <= max(1, (max(len(name), len(key)) + 1) // 3):
                matches.append((1 - distance / max(len(name), len(key)), lane))
                continue
        ratio = SequenceMatcher(None, name, key, autojunk=False).ratio()
        if ratio >= NEAR_MISS:
            matches.append((ratio, lane))
    return [lane for _, lane in sorted(matches, key=lambda entry: (-entry[0], fold_lane(entry[1])))]


def parse_lane_choice(value: Any) -> dict[str, Any] | None:
    try:
        choice = json.loads(value)
    except (TypeError, ValueError):
        return None
    if not isinstance(choice, dict) or not isinstance(choice.get("name"), str):
        return None
    options = choice.get("options")
    if not isinstance(options, list) or not all(isinstance(item, str) for item in options):
        return None
    return choice


def lane_choice_notice(choice: dict[str, Any]) -> str:
    return (f"Card created, lane not chosen: use its lane chip to create new „{choice['name']}“ "
            f"or pick one of: {', '.join(choice['options'])}.")


def _lane_distance(a: str, b: str) -> int:
    """Edit distance with adjacent transpositions costing one edit."""
    previous = list(range(len(b) + 1))
    before_previous = previous
    for i, x in enumerate(a, 1):
        current = [i]
        for j, y in enumerate(b, 1):
            cost = min(previous[j] + 1, current[-1] + 1, previous[j - 1] + (x != y))
            if i > 1 and j > 1 and x == b[j - 2] and a[i - 2] == y:
                cost = min(cost, before_previous[j - 2] + 1)
            current.append(cost)
        before_previous, previous = previous, current
    return previous[-1]


BOARD_LANES_FILE = "board-lanes.json"


def saved_board_lanes(data_root: Path, project: str) -> list[str]:
    try:
        data = json.loads((data_root / BOARD_LANES_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    lanes = data.get(project) if isinstance(data, dict) else None
    return [lane for lane in lanes if isinstance(lane, str) and lane] if isinstance(lanes, list) else []


def task_lane_name(row: dict[str, Any]) -> str:
    lane = str(row.get("lane") or "").strip()
    assignee = str(row.get("assignee") or "").strip()
    # Older editors saved blank assignees with this literal in the lane cell.
    if lane == "unassigned" and not assignee and row.get("lane_kind") != "agent":
        return ""
    return lane or assignee


def board_lanes(rows: Iterable[dict[str, Any]], project: str, saved: Iterable[str] = ()) -> dict[str, str]:
    """Live board lanes and their kinds, using the same rows in hook and server."""
    operator_lanes = {fold_lane(name): (name, "board") for name in saved}
    seen = dict(operator_lanes)
    for row in rows:
        if row.get("project") != project or row.get("archived_at"):
            continue
        name = task_lane_name(row)
        if not name:
            continue
        kind = "agent" if row.get("lane_kind") == "agent" else "board"
        key = fold_lane(name)
        previous = seen.get(key)
        # Explicit board lanes win. For older lanes derived from cards, an
        # agent marker remains in force until promotion clears those markers.
        if key not in operator_lanes and (previous is None or previous[1] == "board" and kind == "agent"):
            seen[key] = (name, kind)
    return dict(sorted(seen.values(), key=lambda pair: fold_lane(pair[0])))


def brace_refusal_member(agent: str, code: str, members: list[str]) -> str:
    return (f"agent {agent} is not a member of {code}; its projects: {', '.join(members) or 'none'}. "
            "The operator adds it on the agent card")


def resolve_braces(groups: list[str], *, agent: str, home: str, members: list[str],
                   codes: list[str], aliases: dict[str, str],
                   lanes_of: Any) -> dict[str, Any]:
    """``{"project", "lane", "refusal", "ask", "reasons"}`` for the groups of
    one command.

    Each group, in order: ``{project:x}`` / ``{lane:x}``; an exact project
    code or alias (any case) — a member's, else refused; an exact live lane
    of the target project (``lanes_of(code)``, any case), so a real lane beats
    a near miss; a near miss of a code or alias (difflib ratio ≥ 0.8)
    refused with a hint, then a near miss of a live lane of the target the
    same way; anything else a new lane. Two projects or two lanes are
    refused. A lane the braces leave unclear — a near miss of a live lane, a
    name that is both a project and a live lane — is no refusal: that group
    is passed over (a both-name is no target either: the other groups read
    the home's board), the card is written at once from the message (in the
    default lane — a lane another group named is dropped too — and the home
    unless another group names a project), and ``ask`` holds what the
    agent asks the operator afterwards, the unclear groups joined
    (tk_970d6b2d: a refused #now card was lost). The target is the project
    named, else ``home``. ``project`` is "" when none is named; ``ask`` one
    line, or "". Every refusal is named at once (tk_90c1ba5f): ``reasons``
    holds each line and ``refusal`` joins them with "; " ("" when none). A
    project the agent is not a member of is said alone: no access ends the
    answer."""
    import difflib

    by_name: dict[str, str] = {c.lower(): c for c in codes}
    for alias, code in aliases.items():
        by_name.setdefault(alias.lower(), code)
    out: dict[str, Any] = {"project": "", "lane": "", "refusal": "", "ask": "", "reasons": []}
    asks: list[str] = []
    project_asks: list[str] = []
    refused: list[str] = []

    def refuse(lines: list[str]) -> dict[str, Any]:
        return {"project": "", "lane": "", "refusal": "; ".join(lines), "ask": "", "reasons": lines}

    def as_project(name: str) -> str:
        return by_name.get(name.lower(), "")

    # A bare name both a project and a lane — a lane of the home's board or
    # of that project's own — names no target: the other groups are read
    # against the board the card lands on without it.
    home_live = {fold_lane(str(x)): str(x) for x in (lanes_of(home) or [])}

    def both(g: str) -> str:
        """The lane's spelling when the bare group ``g`` is a project and a lane, else ""."""
        low = g.lower()
        if low.startswith((PROJECT_PREFIX, LANE_PREFIX)) or not as_project(g):
            return ""
        own = {fold_lane(str(x)): str(x) for x in (lanes_of(as_project(g)) or [])}
        lane_key = fold_lane(g)
        return home_live.get(lane_key) or own.get(lane_key, "")

    # The target first: a lane is looked up on the board of the project named.
    named = [g[len(PROJECT_PREFIX):].strip() for g in groups if g.lower().startswith(PROJECT_PREFIX)]
    named += [g for g in groups if not g.lower().startswith((PROJECT_PREFIX, LANE_PREFIX))
              and as_project(g) and not both(g)]
    target = as_project(named[0]) if named and as_project(named[0]) else home
    target_lanes = lanes_of(target) or {}
    live = {fold_lane(str(x)): str(x) for x in target_lanes}
    # Or a lane on the board it lands on.
    either = {**home_live, **live}
    projects: list[str] = []
    lanes: list[str] = []
    choices: dict[str, dict[str, Any]] = {}

    def as_lane(name: str) -> None:
        exact = live.get(fold_lane(name))
        if exact:
            lanes.append(exact)
            return
        matches = lane_matches(name, list(live.values()))
        if matches:
            choices.setdefault(fold_lane(name), {"name": name, "options": matches})
            asks.append(f"{{{name}}} is not a lane of {target}'s board — did you mean {', '.join(matches)}, "
                        f"or a new lane {name}? (choose on the card)")
            return
        lanes.append(name)

    for g in groups:
        low = g.lower()
        if low.startswith(PROJECT_PREFIX):
            name = g[len(PROJECT_PREFIX):].strip()
            code = as_project(name)
            if not code:
                refused.append(f"{{{g}}}: {name} is not a project of this agent")
                continue
            projects.append(code)
        elif low.startswith(LANE_PREFIX):
            name = g[len(LANE_PREFIX):].strip()
            if not name:
                refused.append(f"{{{g}}} names no lane")
                continue
            as_lane(name)
        elif as_project(g):
            spelt = both(g) or either.get(fold_lane(g), "")
            if spelt:
                project_asks.append(f"{{{g}}} is both a project and a lane — did you mean project {as_project(g)} "
                            f"or lane {spelt}? (to name one: {{project:{g}}} or {{lane:{g}}})")
                continue
            projects.append(as_project(g))
        elif (lane_key := fold_lane(g)) in live:
            lanes.append(live[lane_key])
        else:
            best = max(by_name, key=lambda n: difflib.SequenceMatcher(None, low, n).ratio(), default="")
            if best and difflib.SequenceMatcher(None, low, best).ratio() >= NEAR_MISS:
                hint = {**{c.lower(): c for c in codes}, **{a.lower(): a for a in aliases}}.get(best, best)
                refused.append(f"{{{g}}} is not a project of this agent — did you mean {hint}?")
                continue
            as_lane(g)
    if len(set(projects)) > 1:
        refused.append(f"two projects in braces ({', '.join(dict.fromkeys(projects))}): name one")
    elif projects and projects[0] not in members:
        # No access is said alone, whatever else the braces hold.
        return refuse([brace_refusal_member(agent, projects[0], members)])
    if len({fold_lane(x) for x in lanes}) > 1:
        refused.append(f"two lanes in braces ({', '.join(dict.fromkeys(lanes))}): name one")
    elif len(choices) > 1:
        names = ", ".join(choice["name"] for choice in choices.values())
        refused.append(f"two lanes in braces ({names}): name one")
    if refused:
        return refuse(refused)
    out["project"] = projects[0] if projects else ""
    # An ask sends the card to the default lane, as the ask says: a lane
    # another group named is not kept beside it (the operator answers).
    all_asks = [*project_asks, *asks]
    out["lane"] = lanes[0] if lanes and not all_asks else ""
    out["ask"] = " Also: ".join(all_asks)
    if project_asks:
        out["project_ask"] = " Also: ".join(project_asks)
    if out["lane"] or choices:
        out["lane_project"] = target
    if choices:
        out["lane_choice"] = next(iter(choices.values()))
    if out["lane"] and isinstance(target_lanes, dict) and target_lanes.get(out["lane"]) == "agent":
        out["promote_lane"] = out["lane"]
    return out


def plain_text(text: str) -> str:
    """The message for what a command keeps of it (a prompt's body, a
    vision's text): the ``###`` command written as an ordinary one, so it is
    taken out like one; every other tag stays as it was typed."""
    if not text or not _LOUD_RE.search(text):
        return text
    return _LOUD_RE.sub("#", text)


def is_human_prompt(rec: dict[str, Any]) -> bool:
    """A transcript ``user`` record that is the person typing — not a tool result."""
    if rec.get("type") != "user":
        return False
    content = (rec.get("message") or {}).get("content")
    if isinstance(content, str):
        return True
    if isinstance(content, list):
        return not any(isinstance(p, dict) and p.get("type") == "tool_result" for p in content)
    return False


# ---------------------------------------------------------------------------
# Skills in a transcript
# ---------------------------------------------------------------------------

#: Commands built into Claude Code, not skills: a typed /branch is not a skill use.
BUILTIN_COMMANDS = frozenset({
    "add-dir", "agents", "artifacts", "branch", "bug", "clear", "compact", "config",
    "context", "cost", "doctor", "exit", "export", "fast", "feedback", "help", "hooks",
    "ide", "init", "login", "logout", "mcp", "memory", "model", "output-style",
    "permissions", "plugin", "privacy-settings", "release-notes", "reload-plugins",
    "rename", "resume", "rewind", "status", "statusline", "tasks", "terminal-setup",
    "theme", "todos", "upgrade", "usage", "vim",
})

COMMAND_NAME_RE = re.compile(r"<command-name>/([A-Za-z0-9:_-]+)</command-name>")


def skill_uses(rec: dict[str, Any]) -> list[tuple[str, str]]:
    """(skill, auto | typed) in one Claude Code transcript record."""
    content = (rec.get("message") or {}).get("content")
    out: list[tuple[str, str]] = []
    if rec.get("type") == "assistant" and isinstance(content, list):
        for p in content:
            if isinstance(p, dict) and p.get("type") == "tool_use" and p.get("name") == "Skill":
                name = str((p.get("input") or {}).get("skill") or "").strip()
                if name:
                    out.append((name, "auto"))
    elif rec.get("type") == "user" and not rec.get("isCompactSummary"):
        text = content if isinstance(content, str) else " ".join(
            str(p.get("text") or "") for p in content or [] if isinstance(p, dict) and p.get("type") == "text")
        # A typed command is the whole prompt; the tag quoted inside a message is not one.
        m = COMMAND_NAME_RE.search(text or "")
        if m and (text or "").lstrip().startswith(("<command-message>", "<command-name>")):
            if m.group(1) not in BUILTIN_COMMANDS:
                out.append((m.group(1), "typed"))
    return out


# The tools that change a file, and the input field that names it.
TOUCHING_TOOLS = {"Edit": "file_path", "Write": "file_path", "MultiEdit": "file_path", "NotebookEdit": "notebook_path"}


def touched_files(rec: dict[str, Any]) -> list[str]:
    """The files one Claude Code transcript record's tool calls changed:
    Edit, Write, MultiEdit, NotebookEdit — by the path they name. What a
    turn did to the folder, with or without git."""
    content = (rec.get("message") or {}).get("content")
    out: list[str] = []
    if rec.get("type") == "assistant" and isinstance(content, list):
        for p in content:
            if isinstance(p, dict) and p.get("type") == "tool_use" and p.get("name") in TOUCHING_TOOLS:
                path = str((p.get("input") or {}).get(TOUCHING_TOOLS[str(p.get("name"))]) or "").strip()
                if path:
                    out.append(path)
    return out


# A shell command that makes a commit: ``git commit``, ``git -C x commit``.
_GIT_COMMIT_RE = re.compile(r"\bgit\b[^;&|\n]*?\scommit\b")


def ran_commit(rec: dict[str, Any]) -> bool:
    """Whether one Claude Code transcript record's tool calls ran a git
    commit through the shell: the turn's own commits are then this chat's,
    and the hook checks that they say which task they are for."""
    content = (rec.get("message") or {}).get("content")
    if rec.get("type") != "assistant" or not isinstance(content, list):
        return False
    for p in content:
        if isinstance(p, dict) and p.get("type") == "tool_use" and p.get("name") == "Bash":
            if _GIT_COMMIT_RE.search(str((p.get("input") or {}).get("command") or "")):
                return True
    return False


# A shell command that may make a commit: commit, merge, cherry-pick, revert,
# rebase, am, pull (a merge). The time of such a call tells which chat made a
# commit that several chats saw appear (gitwork.owns_commit).
_GIT_MAKES_RE = re.compile(r"\bgit\b[^;&|\n]*?\s(?:commit|merge|cherry-pick|revert|rebase|am|pull)\b")


def makes_commit(command: Any) -> bool:
    """Whether a shell command's text may create a commit."""
    return bool(_GIT_MAKES_RE.search(str(command or "")))


class CommitCalls:
    """The shell calls of a turn that may make a commit, as [start, end] in
    local time: fed tool calls and their results in order, by call id. A call
    with no result yet (the turn ended first) keeps its start as its end."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self._open: dict[str, int] = {}

    def started(self, call_id: str, command: Any, at: str) -> None:
        if at and makes_commit(command):
            self._open[str(call_id)] = len(self.calls)
            self.calls.append([at, at])

    def ended(self, call_id: str, at: str) -> None:
        i = self._open.pop(str(call_id), None)
        if i is not None and at:
            self.calls[i][1] = at

    def finish(self, at: str) -> list[list[str]]:
        """The calls, with the ones still open (no result came: the turn
        ended, or the shell went on in the background) closed at ``at``."""
        if at:
            for i in self._open.values():
                self.calls[i][1] = max(self.calls[i][1], at)
        self._open.clear()
        return self.calls

    def take(self, rec: dict[str, Any]) -> None:
        """One transcript record of Claude Code (a Bash call or its result)
        or of Codex (a shell or exec tool call, or its output, by call id)."""
        at = local_iso(rec.get("timestamp") or "")
        pl = rec.get("payload")
        if rec.get("type") == "response_item" and isinstance(pl, dict):
            kind = str(pl.get("type") or "")
            call_id = str(pl.get("call_id") or "")
            if kind in ("function_call", "custom_tool_call", "local_shell_call"):
                self.started(call_id, " ".join(str(pl.get(k) or "") for k in ("arguments", "input", "action")), at)
            elif kind.endswith("_output"):
                self.ended(call_id, at)
            return
        content = (rec.get("message") or {}).get("content")
        if not isinstance(content, list):
            return
        for p in content:
            if not isinstance(p, dict):
                continue
            if p.get("type") == "tool_use" and p.get("name") == "Bash":
                self.started(str(p.get("id") or ""), (p.get("input") or {}).get("command"), at)
            elif p.get("type") == "tool_result":
                self.ended(str(p.get("tool_use_id") or ""), at)


def codex_rollout(thread_id: str, home: str | None = None) -> Path | None:
    """The Codex session file of ``thread_id`` (rollout-…-<id>.jsonl under
    $CODEX_HOME/sessions, ~/.codex by default), the newest if several."""
    if not re.fullmatch(r"[0-9A-Za-z-]{8,80}", thread_id or ""):
        return None
    base = Path(home or os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"
    try:
        hits = list(base.glob(f"*/*/*/rollout-*{thread_id}.jsonl"))
    except OSError:
        return None
    return max(hits, key=lambda p: p.stat().st_mtime) if hits else None


def codex_last_turn(rollout: Path, turn_id: str = "") -> tuple[str, list[list[str]]]:
    """(when a turn began, its commit calls) from a Codex session file: the
    turn ``turn_id`` names, else the last one — from its ``task_started`` to
    the next. A call with no output is closed at the turn's last record.
    ("", []) when the file cannot be read or the turn is not in it."""
    turns: list[dict[str, Any]] = []      # each: id, started, calls, last
    try:
        with open(rollout, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                pl = rec.get("payload")
                at = local_iso(rec.get("timestamp") or "")
                if rec.get("type") == "event_msg" and isinstance(pl, dict) and pl.get("type") == "task_started":
                    turns.append({"id": str(pl.get("turn_id") or ""), "started": at, "calls": CommitCalls(), "last": at})
                    continue
                if turns:
                    turns[-1]["calls"].take(rec)
                    if at:
                        turns[-1]["last"] = at
    except OSError:
        return "", []
    pick = next((t for t in reversed(turns) if t["id"] == turn_id), None) if turn_id else (turns[-1] if turns else None)
    if pick is None:
        return "", []
    return pick["started"], pick["calls"].finish(pick["last"])


# ---------------------------------------------------------------------------
# Dates
# ---------------------------------------------------------------------------


def yymm_dd(d: datetime) -> str:
    """Slightly Parallel's date: 2610-04."""
    return f"{d.year % 100:02d}{d.month:02d}-{d.day:02d}"


def parse_iso_z(text: str) -> datetime:
    """An ISO time that may end in ``Z``, which Python 3.9 of the hooks does not
    read by itself. ValueError when it is none; naive when it names no zone.
    3.9 reads a fraction of a second of three or six digits only: Claude Code,
    Codex and Antigravity write three (69 000 times of theirs, 26 December)."""
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def local_iso(ts: Any) -> str:
    """A transcript's timestamp as local, naive ``YYYY-MM-DDTHH:MM:SS`` ("" if it is none)."""
    try:
        d = parse_iso_z(str(ts))
    except ValueError:
        return ""
    if d.tzinfo is not None:
        d = d.astimezone().replace(tzinfo=None)
    return d.strftime("%Y-%m-%dT%H:%M:%S")


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------


def replace_file(src: Any, dst: Any, *, before_replace: Callable[[], None] | None = None) -> None:
    """``os.replace``, patient on Windows: there a file another process has
    open (a reader, an antivirus scan) refuses to be replaced for a moment,
    where POSIX would just swap it."""
    attempts = WINDOWS_REPLACE_MAX_ATTEMPTS if os.name == "nt" else 1
    for attempt in range(attempts):
        if before_replace is not None:
            before_replace()
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(WINDOWS_REPLACE_RETRY_DELAY_S)


_ARCHIVE_TAIL_RE = re.compile(r"-(\d{8}T\d{6}\.\d{6}Z)-(\d+)-(\d+)$")


def server_log_patterns(log_file: Any) -> tuple[re.Pattern[str], re.Pattern[str]]:
    """(an archive of the server's log ``log_file``, plain or compressed;
    a compression left unfinished). An archive is the live file renamed:
    ``sp-<UTC moment>-<pid>-<n>.log``, then ``….log.gz``."""
    path = Path(log_file)
    stem, suffix = re.escape(path.stem), re.escape(path.suffix)
    name = rf"{stem}-(\d{{8}}T\d{{6}}\.\d{{6}}Z)-\d+-\d+{suffix}"
    return re.compile(rf"^{name}(\.gz)?$"), re.compile(rf"^{name}\.gz\.tmp$")


def server_log_archive_key(
    log_file: Any,
    name: str,
    *,
    pattern: re.Pattern[str] | None = None,
) -> tuple[str, int, int] | None:
    """Chronological sort key ``(utc_stamp, pid, seq)`` for one archive name
    of ``log_file`` (plain or ``.gz``), or ``None`` if ``name`` is not one.

    ``pid`` and ``seq`` are parsed as integers so archives cut within the same
    clock tick keep their true cut order across digit boundaries (``-9`` before
    ``-10``, ``-99`` before ``-100``). Every reader (``server_log_files``) and
    maintenance/pruning pass (``logbook``) shares this one key."""
    live = Path(log_file)
    archive = pattern if pattern is not None else server_log_patterns(live)[0]
    found = archive.match(name)
    if not found:
        return None
    gz = found.group(2) or ""
    plain = name[:-len(gz)] if gz else name
    suffix = live.suffix
    body = plain[:-len(suffix)] if suffix else plain
    tail = _ARCHIVE_TAIL_RE.search(body)
    if tail is None:
        return None
    return (tail.group(1), int(tail.group(2)), int(tail.group(3)))


def server_log_files(log_file: Any) -> list[Path]:
    """Every file of the server's log, oldest first, for every reader (the
    health report, the error report, the Monitor page, scripts/perf): the
    files of the old rotation (``sp.log.3`` … ``sp.log.1``), the archives —
    the plain one where both it and the compressed one are there: the
    plain file goes only after the compressed one was checked against it,
    so it is the whole one — and the live file. Here, and not in logbook,
    so that the report run by path, without the package, reads the same
    list."""
    live = Path(log_file)
    if not live.parent.is_dir():
        return []
    archive, _ = server_log_patterns(live)
    legacy = re.compile(rf"^{re.escape(live.name)}\.(\d+)$")
    old: list[tuple[int, Path]] = []
    cut: dict[str, tuple[tuple[str, int, int], Path]] = {}
    for entry in live.parent.iterdir():
        number, found = legacy.match(entry.name), archive.match(entry.name)
        if number:
            old.append((int(number.group(1)), entry))
        elif found:
            gz = found.group(2) or ""
            plain = entry.name[:-len(gz)] if gz else entry.name
            if not gz or plain not in cut:
                order = server_log_archive_key(live, plain, pattern=archive)
                if order is not None:
                    cut[plain] = (order, entry)
    files = [path for _, path in sorted(old, key=lambda item: -item[0])]
    files += [path for _, (_, path) in sorted(cut.items(), key=lambda item: (item[1][0], item[0]))]
    return files + ([live] if live.is_file() else [])


def server_log_lines(path: Any) -> Iterator[str]:
    """The lines of one file of the server's log, compressed or not. A file
    cut off in the middle gives what it has."""
    import gzip
    import zlib
    target = Path(path)
    try:
        with (gzip.open(target, "rb") if target.suffix == ".gz" else open(target, "rb")) as stream:
            for raw in stream:
                yield raw.decode("utf-8", "replace").rstrip("\r\n")
    except (OSError, EOFError, zlib.error):
        return


def try_lock(fh: Any) -> bool:
    """One non-blocking try at an exclusive lock on an open file; True when
    held. ``flock`` on Linux and macOS, the first byte on Windows (a lock may
    lie past the end of an empty file)."""
    if fcntl is not None:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False
        except OSError as exc:
            if exc.errno == errno.EWOULDBLOCK:
                return False
            raise
    if msvcrt is None:  # pragma: no cover
        return False
    fh.seek(0)  # pragma: no cover
    try:  # pragma: no cover
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)  # pyright: ignore[reportAttributeAccessIssue] — Windows only
        return True
    except OSError as exc:  # pragma: no cover — Windows locking
        # The CRT maps a conflicting byte-range lock to EACCES. An
        # invalid argument, bad handle or I/O error is not contention.
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK) or getattr(exc, "winerror", None) == 33:
            return False
        raise


def try_lock_shared(fh: Any) -> bool:
    """One non-blocking try at a shared lock (``LOCK_SH`` on POSIX, exclusive fallback on Windows)."""
    if fcntl is not None:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False
        except OSError as exc:
            if exc.errno == errno.EWOULDBLOCK:
                return False
            raise
    return try_lock(fh)


def unlock(fh: Any) -> None:
    try:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        elif msvcrt is not None:  # pragma: no cover
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)  # pyright: ignore[reportAttributeAccessIssue] — Windows only
    except OSError:
        pass


def lock_path(path: Any) -> Path:
    """The sidecar keeps the original extension before ``.lock``."""
    p = Path(path)
    return p.with_name(p.name + ".lock")


GIT_BACKUP_FOLDER = "git-backup"      # the copies of the projects' git repositories (gitmirror.py), at the top of the data folder
DATA_BACKUP_FOLDER = "backups"        # the rotating data archives (backup.py), at the top of the data folder for new installs
SETTINGS_FILENAME = "settings.json"
LEGACY_GIT_BACKUP_FILE = "git_backup.json"
STRICT_READ_RETRY_DELAY_S = 0.01
DARWIN_ROOT_SYMLINKS = frozenset({"/tmp", "/var", "/etc"})


def _has_reparse_point(path: Any) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return bool(getattr(st, "st_reparse_tag", 0))


def is_link(path: Any) -> bool:
    """A symbolic link or a Windows junction/reparse point: a name that is another place."""
    return (
        os.path.islink(path)
        or bool(getattr(os.path, "isjunction", lambda _p: False)(path))
        or _has_reparse_point(path)
    )


def path_has_user_symlink(path: Any) -> bool:
    """True when ``path`` or any ancestor directory is a symlink/junction (excluding macOS /tmp, /var, /etc)."""
    cur = os.path.abspath(os.fspath(path))
    while True:
        is_darwin_root = sys.platform == "darwin" and cur in DARWIN_ROOT_SYMLINKS
        if not is_darwin_root and is_link(cur):
            return True
        parent = os.path.dirname(cur)
        if parent == cur:
            return False
        cur = parent


class StrictSettingsResult(NamedTuple):
    known: bool
    present: bool
    sections: dict[str, dict[str, Any]]
    reason: str


def settings_entry_present(data_root: Any, lock_name: str, *, filename: str = SETTINGS_FILENAME) -> tuple[bool | None, bool, str]:
    """Check whether ``filename`` appears in ``data_root`` via ``os.scandir`` (never following symlinks)."""
    fold = sys.platform in ("win32", "darwin")
    wanted = filename.casefold() if fold else filename
    wanted_lock = lock_name.casefold() if fold else lock_name
    present, lock_present = False, False
    try:
        with os.scandir(data_root) as entries:
            for entry in entries:
                name = entry.name.casefold() if fold else entry.name
                if name == wanted:
                    present = True
                elif name == wanted_lock:
                    lock_present = True
        return present, lock_present, ""
    except FileNotFoundError:
        return None, False, "data folder does not exist"
    except NotADirectoryError:
        return None, False, "data folder path is not a directory"
    except PermissionError:
        return None, False, "data folder cannot be listed (permission denied)"
    except OSError:
        return None, False, "data folder cannot be listed"


def settings_lock_busy(data_root: Any, lock_name: str) -> bool:
    """True when another writer currently holds ``<filename>.lock``; never creates files."""
    if fcntl is None:
        return False
    try:
        fd = os.open(Path(data_root) / lock_name, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError:
            return True
        return False
    finally:
        os.close(fd)


def _stdlib_read_json(path: Path) -> Any:
    """Stdlib JSON reader with 1 retry on transient rename/truncation and Windows sharing retries."""
    attempts = 20 if os.name == "nt" else 2
    for attempt in range(attempts):
        try:
            with open(path, "rb") as fh:
                data = fh.read()
            if not data:
                raise json.JSONDecodeError("empty file", "", 0)
            return json.loads(data.decode("utf-8-sig"))
        except PermissionError:
            if os.name == "nt" and attempt < attempts - 1:
                time.sleep(STRICT_READ_RETRY_DELAY_S)
                continue
            raise
        except (FileNotFoundError, json.JSONDecodeError):
            if attempt == 0:
                time.sleep(STRICT_READ_RETRY_DELAY_S)
                continue
            raise
    raise FileNotFoundError(str(path))  # pragma: no cover


def _is_dir_safe(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def _strict_read_settings_doc(
    data_root: Any,
    sections: Iterable[str],
    *,
    filename: str = SETTINGS_FILENAME,
    retry_absent: bool = False,
    lock_held: bool = True,
    forbid_symlink: bool = True,
    forbid_parent_symlinks: bool = False,
    read_json: Callable[[Path], Any] | None = None,
    on_absent_retry: Callable[[], None] | None = None,
) -> tuple[StrictSettingsResult, dict[str, Any] | None]:
    root = Path(data_root)
    path = root / filename
    wanted_sections = tuple(sections)
    lock_name = lock_path(path).name

    if forbid_parent_symlinks and path_has_user_symlink(root):
        return StrictSettingsResult(False, False, {}, f"{filename} path contains a symbolic link"), None

    for last in ((True,) if not retry_absent else (False, True)):
        found, lock_present, scan_reason = settings_entry_present(root, lock_name, filename=filename)
        if found is None:
            return StrictSettingsResult(False, False, {}, scan_reason), None
        if not lock_held and lock_present and settings_lock_busy(root, lock_name):
            return StrictSettingsResult(False, bool(found), {}, "settings file is being saved"), None
        if found:
            break
        if last:
            if forbid_symlink and is_link(path):
                return StrictSettingsResult(False, True, {}, f"{filename} is a symbolic link"), None
            return StrictSettingsResult(True, False, {sec: {} for sec in wanted_sections}, ""), None
        if on_absent_retry is not None:
            on_absent_retry()
        time.sleep(STRICT_READ_RETRY_DELAY_S)

    if forbid_symlink and is_link(path):
        return StrictSettingsResult(False, True, {}, f"{filename} is a symbolic link"), None
    if forbid_parent_symlinks and path_has_user_symlink(path):
        return StrictSettingsResult(False, True, {}, f"{filename} is a symbolic link"), None

    reader = _stdlib_read_json if read_json is None else read_json
    try:
        stored = reader(path)
    except IsADirectoryError:
        return StrictSettingsResult(False, True, {}, "settings path is a directory"), None
    except PermissionError:
        return (
            StrictSettingsResult(
                False,
                True,
                {},
                "settings path is a directory" if _is_dir_safe(path) else "settings file cannot be read (permission denied)",
            ),
            None,
        )
    except FileNotFoundError:
        return (
            StrictSettingsResult(
                False,
                True,
                {},
                "settings path is a broken link" if is_link(path) else "settings file vanished while reading",
            ),
            None,
        )
    except OSError:
        return StrictSettingsResult(False, True, {}, "settings file cannot be read"), None
    except (ValueError, RecursionError, RuntimeError):
        return StrictSettingsResult(False, True, {}, "settings file is not valid JSON"), None

    if not isinstance(stored, dict):
        return StrictSettingsResult(False, True, {}, "settings file is not a JSON object"), None

    extracted: dict[str, dict[str, Any]] = {}
    for sec in wanted_sections:
        if sec not in stored:
            extracted[sec] = {}
            continue
        raw_sec = stored[sec]
        if not isinstance(raw_sec, dict):
            return StrictSettingsResult(False, True, {}, f"{sec} section is not a JSON object"), None
        extracted[sec] = raw_sec
    return StrictSettingsResult(True, True, extracted, ""), stored


def strict_settings_sections(
    data_root: Any,
    sections: Iterable[str],
    *,
    filename: str = SETTINGS_FILENAME,
    retry_absent: bool = False,
    lock_held: bool = True,
    forbid_symlink: bool = True,
    forbid_parent_symlinks: bool = False,
    read_json: Callable[[Path], Any] | None = None,
    on_absent_retry: Callable[[], None] | None = None,
) -> StrictSettingsResult:
    """Single strict section reader for ``settings.json`` (and legacy ``git_backup.json``).

    Never falls back to defaults on broken JSON, explicit JSON ``null``, non-object sections,
    permission errors, or disallowed symlinks/junctions:
    - ``known=True, present=False, sections={name: {}}`` when ``os.scandir`` positively proves the file is absent;
    - ``known=True, present=True, sections={name: dict}`` when the file is a valid JSON object and every requested section is either absent (``{}``) or a JSON object;
    - ``known=False, present=..., sections={}, reason=...`` on any read, symlink, lock, parse, or section-type failure.
    """
    res, _stored = _strict_read_settings_doc(
        data_root,
        sections,
        filename=filename,
        retry_absent=retry_absent,
        lock_held=lock_held,
        forbid_symlink=forbid_symlink,
        forbid_parent_symlinks=forbid_parent_symlinks,
        read_json=read_json,
        on_absent_retry=on_absent_retry,
    )
    return res


MEMORY_TAG_RE = re.compile(r"(?<![\w#])#memory(?![\w-])", re.IGNORECASE)
MEMORY_OFF_TAG_RE = re.compile(r"(?<![\w#])#memory-off(?![\w-])", re.IGNORECASE)


def memory_tag_command(text: str, *, quote_spans: Sequence[tuple[int, int]] = ()) -> bool | None:
    """Return ``True`` for ``#memory``, ``False`` for ``#memory-off``, or ``None`` when neither appears.

    Reads only operator messages after ``command_text`` (so ``quote_spans``, ``#mute`` and ``###``
    suppression apply); when both tags appear in one message, the last one wins.
    """
    if not operator_wrote(text):
        return None
    cmd = command_text(text, quote_spans=quote_spans)
    if not cmd:
        return None
    last_pos = -1
    choice: bool | None = None
    for m in MEMORY_TAG_RE.finditer(cmd):
        if m.start() >= last_pos:
            last_pos = m.start()
            choice = True
    for m in MEMORY_OFF_TAG_RE.finditer(cmd):
        if m.start() >= last_pos:
            last_pos = m.start()
            choice = False
    return choice


def _atomic_write_settings_doc(path: Path, doc: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(doc, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
            fh.flush()
            if os.environ.get("SP_FSYNC", "1") != "0":
                os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o644)
        replace_file(tmp_path, str(path))
        sync_directory(path.parent)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


SETTINGS_LOCK_TIMEOUT_S = 5.0
PROJECT_BOOL_KEYS = ("memory", "git_backup")
CHAT_BOOL_KEYS = ("memory",)


def validate_project_settings_entry(
    code: Any,
    cfg: Any,
    *,
    source: str = SETTINGS_FILENAME,
    bool_keys: tuple[str, ...] = PROJECT_BOOL_KEYS,
) -> dict[str, Any]:
    """Validate one ``projects.<code>`` mapping entry; raises ``ValueError`` on bad shape or non-boolean flags."""
    if not isinstance(code, str) or not isinstance(cfg, dict):
        raise ValueError(f"{source} projects.{code} entry is not a JSON object")
    for bkey in bool_keys:
        if bkey in cfg and not isinstance(cfg[bkey], bool):
            raise ValueError(f"{source} projects.{code}.{bkey} must be boolean")
    return dict(cfg)


def validate_chat_settings_entry(
    agent_id: Any,
    cfg: Any,
    *,
    source: str = SETTINGS_FILENAME,
    bool_keys: tuple[str, ...] = CHAT_BOOL_KEYS,
) -> dict[str, Any]:
    """Validate one ``chats.<agent_id>`` mapping entry; raises ``ValueError`` on bad shape or non-boolean flags."""
    if not isinstance(agent_id, str) or not isinstance(cfg, dict):
        raise ValueError(f"{source} chats.{agent_id} entry is not a JSON object")
    for bkey in bool_keys:
        if bkey in cfg and not isinstance(cfg[bkey], bool):
            raise ValueError(f"{source} chats.{agent_id}.{bkey} must be boolean")
    return dict(cfg)


def validate_settings_slice(
    raw_projects: Any,
    raw_chats: Any,
    *,
    source: str = SETTINGS_FILENAME,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Validate both ``projects`` and ``chats`` slice maps using the single strict entry rules."""
    if not isinstance(raw_projects, dict) or not isinstance(raw_chats, dict):
        raise ValueError(f"{source} sections must be JSON objects")
    out_projects: dict[str, dict[str, Any]] = {}
    for pcode, pcfg in raw_projects.items():
        validated = validate_project_settings_entry(pcode, pcfg, source=source)
        if validated:
            out_projects[pcode] = validated
    out_chats: dict[str, dict[str, Any]] = {}
    for aid, ccfg in raw_chats.items():
        validated = validate_chat_settings_entry(aid, ccfg, source=source)
        if validated:
            out_chats[aid] = validated
    return out_projects, out_chats


def _raise_strict_settings_error(reason: str) -> None:
    if any(tok in reason for tok in ("JSON", "section is not")):
        raise ValueError(reason)
    if "permission denied" in reason:
        raise PermissionError(reason)
    raise OSError(reason)


def edit_settings_doc(
    data_root: Any,
    change: Callable[[dict[str, Any]], dict[str, Any] | None],
    *,
    timeout_s: float | None = SETTINGS_LOCK_TIMEOUT_S,
    required_sections: Iterable[str] = (),
) -> dict[str, Any]:
    """Strict partial read-modify-write of ``<data_root>/settings.json`` under ``settings.json.lock``.

    Refuses without modifying or renaming ``settings.json`` whenever an existing file cannot be
    read, is a symlink, contains invalid JSON, or has a non-object top level / target section,
    so partial updates never replace an unreadable or damaged file with empty defaults.
    """
    root = Path(data_root)
    path = root / SETTINGS_FILENAME
    root.mkdir(parents=True, exist_ok=True)
    with locked(path, timeout_s=timeout_s) as held:
        if not held:
            raise TimeoutError(f"could not lock {SETTINGS_FILENAME}")
        res, stored = _strict_read_settings_doc(
            root,
            required_sections,
            lock_held=True,
            forbid_symlink=True,
        )
        if not res.known:
            _raise_strict_settings_error(res.reason)
        before = json.dumps(stored, ensure_ascii=False) if (res.present and stored is not None) else None
        working: dict[str, Any] = json.loads(before) if before is not None else {}
        out = change(working)
        final = working if out is None else out
        if before is None:
            if final:
                _atomic_write_settings_doc(path, final)
        elif json.dumps(final, ensure_ascii=False) != before:
            _atomic_write_settings_doc(path, final)
        return final


def _read_strict_legacy_git_backup(data_root: Path, *, lock_held: bool) -> tuple[bool, dict[str, bool]]:
    """Strictly read legacy ``git_backup.json``: ``(present, choices)``, raising ``OSError``/``ValueError`` on any read or shape error."""
    res, stored = _strict_read_settings_doc(
        data_root,
        ("projects",),
        filename=LEGACY_GIT_BACKUP_FILE,
        lock_held=lock_held,
        forbid_symlink=True,
    )
    if not res.known:
        _raise_strict_settings_error(res.reason)
    if not res.present or stored is None:
        return False, {}
    extra_top = set(stored) - {"projects"}
    if extra_top:
        raise ValueError(f"{LEGACY_GIT_BACKUP_FILE} contains unexpected top-level keys")
    raw_projects = res.sections.get("projects", {})
    choices: dict[str, bool] = {}
    for key, val in raw_projects.items():
        if not isinstance(key, str) or not isinstance(val, bool):
            raise ValueError(f"{LEGACY_GIT_BACKUP_FILE} project entries must be boolean")
        choices[key] = val
    return True, choices


def _legacy_git_backup_choices_pure(data_root: Path) -> dict[str, bool]:
    legacy_path = data_root / LEGACY_GIT_BACKUP_FILE
    if is_link(legacy_path):
        return {}
    try:
        got = _stdlib_read_json(legacy_path)
    except (OSError, ValueError):
        return {}
    projects = got.get("projects") if isinstance(got, dict) else None
    if not isinstance(projects, dict):
        return {}
    return {str(k): v for k, v in projects.items() if isinstance(k, str) and isinstance(v, bool)}


def project_feature_choices(data_root: Any, feature: str) -> dict[str, bool]:
    """Read per-project boolean overrides ``settings.json["projects"][code][feature]`` (P10-pure).

    For ``feature == "git_backup"``, transparently merges unmigrated entries from legacy
    ``git_backup.json`` (with ``settings.json`` taking precedence) without touching disk.
    """
    root = Path(data_root)
    out: dict[str, bool] = {}
    if feature == "git_backup":
        out.update(_legacy_git_backup_choices_pure(root))
    path = root / SETTINGS_FILENAME
    if not is_link(path):
        try:
            doc = _stdlib_read_json(path)
        except (OSError, ValueError):
            doc = None
        if isinstance(doc, dict):
            projects = doc.get("projects")
            if isinstance(projects, dict):
                for code, cfg in projects.items():
                    if isinstance(code, str) and isinstance(cfg, dict):
                        val = cfg.get(feature)
                        if isinstance(val, bool):
                            out[code] = val
    return out


def set_project_feature_choice(data_root: Any, project: str, feature: str, enabled: bool | None) -> dict[str, bool]:
    """Persist ``settings.json["projects"][project][feature]`` (``None`` removes the override and cleans empty dicts).

    For ``git_backup``, serializes ``settings.json.lock`` -> ``git_backup.json.lock``, strictly validates
    both files before writing anything, preserves ``git_backup.json`` on any read/type error, and never
    unlinks lock files.
    """
    root = Path(data_root)
    if feature != "git_backup":
        def change_simple(doc: dict[str, Any]) -> dict[str, Any]:
            raw_projects = doc.get("projects")
            projects: dict[str, Any] = dict(raw_projects) if isinstance(raw_projects, dict) else {}
            for p_code, p_cfg in projects.items():
                validate_project_settings_entry(p_code, p_cfg, bool_keys=())
            cur = projects.get(project)
            entry = dict(cur) if isinstance(cur, dict) else {}
            if enabled is None:
                entry.pop(feature, None)
            else:
                entry[feature] = bool(enabled)
            if entry:
                projects[project] = entry
            else:
                projects.pop(project, None)
            if projects:
                doc["projects"] = projects
            else:
                doc.pop("projects", None)
            return doc

        edit_settings_doc(root, change_simple, required_sections=("projects",))
        return project_feature_choices(root, feature)

    root.mkdir(parents=True, exist_ok=True)
    settings_path = root / SETTINGS_FILENAME
    legacy_path = root / LEGACY_GIT_BACKUP_FILE
    with locked(settings_path, timeout_s=SETTINGS_LOCK_TIMEOUT_S) as held_s:
        if not held_s:
            raise TimeoutError(f"could not lock {SETTINGS_FILENAME}")
        with locked(legacy_path, timeout_s=SETTINGS_LOCK_TIMEOUT_S) as held_l:
            if not held_l:
                raise TimeoutError(f"could not lock {LEGACY_GIT_BACKUP_FILE}")
            s_res, stored = _strict_read_settings_doc(
                root,
                ("projects",),
                lock_held=True,
                forbid_symlink=True,
            )
            if not s_res.known:
                _raise_strict_settings_error(s_res.reason)
            legacy_present, legacy_choices = _read_strict_legacy_git_backup(root, lock_held=True)

            before = json.dumps(stored, ensure_ascii=False) if (s_res.present and stored is not None) else None
            doc: dict[str, Any] = json.loads(before) if before is not None else {}
            raw_projects = doc.get("projects")
            projects: dict[str, Any] = dict(raw_projects) if isinstance(raw_projects, dict) else {}
            check_keys = ("git_backup",) if legacy_present else ()
            for p_code, p_cfg in projects.items():
                validate_project_settings_entry(p_code, p_cfg, bool_keys=check_keys)
            for leg_code, leg_val in legacy_choices.items():
                cur_entry = projects.get(leg_code)
                entry_dict = dict(cur_entry) if isinstance(cur_entry, dict) else {}
                if "git_backup" not in entry_dict:
                    entry_dict["git_backup"] = bool(leg_val)
                if entry_dict:
                    projects[leg_code] = entry_dict
            cur = projects.get(project)
            if cur is not None and not isinstance(cur, dict):
                raise ValueError(f"projects.{project} entry is not a JSON object")
            entry = dict(cur) if isinstance(cur, dict) else {}
            if enabled is None:
                entry.pop("git_backup", None)
            else:
                entry["git_backup"] = bool(enabled)
            if entry:
                projects[project] = entry
            else:
                projects.pop(project, None)
            if projects:
                doc["projects"] = projects
            else:
                doc.pop("projects", None)

            if before is None:
                if doc:
                    _atomic_write_settings_doc(settings_path, doc)
            elif json.dumps(doc, ensure_ascii=False) != before:
                _atomic_write_settings_doc(settings_path, doc)
            if legacy_present:
                legacy_path.unlink()
    return project_feature_choices(root, feature)


def migrate_legacy_git_backup_settings(data_root: Any) -> bool:
    """One-time startup migration of legacy ``git_backup.json`` into ``settings.json["projects"][code]["git_backup"]``.

    Strictly refuses without touching either file when ``settings.json`` or ``git_backup.json``
    is unreadable, a symlink, corrupt JSON, or malformed; never deletes ``.lock`` files.
    """
    root = Path(data_root)
    legacy_path = root / LEGACY_GIT_BACKUP_FILE
    found, _lock_present, _reason = settings_entry_present(root, lock_path(legacy_path).name, filename=LEGACY_GIT_BACKUP_FILE)
    if not found or is_link(legacy_path):
        return False

    settings_path = root / SETTINGS_FILENAME
    try:
        with locked(settings_path, timeout_s=SETTINGS_LOCK_TIMEOUT_S) as held_s:
            if not held_s:
                return False
            with locked(legacy_path, timeout_s=SETTINGS_LOCK_TIMEOUT_S) as held_l:
                if not held_l:
                    return False
                legacy_present, valid_choices = _read_strict_legacy_git_backup(root, lock_held=True)
                if not legacy_present:
                    return False
                s_res, stored = _strict_read_settings_doc(
                    root,
                    ("projects",),
                    lock_held=True,
                    forbid_symlink=True,
                )
                if not s_res.known:
                    return False
                before = json.dumps(stored, ensure_ascii=False) if (s_res.present and stored is not None) else None
                doc: dict[str, Any] = json.loads(before) if before is not None else {}
                cur_projects = doc.get("projects")
                projects: dict[str, Any] = dict(cur_projects) if isinstance(cur_projects, dict) else {}
                for p_code, p_cfg in projects.items():
                    if not isinstance(p_code, str) or not isinstance(p_cfg, dict):
                        return False
                    if "git_backup" in p_cfg and not isinstance(p_cfg["git_backup"], bool):
                        return False
                for code, val in valid_choices.items():
                    cur_entry = projects.get(code)
                    entry = dict(cur_entry) if isinstance(cur_entry, dict) else {}
                    if "git_backup" not in entry:
                        entry["git_backup"] = bool(val)
                    if entry:
                        projects[code] = entry
                if projects:
                    doc["projects"] = projects
                if before is None:
                    if doc:
                        _atomic_write_settings_doc(settings_path, doc)
                elif json.dumps(doc, ensure_ascii=False) != before:
                    _atomic_write_settings_doc(settings_path, doc)
                legacy_path.unlink()
                return True
    except (OSError, ValueError, TimeoutError):
        return False


def chat_feature_choice(data_root: Any, agent_id: str, feature: str) -> bool | None:
    """Read per-chat boolean override ``settings.json["chats"][agent_id][feature]`` (P10-pure)."""
    path = Path(data_root) / SETTINGS_FILENAME
    if is_link(path):
        return None
    try:
        doc = _stdlib_read_json(path)
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict):
        return None
    chats = doc.get("chats")
    if not isinstance(chats, dict):
        return None
    entry = chats.get(agent_id)
    if not isinstance(entry, dict):
        return None
    val = entry.get(feature)
    return val if isinstance(val, bool) else None


def set_chat_feature_choice(data_root: Any, agent_id: str, feature: str, enabled: bool | None) -> bool | None:
    """Persist ``settings.json["chats"][agent_id][feature]`` (``None`` removes the override and cleans empty dicts)."""
    root = Path(data_root)

    def change(doc: dict[str, Any]) -> dict[str, Any]:
        raw_chats = doc.get("chats")
        chats: dict[str, Any] = dict(raw_chats) if isinstance(raw_chats, dict) else {}
        for aid_k, c_cfg in chats.items():
            validate_chat_settings_entry(aid_k, c_cfg, bool_keys=())
        cur = chats.get(agent_id)
        entry = dict(cur) if isinstance(cur, dict) else {}
        if enabled is None:
            entry.pop(feature, None)
        else:
            entry[feature] = bool(enabled)
        if entry:
            chats[agent_id] = entry
        else:
            chats.pop(agent_id, None)
        if chats:
            doc["chats"] = chats
        else:
            doc.pop("chats", None)
        return doc

    edit_settings_doc(root, change, required_sections=("chats",))
    return chat_feature_choice(root, agent_id, feature)


def own_store(root: Path, path: Any, name: str) -> bool:
    """Whether ``path`` is the server's own folder ``name`` at the top of the data folder ``root``, or lies in it.

    The one answer for everything that walks or watches the data folder
    and leaves such a store out: the FIRST part of the path below the data
    folder is that name, and the entry of that name there is a real folder.
    A folder of the same name deeper down (a project so called), a file of
    that name, a link of that name to another place — none of these is the
    store, and they are seen like anything else.
    """
    target = Path(path)
    parts: tuple[str, ...] = ()
    for here, top in ((target, root), (target.parent.resolve() / target.name if target.name else target, root.resolve())):
        try:
            parts = here.relative_to(top).parts
            break
        except (ValueError, OSError, RuntimeError):
            continue
    if not parts or parts[0] != name:
        return False
    own = root / name
    try:
        return not is_link(own) and own.is_dir()
    except OSError:
        return False


# ---------------------------------------------------------------------------
# Marks: which process holds a lock file
# ---------------------------------------------------------------------------
#
# ``flock`` does not say who holds a lock. While a server keeps the ultra-log, whoever takes a lock file
# writes its process into a table in memory, and a work of the server that waits for the lock reads it there.
# One file for all of this user's processes, in the user's own runtime folder; without that folder (macOS,
# Windows, a bare environment) there are no marks. A lock never depends on them: a mark that cannot be
# written or read is no mark.
#
# The file has a fixed size and nothing in it is ever removed: a lock has one place by its inode, written when
# it is taken and zeroed before it is let go. Two locks in one place: the later mark replaces the earlier one,
# whose holder is then unknown. The mark of a process that died is told by its start time.
#
# It holds numbers only: the lock file's device and inode, the process, its kind and start, the moment, and the
# id of the server's work. No path, no name, no id of an agent or a chat.

LOCK_TABLE = "slightly-parallel-file-locks-1"
LOCK_PLACES = 4096
#: Marks are written until the moment in the table's head, which a server with the ultra-log on moves on.
LOCK_LEASE_S = 90.0
#: A process that finds no table, or none in use, does not look again for this long.
LOCK_LOOK_AGAIN_S = 5.0
#: A mark read while it is written is read again, this many times in all.
LOCK_MARK_TRIES = 3
LOCK_PROCESS_KINDS = ("", "hook", "server")
_LOCK_MARK = struct.Struct("<QQQdI16sB3x")      # inode, device, start of the process, when taken, pid, work, kind
_LOCK_HEAD = struct.Struct("<d")
_LOCK_CRC = struct.Struct("<I")
_LOCK_PLACE_BYTES = 64
_LOCK_TABLE_BYTES = _LOCK_PLACE_BYTES * (1 + LOCK_PLACES)


class LockMark(NamedTuple):
    """Who holds a lock file, and since when by ``time.monotonic``, one clock for all processes of the system."""
    kind: str
    pid: int
    since: float
    work: str


def _in_memory(info: os.stat_result) -> bool:
    """The file system lives in memory: what is written there reaches no disk."""
    device = f"{os.major(info.st_dev)}:{os.minor(info.st_dev)}"
    with open("/proc/self/mountinfo", encoding="utf-8", errors="replace") as mounts:
        for line in mounts:
            fields, _, kind = line.partition(" - ")
            if fields.split()[2] == device:
                return kind.split()[0] in ("tmpfs", "ramfs")
    return False


def _open_lock_table(*, make: bool = False) -> int | None:
    """The table, if it and its folder are this user's alone. ``make``: the server's, which also sees to it
    that the folder is in memory."""
    folder = os.environ.get("XDG_RUNTIME_DIR", "")
    if not sys.platform.startswith("linux") or not os.path.isabs(folder):
        return None
    fd = None
    try:
        info = os.lstat(folder)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or make and not _in_memory(info):
            return None
        fd = os.open(os.path.join(folder, LOCK_TABLE), os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW | (os.O_CREAT if make else 0), 0o600)
        info = os.fstat(fd)
        if make and not info.st_size and stat.S_ISREG(info.st_mode):
            os.ftruncate(fd, _LOCK_TABLE_BYTES)
            info = os.fstat(fd)
        if (stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077
                and info.st_size == _LOCK_TABLE_BYTES):
            return fd
    except (OSError, ValueError, IndexError):
        pass
    if fd is not None:
        os.close(fd)
    return None


def _lock_place(info: os.stat_result) -> int:
    return _LOCK_PLACE_BYTES * (1 + info.st_ino % LOCK_PLACES)


def _lock_lease(fd: int, now: float) -> float:
    """Until when marks are asked for; 0 when nobody asks."""
    until = _LOCK_HEAD.unpack(os.pread(fd, _LOCK_HEAD.size, 0))[0]
    return until if now < until <= now + LOCK_LEASE_S else 0.0


class LockMarks:
    """The marks of this process. The table is opened for each lock and closed with it: a hook closes and
    replaces files of its own, and a number kept for long could come to mean another file."""

    def __init__(self, kind: str, work: Callable[[], str] | None = None) -> None:
        self.kind, self.work = LOCK_PROCESS_KINDS.index(kind), work
        self.until = self.look_at = self.lend_at = 0.0
        self.me: tuple[int, int | None] = (0, None)

    def lend(self) -> None:
        """The server's: ask all processes for marks for a while longer. Called often, it writes seldom."""
        now = time.monotonic()
        if now < self.lend_at:
            return
        self.lend_at = now + LOCK_LEASE_S / 3
        if (fd := _open_lock_table(make=True)) is None:
            return
        try:
            os.pwrite(fd, _LOCK_HEAD.pack(now + LOCK_LEASE_S), 0)
        except OSError:
            pass
        finally:
            os.close(fd)

    def put(self, lock: Any) -> tuple[int, int, bytes] | None:
        """The lock was taken. What it returns goes to ``clear``."""
        now = time.monotonic()
        if now >= self.until and now < self.look_at:
            return None
        fd = _open_lock_table()
        try:
            if now >= self.until:
                self.until = 0.0 if fd is None else _lock_lease(fd, now)
                self.look_at = now + LOCK_LOOK_AGAIN_S
            if fd is None or not self.until:
                return None
            if self.me[0] != (pid := os.getpid()):      # a fork is another process
                self.me = pid, _started_ticks(pid)
            if self.me[1] is None:
                return None
            info = os.fstat(lock.fileno())
            work = bytes.fromhex(self.work()) if self.work is not None else b""
            mark = _LOCK_MARK.pack(info.st_ino, info.st_dev, self.me[1], time.monotonic(), pid, work, self.kind)
            place, entry = _lock_place(info), mark + _LOCK_CRC.pack(zlib.crc32(mark))
            os.pwrite(fd, entry, place)
            written, fd = fd, None
            return written, place, entry
        except Exception:  # noqa: BLE001 — the lock is held: whatever is wrong with its mark, the work goes on
            return None
        finally:
            if fd is not None:
                os.close(fd)

    @staticmethod
    def clear(mark: tuple[int, int, bytes]) -> None:
        """Before the lock is let go: after that its place is the next holder's. It can be another's already: of
        a second lock with this place, or of a second reader of the same one, who both still hold theirs."""
        fd, place, entry = mark
        try:
            if os.pread(fd, len(entry), place) == entry:
                os.pwrite(fd, bytes(_LOCK_PLACE_BYTES), place)
        except OSError:
            pass
        finally:
            os.close(fd)


#: None: this process writes no marks.
lock_marks: LockMarks | None = None


def mark_locks(kind: str | None, work: Callable[[], str] | None = None) -> None:
    """From here on the locks of this process are marked: a capture hook's, and a server's while its
    ultra-log is on. ``work``: the id of the work the calling code is in."""
    global lock_marks
    lock_marks = LockMarks(kind, work) if kind else None


def lock_holder(lock: Any) -> LockMark | None:
    """The process that says it holds this lock file, if it is still there."""
    if (fd := _open_lock_table()) is None:
        return None
    try:
        info = os.fstat(lock.fileno())
        for _ in range(LOCK_MARK_TRIES):
            raw = os.pread(fd, _LOCK_MARK.size + _LOCK_CRC.size, _lock_place(info))
            if _LOCK_CRC.unpack_from(raw, _LOCK_MARK.size)[0] == zlib.crc32(raw[:_LOCK_MARK.size]):
                break
        else:
            return None
        inode, device, started, since, pid, work, kind = _LOCK_MARK.unpack_from(raw)
        if (inode, device) != (info.st_ino, info.st_dev) or not 0 < kind < len(LOCK_PROCESS_KINDS) or _started_ticks(pid) != started:
            return None
        return LockMark(LOCK_PROCESS_KINDS[kind], pid, since, work.hex() if any(work) else "")
    except (OSError, ValueError, struct.error):
        return None
    finally:
        os.close(fd)


_hook_deadline: ContextVar[float | None] = ContextVar("capture_lock_deadline", default=None)


@contextmanager
def hook_lock_budget(deadline: float):
    token = _hook_deadline.set(deadline)
    try:
        yield
    finally:
        _hook_deadline.reset(token)


@contextmanager
def lock_file(path: Any, *, mode: str = "a", timeout_s: float | None = HOOK_LOCK_TIMEOUT_S,
              poll_s: float = HOOK_LOCK_POLL_INTERVAL_S, shared: bool = False,
              on_wait: Callable[[Any], None] | None = None):
    """Yield the open lock file and whether it was acquired by the deadline.
    ``on_wait`` is told before each wait for it: never by a call that may not wait."""
    if timeout_s is None and fcntl is None and msvcrt is None:
        raise OSError("file locking is unavailable")
    with open(path, mode, encoding="utf-8") as lock:
        deadline = None if timeout_s is None else time.monotonic() + timeout_s
        hook_deadline = _hook_deadline.get()
        if hook_deadline is not None:
            deadline = hook_deadline if deadline is None else min(deadline, hook_deadline)
        # On Windows use a finite synchronization wait even when a deadline
        # is set. Contended writes have stalled in time.sleep there.
        wait = time.sleep if fcntl is not None else threading.Event().wait
        attempt = try_lock_shared if (shared and fcntl is not None) else try_lock
        held = attempt(lock)
        while not held:
            remaining = poll_s if deadline is None else deadline - time.monotonic()
            if remaining <= 0:
                break
            if on_wait is not None:
                on_wait(lock)
            wait(min(poll_s, remaining))
            held = attempt(lock)
        mark = None
        try:
            if held and (marks := lock_marks) is not None:
                mark = marks.put(lock)
            yield lock, held
        finally:
            if mark is not None:
                LockMarks.clear(mark)
            if held:
                unlock(lock)


SPAWN_PROMPT = "Connect to Slightly Parallel. Wait for your assignment in messages {}."


def spawn_prompt(sid: str = "") -> str:
    return SPAWN_PROMPT + (f" Launch {sid}." if sid else "")


def spawn_terminal(meta, user_text):
    """Only the original hook can attest its environment, never a spool reader."""
    sid = os.environ.get("SP_TERMINAL", "")
    if (not re.fullmatch(r"t[0-9a-f]{8}", sid) or user_text != spawn_prompt(sid)
            or meta.get("terminal") != sid or (meta.get("tool") == "codex" and codex_daemon_above())):
        return ""
    return sid


def bind_spawn(meta, user_text, session_ref, sid):
    """Called under the capture lock on the first ordinary prompt only."""
    if (sid and meta.get("terminal") == sid and session_ref and meta.get("session_ref") == session_ref
            and user_text == spawn_prompt(sid) and "_spawn_origin" not in meta):
        meta["_spawn_origin"] = [sid, session_ref]


#: A chat tells its tab who it is (tk_d7f5c7e3): the prompt hook prints one line
#: with a one-time mark, the tool draws it on the screen of the tab the chat is
#: in — whichever process ran the hook — and the server finds it there.
#: Per tool: how the tool frames a line its prompt hook prints for the user, and
#: the programs that hold a tab's foreground when the tool runs in it. One table:
#: the hook and the server both read it.
TAB_MARK_TOOLS: dict[str, tuple[str, tuple[str, ...]]] = {
    "codex": ("↳ Hook · ", ("codex",)),
    "claude-code": ("⎿ UserPromptSubmit says: ", ("claude", "node")),
}
#: A mark older than this is not accepted: the hook prints a new one on the next turn.
TAB_MARK_S = 10.0
#: Marks a chat prints for one start of its program before it stays silent: a
#: chat that runs outside Slightly Parallel's tabs has no screen to be found on.
TAB_MARK_TRIES = 3
#: Values of ``meta["terminal_by"]`` written when the server links a chat from a tab's screen.
TAB_LINK_PROOFS = ("mark", "turn")
_TAB_MARK = re.compile(r"SP · sp:([a-z2-7]{16})(?![a-z0-9])")


def has_screen_tab_link(meta: Any) -> bool:
    """True when ``meta`` records a non-helper tab link established from a screen proof."""
    return bool(
        isinstance(meta, dict)
        and meta.get("terminal")
        and meta.get("terminal_by") in TAB_LINK_PROOFS
        and not meta.get("helper")
    )


def tab_mark_new() -> str:
    """A one-time mark: 80 random bits, in letters a screen does not garble."""
    return base64.b32encode(os.urandom(10)).decode("ascii").lower()


def tab_mark_line(mark: str) -> str:
    """The line the hook prints; the tool puts its frame before it."""
    return f"SP · sp:{mark}"


def tab_mark_print(mark: str) -> str:
    """What is kept of a mark in the chat's meta: the mark itself is on the screen only."""
    return hashlib.sha256(mark.encode("ascii", "replace")).hexdigest()


def tab_marks_on(screen: str, tool: str) -> set[str]:
    """The prints of the marks ``tool``'s hook line shows on a screen: only a
    mark that stands right after the tool's frame at the start of a line —
    not one in a reply, a pasted text or a command's output."""
    frame = TAB_MARK_TOOLS.get(tool, ("",))[0]
    found: set[str] = set()
    if not frame:
        return found
    for line in screen.splitlines():
        text = " ".join(line.split())
        if text.startswith(frame):
            mark = _TAB_MARK.match(text, len(frame))
            if mark:
                found.add(tab_mark_print(mark.group(1)))
    return found


@contextmanager
def locked(path: Any, timeout_s: float | None = HOOK_LOCK_TIMEOUT_S, *, shared: bool = False):
    """Hold the sidecar. Capture may continue on a timeout, or pass None to wait."""
    with lock_file(lock_path(path), timeout_s=timeout_s, shared=shared) as (_, held):
        yield held


def sync_directory(path: Path) -> None:
    """Persist directory entries on systems supporting directory fsync."""
    if os.name == "nt":
        return
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def pending_spool_files(folder: Path) -> list[Path]:
    """List pending capture spool ``*.json`` files in FIFO order via ``os.scandir``.

    A missing ``pending-capture/`` folder returns ``[]``. Any other ``OSError``
    (such as ``PermissionError``) propagates so callers never mistake an
    unreadable spool directory for an empty one (unlike ``Path.glob``).
    """
    spool = folder / PENDING_CAPTURE_DIR
    names: list[str] = []
    try:
        with os.scandir(spool) as entries:
            for entry in entries:
                if not entry.name.endswith(".json"):
                    continue
                try:
                    if entry.is_file():
                        names.append(entry.name)
                except FileNotFoundError:
                    continue
    except FileNotFoundError:
        return []
    names.sort()
    return [spool / name for name in names]


def has_pending_spool(folder: Path) -> bool | None:
    """True when ``pending-capture/`` holds spooled files, False when absent or
    empty, and None when the spool directory cannot be read (fail closed)."""
    try:
        return bool(pending_spool_files(folder))
    except OSError:
        return None


def _append_bytes(p: Path, text: str, *, lock_held: bool = True) -> None:
    """The append itself. Record index lineage only while holding the lock."""
    data = text.encode("utf-8")
    journal = _usage_checkpoint() if lock_held and p.name in ("usage.jsonl", "limits.jsonl") else None
    previous = journal.before_append(p, len(data)) if journal is not None else None
    with open(p, "ab") as fh:
        # A write cut off mid-line (a killed process) leaves no
        # newline; appended straight after it, this line would be
        # glued to the broken one and lost with it.
        if fh.tell() and not _ends_with_newline(p):
            fh.write(b"\n")
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    if journal is not None:
        journal.after_append(p, previous, replace_file)


@cache
def _usage_checkpoint() -> Any:
    try:
        return load_beside("usagecheckpoint")
    except (ImportError, OSError):
        return None  # Journal capture can run while its optional index is unavailable.


def append_locked(path: Any, text: str, timeout_s: float = HOOK_LOCK_TIMEOUT_S) -> None:
    """Append ``text`` to ``path`` under the lock beside it, so a server
    rewriting the file meanwhile does not drop the line (see ``locked``)."""
    p = Path(path)
    with locked(p, timeout_s) as held:
        if not held:
            raise TimeoutError(f"could not lock {p.name}")
        fresh = not p.exists()
        _append_bytes(p, text)
        if fresh:
            sync_directory(p.parent)


@contextmanager
def write_receipt(path: Path, *, persist: Callable[[Path, dict], None],
                  recover: Callable[[dict], None],
                  cleanup_error: Callable[[OSError], None]) -> Iterator[Callable[[dict], None]]:
    """Under the caller's lock, recover a previous write and stage the next one."""
    def clear() -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            cleanup_error(exc)

    try:
        pending = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        pass
    else:
        recover(pending)
        clear()

    prepared = False

    def prepare(receipt: dict) -> None:
        nonlocal prepared
        persist(path, receipt)
        prepared = True

    yield prepare
    if prepared:
        clear()


def append_skill_uses(path: Path, uses: Iterable[dict], *, whole_history: bool = False,
                      timeout_s: float | None = None) -> int:
    """Deduplicate and append skill records under the lock, or raise on a timeout."""
    pending: dict[tuple[str, str], dict] = {}
    for use in uses:
        pending.setdefault((str(use["at"]), str(use["skill"])), use)
    if not pending:
        return 0
    with locked(path, timeout_s=timeout_s) as held:
        if not held:
            raise TimeoutError(f"could not acquire {path.name}.lock within {timeout_s}s")
        if not whole_history:
            _remove_known_skill_uses(tail_lines(path), pending)
        if pending:
            # A backfill can put older entries after a recent live record.
            # A tail miss alone can't prove that a use is new.
            try:
                with path.open(encoding="utf-8", errors="replace", newline="\n") as previous:
                    _remove_known_skill_uses(previous, pending)
            except FileNotFoundError:
                pass
        if pending:
            _append_bytes(path, "".join(json.dumps(use) + "\n" for use in pending.values()))
        return len(pending)


def _remove_known_skill_uses(lines: Iterable[str], pending: dict[tuple[str, str], dict]) -> None:
    for line in lines:
        try:
            rec = json.loads(line)
            pending.pop((str(rec.get("at") or ""), str(rec.get("skill") or "")), None)
        except (ValueError, AttributeError):
            continue
        if not pending:
            break


def _ends_with_newline(p: Path) -> bool:
    with open(p, "rb") as fh:
        fh.seek(-1, os.SEEK_END)
        return fh.read(1) == b"\n"


def tail_lines(path: Any, max_bytes: int = 256 * 1024) -> list[str]:
    """The last whole lines of a file, at most ``max_bytes`` of them — the
    files beside a chat (turns.jsonl, work.jsonl, skills.jsonl) only grow,
    and their readers want the end. A line longer than the window is read
    by widening it; a missing file is no lines."""
    try:
        with open(path, "rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            want = max_bytes
            while True:
                start = max(0, size - want)
                fh.seek(start)
                data = fh.read()
                # Cut mid-line: the first piece is the end of a line, not a line.
                if start > 0:
                    cut = data.find(b"\n")
                    if cut < 0 or not data[cut + 1:].strip():
                        if want >= size:
                            break
                        want *= 4
                        continue
                    data = data[cut + 1:]
                break
    except OSError:
        return []
    # Split at the newline only: str.splitlines also splits at U+2028, U+0085
    # and \x1c-\x1e, which json.dumps(ensure_ascii=False) leaves in a line's
    # text, so a line holding one came back as two pieces that are not JSON.
    lines = data.decode("utf-8", errors="replace").split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return [ln.removesuffix("\r") for ln in lines]


def last_json(path: Any, key: str) -> Any:
    """``key`` of the last line of a .jsonl file that has it (None if none)."""
    for raw in reversed(tail_lines(path)):
        try:
            value = json.loads(raw).get(key)
        except (ValueError, AttributeError):
            continue
        if value:
            return value
    return None


# ---------------------------------------------------------------------------
# Processes
# ---------------------------------------------------------------------------


def _proc_fields(pid: int) -> list[str]:
    """What /proc says of ``pid`` (Linux) after its name: the state, the parent …"""
    with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as f:
        # "pid (name) state ppid …" — the name may hold spaces and brackets, and the kernel
        # cuts it at 15 bytes, inside a letter too.
        return f.read().rsplit(")", 1)[1].split()


def _proc_parent(pid: int) -> int:
    """The parent of ``pid`` from /proc (Linux); 0 when it cannot be read."""
    try:
        return int(_proc_fields(pid)[1])
    except (OSError, ValueError, IndexError):
        return 0


def _started_ticks(pid: int) -> int | None:
    """When ``pid`` started, in the kernel's ticks: with the number it names one process until the machine
    starts again. None when it is gone. Linux only."""
    try:
        fields = _proc_fields(pid)
        return None if fields[0] in ("Z", "X") else int(fields[19])
    except (OSError, ValueError, IndexError):
        return None


def process_age_s(pid: int) -> float | None:
    """How long ``pid`` has been there; None when it is gone. On Linux by the clock its start is kept in, exact to
    a tick: ``process_started`` goes by the moment of the boot, which /proc gives in whole seconds."""
    clock = getattr(time, "CLOCK_BOOTTIME", None)
    ticks = _started_ticks(pid) if clock is not None else None
    if clock is not None and ticks is not None:
        return time.clock_gettime(clock) - ticks / os.sysconf("SC_CLK_TCK")
    started = process_run_start(pid)
    return None if started is None else time.time() - started


def _ps_parents() -> dict[int, int]:
    """Every process's parent from one ``ps`` call (macOS and other systems
    without /proc); empty when ps cannot be run."""
    import subprocess
    try:
        got = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=PROCESS_LOOKUP_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return {}
    table: dict[int, int] = {}
    for line in got.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            table[int(parts[0])] = int(parts[1])
    return table


def _win_parents() -> dict[int, int]:
    """Every process's parent on Windows, from the kernel's own snapshot
    (Toolhelp32): no ps there, and a shell command per prompt is slow."""
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_char * 260)]

    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    except (OSError, AttributeError):
        return {}
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.Process32First.argtypes = k32.Process32Next.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    snap = k32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if not snap or snap == ctypes.c_void_p(-1).value:
        return {}
    table: dict[int, int] = {}
    try:
        e = Entry()
        e.dwSize = ctypes.sizeof(Entry)
        ok = k32.Process32First(snap, ctypes.byref(e))
        while ok:
            table[int(e.th32ProcessID)] = int(e.th32ParentProcessID)
            ok = k32.Process32Next(snap, ctypes.byref(e))
    finally:
        k32.CloseHandle(snap)
    return table


hook_telemetry = None


def ancestors(limit: int = PROCESS_ANCESTOR_LIMIT) -> list[int]:
    runtime = sys.modules.get("backend.ultralog")
    emit = hook_telemetry or (runtime.emit if runtime is not None and runtime.enabled() else None)
    if emit is None:
        return _ancestors(limit)
    started = time.perf_counter()
    try:
        return _ancestors(limit)
    finally:
        emit("process_table", operation="ancestors", ms=round((time.perf_counter() - started) * 1000, 3))


def _ancestors(limit: int) -> list[int]:
    """This process's parents, nearest first. The tool that runs a chat is a
    parent of both its capture hook and its MCP server, so the two can
    recognise each other by it. Linux reads /proc; Windows the kernel's
    process snapshot; elsewhere one ``ps`` call lists every process. The
    walk happens in memory (this runs on every prompt and MCP write)."""
    if os.name == "nt":
        table = _win_parents()
        parent_of = lambda pid: table.get(pid, 0)  # noqa: E731
    elif os.path.isdir(f"/proc/{os.getpid()}"):
        parent_of = _proc_parent
    else:
        table = _ps_parents()
        parent_of = lambda pid: table.get(pid, 0)  # noqa: E731
    out: list[int] = []
    pid = os.getpid()
    for _ in range(limit):
        parent = parent_of(pid)
        if parent <= 1 or parent in out:
            break
        out.append(parent)
        pid = parent
    return out


@cache
def _has_procfs() -> bool:
    """/proc lists the processes (Linux); macOS has no /proc."""
    return os.path.isdir("/proc/self")


_WIN_PROCESS_ACCESS = 0x00100000 | 0x1000  # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
_WIN_UNSIGNALED = 0x00000102  # Win32 WAIT_TIMEOUT: the process handle is not signaled yet


def process_started(pid: int) -> float | None:
    """When ``pid`` started, as a Unix time; None when it cannot be read or
    has already exited (a POSIX zombie, or a terminated Windows process whose
    kernel object is still held open by a handle).

    Process numbers come back: Windows hands out a dead process's number
    again within minutes. A breadcrumb that names a number names the
    process that had it then; a process with that number that started
    after the breadcrumb was written is another one."""
    try:
        if os.name == "nt":
            return _win_started(pid)
        if os.path.isdir(f"/proc/{pid}"):
            ticks = _started_ticks(pid)
            if ticks is None:
                return None
            with open("/proc/stat", encoding="utf-8") as f:
                boot = next(int(line.split()[1]) for line in f if line.startswith("btime "))
            return boot + ticks / os.sysconf("SC_CLK_TCK")
        if _has_procfs():
            # Where /proc lists every process (Linux), a number missing from
            # it is a process that is gone: no ps for it (a ps run costs
            # ~25 ms, and a breadcrumb names many processes long gone).
            return None
        # No /proc (macOS): one system call says whether the number is in
        # use; a gone process is answered without ps (tk_5db912fd). A live
        # one, another user's (PermissionError: it exists) and a zombie go
        # to ps as before, where state Z/X is dropped and a live start time
        # still tells a reused number apart. 0 and below name process groups
        # for kill, not a process: they keep the ps path unchanged.
        if pid > 0:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return None
            except PermissionError:
                pass
        import subprocess
        got = subprocess.run(["ps", "-o", "state=,lstart=", "-p", str(pid)], capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=PROCESS_LOOKUP_TIMEOUT_S, env={**os.environ, "LC_ALL": "C"})
        parts = got.stdout.split()
        if len(parts) >= 6:
            if parts[0].upper().startswith(("Z", "X")):
                return None
            parts = parts[1:6]
        text = " ".join(parts)
        return datetime.strptime(text, "%a %b %d %H:%M:%S %Y").timestamp() if text else None
    except (OSError, ValueError, IndexError, StopIteration, Exception):  # noqa: BLE001 — unknown is an answer
        return None


def _win_started(pid: int) -> float | None:
    if pid <= 0:
        return None
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    # Without these, ctypes passes the handle as a C int: on 64-bit Windows a
    # handle past 2**31 is cut, GetProcessTimes fails and the handle leaks.
    k32.GetProcessTimes.restype = wintypes.BOOL
    k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    k32.WaitForSingleObject.restype = wintypes.DWORD
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.CloseHandle.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = k32.OpenProcess(_WIN_PROCESS_ACCESS, False, pid)
    if not handle:
        return None
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        if not k32.GetProcessTimes(handle, *[ctypes.byref(x) for x in times]):
            return None
        # Windows keeps the kernel process object addressable by PID while any
        # handle to it remains open; lpExitTime is undefined while running and
        # exit code 259 collides with STILL_ACTIVE, so poll the synchronization
        # state directly on the same handle (accepting only WAIT_TIMEOUT).
        if k32.WaitForSingleObject(handle, 0) != _WIN_UNSIGNALED:
            return None
        ft = times[0]
        # 100-ns steps since 1601-01-01.
        return ((ft.dwHighDateTime << 32) | ft.dwLowDateTime) / 1e7 - 11644473600
    finally:
        k32.CloseHandle(handle)


def process_run_start(pid: int) -> float | None:
    """The start to keep for a later ``process_runs``. On macOS process_started
    has only the whole seconds ps prints, and process_runs refuses those."""
    if os.name == "nt" or _has_procfs():
        return process_started(pid)
    try:
        import psutil
    except ImportError:
        return process_started(pid)
    try:
        return psutil.Process(pid).create_time()
    except (psutil.Error, OSError, ValueError):
        return None


def process_runs(pid: int, started: float) -> bool:
    """True when ``pid`` is still running (not a zombie or a terminated Windows
    process held by an open handle) and is the very run started at ``started``."""
    if pid <= 0 or not math.isfinite(started):
        return False
    if os.name == "nt" or _has_procfs():
        actual = process_started(pid)
        return actual is not None and abs(actual - started) < 0.01
    try:
        import psutil
    except ImportError:
        actual = process_started(pid)
        return actual is not None and -0.01 <= started - actual < 1.01
    try:
        proc = psutil.Process(pid)
        if proc.status() in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD):
            return False
        return abs(proc.create_time() - started) < 0.01
    except (psutil.Error, OSError, ValueError):
        return False


def load_beside(name: str) -> Any:
    """Another standard-library-only module of this folder, by path (for a
    caller that was itself loaded by path and has no package to import from)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(f"sp_{name}", Path(__file__).resolve().parent / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def session_key(tool: str, session: str) -> str:
    """The 8 characters of a session id that name its agent. Codex's ids are
    UUIDv7: their first characters are the time, about a minute a step, so
    two sessions started in one minute shared them and became one agent;
    for Codex the last 8, the random part. OpenCode's (ses_<time><random>)
    the same; its plugin names the agent the same way. Claude Code's,
    Cursor's and Antigravity's ids are random throughout and keep their
    first 8."""
    s = session or "unknown"
    if tool == "opencode":
        return s[-8:].lower()  # letters of both cases; a folder name ignores case on macOS and Windows
    return s.replace("-", "")[-8:] if tool == "codex" else s[:8]


def agent_id_of(tool: str, session: str) -> str:
    """The agent id of ``tool``'s chat with this session id (``ag-1122aabb``)."""
    return f"{TOOL_TO_PREFIX[tool]}-{session_key(tool, session)}"


class AgentToolSpec(NamedTuple):
    prefix: str
    tool: str
    label: str
    terminal_kind: str
    alnum_suffix: bool = False


#: Canonical agent ID prefixes and tool metadata — the single backend table.
AGENT_TOOLS: tuple[AgentToolSpec, ...] = (
    AgentToolSpec("cc", "claude-code", "Claude Code", "claude"),
    AgentToolSpec("codex", "codex", "Codex", "codex"),
    AgentToolSpec("oc", "opencode", "OpenCode", "opencode", alnum_suffix=True),
    AgentToolSpec("cursor", "cursor", "Cursor", "cursor"),
    AgentToolSpec("ag", "antigravity", "Antigravity", "antigravity"),
)

AGENT_PREFIXES: tuple[str, ...] = tuple(spec.prefix for spec in AGENT_TOOLS)
PREFIX_TO_TOOL: dict[str, str] = {spec.prefix: spec.tool for spec in AGENT_TOOLS}
PREFIX_TO_LABEL: dict[str, str] = {spec.prefix: spec.label for spec in AGENT_TOOLS}
PREFIX_TO_TERMINAL_KIND: dict[str, str] = {spec.prefix: spec.terminal_kind for spec in AGENT_TOOLS}
TOOL_TO_PREFIX: dict[str, str] = {spec.tool: spec.prefix for spec in AGENT_TOOLS}
TOOL_LABELS: dict[str, str] = {spec.tool: spec.label for spec in AGENT_TOOLS}
TERMINAL_AGENT_KINDS: tuple[str, ...] = tuple(spec.terminal_kind for spec in AGENT_TOOLS)

_HEX_AGENT_PREFIXES = "|".join(re.escape(spec.prefix) for spec in AGENT_TOOLS if not spec.alnum_suffix)
_ALNUM_AGENT_PREFIXES = "|".join(re.escape(spec.prefix) for spec in AGENT_TOOLS if spec.alnum_suffix)
#: Any of them, for a pattern.
ANY_AGENT_PREFIX = "|".join(re.escape(spec.prefix) for spec in AGENT_TOOLS)

# Strict 8-char chat agent id: hex for cc/codex/cursor/ag; base-36 with at
# least one digit for oc so plain words such as ``oc-assigned`` never match.
AGENT_ID_PATTERN = (
    rf"(?:(?:{_HEX_AGENT_PREFIXES})-[0-9a-f]{{8}}"
    rf"|(?:{_ALNUM_AGENT_PREFIXES})-(?=[a-z]{{0,7}}[0-9])[0-9a-z]{{8}})"
)
AGENT_ID_RE = re.compile(rf"^{AGENT_ID_PATTERN}$")

# Path/log segment pattern (6+ chars, covering shorter test ids too; oc still
# requires at least one digit so non-id slugs stay untouched).
AGENT_PATH_ID_PATTERN = (
    rf"(?:(?:{_HEX_AGENT_PREFIXES})-[0-9a-f]{{6,}}"
    rf"|(?:{_ALNUM_AGENT_PREFIXES})-(?=[a-z]*[0-9])[0-9a-z]{{6,}})"
)

# Loose 8-char alphanumeric fullmatch for env/field checks such as SP_AGENT_ID.
AGENT_ID_LOOSE_RE = re.compile(rf"^(?:{ANY_AGENT_PREFIX})-[0-9a-z]{{8}}$")


def agent_prefix_of(agent_id: str | None) -> str:
    """Known prefix of ``agent_id`` (e.g. ``'ag'`` for ``'ag-1122aabb'``), else ``''``."""
    if not agent_id:
        return ""
    head, sep, _ = agent_id.partition("-")
    return head if sep and head in PREFIX_TO_TOOL else ""


def agent_tool_of(agent_id: str | None) -> str:
    """Canonical tool slug (``'claude-code'``, ``'antigravity'``, …) from prefix, else ``''``."""
    return PREFIX_TO_TOOL.get(agent_prefix_of(agent_id), "")


def agent_label_of(agent_id: str | None) -> str:
    """Human tool label (``'Claude Code'``, ``'Antigravity'``, …) from prefix, else ``''``."""
    return PREFIX_TO_LABEL.get(agent_prefix_of(agent_id), "")


def agent_terminal_kind_of(agent_id: str | None) -> str:
    """Terminal limit bucket (``'claude'``, ``'antigravity'``, …) from prefix, else ``''``."""
    return PREFIX_TO_TERMINAL_KIND.get(agent_prefix_of(agent_id), "")


def is_agent_id(value: str | None) -> bool:
    """True when ``value`` is a well-formed agent id with a known prefix."""
    return bool(value and AGENT_ID_RE.match(value))


def codex_home() -> Path:
    """Where Codex keeps its config and sessions: $CODEX_HOME, else ~/.codex.
    (On Windows Codex finds the home folder through the system, not
    USERPROFILE: CODEX_HOME is the one setting both sides read.)"""
    import os
    return Path(os.environ["CODEX_HOME"]) if os.environ.get("CODEX_HOME") else Path.home() / ".codex"


# ---------------------------------------------------------------------------
# chat.md's own format: what a message may not start a line with
# ---------------------------------------------------------------------------

_TURN_SESSION_RE = re.compile(r"<!-- sp-turn-session=([A-Za-z0-9+/]+={0,2}) -->")


def turn_session_marker(session_ref: str) -> str:
    """Write the originating session as a single structural line in chat.md."""
    encoded = base64.b64encode(session_ref.encode("utf-8")).decode("ascii")
    return f"<!-- sp-turn-session={encoded} -->\n" if encoded else ""


def parse_turn_session(line: str) -> str:
    """Read an event's session reference, or return empty for an unstamped turn."""
    match = _TURN_SESSION_RE.fullmatch(line)
    if not match:
        return ""
    try:
        return base64.b64decode(match.group(1), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return ""


# Lines in captured content that would collide with chat.md's own structure
# (a user pasting a session page quotes real turn headers) are escaped with
# a leading backslash; the sessions parser strips it when reading.
_STRUCTURAL_RE = re.compile(r"^(## Turn \d+ · |\*\*User\*\*: ?|\*\*Agent\*\*: ?)")


_LINE_BREAK_RE = re.compile(r"\r\n|\r|\x0c| | ")


def escape_content(text: str) -> str:
    """A message as chat.md holds it, written by the hook and by an import
    (sessionimport.py) alike; the reader (sessions.py) strips the escape."""
    # Every line separator becomes "\n" first: the reader splits on all of
    # them, so a header hidden behind a "\r" would otherwise read as a turn.
    text = _LINE_BREAK_RE.sub("\n", text or "")
    # A lone surrogate (half of an emoji pasted from a terminal) cannot be
    # written as UTF-8; the whole turn was lost over it. It becomes "?".
    text = text.encode("utf-8", "replace").decode("utf-8")
    return "\n".join(
        ("\\" + line) if _STRUCTURAL_RE.match(line) else line
        for line in text.split("\n")
    )


# ---------------------------------------------------------------------------
# Read-only git calls and their file names
# ---------------------------------------------------------------------------

#: Paths as they are: by default git prints a name outside ASCII as an
#: octal-escaped quoted string ("\320\267…" for заметки.md), which matched
#: no file and no stamp.
GIT_READ_TIMEOUT_S = 5
GIT_CANCEL_POLL_INTERVAL_S = 0.1
GIT_CANCEL_TREE_TIMEOUT_S = 2
_GIT_READ_OPTIONS = (
    "--no-optional-locks", "-c", "core.quotePath=false", "-c", "core.fsmonitor=false",
    "-c", f"core.hooksPath={os.devnull}",
)


def _git_run(repo: str | Path, args: tuple[str, ...], timeout: float, *, env=None) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(["git", *_GIT_READ_OPTIONS, *args], cwd=repo,
                              capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=timeout, check=False, **({"env": env} if env is not None else {}))
    except (OSError, subprocess.SubprocessError):
        return None


def _stop_git_process(proc: subprocess.Popen) -> None:
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                timeout=GIT_CANCEL_TREE_TIMEOUT_S, check=False,
            )
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    if proc.poll() is None:
        proc.kill()


def _git_read_cancellable(repo: str | Path, args: tuple[str, ...], timeout: float,
                          cancel: threading.Event) -> str | None:
    if cancel.is_set():
        return None
    deadline = time.monotonic() + timeout
    try:
        # A temporary stream lets cancellation kill and reap Git without
        # waiting for a pipe to drain or retaining partial output in memory.
        with tempfile.TemporaryFile(mode="w+t", encoding="utf-8", errors="replace") as output, subprocess.Popen(
            ["git", *_GIT_READ_OPTIONS, *args], cwd=repo,
            stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL,
            start_new_session=os.name != "nt",
        ) as proc:
            while proc.poll() is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or cancel.wait(min(remaining, GIT_CANCEL_POLL_INTERVAL_S)):
                    _stop_git_process(proc)
                    return None
            if proc.returncode == 0 and not cancel.is_set():
                output.seek(0)
                return output.read()
    except OSError:
        pass
    return None


def git_read(repo: str | Path, *args: str, timeout: float = GIT_READ_TIMEOUT_S,
             cancel: threading.Event | None = None) -> str | None:
    """Return stdout, including an empty result, or None on failure.

    Use plumbing for worktree diffs: porcelain `git diff` can refresh the
    index even with optional locks disabled. `status` respects the flag.
    """
    if args and args[0] in ("diff-index", "diff-tree"):
        args = (args[0], "--no-ext-diff", "--no-textconv", *args[1:])
    if cancel is not None:
        return _git_read_cancellable(repo, args, timeout, cancel)
    proc = _git_run(repo, args, timeout)
    return proc.stdout if proc is not None and proc.returncode == 0 else None


def git_worktree(folder: Path) -> str | None:
    """Return the root, an empty string for no worktree, or None on failure."""
    proc = _git_run(folder, ("rev-parse", "--show-toplevel"), GIT_READ_TIMEOUT_S, env={**os.environ, "LC_ALL": "C"})
    if proc is None:
        return None
    if proc.returncode == 0:
        return proc.stdout.strip()
    if proc.returncode == 128 and proc.stderr.startswith((
        "fatal: not a git repository", "fatal: this operation must be run in a work tree",
    )):
        return ""
    return None


_RENAME_BRACES = re.compile(r"\{([^{}]*) => ([^{}]*)\}")


def numstat_path(raw: str) -> str:
    """The file a ``--numstat`` line is about. A rename is written
    ``old => new`` or ``dir/{old => new}/rest``: the file is the new name.
    A name git still quotes (one holding a quote, a backslash or a control
    character) is unquoted."""
    path = raw
    if " => " in path:
        if _RENAME_BRACES.search(path):
            path = _RENAME_BRACES.sub(lambda m: m.group(2), path).replace("//", "/")
        else:
            path = path.split(" => ", 1)[1]
    if len(path) >= 2 and path[0] == path[-1] == '"':
        try:
            path = path[1:-1].encode("latin-1", "backslashreplace").decode("unicode_escape").encode("latin-1").decode("utf-8")
        except (UnicodeError, ValueError):
            path = path[1:-1]
    return path


def tracked_cores(data_root: Any, project: str) -> list[dict[str, str]]:
    """The cores of ``project`` with tracking on and not expired (cores.csv at
    the data root; corelib.py writes it). The capture hook tells the agent
    on its first turn; the server reads the same way."""
    import csv
    import datetime as _dt
    today = _dt.date.today().isoformat()
    out: list[dict[str, str]] = []
    try:
        with open(Path(data_root) / "cores.csv", encoding="utf-8-sig", newline="") as fh:
            rows = list(csv.DictReader(fh))
    except (OSError, csv.Error):
        return out
    for r in rows:
        if r.get("project") != project or r.get("status") != "view" or r.get("tracking_on") != "1":
            continue
        until = str(r.get("tracking_until") or "")
        if until and until < today:
            continue
        out.append({"id": str(r.get("id") or ""), "name": str(r.get("name") or ""), "until": until})
    return out



# ---------------------------------------------------------------------------
# Helper chats: a run another program started (codex exec, claude -p, …)
# ---------------------------------------------------------------------------
#
# A helper is recorded like any chat, but its messages are no operator's:
# no command in them acts, and the board lists it under the chat that
# started it. What says a chat is one, as each tool writes it (checked with
# Codex 0.163, Claude Code 2.1.322, OpenCode 1.19.3):
#
# - Codex: the session file's first line (``session_meta``): ``source:
#   "exec"`` / ``originator: "codex_exec"`` for ``codex exec``; ``source:
#   {"subagent": …}`` for Codex's own subagents, the parent thread in
#   ``thread_spawn.parent_thread_id`` (or ``parent_thread_id`` beside it).
# - Claude Code: ``entrypoint`` ``sdk-cli`` for ``claude -p`` (``sdk-ts`` /
#   ``sdk-py`` for a program on the Agent SDK) — in every transcript line,
#   and in the hook's environment as CLAUDE_CODE_ENTRYPOINT.
# - OpenCode: the plugin's process runs ``opencode run`` (argv).
#
# Who started it: the environment the helper inherits. Claude Code gives the
# programs it starts CLAUDE_CODE_SESSION_ID (its session) and CLAUDE_PID
# (itself); Codex gives its shell commands CODEX_THREAD_ID. Neither tool
# filters the hook's environment, so a helper's hook sees its parent's. A
# nested ``claude -p`` sets CLAUDE_CODE_SESSION_ID to its own session: its
# parent is found by process — the parent Claude Code is one of the hook's
# ancestors, and the parent's own hook wrote its CLAUDE_PID and that
# process's start time into its breadcrumb. Two candidates (a Codex inside
# a Claude Code inside a Codex …): the one started last is the nearest. A
# candidate whose time is unknown beside another: no parent, never a guess.

HELPER_KINDS = (
    "codex-exec", "codex-subagent", "claude-print",
    "opencode-run", "opencode-subagent", "cursor-print", "antigravity-subagent",
)

_AG_SUBAGENT_MSG_RE = re.compile(
    r"\[Message\]\s+timestamp=\S+\s+sender="
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
    r"(?=\s)[^\n]*?\bcontent=(.*)",
    re.DOTALL,
)


def _uuid_str(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        return ""
    try:
        return str(UUID(value.strip()))
    except ValueError:
        return ""


def antigravity_helper_kind(event: Any, conversation: str = "") -> tuple[str, str]:
    """(helper kind, parent conversation uuid) of an Antigravity hook event;
    ("", "") for a top-level chat or an event that names no parent."""
    if not isinstance(event, dict):
        return "", ""
    conv = _uuid_str(conversation) or _uuid_str(event.get("conversationId"))
    if not conv:
        return "", ""
    for key in ("parentConversationId", "rootConversationId"):
        parent = _uuid_str(event.get(key))
        if parent and parent != conv:
            return "antigravity-subagent", parent
    return "", ""


def antigravity_subagent_message(content: Any) -> tuple[str, str]:
    """(sender uuid, prompt text) from an Antigravity subagent SYSTEM_MESSAGE;
    ("", "") when not a subagent dispatch message."""
    if not isinstance(content, str) or "[Message]" not in content:
        return "", ""
    body = content
    if "<SYSTEM_MESSAGE>" in body and "</SYSTEM_MESSAGE>" in body:
        body = body.split("<SYSTEM_MESSAGE>", 1)[1].rsplit("</SYSTEM_MESSAGE>", 1)[0]
    m = _AG_SUBAGENT_MSG_RE.search(body.strip())
    if not m:
        return "", ""
    sender = _uuid_str(m.group(1))
    return (sender, m.group(2).strip()) if sender else ("", "")


def antigravity_transcript_parent(transcript: Any, conversation: str = "", max_lines: int = 12) -> str:
    """Parent conversation uuid from an Antigravity subagent's transcript
    when a SYSTEM_MESSAGE dispatch precedes any explicit USER_INPUT; "" for
    an operator chat or unreadable file."""
    conv = _uuid_str(conversation)
    try:
        with open(transcript, encoding="utf-8", errors="replace") as fh:
            for i, raw in enumerate(fh):
                if i >= max_lines:
                    break
                try:
                    rec = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                if rec.get("type") == "USER_INPUT" and rec.get("source") == "USER_EXPLICIT":
                    return ""
                if rec.get("type") == "SYSTEM_MESSAGE" and rec.get("source") == "SYSTEM":
                    sender, _text = antigravity_subagent_message(rec.get("content"))
                    if sender and sender != conv:
                        return sender
    except (OSError, TypeError):
        return ""
    return ""


def codex_helper_kind(meta_line: Any) -> tuple[str, str]:
    """(helper kind, the parent thread id) of a Codex session from its
    session file's first record (or that record's payload); ("", "") for an
    interactive session or a line that is not one."""
    if not isinstance(meta_line, dict):
        return "", ""
    pl = meta_line.get("payload") if meta_line.get("type") == "session_meta" else meta_line
    if not isinstance(pl, dict):
        return "", ""
    source = pl.get("source")
    if isinstance(source, dict) and "subagent" in source:
        sub = source.get("subagent")
        spawn = sub.get("thread_spawn") if isinstance(sub, dict) else None
        parent = spawn.get("parent_thread_id") if isinstance(spawn, dict) else None
        return "codex-subagent", str(parent or pl.get("parent_thread_id") or "")
    if source == "exec" or pl.get("originator") == "codex_exec":
        return "codex-exec", ""
    return "", ""


# Claude may copy tens of MiB, including individual records larger than 1 MiB.
AUTO_FORK_PREFIX_BYTES = 16 * 1024 * 1024
AUTO_FORK_COPY_BYTES = 128 * 1024 * 1024
AUTO_FORK_COPY_ROWS = 50_000
AUTO_FORK_MAX_PHYSICAL_LINES = 100_000  # Also bound blank lines, metadata and sidechains.


class ClaudeFork(NamedTuple):
    parent_sid: str
    msg_uuid: str
    problem: str
    native_sid: str | None


def claude_fork_parent(tpath: Path, session_id: str, *, prefix_bytes: int = AUTO_FORK_PREFIX_BYTES,
                       copy_bytes: int = AUTO_FORK_COPY_BYTES, max_rows: int = AUTO_FORK_COPY_ROWS,
                       max_lines: int = AUTO_FORK_MAX_PHYSICAL_LINES) -> ClaudeFork | None:
    """Bounded prefix shared by capture and launch. None means wait for the first message."""
    parent_sid = msg_uuid = problem = ""
    native_sid = None
    with tpath.open("rb") as fh:
        size = os.fstat(fh.fileno()).st_size
        copied = 0
        reached_native = False
        for _ in range(max_lines):
            limit = copy_bytes if parent_sid else prefix_bytes
            remaining = limit - fh.tell()
            if remaining <= 0:
                break
            raw = fh.readline(min(remaining, prefix_bytes))
            if not raw and not parent_sid:
                return None  # Only an early EOF can gain evidence within the probe limits.
            if not raw or (not raw.endswith(b"\n") and fh.tell() < size):
                break
            if not raw.strip():
                continue
            # A native user/assistant row ends the copy even without fork metadata.
            if not parent_sid and not any(token in raw for token in (b'"forkedFrom"', b'"user"', b'"assistant"')):
                continue
            try:
                rec = json.loads(raw)
            except (ValueError, RecursionError):
                if parent_sid:
                    problem = "the copied history is incomplete"
                    break
                continue
            if not isinstance(rec, dict) or rec.get("isSidechain"):
                continue
            if rec.get("type") not in ("user", "assistant", "attachment", "system"):
                continue
            fork = rec.get("forkedFrom")
            if not isinstance(fork, dict):
                if rec.get("type") in ("user", "assistant"):
                    native_sid = rec.get("sessionId")
                    reached_native = True  # The first native message ends the copied block.
                    break
                continue
            copied += 1
            if copied > max_rows:
                problem = "the copied history exceeds the probe limit"
                break
            sid = fork.get("sessionId")
            if (not isinstance(sid, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", sid)
                    or sid == session_id or (parent_sid and sid != parent_sid)):
                problem = "the parent session is missing or ambiguous"
                break
            parent_sid = sid
            uuid = fork.get("messageUuid")
            msg_uuid = uuid.strip() if isinstance(uuid, str) else ""
        if parent_sid and not problem and not reached_native and fh.tell() < size:
            problem = "the copied history exceeds the probe limit"
    return ClaudeFork(parent_sid, msg_uuid, problem, native_sid)


def codex_session_meta(rollout: Any) -> dict[str, Any] | None:
    """The first record of a Codex session file when it is its
    ``session_meta``; None when the file cannot be read."""
    try:
        with open(rollout, encoding="utf-8", errors="replace") as fh:
            rec = json.loads(fh.readline() or "null")
    except (OSError, ValueError):
        return None
    return rec if isinstance(rec, dict) and rec.get("type") == "session_meta" else None


def claude_helper_kind(entrypoint: Any) -> str:
    """"claude-print" for a Claude Code run that is no interactive chat
    (``claude -p``, a program on the Agent SDK), else ""."""
    return "claude-print" if str(entrypoint or "").startswith("sdk") else ""


def process_args(pid: int) -> list[str]:
    """The command line ``pid`` was started with; [] when it cannot be read
    (Windows, a process gone). Linux reads /proc; elsewhere one ``ps`` call,
    split at spaces (enough for the flags read here)."""
    try:
        if os.name == "nt" or pid <= 1:
            return []
        if os.path.isdir(f"/proc/{pid}"):
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                return [a.decode("utf-8", "replace") for a in f.read().split(b"\0") if a]
        if _has_procfs():
            return []
        import subprocess
        got = subprocess.run(["ps", "-o", "args=", "-p", str(pid)], capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=PROCESS_LOOKUP_TIMEOUT_S)
        return got.stdout.split()
    except (OSError, ValueError, Exception):  # noqa: BLE001 — unknown is no helper
        return []


def codex_daemon_above(pids: list[int] | None = None, args_of: Any = None) -> bool:
    """This hook runs under Codex's shared app-server daemon (``codex
    app-server … --managed-daemon``, Codex 0.170): the daemon runs the hooks
    of every Codex chat and keeps the environment of the terminal it was
    started from, so its SP_TERMINAL names no chat's terminal. ``pids``: the
    hook's ancestors (read when not given)."""
    read = args_of or process_args
    for pid in ancestors() if pids is None else pids:
        argv = read(pid)
        name = os.path.basename(str(argv[0]).replace("\\", "/")).lower() if argv else ""
        if name.startswith("codex") and "app-server" in argv[1:] and "--managed-daemon" in argv[1:]:
            return True
    return False


#: Cursor's CLI is ``cursor-agent`` (also linked as ``agent``), a Node
#: program under ``~/.local/share/cursor-agent``; ``-p`` / ``--print`` is its
#: non-interactive mode, the one a script or another agent runs.
_CURSOR_CLI = "cursor-agent"
_PRINT_FLAGS = ("-p", "--print")


def cursor_print_run(argv: list[str]) -> bool:
    """A command line that is Cursor's CLI in print mode: some word of it
    names cursor-agent (the launcher, or the Node script it runs) and a
    word after it is -p or --print."""
    for i, word in enumerate(argv):
        if _CURSOR_CLI in word.replace("\\", "/").lower():
            return any(a in _PRINT_FLAGS or a.startswith("--print=") for a in argv[i + 1:])
    return False


def cursor_helper_kind(pids: list[int] | None = None, args_of: Any = None) -> str:
    """"cursor-print" for a Cursor chat that is a ``cursor-agent -p`` run
    (a script's, another agent's), else "". Cursor's hook events say
    nothing of it (https://cursor.com/docs/agent/hooks: no field, no
    variable), so the hook's ancestors are read: the CLI that started it
    has the flag on its command line; the editor never does. ``pids``: the
    ancestors, nearest first (read when not given)."""
    read = args_of or process_args
    for pid in ancestors() if pids is None else pids:
        if cursor_print_run(read(pid)):
            return "cursor-print"
    return ""


def claude_entrypoint(transcript: Any, max_lines: int = 40) -> str:
    """The ``entrypoint`` a Claude Code transcript names in its first lines
    ("" when none does, or it cannot be read)."""
    try:
        with open(transcript, encoding="utf-8", errors="replace") as fh:
            for i, raw in enumerate(fh):
                if i >= max_lines:
                    break
                if '"entrypoint"' not in raw:
                    continue
                try:
                    rec = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(rec, dict) and rec.get("entrypoint"):
                    return str(rec["entrypoint"])
    except OSError:
        pass
    return ""


def _uuid7_epoch(value: str) -> float | None:
    """When a UUIDv7 (Codex's thread ids) was made, from its first 48 bits."""
    hexa = (value or "").replace("-", "")
    if len(hexa) != 32 or hexa[12:13] != "7":
        return None
    try:
        return int(hexa[:12], 16) / 1000
    except ValueError:
        return None


def _same_session(tool: str, a: str, b: str) -> bool:
    return bool(a) and bool(b) and session_key(tool, a) == session_key(tool, b)


def _pid_of(env: Any) -> int:
    try:
        pid = int(str(env.get("CLAUDE_PID") or "0"))
    except ValueError:
        return 0
    return pid if pid > 1 else 0


def _crumb_parent(data_root: Any, own_pid: int, pids: list[int]) -> tuple[str, float | None]:
    """The chat whose tool process is the nearest of ``pids`` (this hook's
    ancestors, nearest first): its breadcrumb names that process and when it
    started, and the process now there started then (a number used again by
    another process is no match). ("", None) when none is, or two chats
    claim the process."""
    base = Path(data_root) / ".sessions"
    try:
        crumbs = list(base.glob("*/*.json")) if base.is_dir() else []
    except OSError:
        return "", None
    by_pid: dict[int, list[dict[str, Any]]] = {}
    for p in crumbs:
        try:
            c = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(c, dict):
            continue
        pid = c.get("tool_pid")
        if isinstance(pid, int) and not isinstance(pid, bool) and pid > 1 and pid != own_pid:
            by_pid.setdefault(pid, []).append(c)
    for pid in pids:
        if pid == own_pid or pid not in by_pid:
            continue
        started = process_started(pid)
        if started is None:
            return "", None
        same = {str(c.get("agent_id") or "") for c in by_pid[pid]
                if isinstance(c.get("tool_started"), (int, float)) and not isinstance(c.get("tool_started"), bool)
                and abs(float(c["tool_started"]) - started) < 2}
        same.discard("")
        return (same.pop(), started) if len(same) == 1 else ("", None)
    return "", None


def helper_parent(tool: str, own_session: str, env: Any = None, data_root: Any = None,
                  pids: list[int] | None = None) -> str:
    """The agent id of the chat that started this helper, from the
    environment its hook inherited (see the section's note); "" when it is
    not known, or two candidates cannot be ordered. ``tool``: the helper's
    own tool; ``own_session``: its own session id (a variable that names it
    is no parent); ``pids``: the hook's ancestors (read when not given)."""
    env = os.environ if env is None else env
    cands: list[tuple[str, float | None]] = []
    codex_thread = str(env.get("CODEX_THREAD_ID") or "")
    if codex_thread and not (tool == "codex" and _same_session("codex", codex_thread, own_session)):
        cands.append(("codex-" + session_key("codex", codex_thread), _uuid7_epoch(codex_thread)))
    claude_session = str(env.get("CLAUDE_CODE_SESSION_ID") or "")
    own_claude = tool == "claude-code" and _same_session("claude-code", claude_session, own_session)
    if claude_session and not own_claude:
        pid = _pid_of(env)
        cands.append(("cc-" + session_key("claude-code", claude_session), process_started(pid) if pid else None))
    elif tool == "claude-code" and data_root is not None:
        # A claude -p inside a Claude Code chat: the variable names itself.
        found, started = _crumb_parent(data_root, _pid_of(env), ancestors() if pids is None else pids)
        if found:
            cands.append((found, started))
    if not cands:
        return ""
    if len(cands) == 1:
        return cands[0][0]
    if any(t is None for _, t in cands):
        return ""
    return max(cands, key=lambda c: c[1] or 0.0)[0]


def tool_process(env: Any = None) -> tuple[int, float | None]:
    """(pid, start time) of the Claude Code process a hook runs under
    (CLAUDE_PID): the breadcrumb keeps them, and a ``claude -p`` started by
    that chat finds its parent by them. (0, None) elsewhere."""
    pid = _pid_of(os.environ if env is None else env)
    return (pid, process_started(pid)) if pid else (0, None)


def helper_of_clean(agent_id: str, parent: str) -> str:
    """A parent that is the chat itself is none."""
    return "" if not parent or parent == agent_id else parent


# ---------------------------------------------------------------------------
# Usage: tokens per API message, plan limits (the Usage page, #usage)
# ---------------------------------------------------------------------------
#
# One meaning in every tool. ``new`` = input read for the first time + input
# written to cache; ``output`` = the reply's tokens, thinking inside it;
# ``cache`` = input read again from cache. Each tool counts its own way:
# Claude Code's input_tokens leaves the cache out; Codex's input_tokens holds
# the cached part (new = input − cached); OpenCode's output leaves its
# reasoning out (output = output + reasoning). The lines are written to
# ``chats/<agent>/usage.jsonl`` by the hook, and by sessionimport for a chat
# read from the tool's log afterwards.
#
# A line read from a log carries ``_t``, its time as epoch seconds (UTC, from
# the log's own timestamp: a local wall-clock string repeats an hour when the
# clocks go back), and a helper's line ``tool_use``, the Agent call that
# started it. Neither is written: assign_turns uses them and drops them.

#: The Claude Code tools that start a helper agent.
HELPER_TOOLS = frozenset({"Agent", "Task"})
#: A limits line is appended when a value changed, or the last one of the
#: tool is older than this.
LIMITS_REFRESH_S = 300
#: A session file of the status line older than this is removed.
SESSION_FILE_DAYS = 7
#: The prompts meta.json keeps (``turns``): [turn, started epoch, quiet].
TURN_HISTORY = 500
#: What a prompt and a Stop write into a chat's meta.json about the turn itself. None of it says who the
#: chat is, whose it is or which tab it runs in: a reader of those (agentops/mirrors.py) passes a change of
#: these over. A field that is not here is looked into, so a new one is safe to leave out, and costs a look.
META_TURN_FIELDS = frozenset({
    "architecture_notified", "base_head", "capture_stamps", "capture_warnings", "chat_bytes", "chat_title",
    "codex_read_t", "codex_stop_pairs", "codex_turn_ids", "continued_fp", "files_notified", "helper_turns",
    "identity_told", "inflight_prompt", "last_active", "last_answer_at", "last_ping_turn", "last_stop", "last_task",
    "membership_seen", "message_count", "no_task_looked", "no_task_told", "pending_chat_gap", "pending_claude_pos", "pending_codex_pos",
    "pending_dirty", "pending_operator", "pending_ping", "pending_quiet", "pending_session_ref", "pending_started",
    "pending_turn", "pending_user_text", "publish_recent", "spooled_finishing", "spooled_keys", "standup_asked",
    "synthetic_closes", "tasks_seen", "titles_told", "transcript_pos", "turns", "unanswered_pos",
    "unsigned_commits", "unsigned_sure", "usage_compacts", "usage_deferred", "usage_from", "usage_from_t",
    "usage_line_turn", "usage_warned", "where_told", "where_told_complete",
})
#: What is written before a chat's first prompt by more than this is earlier
#: history copied into the transcript (a resumed or branched session).
HISTORY_SLACK_S = 60


def _n(value: Any) -> int:
    """A token count as a whole number ≥ 0; anything else (text, a bool,
    NaN, an infinity such as ``1e999`` in the log) is 0."""
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float) and math.isfinite(value):
        return max(0, int(value))
    return 0


def _pct(value: Any) -> float | None:
    """A percentage as a finite float; None when it is none."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    v = float(value)
    return v if math.isfinite(v) else None


def pct_whole(percent: Any) -> int | None:
    """A percentage (62.5) as a whole one by the Usage page's one rule
    (usagelib._pct): the nearest, a tie down — 62.5 is 62, 62.51 is 63.
    None when it is no finite number."""
    f = _pct(percent)
    if f is None:
        return None
    if f <= 0:
        return 0
    v = round(f, 6)          # float noise off: 0.699 * 100 is 69.9, not 69.899…
    whole = math.floor(v)
    return whole + 1 if v - whole > 0.5 else whole


def epoch_of(ts: Any) -> float | None:
    """A log's timestamp (ISO with ``Z`` or an offset; a naive one is local
    time) as epoch seconds; None when it is none."""
    if not isinstance(ts, str) or not ts:
        return None
    try:
        return parse_iso_z(ts).timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def _fixed_now() -> datetime | None:
    """``SP_NOW`` as given (naive: local time; with an offset: that instant)."""
    fixed = os.environ.get("SP_NOW", "").strip()
    if not fixed:
        return None
    try:
        return parse_iso_z(fixed)
    except ValueError:
        return None


def now_dt() -> datetime:
    """The local time now, as a naive datetime. ``SP_NOW`` (a local ISO time,
    ``2026-11-01T14:48:00``, or one with an offset) fixes it: a test switch,
    read the same way by the server (usagelib.now)."""
    d = _fixed_now()
    if d is None:
        return datetime.now()
    return d.astimezone().replace(tzinfo=None) if d.tzinfo is not None else d


def now_epoch() -> float:
    """The time now as epoch seconds (``SP_NOW`` honoured; give it an offset
    inside the hour the clocks go back, where local time says two instants)."""
    d = _fixed_now()
    return d.timestamp() if d is not None else time.time()


#: The reasoning efforts the tools name (Claude Code's /effort, Codex's
#: model_reasoning_effort, an OpenCode variant of these names). Anything else
#: (an OpenCode variant named otherwise, "default") is no effort: "".
EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"})


def effort_of(value: Any) -> str:
    """A reasoning effort as usage.jsonl keeps it: one of EFFORTS, else ""."""
    v = str(value or "").strip().lower()
    return v if v in EFFORTS else ""


def _usage_line(*, at: str, id: str, tool: str, model: str, new: int, cache_write: int, cache: int,
                output: int, thinking: int, ttl: str = "", helper: str = "", effort: str = "",
                limit: dict[str, float] | None = None, t: float | None = None) -> dict[str, Any]:
    """One line of usage.jsonl, its keys in one order (``turn`` is put in
    front by assign_turns, ``compacted`` at the end). ``effort``: the
    reasoning effort the reply ran with, "" when the log does not say."""
    line: dict[str, Any] = {"at": at, "id": id, "tool": tool, "model": model, "new": new,
                            "cache_write": cache_write, "cache": cache, "output": output,
                            "thinking": thinking, "ttl": ttl, "helper": helper, "effort": effort_of(effort)}
    if limit:
        line["limit"] = limit
    line["_t"] = t
    return line


def compact_boundary(rec: dict, raw: bytes, offset: int) -> tuple[str, float] | None:
    """Stable key shared by the Stop segment reader and the prompt tail."""
    if not (is_compact(rec) or rec.get("subtype") == "compact_boundary"):
        return None
    at = epoch_of(rec.get("timestamp"))
    message = rec.get("message")
    uid = str(rec.get("uuid") or (message.get("id") if isinstance(message, dict) else "") or "").strip()
    key = f"uuid:{uid}" if uid else f"off:{offset}:{hashlib.sha256(raw).hexdigest()}"
    return key, float(at) if at is not None else now_epoch()


def is_compact(rec: dict[str, Any]) -> bool:
    """A Claude Code record that marks a compaction of the context: the
    boundary record, or the summary that follows it."""
    return (rec.get("type") == "system" and rec.get("subtype") == "compact_boundary") \
        or bool(rec.get("isCompactSummary"))


def usage_line_claude(rec: dict[str, Any], session_id: str = "", helper: str = "") -> dict[str, Any] | None:
    """The usage of one Claude Code transcript record, or None when it has
    none to count: not an API reply, a ``<synthetic>`` record Claude Code
    makes itself, or a record copied from another session (a resumed or
    branched chat copies the old history with ``forkedFrom``; a record of
    another ``sessionId``). The top-level numbers only: ``iterations`` is
    the same request again. A helper's record (``helper``: read from its own
    transcript; ``isSidechain`` in the main one) names the helper: its
    ``agentId``, else ``helper``, else "sidechain"."""
    if rec.get("type") != "assistant" or "forkedFrom" in rec:
        return None
    if session_id and rec.get("sessionId") and str(rec.get("sessionId")) != session_id:
        return None
    msg = rec.get("message")
    if not isinstance(msg, dict) or not isinstance(msg.get("usage"), dict):
        return None
    model = str(msg.get("model") or "")
    if model == "<synthetic>":
        return None
    key = str(msg.get("id") or rec.get("requestId") or "")
    if not key:
        return None
    u = msg["usage"]
    written = _n(u.get("cache_creation_input_tokens"))
    split = u.get("cache_creation") if isinstance(u.get("cache_creation"), dict) else {}
    ttl = "1h" if _n(split.get("ephemeral_1h_input_tokens")) else "5m" if _n(split.get("ephemeral_5m_input_tokens")) else ""
    details = u.get("output_tokens_details") if isinstance(u.get("output_tokens_details"), dict) else {}
    who = str(rec.get("agentId") or helper) if helper else \
        (str(rec.get("agentId") or "sidechain") if rec.get("isSidechain") else "")
    ts = rec.get("timestamp") or ""
    return _usage_line(
        at=local_iso(ts), id=key, tool="claude-code", model=model,
        new=_n(u.get("input_tokens")) + written, cache_write=written,
        cache=_n(u.get("cache_read_input_tokens")), output=_n(u.get("output_tokens")),
        thinking=_n(details.get("thinking_tokens")), ttl=ttl, helper=who, t=epoch_of(ts),
        # The record's own effort (Claude Code 2.1.322 writes it on every
        # assistant record of a model that has one; /effort changes it).
        effort=rec.get("effort") or "",
    )


def usage_records_claude(records: Any, session_id: str = "", helper: str = "") -> list[dict[str, Any]]:
    """The usage lines of Claude Code transcript records: one per API message.
    Claude Code writes a record per content block (thinking, text, tool use)
    and copies the message's usage into each; ``output_tokens`` may grow
    from one to the next, so the last record of a message wins. In the order
    the messages first appear. A record that cannot be read is skipped."""
    out: dict[str, dict[str, Any]] = {}
    for rec in records:
        if not isinstance(rec, dict):
            continue
        try:
            line = usage_line_claude(rec, session_id, helper)
        except Exception:  # noqa: BLE001 — one bad record never stops the batch
            continue
        if line is not None:
            out[line["id"]] = line   # a dict keeps the first position, the last value
    return list(out.values())


def helper_starts(rec: dict[str, Any]) -> list[str]:
    """The ids of the Agent (Task) calls in one Claude Code record: a helper
    agent's meta file names the call that started it (``toolUseId``)."""
    content = (rec.get("message") or {}).get("content") if isinstance(rec.get("message"), dict) else None
    if rec.get("type") != "assistant" or not isinstance(content, list):
        return []
    return [str(p.get("id")) for p in content
            if isinstance(p, dict) and p.get("type") == "tool_use" and p.get("name") in HELPER_TOOLS and p.get("id")]


def assign_turns(lines: list[dict[str, Any]], turns: Any, *, calls: dict[str, int] | None = None,
                 starts: dict[str, Any] | None = None, compacts: list[float] | None = None,
                 cutoff: float | None = None, default: int = 0) -> tuple[list[dict[str, Any]], list[float]]:
    """Give each usage line its chat turn: the one rule of the hook and of
    the import (sessionimport), so the two write the same usage.jsonl.

    ``turns``: [[turn, started epoch, quiet], …] in order — the hook's
    history from meta.json, or the import's human prompts. A line goes to
    the last turn begun at or before its time that is not quiet (a #usage
    the hook answered never gets tokens); a line from before the first turn
    goes to the first one. A line with no time goes to ``default``.

    A helper's line goes to the turn of the Agent call that started it
    (``tool_use``): ``calls`` {call: turn} is what earlier reads resolved
    (the hook keeps it in meta.json) and is updated in place with ``starts``
    {call: {"t": epoch, "parent": call}} — a call is given the turn of its
    time, or, made inside a helper (``parent``), that helper's turn. A
    helper whose call is unknown goes by its own time.

    ``cutoff``: lines written before it (epoch) are earlier history copied
    in, not this chat's: dropped (a helper's only when its call is unknown;
    a call made before it is not known).
    ``compacts``: times of compaction boundaries; the first main line at or
    after each is marked ``compacted``. Answers (the lines, the boundaries
    no line came after yet)."""
    open_turns: list[tuple[float, int]] = []
    for item in turns if isinstance(turns, list) else []:
        try:
            n, start, quiet = int(item[0]), item[1], bool(item[2]) if len(item) > 2 else False
        except (TypeError, ValueError, IndexError):
            continue
        if not quiet and isinstance(start, (int, float)) and math.isfinite(start):
            open_turns.append((float(start), n))
    open_turns.sort()
    begins = [s for s, _ in open_turns]

    def turn_at(t: Any) -> int:
        if not isinstance(t, (int, float)) or not open_turns:
            return default or (open_turns[-1][1] if open_turns else 0)
        i = bisect.bisect_right(begins, t) - 1
        return open_turns[max(0, i)][1]

    known = calls if calls is not None else {}
    waiting = {}
    for call, s in (starts or {}).items():
        if call in known:
            continue
        if isinstance(s, dict):
            t, parent = s.get("t"), str(s.get("parent") or "")
        else:
            t, parent = (s if isinstance(s, (int, float)) else epoch_of(s)), ""
        if cutoff is not None and isinstance(t, (int, float)) and t < cutoff:
            continue          # a call in the history copied in (or made inside its helpers): not this chat's
        waiting[str(call)] = (t, parent)
    for _ in range(8):     # a helper's call inside a helper inside a helper …
        progressed = False
        for call, (t, parent) in list(waiting.items()):
            if parent and parent not in known and parent in waiting:
                continue
            known[call] = known[parent] if parent and parent in known else turn_at(t)
            del waiting[call]
            progressed = True
        if not waiting or not progressed:
            break
    for call, (t, _parent) in waiting.items():
        known[call] = turn_at(t)

    out: list[dict[str, Any]] = []
    for ln in lines:
        t = ln.get("_t")
        call = str(ln.get("tool_use") or "")
        if ln.get("helper") and call and call in known:
            n = known[call]
        else:
            if cutoff is not None and isinstance(t, (int, float)) and t < cutoff:
                continue
            n = turn_at(t)
        if n < 1:
            continue
        out.append({"turn": int(n), **{k: v for k, v in ln.items() if k not in ("_t", "tool_use", "turn")},
                    "_t": t})
    left: list[float] = []
    for b in sorted(c for c in compacts or [] if isinstance(c, (int, float))):
        after = [x for x in out if not x.get("helper") and isinstance(x["_t"], (int, float)) and x["_t"] >= b]
        if after:
            min(after, key=lambda x: x["_t"])["compacted"] = True
        else:
            left.append(b)
    for x in out:
        x.pop("_t", None)
    return out, left


def _codex_limit_pct(rate_limits: Any) -> dict[str, float]:
    """{five_hour, seven_day} used percent from a Codex rate_limits block."""
    windows = codex_windows(rate_limits)
    return {k: float(v["used"]) for k, v in windows.items() if v.get("used") is not None}


def codex_windows(rate_limits: Any) -> dict[str, dict[str, Any]]:
    """A Codex rate_limits block as {five_hour, seven_day}: {used, resets_at}.
    The window is named by its length (300 minutes, 10 080 minutes); without
    one, primary is the 5-hour window and secondary the weekly one."""
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(rate_limits, dict):
        return out
    for pos, default in (("primary", "five_hour"), ("secondary", "seven_day")):
        w = rate_limits.get(pos)
        if not isinstance(w, dict):
            continue
        minutes = w.get("window_minutes")
        name = "five_hour" if minutes == 300 else "seven_day" if minutes == 10080 else default
        out[name] = {"used": _pct(w.get("used_percent")), "resets_at": epoch_local(w.get("resets_at"))}
    return out


def _codex_id(rec: dict[str, Any], info: dict[str, Any]) -> str:
    """A Codex call's key: the thread's running total after it
    (total_token_usage.total_tokens grows with every call), so the same call
    reported again — at a later time, after the next task_started — is one
    line; the event's time when the total is missing."""
    total = info.get("total_token_usage")
    n = total.get("total_tokens") if isinstance(total, dict) else None
    if isinstance(n, int) and not isinstance(n, bool) and n > 0:
        return str(n)
    return str(rec.get("timestamp") or "")


def codex_effort(turn_context: Any) -> str:
    """The reasoning effort a Codex ``turn_context`` payload names: ``effort``,
    else its collaboration mode's ``reasoning_effort``."""
    if not isinstance(turn_context, dict):
        return ""
    mode = turn_context.get("collaboration_mode")
    settings = mode.get("settings") if isinstance(mode, dict) else None
    return effort_of(turn_context.get("effort")
                     or (settings.get("reasoning_effort") if isinstance(settings, dict) else ""))


def usage_records_codex(records: Any, model: str = "",
                        limits_out: list[dict[str, Any]] | None = None, session: str = "",
                        effort: str = "") -> list[dict[str, Any]]:
    """The usage lines of Codex rollout records: one per API call, from the
    ``last_token_usage`` of its ``token_count`` event (``total_token_usage``
    grows over the thread and is not summed). A call reported again keeps
    its first report (its time decides its turn). The model and the effort
    are the last ``turn_context``'s. ``limits_out`` receives the last limits
    line seen."""
    out: dict[str, dict[str, Any]] = {}
    for rec in records:
        if not isinstance(rec, dict):
            continue
        pl = rec.get("payload")
        if not isinstance(pl, dict):
            continue
        if rec.get("type") == "turn_context":
            model = str(pl.get("model") or model)
            effort = codex_effort(pl)
            continue
        if rec.get("type") != "event_msg" or pl.get("type") != "token_count":
            continue
        try:
            at = local_iso(rec.get("timestamp") or "")
            if limits_out is not None and isinstance(pl.get("rate_limits"), dict):
                reading = limits_line_codex(pl["rate_limits"], at, model, session=session)
                if "five_hour" in reading or "seven_day" in reading:   # an empty block keeps the last reading
                    limits_out[:] = [reading]
            info = pl.get("info")
            if not isinstance(info, dict) or not isinstance(info.get("last_token_usage"), dict):
                continue
            key = _codex_id(rec, info)
            if not key or key in out:
                continue
            u = info["last_token_usage"]
            cached = _n(u.get("cached_input_tokens"))
            written = _n(u.get("cache_write_input_tokens"))
            out[key] = _usage_line(
                at=at, id=key, tool="codex", model=model,
                new=max(0, _n(u.get("input_tokens")) - cached) + written, cache_write=written, cache=cached,
                output=_n(u.get("output_tokens")), thinking=_n(u.get("reasoning_output_tokens")),
                effort=effort, limit=_codex_limit_pct(pl.get("rate_limits")) or None, t=epoch_of(rec.get("timestamp")),
            )
        except Exception:  # noqa: BLE001 — one bad record never stops the batch
            continue
    return list(out.values())


def codex_turn_usage(rollout: Path, turn_id: str = "", back: int = 0,
                     since: float | None = None) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """(usage lines, the last limits line) of a Codex session file: the turn
    ``turn_id`` names (the last one when it names none, or one the file does
    not have), from its ``task_started`` to the next; with ``back``, that
    many turns before it too. With ``since`` (epoch), instead every call
    written after that time, of any turn: a call the previous read came too
    early for is kept now. ([], None) when the file cannot be read."""
    model = effort = ""
    # (turn id, model at its start, records, effort at its start)
    turns: list[tuple[str, str, list[dict[str, Any]], str]] = []
    try:
        with open(rollout, encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                try:
                    rec = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                pl = rec.get("payload")
                if rec.get("type") == "event_msg" and isinstance(pl, dict) and pl.get("type") == "task_started":
                    turns.append((str(pl.get("turn_id") or ""), model, [], effort))
                    continue
                if rec.get("type") == "turn_context" and isinstance(pl, dict):
                    model = str(pl.get("model") or model)
                    effort = codex_effort(pl)
                if turns:
                    turns[-1][2].append(rec)
    except OSError:
        return [], None
    if not turns:
        return [], None
    limits: list[dict[str, Any]] = []
    # The thread's id from the file's name; its last 8 characters, as in
    # the chat's agent id (Codex's ids begin with the time).
    named = re.match(r"rollout-\d{4}-\d\d-\d\dT\d\d-\d\d-\d\d-(.+)\.jsonl$", Path(rollout).name)
    session = session_key("codex", named.group(1)) if named else ""
    if since is not None:
        every = [r for _id, _m, recs, _e in turns for r in recs]
        # From the mark itself: a call written later with the same time is
        # read too (the ones kept already are skipped by id).
        lines = [x for x in usage_records_codex(every, turns[0][1], limits, session, turns[0][3])
                 if isinstance(x["_t"], (int, float)) and x["_t"] >= since]
        return lines, (limits[0] if limits else None)
    at = next((i for i in range(len(turns) - 1, -1, -1) if turns[i][0] == turn_id), None) if turn_id else None
    if at is None:
        at = len(turns) - 1
    picked = turns[max(0, at - back):at + 1]
    recs = [r for _id, _m, rs, _e in picked for r in rs]
    return usage_records_codex(recs, picked[0][1], limits, session, picked[0][3]), (limits[0] if limits else None)


def usage_records_opencode(messages: Any) -> list[dict[str, Any]]:
    """Usage lines from the OpenCode plugin's message tokens: [{id, at (epoch
    ms), model, input, output, reasoning, cache_read, cache_write, helper,
    variant}].
    OpenCode counts reasoning beside output (total = input + output +
    reasoning + cache), so here it is added to output, where the other tools
    count it. A message that cannot be read is skipped."""
    out: dict[str, dict[str, Any]] = {}
    for m in messages if isinstance(messages, list) else []:
        if not isinstance(m, dict) or not m.get("id"):
            continue
        try:
            at = m.get("at")
            t = float(at) / 1000 if isinstance(at, (int, float)) and not isinstance(at, bool) \
                and math.isfinite(at) and at > 0 else None
            try:
                when = datetime.fromtimestamp(t).strftime("%Y-%m-%dT%H:%M:%S") if t is not None else ""
            except (OverflowError, OSError, ValueError):
                when, t = "", None
            written = _n(m.get("cache_write"))
            reasoning = _n(m.get("reasoning"))
            out[str(m["id"])] = _usage_line(
                at=when, id=str(m["id"]), tool="opencode", model=str(m.get("model") or ""),
                new=_n(m.get("input")) + written, cache_write=written, cache=_n(m.get("cache_read")),
                output=_n(m.get("output")) + reasoning, thinking=reasoning, helper=str(m.get("helper") or ""),
                # The reply's reasoning variant (`--variant high`): an effort
                # only when it is named as one (EFFORTS).
                effort=m.get("variant") or "", t=t,
            )
        except Exception:  # noqa: BLE001 — one bad message never stops the batch
            continue
    return list(out.values())


_SAME_KEYS = ("model", "new", "cache_write", "cache", "output", "thinking", "ttl", "helper", "compacted")


def _known_usage(path: Path, whole: bool) -> dict[str, dict[str, Any]]:
    """{id: its last line} of usage.jsonl: the end of the file, or with
    ``whole`` every line (read once, line by line)."""
    known: dict[str, dict[str, Any]] = {}

    def take(raw: str) -> None:
        try:
            rec = json.loads(raw)
        except ValueError:
            return
        if isinstance(rec, dict) and rec.get("id"):
            known[str(rec["id"])] = rec

    if whole:
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                for raw in fh:
                    take(raw)
        except OSError:
            pass
    else:
        for raw in tail_lines(path):
            take(raw)
    return known


def _codex_same(line: dict[str, Any]) -> tuple:
    return (line.get("at"), line.get("new"), line.get("cache"), line.get("output"), line.get("thinking"))


def usage_append(path: Any, lines: list[dict[str, Any]], whole: bool = False) -> list[dict[str, Any]]:
    """Append usage lines to ``path`` (usage.jsonl), skipping ids the file
    already holds with the same numbers: a retried Stop, or a transcript
    read again, hands the same records again. The look and the append are
    one step under the file's lock. Known ids are looked for in the end of
    the file; with ``whole`` (a log read again from its start) in all of it.

    A known id with other numbers (a later content block of the message,
    with more output) is appended again, under its first turn: the server
    reads the last line of an id (last wins), so nothing is rewritten. One
    whose output is smaller is an older copy and is skipped. Answers the
    lines written."""
    if not lines:
        return []
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with locked(p) as held:
        known = _known_usage(p, whole or False)
        # A Codex call kept before its key was the running total (an older
        # hook keyed it by the event's time): the same call by its numbers.
        legacy = {_codex_same(x) for k, x in known.items() if x.get("tool") == "codex" and not k.isdigit()}
        fresh: list[dict[str, Any]] = []
        for line in lines:
            key = str(line.get("id") or "")
            if not key:
                continue
            if legacy and line.get("tool") == "codex" and key.isdigit() and _codex_same(line) in legacy:
                continue
            old = known.get(key)
            if old is not None:
                if all(old.get(k) == line.get(k) for k in _SAME_KEYS if k != "compacted") \
                        and (bool(old.get("compacted")) or not line.get("compacted")):
                    continue
                if _n(line.get("output")) < _n(old.get("output")):
                    continue
                line = {**line, "turn": old.get("turn", line.get("turn"))}
                if old.get("compacted"):
                    line["compacted"] = True
            known[key] = line
            fresh.append(line)
        if fresh:
            _append_bytes(p, "".join(json.dumps(x, ensure_ascii=False) + "\n" for x in fresh), lock_held=held)
    return fresh


def epoch_local(value: Any) -> str:
    """Epoch seconds as local, naive ``YYYY-MM-DDTHH:MM:SS`` ("" if none)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        return ""
    try:
        return datetime.fromtimestamp(float(value)).strftime("%Y-%m-%dT%H:%M:%S")
    except (OverflowError, OSError, ValueError):
        return ""


def config_key(folder: Any) -> str:
    """Which account a limits reading belongs to: 12 hex characters of the
    tool's config folder (its real path; ``~`` expanded). Claude Code keeps
    one sign-in per config folder (``CLAUDE_CONFIG_DIR``), Codex per
    ``CODEX_HOME``; the folder is not written, only its key."""
    try:
        text = os.path.realpath(os.path.expanduser(str(folder)))
    except (OSError, ValueError):
        text = str(folder)
    return hashlib.sha1(text.encode("utf-8", errors="replace")).hexdigest()[:12]


def claude_config_dir() -> Path:
    """Claude Code's config folder: $CLAUDE_CONFIG_DIR, else ~/.claude."""
    return Path(os.environ["CLAUDE_CONFIG_DIR"]) if os.environ.get("CLAUDE_CONFIG_DIR") else Path.home() / ".claude"


def _short_session(session: Any) -> str:
    """A session id's first 8 characters, kept with a limits line to tell
    readings apart when something looks wrong (not to find the chat)."""
    return re.sub(r"[^0-9A-Za-z_-]", "", str(session or ""))[:8]


def limits_line_claude(rate_limits: Any, at: str, account: str = "", model: str = "",
                       session: str = "") -> dict[str, Any] | None:
    """A limits line from the Claude Code status line's ``rate_limits``
    ({five_hour, seven_day}: {used_percentage, resets_at epoch seconds});
    a window Claude Code left out is left out. None without either.
    The limits are the account's: the line names it (``account``, the
    config folder's key) and, as data, the status line's model id and the
    session it came from (its first 8 characters)."""
    if not isinstance(rate_limits, dict):
        return None
    line: dict[str, Any] = {"at": at, "tool": "claude-code", "account": str(account or ""),
                            "model": str(model or ""), "session": _short_session(session)}
    for name in ("five_hour", "seven_day"):
        w = rate_limits.get(name)
        if not isinstance(w, dict):
            continue
        used = _pct(w.get("used_percentage"))
        if used is None:
            continue
        line[name] = {"used": used, "resets_at": epoch_local(w.get("resets_at"))}
    if "five_hour" not in line and "seven_day" not in line:
        return None
    line["source"] = "statusline"
    return line


def limits_line_codex(rate_limits: Any, at: str, model: str = "", account: str | None = None,
                      session: str = "") -> dict[str, Any]:
    """A limits line from a Codex token_count event's ``rate_limits``: the
    account is CODEX_HOME's key (``account`` None: this process's); the
    model, the rollout's at that moment, is data (the series is the
    account's, limits_series_key)."""
    line: dict[str, Any] = {"at": at, "tool": "codex",
                            "account": config_key(codex_home()) if account is None else str(account),
                            "model": str(model or ""), "session": _short_session(session)}
    for name, w in codex_windows(rate_limits).items():
        if w.get("used") is not None:
            line[name] = w
    if isinstance(rate_limits, dict) and rate_limits.get("plan_type"):
        line["plan"] = str(rate_limits["plan_type"])
    line["source"] = "rollout"
    return line


def limits_series_key(rec: dict[str, Any]) -> tuple[str, str]:
    """(tool, account) of a limits line: the readings that are one series.
    The limits are the account's (two chats on two models read the same
    numbers); ``model`` and ``session`` are kept on the line as data. A
    line written before readings named the account has ""."""
    return (str(rec.get("tool") or ""), str(rec.get("account") or ""))


#: The tool whose readings come from a status line: an idle session's line
#: sends its last reading again, so a reading counts from when its session
#: first showed it (``seen``), and the newest such reading holds — a lower
#: one too, as after a limit reset that came before the stored reset time.
#: Codex's readings keep the rule below (the highest of the newest reset).
LIMITS_NEWEST_TOOL = "claude-code"


def _limit_value(v: Any) -> tuple[float | None, str] | None:
    """(used, resets_at) of a window of a limits line; None without one."""
    if not isinstance(v, dict):
        return None
    return (_finite_or_none(v.get("used")), str(v.get("resets_at") or ""))


def limits_seen_stamp(line: dict[str, Any] | None, prev: Any) -> dict[str, Any]:
    """Stamp a status-line reading with when its session first showed it.
    ``prev``: what the session showed before, ``{window: {used, resets_at,
    seen}}`` (kept in the session's state file). A window that shows the
    same value again is the session's last reading sent again (an idle
    session's status line re-renders it): it keeps the old ``seen``; a new
    value is seen now (the line's ``at``). Every window of the line carries
    its ``seen`` — the inference of limits_own_times is only for lines
    written before the stamp. Returns what the session shows now, to keep
    for the next run."""
    keep: dict[str, Any] = {w: dict(v) for w, v in prev.items() if isinstance(v, dict)} \
        if isinstance(prev, dict) else {}
    if not line:
        return keep
    at = str(line.get("at") or "")
    for w in ("five_hour", "seven_day"):
        v = line.get(w)
        got = _limit_value(v)
        if got is None or not isinstance(v, dict):
            continue
        before = keep.get(w)
        seen = at
        if isinstance(before, dict) and _limit_value(before) == got and str(before.get("seen") or ""):
            seen = min(str(before["seen"]), at)
        v["seen"] = seen
        keep[w] = {"used": got[0], "resets_at": got[1], "seen": seen}
    return keep


def limits_repeat(line: dict[str, Any] | None, prev: Any) -> bool:
    """Whether a status-line reading is its session's repeat, decided from
    the hook's own state for the session (``prev``: its ``limits_seen``),
    never from the log: every window the reading gives shows the value the
    session showed before (an idle session's status line re-rendering its
    last reading). A repeat is never news (limits_append, ``repeat``): only the heartbeat, marked."""
    if not line or not isinstance(prev, dict):
        return False
    given = [w for w in ("five_hour", "seven_day") if _limit_value(line.get(w)) is not None]
    if not given:
        return False
    for w in given:
        before = prev.get(w)
        if not isinstance(before, dict) or not str(before.get("seen") or "") \
                or _limit_value(before) != _limit_value(line.get(w)):
            return False
    return True


def limits_own_times(lines: list[dict[str, Any]]) -> list[dict[str, tuple[str, bool]]]:
    """Per line (in the order given, oldest first), per window, (own time,
    repeat): when the reading was first shown — its ``seen``, else (a line
    written before readings were stamped) the own time of the same
    session's previous line when that showed the same value, else its
    ``at`` — and whether it is that session's repeat: the same own time as
    its session's previous line of that window. usagelib._Limits keeps the
    same rule."""
    last: dict[tuple[str, str], tuple[tuple[float | None, str], str]] = {}
    out: list[dict[str, tuple[str, bool]]] = []
    for rec in lines:
        own: dict[str, tuple[str, bool]] = {}
        at = str(rec.get("at") or "")
        session = str(rec.get("session") or "")
        for w in ("five_hour", "seven_day"):
            v = rec.get(w)
            got = _limit_value(v)
            if got is None or not isinstance(v, dict):
                continue
            before = last.get((session, w)) if session else None
            t = min(str(v.get("seen") or ""), at)
            if not t:
                t = min(before[1], at) if before is not None and before[0] == got else at
            own[w] = (t, before is not None and before[1] == t)
            if session:
                last[(session, w)] = (got, t)
        out.append(own)
    return out


def limits_takes(held: tuple[str, str] | None, own: str, repeat: bool, session: str) -> bool:
    """Whether a Claude Code reading (its own time, whether it is its
    session's repeat, its session) takes the place of the one a window
    holds (``held``: its own time and session), lines taken in arrival
    order. A repeat never displaces another session's line — it only
    refreshes its own session's held one; a first showing takes the place
    of one shown before or in the same second (two values first shown in
    the same second by two sessions: either may show until the next fresh
    reading — the later arrival here)."""
    if held is None:
        return True
    if repeat:
        return held == (own, session)
    return own >= held[0]


def _limits_news(seen: list[dict[str, Any]], line: dict[str, Any]) -> bool:
    """Whether ``line`` tells more than the lines of its series ``seen``
    (oldest first). Claude Code (LIMITS_NEWEST_TOOL): a window first shown
    by its session after the reading the series holds (limits_takes) — the
    same value too, so a late line shown before it cannot win — or in the
    same second with another value; a session's repeat (the same ``seen``
    as its own previous line of that window) is never news, whatever other
    sessions wrote. Codex: a window with a later reset than any written, or
    a higher percentage than the highest written for the same reset; within
    one window its percentage never goes down, so an equal or lower one is
    old news."""
    if str(line.get("tool") or "") == LIMITS_NEWEST_TOOL:
        owns = limits_own_times([*seen, line])
        mine = owns[-1]
        for w in ("five_hour", "seven_day"):
            got = _limit_value(line.get(w))
            if got is None or w not in mine:
                continue
            own, repeat = mine[w]
            if repeat:
                continue
            held: tuple[str, str] | None = None
            value: tuple[float | None, str] | None = None
            for rec, o in zip(seen, owns):
                if w in o and limits_takes(held, o[w][0], o[w][1] or rec.get("repeat") is True,
                                           str(rec.get("session") or "")):
                    held, value = (o[w][0], str(rec.get("session") or "")), _limit_value(rec.get(w))
            if held is None or own > held[0] or (own == held[0] and got != value):
                return True
        return False
    for w in ("five_hour", "seven_day"):
        v = line.get(w)
        if not isinstance(v, dict):
            continue
        resets = str(v.get("resets_at") or "")
        top: float | None = None
        newest = ""
        for rec in seen:
            x = rec.get(w)
            if not isinstance(x, dict):
                continue
            r = str(x.get("resets_at") or "")
            newest = max(newest, r)
            if r == resets and _finite_or_none(x.get("used")) is not None:
                top = max(top if top is not None else -1.0, float(x["used"]))
        if resets > newest:
            return True
        used = _finite_or_none(v.get("used"))
        if resets == newest and used is not None and (top is None or used > top):
            return True
    return False


def _finite_or_none(v: Any) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    try:
        number = float(v)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def limits_history_sizes(root: Path) -> tuple[int, int]:
    """High and low watermarks in bytes; hooks run without the backend package."""
    try:
        settings = json.loads((root / "settings.json").read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        settings = {}
    storage = settings.get("storage", {})
    high = storage.get("limits_high_mb", 36)
    low = storage.get("limits_low_mb", 24)
    if not (type(high) is int and type(low) is int and 1 <= low < high):
        raise ValueError("invalid limits history watermarks")
    return high * 1024**2, low * 1024**2


def _append_limits_reading(path: Path, text: str) -> None:
    """Caller holds the sidecar. Replace at the cap, keeping complete records."""
    try:
        high, low = limits_history_sizes(path.parent.parent)
    except (OSError, ValueError, AttributeError):
        # A temporarily unreadable setting must not discard history.
        _append_bytes(path, text)
        return
    new = text.encode("utf-8")
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        size = 0
    if not size or size + len(new) < high:
        _append_bytes(path, text)
        return
    separator = b"" if _ends_with_newline(path) else b"\n"
    start = max(0, size - max(0, low - len(new) - len(separator)))
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        pending = Path(tmp.name)
    try:
        with path.open("rb") as old, pending.open("wb") as out:
            if start:
                old.seek(start - 1)
                if old.read(1) != b"\n":
                    old.readline()
            if old.tell() < size:
                shutil.copyfileobj(old, out)
                out.write(separator)
            out.write(new)
            out.flush()
            os.fsync(out.fileno())
        journal = _usage_checkpoint()
        if journal is not None:
            journal.discard(path)
        replace_file(pending, path)
    finally:
        pending.unlink(missing_ok=True)


def capture_limits(data_root: Any, line: dict[str, Any] | None) -> None:
    """An unavailable auxiliary history must not interrupt recording the turn."""
    try:
        limits_append(data_root, line)
    except OSError as exc:
        print(f"Could not record plan limits: {exc}", file=sys.stderr)


def limits_append(data_root: Any, line: dict[str, Any] | None, now: float | None = None,
                  repeat: bool = False) -> bool:
    """Append a plan-limits reading to ``<data root>/.usage/limits.jsonl``
    (history kept) for its series — tool and account (limits_series_key) —
    when it tells something new (``_limits_news``: for Claude Code a window
    first shown by its session after the one held, never a repeat; for Codex a window
    reset later than any written, or a percentage higher than the highest
    written for that reset), when the plan changed, or when the series'
    last line is older than LIMITS_REFRESH_S (a heartbeat: the page's "read
    HH:MM" stays fresh). Old news within that time is skipped. The series'
    lines looked at are those in the last 64 KB. ``repeat`` (the status
    line, limits_repeat: its session's own state says it showed this
    reading before) is never news: it goes in only as the heartbeat, marked
    ``"repeat": true`` — the reader never lets such a line compete for the
    value a window holds; it keeps the reading fresh and serves a turn's
    limit. The look and the append are one step under the file's lock.
    Never builds a data root. True when a line was written."""
    if not line or not line.get("tool") or not Path(data_root).is_dir():
        return False
    if "five_hour" not in line and "seven_day" not in line:
        return False
    path = Path(data_root) / ".usage" / "limits.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    key = limits_series_key(line)
    if repeat:
        line = {**line, "repeat": True}
    with locked(path) as held:
        if not held:
            raise TimeoutError("could not acquire limits.jsonl.lock")
        seen: list[dict[str, Any]] = []
        for raw in tail_lines(path, max_bytes=64 * 1024):
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            if isinstance(rec, dict) and limits_series_key(rec) == key:
                seen.append(rec)
        if seen:
            last = seen[-1]
            try:
                age = (now or now_epoch()) - datetime.fromisoformat(str(last.get("at") or "")).timestamp()
            except (ValueError, OverflowError, OSError):
                age = LIMITS_REFRESH_S + 1
            if age < LIMITS_REFRESH_S and last.get("plan") == line.get("plan") \
                    and (repeat or not _limits_news(seen, line)):
                return False
        _append_limits_reading(path, json.dumps(line, ensure_ascii=False) + "\n")
    return True


# ---------------------------------------------------------------------------
# The status line's wrapped command (Setup writes it, statusline.py runs it)
# ---------------------------------------------------------------------------
#
# Setup's status line hides the one the operator had. The command it runs
# after itself is not written into the shell line (quoting it for sh and for
# cmd broke both): it is kept in ``<data root>/.usage/statusline-then/<key>.json``
# — {"command", "from": "local" | "project" | "user", "entry", "folder",
# "user_settings"} — and the line carries ``--then-key <key>``. ``local``: the
# operator's line stood in the same file; its whole entry is kept, and put
# back when the folder is disconnected. ``project`` / ``user``: it stands in
# the project's shared settings or the user's, and is read from there at
# every run, so an edit to it is honoured.

#: The script of Setup's status line.
STATUSLINE_SCRIPT = "statusline.py"


def is_sp_statusline(entry: Any) -> bool:
    """A statusLine Setup wrote."""
    return isinstance(entry, dict) and STATUSLINE_SCRIPT in str(entry.get("command", "")) \
        and "--data-root" in str(entry.get("command", ""))


def folder_key(cwd: str) -> str:
    """The one spelling of a working folder, so the hook that writes a chat's
    breadcrumb and the MCP server that asks for it name one folder alike.
    The tool and the server spelled it apart: ``c:\\x`` against ``C:\\x``
    (Windows), ``/var/…`` against ``/private/var/…`` (macOS), a name in NFD
    against NFC, a trailing separator, a link to the folder. Each was another
    sha1 and a 404 ("no captured session"; round 5)."""
    import unicodedata
    if not cwd:
        return ""
    try:
        real = os.path.realpath(cwd)
    except (OSError, ValueError):
        real = cwd
    return os.path.normcase(unicodedata.normalize("NFC", real))


def folder_digest(cwd: str) -> str:
    """12 hex characters of the folder's one spelling: the breadcrumb's name."""
    return hashlib.sha1(folder_key(cwd).encode("utf-8", errors="replace")).hexdigest()[:12]


def statusline_key(folder: Any) -> str:
    """The name of a folder's side file: 12 hex characters of its path."""
    return hashlib.sha1(str(folder).encode("utf-8")).hexdigest()[:12]


def statusline_then_path(data_root: Any, key: str) -> Path | None:
    """Where the side file of ``key`` is; None for a key that is not one."""
    if not re.fullmatch(r"[0-9a-f]{12}", key or ""):
        return None
    return Path(data_root) / ".usage" / "statusline-then" / f"{key}.json"


def read_statusline_then(data_root: Any, key: str) -> dict[str, Any] | None:
    path = statusline_then_path(data_root, key)
    if path is None:
        return None
    try:
        got = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return got if isinstance(got, dict) else None


def _settings_statusline(path: Any) -> dict[str, Any] | None:
    """The ``statusLine`` entry of a settings file (None when it has none)."""
    try:
        got = json.loads(Path(path).read_text(encoding="utf-8-sig")).get("statusLine")
    except (OSError, ValueError, AttributeError, TypeError):
        return None
    return got if isinstance(got, dict) else None


def statusline_then_command(rec: dict[str, Any] | None) -> str:
    """The command a side file says to run after ours, as it stands now: the
    kept one (``local``), else the project's shared settings', else the
    user's — the first that is not ours. "" for none."""
    if not isinstance(rec, dict):
        return ""
    if rec.get("from") == "local":
        return str(rec.get("command") or "")
    for path in (Path(str(rec["folder"])) / ".claude" / "settings.json" if rec.get("folder") else None,
                 rec.get("user_settings")):
        if not path:
            continue
        entry = _settings_statusline(path)
        if entry is None or is_sp_statusline(entry):
            continue
        command = str(entry.get("command") or "").strip()
        if command:
            return command
    return ""


# ---------------------------------------------------------------------------
# Marks on a message: #pin, #carry, #carry-brief, #fork-later
# ---------------------------------------------------------------------------

#: The four tags that mark one message (the server's marklib.py adopts them
#: into marks.csv, like ``#important``). Longest first in the alternation, so
#: ``#carry-brief`` is never read as ``#carry``; ``(?![\w-])`` keeps
#: ``#carry-on`` and ``#pinned`` out.
MESSAGE_MARK_RE = re.compile(r"(?<![\w#])#(carry-brief|fork-later|carry|pin)(?![\w-])", re.IGNORECASE)
#: Tag → the mark's kind in marks.csv.
MESSAGE_MARK_KINDS: dict[str, str] = {"pin": "pin", "carry": "carry", "carry-brief": "carry-brief",
                                      "fork-later": "fork"}
#: The two levels of a message carried over a compaction: whole (with the
#: reply that followed it), or the brief the agent wrote for it.
CARRY_KINDS: tuple[str, ...] = ("carry", "carry-brief")
#: The file beside a chat that records each time carried messages were
#: given back after a compaction (one JSON line each).
CARRIED_FILE = "carried.jsonl"
#: The ledger of the briefs agents write for #carry-brief messages.
BRIEFS_CSV = "carry_briefs.csv"
MARKS_CSV = "marks.csv"
#: The agent's reply side of a turn, in a mark's target: ``<agent>#<turn>/reply``.
REPLY_SIDE = "reply"
_TARGET_RE = re.compile(r"^(.+)#(\d+)(?:/(reply))?$")


def message_mark_kinds(text: str, *, quote_spans: Sequence[tuple[int, int]] = ()) -> list[str]:
    """The kinds of the message marks an operator's message carries, in
    order, once each; none for a message the tool wrote (NOT_OPERATOR). The
    message is read as the commands read it (quote spans, ``###``, ``#mute``)."""
    if not text or text.lstrip().startswith(NOT_OPERATOR):
        return []
    out: list[str] = []
    for m in MESSAGE_MARK_RE.finditer(command_text(text, quote_spans=quote_spans)):
        kind = MESSAGE_MARK_KINDS[m.group(1).lower()]
        if kind not in out:
            out.append(kind)
    return out


def mark_target(agent_id: str, turn: Any, side: str = "") -> str:
    """A message's name: ``<agent>#<turn>``, the reply ``<agent>#<turn>/reply``."""
    return f"{agent_id}#{int(turn or 0)}" + (f"/{REPLY_SIDE}" if side == REPLY_SIDE else "")


def parse_target(target: str) -> tuple[str, int, str] | None:
    """(agent, turn, side) of a message's name; None when it is none."""
    m = _TARGET_RE.match(str(target or ""))
    return (m.group(1), int(m.group(2)), m.group(3) or "") if m else None


def tag_mark_id(kind: str, target: str, agent_id: str, turn: Any) -> str:
    """The id marklib gives the mark a tag makes (marklib._id): the hook
    names the same mark before the server has adopted it."""
    seed = "|".join(str(p) for p in (kind, target, agent_id, int(turn or 0)))
    return "mk_" + hashlib.sha256(seed.encode()).hexdigest()[:8]


CHAT_PING_SUFFIX = " · ping"
_CHAT_TURN_RE = re.compile(r"^## Turn (\d+) · (\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})")
_CHAT_ESCAPED_RE = re.compile(r"^\\(## Turn \d+ · |\*\*User\*\*: ?|\*\*Agent\*\*: ?)")
_CHAT_USER_RE = re.compile(r"^\*\*User\*\*: ?(.*)")
_CHAT_AGENT_RE = re.compile(r"^\*\*Agent\*\*: ?(.*)")


def ping_turn_numbers(chat_path: Any) -> set[int]:
    """The captured keep-alive turn numbers, independent of their timing stamps."""
    pings: set[int] = set()
    try:
        with Path(chat_path).open(encoding="utf-8", errors="replace", newline="\n") as stream:
            for line in stream:
                if not line.rstrip("\r\n").endswith(CHAT_PING_SUFFIX):
                    continue
                header = _CHAT_TURN_RE.match(line)
                if header is None:
                    continue
                try:
                    datetime.fromisoformat(header.group(2))
                    turn_n = int(header.group(1))
                except ValueError:
                    continue
                pings.add(turn_n)
    except OSError:
        return set()
    return pings


def chat_turns(chat_path: Any, *, strip: bool = True) -> list[tuple[int, str, str, str]]:
    """(turn, at, user, agent) of every turn of a chat.md — the server's
    sessions.parse_chat, read the same way (a test holds the two equal).
    With ``strip=False``, leading horizontal indentation on line 1 is kept."""
    try:
        text = Path(chat_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return parse_chat_text(text, strip=strip)


def parse_chat_text(text: str, *, strip: bool = True) -> list[tuple[int, str, str, str]]:
    """Parse complete turns from a chat or a suffix starting at a turn header."""
    out: list[tuple[int, str, str, str]] = []
    head: tuple[int, str] | None = None
    user: list[str] = []
    agent: list[str] = []
    mode = ""

    def flush() -> None:
        if head is not None:
            u_txt = "\n".join(user).strip() if strip else "\n".join(user).rstrip()
            a_txt = "\n".join(agent).strip() if strip else "\n".join(agent).rstrip()
            out.append((head[0], head[1], u_txt, a_txt))

    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    for line in lines:
        m = _CHAT_TURN_RE.match(line)
        if m:
            try:
                datetime.fromisoformat(m.group(2))
                turn_n = int(m.group(1))
            except ValueError:
                continue
            flush()
            head, user, agent, mode = (turn_n, m.group(2)), [], [], ""
            continue
        if head is None:
            continue
        mu = _CHAT_USER_RE.match(line)
        if mu:
            mode = "user"
            user.append(mu.group(1))
            continue
        ma = _CHAT_AGENT_RE.match(line)
        if ma:
            mode = "agent"
            agent.append(ma.group(1))
            continue
        if _CHAT_ESCAPED_RE.match(line):
            line = line[1:]
        if mode == "user":
            user.append(line)
        elif mode == "agent":
            agent.append(line)
    flush()
    return out


def _csv_rows(path: Path) -> list[dict[str, str]]:
    import csv
    try:
        with open(path, encoding="utf-8-sig", newline="") as fh:
            rd = csv.DictReader(fh)
            rd.fieldnames = [f.strip() for f in rd.fieldnames or []]
            return list(rd)
    except (OSError, csv.Error):
        return []


def briefs_of(data_root: Any, agent_id: str = "") -> dict[str, dict[str, str]]:
    """The newest brief of each carried message (by target), of one chat or all."""
    out: dict[str, dict[str, str]] = {}
    for r in sorted(_csv_rows(Path(data_root) / BRIEFS_CSV), key=lambda r: r.get("written_at") or ""):
        if agent_id and (r.get("agent_id") or "") != agent_id:
            continue
        if (r.get("text") or "").strip():
            out[str(r.get("target") or "")] = r
    return out


def _load_spquotes() -> Any:
    try:
        return load_beside("spquotes")
    except Exception:  # noqa: BLE001 — fail open
        return None


def carry_marks(data_root: Any, agent_id: str, turns: list[tuple[int, str, str, str]] | None = None,
                helper: bool = False, *, chat_folder: Any = None) -> list[dict[str, str]]:
    """The carried messages of one chat in force: the marks in marks.csv
    (one per message, the newest; none unmarked), and, when ``turns`` are
    given, a #carry / #carry-brief tag in a turn the server has not adopted
    yet. A message marked both ways is carried whole. A helper chat's tags
    do nothing (the server reads them the same way)."""
    rows = [r for r in _csv_rows(Path(data_root) / MARKS_CSV)
            if (r.get("kind") or "") in CARRY_KINDS and (r.get("target") or "").startswith(agent_id + "#")]
    known = {str(r.get("id") or "") for r in rows}
    newest: dict[tuple[str, str], dict[str, str]] = {}
    for r in sorted(rows, key=lambda r: r.get("marked_at") or ""):
        newest[(str(r["kind"]), str(r["target"]))] = r
    live = {k: r for k, r in newest.items() if not (r.get("removed_at") or "").strip()}
    sq = None
    spans_map: dict[int, Any] = {}
    if chat_folder is not None and not helper and (Path(chat_folder) / QUOTE_SPANS_FILE).is_file():
        sq = _load_spquotes()
        if sq is not None:
            spans_map = sq.read_quote_detections(Path(chat_folder))
    for n, at, said, _reply in ([] if helper else turns or []):
        turn_spans: tuple[tuple[int, int], ...] = (
            sq.spans_for_text(None, n, said, cache=spans_map)
            if sq is not None and spans_map
            else ()
        )
        for kind in message_mark_kinds(said, quote_spans=turn_spans):
            if kind not in CARRY_KINDS:
                continue
            target = mark_target(agent_id, n)
            mid = tag_mark_id(kind, target, agent_id, n)
            if mid in known or (kind, target) in newest:
                continue
            live[(kind, target)] = {"id": mid, "kind": kind, "target": target, "agent_id": agent_id,
                                    "turn": str(n), "marked_at": at, "source": "tag", "removed_at": ""}
    by_target: dict[str, dict[str, str]] = {}
    for (kind, target), r in live.items():
        if kind == "carry" or target not in by_target:
            by_target[target] = r
    return sorted(by_target.values(), key=lambda r: r.get("marked_at") or "", reverse=True)


def briefs_owed(data_root: Any, agent_id: str) -> list[str]:
    """The #carry-brief messages of this chat whose brief is not written
    (from marks.csv: a tag of this turn the caller adds itself)."""
    have = briefs_of(data_root, agent_id)
    return [str(r["target"]) for r in carry_marks(data_root, agent_id)
            if r.get("kind") == "carry-brief" and str(r["target"]) not in have]


# A task made from a message (the terminal's message menu) ---------------
#: The ledger of the titles that wait for a chat's agent (titlelib.py writes
#: it, the hook reads it): one row per change, the newest per task counts.
TITLES_CSV = "task_titles.csv"
TITLE_COLUMNS: tuple[str, ...] = ("id", "task_id", "project", "agent_id", "turn", "side", "provisional",
                                  "state", "at", "by")
#: The title waits for the source chat's agent; it was given by that agent;
#: the operator renamed the task first.
TITLE_WAITING, TITLE_BY_AGENT, TITLE_BY_OPERATOR = "waiting", "agent", "operator"


def title_states(data_root: Any) -> dict[str, dict[str, str]]:
    """The newest ledger row of each task made from a message, by task id."""
    out: dict[str, dict[str, str]] = {}
    for r in _csv_rows(Path(data_root) / TITLES_CSV):
        tid = str(r.get("task_id") or "")
        if tid:
            out[tid] = r                 # appended in time order: the last one counts
    return out


def title_waits(data_root: Any, agent_id: str) -> list[dict[str, str]]:
    """The tasks made from this chat's messages whose title still waits for its agent."""
    return [r for r in title_states(data_root).values()
            if r.get("state") == TITLE_WAITING and (r.get("agent_id") or "") == agent_id]


def _clip_text(text: str, most: int) -> str:
    return text if len(text) <= most else text[:most].rstrip() + f"\n[… {len(text) - most} more characters]"


def carried_items(data_root: Any, agent_id: str, chat_path: Any, *, reply_cap: int,
                  helper: bool = False) -> list[dict[str, Any]]:
    """Each carried message of the chat with what is given back for it:
    ``text`` the message, ``reply`` the reply that followed (capped), or
    ``brief`` the agent's brief. Whole ones first, then briefs; newest first."""
    pings = ping_turn_numbers(chat_path)
    turns = chat_turns(chat_path)
    by_n = {n: (at, user, agent) for n, at, user, agent in turns}
    briefs = briefs_of(data_root, agent_id)
    chat_folder = Path(chat_path).parent
    out: list[dict[str, Any]] = []
    for r in carry_marks(data_root, agent_id, turns, helper=helper, chat_folder=chat_folder):
        parsed = parse_target(str(r["target"]))
        if parsed is None:
            continue
        _agent, n, side = parsed
        if n in pings:
            continue
        at, user, agent = by_n.get(n, ("", "", ""))
        text = agent if side == REPLY_SIDE else user
        brief = briefs.get(str(r["target"])) if r["kind"] != "carry" else None
        brief_text = str(brief.get("text") or "") if brief else ""
        eff_kind = str(r["kind"])
        item: dict[str, Any] = {"target": r["target"], "kind": eff_kind, "turn": n, "side": side,
                                "at": at, "marked_at": r.get("marked_at") or ""}
        if eff_kind == "carry":
            item["text"] = text
            if side != REPLY_SIDE and agent:
                item["reply"] = _clip_text(agent, reply_cap)
        else:
            item["brief"] = brief_text
            if not item["brief"]:
                item["text"] = _clip_text(text, 600)
        out.append(item)
    out.sort(key=lambda i: (i["kind"] != "carry", -i["turn"], i["side"] == REPLY_SIDE))
    return out


def _item_text(i: dict[str, Any]) -> str:
    who = "your reply" if i["side"] == REPLY_SIDE else "the operator's message"
    head = f"### {i['target']} · turn {i['turn']}{' · ' + i['at'].replace('T', ' ')[:16] if i['at'] else ''}"
    if i["kind"] == "carry":
        body = f"{head} · #carry: {who}, whole\n{i['text']}"
        if i.get("reply"):
            body += f"\n\n**Your reply to it:**\n{i['reply']}"
        return body
    if i.get("brief"):
        return f"{head} · #carry-brief: the brief written for {who}\n{i['brief']}"
    return (f"{head} · #carry-brief: no brief was written for {who}; its start, then write the brief now "
            f"(MCP tool carry_brief {{message: \"{i['target']}\", text}})\n{i.get('text') or ''}")


def compose_carried(
    items: list[dict[str, Any]], budget: int, *, measure: Callable[[str], int] = len, unit: str = "character",
) -> tuple[str, list[str], list[str]]:
    """(the text given back to the agent, the targets in it, the targets
    left out). Items go in the order given (whole ones first, then briefs,
    newest first) while they fit the measured budget; one that does not
    fit is left out and named, and a smaller one after it may still go in."""
    if not items:
        return "", [], []
    head = ("[slightly-parallel] carried — the context was just compacted. The operator marked these messages "
            "to survive it: #carry gives a message back whole with your reply to it, #carry-brief gives back the "
            "brief written for it. Read them as part of what you know about this chat before going on.")
    parts: list[tuple[int, str, int]] = []
    used = measure(head)
    for index, item in enumerate(items):
        block = "\n\n" + _item_text(item)
        cost = measure(block)
        if used + cost <= budget:
            parts.append((index, block, cost))
            used += cost
    if len(parts) == len(items):
        return head + "".join(block for _, block, _ in parts), [str(i["target"]) for i in items], []

    prefix = f"Left out, over the {budget}-{unit} budget: "
    suffix = '. MCP tool pins {kind: "carry"} gives every carried message whole.'
    names = [f"{i['target']} (turn {i['turn']}, #{i['kind']})" for i in items]
    selected = {idx for idx, _, _ in parts}
    # Reserve the omission notice itself. Never truncate a message to fit it.
    omitted = sum(measure(", " + name) for idx, name in enumerate(names) if idx not in selected)
    while parts and used + measure("\n\n" + prefix + suffix) + omitted - measure(", ") > budget:
        idx, _, cost = parts.pop()
        selected.remove(idx)
        used -= cost
        omitted += measure(", " + names[idx])
    given = [str(items[idx]["target"]) for idx, _, _ in parts]
    left = [str(i["target"]) for idx, i in enumerate(items) if idx not in selected]
    body = head + "".join(block for _, block, _ in parts) + "\n\n" if parts else ""
    text = body + prefix + ", ".join(n for idx, n in enumerate(names) if idx not in selected) + suffix
    if measure(text) > budget:
        text = prefix + ", ".join(left) + suffix
    if measure(text) > budget:
        text = f"Left out {len(left)} carried messages" + suffix
    return text if measure(text) <= budget else "", given, left


def carried_deliveries(folder: Any) -> list[dict[str, Any]]:
    """Every record of carried messages given back, oldest first."""
    out: list[dict[str, Any]] = []
    for raw in tail_lines(Path(folder) / CARRIED_FILE, 1024 * 1024):
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def compactions_in(transcript_path: Any, pos: int = 0) -> list[float]:
    """When the context was compacted, read from ``pos`` bytes on (the
    stretch since the last Stop): the compaction boundary records only."""
    out: list[float] = []
    try:
        with open(transcript_path, "rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            fh.seek(pos if 0 <= pos <= size else 0)
            for raw in fh:
                if b'"compact_boundary"' not in raw:
                    continue
                try:
                    rec = json.loads(raw.decode("utf-8", errors="replace"))
                except ValueError:
                    continue
                if isinstance(rec, dict) and rec.get("subtype") == "compact_boundary":
                    at = epoch_of(rec.get("timestamp"))
                    if at is not None:
                        out.append(at)
    except (OSError, TypeError):
        return []
    return out


MAX_RESTORE_PID = (1 << 31) - 1
MAX_DELIVERED_BOUNDARY_ITEMS = 64


class RestoreStateError(ValueError):
    """A damaged durable restore ledger must never be replaced with empty state."""


def valid_restore_id(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"mr_[A-Za-z0-9_-]{1,64}", value) is not None


def read_restore_doc(path: Path) -> dict[str, Any]:
    """Read pending_restore.json. Pending entries may cache a packet read_id and
    refresh_at (Unix seconds to recheck it). Older entries request a fresh link.
    """
    def unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        doc = dict(pairs)
        if len(doc) != len(pairs):
            raise RestoreStateError
        return doc

    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=unique_fields)
    except FileNotFoundError as exc:
        if path.is_symlink():
            raise RestoreStateError from exc
        return {"delivered_boundaries": [], "pending": []}
    except (OSError, ValueError, RecursionError) as exc:
        raise RestoreStateError from exc
    if not isinstance(raw, dict):
        raise RestoreStateError
    seen: set[tuple[str, str]] = set()
    for group in ("delivered_boundaries", "pending"):
        items = raw.get(group)
        if not isinstance(items, list):
            raise RestoreStateError
        for item in items:
            if not isinstance(item, dict):
                raise RestoreStateError
            key = item.get("delivery_key")
            if not isinstance(key, list) or len(key) != 2 or not all(isinstance(k, str) and k.strip() for k in key):
                raise RestoreStateError
            pair = (key[0], key[1])
            if pair in seen:
                raise RestoreStateError
            seen.add(pair)
            for field in ("lease_until_ts", "compact_at", "created_at", "delivered_at", "refresh_at"):
                value = item.get(field)
                if value is not None and (type(value) not in (int, float) or not 0 <= value <= sys.float_info.max):
                    raise RestoreStateError
            if group == "delivered_boundaries":
                if item.get("delivered_at") is None or not isinstance(item.get("read_id"), str):
                    raise RestoreStateError
            if group == "pending":
                if item.get("lease_until_ts") is None:
                    raise RestoreStateError
                if "refresh_at" in item and item["refresh_at"] is None:
                    raise RestoreStateError
                if "read_id" in item and not valid_restore_id(item["read_id"]):
                    raise RestoreStateError
                mode = item.get("entry_mode")
                if mode not in ("compact", "handover") or item.get("source_tool") != f"hook_{mode}":
                    raise RestoreStateError
                if key != [item.get("session_id"), item.get("boundary_key")]:
                    raise RestoreStateError
                for field in ("in_flight_pid", "turn", "after_turn"):
                    value = item.get(field)
                    limit = MAX_RESTORE_PID if field == "in_flight_pid" else sys.maxsize
                    if value is not None and (type(value) is not int or not 0 <= value <= limit):
                        raise RestoreStateError
    return raw

def finish_restore(doc: dict[str, Any], keys: list[list[str]], read_id: str) -> None:
    """Move only the selected event(s) from pending to delivered under the restore lock."""
    wanted = {tuple(key) for key in keys}
    remaining = []
    for item in doc["pending"]:
        if tuple(item["delivery_key"]) not in wanted:
            remaining.append(item)
            continue
        record = {"delivery_key": item["delivery_key"], "read_id": read_id, "delivered_at": now_epoch()}
        if item.get("compact_at") is not None:
            record["compact_at"] = item["compact_at"]
        doc["delivered_boundaries"].append(record)
    doc["pending"] = remaining
    doc["delivered_boundaries"] = doc["delivered_boundaries"][-MAX_DELIVERED_BOUNDARY_ITEMS:]
