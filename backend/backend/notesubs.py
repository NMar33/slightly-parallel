"""Note subscriptions and automatic summary delivery.

When the operator ticks a checklist item, picks a choice, or leaves a comment
on a note, subscribed chats receive one summary message via the existing SP
message ledger (``msgledger`` / ``msgdeliver``) 10 seconds after the last visible
reader leaves, at most seven minutes after the last confirmed act.

Storage lives inside one subfolder of the data root (``notes-delivery/``),
which is listed in ``watcher.DebouncedHandler.IGNORED_DIRS`` (same pattern as
``programs/``) so writing dispatches never triggers a DuckDB/disk-catalogue
rebuild, while still being included in backups, sync checks, and project
delete/restore:

- ``notes-delivery/subscriptions.csv`` — explicit subscribe/unsubscribe rows
  (auto-subscribers are resolved from the note's author and its task's active
  chat unless explicitly unsubscribed);
- ``notes-delivery/dispatches.csv`` — queued operator acts, per-subscriber
  dispatches (with ``msg_id`` and ``supersedes_msg_id`` for amendments and
  per-block UI delivery status), skips for archived/non-member chats, and
  settled markers.

Exactly-once delivery across restarts is enforced by ``msgledger``'s
``return_key`` (``retired_requests``) keyed by a deterministic ``digest_key``;
operator text is never written to ``sp.log`` (IDs only).
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Any

from . import chatstore, membership_fold, memberships, msgdeliver, msgledger, notelib
from .actors import is_agent
from .csvio import append_row, read_rows, read_rows_for_write, read_task_row
from .date_utils import now_iso
from .entities import DONE_STATUSES, ENTITIES
from .file_safety import acquire_flock, atomic_write_json

log = logging.getLogger("sp.notesubs")

FOLDER = "notes-delivery"
SUBSCRIPTIONS_FILE = f"{FOLDER}/subscriptions.csv"
DISPATCHES_FILE = f"{FOLDER}/dispatches.csv"
LOCK_FILE = f"{FOLDER}/delivery.lock"

# Every visible reader sends a pulse and one final pulse when leaving.
# A lost exit event expires naturally. A pulse never extends the hard deadline.
AFTER_LEAVE_S = 10.0
MAX_WAIT_S = 7 * 60.0

#: Special key used in UI delivery status for whole-note comments (item == "").
NOTE_ITEM_KEY = "__note__"

SUBSCRIPTION_COLUMNS: tuple[str, ...] = (
    "id", "note_id", "chat", "source", "created_at", "off_at",
)

DISPATCH_COLUMNS: tuple[str, ...] = (
    "id", "note_id", "chat", "digest_key", "msg_id", "act_ids", "items_json",
    "sent_at", "supersedes_msg_id", "status",
)

#: The chat was not found, and a folder that cannot be opened now may hold it: its summary waits.
UNSEEN = "unseen"

_HANDLED_CHAT_STATUSES = frozenset({"sent", "skipped_archived", "skipped_non_member", "noop"})


class SubscribeRefused(ValueError):
    """A subscription change the server will not make (answered as 422)."""


class _RootStore:
    """Minimal ``data_root`` wrapper for ``notelib.text_of`` when called with a ``Path``."""

    __slots__ = ("data_root",)

    def __init__(self, data_root: Path) -> None:
        self.data_root = data_root


def _root_of(store_or_root: Any) -> Path:
    return Path(getattr(store_or_root, "data_root", store_or_root))


def _ensure_dir(root: Path) -> None:
    (root / FOLDER).mkdir(parents=True, exist_ok=True)


def _mint(prefix: str, *parts: str) -> str:
    return prefix + hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:12]


def _epoch(iso_text: str) -> float | None:
    text = str(iso_text or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def _note_row(root: Path, note_id: str, *, for_write: bool = False) -> dict[str, str] | None:
    reader = read_rows_for_write if for_write else read_rows
    rows = reader(root / ENTITIES["note"].csv)
    return next((r for r in rows if r.get("id") == note_id), None)


def _task_active_chats(
    root: Path,
    task_id: str,
    *,
    tasks_by_id: dict[str, dict[str, str]] | None = None,
    state_owners: dict[str, str] | None = None,
) -> set[str]:
    """Return active agent chats associated with an open, non-archived task."""
    tid = str(task_id or "").strip()
    if not tid:
        return set()
    out: set[str] = set()
    if tasks_by_id is None:
        task_row = read_task_row(root, tid)
    else:
        task_row = tasks_by_id.get(tid)
    if task_row is None:
        return out
    if str(task_row.get("archived_at") or "").strip():
        return out
    if str(task_row.get("status") or "").strip().lower() in DONE_STATUSES:
        return out
    for field in ("agent_id", "agent_done_by"):
        who = str(task_row.get(field) or "").strip()
        if is_agent(who):
            out.add(who)
    if state_owners is not None:
        latest_owner = state_owners.get(tid, "")
        if is_agent(latest_owner):
            out.add(latest_owner)
    else:
        state_csv = root / "task_agent_state.csv"
        if state_csv.is_file():
            latest_owner = ""
            for r in read_rows(state_csv):
                if r.get("task_id") == tid:
                    owner = str(r.get("owner_agent") or r.get("agent_id") or "").strip()
                    if owner:
                        latest_owner = owner
            if is_agent(latest_owner):
                out.add(latest_owner)
    return out


def _chat_is_archived(meta: dict[str, Any] | None) -> bool:
    if meta is None:
        return True
    if meta.get("archived") in (True, 1, "1", "true"):
        return True
    return bool(str(meta.get("archived_at") or "").strip())


def _chat_projects(
    store_or_root: Any,
    chat: str,
    meta: dict[str, Any] | None,
    *,
    disk_ledger_box: list[tuple[list[dict[str, str]], int, set[str]]] | None = None,
) -> set[str]:
    projects: set[str] = set()
    if hasattr(store_or_root, "agents"):
        try:
            view = memberships.agent_view(store_or_root, chat)
            if view is not None:
                if view.members:
                    projects.update(view.members)
                if view.home:
                    projects.add(view.home)
        except Exception:  # noqa: BLE001 — fall back to disk fold / meta.json
            pass
    if not projects:
        root = _root_of(store_or_root)
        origins = tuple(dict.fromkeys(o for o, _f, _m in memberships.chats_on_disk(root, chat)))
        if origins:
            if disk_ledger_box is not None:
                if not disk_ledger_box:
                    try:
                        d_rows, d_cut = membership_fold.read(memberships.ledger(root))
                    except (OSError, UnicodeDecodeError):
                        d_rows, d_cut = [], 0
                    disk_ledger_box.append((d_rows, d_cut, memberships.existing_codes(root)))
                rows, cut, existing = disk_ledger_box[0]
            else:
                try:
                    rows, cut = membership_fold.read(memberships.ledger(root))
                except (OSError, UnicodeDecodeError):
                    rows, cut = [], 0
                existing = memberships.existing_codes(root)
            one = membership_fold.fold(
                [r for r in rows if r.get("agent_id") == chat],
                existing,
                {chat: origins},
                cut,
            )
            if one.members(chat):
                projects.update(one.members(chat))
            if one.home(chat):
                projects.add(one.home(chat))
    if not projects and meta is not None:
        proj = str(meta.get("project") or "").strip()
        if proj:
            projects.add(proj)
    return projects


def _chat_is_project_member(
    store_or_root: Any,
    chat: str,
    note_project: str,
    meta: dict[str, Any] | None,
    *,
    disk_ledger_box: list[tuple[list[dict[str, str]], int, set[str]]] | None = None,
) -> bool:
    if not note_project:
        return True
    projects = _chat_projects(store_or_root, chat, meta, disk_ledger_box=disk_ledger_box)
    return not projects or note_project in projects


def _chat_eligibility(
    store_or_root: Any,
    chat: str,
    note_project: str,
    *,
    meta_cache: dict[str, dict[str, Any] | None] | None = None,
    disk_ledger_box: list[tuple[list[dict[str, str]], int, set[str]]] | None = None,
) -> str:
    """Return ``'ok'``, ``'skipped_archived'``, ``'skipped_non_member'``, or
    ``UNSEEN``: nothing can be said of the chat now, so nothing is written off."""
    root = _root_of(store_or_root)
    if meta_cache is not None and chat in meta_cache:
        meta = meta_cache[chat]
    else:
        meta = msgdeliver.chat_meta(root, chat)
        if meta_cache is not None:
            meta_cache[chat] = meta
    if meta is None and chatstore.may_have_chat(root, chat):
        return UNSEEN
    if _chat_is_archived(meta):
        return "skipped_archived"
    if not _chat_is_project_member(store_or_root, chat, note_project, meta, disk_ledger_box=disk_ledger_box):
        # Another folder of the chat may be in a project that is closed now.
        return UNSEEN if chatstore.may_have_chat(root, chat, unseen=True) else "skipped_non_member"
    return "ok"


# ---------------------------------------------------------------------------
# Subscriptions
# ---------------------------------------------------------------------------


def subscribers(
    store_or_root: Any,
    note_row: dict[str, str],
    *,
    for_write: bool = False,
    tasks_by_id: dict[str, dict[str, str]] | None = None,
    state_owners: dict[str, str] | None = None,
    subs_by_note: dict[str, list[dict[str, str]]] | None = None,
) -> list[str]:
    """Effective subscriber chats for ``note_row`` (auto-subscribers + explicit,
    minus explicit unsubscribes). Preserves archived chats' subscriptions."""
    root = _root_of(store_or_root)
    note_id = str(note_row.get("id") or "")
    active: set[str] = set()

    # Auto-subscribers (ON by default):
    author = str(note_row.get("agent_id") or note_row.get("chat") or "").strip()
    if is_agent(author):
        active.add(author)
    active.update(
        _task_active_chats(
            root,
            str(note_row.get("task_id") or note_row.get("task") or ""),
            tasks_by_id=None if for_write else tasks_by_id,
            state_owners=None if for_write else state_owners,
        )
    )

    if subs_by_note is not None and not for_write:
        sub_rows = subs_by_note.get(note_id, ())
    else:
        reader = read_rows_for_write if for_write else read_rows
        sub_rows = (r for r in reader(root / SUBSCRIPTIONS_FILE) if r.get("note_id") == note_id)
    for row in sub_rows:
        chat = str(row.get("chat") or "").strip()
        if not is_agent(chat):
            continue
        if str(row.get("off_at") or "").strip():
            active.discard(chat)
        else:
            active.add(chat)
    return sorted(active)


