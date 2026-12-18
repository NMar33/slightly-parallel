"""#now — the card the agent did not write, written by the server.

``#now`` in a message starts the task the chat works on: the agent titles it
with ``write_entry {lens: "task"}`` and the server keeps the operator's
message as its text (routers/tasks_extra.py). A model that goes straight to
the work skips that call, and the task was lost: no card, and the ``#done``
after it had nothing to move.

So the server writes it once the agent had its chance: the #now turn has an
answer, or a later message came (a turn cut off). The card is the one the
agent would have written — the message as its text, its column and lane —
titled with the message's start (the tag taken out, up to 80 characters, at
a word). Its history says the server wrote it, and for which chat; the
agent can retitle it with ``task_update``. A lane the message names that the
board does not have is a new lane; one the braces leave unclear (a near
miss, a project's name too) puts the card in the default lane, and its
history says what to ask the operator.

The ledger ``now.csv`` keeps one row per #now turn the server wrote a card
for, so a card moved or archived on the board is not written again; tags
written before the feature existed are never applied (``now.json`` holds
the moment it first ran).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from fastapi import HTTPException

from .hookshared import pasted_content_patterns
from .csvio import append_row, read_rows
from .date_utils import as_local, now_iso
from .db import ViewStore
from .file_safety import atomic_write_json, safe_read_json
from . import writekeys
from .task_refs import task_ids

NOW_CSV = "now.csv"
STATE = "now.json"
NOW_COLUMNS: tuple[str, ...] = (
    "id", "task_id", "project", "agent_id", "session_id", "turn", "at", "applied_at", "column",
)
#: The title the server gives, at most: an agent task's own limit.
TITLE_CHARS = 80
#: The verbs an agent-written #now card carries in its history (tasklib.create_task).
WRITTEN_FIELDS = ("started", "filed")

log = logging.getLogger("sp.now")
# A #now create and its fallback must see each other's card and history.
# The deterministic task ID also survives a process restart between them.
card_writes = threading.Lock()
_stamp_warning_lock = threading.Lock()
_warned_stamps: dict[Path, tuple[int, int]] = {}
# Older versions kept a hash for every settled tag. An unreadable legacy
# file must stop migration: guessing could recreate a deliberately deleted card.
SETTLED = "now_settled.json"
PROGRESS = "now_progress.json"
#: (agent, turn) of the #now cards whose write failed on the last pass and
#: will be tried again: a #done after one of them waits for the card
#: (donelib), or it would record "unnamed" for good.
_pending: dict[str, set[tuple[str, int]]] = {}


def pending(data_root: Path, agent: str) -> set[int]:
    """The turns of this chat's #now cards not written yet (a failed write)."""
    return {t for a, t in _pending.get(str(data_root), set()) if a == agent}


def _progress(root: Path) -> tuple[dict[str, int], set[str], dict[str, list[list[int]]]]:
    try:
        saved = safe_read_json(root / PROGRESS, retries=0)
    except FileNotFoundError:
        try:
            legacy = safe_read_json(root / SETTLED, retries=0)
        except FileNotFoundError:
            legacy = []
        saved = {"through": {}, "legacy": legacy}
    through, legacy = saved["through"], saved["legacy"]
    if not isinstance(through, dict) or not all(type(n) is int and n >= 0 for n in through.values()):
        raise ValueError("invalid #now chat position")
    if not isinstance(legacy, list) or not all(isinstance(item, str) for item in legacy):
        raise ValueError("invalid legacy #now receipts")
    spans = saved.get("spans", {})
    if not isinstance(spans, dict) or not all(
        isinstance(parts, list) and all(isinstance(pair, list) and len(pair) == 2
        and all(type(n) is int for n in pair) and 0 < pair[0] <= pair[1] for pair in parts)
        for parts in spans.values()
    ):
        raise ValueError("invalid #now turn ranges")
    return through, set(legacy), spans


#: The chat commands whose tags count from a moment on (their since-stamps).
def stamps() -> tuple[tuple[str, str], ...]:
    """Each command's since-stamp file and its tag: the modules' own STATE
    names (read here, not at import: donelib imports this module)."""
    from . import donelib, easychat, taskreview, thinklib
    return (
        (STATE, "#now"),
        (donelib.STATE, "#done"),
        (thinklib.STATE, "#think"),
        (easychat.STATE, "#easy"),
        (taskreview.PRIORITY_STATE, "#p1"),
    )


def stamp_starts(data_root: Path) -> None:
    """Make each missing since-stamp at the server's start. Made on the first
    list read before, a ``#think tk_…`` typed before anyone opened the board
    was taken as history by the agent's next write (thinklib.refusal reads
    only a stamped root): from the start, it counts."""
    for name, what in stamps():
        if not (data_root / name).exists():
            since_stamp(data_root / name, what)


