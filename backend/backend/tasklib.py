"""What a task's status, archive and comeback date set off, whoever moves
it — the board, the editor, an agent's write, a #done or an #undo in a chat:
a stack advancing, a repeating task re-armed, a card resurfacing on its day,
the archive mark with its history line.

The task routes (routers/tasks_extra.py) re-export these; donelib and
undolib call them here, so neither imports a router."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Sequence
from contextlib import nullcontext
from datetime import date
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from . import app_settings, hookshared, limits, mcp_args, taskreview, taskteam, thinklib, titlelib, writekeys
from .actors import HOUSE_ACTORS as _HOUSE_ACTORS
from .actors import AGENT_REFUSED, identity_of, refuse_agent
from .answers import create_answer, not_found
from .csvio import as_int, read_rows, read_rows_for_write, read_task_row, rewrite_rows
from .date_utils import now_iso
from .db import ViewStore
from .docs_md import build_detail, resolve_under
from .entities import CREATE_FOLLOWUPS_COLUMN, DONE_MOVE_COLUMN, ENTITIES, is_done
from .entitylib import create_entity, entry_fingerprint, project_codes
from .file_safety import atomic_write, edit_json, safe_read_json
from .refusals import Reasons
from .frontmatter import block as fm_block
from .taskevents import DEFAULT_ACTOR as _DEFAULT_ACTOR
from .taskevents import append_events as _append_events
from .taskevents import append_history, history_timestamp
from .turns import Turn, build_task_doc, description_of, parse_task_doc
from .vocab import ENUM_FIELDS

if TYPE_CHECKING:
    from .nowlib import CreateAttempt

TASK_STATUSES = ENUM_FIELDS["task"]["status"]
TITLE_MAX = limits.MAX_TASK_TITLE
DESCRIPTION_MAX = limits.MAX_TASK_DESCRIPTION
RESURFACE_EVERY_MAX = 36500
log = logging.getLogger("sp.tasks")
_LANE_CREATE = Lock()


def set_archived(store: ViewStore, task_id: str, value: str, actor: str) -> dict:
    ent = ENTITIES["task"]
    csv_path = store.data_root / ent.csv
    hit: list[dict] = []

    def mutate(rows: list[dict[str, str]]) -> bool:
        for r in rows:
            if r.get("id") == task_id:
                old = r.get("archived_at", "") or ""
                if old == value:
                    hit.append(r)
                    return False
                r["archived_at"] = value
                hit.append(r)
                return True
        return False

    with taskreview.task_write_guard(store):
        taskreview.resume_task_ops(store, task_id)
        changed = csv_path.exists() and rewrite_rows(csv_path, ent.columns, mutate)
        if not hit:
            raise not_found("task", task_id)
        if changed:
            _append_events(store, task_id, actor, [("archived", "" if value else "yes", "yes" if value else "")])
            store.rebuild()
    return {"task_id": task_id, "archived_at": value}


def resurface_sweep(store: ViewStore) -> int:
    """Move every task whose ``resurface_on`` date has arrived back onto
    the board — to ``resurface_to`` (todo by default) — clearing the date,
    stamping ``resurfaced_at`` (the card glows for a while), and logging
    the move in the task's history as actor ``resurface``. Returns how
    many came back.

    A sweep with nothing to bring back takes no lock at all. It runs every
    minute, and with the locks taken first it held ``task_domain.lock``
    while it waited for ``source_files_lock`` behind a whole rebuild of the
    catalogue (10–11 s on the operator's data): every task write stood in
    that queue. So the tasks are read once without a lock; only when one is
    due (or an operation of the task domain is unfinished and wants its
    replay) are the locks taken, in the order every other writer takes them,
    and each row is judged again under them: between the look and the locks
    a card may have been given a later date, archived, or become due."""
    import datetime as _dt
    today = _dt.date.today().isoformat()
    now = now_iso()
    moved: list[tuple[str, str, str]] = []
    staged_sync_ops: list[tuple[str, str]] = []
    csv_path = store.data_root / "tasks.csv"

    def is_due(r: dict[str, str]) -> bool:
        due = str(r.get("resurface_on") or "").strip()
        return bool(due) and due <= today and not (r.get("archived_at") or "")

    try:
        anything = csv_path.exists() and any(is_due(r) for r in read_rows(csv_path))
    except (OSError, ValueError):
        # The file could not be read as it lies (a restore replacing it): look again under the locks.
        anything = True
    if not anything and not taskreview.has_unfinished_task_ops(store.data_root):
        return 0

    def mutate(rows: list[dict[str, str]]) -> bool:
        changed = False
        for r in rows:
            if not is_due(r):
                continue
            target = str(r.get("resurface_to") or "").strip() or "todo"
            if target not in TASK_STATUSES:
                # The column is enum-checked on write; an old row may still
                # hold a stray value, and a card must land where a filter finds it.
                target = "todo"
            prior_row = dict(r)
            tid = str(r.get("id") or "")
            old = str(r.get("status") or "")
            r["status"] = target
            r["resurface_on"] = ""
            r["resurfaced_at"] = now
            moved.append((tid, old, target))
            if tid:
                sync_op_id = "op_rsf_" + taskreview._hex_sha(f"{tid}:{now}:{old}:{target}", 19)
                staged_id = taskreview.stage_board_operator_sync_intent(
                    store,
                    tid,
                    closing=is_done(target),
                    is_send_back=False,
                    old_board_status=old,
                    new_board_status=target,
                    always_record_state=True,
                    prior_row=prior_row,
                    reason=f"resurfaced on {today}",
                    sync_op_id=sync_op_id,
                    actor="resurface",
                    board_sync_guard={"status": target, "resurfaced_at": now},
                )
                if staged_id:
                    staged_sync_ops.append((tid, staged_id))
            changed = True
        return changed

    # Restore takes this same lock while replacing the source files.
    with taskreview.acquire_task_domain_lock(store.data_root), store.source_files_lock:
        taskreview.resume_task_ops(store)
        if csv_path.exists():
            rewrite_rows(csv_path, ENTITIES["task"].columns, mutate)
        for tid, op_id in staged_sync_ops:
            taskreview.project_staged_op(store, tid, op_id)
        for tid, old, new in moved:
            _append_events(store, tid, "resurface", [("status", old, new), ("resurface_on", "due", "")])
    if moved:
        store.rebuild()
    return len(moved)


def refresh_lane_kind(store: ViewStore, rows: Sequence[dict[str, str]], target: dict[str, str]) -> None:
    """Find the lane's kind on the task's board whenever its assignment changes."""
    name = hookshared.task_lane_name(target)
    project = str(target.get("project") or "")
    peers = (row for row in rows if row is not target)
    kinds = hookshared.board_lanes(peers, project, hookshared.saved_board_lanes(store.data_root, project))
    target["lane_kind"] = next((kind for lane, kind in kinds.items()
                                if hookshared.fold_lane(lane) == hookshared.fold_lane(name) and kind == "agent"), "")
    target["lane_choice"] = ""


def after_status_change(store: ViewStore, rows: list[dict[str, str]], target: dict[str, str],
                        old_status: str | None, changes: list[tuple[str, str, str]],
                        deferred: list | None = None) -> None:
    """What a status change sets off, whoever made it — the board, the
    editor, an agent's POST, a #done in a chat (donelib):

    - a stack advances: when a member leaves its column, the next one there
      becomes the head and is stamped;
    - a repeating task re-arms: done + every-days sets the comeback date.

    Called inside a rewrite that can still be refused, pass ``deferred``:
    the events for other cards are put there instead of written.
    """
    if old_status is not None:
        stamp = now_iso()
        head_id = taskreview.advance_stack_head(rows, target, old_status, stamp)
        if head_id:
            event = (head_id, "stack", [("stack_head_at", "", stamp)])
            if deferred is not None:
                # The caller writes it once its own rewrite has landed.
                deferred.append(event)
            else:
                _append_events(store, *event)
    every = str(target.get("resurface_every_days") or "").strip()
    if every.isdigit() and is_done(target.get("status") or "") \
            and not str(target.get("resurface_on") or "").strip():
        import datetime as _dt
        try:
            due = (_dt.date.today() + _dt.timedelta(days=int(every))).isoformat()
        except (OverflowError, ValueError):
            # A stored count past the calendar (an old or damaged row) is no
            # reason to refuse the move: the task is done, and comes back never.
            log.warning("task %s: resurface_every_days=%s is past the calendar; not re-armed", target.get("id"), every)
        else:
            target["resurface_on"] = due
            changes.append(("resurface_on", "", due))


def task_doc(store: ViewStore, md_ref: str, row: dict, task_id: str, *, for_write: bool = False) -> tuple[str, list[Turn]]:
    """(frontmatter, turns) of a task's document — a fresh frontmatter from
    the row when the file does not exist yet.

    A file that is there but cannot be read, or does not start with its
    frontmatter, is not an empty one: read for a write (``for_write``), it
    is refused with 422 naming the file, so the rounds in it are never
    written over with the new text alone. Read for showing, it shows empty
    and the log says why."""
    path = resolve_under(store.data_root, md_ref) if md_ref else None
    if path is not None and path.exists():
        try:
            text = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            if for_write:
                raise HTTPException(status_code=422, detail=f"the task's text file cannot be read ({path.name}: {exc})")
            log.warning("task %s: %s cannot be read (%s); shown without its text", task_id, path.name, exc)
            text = ""
        # The parameter name ``frontmatter`` is taken in this module, so
        # the one parser comes in under its function name.
        fm, _ = fm_block(text)
        if text.startswith("---"):
            return fm, parse_task_doc(text)
        if text.strip():
            if for_write:
                raise HTTPException(status_code=422, detail=(
                    f"the task's text file does not start with its frontmatter ({path.name}); "
                    "fix the file before editing the task"))
            log.warning("task %s: %s does not start with its frontmatter; shown without its text", task_id, path.name)
    front = {k: v for k, v in row.items() if k not in ("l2", "l3", "l4") and v not in (None, "")}
    return build_detail(front, task_id).rstrip("\n"), []


def write_task_doc(store: ViewStore, md_ref: str, frontmatter: str, turns: list[Turn]) -> None:
    md_path = resolve_under(store.data_root, md_ref)
    if md_path is None:
        # Callers take the ref from doc_path; this is the last check.
        raise HTTPException(status_code=422, detail="the task's document path is outside the data folder")
    md_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(md_path, build_task_doc(frontmatter, turns))


# /task — an agent's own card. It lands in the `agent` column (the folded
# strip before To do), carries 1–3 tags from this closed set, and nothing
# the operator owns: the column is the review, the tag the one judgment.
AGENT_TAGS = ("ag_debt", "ag_bug", "ag_followup", "ag_idea", "ag_decision")
AGENT_TAGS_MAX = 3
AGENT_TITLE_MAX = limits.MAX_AGENT_TASK_TITLE

#: What an agent changes only on a card it created: the words on the card,
#: its priority, and the day it is planned for. On anyone else's card they are that writer's.
OWN_CARD_FIELDS = ("title", "description", "today_on", "priority")


def own_card_refusal(row: dict, actor: str, task_id: str, fields: list[str]) -> tuple[str, str] | None:
    """Why this agent may not change ``fields`` (of OWN_CARD_FIELDS) on the
    task ``row`` — (reason, what to do instead) for ``refuse_agent`` — or None
    when it may: the card's creator (its ``agent_id``) is this agent. The
    operator's card (no agent creator) and another agent's are refused. The
    one exception, a task made from a message whose title waits for this
    chat (titlelib), is the caller's: it leaves ``title`` out of ``fields``.
    Every task write path an agent has comes through /api/tasks/{id}/update
    (MCP task, op update, and update_entry), which asks here."""
    held = [f for f in OWN_CARD_FIELDS if f in fields]
    creator = str(row.get("agent_id") or "").strip()
    if not held or not actor or creator == actor:
        return None
    whose = (f"{task_id} was created by {creator}: its title and text are that agent's"
             if creator and creator not in _HOUSE_ACTORS else
             f"{task_id} was created by the operator: its title and text are the operator's")
    return (f"{', '.join(held)}: an agent changes these only on a task it created; {whose}",
            f"add your words after the text with task {{op: \"update\", id: \"{task_id}\", note}}.")


def agent_tags(raw: object) -> list[str]:
    """An agent's tags, as names: comma-separated text (the published shape,
    ``"ag_bug,ag_debt"``) or a list of names (``["ag_bug"]``, what agents send
    when a field holds several values). Any other shape is refused by its
    shape. A list read as text was ``"['ag_followup']"``, refused with a
    message that listed ag_followup as allowed (round 5)."""
    if raw is None:
        return []
    if isinstance(raw, str):
        parts = raw.split(",")
    elif isinstance(raw, list) and all(isinstance(t, str) for t in raw):
        parts = [p for t in raw for p in t.split(",")]
    else:
        raise HTTPException(
            status_code=422,
            detail=f"tags is text such as \"ag_bug,ag_debt\" or a list of tag names, not {type(raw).__name__}"
            + (" with items that are not text" if isinstance(raw, list) else ""),
        )
    return [t.strip() for t in parts if t.strip()]


_AGENT_CREATE_FIELDS = frozenset({
    "created_date", "created_time", "project", "projects", "agent_id",
    "title", "description", "tags", "lane", "assignee", "status", "priority",
    "today_on", "part_of", "request_id", writekeys.AUTOMATIC,
})


def operator_command(store: ViewStore, agent: str) -> tuple[str, str, str, str]:
    """The latest task command from a recorded operator chat."""
    return _operator_turns(store, agent, refuse_helper=False)[0][:4]


_CommandTurn = tuple[str, str, str, str, int]
_NO_COMMAND = ("", "", "", "", 0)


def _inflight_turn(
    store: ViewStore, meta: dict[str, Any], agent: str, last_turn: int, folder: Path | None = None,
) -> tuple[int, str, tuple[tuple[int, int], ...]] | None:
    """In-flight Antigravity operator prompt recorded at PreInvocation/BeforeAgent
    before Stop writes chat.md. Ignored once chat.md reaches that
    turn or if its text fails the same operator-message check as chat.md."""
    raw = meta.get("inflight_prompt")
    if not isinstance(raw, dict):
        return None
    turn = raw.get("turn")
    text = raw.get("text")
    if isinstance(turn, bool) or not isinstance(turn, int) or turn <= last_turn:
        return None
    if not isinstance(text, str):
        return None
    from . import msgledger, spquotes
    cleaned = msgledger.preview_operator_prompt(store.data_root, agent, text, folder=folder)
    if not cleaned:
        return None
    raw_spans = raw.get("quote_spans")
    spans: tuple[tuple[int, int], ...] = ()
    if isinstance(raw_spans, list) and raw.get("quote_sha") == spquotes.text_sha(cleaned):
        limit = len(cleaned)
        spans = tuple(
            (int(sp[0]), int(sp[1]))
            for sp in raw_spans
            if isinstance(sp, (list, tuple)) and len(sp) == 2 and 0 <= int(sp[0]) < int(sp[1]) <= limit
        )
    return turn, cleaned, spans


def _turn_quote_spans(
    store: ViewStore, agent: str, turn: int, message: str
) -> tuple[tuple[int, int], ...]:
    if not agent or not message or "#" not in message or turn <= 0:
        return ()
    from . import spquotes

    captured = store.captured_agents(agent)
    if not captured:
        return ()
    meta = captured[-1]
    folder = Path(meta["_chat_path"]).parent
    spans = spquotes.spans_for_text(folder, turn, message)
    if spans:
        return spans
    raw = meta.get("inflight_prompt")
    if (
        isinstance(raw, dict)
        and raw.get("turn") == turn
        and isinstance(raw.get("quote_spans"), list)
        and raw.get("quote_sha") == spquotes.text_sha(message)
    ):
        limit = len(message)
        return tuple(
            (int(sp[0]), int(sp[1]))
            for sp in raw["quote_spans"]
            if isinstance(sp, (list, tuple)) and len(sp) == 2 and 0 <= int(sp[0]) < int(sp[1]) <= limit
        )
    return ()


def _operator_turns(store: ViewStore, agent: str, *, look_back: bool = False,
                    refuse_helper: bool = True) -> tuple[_CommandTurn, _CommandTurn | None]:
    """Read the latest turn and the nearest #now before ordinary follow-ups."""
    from .sessions import operator_text, first_operator_turn, is_helper, parse_turns, task_command
    from .hookshared import command_text

    captured = store.captured_agents(agent) if agent else []
    if not captured:
        return _NO_COMMAND, None
    path = Path(captured[-1]["_chat_path"])
    helper = next((meta for meta in captured if is_helper(meta)), None)
    first = 0.0
    for meta in captured:
        if live := first_operator_turn(meta):
            first = live
    turns = parse_turns(path)
    last_turn = turns[-1].number if turns else 0
    entries: list[tuple[int, str, tuple[tuple[int, int], ...]]] = [
        (t.number, operator_text(t), t.quote_spans) for t in turns
    ]
    if inflight := _inflight_turn(store, captured[-1], agent, last_turn, folder=path.parent):
        entries.append(inflight)
    latest = None
    for number, text, spans in reversed(entries):
        if helper is None and number < first:
            continue
        if not text:
            continue
        command, lane, column = task_command(command_text(text, quote_spans=spans))
        said = (command, lane, column, text if command else "", number)
        if latest is None:
            latest = said
            if command or not look_back or helper is not None:
                break
        elif command:
            if command == "now":
                return latest, said
            break
    if helper is not None:
        if refuse_helper and latest is not None and latest[0]:
            _refuse_in_helper(agent, helper, latest[0], latest[2])
        return _NO_COMMAND, None
    return latest or _NO_COMMAND, None