def subscribe(store_or_root: Any, note_id: str, agent_id: str, *, off: bool = False) -> dict[str, Any]:
    """Subscribe or unsubscribe ``agent_id`` on one note (MCP ``note_subscribe``)."""
    root = _root_of(store_or_root)
    nid = str(note_id or "").strip()
    chat = str(agent_id or "").strip()
    if not nid or not notelib.NOTE_ID_RE.match(nid):
        raise SubscribeRefused("id is a note id (nt_…)")
    if not is_agent(chat):
        raise SubscribeRefused("agent_id must be a chat id (cc-…, codex-…, ag-…)")

    _ensure_dir(root)
    with acquire_flock(root / LOCK_FILE, mode="a"):
        note = _note_row(root, nid, for_write=True)
        if note is None:
            raise LookupError(nid)
        note_project = str(note.get("project") or "").strip()
        if not off:
            meta = msgdeliver.chat_meta(root, chat)
            if not _chat_is_project_member(store_or_root, chat, note_project, meta):
                raise SubscribeRefused(f"{chat} is not a member of project {note_project}")
        at = now_iso()
        existing_n = len(read_rows_for_write(root / SUBSCRIPTIONS_FILE))
        rec = {
            "id": _mint("ns_", nid, chat, "off" if off else "on", at, str(existing_n)),
            "note_id": nid,
            "chat": chat,
            "source": "manual",
            "created_at": "" if off else at,
            "off_at": at if off else "",
        }
        append_row(root / SUBSCRIPTIONS_FILE, SUBSCRIPTION_COLUMNS, rec)
        subs = subscribers(store_or_root, note, for_write=True)
    log.info("note subscription updated note=%s chat=%s subscribed=%s", nid, chat, not off)
    return {"note_id": nid, "agent_id": chat, "subscribed": not off, "subscribers": subs}


# ---------------------------------------------------------------------------
# Queueing operator acts & cancelling on archive
# ---------------------------------------------------------------------------