def since_stamp(path: Path, what: str) -> str | None:
    """The moment a chat command became one here (``{"since": …}`` in
    ``path``); tags older than it are history. Written on first use. None
    when it cannot be kept: the caller applies nothing, rather than run with
    a moment that is "now" again on every call and so passes every tag by.
    #now, #done, #think and #easy each keep one;
    stamp_starts makes the missing ones at the server's start."""
    try:
        with path.open(encoding="utf-8-sig") as source:
            got = json.load(source)
            value = str(got.get("since") or "") if isinstance(got, dict) else ""
            if as_local(value) is not None:
                with _stamp_warning_lock:
                    _warned_stamps.pop(path, None)
                return value
            stat = os.fstat(source.fileno())
        signature = (stat.st_size, stat.st_mtime_ns)
        with _stamp_warning_lock:
            already_warned = _warned_stamps.get(path) == signature
            _warned_stamps[path] = signature
        if not already_warned:
            log.warning("%s not applied: %s holds no readable moment", what, path.name)
        return None
    except FileNotFoundError:
        with _stamp_warning_lock:
            _warned_stamps.pop(path, None)
    except (OSError, ValueError) as exc:
        # A file that is there but cannot be read is not a missing one: a new
        # moment would pass every tag typed before it by. Nothing is applied
        # until the file reads again (or is removed).
        log.warning("%s not applied: %s unreadable (%s)", what, path.name, exc)
        return None
    now = now_iso()
    try:
        atomic_write_json(path, {"since": now}, indent=0)
    except OSError as exc:
        log.warning("%s not applied: %s cannot be written (%s)", what, path.name, exc)
        return None
    return now


def since(store: ViewStore) -> str | None:
    """The moment the server began writing #now cards; older tags are history."""
    return since_stamp(store.data_root / STATE, "#now")

def rows(store: ViewStore) -> list[dict[str, str]]:
    return read_rows(store.data_root / NOW_CSV)


def _id(agent_id: str, turn: int) -> str:
    return "nw_" + hashlib.sha256(f"{agent_id}|{turn}".encode()).hexdigest()[:8]


def task_id_for(agent_id: str, turn: int) -> str:
    """The two writers mint the same task ID from the captured turn."""
    return "tk_" + hashlib.sha256(f"#now|{agent_id}|{turn}".encode()).hexdigest()[:8]


@dataclass(frozen=True)
class CreateAttempt:
    path: Path
    target: str
    payload: str

    def matches(self) -> bool:
        try:
            return safe_read_json(self.path, retries=0) == {"target": self.target, "payload": self.payload}
        except (OSError, ValueError):
            return False

    def start(self) -> None:
        try:
            atomic_write_json(self.path, {"target": self.target, "payload": self.payload})
        except OSError as exc:
            log.warning("Cannot save #now retry receipt: %s", exc)

    def finish(self) -> None:
        if self.matches():
            try:
                self.path.unlink(missing_ok=True)
            except OSError as exc:
                log.warning("Cannot remove #now retry receipt: %s", exc)
                try:
                    atomic_write_json(self.path, {"target": self.target, "payload": self.payload, "accepted": True})
                except OSError as error:
                    log.warning("Cannot retire #now retry receipt: %s", error)


def create_attempt(store: ViewStore, agent: str, target: str, body: dict) -> CreateAttempt:
    # One slot per captured chat, including interrupted attempts that never wrote a row.
    path = store.data_root / "write_requests" / "now-create" / (writekeys.digest(agent) + ".json")
    return CreateAttempt(path, target, writekeys.digest(body))


def existing_card(store: ViewStore, agent: str, turn: int) -> str:
    from .entities import ENTITIES

    for row in rows(store):
        if row.get("agent_id") == agent and row.get("turn") == str(turn):
            return row.get("task_id") or ""
    task_id = task_id_for(agent, turn)
    if any(r.get("id") == task_id for r in read_rows(store.data_root / ENTITIES["task"].csv)):
        return task_id
    # Cards written before #now had one ID per turn still belong to it.
    return next((tid for _a, n, tid in card_turns(store, {agent}, skip_server=True) if n == turn), "")


# The closing tag carries the same id as the opening one in Claude Code's pastes.
_PASTE_RE, _PASTE_TAG_RE = pasted_content_patterns(exact_name=True, ignore_case=True)
# Any tag as typed — #now, ###now-todo, #skill — with a {lane} after it.
TITLE_TAG_RE = re.compile(r"(?<![\w#])#{1,3}[A-Za-z][\w-]*(?:[ \t]*\{[^}\n]{1,80}\})?")
#: When neither the operator's own words nor a paste give one.
NO_TITLE = "Task from this chat"


