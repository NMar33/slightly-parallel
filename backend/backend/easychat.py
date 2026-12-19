"""Apply captured Easy commands on the server's filesystem watcher."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable

from .csvio import rewrite_rows
from .date_utils import as_local
from .db import FIXTURES, ViewStore
from .easylib import CLAIM_FIELDS, mark_row
from .entities import ENTITIES
from .nowlib import since_stamp

STATE = "easy.json"
SEEN = "easy_seen_commands"
LAST_CAPTURE = "easy_last_capture"
log = logging.getLogger("sp.easy")


def adopt(store: ViewStore, since: str) -> bool:
    tags = store.query(
        "SELECT agent_id, turn, at_ts, marked, tasks, capture_order FROM easy_tags "
        "WHERE at_ts >= ?",
        (since,),
    )
    commands: dict[str, list[tuple[int, str, str, bool]]] = {}
    for tag in tags:
        at = str(tag["at_ts"])
        order = int(tag.get("capture_order") or 0)
        marked = bool(tag["marked"])
        # Older chat files carry only the chat and its original turn number.
        # Derived work sessions may be regrouped and never identify a command.
        identity = f"capture:{order}" if order else f"{tag['agent_id']}/{tag['turn']}/{at}/{int(marked)}"
        command_id = hashlib.sha256(identity.encode()).hexdigest()[:24]
        for task_id in str(tag["tasks"] or "").split(","):
            if task_id:
                commands.setdefault(task_id, []).append((order, at, command_id, marked))
    ent = ENTITIES["task"]
    path = store.data_root / ent.csv
    if not commands:
        return False

    def apply(rows: list[dict[str, str]]) -> bool:
        changed = False
        for row in rows:
            pending = commands.get(row.get("id", ""))
            if pending is None:
                continue
            seen = set((row.get(SEEN) or "").split())
            last = int(row.get(LAST_CAPTURE) or 0)
            before = len(seen)
            pending.sort()
            for order, at, command_id, marked in pending:
                if command_id in seen:
                    continue
                # A rebuild can observe the later chat first. An older
                # stamped command cannot undo its mark.
                if not order or order > last:
                    mark_row(row, marked, at=at)
                    last = max(last, order)
                elif not marked and row.get("easy_taken_by"):
                    # This release cannot undo a newer mark. It can still
                    # invalidate a claim made before that re-mark.
                    remark_at = next((stamp for seq, stamp, _, on in pending if order < seq <= last and on), None)
                    if remark_at is None:
                        # The re-mark's chat can be absent during a rebuild.
                        # Compare again when that capture becomes visible.
                        continue
                    taken, remarked = as_local(row.get("easy_taken_at")), as_local(remark_at)
                    if taken is not None and remarked is not None and taken < remarked:
                        row.update(dict.fromkeys(CLAIM_FIELDS, ""))
                seen.add(command_id)
            if len(seen) != before:
                # The mark and its replay protection share one replacement.
                row[SEEN] = " ".join(sorted(seen))
                row[LAST_CAPTURE] = str(last) if last else ""
                changed = True
        return changed

    from . import taskreview

    # Restore takes the same source-files lock while replacing the ledger.
    with taskreview.acquire_task_domain_lock(store.data_root), store.source_files_lock:
        taskreview.resume_task_ops(store)
        return path.is_file() and rewrite_rows(path, ent.columns, apply)


def after_watch(
    store: ViewStore,
    *,
    write_gate: Callable[..., str] | None = None,
) -> Callable[..., str | None] | None:
    """Build the views and apply new operator commands outside HTTP reads."""
    if store.data_root.resolve() == FIXTURES.resolve():
        return None
    path = store.data_root / STATE
    start = since_stamp(path, "#easy")
    seen: float | None = None

    def sync(*, build: bool = True) -> str | None:
        """``build=False``: the published catalogue is current already (a
        start that loaded it from disk with nothing moved): apply the
        commands it holds without asking for a build first."""
        nonlocal start, seen
        # The watcher's own build: the changes it noted are all there is.
        if build:
            store.rebuild(partial_ok=True)
        if start is None:
            start = since_stamp(path, "#easy")
        stamp = store.stamps.get("chats", 0.0)
        if start is None or seen == stamp:
            return None
        since = start
        adopted = False

        def apply_adopt(_root: object) -> None:
            nonlocal adopted
            adopted = adopt(store, since)

        try:
            if write_gate is None:
                apply_adopt(store.data_root)
            else:
                status = write_gate(apply_adopt, blocking=False, expected_root=store.data_root)
                if status == "busy":
                    return "retry"
                if status == "stopped":
                    return None
            if adopted:
                # adopt rewrites only the task file: its tables publish on
                # their own, without waiting for a chat build (a start's
                # warm build would hold it otherwise).
                store.rebuild_tasks()
        except Exception:  # noqa: BLE001 — retry on the next watcher event
            log.warning("Could not apply captured #easy commands", exc_info=True)
        else:
            seen = stamp
        return None

    return sync
