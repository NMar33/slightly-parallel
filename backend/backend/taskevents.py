"""A task's history: one row per changed field, appended to
``task_events.csv``. Every router that changes a task writes it here, the
board's own updates and links, sprints, evidence, marks, the story and
#done alike; the task window's History reads it back."""

from __future__ import annotations

import hashlib
import time
from collections.abc import Iterable, Sequence
from datetime import datetime

from .csvio import append_rows_raw
from .db import ViewStore
from .entities import TASK_EVENT_COLUMNS

#: Who a change is stamped with when the body names nobody: the board.
DEFAULT_ACTOR = "operator"
_STAMP_FORMAT = "%Y-%m-%dT%H:%M:%S"


TaskEvent = tuple[str, str, str, str, str]  # task id, actor, field, old value, new value


def events_for(task_id: str, actor: str, changes: list[tuple[str, str, str]]) -> list[TaskEvent]:
    return [(task_id, actor, field, old, new) for field, old, new in changes]


def append_events(
    store: ViewStore, task_id: str, actor: str, changes: list[tuple[str, str, str]]
) -> None:
    append_history(store, events_for(task_id, actor, changes))


def history_timestamp() -> str:
    return time.strftime(_STAMP_FORMAT)


def append_prepared_history(store: ViewStore, rows: Iterable[Sequence[str]]) -> None:
    """Append command history with IDs already assigned by its transaction."""
    append_rows_raw(store.data_root / "task_events.csv", TASK_EVENT_COLUMNS, rows,
                    unique_by="event_id", replace_receipt=False)


def append_history(
    store: ViewStore, events: list[TaskEvent], *, receipt: tuple[str, int] | None = None,
    timestamp: str | None = None,
) -> None:
    """A replay can supply the original history time together with its receipt."""
    if timestamp is None:
        timestamp = datetime.fromtimestamp(receipt[1] // 10**9).strftime(_STAMP_FORMAT) if receipt else history_timestamp()
    rows = []
    for i, (task_id, actor, field, old_v, new_v) in enumerate(events):
        # Keep the IDs stable when replaying an accepted write. Ordinary
        # changes have a fresh clock so identical edits each keep a row.
        nonce = f"{receipt[0]}:{receipt[1]}" if receipt else str(time.time_ns())
        seed = f"{task_id}{nonce}{i}{actor or DEFAULT_ACTOR}{field}{new_v}".encode()
        event_id = "ev_" + hashlib.sha256(seed).hexdigest()[:10]
        rows.append([event_id, task_id, timestamp, actor or DEFAULT_ACTOR, field, old_v, new_v])
    append_rows_raw(store.data_root / "task_events.csv", TASK_EVENT_COLUMNS, rows,
                    unique_by="event_id" if receipt else "")
