"""Receipts for accepted comments and reports, stored with the write."""

from __future__ import annotations

import hashlib
import json
import time
from typing import NamedTuple

from .taskevents import TaskEvent

WINDOW_NS = 60 * 10**9


class Receipt(NamedTuple):
    at: int
    result: str
    events: list[TaskEvent]
    document_patch: str = ""


def now_ns() -> int:
    return time.time_ns()


def fingerprint(actor: str, *text: str) -> str:
    payload = json.dumps((actor, *text), ensure_ascii=True)
    return hashlib.sha256(payload.encode()).hexdigest()


def recent(stored: str, now: int, *, keep_prefix: str = "") -> dict[str, Receipt]:
    """Load short-lived receipts and retain the explicitly keyed namespace."""
    try:
        receipts = json.loads(stored)
    except ValueError:
        return {}
    if not isinstance(receipts, dict):
        return {}
    result = {}
    for key, value in receipts.items():
        if not isinstance(value, list) or len(value) != 4:
            continue
        at, text, events, patch = value
        if type(at) is not int or not 0 <= at < 2**63:
            continue
        if not (keep_prefix and key.startswith(keep_prefix)) and not 0 <= now - at < WINDOW_NS:
            continue
        if not isinstance(text, str) or not isinstance(patch, str) or not isinstance(events, list):
            continue
        if all(isinstance(event, list) and len(event) == 5 and all(isinstance(v, str) for v in event)
               for event in events):
            result[key] = Receipt(at, text, events, patch)
    return result


def dump(receipts: dict[str, Receipt]) -> str:
    return json.dumps(receipts, ensure_ascii=False, separators=(",", ":"))