def _not_captured(agent: str, status: str) -> tuple[str, str]:
    """The agent's chat has not been captured yet: the
    operator's message (a #now in it, likely) cannot be read. An agent card
    is offered only for a write no #now asked for: a #now card filed there
    would lose the message, and a tool without the hook, which never gets a
    chat, must not be left retrying."""
    return (
        f"the operator's latest message in this chat ({agent}) is not captured yet, "
        f"so the status {status!r} cannot be checked against its #now",
        "retry the same write in a few seconds; if it is refused again, tell the operator in one line. "
        'Or, if the operator gave no #now, write it with status "agent"',
    )


def board_lanes(store: ViewStore, project: str, *, for_write: bool = False) -> dict[str, str]:
    read = read_rows_for_write if for_write else read_rows
    return hookshared.board_lanes(read(store.data_root / ENTITIES["task"].csv), project,
                                  hookshared.saved_board_lanes(store.data_root, project))


LEGACY_BOARD_LANE_KEYS = ("sp-lanes:", "merkhet-lanes:", "merkhet.lanes:")


def _lane_json(store: ViewStore, file: str) -> dict[str, Any]:
    try:
        value = safe_read_json(store.data_root / file, retries=0)
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _lane_board_targets(store: ViewStore) -> dict[str, str]:
    """Known board IDs and project codes, including standalone boards without tasks."""
    targets = {project.code: project.code for project in store.projects}
    saved = _lane_json(store, "boards.json").get("boards")
    for board in saved if isinstance(saved, list) else []:
        if not isinstance(board, dict) or not isinstance(board.get("projects"), list):
            continue
        board_id = board.get("id")
        members = [code for code in board["projects"] if isinstance(code, str) and code]
        for code in members:
            targets.setdefault(code, code)
        if isinstance(board_id, str) and members:
            targets.setdefault(board_id, members[0])
    return targets