def queue_act(
    store_or_root: Any,
    *,
    act_id: str,
    note_id: str,
    kind: str,
    item: str,
    version: int,
    at: str,
    value: str = "",
    status: str = "queued",
) -> None:
    """Record a new operator act (answer, tick, comment) for delivery.

    Called from ``notelib.mark`` (excluding ``copy``) and ``notelib.comment``
    with ``status='intent'`` BEFORE appending to ``note_marks.csv`` /
    ``note_comments.csv``. Unconfirmed intents (where the main CSV write failed
    or crashed) are ignored by ``flush_due`` and ``delivery_status``; confirmed
    ones are guaranteed delivered even across retries and restarts, while
    historical acts and ``notecarry`` rows have no intent and are never sent.
    Operator comment text is never stored here — it stays in ``note_comments.csv``.
    """
    if kind not in ("answer", "tick", "comment"):
        return
    row_status = "intent" if status == "intent" else "queued"
    root = _root_of(store_or_root)
    _ensure_dir(root)
    payload = [{"act_id": act_id, "kind": kind, "item": item or "", "version": int(version), "at": at, "value": value}]
    rec = {
        "id": _mint("nd_", row_status[0], note_id, act_id),
        "note_id": note_id,
        "chat": "",
        "digest_key": "",
        "msg_id": "",
        "act_ids": act_id,
        "items_json": json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        "sent_at": at,
        "supersedes_msg_id": "",
        "status": row_status,
    }
    with acquire_flock(root / LOCK_FILE, mode="a"):
        append_row(root / DISPATCHES_FILE, DISPATCH_COLUMNS, rec)


def _confirmed_primary_rows(
    root: Path, *, for_write: bool = False,
) -> tuple[dict[str, dict[str, str]], dict[str, dict[str, str]]]:
    """Return ``(marks_by_id, comments_by_id)`` actually present in the primary CSV ledgers."""
    reader = read_rows_for_write if for_write else read_rows
    marks = {str(r.get("id") or ""): r for r in reader(root / notelib.MARKS_FILE) if r.get("id")}
    comments = {str(r.get("id") or ""): r for r in reader(root / notelib.COMMENTS_FILE) if r.get("id")}
    return marks, comments


def _hydrate_confirmed_act(
    item: dict[str, Any],
    marks_by_id: dict[str, dict[str, str]],
    comments_by_id: dict[str, dict[str, str]],
) -> dict[str, Any] | None:
    """Confirm an intent/queued act against its primary ledger row and take
    authoritative timestamp, version, item and value from that confirmed row."""
    aid = str(item.get("act_id") or "")
    kind = str(item.get("kind") or "")
    if not aid:
        return None
    if kind in ("answer", "tick"):
        mrow = marks_by_id.get(aid)
        if mrow is None:
            return None
        try:
            ver = int(mrow.get("version") or item.get("version") or 1)
        except ValueError:
            ver = 1
        return {
            "act_id": aid,
            "kind": str(mrow.get("kind") or kind),
            "item": str(mrow.get("item") or ""),
            "version": ver,
            "at": str(mrow.get("at") or item.get("at") or ""),
            "value": str(mrow.get("value") or ""),
        }
    if kind == "comment":
        crow = comments_by_id.get(aid)
        if crow is None:
            return None
        try:
            ver = int(crow.get("version") or item.get("version") or 1)
        except ValueError:
            ver = 1
        return {
            "act_id": aid,
            "kind": "comment",
            "item": str(crow.get("item") or ""),
            "version": ver,
            "at": str(crow.get("at") or item.get("at") or ""),
            "value": "",
        }
    return None


def cancel_pending(store_or_root: Any, note_id: str) -> int:
    """Cancel unsent queued acts for ``note_id`` (called on ``notelib.archive(on=True)``)."""
    root = _root_of(store_or_root)
    if not (root / DISPATCHES_FILE).is_file():
        return 0
    with acquire_flock(root / LOCK_FILE, mode="a"):
        rows = read_rows_for_write(root / DISPATCHES_FILE)
        marks_by_id, comments_by_id = _confirmed_primary_rows(root, for_write=True)
        pending = _pending_acts_by_note(
            rows, marks_by_id=marks_by_id, comments_by_id=comments_by_id,
        ).get(note_id, [])
        if not pending:
            return 0
        ids = sorted({a["act_id"] for a in pending})
        at = now_iso()
        rec = {
            "id": _mint("nd_", "cancel", note_id, ",".join(ids), at),
            "note_id": note_id,
            "chat": "",
            "digest_key": "",
            "msg_id": "",
            "act_ids": ",".join(ids),
            "items_json": "[]",
            "sent_at": at,
            "supersedes_msg_id": "",
            "status": "cancelled",
        }
        append_row(root / DISPATCHES_FILE, DISPATCH_COLUMNS, rec)
    log.info("note pending cancelled note=%s acts=%d", note_id, len(ids))
    return len(ids)


# ---------------------------------------------------------------------------
# Summary formatting & quiet-window dispatch
# ---------------------------------------------------------------------------


def _split_ids(text: str) -> list[str]:
    return [p.strip() for p in str(text or "").split(",") if p.strip()]