def _cut(text: str) -> str:
    if len(text) <= TITLE_CHARS:
        return text
    cut = text[: TITLE_CHARS - 1]
    # A word cut in half goes; one that ends right at the limit stays.
    whole = text[TITLE_CHARS - 1] == " "
    head = cut if whole or " " not in cut[TITLE_CHARS // 2:] else cut.rsplit(" ", 1)[0]
    return head.rstrip(" ,.;:—-") + "…"


def title_of(message: str) -> str:
    """The card's title from the operator's message: their own words outside
    a paste, the tags taken out, on one line, cut at a word to 80
    characters; with no words of their own, the paste without its wrapper;
    with neither, NO_TITLE."""
    own = " ".join(TITLE_TAG_RE.sub(" ", _PASTE_RE.sub(" ", message or "")).split())
    if own:
        return _cut(own)
    pasted = " ".join(TITLE_TAG_RE.sub(" ", _PASTE_TAG_RE.sub(" ", message or "")).split())
    return _cut(pasted) if pasted else NO_TITLE


def adopt(store: ViewStore) -> list[dict[str, str]]:
    """Write every #now card an agent left unwritten. Idempotent; safe on every read."""
    from . import taskreview

    with taskreview.acquire_task_domain_lock(store.data_root), card_writes:
        return _adopt_locked(store)


def _adopt_locked(store: ViewStore) -> list[dict[str, str]]:
    start = since(store)
    if start is None:
        return []
    root = store.data_root
    through, legacy, spans = _progress(root)
    ranges = [(agent, lo, hi) for agent, runs in spans.items() for lo, hi in runs]
    tags = store.query(
        "WITH cursors AS (SELECT unnest(?::VARCHAR[]) AS agent_id, unnest(?::BIGINT[]) AS seen), "
        "ranges AS (SELECT unnest(?::VARCHAR[]) AS agent_id, unnest(?::BIGINT[]) AS lo, unnest(?::BIGINT[]) AS hi) "
        "SELECT project, agent_id, session_id, turn, at_ts, column_, lane, answered, body "
        "FROM now_tags LEFT JOIN cursors USING (agent_id) "
        "WHERE at_ts >= ? AND turn > coalesce(seen, 0) AND NOT EXISTS "
        "(SELECT 1 FROM ranges r WHERE r.agent_id = now_tags.agent_id AND now_tags.turn BETWEEN r.lo AND r.hi) "
        "ORDER BY agent_id, turn",
        (list(through), list(through.values()), [a for a, _, _ in ranges],
         [lo for _, lo, _ in ranges], [hi for _, _, hi in ranges], start))
    if not tags:
        _pending.pop(str(root), None)
        return []
    from . import taskreview

    taskreview.resume_task_ops(store)
    before = (through.copy(), spans.copy(), legacy.copy())
    settled: dict[str, int] = {}
    path = root / NOW_CSV
    known = {r.get("id") for r in read_rows(path)}
    agents = {str(t["agent_id"]) for t in tags}
    # Restoring a partial chat can introduce earlier turns. Only advance the
    # cursor across numbers actually present, including ordinary untagged turns.
    # Keep runs above holes as ranges, so a removed card stays removed even
    # if the preceding part of an imported chat is still missing.
    present: dict[str, list[list[int]]] = {}
    for row in store.query(
        "WITH turns AS (SELECT DISTINCT agent_id, unnest(json_extract(turns_json, '$[*].n')::BIGINT[]) AS n "
        "FROM sessions WHERE agent_id IN (SELECT unnest(?::VARCHAR[]))), "
        "runs AS (SELECT *, n - row_number() OVER (PARTITION BY agent_id ORDER BY n) AS run FROM turns) "
        "SELECT agent_id, min(n) AS lo, max(n) AS hi FROM runs GROUP BY agent_id, run ORDER BY agent_id, lo",
        (sorted(agents),)
    ):
        present.setdefault(str(row["agent_id"]), []).append([int(row["lo"]), int(row["hi"])])
    written = {(a, n) for a, n, _ in card_turns(store, agents, skip_server=True)}
    tasks = {str(r["id"]) for r in store.query("SELECT id FROM tasks_mutual")}
    added: list[dict[str, str]] = []
    failed: set[tuple[str, int]] = set()
    blocked: set[str] = set()
    for tag in tags:
        agent, turn = str(tag["agent_id"]), int(tag["turn"])
        if agent in blocked or not tag["answered"]:
            blocked.add(agent)
            if tag["answered"]:
                failed.add((agent, turn))
            continue
        rid = _id(agent, turn)
        if rid in known or rid in legacy or (agent, turn) in written or any(
            tid in tasks for tid in task_ids(str(tag["body"] or ""), include_documents=True)
        ):
            legacy.discard(rid)
            settled[agent] = turn
            continue
        try:
            task_id = _write_card(store, tag)
            if task_id:
                append_row(path, NOW_COLUMNS, {
                    "id": rid, "task_id": task_id, "project": str(tag["project"] or ""), "agent_id": agent,
                    "session_id": str(tag["session_id"] or ""), "turn": str(turn), "at": str(tag["at_ts"] or ""),
                    "applied_at": now_iso(), "column": str(tag["column_"] or "")})
        except HTTPException as exc:
            # Refused for good (the lane, the title, the project): looked at
            # once. The chat keeps the message; the lists this runs under answer.
            log.warning("#now card for %s#%s refused: %s", agent, turn, exc.detail)
            settled[agent] = turn
            continue
        except Exception:
            # A write that failed (a lock held, a disk, a replace on Windows)
            # is tried again on the next change, so the card still arrives.
            log.warning("#now card for %s#%s not written this time", agent, turn, exc_info=True)
            failed.add((agent, turn))
            blocked.add(agent)
            continue
        settled[agent] = turn
        if not task_id:
            continue
        known.add(rid)
        added.append({"id": rid, "task_id": task_id, "agent_id": agent, "turn": str(turn)})
    _pending[str(store.data_root)] = failed
    for agent, last in settled.items():
        runs = spans.get(agent, []) + [[lo, min(hi, last)] for lo, hi in present[agent] if lo <= last]
        merged = [[0, through.get(agent, 0)]]
        for lo, hi in sorted(runs):
            if lo <= merged[-1][1] + 1:
                merged[-1][1] = max(merged[-1][1], hi)
            else:
                merged.append([lo, hi])
        through[agent] = merged[0][1]
        if len(merged) > 1:
            spans[agent] = merged[1:]
        else:
            spans.pop(agent, None)
    if before != (through, spans, legacy) or (root / SETTLED).exists():
        # Hashes for unavailable imported chats cannot be reversed; retain only
        # those old hashes until the matching chat is visible again.
        atomic_write_json(root / PROGRESS, {"through": through, "spans": spans, "legacy": sorted(legacy)}, indent=0)
        (root / SETTLED).unlink(missing_ok=True)
    if added:
        store.rebuild()
    return added


def _write_card(store: ViewStore, tag: dict) -> str:
    """The operator card the agent would have written; "" when the braces are refused."""
    from .csvio import rewrite_rows
    from .entities import ENTITIES
    from .tasklib import DESCRIPTION_MAX, lane_for, create_task
    from .taskevents import append_events

    from .tasklib import task_braces, unclear_lane_note

    project, agent = str(tag["project"] or ""), str(tag["agent_id"] or "")
    column = str(tag["column_"] or "doing")
    turn = int(tag["turn"])
    message = str(tag["body"] or "")
    from . import spquotes, thinklib
    from .hookshared import command_text
    from .sessions import task_command_priority

    captured = store.captured_agents(agent) if agent else []
    chat_folder = Path(captured[-1]["_chat_path"]).parent if captured else None
    quote_spans = spquotes.spans_for_text(chat_folder, turn, message)
    # The braces, once, at adoption (note nt_258a7ed7 §3): a project named
    # there is where the card goes; a refusal (a project's near miss, two
    # projects, a project the chat is not in) makes no card, and the hook's
    # notice of that turn already said why. A lane left unclear is no
    # refusal: the default lane, and the history says what to ask.
    braces = task_braces(store, agent, message, quote_spans=quote_spans)
    if braces["refusal"]:
        return ""
    project = braces["project"] or project
    lane = lane_for(store, project, "now", braces["lane"])
    at = as_local(str(tag["at_ts"])) or datetime.now()

    cmd_txt = command_text(message, quote_spans=quote_spans)
    cmd_priority = task_command_priority(message, quote_spans=quote_spans)
    body = {
        "project": project, "title": title_of(message), "status": column,
        "created_date": at.strftime("%y%m-%d"), "created_time": at.strftime("%H:%M"),
        "description": message, "origin": "human",
    }
    if cmd_priority:
        body["priority"] = cmd_priority
    if lane:
        body["lane"] = body["assignee"] = lane
    if column == "doing":
        body["today_on"] = at.date().isoformat()
    if thinklib.wants_mark(cmd_txt):
        body.update(thinklib.mark_fields())
    # The operator's message is kept whole: the limit is for text written onto
    # the board, and this text is already in the chat. The card says it is long.
    out = create_task(store, body, text_max=None, operator_braces=braces, fallback_id=task_id_for(agent, turn))
    task_id = str((out.get("metadata") or {}).get("id") or "")
    if not task_id:
        return ""
    # The card is the chat's: its agent can retitle it, and the chat's page lists it.
    rewrite_rows(store.data_root / ENTITIES["task"].csv, ENTITIES["task"].columns,
                 lambda rs: _own(rs, task_id, agent))
    if not out.get("existing"):
        # Filed into a project the braces named, not the chat's home: the
        # history says so, as for an agent's own task (tasklib.create_task).
        from . import memberships
        view = memberships.agent_view(store, agent)
        if view is not None and view.home and project != view.home:
            append_events(store, task_id, agent, [("created_in", "", f"{project} (home {view.home})")])
    verb, tagname = ("started", "#now") if column == "doing" else ("filed", f"#now-{column}")
    agent_wrote = bool(out.get("existing") and (out.get("metadata") or {}).get("tags"))
    if out.get("existing"):
        # The id comes from the message: a retry after a write that stopped
        # half way finds the same card. Its history is there unless the
        # stop came between the card and the history; then it is written now
        # (the "#now" line is what keeps agents off the operator's text).
        if store.query_one("SELECT task_id FROM task_events_mutual WHERE task_id = ? AND field IN ('started', 'filed') "
                           "AND new_value LIKE '%#now%'", (task_id,)):
            return "" if agent_wrote else task_id
    if agent_wrote:
        # The agent's card landed before its history was written. Recover
        # the turn without adding a fallback receipt for an agent-made card.
        append_events(store, task_id, "operator", [
            (verb, "", f"in the chat, with {tagname} ({agent}#{turn}; written by {agent})"),
        ])
        store.rebuild()
        return ""
    append_events(store, task_id, "operator", [
        (verb, "", f"in the chat, with {tagname} ({agent}#{tag['turn']}); "
                   "the agent wrote no card, so the server did, titled with the message's start"),
    ] + ([("note", "", f"the message is {len(message):,} characters, over the board's usual {DESCRIPTION_MAX:,}; "
                      "kept whole")] if len(message) > DESCRIPTION_MAX else [])
      + ([("note", "", unclear_lane_note(braces["ask"]))] if braces.get("ask") else []))
    return task_id


def _own(rs: list[dict[str, str]], task_id: str, agent: str) -> bool:
    for r in rs:
        if r.get("id") == task_id and not r.get("agent_id"):
            r["agent_id"] = agent
            return True
    return False


def card_turns(store: ViewStore, agents: set[str], fields: tuple[str, ...] = WRITTEN_FIELDS,
               *, skip_server: bool = False) -> list[tuple[str, int, str]]:
    """(agent, turn, task) for each card an agent wrote: the turn is the last
    one of its chat that began by the card's first history event of
    ``fields`` (#done reads ``started``; #now also ``filed``). With
    ``skip_server`` the cards the server wrote for an unwritten #now are left
    out — their turn is in the ledger, exact."""
    from .sessions import chat_path, parse_turns

    marks = ",".join("?" for _ in fields)
    found = store.query(
        "SELECT e.task_id, e.timestamp, e.new_value, t.agent_id FROM task_events_mutual e "
        f"JOIN tasks_mutual t ON t.id = e.task_id WHERE e.field IN ({marks})", fields)
    server = {r.get("task_id") for r in rows(store)} if skip_server else set()
    out: list[tuple[str, int, str]] = []
    turns_of: dict[str, list] = {}
    for r in found:
        agent = str(r["agent_id"] or "")
        if agent not in agents or str(r["task_id"]) in server:
            continue
        if match := _EXACT_TURN.search(str(r.get("new_value") or "")):
            if match[1] == agent:
                out.append((agent, int(match[2]), str(r["task_id"])))
                continue
        if agent not in turns_of:
            path = chat_path(store, agent)
            turns_of[agent] = parse_turns(path) if path else []
        at = as_local(str(r["timestamp"]))
        if at is None:
            continue
        before = [t.number for t in turns_of[agent] if (as_local(t.at) or t.at) <= at]
        if before:
            out.append((agent, before[-1], str(r["task_id"])))
    return out


_EXACT_TURN = re.compile(r"with #now(?:-[a-z0-9-]+)? \(([^\s#();]+)#(\d+)[;)]")