def migrate_legacy_board_lanes(store: ViewStore, prefs: dict[str, Any] | None = None) -> None:
    """Import the old empty-lane lists once, including preferences uploaded late."""
    pref_values = _lane_json(store, "ui_prefs.json") if prefs is None else prefs
    legacy: dict[str, str] = {}
    for prefix in LEGACY_BOARD_LANE_KEYS:
        for key, value in pref_values.items():
            if key.startswith(prefix) and isinstance(value, str):
                legacy.setdefault(key[len(prefix):], value)
    if not legacy:
        return

    file = hookshared.BOARD_LANES_FILE
    marker = "$migrated-board-prefs"
    old = _lane_json(store, file).get(marker)
    migrated = {item for item in old if isinstance(item, str)} if isinstance(old, list) else set()
    pending = {board: value for board, value in legacy.items() if board not in migrated}
    if not pending:
        return

    targets = _lane_board_targets(store)

    candidates: dict[str, tuple[str, list[str]]] = {}
    for board, raw in pending.items():
        code = targets.get(board)
        if not code:
            continue
        try:
            names = json.loads(raw)
        except ValueError:
            continue
        if isinstance(names, list):
            candidates[board] = (code, [name.strip() for name in names
                                       if isinstance(name, str) and name.strip()
                                       and len(name) <= 80 and name.isprintable()])
    if not candidates:
        return

    def import_lanes(data: dict[str, Any]) -> None:
        old = data.get(marker)
        imported = {item for item in old if isinstance(item, str)} if isinstance(old, list) else set()
        for board, (code, names) in candidates.items():
            if board in imported:
                continue
            current = data.get(code)
            existing = current if isinstance(current, list) else []
            lanes = {hookshared.fold_lane(name): name for name in existing if isinstance(name, str)}
            for name in names:
                lanes.setdefault(hookshared.fold_lane(name), name)
            data[code] = list(lanes.values())
            imported.add(board)
        data[marker] = sorted(imported)

    edit_json(store.data_root / file, import_lanes)
    store.rebuild()


def save_board_lane(store: ViewStore, project: str, lane: str, op: str, previous: str = "") -> list[str]:
    """The names the operator added to the board, including its empty lanes."""
    if project not in _lane_board_targets(store).values():
        raise not_found("project", project)

    def change(data: dict[str, Any]) -> None:
        current = data.get(project)
        lanes = [name for name in current if isinstance(name, str)] if isinstance(current, list) else []
        removed = previous if op == "rename" else lane if op == "remove" else ""
        lanes = [name for name in lanes if hookshared.fold_lane(name) != hookshared.fold_lane(removed)]
        if op != "remove" and not any(hookshared.fold_lane(name) == hookshared.fold_lane(lane) for name in lanes):
            lanes.append(lane)
        data[project] = lanes

    data = edit_json(store.data_root / hookshared.BOARD_LANES_FILE, change)
    store.rebuild()
    return data[project]


def _promote_rows(rows: list[dict[str, str]], project: str, lane: str) -> int:
    changed = 0
    for row in rows:
        name = hookshared.task_lane_name(row)
        if row.get("project") == project and hookshared.fold_lane(name) == hookshared.fold_lane(lane) and row.get("lane_kind") == "agent":
            row["lane_kind"] = ""
            changed += 1
    return changed


def promote_lane(store: ViewStore, project: str, lane: str) -> dict:
    csv_path = store.data_root / ENTITIES["task"].csv
    if not csv_path.exists():
        raise HTTPException(status_code=404, detail=f"lane {lane!r} is not on the board")
    count = 0

    def mutate(rows: list[dict[str, str]]) -> bool:
        nonlocal count
        count = _promote_rows(rows, project, lane)
        if not count and not any(hookshared.fold_lane(name) == hookshared.fold_lane(lane) for name in hookshared.board_lanes(rows, project)):
            raise HTTPException(status_code=404, detail=f"lane {lane!r} is not on the board")
        return bool(count)

    with taskreview.task_write_guard(store):
        taskreview.resume_task_ops(store)
        if rewrite_rows(csv_path, ENTITIES["task"].columns, mutate):
            store.rebuild_tasks()
    return {"project": project, "lane": lane, "promoted": count}


def choose_lane(store: ViewStore, task_id: str, lane: str) -> dict:
    csv_path = store.data_root / ENTITIES["task"].csv
    if not csv_path.exists():
        raise not_found("task", task_id)
    changes: list[tuple[str, str, str]] = []

    def mutate(rows: list[dict[str, str]]) -> bool:
        card = next((row for row in rows if row.get("id") == task_id), None)
        if card is None:
            raise not_found("task", task_id)
        pending = card.get("lane_choice")
        wanted = hookshared.fold_lane(lane)
        if not pending:
            if hookshared.fold_lane(card.get("lane") or "") == wanted:
                return False
            raise HTTPException(status_code=409, detail="this card's lane choice is already settled")
        choice = hookshared.parse_lane_choice(pending)
        if choice is None:
            raise HTTPException(status_code=409, detail="this card's lane choice is unreadable")
        new_lane = hookshared.fold_lane(choice["name"]) == wanted
        if not new_lane and not any(hookshared.fold_lane(option) == wanted for option in choice["options"]):
            raise HTTPException(status_code=422, detail="choose the new lane or one of the suggested lanes")
        project = card["project"]
        saved = hookshared.saved_board_lanes(store.data_root, project)
        current = next((name for name in hookshared.board_lanes(rows, project, saved)
                        if hookshared.fold_lane(name) == wanted), "")
        if not current and not new_lane:
            raise HTTPException(status_code=409, detail="the suggested lane has been removed")
        selected = current or choice["name"]
        _promote_rows(rows, project, selected)
        changes.append(("lane", card.get("lane") or "", selected))
        card.update(lane=selected, assignee=selected, lane_kind="", lane_choice="")
        return True

    with taskreview.task_write_guard(store):
        taskreview.resume_task_ops(store, task_id)
        if rewrite_rows(csv_path, ENTITIES["task"].columns, mutate):
            _append_events(store, task_id, _DEFAULT_ACTOR, changes)
            store.rebuild()
    return {"task_id": task_id, "lane": lane}


