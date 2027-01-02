"""The 4D task domain: reentrant locking, staged task_ops journal, append-only
agent/assessment/handover ledgers, read-side enrichment, and operator verdicts."""

from __future__ import annotations

from collections import defaultdict
from contextlib import ExitStack, contextmanager, nullcontext
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
import threading
import time
from typing import TYPE_CHECKING, Any, Callable, ContextManager, Iterator, TypeGuard

from fastapi import HTTPException

from . import actors, backup, csvio, docs_md, evidence_items, gitwork, limits
from . import msgdeliver, msgledger, notelib, nowlib, request_profile, taskevents, taskretry, taskteam, turns, writekeys
from .actors import HOUSE_ACTORS, identity_of, is_agent
from .answers import not_found
from .csvio import as_int, read_rows, read_rows_for_write, read_task_row, rewrite_rows
from .date_utils import now_iso, today_yymm_dd
from .entities import (
    CONTROL_CENTER_BATCH_COLUMNS,
    DONE_MOVE_COLUMN,
    DONE_MOVE_REOPENED,
    DONE_STATUSES,
    ENTITIES,
    TASK_AGENT_STATE_COLUMNS,
    TASK_ASSESSMENT_COLUMNS,
    TASK_ENTRY_COLUMNS,
    TASK_EVENT_COLUMNS,
    TASK_HANDOVER_ITEM_COLUMNS,
    TASK_ITEM_COMMENT_COLUMNS,
    TASK_PARTICIPANT_COLUMNS,
    is_done,
)
from .file_safety import FileSafetyError, acquire_flock, atomic_write, atomic_write_json, given_path, safe_read_json

if TYPE_CHECKING:  # pragma: no cover
    from .db import ViewStore
    from .sessions import ReadChats

log = logging.getLogger("sp.taskreview")


def _sql_values(values: tuple[str, ...]) -> str:
    return ", ".join("'" + value + "'" for value in values)


RETURN_ID_RE = re.compile(r"^rr_[0-9a-f]{32}$")

_STATUS = "LOWER(TRIM(COALESCE(status, '')))"
REVIEW_QUEUE = (
    f"(COALESCE(archived_at, '') = '' AND {_STATUS} NOT IN ({_sql_values(DONE_STATUSES)}) "
    f"AND ({_STATUS} = 'review' OR TRIM(COALESCE(agent_done_by, '')) NOT IN ({_sql_values(HOUSE_ACTORS)})))"
)

STAMP_FIELDS = frozenset(("by", "at", "note", "note_id", "version"))
LEGACY_STAMP_FIELDS = frozenset(("by", "at", "note"))

TASK_DOMAIN_LOCK_NAME = "task_domain.lock"
TASK_OPS_REL = "write_requests/task_ops"
TASK_AGENT_STATE_CSV = "task_agent_state.csv"
TASK_ASSESSMENTS_CSV = "task_assessments.csv"
TASK_HANDOVER_ITEMS_CSV = "task_handover_items.csv"
TASK_ENTRIES_CSV = "task_entries.csv"
TASK_ITEM_COMMENTS_CSV = "task_item_comments.csv"
CONTROL_CENTER_BATCHES_CSV = "control_center_batches.csv"

PRIORITY_CSV = "p_queue.csv"
PRIORITY_STATE = "p_queue.json"
PRIORITY_COLUMNS: tuple[str, ...] = (
    "id", "task_id", "kind", "project", "agent_id", "session_id", "turn", "at", "applied_at", "result",
)

TASK_BACKUP_BUSY_TIMEOUT_S = 0.25
TASK_WRITER_LOCK_TIMEOUT_S = 15.0
TASK_BACKUP_BUSY_POLL_S = 0.01
STALE_TASK_OP_SECONDS = 60
AUTO_COMPLEX_RETURNS_MIN = 2
AUTO_COMPLEX_CRITIC_ROUNDS_MIN = 3
AUTO_COMPLEX_FILES_MIN = 8
MAX_HANDOVER_ITEMS_COUNT = 64
MAX_REASON_CHARS = 500
MAX_COMMENT_CHARS = 4000
MAX_ITEM_TEXT_CHARS = 1000
MAX_STEP_CHARS = 500
MAX_REF_CHARS = 240
MAX_SPAWN_ATTEMPTS = 64
MAX_HEADLINE_CHARS = 500
MAX_BODY_MD_CHARS = 32000
MAX_BATCH_BODY_MD_CHARS = 64000
MAX_CHOICES_COUNT = 16
MIN_CHOICE_OPTIONS_COUNT = 2
MAX_CHOICE_OPTIONS_COUNT = 12
MAX_OPTION_TEXT_CHARS = 400
MAX_EVIDENCE_FACTS_COUNT = 32
MAX_BEFORE_AFTER_IMAGES_COUNT = 16
MAX_BATCH_TASKS_COUNT = 64
MAX_ITEM_COMMENTS_PER_REQ = 64
MAX_TARGET_KEY_CHARS = 160
MAX_TARGET_LABEL_CHARS = 240

CANONICAL_PRIORITIES = frozenset({"p1", "p2", "p3"})
PRIORITY_INPUT_MAP: dict[str, str] = {
    "p1": "p1",
    "high": "p1",
    "p2": "p2",
    "med": "p2",
    "p3": "p3",
    "low": "p3",
}

AGENT_MACRO_STATUSES = frozenset({"todo", "doing", "review", "done", "parked"})
DOING_SUBSTAGES = frozenset({"", "working", "verifying", "integrating"})
CANONICAL_REVIEW_SUBSTAGES = frozenset({"to_launch", "doing_blocked", "to_accept"})
LEGACY_REVIEW_SUBSTAGE_MAP: dict[str, str] = {
    "clarify": "to_launch",
    "inspect": "to_accept",
    "ready_to_close": "to_accept",
}
REVIEW_SUBSTAGES = frozenset({"", *CANONICAL_REVIEW_SUBSTAGES, *LEGACY_REVIEW_SUBSTAGE_MAP})
REVIEW_STAGE_ORDER: tuple[str, ...] = ("to_launch", "doing_blocked", "to_accept")
HUMAN_ATTENTION_ORDER: tuple[str, ...] = ("critical", "may_need", "internal")
ALL_SUBSTAGES = DOING_SUBSTAGES | REVIEW_SUBSTAGES
AGENT_ROLES = frozenset({"", "coordinating", "working", "reviewing", "integrating", "handed_over", "parallel"})
BALL_OWNERS = frozenset({"", "agent", "operator", "coordinator", "critic", "ci", "date"})
DECISION_BALL_OWNERS = frozenset({"operator", "coordinator"})
TRANSITION_KINDS = frozenset({
    "claim", "move", "ask_human", "report_done", "takeover",
    "launch_verdict", "accept_verdict", "send_back", "auto_close_internal", "undo_verdict",
})

ENTRY_CLASSES = frozenset({"progress", "decision"})
PROGRESS_ENTRY_KINDS = frozenset({"progress", "handoff", "critic_round", "context"})
DECISION_WRITE_KINDS = frozenset({"question", "proposal", "blocker", "delivery"})
DECISION_ALL_KINDS = DECISION_WRITE_KINDS | frozenset({"verdict"})
EVIDENCE_FACT_KINDS = frozenset({"commit", "test", "note", "file", "metric"})
BEFORE_AFTER_SLOTS = frozenset({"before", "after", "proof"})

COMPLEXITY_VALUES = frozenset({"", "simple", "complex"})
CLARITY_VALUES = frozenset({"", "clear", "needs_answer", "ambiguous"})
USER_IMPACT_VALUES = frozenset({"", "internal", "user_facing"})
HUMAN_ATTENTION_VALUES = frozenset({"", "internal", "may_need", "critical"})
ATTENTION_RANK: dict[str, int] = {"": 0, "internal": 1, "may_need": 2, "critical": 3}

VERDICT_ACTIONS = frozenset({
    "launch_to_doing",
    "answer_and_resume",
    "pause_to_todo",
    "archive_proposal",
    "accept_to_done",
    "send_back",
    "set_attention",
})
ITEM_KINDS = frozenset({"question", "leftover"})
ITEM_RESOLUTIONS = frozenset({"answered", "none", "new_task", "think_task"})


def normalize_review_substage(
    substage: Any,
    *,
    from_doing: bool = False,
    is_delivery: bool = False,
) -> str:
    """Normalize Wave 1 ('clarify' | 'inspect' | 'ready_to_close') and Wave 2 ReviewStage values."""
    raw = str(substage or "").strip()
    if raw in CANONICAL_REVIEW_SUBSTAGES:
        return raw
    mapped = LEGACY_REVIEW_SUBSTAGE_MAP.get(raw)
    if mapped is not None:
        return mapped
    if is_delivery:
        return "to_accept"
    return "doing_blocked" if from_doing else "to_launch"


def _task_had_doing_work(task_row: dict[str, Any], state_rows: list[dict[str, str]]) -> bool:
    if str(task_row.get("status") or "").strip().lower() == "doing":
        return True
    if str(task_row.get("easy_taken_by") or "").strip():
        return True
    return any(str(r.get("agent_status") or "") == "doing" for r in state_rows)


class TaskOpIntegrityError(Exception):
    """A persisted row disagrees with the committed staged operation plan."""


class TakeoverConflictError(Exception):
    """Compare-and-swap failed on a takeover."""

    def __init__(self, detail: str, *, current_seq: int, owner_agent: str, agent_status: str) -> None:
        super().__init__(detail)
        self.detail = detail
        self.current_seq = current_seq
        self.owner_agent = owner_agent
        self.agent_status = agent_status


# ---------------------------------------------------------------------------
# Legacy review stamp helpers (preserved)
# ---------------------------------------------------------------------------


def pending_agent(row: dict[str, str]) -> str:
    agent = (row.get("agent_done_by") or "").strip()
    return agent if not row.get("archived_at") and not is_done(row.get("status")) and is_agent(agent) else ""


def can_review(row: dict[str, str]) -> bool:
    return (not row.get("archived_at") and not is_done(row.get("status"))
            and (bool(pending_agent(row)) or (row.get("status") or "").strip().lower() == "review"))


def stamp(row: dict[str, str]) -> dict[str, str]:
    return {key: row.get("agent_done_" + key) or "" for key in ("by", "at", "note")}


def versioned_stamp(row: dict[str, str]) -> dict[str, str]:
    has_report = bool(pending_agent(row))
    return {
        **stamp(row),
        "note_id": (row.get("handover_note_id") or "") if has_report else "",
        "version": (row.get("handover_note_version") or "") if has_report else "",
    }


def valid_stamp(value: object, *, legacy: bool = False) -> TypeGuard[dict[str, str]]:
    if not isinstance(value, dict) or not all(isinstance(v, str) for v in value.values()):
        return False
    return set(value) == STAMP_FIELDS or (legacy and set(value) == LEGACY_STAMP_FIELDS)


def matches(row: dict[str, str], expected: dict[str, str]) -> bool:
    current = versioned_stamp(row)
    if set(expected) == LEGACY_STAMP_FIELDS:
        return not current["note_id"] and stamp(row) == expected
    return current == expected


def new_return_id() -> str:
    return "rr_" + secrets.token_hex(16)


def pending_messages(row: dict[str, str]) -> list[dict[str, Any]]:
    try:
        parsed = json.loads(row.get("review_outbox") or "[]")
    except ValueError:
        return []
    return [item for item in parsed if isinstance(item, dict)] if isinstance(parsed, list) else []


def set_pending_messages(row: dict[str, str], pending: list[dict[str, Any]]) -> None:
    row["review_outbox"] = json.dumps(pending, ensure_ascii=False) if pending else ""


# ---------------------------------------------------------------------------
# Locking: bounded backup.BUSY + thread-reentrant task_domain.lock
# ---------------------------------------------------------------------------

_domain_local = threading.local()
_priority_lock = threading.Lock()
#: Guards the two names below. backup.BUSY is taken and given back by a task writer only while this is held,
#: so whoever finds it taken can tell a task writer from a backup.
_task_busy = threading.Condition()
_task_busy_owner: int | None = None
_task_busy_depth = 0
_task_busy_waiting = 0    # writers waiting for BUSY now


def _held_roots() -> dict[Path, int]:
    held = getattr(_domain_local, "held_roots", None)
    if held is None:
        held = {}
        _domain_local.held_roots = held
    return held


def task_domain_depth(data_root: Path) -> int:
    return _held_roots().get(Path(data_root).resolve(), 0)


@contextmanager
def acquire_task_domain_lock(data_root: Path) -> Iterator[None]:
    """Cross-process flock on <data_root>/task_domain.lock, reentrant within one thread."""
    root = Path(data_root).resolve()
    held = _held_roots()
    depth = held.get(root, 0)
    if depth > 0:
        held[root] = depth + 1
        try:
            yield
        finally:
            held[root] = depth
        return
    root.mkdir(parents=True, exist_ok=True)
    lock_file = root / TASK_DOMAIN_LOCK_NAME
    with acquire_flock(lock_file, mode="a"):
        held[root] = 1
        try:
            yield
        finally:
            held.pop(root, None)


def _busy(what: str) -> HTTPException:
    return HTTPException(status_code=503, detail=f"{what}; retry shortly.",
                         headers={"Retry-After": "2"})


@contextmanager
def acquire_backup_busy_for_task(*, timeout_s: float | None = None, gives_way_s: float | None = None) -> Iterator[None]:
    """Hold backup.BUSY for one task write: a short wait for a backup or restore, a longer one for another task writer.
    ``gives_way_s``: for work that is no write itself. The writers that wait go first, and it waits this long at most."""
    global _task_busy_owner, _task_busy_depth, _task_busy_waiting
    wait_s = TASK_BACKUP_BUSY_TIMEOUT_S if timeout_s is None else timeout_s
    me = threading.get_ident()
    deadline = time.monotonic() + (TASK_WRITER_LOCK_TIMEOUT_S if gives_way_s is None else gives_way_s)
    backup_since: float | None = None
    counted = False
    with _task_busy:
        try:
            while True:
                writer_first = _task_busy_owner is not None
                if backup.BUSY.acquire(blocking=False):
                    writer_first = gives_way_s is not None and _task_busy_waiting > 0 and _task_busy_owner != me
                    if not writer_first:
                        break
                    backup.BUSY.release()    # free, and a writer waits for it
                now = time.monotonic()
                if gives_way_s is None and not counted:
                    counted = True
                    _task_busy_waiting += 1
                if writer_first:
                    backup_since = None
                    if now >= deadline:
                        raise _busy("Another task write is still running")
                    _task_busy.wait(deadline - now)
                    continue
                backup_since = now if backup_since is None else backup_since
                if now - backup_since >= wait_s or (gives_way_s is not None and now >= deadline):
                    raise _busy("A backup or restore is in progress")
                _task_busy.wait(TASK_BACKUP_BUSY_POLL_S)    # a backup gives the lock back without a word here
        finally:
            if counted:
                _task_busy_waiting -= 1
                _task_busy.notify_all()    # refused or let in: work that gives way looks again
        if _task_busy_owner in (None, me):
            _task_busy_owner = me
            _task_busy_depth += 1
    try:
        yield
    finally:
        with _task_busy:
            if _task_busy_owner == me:
                _task_busy_depth -= 1
                if _task_busy_depth <= 0:
                    _task_busy_owner = None
                    _task_busy_depth = 0
            backup.BUSY.release()
            _task_busy.notify_all()


@contextmanager
def task_write_guard(store_or_root: "ViewStore | Path") -> Iterator[None]:
    root = store_or_root if isinstance(store_or_root, Path) else store_or_root.data_root
    with ExitStack() as held:
        with request_profile.stage(acquire_backup_busy_for_task):       # the wait: BUSY is no lock that records count
            held.enter_context(acquire_backup_busy_for_task())
        # Only the wait for this lock is «busy». A lock error from the write itself passes as it is.
        try:
            held.enter_context(acquire_task_domain_lock(root))
        except FileSafetyError as exc:
            raise _busy("Another task write is still running") from exc
        yield


# ---------------------------------------------------------------------------
# Priority normalization & #p1/#p2/#p3 chat tag adoption
# ---------------------------------------------------------------------------


def normalize_priority(value: Any, *, default: str = "") -> str:
    """Normalize canonical p1/p2/p3 and legacy high/med/low on input."""
    if value in (None, ""):
        return default
    if isinstance(value, (list, dict, bool)):
        raise HTTPException(
            status_code=422,
            detail="task.priority is one text value — use one of: p1, p2, p3",
        )
    raw = str(value).strip().lower()
    if not raw:
        return default
    mapped = PRIORITY_INPUT_MAP.get(raw)
    if mapped is None:
        raise HTTPException(
            status_code=422,
            detail=f"task.priority {value} is not a known value — use one of: p1, p2, p3",
        )
    return mapped


def priority_queue_of(value: Any) -> str:
    """Canonical read-side 3D queue coordinate: high->p1, med|''->p2, low->p3."""
    raw = str(value or "").strip().lower()
    if raw in ("p1", "high"):
        return "p1"
    if raw in ("p3", "low"):
        return "p3"
    return "p2"


def _priority_tag_id(agent_id: str, turn_n: int, kind: str, task_id: str) -> str:
    seed = f"{agent_id}|{turn_n}|{kind}|{task_id}".encode("utf-8")
    return "pq_" + hashlib.sha256(seed).hexdigest()[:8]


def _source_priority_tags(
    store: "ViewStore", start: str, *, from_disk: bool = True, chats: ReadChats | None = None,
) -> list[dict[str, Any]]:
    """The #p1 / #p2 / #p3 tags of the chats since ``start``.

    ``from_disk`` (every task write): the chats are listed from their
    folders, so a chat captured a moment ago counts. Without it (a read of
    the task list, which only rides past): the chats are the published list
    the store already holds; a chat not published yet is read on the next
    publication, or by the first task write, whichever comes first. Reading
    every chat's description from disk on each list cost the first list
    after a start more than a second.

    ``chats``: already read under the writer's lock (sessions.command_tags_of_chats). Then every chat is
    there and none is skipped; without it, old chats that no table knows a tag of are passed by unread.
    """
    from .sessions import first_operator_turn, forget_absent_chats, is_helper, kept_chats, stored_command_tags

    if chats is not None:
        first_turns = {str(meta["agent_id"]): first for meta, _tags in chats.tags if (first := first_operator_turn(meta))}
        known = [t for meta, found in chats.tags for t in found[1]
                 if t["at_ts"] >= start and t["turn"] >= first_turns.get(str(meta["agent_id"]), 0)]
        return sorted(known, key=lambda t: (t["at_ts"], t["capture_order"], t["agent_id"], t["turn"]))
    kept = kept_chats(store)
    captured = store.captured_agents() if from_disk else store.agent_snapshot()
    helpers = {str(a["agent_id"]) for a in captured if is_helper(a)}
    floors = {str(a["agent_id"]): first for a in captured if (first := first_operator_turn(a))}
    candidate_agents: set[str] | None = None
    try:
        candidate_agents = {
            str(r.get("agent_id") or "")
            for r in store.query(
                "SELECT DISTINCT agent_id FROM task_mentions WHERE role = 'user' AND at_ts >= ?",
                (start,),
            )
            if r.get("agent_id")
        }
    except Exception:  # noqa: BLE001 — fall back to full file check if derived tables are unavailable
        candidate_agents = None
    # What the tables know of the chats: the chats of the last publication, up to the time it read them.
    # Not view_mtime: a task write moves that without looking at one chat.
    published = {str(a["_chat_path"]) for a in store.agents()}   # the same publication as the two others
    fresh_cutoff_ns = max(int((store.stamps.get("chats", 0.0) - 60.0) * 1_000_000_000), 0)
    tags: list[dict[str, Any]] = []
    for meta in captured:
        agent = str(meta["agent_id"])
        if agent in helpers:
            continue
        path = Path(meta["_chat_path"])
        try:
            st = path.stat()
        except OSError:
            with store.command_tags_lock:
                store.command_tag_cache.pop(path, None)
            continue
        if (
            candidate_agents is not None
            and agent not in candidate_agents
            and str(path) in published
            and st.st_mtime_ns < fresh_cutoff_ns
            and path not in kept
        ):
            continue
        if (found := stored_command_tags(store, meta)) is None:
            continue
        floor = floors.get(agent, 0)
        tags.extend(t for t in found[1] if t["at_ts"] >= start and t["turn"] >= floor)
    if from_disk:
        forget_absent_chats(store, kept, captured)
    return sorted(tags, key=lambda t: (t["at_ts"], t["capture_order"], t["agent_id"], t["turn"]))


def adopt_priority_tags(
    store: "ViewStore", *, from_write: bool = False, chats: ReadChats | None = None,
) -> list[dict[str, str]]:
    """Apply #p1 / #p2 / #p3 tk_… chat tags while scanning chats strictly outside task_domain.lock."""
    from .sessions import with_session_ids
    from .thinklib import came_before, decidable, tag_key

    state_path = store.data_root / PRIORITY_STATE
    if from_write and not state_path.exists():
        return []
    # Its result skipped_older was written as "superseded" before; those rows stay and mean the same.
    ledger_path = store.data_root / PRIORITY_CSV
    with _priority_lock:
        start = nowlib.since_stamp(state_path, "#p1")
        if start is None:
            return []
        tags = _source_priority_tags(store, start, from_disk=from_write, chats=chats)
        if not tags:
            return []
        settled = {tag_key(r) for r in read_rows(ledger_path)}
        pending_initial = [tag for tag in tags if tag_key(tag) not in settled]
        if not pending_initial:
            return []
        if not from_write:
            # The published list only answered «is there anything new». What is applied is always what
            # the folders hold: a chat not published yet may carry a tag older or newer than these, and
            # applied later on its own it would stand over a newer one.
            tags = _source_priority_tags(store, start, from_disk=True)
            pending_initial = [tag for tag in tags if tag_key(tag) not in settled]
            if not pending_initial:
                return []
        if not (pending_initial := with_session_ids(store, pending_initial)):
            return []

    with acquire_task_domain_lock(store.data_root), _priority_lock:
        ledger = read_rows(ledger_path)
        settled = {tag_key(r) for r in ledger}
        # The tags were read before this lock: another write may have applied a newer one since.
        pending, applied = decidable(store, ledger, tags, [t for t in pending_initial if tag_key(t) not in settled], chats)
        if not pending:
            return []
        resume_task_ops_if_pending(store)
        ent = ENTITIES["task"]
        known = {str(r.get("id") or "") for r in read_rows(store.data_root / ent.csv)}
        added: list[dict[str, str]] = []
        final: dict[str, list[tuple[str, dict[str, str]]]] = {}
        for tag in pending:
            kind = str(tag["kind"] or "")
            agent = str(tag["agent_id"] or "")
            turn_n = as_int(tag["turn"])
            ids = [x for x in str(tag["tasks"] or "").split(",") if x]
            for tid in ids:
                rid = _priority_tag_id(agent, turn_n, kind, tid)
                if tid in known and came_before(tag, applied.get(tid)):
                    added.append({
                        "id": rid, "task_id": tid, "kind": kind, "project": str(tag["project"] or ""),
                        "agent_id": agent, "session_id": str(tag["session_id"] or ""), "turn": str(turn_n),
                        "at": str(tag["at_ts"] or ""), "applied_at": now_iso(), "result": "skipped_older",
                    })
                    continue
                row = {
                    "id": rid,
                    "task_id": tid,
                    "kind": kind,
                    "project": str(tag["project"] or ""),
                    "agent_id": agent,
                    "session_id": str(tag["session_id"] or ""),
                    "turn": str(turn_n),
                    "at": str(tag["at_ts"] or ""),
                    "applied_at": now_iso(),
                    "result": "unknown" if tid not in known else "",
                }
                added.append(row)
                if tid in known:
                    final.setdefault(tid, []).append((kind, row))
        changed: dict[str, list[tuple[str, str, str]]] = {}
        if final:
            def mutate(rows: list[dict[str, str]]) -> bool:
                hit = False
                for r in rows:
                    tid = r.get("id") or ""
                    if tid not in final:
                        continue
                    for level, led in final[tid]:
                        was = str(r.get("priority") or "")
                        if was != level:
                            r["priority"] = level
                            changed.setdefault(tid, []).append(("priority", was, level))
                            led["result"] = "set"
                            hit = True
                        else:
                            led["result"] = "already"
                return hit

            rewrite_rows(store.data_root / ent.csv, ent.columns, mutate)
        for r in added:
            r["result"] = r["result"] or "already"
        for tid, ch in changed.items():
            taskevents.append_events(store, tid, "operator", ch)

        def record_ledger(rows: list[dict[str, str]]) -> bool:
            have = {r.get("id") for r in rows}
            new = [r for r in added if r["id"] not in have]
            rows.extend(new)
            return bool(new)

        rewrite_rows(ledger_path, PRIORITY_COLUMNS, record_ledger)
        store.rebuild_tasks()
        return added


# ---------------------------------------------------------------------------
# Deterministic IDs (no clock dependency)
# ---------------------------------------------------------------------------


def _hex_sha(text: str, length: int) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:length]


def op_id_for_key(request_key: str) -> str:
    return "op_" + request_key[:24]


def state_id_for(task_id: str, op_id: str) -> str:
    return "tas_" + _hex_sha(f"{task_id}:{op_id}:state", 12)


def assess_id_for(task_id: str, op_id: str) -> str:
    return "tka_" + _hex_sha(f"{task_id}:{op_id}:assess", 12)


def submission_id_for(task_id: str, op_id: str) -> str:
    return "sub_" + _hex_sha(f"{task_id}:{op_id}:sub", 12)


def legacy_submission_id_for(row: dict[str, Any]) -> str:
    tid = str(row.get("id") or "")
    by = str(row.get("agent_done_by") or "")
    at = str(row.get("agent_done_at") or "")
    nid = str(row.get("handover_note_id") or "")
    nver = str(row.get("handover_note_version") or "")
    is_rev = str(row.get("status") or "").strip().lower() == "review"
    return "sub_leg_" + _hex_sha(f"{tid}|{by}|{at}|{nid}|{nver}|{is_rev}", 12)


def item_id_for(submission_id: str, item_kind: str, position: int) -> str:
    return "thi_" + _hex_sha(f"{submission_id}:{item_kind}:{position}", 12)


def item_event_id_for(op_id: str, item_id: str, event_kind: str) -> str:
    return "the_" + _hex_sha(f"{op_id}:{item_id}:{event_kind}", 12)


def status_event_id_for(task_id: str, op_id: str) -> str:
    return "ev_" + _hex_sha(f"{task_id}:{op_id}:status", 10)


def history_event_id_for(task_id: str, op_id: str, idx: int) -> str:
    return "ev_" + _hex_sha(f"{task_id}:{op_id}:hist:{idx}", 10)


def spawned_task_id_for(op_id: str, item_id: str, taken_ids: set[str]) -> str:
    attempt = 0
    while attempt < MAX_SPAWN_ATTEMPTS:
        candidate = "tk_" + _hex_sha(f"spawn:{op_id}:{item_id}:{attempt}", 8)
        if candidate not in taken_ids:
            return candidate
        attempt += 1
    return "tk_" + _hex_sha(f"spawn:{op_id}:{item_id}:{attempt}", 8)


def return_key_for(op_id: str, task_id: str, msg_idx: int = 0) -> str:
    return "rr_" + _hex_sha(f"ret:{op_id}:{task_id}:{msg_idx}", 32)


def cancel_return_key_for(undo_op_id: str, target_return_key: str) -> str:
    return "rr_" + _hex_sha(f"undo:{undo_op_id}:{target_return_key}", 32)


def note_request_id_for(task_id: str, op_id: str) -> str:
    return "task_report:" + _hex_sha(f"{task_id}:{op_id}", 32)


def entry_id_for(task_id: str, op_id: str, sub_idx: int = 0) -> str:
    return "tke_" + _hex_sha(f"{task_id}:{op_id}:entry:{sub_idx}", 12)


def item_comment_id_for(task_id: str, op_id: str, idx: int) -> str:
    return "tkc_" + _hex_sha(f"{task_id}:{op_id}:cmt:{idx}", 12)


def cc_batch_id_for(op_id: str) -> str:
    return "ccb_" + _hex_sha(f"ccbatch:{op_id}", 12)


def cc_batch_event_id_for(op_id: str, event_kind: str = "opened") -> str:
    return "cbe_" + _hex_sha(f"ccbatch:{op_id}:{event_kind}", 12)


def batch_note_request_id_for(op_id: str) -> str:
    return "cc_batch:" + _hex_sha(f"ccbatch:{op_id}", 32)


# ---------------------------------------------------------------------------
# Staged Journal write_requests/task_ops/<task_id>/<op_id>.json & Recovery
# ---------------------------------------------------------------------------


_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,95}$")
_SAFE_OP_ID_RE = re.compile(r"^op_[A-Za-z0-9_-]{1,80}$")


def task_ops_root(data_root: Path) -> Path:
    return Path(data_root) / TASK_OPS_REL


def _validate_op_file(data_root: Path, task_id: str, op_id: str, suffix: str = ".json") -> Path:
    if (
        not isinstance(task_id, str)
        or not _SAFE_SEGMENT_RE.fullmatch(task_id)
        or not isinstance(op_id, str)
        or not _SAFE_OP_ID_RE.fullmatch(op_id)
    ):
        raise HTTPException(status_code=422, detail="invalid task_id or op_id")
    root = task_ops_root(data_root)
    resolved = docs_md.resolve_under(root, f"{task_id}/{op_id}{suffix}")
    if resolved is None:
        raise HTTPException(status_code=422, detail="invalid task_id or op_id")
    return resolved


def _op_path(data_root: Path, task_id: str, op_id: str) -> Path:
    return _validate_op_file(data_root, task_id, op_id, ".json")


def _corrupt_path(data_root: Path, task_id: str, op_id: str) -> Path:
    return _validate_op_file(data_root, task_id, op_id, ".corrupt.json")


def _quarantined_op(data_root: Path, task_id: str) -> str:
    if not isinstance(task_id, str) or not _SAFE_SEGMENT_RE.fullmatch(task_id):
        return ""
    folder = docs_md.resolve_under(task_ops_root(data_root), task_id)
    if folder is None or not folder.is_dir():
        return ""
    for path in sorted(folder.glob("*.corrupt.json")):
        if path.is_file():
            return path.name.removesuffix(".corrupt.json")
    return ""


def check_task_quarantine(data_root: Path, task_id: str) -> None:
    bad_op = _quarantined_op(data_root, task_id)
    if bad_op:
        raise HTTPException(
            status_code=409,
            detail=f"task {task_id} has an unrecovered operation {bad_op}; check doctor",
        )


def _quarantine_op(data_root: Path, task_id: str, op_id: str, error: str) -> None:
    marker = _corrupt_path(data_root, task_id, op_id)
    try:
        atomic_write_json(marker, {
            "op_id": op_id,
            "task_id": task_id,
            "error": error,
            "at": now_iso(),
        })
    except OSError as exc:
        log.warning("cannot write quarantine marker %s: %s", marker, exc)
    log.warning("quarantined task %s operation %s: %s", task_id, op_id, error)


def _read_existing_op(data_root: Path, task_id: str, op_id: str, payload_hash: str) -> dict[str, Any] | None:
    path = _op_path(data_root, task_id, op_id)
    if not path.is_file():
        return None
    prior = safe_read_json(path, retries=0)
    if not isinstance(prior, dict):
        raise TaskOpIntegrityError(f"invalid operation record {path.name}")
    if prior.get("payload_hash") != payload_hash:
        raise writekeys.conflict()
    return prior


def _project_append_rows(
    csv_path: Path,
    columns: tuple[str, ...],
    planned_rows: list[dict[str, str]],
    pk_col: str,
) -> None:
    if not planned_rows:
        return
    existing_rows = read_rows_for_write(csv_path)
    by_pk = {str(r.get(pk_col) or ""): r for r in existing_rows if r.get(pk_col)}
    to_append: list[dict[str, str]] = []
    for planned in planned_rows:
        pk = str(planned.get(pk_col) or "")
        if not pk:
            raise TaskOpIntegrityError(f"planned row for {csv_path.name} has empty {pk_col}")
        stored = by_pk.get(pk)
        if stored is not None:
            for col in columns:
                if str(stored.get(col) or "") != str(planned.get(col) or ""):
                    raise TaskOpIntegrityError(
                        f"{csv_path.name} row {pk} differs in column {col}: "
                        f"stored={stored.get(col)!r} planned={planned.get(col)!r}"
                    )
        else:
            to_append.append({col: str(planned.get(col) or "") for col in columns})
    for row in to_append:
        csvio.append_row(csv_path, columns, row)


def _project_spawned_tasks(data_root: Path, spawned_specs: list[dict[str, Any]]) -> None:
    if not spawned_specs:
        return
    ent = ENTITIES["task"]
    csv_path = data_root / ent.csv
    existing_rows = read_rows_for_write(csv_path)
    by_id = {str(r.get("id") or ""): r for r in existing_rows if r.get("id")}
    for spec in spawned_specs:
        row = spec.get("row")
        doc_text = str(spec.get("doc_text") or "")
        if not isinstance(row, dict) or not row.get("id"):
            raise TaskOpIntegrityError("invalid spawned task specification")
        cid = str(row["id"])
        md_ref = str(row.get("md_ref") or "")
        if md_ref:
            md_path = docs_md.resolve_under(data_root, md_ref)
            if md_path is None:
                raise TaskOpIntegrityError(f"spawned task {cid} md_ref escapes data root")
            if not md_path.is_file() and doc_text:
                md_path.parent.mkdir(parents=True, exist_ok=True)
                atomic_write(md_path, doc_text)
        stored = by_id.get(cid)
        if stored is not None:
            for check_col in ("project", "title", "origin"):
                if str(stored.get(check_col) or "") != str(row.get(check_col) or ""):
                    raise TaskOpIntegrityError(f"spawned task {cid} conflicts on {check_col}")
        else:
            csvio.append_if_absent(csv_path, ent.columns, {c: str(row.get(c) or "") for c in ent.columns})
            by_id[cid] = row


def _write_handover_note_for_op(
    data_root: Path,
    store: "ViewStore | None",
    note_plan: dict[str, Any],
) -> tuple[str, str]:
    from . import chatstore
    from .db import ViewStore

    note_kind = str(note_plan.get("kind") or "report")
    raw_agent = str(note_plan.get("agent_id") or "")
    agent = raw_agent if is_agent(raw_agent) else ("coordinator" if note_kind == "review" else "")
    project = str(note_plan.get("project") or "")
    task_id = str(note_plan.get("task_id") or "")
    text = str(note_plan.get("text") or "")
    title = str(note_plan.get("title") or "")
    req_id = str(note_plan.get("note_request_id") or "")
    existing_note_id = str(note_plan.get("existing_note_id") or "")
    if not is_agent(agent) or not chatstore.is_code(project) or not (data_root / "projects" / project).is_dir():
        return "", ""
    active_store = store if store is not None else ViewStore(data_root)

    if note_kind == "review":
        review_body: dict[str, Any] = {
            "agent_id": agent,
            "project": project,
            "kind": "review",
            "text": text,
            "request_id": req_id,
        }
        if title:
            review_body["title"] = title
        if existing_note_id:
            review_body["id"] = existing_note_id
        try:
            written = notelib.write(active_store, review_body)
            return str(written["id"]), str(written["version"])
        except notelib.NoteRefused as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None

    def same_report(row: dict[str, str]) -> bool:
        return (
            not row.get("archived_at")
            and row.get("project") == project
            and row.get("task_id") == task_id
            and row.get("agent_id") == agent
            and notelib.kind_of(row) == "report"
        )
    body: dict[str, Any] = {
        "agent_id": agent,
        "project": project,
        "kind": "report",
        "task_id": task_id,
        "text": text,
        "request_id": req_id,
    }
    old = notelib.row_of(active_store, existing_note_id) if existing_note_id else None
    if old and same_report(old):
        if notelib.text_of(active_store, old) == text:
            return existing_note_id, str(len(notelib.versions_of(active_store, existing_note_id)) or 1)
        body["id"] = existing_note_id
    else:
        for draft in reversed(notelib.all_rows(active_store)):
            if same_report(draft) and notelib.text_of(active_store, draft) == text:
                return draft["id"], str(len(notelib.versions_of(active_store, draft["id"])) or 1)
    try:
        written = notelib.write(active_store, body, report_for=task_id)
        return str(written["id"]), str(written["version"])
    except notelib.NoteRefused as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


