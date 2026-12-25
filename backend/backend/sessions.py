"""Sessions — work blocks derived from per-turn chat logs.

Nothing writes sessions. The turn logger's ``chat.md`` files are the ground
truth (one timestamped header per turn); this module groups consecutive
turns into sessions wherever the pause between turns stays under the
operator's ``sessions.gap_minutes`` setting. Every number on the dashboard
that involves time (hours, heatmaps, "quiet for N days") comes from here —
real wall clock, no agent-claimed durations.

Four times per session (turntimes.py knows when each answer ended, and
when the agent and its helpers were active):
- ``duration_min`` — the session: first prompt → the last answer's end, or
  the last helper's, whichever is later;
- ``agent_min`` — the chat busy for the person: the agent or any of its
  helpers active (three helpers in one hour are one hour);
- ``helper_min`` — the helpers' own time, added up: the work they did;
- ``waiting_min`` — the agent waiting on the person: each answer's end to
  the next prompt, less any stretch a helper was still working.
What is left of the session (a laptop asleep mid-turn) is none of these.
``timed`` says ``exact`` when every turn's end is known, ``approx`` when a
turn had to be estimated (an old chat with no transcript).

``POST /api/activity`` remains as an escape hatch for external pipelines
that cannot run the turn logger; consumers union both sources.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import operator
import re
from bisect import bisect_left
from contextlib import nullcontext
from dataclasses import dataclass, field, fields
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, ContextManager, Iterable, Iterator, NamedTuple, Sequence

from . import msgledger, spquotes
from .hookshared import pasted_content_patterns
from .file_safety import file_stamp, given_path
from .hookshared import (
    EASY_ORDER_MARKER, MESSAGE_MARK_RE, NOT_OPERATOR, command_text, message_mark_kinds,
    parse_turn_session, pick_task_hit, plain_text, yymm_dd as _yymm_dd,
)
from .pingstate import HEADER_SUFFIX
from .task_refs import TASK_REF_RE, task_ids

log = logging.getLogger("sp.sessions")

_TURN_RE = re.compile(r"^## Turn (\d+) · (\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})")
# Quoted structure inside captured content is escaped at write time.
_ESCAPED_RE = re.compile(r"^\\(## Turn \d+ · |\*\*User\*\*: ?|\*\*Agent\*\*: ?)")
_EASY_ORDER_RE = re.compile(rf"^<!-- {EASY_ORDER_MARKER}=(\d{{1,19}}) -->$")
_USER_RE = re.compile(r"^\*\*User\*\*: ?(.*)")
_AGENT_RE = re.compile(r"^\*\*Agent\*\*: ?(.*)")


@dataclass
class Turn:
    number: int
    at: datetime
    line: int              # 1-based line of the header in chat.md
    user_summary: str = ""
    agent_summary: str = ""
    end: datetime | None = None      # when the answer ended (turntimes.py)
    active_sec: int | None = None    # the agent's working seconds in it
    # When the agent or a helper was active, since the previous answer; and
    # the helpers' own seconds in that window.
    busy: list[tuple[datetime, datetime]] | None = None
    helper_sec: int = 0
    ping: bool = False
    easy_order: int = 0
    session_ref: str = ""
    quote_spans: tuple[tuple[int, int], ...] = ()


@dataclass(frozen=True)       # kept from one read of a chat to the next
class Session:
    id: str
    project: str
    agent_id: str
    created_date: str      # YYMM-DD of the first turn
    start_time: str        # HH:MM
    end_time: str          # HH:MM of the last turn
    duration_min: int      # wall clock, first prompt → last answer's end (≥1)
    turns_n: int
    l1: str                # composed headline
    turns: list[dict]      # [{n, at, user, agent}] — the chat history
    chat_start_line: int
    chat_end_line: int     # last line of the block (inclusive)
    # Task ids seen in this block's turns — derived here because the turns
    # are already parsed; the store turns them into the task_mentions table.
    mentions: list[dict] = field(default_factory=list)
    # Prompt library, from the same parse: turns the operator tagged
    # ``#prompt``, and a fingerprint of every user turn so the library can
    # count where a saved prompt was used again.
    prompt_marks: list[dict] = field(default_factory=list)
    turn_prints: list[dict] = field(default_factory=list)
    # Turns tagged #vision, #rule, #problem or #skill — kept by keeplib.py.
    keep_marks: list[dict] = field(default_factory=list)
    # Turns tagged #important[-agent|-task|-message], and the marks on one
    # message (#pin, #carry, #carry-brief, #fork-later) — marked by marklib.py.
    important_tags: list[dict] = field(default_factory=list)
    # Turns tagged #done — the operator closing a task; donelib.py applies them.
    done_tags: list[dict] = field(default_factory=list)
    # Turns carrying #now — the task the chat starts on; nowlib.py writes the
    # card when the agent did not.
    now_tags: list[dict] = field(default_factory=list)
    # Turns tagged #think / #think-off — the operator's think mark on a
    # task; thinklib.py applies them.
    think_tags: list[dict] = field(default_factory=list)
    easy_tags: list[dict] = field(default_factory=list)
    # The agent's working minutes, the minutes it waited on the person, and
    # whether every turn's end was known ("exact") or one was estimated.
    agent_min: int = 0
    waiting_min: int = 0
    helper_min: int = 0
    timed: str = "exact"


def _mentions_of(session_id: str, project: str, agent_id: str, block: list[Turn]) -> list[dict]:
    out: list[dict] = []
    for t in block:
        for role, text in (("user", t.user_summary), ("agent", t.agent_summary)):
            if not text or ("tk_" not in text and "dc_" not in text):
                continue
            # One mention per task per chat turn, as before; the task turn
            # is taken from the first reference that names one.
            found: dict[str, int] = {}
            for m in TASK_REF_RE.finditer(text):
                tid, ref_turn = m.group(1), int(m.group(2) or 0)
                if tid not in found or (found[tid] == 0 and ref_turn):
                    found[tid] = ref_turn
            for tid, task_turn in found.items():
                # A short window around the first occurrence — enough to see
                # what was said about it without shipping the whole turn.
                i = text.find(tid)
                excerpt = text[max(0, i - 80): i + 120].replace("\n", " ").strip()
                out.append({
                    "task_id": tid, "project": project, "agent_id": agent_id,
                    "session_id": session_id, "turn": t.number,
                    "task_turn": task_turn,
                    "at": t.at.strftime("%Y-%m-%dT%H:%M:%S"), "role": role,
                    "excerpt": excerpt,
                })
    return out


# ---------------------------------------------------------------------------
# The prompt library, harvested from what the operator already typed
# ---------------------------------------------------------------------------

# ``#prompt`` anywhere in a user message saves that message to the library;
# ``#prompt(a name)`` names it. Written by a person mid-sentence, so it must
# not fire on ``##prompt``, ``#prompting`` or a URL fragment.
PROMPT_TAG_RE = re.compile(
    r"(?<![\w#])#prompt(?:\(([^)\n]{1,80})\))?(?![\w-])", re.IGNORECASE
)

# Everything an operator's evidence prompt or a task header staples onto a
# message. A prompt tagged inside one of those is still the prompt, not the
# boilerplate around it.
_BOILERPLATE_RE = re.compile(
    r"^Evidence required — collect it as you work.*", re.MULTILINE | re.DOTALL
)


# The other things an operator keeps by tagging a message. Same rules as
# #prompt, plus one: ``#problem solved <id>`` asks the agent to close a
# problem, so it is a command and not a new problem.
KEEP_KINDS = ("vision", "rule", "problem", "entrypoint", "skill", "artifact", "publish")
KEEP_TAG_RE = re.compile(
    r"(?<![\w#])#(vision|rule|problem|entrypoint|skill|artifact|publish)(?:\(([^)\n]{1,80})\))?(?![\w-])(?!\s+solved\b)",
    re.IGNORECASE,
)


# ``#important`` marks the message, its agent and a task it names;
# ``#important-agent`` / ``-task`` / ``-message`` mark one of them.
IMPORTANT_TAG_RE = re.compile(
    r"(?<![\w#])#important(?:-(agent|task|message))?(?![\w-])", re.IGNORECASE
)
# ``#done`` closes a task: the one it names, else the last task named since
# the previous #done in the chat (donelib.py).
DONE_TAG_RE = re.compile(r"(?<![\w#])#done(?![\w-])", re.IGNORECASE)
_DONE_RIGHT_SEP = r"[\s,;:/()\[\]{}]"
_DONE_LEFT_SEP = r"[^\w#]"
_DONE_RIGHT_EDGE = re.compile(rf"{_DONE_RIGHT_SEP}+")
_DONE_LEFT_EDGE = re.compile(rf"{_DONE_LEFT_SEP}+")
_DONE_RIGHT_JOIN = re.compile(rf"{_DONE_RIGHT_SEP}+(?:(?:and|и){_DONE_RIGHT_SEP}+)?", re.IGNORECASE)
_DONE_LEFT_JOIN = re.compile(rf"{_DONE_LEFT_SEP}+(?:(?:and|и){_DONE_LEFT_SEP}+)?", re.IGNORECASE)
# ``#task`` writes a card for later, ``#now`` one the chat starts on; either
# may name the board lane in braces: ``#now {ui} fix the login timeout``.
# ``#now-todo`` (``-next``, ``-backlog``, ``-review``, ``-parked``, ``-done``,
# ``-doing``) files the operator's message straight into that column.
# The hook (scripts/hooks/capture.py) holds the same pattern; the parity
# test keeps the two equal.
TASK_CMD_RE = re.compile(r"(?<![\w#])#(task|now(?:-(?:to-?do(?:-(?:p?[123]))?|next|backlog|doing|review|parked|done))?)(?![\w-])(?:[ \t]*\{([^}\n]{1,80})\})?", re.IGNORECASE)


# The column each #now names: plain #now is the task the chat starts on.
NOW_COLUMNS = {
    "": "doing", "doing": "doing",
    "todo": "todo", "to-do": "todo",
    "todo-p1": "todo", "todo-1": "todo", "to-do-p1": "todo", "to-do-1": "todo",
    "todo-p2": "todo", "todo-2": "todo", "to-do-p2": "todo", "to-do-2": "todo",
    "todo-p3": "todo", "todo-3": "todo", "to-do-p3": "todo", "to-do-3": "todo",
    "next": "todo", "backlog": "todo",
    "review": "review", "parked": "parked", "done": "done",
}
NOW_PRIORITIES = {
    "todo": "p2", "to-do": "p2",
    "todo-p1": "p1", "todo-1": "p1", "to-do-p1": "p1", "to-do-1": "p1",
    "todo-p2": "p2", "todo-2": "p2", "to-do-p2": "p2", "to-do-2": "p2",
    "todo-p3": "p3", "todo-3": "p3", "to-do-p3": "p3", "to-do-3": "p3",
    "next": "p1", "backlog": "p3",
}


def task_hit(text: str) -> "re.Match[str] | None":
    """The #task / #now tag a message's card is for: the #now when there is
    one (the task this chat starts on; the hook names both, and the agent
    writes the #task one as well), else the last tag."""
    return pick_task_hit(list(TASK_CMD_RE.finditer(text or "")))


def task_command(text: str) -> tuple[str, str, str]:
    """(command, lane, column) of the last #task or #now in an operator's
    message: ("task", "ui", "agent"), ("now", "", "doing"), ("now", "", "todo")
    for #now-todo … or ("", "", "") with neither."""
    m = task_hit(text)
    if m is None:
        return "", "", ""
    command, _, suffix = m.group(1).lower().partition("-")
    column = NOW_COLUMNS[suffix] if command == "now" else "agent"
    return command, " ".join((m.group(2) or "").split()), column


def task_command_priority(text: str, *, quote_spans: Sequence[tuple[int, int]] = ()) -> str:
    """Queue priority ('p1' | 'p2' | 'p3' | '') named by a #now-* suffix or bare #p1/#p2/#p3."""
    from .hookshared import priority_targets

    said = command_text(text or "", quote_spans=quote_spans)
    m = task_hit(said)
    if m is not None:
        command, _, suffix = m.group(1).lower().partition("-")
        if command == "now" and suffix in NOW_PRIORITIES:
            return NOW_PRIORITIES[suffix]
    targets = priority_targets(said)
    bare = [kind for kind, ids in targets.items() if not ids]
    return bare[-1] if bare else ""


def task_command_legacy_column(text: str, *, quote_spans: Sequence[tuple[int, int]] = ()) -> str:
    """Raw legacy suffix ('next' or 'backlog') if the operator typed #now-next or #now-backlog."""
    m = task_hit(command_text(text or "", quote_spans=quote_spans))
    if m is None:
        return ""
    command, _, suffix = m.group(1).lower().partition("-")
    return suffix if command == "now" and suffix in ("next", "backlog") else ""


def normalise(text: str) -> str:
    """The form two messages are compared in: case, whitespace and tag out.

    Reuse is counted by equality on this, never by similarity. A prompt
    pasted again is byte-identical once whitespace is collapsed; anything
    looser would report reuse that did not happen, which is worse than
    reporting none.
    """
    stripped = PROMPT_TAG_RE.sub(" ", text or "")
    stripped = _BOILERPLATE_RE.sub("", stripped)
    return " ".join(stripped.lower().split())


def fingerprint(text: str) -> str:
    return hashlib.sha256(normalise(text).encode()).hexdigest()[:16]


def prompt_body(text: str) -> str:
    """The message with the tag taken out, kept otherwise verbatim."""
    body = PROMPT_TAG_RE.sub("", text or "")
    body = _BOILERPLATE_RE.sub("", body)
    return body.strip()


def keep_body(text: str) -> str:
    """The message with every tag taken out, kept otherwise verbatim."""
    body = KEEP_TAG_RE.sub("", text or "")
    body = PROMPT_TAG_RE.sub("", body)
    body = _BOILERPLATE_RE.sub("", body)
    return body.strip()


def prompt_title(named: str, body: str) -> str:
    """The name in the tag, else the first real line, clipped."""
    if named.strip():
        return named.strip()[:120]
    for line in body.splitlines():
        line = line.strip().lstrip("#").strip()
        if line:
            return _clip(line, 90)
    return "untitled prompt"


# A prompt is almost never re-sent byte for byte. Over 563 captured turns
# only 7 of the 187 substantial ones have an exact twin — but one prompt was
# sent eight times with a single opening line swapped each time. Equality
# would report that prompt as used once, which is worse than useless: it is
# the page confidently wrong about the thing it exists to measure. So a
# second, looser signature rides along.
SHINGLE = 5
MIN_SHINGLES = 8          # below this a text is too short to judge by overlap
MAX_SHINGLES = 600        # a 5,800-word paste must not cost 5,800 comparisons


def shingles(text: str) -> frozenset[int]:
    """Hashed word 5-grams — the set two near-identical messages share.

    Word n-grams rather than characters: an edited opening sentence changes a
    handful of shingles and leaves the rest, while a genuinely different
    instruction shares almost none.
    """
    words = normalise(text).split()
    if len(words) < SHINGLE + MIN_SHINGLES:
        return frozenset()
    grams = [
        hash(" ".join(words[i:i + SHINGLE]))
        for i in range(len(words) - SHINGLE + 1)
    ]
    if len(grams) > MAX_SHINGLES:
        # Evenly spaced, so the sample still spans the whole text.
        step = len(grams) / MAX_SHINGLES
        grams = [grams[int(i * step)] for i in range(MAX_SHINGLES)]
    return frozenset(grams)


def resemblance(a: frozenset[int], b: frozenset[int]) -> float:
    """Jaccard. 1.0 is the same text; ~0.88 is one line swapped."""
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


# Calibrated on 563 real captured turns: at 0.6 the operator's most-repeated
# prompt clusters as the nine sends it actually was, and nothing unrelated
# joins it. Below 0.5 unrelated same-day follow-ups start merging.
SAME_PROMPT = 0.6

# Two texts of wildly different length are not the same prompt with a line
# swapped — they are a prompt and a prompt with an essay stapled to it.
# Skipping those pairs is both faster and the right answer.
LENGTH_BAND = 3.0

# How many shingles of each text go into the inverted index. Enough that two
# near-duplicates are near-certain to collide on one, small enough that a
# long paste does not flood it.
PROBE = 24


def cluster(signatures: list[tuple[str, frozenset[int], int]]) -> dict[str, str]:
    """(key, shingles, words) → key → cluster key. Union-find, no library.

    Comparing every pair is quadratic, and this runs inside a store rebuild
    that fires on every file write — 350 turns cost 164 ms that way, and a
    year of them would cost ten seconds. So an inverted index over a sample
    of each text's shingles proposes the pairs first: two messages that share
    no 5-word run are not 60% the same, and never need the comparison. What
    is left is a few hundred Jaccards instead of sixty thousand.

    The cluster key is the smallest member key, so the mapping is stable
    across rebuilds as long as the same texts are present.
    """
    clusters = TurnClusters()
    clusters.add(signatures)
    return clusters.result()


def cluster_labels(groups: dict[str, str], prints: list[dict]) -> dict[str, str]:
    """print key → the label of its cluster: the print (text fingerprint) of
    the cluster's earliest member, by the time of its turn, then its key.

    The label names the cluster to the operator's pages (a dismissed
    candidate is kept by it), so it must not change while the cluster only
    grows: a new send is always later than the earliest one, whatever its
    key or its text (tk_2a07f911). Two clusters that merge take the earlier
    one's label. ``groups`` is cluster()/TurnClusters.result(): key → root."""
    by_key = {p["key"]: p for p in prints if "key" in p}
    first: dict[str, tuple[tuple[str, str], str]] = {}
    for key, root in groups.items():
        p = by_key.get(key)
        if p is None:
            continue
        rank = (str(p.get("at") or ""), key)
        if root not in first or rank < first[root][0]:
            first[root] = (rank, str(p["print"]))
    return {key: first[root][1] for key, root in groups.items() if root in first}


class TurnClusters:
    """The clusters of a growing set of texts (``cluster``). Texts are only
    added: a pair is proposed when the samples of its two texts share a
    shingle, so adding a text compares it with exactly the texts a full run
    would, and the union of the same pairs is the same partition. The store
    keeps one between builds while the chats only gain turns."""

    def __init__(self) -> None:
        self.parent: dict[str, str] = {}
        self.index: dict[int, list[str]] = {}
        self.sample: dict[str, list[int]] = {}
        self.by_key: dict[str, tuple[frozenset[int], int]] = {}

    def _find(self, x: str) -> str:
        parent = self.parent
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(self, a: str, b: str) -> None:
        ra, rb = self._find(a), self._find(b)
        if ra != rb:
            self.parent[max(ra, rb)] = min(ra, rb)

    def add(self, signatures: list[tuple[str, frozenset[int], int]]) -> None:
        added: list[str] = []
        for k, sh, w in signatures:
            if k not in self.parent:
                added.append(k)
            self.parent.setdefault(k, k)
            self.by_key[k] = (sh, w)
            # A fixed sample per text, so a 5,800-word paste indexes as cheaply
            # as a 40-word one and still overlaps its own near-duplicates.
            picked = sorted(sh)[::max(1, len(sh) // PROBE)][:PROBE]
            self.sample[k] = picked
            for g in picked:
                self.index.setdefault(g, []).append(k)
        seen: set[tuple[str, str]] = set()
        for k in added:
            sh, w = self.by_key[k]
            partners: set[str] = set()
            for g in self.sample[k]:
                partners.update(self.index.get(g, ()))
            partners.discard(k)
            for other in partners:
                pair = (k, other) if k < other else (other, k)
                if pair in seen:
                    continue
                seen.add(pair)
                osh, ow = self.by_key[other]
                if max(w, ow) > min(w, ow) * LENGTH_BAND:
                    continue
                if resemblance(sh, osh) >= SAME_PROMPT:
                    self._union(k, other)

    def result(self) -> dict[str, str]:
        return {k: self._find(k) for k in self.parent}


#: Turns the tool hands in as "user" that the operator never typed: a
#: helper agent's report ("Another Claude session sent a message …"), a
#: task notification, the tool's own notes. Their #tags describe things;
#: they are no commands. The hook skips them by the same list
#: (hookshared.py); a chat captured before it did still holds them.
_NOT_OPERATOR = NOT_OPERATOR


_MID_TURN_SP_MESSAGE_RE = re.compile(
    r'\n?<sp-message from="[A-Za-z0-9][A-Za-z0-9_.-]{0,79}" id="msg_[0-9a-f]{8}"[^>]*>\n'
    + msgledger._MARKER_PATTERN + r'[^\n]*\n</sp-message>\n?'
)


def operator_text(t: Turn) -> str:
    """What the operator said in a turn ("" when the turn is the tool's).

    Strips capture-appended mid-turn ``<sp-message>`` blocks so one-turn
    operator grants (#due, #sudo, #undo-yes) stay intact when an inter-agent
    wake lands during an active operator turn.
    """
    text = t.user_summary or ""
    if text.lstrip().startswith(_NOT_OPERATOR):
        return ""
    if "<sp-message " in text:
        text = _MID_TURN_SP_MESSAGE_RE.sub("", text).rstrip()
    return text


def turn_command_text(t: Turn) -> str:
    """The operator's turn text as command parsers read it (SP quote spans, ###, #mute)."""
    text = operator_text(t)
    if not text:
        return ""
    return command_text(text, quote_spans=t.quote_spans)


def _prompts_of(
    session_id: str, project: str, agent_id: str, block: list[Turn]
) -> tuple[list[dict], list[dict]]:
    """(tagged turns, a fingerprint of every user turn) for one session."""
    marks: list[dict] = []
    prints: list[dict] = []
    for t in block:
        text = operator_text(t)
        if not text:
            continue
        prints.append({
            "print": fingerprint(text), "project": project,
            "agent_id": agent_id, "session_id": session_id,
            "turn": t.number, "at": t.at.strftime("%Y-%m-%dT%H:%M:%S"),
            "words": len(text.split()),
            "head": _clip(text.strip().splitlines()[0] if text.strip() else "", 120),
            "body": text.strip(),
            "shingles": shingles(text),
        })
        m = PROMPT_TAG_RE.search(turn_command_text(t))
        if m is None:
            continue
        body = prompt_body(plain_text(text))
        if not body:
            continue
        marks.append({
            "project": project, "agent_id": agent_id,
            "session_id": session_id, "turn": t.number,
            "at": t.at.strftime("%Y-%m-%dT%H:%M:%S"),
            "title": prompt_title(m.group(1) or "", body),
            "body": body,
            "print": fingerprint(text),
        })
    return marks, prints


def _keeps_of(
    session_id: str, project: str, agent_id: str, block: list[Turn]
) -> list[dict]:
    """One mark per tagged kind per user turn, named by the first tag that names it."""
    out: list[dict] = []
    for t in block:
        text = operator_text(t)
        if not text or "#" not in text:
            continue
        named: dict[str, str] = {}
        for m in KEEP_TAG_RE.finditer(turn_command_text(t)):
            kind = m.group(1).lower()
            if not named.get(kind):
                named[kind] = m.group(2) or ""
        if not named:
            continue
        body = keep_body(plain_text(text))
        if not body:
            # #entrypoint alone is a command too: the agent proposes the
            # topic's name and the operator chooses (the hook's _kept agrees).
            named = {k: v for k, v in named.items() if k == "entrypoint"}
        for kind, name in named.items():
            out.append({
                "kind": kind, "project": project, "agent_id": agent_id,
                "session_id": session_id, "turn": t.number,
                "at": t.at.strftime("%Y-%m-%dT%H:%M:%S"),
                "title": prompt_title(name, body) if body or name.strip() else "",
                "body": body,
            })
    return out


def _importants_of(
    session_id: str, project: str, agent_id: str, block: list[Turn]
) -> list[dict]:
    """One row per #important tag kind per user turn, with the tasks it names."""
    out: list[dict] = []
    for t in block:
        text = operator_text(t)
        if not text or "#important" not in text.lower():
            continue
        kinds = {(m.group(1) or "all").lower() for m in IMPORTANT_TAG_RE.finditer(turn_command_text(t))}
        if not kinds:
            continue
        named = task_ids(text)
        body = IMPORTANT_TAG_RE.sub("", plain_text(text)).strip()
        head = next((ln.strip() for ln in body.splitlines() if ln.strip()), "")
        for kind in sorted(kinds):
            out.append({
                "kind": kind, "project": project, "agent_id": agent_id,
                "session_id": session_id, "turn": t.number,
                "at": t.at.strftime("%Y-%m-%dT%H:%M:%S"),
                "excerpt": _clip(head, 160), "tasks": ",".join(named),
            })
    return out


def _message_marks_of(
    session_id: str, project: str, agent_id: str, block: list[Turn]
) -> list[dict]:
    """One row per message mark (#pin, #carry, #carry-brief, #fork-later)
    per user turn: its kind is the mark's (pin, carry, carry-brief, fork)."""
    out: list[dict] = []
    for t in block:
        text = operator_text(t)
        if not text or "#" not in text:
            continue
        kinds = message_mark_kinds(text, quote_spans=t.quote_spans)
        if not kinds:
            continue
        body = MESSAGE_MARK_RE.sub("", plain_text(text)).strip()
        head = next((ln.strip() for ln in body.splitlines() if ln.strip()), "")
        for kind in kinds:
            out.append({
                "kind": kind, "project": project, "agent_id": agent_id,
                "session_id": session_id, "turn": t.number,
                "at": t.at.strftime("%Y-%m-%dT%H:%M:%S"),
                "excerpt": _clip(head, 160), "tasks": "",
            })
    return out


def _direct_done_tasks(command: str, tags: list[re.Match[str]]) -> list[str]:
    ids = [match for match in TASK_REF_RE.finditer(command) if match.group(1).startswith("tk_")]
    starts = [match.start() for match in ids]
    direct: set[int] = set()
    for tag in tags:
        left = bisect_left(starts, tag.start()) - 1
        edge, gap = tag.start(), _DONE_LEFT_EDGE
        while left >= 0 and gap.fullmatch(command[ids[left].end():edge]):
            direct.add(left)
            edge, gap = ids[left].start(), _DONE_LEFT_JOIN
            left -= 1
        right = bisect_left(starts, tag.end())
        edge, gap = tag.end(), _DONE_RIGHT_EDGE
        while right < len(ids) and gap.fullmatch(command[edge:ids[right].start()]):
            direct.add(right)
            edge, gap = ids[right].end(), _DONE_RIGHT_JOIN
            right += 1
    return list(dict.fromkeys(ids[index].group(1) for index in sorted(direct)))


def _dones_of(
    session_id: str, project: str, agent_id: str, block: list[Turn]
) -> list[dict]:
    """One row per user turn carrying #done, with the tasks the message names."""
    out: list[dict] = []
    for t in block:
        text = operator_text(t)
        if not text or "#done" not in text.lower():
            continue
        command = turn_command_text(t)
        tags = list(DONE_TAG_RE.finditer(command))
        if not tags:
            continue
        named = task_ids(text)
        direct = _direct_done_tasks(command, tags)
        body = DONE_TAG_RE.sub("", plain_text(text)).strip()
        head = next((ln.strip() for ln in body.splitlines() if ln.strip()), "")
        out.append({
            "project": project, "agent_id": agent_id, "session_id": session_id,
            "turn": t.number, "at": t.at.strftime("%Y-%m-%dT%H:%M:%S"),
            "excerpt": _clip(head, 160), "tasks": ",".join(named), "direct_tasks": ",".join(direct),
        })
    return out


def _thinks_of(
    session_id: str, project: str, agent_id: str, block: list[Turn]
) -> list[dict]:
    """One row per user turn and kind (#think, #think-off): the tasks it
    names — the ids written beside the tag, as #done reads them, else every
    id in the message when it makes no task — and whether it makes one
    (#now, #task: that card carries the mark from its creation)."""
    from .hookshared import think_targets
    out: list[dict] = []
    for t in block:
        text = operator_text(t)
        if not text or "#think" not in text.lower():
            continue
        command = turn_command_text(t)
        creates = bool(task_command(command)[0])
        for kind, named in think_targets(command, creates).items():
            out.append({
                "kind": kind, "project": project, "agent_id": agent_id, "session_id": session_id,
                "turn": t.number, "at": t.at.strftime("%Y-%m-%dT%H:%M:%S"),
                "tasks": ",".join(named), "creates": "1" if creates else "",
                "capture_order": t.easy_order,
            })
    return out


def _easies_of(session_id: str, agent_id: str, block: list[Turn]) -> list[dict]:
    from .hookshared import easy_targets

    out: list[dict] = []
    for turn in block:
        text = operator_text(turn)
        if "#easy" not in text.lower():
            continue
        for kind, named in easy_targets(turn_command_text(turn)).items():
            if named:
                out.append({
                    "agent_id": agent_id, "session_id": session_id, "turn": turn.number,
                    "at": turn.at.strftime("%Y-%m-%dT%H:%M:%S"), "marked": kind == "easy",
                    "capture_order": turn.easy_order,
                    "tasks": ",".join(named),
                })
    return out


def _nows_of(
    session_id: str, project: str, agent_id: str, block: list[Turn], answered_later: bool = False
) -> list[dict]:
    """One row per user turn carrying #now (or #now-todo …): the column, the
    lane named in braces, the whole message, and whether the agent answered."""
    out: list[dict] = []
    for i, t in enumerate(block):
        text = operator_text(t)
        if not text or "#now" not in text.lower():
            continue
        command, lane, column = task_command(turn_command_text(t))
        if command != "now":
            continue
        out.append({
            "project": project, "agent_id": agent_id, "session_id": session_id,
            "turn": t.number, "at": t.at.strftime("%Y-%m-%dT%H:%M:%S"),
            # Answered, or a later turn was: a message sent while the agent
            # still worked does not end the agent's chance.
            "column_": column, "lane": lane,
            "answered": "1" if answered_later or any((x.agent_summary or "").strip() for x in block[i:]) else "",
            "body": text,
        })
    return out


def parse_turns(chat_path: Path) -> list[Turn]:
    """The work turns of one chat.md, with their full texts and header lines."""
    return parse_chat(chat_path)[0]


_EXCERPT_WINDOW_BYTES = 16_384


def user_turn_edges(path: Path, count: int) -> tuple[list[Turn], list[Turn]]:
    """First and last nonempty user turns, without overlap or reading a long middle."""
    def parse(raw: bytes, *, partial_end: bool = False) -> list[Turn]:
        text = raw.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
        turns, _ = _parse_chat_text(text, include_pings=True)
        if partial_end:
            turns = turns[:-1]
        return [turn for turn in turns if turn.user_summary and not turn.ping]

    def split(raw: bytes) -> tuple[list[Turn], list[Turn]]:
        turns = parse(raw)
        return turns[:count], turns[count:][-count:]

    try:
        # Buffered reads can prefetch across the unread gap into the
        # other window, even when the requested byte ranges are disjoint.
        with path.open("rb", buffering=0) as stream:
            size = stream.seek(0, 2)
            stream.seek(0)

            def read(length: int) -> bytes:
                data = stream.read(length)
                while len(data) < length:
                    chunk = stream.read(length - len(data))
                    if not chunk:
                        raise OSError("chat shrank while reading its excerpts")
                    data += chunk
                return data

            head = b""
            while True:
                # Grow towards the middle, keeping bytes already read.
                head += read(min(size - len(head), max(_EXCERPT_WINDOW_BYTES, len(head))))
                if len(head) == size:
                    return split(head)
                # A partial header must not make the preceding turn appear complete.
                first = parse(head[:head.rfind(b"\n") + 1], partial_end=True)
                if len(first) >= count:
                    break

            tail = b""
            while True:
                gap = size - len(head) - len(tail)
                length = min(gap, max(_EXCERPT_WINDOW_BYTES, len(tail)))
                stream.seek(size - len(tail) - length)
                tail = read(length) + tail
                if length == gap:
                    # The windows now meet. Parse once to handle short chats
                    # and turns split across the boundary.
                    return split(head + tail)
                # Drop the first line before decoding. It may start inside
                # a UTF-8 character or an unfinished user block.
                last = parse(tail.partition(b"\n")[2])
                if len(last) >= count:
                    return first[:count], last[-count:]
    except OSError:
        return [], []


def work_chat_lines(lines: Iterable[str]) -> Iterator[str]:
    """A raw chat excerpt with the captured keep-alive blocks removed."""
    ping = False
    for line in lines:
        if _TURN_RE.match(line):
            ping = line.rstrip("\r\n").endswith(HEADER_SUFFIX)
        if not ping:
            yield line


def parse_chat(chat_path: Path, *, include_pings: bool = False) -> tuple[list[Turn], int]:
    """(work turns of one chat.md by default, total number of lines in it).

    Handles both formats: one-line summaries (legacy) and multiline verbatim
    blocks (hook capture) — a **User**/**Agent** marker starts a block that
    runs until the next marker or turn header.

    A line ends at "\n" and nowhere else. The hook escapes a quoted turn
    header at the start of such a line (capture.py escape_content);
    ``str.splitlines`` also breaks on \x0b, \x1c–\x1e, \x85 and the
    Unicode separators, so a header pasted behind one of those read as a
    real turn, and every line number after it was off.
    """
    try:
        text = chat_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return [], 0
    turns, total = _parse_chat_text(text, include_pings=include_pings)
    _fill_quote_spans(chat_path, turns)
    return turns, total


def _parse_chat_text(text: str, *, include_pings: bool = False) -> tuple[list[Turn], int]:
    turns: list[Turn] = []
    user_buf: list[str] = []
    agent_buf: list[str] = []
    mode = ""

    def flush() -> None:
        nonlocal mode
        if turns:
            turns[-1].user_summary = "\n".join(user_buf).strip()
            turns[-1].agent_summary = "\n".join(agent_buf).strip()
        user_buf.clear()
        agent_buf.clear()
        mode = ""

    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()   # the file ends with a newline: that is no line
    session_line = 0
    for i, line in enumerate(lines, start=1):
        m = _TURN_RE.match(line)
        if m:
            try:
                at = datetime.fromisoformat(m.group(2))
            except ValueError:
                continue
            flush()
            turns.append(Turn(number=int(m.group(1)), at=at, line=i, ping=line.endswith(HEADER_SUFFIX)))
            session_line = i + 1
            continue
        if not turns:
            continue
        if i == turns[-1].line + 1 and (order := _EASY_ORDER_RE.fullmatch(line)):
            stamped = int(order.group(1))
            if stamped < 2**63:
                turns[-1].easy_order = stamped
            session_line += 1
            continue
        # Only the structural line before the User marker carries provenance.
        if not mode and i == session_line:
            if session_ref := parse_turn_session(line):
                turns[-1].session_ref = session_ref
                continue
        mu = _USER_RE.match(line)
        if mu:
            mode = "user"
            user_buf.append(mu.group(1))
            continue
        ma = _AGENT_RE.match(line)
        if ma:
            mode = "agent"
            agent_buf.append(ma.group(1))
            continue
        if _ESCAPED_RE.match(line):
            line = line[1:]
        if mode == "user":
            user_buf.append(line)
        elif mode == "agent":
            agent_buf.append(line)
    flush()
    return (turns if include_pings else [t for t in turns if not t.ping]), len(lines)


# The tags a pasted block arrives in (Claude Code's <pasted_content id="…">):
# the text stays, the tags go, so no headline opens with markup.
_, _PASTE_TAG = pasted_content_patterns(exact_name=False)


DEFAULT_EXCERPT_CHARS = 140


def _clip(text: str, limit: int = DEFAULT_EXCERPT_CHARS) -> str:
    text = " ".join(_PASTE_TAG.sub(" ", text).split())
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def _headline(turns: list[Turn]) -> str:
    first = _clip(turns[0].user_summary or turns[0].agent_summary)
    if len(turns) == 1:
        return first
    last = _clip(turns[-1].user_summary or turns[-1].agent_summary)
    if last and last != first:
        return f"{first} → {last}"
    return first


#: An unended turn (an old chat with no transcript) is counted up to the next
#: prompt, but never past this: the person's pause is not the agent's work.
ESTIMATE_CAP_SEC = 20 * 60


def _worked(block: list[Turn]) -> tuple[list[int], bool]:
    """Each turn's working seconds, and whether all of them are known."""
    out: list[int] = []
    exact = True
    for i, t in enumerate(block):
        if t.end is not None:
            span = max(0, int((t.end - t.at).total_seconds()))
            out.append(min(span, t.active_sec) if t.active_sec is not None else span)
            continue
        exact = False
        nxt = block[i + 1].at if i + 1 < len(block) else None
        out.append(min(ESTIMATE_CAP_SEC, int((nxt - t.at).total_seconds())) if nxt else 0)
    return out, exact


def _acts(block: list[Turn], worked: list[int], before: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    """When the chat was busy: each turn's measured stretches, or — for a
    turn measured by its end alone — its prompt to its working time.
    ``before``: helpers' stretches recorded on the next session's first
    line that fall before its prompt (they worked for this one)."""
    from .turntimes import union
    out = list(before)
    for t, w in zip(block, worked):
        if t.busy is not None:
            out.extend(t.busy)
        elif w:
            out.append((t.at, t.at + timedelta(seconds=w)))
    return union(out)


def _waiting(block: list[Turn], worked: list[int], acts: list[tuple[datetime, datetime]]) -> int:
    """Minutes from each answer's end to the next prompt, less the stretches
    a helper was still working (an unended turn ends where its estimate does)."""
    from .turntimes import clip, length
    total = 0.0
    for i, t in enumerate(block[:-1]):
        done = t.end or t.at + timedelta(seconds=worked[i])
        nxt = block[i + 1].at
        if nxt > done:
            total += (nxt - done).total_seconds() - length(clip(acts, done, nxt))
    return round(max(0.0, total) / 60)


#: One chat's sessions by id, each with the digest of all it was built from.
Built = dict[str, tuple[bytes, Session]]
_turn_values = operator.attrgetter(*(f.name for f in fields(Turn)))


def _made_from(project: str, agent_id: str, block: list[Turn], *rest: Any) -> bytes:
    """A digest of every argument of ``_close``: every field of every turn,
    a field added later included."""
    digest = hashlib.blake2b(repr((project, agent_id, rest)).encode("utf-8", "surrogatepass"))
    for turn in block:
        digest.update(repr(_turn_values(turn)).encode("utf-8", "surrogatepass"))
    return digest.digest()


def group_sessions(
    project: str,
    agent_id: str,
    turns: list[Turn],
    gap_minutes: int,
    total_lines: int,
    built: Built | None = None,
) -> list[Session]:
    """Split one agent's turn list into sessions at gaps > ``gap_minutes``.

    ``built``: the chat's sessions from its last read, replaced by this
    one's. A session made from the very same turns, bounds and settings is
    taken from it: each new message made every past session of a long chat
    again."""
    # A later answer ends the agent's chance to write a #now card.
    answered_from = [False] * (len(turns) + 1)
    for i in range(len(turns) - 1, -1, -1):
        answered_from[i] = answered_from[i + 1] or bool((turns[i].agent_summary or "").strip())
    out: list[Session] = []
    kept: Built = {}
    for block, end_line, before, next_index in _session_blocks(turns, gap_minutes, total_lines):
        made_from = (project, agent_id, block, end_line, before, gap_minutes, answered_from[next_index])
        if built is None:
            out.append(_close(*made_from))
            continue
        digest = _made_from(*made_from)
        was = built.get(_session_id(project, agent_id, block[0].at))
        session = was[1] if was is not None and was[0] == digest else _close(*made_from)
        kept[session.id] = (digest, session)
        out.append(session)
    if built is not None:
        built.clear()
        built.update(kept)
    return out


def _session_blocks(turns: list[Turn], gap_minutes: int, total_lines: int) -> Iterator[
    tuple[list[Turn], int, list[tuple[datetime, datetime]] | None, int]
]:
    if not turns:
        return
    block = [turns[0]]
    for i, turn in enumerate(turns[1:], start=1):
        # Helpers still working after the last answer are recorded on this
        # turn's line, before its prompt: they belong to the block before.
        before = [(a, min(b, turn.at)) for a, b in (turn.busy or []) if a < turn.at]
        # The pause is the person's: from the last answer's end (or a
        # helper's, later), when known.
        last = max([block[-1].end or block[-1].at, *(b for _, b in before)])
        gap = (turn.at - last).total_seconds() / 60
        if gap > gap_minutes or turn.at.date() != block[-1].at.date():
            yield block, turn.line - 1, before, i
            block = [turn]
        else:
            block.append(turn)
    yield block, total_lines, None, len(turns)


def _close(
    project: str, agent_id: str, block: list[Turn], end_line: int,
    before: list[tuple[datetime, datetime]] | None = None,
    gap_minutes: int = 30,
    answered_later: bool = False,
) -> Session:
    first, last = block[0], block[-1]
    from .turntimes import clip, length
    worked, exact = _worked(block)
    acts = _acts(block, worked, before or [])
    # The session runs on from its last prompt while the chat stays busy,
    # and stops at the first silence longer than the session gap: a chat
    # picked up again days later is not one session across the days.
    end = last.at
    for a, b in sorted([*acts, *((t.end, t.end) for t in block if t.end)]):
        if b <= end:
            continue
        if (a - end).total_seconds() > gap_minutes * 60:
            break
        end = b
    acts = clip(acts, first.at, end)
    duration = max(1, round((end - first.at).total_seconds() / 60))
    agent_min = min(duration, round(length(clip(acts, first.at, end)) / 60))
    turns = [
        {
            "n": t.number,
            "at": t.at.strftime("%H:%M"),
            "user": t.user_summary,
            "agent": t.agent_summary,
            **({"worked_sec": w} if t.end is not None else {}),
            **({"quote_spans": [list(sp) for sp in t.quote_spans]} if t.quote_spans else {}),
        }
        for t, w in zip(block, worked)
    ]
    sid = _session_id(project, agent_id, first.at)
    marks, prints = _prompts_of(sid, project, agent_id, block)
    return Session(
        id=sid,
        project=project,
        agent_id=agent_id,
        created_date=_yymm_dd(first.at),
        start_time=first.at.strftime("%H:%M"),
        end_time=end.strftime("%H:%M"),
        duration_min=duration,
        agent_min=agent_min,
        waiting_min=_waiting(block, worked, acts),
        helper_min=round(sum(t.helper_sec for t in block) / 60),
        timed="exact" if exact else "approx",
        turns_n=len(block),
        l1=_headline(block),
        turns=turns,
        chat_start_line=first.line,
        chat_end_line=end_line,
        mentions=_mentions_of(sid, project, agent_id, block),
        prompt_marks=marks,
        turn_prints=prints,
        keep_marks=_keeps_of(sid, project, agent_id, block),
        important_tags=_importants_of(sid, project, agent_id, block) + _message_marks_of(sid, project, agent_id, block),
        done_tags=_dones_of(sid, project, agent_id, block),
        now_tags=_nows_of(sid, project, agent_id, block, answered_later),
        think_tags=_thinks_of(sid, project, agent_id, block),
        easy_tags=_easies_of(sid, agent_id, block),
    )


def _session_id(project: str, agent_id: str, at: datetime) -> str:
    seed = f"{project}|{agent_id}|{at.isoformat()}"
    return "ses_" + hashlib.sha256(seed.encode()).hexdigest()[:8]


def _fill_quote_spans(path: Path, turns: list[Turn], *, strict: bool = False) -> None:
    if not turns:
        return
    table = spquotes.read_quote_detections(path.parent, strict=strict)
    if not table:
        return
    for turn in turns:
        if turn.number in table:
            text = operator_text(turn)
            if text:
                turn.quote_spans = spquotes.spans_for_text(None, turn.number, text, cache=table)


def _fill_turn_times(path: Path, turns: list[Turn], *, strict: bool = False) -> None:
    from . import turntimes

    known = turntimes.times(path.parent, strict=strict)
    for turn in turns:
        got = known.get(turn.number)
        if got is not None:
            turn.end, turn.active_sec, turn.busy, turn.helper_sec = got.end, got.active_sec, got.busy, got.helper_sec


def derive_sessions(
    chats: list[tuple[str, str, Path]], gap_minutes: int, built: Built | None = None
) -> list[Session]:
    """Sessions for every (project, agent_id, chat_path) triple. ``built``:
    for one chat, its sessions from the last read (group_sessions)."""
    out: list[Session] = []
    for project, agent_id, chat_path in chats:
        turns, total = parse_chat(chat_path)
        if turns:
            _fill_turn_times(chat_path, turns)
            out.extend(group_sessions(project, agent_id, turns, gap_minutes, total, built))
    return out


#: What a chat, and a message in it, must hold to be looked at for these tags at all.
_COMMAND_TAG_RE = re.compile(r"#(?:think|p[123])", re.IGNORECASE)


#: (turn number, its time) → session ID. By both: a chat that was started again can hold one number twice.
ChatSessions = dict[tuple[int, str], str]


def chat_command_tags(path: Path, project: str, agent: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The #think tags and the #p1 / #p2 / #p3 tags of one chat, from one read of it. Without their
    session IDs: with_session_ids gives those to the few that are applied. A file with the chat's quotes
    that is there and cannot be read raises: a tag is applied once and for good."""
    from .hookshared import priority_targets

    text = path.read_text(encoding="utf-8", errors="replace")
    if not _COMMAND_TAG_RE.search(text):
        return [], []
    turns, _total = _parse_chat_text(text)
    _fill_quote_spans(path, turns, strict=True)
    think_tags: list[dict[str, Any]] = []
    priority_tags: list[dict[str, Any]] = []
    for t in turns:
        if not _COMMAND_TAG_RE.search(operator_text(t)):
            continue
        at = t.at.strftime("%Y-%m-%dT%H:%M:%S")
        for tag in _thinks_of("", project, agent, [t]):
            del tag["at"]
            think_tags.append({**tag, "at_ts": at, "chat": path})
        priority_tags.extend({
            "kind": level, "project": project, "agent_id": agent, "session_id": "", "turn": t.number,
            "at_ts": at, "tasks": ",".join(ids), "capture_order": t.easy_order, "chat": path,
        } for level, ids in priority_targets(turn_command_text(t)).items() if ids)
    return think_tags, priority_tags


def with_session_ids(store: Any, tags: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The tags with the session IDs the store gives them. Where a session starts depends on the times of
    the chat's answers, whose file is by far its largest: it is read here, for tags about to be applied,
    and for no others, and kept while its files stay as they are: one write asks twice. The tags of a chat
    that cannot be read whole are left out: they wait."""
    if not tags:
        return []
    from . import app_settings

    gap = int(app_settings.load(store.data_root).get("sessions.gap_minutes", 30))
    ids: dict[Path, ChatSessions] = {}
    for tag in tags:
        if (path := tag["chat"]) not in ids:
            try:
                ids[path] = _sessions_of_chat(store, path, str(tag["project"]), str(tag["agent_id"]), gap)
            except OSError as exc:
                log.warning("the command tags of %s wait for the next write: %s", path, exc)
                ids[path] = {}
    return [{**tag, "session_id": sid} for tag in tags if (sid := ids[tag["chat"]].get((tag["turn"], tag["at_ts"])))]


def _sessions_of_chat(store: Any, path: Path, project: str, agent: str, gap: int) -> ChatSessions:
    from . import turntimes

    sig = (*file_stamp(path), project, agent, gap, turntimes.signature(path.parent))
    kept = store.chat_sessions.get(path)
    if kept is not None and kept[0] == sig:
        return kept[1]
    turns, total = _parse_chat_text(path.read_text(encoding="utf-8", errors="replace"))
    _fill_turn_times(path, turns, strict=True)
    found: ChatSessions = {}
    for block, _, _, _ in _session_blocks(turns, gap, total):
        sid = _session_id(project, agent, block[0].at)
        found.update(((t.number, t.at.strftime("%Y-%m-%dT%H:%M:%S")), sid) for t in block)
    if len(store.chat_sessions) >= 200:   # only chats with new tags come here
        store.chat_sessions.clear()
    store.chat_sessions[path] = (sig, found)
    return found


#: A chat's description, and its #think and its #p1 / #p2 / #p3 tags.
ChatTags = tuple[dict[str, Any], tuple[list[dict[str, Any]], list[dict[str, Any]]]]


class ReadChats(NamedTuple):
    """One walk of the chats, for all a task write applies from it."""
    tags: list[ChatTags]
    unread: set[str]   # agent IDs of chats that are there and could not be read
    listed: set[str]   # agent IDs of all chats in the list it went through, helpers too

    def every_tag(self) -> list[dict[str, Any]]:
        return [tag for _meta, kinds in self.tags for found in kinds for tag in found]


def stored_command_tags(
    store: Any, meta: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]] | None:
    """``chat_command_tags`` of a captured chat, kept until a file behind it changes. None: the chat or its
    quotes cannot be read; nothing of it is applied now, and the next writer reads it again.

    One lock for the cache, held for one chat at a time: two readers never read the same state of a chat
    twice, and an older state never replaces a newer one."""
    path, agent, project = Path(meta["_chat_path"]), str(meta["agent_id"]), str(meta.get("project") or "")
    with store.command_tags_lock:
        try:
            sig = (*file_stamp(path), agent, project, spquotes.signature(path.parent))
            kept = store.command_tag_cache.get(path)
            if kept is None or kept[0] != sig:
                kept = store.command_tag_cache[path] = (sig, chat_command_tags(path, project, agent))
            return kept[1]
        except OSError as exc:
            store.command_tag_cache.pop(path, None)
            if not isinstance(exc, FileNotFoundError):
                log.warning("the command tags of %s wait for the next write: %s", path, exc)
            return None


def command_tags_of_chats(store: Any, hold: Callable[[], ContextManager[Any]] = nullcontext) -> ReadChats:
    """Every operator's chat on disk with its command tags, compared with the files now: one walk of the
    chats, whichever kind of tag the caller is after. ``hold`` is entered around each opening of files."""
    kept = kept_chats(store)
    with hold():
        captured = store.captured_agents()
    helpers = {str(a["agent_id"]) for a in captured if is_helper(a)}
    out: list[ChatTags] = []
    unread: set[str] = set()
    for meta in captured:
        if str(meta["agent_id"]) in helpers:
            continue
        with hold():
            found = stored_command_tags(store, meta)
        if found is not None:
            out.append((meta, found))
        elif maybe_there(Path(meta["_chat_path"])):
            unread.add(str(meta["agent_id"]))
    forget_absent_chats(store, kept, captured)
    store.command_tags_known = True
    return ReadChats(out, unread, {str(a["agent_id"]) for a in captured})


def maybe_there(path: Path) -> bool:
    """Whether a file is there. One that cannot be looked at now (no right, too many open files) is."""
    try:
        path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        pass
    return True


def kept_chats(store: Any) -> set[Path]:
    with store.command_tags_lock:
        return set(store.command_tag_cache)


def forget_absent_chats(store: Any, kept: set[Path], captured: list[dict[str, Any]]) -> None:
    """Drop the kept tags of chats that are no longer on disk. ``captured``: every chat there is; ``kept``:
    what was kept before that list was made, since a chat kept later may be newer than the list."""
    gone = kept - {Path(meta["_chat_path"]) for meta in captured}
    with store.command_tags_lock:
        for path in gone:
            store.command_tag_cache.pop(path, None)


def first_operator_turn(agent: dict[str, Any]) -> float:
    """Ignore commands from helpers and from imported turns before capture."""
    if is_helper(agent):
        return math.inf
    if agent.get("capture") != "import":
        return 0
    try:
        live = int(agent.get("live_from") or 0)
    except (TypeError, ValueError):
        return math.inf
    return live if live > 0 else math.inf


# ---------------------------------------------------------------------------
# Where an agent's chat is, and what its turns changed
# ---------------------------------------------------------------------------


def chat_paths(store: Any) -> dict[str, Path | None]:
    """agent_id → chat.md, once per store version (``store.agents()`` walks
    the disk). Kept on the store instance, so two stores never share one."""
    version = float(getattr(store, "view_mtime", 0.0) or 0.0)
    cached = getattr(store, "_chat_paths_cache", None)
    if cached is not None and cached[0] == version:
        return cached[1]
    out: dict[str, Path | None] = {}
    for a in store.agents():
        path = given_path(a.get("_chat_path"))
        out[str(a.get("agent_id") or "")] = path if path is not None and path.exists() else None
    store._chat_paths_cache = (version, out)
    return out


def chat_path(store: Any, agent_id: str) -> Path | None:
    return chat_paths(store).get(agent_id)


def is_helper(agent: Any) -> bool:
    """A helper chat: a run another program started (a codex exec, a
    claude -p, an opencode run), marked by the hook in meta.json. Its
    messages are recorded; no command in them acts, and the lists the
    operator reads leave it out (hookshared.HELPER_KINDS)."""
    return isinstance(agent, dict) and agent.get("helper") is True


def helper_ids(store: Any) -> set[str]:
    """The agent ids of every helper chat."""
    return {str(a.get("agent_id") or "") for a in store.agents() if is_helper(a)}


def turns_with_work(store: Any, row: dict[str, Any]) -> list[dict[str, Any]]:
    """One chat's turns, each carrying what it changed when git knows."""
    from . import gitwork

    try:
        turns = json.loads(row.get("turns_json") or "[]")
    except json.JSONDecodeError:
        turns = []
    path = chat_path(store, str(row.get("agent_id") or ""))
    if path is not None and turns:
        work, _ = gitwork.session_work(
            path, str(row.get("created_date") or ""), str(row.get("end_time") or ""), turns,
        )
        for turn, changed in zip(turns, work):
            if changed:
                turn["work"] = changed
    return turns


def turns_with_usage(store: Any, row: dict[str, Any],
                     memo: dict[str, dict[int, dict[str, Any]]] | None = None, *,
                     book: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """One chat's turns with their work, each also carrying ``usage`` (the
    tokens of that turn, usagelib.TurnUsage) when the chat recorded them.
    ``memo`` (agent → its turns' usage) lets a request over many sessions
    of one chat read its usage once."""
    from . import usagelib

    turns = turns_with_work(store, row)
    agent = str(row.get("agent_id") or "")
    path = chat_path(store, agent)
    if path is None or not turns:
        return turns
    if memo is not None and agent in memo:
        used = memo[agent]
    else:
        used = usagelib.turns_in(path.parent, Path(store.data_root), book=book)
        if memo is not None:
            memo[agent] = used
    if used:
        for turn in turns:
            got = used.get(usagelib._int(turn.get("n")))
            if got is not None:
                turn["usage"] = got
    return turns


def usage_signature(store: Any, agents: Any, *, price_stamp: str) -> str:
    """What the usage on these chats' turns depends on outside the store
    (the limits, each chat's status-line file, settings): for their ETags."""
    from . import usagelib

    parts = []
    for agent in sorted({str(a) for a in agents}):
        path = chat_path(store, agent)
        parts.append(usagelib.signature(Path(store.data_root), path.parent if path is not None else None,
                                        price_stamp=price_stamp))
    return ";".join(parts)