def lane_for(store: ViewStore, project: str, command: str, named: str) -> str:
    """The lane an agent's card lands in. Named in the message's braces: the
    board's, matched without case, else a new lane as typed (anything that
    is not a project is a lane); not named:
    #now's own lane from Settings, and #task's none ("unassigned")."""
    if named:
        for lane in board_lanes(store, project, for_write=True):
            if hookshared.fold_lane(lane) == hookshared.fold_lane(named):
                return lane
        return named
    if command == "now":
        return str(app_settings.load(store.data_root).get("tasks.now_lane") or "Now").strip() or "Now"
    return ""


def _refuse_in_helper(agent: str, row: dict[str, Any], command: str, column: str) -> None:
    kind = str(row.get("helper_kind") or "").strip()
    tag = "#task" if command == "task" else ("#now" if column == "doing" else f"#now-{column}")
    refuse_agent(
        f"this chat ({agent}) is marked a helper chat{f' ({kind})' if kind else ''}; operator "
        f"commands do not apply here, so the {tag} in its latest message made no task",
        "tell the operator, in one line, that this chat is marked a helper and the command did "
        "nothing; do not write the task another way",
    )


LEVEL_ONE = ("agent {agent} may create tasks only in its home {home} (level 1). "
             "Name the project in braces, or the operator raises the level on the agent card")


NO_BRACES: dict[str, Any] = {"project": "", "lane": "", "refusal": "", "ask": "", "reasons": []}


def unclear_lane_note(ask: str) -> str:
    """The history line of a card whose braces left the lane unclear."""
    return f"the braces left the lane unclear, so the card went to the default lane: {ask}"


def task_braces(
    store: ViewStore,
    agent: str,
    message: str,
    kind: str = "",
    *,
    quote_spans: Sequence[tuple[int, int]] = (),
) -> dict[str, Any]:
    """The project and the lane the braces of the operator's #task / #now
    name (hookshared.resolve_braces, the hook's own rule), for ``agent``:
    ``{"project", "lane", "refusal", "ask"}``; NO_BRACES without a command. Each
    tag has its own braces: ``kind`` "now" or "task" reads that tag's
    (``#now {ui} x and #task {writing-tracker} y``)."""
    from . import memberships
    from .sessions import TASK_CMD_RE
    text = hookshared.command_text(message or "", quote_spans=quote_spans)
    m = hookshared.pick_task_hit(list(TASK_CMD_RE.finditer(text)), kind)
    if m is None:
        return dict(NO_BRACES)
    groups = hookshared.task_braces(text[m.end(1):])
    if not groups:
        return dict(NO_BRACES)
    view = memberships.agent_view(store, agent, for_write=True)
    codes = memberships.existing_codes(store.data_root)
    return hookshared.resolve_braces(
        groups, agent=agent, home=view.home if view else "", members=list(view.members) if view else [],
        codes=sorted(codes), aliases=memberships.alias_map(store, codes=codes),
        lanes_of=lambda code: board_lanes(store, code))


def _check_level(store: ViewStore, agent: str, body: dict, named: str = "") -> None:
    """The agent's task level: at level 1 its tasks go
    to its home only — or to the project the operator named in braces
    (``named``); levels 2 and 3 take any member project (the gate checked
    membership before the request got here). Refused with one line, 403."""
    from . import memberships
    from .entitylib import project_codes
    view = memberships.agent_view(store, agent, for_write=True)
    if view is None or view.level != 1:
        return
    allowed = {view.home} | ({named} if named else set())
    codes = [str(body.get("project") or "").strip(), *project_codes(body.get("projects"))]
    if any(c and c not in allowed for c in codes):
        raise HTTPException(status_code=403, detail=LEVEL_ONE.format(agent=agent, home=view.home))


#: The braces key where gate_agent_create says the write is the card of the
#: #now at that turn (0: it is not).
NOW_TURN = "now_turn"


def gate_agent_create(body: dict, store: ViewStore, said: tuple[str, str, str, str, int], *,
                       now_written: bool = False, enrich_now: bool = False) -> tuple[list[str], dict[str, Any]]:
    """Apply the /task contract to an agent's create and return dropped fields
    and the operator's resolved braces.

    A house actor (the board) passes untouched. The operator's message
    decides the column and the lane: ``#task`` → the `agent` column,
    ``#now`` → `doing`, ``#now-todo`` and the rest → that column, with the
    lane named in braces or #now's own. A #now task's text is the
    operator's message itself: the agent sends the title, tags and status.
    """
    agent = identity_of(body)
    if agent in _HOUSE_ACTORS:
        return [], dict(NO_BRACES)
    command, named, column, message, said_turn = said
    quote_spans = _turn_quote_spans(store, agent, said_turn, message) if message else ()
    if now_written and not enrich_now:
        # The #now card is on the board (the agent's or the server's): what
        # the agent writes after it, while that message is still the latest,
        # are ordinary #task cards (the findings of the work), in `agent`.
        # The #task beside it keeps its own braces (#now {ui} x and #task {wt} y).
        braces = task_braces(store, agent, message, "task", quote_spans=quote_spans)
        command, named, column, message = "", "", "agent", ""
    else:
        braces = task_braces(store, agent, message, quote_spans=quote_spans) if command else dict(NO_BRACES)
    # Each refusal of the braces, one reason each (hookshared.resolve_braces):
    # the server answers with ``reasons``; the joined ``refusal`` is the hook's.
    why = Reasons()
    for line in braces["reasons"]:
        why.add(line, status=403, code="braces")
    why.raise_if_any()
    destination = braces["project"] or braces.get("lane_project")
    if destination and str(body.get("project") or "").strip() != destination:
        reason = (f"the operator named {destination} in braces" if braces["project"]
                  else f"the operator's lane was resolved in {destination}")
        raise HTTPException(status_code=403, detail=(
            f"{reason}: this task goes to {destination}, "
            f"not {str(body.get('project') or '').strip() or '(none)'} — "
            + mcp_args.send_project(destination)))
    named = braces["lane"]
    _check_level(store, agent, body, braces["project"])
    from .sessions import task_command_legacy_column, task_command_priority

    cmd_priority = task_command_priority(message, quote_spans=quote_spans) if command else ""
    legacy_col = task_command_legacy_column(message, quote_spans=quote_spans) if command == "now" else ""
    # The rest are named together: the status, the text, the
    # lane, the title, the tags.
    why = Reasons()
    status = str(body.get("status") or "").strip() or (column if command == "now" else "agent")
    if command == "now" and legacy_col and status == legacy_col:
        status = column
    if command == "now" and status != column:
        why.add(
            f"the operator's #now puts this task in `{column}`",
            f"send status \"{column}\", not {status!r}", code="status", field="status",
        )
    if command == "now":
        if str(body.get("description") or "").strip():
            why.add(
                ("the operator's #now already has its card and keeps the operator's message"
                 if enrich_now else "a #now task's text is the operator's message, kept as it was written"),
                f"send the title, tags and status \"{column}\", no description; the server writes the message in as the text",
                code="own_card", field="description",
            )
        body["description"] = message
    if status != "agent" and command != "now":
        from .sessions import chat_path
        if not now_written and not said_turn and chat_path(store, agent) is None:
            why.add_pair(_not_captured(agent, status), code="not_captured", field="status")
        else:
            why.add_pair((
                "an agent creates tasks only in the `agent` column",
                f"send status \"agent\" (or none), not {status!r}; the operator "
                "classifies the card from there"
                # The reason the message gave none: its #now has its card
                # already, or it has no #now at all.
                + (" (the #now in the operator's latest message already has its card; "
                   "a task written after it is an agent card)" if now_written
                   else "" if command else " (#now in the operator's message starts a task in `doing`)"),
            ), code="status", field="status")
    body["status"] = status
    project = str(body.get("project") or "")
    lane = lane_for(store, project, command, named)
    kind = ""
    dropped: set[str] = set()
    given: dict[str, str] = {}
    for key in ("lane", "assignee"):
        value = body.pop(key, None)
        if value is None or value == "":
            continue
        if not isinstance(value, str):
            why.add(f"{key} is text", code="shape", field=key)
        elif value.strip():
            given[key] = value.strip()
    if command == "now" or named or braces.get("ask"):
        dropped.update(given)
    elif given:
        if len({hookshared.fold_lane(value) for value in given.values()}) > 1:
            why.add("lane and assignee name different lanes", "send one lane name", code="lane", field="lane")
        else:
            key, own = next(iter(given.items()))
            on_board = board_lanes(store, project, for_write=True)
            exact = next((name for name in on_board if hookshared.fold_lane(name) == hookshared.fold_lane(own)), "")
            if len(own) > 80 or not own.isprintable():
                why.add("a lane name is at most 80 characters on one line", code="length", field=key)
            elif matches := [] if exact else hookshared.lane_matches(own, list(on_board)):
                why.add(f"the lane {own!r} is not on the board", "did you mean " + ", ".join(matches) + "?",
                        code="lane", field=key)
            else:
                lane = exact or own
                kind = on_board.get(exact, "agent")
    if lane:
        body["lane"] = body["assignee"] = lane
    if command == "now":
        raw_prio = body.pop("priority", None)
        if raw_prio not in (None, ""):
            norm_sent = taskreview.PRIORITY_INPUT_MAP.get(str(raw_prio).strip().lower(), "") if isinstance(raw_prio, str) else ""
            if not cmd_priority or norm_sent != cmd_priority:
                dropped.add("priority")
        if cmd_priority:
            body["priority"] = cmd_priority
    else:
        raw_prio = body.get("priority")
        if raw_prio in (None, ""):
            body["priority"] = cmd_priority or "p2"
        elif not isinstance(raw_prio, str):
            why.add("priority is text, not a list or an object", code="shape", field="priority")
        else:
            mapped_prio = taskreview.PRIORITY_INPUT_MAP.get(raw_prio.strip().lower())
            if mapped_prio is None:
                why.add(
                    f"task.priority={raw_prio!r} is outside vocabulary — allowed: p1, p2, p3",
                    code="vocabulary",
                    field="priority",
                )
            else:
                body["priority"] = mapped_prio
    if command == "now" and body.pop("part_of", None):
        dropped.add("part_of")      # The operator's card: they put it under another.
    if command == "now" and column == "doing":
        body["today_on"] = date.today().isoformat()
    title = str(body.get("title") or "").strip()
    if not title:
        why.add("an agent task needs a title", code="empty", field="title")
    elif len(title) > AGENT_TITLE_MAX:
        why.add(f"an agent task title is at most {AGENT_TITLE_MAX} characters ({len(title)} sent)",
                code="length", field="title")
    tags = agent_tags(body.get("tags"))
    bad = [t for t in tags if t not in AGENT_TAGS]
    if bad:
        why.add("unknown tag(s) " + ", ".join(bad) + " — "
                + f"1–{AGENT_TAGS_MAX} of: " + ", ".join(AGENT_TAGS), code="vocabulary", field="tags")
    elif len(tags) > AGENT_TAGS_MAX:
        why.add(f"an agent task carries at most {AGENT_TAGS_MAX} tags ({len(tags)} sent)",
                code="length", field="tags")
    why.raise_if_any()
    body["tags"] = ",".join(tags)
    ignored = sorted(k for k in list(body) if k not in _AGENT_CREATE_FIELDS)
    for k in ignored:
        body.pop(k, None)
    body["origin"] = "human" if command == "now" else "agent"
    if kind == "agent":
        body["lane_kind"] = kind
    if choice := braces.get("lane_choice"):
        body["lane_choice"] = json.dumps(choice, ensure_ascii=False)
    # The gate's own verdict: this write is the card of the #now at that
    # turn. A write after the #now card (now_written) is not.
    return sorted(set(ignored) | dropped), {**braces, NOW_TURN: said_turn if command == "now" else 0}