def _bind_note_into_op(op_record: dict[str, Any], note_id: str, note_version: str) -> None:
    op_record["bound_note_id"] = note_id
    op_record["bound_note_version"] = note_version
    for item in op_record.get("handover_item_rows") or []:
        if item.get("event_kind") == "opened":
            item["note_id"] = note_id
            item["note_version"] = note_version
    for st in op_record.get("state_rows") or []:
        st["note_id"] = note_id
        st["note_version"] = note_version
    if note_id:
        for erow in op_record.get("entry_rows") or []:
            if erow.get("kind") == "delivery":
                try:
                    ev_list = json.loads(erow.get("evidence_json") or "[]")
                except ValueError:
                    ev_list = []
                if isinstance(ev_list, list) and not any(
                    isinstance(x, dict) and x.get("kind") == "note" and x.get("value") == note_id
                    for x in ev_list
                ):
                    ev_list.insert(0, {"label": "Handover note", "value": note_id, "kind": "note"})
                    erow["evidence_json"] = json.dumps(ev_list, ensure_ascii=False)
        for brow in op_record.get("cc_batch_rows") or []:
            brow["note_id"] = note_id
        for crow in op_record.get("item_comment_rows") or []:
            if crow.get("batch_note_id") == "__PENDING_BATCH_NOTE__":
                crow["batch_note_id"] = note_id
    task_changes = op_record.get("task_changes")
    if isinstance(task_changes, dict) and "handover_note_id" in task_changes:
        task_changes["handover_note_id"] = note_id
        task_changes["handover_note_version"] = note_version
    rec = op_record.get("report_receipt")
    if isinstance(rec, dict):
        rec["result"] = note_id
    resp = op_record.get("response")
    if isinstance(resp, dict):
        if "handover_note_id" in resp:
            resp["handover_note_id"] = note_id
            if isinstance(resp.get("agent_state"), dict):
                resp["agent_state"]["note_id"] = note_id
                resp["agent_state"]["note_version"] = as_int(note_version)
        if "note_id" in resp:
            resp["note_id"] = note_id
        if isinstance(resp.get("batch"), dict) and "note_id" in resp["batch"]:
            resp["batch"]["note_id"] = note_id


def _project_task_delta(
    data_root: Path,
    op_record: dict[str, Any],
    *,
    task_rewrite_rows: Callable[..., bool] | None = None,
) -> None:
    """Delta-project ONLY the operation's own fields onto tasks.csv (Condition 1)."""
    task_changes: dict[str, str] = op_record.get("task_changes") or {}
    report_rec: dict[str, Any] | None = op_record.get("report_receipt")
    outbox_add: list[dict[str, Any]] = op_record.get("outbox_add") or []
    outbox_replace: list[dict[str, Any]] = op_record.get("outbox_replace") or []
    archive_spec: dict[str, Any] | None = op_record.get("archive_children")
    if not task_changes and not report_rec and not outbox_add and not outbox_replace and not archive_spec:
        return

    task_id = str(op_record["task_id"])
    ent = ENTITIES["task"]
    csv_path = data_root / ent.csv
    do_rewrite = task_rewrite_rows if task_rewrite_rows is not None else rewrite_rows

    def mutate(rows: list[dict[str, str]]) -> bool:
        target = next((r for r in rows if r.get("id") == task_id), None)
        if target is None:
            raise TaskOpIntegrityError(f"task {task_id} missing from {ent.csv} during op {op_record['op_id']}")
        changed = False
        if isinstance(archive_spec, dict):
            cids = set(archive_spec.get("ids") or [])
            cstamp = str(archive_spec.get("stamp") or "")
            if cids and cstamp:
                for r in rows:
                    if r.get("id") in cids and not r.get("archived_at"):
                        r["archived_at"] = cstamp
                        changed = True
        if report_rec is not None:
            rkey = str(report_rec["key"])
            accepted_ns = int(report_rec["accepted_at_ns"])
            r_payload = str(report_rec.get("payload_tag") or "")
            r_result = str(report_rec.get("result") or "")
            r_events = report_rec.get("events") or []
            receipts = taskretry.recent(target.get("report_receipts", ""), accepted_ns, keep_prefix="request:")
            if rkey in receipts:
                existing_rec = receipts[rkey]
                if r_payload and existing_rec.document_patch != r_payload:
                    raise TaskOpIntegrityError(f"report receipt {rkey} payload mismatch on {task_id}")
                # Delta-verify only if no later op overwrote our own fields; unrelated
                # columns (think_at, position, lane, priority) are never touched or compared!
                return False
            for col, val in task_changes.items():
                if str(target.get(col) or "") != str(val):
                    target[col] = str(val)
                    changed = True
            if op_record.get("advance_stack_from"):
                old_st = str(op_record["advance_stack_from"])
                advance_stack_head(rows, target, old_st, str(op_record.get("at") or now_iso()))
            receipts[rkey] = taskretry.Receipt(accepted_ns, r_result, r_events, r_payload)
            alias_key = str(report_rec.get("alias_key") or "")
            if alias_key:
                receipts[alias_key] = receipts[rkey]._replace(
                    document_patch=str(report_rec.get("alias_patch") or ""),
                )
            target["report_receipts"] = taskretry.dump(receipts)
            return True

        for col, val in task_changes.items():
            if str(target.get(col) or "") != str(val):
                target[col] = str(val)
                changed = True

        if op_record.get("advance_stack_from"):
            old_st = str(op_record["advance_stack_from"])
            if advance_stack_head(rows, target, old_st, str(op_record.get("at") or now_iso())):
                changed = True

        if outbox_add or outbox_replace:
            outbox = pending_messages(target)
            before_json = json.dumps(outbox, ensure_ascii=False, sort_keys=True)
            existing_ids = {str(m.get("id") or "") for m in outbox}
            for item in outbox_add:
                mid = str(item.get("id") or "")
                if mid and mid not in existing_ids and msgledger.find_return(data_root, mid) is None:
                    outbox.append(item)
                    existing_ids.add(mid)
            for repl in outbox_replace:
                tkey = str(repl.get("target_key") or "")
                ckey = str(repl.get("id") or "")
                outbox = [m for m in outbox if str(m.get("id") or "") != tkey]
                if ckey and not any(str(m.get("id") or "") == ckey for m in outbox):
                    # Check whether compensation/suppression already committed in sp.sqlite
                    done_in_db = (
                        msgledger.find_return(data_root, ckey) is not None
                        or (
                            (ret := msgledger.find_return(data_root, tkey)) is not None
                            and ret.get("delivered_via") == "cancelled"
                        )
                    )
                    if not done_in_db:
                        outbox.append(repl)
            after_json = json.dumps(outbox, ensure_ascii=False, sort_keys=True)
            if after_json != before_json:
                set_pending_messages(target, outbox)
                changed = True
        return changed

    do_rewrite(csv_path, ent.columns, mutate)


def _peek_next_stack_head(
    rows: list[dict[str, str]],
    target: dict[str, str],
    old_status: str,
    stamp_iso: str,
) -> str:
    stack_id = str(target.get("stack_id") or "").strip()
    if not stack_id or not old_status:
        return ""

    def order_key(card: dict[str, str]) -> float:
        try:
            return float(card.get("position") or 0)
        except ValueError:
            return 0.0

    target_id = str(target.get("id") or "")
    candidates = [
        card for card in rows
        if card is not target
        and str(card.get("id") or "") != target_id
        and str(card.get("stack_id") or "") == stack_id
        and str(card.get("status") or "") == old_status
        and not (card.get("archived_at") or "")
    ]
    if not candidates:
        return ""
    head = min(candidates, key=order_key)
    if str(head.get("stack_head_at") or "") == stamp_iso:
        return ""
    return str(head.get("id") or "")


def advance_stack_head(
    rows: list[dict[str, str]],
    target: dict[str, str],
    old_status: str,
    stamp_iso: str,
) -> str:
    """Promote the lowest-position remaining card in target's stack; return its id or ''."""
    stack_id = str(target.get("stack_id") or "").strip()
    if not stack_id or not old_status:
        return ""

    def order_key(card: dict[str, str]) -> float:
        try:
            return float(card.get("position") or 0)
        except ValueError:
            return 0.0

    candidates = [
        card for card in rows
        if card is not target
        and str(card.get("stack_id") or "") == stack_id
        and str(card.get("status") or "") == old_status
        and not (card.get("archived_at") or "")
    ]
    if not candidates:
        return ""
    head = min(candidates, key=order_key)
    if str(head.get("stack_head_at") or "") == stamp_iso:
        return ""
    head["stack_head_at"] = stamp_iso
    return str(head.get("id") or "")


def _validate_op_record(record: Any, expected_task_id: str, filename: str) -> dict[str, Any]:
    if not isinstance(record, dict):
        raise TaskOpIntegrityError(f"{filename} is not a JSON object")
    op_id = record.get("op_id")
    task_id = record.get("task_id")
    stage = record.get("stage")
    if not isinstance(op_id, str) or not op_id.startswith("op_"):
        raise TaskOpIntegrityError(f"{filename} has invalid op_id")
    if task_id != expected_task_id:
        raise TaskOpIntegrityError(f"{filename} task_id {task_id!r} != folder {expected_task_id!r}")
    if stage not in ("committed_intent", "note_bound", "projected"):
        raise TaskOpIntegrityError(f"{filename} has unknown stage {stage!r}")
    for list_key in (
        "spawned_tasks",
        "assessment_rows",
        "handover_item_rows",
        "state_rows",
        "entry_rows",
        "item_comment_rows",
        "participant_rows",
        "cc_batch_rows",
        "event_rows",
    ):
        val = record.get(list_key)
        if val is not None and not isinstance(val, list):
            raise TaskOpIntegrityError(f"{filename} field {list_key} is not a list")
    if record.get("task_changes") is not None and not isinstance(record.get("task_changes"), dict):
        raise TaskOpIntegrityError(f"{filename} field task_changes is not an object")
    if record.get("archive_note") is not None and not isinstance(record.get("archive_note"), dict):
        raise TaskOpIntegrityError(f"{filename} field archive_note is not an object")
    return record


def _board_sync_guard_landed(data_root: Path, task_id: str, guard: dict[str, Any]) -> bool:
    task_row = read_task_row(data_root, task_id, for_write=True)
    if task_row is None:
        return False
    if "done_move" in guard:
        mark = str(guard["done_move"] or "")
        return bool(mark) and str(task_row.get(DONE_MOVE_COLUMN) or "") in (mark, mark + DONE_MOVE_REOPENED)
    return all(str(task_row.get(col) or "") == str(val) for col, val in guard.items())


def _project_event_rows(data_root: Path, planned_rows: list[dict[str, str]]) -> None:
    if not planned_rows:
        return
    raw_rows = [
        [str(row.get(col) or "") for col in TASK_EVENT_COLUMNS]
        for row in planned_rows
    ]
    taskevents.append_rows_raw(
        data_root / "task_events.csv",
        TASK_EVENT_COLUMNS,
        raw_rows,
        unique_by="event_id",
        replace_receipt=False,
    )


@request_profile.staged
def _apply_op_projections(
    data_root: Path,
    op_record: dict[str, Any],
    *,
    store: "ViewStore | None" = None,
    task_rewrite_rows: Callable[..., bool] | None = None,
) -> None:
    task_id = str(op_record["task_id"])
    op_id = str(op_record["op_id"])
    op_file = _op_path(data_root, task_id, op_id)

    if op_record.get("op_kind") == "board_sync" and isinstance(op_record.get("board_sync_guard"), dict):
        if not _board_sync_guard_landed(data_root, task_id, op_record["board_sync_guard"]):
            op_record["state_rows"] = []
            op_record["handover_item_rows"] = []
            op_record["entry_rows"] = []
            op_record["event_rows"] = []
            op_record["aborted_before_csv"] = True
            op_record["stage"] = "projected"
            atomic_write_json(op_file, op_record)
            return

    if op_record.get("stage") == "committed_intent" and isinstance(op_record.get("note_plan"), dict):
        note_id, note_ver = _write_handover_note_for_op(data_root, store, op_record["note_plan"])
        _bind_note_into_op(op_record, note_id, note_ver)
        op_record["stage"] = "note_bound"
        atomic_write_json(op_file, op_record)

    _project_spawned_tasks(data_root, op_record.get("spawned_tasks") or [])
    _project_append_rows(
        data_root / TASK_ASSESSMENTS_CSV,
        TASK_ASSESSMENT_COLUMNS,
        op_record.get("assessment_rows") or [],
        "id",
    )
    _project_append_rows(
        data_root / TASK_HANDOVER_ITEMS_CSV,
        TASK_HANDOVER_ITEM_COLUMNS,
        op_record.get("handover_item_rows") or [],
        "event_id",
    )
    _project_append_rows(
        data_root / TASK_ENTRIES_CSV,
        TASK_ENTRY_COLUMNS,
        op_record.get("entry_rows") or [],
        "entry_id",
    )
    _project_append_rows(
        data_root / TASK_ITEM_COMMENTS_CSV,
        TASK_ITEM_COMMENT_COLUMNS,
        op_record.get("item_comment_rows") or [],
        "comment_id",
    )
    _project_append_rows(
        data_root / taskteam.PARTICIPANTS_CSV,
        TASK_PARTICIPANT_COLUMNS,
        op_record.get("participant_rows") or [],
        "id",
    )
    _project_append_rows(
        data_root / CONTROL_CENTER_BATCHES_CSV,
        CONTROL_CENTER_BATCH_COLUMNS,
        op_record.get("cc_batch_rows") or [],
        "event_id",
    )
    _project_append_rows(
        data_root / TASK_AGENT_STATE_CSV,
        TASK_AGENT_STATE_COLUMNS,
        op_record.get("state_rows") or [],
        "id",
    )
    _project_task_delta(data_root, op_record, task_rewrite_rows=task_rewrite_rows)
    arch_note = op_record.get("archive_note")
    if isinstance(arch_note, dict):
        arch_nid = str(arch_note.get("note_id") or "")
        arch_stamp = str(arch_note.get("stamp") or "")
        note_ent = ENTITIES["note"]
        notes_csv = data_root / note_ent.csv
        if arch_nid and arch_stamp and notes_csv.is_file():
            def _archive_batch_note(nrows: list[dict[str, str]]) -> bool:
                for nr in nrows:
                    if nr.get("id") == arch_nid and not str(nr.get("archived_at") or "").strip():
                        nr["archived_at"] = arch_stamp
                        return True
                return False

            rewrite_rows(notes_csv, note_ent.columns, _archive_batch_note)
    _project_event_rows(data_root, op_record.get("event_rows") or [])
    op_record["stage"] = "projected"
    atomic_write_json(op_file, op_record)


def resume_task_ops_root(
    data_root: Path,
    *,
    store: "ViewStore | None" = None,
    target_task_id: str = "",
    only_board_sync: bool = False,
) -> bool:
    """Global replay of unfinished staged task operations under task_domain.lock."""
    root = Path(data_root)
    ops_base = task_ops_root(root)
    if not ops_base.is_dir():
        return False
    replayed_any = False
    with acquire_task_domain_lock(root):
        try:
            task_dirs = sorted(
                p for p in ops_base.iterdir()
                if p.is_dir() and not p.is_symlink() and not p.name.startswith(("_", "."))
            )
        except OSError:
            task_dirs = []
        for task_dir in task_dirs:
            tid = task_dir.name
            if _quarantined_op(root, tid):
                continue
            pending: list[tuple[tuple[int, int, str], Path, dict[str, Any]]] = []
            quarantined_now = False
            for path in sorted(task_dir.iterdir()):
                name = path.name
                if (
                    not path.is_file()
                    or name.startswith(".")
                    or not name.endswith(".json")
                    or name.endswith(".corrupt.json")
                ):
                    continue
                op_id_guess = name.removesuffix(".json")
                try:
                    raw = safe_read_json(path, retries=0)
                    rec = _validate_op_record(raw, tid, name)
                except (ValueError, TaskOpIntegrityError) as exc:
                    _quarantine_op(root, tid, op_id_guess, f"{type(exc).__name__}: {exc}")
                    quarantined_now = True
                    break
                except OSError:
                    continue
                if rec.get("stage") == "projected":
                    continue
                if only_board_sync and rec.get("op_kind") != "board_sync":
                    continue
                sort_key = (as_int(rec.get("seq")), as_int(rec.get("accepted_at_ns")), str(rec["op_id"]))
                pending.append((sort_key, path, rec))
            if quarantined_now or not pending:
                continue
            for _key, _path, rec in sorted(pending, key=lambda item: item[0]):
                try:
                    _apply_op_projections(root, rec, store=store)
                    replayed_any = True
                except (TaskOpIntegrityError, csvio.DamagedFile, ValueError, HTTPException) as exc:
                    reason_txt = (
                        f"{type(exc).__name__}({exc.status_code}): {exc.detail}"
                        if isinstance(exc, HTTPException)
                        else f"{type(exc).__name__}: {exc}"
                    )
                    _quarantine_op(root, tid, str(rec.get("op_id") or "op_unknown"), reason_txt)
                    break
        if replayed_any and store is not None:
            store.rebuild()
        if target_task_id:
            check_task_quarantine(root, target_task_id)
    return replayed_any


def has_unfinished_task_ops(data_root: Path, *, only_board_sync: bool = False) -> bool:
    """Lock-free precheck so quiescent GET reads never acquire task_domain.lock."""
    ops_base = task_ops_root(Path(data_root))
    if not ops_base.is_dir():
        return False
    try:
        task_dirs = [
            p for p in ops_base.iterdir()
            if p.is_dir() and not p.is_symlink() and not p.name.startswith(("_", "."))
        ]
    except OSError:
        return False
    for task_dir in task_dirs:
        if _quarantined_op(Path(data_root), task_dir.name):
            continue
        try:
            entries = list(task_dir.iterdir())
        except OSError:
            continue
        for path in entries:
            name = path.name
            if not path.is_file() or name.startswith(".") or not name.endswith(".json") or name.endswith(".corrupt.json"):
                continue
            try:
                raw = safe_read_json(path, retries=0)
            except (OSError, ValueError):
                if not only_board_sync:
                    return True
                continue
            if not isinstance(raw, dict):
                if not only_board_sync:
                    return True
                continue
            if raw.get("stage") != "projected":
                if not only_board_sync or raw.get("op_kind") == "board_sync":
                    return True
    return False


@request_profile.staged
def resume_task_ops(store: "ViewStore", target_task_id: str = "") -> bool:
    return resume_task_ops_root(store.data_root, store=store, target_task_id=target_task_id)


def resume_task_ops_if_pending(store: "ViewStore", target_task_id: str = "") -> bool:
    if not has_unfinished_task_ops(store.data_root):
        return False
    return resume_task_ops(store, target_task_id=target_task_id)


def resume_board_sync_ops_if_pending(store: "ViewStore", target_task_id: str = "") -> bool:
    if not has_unfinished_task_ops(store.data_root, only_board_sync=True):
        return False
    return resume_task_ops_root(
        store.data_root,
        store=store,
        target_task_id=target_task_id,
        only_board_sync=True,
    )


def doctor_task_ops(data_root: Path) -> list[dict[str, Any]]:
    """Scan write_requests/task_ops for .corrupt.json quarantines and stale intents."""
    ops_base = task_ops_root(data_root)
    if not ops_base.is_dir():
        return []
    issues: list[dict[str, Any]] = []
    now_s = time.time()
    for task_dir in sorted(
        p for p in ops_base.iterdir()
        if p.is_dir() and not p.is_symlink() and not p.name.startswith(("_", "."))
    ):
        tid = task_dir.name
        for path in sorted(task_dir.iterdir()):
            if not path.is_file() or path.name.startswith(".") or not path.name.endswith(".json"):
                continue
            rel = f"{TASK_OPS_REL}/{tid}/{path.name}"
            if path.name.endswith(".corrupt.json"):
                try:
                    info = safe_read_json(path, retries=0)
                except (OSError, ValueError):
                    info = {}
                op_id = str((info if isinstance(info, dict) else {}).get("op_id") or path.name.removesuffix(".corrupt.json"))
                err = str((info if isinstance(info, dict) else {}).get("error") or "unrecovered operation")
                issues.append({
                    "severity": "error",
                    "kind": "corrupt-task-op",
                    "file": rel,
                    "id": tid,
                    "detail": f"task {tid} is quarantined by {op_id}: {err}",
                })
                continue
            try:
                st = path.stat()
                rec = safe_read_json(path, retries=0)
            except (OSError, ValueError):
                continue
            if isinstance(rec, dict) and rec.get("stage") != "projected" and (now_s - st.st_mtime) > STALE_TASK_OP_SECONDS:
                issues.append({
                    "severity": "warning",
                    "kind": "stale-task-op",
                    "file": rel,
                    "id": tid,
                    "detail": f"task {tid} has unfinished operation {rec.get('op_id', path.stem)} in stage {rec.get('stage')!r}",
                })
    return issues


# ---------------------------------------------------------------------------
# 4D State Materialization, Effective Origin, Auto Complexity & Enrichment
# ---------------------------------------------------------------------------


def compute_effective_origin(
    row: dict[str, Any],
    now_task_ids: set[str],
    birth_events: list[dict[str, str]],
) -> str:
    """Immutable birth origin ('human' | 'agent') without looking at status/lane/lane_kind."""
    explicit = str(row.get("origin") or "").strip().lower()
    if explicit in ("human", "agent"):
        return explicit
    tid = str(row.get("id") or "")
    if tid in now_task_ids:
        return "human"
    creator = str(row.get("agent_id") or "").strip()
    if creator in ("operator", "board", ""):
        return "human"
    if birth_events:
        has_now_verb = any(str(e.get("field") or "") in ("started", "filed") for e in birth_events)
        first = birth_events[0]
        first_actor = str(first.get("actor") or "").strip()
        first_field = str(first.get("field") or "").strip()
        first_old = str(first.get("old_value") or "").strip()
        first_new = str(first.get("new_value") or "").strip()
        is_operator_birth = (
            first_actor in ("operator", "board")
            and first_old == ""
            and first_field in ("started", "filed", "created_origin", "status")
            and first_new != "agent"
        )
        if has_now_verb or is_operator_birth:
            return "human"
    if is_agent(creator):
        return "agent"
    return "human"


def synthesized_baseline(row: dict[str, Any], *, eff_attention: str = "may_need") -> dict[str, str]:
    """Virtual seq=0 baseline for pre-migration tasks; returns seq='0'."""
    _ = eff_attention
    base = {col: "" for col in TASK_AGENT_STATE_COLUMNS}
    base["task_id"] = str(row.get("id") or "")
    base["seq"] = "0"
    if can_review(row):
        owner = pending_agent(row)
        has_report = bool(owner) or bool(str(row.get("handover_note_id") or "").strip())
        substage = "to_accept" if has_report else normalize_review_substage(
            "",
            from_doing=bool(str(row.get("easy_taken_by") or "").strip()),
            is_delivery=True,
        )
        base.update(
            agent_status="review",
            agent_substage=substage,
            transition_kind="report_done",
            reason=str(row.get("agent_done_note") or ""),
            submission_id=legacy_submission_id_for(row),
            note_id=str(row.get("handover_note_id") or "") if owner else "",
            note_version=str(row.get("handover_note_version") or "0") if owner else "0",
            owner_agent=owner,
            role="handed_over" if owner else "",
            ball="operator",
            at=str(row.get("agent_done_at") or row.get("agent_moved_at") or ""),
            actor=owner or "operator",
        )
    elif str(row.get("easy_taken_by") or "").strip() and not is_done(str(row.get("status") or "")):
        owner = str(row.get("easy_taken_by") or "").strip()
        base.update(
            agent_status="doing",
            agent_substage="working",
            transition_kind="claim",
            owner_agent=owner,
            role="working",
            ball="agent",
            at=str(row.get("easy_taken_at") or ""),
            actor=owner,
        )
    else:
        base.update(agent_status="todo", agent_substage="")
    return base


def _state_view(state_row: dict[str, Any]) -> dict[str, Any]:
    ag_status = str(state_row.get("agent_status") or "todo")
    raw_sub = str(state_row.get("agent_substage") or "")
    tk = str(state_row.get("transition_kind") or "move")
    ag_substage = (
        normalize_review_substage(raw_sub, is_delivery=(tk == "report_done"))
        if ag_status == "review"
        else raw_sub
    )
    return {
        "seq": as_int(state_row.get("seq")),
        "agent_status": ag_status,
        "agent_substage": ag_substage,
        "transition_kind": tk,
        "reason": str(state_row.get("reason") or ""),
        "owner_agent": str(state_row.get("owner_agent") or ""),
        "role": str(state_row.get("role") or ""),
        "ball": str(state_row.get("ball") or ""),
        "waiting_on": str(state_row.get("waiting_on") or ""),
        "worktree": str(state_row.get("worktree") or ""),
        "branch": str(state_row.get("branch") or ""),
        "sha": str(state_row.get("sha") or ""),
        "next_step": str(state_row.get("next_step") or ""),
        "goal_check": str(state_row.get("goal_check") or ""),
        "submission_id": str(state_row.get("submission_id") or ""),
        "note_id": str(state_row.get("note_id") or ""),
        "note_version": as_int(state_row.get("note_version")),
        "at": str(state_row.get("at") or ""),
    }


def _assessment_view(assess_row: dict[str, Any]) -> dict[str, Any]:
    return {
        "seq": as_int(assess_row.get("seq")),
        "complexity": str(assess_row.get("complexity") or ""),
        "complexity_by": str(assess_row.get("complexity_by") or ""),
        "clarity": str(assess_row.get("clarity") or ""),
        "clarity_by": str(assess_row.get("clarity_by") or ""),
        "user_impact": str(assess_row.get("user_impact") or ""),
        "user_impact_by": str(assess_row.get("user_impact_by") or ""),
        "human_attention": str(assess_row.get("human_attention") or ""),
        "human_attention_by": str(assess_row.get("human_attention_by") or ""),
    }


def _item_status_of(event_kind: str) -> str:
    if event_kind == "resolved":
        return "resolved"
    if event_kind == "undone":
        return "undone"
    return "open"


def _handover_item_view(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "item_id": str(row.get("item_id") or ""),
        "submission_id": str(row.get("submission_id") or ""),
        "position": as_int(row.get("position")),
        "item_kind": str(row.get("item_kind") or "leftover"),
        "text": str(row.get("text") or ""),
        "status": _item_status_of(str(row.get("event_kind") or "opened")),
        "resolution": str(row.get("resolution") or ""),
        "spawned_task_id": str(row.get("spawned_task_id") or ""),
        "comment": str(row.get("comment") or ""),
    }


def _evidence_files_count(evidence_rows: list[dict[str, str]]) -> int:
    paths: set[str] = set()
    for row in evidence_rows:
        if row.get("kind") != "files":
            continue
        parsed = evidence_items.load(str(row.get("body") or ""))
        for item in parsed.get("paths") or []:
            if isinstance(item, dict) and item.get("path"):
                paths.add(str(item["path"]))
    return len(paths)


def compute_returns_n(
    task_id: str,
    state_rows: list[dict[str, str]],
    event_rows: list[dict[str, str]],
) -> int:
    """Count returns without comparing wall clocks across DST/timezone changes."""
    covered_ids: set[str] = set()
    for s in state_rows:
        op = str(s.get("op_id") or "")
        if op:
            covered_ids.add(status_event_id_for(task_id, op))
            if op.startswith("op_ev_"):
                covered_ids.add(op.removeprefix("op_"))
    send_back_ops = {
        str(s.get("op_id") or s.get("id") or "")
        for s in state_rows
        if str(s.get("transition_kind") or "") == "send_back"
    }
    send_back_ops.discard("")
    legacy_returns = 0
    for ev in event_rows:
        if str(ev.get("field") or "") != "status":
            continue
        old_v = str(ev.get("old_value") or "").strip().lower()
        new_v = str(ev.get("new_value") or "").strip().lower()
        ev_id = str(ev.get("event_id") or "")
        if old_v in ("done", "review") and new_v == "doing" and ev_id not in covered_ids:
            legacy_returns += 1
    return len(send_back_ops) + legacy_returns


def compute_critic_rounds_n(state_rows: list[dict[str, str]], people_rows: list[dict[str, str]] | None = None) -> int:
    """The rounds a critic sent the work back in. A team counts them itself (taskstep.py); an agent alone is counted
    by how often its card went to be checked."""
    counted = taskteam.rounds(people_rows or [])
    ordered = sorted((r for r in state_rows if not str(r.get("op_id") or "").startswith("op_ao_")), key=lambda r: as_int(r.get("seq")))
    rounds = 0
    prev_sub = ""
    for row in ordered:
        sub = str(row.get("agent_substage") or "")
        tk = str(row.get("transition_kind") or "")
        if (sub == "verifying" and prev_sub != "verifying") or tk == "critic_fail":
            rounds += 1
        prev_sub = sub
    return max(rounds, counted)


