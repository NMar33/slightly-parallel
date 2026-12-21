"""Authoritative command log. Access only under the CSV writer lock."""
import csv
import json
from functools import lru_cache
from pathlib import Path

try:
    import pydantic_core
except ImportError:  # The capture hook reads pinned roles with the standard library alone.
    pydantic_core = None


from .. import csvio, file_safety

COLUMNS = ("actor", "at", "operation", "request_id", "digest", "result", "changes", "reason")
PROJECTIONS = {"Team": "teams.json", "Role": "roles.json", "ProjectSettings": "settings.json", "AgentRole": "agents.json"}


def decode(value):
    return pydantic_core.from_json(value, cache_strings="keys") if pydantic_core else json.loads(value)


def stamp(path: Path):
    try:
        return file_safety.file_stamp(path, include_ctime=True)
    except FileNotFoundError:
        return None


class BadCommand(ValueError):
    """The command cannot be trusted. Do not fold beyond it."""


class Fold:
    def __init__(self):
        self.latest = {}
        self.history = {}
        self.versions = {}
        self.events = []
        self.receipts = {}
        self.ids = set()
        self.rows = 0

    def apply(self, cells):
        actor, at, operation, request, digest, result, changes, reason = cells
        if not reason or not actor:
            raise ValueError("Incomplete command")
        if request:
            key = actor, operation, request
            if key in self.receipts:
                raise ValueError("Duplicate command")
            self.receipts[key] = digest, result
        for event_id, kind, record, why in decode(changes):
            key, version = record["id"], record["version"]
            records = self.latest.setdefault(kind, {})
            if (version != self.versions.get(key, 0) + 1 or event_id in self.ids or
                    (version > 1 and key not in records)):
                raise ValueError("Invalid revision")
            self.ids.add(event_id)
            self.ids.add(key)
            if version > 1:
                self.history.setdefault(key, []).append(records[key])
            self.versions[key] = version
            records[key] = pydantic_core.to_json(record) if pydantic_core else encode(record).encode()
            self.events.append((event_id, key, version, actor, at, why))
        self.rows += 1

    def project(self, folder):
        for kind, filename in PROJECTIONS.items():
            path = folder / filename
            records = self.latest.get(kind, {})
            if records or path.exists():
                snapshot = {k: [decode(v) for v in (*self.history.get(k, ()), records[k])] for k in records}
                file_safety.edit_json(path, lambda _, data=snapshot: data)


def load(path):
    state = Fold()
    size, error = file_safety.confirmed_append_size(path, file_exists=path.exists())
    if error:
        raise OSError(error)
    if not size:
        return state
    if size != path.stat().st_size:
        raise OSError("Interrupted command")
    with path.open(encoding="utf-8-sig", newline="") as source:
        rows = csv.reader(source, strict=True)
        if tuple(next(rows, ())) != COLUMNS:
            raise BadCommand("commands.csv line 1: unknown header")
        try:
            for cells in rows:
                state.apply(cells)
        except (ValueError, TypeError, KeyError, csv.Error) as exc:
            raise BadCommand(f"commands.csv line {rows.line_num}: invalid command") from exc
    return state


class Journal:
    def __init__(self, path):
        self.path = path
        self.mark = None
        self.fold = Fold()

    def current(self):
        mark = stamp(self.path)
        if mark != self.mark:
            self.fold = load(self.path)
            self.mark = mark
        return self.fold

    def append(self, state, values):
        def check(rows):
            if state is not self.fold or len(rows) != state.rows or stamp(self.path) != self.mark:
                raise OSError("Journal changed")
            return None

        csvio.append_checked(self.path, COLUMNS, dict(zip(COLUMNS, values)), check, held=True)
        self.mark = None
        state.apply(values)
        self.mark = stamp(self.path)


@lru_cache(maxsize=8)
def journal(path):
    return Journal(path)


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