def _title_from_message(store: ViewStore, body: dict) -> str:
    """With ``title_from: "message"`` and the message in ``title_source``
    (``<agent>#<turn>`` or ``…/reply``): the server's provisional title put
    in ``body``, and the source returned (the flag's chat). '' when not asked."""
    if str(body.get(titlelib.TITLE_FROM_FIELD) or "") != titlelib.TITLE_FROM_MESSAGE:
        return ""
    source = str(body.get(titlelib.TITLE_SOURCE_FIELD) or "").strip()
    parsed = hookshared.parse_target(source)
    if parsed is None:
        raise HTTPException(status_code=422, detail=(
            "title_source names the message: <agent_id>#<turn>, or <agent_id>#<turn>/reply for the agent's reply"))
    from .pinlib import _Chats, message_text  # reads the chats; imported here, it imports much
    agent, turn, side = parsed
    text = message_text(_Chats(store), agent, turn, side)[0]
    title = (titlelib.provisional_title(text)
             or titlelib.provisional_title(str(body.get("description") or ""))
             or str(body.get("title") or "").strip())
    if title:
        body["title"] = title
    return hookshared.mark_target(agent, turn, side)


def _create_history(store: ViewStore, body: dict, said: tuple[str, str, str, str, int],
                    braces: dict[str, Any]) -> list[tuple[str, str, str, str]]:
    actor = identity_of(body)
    events = []
    if thinklib.marked(body):
        events.append((_DEFAULT_ACTOR, "think", "", "set with #think in the chat"))
    if actor not in _HOUSE_ACTORS:
        from . import memberships
        view = memberships.agent_view(store, actor, for_write=True)
        made_in = str(body.get("project") or "")
        if view is not None and view.home and made_in and made_in != view.home:
            events.append((actor, "created_in", "", f"{made_in} (home {view.home})"))
    if ask := braces.get("ask"):
        events.append((_DEFAULT_ACTOR, "note", "", unclear_lane_note(ask)))
    if said[0] == "task" and hookshared.DUE_TAG_RE.search(
        hookshared.command_text(said[3], quote_spans=_turn_quote_spans(store, actor, said[4], said[3]))
    ):
        events.append((actor, "created_with_due", "", f"{actor}#{said[4]}"))
    if said[0] == "now":
        # Complete the other events before publishing the #now turn receipt.
        # The receipt makes the next agent create an ordinary task.
        column = said[2]
        verb, tag = ("started", "#now") if column == "doing" else ("filed", f"#now-{column}")
        now_turn = as_int(braces.get(NOW_TURN))
        where = f"{actor}#{now_turn}; " if now_turn and now_turn == said[4] else ""
        events.append((_DEFAULT_ACTOR, verb, "", f"in the chat, with {tag} ({where}written by {actor})"))
    return events


def _legacy_now_matches(task: dict, body: dict) -> bool:
    if str(body.get("description") or "").strip():
        return False
    try:
        tags = ",".join(agent_tags(body.get("tags")))
    except HTTPException:
        return False
    if not body.get("title") or not body.get("project") or tags != task.get("tags"):
        return False
    # The gate used to keep only the accepted row, including its resolved lane.
    # Anything the row cannot identify is an independent create.
    return all(key in task and value == task[key] for key, value in body.items()
               if key not in ("tags", "description") and not (key == "status" and not value))


def _unfinished_now(store: ViewStore, attempt: CreateAttempt, body: dict) -> tuple[dict | None, bool]:
    """Find an accepted row still owed its history, or a pre-row attempt."""
    task_id = attempt.target
    task = read_task_row(store.data_root, task_id)
    if task is None:
        if not attempt.matches():
            return None, False
        # A successful deletion moves the row and its history together.
        from .project_admin import TRASH_DIR
        deleted = (store.data_root / TRASH_DIR / "tasks").glob(f"{task_id}-*")
        return None, not any(deleted)
    plan = task.get(CREATE_FOLLOWUPS_COLUMN)
    followups = json.loads(plan) if plan else {}
    if "now_payload" in followups:
        if followups["now_payload"] != attempt.payload:
            return None, False
    elif not task.get("tags"):
        return None, attempt.matches()  # A fallback may have filed a provisional card.
    elif not _legacy_now_matches(task, body):
        return None, False
    events = followups.get("events")
    if not events or events[-1][1] not in ("started", "filed"):
        return None, False
    actor, field, old, new = events[-1]
    receipt = {"task_id": task_id, "timestamp": followups["timestamp"], "actor": actor,
               "field": field, "old_value": old, "new_value": new}
    # The final receipt and the events before it land in the same atomic batch.
    # A torn row or a lagging view cannot make the accepted create complete.
    complete = any(all(row.get(k) == v for k, v in receipt.items())
                   for row in read_rows_for_write(store.data_root / "task_events.csv"))
    return (None if complete else task), False