def compute_auto_complexity(
    task_id: str,
    state_rows: list[dict[str, str]],
    event_rows: list[dict[str, str]],
    evidence_rows: list[dict[str, str]],
    *,
    git_files_n: int,
    git_unavailable: bool,
    people_rows: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    returns_n = compute_returns_n(task_id, state_rows, event_rows)
    critic_rounds_n = compute_critic_rounds_n(state_rows, people_rows)
    max_reported = max((as_int(s.get("reported_files_n")) for s in state_rows), default=0)
    recorded_files_n = max(max_reported, _evidence_files_count(evidence_rows))
    files_touched_n = recorded_files_n if git_unavailable else max(git_files_n, recorded_files_n)
    is_complex = (
        returns_n >= AUTO_COMPLEX_RETURNS_MIN
        or critic_rounds_n >= AUTO_COMPLEX_CRITIC_ROUNDS_MIN
        or files_touched_n >= AUTO_COMPLEX_FILES_MIN
    )
    return {
        "level": "complex" if is_complex else "normal",
        "returns_n": returns_n,
        "critic_rounds_n": critic_rounds_n,
        "files_touched_n": files_touched_n,
        "git_unavailable": git_unavailable,
    }


def compute_effective_human_attention(
    row: dict[str, Any],
    *,
    eff_origin: str,
    latest_assessment: dict[str, Any] | None,
    auto_comp: dict[str, Any],
    has_claimed_commits: bool = False,
) -> str:
    """Compute effective 4D human_attention ('internal' | 'may_need' | 'critical').

    Critical comes from #think, an explicit choice, work that really went back and
    forth (returns, critic rounds), or claimed commits Git cannot show. How many files a task touched, and the old
    complexity, clarity and user_impact axes, are facts on the card and raise nothing.
    """
    has_think = bool(str(row.get("think_at") or "").strip())
    has_easy = bool(str(row.get("easy_at") or "").strip())
    floor = "may_need" if (eff_origin == "human" and not has_easy) else "internal"
    if has_think:
        return "critical"

    explicit = str((latest_assessment or {}).get("human_attention") or "")
    explicit_by = str((latest_assessment or {}).get("human_attention_by") or "")
    explicit_role = str((latest_assessment or {}).get("human_attention_role") or "")
    operator_overrode = explicit in ("internal", "may_need", "critical") and (
        explicit_by == "operator" or explicit_role == "operator"
    )
    if operator_overrode:
        return explicit if ATTENTION_RANK[explicit] >= ATTENTION_RANK[floor] else floor

    level = explicit if explicit in ("internal", "may_need", "critical") else (
        "may_need" if eff_origin == "human" else "internal"
    )
    if (
        as_int(auto_comp.get("returns_n")) >= AUTO_COMPLEX_RETURNS_MIN
        or as_int(auto_comp.get("critic_rounds_n")) >= AUTO_COMPLEX_CRITIC_ROUNDS_MIN
        or (auto_comp.get("git_unavailable") and has_claimed_commits)
    ):
        level = "critical"
    if ATTENTION_RANK[level] < ATTENTION_RANK[floor]:
        level = floor
    return level


def _repo_commit_index(
    store: "ViewStore",
    project_codes_needed: set[str],
) -> dict[str, tuple[Path | None, bool, list[gitwork.Commit]]]:
    """Per project code: (repo_path, history_confirmed, commits) without blocking on git."""
    needed = {c for c in project_codes_needed if c}
    repo_by_code: dict[str, Path] = {}
    if needed:
        for row in _cached_read_rows(store, "integrations.csv"):
            code = str(row.get("project") or "")
            if code not in needed or code in repo_by_code:
                continue
            p = given_path(row.get("path"))
            if p is not None and p.is_dir():
                repo = gitwork.find_git_root_fast(p)
                if repo is not None:
                    repo_by_code[code] = repo

    cache: dict[Path, tuple[bool, list[gitwork.Commit]]] = {}
    out: dict[str, tuple[Path | None, bool, list[gitwork.Commit]]] = {}
    for code in project_codes_needed:
        repo = repo_by_code.get(code) if code else None
        if repo is None:
            out[code] = (None, False, [])
            continue
        if repo not in cache:
            try:
                commits, confirmed = gitwork.peek_commit_history(repo)
                cache[repo] = (confirmed, commits)
            except Exception:  # noqa: BLE001 — git cache lookup is best effort
                cache[repo] = (False, [])
        confirmed, got = cache[repo]
        out[code] = (repo, confirmed, got)
    return out


_CommitFileIndex = tuple[dict[str, frozenset[str]], dict[str, frozenset[str]]]
#: repo → (the history list it was built from, its index). The list is the
#: one gitwork holds for the repository: while it is that same list, the
#: index is that history's; a new history is a new list.
_commit_file_indexes: dict[Path, tuple[list[gitwork.Commit], _CommitFileIndex]] = {}
_commit_file_index_lock = threading.Lock()


def _commit_file_index(repo: Path, commits: list[gitwork.Commit]) -> _CommitFileIndex:
    """Per short sha and per task id of ``commits``: the files touched. Built once per history, not per read."""
    with _commit_file_index_lock:
        held = _commit_file_indexes.get(repo)
        if held is not None and held[0] is commits:
            return held[1]
    by_sha: dict[str, set[str]] = {}
    by_task: dict[str, set[str]] = defaultdict(set)
    for c in commits:
        paths = by_sha.setdefault(c.sha[:7].lower(), set())
        for f_path, _add, _del in c.files:
            if f_path:
                paths.add(f_path)
                for c_tid in c.tasks:
                    by_task[c_tid].add(f_path)
    index: _CommitFileIndex = ({k: frozenset(v) for k, v in by_sha.items()}, {k: frozenset(v) for k, v in by_task.items()})
    with _commit_file_index_lock:
        _commit_file_indexes[repo] = (commits, index)
    return index


def _cached_read_rows(store: "ViewStore", csv_name: str) -> list[dict[str, str]]:
    """Read-only CSV row cache validated by (st_ino, st_mtime_ns, st_size)."""
    path = store.data_root / csv_name
    try:
        st = path.stat()
    except OSError:
        return []
    sig = (st.st_ino, st.st_mtime_ns, st.st_size)
    cache: dict[str, tuple[tuple[int, int, int], list[dict[str, str]]]] = store.__dict__.setdefault(
        "_cc_csv_read_cache", {},
    )
    hit = cache.get(csv_name)
    if hit is not None and hit[0] == sig:
        return hit[1]
    parsed = read_rows(path)
    cache[csv_name] = (sig, parsed)
    return parsed


def _active_review_submissions(state_rows: list[dict[str, str]], active_sub_id: str = "") -> set[str]:
    """Submissions that remain open in the current review round (cut off on any exit from review)."""
    if not state_rows:
        return {active_sub_id} if active_sub_id else set()
    open_subs: set[str] = set()
    last_closed_round: set[str] = set()
    ordered = sorted(state_rows, key=lambda r: as_int(r.get("seq")))
    for s in ordered:
        tkind = str(s.get("transition_kind") or "")
        sub = str(s.get("submission_id") or "")
        closed = str(s.get("closed_submission_id") or "")
        if tkind == "undo_verdict":
            open_subs = set(last_closed_round)
            if sub:
                open_subs.add(sub)
            continue
        if not sub:
            if open_subs:
                last_closed_round = set(open_subs)
            elif closed:
                last_closed_round = {c for c in closed.split(",") if c}
            open_subs.clear()
            continue
        if closed:
            for c in closed.split(","):
                if c:
                    open_subs.discard(c)
        open_subs.add(sub)
    if not open_subs and active_sub_id and str(ordered[-1].get("submission_id") or "") == active_sub_id:
        open_subs.add(active_sub_id)
    return open_subs


def enrich_task_rows(store: "ViewStore", rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Attach 4D coordinates, agent_state, assessment, auto_complexity and open_items."""
    if not rows:
        return rows
    wanted_ids = {str(r.get("id") or "") for r in rows if r.get("id")}
    now_ids = {str(r.get("task_id") or "") for r in _cached_read_rows(store, nowlib.NOW_CSV) if r.get("task_id")}

    events_by_task: dict[str, list[dict[str, str]]] = defaultdict(list)
    for ev in _cached_read_rows(store, "task_events.csv"):
        tid = str(ev.get("task_id") or "")
        if tid in wanted_ids:
            events_by_task[tid].append(ev)

    states_by_task: dict[str, list[dict[str, str]]] = defaultdict(list)
    for st in _cached_read_rows(store, TASK_AGENT_STATE_CSV):
        tid = str(st.get("task_id") or "")
        if tid in wanted_ids:
            states_by_task[tid].append(st)

    assessments_by_task: dict[str, list[dict[str, str]]] = defaultdict(list)
    for ar in _cached_read_rows(store, TASK_ASSESSMENTS_CSV):
        tid = str(ar.get("task_id") or "")
        if tid in wanted_ids:
            assessments_by_task[tid].append(ar)

    people_by_task: dict[str, list[dict[str, str]]] = defaultdict(list)
    for person in _cached_read_rows(store, taskteam.PARTICIPANTS_CSV):
        people_by_task[str(person.get("task_id") or "")].append(person)
    steps_by_task = taskteam.steps_of(_cached_read_rows(store, ENTITIES["task"].csv), wanted_ids)
    step_ids = {str(step.get("id") or "") for steps in steps_by_task.values() for step in steps}
    step_states: dict[str, str] = {}
    if step_ids:
        for st in sorted(_cached_read_rows(store, TASK_AGENT_STATE_CSV), key=lambda r: as_int(r.get("seq"))):
            if (tid := str(st.get("task_id") or "")) in step_ids:
                step_states[tid] = str(st.get("agent_status") or "")

    items_by_task: dict[str, list[dict[str, str]]] = defaultdict(list)
    for it in _cached_read_rows(store, TASK_HANDOVER_ITEMS_CSV):
        tid = str(it.get("task_id") or "")
        if tid in wanted_ids:
            items_by_task[tid].append(it)

    entries_by_task: dict[str, list[dict[str, str]]] = defaultdict(list)
    for er in _cached_read_rows(store, TASK_ENTRIES_CSV):
        tid = str(er.get("task_id") or "")
        if tid in wanted_ids:
            entries_by_task[tid].append(er)

    evidence_by_task: dict[str, list[dict[str, str]]] = defaultdict(list)
    for evd in _cached_read_rows(store, "task_evidence.csv"):
        tid = str(evd.get("task_id") or "")
        if tid in wanted_ids:
            evidence_by_task[tid].append(evd)

    linked_shas_by_task: dict[str, set[str]] = defaultdict(set)
    for cl in _cached_read_rows(store, "commit_links.csv"):
        tid = str(cl.get("task_id") or "")
        sha = str(cl.get("sha") or "").strip().lower()[:7]
        if tid in wanted_ids and sha:
            linked_shas_by_task[tid].add(sha)

    codes_needed = {str(r.get("project") or "") for r in rows}
    repo_info = _repo_commit_index(store, codes_needed)

    commits_by_project_task: dict[tuple[str, str], frozenset[str]] = {}
    commits_by_project_sha: dict[tuple[str, str], frozenset[str]] = {}
    known_short_shas_by_project: dict[str, set[str]] = defaultdict(set)
    for code, (repo_path, _confirmed, commits) in repo_info.items():
        if repo_path is None:
            continue
        files_by_sha, files_by_task = _commit_file_index(repo_path, commits)
        known_short_shas_by_project[code] = set(files_by_sha)
        for short, paths in files_by_sha.items():
            if paths:
                commits_by_project_sha[(code, short)] = paths
        for c_tid in wanted_ids & files_by_task.keys():
            commits_by_project_task[(code, c_tid)] = files_by_task[c_tid]

    for row in rows:
        tid = str(row.get("id") or "")
        code = str(row.get("project") or "")
        t_states = states_by_task.get(tid, [])
        t_events = events_by_task.get(tid, [])
        t_assess = assessments_by_task.get(tid, [])
        t_items = items_by_task.get(tid, [])
        t_evd = evidence_by_task.get(tid, [])

        eff_origin = compute_effective_origin(row, now_ids, t_events)
        p_queue = priority_queue_of(row.get("priority"))

        repo_path, history_confirmed, _repo_commits = repo_info.get(code, (None, False, []))
        repo_exists = repo_path is not None
        linked_shas = set(linked_shas_by_task.get(tid, set()))
        for s in t_states:
            st_sha = str(s.get("sha") or "").strip().lower()[:7]
            if st_sha:
                linked_shas.add(st_sha)
        git_paths = set(commits_by_project_task.get((code, tid), set()))
        missing_linked = False
        if repo_path is not None and linked_shas:
            known_shas = known_short_shas_by_project.get(code, set())
            for sh in linked_shas & known_shas:
                git_paths.update(commits_by_project_sha.get((code, sh), set()))
            unseen_shas = linked_shas - known_shas
            if unseen_shas and history_confirmed:
                extra_commits, confirmed_missing = gitwork.peek_short_shas(repo_path, unseen_shas)
                for ec in extra_commits:
                    for f_path, _add, _del in ec.files:
                        if f_path:
                            git_paths.add(f_path)
                if confirmed_missing:
                    missing_linked = True
        git_unavail = (not repo_exists) or missing_linked
        auto_comp = compute_auto_complexity(
            tid,
            t_states,
            t_events,
            t_evd,
            git_files_n=len(git_paths),
            git_unavailable=git_unavail,
            people_rows=people_by_task.get(tid, []),
        )

        latest_assess_row = max(t_assess, key=lambda r: as_int(r.get("seq"))) if t_assess else None
        eff_att = compute_effective_human_attention(
            row,
            eff_origin=eff_origin,
            latest_assessment=latest_assess_row,
            auto_comp=auto_comp,
            has_claimed_commits=bool(linked_shas),
        )

        agent_state_view: dict[str, Any] | None
        active_sub_id = ""
        if t_states:
            latest_state = max(t_states, key=lambda r: as_int(r.get("seq")))
            agent_state_view = _state_view(latest_state)
            active_sub_id = str(latest_state.get("submission_id") or "")
        elif can_review(row) or (
            str(row.get("easy_taken_by") or "").strip() and not is_done(str(row.get("status") or ""))
        ):
            synth = synthesized_baseline(row, eff_attention=eff_att)
            agent_state_view = _state_view(synth)
            active_sub_id = str(synth.get("submission_id") or "")
        else:
            agent_state_view = None

        open_items_view: list[dict[str, Any]] = []
        valid_subs = _active_review_submissions(t_states, active_sub_id)
        if valid_subs and t_items:
            latest_by_item: dict[str, dict[str, str]] = {}
            for it in sorted(t_items, key=lambda r: as_int(r.get("event_seq"))):
                if str(it.get("submission_id") or "") in valid_subs:
                    latest_by_item[str(it.get("item_id") or "")] = it
            for it in sorted(latest_by_item.values(), key=lambda r: (as_int(r.get("position")), as_int(r.get("event_seq")))):
                if str(it.get("event_kind") or "") in ("opened", "undone"):
                    open_items_view.append(_handover_item_view(it))

        t_entries_raw = entries_by_task.get(tid)
        if (
            t_entries_raw
            and not str(row.get("archived_at") or "").strip()
            and not is_done(str(row.get("status") or ""))
            and (agent_state_view is None or agent_state_view.get("agent_status") == "review")
        ):
            open_dec_entries = [
                e for e in _fold_task_entries(t_entries_raw)
                if e["entry_class"] == "decision" and e["status"] == "open"
            ]
            if open_dec_entries:
                seen_q_texts = {
                    str(it.get("text") or "").strip()
                    for it in open_items_view
                    if it.get("item_kind") == "question"
                }
                for oe in open_dec_entries:
                    oe_sub = submission_id_for(tid, str(oe.get("op_id") or "")) if oe.get("op_id") else active_sub_id
                    oe_choices = oe.get("choices") or []
                    if oe_choices:
                        for ch in oe_choices:
                            qtxt = str(ch.get("prompt") or "").strip()
                            if qtxt and qtxt not in seen_q_texts:
                                seen_q_texts.add(qtxt)
                                open_items_view.append({
                                    "item_id": f"eq_{oe['entry_id']}_{ch['question_id']}",
                                    "submission_id": oe_sub or active_sub_id,
                                    "position": len(open_items_view),
                                    "item_kind": "question",
                                    "text": qtxt,
                                    "status": "open",
                                    "resolution": "",
                                    "spawned_task_id": "",
                                    "comment": "",
                                })
                    elif str(oe.get("kind") or "") == "question":
                        raw_body = str(oe.get("body_md") or "").strip()
                        first_body_line = raw_body.splitlines()[0].lstrip("-* ").strip() if raw_body else ""
                        qtxt = (str(oe.get("headline") or "").strip() or first_body_line or "Open question")[:MAX_ITEM_TEXT_CHARS]
                        if qtxt not in seen_q_texts:
                            seen_q_texts.add(qtxt)
                            open_items_view.append({
                                "item_id": f"eq_{oe['entry_id']}",
                                "submission_id": oe_sub or active_sub_id,
                                "position": len(open_items_view),
                                "item_kind": "question",
                                "text": qtxt,
                                "status": "open",
                                "resolution": "",
                                "spawned_task_id": "",
                                "comment": "",
                            })

        row["effective_origin"] = eff_origin
        row["priority_queue"] = p_queue
        row["effective_human_attention"] = eff_att
        row["auto_complexity"] = auto_comp
        row["agent_state"] = agent_state_view
        row["assessment"] = _assessment_view(latest_assess_row) if latest_assess_row is not None else None
        row["open_items"] = open_items_view
        row["part_of"] = str(row.get("part_of") or "")
        row["subtasks_summary"] = taskteam.summary(steps_by_task.get(tid, []), step_states)
        row["participants"] = taskteam.views(
            people_by_task.get(tid, []),
            closed=is_done(str(row.get("status") or "")) or (agent_state_view or {}).get("agent_status") in ("done", "parked"),
        )
    return rows


# ---------------------------------------------------------------------------
# Internal readers under task_domain.lock
# ---------------------------------------------------------------------------


def _require_request_key(body: dict[str, Any], actor: str) -> tuple[str, str]:
    if "request_id" not in body:
        raise HTTPException(status_code=422, detail="request_id is required")
    req_key = writekeys.key(body, actor)
    return req_key, op_id_for_key(req_key)


def _clean_list_of_strings(raw: Any, field: str, *, max_len: int = MAX_ITEM_TEXT_CHARS) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
        raise HTTPException(status_code=422, detail=f"{field} must be a list of strings")
    if len(raw) > MAX_HANDOVER_ITEMS_COUNT:
        raise HTTPException(status_code=422, detail=f"{field} takes at most {MAX_HANDOVER_ITEMS_COUNT} items")
    cleaned: list[str] = []
    for item in raw:
        txt = item.strip()
        if not txt:
            continue
        if len(txt) > max_len:
            raise HTTPException(status_code=422, detail=f"each item in {field} is at most {max_len} characters")
        cleaned.append(txt)
    return cleaned


def _clean_optional_str(body: dict[str, Any], field: str, *, max_len: int) -> str | None:
    if field not in body or body[field] is None:
        return None
    val = body[field]
    if not isinstance(val, str):
        raise HTTPException(status_code=422, detail=f"{field} must be text")
    stripped = val.strip()
    if len(stripped) > max_len:
        raise HTTPException(status_code=422, detail=f"{field} is at most {max_len} characters")
    return stripped


#: Windows does not rename a folder with an open file in it, as a restore must.
OPEN_FILES_STOP_A_RESTORE = os.name == "nt"
EARLY_READ_GIVES_WAY_S = 1.0


@request_profile.staged
def read_command_tags(store: "ViewStore") -> None:
    """Read the chats' #think and #p1 / #p2 / #p3 tags once after a start, outside the task lock.

    Only a head start, through the reader the writer itself uses: under the lock it compares every
    chat's stamps again, so a tag typed meanwhile counts, and what could not be read here is read there.
    Without the #think ledger (made at the server's start) there is no long read to spare."""
    from . import thinklib
    from .sessions import command_tags_of_chats

    def hold() -> ContextManager[Any]:
        return acquire_backup_busy_for_task(gives_way_s=EARLY_READ_GIVES_WAY_S) if OPEN_FILES_STOP_A_RESTORE else nullcontext()

    if task_domain_depth(store.data_root):
        return
    try:
        if store.command_tags_known or not (store.data_root / thinklib.STATE).exists():
            return
        # Taking turns, a second reader would give up and read the rest under the task lock.
        with store.early_read_lock if OPEN_FILES_STOP_A_RESTORE else nullcontext():
            if store.command_tags_known:
                return
            command_tags_of_chats(store, hold)
    except HTTPException as exc:
        log.info("the chats' command tags are read by the write itself: %s", exc.detail)
    except Exception:  # noqa: BLE001
        log.warning("reading the chats' command tags before the task lock failed", exc_info=True)


@contextmanager
def _marks_write_guard(store: "ViewStore") -> Iterator[None]:
    """``task_write_guard`` for a writer that applies the chats' tags first (_adopt_pending_chat_marks)."""
    read_command_tags(store)
    with task_write_guard(store):
        yield


@request_profile.staged
def _adopt_pending_chat_marks(store: "ViewStore") -> None:
    from . import thinklib
    from .sessions import command_tags_of_chats

    chats: ReadChats | None = None
    try:
        if (store.data_root / thinklib.STATE).exists():
            chats = command_tags_of_chats(store)
            thinklib.adopt(store, from_files=True, chats=chats)
    except Exception:  # noqa: BLE001
        log.warning("think adoption inside task lock failed", exc_info=True)
    try:
        adopt_priority_tags(store, from_write=True, chats=chats)
    except Exception:  # noqa: BLE001
        log.warning("priority tag adoption inside task lock failed", exc_info=True)


@request_profile.staged
def _probe_task_git_outside_lock(store: "ViewStore", task_id: str) -> gitwork.TaskGitProbe | None:
    """Run targeted bounded git verification for task_id BEFORE acquiring task_domain.lock."""
    root = store.data_root
    task_row = read_task_row(root, task_id)
    if task_row is None:
        return None
    code = str(task_row.get("project") or "")
    if not code:
        return None
    repo_path: Path | None = None
    for row in read_rows(root / "integrations.csv"):
        if str(row.get("project") or "") != code:
            continue
        p = given_path(row.get("path"))
        if p is not None and p.is_dir():
            repo_path = gitwork.find_git_root_fast(p)
            if repo_path is not None:
                break
    if repo_path is None:
        return None
    linked_shas = {
        str(r.get("sha") or "").strip().lower()[:7]
        for r in read_rows(root / "commit_links.csv")
        if r.get("task_id") == task_id and str(r.get("sha") or "").strip()
    }
    for s in read_rows(root / TASK_AGENT_STATE_CSV):
        if s.get("task_id") == task_id:
            st_sha = str(s.get("sha") or "").strip().lower()[:7]
            if st_sha:
                linked_shas.add(st_sha)
    return gitwork.probe_task_commits_bounded(repo_path, task_id, linked_shas)


@request_profile.staged
def _load_task_disk_context(
    store: "ViewStore",
    task_id: str,
    *,
    probed_git: gitwork.TaskGitProbe | None = None,
) -> dict[str, Any]:
    root = store.data_root
    task_rows = read_rows_for_write(root / ENTITIES["task"].csv)
    task_row = next((r for r in task_rows if r.get("id") == task_id), None)
    if task_row is None:
        raise not_found("task", task_id)

    state_rows = [r for r in read_rows_for_write(root / TASK_AGENT_STATE_CSV) if r.get("task_id") == task_id]
    assess_rows = [r for r in read_rows_for_write(root / TASK_ASSESSMENTS_CSV) if r.get("task_id") == task_id]
    item_rows = [r for r in read_rows_for_write(root / TASK_HANDOVER_ITEMS_CSV) if r.get("task_id") == task_id]
    entry_rows = [r for r in read_rows_for_write(root / TASK_ENTRIES_CSV) if r.get("task_id") == task_id]
    comment_rows = [r for r in read_rows_for_write(root / TASK_ITEM_COMMENTS_CSV) if r.get("task_id") == task_id]
    people_rows = [r for r in read_rows_for_write(root / taskteam.PARTICIPANTS_CSV) if r.get("task_id") == task_id]
    event_rows = [r for r in read_rows_for_write(root / "task_events.csv") if r.get("task_id") == task_id]
    evidence_rows = [r for r in read_rows(root / "task_evidence.csv") if r.get("task_id") == task_id]
    now_ids = {str(r.get("task_id") or "") for r in read_rows(root / nowlib.NOW_CSV) if r.get("task_id")}

    eff_origin = compute_effective_origin(task_row, now_ids, event_rows)
    code = str(task_row.get("project") or "")
    repo_info = _repo_commit_index(store, {code})
    repo_path, history_confirmed, repo_commits = repo_info.get(code, (None, False, []))
    repo_exists = repo_path is not None
    linked_shas = {
        str(r.get("sha") or "").strip().lower()[:7]
        for r in read_rows(root / "commit_links.csv")
        if r.get("task_id") == task_id and str(r.get("sha") or "").strip()
    }
    for s in state_rows:
        st_sha = str(s.get("sha") or "").strip().lower()[:7]
        if st_sha:
            linked_shas.add(st_sha)
    has_claimed_commits = bool(linked_shas)
    git_paths: set[str] = set()
    missing_linked = False
    # Whatever it touched: an empty commit names its task too. Only what Git shows at the HEAD of now counts: a
    # history read earlier may be of a repository that is no longer there.
    found_commit = False
    git_confirmed = not repo_exists
    if repo_path is not None:
        known_shas = {c.sha[:7].lower() for c in repo_commits}
        for c in repo_commits:
            if task_id in c.tasks or c.sha[:7].lower() in linked_shas:
                found_commit = history_confirmed
                for f_path, _add, _del in c.files:
                    if f_path:
                        git_paths.add(f_path)
        unseen_shas = linked_shas - known_shas
        if history_confirmed:
            extra_commits, confirmed_missing, all_unseen_ok = gitwork.peek_short_shas_status(repo_path, unseen_shas)
            found_commit = found_commit or bool(extra_commits)
            for ec in extra_commits:
                for f_path, _add, _del in ec.files:
                    if f_path:
                        git_paths.add(f_path)
            if confirmed_missing:
                missing_linked = True
            if all_unseen_ok:
                git_confirmed = True
        if (
            not git_confirmed
            and probed_git is not None
            and probed_git.confirmed
            and probed_git.repo == repo_path
            and probed_git.head_sha == gitwork._fast_head(repo_path)
            and linked_shas <= probed_git.linked_shas
        ):
            # The look at the HEAD of now is the answer: what an unconfirmed history said before it is dropped.
            git_paths = git_paths | probed_git.git_paths if history_confirmed else set(probed_git.git_paths)
            found_commit = found_commit or probed_git.found
            missing_linked = missing_linked or probed_git.missing_linked
            git_confirmed = True
    auto_comp = compute_auto_complexity(
        task_id,
        state_rows,
        event_rows,
        evidence_rows,
        git_files_n=len(git_paths),
        git_unavailable=(not repo_exists) or missing_linked or (not git_confirmed and has_claimed_commits),
        people_rows=people_rows,
    )
    max_assess_seq = max((as_int(r.get("seq")) for r in assess_rows), default=0)
    latest_assess = max(assess_rows, key=lambda r: as_int(r.get("seq"))) if assess_rows else None
    eff_att = compute_effective_human_attention(
        task_row,
        eff_origin=eff_origin,
        latest_assessment=latest_assess,
        auto_comp=auto_comp,
        has_claimed_commits=bool(linked_shas),
    )

    max_state_seq = max((as_int(r.get("seq")) for r in state_rows), default=0)
    base_state = (
        dict(max(state_rows, key=lambda r: as_int(r.get("seq"))))
        if state_rows
        else synthesized_baseline(task_row, eff_attention=eff_att)
    )
    max_item_event_seq = max((as_int(r.get("event_seq")) for r in item_rows), default=0)
    max_entry_seq = max((as_int(r.get("seq")) for r in entry_rows), default=0)
    had_doing = _task_had_doing_work(task_row, state_rows)

    return {
        "all_task_rows": task_rows,
        "task_row": task_row,
        "state_rows": state_rows,
        "max_state_seq": max_state_seq,
        "base_state": base_state,
        "assess_rows": assess_rows,
        "max_assess_seq": max_assess_seq,
        "latest_assess": latest_assess,
        "item_rows": item_rows,
        "max_item_event_seq": max_item_event_seq,
        "entry_rows": entry_rows,
        "max_entry_seq": max_entry_seq,
        "comment_rows": comment_rows,
        "people_rows": people_rows,
        "had_doing": had_doing,
        "event_rows": event_rows,
        "eff_origin": eff_origin,
        "auto_comp": auto_comp,
        "eff_att": eff_att,
        "has_claimed_commits": has_claimed_commits,
        # A commit of this task that Git really has: by its Task: line, linked, or handed over by a team.
        "has_commit": repo_exists and git_confirmed and not missing_linked and found_commit,
    }


def _check_agent_writable(task_id: str, task_row: dict[str, str], actor: str, what: str) -> None:
    from . import thinklib

    if str(task_row.get("archived_at") or "").strip():
        raise HTTPException(status_code=409, detail="the task is archived")
    if is_agent(actor):
        refusal = thinklib.marked_reason(task_id, task_row, what)
        if refusal is not None:
            actors.refuse_agent(*refusal)


def _validate_substage_pair(agent_status: str, agent_substage: str, *, from_doing: bool = False) -> str:
    if agent_status == "doing":
        if agent_substage not in DOING_SUBSTAGES:
            raise HTTPException(
                status_code=422,
                detail=f"agent_substage {agent_substage!r} is not valid for doing (use working, verifying, integrating)",
            )
        return agent_substage or "working"
    if agent_status == "review":
        if agent_substage not in REVIEW_SUBSTAGES:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"agent_substage {agent_substage!r} is not valid for review "
                    "(use to_launch, doing_blocked, to_accept)"
                ),
            )
        return normalize_review_substage(agent_substage, from_doing=from_doing)
    if agent_substage:
        raise HTTPException(
            status_code=422,
            detail=f"agent_substage must be empty when agent_status is {agent_status!r}",
        )
    return ""


# ---------------------------------------------------------------------------
# Write Endpoints Logic: agent_move, takeover, assess, report, verdict, undo
# ---------------------------------------------------------------------------


def agent_move_task(
    store: "ViewStore", task_id: str, body: dict[str, Any],
    *, people: Callable[[dict[str, Any]], tuple[list[taskteam.Change], str, dict[str, str]]] | None = None,
) -> dict[str, Any]:
    """``people``: who joins or leaves with this move, and the agent that answers for the task after it ("" keeps
    the rule of the move) and what changes on the task's own row. Asked under the lock, and may refuse."""
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="body must be a JSON object")
    actor = identity_of(body) or "operator"
    _req_key, op_id = _require_request_key(body, actor)

    raw_status = body.get("agent_status")
    if not isinstance(raw_status, str) or raw_status.strip() not in AGENT_MACRO_STATUSES:
        raise HTTPException(
            status_code=422,
            detail=f"agent_status must be one of: {', '.join(sorted(AGENT_MACRO_STATUSES))}",
        )
    req_status = raw_status.strip()
    raw_substage = _clean_optional_str(body, "agent_substage", max_len=40) or ""
    if raw_substage not in ALL_SUBSTAGES:
        raise HTTPException(status_code=422, detail=f"unknown agent_substage {raw_substage!r}")
    reason = _clean_optional_str(body, "reason", max_len=MAX_REASON_CHARS) or ""
    if not reason:
        raise HTTPException(status_code=422, detail="reason is required for agent-move")
    role = _clean_optional_str(body, "role", max_len=40)
    if role is not None and role not in AGENT_ROLES:
        raise HTTPException(status_code=422, detail=f"role must be one of: {', '.join(sorted(AGENT_ROLES - {''}))}")
    ball = _clean_optional_str(body, "ball", max_len=40)
    if ball is not None and ball not in BALL_OWNERS:
        raise HTTPException(status_code=422, detail=f"ball must be one of: {', '.join(sorted(BALL_OWNERS - {''}))}")
    waiting_on = _clean_optional_str(body, "waiting_on", max_len=MAX_REF_CHARS)
    worktree = _clean_optional_str(body, "worktree", max_len=MAX_REF_CHARS)
    branch = _clean_optional_str(body, "branch", max_len=MAX_REF_CHARS)
    sha = _clean_optional_str(body, "sha", max_len=80)
    next_step = _clean_optional_str(body, "next_step", max_len=MAX_STEP_CHARS)
    goal_check = _clean_optional_str(body, "goal_check", max_len=MAX_STEP_CHARS)
    questions = _clean_list_of_strings(body.get("questions"), "questions")

    # Looping Review invariant: ball in ('operator', 'coordinator') or open questions NEVER stay in doing!
    needs_human_or_coord = (ball in DECISION_BALL_OWNERS) or bool(questions)
    if needs_human_or_coord:
        if req_status == "review" and raw_substage and raw_substage not in REVIEW_SUBSTAGES:
            raise HTTPException(status_code=422, detail=f"invalid agent_substage {raw_substage!r}")
        if req_status != "review" and raw_substage and raw_substage not in DOING_SUBSTAGES:
            raise HTTPException(status_code=422, detail=f"invalid agent_substage {raw_substage!r}")
    else:
        _validate_substage_pair(req_status, raw_substage)

    canonical = {
        "op": "agent_move",
        "task_id": task_id,
        "agent_status": req_status,
        "agent_substage": raw_substage,
        "reason": reason,
        "role": role,
        "ball": ball,
        "waiting_on": waiting_on,
        "worktree": worktree,
        "branch": branch,
        "sha": sha,
        "next_step": next_step,
        "goal_check": goal_check,
        "questions": questions,
    }
    payload_hash = writekeys.digest(canonical)

    probed_git = _probe_task_git_outside_lock(store, task_id) if is_agent(actor) else None
    with _marks_write_guard(store):
        resume_task_ops(store, task_id)
        _adopt_pending_chat_marks(store)
        prior = _read_existing_op(store.data_root, task_id, op_id, payload_hash)
        if prior is not None and prior.get("stage") == "projected":
            return {**prior["response"], "existing": True}

        ctx = _load_task_disk_context(store, task_id, probed_git=probed_git)
        _check_agent_writable(task_id, ctx["task_row"], actor, "moving it on the agent board")
        changes, answers, on_row = people(ctx) if people else ([], "", {})

        had_doing = bool(ctx["had_doing"])
        if needs_human_or_coord:
            final_status = "review"
            if req_status == "review" and raw_substage in REVIEW_SUBSTAGES and raw_substage:
                final_substage = normalize_review_substage(raw_substage, from_doing=had_doing)
            else:
                final_substage = normalize_review_substage("", from_doing=had_doing)
            final_ball = ball if ball in DECISION_BALL_OWNERS else "operator"
        else:
            final_status = req_status
            final_substage = _validate_substage_pair(final_status, raw_substage, from_doing=had_doing)
            if final_status == "review":
                final_ball = ball if ball in DECISION_BALL_OWNERS else "operator"
            else:
                final_ball = ball if ball is not None else ("agent" if final_status == "doing" else "")

        base = ctx["base_state"]
        target_seq = ctx["max_state_seq"] + 1
        at = now_iso()
        accepted_ns = taskretry.now_ns()

        prev_sub_id = str(base.get("submission_id") or "")
        entering_review_card = needs_human_or_coord or (final_status == "review" and not prev_sub_id)
        if entering_review_card:
            sub_id = submission_id_for(task_id, op_id)
            closed_sub_id = prev_sub_id if needs_human_or_coord else ""
            tkind = "ask_human" if needs_human_or_coord else "move"
        else:
            sub_id = prev_sub_id if final_status == "review" else ""
            closed_sub_id = prev_sub_id if (prev_sub_id and final_status != "review") else ""
            tkind = "claim" if (ctx["max_state_seq"] == 0 and final_status == "doing") else "move"

        owner = actor if is_agent(actor) and (final_status == "doing" or not base.get("owner_agent")) else str(base.get("owner_agent") or "")
        owner = answers or owner
        effective_role = role if role is not None else (
            str(base.get("role") or "") or ("working" if final_status == "doing" else "")
        )
        new_state = {
            "id": state_id_for(task_id, op_id),
            "task_id": task_id,
            "seq": str(target_seq),
            "op_id": op_id,
            "at": at,
            "actor": actor,
            "transition_kind": tkind,
            "agent_status": final_status,
            "agent_substage": final_substage,
            "reason": reason,
            "submission_id": sub_id,
            "closed_submission_id": closed_sub_id,
            "note_id": str(base.get("note_id") or ""),
            "note_version": str(base.get("note_version") or "0"),
            "reported_files_n": str(base.get("reported_files_n") or "0"),
            "owner_agent": owner,
            "role": effective_role,
            "ball": final_ball,
            "waiting_on": waiting_on if waiting_on is not None else (final_ball if final_ball in DECISION_BALL_OWNERS else ""),
            "worktree": worktree if worktree is not None else str(base.get("worktree") or ""),
            "branch": branch if branch is not None else str(base.get("branch") or ""),
            "sha": sha if sha is not None else str(base.get("sha") or ""),
            "next_step": next_step if next_step is not None else str(base.get("next_step") or ""),
            "goal_check": goal_check if goal_check is not None else str(base.get("goal_check") or ""),
        }

        item_rows: list[dict[str, str]] = []
        next_ev_seq = ctx["max_item_event_seq"]
        if final_status != "review":
            subs_to_close = _active_review_submissions(ctx["state_rows"], prev_sub_id)
            closed_rows = _close_open_items_rows(
                ctx["item_rows"],
                cur_sub=prev_sub_id,
                valid_subs=subs_to_close,
                op_id=op_id,
                task_id=task_id,
                start_ev_seq=next_ev_seq,
                at=at,
                actor=actor,
            )
            item_rows.extend(closed_rows)
            next_ev_seq += len(closed_rows)
        elif needs_human_or_coord and prev_sub_id:
            subs_to_close = _active_review_submissions(ctx["state_rows"], prev_sub_id)
            closed_rows = _close_open_items_rows(
                ctx["item_rows"],
                cur_sub=prev_sub_id,
                valid_subs=subs_to_close,
                op_id=op_id,
                task_id=task_id,
                start_ev_seq=next_ev_seq,
                at=at,
                actor=actor,
                resolution="superseded",
            )
            item_rows.extend(closed_rows)
            next_ev_seq += len(closed_rows)
        for pos, qtext in enumerate(questions):
            next_ev_seq += 1
            iid = item_id_for(sub_id, "question", pos)
            item_rows.append({
                "event_id": item_event_id_for(op_id, iid, "opened"),
                "event_seq": str(next_ev_seq),
                "op_id": op_id,
                "item_id": iid,
                "submission_id": sub_id,
                "task_id": task_id,
                "note_id": "",
                "note_version": "0",
                "position": str(pos),
                "event_kind": "opened",
                "item_kind": "question",
                "text": qtext,
                "resolution": "",
                "spawned_task_id": "",
                "return_key": "",
                "comment": "",
                "at": at,
                "actor": actor,
            })

        auto_entry_rows: list[dict[str, str]] = []
        if final_status == "review" and (needs_human_or_coord or entering_review_card):
            auto_entry_rows.append({
                "entry_id": entry_id_for(task_id, op_id),
                "task_id": task_id,
                "seq": str(ctx["max_entry_seq"] + 1),
                "op_id": op_id,
                "at": at,
                "actor": actor,
                "actor_role": effective_role or ("worker" if is_agent(actor) else "operator"),
                "entry_class": "decision",
                "kind": "question" if questions else "blocker",
                "stage": final_substage,
                "ball": final_ball if final_ball in DECISION_BALL_OWNERS else "operator",
                "status": "open",
                "supersedes_entry_id": "",
                "superseded_by_entry_id": "",
                "batch_note_id": "",
                "headline": reason,
                "body_md": "\n".join(f"- {q}" for q in questions),
                "choices_json": "[]",
                "before_after_json": "",
                "evidence_json": "[]",
                "detail_requested_at": "",
            })
        elif final_status != "review" and any(
            e["entry_class"] == "decision" and e["status"] == "open"
            for e in _fold_task_entries(ctx["entry_rows"])
        ):
            auto_entry_rows.append({
                "entry_id": entry_id_for(task_id, op_id),
                "task_id": task_id,
                "seq": str(ctx["max_entry_seq"] + 1),
                "op_id": op_id,
                "at": at,
                "actor": actor,
                "actor_role": effective_role or ("worker" if is_agent(actor) else "operator"),
                "entry_class": "decision",
                "kind": "verdict",
                "stage": normalize_review_substage(base.get("agent_substage"), from_doing=had_doing),
                "ball": "",
                "status": "logged",
                "supersedes_entry_id": "",
                "superseded_by_entry_id": "",
                "batch_note_id": "",
                "headline": (reason or f"Moved to {final_status}")[:MAX_HEADLINE_CHARS],
                "body_md": "",
                "choices_json": "[]",
                "before_after_json": "",
                "evidence_json": "[]",
                "detail_requested_at": "",
            })

        response = {
            "task_id": task_id,
            "op_id": op_id,
            "agent_state": _state_view(new_state),
            "open_items": [_handover_item_view(r) for r in item_rows if r.get("event_kind") == "opened"],
        }
        op_record = {
            "op_id": op_id,
            "op_kind": "agent_move",
            "task_id": task_id,
            "seq": target_seq,
            "accepted_at_ns": accepted_ns,
            "at": at,
            "payload_hash": payload_hash,
            "stage": "committed_intent",
            "state_rows": [new_state],
            "handover_item_rows": item_rows,
            "entry_rows": auto_entry_rows,
            "participant_rows": taskteam.rows_for(task_id, op_id, at, ctx["people_rows"], changes),
            "assessment_rows": [],
            "spawned_tasks": [],
            "task_changes": on_row,
            "event_rows": [],
            "response": response,
        }
        atomic_write_json(_op_path(store.data_root, task_id, op_id), op_record)
        _apply_op_projections(store.data_root, op_record, store=store)
        store.rebuild_tasks()
        return response