def _parse_items(text: str) -> list[dict[str, Any]]:
    try:
        data = json.loads(text or "[]")
        return [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []
    except ValueError:
        return []


def _pending_acts_by_note(
    rows: list[dict[str, str]],
    *,
    marks_by_id: dict[str, dict[str, str]] | None = None,
    comments_by_id: dict[str, dict[str, str]] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Return confirmed queued/intent acts per note that are neither settled nor
    note-wide cancelled, hydrated from the primary ledger rows and deduplicated
    by ``act_id`` in chronological order."""
    done_by_note: dict[str, set[str]] = {}
    queued_by_note: dict[str, list[dict[str, Any]]] = {}
    seen_act: dict[str, set[str]] = {}
    for row in rows:
        nid = str(row.get("note_id") or "")
        st = str(row.get("status") or "")
        chat = str(row.get("chat") or "")
        if not nid:
            continue
        if st in ("settled", "cancelled") and not chat:
            done_by_note.setdefault(nid, set()).update(_split_ids(row.get("act_ids", "")))
        elif st in ("queued", "intent"):
            for item in _parse_items(row.get("items_json", "")):
                aid = str(item.get("act_id") or "")
                if not aid or aid in seen_act.setdefault(nid, set()):
                    continue
                if marks_by_id is not None and comments_by_id is not None:
                    hydrated = _hydrate_confirmed_act(item, marks_by_id, comments_by_id)
                    if hydrated is None:
                        continue
                    item = hydrated
                seen_act[nid].add(aid)
                queued_by_note.setdefault(nid, []).append(item)
    out: dict[str, list[dict[str, Any]]] = {}
    for nid, items in queued_by_note.items():
        done = done_by_note.get(nid, set())
        rest = [it for it in items if it["act_id"] not in done]
        if rest:
            out[nid] = rest
    return out


def _digest_key(note_id: str, chat: str, act_ids: list[str]) -> str:
    h = hashlib.sha256(",".join(sorted(act_ids)).encode("utf-8")).hexdigest()[:16]
    return f"note-sub:{note_id}:{chat}:{h}"


def _version_blocks(store_or_root: Any, note_row: dict[str, str], version: int,
                    cache: dict[int, dict[str, dict[str, Any]]]) -> dict[str, dict[str, Any]]:
    """Parse ``note_details/<nt>/vNNN.md`` once per version so blocks removed in
    newer note versions remain intact for pending summaries."""
    if version in cache:
        return cache[version]
    nid = str(note_row.get("id") or "")
    by_id: dict[str, dict[str, Any]] = {}
    try:
        store_like: Any = store_or_root if hasattr(store_or_root, "data_root") else _RootStore(_root_of(store_or_root))
        text = notelib.text_of(store_like, note_row, version, for_write=True)
        parsed = notelib.parse(nid, text)
        for it in parsed.get("items") or ():
            iid = str(it.get("id") or "")
            if iid:
                by_id[iid] = it
    except LookupError:
        pass
    cache[version] = by_id
    return by_id


def _format_summary(
    store_or_root: Any,
    note_row: dict[str, str],
    acts: list[dict[str, Any]],
    prior_sent_items: set[tuple[str, str]],
    comments_by_id: dict[str, dict[str, str]],
) -> tuple[str, list[dict[str, Any]]]:
    """Build the full-context summary message body for one subscriber.

    Deduplicates rapid edits to the same choice/check within one quiet window
    to the latest act. Drops an un-picked choice or un-ticked check if it was
    never previously sent to this subscriber (no-op within the pending batch).
    """
    nid = str(note_row.get("id") or "")
    title = str(note_row.get("title") or nid)

    # Collapse repeated answer/tick acts on the same item within the window to the latest one.
    latest_mark: dict[tuple[str, str], dict[str, Any]] = {}
    ordered: list[dict[str, Any]] = []
    for act in acts:
        kind = str(act.get("kind") or "")
        item = str(act.get("item") or "")
        if kind in ("answer", "tick"):
            latest_mark[(kind, item)] = act
        else:
            ordered.append(act)

    # Preserve chronological order of effective acts.
    seen_keys: set[tuple[str, str]] = set()
    effective: list[dict[str, Any]] = []
    for act in acts:
        kind = str(act.get("kind") or "")
        item = str(act.get("item") or "")
        if kind in ("answer", "tick"):
            key = (kind, item)
            if key in seen_keys or latest_mark.get(key) is not act:
                continue
            seen_keys.add(key)
            val = str(act.get("value") or "")
            was_sent = key in prior_sent_items
            if kind == "answer" and val == "" and not was_sent:
                continue  # picked then cleared inside one quiet window before anything was sent
            if kind == "tick" and val == "0" and not was_sent:
                continue  # ticked then unticked inside one quiet window before anything was sent
            effective.append(act)
        elif kind == "comment":
            if act["act_id"] in comments_by_id:
                effective.append(act)

    if not effective:
        return "", []

    version_cache: dict[int, dict[str, dict[str, Any]]] = {}
    is_amendment = any(
        (str(a.get("kind") or ""), str(a.get("item") or "")) in prior_sent_items
        for a in effective
    )
    head = (
        f"Поправка ответа оператора в заметке {nid} («{title}»):"
        if is_amendment
        else f"Ответ оператора в заметке {nid} («{title}»):"
    )
    parts: list[str] = [head]
    delivered_meta: list[dict[str, Any]] = []

    for act in effective:
        kind = str(act.get("kind") or "")
        item = str(act.get("item") or "")
        ver = int(act.get("version") or 1)
        val = str(act.get("value") or "")
        amended = (kind, item) in prior_sent_items
        tag = " (поправка)" if amended else ""
        blocks = _version_blocks(store_or_root, note_row, ver, version_cache)
        block = blocks.get(item)

        if kind == "answer":
            q_text = str(block.get("question") or item) if block else item
            section = str(block.get("section") or "") if block else ""
            sec_prefix = f"[{section}] " if section else ""
            lines = [f"\nВопрос (v{ver}){tag}: {sec_prefix}{q_text}"]
            opts = list(block.get("options") or ()) if block else []
            for idx, opt in enumerate(opts, start=1):
                mark = "→ " if val != "" and val.isdigit() and int(val) == idx - 1 else "  "
                lines.append(f"{mark}{idx}. {opt}")
            if val == "":
                lines.append("Выбор оператора: ответ снят.")
            elif val.isdigit() and int(val) < len(opts):
                lines.append(f"Выбор оператора: {int(val) + 1}. {opts[int(val)]}")
            else:
                lines.append(f"Выбор оператора: вариант {val}")
            parts.append("\n".join(lines))
        elif kind == "tick":
            c_text = str(block.get("text") or item) if block else item
            section = str(block.get("section") or "") if block else ""
            sec_prefix = f"[{section}] " if section else ""
            box = "[x]" if val == "1" else "[ ]"
            state_word = "отмечено" if val == "1" else "снято"
            parts.append(f"\nЧеклист (v{ver}){tag}: {sec_prefix}{box} {c_text} ({state_word})")
        elif kind == "comment":
            crow = comments_by_id[act["act_id"]]
            c_ver = int(crow.get("version") or ver)
            sec = str(crow.get("section") or "")
            label = str(crow.get("label") or "")
            ctext = str(crow.get("text") or "").strip()
            ctx = " · ".join(x for x in (sec, label) if x)
            if ctx:
                parts.append(f"\nКомментарий (v{c_ver}) к «{ctx}»:\n{ctext}")
            else:
                parts.append(f"\nКомментарий к заметке (v{c_ver}):\n{ctext}")

        delivered_meta.append({
            "act_id": act["act_id"],
            "kind": kind,
            "item": item or NOTE_ITEM_KEY,
            "version": ver,
        })

    body = "\n".join(parts).strip()
    if len(body) > msgledger.TEXT_MAX:
        suffix = f"\n\n… (полностью: notes {{id: \"{nid}\", answers: true}})"
        body = body[: msgledger.TEXT_MAX - len(suffix)].rstrip() + suffix
    return body, delivered_meta


# Local to this server. Like the other monitor samples, never restored on
# another machine. Only the dispatch ledger is authoritative for delivery.
READERS_FILE = "monitor/note-readers.json"


def _readers(root: Path, now: float) -> dict[str, float]:
    try:
        raw = json.loads((root / READERS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {
        key: stamp for key, stamp in raw.items()
        if notelib.NOTE_ID_RE.fullmatch(key) and type(stamp) in (int, float)
        and now - AFTER_LEAVE_S < stamp <= now
    }


def reader_pulse(store: Any, note_id: str) -> None:
    """One server timestamp per note, shared by all windows and surviving restart."""
    if not notelib.NOTE_ID_RE.fullmatch(note_id) or notelib.row_of(store, note_id) is None:
        raise LookupError(note_id)
    root = _root_of(store)
    with acquire_flock(root / LOCK_FILE, mode="a"):
        now = datetime.now().timestamp()
        readers = _readers(root, now)
        readers[note_id] = now
        atomic_write_json(root / READERS_FILE, readers, fsync=False)


def flush_due(
    store_or_root: Any,
    *,
    now: float | None = None,
    deadlines: list[float] | None = None,
) -> list[dict[str, Any]]:
    """Dispatch summaries for all notes whose quiet window has elapsed.

    Safe across server restarts and concurrent calls: holds ``LOCK_FILE`` for
    dispatch ledger updates and passes a deterministic ``return_key`` to
    ``msgledger.record`` so no crash can cause duplicate messages.
    """
    root = _root_of(store_or_root)
    dispatches_path = root / DISPATCHES_FILE
    if not dispatches_path.is_file():
        return []

    results: list[dict[str, Any]] = []
    to_deliver: list[tuple[str, str]] = []

    with acquire_flock(root / LOCK_FILE, mode="a"):
        rows = read_rows_for_write(dispatches_path)
        marks_by_id, comments_by_id = _confirmed_primary_rows(root, for_write=True)

        # Index prior per-chat dispatches, note-wide cancellations, completed digest keys,
        # and confirmed acts (hydrated from the primary CSVs so retries use confirmed metadata).
        handled_per_chat: dict[tuple[str, str], set[str]] = {}
        prior_items_per_chat: dict[tuple[str, str], dict[tuple[str, str], str]] = {}
        note_cancelled: dict[str, set[str]] = {}
        completed_dkeys: set[str] = set()
        acts_by_note_and_id: dict[tuple[str, str], dict[str, Any]] = {}
        for row in rows:
            nid = str(row.get("note_id") or "")
            chat = str(row.get("chat") or "")
            st = str(row.get("status") or "")
            dkey_row = str(row.get("digest_key") or "")
            if not nid:
                continue
            if st == "cancelled" and not chat:
                note_cancelled.setdefault(nid, set()).update(_split_ids(row.get("act_ids", "")))
                continue
            if st in ("queued", "intent"):
                for it in _parse_items(row.get("items_json", "")):
                    aid = str(it.get("act_id") or "")
                    if not aid or (nid, aid) in acts_by_note_and_id:
                        continue
                    hydrated = _hydrate_confirmed_act(it, marks_by_id, comments_by_id)
                    if hydrated is not None:
                        acts_by_note_and_id[(nid, aid)] = hydrated
                continue
            if st in _HANDLED_CHAT_STATUSES or (st == "cancelled" and chat):
                if dkey_row:
                    completed_dkeys.add(dkey_row)
                if chat:
                    handled_per_chat.setdefault((nid, chat), set()).update(_split_ids(row.get("act_ids", "")))
                if st == "sent" and chat and row.get("msg_id"):
                    mid = str(row["msg_id"])
                    slot = prior_items_per_chat.setdefault((nid, chat), {})
                    for it in _parse_items(row.get("items_json", "")):
                        raw_item = "" if it.get("item") == NOTE_ITEM_KEY else str(it.get("item") or "")
                        slot[(str(it.get("kind") or ""), raw_item)] = mid

        # Phase A: recover every immutable write-ahead 'planned' batch BEFORE evaluating
        # newly arrived acts, so a crash after msgledger.record (before status='sent')
        # never bundles already-sent acts with new ones under a new digest_key.
        seen_planned: set[str] = set()
        waiting: set[tuple[str, str]] = set()   # (note, chat) whose chat cannot be seen now
        for row in rows:
            if row.get("status") != "planned":
                continue
            nid = str(row.get("note_id") or "")
            chat = str(row.get("chat") or "")
            dkey = str(row.get("digest_key") or "")
            if not nid or not chat or not dkey or dkey in completed_dkeys or dkey in seen_planned:
                continue
            seen_planned.add(dkey)
            p_ids = _split_ids(row.get("act_ids", ""))
            supersedes = str(row.get("supersedes_msg_id") or "")
            raw_items_json = str(row.get("items_json") or "[]")
            p_meta = _parse_items(raw_items_json)

            existing_msg = msgledger.find_return(root, dkey)
            if existing_msg is not None:
                sent_at = str(existing_msg.get("sent_at") or now_iso())
                append_row(dispatches_path, DISPATCH_COLUMNS, {
                    "id": _mint("nd_", "sent", nid, chat, existing_msg["id"]),
                    "note_id": nid, "chat": chat, "digest_key": dkey,
                    "msg_id": existing_msg["id"], "act_ids": ",".join(p_ids),
                    "items_json": raw_items_json, "sent_at": sent_at,
                    "supersedes_msg_id": supersedes, "status": "sent",
                })
                completed_dkeys.add(dkey)
                handled_per_chat.setdefault((nid, chat), set()).update(p_ids)
                slot = prior_items_per_chat.setdefault((nid, chat), {})
                for it in p_meta:
                    raw_item = "" if it.get("item") == NOTE_ITEM_KEY else str(it.get("item") or "")
                    slot[(str(it.get("kind") or ""), raw_item)] = existing_msg["id"]
                if not str(existing_msg.get("delivered_via") or "").strip():
                    to_deliver.append((existing_msg["id"], chat))
                log.info("note summary recovered note=%s chat=%s msg=%s key=%s", nid, chat, existing_msg["id"], dkey)
                results.append({"note_id": nid, "chat": chat, "msg_id": existing_msg["id"], "status": "sent"})
                continue

            # Crash happened after status='planned' and before msgledger.record:
            # verify current note status, note-wide cancellations, active subscription,
            # and chat eligibility before replaying.
            cancelled_for_note = note_cancelled.get(nid, set())
            cancelled_hits = [aid for aid in p_ids if aid in cancelled_for_note]
            note = _note_row(root, nid, for_write=True)
            note_gone = note is None or bool(str(note.get("archived_at") or "").strip())
            still_subscribed = (
                note is not None
                and not note_gone
                and chat in subscribers(store_or_root, note, for_write=True)
            )
            if note_gone or not still_subscribed or cancelled_hits:
                at = now_iso()
                # When closing due to partial note-wide cancellation, mark only cancelled
                # acts handled so any remaining live acts can be freshly planned in Phase B;
                # when closing due to archive/unsubscribe, close the whole plan.
                closed_ids = p_ids if (note_gone or not still_subscribed) else cancelled_hits
                append_row(dispatches_path, DISPATCH_COLUMNS, {
                    "id": _mint("nd_", "cancel", nid, chat, dkey, at),
                    "note_id": nid, "chat": chat, "digest_key": dkey, "msg_id": "",
                    "act_ids": ",".join(closed_ids), "items_json": "[]",
                    "sent_at": at, "supersedes_msg_id": "", "status": "cancelled",
                })
                completed_dkeys.add(dkey)
                handled_per_chat.setdefault((nid, chat), set()).update(closed_ids)
                continue

            assert note is not None
            note_project = str(note.get("project") or "").strip()
            elig = _chat_eligibility(store_or_root, chat, note_project)
            if elig == UNSEEN:
                waiting.add((nid, chat))
                continue
            if elig != "ok":
                at = now_iso()
                append_row(dispatches_path, DISPATCH_COLUMNS, {
                    "id": _mint("nd_", elig, nid, chat, dkey),
                    "note_id": nid, "chat": chat, "digest_key": dkey, "msg_id": "",
                    "act_ids": ",".join(p_ids), "items_json": "[]",
                    "sent_at": at, "supersedes_msg_id": "", "status": elig,
                })
                completed_dkeys.add(dkey)
                handled_per_chat.setdefault((nid, chat), set()).update(p_ids)
                results.append({"note_id": nid, "chat": chat, "status": elig})
                continue

            p_acts = [acts_by_note_and_id[(nid, aid)] for aid in p_ids if (nid, aid) in acts_by_note_and_id]
            prior_map = prior_items_per_chat.get((nid, chat), {})
            body, meta_items = _format_summary(store_or_root, note, p_acts, set(prior_map), comments_by_id)
            if not body or not meta_items:
                at = now_iso()
                append_row(dispatches_path, DISPATCH_COLUMNS, {
                    "id": _mint("nd_", "noop", nid, chat, dkey),
                    "note_id": nid, "chat": chat, "digest_key": dkey, "msg_id": "",
                    "act_ids": ",".join(p_ids), "items_json": "[]",
                    "sent_at": at, "supersedes_msg_id": "", "status": "noop",
                })
                completed_dkeys.add(dkey)
                handled_per_chat.setdefault((nid, chat), set()).update(p_ids)
                continue

            msg_row, replay = msgledger.record(
                root,
                project=note_project,
                from_agent=msgledger.NOTES_SENDER,
                to_agent=chat,
                text=body,
                reply_to=supersedes,
                return_key=dkey,
            )
            if not replay:
                to_deliver.append((msg_row["id"], chat))
            sent_at = str(msg_row.get("sent_at") or now_iso())
            append_row(dispatches_path, DISPATCH_COLUMNS, {
                "id": _mint("nd_", "sent", nid, chat, msg_row["id"]),
                "note_id": nid, "chat": chat, "digest_key": dkey,
                "msg_id": msg_row["id"], "act_ids": ",".join(p_ids),
                "items_json": json.dumps(meta_items, ensure_ascii=False, separators=(",", ":")),
                "sent_at": sent_at, "supersedes_msg_id": supersedes, "status": "sent",
            })
            completed_dkeys.add(dkey)
            handled_per_chat.setdefault((nid, chat), set()).update(p_ids)
            slot = prior_items_per_chat.setdefault((nid, chat), {})
            for it in meta_items:
                raw_item = "" if it["item"] == NOTE_ITEM_KEY else it["item"]
                slot[(it["kind"], raw_item)] = msg_row["id"]
            log.info("note summary replayed note=%s chat=%s msg=%s key=%s", nid, chat, msg_row["id"], dkey)
            results.append({"note_id": nid, "chat": chat, "msg_id": msg_row["id"], "status": "sent"})

        # Phase B: dispatch remaining unhandled confirmed acts whose quiet window has elapsed.
        pending_by_note = _pending_acts_by_note(
            rows, marks_by_id=marks_by_id, comments_by_id=comments_by_id,
        )
        now_s = datetime.now().timestamp() if now is None else float(now)
        readers = _readers(root, now_s) if pending_by_note else {}
        for nid, pending_acts in sorted(pending_by_note.items()):
            note = _note_row(root, nid, for_write=True)
            all_ids = sorted({a["act_id"] for a in pending_acts})
            if note is None or str(note.get("archived_at") or "").strip():
                at = now_iso()
                append_row(dispatches_path, DISPATCH_COLUMNS, {
                    "id": _mint("nd_", "cancel", nid, ",".join(all_ids), at),
                    "note_id": nid, "chat": "", "digest_key": "", "msg_id": "",
                    "act_ids": ",".join(all_ids), "items_json": "[]",
                    "sent_at": at, "supersedes_msg_id": "", "status": "cancelled",
                })
                continue

            epochs = [t for a in pending_acts if (t := _epoch(str(a.get("at") or ""))) is not None]
            latest_at = max(epochs) if epochs else 0.0
            last_seen = max(latest_at, readers.get(nid, latest_at))
            due = min(last_seen + AFTER_LEAVE_S, latest_at + MAX_WAIT_S)
            if now_s < due:
                if deadlines is not None:
                    deadlines.append(due)
                continue

            note_project = str(note.get("project") or "").strip()
            subs = subscribers(store_or_root, note, for_write=True)
            for chat in subs:
                already = handled_per_chat.get((nid, chat), set())
                todo = [a for a in pending_acts if a["act_id"] not in already]
                if not todo:
                    continue
                todo_ids = sorted({a["act_id"] for a in todo})
                # A batch planned before is sent as it was planned: no second plan beside it.
                elig = UNSEEN if (nid, chat) in waiting else _chat_eligibility(store_or_root, chat, note_project)
                if elig == UNSEEN:
                    waiting.add((nid, chat))
                    continue
                if elig != "ok":
                    at = now_iso()
                    append_row(dispatches_path, DISPATCH_COLUMNS, {
                        "id": _mint("nd_", elig, nid, chat, ",".join(todo_ids)),
                        "note_id": nid, "chat": chat, "digest_key": "", "msg_id": "",
                        "act_ids": ",".join(todo_ids), "items_json": "[]",
                        "sent_at": at, "supersedes_msg_id": "", "status": elig,
                    })
                    handled_per_chat.setdefault((nid, chat), set()).update(todo_ids)
                    log.info("note summary skipped note=%s chat=%s reason=%s", nid, chat, elig)
                    results.append({"note_id": nid, "chat": chat, "status": elig})
                    continue

                prior_map = prior_items_per_chat.get((nid, chat), {})
                body, meta_items = _format_summary(store_or_root, note, todo, set(prior_map), comments_by_id)
                if not body or not meta_items:
                    at = now_iso()
                    append_row(dispatches_path, DISPATCH_COLUMNS, {
                        "id": _mint("nd_", "noop", nid, chat, ",".join(todo_ids)),
                        "note_id": nid, "chat": chat, "digest_key": "", "msg_id": "",
                        "act_ids": ",".join(todo_ids), "items_json": "[]",
                        "sent_at": at, "supersedes_msg_id": "", "status": "noop",
                    })
                    handled_per_chat.setdefault((nid, chat), set()).update(todo_ids)
                    continue

                # Thread amendments onto the most recent prior summary for any amended item.
                supersedes = ""
                for it in meta_items:
                    raw_item = "" if it["item"] == NOTE_ITEM_KEY else it["item"]
                    prev_mid = prior_map.get((it["kind"], raw_item), "")
                    if prev_mid:
                        supersedes = prev_mid

                dkey = _digest_key(nid, chat, todo_ids)
                meta_json = json.dumps(meta_items, ensure_ascii=False, separators=(",", ":"))
                # Persist immutable planned batch BEFORE calling msgledger.record so any crash
                # before status='sent' recovers this exact digest_key before handling new acts.
                append_row(dispatches_path, DISPATCH_COLUMNS, {
                    "id": _mint("nd_", "plan", nid, chat, dkey),
                    "note_id": nid,
                    "chat": chat,
                    "digest_key": dkey,
                    "msg_id": "",
                    "act_ids": ",".join(todo_ids),
                    "items_json": meta_json,
                    "sent_at": now_iso(),
                    "supersedes_msg_id": supersedes,
                    "status": "planned",
                })

                msg_row, replay = msgledger.record(
                    root,
                    project=note_project,
                    from_agent=msgledger.NOTES_SENDER,
                    to_agent=chat,
                    text=body,
                    reply_to=supersedes,
                    return_key=dkey,
                )
                if not replay:
                    to_deliver.append((msg_row["id"], chat))

                sent_at = str(msg_row.get("sent_at") or now_iso())
                append_row(dispatches_path, DISPATCH_COLUMNS, {
                    "id": _mint("nd_", "sent", nid, chat, msg_row["id"]),
                    "note_id": nid,
                    "chat": chat,
                    "digest_key": dkey,
                    "msg_id": msg_row["id"],
                    "act_ids": ",".join(todo_ids),
                    "items_json": meta_json,
                    "sent_at": sent_at,
                    "supersedes_msg_id": supersedes,
                    "status": "sent",
                })
                completed_dkeys.add(dkey)
                handled_per_chat.setdefault((nid, chat), set()).update(todo_ids)
                slot = prior_items_per_chat.setdefault((nid, chat), {})
                for it in meta_items:
                    raw_item = "" if it["item"] == NOTE_ITEM_KEY else it["item"]
                    slot[(it["kind"], raw_item)] = msg_row["id"]
                log.info("note summary dispatched note=%s chat=%s msg=%s key=%s", nid, chat, msg_row["id"], dkey)
                results.append({"note_id": nid, "chat": chat, "msg_id": msg_row["id"], "status": "sent"})

            if any((nid, chat) in waiting for chat in subs):
                continue
            # Mark all acts in this batch settled so they are not re-evaluated on future ticks.
            settled_at = now_iso()
            append_row(dispatches_path, DISPATCH_COLUMNS, {
                "id": _mint("nd_", "settled", nid, ",".join(all_ids), settled_at),
                "note_id": nid, "chat": "", "digest_key": "", "msg_id": "",
                "act_ids": ",".join(all_ids), "items_json": "[]",
                "sent_at": settled_at, "supersedes_msg_id": "", "status": "settled",
            })

    # Deliver outside LOCK_FILE so terminal/socket I/O never blocks mark/comment/subscribe.
    for mid, chat in to_deliver:
        try:
            typed, why = msgdeliver.try_delivery(root, mid)
        except Exception as exc:  # noqa: BLE001 — message stays in ledger for retry
            typed, why = False, f"{type(exc).__name__}: {exc}"
        if typed:
            msgdeliver.clear_backoff(root, chat)
        else:
            msgdeliver.track_waiting(root, {mid: msgdeliver.waiting_reason(chat, why)})

    return results


def flush_due_root(data_root: Path, *, deadlines: list[float] | None = None) -> None:
    """Entry point for ``server._run_storage_job``."""
    flush_due(data_root, deadlines=deadlines)


# ---------------------------------------------------------------------------
# Honest per-block delivery status for the Notes page
# ---------------------------------------------------------------------------


def _ledger_state(msg_row: dict[str, str] | None, fallback_sent_at: str) -> tuple[str, str]:
    """Derive honest delivery state from a live ``msgledger`` row:
    never reports ``received`` while ``delivered_via == 'terminal'`` has an
    empty ``landed_at`` or while a Codex thread send is unconfirmed."""
    if not msg_row:
        return "sent", fallback_sent_at
    if str(msg_row.get("read_at") or "").strip():
        return "read", str(msg_row["read_at"])
    landed = str(msg_row.get("landed_at") or "").strip()
    via = str(msg_row.get("delivered_via") or "").strip()
    if landed:
        return "received", landed
    if via == "codex":
        codex_thread = str(msg_row.get("codex_thread") or "").strip()
        codex_checked = str(msg_row.get("codex_checked") or "").strip()
        if not codex_thread or codex_checked:
            return "received", str(msg_row.get("delivered_at") or msg_row.get("sent_at") or fallback_sent_at)
        return "sent", str(msg_row.get("sent_at") or fallback_sent_at)
    if via in ("hook", "stop", "inbox"):
        return "received", str(msg_row.get("delivered_at") or msg_row.get("sent_at") or fallback_sent_at)
    return "sent", str(msg_row.get("sent_at") or fallback_sent_at)


def delivery_status(
    store_or_root: Any,
    note_ids: set[str],
    notes_by_id: dict[str, dict[str, str]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Return ``{note_id: {"subscribers": [...], "items": {item_key: [...]}}}``
    for the requested notes, reading live delivery states from ``msgledger``."""
    if not note_ids:
        return {}
    root = _root_of(store_or_root)
    dispatches_rows = read_rows(root / DISPATCHES_FILE)
    has_pending_candidates = any(
        str(row.get("note_id") or "") in note_ids and str(row.get("status") or "") in ("queued", "intent")
        for row in dispatches_rows
    )
    if has_pending_candidates:
        marks_by_id, comments_by_id = _confirmed_primary_rows(root)
        pending_by_note = _pending_acts_by_note(
            dispatches_rows, marks_by_id=marks_by_id, comments_by_id=comments_by_id,
        )
    else:
        pending_by_note = {}

    # Latest sent dispatch per (note_id, item_key, chat) and per (note_id, (kind, item_key)).
    latest_sent: dict[str, dict[str, dict[str, tuple[str, str]]]] = {}
    sent_kind_keys: dict[str, set[tuple[str, str]]] = {}
    settled_acts: dict[tuple[str, str], set[str]] = {}   # sent to the chat, or found to need no message
    needed_mids: set[str] = set()
    for row in dispatches_rows:
        nid = str(row.get("note_id") or "")
        if nid in note_ids and row.get("chat") and row.get("status") in ("sent", "noop"):
            settled_acts.setdefault((nid, str(row["chat"])), set()).update(_split_ids(row.get("act_ids", "")))
        if nid not in note_ids or row.get("status") != "sent":
            continue
        chat = str(row.get("chat") or "")
        mid = str(row.get("msg_id") or "")
        sent_at = str(row.get("sent_at") or "")
        if not chat or not mid:
            continue
        for it in _parse_items(row.get("items_json", "")):
            ikey = str(it.get("item") or NOTE_ITEM_KEY)
            kind = str(it.get("kind") or "")
            latest_sent.setdefault(nid, {}).setdefault(ikey, {})[chat] = (mid, sent_at)
            sent_kind_keys.setdefault(nid, set()).add((kind, ikey))
            needed_mids.add(mid)

    ledger_rows: dict[str, dict[str, str]] = (
        msgledger.find_many(root, needed_mids) if needed_mids else {}
    )

    if notes_by_id is None:
        all_notes = {str(r.get("id") or ""): r for r in read_rows(root / ENTITIES["note"].csv) if r.get("id") in note_ids}
    else:
        all_notes = notes_by_id

    # Request-scoped single-pass pre-reads so subscribers/_task_active_chats do
    # O(1) CSV reads for the whole feed instead of re-reading per note.
    subs_by_note: dict[str, list[dict[str, str]]] = {}
    for row in read_rows(root / SUBSCRIPTIONS_FILE):
        rnid = str(row.get("note_id") or "")
        if rnid in note_ids:
            subs_by_note.setdefault(rnid, []).append(row)

    needed_tids = {
        str(note.get("task_id") or note.get("task") or "").strip()
        for note in all_notes.values()
        if note is not None
    } - {""}
    tasks_by_id: dict[str, dict[str, str]] = {}
    state_owners: dict[str, str] = {}
    if needed_tids:
        for row in read_rows(root / ENTITIES["task"].csv):
            tid = str(row.get("id") or "")
            if tid in needed_tids and tid not in tasks_by_id:
                tasks_by_id[tid] = row
        state_csv = root / "task_agent_state.csv"
        if state_csv.is_file():
            for row in read_rows(state_csv):
                tid = str(row.get("task_id") or "")
                if tid in needed_tids:
                    owner = str(row.get("owner_agent") or row.get("agent_id") or "").strip()
                    if owner:
                        state_owners[tid] = owner

    meta_cache: dict[str, dict[str, Any] | None] = {}
    elig_cache: dict[tuple[str, str], str] = {}
    disk_ledger_box: list[tuple[list[dict[str, str]], int, set[str]]] = []

    out: dict[str, dict[str, Any]] = {}
    for nid in note_ids:
        note = all_notes.get(nid)
        subs = (
            subscribers(
                store_or_root,
                note,
                tasks_by_id=tasks_by_id,
                state_owners=state_owners,
                subs_by_note=subs_by_note,
            )
            if note is not None
            else []
        )
        items_map: dict[str, list[dict[str, Any]]] = {}

        # 1. Sent items (live msgledger state).
        for ikey, by_chat in latest_sent.get(nid, {}).items():
            entries = []
            for chat in sorted(by_chat):
                mid, sent_at = by_chat[chat]
                st, at = _ledger_state(ledger_rows.get(mid), sent_at)
                entries.append({"chat": chat, "state": st, "at": at, "msg_id": mid})
            if entries:
                items_map[ikey] = entries

        # 2. Pending items (quiet window still open — overrides prior sent state on that item).
        # Collapse rapid edits within the window so a pick-then-unpick before any send shows no pending notice.
        pending = pending_by_note.get(nid, [])
        if pending and note is not None and subs:
            note_project = str(note.get("project") or "")
            active_subs: list[str] = []
            for chat in subs:
                key = (chat, note_project)
                elig = elig_cache.get(key)
                if elig is None:
                    elig = _chat_eligibility(
                        store_or_root,
                        chat,
                        note_project,
                        meta_cache=meta_cache,
                        disk_ledger_box=disk_ledger_box,
                    )
                    elig_cache[key] = elig
                if elig in ("ok", UNSEEN):
                    active_subs.append(chat)
        else:
            active_subs = []
        if pending and active_subs:
            prior_kinds = sent_kind_keys.get(nid, set())
            latest_pending_mark: dict[tuple[str, str], dict[str, Any]] = {}
            pending_keys: set[str] = set()
            for a in pending:
                kind = str(a.get("kind") or "")
                ikey = str(a.get("item") or NOTE_ITEM_KEY)
                if kind in ("answer", "tick"):
                    latest_pending_mark[(kind, ikey)] = a
                else:
                    pending_keys.add(ikey)
            for (kind, ikey), a in latest_pending_mark.items():
                val = str(a.get("value") or "")
                was_sent = (kind, ikey) in prior_kinds
                if kind == "answer" and val == "" and not was_sent:
                    continue
                if kind == "tick" and val == "0" and not was_sent:
                    continue
                pending_keys.add(ikey)
            for ikey in pending_keys:
                # One chat can have its summary while another's waits for a closed folder.
                acts = {a["act_id"] for a in pending if str(a.get("item") or NOTE_ITEM_KEY) == ikey}
                served = {e["chat"]: e for e in items_map.get(ikey, [])
                          if acts <= settled_acts.get((nid, e["chat"]), set())}
                items_map[ikey] = [
                    served.get(chat) or {"chat": chat, "state": "pending", "at": "", "msg_id": ""}
                    for chat in active_subs
                ]

        out[nid] = {"subscribers": subs, "items": items_map}
    return out


def stamp_parts(data_root: Path) -> list[str]:
    """Cheap mtime:size stamps for ``notelib.feed_stamp`` (includes ``sp.sqlite``
    and its WAL so sent -> received -> read updates invalidate the feed ETag)."""
    stamps: list[str] = []
    for rel in (SUBSCRIPTIONS_FILE, DISPATCHES_FILE, msgledger.LEDGER, f"{msgledger.LEDGER}-wal"):
        try:
            st = (data_root / rel).stat()
        except FileNotFoundError:
            stamps.append("0")
        except OSError:
            stamps.append("?")
        else:
            stamps.append(f"{st.st_mtime_ns}:{st.st_size}")
    return stamps