def create_task(store: ViewStore, body: dict, *, text_max: int | None = DESCRIPTION_MAX,
                chosen: bool = False, operator_braces: dict[str, Any] | None = None,
                fallback_id: str = "") -> dict:
    """One task, as POST /api/tasks makes it — the operator's board, an
    agent through the /task gate, the server's own #now card (nowlib). The
    answer is create_answer's: ``existing`` true when the same task was
    already there (the route then answers 200, not 201).

    ``chosen``: a next task the operator chose by number after #done
    (nextlib). The server built the body (status agent, its tag, no lane),
    so the gate is not asked: it reads the operator's latest message as a
    command, and a later #now or #task {lane} there would move the card."""
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="body must be a JSON object")
    if any(k in body for k in ("l2", "l3", "l4")):
        raise HTTPException(
            status_code=422,
            detail="a task holds title and description — send its text as description",
        )
    # A task the operator made from one message of a chat (the terminal's
    # message menu): the server titles it, and the title waits for that
    # chat's agent (titlelib). Only the operator's create asks for it; an
    # agent's gate names the fields back as ignored.
    title_wait = ""
    if identity_of(body) in _HOUSE_ACTORS:
        title_wait = _title_from_message(store, body)
        body.pop(titlelib.TITLE_FROM_FIELD, None)
        body.pop(titlelib.TITLE_SOURCE_FIELD, None)
    if {"easy", "easy_at", "easy_by", "easy_taken_at", "easy_taken_by", "easy_seen_commands", "easy_last_capture"} & body.keys():
        raise HTTPException(status_code=422, detail="the operator sets #easy on the task after creation")
    if "sudo_transaction" in body:
        raise HTTPException(status_code=422, detail="the server records #sudo transactions")
    if DONE_MOVE_COLUMN in body:
        raise HTTPException(status_code=422, detail="the server records #done moves")
    if CREATE_FOLLOWUPS_COLUMN in body:
        raise HTTPException(status_code=422, detail="the server records task creation follow-ups")
    if "lane_kind" in body or "lane_choice" in body:
        raise HTTPException(status_code=422, detail="the server sets lane_kind and lane_choice")
    from . import nowlib

    from .sessions import task_command_legacy_column

    agent = identity_of(body)
    request = writekeys.key(body, agent)
    automatic = bool(request) and body.get(writekeys.AUTOMATIC) is True
    request_payload = entry_fingerprint(body) if request else ""
    attention = body.pop("human_attention", None)
    if attention not in (None, *taskreview.HUMAN_ATTENTION_ORDER):
        raise HTTPException(status_code=422, detail="human_attention is internal, may_need or critical")
    agent_create = agent not in _HOUSE_ACTORS and not chosen
    requested = str(body.get("status") or "").strip()
    said, previous = (_operator_turns(store, agent, look_back=requested != "agent") if agent_create
                      else (_NO_COMMAND, None))
    guard = taskreview.acquire_task_domain_lock(store.data_root) if operator_braces is not None else taskreview.task_write_guard(store)
    with guard, (nowlib.card_writes if said[0] == "now" or previous else nullcontext()):
        taskreview.resume_task_ops(store)
        attempt = None
        pre_row = False
        candidate = previous or said
        cand_spans = _turn_quote_spans(store, agent, candidate[4], candidate[3]) if candidate[0] == "now" else ()
        cand_legacy = task_command_legacy_column(candidate[3], quote_spans=cand_spans) if candidate[0] == "now" else ""
        if candidate[0] == "now" and (not requested or _names_now_column(requested, candidate[2], cand_legacy)):
            target = nowlib.task_id_for(agent, candidate[4])
            attempt = nowlib.create_attempt(store, agent, target, body)
            row, pre_row = _unfinished_now(store, attempt, body)
            if row is not None:
                result = _replay_create(store, row, now_message=candidate[3])
                attempt.finish()
                return result
            if previous and (_names_now_column(requested, candidate[2], cand_legacy) or pre_row):
                said = previous
        result = _write_task(store, body, text_max, chosen, operator_braces, fallback_id, title_wait,
                             said, requested, attempt, pre_row, request, automatic, request_payload)
        if attempt and result["metadata"]["id"] == attempt.target:
            attempt.finish()
    if attention:
        # After the card, under a key of its own: a retry of the create finds the card and finishes this.
        made = result["metadata"]["id"]
        taskreview.assess_task(store, made, {
            "agent_id": agent, "request_id": "create:" + made, "human_attention": attention,
            "comment": "Set when the task was made"})
    return result


def _names_now_column(requested: str, column: str, legacy: str) -> bool:
    """The create names the column the operator's #now gave, or the old name the operator typed for it.

    Only a name that was sent counts. A plain #now and a #now-todo have no
    old name, and a create that sends no status has none either: two empty
    strings are not a match (a finding written beside a #now is its own card).
    """
    return bool(requested) and requested in (column, legacy or column)


def _find_create_request(store: ViewStore, key: str, payload: str) -> dict[str, str] | None:
    for row in read_rows_for_write(store.data_root / ENTITIES["task"].csv):
        if not row.get(CREATE_FOLLOWUPS_COLUMN):
            continue
        plan = json.loads(row[CREATE_FOLLOWUPS_COLUMN])
        recorded = plan.get("requests", {}).get(key)
        if recorded is not None:
            if recorded != payload:
                raise writekeys.conflict()
            return row
    return None


def _remember_create_request(store: ViewStore, task_id: str, request: str, payload: str) -> None:
    ent = ENTITIES["task"]

    def remember(rows: list[dict[str, str]]) -> bool:
        row = next((item for item in rows if item.get("id") == task_id), None)
        if row is None:
            return False
        plan = json.loads(row.get(CREATE_FOLLOWUPS_COLUMN) or "{}")
        plan.setdefault("requests", {})[request] = payload
        row[CREATE_FOLLOWUPS_COLUMN] = json.dumps(plan, ensure_ascii=False)
        return True

    rewrite_rows(store.data_root / ent.csv, ent.columns, remember)


def _complete_create_followups(store: ViewStore, meta: dict, task_id: str) -> None:
    stored = meta.pop(CREATE_FOLLOWUPS_COLUMN, "")
    if not task_id or not stored:
        return
    plan = json.loads(stored)
    if wait := plan.get("title_wait"):
        titlelib.open_wait(store.data_root, task_id, *wait)
    if history := plan.get("events"):
        append_history(store, [(task_id, *event) for event in history],
                       receipt=(f"create:{task_id}", plan["at_ns"]), timestamp=plan["timestamp"])
        store.rebuild_tasks()


def _replay_create(store: ViewStore, row: dict, *, now_message: str = "") -> dict:
    task_id = row["id"]
    store.rebuild_tasks()
    meta = dict(store.query_one("SELECT * FROM tasks_mutual WHERE id = ?", (task_id,)) or row)
    md_ref = str(meta.get("md_ref") or "")
    fm, turns = task_doc(store, md_ref, meta, task_id, for_write=True)
    if now_message and not turns and md_ref:
        turns = [Turn(1, "", "", now_message)]
        write_task_doc(store, md_ref, fm, turns)
        store.rebuild_tasks()
    _complete_create_followups(store, meta, task_id)
    return create_answer({"metadata": meta, "description": description_of(turns),
                          "turns": [turn.as_dict() for turn in turns], "turns_n": len(turns)}, existing=True)