def takeover_task(store: "ViewStore", task_id: str, body: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="body must be a JSON object")
    actor = identity_of(body) or "operator"
    _req_key, op_id = _require_request_key(body, actor)

    expected_seq = body.get("expected_seq")
    if type(expected_seq) is not int or expected_seq < 0:
        raise HTTPException(status_code=422, detail="expected_seq must be a non-negative integer")
    expected_owner = _clean_optional_str(body, "expected_owner", max_len=120)
    reason = _clean_optional_str(body, "reason", max_len=MAX_REASON_CHARS) or ""
    if not reason:
        raise HTTPException(status_code=422, detail="reason is required for takeover")
    role = _clean_optional_str(body, "role", max_len=40)
    if role is not None and role not in AGENT_ROLES:
        raise HTTPException(status_code=422, detail=f"role must be one of: {', '.join(sorted(AGENT_ROLES - {''}))}")
    worktree = _clean_optional_str(body, "worktree", max_len=MAX_REF_CHARS)
    branch = _clean_optional_str(body, "branch", max_len=MAX_REF_CHARS)
    sha = _clean_optional_str(body, "sha", max_len=80)
    next_step = _clean_optional_str(body, "next_step", max_len=MAX_STEP_CHARS)

    canonical = {
        "op": "takeover",
        "task_id": task_id,
        "expected_seq": expected_seq,
        "expected_owner": expected_owner,
        "reason": reason,
        "role": role,
        "worktree": worktree,
        "branch": branch,
        "sha": sha,
        "next_step": next_step,
    }
    payload_hash = writekeys.digest(canonical)

    probed_git = _probe_task_git_outside_lock(store, task_id) if is_agent(actor) else None
    with _marks_write_guard(store):
        resume_task_ops(store, task_id)
        _adopt_pending_chat_marks(store)
        prior = _read_existing_op(store.data_root, task_id, op_id, payload_hash)
        if prior is not None and prior.get("stage") == "projected":
            return {**prior["response"], "existing": True}

        ctx = _load_task_disk_context(store, task_id, probed_git=probed_git)
        _check_agent_writable(task_id, ctx["task_row"], actor, "taking it over")

        current_seq = ctx["max_state_seq"]
        base = ctx["base_state"]
        cur_owner = str(base.get("owner_agent") or "")
        cur_status = str(base.get("agent_status") or "todo")
        if expected_seq != current_seq or (expected_owner is not None and expected_owner != cur_owner):
            raise TakeoverConflictError(
                f"takeover CAS mismatch on {task_id}: expected seq={expected_seq}, current seq={current_seq} (owner={cur_owner!r})",
                current_seq=current_seq,
                owner_agent=cur_owner,
                agent_status=cur_status,
            )

        target_seq = current_seq + 1
        at = now_iso()
        accepted_ns = taskretry.now_ns()
        new_status = cur_status if cur_status in ("doing", "review") else "doing"
        base_sub = str(base.get("agent_substage") or "")
        if new_status == "doing":
            new_sub = base_sub if base_sub in DOING_SUBSTAGES and base_sub else "working"
        else:
            new_sub = normalize_review_substage(base_sub, from_doing=bool(ctx["had_doing"]))
        new_ball = "operator" if new_status == "review" else "agent"

        new_state = {
            "id": state_id_for(task_id, op_id),
            "task_id": task_id,
            "seq": str(target_seq),
            "op_id": op_id,
            "at": at,
            "actor": actor,
            "transition_kind": "takeover",
            "agent_status": new_status,
            "agent_substage": new_sub,
            "reason": reason,
            "submission_id": str(base.get("submission_id") or ""),
            "closed_submission_id": "",
            "note_id": str(base.get("note_id") or ""),
            "note_version": str(base.get("note_version") or "0"),
            "reported_files_n": str(base.get("reported_files_n") or "0"),
            "owner_agent": actor,
            "role": role if role is not None else "working",
            "ball": new_ball,
            "waiting_on": "operator" if new_ball == "operator" else "",
            "worktree": worktree if worktree is not None else str(base.get("worktree") or ""),
            "branch": branch if branch is not None else str(base.get("branch") or ""),
            "sha": sha if sha is not None else str(base.get("sha") or ""),
            "next_step": next_step if next_step is not None else str(base.get("next_step") or ""),
            "goal_check": str(base.get("goal_check") or ""),
        }
        response = {
            "task_id": task_id,
            "op_id": op_id,
            "agent_state": _state_view(new_state),
        }
        op_record = {
            "op_id": op_id,
            "op_kind": "takeover",
            "task_id": task_id,
            "seq": target_seq,
            "accepted_at_ns": accepted_ns,
            "at": at,
            "payload_hash": payload_hash,
            "stage": "committed_intent",
            "state_rows": [new_state],
            "handover_item_rows": [],
            "assessment_rows": [],
            "spawned_tasks": [],
            "task_changes": {},
            "event_rows": [],
            "response": response,
        }
        atomic_write_json(_op_path(store.data_root, task_id, op_id), op_record)
        _apply_op_projections(store.data_root, op_record, store=store)
        store.rebuild_tasks()
        return response


def _build_assessment_row(
    *,
    task_id: str,
    op_id: str,
    target_seq: int,
    at: str,
    actor: str,
    actor_role: str,
    comment: str,
    requested_axes: dict[str, str],
    prev_assess: dict[str, str] | None,
    eff_origin: str,
    eff_att: str,
    has_easy: bool,
) -> dict[str, str]:
    prev = prev_assess or {}
    changed: list[str] = []
    for axis in ("complexity", "clarity", "user_impact", "human_attention"):
        val = requested_axes.get(axis, "")
        if not val:
            continue
        prev_val = str(prev.get(axis) or "")
        prev_by = str(prev.get(f"{axis}_by") or "")
        if prev_val and val != prev_val and prev_by and prev_by != actor and not comment:
            raise HTTPException(
                status_code=422,
                detail=f"comment is required when changing {axis} from {prev_val!r} (set by {prev_by}) to {val!r}",
            )
        if prev_val != val or prev_by != actor:
            changed.append(axis)

    req_att = requested_axes.get("human_attention", "")
    if req_att:
        if is_agent(actor):
            if eff_att == "critical" and req_att != "critical":
                raise HTTPException(
                    status_code=422,
                    detail="human_attention is critical; only the operator can lower critical tasks downward",
                )
            prev_att = str(prev.get("human_attention") or "")
            if prev_att and ATTENTION_RANK[req_att] < ATTENTION_RANK[prev_att]:
                raise HTTPException(
                    status_code=422,
                    detail=f"agents and critics can only escalate human_attention upward (current: {prev_att})",
                )
            if eff_origin == "human" and not has_easy and req_att == "internal":
                raise HTTPException(
                    status_code=422,
                    detail="human tasks have a human_attention floor of may_need unless marked #easy",
                )
        elif eff_origin == "human" and not has_easy and req_att == "internal":
            raise HTTPException(
                status_code=422,
                detail="human tasks have a human_attention floor of may_need unless marked #easy",
            )

    row: dict[str, str] = {
        "id": assess_id_for(task_id, op_id),
        "task_id": task_id,
        "seq": str(target_seq),
        "op_id": op_id,
        "at": at,
        "actor": actor,
        "actor_role": actor_role,
        "changed_axes": ",".join(changed),
        "comment": comment,
    }
    for axis in ("complexity", "clarity", "user_impact", "human_attention"):
        val = requested_axes.get(axis, "")
        if val:
            row[axis] = val
            row[f"{axis}_by"] = actor
            row[f"{axis}_role"] = actor_role
        else:
            row[axis] = str(prev.get(axis) or "")
            row[f"{axis}_by"] = str(prev.get(f"{axis}_by") or "")
            row[f"{axis}_role"] = str(prev.get(f"{axis}_role") or "")
    return row


def assess_task(store: "ViewStore", task_id: str, body: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="body must be a JSON object")
    actor = identity_of(body) or "operator"
    _req_key, op_id = _require_request_key(body, actor)

    complexity = _clean_optional_str(body, "complexity", max_len=40) or ""
    clarity = _clean_optional_str(body, "clarity", max_len=40) or ""
    user_impact = _clean_optional_str(body, "user_impact", max_len=40) or ""
    human_attention = _clean_optional_str(body, "human_attention", max_len=40) or ""
    comment = _clean_optional_str(body, "comment", max_len=MAX_COMMENT_CHARS) or ""
    actor_role = _clean_optional_str(body, "actor_role", max_len=40) or ("worker" if is_agent(actor) else "operator")

    for name, val, allowed in (
        ("complexity", complexity, COMPLEXITY_VALUES),
        ("clarity", clarity, CLARITY_VALUES),
        ("user_impact", user_impact, USER_IMPACT_VALUES),
        ("human_attention", human_attention, HUMAN_ATTENTION_VALUES),
    ):
        if val not in allowed:
            raise HTTPException(
                status_code=422,
                detail=f"{name} {val!r} is not valid — use one of: {', '.join(sorted(allowed - {''}))}",
            )
    if not any((complexity, clarity, user_impact, human_attention)):
        raise HTTPException(
            status_code=422,
            detail="at least one of complexity, clarity, user_impact or human_attention is required",
        )

    requested_axes = {
        "complexity": complexity,
        "clarity": clarity,
        "user_impact": user_impact,
        "human_attention": human_attention,
    }
    canonical = {
        "op": "assess",
        "task_id": task_id,
        "axes": requested_axes,
        "actor_role": actor_role,
        "comment": comment,
    }
    payload_hash = writekeys.digest(canonical)

    probed_git = _probe_task_git_outside_lock(store, task_id) if is_agent(actor) else None
    with _marks_write_guard(store):
        resume_task_ops(store, task_id)
        _adopt_pending_chat_marks(store)
        prior = _read_existing_op(store.data_root, task_id, op_id, payload_hash)
        if prior is not None and prior.get("stage") == "projected":
            return {**prior["response"], "existing": True}

        ctx = _load_task_disk_context(store, task_id, probed_git=probed_git)
        if str(ctx["task_row"].get("archived_at") or "").strip():
            raise HTTPException(status_code=409, detail="the task is archived")

        target_seq = ctx["max_assess_seq"] + 1
        at = now_iso()
        accepted_ns = taskretry.now_ns()
        has_easy = bool(str(ctx["task_row"].get("easy_at") or "").strip())
        assess_row = _build_assessment_row(
            task_id=task_id,
            op_id=op_id,
            target_seq=target_seq,
            at=at,
            actor=actor,
            actor_role=actor_role,
            comment=comment,
            requested_axes=requested_axes,
            prev_assess=ctx["latest_assess"],
            eff_origin=ctx["eff_origin"],
            eff_att=ctx["eff_att"],
            has_easy=has_easy,
        )
        new_eff_att = compute_effective_human_attention(
            ctx["task_row"],
            eff_origin=ctx["eff_origin"],
            latest_assessment=assess_row,
            auto_comp=ctx["auto_comp"],
            has_claimed_commits=ctx["has_claimed_commits"],
        )
        response = {
            "task_id": task_id,
            "op_id": op_id,
            "assessment": _assessment_view(assess_row),
            "effective_human_attention": new_eff_att,
        }
        op_record = {
            "op_id": op_id,
            "op_kind": "assess",
            "task_id": task_id,
            "seq": target_seq,
            "accepted_at_ns": accepted_ns,
            "at": at,
            "payload_hash": payload_hash,
            "stage": "committed_intent",
            "state_rows": [],
            "handover_item_rows": [],
            "assessment_rows": [assess_row],
            "spawned_tasks": [],
            "task_changes": {},
            "event_rows": [],
            "response": response,
        }
        atomic_write_json(_op_path(store.data_root, task_id, op_id), op_record)
        _apply_op_projections(store.data_root, op_record, store=store)
        store.rebuild_tasks()
        return response


