"""The pending handover on a task and the rows the operator can review."""

from __future__ import annotations

import json
import re
import secrets
from typing import TypeGuard

from .actors import HOUSE_ACTORS, is_agent
from .entities import DONE_STATUSES, is_done


def _sql_values(values: tuple[str, ...]) -> str:
    return ", ".join("'" + value + "'" for value in values)


RETURN_ID_RE = re.compile(r"^rr_[0-9a-f]{32}$")

_STATUS = "LOWER(TRIM(COALESCE(status, '')))"
REVIEW_QUEUE = (
    f"(COALESCE(archived_at, '') = '' AND {_STATUS} NOT IN ({_sql_values(DONE_STATUSES)}) "
    f"AND ({_STATUS} = 'review' OR TRIM(COALESCE(agent_done_by, '')) NOT IN ({_sql_values(HOUSE_ACTORS)})))"
)


def pending_agent(row: dict[str, str]) -> str:
    agent = (row.get("agent_done_by") or "").strip()
    return agent if not row.get("archived_at") and not is_done(row.get("status")) and is_agent(agent) else ""


def can_review(row: dict[str, str]) -> bool:
    return (not row.get("archived_at") and not is_done(row.get("status"))
            and (bool(pending_agent(row)) or (row.get("status") or "").strip().lower() == "review"))


def stamp(row: dict[str, str]) -> dict[str, str]:
    return {key: row.get("agent_done_" + key) or "" for key in ("by", "at", "note")}


STAMP_FIELDS = frozenset(("by", "at", "note", "note_id", "version"))
LEGACY_STAMP_FIELDS = frozenset(("by", "at", "note"))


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


def pending_messages(row: dict[str, str]) -> list[dict[str, str]]:
    return json.loads(row.get("review_outbox") or "[]")


def set_pending_messages(row: dict[str, str], pending: list[dict[str, str]]) -> None:
    row["review_outbox"] = json.dumps(pending, ensure_ascii=False) if pending else ""