def _write_task(store: ViewStore, body: dict, text_max: int | None, chosen: bool,
                operator_braces: dict[str, Any] | None, fallback_id: str, title_wait: str,
                said: _CommandTurn, requested: str, attempt: CreateAttempt | None, pre_row: bool,
                request: str, automatic: bool, request_payload: str) -> dict:
    from . import nowlib

    from .sessions import task_command_legacy_column

    agent = identity_of(body)
    agent_create = agent not in _HOUSE_ACTORS and not chosen
    bound = nowlib.existing_card(store, agent, said[4]) if said[0] == "now" else ""
    said_spans = _turn_quote_spans(store, agent, said[4], said[3]) if said[0] else ()
    said_legacy = task_command_legacy_column(said[3], quote_spans=said_spans) if said[0] == "now" else ""
    enrich_now = bool(bound and (_names_now_column(requested, said[2], said_legacy) or pre_row))
    started_now = said[0] == "now"
    # #think beside #now / #task: the card this message makes is the
    # operator's to think through (thinklib). Not a card written after the
    # #now one already has its card: that one is the agent's finding.
    think = (
        bool(said[0])
        and thinklib.wants_mark(hookshared.command_text(said[3], quote_spans=said_spans))
        and not bound
    )
    # Keep another agent from choosing a near-duplicate between the lane
    # check and the ledger append.
    with _LANE_CREATE:
        if request and (prior := _find_create_request(store, request, request_payload)):
            return _replay_create(store, prior)
        if "part_of" in body:
            body["part_of"] = taskteam.check_parent(read_rows_for_write(store.data_root / ENTITIES["task"].csv), "", body["part_of"])
        ignored, braces = ([], dict(NO_BRACES)) if chosen else gate_agent_create(
            body, store, said, now_written=bool(bound), enrich_now=enrich_now,
        )
        if operator_braces is not None:
            braces = operator_braces
            if choice := braces.get("lane_choice"):
                body["lane_choice"] = json.dumps(choice, ensure_ascii=False)
        elif not agent_create:
            raw_lane = body.get("lane") or body.get("assignee")
            if isinstance(raw_lane, str) and raw_lane:
                lane = hookshared.task_lane_name(body)
                if not lane:
                    body["lane"] = body["assignee"] = ""
                else:
                    kinds = board_lanes(store, str(body.get("project") or ""), for_write=True)
                    if any(hookshared.fold_lane(name) == hookshared.fold_lane(lane) and kind == "agent"
                           for name, kind in kinds.items()):
                        body["lane_kind"] = "agent"
        ask = braces.get("ask", "")
        if think:
            body.update(thinklib.mark_fields())
        if len(str(body.get("title") or "")) > TITLE_MAX:
            raise HTTPException(status_code=422, detail=f"title is at most {TITLE_MAX} characters")
        description = str(body.pop("description", "") or "").strip()
        # A #now card's text is the operator's message, put in by the gate: it is
        # kept whole, as the server's own card keeps it (nowlib._write_card).
        if text_max is not None and not started_now and len(description) > text_max:
            raise HTTPException(status_code=422, detail=f"description is at most {text_max} characters")
        now_turn = as_int(braces.get(NOW_TURN))
        fixed_id = fallback_id or (nowlib.task_id_for(agent, now_turn) if now_turn else "")
        if now_turn and attempt:
            attempt.start()
        if enrich_now:
            out = _enrich_now(store, bound, agent, body, description, request=request, payload=request_payload)
        else:
            events = _create_history(store, body, said, braces)
            if title_wait or events or request:
                # Persist the plan with the accepted row. A repost uses the
                # plan already on disk, even if it would compute other events.
                body[CREATE_FOLLOWUPS_COLUMN] = json.dumps({
                    "at_ns": time.time_ns(), "timestamp": history_timestamp(), "events": events,
                    "title_wait": [str(body.get("project") or ""), title_wait, str(body.get("title") or "")] if title_wait else [],
                    **({"requests": {request: request_payload}} if request else {}),
                    **({"now_payload": attempt.payload} if now_turn and attempt else {}),
                }, ensure_ascii=False)
            out = create_entity(store, ENTITIES["task"], body, seed_extra=description, fixed_id=fixed_id,
                                request_payload=request_payload)
            if now_turn and out.get("existing"):
                out = _enrich_now(store, fixed_id, agent, body, description, request=request, payload=request_payload)
            elif automatic and out.get("existing"):
                _remember_create_request(store, out["metadata"]["id"], request, request_payload)
    meta = dict(out.get("metadata") or {})
    task_id = str(meta.get("id") or "")
    promotion = str(braces.get("promote_lane") or "")
    promotion_project = str(braces.get("lane_project") or "")
    lane_promoted = bool(task_id and promotion and promotion_project
                         and meta.get("project") == promotion_project and meta.get("lane") == promotion)
    if lane_promoted:
        promote_lane(store, promotion_project, promotion)
    md_ref = str(meta.get("md_ref") or "")
    fm, turns = task_doc(store, md_ref, meta, task_id, for_write=bool(out.get("existing")))
    if description and not turns and md_ref:
        turns = [Turn(1, "", "", description)]
        write_task_doc(store, md_ref, fm, turns)
        store.rebuild_tasks()
    _complete_create_followups(store, meta, task_id)
    result = {
        "metadata": meta,
        "description": description_of(turns),
        "turns": [t.as_dict() for t in turns],
        "turns_n": len(turns),
    }
    if ignored:
        result["ignored"] = ignored
    question = braces.get("project_ask") or (ask if not braces.get("lane_choice") else "")
    if question:
        result["ask"] = f"ask the operator in one line: {question}"
    if choice := hookshared.parse_lane_choice(meta.get("lane_choice")):
        result["lane_notice"] = hookshared.lane_choice_notice(choice)
    if lane_promoted:
        result["lane_notice"] = f"Lane „{promotion}“ moved from agents to the board."
    return create_answer(result, existing=bool(out.get("existing")),
                         warnings=out.get("warnings"))


def _enrich_now(store: ViewStore, task_id: str, agent: str, body: dict, message: str, *,
                request: str = "", payload: str = "") -> dict:
    """Fill a provisional card's title and tags without replaying its create."""
    from .nowlib import title_of

    ent = ENTITIES["task"]
    changes: list[tuple[str, str, str]] = []
    found: dict[str, str] = {}

    def fill(rows: list[dict[str, str]]) -> bool:
        for row in rows:
            if row.get("id") != task_id:
                continue
            if row.get("agent_id") not in ("", agent) or row.get("project") != body.get("project"):
                raise HTTPException(status_code=409, detail="the #now card's ownership or project changed")
            plan = json.loads(row.get(CREATE_FOLLOWUPS_COLUMN) or "{}")
            if not (row.get("tags") or plan.get("filled") or plan.get("now_payload")):
                # Preserve a title already edited on the board and any other
                # changes made since the fallback created this card.
                fields = ("title", "tags") if row.get("title") == title_of(message) else ("tags",)
                for field in fields:
                    value = str(body[field])
                    before = row.get(field) or ""
                    if before != value:
                        row[field] = value
                        changes.append((field, before, value))
                plan["filled"] = True       # Tags may be left out, so they do not tell.
                row[CREATE_FOLLOWUPS_COLUMN] = json.dumps(plan, ensure_ascii=False)
            elif any(row.get(field) != body[field] for field in ("title", "tags")):
                refuse_agent(
                    f"the #now in the operator's latest message already has its card {task_id}",
                    f"edit it with task {{op: \"update\", id: \"{task_id}\"}}, or send status \"agent\" for a finding",
                )
            if request:
                plan.setdefault("requests", {})[request] = payload
                row[CREATE_FOLLOWUPS_COLUMN] = json.dumps(plan, ensure_ascii=False)
            found.update(row)
            return True
        return False

    rewrite_rows(store.data_root / ent.csv, ent.columns, fill)
    if not found:
        raise not_found("task", task_id)
    if changes:
        _append_events(store, task_id, agent, changes)
    if changes or request:
        store.rebuild_tasks()
    metadata = store.query_one("SELECT * FROM tasks_mutual WHERE id = ?", (task_id,)) or found
    return create_answer({"metadata": metadata}, existing=True)


# ---------------------------------------------------------------------------
# The move (level 3)
# ---------------------------------------------------------------------------

MOVE_LEVEL = 3


def require_current_projects(row: dict[str, str], expected: tuple[str, str] | None) -> None:
    """Check the home and membership shown when a project edit began."""
    if expected is None:
        return
    expected_home, expected_projects = expected
    home = row.get("project") or ""
    current_projects = set(project_codes([home, row.get("projects") or ""]))
    if home != expected_home or current_projects != set(project_codes([expected_home, expected_projects])):
        raise HTTPException(status_code=409, detail="The task's projects changed while this window was open. Reopen the task and try again.")