def report_task_staged(
    store: "ViewStore",
    task_id: str,
    body: dict[str, Any],
    *,
    summary: str,
    sections: dict[str, str],
    handover_headings: tuple[tuple[str, str], ...],
    ask_evidence: Callable[["ViewStore", dict[str, Any]], tuple[str, str, str]],
    task_rewrite_rows: Callable[..., bool] | None = None,
) -> dict[str, Any]:
    """Staged crash-safe execution of POST /api/tasks/{id}/report."""
    agent_id = identity_of(body)
    leftovers = _clean_list_of_strings(body.get("leftovers"), "leftovers")
    questions = _clean_list_of_strings(body.get("questions"), "questions")
    before_after = _clean_before_after_input(body.get("before_after"))
    proof = _clean_evidence_input(body.get("evidence"))
    req_att = _clean_optional_str(body, "human_attention", max_len=40) or ""
    if req_att not in HUMAN_ATTENTION_VALUES:
        raise HTTPException(
            status_code=422,
            detail="human_attention must be one of: internal, may_need, critical",
        )
    rep_files_raw = body.get("reported_files_n")
    if rep_files_raw is None:
        reported_files_n = 0
    elif type(rep_files_raw) is int and rep_files_raw >= 0:
        reported_files_n = rep_files_raw
    else:
        raise HTTPException(status_code=422, detail="reported_files_n must be a non-negative integer")

    effective_sections = dict(sections)
    if leftovers and not effective_sections.get("not_promised"):
        effective_sections["not_promised"] = "\n".join(f"- {item}" for item in leftovers)
    if questions and not effective_sections.get("questions"):
        effective_sections["questions"] = "\n".join(f"- {item}" for item in questions)

    key = writekeys.key(body, agent_id)
    automatic = bool(key) and body.get(writekeys.AUTOMATIC) is True
    legacy_payload = taskretry.fingerprint(
        agent_id,
        summary,
        *effective_sections.values(),
        json.dumps(leftovers, ensure_ascii=True),
        json.dumps(questions, ensure_ascii=True),
        req_att,
        str(reported_files_n),
    )
    payload_hash = writekeys.digest({
        "op": "task_report",
        "task_id": task_id,
        "agent_id": agent_id,
        "summary": summary,
        "sections": effective_sections,
        "leftovers": leftovers,
        "questions": questions,
        "human_attention": req_att,
        "reported_files_n": reported_files_n,
        **({"before_after": before_after} if before_after else {}),
        **({"evidence": proof} if proof else {}),
    })

    probed_git = _probe_task_git_outside_lock(store, task_id)
    with _marks_write_guard(store):
        resume_task_ops(store, task_id)
        _adopt_pending_chat_marks(store)
        ctx = _load_task_disk_context(store, task_id, probed_git=probed_git)
        task_row = ctx["task_row"]
        _check_agent_writable(task_id, task_row, agent_id, "reporting it done")

        accepted_ns = taskretry.now_ns()
        receipts = taskretry.recent(task_row.get("report_receipts", ""), accepted_ns, keep_prefix="request:")

        if key:
            op_id = op_id_for_key(key)
            rkey = f"request:{key}"
            prior = _read_existing_op(store.data_root, task_id, op_id, payload_hash)
            if prior is not None and prior.get("stage") == "projected":
                return {**prior["response"], "existing": True}
            if (existing_rec := receipts.get(rkey)) is not None:
                saved_payload, _, _ = existing_rec.document_patch.partition(":")
                if saved_payload != legacy_payload:
                    raise writekeys.conflict()
                wants_ev = str(task_row.get("evidence_required") or "") == "yes"
                pid, prm, ext = ask_evidence(store, task_row) if wants_ev else ("", "", "")
                return {
                    "task_id": task_id,
                    "recorded": True,
                    "existing": True,
                    "handover_note_id": existing_rec.result,
                    "moved": str(task_row.get("auto_manage") or "") == "yes",
                    "status": str(task_row.get("status") or ""),
                    "auto_manage": str(task_row.get("auto_manage") or "") == "yes",
                    "evidence": wants_ev,
                    "evidence_prompt": prm,
                    "evidence_prompt_id": pid,
                    "evidence_extra": ext,
                    "next": (
                        f"MCP tool task_control {{op: \"evidence\", id: \"{task_id}\", items}} — follow "
                        "evidence_prompt, then evidence_extra."
                    ) if wants_ev else "",
                }
            if automatic and (prior_legacy := receipts.get(legacy_payload)) is not None:
                ent = ENTITIES["task"]
                hist_key = prior_legacy.document_patch.partition(":")[2] or legacy_payload

                def bind_alias(rows: list[dict[str, str]]) -> bool:
                    t = next((r for r in rows if r.get("id") == task_id), None)
                    if t is None:
                        return False
                    recs = taskretry.recent(t.get("report_receipts", ""), accepted_ns, keep_prefix="request:")
                    recs[rkey] = prior_legacy._replace(document_patch=f"{legacy_payload}:{hist_key}")
                    t["report_receipts"] = taskretry.dump(recs)
                    return True

                rewrite_rows(store.data_root / ent.csv, ent.columns, bind_alias)
                wants_ev = str(task_row.get("evidence_required") or "") == "yes"
                pid, prm, ext = ask_evidence(store, task_row) if wants_ev else ("", "", "")
                return {
                    "task_id": task_id,
                    "recorded": True,
                    "existing": True,
                    "handover_note_id": prior_legacy.result,
                    "moved": str(task_row.get("auto_manage") or "") == "yes",
                    "status": str(task_row.get("status") or ""),
                    "auto_manage": str(task_row.get("auto_manage") or "") == "yes",
                    "evidence": wants_ev,
                    "evidence_prompt": prm,
                    "evidence_prompt_id": pid,
                    "evidence_extra": ext,
                    "next": (
                        f"MCP tool task_control {{op: \"evidence\", id: \"{task_id}\", items}} — follow "
                        "evidence_prompt, then evidence_extra."
                    ) if wants_ev else "",
                }
        else:
            rkey = legacy_payload
            if (prior_unkeyed := receipts.get(legacy_payload)) is not None:
                wants_ev = str(task_row.get("evidence_required") or "") == "yes"
                pid, prm, ext = ask_evidence(store, task_row) if wants_ev else ("", "", "")
                return {
                    "task_id": task_id,
                    "recorded": True,
                    "handover_note_id": prior_unkeyed.result,
                    "moved": str(task_row.get("auto_manage") or "") == "yes",
                    "status": str(task_row.get("status") or ""),
                    "auto_manage": str(task_row.get("auto_manage") or "") == "yes",
                    "evidence": wants_ev,
                    "evidence_prompt": prm,
                    "evidence_prompt_id": pid,
                    "evidence_extra": ext,
                    "next": (
                        f"MCP tool task_control {{op: \"evidence\", id: \"{task_id}\", items}} — follow "
                        "evidence_prompt, then evidence_extra."
                    ) if wants_ev else "",
                }
            op_id = "op_rep_" + _hex_sha(f"{legacy_payload}:{accepted_ns}", 20)

        at = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(accepted_ns // 10**9))
        assessment_rows: list[dict[str, str]] = []
        report_auto_comp = dict(ctx["auto_comp"])
        if reported_files_n > report_auto_comp["files_touched_n"]:
            report_auto_comp["files_touched_n"] = reported_files_n
            if reported_files_n >= AUTO_COMPLEX_FILES_MIN:
                report_auto_comp["level"] = "complex"
        eff_att = compute_effective_human_attention(
            task_row,
            eff_origin=ctx["eff_origin"],
            latest_assessment=ctx["latest_assess"],
            auto_comp=report_auto_comp,
            has_claimed_commits=ctx["has_claimed_commits"],
        )
        if req_att:
            has_easy = bool(str(task_row.get("easy_at") or "").strip())
            assess_row = _build_assessment_row(
                task_id=task_id,
                op_id=op_id,
                target_seq=ctx["max_assess_seq"] + 1,
                at=at,
                actor=agent_id,
                actor_role="worker",
                comment=summary or "report",
                requested_axes={"human_attention": req_att},
                prev_assess=ctx["latest_assess"],
                eff_origin=ctx["eff_origin"],
                eff_att=eff_att,
                has_easy=has_easy,
            )
            assessment_rows.append(assess_row)
            eff_att = compute_effective_human_attention(
                task_row,
                eff_origin=ctx["eff_origin"],
                latest_assessment=assess_row,
                auto_comp=report_auto_comp,
                has_claimed_commits=ctx["has_claimed_commits"],
            )

        old_status = str(task_row.get("status") or "")
        already_done = is_done(old_status)
        folded_prior_entries = _fold_task_entries(ctx["entry_rows"])
        auto_close = (
            not already_done
            and not any(e["entry_class"] == "decision" and e["status"] == "open" and e["kind"] != "delivery"
                        for e in folded_prior_entries)
            and ctx["has_commit"]
            and ctx["eff_origin"] == "agent"
            and eff_att == "internal"
            and not leftovers
            and not questions
        )
        base = ctx["base_state"]
        prev_sub_id = str(base.get("submission_id") or "")
        if already_done:
            sub_id = ""
            next_agent_status = "done"
            next_substage = ""
            tkind = "report_done"
            next_ball = ""
        elif auto_close:
            sub_id = ""
            next_agent_status = "done"
            next_substage = ""
            tkind = "auto_close_internal"
            next_ball = ""
        else:
            sub_id = submission_id_for(task_id, op_id)
            next_agent_status = "review"
            next_substage = "to_accept"
            tkind = "report_done"
            next_ball = "operator"

        title = " ".join(str(task_row.get("title") or task_id).split())[:notelib.TITLE_MAX]
        note_text = f"# {title}"
        for sec_key, heading in handover_headings:
            sec_content = effective_sections[sec_key].replace("\r\n", "\n").replace("\r", "\n")
            sec_content = re.sub(r"(?m)^##(?=\s)", "###", sec_content)
            note_text += f"\n\n## {heading}\n\n{sec_content}"
        note_text = note_text.rstrip()

        note_plan = {
            "agent_id": agent_id,
            "project": str(task_row.get("project") or ""),
            "task_id": task_id,
            "text": note_text,
            "note_request_id": note_request_id_for(task_id, op_id),
            "existing_note_id": str(task_row.get("handover_note_id") or ""),
        }

        prev_open_delivery_entry = next(
            (e for e in reversed(folded_prior_entries) if e["status"] == "open" and e["kind"] == "delivery"),
            None,
        )
        prev_open_delivery = str(prev_open_delivery_entry["entry_id"]) if prev_open_delivery_entry else ""
        other_open_remaining = any(
            e["entry_class"] == "decision" and e["status"] == "open" and e["entry_id"] != prev_open_delivery
            for e in folded_prior_entries
        )
        prior_valid_subs = _active_review_submissions(ctx["state_rows"], prev_sub_id)
        sup_delivery_sub_id = ""
        if prev_open_delivery_entry is not None:
            sup_delivery_sub_id = next(
                (
                    str(s.get("submission_id") or "")
                    for s in reversed(ctx["state_rows"])
                    if s.get("op_id") == prev_open_delivery_entry["op_id"]
                ),
                submission_id_for(task_id, str(prev_open_delivery_entry["op_id"])),
            )
        if next_agent_status == "review" and other_open_remaining:
            report_closed_sub_id = sup_delivery_sub_id
            report_subs_to_close = {sup_delivery_sub_id} if sup_delivery_sub_id else set()
        else:
            report_closed_sub_id = sup_delivery_sub_id or prev_sub_id
            report_subs_to_close = prior_valid_subs | ({sup_delivery_sub_id} if sup_delivery_sub_id else set())

        item_rows: list[dict[str, str]] = []
        ev_seq = ctx["max_item_event_seq"]
        if report_subs_to_close:
            closed_prior_items = _close_open_items_rows(
                ctx["item_rows"],
                cur_sub=report_closed_sub_id,
                valid_subs=report_subs_to_close,
                op_id=op_id,
                task_id=task_id,
                start_ev_seq=ev_seq,
                at=at,
                actor=agent_id,
                resolution="superseded" if sub_id else "none",
            )
            item_rows.extend(closed_prior_items)
            ev_seq += len(closed_prior_items)
        if sub_id:
            pos = 0
            for qtxt in questions:
                ev_seq += 1
                iid = item_id_for(sub_id, "question", pos)
                item_rows.append({
                    "event_id": item_event_id_for(op_id, iid, "opened"),
                    "event_seq": str(ev_seq),
                    "op_id": op_id,
                    "item_id": iid,
                    "submission_id": sub_id,
                    "task_id": task_id,
                    "note_id": "",
                    "note_version": "0",
                    "position": str(pos),
                    "event_kind": "opened",
                    "item_kind": "question",
                    "text": qtxt,
                    "resolution": "",
                    "spawned_task_id": "",
                    "return_key": "",
                    "comment": "",
                    "at": at,
                    "actor": agent_id,
                })
                pos += 1
            for ltxt in leftovers:
                ev_seq += 1
                iid = item_id_for(sub_id, "leftover", pos)
                item_rows.append({
                    "event_id": item_event_id_for(op_id, iid, "opened"),
                    "event_seq": str(ev_seq),
                    "op_id": op_id,
                    "item_id": iid,
                    "submission_id": sub_id,
                    "task_id": task_id,
                    "note_id": "",
                    "note_version": "0",
                    "position": str(pos),
                    "event_kind": "opened",
                    "item_kind": "leftover",
                    "text": ltxt,
                    "resolution": "",
                    "spawned_task_id": "",
                    "return_key": "",
                    "comment": "",
                    "at": at,
                    "actor": agent_id,
                })
                pos += 1

        target_seq = ctx["max_state_seq"] + 1
        prev_files_n = as_int(base.get("reported_files_n"))
        final_files_n = reported_files_n if reported_files_n > 0 else prev_files_n
        state_row = {
            "id": state_id_for(task_id, op_id),
            "task_id": task_id,
            "seq": str(target_seq),
            "op_id": op_id,
            "at": at,
            "actor": agent_id,
            "transition_kind": tkind,
            "agent_status": next_agent_status,
            "agent_substage": next_substage,
            "reason": summary or "done",
            "submission_id": sub_id,
            "closed_submission_id": report_closed_sub_id,
            "note_id": "",
            "note_version": "0",
            "reported_files_n": str(final_files_n),
            "owner_agent": str(base.get("owner_agent") or "") or agent_id,
            "role": "handed_over" if next_agent_status == "review" else str(base.get("role") or ""),
            "ball": next_ball,
            "waiting_on": "operator" if next_ball == "operator" else "",
            "worktree": str(base.get("worktree") or ""),
            "branch": str(base.get("branch") or ""),
            "sha": str(base.get("sha") or ""),
            "next_step": str(base.get("next_step") or ""),
            "goal_check": str(base.get("goal_check") or ""),
        }

        auto_manage = str(task_row.get("auto_manage") or "") == "yes"
        moves = auto_manage and not already_done and old_status.lower() != "review"

        task_changes: dict[str, str] = {
            "agent_done_at": at,
            "agent_done_by": agent_id,
            "agent_done_note": summary,
            "handover_note_id": "",
            "handover_note_version": "",
        }
        event_rows: list[dict[str, str]] = [
            {
                "event_id": history_event_id_for(task_id, op_id, 0),
                "task_id": task_id,
                "timestamp": at,
                "actor": agent_id,
                "field": "agent_report",
                "old_value": "",
                "new_value": summary or "done",
            },
        ]
        if moves:
            task_changes["status"] = "review"
            task_changes["agent_moved_at"] = at
            event_rows.append({
                "event_id": status_event_id_for(task_id, op_id),
                "task_id": task_id,
                "timestamp": at,
                "actor": agent_id,
                "field": "status",
                "old_value": old_status,
                "new_value": "review",
            })
            event_rows.append({
                "event_id": history_event_id_for(task_id, op_id, 1),
                "task_id": task_id,
                "timestamp": at,
                "actor": agent_id,
                "field": "agent_moved_at",
                "old_value": "",
                "new_value": at,
            })
            next_head_id = _peek_next_stack_head(ctx["all_task_rows"], task_row, old_status, at)
            if next_head_id:
                event_rows.append({
                    "event_id": history_event_id_for(next_head_id, op_id, 2),
                    "task_id": next_head_id,
                    "timestamp": at,
                    "actor": "stack",
                    "field": "stack_head_at",
                    "old_value": "",
                    "new_value": at,
                })

        history_tuples = [
            [ev["task_id"], ev["actor"], ev["field"], ev["old_value"], ev["new_value"]]
            for ev in event_rows
        ]
        report_receipt = {
            "key": rkey,
            "accepted_at_ns": accepted_ns,
            "result": "",
            "events": history_tuples,
            "payload_tag": legacy_payload if key else "",
            "alias_key": legacy_payload if automatic else "",
            "alias_patch": f"{legacy_payload}:{rkey}" if automatic else "",
        }

        wants_ev = str(task_row.get("evidence_required") or "") == "yes"
        pid, prm, ext = ask_evidence(store, task_row) if wants_ev else ("", "", "")
        body_md_parts: list[str] = []
        for sec_key, heading in handover_headings:
            sec_val = str(effective_sections.get(sec_key) or "").strip()
            if sec_val and sec_val != "none":
                body_md_parts.append(f"### {heading}\n\n{sec_val}")
        delivery_ev: list[dict[str, str]] = list(proof)
        if final_files_n > 0:
            delivery_ev.append({
                "label": "Files touched",
                "value": f"{final_files_n} file(s)",
                "kind": "file",
            })
        if state_row.get("sha"):
            delivery_ev.append({
                "label": "Commit",
                "value": str(state_row["sha"]),
                "kind": "commit",
            })
        report_entry_row = {
            "entry_id": entry_id_for(task_id, op_id),
            "task_id": task_id,
            "seq": str(ctx["max_entry_seq"] + 1),
            "op_id": op_id,
            "at": at,
            "actor": agent_id,
            "actor_role": "handed_over" if next_agent_status == "review" else "worker",
            "entry_class": "decision",
            "kind": "delivery",
            "stage": "to_accept",
            "ball": "operator" if next_agent_status == "review" else "",
            "status": "open" if next_agent_status == "review" else "resolved",
            "supersedes_entry_id": prev_open_delivery,
            "superseded_by_entry_id": "",
            "batch_note_id": "",
            "headline": (summary or title)[:MAX_HEADLINE_CHARS],
            "body_md": "\n\n".join(body_md_parts)[:MAX_BODY_MD_CHARS],
            "choices_json": "[]",
            "before_after_json": json.dumps(before_after, ensure_ascii=False) if before_after else "",
            "evidence_json": json.dumps(delivery_ev, ensure_ascii=False),
            "detail_requested_at": "",
        }
        response: dict[str, Any] = {
            "task_id": task_id,
            "op_id": op_id,
            "submission_id": sub_id,
            "recorded": True,
            "handover_note_id": "",
            "moved": moves,
            "status": "review" if moves else old_status,
            "auto_manage": auto_manage,
            "agent_state": _state_view(state_row),
            "evidence": wants_ev,
            "evidence_prompt": prm,
            "evidence_prompt_id": pid,
            "evidence_extra": ext,
            "next": (
                f"MCP tool task_control {{op: \"evidence\", id: \"{task_id}\", items}} — follow "
                "evidence_prompt, then evidence_extra."
            ) if wants_ev else "",
        }

        op_record = {
            "op_id": op_id,
            "op_kind": "task_report",
            "task_id": task_id,
            "seq": target_seq,
            "accepted_at_ns": accepted_ns,
            "at": at,
            "payload_hash": payload_hash,
            "stage": "committed_intent",
            "note_plan": note_plan,
            "state_rows": [state_row],
            "handover_item_rows": item_rows,
            "entry_rows": [report_entry_row],
            "participant_rows": taskteam.rows_for(
                task_id, op_id, at, ctx["people_rows"],
                taskteam.leaving(ctx["people_rows"]) if next_agent_status == "done" else []),
            "assessment_rows": assessment_rows,
            "spawned_tasks": [],
            "task_changes": task_changes,
            "advance_stack_from": old_status if moves else "",
            "report_receipt": report_receipt,
            "event_rows": event_rows,
            "response": response,
        }
        with request_profile.stage(atomic_write_json):
            atomic_write_json(_op_path(store.data_root, task_id, op_id), op_record)
        _apply_op_projections(
            store.data_root,
            op_record,
            store=store,
            task_rewrite_rows=task_rewrite_rows,
        )
        store.rebuild()     # no stage: a build is a work of its own, and the wait for one that runs is counted
        return dict(op_record["response"])


def _validate_verdict_item(body: dict[str, Any]) -> dict[str, Any]:
    action = body.get("action")
    if not isinstance(action, str) or action not in VERDICT_ACTIONS:
        raise HTTPException(
            status_code=422,
            detail=f"action must be one of: {', '.join(sorted(VERDICT_ACTIONS))}",
        )
    expected_sub = body.get("expected_submission_id", "")
    if not isinstance(expected_sub, str):
        raise HTTPException(status_code=422, detail="expected_submission_id must be a string")
    expected_sub = expected_sub.strip()
    if action != "set_attention" and not expected_sub:
        raise HTTPException(status_code=422, detail="expected_submission_id is required for this verdict action")
    expected_seq = body.get("expected_seq")
    if expected_seq is not None and (type(expected_seq) is not int or expected_seq < 0):
        raise HTTPException(status_code=422, detail="expected_seq must be a non-negative integer")
    comment = _clean_optional_str(body, "comment", max_len=MAX_COMMENT_CHARS) or ""
    human_att = _clean_optional_str(body, "human_attention", max_len=40) or ""
    if human_att and human_att not in ("internal", "may_need", "critical"):
        raise HTTPException(status_code=422, detail="human_attention must be internal, may_need or critical")
    if action == "set_attention" and not human_att:
        raise HTTPException(status_code=422, detail="human_attention is required when action is set_attention")

    priority = normalize_priority(body.get("priority"), default="") if "priority" in body else ""
    think_raw = body.get("think")
    if think_raw is not None and not isinstance(think_raw, bool):
        raise HTTPException(status_code=422, detail="think must be a boolean")

    raw_choices = body.get("choice_answers")
    choice_answers: list[dict[str, Any]] = []
    if raw_choices is not None:
        if not isinstance(raw_choices, list):
            raise HTTPException(status_code=422, detail="choice_answers must be a list")
        seen_qids: set[str] = set()
        for entry in raw_choices:
            if not isinstance(entry, dict):
                raise HTTPException(status_code=422, detail="each choice_answer must be an object")
            qid = entry.get("question_id")
            sel = entry.get("selected_indices")
            if not isinstance(qid, str) or not qid.strip():
                raise HTTPException(status_code=422, detail="choice_answer.question_id is required")
            if not isinstance(sel, list) or not all(type(i) is int and i >= 0 for i in sel):
                raise HTTPException(
                    status_code=422,
                    detail="choice_answer.selected_indices must be a list of non-negative integers",
                )
            qid_clean = qid.strip()
            if qid_clean in seen_qids:
                raise HTTPException(status_code=422, detail=f"duplicate question_id {qid_clean} in choice_answers")
            seen_qids.add(qid_clean)
            choice_answers.append({
                "question_id": qid_clean,
                "selected_indices": list(dict.fromkeys(sel)),
            })

    raw_icmts = body.get("item_comments")
    item_comments: list[dict[str, str]] = []
    if raw_icmts is not None:
        if not isinstance(raw_icmts, list):
            raise HTTPException(status_code=422, detail="item_comments must be a list")
        if len(raw_icmts) > MAX_ITEM_COMMENTS_PER_REQ:
            raise HTTPException(
                status_code=422,
                detail=f"item_comments takes at most {MAX_ITEM_COMMENTS_PER_REQ} comments",
            )
        for entry in raw_icmts:
            if not isinstance(entry, dict):
                raise HTTPException(status_code=422, detail="each item_comment must be an object")
            tkey = entry.get("target_key")
            tlabel = entry.get("target_label", "")
            ctext = entry.get("comment")
            eid = entry.get("entry_id", "")
            bnid = entry.get("batch_note_id", "")
            if not isinstance(tkey, str) or not tkey.strip():
                raise HTTPException(status_code=422, detail="item_comment.target_key is required")
            if not isinstance(tlabel, str):
                raise HTTPException(status_code=422, detail="item_comment.target_label must be text")
            if not isinstance(ctext, str):
                raise HTTPException(status_code=422, detail="item_comment.comment must be text")
            if eid is not None and not isinstance(eid, str):
                raise HTTPException(status_code=422, detail="item_comment.entry_id must be text")
            if bnid is not None and not isinstance(bnid, str):
                raise HTTPException(status_code=422, detail="item_comment.batch_note_id must be text")
            ctext_clean = ctext.strip()[:MAX_COMMENT_CHARS]
            if not ctext_clean:
                continue
            item_comments.append({
                "target_key": tkey.strip()[:MAX_TARGET_KEY_CHARS],
                "target_label": (tlabel.strip() or tkey.strip())[:MAX_TARGET_LABEL_CHARS],
                "entry_id": (eid or "").strip()[:80],
                "batch_note_id": (bnid or "").strip()[:80],
                "comment": ctext_clean,
            })

    raw_res = body.get("item_resolutions")
    resolutions: list[dict[str, str]] = []
    if raw_res is not None:
        if not isinstance(raw_res, list):
            raise HTTPException(status_code=422, detail="item_resolutions must be a list")
        seen_items: set[str] = set()
        for entry in raw_res:
            if not isinstance(entry, dict):
                raise HTTPException(status_code=422, detail="each item_resolution must be an object")
            iid = entry.get("item_id")
            res = entry.get("resolution")
            icmt = entry.get("comment", "")
            if not isinstance(iid, str) or not iid.strip():
                raise HTTPException(status_code=422, detail="item_resolution.item_id is required")
            if not isinstance(res, str) or res not in ITEM_RESOLUTIONS:
                raise HTTPException(
                    status_code=422,
                    detail=f"resolution must be one of: {', '.join(sorted(ITEM_RESOLUTIONS))}",
                )
            if icmt is not None and not isinstance(icmt, str):
                raise HTTPException(status_code=422, detail="item_resolution.comment must be text")
            iid_clean = iid.strip()
            if iid_clean in seen_items:
                raise HTTPException(status_code=422, detail=f"duplicate item_id {iid_clean} in item_resolutions")
            seen_items.add(iid_clean)
            resolutions.append({
                "item_id": iid_clean,
                "resolution": res,
                "comment": (icmt or "").strip()[:MAX_COMMENT_CHARS],
            })
    return {
        "action": action,
        "expected_submission_id": expected_sub,
        "expected_seq": expected_seq,
        "comment": comment,
        "human_attention": human_att,
        "priority": priority,
        "think": think_raw,
        "choice_answers": choice_answers,
        "item_comments": item_comments,
        "item_resolutions": resolutions,
    }


def _plan_single_verdict_locked(
    store: "ViewStore",
    task_id: str,
    op_id: str,
    payload_hash: str,
    parsed: dict[str, Any],
    *,
    taken_task_ids: set[str],
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Build the staged op_record for one task verdict under task_domain.lock.
    Returns (op_record_or_None_on_batch_reject, per_task_result)."""
    if _quarantined_op(store.data_root, task_id):
        return None, {"ok": False, "code": "quarantined"}
    try:
        ctx = _load_task_disk_context(store, task_id)
    except HTTPException as exc:
        if exc.status_code == 404:
            return None, {"ok": False, "code": "not_found"}
        raise

    task_row = ctx["task_row"]
    if str(task_row.get("archived_at") or "").strip():
        return None, {"ok": False, "code": "archived"}

    base = ctx["base_state"]
    cur_seq = ctx["max_state_seq"]
    cur_sub = str(base.get("submission_id") or "")
    folded_entries = _fold_task_entries(ctx["entry_rows"])
    open_decision_entries = [e for e in folded_entries if e["entry_class"] == "decision" and e["status"] == "open"]
    if not cur_sub:
        if open_decision_entries:
            cur_sub = submission_id_for(task_id, str(open_decision_entries[-1].get("op_id") or ""))
        elif str(base.get("agent_status") or "") == "review" or can_review(task_row):
            cur_sub = legacy_submission_id_for(task_row)
    action = parsed["action"]
    exp_sub = parsed["expected_submission_id"]
    exp_seq = parsed["expected_seq"]

    if action in ("launch_to_doing", "answer_and_resume") and bool(str(task_row.get("think_at") or "").strip()):
        return None, {"ok": False, "code": "think_locked", "current_seq": cur_seq, "current_submission_id": cur_sub}

    if exp_seq is not None and exp_seq != cur_seq:
        return None, {
            "ok": False,
            "code": "stale_submission",
            "current_seq": cur_seq,
            "current_submission_id": cur_sub,
        }
    if action != "set_attention":
        if not cur_sub or exp_sub != cur_sub:
            return None, {
                "ok": False,
                "code": "stale_submission",
                "current_seq": cur_seq,
                "current_submission_id": cur_sub,
            }
    elif exp_sub and exp_sub != cur_sub:
        return None, {
            "ok": False,
            "code": "stale_submission",
            "current_seq": cur_seq,
            "current_submission_id": cur_sub,
        }

    at = now_iso()
    accepted_ns = taskretry.now_ns()
    created_date = time.strftime("%y%m-%d", time.localtime(accepted_ns // 10**9))
    created_time = time.strftime("%H:%M", time.localtime(accepted_ns // 10**9))

    if action == "set_attention":
        has_easy = bool(str(task_row.get("easy_at") or "").strip())
        assess_row = _build_assessment_row(
            task_id=task_id,
            op_id=op_id,
            target_seq=ctx["max_assess_seq"] + 1,
            at=at,
            actor="operator",
            actor_role="operator",
            comment=parsed["comment"],
            requested_axes={"human_attention": parsed["human_attention"]},
            prev_assess=ctx["latest_assess"],
            eff_origin=ctx["eff_origin"],
            eff_att=ctx["eff_att"],
            has_easy=has_easy,
        )
        new_eff_att = compute_effective_human_attention(
            task_row,
            eff_origin=ctx["eff_origin"],
            latest_assessment=assess_row,
            auto_comp=ctx["auto_comp"],
            has_claimed_commits=ctx["has_claimed_commits"],
        )
        res = {
            "ok": True,
            "task_id": task_id,
            "op_id": op_id,
            "action": action,
            "status": str(task_row.get("status") or ""),
            "seq": cur_seq,
            "effective_human_attention": new_eff_att,
            "spawned_tasks": [],
            "return_keys": [],
        }
        op_record = {
            "op_id": op_id,
            "op_kind": "handover_verdict",
            "verdict_action": action,
            "task_id": task_id,
            "seq": cur_seq,
            "accepted_at_ns": accepted_ns,
            "at": at,
            "payload_hash": payload_hash,
            "stage": "committed_intent",
            "state_rows": [],
            "handover_item_rows": [],
            "assessment_rows": [assess_row],
            "spawned_tasks": [],
            "task_changes": {},
            "outbox_add": [],
            "event_rows": [],
            "response": res,
        }
        return op_record, res

    valid_subs = _active_review_submissions(ctx["state_rows"], cur_sub)
    latest_by_item: dict[str, dict[str, str]] = {}
    for it in sorted(ctx["item_rows"], key=lambda r: as_int(r.get("event_seq"))):
        if str(it.get("submission_id") or "") in valid_subs:
            latest_by_item[str(it.get("item_id") or "")] = it
    open_by_id = {
        iid: it for iid, it in latest_by_item.items()
        if str(it.get("event_kind") or "") in ("opened", "undone")
    }
    synthetic_q_ids = {
        f"eq_{oe['entry_id']}"
        for oe in open_decision_entries
    } | {
        f"eq_{oe['entry_id']}_{ch['question_id']}"
        for oe in open_decision_entries
        for ch in (oe.get("choices") or [])
    }
    res_map: dict[str, dict[str, str]] = {}
    for entry in parsed["item_resolutions"]:
        iid = entry["item_id"]
        if iid not in open_by_id:
            if iid in synthetic_q_ids:
                continue
            raise HTTPException(status_code=422, detail=f"unknown or closed item_id {iid!r} for submission {cur_sub}")
        res_map[iid] = entry

    open_choices_by_qid = _merge_open_entry_choices(open_decision_entries)
    open_choice_map = {q["question_id"]: q for q in open_choices_by_qid}
    answered_choices: list[dict[str, Any]] = []
    choice_msg_lines: list[str] = []
    for cans in parsed.get("choice_answers") or []:
        qid = cans["question_id"]
        qobj = open_choice_map.get(qid)
        if qobj is None:
            raise HTTPException(status_code=422, detail=f"unknown or closed question_id {qid!r}")
        opts = qobj["options"]
        sel = cans["selected_indices"]
        if any(idx >= len(opts) for idx in sel):
            raise HTTPException(status_code=422, detail=f"selected_indices out of range for question {qid!r}")
        if not qobj["multi"] and len(sel) > 1:
            raise HTTPException(status_code=422, detail=f"question {qid!r} is single-select")
        answered_choices.append({**qobj, "selected_indices": sel})
        if sel:
            chosen_labels = ", ".join(opts[idx] for idx in sel)
            choice_msg_lines.append(f"- [question:{qid}] {qobj['prompt']} -> {chosen_labels}")

    recipient = (
        str(base.get("owner_agent") or "")
        or pending_agent(task_row)
        or next((str(e.get("actor") or "") for e in reversed(open_decision_entries) if is_agent(e.get("actor"))), "")
    )
    project = str(task_row.get("project") or "")

    spawned_specs: list[dict[str, Any]] = []
    spawned_ids: list[str] = []
    resolved_item_rows: list[dict[str, str]] = []
    child_event_rows: list[dict[str, str]] = []
    ev_seq = ctx["max_item_event_seq"]
    msg_lines: list[str] = []
    ent_task = ENTITIES["task"]

    for iid, open_it in sorted(open_by_id.items(), key=lambda kv: as_int(kv[1].get("position"))):
        chosen = res_map.get(iid)
        resolution = chosen["resolution"] if chosen else ("answered" if open_it.get("item_kind") == "question" else "none")
        icmt = chosen["comment"] if chosen else ""
        spawned_id = ""
        if resolution in ("new_task", "think_task"):
            spawned_id = spawned_task_id_for(op_id, iid, taken_task_ids)
            taken_task_ids.add(spawned_id)
            spawned_ids.append(spawned_id)
            raw_txt = str(open_it.get("text") or "").strip()
            child_title = (raw_txt[:limits.MAX_TASK_TITLE]).strip() or f"Follow-up from {task_id}"
            child_desc = raw_txt + (f"\n\nOperator note: {icmt}" if icmt else "") + f"\n\nSpawned from {task_id}."
            safe_proj = docs_md.safe_ref_part(project or "project")
            date_compact = created_date.replace("-", "")
            time_compact = created_time.replace(":", "")
            md_ref = f"task_details/{date_compact}-{time_compact}__{safe_proj}__operator__{spawned_id}.md"
            child_row = {col: "" for col in ent_task.columns}
            child_row.update({
                "id": spawned_id,
                "created_date": created_date,
                "created_time": created_time,
                "project": project,
                "projects": project,
                "agent_id": "operator",
                "title": child_title,
                "status": "todo",
                "priority": "p2",
                "position": "0",
                "lane": str(task_row.get("lane") or ""),
                "assignee": str(task_row.get("assignee") or ""),
                "md_ref": md_ref,
                "origin": "human",
            })
            if resolution == "think_task":
                child_row["think_at"] = at
                child_row["think_by"] = "operator"
            fm_dict = {k: v for k, v in child_row.items() if v != ""}
            fm = docs_md.build_detail(fm_dict, spawned_id).rstrip("\n")
            doc_text = turns.build_task_doc(fm, [turns.Turn(1, "", "", child_desc)])
            spawned_specs.append({"row": child_row, "doc_text": doc_text})
            child_event_rows.append({
                "event_id": "ev_" + _hex_sha(f"{spawned_id}:{op_id}:spawn", 10),
                "task_id": spawned_id,
                "timestamp": at,
                "actor": "operator",
                "field": "spawned_from",
                "old_value": "",
                "new_value": task_id,
            })
        if icmt or resolution == "answered":
            msg_lines.append(f"- [{open_it.get('item_kind')}] {open_it.get('text')}: {icmt or resolution}")
        ev_seq += 1
        resolved_item_rows.append({
            "event_id": item_event_id_for(op_id, iid, "resolved"),
            "event_seq": str(ev_seq),
            "op_id": op_id,
            "item_id": iid,
            "submission_id": str(open_it.get("submission_id") or cur_sub),
            "task_id": task_id,
            "note_id": str(open_it.get("note_id") or ""),
            "note_version": str(open_it.get("note_version") or "0"),
            "position": str(open_it.get("position") or "0"),
            "event_kind": "resolved",
            "item_kind": str(open_it.get("item_kind") or "leftover"),
            "text": str(open_it.get("text") or ""),
            "resolution": resolution,
            "spawned_task_id": spawned_id,
            "return_key": "",
            "comment": icmt,
            "at": at,
            "actor": "operator",
        })

    msg_lines.extend(choice_msg_lines)
    parsed_item_comments: list[dict[str, str]] = parsed.get("item_comments") or []
    for ic in parsed_item_comments:
        msg_lines.append(f"- [{ic['target_label']} ({ic['target_key']})] {ic['comment']}")

    old_status = str(task_row.get("status") or "")
    old_priority = str(task_row.get("priority") or "")
    old_think_at = str(task_row.get("think_at") or "")
    old_think_by = str(task_row.get("think_by") or "")
    old_archived_at = str(task_row.get("archived_at") or "")
    task_changes: dict[str, str] = {}
    parent_events: list[dict[str, str]] = []
    advance_stack = ""

    if action in ("launch_to_doing", "answer_and_resume"):
        next_agent_status = "doing"
        next_substage = "working"
        tkind = "launch_verdict"
        next_ball = "agent"
        new_board_status = "doing" if old_status.lower() in ("review", "agent") else old_status
    elif action == "pause_to_todo":
        next_agent_status = "todo"
        next_substage = ""
        tkind = "move"
        next_ball = ""
        new_board_status = "todo"
        req_prio = str(parsed.get("priority") or "")
        if req_prio and req_prio != old_priority:
            task_changes["priority"] = req_prio
            parent_events.append({
                "event_id": history_event_id_for(task_id, op_id, 1),
                "task_id": task_id,
                "timestamp": at,
                "actor": "operator",
                "field": "priority",
                "old_value": old_priority,
                "new_value": req_prio,
            })
        req_think = parsed.get("think")
        if req_think is True and not old_think_at.strip():
            task_changes["think_at"] = at
            task_changes["think_by"] = "operator"
            parent_events.append({
                "event_id": history_event_id_for(task_id, op_id, 2),
                "task_id": task_id,
                "timestamp": at,
                "actor": "operator",
                "field": "think",
                "old_value": "",
                "new_value": "on",
            })
        elif req_think is False and old_think_at.strip():
            task_changes["think_at"] = ""
            task_changes["think_by"] = ""
            parent_events.append({
                "event_id": history_event_id_for(task_id, op_id, 2),
                "task_id": task_id,
                "timestamp": at,
                "actor": "operator",
                "field": "think",
                "old_value": "on",
                "new_value": "off",
            })
    elif action == "archive_proposal":
        next_agent_status = "parked"
        next_substage = ""
        tkind = "move"
        next_ball = ""
        new_board_status = old_status
        task_changes["archived_at"] = at
        parent_events.append({
            "event_id": history_event_id_for(task_id, op_id, 3),
            "task_id": task_id,
            "timestamp": at,
            "actor": "operator",
            "field": "archived",
            "old_value": "",
            "new_value": at,
        })
    elif action == "accept_to_done":
        next_agent_status = "done"
        next_substage = ""
        tkind = "accept_verdict"
        next_ball = ""
        new_board_status = "done"
    else:  # send_back
        next_agent_status = "doing"
        next_substage = "working"
        tkind = "send_back"
        next_ball = "agent"
        new_board_status = "doing" if (old_status.lower() == "review" or is_done(old_status)) else old_status

    if new_board_status != old_status:
        task_changes["status"] = new_board_status
        advance_stack = old_status
        parent_events.append({
            "event_id": status_event_id_for(task_id, op_id),
            "task_id": task_id,
            "timestamp": at,
            "actor": "operator",
            "field": "status",
            "old_value": old_status,
            "new_value": new_board_status,
        })
        every = str(task_row.get("resurface_every_days") or "").strip()
        if every.isdigit() and is_done(new_board_status) and not str(task_row.get("resurface_on") or "").strip():
            import datetime as _dt

            try:
                due = (_dt.date.today() + _dt.timedelta(days=int(every))).isoformat()
            except (OverflowError, ValueError):
                due = ""
            if due:
                task_changes["resurface_on"] = due

    if action in ("accept_to_done", "send_back", "pause_to_todo", "archive_proposal"):
        for sfield in ("agent_done_at", "agent_done_by", "agent_done_note"):
            if str(task_row.get(sfield) or ""):
                task_changes[sfield] = ""

    outbox_add: list[dict[str, Any]] = []
    return_keys: list[str] = []
    comment = parsed["comment"]
    # Every open question and the chat that asked it. The message it was sent as is looked up when the answer
    # leaves (flush_review_outbox), outside this lock.
    asked = [(str(e["actor"]), str(e["entry_id"])) for e in open_decision_entries
             if e["kind"] in ("question", "blocker") and is_agent(e.get("actor"))]
    should_notify = is_agent(recipient) and (
        action in ("send_back", "answer_and_resume")
        or (action == "launch_to_doing" and bool(comment or msg_lines))
        or (
            action in ("accept_to_done", "pause_to_todo", "archive_proposal")
            and bool(comment or parsed_item_comments or choice_msg_lines)
        )
    )
    heading_map = {
        "launch_to_doing": f"Task {task_id} was launched to Doing.",
        "answer_and_resume": f"Task {task_id} questions were answered; resume in Doing.",
        "pause_to_todo": f"Task {task_id} was paused to To do.",
        "archive_proposal": f"Task {task_id} proposal was archived.",
        "accept_to_done": f"Task {task_id} was accepted to Done.",
        "send_back": f"Task {task_id} was sent back to Doing.",
    }
    if should_notify:
        rkey = return_key_for(op_id, task_id, 0)
        parts = [heading_map[action]]
        if comment:
            parts.append(comment)
        if msg_lines:
            parts.append("\n".join(msg_lines))
        clean_msg = msgledger.clean_text("\n\n".join(parts))
        outbox_add.append({
            "id": rkey,
            "kind": "send",
            "project": project,
            "from_agent": "operator",
            "to": recipient,
            "text": clean_msg,
            "reply_to": "",
        })
        own = next((row for row in asked if row[0] == recipient), None)
        if own:
            asked.remove(own)       # Answered by this message. Each other question gets an answer of its own.
            outbox_add[-1]["answers"] = own[1]
        return_keys.append(rkey)
        for it_row in resolved_item_rows:
            it_row["return_key"] = rkey
    if action in heading_map:
        # Each question is answered where it was asked, by whoever asked it and not only to the owner of the card.
        for idx, (asker, entry_id) in enumerate(asked, start=1):
            rkey = return_key_for(op_id, task_id, idx)
            said = [heading_map[action], *([comment] if comment else []), *(["\n".join(msg_lines)] if msg_lines else [])]
            outbox_add.append({"id": rkey, "kind": "send", "project": project, "from_agent": "operator", "to": asker,
                               "text": msgledger.clean_text("\n\n".join(said)), "reply_to": "", "answers": entry_id})
            return_keys.append(rkey)

    verdict_comment_rows: list[dict[str, str]] = []
    for c_idx, ic in enumerate(parsed_item_comments):
        verdict_comment_rows.append({
            "comment_id": item_comment_id_for(task_id, op_id, c_idx),
            "task_id": task_id,
            "op_id": op_id,
            "at": at,
            "actor": "operator",
            "submission_id": cur_sub,
            "entry_id": ic["entry_id"],
            "batch_note_id": ic["batch_note_id"],
            "target_key": ic["target_key"],
            "target_label": ic["target_label"],
            "comment": ic["comment"],
            "delivered": "yes" if should_notify else "no",
        })

    prev_review_stage = normalize_review_substage(
        base.get("agent_substage"),
        from_doing=bool(ctx["had_doing"]),
        is_delivery=bool(pending_agent(task_row)),
    )
    verdict_entry_id = entry_id_for(task_id, op_id)
    verdict_entry_row = {
        "entry_id": verdict_entry_id,
        "task_id": task_id,
        "seq": str(ctx["max_entry_seq"] + 1),
        "op_id": op_id,
        "at": at,
        "actor": "operator",
        "actor_role": "operator",
        "entry_class": "decision",
        "kind": "verdict",
        "stage": prev_review_stage,
        "ball": "",
        "status": "logged",
        "supersedes_entry_id": "",
        "superseded_by_entry_id": "",
        "batch_note_id": "",
        "headline": heading_map[action][:MAX_HEADLINE_CHARS],
        "body_md": comment[:MAX_BODY_MD_CHARS],
        "choices_json": json.dumps(answered_choices, ensure_ascii=False),
        "before_after_json": "",
        "evidence_json": "[]",
        "detail_requested_at": "",
    }

    target_seq = cur_seq + 1
    state_row = {
        "id": state_id_for(task_id, op_id),
        "task_id": task_id,
        "seq": str(target_seq),
        "op_id": op_id,
        "at": at,
        "actor": "operator",
        "transition_kind": tkind,
        "agent_status": next_agent_status,
        "agent_substage": next_substage,
        "reason": (comment or action)[:MAX_REASON_CHARS],
        "submission_id": "",
        "closed_submission_id": cur_sub,
        "note_id": str(base.get("note_id") or ""),
        "note_version": str(base.get("note_version") or "0"),
        "reported_files_n": str(base.get("reported_files_n") or "0"),
        "owner_agent": recipient,
        "role": "working" if next_agent_status == "doing" and recipient else "",
        "ball": next_ball,
        "waiting_on": "",
        "worktree": str(base.get("worktree") or ""),
        "branch": str(base.get("branch") or ""),
        "sha": str(base.get("sha") or ""),
        "next_step": str(base.get("next_step") or ""),
        "goal_check": str(base.get("goal_check") or ""),
    }

    restored_ball = str(base.get("ball") or "")
    if restored_ball not in DECISION_BALL_OWNERS:
        restored_ball = "operator"
    pre_snapshot = {
        "status": old_status,
        "priority": old_priority,
        "think_at": old_think_at,
        "think_by": old_think_by,
        "archived_at": old_archived_at,
        "agent_done_at": str(task_row.get("agent_done_at") or ""),
        "agent_done_by": str(task_row.get("agent_done_by") or ""),
        "agent_done_note": str(task_row.get("agent_done_note") or ""),
        "restored_submission_id": cur_sub,
        "restored_substage": prev_review_stage,
        "restored_ball": restored_ball,
        "verdict_entry_id": verdict_entry_id,
    }

    res = {
        "ok": True,
        "task_id": task_id,
        "op_id": op_id,
        "action": action,
        "status": new_board_status,
        "agent_status": next_agent_status,
        "seq": target_seq,
        "agent_state": _state_view(state_row),
        "spawned_tasks": spawned_ids,
        "return_keys": return_keys,
    }
    op_record = {
        "op_id": op_id,
        "op_kind": "handover_verdict",
        "verdict_action": action,
        "task_id": task_id,
        "seq": target_seq,
        "accepted_at_ns": accepted_ns,
        "at": at,
        "payload_hash": payload_hash,
        "stage": "committed_intent",
        "pre_verdict": pre_snapshot,
        "state_rows": [state_row],
        "handover_item_rows": resolved_item_rows,
        "entry_rows": [verdict_entry_row],
        "item_comment_rows": verdict_comment_rows,
        "assessment_rows": [],
        "spawned_tasks": spawned_specs,
        "task_changes": task_changes,
        "advance_stack_from": advance_stack,
        "outbox_add": outbox_add,
        "event_rows": [*child_event_rows, *parent_events],
        "response": res,
    }
    return op_record, res


def flush_review_outbox(
    store: "ViewStore",
    task_id: str,
    *,
    before_record: Callable[[dict[str, Any]], None] | None = None,
    after_record: Callable[[dict[str, Any], dict[str, Any]], None] | None = None,
) -> list[dict[str, Any]]:
    """Deliver or cancel queued review_outbox entries in sp.sqlite strictly outside task_domain.lock."""
    root = store.data_root
    if task_domain_depth(root) != 0:
        raise RuntimeError("flush_review_outbox must run outside task_domain.lock")
    ent = ENTITIES["task"]
    csv_path = root / ent.csv

    with acquire_task_domain_lock(root):
        row = read_task_row(root, task_id, for_write=True)
        task_project = str((row or {}).get("project") or "")
        entries = list(pending_messages(row)) if row is not None else []

    if not entries:
        return []

    outcomes: list[dict[str, Any]] = []
    cleared_ids: set[str] = set()
    from . import taskask

    for item in entries:
        entry_id = str(item.get("id") or "")
        kind = str(item.get("kind") or "send")
        if not entry_id:
            continue
        if before_record is not None:
            before_record(item)
        to_agent = str(item.get("to") or "")
        resolved_project = str(item.get("project") or "") or task_project
        if not resolved_project and to_agent:
            resolved_project = str((msgdeliver.chat_meta(root, to_agent) or {}).get("project") or "")
        try:
            reply_to = str(item.get("reply_to") or "") or taskask.asked(root, str(item.get("answers") or ""))
            if kind == "cancel_or_compensate":
                outcome = msgledger.cancel_or_compensate(
                    root,
                    target_key=str(item.get("target_key") or ""),
                    cancel_key=entry_id,
                    project=resolved_project,
                    from_agent=str(item.get("from_agent") or "operator"),
                    to_agent=to_agent,
                    target_text=str(item.get("target_text") or ""),
                    cancel_text=str(item.get("cancel_text") or ""),
                    reply_to=reply_to,
                )
                msg = outcome.get("message")
                if outcome.get("outcome") == "compensated" and not outcome.get("already") and isinstance(msg, dict):
                    if msg.get("delivered_via") != "program":
                        try:
                            msgdeliver.try_delivery(root, str(msg["id"]))
                        except Exception:  # noqa: BLE001
                            pass
                if after_record is not None:
                    after_record(item, outcome)
                outcomes.append({"id": entry_id, **outcome})
                cleared_ids.add(entry_id)
            else:
                from_agent = str(item.get("from_agent") or "operator")
                clean_txt = msgledger.clean_text(str(item.get("text") or ""))
                msg_row, replay = msgledger.record(
                    root,
                    project=resolved_project,
                    from_agent=from_agent,
                    to_agent=to_agent,
                    text=clean_txt,
                    reply_to=reply_to,
                    return_key=entry_id,
                )
                if not replay and msg_row.get("delivered_via") != "program":
                    try:
                        typed, why = msgdeliver.try_delivery(root, msg_row["id"])
                    except Exception as exc:  # noqa: BLE001
                        typed, why = False, f"{type(exc).__name__}: {exc}"
                    if typed:
                        msgdeliver.clear_backoff(root, to_agent)
                    else:
                        msgdeliver.track_waiting(root, {msg_row["id"]: msgdeliver.waiting_reason(to_agent, why)})
                record_info = {"outcome": "suppressed" if msg_row.get("delivered_via") == "cancelled" else "sent",
                               "replay": replay, "message": msg_row}
                if after_record is not None:
                    after_record(item, record_info)
                outcomes.append({"id": entry_id, **record_info})
                cleared_ids.add(entry_id)
        except (msgledger.LedgerBusy, msgledger.LedgerDamaged, msgledger.LedgerReadUnavailable, OSError) as exc:
            log.warning("review_outbox entry %s on %s deferred: %s", entry_id, task_id, exc)
            outcomes.append({"id": entry_id, "error": str(exc)})

    if cleared_ids:
        def clear_done(rows: list[dict[str, str]]) -> bool:
            target = next((r for r in rows if r.get("id") == task_id), None)
            if target is None:
                return False
            before = pending_messages(target)
            after = [m for m in before if str(m.get("id") or "") not in cleared_ids]
            if after == before:
                return False
            set_pending_messages(target, after)
            return True

        with acquire_task_domain_lock(root):
            rewrite_rows(csv_path, ent.columns, clear_done)
    return outcomes


def verdict_task(store: "ViewStore", task_id: str, body: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="body must be a JSON object")
    _req_key, op_id = _require_request_key(body, "operator")
    parsed = _validate_verdict_item(body)
    payload_hash = writekeys.digest({"op": "verdict", "task_id": task_id, **parsed})

    with _marks_write_guard(store):
        resume_task_ops(store, task_id)
        _adopt_pending_chat_marks(store)
        prior = _read_existing_op(store.data_root, task_id, op_id, payload_hash)
        if prior is not None and prior.get("stage") == "projected":
            replayed = {**prior["response"], "existing": True}
        else:
            replayed = None
            taken_ids = {
                str(r.get("id") or "")
                for r in read_rows_for_write(store.data_root / ENTITIES["task"].csv)
                if r.get("id")
            }
            op_record, result = _plan_single_verdict_locked(
                store, task_id, op_id, payload_hash, parsed, taken_task_ids=taken_ids,
            )
            if op_record is None:
                code = result.get("code", "conflict")
                if code == "not_found":
                    raise not_found("task", task_id)
                raise HTTPException(status_code=409, detail=f"cannot apply verdict ({code})")
            atomic_write_json(_op_path(store.data_root, task_id, op_id), op_record)
            _apply_op_projections(store.data_root, op_record, store=store)
            store.rebuild()

    flush_review_outbox(store, task_id)
    if replayed is not None:
        return replayed
    return result


def batch_verdict_tasks(store: "ViewStore", body: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="body must be a JSON object")
    _req_key, batch_op_id = _require_request_key(body, "operator")
    raw_items = body.get("items") if "items" in body else body.get("verdicts")
    if not isinstance(raw_items, list) or not raw_items:
        raise HTTPException(status_code=422, detail="items must be a non-empty list of task verdicts")
    default_action = body.get("action")
    parsed_items: list[tuple[str, dict[str, Any]]] = []
    seen_tasks: set[str] = set()
    for entry in raw_items:
        if not isinstance(entry, dict):
            raise HTTPException(status_code=422, detail="each batch item must be an object")
        tid = entry.get("task_id") or entry.get("id")
        if not isinstance(tid, str) or not tid.strip():
            raise HTTPException(status_code=422, detail="each batch item requires task_id")
        tid_clean = tid.strip()
        if tid_clean in seen_tasks:
            raise HTTPException(status_code=422, detail=f"duplicate task_id {tid_clean} in batch-verdict")
        seen_tasks.add(tid_clean)
        merged_entry = {"action": default_action, **entry} if (default_action and "action" not in entry) else entry
        parsed_items.append((tid_clean, _validate_verdict_item(merged_entry)))

    batch_payload_hash = writekeys.digest({"op": "batch_verdict", "items": parsed_items})
    batch_receipt_path = task_ops_root(store.data_root) / "_batches" / f"{batch_op_id}.json"

    committed_tids: list[str] = []
    with _marks_write_guard(store):
        resume_task_ops(store)
        _adopt_pending_chat_marks(store)
        if batch_receipt_path.is_file():
            prior_batch = safe_read_json(batch_receipt_path, retries=0)
            if isinstance(prior_batch, dict):
                if prior_batch.get("payload_hash") != batch_payload_hash:
                    raise writekeys.conflict()
                replayed_resp = {**prior_batch["response"], "existing": True}
                committed_tids = [
                    tid for tid, r in (prior_batch.get("response", {}).get("results") or {}).items()
                    if isinstance(r, dict) and r.get("ok")
                ]
            else:
                replayed_resp = None
        else:
            replayed_resp = None

        if replayed_resp is None:
            taken_ids = {
                str(r.get("id") or "")
                for r in read_rows_for_write(store.data_root / ENTITIES["task"].csv)
                if r.get("id")
            }
            results: dict[str, dict[str, Any]] = {}
            planned_records: list[tuple[str, str, dict[str, Any]]] = []
            already_projected_tids: list[str] = []
            for tid, parsed in parsed_items:
                per_op_id = "op_" + _hex_sha(f"{batch_op_id}:{tid}", 24)
                per_hash = writekeys.digest({"batch": batch_op_id, "task_id": tid, **parsed})
                prior_per = _read_existing_op(store.data_root, tid, per_op_id, per_hash)
                if prior_per is not None and prior_per.get("stage") == "projected":
                    results[tid] = prior_per["response"]
                    already_projected_tids.append(tid)
                    committed_tids.append(tid)
                    continue
                op_rec, res = _plan_single_verdict_locked(
                    store, tid, per_op_id, per_hash, parsed, taken_task_ids=taken_ids,
                )
                results[tid] = res
                if op_rec is not None:
                    planned_records.append((tid, per_op_id, op_rec))
            for tid, per_op_id, op_rec in planned_records:
                atomic_write_json(_op_path(store.data_root, tid, per_op_id), op_rec)
            for tid, _per_op_id, op_rec in planned_records:
                _apply_op_projections(store.data_root, op_rec, store=store)
                committed_tids.append(tid)
            committed_n = len(already_projected_tids) + len(planned_records)
            rejected_n = len(parsed_items) - committed_n
            response = {
                "op_id": batch_op_id,
                "committed_n": committed_n,
                "rejected_n": rejected_n,
                "results": results,
            }
            atomic_write_json(batch_receipt_path, {
                "op_id": batch_op_id,
                "payload_hash": batch_payload_hash,
                "response": response,
            })
            if committed_n:
                store.rebuild()

    for tid in committed_tids:
        flush_review_outbox(store, tid)
    return replayed_resp if replayed_resp is not None else response


def _child_was_modified(store: "ViewStore", child_id: str, child_row: dict[str, str], spawn_op_id: str) -> bool:
    if str(child_row.get("status") or "") != "todo":
        return True
    if str(child_row.get("easy_taken_by") or "").strip():
        return True
    root = store.data_root
    if any(r.get("task_id") == child_id for r in read_rows(root / TASK_AGENT_STATE_CSV)):
        return True
    if any(r.get("task_id") == child_id for r in read_rows(root / "commit_links.csv")):
        return True
    expected_ev_id = "ev_" + _hex_sha(f"{child_id}:{spawn_op_id}:spawn", 10)
    for ev in read_rows(root / "task_events.csv"):
        if ev.get("task_id") == child_id and ev.get("event_id") != expected_ev_id:
            return True
    return False


def _close_open_items_rows(
    item_rows: list[dict[str, str]],
    *,
    cur_sub: str = "",
    valid_subs: set[str] | None = None,
    op_id: str,
    task_id: str,
    start_ev_seq: int,
    at: str,
    actor: str,
    resolution: str = "none",
) -> list[dict[str, str]]:
    target_subs = set(valid_subs) if valid_subs is not None else ({cur_sub} if cur_sub else set())
    if not target_subs:
        return []
    latest_by_item: dict[str, dict[str, str]] = {}
    for it in sorted(item_rows, key=lambda r: as_int(r.get("event_seq"))):
        if str(it.get("submission_id") or "") in target_subs:
            latest_by_item[str(it.get("item_id") or "")] = it
    resolved: list[dict[str, str]] = []
    ev_seq = start_ev_seq
    for it in sorted(latest_by_item.values(), key=lambda r: (as_int(r.get("position")), as_int(r.get("event_seq")))):
        if str(it.get("event_kind") or "") not in ("opened", "undone"):
            continue
        ev_seq += 1
        iid = str(it.get("item_id") or "")
        resolved.append({
            "event_id": item_event_id_for(op_id, iid, "resolved"),
            "event_seq": str(ev_seq),
            "op_id": op_id,
            "item_id": iid,
            "submission_id": str(it.get("submission_id") or cur_sub),
            "task_id": task_id,
            "note_id": str(it.get("note_id") or ""),
            "note_version": str(it.get("note_version") or "0"),
            "position": str(it.get("position") or "0"),
            "event_kind": "resolved",
            "item_kind": str(it.get("item_kind") or "leftover"),
            "text": str(it.get("text") or ""),
            "resolution": resolution,
            "spawned_task_id": "",
            "return_key": "",
            "comment": "",
            "at": at,
            "actor": actor,
        })
    return resolved


def stage_board_operator_sync_intent(
    store: "ViewStore",
    task_id: str,
    *,
    closing: bool = False,
    is_send_back: bool = False,
    old_board_status: str = "",
    new_board_status: str = "",
    had_pending_report: bool = False,
    always_record_state: bool = False,
    prior_row: dict[str, str] | None = None,
    event_rows: list[dict[str, str]] | None = None,
    reason: str = "",
    sync_op_id: str = "",
    actor: str = "operator",
    board_sync_guard: dict[str, str] | None = None,
) -> str:
    """Pre-stage committed_intent for My board / #done / #sudo / resurface transitions BEFORE tasks.csv replace."""
    if not sync_op_id or not _SAFE_SEGMENT_RE.fullmatch(task_id) or not _SAFE_OP_ID_RE.fullmatch(sync_op_id):
        return ""
    with acquire_task_domain_lock(store.data_root):
        if _quarantined_op(store.data_root, task_id):
            return ""
        op_file = _op_path(store.data_root, task_id, sync_op_id)
        if op_file.is_file():
            try:
                existing = safe_read_json(op_file, retries=0)
            except (OSError, ValueError):
                return ""
            if isinstance(existing, dict):
                if existing.get("stage") != "projected":
                    return sync_op_id
                if not existing.get("aborted_before_csv"):
                    return ""

        state_rows = [r for r in read_rows_for_write(store.data_root / TASK_AGENT_STATE_CSV) if r.get("task_id") == task_id]
        entry_rows = [r for r in read_rows_for_write(store.data_root / TASK_ENTRIES_CSV) if r.get("task_id") == task_id]
        has_open_entries = any(
            e["entry_class"] == "decision" and e["status"] == "open"
            for e in _fold_task_entries(entry_rows)
        )
        planned_events = list(event_rows or [])
        if not state_rows and not had_pending_report and not always_record_state and not has_open_entries:
            return ""

        src_row = prior_row
        if src_row is None:
            src_row = read_task_row(store.data_root, task_id, for_write=True)
            if src_row is None:
                src_row = {"id": task_id}
        if state_rows:
            latest = max(state_rows, key=lambda r: as_int(r.get("seq")))
        else:
            latest = synthesized_baseline(src_row)

        cur_agent_status = str(latest.get("agent_status") or "")
        cur_sub = str(latest.get("submission_id") or "")
        effective_new_board = new_board_status.strip().lower() if new_board_status else ("done" if closing else "doing")
        old_low = old_board_status.strip().lower()

        if is_done(effective_new_board):
            tkind = "accept_verdict"
            next_status = "done"
            next_sub = ""
            next_ball = ""
            next_role = str(latest.get("role") or "")
            close_sub = True
        elif effective_new_board == "doing":
            is_return = actor != "resurface" and (
                is_send_back or cur_agent_status == "review" or bool(cur_sub) or old_low in ("review", "review-later")
            )
            tkind = "send_back" if is_return else "move"
            next_status = "doing"
            next_sub = "working"
            next_ball = "agent" if (latest.get("owner_agent") or is_return) else ""
            next_role = "working" if latest.get("owner_agent") else ""
            close_sub = True
        elif effective_new_board in ("review", "review-later"):
            tkind = "move"
            next_status = "review"
            prev_substage = str(latest.get("agent_substage") or "")
            next_sub = normalize_review_substage(
                prev_substage if cur_agent_status == "review" else "",
                from_doing=_task_had_doing_work(src_row, state_rows),
                is_delivery=had_pending_report or True,
            )
            next_ball = "operator"
            next_role = str(latest.get("role") or "")
            close_sub = False
        elif effective_new_board == "parked":
            tkind = "move"
            next_status = "parked"
            next_sub = ""
            next_ball = ""
            next_role = str(latest.get("role") or "")
            close_sub = True
        else:
            tkind = "move"
            next_status = "todo"
            next_sub = ""
            next_ball = ""
            next_role = str(latest.get("role") or "")
            close_sub = True

        closing_open_entries = close_sub and has_open_entries
        if state_rows and not new_board_status and not always_record_state and not had_pending_report and not closing_open_entries:
            # Legacy callers (donelib / replay_board_sync): skip when already in target state with no open submission.
            if cur_agent_status == next_status and not cur_sub and not is_send_back:
                if not planned_events:
                    return ""
                should_record_state = False
            elif not new_board_status and cur_agent_status != "review" and not cur_sub and not closing:
                if not planned_events:
                    return ""
                should_record_state = False
            else:
                should_record_state = True
        elif state_rows:
            should_record_state = bool(
                always_record_state
                or had_pending_report
                or is_send_back
                or closing_open_entries
                or (close_sub and bool(cur_sub))
                or cur_agent_status != next_status
            )
        else:
            should_record_state = bool(had_pending_report or always_record_state or closing_open_entries)

        if not should_record_state and not planned_events and not closing_open_entries:
            return ""

        valid_subs_to_close = _active_review_submissions(state_rows, cur_sub) if close_sub else set()
        item_rows = (
            [r for r in read_rows_for_write(store.data_root / TASK_HANDOVER_ITEMS_CSV) if r.get("task_id") == task_id]
            if valid_subs_to_close
            else []
        )
        max_ev_seq = max((as_int(r.get("event_seq")) for r in item_rows), default=0)
        target_seq = as_int(latest.get("seq")) + (1 if should_record_state else 0)
        at = now_iso()
        accepted_ns = taskretry.now_ns()

        kept_or_minted_sub = cur_sub if cur_sub else (submission_id_for(task_id, sync_op_id) if next_status == "review" else "")
        new_state_rows: list[dict[str, str]] = []
        if should_record_state:
            new_state_rows.append({
                "id": state_id_for(task_id, sync_op_id),
                "task_id": task_id,
                "seq": str(target_seq),
                "op_id": sync_op_id,
                "at": at,
                "actor": actor,
                "transition_kind": tkind,
                "agent_status": next_status,
                "agent_substage": next_sub,
                "reason": (reason or tkind)[:MAX_REASON_CHARS],
                "submission_id": "" if close_sub else kept_or_minted_sub,
                "closed_submission_id": cur_sub if close_sub else "",
                "note_id": str(latest.get("note_id") or ""),
                "note_version": str(latest.get("note_version") or "0"),
                "reported_files_n": str(latest.get("reported_files_n") or "0"),
                "owner_agent": str(latest.get("owner_agent") or ""),
                "role": next_role,
                "ball": next_ball,
                "waiting_on": "",
                "worktree": str(latest.get("worktree") or ""),
                "branch": str(latest.get("branch") or ""),
                "sha": str(latest.get("sha") or ""),
                "next_step": str(latest.get("next_step") or ""),
                "goal_check": str(latest.get("goal_check") or ""),
            })
        sync_entry_rows: list[dict[str, str]] = []
        if closing_open_entries:
            max_entry_seq = max((as_int(r.get("seq")) for r in entry_rows), default=0)
            sync_entry_rows.append({
                "entry_id": entry_id_for(task_id, sync_op_id),
                "task_id": task_id,
                "seq": str(max_entry_seq + 1),
                "op_id": sync_op_id,
                "at": at,
                "actor": actor,
                "actor_role": "operator",
                "entry_class": "decision",
                "kind": "verdict",
                "stage": normalize_review_substage(latest.get("agent_substage"), is_delivery=True),
                "ball": "",
                "status": "logged",
                "supersedes_entry_id": "",
                "superseded_by_entry_id": "",
                "batch_note_id": "",
                "headline": (reason or f"Board moved to {effective_new_board}")[:MAX_HEADLINE_CHARS],
                "body_md": "",
                "choices_json": "[]",
                "before_after_json": "",
                "evidence_json": "[]",
                "detail_requested_at": "",
            })
        resolved_items = (
            _close_open_items_rows(
                item_rows,
                cur_sub=cur_sub,
                valid_subs=valid_subs_to_close,
                op_id=sync_op_id,
                task_id=task_id,
                start_ev_seq=max_ev_seq,
                at=at,
                actor=actor,
            )
            if valid_subs_to_close
            else []
        )
        op_record: dict[str, Any] = {
            "op_id": sync_op_id,
            "op_kind": "board_sync",
            "task_id": task_id,
            "seq": target_seq,
            "accepted_at_ns": accepted_ns,
            "at": at,
            "payload_hash": writekeys.digest({"op": "board_sync", "task_id": task_id, "sync_op_id": sync_op_id}),
            "stage": "committed_intent",
            "state_rows": new_state_rows,
            "handover_item_rows": resolved_items,
            "entry_rows": sync_entry_rows,
            "assessment_rows": [],
            "spawned_tasks": [],
            "task_changes": {},
            "event_rows": planned_events,
            "response": {"task_id": task_id, "op_id": sync_op_id},
        }
        if board_sync_guard is not None:
            op_record["board_sync_guard"] = dict(board_sync_guard)
        atomic_write_json(op_file, op_record)
        return sync_op_id


def project_staged_op(store: "ViewStore", task_id: str, op_id: str) -> None:
    """Project an already-staged task_op under task_domain.lock."""
    if not op_id or not _SAFE_SEGMENT_RE.fullmatch(task_id) or not _SAFE_OP_ID_RE.fullmatch(op_id):
        return
    with acquire_task_domain_lock(store.data_root):
        if _quarantined_op(store.data_root, task_id):
            return
        op_file = _op_path(store.data_root, task_id, op_id)
        if not op_file.is_file():
            return
        rec = _validate_op_record(safe_read_json(op_file, retries=0), task_id, op_file.name)
        if rec.get("stage") == "projected":
            return
        _apply_op_projections(store.data_root, rec, store=store)


def sync_board_operator_transition(
    store: "ViewStore",
    task_id: str,
    *,
    closing: bool,
    is_send_back: bool,
    reason: str,
    sync_op_id: str,
    actor: str = "operator",
) -> None:
    """Keep task_agent_state.csv and open_items 1-to-1 with My board /accept, /send-back, and Done/Doing moves."""
    if not sync_op_id or not _SAFE_SEGMENT_RE.fullmatch(task_id) or not _SAFE_OP_ID_RE.fullmatch(sync_op_id):
        return
    with acquire_task_domain_lock(store.data_root):
        resume_task_ops(store, task_id)
        staged = stage_board_operator_sync_intent(
            store,
            task_id,
            closing=closing,
            is_send_back=is_send_back,
            reason=reason,
            sync_op_id=sync_op_id,
            actor=actor,
        )
        if staged:
            project_staged_op(store, task_id, staged)


def sync_done_from_chat(store: "ViewStore", moved_rows: list[dict[str, str]]) -> None:
    """Close any open 4D review/submission state for tasks closed via #done in chat."""
    wrote_any = False
    with acquire_task_domain_lock(store.data_root):
        resume_task_ops(store)
        all_states = read_rows(store.data_root / TASK_AGENT_STATE_CSV)
        if not all_states:
            return
        states_by_task: dict[str, list[dict[str, str]]] = defaultdict(list)
        for st in all_states:
            tid = str(st.get("task_id") or "")
            if tid:
                states_by_task[tid].append(st)
        for drow in moved_rows:
            tid = str(drow.get("task_id") or "")
            rid = str(drow.get("id") or "")
            if not tid or tid not in states_by_task:
                continue
            sync_op_id = "op_done_" + _hex_sha(f"{tid}:{rid}", 19)
            where = f"{drow.get('agent_id', '')}#{drow.get('turn', '')}"
            before_n = len(states_by_task[tid])
            sync_board_operator_transition(
                store,
                tid,
                closing=True,
                is_send_back=False,
                reason=f"closed via #done ({where})",
                sync_op_id=sync_op_id,
                actor="operator",
            )
            after_n = sum(1 for r in read_rows(store.data_root / TASK_AGENT_STATE_CSV) if r.get("task_id") == tid)
            if after_n > before_n:
                wrote_any = True
        if wrote_any:
            store.rebuild_tasks()


def undo_verdict_task(
    store: "ViewStore",
    task_id: str,
    verdict_op_id: str,
    *,
    request_id: str = "",
    actor: str = "operator",
    flush_outbox: bool = True,
) -> dict[str, Any]:
    """Compensate a projected verdict op (append-only undo + atomic sp.sqlite suppression/compensation)."""
    _validate_op_file(store.data_root, task_id, verdict_op_id)
    req_body = {"request_id": request_id or f"undo-{secrets.token_hex(8)}"}
    _req_key, undo_op_id = _require_request_key(req_body, actor)
    payload_hash = writekeys.digest({"op": "undo_verdict", "task_id": task_id, "verdict_op_id": verdict_op_id})

    with task_write_guard(store):
        resume_task_ops(store, task_id)
        prior = _read_existing_op(store.data_root, task_id, undo_op_id, payload_hash)
        if prior is not None and prior.get("stage") == "projected":
            replayed = {**prior["response"], "existing": True}
        else:
            replayed = None
            src_path = _op_path(store.data_root, task_id, verdict_op_id)
            if not src_path.is_file():
                raise not_found("operation", verdict_op_id)
            verdict_op = safe_read_json(src_path, retries=0)
            if (
                not isinstance(verdict_op, dict)
                or verdict_op.get("op_kind") != "handover_verdict"
                or verdict_op.get("task_id") != task_id
            ):
                raise HTTPException(status_code=422, detail=f"{verdict_op_id} is not a handover verdict operation for {task_id}")

            ctx = _load_task_disk_context(store, task_id)
            task_row = ctx["task_row"]
            cur_board_status = str(task_row.get("status") or "")
            at = now_iso()
            accepted_ns = taskretry.now_ns()

            if verdict_op.get("verdict_action") == "set_attention":
                latest_assess = ctx["latest_assess"]
                if latest_assess is None or str(latest_assess.get("op_id") or "") != verdict_op_id:
                    raise HTTPException(
                        status_code=409,
                        detail=f"cannot undo {verdict_op_id}: a newer assessment or undo already exists on {task_id}",
                    )
                cur_aseq = as_int(latest_assess.get("seq"))
                prev_assess = max(
                    (r for r in ctx["assess_rows"] if as_int(r.get("seq")) < cur_aseq),
                    key=lambda r: as_int(r.get("seq")),
                    default=None,
                )
                prev_att = str((prev_assess or {}).get("human_attention") or "")
                prev_att_by = str((prev_assess or {}).get("human_attention_by") or "")
                prev_att_role = str((prev_assess or {}).get("human_attention_role") or "")
                target_aseq = ctx["max_assess_seq"] + 1
                undo_assess: dict[str, str] = {
                    "id": assess_id_for(task_id, undo_op_id),
                    "task_id": task_id,
                    "seq": str(target_aseq),
                    "op_id": undo_op_id,
                    "at": at,
                    "actor": actor,
                    "actor_role": "operator",
                    "changed_axes": "human_attention",
                    "comment": f"undo set_attention {verdict_op_id}",
                    "complexity": str(latest_assess.get("complexity") or ""),
                    "complexity_by": str(latest_assess.get("complexity_by") or ""),
                    "complexity_role": str(latest_assess.get("complexity_role") or ""),
                    "clarity": str(latest_assess.get("clarity") or ""),
                    "clarity_by": str(latest_assess.get("clarity_by") or ""),
                    "clarity_role": str(latest_assess.get("clarity_role") or ""),
                    "user_impact": str(latest_assess.get("user_impact") or ""),
                    "user_impact_by": str(latest_assess.get("user_impact_by") or ""),
                    "user_impact_role": str(latest_assess.get("user_impact_role") or ""),
                    "human_attention": prev_att,
                    "human_attention_by": prev_att_by,
                    "human_attention_role": prev_att_role,
                }
                new_eff_att = compute_effective_human_attention(
                    task_row,
                    eff_origin=ctx["eff_origin"],
                    latest_assessment=undo_assess,
                    auto_comp=ctx["auto_comp"],
                    has_claimed_commits=ctx["has_claimed_commits"],
                )
                cur_agent_view = (
                    _state_view(ctx["base_state"])
                    if (
                        ctx["state_rows"]
                        or can_review(task_row)
                        or (str(task_row.get("easy_taken_by") or "").strip() and not is_done(cur_board_status))
                    )
                    else None
                )
                response = {
                    "task_id": task_id,
                    "op_id": undo_op_id,
                    "undone_verdict_op_id": verdict_op_id,
                    "status": cur_board_status,
                    "agent_state": cur_agent_view,
                    "assessment": _assessment_view(undo_assess),
                    "effective_human_attention": new_eff_att,
                    "archived_children": [],
                    "kept_modified_children": [],
                }
                op_record = {
                    "op_id": undo_op_id,
                    "op_kind": "undo_verdict",
                    "task_id": task_id,
                    "seq": ctx["max_state_seq"],
                    "accepted_at_ns": accepted_ns,
                    "at": at,
                    "payload_hash": payload_hash,
                    "stage": "committed_intent",
                    "state_rows": [],
                    "handover_item_rows": [],
                    "assessment_rows": [undo_assess],
                    "spawned_tasks": [],
                    "task_changes": {},
                    "archive_children": None,
                    "outbox_replace": None,
                    "event_rows": [],
                    "response": response,
                }
                atomic_write_json(_op_path(store.data_root, task_id, undo_op_id), op_record)
                _apply_op_projections(store.data_root, op_record, store=store)
                store.rebuild_tasks()
                return response

            if ctx["max_state_seq"] == 0 or str(ctx["base_state"].get("op_id") or "") != verdict_op_id:
                raise HTTPException(
                    status_code=409,
                    detail=f"cannot undo {verdict_op_id}: a newer transition already exists on {task_id}",
                )

            all_tasks_by_id = {str(r.get("id") or ""): r for r in ctx["all_task_rows"] if r.get("id")}
            pre = verdict_op.get("pre_verdict") or {}
            restored_sub = str(pre.get("restored_submission_id") or "")
            restored_substage = normalize_review_substage(
                pre.get("restored_substage"),
                from_doing=bool(ctx["had_doing"]),
                is_delivery=True,
            )
            restored_ball = str(pre.get("restored_ball") or "operator")
            if restored_ball not in DECISION_BALL_OWNERS:
                restored_ball = "operator"

            task_changes: dict[str, str] = {}
            parent_events: list[dict[str, str]] = []
            verdict_tc = verdict_op.get("task_changes") or {}
            verdict_new_status = str(verdict_tc.get("status") or "")
            pre_status = str(pre.get("status") or cur_board_status)
            if verdict_new_status and cur_board_status == verdict_new_status and pre_status != cur_board_status:
                task_changes["status"] = pre_status
                parent_events.append({
                    "event_id": status_event_id_for(task_id, undo_op_id),
                    "task_id": task_id,
                    "timestamp": at,
                    "actor": actor,
                    "field": "status",
                    "old_value": cur_board_status,
                    "new_value": pre_status,
                })
            if "priority" in verdict_tc and str(task_row.get("priority") or "") == str(verdict_tc["priority"]):
                prev_prio = str(pre.get("priority") or "")
                if prev_prio != str(task_row.get("priority") or ""):
                    task_changes["priority"] = prev_prio
            if "think_at" in verdict_tc and str(task_row.get("think_at") or "") == str(verdict_tc["think_at"]):
                task_changes["think_at"] = str(pre.get("think_at") or "")
                task_changes["think_by"] = str(pre.get("think_by") or "")
            if "archived_at" in verdict_tc and str(task_row.get("archived_at") or "") == str(verdict_tc["archived_at"]):
                task_changes["archived_at"] = str(pre.get("archived_at") or "")
            for sfield in ("agent_done_at", "agent_done_by", "agent_done_note"):
                if pre.get(sfield) and not task_row.get(sfield):
                    task_changes[sfield] = str(pre[sfield])

            target_seq = ctx["max_state_seq"] + 1
            base = ctx["base_state"]
            undo_state = {
                "id": state_id_for(task_id, undo_op_id),
                "task_id": task_id,
                "seq": str(target_seq),
                "op_id": undo_op_id,
                "at": at,
                "actor": actor,
                "transition_kind": "undo_verdict",
                "agent_status": "review",
                "agent_substage": restored_substage,
                "reason": f"undo verdict {verdict_op_id}",
                "submission_id": restored_sub,
                "closed_submission_id": "",
                "note_id": str(base.get("note_id") or ""),
                "note_version": str(base.get("note_version") or "0"),
                "reported_files_n": str(base.get("reported_files_n") or "0"),
                "owner_agent": str(base.get("owner_agent") or ""),
                "role": "handed_over" if base.get("owner_agent") else "",
                "ball": restored_ball,
                "waiting_on": restored_ball,
                "worktree": str(base.get("worktree") or ""),
                "branch": str(base.get("branch") or ""),
                "sha": str(base.get("sha") or ""),
                "next_step": str(base.get("next_step") or ""),
                "goal_check": str(base.get("goal_check") or ""),
            }

            undo_entry_rows: list[dict[str, str]] = []
            verdict_entry_id = str(pre.get("verdict_entry_id") or "")
            if verdict_entry_id and any(r.get("entry_id") == verdict_entry_id for r in ctx["entry_rows"]):
                undo_entry_rows.append({
                    "entry_id": entry_id_for(task_id, undo_op_id),
                    "task_id": task_id,
                    "seq": str(ctx["max_entry_seq"] + 1),
                    "op_id": undo_op_id,
                    "at": at,
                    "actor": actor,
                    "actor_role": "operator",
                    "entry_class": "progress",
                    "kind": "context",
                    "stage": "",
                    "ball": "",
                    "status": "logged",
                    "supersedes_entry_id": verdict_entry_id,
                    "superseded_by_entry_id": "",
                    "batch_note_id": "",
                    "headline": f"Undid verdict {verdict_op_id}",
                    "body_md": "",
                    "choices_json": "[]",
                    "before_after_json": "",
                    "evidence_json": "[]",
                    "detail_requested_at": "",
                })

            undone_items: list[dict[str, str]] = []
            ev_seq = ctx["max_item_event_seq"]
            for prev_it in verdict_op.get("handover_item_rows") or []:
                ev_seq += 1
                iid = str(prev_it["item_id"])
                undone_items.append({
                    "event_id": item_event_id_for(undo_op_id, iid, "undone"),
                    "event_seq": str(ev_seq),
                    "op_id": undo_op_id,
                    "item_id": iid,
                    "submission_id": str(prev_it.get("submission_id") or restored_sub),
                    "task_id": task_id,
                    "note_id": str(prev_it.get("note_id") or ""),
                    "note_version": str(prev_it.get("note_version") or "0"),
                    "position": str(prev_it.get("position") or "0"),
                    "event_kind": "undone",
                    "item_kind": str(prev_it.get("item_kind") or "leftover"),
                    "text": str(prev_it.get("text") or ""),
                    "resolution": "",
                    "spawned_task_id": "",
                    "return_key": "",
                    "comment": "",
                    "at": at,
                    "actor": actor,
                })

            archived_children: list[str] = []
            kept_modified_children: list[str] = []
            archive_stamp = today_yymm_dd()
            for spec in verdict_op.get("spawned_tasks") or []:
                cid = str((spec.get("row") or {}).get("id") or "")
                crow = all_tasks_by_id.get(cid)
                if not cid or crow is None or str(crow.get("archived_at") or "").strip():
                    continue
                if _child_was_modified(store, cid, crow, verdict_op_id):
                    kept_modified_children.append(cid)
                else:
                    archived_children.append(cid)

            archive_spec = {"ids": archived_children, "stamp": archive_stamp} if archived_children else None
            for idx, cid in enumerate(archived_children):
                parent_events.append({
                    "event_id": "ev_" + _hex_sha(f"{cid}:{undo_op_id}:arch:{idx}", 10),
                    "task_id": cid,
                    "timestamp": at,
                    "actor": actor,
                    "field": "archived",
                    "old_value": "",
                    "new_value": "yes (undo parent verdict)",
                })

            outbox_replace: list[dict[str, Any]] = []
            for sent in verdict_op.get("outbox_add") or []:
                tkey = str(sent.get("id") or "")
                if not tkey:
                    continue
                ckey = cancel_return_key_for(undo_op_id, tkey)
                cancel_notice = msgledger.clean_text(
                    f"Handover verdict on {task_id} was undone by the operator (#undo)."
                )
                outbox_replace.append({
                    "id": ckey,
                    "kind": "cancel_or_compensate",
                    "target_key": tkey,
                    "project": str(sent.get("project") or ""),
                    "from_agent": "operator",
                    "to": str(sent.get("to") or ""),
                    "target_text": msgledger.clean_text(str(sent.get("text") or "")),
                    "cancel_text": cancel_notice,
                    "reply_to": str(sent.get("reply_to") or ""),
                    "answers": str(sent.get("answers") or ""),
                })

            response = {
                "task_id": task_id,
                "op_id": undo_op_id,
                "undone_verdict_op_id": verdict_op_id,
                "status": task_changes.get("status", cur_board_status),
                "agent_state": _state_view(undo_state),
                "archived_children": archived_children,
                "kept_modified_children": kept_modified_children,
            }
            op_record = {
                "op_id": undo_op_id,
                "op_kind": "undo_verdict",
                "task_id": task_id,
                "seq": target_seq,
                "accepted_at_ns": accepted_ns,
                "at": at,
                "payload_hash": payload_hash,
                "stage": "committed_intent",
                "state_rows": [undo_state],
                "handover_item_rows": undone_items,
                "entry_rows": undo_entry_rows,
                "assessment_rows": [],
                "spawned_tasks": [],
                "task_changes": task_changes,
                "archive_children": archive_spec,
                "outbox_replace": outbox_replace,
                "event_rows": parent_events,
                "response": response,
            }
            atomic_write_json(_op_path(store.data_root, task_id, undo_op_id), op_record)
            _apply_op_projections(store.data_root, op_record, store=store)
            store.rebuild()

    if flush_outbox:
        flush_review_outbox(store, task_id)
    return replayed if replayed is not None else response


# ---------------------------------------------------------------------------
# Wave 2: Task Thread Entries, Item Comments, Batch Slices & Control Center 3x3
# ---------------------------------------------------------------------------

TASK_TEXT_INLINE_MAX_CHARS = 480
_BATCH_TASK_ID_RE = re.compile(r"\btk_[0-9a-f]{8}\b")
_ATX_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")


def _fast_resolve_under(data_root: Path, rel_ref: str) -> Path | None:
    if not rel_ref or "\\" in rel_ref or rel_ref.startswith("/"):
        return docs_md.resolve_under(data_root, rel_ref)
    parts = rel_ref.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return docs_md.resolve_under(data_root, rel_ref)
    candidate = data_root.joinpath(*parts)
    if candidate.is_symlink() or any(parent.is_symlink() for parent in candidate.parents if parent != data_root.parent):
        return docs_md.resolve_under(data_root, rel_ref)
    return candidate


def _read_task_text(
    data_root: Path,
    row: dict[str, Any],
    *,
    doc_cache: dict[str, tuple[tuple[int, int, int], str]] | None = None,
) -> str:
    md_ref = str(row.get("md_ref") or "").strip()
    if not md_ref:
        return ""
    path = _fast_resolve_under(data_root, md_ref)
    if path is None:
        return ""
    try:
        st = path.stat()
    except OSError:
        return ""
    sig = (st.st_ino, st.st_mtime_ns, st.st_size)
    if doc_cache is not None:
        cached = doc_cache.get(md_ref)
        if cached is not None and cached[0] == sig:
            return cached[1]
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return ""
    val = turns.description_of(turns.parse_task_doc(raw)) if raw.startswith("---") else ""
    if doc_cache is not None:
        doc_cache[md_ref] = (sig, val)
    return val


def _note_versions_index(store: "ViewStore", wanted_note_ids: set[str]) -> dict[str, list[dict[str, str]]]:
    if not wanted_note_ids:
        return {}
    out: dict[str, list[dict[str, str]]] = defaultdict(list)
    for r in _cached_read_rows(store, notelib.VERSIONS_FILE):
        nid = str(r.get("note_id") or "")
        if nid in wanted_note_ids:
            out[nid].append(r)
    for vs in out.values():
        vs.sort(key=lambda r: as_int(r.get("n")))
    return out


def _read_note_body_and_lead(
    store: "ViewStore",
    note_row: dict[str, str],
    versions: list[dict[str, str]] | None,
    *,
    note_cache: dict[str, tuple[tuple[str, str, int], str, str]] | None = None,
) -> tuple[str, str]:
    nid = str(note_row.get("id") or "")
    v_last = versions[-1] if versions else {}
    sig = (
        str(note_row.get("updated_at") or ""),
        str(v_last.get("file") or note_row.get("md_ref") or ""),
        len(versions or ()),
    )
    if note_cache is not None and nid:
        cached = note_cache.get(nid)
        if cached is not None and cached[0] == sig:
            return cached[1], cached[2]
    body = notelib.text_of(store, note_row, versions=versions)
    lead = str(notelib.parse(nid, body).get("lead") or "").strip() if body else ""
    if note_cache is not None and nid:
        note_cache[nid] = (sig, body, lead)
    return body, lead


def _task_in_project(row: dict[str, Any], project: str) -> bool:
    if not project:
        return True
    if str(row.get("project") or "") == project:
        return True
    members = {p.strip() for p in str(row.get("projects") or "").split(",") if p.strip()}
    return project in members


def _parse_json_list_field(raw: Any) -> list[dict[str, Any]]:
    if not raw or not isinstance(raw, str):
        return []
    try:
        parsed = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(parsed, list):
        return []
    return [dict(item) for item in parsed if isinstance(item, dict)]


def _parse_before_after_field(raw: Any) -> dict[str, Any] | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    before = str(parsed.get("before") or "")
    after = str(parsed.get("after") or "")
    raw_imgs = parsed.get("images")
    imgs: list[dict[str, str]] = []
    if isinstance(raw_imgs, list):
        for idx, im in enumerate(raw_imgs):
            if not isinstance(im, dict):
                continue
            url = str(im.get("url") or "")
            if not url:
                continue
            slot = str(im.get("slot") or "proof")
            if slot not in BEFORE_AFTER_SLOTS:
                slot = "proof"
            imgs.append({
                "id": str(im.get("id") or f"img_{idx + 1}"),
                "url": url,
                "caption": str(im.get("caption") or ""),
                "slot": slot,
            })
    if not before and not after and not imgs:
        return None
    return {"before": before, "after": after, "images": imgs}


def _normalize_choice_view(item: dict[str, Any], fallback_qid: str) -> dict[str, Any]:
    raw_opts = item.get("options")
    opts = [str(o) for o in raw_opts if isinstance(o, str)] if isinstance(raw_opts, list) else []
    rec = item.get("recommended_idx")
    rec_val = rec if (type(rec) is int and 0 <= rec < len(opts)) else None
    raw_sel = item.get("selected_indices")
    sel = (
        [i for i in raw_sel if type(i) is int and 0 <= i < len(opts)]
        if isinstance(raw_sel, list)
        else []
    )
    return {
        "question_id": str(item.get("question_id") or fallback_qid),
        "prompt": str(item.get("prompt") or ""),
        "multi": bool(item.get("multi", False)),
        "options": opts,
        "recommended_idx": rec_val,
        "selected_indices": sel,
    }


def _normalize_evidence_view(item: dict[str, Any]) -> dict[str, str]:
    kind = str(item.get("kind") or "file")
    if kind not in EVIDENCE_FACT_KINDS:
        kind = "file"
    return {
        "label": str(item.get("label") or ""),
        "value": str(item.get("value") or ""),
        "kind": kind,
    }


def _fold_task_entries(
    raw_rows: list[dict[str, str]],
    *,
    active_batch_note_id: str = "",
) -> list[dict[str, Any]]:
    """Pure append-only fold of task_entries.csv rows in seq order.

    - Any entry referenced by a later entry's ``supersedes_entry_id`` folds to
      ``status = 'superseded'`` and ``superseded_by_entry_id = newer.entry_id``.
    - Any active (non-superseded) ``verdict`` entry resolves all earlier ``open``
      ``decision`` entries and populates ``selected_indices`` on matching choices.
    - Any ``progress/context`` entry with ``detail_requested_at`` stamps currently
      open ``decision`` entries created before it.
    """
    if not raw_rows:
        return []
    ordered = sorted(
        raw_rows,
        key=lambda r: (as_int(r.get("seq")), str(r.get("at") or ""), str(r.get("entry_id") or "")),
    )
    superseded_by: dict[str, str] = {}
    for r in ordered:
        eid = str(r.get("entry_id") or "")
        sup = str(r.get("supersedes_entry_id") or "").strip()
        if eid and sup and sup not in superseded_by:
            superseded_by[sup] = eid

    views: list[dict[str, Any]] = []
    for r in ordered:
        eid = str(r.get("entry_id") or "")
        e_class = str(r.get("entry_class") or "progress")
        if e_class not in ENTRY_CLASSES:
            e_class = "progress"
        kind = str(r.get("kind") or ("progress" if e_class == "progress" else "question"))
        raw_stage = str(r.get("stage") or "").strip()
        if e_class == "decision" and kind != "verdict":
            stage_val = normalize_review_substage(raw_stage, is_delivery=(kind == "delivery"))
        elif raw_stage in REVIEW_SUBSTAGES and raw_stage:
            stage_val = normalize_review_substage(raw_stage, is_delivery=(kind == "delivery"))
        else:
            stage_val = ""
        raw_ball = str(r.get("ball") or "").strip()
        ball_val = raw_ball if raw_ball in DECISION_BALL_OWNERS else ""
        status_val = str(r.get("status") or ("logged" if e_class == "progress" else "open"))
        if status_val not in ("logged", "open", "resolved", "superseded"):
            status_val = "logged"
        if eid in superseded_by:
            status_val = "superseded"

        choices = [
            _normalize_choice_view(c, f"q_{_hex_sha(f'{eid}:{idx}', 8)}")
            for idx, c in enumerate(_parse_json_list_field(r.get("choices_json")))
        ]
        evidence = [
            _normalize_evidence_view(ev)
            for ev in _parse_json_list_field(r.get("evidence_json"))
            if ev.get("label") or ev.get("value")
        ]
        views.append({
            "entry_id": eid,
            "task_id": str(r.get("task_id") or ""),
            "seq": as_int(r.get("seq")),
            "op_id": str(r.get("op_id") or ""),
            "at": str(r.get("at") or ""),
            "actor": str(r.get("actor") or ""),
            "actor_role": str(r.get("actor_role") or ""),
            "entry_class": e_class,
            "kind": kind,
            "stage": stage_val,
            "ball": ball_val,
            "status": status_val,
            "supersedes_entry_id": str(r.get("supersedes_entry_id") or ""),
            "superseded_by_entry_id": superseded_by.get(eid, str(r.get("superseded_by_entry_id") or "")),
            "batch_note_id": str(r.get("batch_note_id") or "") or (
                active_batch_note_id if status_val == "open" else ""
            ),
            "headline": str(r.get("headline") or ""),
            "body_md": str(r.get("body_md") or ""),
            "choices": choices,
            "before_after": _parse_before_after_field(r.get("before_after_json")),
            "evidence": evidence,
            "detail_requested_at": str(r.get("detail_requested_at") or ""),
        })

    # Apply non-superseded verdict resolutions and detail_requested_at forward in seq order.
    for idx, v in enumerate(views):
        if v["kind"] == "verdict" and v["status"] != "superseded":
            ans_by_qid = {
                str(c.get("question_id") or ""): list(c.get("selected_indices") or [])
                for c in v["choices"]
                if c.get("question_id")
            }
            for prior in views[:idx]:
                if prior["entry_class"] == "decision" and prior["status"] == "open":
                    prior["status"] = "resolved"
                    prior["batch_note_id"] = str(prior.get("batch_note_id") or "")
                    if ans_by_qid:
                        for pc in prior["choices"]:
                            pqid = pc["question_id"]
                            if pqid in ans_by_qid:
                                pc["selected_indices"] = ans_by_qid[pqid]
        elif v["entry_class"] == "progress" and v["detail_requested_at"] and v["status"] != "superseded":
            stamp_dt = v["detail_requested_at"]
            for prior in views[:idx]:
                if prior["entry_class"] == "decision" and prior["status"] == "open":
                    prior["detail_requested_at"] = stamp_dt

    if active_batch_note_id:
        for v in views:
            if v["entry_class"] == "decision" and v["status"] == "open" and not v["batch_note_id"]:
                v["batch_note_id"] = active_batch_note_id
    else:
        for v in views:
            if v["status"] != "open" and v["batch_note_id"] == active_batch_note_id:
                v["batch_note_id"] = ""

    return views


def _public_entry_view(folded_entry: dict[str, Any]) -> dict[str, Any]:
    return {k: val for k, val in folded_entry.items() if k != "op_id"}


def _merge_open_entry_choices(open_entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    seen_qids: set[str] = set()
    for entry in open_entries:
        eid = str(entry.get("entry_id") or "")
        for c in entry.get("choices") or []:
            qid = str(c.get("question_id") or "")
            if qid in seen_qids:
                qid = f"{eid}:{qid}"
            seen_qids.add(qid)
            merged.append({**c, "question_id": qid})
    return merged


def _item_comment_view(row: dict[str, Any]) -> dict[str, str]:
    return {
        "comment_id": str(row.get("comment_id") or ""),
        "task_id": str(row.get("task_id") or ""),
        "entry_id": str(row.get("entry_id") or ""),
        "batch_note_id": str(row.get("batch_note_id") or ""),
        "target_key": str(row.get("target_key") or ""),
        "target_label": str(row.get("target_label") or ""),
        "comment": str(row.get("comment") or ""),
        "actor": str(row.get("actor") or ""),
        "at": str(row.get("at") or ""),
    }


def parse_batch_note_slices(markdown_text: str) -> tuple[str, dict[str, str]]:
    """Split a coordinator batch summary note into (intro_md, {task_id: slice_md}).

    Splits on ATX ``##`` / ``###`` headings containing ``tk_[0-9a-f]{8}`` outside
    fenced code blocks. Sibling task sections never leak into another task's slice.
    """
    if not markdown_text:
        return "", {}
    lines = markdown_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    intro_lines: list[str] = []
    raw_slices: dict[str, list[str]] = defaultdict(list)
    heading_fallbacks: dict[str, str] = {}

    in_fence = False
    seen_first_task_section = False
    active_task_ids: list[str] = []
    active_level = 0
    skipped_top_h1 = False

    for line in lines:
        stripped = line.lstrip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            if not seen_first_task_section:
                intro_lines.append(line)
            elif active_task_ids:
                for tid in active_task_ids:
                    raw_slices[tid].append(line)
            continue

        if not in_fence:
            m = _ATX_HEADING_RE.match(line)
            if m is not None:
                level = len(m.group(1))
                htext = m.group(2).strip()
                if level == 1 and not seen_first_task_section and not skipped_top_h1 and not intro_lines:
                    skipped_top_h1 = True
                    continue
                if level in (2, 3):
                    found_tids = list(dict.fromkeys(_BATCH_TASK_ID_RE.findall(htext)))
                    if found_tids:
                        seen_first_task_section = True
                        active_task_ids = found_tids
                        active_level = level
                        remainder = _BATCH_TASK_ID_RE.sub("", htext).strip(" \t—–-:|·")
                        for tid in found_tids:
                            if remainder and tid not in heading_fallbacks:
                                heading_fallbacks[tid] = remainder
                            raw_slices.setdefault(tid, [])
                        continue
                    if seen_first_task_section and active_level and level <= active_level:
                        active_task_ids = []
                        active_level = 0
                        continue

        if not seen_first_task_section:
            intro_lines.append(line)
        elif active_task_ids:
            for tid in active_task_ids:
                raw_slices[tid].append(line)

    intro_md = "\n".join(intro_lines).strip()
    slices: dict[str, str] = {}
    for tid, slines in raw_slices.items():
        body = "\n".join(slines).strip()
        slices[tid] = body if body else heading_fallbacks.get(tid, "")
    return intro_md, slices


def _clean_choices_input(raw: Any, entry_id: str) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise HTTPException(status_code=422, detail="choices must be a list of choice questions")
    if len(raw) > MAX_CHOICES_COUNT:
        raise HTTPException(status_code=422, detail=f"choices takes at most {MAX_CHOICES_COUNT} questions")
    cleaned: list[dict[str, Any]] = []
    seen_qids: set[str] = set()
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            raise HTTPException(status_code=422, detail="each choice question must be an object")
        prompt = item.get("prompt") if "prompt" in item else item.get("question")
        if not isinstance(prompt, str) or not prompt.strip():
            raise HTTPException(status_code=422, detail="each choice question requires a non-empty prompt")
        prompt_clean = prompt.strip()
        if len(prompt_clean) > MAX_HEADLINE_CHARS:
            raise HTTPException(status_code=422, detail=f"choice prompt is at most {MAX_HEADLINE_CHARS} characters")
        opts_raw = item.get("options")
        if not isinstance(opts_raw, list) or not all(isinstance(o, str) for o in opts_raw):
            raise HTTPException(status_code=422, detail="choice options must be a list of strings")
        opts_clean = [o.strip() for o in opts_raw if o.strip()]
        if len(opts_clean) < MIN_CHOICE_OPTIONS_COUNT or len(opts_clean) > MAX_CHOICE_OPTIONS_COUNT:
            raise HTTPException(
                status_code=422,
                detail=f"choice options must have between {MIN_CHOICE_OPTIONS_COUNT} and {MAX_CHOICE_OPTIONS_COUNT} non-empty items",
            )
        if any(len(o) > MAX_OPTION_TEXT_CHARS for o in opts_clean):
            raise HTTPException(
                status_code=422,
                detail=f"each choice option is at most {MAX_OPTION_TEXT_CHARS} characters",
            )
        multi = item.get("multi", False)
        if not isinstance(multi, bool):
            raise HTTPException(status_code=422, detail="choice multi must be a boolean")
        rec = item.get("recommended_idx")
        if rec is not None and (type(rec) is not int or rec < 0 or rec >= len(opts_clean)):
            raise HTTPException(status_code=422, detail="choice recommended_idx is out of range")
        raw_qid = item.get("question_id")
        if raw_qid is not None and not isinstance(raw_qid, str):
            raise HTTPException(status_code=422, detail="choice question_id must be text")
        qid = (raw_qid or "").strip()[:80] or f"q_{_hex_sha(f'{entry_id}:{idx}', 8)}"
        if qid in seen_qids:
            raise HTTPException(status_code=422, detail=f"duplicate question_id {qid!r} in choices")
        seen_qids.add(qid)
        cleaned.append({
            "question_id": qid,
            "prompt": prompt_clean,
            "multi": multi,
            "options": opts_clean,
            "recommended_idx": rec,
            "selected_indices": [],
        })
    return cleaned


def _clean_before_after_input(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise HTTPException(status_code=422, detail="before_after must be an object")
    before = raw.get("before", "")
    after = raw.get("after", "")
    if not isinstance(before, str) or not isinstance(after, str):
        raise HTTPException(status_code=422, detail="before_after.before and after must be text")
    before_clean = before.strip()[:MAX_COMMENT_CHARS]
    after_clean = after.strip()[:MAX_COMMENT_CHARS]
    raw_imgs = raw.get("images")
    imgs_clean: list[dict[str, str]] = []
    if raw_imgs is not None:
        if not isinstance(raw_imgs, list):
            raise HTTPException(status_code=422, detail="before_after.images must be a list")
        if len(raw_imgs) > MAX_BEFORE_AFTER_IMAGES_COUNT:
            raise HTTPException(
                status_code=422,
                detail=f"before_after.images takes at most {MAX_BEFORE_AFTER_IMAGES_COUNT} images",
            )
        for idx, im in enumerate(raw_imgs):
            if not isinstance(im, dict):
                raise HTTPException(status_code=422, detail="each before_after image must be an object")
            url = im.get("url")
            if not isinstance(url, str) or not url.strip():
                raise HTTPException(status_code=422, detail="each before_after image requires url")
            cap = im.get("caption", "")
            if not isinstance(cap, str):
                raise HTTPException(status_code=422, detail="before_after image caption must be text")
            slot = im.get("slot", "proof")
            if not isinstance(slot, str) or slot not in BEFORE_AFTER_SLOTS:
                raise HTTPException(status_code=422, detail="before_after image slot must be before, after or proof")
            imid = im.get("id", "")
            if not isinstance(imid, str):
                raise HTTPException(status_code=422, detail="before_after image id must be text")
            imgs_clean.append({
                "id": imid.strip()[:80] or f"img_{idx + 1}",
                "url": url.strip()[:MAX_ITEM_TEXT_CHARS],
                "caption": cap.strip()[:MAX_REF_CHARS],
                "slot": slot,
            })
    if not before_clean and not after_clean and not imgs_clean:
        return None
    return {"before": before_clean, "after": after_clean, "images": imgs_clean}


def _clean_evidence_input(raw: Any) -> list[dict[str, str]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise HTTPException(status_code=422, detail="evidence must be a list of facts")
    if len(raw) > MAX_EVIDENCE_FACTS_COUNT:
        raise HTTPException(status_code=422, detail=f"evidence takes at most {MAX_EVIDENCE_FACTS_COUNT} facts")
    cleaned: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise HTTPException(status_code=422, detail="each evidence fact must be an object")
        label = item.get("label")
        value = item.get("value")
        kind = item.get("kind", "file")
        if not isinstance(label, str) or not label.strip():
            raise HTTPException(status_code=422, detail="each evidence fact requires label")
        if not isinstance(value, str) or not value.strip():
            raise HTTPException(status_code=422, detail="each evidence fact requires value")
        if not isinstance(kind, str) or kind not in EVIDENCE_FACT_KINDS:
            raise HTTPException(
                status_code=422,
                detail=f"evidence.kind must be one of: {', '.join(sorted(EVIDENCE_FACT_KINDS))}",
            )
        cleaned.append({
            "label": label.strip()[:MAX_REF_CHARS],
            "value": value.strip()[:MAX_STEP_CHARS],
            "kind": kind,
        })
    return cleaned


def write_task_entry(store: "ViewStore", task_id: str, body: dict[str, Any]) -> dict[str, Any]:
    """POST /api/tasks/{id}/entries (a decision entry; an agent's note goes through /progress)."""
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="body must be a JSON object")
    actor = identity_of(body) or "operator"
    _req_key, op_id = _require_request_key(body, actor)

    entry_class = body.get("entry_class")
    if not isinstance(entry_class, str) or entry_class.strip() not in ENTRY_CLASSES:
        raise HTTPException(status_code=422, detail="entry_class must be 'progress' or 'decision'")
    entry_class = entry_class.strip()

    raw_kind = body.get("kind")
    if not isinstance(raw_kind, str) or not raw_kind.strip():
        raise HTTPException(status_code=422, detail="kind is required")
    kind = raw_kind.strip()
    if entry_class == "progress":
        if kind not in PROGRESS_ENTRY_KINDS:
            raise HTTPException(
                status_code=422,
                detail=f"kind for progress entry must be one of: {', '.join(sorted(PROGRESS_ENTRY_KINDS))}",
            )
    else:
        if kind not in DECISION_WRITE_KINDS:
            raise HTTPException(
                status_code=422,
                detail=f"kind for decision entry must be one of: {', '.join(sorted(DECISION_WRITE_KINDS))}",
            )

    raw_stage = _clean_optional_str(body, "stage", max_len=40) or ""
    if entry_class == "progress":
        if raw_stage:
            raise HTTPException(status_code=422, detail="stage must be empty for progress entries")
    elif raw_stage and raw_stage not in REVIEW_SUBSTAGES:
        raise HTTPException(
            status_code=422,
            detail=f"stage {raw_stage!r} is not valid (use to_launch, doing_blocked, to_accept)",
        )

    raw_ball = _clean_optional_str(body, "ball", max_len=40) or ""
    if entry_class == "progress":
        if raw_ball:
            raise HTTPException(status_code=422, detail="ball must be empty for progress entries")
        final_ball = ""
    else:
        if raw_ball and raw_ball not in DECISION_BALL_OWNERS:
            raise HTTPException(status_code=422, detail="ball for decision entry must be 'operator' or 'coordinator'")
        final_ball = raw_ball or "operator"

    planned_entry_id = entry_id_for(task_id, op_id)
    choices = _clean_choices_input(body.get("choices"), planned_entry_id)
    if entry_class == "progress" and choices:
        raise HTTPException(status_code=422, detail="choices belong on decision entries, not progress entries")

    headline = _clean_optional_str(body, "headline", max_len=MAX_HEADLINE_CHARS) or ""
    if not headline and not choices:
        raise HTTPException(status_code=422, detail="headline is required when choices is empty")

    body_md = _clean_optional_str(body, "body_md", max_len=MAX_BODY_MD_CHARS) or ""
    leftovers = _clean_list_of_strings(body.get("leftovers"), "leftovers")
    if entry_class == "progress" and leftovers:
        raise HTTPException(status_code=422, detail="leftovers belong on decision entries, not progress entries")
    before_after = _clean_before_after_input(body.get("before_after"))
    evidence = _clean_evidence_input(body.get("evidence"))
    supersedes_id = _clean_optional_str(body, "supersedes_entry_id", max_len=80) or ""
    req_att = _clean_optional_str(body, "human_attention", max_len=40) or ""
    if req_att and req_att not in ("internal", "may_need", "critical"):
        raise HTTPException(status_code=422, detail="human_attention must be internal, may_need or critical")

    actor_role = _clean_optional_str(body, "actor_role", max_len=40) or ""
    worktree = _clean_optional_str(body, "worktree", max_len=MAX_REF_CHARS)
    branch = _clean_optional_str(body, "branch", max_len=MAX_REF_CHARS)
    sha = _clean_optional_str(body, "sha", max_len=80)
    next_step = _clean_optional_str(body, "next_step", max_len=MAX_STEP_CHARS)

    canonical = {
        "op": "task_entry_write",
        "task_id": task_id,
        "entry_class": entry_class,
        "kind": kind,
        "stage": raw_stage,
        "ball": raw_ball,
        "headline": headline,
        "body_md": body_md,
        "choices": choices,
        "leftovers": leftovers,
        "before_after": before_after,
        "evidence": evidence,
        "supersedes_entry_id": supersedes_id,
        "human_attention": req_att,
        "actor_role": actor_role,
        "worktree": worktree,
        "branch": branch,
        "sha": sha,
        "next_step": next_step,
    }
    payload_hash = writekeys.digest(canonical)

    probed_git = _probe_task_git_outside_lock(store, task_id) if (is_agent(actor) and entry_class == "decision") else None
    with _marks_write_guard(store):
        resume_task_ops(store, task_id)
        _adopt_pending_chat_marks(store)
        prior = _read_existing_op(store.data_root, task_id, op_id, payload_hash)
        if prior is not None and prior.get("stage") == "projected":
            return {**prior["response"], "existing": True}

        ctx = _load_task_disk_context(store, task_id, probed_git=probed_git)
        task_row = ctx["task_row"]
        # A note in the thread is a comment: the operator takes those on a #think task too.
        _check_agent_writable(task_id, task_row, actor if entry_class == "decision" else "", "writing a task thread entry")

        folded_existing = _fold_task_entries(ctx["entry_rows"])
        existing_by_eid = {e["entry_id"]: e for e in folded_existing}
        if supersedes_id:
            sup_target = existing_by_eid.get(supersedes_id)
            if sup_target is None:
                raise HTTPException(status_code=422, detail=f"supersedes_entry_id {supersedes_id!r} not found on {task_id}")
            if sup_target["superseded_by_entry_id"] and sup_target["superseded_by_entry_id"] != planned_entry_id:
                raise HTTPException(
                    status_code=409,
                    detail=f"entry {supersedes_id} is already superseded by {sup_target['superseded_by_entry_id']}",
                )

        at = now_iso()
        accepted_ns = taskretry.now_ns()
        entry_seq = ctx["max_entry_seq"] + 1
        base = ctx["base_state"]
        had_doing = bool(ctx["had_doing"])

        assessment_rows: list[dict[str, str]] = []
        eff_att = ctx["eff_att"]
        if req_att:
            has_easy = bool(str(task_row.get("easy_at") or "").strip())
            assess_row = _build_assessment_row(
                task_id=task_id,
                op_id=op_id,
                target_seq=ctx["max_assess_seq"] + 1,
                at=at,
                actor=actor,
                actor_role=actor_role or ("worker" if is_agent(actor) else "operator"),
                comment=headline or (choices[0]["prompt"] if choices else kind),
                requested_axes={"human_attention": req_att},
                prev_assess=ctx["latest_assess"],
                eff_origin=ctx["eff_origin"],
                eff_att=eff_att,
                has_easy=has_easy,
            )
            assessment_rows.append(assess_row)
            eff_att = compute_effective_human_attention(
                task_row,
                eff_origin=ctx["eff_origin"],
                latest_assessment=assess_row,
                auto_comp=ctx["auto_comp"],
                has_claimed_commits=ctx["has_claimed_commits"],
            )

        state_rows: list[dict[str, str]] = []
        item_rows: list[dict[str, str]] = []
        target_state_seq = ctx["max_state_seq"]
        sub_id = str(base.get("submission_id") or "")

        if entry_class == "progress":
            final_stage = ""
            entry_status = "logged"
            resolved_role = actor_role or str(base.get("role") or "") or ("worker" if is_agent(actor) else "operator")
        else:
            final_stage = normalize_review_substage(
                raw_stage,
                from_doing=had_doing,
                is_delivery=(kind == "delivery"),
            )
            entry_status = "open"
            target_state_seq = ctx["max_state_seq"] + 1
            prev_sub_id = str(base.get("submission_id") or "")
            sub_id = submission_id_for(task_id, op_id)
            # Keep prior submission unclosed when adding Q2 alongside Q1 so Q1's handover items stay open,
            # while closing and resolving any superseded entry's submission items cleanly.
            other_open_remaining = any(
                e["entry_class"] == "decision" and e["status"] == "open" and e["entry_id"] != supersedes_id
                for e in folded_existing
            )
            sup_sub_id = ""
            if supersedes_id:
                sup_entry = existing_by_eid.get(supersedes_id)
                if sup_entry is not None:
                    sup_sub_id = next(
                        (
                            str(s.get("submission_id") or "")
                            for s in reversed(ctx["state_rows"])
                            if s.get("op_id") == sup_entry["op_id"]
                        ),
                        submission_id_for(task_id, str(sup_entry["op_id"])),
                    )
            prior_valid_subs = _active_review_submissions(ctx["state_rows"], prev_sub_id)
            if other_open_remaining:
                closed_sub_id = sup_sub_id
                subs_to_close = {sup_sub_id} if sup_sub_id else set()
            else:
                closed_sub_id = sup_sub_id or prev_sub_id
                subs_to_close = prior_valid_subs | ({sup_sub_id} if sup_sub_id else set())
            tkind = "report_done" if kind == "delivery" else "ask_human"
            owner = (
                actor
                if is_agent(actor) and (not base.get("owner_agent") or kind == "delivery")
                else str(base.get("owner_agent") or "")
            )
            resolved_role = actor_role or (
                "handed_over" if kind == "delivery" else (str(base.get("role") or "") or "working")
            )
            reason_summary = (headline or (choices[0]["prompt"] if choices else kind))[:MAX_REASON_CHARS]
            new_state = {
                "id": state_id_for(task_id, op_id),
                "task_id": task_id,
                "seq": str(target_state_seq),
                "op_id": op_id,
                "at": at,
                "actor": actor,
                "transition_kind": tkind,
                "agent_status": "review",
                "agent_substage": final_stage,
                "reason": reason_summary,
                "submission_id": sub_id,
                "closed_submission_id": closed_sub_id,
                "note_id": str(base.get("note_id") or ""),
                "note_version": str(base.get("note_version") or "0"),
                "reported_files_n": str(base.get("reported_files_n") or "0"),
                "owner_agent": owner,
                "role": resolved_role,
                "ball": final_ball,
                "waiting_on": final_ball,
                "worktree": worktree if worktree is not None else str(base.get("worktree") or ""),
                "branch": branch if branch is not None else str(base.get("branch") or ""),
                "sha": sha if sha is not None else str(base.get("sha") or ""),
                "next_step": next_step if next_step is not None else str(base.get("next_step") or ""),
                "goal_check": str(base.get("goal_check") or ""),
            }
            state_rows.append(new_state)

            ev_seq = ctx["max_item_event_seq"]
            if subs_to_close:
                closed_sup_items = _close_open_items_rows(
                    ctx["item_rows"],
                    cur_sub=closed_sub_id,
                    valid_subs=subs_to_close,
                    op_id=op_id,
                    task_id=task_id,
                    start_ev_seq=ev_seq,
                    at=at,
                    actor=actor,
                    resolution="superseded",
                )
                item_rows.extend(closed_sup_items)
                ev_seq += len(closed_sup_items)
            for pos, ltxt in enumerate(leftovers):
                ev_seq += 1
                iid = item_id_for(sub_id, "leftover", pos)
                item_rows.append({
                    "event_id": item_event_id_for(op_id, iid, "opened"),
                    "event_seq": str(ev_seq),
                    "op_id": op_id,
                    "item_id": iid,
                    "submission_id": sub_id,
                    "task_id": task_id,
                    "note_id": "",
                    "note_version": "0",
                    "position": str(pos),
                    "event_kind": "opened",
                    "item_kind": "leftover",
                    "text": ltxt,
                    "resolution": "",
                    "spawned_task_id": "",
                    "return_key": "",
                    "comment": "",
                    "at": at,
                    "actor": actor,
                })

        entry_row = {
            "entry_id": planned_entry_id,
            "task_id": task_id,
            "seq": str(entry_seq),
            "op_id": op_id,
            "at": at,
            "actor": actor,
            "actor_role": resolved_role,
            "entry_class": entry_class,
            "kind": kind,
            "stage": final_stage,
            "ball": final_ball,
            "status": entry_status,
            "supersedes_entry_id": supersedes_id,
            "superseded_by_entry_id": "",
            "batch_note_id": "",
            "headline": headline,
            "body_md": body_md,
            "choices_json": json.dumps(choices, ensure_ascii=False),
            "before_after_json": json.dumps(before_after, ensure_ascii=False) if before_after is not None else "",
            "evidence_json": json.dumps(evidence, ensure_ascii=False),
            "detail_requested_at": "",
        }
        folded_after = _fold_task_entries([*ctx["entry_rows"], entry_row])
        created_view = next(
            (_public_entry_view(e) for e in folded_after if e["entry_id"] == planned_entry_id),
            _public_entry_view(_fold_task_entries([entry_row])[0]),
        )
        response: dict[str, Any] = {
            "task_id": task_id,
            "op_id": op_id,
            "submission_id": sub_id if entry_class == "decision" else "",
            "entry": created_view,
            "agent_state": _state_view(state_rows[0]) if state_rows else (
                _state_view(base) if ctx["state_rows"] else None
            ),
            "effective_human_attention": eff_att,
        }
        op_record = {
            "op_id": op_id,
            "op_kind": "task_entry_write",
            "task_id": task_id,
            "seq": target_state_seq,
            "accepted_at_ns": accepted_ns,
            "at": at,
            "payload_hash": payload_hash,
            "stage": "committed_intent",
            "state_rows": state_rows,
            "handover_item_rows": item_rows,
            "entry_rows": [entry_row],
            "assessment_rows": assessment_rows,
            "spawned_tasks": [],
            "task_changes": {},
            "event_rows": [],
            "response": response,
        }
        atomic_write_json(_op_path(store.data_root, task_id, op_id), op_record)
        _apply_op_projections(store.data_root, op_record, store=store)
        store.rebuild_tasks()
        return response


def comment_task_items(store: "ViewStore", task_id: str, body: dict[str, Any]) -> dict[str, Any]:
    """POST /api/tasks/{id}/comments (operator-only item comments + optional request_details without stage change)."""
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="body must be a JSON object")
    _req_key, op_id = _require_request_key(body, "operator")

    batch_note_id = _clean_optional_str(body, "batch_note_id", max_len=80) or ""
    req_details_raw = body.get("request_details", False)
    if not isinstance(req_details_raw, bool):
        raise HTTPException(status_code=422, detail="request_details must be a boolean")
    request_details = req_details_raw

    raw_comments = body.get("comments")
    if raw_comments is None:
        raw_comments = []
    if not isinstance(raw_comments, list):
        raise HTTPException(status_code=422, detail="comments must be a list")
    if len(raw_comments) > MAX_ITEM_COMMENTS_PER_REQ:
        raise HTTPException(status_code=422, detail=f"comments takes at most {MAX_ITEM_COMMENTS_PER_REQ} items")

    cleaned_comments: list[dict[str, str]] = []
    for item in raw_comments:
        if not isinstance(item, dict):
            raise HTTPException(status_code=422, detail="each comment item must be an object")
        tkey = item.get("target_key")
        tlabel = item.get("target_label", "")
        eid = item.get("entry_id", "")
        ctext = item.get("comment")
        if not isinstance(tkey, str) or not tkey.strip():
            raise HTTPException(status_code=422, detail="comment.target_key is required")
        if not isinstance(tlabel, str):
            raise HTTPException(status_code=422, detail="comment.target_label must be text")
        if eid is not None and not isinstance(eid, str):
            raise HTTPException(status_code=422, detail="comment.entry_id must be text")
        if not isinstance(ctext, str):
            raise HTTPException(status_code=422, detail="comment.comment must be text")
        ctext_clean = ctext.strip()[:MAX_COMMENT_CHARS]
        if not ctext_clean:
            continue
        cleaned_comments.append({
            "target_key": tkey.strip()[:MAX_TARGET_KEY_CHARS],
            "target_label": (tlabel.strip() or tkey.strip())[:MAX_TARGET_LABEL_CHARS],
            "entry_id": (eid or "").strip()[:80],
            "comment": ctext_clean,
        })

    if not cleaned_comments and not request_details:
        raise HTTPException(
            status_code=422,
            detail="at least one non-empty comment or request_details=true is required",
        )

    payload_hash = writekeys.digest({
        "op": "task_comments",
        "task_id": task_id,
        "batch_note_id": batch_note_id,
        "request_details": request_details,
        "comments": cleaned_comments,
    })

    with _marks_write_guard(store):
        resume_task_ops(store, task_id)
        _adopt_pending_chat_marks(store)
        prior = _read_existing_op(store.data_root, task_id, op_id, payload_hash)
        if prior is not None and prior.get("stage") == "projected":
            replayed = {**prior["response"], "existing": True}
        else:
            replayed = None
            ctx = _load_task_disk_context(store, task_id)
            task_row = ctx["task_row"]
            if str(task_row.get("archived_at") or "").strip():
                raise HTTPException(status_code=409, detail="the task is archived")

            base = ctx["base_state"]
            cur_sub = str(base.get("submission_id") or "")
            folded_entries = _fold_task_entries(ctx["entry_rows"])
            open_entries = [e for e in folded_entries if e["entry_class"] == "decision" and e["status"] == "open"]
            recipient = (
                str(base.get("owner_agent") or "")
                or pending_agent(task_row)
                or next((str(e.get("actor") or "") for e in reversed(open_entries) if is_agent(e.get("actor"))), "")
            )
            project = str(task_row.get("project") or "")
            at = now_iso()
            accepted_ns = taskretry.now_ns()

            # A comment on one chat's question goes to that chat.
            about = [(str(e["actor"]), str(e["entry_id"])) for e in open_entries
                     if e["entry_id"] in {item["entry_id"] for item in cleaned_comments} and is_agent(e.get("actor"))]
            if len({who for who, _ in about}) == 1:
                recipient = about[0][0]
            will_deliver = is_agent(recipient)
            comment_rows: list[dict[str, str]] = []
            msg_bullets: list[str] = []
            for idx, item in enumerate(cleaned_comments):
                comment_rows.append({
                    "comment_id": item_comment_id_for(task_id, op_id, idx),
                    "task_id": task_id,
                    "op_id": op_id,
                    "at": at,
                    "actor": "operator",
                    "submission_id": cur_sub,
                    "entry_id": item["entry_id"],
                    "batch_note_id": batch_note_id,
                    "target_key": item["target_key"],
                    "target_label": item["target_label"],
                    "comment": item["comment"],
                    "delivered": "yes" if will_deliver else "no",
                })
                msg_bullets.append(f"- [{item['target_label']} ({item['target_key']})] {item['comment']}")

            detail_entry_rows: list[dict[str, str]] = []
            if request_details:
                detail_entry_rows.append({
                    "entry_id": entry_id_for(task_id, op_id),
                    "task_id": task_id,
                    "seq": str(ctx["max_entry_seq"] + 1),
                    "op_id": op_id,
                    "at": at,
                    "actor": "operator",
                    "actor_role": "operator",
                    "entry_class": "progress",
                    "kind": "context",
                    "stage": "",
                    "ball": "",
                    "status": "logged",
                    "supersedes_entry_id": "",
                    "superseded_by_entry_id": "",
                    "batch_note_id": batch_note_id,
                    "headline": "Operator requested more details on this task",
                    "body_md": "\n".join(msg_bullets),
                    "choices_json": "[]",
                    "before_after_json": "",
                    "evidence_json": "[]",
                    "detail_requested_at": at,
                })

            outbox_add: list[dict[str, Any]] = []
            return_keys: list[str] = []
            if will_deliver:
                rkey = return_key_for(op_id, task_id, 0)
                head = (
                    f"Operator requested additional details on {task_id} (stage unchanged)."
                    if request_details
                    else f"Operator commented on {task_id} (stage unchanged)."
                )
                parts = [head]
                if batch_note_id:
                    parts.append(f"Batch summary: {batch_note_id}")
                if msg_bullets:
                    parts.append("\n".join(msg_bullets))
                outbox_add.append({
                    "id": rkey,
                    "kind": "send",
                    "project": project,
                    "from_agent": "operator",
                    "to": recipient,
                    "text": msgledger.clean_text("\n\n".join(parts)),
                    "reply_to": "",
                    "answers": next((entry_id for who, entry_id in about if who == recipient), ""),
                })
                return_keys.append(rkey)
                for idx, (who, entry_id) in enumerate(about, start=1):
                    if (who, entry_id) != (recipient, outbox_add[0]["answers"]):
                        outbox_add.append({**outbox_add[0], "id": return_key_for(op_id, task_id, idx), "to": who, "answers": entry_id})
                        return_keys.append(outbox_add[-1]["id"])

            response = {
                "ok": True,
                "task_id": task_id,
                "op_id": op_id,
                "status": str(task_row.get("status") or ""),
                "detail_requested_at": at if request_details else "",
                "comments": [_item_comment_view(r) for r in comment_rows],
                "return_keys": return_keys,
            }
            op_record = {
                "op_id": op_id,
                "op_kind": "task_comments",
                "task_id": task_id,
                "seq": ctx["max_state_seq"],
                "accepted_at_ns": accepted_ns,
                "at": at,
                "payload_hash": payload_hash,
                "stage": "committed_intent",
                "state_rows": [],
                "handover_item_rows": [],
                "entry_rows": detail_entry_rows,
                "item_comment_rows": comment_rows,
                "assessment_rows": [],
                "spawned_tasks": [],
                "task_changes": {},
                "outbox_add": outbox_add,
                "event_rows": [],
                "response": response,
            }
            atomic_write_json(_op_path(store.data_root, task_id, op_id), op_record)
            _apply_op_projections(store.data_root, op_record, store=store)
            store.rebuild_tasks()

    flush_review_outbox(store, task_id)
    return replayed if replayed is not None else response


def create_control_center_batch(store: "ViewStore", body: dict[str, Any]) -> dict[str, Any]:
    """POST /api/control-center/batches (MCP task_control, op batch)."""
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="body must be a JSON object")
    actor = identity_of(body) or "operator"
    _req_key, op_id = _require_request_key(body, actor)

    raw_stage = _clean_optional_str(body, "stage", max_len=40) or ""
    if not raw_stage or raw_stage not in REVIEW_SUBSTAGES:
        raise HTTPException(
            status_code=422,
            detail="stage is required and must be one of: to_launch, doing_blocked, to_accept",
        )
    stage = normalize_review_substage(raw_stage)

    human_att = _clean_optional_str(body, "human_attention", max_len=40) or ""
    if human_att not in ("internal", "may_need", "critical"):
        raise HTTPException(status_code=422, detail="human_attention must be internal, may_need or critical")

    title = _clean_optional_str(body, "title", max_len=notelib.TITLE_MAX) or ""
    if not title:
        raise HTTPException(status_code=422, detail="title is required")
    summary = _clean_optional_str(body, "summary", max_len=MAX_HEADLINE_CHARS) or ""
    intro_md = _clean_optional_str(body, "intro_md", max_len=MAX_BODY_MD_CHARS) or ""
    raw_body_md = _clean_optional_str(body, "body_md", max_len=MAX_BATCH_BODY_MD_CHARS) or ""

    raw_tids = body.get("task_ids")
    if not isinstance(raw_tids, list) or not raw_tids or not all(isinstance(t, str) and t.strip() for t in raw_tids):
        raise HTTPException(status_code=422, detail="task_ids must be a non-empty list of task IDs")
    if len(raw_tids) > MAX_BATCH_TASKS_COUNT:
        raise HTTPException(status_code=422, detail=f"task_ids takes at most {MAX_BATCH_TASKS_COUNT} tasks")
    task_ids = list(dict.fromkeys(t.strip() for t in raw_tids))

    raw_sections = body.get("sections")
    section_slices: dict[str, str] = {}
    if raw_sections is not None:
        if not isinstance(raw_sections, list):
            raise HTTPException(status_code=422, detail="sections must be a list")
        for sec in raw_sections:
            if not isinstance(sec, dict):
                raise HTTPException(status_code=422, detail="each section must be an object")
            stid = sec.get("task_id")
            sslice = sec.get("slice_md")
            if not isinstance(stid, str) or not stid.strip():
                raise HTTPException(status_code=422, detail="section.task_id is required")
            if not isinstance(sslice, str):
                raise HTTPException(status_code=422, detail="section.slice_md must be text")
            section_slices[stid.strip()] = sslice.strip()[:MAX_BODY_MD_CHARS]

    if not raw_body_md and not section_slices:
        raise HTTPException(status_code=422, detail="provide either sections or body_md for the batch note")

    explicit_project = _clean_optional_str(body, "project", max_len=40) or ""
    anchor_task_id = task_ids[0]
    if not _SAFE_SEGMENT_RE.fullmatch(anchor_task_id):
        raise not_found("task", anchor_task_id)

    payload_hash = writekeys.digest({
        "op": "control_center_batch",
        "project": explicit_project,
        "stage": stage,
        "human_attention": human_att,
        "title": title,
        "summary": summary,
        "intro_md": intro_md,
        "body_md": raw_body_md,
        "sections": sorted(section_slices.items()),
        "task_ids": task_ids,
    })

    probed_by_tid: dict[str, gitwork.TaskGitProbe] = {}
    if is_agent(actor):
        for tid in task_ids:
            if _SAFE_SEGMENT_RE.fullmatch(tid):
                probed = _probe_task_git_outside_lock(store, tid)
                if probed is not None:
                    probed_by_tid[tid] = probed

    with task_write_guard(store):
        resume_task_ops(store)
        prior = _read_existing_op(store.data_root, anchor_task_id, op_id, payload_hash)
        if prior is not None and prior.get("stage") == "projected":
            return {**prior["response"], "existing": True}

        all_tasks_by_id = {
            str(r.get("id") or ""): r
            for r in read_rows_for_write(store.data_root / ENTITIES["task"].csv)
            if r.get("id")
        }
        missing = [tid for tid in task_ids if tid not in all_tasks_by_id]
        if missing:
            raise not_found("task", missing[0])

        resolved_project = explicit_project or str(all_tasks_by_id[anchor_task_id].get("project") or "")
        if not resolved_project or not (store.data_root / "projects" / resolved_project).is_dir():
            raise HTTPException(status_code=422, detail=f"unknown project {resolved_project!r}")
        for tid in task_ids:
            t_row = all_tasks_by_id[tid]
            if not _task_in_project(t_row, resolved_project):
                raise HTTPException(
                    status_code=422,
                    detail=f"task {tid} does not belong to project {resolved_project}",
                )

        if is_agent(actor):
            required_att = "internal"
            for tid in task_ids:
                t_ctx = _load_task_disk_context(store, tid, probed_git=probed_by_tid.get(tid))
                t_eff_att = str(t_ctx["eff_att"] or "may_need")
                if ATTENTION_RANK.get(t_eff_att, 1) > ATTENTION_RANK.get(required_att, 0):
                    required_att = t_eff_att
            if ATTENTION_RANK.get(human_att, 0) < ATTENTION_RANK.get(required_att, 0):
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"agents cannot pack {required_att} tasks into a lower {human_att} batch "
                        f"(minimum human_attention: {required_att})"
                    ),
                )

        if raw_body_md:
            note_body = raw_body_md if raw_body_md.lstrip().startswith("# ") else f"# {title}\n\n{raw_body_md}"
        else:
            blocks = [f"# {title}"]
            if intro_md or summary:
                blocks.append(intro_md or summary)
            for tid in task_ids:
                t_title = " ".join(str(all_tasks_by_id[tid].get("title") or tid).split())
                t_slice = section_slices.get(tid) or str(all_tasks_by_id[tid].get("agent_done_note") or t_title)
                blocks.append(f"### {tid} — {t_title}\n\n{t_slice}")
            note_body = "\n\n".join(blocks).rstrip()

        at = now_iso()
        accepted_ns = taskretry.now_ns()
        batch_id = cc_batch_id_for(op_id)
        batch_event_id = cc_batch_event_id_for(op_id, "opened")

        note_plan = {
            "kind": "review",
            "agent_id": actor if is_agent(actor) else "coordinator",
            "project": resolved_project,
            "task_id": "",
            "title": title,
            "text": note_body,
            "note_request_id": batch_note_request_id_for(op_id),
            "existing_note_id": "",
        }
        cc_batch_row = {
            "event_id": batch_event_id,
            "batch_id": batch_id,
            "note_id": "",
            "project": resolved_project,
            "op_id": op_id,
            "at": at,
            "actor": actor,
            "stage": stage,
            "human_attention": human_att,
            "title": title,
            "summary": summary,
            "task_ids_json": json.dumps(task_ids, ensure_ascii=False),
            "status": "open",
        }
        response: dict[str, Any] = {
            "ok": True,
            "op_id": op_id,
            "batch_id": batch_id,
            "note_id": "",
            "project": resolved_project,
            "stage": stage,
            "human_attention": human_att,
            "title": title,
            "summary": summary,
            "task_ids": task_ids,
        }
        op_record = {
            "op_id": op_id,
            "op_kind": "cc_batch_create",
            "task_id": anchor_task_id,
            "seq": 0,
            "accepted_at_ns": accepted_ns,
            "at": at,
            "payload_hash": payload_hash,
            "stage": "committed_intent",
            "note_plan": note_plan,
            "state_rows": [],
            "handover_item_rows": [],
            "entry_rows": [],
            "item_comment_rows": [],
            "cc_batch_rows": [cc_batch_row],
            "assessment_rows": [],
            "spawned_tasks": [],
            "task_changes": {},
            "event_rows": [],
            "response": response,
        }
        atomic_write_json(_op_path(store.data_root, anchor_task_id, op_id), op_record)
        _apply_op_projections(store.data_root, op_record, store=store)
        store.rebuild()
        return dict(op_record["response"])


