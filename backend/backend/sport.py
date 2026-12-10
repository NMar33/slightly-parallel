"""Exercises and sets in timer/sport-log.json. The timer serializes reads and writes."""

from __future__ import annotations

from collections import defaultdict
from contextlib import contextmanager
from datetime import date, timedelta
import re
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, ValidationError

from .csvio import DamagedFile
from .date_utils import now_iso
from .file_safety import atomic_write
from .timeauto import AutoTimer
from . import sport_progress

FILE = "sport-log.json"
WEEK = 7
HISTORY_DAYS = 4 * WEEK
Text = Annotated[str, Field(min_length=1, max_length=80)]
Positive = Annotated[float, Field(gt=0, le=1_000_000)]
Load = Annotated[float, Field(ge=0, le=1_000_000)]
Input = Literal["reps", "duration", "distance_time"]
Weight = Annotated[Literal["bodyweight", "weight_only", "none"],
                   BeforeValidator(lambda value: "bodyweight" if value == "bodyweight_plus" else value)]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)


class Definition(Model):
    name: Text
    group: Text
    input_kind: Input
    weight_kind: Weight
    rate: Positive
    daily_goal: Positive | None = None
    hidden: bool = False


class ExerciseInput(Definition):
    request_id: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_-]{1,80}$")


class Exercise(Definition):
    id: str


class Settings(Model):
    body_weight: Positive | None = None
    daily_goal: Positive | None = None


class LogInput(Model):
    exercise: Text
    values: Annotated[str, Field(min_length=1, max_length=500)]
    weight: Load | None = None
    km: Positive | None = None
    request_id: str = Field(default_factory=lambda: str(uuid4()), pattern=r"^[a-zA-Z0-9_-]{1,80}$")


class Entry(Model):
    id: str
    exercise: str
    at: str
    sets: list[float]  # reps, seconds, or km
    minutes: float | None
    weight_kind: Weight
    weight: Load | None  # added or external kg for every set
    body_weight: Positive | None
    units: float

    @property
    def total_kg(self) -> float | None:
        if self.weight_kind == "bodyweight" and self.body_weight is not None:
            return self.body_weight + (self.weight or 0)
        return self.weight if self.weight_kind == "weight_only" else None


class Journal(Model):
    exercises: list[Exercise]
    settings: Settings
    entries: list[Entry]


def defaults() -> Journal:
    exercises = [
        ("push-ups", "Push-ups", "strength", "reps", "bodyweight", 2),
        ("squats", "Squats", "strength", "reps", "bodyweight", 1),
        ("pull-ups", "Pull-ups", "strength", "reps", "bodyweight", 3),
        ("plank", "Plank", "static", "duration", "none", 10),
        ("treadmill", "Treadmill run", "cardio", "distance_time", "none", 50),
    ]
    return Journal(exercises=[Exercise.model_validate(dict(zip(
        ("id", "name", "group", "input_kind", "weight_kind", "rate"), row
    ))) for row in exercises], settings=Settings(), entries=[])


def _read(timer: AutoTimer) -> Journal:
    raw = timer._read(FILE)
    if not raw and not (timer.folder / FILE).exists():
        return defaults()
    try:
        return Journal.model_validate(raw)
    except ValidationError as exc:
        raise DamagedFile(f"the timer's {FILE} cannot be read; nothing was changed") from exc


@contextmanager
def edit(timer: AutoTimer):
    with timer._lock:
        data = _read(timer)
        yield data
        timer.folder.mkdir(parents=True, exist_ok=True)
        atomic_write(timer.folder / FILE, data.model_dump_json())


def exercise_of(data: Journal, exercise_id: str) -> Exercise:
    for exercise in data.exercises:
        if exercise.id == exercise_id:
            return exercise
    raise KeyError("Unknown exercise.")


def define(data: Journal, definition: Definition | ExerciseInput, exercise_id: str | None = None) -> Exercise:
    req_id = getattr(definition, "request_id", None) if exercise_id is None else None
    if req_id is not None:
        existing = next((e for e in data.exercises if e.id == req_id), None)
        if existing is not None:
            return existing
    fields = definition.model_dump(exclude={"request_id"})
    row = Exercise(id=exercise_id or req_id or uuid4().hex, **fields)
    if exercise_id is None:
        data.exercises.append(row)
    else:
        old = exercise_of(data, exercise_id)
        if old.input_kind != row.input_kind and any(e.exercise == row.id for e in data.entries):
            raise ValueError("An exercise with recorded sets keeps its input type.")
        data.exercises[data.exercises.index(old)] = row
    return row