def move_task(
    store: ViewStore, task_id: str, to: str, actor: str, *,
    projects: str | None = None, projects_from: tuple[str, str] | None = None,
) -> dict:
    """Move a task to project ``to``, keeping its id. The operator, or an
    agent at level 3 that is a member of both projects. ``project`` becomes
    ``to`` and ``projects`` loses the old one, so the card leaves its board;
    the operator can supply the whole new list with ``projects``; the column and ``md_ref`` stay; the lane stays when a live card in ``to``
    carries it, else it is cleared; a topic of the old project and a stack
    in it are let go. The history says «moved from A to B, by …». Refused with
    every reason at once, writing nothing, the most general first: no such
    task or project (alone); an agent below level 3 or not in ``to`` (no
    access: alone); a done or archived task, the same project and, for an
    agent, the operator's think mark."""
    from . import memberships
    from .entitylib import task_membership
    from .entities import ENTITIES
    from .entrypointlib import TOPICS_FILE, entry_of, topics_by_task
    from .entities import TASK_TOPIC_COLUMNS

    to = str(to or "").strip()
    if not to:
        raise HTTPException(status_code=422, detail="to names the project the task moves to")
    # Every reason at once, all before any write. A missing
    # task or project is the only reason; no access (the source by the gate,
    # then the level and ``to``) ends the answer, naming nothing about the
    # task; then a closed task, the same project and, for an agent, the
    # operator's think mark, together.
    row = store.query_one("SELECT * FROM tasks_mutual WHERE id = ?", (task_id,))
    if row is None:
        raise not_found("task", task_id)
    old = str(row.get("project") or "")
    known_projects = memberships.existing_codes(store.data_root)
    if to not in known_projects:
        raise HTTPException(status_code=404, detail=f"no project «{to}»")
    why = Reasons()
    if actor not in _HOUSE_ACTORS:
        view = memberships.agent_view(store, actor, for_write=True)
        if view is None:
            raise HTTPException(status_code=403, detail=memberships.UNINDEXED.format(agent=actor))
        if view.level < MOVE_LEVEL:
            why.add(f"agent {actor} may not move tasks (level {view.level}); the operator raises it to "
                    f"level {MOVE_LEVEL} on the agent card", status=403, code="level")
        ok, line = memberships.may_write(store, actor, to, for_write=True)
        if not ok:
            why.add(line, status=403, code="not_member", field="to")
        why.raise_if_any()
    if str(row.get("archived_at") or "").strip() or is_done(str(row.get("status") or "")):
        why.add(f"{task_id} is done or archived: a closed task is not moved", status=409, code="closed")
    if to == old:
        why.add(f"{task_id} is in {to} already", status=409, code="same_project", field="to")
    # A task the operator thinks through is not moved by an agent. The
    # operator's move keeps the mark (it is in the task's columns).
    why.add_pair(thinklib.reason(store, task_id, actor, "moving it to another project"),
                 status=AGENT_REFUSED, code="think")
    why.raise_if_any()
    if projects is not None:
        selected = project_codes(projects)
        if to not in selected:
            raise HTTPException(status_code=422, detail=f"projects must include the new home project «{to}»")
        unknown = [code for code in selected if code not in known_projects]
        if unknown:
            raise HTTPException(status_code=422, detail="Unknown projects: " + ", ".join(unknown))
        projects = task_membership(to, selected)
    lane = hookshared.task_lane_name(row)
    kept_lane = ""
    ep_id = topics_by_task(store).get(task_id) or ""
    topic = entry_of(store, ep_id) if ep_id else None
    drop_topic = topic is not None and str(topic.get("project") or "") != to
    stack = sprint = ""
    from .entities import (MILESTONE_TASK_COLUMNS, STORY_IMAGE_COLUMNS, STORY_REQUEST_COLUMNS,
                           TASK_EVIDENCE_COLUMNS, TASK_NOTE_COLUMNS)
    milestones: list[str] = []
    deferred: list = []
    moved_projects = ""
    prior_projects = ""
    ent = ENTITIES["task"]

    def mutate(rows: list[dict[str, str]]) -> bool:
        nonlocal lane, kept_lane, moved_projects, prior_projects, stack, sprint
        target = next((r for r in rows if r.get("id") == task_id), None)
        if target is None or str(target.get("project") or "") != old:
            raise HTTPException(status_code=409, detail=f"{task_id} changed while moving; nothing was written")
        if str(target.get("archived_at") or "").strip() or is_done(str(target.get("status") or "")):
            raise HTTPException(status_code=409, detail=f"{task_id} is done or archived: a closed task is not moved")
        if actor not in _HOUSE_ACTORS and (refusal := thinklib.marked_reason(task_id, target, "moving it to another project")):
            refuse_agent(*refusal)
        require_current_projects(target, projects_from)
        prior_projects = str(target.get("projects") or old)
        moved_projects = projects or task_membership(to, [code for code in project_codes(prior_projects) if code != old])
        lane = hookshared.task_lane_name(target)
        saved = hookshared.saved_board_lanes(store.data_root, to)
        destination = hookshared.board_lanes(rows, to, saved)
        kept_lane = next((name for name in destination if hookshared.fold_lane(name) == hookshared.fold_lane(lane)), "")
        target["project"] = to
        target["projects"] = moved_projects
        target["lane"] = target["assignee"] = kept_lane
        target["lane_kind"] = "agent" if destination.get(kept_lane) == "agent" else ""
        target["lane_choice"] = ""
        stack = str(target.get("stack_id") or "").strip()
        sprint = str(target.get("sprint_id") or "").strip()
        if sprint:
            # A sprint that plans the target project too keeps the task.
            planned = next((r for r in read_rows(store.data_root / ENTITIES["sprint"].csv)
                            if r.get("id") == sprint), None)
            if planned is not None and to in project_codes(planned.get("projects")):
                sprint = ""
        if stack:
            # The stack stays in A: the card leaves it as a card leaving its
            # column does, so the next one there becomes its head.
            after_status_change(store, rows, target, str(target.get("status") or ""), [], deferred)
            target["stack_id"] = ""
        if sprint:
            target["sprint_id"] = ""
        return True

    with taskreview.task_write_guard(store):
        taskreview.resume_task_ops(store, task_id)
        rewrite_rows(store.data_root / ent.csv, ent.columns, mutate)
        for ev_task, ev_actor, ev_changes in deferred:
            _append_events(store, ev_task, ev_actor, ev_changes)
        # Its notes, evidence, story requests and story images go with it (a
        # later delete of A sweeps every row filed under A); a milestone is A's
        # plan and lets it go.
        for name, columns in (("task_notes.csv", TASK_NOTE_COLUMNS), ("task_evidence.csv", TASK_EVIDENCE_COLUMNS),
                              ("story_requests.csv", STORY_REQUEST_COLUMNS), ("story_images.csv", STORY_IMAGE_COLUMNS)):
            def follow(rs: list[dict[str, str]]) -> bool:
                hit = [r for r in rs if r.get("task_id") == task_id and r.get("project") != to]
                for r in hit:
                    r["project"] = to
                return bool(hit)
            if (store.data_root / name).exists():
                rewrite_rows(store.data_root / name, columns, follow)
        def drop_milestones(rows: list[dict[str, str]]) -> bool:
            kept = []
            for link in rows:
                if link.get("task_id") == task_id:
                    milestones.append(str(link.get("milestone_id") or ""))
                else:
                    kept.append(link)
            if not milestones:
                return False
            rows[:] = kept
            return True

        rewrite_rows(store.data_root / "milestone_tasks.csv", MILESTONE_TASK_COLUMNS, drop_milestones)
        if drop_topic:
            rewrite_rows(store.data_root / TOPICS_FILE, TASK_TOPIC_COLUMNS,
                         lambda rs: bool([rs.remove(r) for r in list(rs) if r.get("task_id") == task_id]))
        by = actor if actor not in _HOUSE_ACTORS else "the operator"
        _append_events(store, task_id, actor or _DEFAULT_ACTOR, [
            ("project", old, to),
            ("moved", "", f"from {old} to {to}, by {by}"),
        ] + ([("projects", prior_projects, moved_projects)] if projects is not None and prior_projects != moved_projects else [])
          + ([("lane", lane, "")] if lane and not kept_lane else [])
          + ([("stack_id", stack, "")] if stack else [])
          + ([("sprint_id", sprint, "")] if sprint else [])
          + [("milestone", m, "") for m in milestones])
        store.rebuild_tasks()
    said = [f"{task_id} → {to}" + (f" · lane {kept_lane}" if kept_lane else "")]
    if lane and not kept_lane:
        said.append(f"its lane {lane} is not on {to}'s board: cleared")
    if drop_topic:
        said.append(f"its topic {ep_id} is {old}'s: let go")
    if stack:
        said.append(f"its stack {stack} stays in {old}: let go")
    if sprint:
        said.append(f"its sprint {sprint} is {old}'s: let go")
    if milestones:
        said.append(f"its milestone{'s' if len(milestones) > 1 else ''} {', '.join(milestones)} "
                    f"{'are' if len(milestones) > 1 else 'is'} {old}'s: let go")
    said.append("its notes, evidence and story go with it")
    return {"task_id": task_id, "from": old, "to": to, "lane": kept_lane, "projects": moved_projects,
            "lane_cleared": bool(lane and not kept_lane), "topic_dropped": drop_topic,
            "stack_dropped": bool(stack), "sprint_dropped": bool(sprint), "milestones_dropped": milestones,
            "where": said[0], "said": "; ".join(said)}
