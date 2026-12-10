"""Per-day health totals reported by terminal windows, beside the other timer files."""

from datetime import date
import json
from typing import TYPE_CHECKING

from .file_safety import atomic_write

if TYPE_CHECKING:
    from .timeauto import AutoTimer

FILE = "health-days.json"
COUNTERS = ("green_min", "yellow_min", "red_min", "longest_min", "stretch_min", "stretches", "breaks", "break_min")
BREAK_FIELDS = ("breaks", "break_min")
DAY_BREAKS_VERSION = 2
ACTIONS = ("stretch", "water", "eat", "far", "walk")


def _counter(value: object) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("health counters must be non-negative whole numbers")
    return value


def _public_day(row: dict) -> dict:
    return {k: v for k, v in row.items() if k != "action_events"}


def _event_ids(raw: object, acts: dict[str, int]) -> dict[str, list[str]]:
    if raw is None:
        return {}
    if not isinstance(raw, dict) or raw.keys() - set(ACTIONS):
        raise ValueError("action_events must hold event id lists by health action")
    parsed: dict[str, list[str]] = {}
    for action, ids in raw.items():
        if not isinstance(ids, list) or any(
            type(item) is not str or not item.strip() or len(item) > 128 for item in ids
        ):
            raise ValueError("action_events ids must be non-empty strings")
        unique = list(dict.fromkeys(ids))
        if len(unique) != len(ids):
            raise ValueError("action_events ids must be unique within one report")
        if unique:
            parsed[action] = unique
    for action, unique in parsed.items():
        if acts.get(action, 0) < len(unique):
            raise ValueError("actions counts cannot be smaller than action_events")
    return parsed


def read(timer: "AutoTimer", days: int) -> dict:
    with timer._lock:
        history = timer._read(FILE)
        return {"days": [_public_day(history[key]) for key in sorted(history)[-days:]]}


def record(timer: "AutoTimer", body: dict) -> dict:
    key = body.get("date")
    if not isinstance(key, str) or date.fromisoformat(key).isoformat() != key:
        raise ValueError("date must be YYYY-MM-DD")
    if body.keys() - {"breaks_version", "action_events"} != {"date", "actions", *COUNTERS}:
        raise ValueError("a complete health day is required")
    version = _counter(body.get("breaks_version", 1))
    if version not in (1, DAY_BREAKS_VERSION):
        raise ValueError("unsupported breaks_version")
    counts = {field: _counter(body[field]) for field in COUNTERS}
    actions = body["actions"]
    if not isinstance(actions, dict) or actions.keys() - set(ACTIONS):
        raise ValueError("actions must hold counts by health action")
    acts = {action: _counter(count) for action, count in actions.items()}
    events = _event_ids(body.get("action_events"), acts)
    with timer._lock:
        history = timer._read(FILE)
        prev = history.get(key, {})
        prev_actions = prev.get("actions", {})
        raw_prev_events = prev.get("action_events", {})
        prev_events = (
            {act: list(ids) for act, ids in raw_prev_events.items() if isinstance(ids, list)}
            if isinstance(raw_prev_events, dict)
            else {}
        )
        merged_events: dict[str, list[str]] = {}
        merged_actions: dict[str, int] = {}
        for action in acts.keys() | prev_actions.keys() | events.keys() | prev_events.keys():
            old_ids = prev_events.get(action, ())
            new_ids = events.get(action, ())
            combined = list(dict.fromkeys([*old_ids, *new_ids]))
            if combined:
                merged_events[action] = combined
            prev_base = max(0, prev_actions.get(action, 0) - len(old_ids))
            incoming_base = max(0, acts.get(action, 0) - len(new_ids))
            total = max(prev_base, incoming_base) + len(combined)
            if total > 0 or action in acts or action in prev_actions:
                merged_actions[action] = total
        row = {
            "date": key,
            **{field: max(count, prev.get(field, 0)) for field, count in counts.items()},
            "actions": merged_actions,
            **({"action_events": merged_events} if merged_events else {}),
        }
        # Older windows included overnight idle time. A window still holding
        # the raw day can correct those two counters, even downwards. A late
        # write from an older window must not reintroduce the old sum.
        previous_version = prev.get("breaks_version", 1)
        if version != previous_version:
            source = counts if version > previous_version else prev
            row.update({field: source[field] for field in BREAK_FIELDS})
        if max(version, previous_version) == DAY_BREAKS_VERSION:
            row["breaks_version"] = DAY_BREAKS_VERSION
        if row != prev:
            history[key] = row
            timer.folder.mkdir(parents=True, exist_ok=True)
            atomic_write(timer.folder / FILE, json.dumps(history, sort_keys=True))
        return _public_day(row)