def undo_control_center_op(store: "ViewStore", body: dict[str, Any]) -> dict[str, Any]:
    """POST /api/control-center/undo (operator-only undo for batch-verdict, single verdict, or batch creation)."""
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="body must be a JSON object")
    target_op = body.get("op_id") or body.get("verdict_op_id")
    if not isinstance(target_op, str) or not _SAFE_OP_ID_RE.fullmatch(target_op.strip()):
        raise HTTPException(status_code=422, detail="valid op_id is required")
    target_op = target_op.strip()
    req_id = body.get("request_id", "")
    if req_id is not None and not isinstance(req_id, str):
        raise HTTPException(status_code=422, detail="request_id must be a string")
    req_id_clean = (req_id or "").strip()

    explicit_tid = body.get("task_id", "")
    if explicit_tid is not None and not isinstance(explicit_tid, str):
        raise HTTPException(status_code=422, detail="task_id must be text")
    if explicit_tid and explicit_tid.strip():
        return undo_verdict_task(store, explicit_tid.strip(), target_op, request_id=req_id_clean)

    # 1. Check if target_op is a batch-verdict receipt in write_requests/task_ops/_batches/<op_id>.json
    batch_receipt_path = task_ops_root(store.data_root) / "_batches" / f"{target_op}.json"
    if batch_receipt_path.is_file():
        batch_rec = safe_read_json(batch_receipt_path, retries=0)
        if not isinstance(batch_rec, dict):
            raise HTTPException(status_code=409, detail=f"batch receipt {target_op} is unreadable")
        results = (batch_rec.get("response") or {}).get("results") or {}
        undone_results: dict[str, Any] = {}
        tids_to_flush: list[str] = []
        for tid, res in results.items():
            if not isinstance(res, dict) or not res.get("ok"):
                continue
            per_op = str(res.get("op_id") or "")
            if not per_op:
                continue
            per_req = f"{req_id_clean}:{tid}" if req_id_clean else f"undo-{target_op}-{tid}"
            undone_results[tid] = undo_verdict_task(
                store,
                tid,
                per_op,
                request_id=per_req,
                flush_outbox=False,
            )
            tids_to_flush.append(tid)
        for tid in tids_to_flush:
            flush_review_outbox(store, tid)
        return {
            "ok": True,
            "undone_batch_op_id": target_op,
            "undone_n": len(undone_results),
            "results": undone_results,
        }

    # 2. Locate per-task operation file across write_requests/task_ops/<tid>/<target_op>.json
    ops_base = task_ops_root(store.data_root)
    found_tid = ""
    found_rec: dict[str, Any] | None = None
    if ops_base.is_dir():
        for tdir in sorted(ops_base.iterdir()):
            if not tdir.is_dir() or tdir.is_symlink() or tdir.name.startswith(("_", ".")):
                continue
            cand = tdir / f"{target_op}.json"
            if cand.is_file():
                raw = safe_read_json(cand, retries=0)
                if isinstance(raw, dict):
                    found_tid = tdir.name
                    found_rec = raw
                    break
    if not found_tid or found_rec is None:
        raise not_found("operation", target_op)

    if found_rec.get("op_kind") == "handover_verdict":
        return undo_verdict_task(store, found_tid, target_op, request_id=req_id_clean)

    if found_rec.get("op_kind") == "cc_batch_create":
        req_body = {"request_id": req_id_clean or f"undo-{secrets.token_hex(8)}"}
        _rk, undo_op_id = _require_request_key(req_body, "operator")
        payload_hash = writekeys.digest({"op": "undo_cc_batch", "target_op": target_op})
        with task_write_guard(store):
            resume_task_ops(store, found_tid)
            prior = _read_existing_op(store.data_root, found_tid, undo_op_id, payload_hash)
            if prior is not None and prior.get("stage") == "projected":
                return {**prior["response"], "existing": True}
            refreshed_raw = safe_read_json(_op_path(store.data_root, found_tid, target_op), retries=0)
            refreshed_rec = refreshed_raw if isinstance(refreshed_raw, dict) else found_rec
            orig_rows = refreshed_rec.get("cc_batch_rows") or []
            if not orig_rows:
                raise HTTPException(status_code=422, detail=f"{target_op} has no batch record")
            orig = dict(orig_rows[0])
            batch_id = str(orig.get("batch_id") or "")
            batch_note_id = str(orig.get("note_id") or refreshed_rec.get("bound_note_id") or "")
            if batch_note_id and not orig.get("note_id"):
                orig["note_id"] = batch_note_id
            latest_batch_row = None
            for brow in read_rows_for_write(store.data_root / CONTROL_CENTER_BATCHES_CSV):
                if str(brow.get("batch_id") or "") == batch_id:
                    latest_batch_row = brow
            if latest_batch_row is None or str(latest_batch_row.get("status") or "") != "open":
                raise HTTPException(
                    status_code=409,
                    detail=f"cannot undo {target_op}: batch {batch_id or target_op} is already undone",
                )
            at = now_iso()
            accepted_ns = taskretry.now_ns()
            archive_stamp = today_yymm_dd()
            undone_row = {
                **orig,
                "event_id": cc_batch_event_id_for(undo_op_id, "undone"),
                "op_id": undo_op_id,
                "at": at,
                "actor": "operator",
                "status": "undone",
            }
            resp = {
                "ok": True,
                "op_id": undo_op_id,
                "undone_op_id": target_op,
                "batch_id": batch_id,
                "archived_note_id": batch_note_id,
            }
            op_rec = {
                "op_id": undo_op_id,
                "op_kind": "undo_cc_batch",
                "task_id": found_tid,
                "seq": 0,
                "accepted_at_ns": accepted_ns,
                "at": at,
                "payload_hash": payload_hash,
                "stage": "committed_intent",
                "state_rows": [],
                "handover_item_rows": [],
                "entry_rows": [],
                "item_comment_rows": [],
                "cc_batch_rows": [undone_row],
                "assessment_rows": [],
                "spawned_tasks": [],
                "task_changes": {},
                "archive_note": {"note_id": batch_note_id, "stamp": archive_stamp} if batch_note_id else None,
                "event_rows": [],
                "response": resp,
            }
            atomic_write_json(_op_path(store.data_root, found_tid, undo_op_id), op_rec)
            _apply_op_projections(store.data_root, op_rec, store=store)
            store.rebuild()
            return resp

    raise HTTPException(status_code=422, detail=f"operation {target_op} cannot be undone via control-center/undo")


