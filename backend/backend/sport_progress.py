"""Exercise progress through a selected local day, in Monday-to-Sunday weeks."""

from __future__ import annotations

from calendar import monthrange
from collections import defaultdict
from datetime import date
from typing import TYPE_CHECKING, TypedDict

if TYPE_CHECKING:
    from .sport import Entry, Exercise

WEEKS = 8
CALENDAR_WEEK_DAYS = 7
EPLEY_REPS = 30


class Week(TypedDict):
    start: str
    value: float | None
    volume: float | None
    pace: float | None


def _measure(exercise: Exercise, entry: Entry | None) -> str:
    if exercise.input_kind != "reps":
        return exercise.input_kind
    weight_kind = entry.weight_kind if entry else exercise.weight_kind
    if weight_kind == "weight_only":
        return "external_1rm"
    if entry and weight_kind == "bodyweight" and entry.weight:
        return "total_1rm" if entry.body_weight is not None else "added_1rm"
    return "reps"


def _month_before(day: date) -> date:
    if day.year == 1 and day.month == 1:
        return date.min
    year, month = (day.year, day.month - 1) if day.month > 1 else (day.year - 1, 12)
    return date(year, month, min(day.day, monthrange(year, month)[1]))


def history(exercise: Exercise, entries: list[Entry], end: date) -> dict:
    """The latest group determines the comparable series. A bodyweight exercise
    can move between repetitions, added kg alone and known total kg."""
    measure = _measure(exercise, entries[-1] if entries else None)
    end_num = end.toordinal()
    monday = end_num - end.weekday()
    start = max(1, monday - (WEEKS - 1) * CALENDAR_WEEK_DAYS)
    weeks = [Week(start=date.fromordinal(d).isoformat(), value=None, volume=None, pace=None)
             for d in range(start, monday + 1, CALENDAR_WEEK_DAYS)]
    daily: dict[str, float] = {}
    minutes: dict[int, float] = defaultdict(float)
    active: set[int] = set()
    for entry in entries:
        day = entry.at[:10]
        ordinal = date.fromisoformat(day).toordinal()
        active.add(ordinal)
        if _measure(exercise, entry) != measure:
            continue
        best = max(entry.sets)
        volume = sum(entry.sets)
        if measure.endswith("_1rm"):
            kg = entry.total_kg
            # Added weight alone can estimate an added-load 1RM, but not total training volume.
            load = kg if kg is not None else (entry.weight or 0)
            best = load * (1 + best / EPLEY_REPS)
            volume = volume * kg if kg is not None else None
        daily[day] = max(daily.get(day, best), best)
        if ordinal >= start:
            index = (ordinal - start) // CALENDAR_WEEK_DAYS
            week = weeks[index]
            week["value"] = max(week["value"] or 0, best)
            if volume is not None:
                week["volume"] = (week["volume"] or 0) + volume
            if measure == "distance_time" and (distance := week["volume"]):
                week["value"] = distance
                minutes[index] += entry.minutes or 0
                week["pace"] = minutes[index] / distance

    month = _month_before(end).isoformat()
    first = date.fromordinal(start).isoformat()
    best_now = month_best = last_record = None
    points = []
    for day, result in sorted(daily.items()):
        record = best_now is not None and result > best_now
        if record:
            last_record = day
        best_now = max(best_now or 0, result)
        if day <= month:
            month_best = best_now
        if day >= first:
            points.append(dict(day=day, best=result, record=record))
    cursor = end_num if end_num in active else end_num - 1
    streak = 0
    while cursor in active:
        streak += 1
        cursor -= 1
    current = weeks[-1]["value"]
    previous = weeks[-2]["value"] if len(weeks) >= 2 else None
    return dict(measure=measure, weeks=weeks, days=points, best=best_now, month_best=month_best,
                last_record=last_record, streak=streak,
                change_pct=(current / previous - 1) * 100 if current is not None and previous else None)
