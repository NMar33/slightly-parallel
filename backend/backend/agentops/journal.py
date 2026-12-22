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
        self.seat_notices = {}
        self.handovers = {}
        self.notified = set()
        self.returns = {}
        self.owners = {}
        self.replacements = {}

    def apply(self, cells):
        actor, at, operation, request, digest, result, changes, reason = cells
        if not reason or not actor:
            raise ValueError("Incomplete command")
        if request:
            key = actor, operation, request
            if key in self.receipts:
                raise ValueError("Duplicate command")
            self.receipts[key] = digest, result
        successors = {}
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
            if kind == "Resource":
                history = self.owners.setdefault(key, [])
                owner = record.get("owner")
                if (history[-1][1] if history else None) != owner:
                    history.append((at, owner, version))
            elif kind == "Participation":
                session = record["agent_id"], record.get("session_ref")
                hub = record["hub_id"]
                if version == 1 or (why == "workspace" and record.get("workspace_id")):
                    self.replacements.pop(session, None)
                if why in ("replacement", "replaced"):
                    self.seat_notices[f"ao:seat:{key}:{version}"] = (key, version)
                    if why == "replacement":
                        successors[hub] = record["agent_id"]
                    elif hub in successors:
                        self.replacements[session] = (hub, successors.pop(hub), at)
            elif kind == "Assignment":
                if why == "handover" and version == 1:
                    self.handovers["ao:deliver:handover:" + key] = key
                elif record["status"] != "sent":
                    self.handovers.pop("ao:deliver:handover:" + key, None)
            elif kind == "Observation" and record["fact"] in ("notice_recorded", "notice_conflict"):
                notice = record["notification_key"]
                if not self.seat_notices.pop(notice, None) and not self.handovers.pop(notice, None):
                    self.notified.add(notice)
            elif kind == "Observation" and record["fact"] == "coordinator_returned":
                prefix = record["external_id"]
                self.returns[prefix] = self.returns.get(prefix, 0) + 1
        self.rows += 1

    def project(self, folder):
        for kind, filename in PROJECTIONS.items():
            path = folder / filename
            records = self.latest.get(kind, {})
            if records or path.exists():
                snapshot = {k: [decode(v) for v in (*self.history.get(k, ()), records[k])] for k in records}
                file_safety.edit_json(path, lambda _, data=snapshot: data)


def read_projection(folder, kind):
    """Return the latest record per ID from the version lists written by Fold.project."""
    projection = file_safety.safe_read_json(folder / PROJECTIONS[kind])
    if not isinstance(projection, dict):
        raise ValueError("Invalid projection")
    return [history[-1] for history in projection.values()]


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