def parse_sets(kind: Input, values: str, km: float | None = None) -> tuple[list[float], float | None]:
    parts = [s.strip() for s in values.split(",")]
    if kind == "distance_time":
        if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", values) or not 0 < float(values) <= 1_000_000 or km is None:
            raise ValueError("Enter positive minutes and kilometres.")
        return [km], float(values)
    if km is not None:
        raise ValueError("Kilometres apply only to distance and time.")
    sets: list[float] = []
    for part in parts:
        if kind == "reps":
            if not re.fullmatch(r"[0-9]{1,6}", part) or int(part) == 0:
                raise ValueError("Enter positive whole repetitions separated by commas.")
            sets.append(int(part))
        else:
            hold = re.fullmatch(r"([0-9]{1,5}):([0-5][0-9])", part)
            if not hold or not (seconds := int(hold[1]) * 60 + int(hold[2])):
                raise ValueError("Enter holds as m:ss separated by commas.")
            sets.append(seconds)
    return sets, None


def record(data: Journal, body: LogInput) -> Entry:
    existing = next((e for e in data.entries if e.id == body.request_id), None)
    if existing:
        return existing
    exercise = exercise_of(data, body.exercise)
    if exercise.hidden:
        raise ValueError("Show the exercise before recording a set.")
    if exercise.weight_kind == "weight_only" and body.weight is None:
        raise ValueError("Enter the external weight in kg.")
    if exercise.weight_kind == "none" and body.weight is not None:
        raise ValueError("This exercise has no weight.")
    sets, minutes = parse_sets(exercise.input_kind, body.values, body.km)
    quantity = sum(sets) / (60 if exercise.input_kind == "duration" else 1)
    entry = Entry(id=body.request_id, exercise=exercise.id, at=now_iso(), sets=sets,
                  minutes=minutes, weight=body.weight, weight_kind=exercise.weight_kind,
                  body_weight=data.settings.body_weight if exercise.weight_kind == "bodyweight" else None,
                  units=quantity * exercise.rate)
    data.entries.append(entry)
    return entry


def summary(timer: AutoTimer, day: date | None, progress: bool = False) -> dict:
    with timer._lock:
        data = _read(timer)
    end = day or date.fromisoformat(now_iso()[:10])
    today = end.isoformat()
    history = {(end - timedelta(days=i)).isoformat(): 0.0 for i in reversed(range(min(HISTORY_DAYS, end.toordinal())))}
    totals: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    volumes: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    best_load: dict[str, tuple[float, float]] = {}
    repetitions = {ex.id for ex in data.exercises if ex.input_kind == "reps"}
    best: dict[str, float] = defaultdict(float)
    latest: dict[str, Entry] = {}
    groups: dict[str, list[Entry]] = defaultdict(list)
    today_entries = []
    for entry in data.entries:
        logged = entry.at[:10]
        if logged > today:
            continue
        if logged in history:
            history[logged] += entry.units
        if progress:
            groups[entry.exercise].append(entry)
        kg = entry.total_kg
        if kg is not None and entry.exercise in repetitions:
            volumes[entry.exercise][logged] += sum(entry.sets) * kg
            heaviest = (kg, max(entry.sets))
            best_load[entry.exercise] = max(best_load.get(entry.exercise, heaviest), heaviest)
        totals[entry.exercise][logged] += sum(entry.sets)
        best[entry.exercise] = max(best[entry.exercise], *entry.sets)
        latest.pop(entry.exercise, None)
        latest[entry.exercise] = entry
        if logged == today:
            today_entries.append(entry)
    stats = {}
    units = {d: history[d] for d in list(history)[-WEEK:]}
    for exercise in data.exercises:
        days = totals[exercise.id]
        volume = volumes[exercise.id]
        week_volume = [volume[d] for d in units if d in volume]
        record = best_load.get(exercise.id)
        stats[exercise.id] = dict(today=days.get(today, 0), week=sum(days.get(d, 0) for d in units),
                                  best_set=best[exercise.id], best_day=max(days.values(), default=0),
                                  volume_today=volume.get(today), volume_week=sum(week_volume) if week_volume else None,
                                  best_load={"kg": record[0], "reps": record[1]} if record else None)
    result = dict(day=today, exercises=data.exercises, settings=data.settings, stats=stats,
                units_by_day=units, units_history=history, entries=today_entries[::-1], latest=latest,
                last_exercise=next(reversed(latest.values())).exercise if latest else None)
    if progress:
        result["progress"] = {ex.id: sport_progress.history(ex, groups[ex.id], end) for ex in data.exercises}
    return result