def _fold_control_center_batches(raw_rows: list[dict[str, str]], project: str = "") -> list[dict[str, Any]]:
    by_batch: dict[str, dict[str, str]] = {}
    for row in raw_rows:
        bid = str(row.get("batch_id") or "")
        if bid:
            by_batch[bid] = row
    active: list[dict[str, Any]] = []
    for bid, row in by_batch.items():
        if str(row.get("status") or "") != "open":
            continue
        b_proj = str(row.get("project") or "")
        if project and b_proj != project:
            continue
        try:
            tids = json.loads(row.get("task_ids_json") or "[]")
        except ValueError:
            tids = []
        if not isinstance(tids, list):
            tids = []
        clean_tids = [str(t) for t in tids if isinstance(t, str) and t]
        if not clean_tids:
            continue
        raw_att = str(row.get("human_attention") or "may_need")
        att = raw_att if raw_att in ("internal", "may_need", "critical") else "may_need"
        active.append({
            "batch_id": bid,
            "note_id": str(row.get("note_id") or ""),
            "project": b_proj,
            "stage": normalize_review_substage(row.get("stage")),
            "human_attention": att,
            "title": str(row.get("title") or ""),
            "summary": str(row.get("summary") or ""),
            "task_ids": clean_tids,
            "updated_at": str(row.get("at") or ""),
        })
    return active


def _build_synthesized_evidence_and_media(
    store: "ViewStore",
    row: dict[str, Any],
    agent_state: dict[str, Any] | None,
    evidence_rows: list[dict[str, str]],
    note_row: dict[str, str] | None,
    *,
    note_versions: list[dict[str, str]] | None = None,
    note_cache: dict[str, tuple[tuple[str, str, int], str, str]] | None = None,
) -> tuple[list[dict[str, str]], dict[str, Any] | None, str]:
    facts: list[dict[str, str]] = []
    images: list[dict[str, str]] = []
    note_summary = ""

    note_id = str((agent_state or {}).get("note_id") or row.get("handover_note_id") or "").strip()
    if note_id:
        facts.append({"label": "Handover note", "value": note_id, "kind": "note"})
        if note_row is not None and not str(note_row.get("archived_at") or "").strip():
            _body, note_summary = _read_note_body_and_lead(
                store,
                note_row,
                note_versions,
                note_cache=note_cache,
            )

    sha = str((agent_state or {}).get("sha") or "").strip()
    if sha:
        facts.append({"label": "Commit", "value": sha, "kind": "commit"})

    files_n = as_int((row.get("auto_complexity") or {}).get("files_touched_n"))
    if files_n > 0:
        facts.append({"label": "Files touched", "value": f"{files_n} file(s)", "kind": "file"})

    for idx, ev in enumerate(evidence_rows):
        ekind = str(ev.get("kind") or "")
        etitle = str(ev.get("title") or "").strip()
        ebody = str(ev.get("body") or "").strip()
        if ekind == "image":
            ev_id = str(ev.get("id") or f"evimg_{idx + 1}")
            rel_file = str(ev.get("file") or "").strip()
            url = f"/api/tasks/{row.get('id', '')}/evidence/{ev_id}/file" if ev_id else rel_file
            if url:
                images.append({
                    "id": ev_id,
                    "url": url,
                    "caption": etitle,
                    "slot": "proof",
                })
        elif ekind == "text" and (etitle or ebody):
            facts.append({
                "label": etitle or "Evidence",
                "value": ebody[:MAX_REF_CHARS] or etitle,
                "kind": "test",
            })

    before_after = {"before": "", "after": "", "images": images} if images else None
    return facts, before_after, note_summary


def _build_card_for_task(
    store: "ViewStore",
    enriched_row: dict[str, Any],
    *,
    task_text: str,
    folded_entries: list[dict[str, Any]],
    comment_rows: list[dict[str, str]],
    evidence_rows: list[dict[str, str]],
    state_rows: list[dict[str, str]],
    notes_by_id: dict[str, dict[str, str]],
    note_versions_by_id: dict[str, list[dict[str, str]]] | None = None,
    note_cache: dict[str, tuple[tuple[str, str, int], str, str]] | None = None,
    packed_in_batch_note_id: str = "",
) -> dict[str, Any] | None:
    """Build strictly ONE active ControlCenterCardView for a task, or None if not waiting on Control Center."""
    if str(enriched_row.get("archived_at") or "").strip() or is_done(str(enriched_row.get("status") or "")):
        return None

    tid = str(enriched_row.get("id") or "")
    agent_state: dict[str, Any] | None = enriched_row.get("agent_state")
    open_entries = [e for e in folded_entries if e["entry_class"] == "decision" and e["status"] == "open"]
    open_items: list[dict[str, Any]] = [
        it for it in (enriched_row.get("open_items") or [])
        if str(it.get("item_kind") or "leftover") == "leftover"
    ]
    comment_views = [_item_comment_view(c) for c in comment_rows]
    had_doing = _task_had_doing_work(enriched_row, state_rows)

    if open_entries:
        entry_ids = [str(e["entry_id"]) for e in open_entries]
        kinds = {str(e["kind"]) for e in open_entries}
        if "delivery" in kinds:
            face = "delivery"
        elif "proposal" in kinds:
            face = "proposal"
        else:
            face = "question"

        latest_open = open_entries[-1]
        stage = normalize_review_substage(
            latest_open.get("stage") or (agent_state or {}).get("agent_substage"),
            from_doing=had_doing,
            is_delivery=(face == "delivery"),
        )
        ball = (
            "operator"
            if any(e.get("ball") != "coordinator" for e in open_entries)
            else "coordinator"
        )
        merged_choices = _merge_open_entry_choices(open_entries)
        if face == "delivery":
            primary_headline = next(
                (str(e["headline"]) for e in reversed(open_entries) if e["kind"] == "delivery" and e.get("headline")),
                "",
            )
        else:
            primary_headline = next((str(e["headline"]) for e in open_entries if e.get("headline")), "")
        if not primary_headline:
            primary_headline = (
                merged_choices[0]["prompt"]
                if merged_choices
                else str(enriched_row.get("title") or tid)
            )

        summary_blocks: list[str] = []
        for e in open_entries:
            eh = str(e.get("headline") or "").strip()
            eb = str(e.get("body_md") or "").strip()
            if eh and eh != primary_headline:
                summary_blocks.append(f"**{eh}**" + (f"\n\n{eb}" if eb else ""))
            elif eb:
                summary_blocks.append(eb)
        summary_md = "\n\n---\n\n".join(summary_blocks)

        before_after = next(
            (e["before_after"] for e in reversed(open_entries) if e.get("before_after") is not None),
            None,
        )
        merged_ev: list[dict[str, str]] = []
        seen_ev: set[tuple[str, str, str]] = set()
        for e in open_entries:
            for fact in e.get("evidence") or []:
                fkey = (fact["kind"], fact["label"], fact["value"])
                if fkey not in seen_ev:
                    seen_ev.add(fkey)
                    merged_ev.append(fact)

        note_id = str((agent_state or {}).get("note_id") or enriched_row.get("handover_note_id") or "").strip()
        synth_ev, synth_ba, note_lead = _build_synthesized_evidence_and_media(
            store,
            enriched_row,
            agent_state,
            evidence_rows,
            notes_by_id.get(note_id),
            note_versions=(note_versions_by_id or {}).get(note_id) if note_versions_by_id is not None else None,
            note_cache=note_cache,
        )
        for fact in synth_ev:
            fkey = (fact["kind"], fact["label"], fact["value"])
            if fkey not in seen_ev:
                seen_ev.add(fkey)
                merged_ev.append(fact)
        if before_after is None and synth_ba is not None:
            before_after = synth_ba
        if not summary_md and note_lead:
            summary_md = note_lead

        sub_id = str((agent_state or {}).get("submission_id") or "")
        if not sub_id:
            sub_id = submission_id_for(tid, str(latest_open.get("op_id") or ""))
        detail_req_at = next(
            (str(e["detail_requested_at"]) for e in reversed(open_entries) if e.get("detail_requested_at")),
            "",
        )
        owner_agent = (
            str((agent_state or {}).get("owner_agent") or "")
            or pending_agent(enriched_row)
            or next((str(e.get("actor") or "") for e in reversed(open_entries) if is_agent(e.get("actor"))), "")
        )
        updated_at = str(latest_open.get("at") or (agent_state or {}).get("at") or "")
    else:
        in_agent_review = agent_state is not None and agent_state.get("agent_status") == "review"
        if not in_agent_review and not (agent_state is None and can_review(enriched_row)):
            return None

        entry_ids = []
        has_report = (
            bool(pending_agent(enriched_row))
            or bool(str(enriched_row.get("handover_note_id") or "").strip())
            or ((agent_state or {}).get("transition_kind") == "report_done")
        )
        stage = normalize_review_substage(
            (agent_state or {}).get("agent_substage"),
            from_doing=had_doing,
            is_delivery=has_report,
        )
        raw_st_ball = str((agent_state or {}).get("ball") or "")
        ball = "coordinator" if raw_st_ball == "coordinator" else "operator"
        if stage == "to_accept" or has_report:
            face = "delivery"
        elif str(enriched_row.get("effective_origin") or "") == "agent" and stage == "to_launch":
            face = "proposal"
        else:
            face = "question"

        primary_headline = (
            str(enriched_row.get("agent_done_note") or "").strip()
            or str((agent_state or {}).get("reason") or "").strip()
            or str(enriched_row.get("title") or tid)
        )
        merged_choices = []
        note_id = str((agent_state or {}).get("note_id") or enriched_row.get("handover_note_id") or "").strip()
        merged_ev, before_after, summary_md = _build_synthesized_evidence_and_media(
            store,
            enriched_row,
            agent_state,
            evidence_rows,
            notes_by_id.get(note_id),
            note_versions=(note_versions_by_id or {}).get(note_id) if note_versions_by_id is not None else None,
            note_cache=note_cache,
        )
        sub_id = str((agent_state or {}).get("submission_id") or "") or legacy_submission_id_for(enriched_row)
        detail_req_at = next(
            (
                str(e["detail_requested_at"])
                for e in reversed(folded_entries)
                if e.get("detail_requested_at") and e.get("status") != "superseded"
            ),
            "",
        )
        owner_agent = str((agent_state or {}).get("owner_agent") or "") or pending_agent(enriched_row)
        updated_at = str(
            (agent_state or {}).get("at")
            or enriched_row.get("agent_done_at")
            or enriched_row.get("agent_moved_at")
            or ""
        )

    has_details = bool(
        summary_md.strip()
        or before_after is not None
        or merged_ev
        or len(task_text) > TASK_TEXT_INLINE_MAX_CHARS
        or len(entry_ids) > 1
    )
    lane_val = str(enriched_row.get("lane") or enriched_row.get("assignee") or "")
    eff_att = str(enriched_row.get("effective_human_attention") or "may_need")
    if eff_att not in ("internal", "may_need", "critical"):
        eff_att = "may_need"

    return {
        "task_id": tid,
        "project": str(enriched_row.get("project") or ""),
        "task_title": str(enriched_row.get("title") or tid),
        "task_text": task_text,
        "status": str(enriched_row.get("status") or ""),
        "priority_queue": str(enriched_row.get("priority_queue") or "p2"),
        "effective_origin": str(enriched_row.get("effective_origin") or "human"),
        "effective_human_attention": eff_att,
        "stage": stage,
        "ball": ball,
        "packed_in_batch_note_id": packed_in_batch_note_id if ball == "operator" else "",
        "submission_id": sub_id,
        "entry_ids": entry_ids,
        "face": face,
        "headline": primary_headline,
        "summary_md": summary_md,
        "choices": merged_choices,
        "leftovers": open_items,
        "before_after": before_after,
        "evidence": merged_ev,
        "has_details": has_details,
        "detail_requested_at": detail_req_at,
        "item_comments": comment_views,
        "owner_agent": owner_agent,
        "role": str((agent_state or {}).get("role") or ""),
        "branch": str((agent_state or {}).get("branch") or ""),
        "sha": str((agent_state or {}).get("sha") or ""),
        "lane": lane_val,
        "updated_at": updated_at,
    }


def _empty_matrix_counts() -> dict[str, dict[str, int]]:
    return {
        stage: {att: 0 for att in HUMAN_ATTENTION_ORDER}
        for stage in REVIEW_STAGE_ORDER
    }


def get_control_center_snapshot(store: "ViewStore", *, project: str = "") -> dict[str, Any]:
    """GET /api/control-center?project= -> ControlCenterSnapshot without synchronous git or locked chat scans."""
    resume_board_sync_ops_if_pending(store)
    root = store.data_root

    all_task_rows: list[dict[str, Any]] = [
        dict(r)
        for r in _cached_read_rows(store, ENTITIES["task"].csv)
        if r.get("id") and _task_in_project(r, project)
    ]
    if not all_task_rows and not (root / CONTROL_CENTER_BATCHES_CSV).is_file():
        return {
            "cards": [],
            "batches": [],
            "counts": {
                "my_desk": _empty_matrix_counts(),
                "coordinator": _empty_matrix_counts(),
            },
        }

    tasks_by_id = {str(r["id"]): r for r in all_task_rows}

    entries_by_task: dict[str, list[dict[str, str]]] = defaultdict(list)
    for er in _cached_read_rows(store, TASK_ENTRIES_CSV):
        tid = str(er.get("task_id") or "")
        if tid in tasks_by_id:
            entries_by_task[tid].append(er)

    states_by_task: dict[str, list[dict[str, str]]] = defaultdict(list)
    for st in _cached_read_rows(store, TASK_AGENT_STATE_CSV):
        tid = str(st.get("task_id") or "")
        if tid in tasks_by_id:
            states_by_task[tid].append(st)

    raw_batches = _cached_read_rows(store, CONTROL_CENTER_BATCHES_CSV)
    folded_batches = _fold_control_center_batches(raw_batches, project=project)
    batch_task_ids = {tid for b in folded_batches for tid in b["task_ids"] if tid in tasks_by_id}

    # Candidate pre-filter: only enrich & parse task_doc for tasks that can appear in Control Center or active batches!
    candidate_rows: list[dict[str, Any]] = []
    folded_entries_by_task: dict[str, list[dict[str, Any]]] = {}
    for tid, row in tasks_by_id.items():
        is_closed = bool(str(row.get("archived_at") or "").strip()) or is_done(str(row.get("status") or ""))
        t_entries = _fold_task_entries(entries_by_task.get(tid, []))
        if t_entries:
            folded_entries_by_task[tid] = t_entries
        has_open_decision = (not is_closed) and any(
            e["entry_class"] == "decision" and e["status"] == "open" for e in t_entries
        )
        t_states = states_by_task.get(tid, [])
        latest_st = max(t_states, key=lambda r: as_int(r.get("seq"))) if t_states else None
        in_state_review = (not is_closed) and latest_st is not None and str(latest_st.get("agent_status") or "") == "review"
        in_legacy_review = (not is_closed) and latest_st is None and can_review(row)
        if has_open_decision or in_state_review or in_legacy_review or tid in batch_task_ids:
            candidate_rows.append(row)

    enrich_task_rows(store, candidate_rows)
    enriched_by_id = {str(r["id"]): r for r in candidate_rows}

    comments_by_task: dict[str, list[dict[str, str]]] = defaultdict(list)
    comments_by_batch_note: dict[str, list[dict[str, str]]] = defaultdict(list)
    active_batch_note_ids = {b["note_id"] for b in folded_batches if b.get("note_id")}
    for cm in _cached_read_rows(store, TASK_ITEM_COMMENTS_CSV):
        ctid = str(cm.get("task_id") or "")
        bnid = str(cm.get("batch_note_id") or "")
        if ctid in enriched_by_id:
            comments_by_task[ctid].append(cm)
        if bnid and bnid in active_batch_note_ids:
            comments_by_batch_note[bnid].append(cm)

    evidence_by_task: dict[str, list[dict[str, str]]] = defaultdict(list)
    for ev in _cached_read_rows(store, "task_evidence.csv"):
        etid = str(ev.get("task_id") or "")
        if etid in enriched_by_id:
            evidence_by_task[etid].append(ev)

    needed_note_ids = set(active_batch_note_ids)
    for row in candidate_rows:
        hnid = str(row.get("handover_note_id") or "").strip()
        if hnid:
            needed_note_ids.add(hnid)
        st_nid = str((row.get("agent_state") or {}).get("note_id") or "").strip()
        if st_nid:
            needed_note_ids.add(st_nid)

    notes_by_id: dict[str, dict[str, str]] = {}
    if needed_note_ids:
        for nrow in _cached_read_rows(store, ENTITIES["note"].csv):
            nid = str(nrow.get("id") or "")
            if nid in needed_note_ids:
                notes_by_id[nid] = nrow
    note_versions_by_id = _note_versions_index(store, set(notes_by_id))
    doc_cache: dict[str, tuple[tuple[int, int, int], str]] = store.__dict__.setdefault("_cc_task_doc_cache", {})
    note_cache: dict[str, tuple[tuple[str, str, int], str, str]] = store.__dict__.setdefault("_cc_note_lead_cache", {})

    task_texts: dict[str, str] = {
        str(r["id"]): _read_task_text(root, r, doc_cache=doc_cache)
        for r in candidate_rows
    }

    cards_by_task: dict[str, dict[str, Any]] = {}
    for row in candidate_rows:
        tid = str(row["id"])
        card = _build_card_for_task(
            store,
            row,
            task_text=task_texts.get(tid, ""),
            folded_entries=folded_entries_by_task.get(tid, []),
            comment_rows=comments_by_task.get(tid, []),
            evidence_rows=evidence_by_task.get(tid, []),
            state_rows=states_by_task.get(tid, []),
            notes_by_id=notes_by_id,
            note_versions_by_id=note_versions_by_id,
            note_cache=note_cache,
        )
        if card is not None:
            cards_by_task[tid] = card

    batch_views: list[dict[str, Any]] = []
    for b in folded_batches:
        nid = b["note_id"]
        nrow = notes_by_id.get(nid) if nid else None
        if nrow is not None and str(nrow.get("archived_at") or "").strip():
            continue
        note_md, _lead = (
            _read_note_body_and_lead(store, nrow, note_versions_by_id.get(nid), note_cache=note_cache)
            if nrow is not None
            else ("", "")
        )
        intro_md, slices_by_task = parse_batch_note_slices(note_md)
        sections: list[dict[str, Any]] = []
        for tid in b["task_ids"]:
            t_row = enriched_by_id.get(tid) or tasks_by_id.get(tid)
            if t_row is None:
                continue
            t_card = cards_by_task.get(tid)
            is_arch = bool(str(t_row.get("archived_at") or "").strip())
            is_dn = is_done(str(t_row.get("status") or ""))
            resolved = (t_card is None) or is_arch or is_dn
            t_ag_state = t_row.get("agent_state")
            if not resolved:
                res_label = ""
            elif is_arch:
                res_label = "Archived"
            elif is_dn:
                res_label = "Done"
            elif isinstance(t_ag_state, dict) and str(t_ag_state.get("agent_status") or "") == "doing":
                res_label = "In Doing"
            elif str(t_row.get("status") or "").strip().lower() == "todo":
                res_label = "Paused in To do"
            else:
                res_label = "Resolved"
            sections.append({
                "task_id": tid,
                "task_title": str(t_row.get("title") or tid),
                "task_text": task_texts.get(tid) or _read_task_text(root, t_row),
                "slice_md": slices_by_task.get(tid, ""),
                "resolved": resolved,
                "resolution_label": res_label,
                "card": t_card,
            })
        if not sections:
            continue
        total_n = len(sections)
        resolved_n = sum(1 for s in sections if s["resolved"])
        if resolved_n >= total_n:
            continue
        for s in sections:
            scard = s["card"]
            if scard is not None and scard.get("ball") == "operator" and nid:
                scard["packed_in_batch_note_id"] = nid
        effective_batch_att = max(
            [
                str(b["human_attention"] or "may_need"),
                *(
                    str(s["card"]["effective_human_attention"])
                    for s in sections
                    if not s["resolved"] and isinstance(s.get("card"), dict)
                ),
            ],
            key=lambda a: ATTENTION_RANK.get(a, 1),
        )
        b_comments = [_item_comment_view(cm) for cm in comments_by_batch_note.get(nid, [])]
        batch_views.append({
            "batch_id": b["batch_id"],
            "note_id": nid,
            "project": b["project"],
            "stage": b["stage"],
            "human_attention": effective_batch_att,
            "title": b["title"],
            "summary": b["summary"],
            "intro_md": intro_md,
            "sections": sections,
            "total_n": total_n,
            "resolved_n": resolved_n,
            "item_comments": b_comments,
            "updated_at": str((nrow or {}).get("updated_at") or b["updated_at"]),
        })

    prio_rank = {"p1": 0, "p2": 1, "p3": 2}
    att_order = {"critical": 0, "may_need": 1, "internal": 2}
    stage_order = {"to_launch": 0, "doing_blocked": 1, "to_accept": 2}
    ordered_cards = sorted(
        cards_by_task.values(),
        key=lambda c: (
            att_order.get(c["effective_human_attention"], 1),
            stage_order.get(c["stage"], 0),
            prio_rank.get(c["priority_queue"], 1),
            c["task_id"],
        ),
    )
    batch_views.sort(key=lambda b: b["updated_at"], reverse=True)

    my_desk_counts = _empty_matrix_counts()
    coord_counts = _empty_matrix_counts()
    for c in ordered_cards:
        st = c["stage"]
        att = c["effective_human_attention"]
        if c["ball"] == "coordinator":
            coord_counts[st][att] += 1
        elif not c["packed_in_batch_note_id"]:
            my_desk_counts[st][att] += 1
    for b in batch_views:
        my_desk_counts[b["stage"]][b["human_attention"]] += 1

    return {
        "cards": ordered_cards,
        "batches": batch_views,
        "counts": {
            "my_desk": my_desk_counts,
            "coordinator": coord_counts,
        },
    }


def get_task_thread(store: "ViewStore", task_id: str, *, operator_view: bool = False) -> dict[str, Any]:
    """GET /api/tasks/{id}/thread (part of MCP task_read) -> TaskThreadResponse."""
    resume_board_sync_ops_if_pending(store, task_id)
    root = store.data_root
    raw_row = next((dict(r) for r in _cached_read_rows(store, ENTITIES["task"].csv) if r.get("id") == task_id), None)
    if raw_row is None:
        raise not_found("task", task_id)

    enrich_task_rows(store, [raw_row])
    doc_cache: dict[str, tuple[tuple[int, int, int], str]] = store.__dict__.setdefault("_cc_task_doc_cache", {})
    task_text = _read_task_text(root, raw_row, doc_cache=doc_cache)

    t_entry_rows = [r for r in _cached_read_rows(store, TASK_ENTRIES_CSV) if r.get("task_id") == task_id]
    t_comment_rows = [r for r in _cached_read_rows(store, TASK_ITEM_COMMENTS_CSV) if r.get("task_id") == task_id]
    t_evidence_rows = [r for r in _cached_read_rows(store, "task_evidence.csv") if r.get("task_id") == task_id]
    t_state_rows = [r for r in _cached_read_rows(store, TASK_AGENT_STATE_CSV) if r.get("task_id") == task_id]

    raw_batches = _cached_read_rows(store, CONTROL_CENTER_BATCHES_CSV)
    folded_batches = _fold_control_center_batches(raw_batches)
    open_batch_note_ids = {str(b["note_id"]) for b in folded_batches if b.get("note_id")}
    latest_batch_by_id: dict[str, dict[str, str]] = {}
    for brow in raw_batches:
        bid = str(brow.get("batch_id") or "")
        if bid:
            latest_batch_by_id[bid] = brow
    undone_batch_note_ids = {
        str(brow.get("note_id") or "")
        for brow in latest_batch_by_id.values()
        if str(brow.get("status") or "") != "open" and brow.get("note_id")
    } - open_batch_note_ids
    task_batches = [b for b in folded_batches if task_id in b["task_ids"]]

    all_note_rows = _cached_read_rows(store, ENTITIES["note"].csv)
    notes_by_id = {str(r.get("id") or ""): r for r in all_note_rows if r.get("id")}
    note_versions_by_id = _note_versions_index(store, set(notes_by_id))
    note_cache: dict[str, tuple[tuple[str, str, int], str, str]] = store.__dict__.setdefault(
        "_cc_note_lead_cache", {},
    )

    # Determine if task is currently packed in an active batch
    active_batch_note_id = ""
    batch_slices: list[dict[str, str]] = []
    seen_slice_notes: set[str] = set()
    for b in task_batches:
        nid = b["note_id"]
        if not nid or nid in seen_slice_notes:
            continue
        nrow = notes_by_id.get(nid)
        if nrow is None or str(nrow.get("archived_at") or "").strip():
            continue
        note_md, _lead = _read_note_body_and_lead(
            store, nrow, note_versions_by_id.get(nid), note_cache=note_cache,
        )
        intro_md, slices_by_task = parse_batch_note_slices(note_md)
        if task_id in slices_by_task:
            seen_slice_notes.add(nid)
            batch_slices.append({
                "note_id": nid,
                "note_title": str(nrow.get("title") or b["title"] or nid),
                "intro_md": intro_md,
                "slice_md": slices_by_task[task_id],
                "updated_at": str(nrow.get("updated_at") or b["updated_at"]),
            })
        if not active_batch_note_id:
            active_batch_note_id = nid

    # Also include any non-archived review note whose ##/### slices explicitly address task_id
    t_proj = str(raw_row.get("project") or "")
    for nrow in all_note_rows:
        nid = str(nrow.get("id") or "")
        if (
            not nid
            or nid in seen_slice_notes
            or nid in undone_batch_note_ids
            or str(nrow.get("archived_at") or "").strip()
        ):
            continue
        if t_proj and str(nrow.get("project") or "") != t_proj:
            continue
        if notelib.kind_of(nrow) != "review":
            continue
        note_md, _lead = _read_note_body_and_lead(
            store, nrow, note_versions_by_id.get(nid), note_cache=note_cache,
        )
        if task_id not in note_md:
            continue
        intro_md, slices_by_task = parse_batch_note_slices(note_md)
        if task_id in slices_by_task:
            seen_slice_notes.add(nid)
            batch_slices.append({
                "note_id": nid,
                "note_title": str(nrow.get("title") or nid),
                "intro_md": intro_md,
                "slice_md": slices_by_task[task_id],
                "updated_at": str(nrow.get("updated_at") or ""),
            })

    batch_slices.sort(key=lambda s: s["updated_at"])
    folded_entries = _fold_task_entries(t_entry_rows, active_batch_note_id=active_batch_note_id)
    active_card = _build_card_for_task(
        store,
        raw_row,
        task_text=task_text,
        folded_entries=folded_entries,
        comment_rows=t_comment_rows,
        evidence_rows=t_evidence_rows,
        state_rows=t_state_rows,
        notes_by_id=notes_by_id,
        note_versions_by_id=note_versions_by_id,
        note_cache=note_cache,
        packed_in_batch_note_id=active_batch_note_id,
    )
    if active_card is None:
        # Task is no longer open in Control Center, so clear live batch badge from historical entries
        for fe in folded_entries:
            if fe.get("status") != "open":
                fe["batch_note_id"] = ""

    from . import chatmemory

    base_entries = [_public_entry_view(e) for e in folded_entries]
    chat_entries = chatmemory.task_chat_fragment_entries(store, task_id, t_proj, operator_view=operator_view)
    if chat_entries:
        tagged = [(0, idx, e) for idx, e in enumerate(base_entries)] + [
            (1, idx, e) for idx, e in enumerate(chat_entries)
        ]
        tagged.sort(key=lambda item: (str(item[2].get("at") or item[2].get("created_at") or "")[:19], item[0], item[1]))
        merged_entries = [item[2] for item in tagged]
    else:
        merged_entries = base_entries

    return {
        "task_id": task_id,
        "project": t_proj,
        "task_title": str(raw_row.get("title") or task_id),
        "task_text": task_text,
        "status": str(raw_row.get("status") or ""),
        "priority_queue": str(raw_row.get("priority_queue") or "p2"),
        "lane": str(raw_row.get("lane") or raw_row.get("assignee") or ""),
        "effective_origin": str(raw_row.get("effective_origin") or "human"),
        "effective_human_attention": str(raw_row.get("effective_human_attention") or "may_need"),
        "agent_state": raw_row.get("agent_state"),
        "part_of": raw_row["part_of"],
        "subtasks_summary": raw_row["subtasks_summary"],
        "participants": raw_row["participants"],
        "assessment": raw_row.get("assessment"),
        "auto_complexity": raw_row.get("auto_complexity") or {
            "level": "normal",
            "returns_n": 0,
            "critic_rounds_n": 0,
            "files_touched_n": 0,
            "git_unavailable": False,
        },
        "active_card": active_card,
        "entries": merged_entries,
        "batch_slices": batch_slices,
        "item_comments": [_item_comment_view(c) for c in t_comment_rows],
    }
