"""Authoritative command log. Access only under the CSV writer lock."""
import csv
import json
import time
from functools import lru_cache
from pathlib import Path

try:
    import pydantic_core
except ImportError:  # The capture hook reads pinned roles with the standard library alone.
    pydantic_core = None


from .. import csvio, file_safety
from ..msgledger import REQUEST_PREFIX

ENABLED = "mode enabled"     # why a team's record of the operator's switch was written (mode.py)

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


UNTOLD = ("sent", "delivered", "accepted")
# The states of an assignment in which each notice still tells its participant something new.
NOTICES = {"handover": ("sent",), "assigned": ("sent",), "go": UNTOLD,
           "revision": (*UNTOLD, "started", "waiting"), "cancel": ("cancelled",)}


def work_notice(return_key):
    """Kind and assignment of a notice about work, or None for another message."""
    if not return_key or not return_key.startswith(REQUEST_PREFIX):
        return None
    kind, _, rest = return_key.removeprefix(REQUEST_PREFIX).partition(":")
    return (kind, rest.partition(":")[0]) if kind in NOTICES else None


EXPIRY_PREFIX = REQUEST_PREFIX + "expiry:"


def expiry_notice(key):
    """The durable group is also the return key of its one Soft message."""
    if key and key.startswith(EXPIRY_PREFIX):
        project, owner, target, reason, revisions = json.loads(key[len(EXPIRY_PREFIX):])
        return project, owner, target, reason, revisions
    return None


class Fold:
    def __init__(self):
        self.latest = {}
        # Each current record as decoded, with the text it was made from. It serves while that very text is the
        # latest one: a changed record has another text, so there is nothing to forget to clear.
        # Ten months of a team of six are some 48 000 records; a process that had read them peaked at 402 MB.
        self.records = {}
        self.history = {}
        self.versions = {}
        self.events = []
        self.receipts = {}
        self.ids = set()
        self.rows = 0
        self.scan_notices = {}
        self.reviews = {}
        self.expiry_notices = {}
        self.seat_notices = {}
        self.outgoing = {}      # messages a committed command still owes, by their return key
        self.work_notices = {}
        self.sent_work_notices = {}
        self.pending_briefs = {}
        self.work_jobs = {}
        self.notified = set()
        self.enabled = {}       # the last time team mode was turned on: each team and its record
        self.subscribed = {}    # each subscription's place among the events, and each request's last result
        self.finished = {}
        self.returns = {}
        self.owners = {}
        self.replacements = {}
        self.times = {}
        self.effects = {}       # the effects' ids by their object and by their operation
        self.unprojected = set(PROJECTIONS)     # kinds changed since their file was written; all, until it was once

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
        briefs = {}
        enabled = {}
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
            self.times.setdefault(key, []).append((at, actor))
            if kind in PROJECTIONS:
                self.unprojected.add(kind)
            elif kind == "Effect" and version == 1:
                for name in (record["object_id"], record["operation"]):
                    self.effects.setdefault(name, set()).add(key)
            if kind == "Subscription" and version == 1:
                self.subscribed[key] = len(self.events) - 1
            if why == "result":
                self.finished[key] = len(self.events) - 1
            if kind == "Resource":
                revision = record.get("notification_key")
                if (record["status"] != "review" or not revision or not record.get("expires_at")
                        or not record.get("owner") or record["owner"] == "operator"):
                    self.reviews.pop(key, None)
                elif key not in self.reviews or self.reviews[key][0] != revision:
                    self.reviews[key] = (revision, {}, record["project"])
                history = self.owners.setdefault(key, [])
                owner = record.get("owner")
                if (history[-1][1] if history else None) != owner:
                    history.append((at, owner, version))
            elif kind == "Effect" and record.get("operation") == "brief":
                if record.get("status") == "done" and record.get("result_id"):
                    briefs[record["object_id"]] = key
            elif kind == "Item" and key in self.pending_briefs:
                briefs.setdefault(key, self.pending_briefs[key][0])
            elif kind == "Participation":
                if record.get("left_at"):
                    for item, (_, seat) in list(self.pending_briefs.items()):
                        if seat == key:
                            del self.pending_briefs[item]
                    for job_id in list(self.sent_work_notices):
                        raw_job = self.latest.get("Assignment", {}).get(job_id)
                        if raw_job and decode(raw_job).get("participation_id") == key:
                            del self.sent_work_notices[job_id]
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
                if version == 1:
                    self.work_jobs.setdefault(record["work_id"], []).append(key)
                self.announce(record, why, actor)
                if record["status"] in ("started", "waiting", "completed", "cancelled"):
                    self.sent_work_notices.pop(key, None)
                elif record["status"] == "accepted" and key in self.sent_work_notices:
                    remaining = [(n, t) for n, t in self.sent_work_notices[key] if t == "started"]
                    if remaining:
                        self.sent_work_notices[key] = remaining
                    else:
                        del self.sent_work_notices[key]
            elif kind == "Work":
                if why == "revised":
                    for job in self.work_jobs.get(key, ()):
                        self.announce(decode(self.latest["Assignment"][job]), why, actor, version)
                if record.get("status") != "open":
                    for job in self.work_jobs.get(key, ()):
                        self.sent_work_notices.pop(job, None)
            elif kind == "Team" and record.get("status") == "archived":
                for job_id in list(self.sent_work_notices):
                    raw_job = self.latest.get("Assignment", {}).get(job_id)
                    raw_seat = raw_job and self.latest.get("Participation", {}).get(decode(raw_job)["participation_id"])
                    raw_hub = raw_seat and self.latest.get("Hub", {}).get(decode(raw_seat)["hub_id"])
                    if raw_hub and decode(raw_hub).get("team_id") == key:
                        del self.sent_work_notices[job_id]
            elif kind == "Observation" and record["fact"] == "expiry_due":
                notice = record["notification_key"]
                group = expiry_notice(notice)
                if group:
                    self.expiry_notices[notice] = group
                    for revision in group[4]:
                        entry = self.reviews.get(revision.partition(":")[0])
                        if entry and entry[0] == revision:
                            entry[1][group[2]] = notice
            elif kind == "Observation" and record["fact"] == "expiry_reset":
                notice = record["notification_key"]
                group = self.expiry_notices.pop(notice, None)
                if group:
                    for revision in group[4]:
                        entry = self.reviews.get(revision.partition(":")[0])
                        if entry and entry[1].get(group[2]) == notice:
                            del entry[1][group[2]]
            elif kind == "Observation" and record.get("scan_notice"):
                for target in record["scan_notice"]["recipients"]:
                    self.scan_notices[f"ao:scan:{key}:{target}"] = (key, target)
            elif kind == "Observation" and record.get("outgoing"):
                self.outgoing[record["notification_key"]] = key
            elif kind == "Observation" and record["fact"] in ("notice_recorded", "notice_conflict", "scan_notice_skipped"):
                notice = record["notification_key"]
                about = work_notice(notice)
                if about and self.work_notices.get(about[1]) == notice:
                    del self.work_notices[about[1]]
                elif (not self.outgoing.pop(notice, None) and not self.expiry_notices.pop(notice, None) and not self.scan_notices.pop(notice, None)
                      and not self.seat_notices.pop(notice, None)):
                    self.notified.add(notice)
                if (record["fact"] == "notice_recorded" and about
                        and about[0] in ("assigned", "handover", "go")
                        and (raw_job := self.latest.get("Assignment", {}).get(about[1]))):
                    current_job = decode(raw_job)
                    target = "started" if (about[0] == "go" or current_job.get("go_at")) else "accepted"
                    if current_job["status"] in UNTOLD and not (
                            target == "accepted" and current_job["status"] == "accepted"):
                        entries = self.sent_work_notices.setdefault(about[1], [])
                        if (notice, target) not in entries:
                            entries.append((notice, target))
            elif kind == "Observation" and why == ENABLED:
                enabled[record["external_id"]] = key
            elif kind == "Observation" and record["fact"] == "coordinator_returned":
                prefix = record["external_id"]
                self.returns[prefix] = self.returns.get(prefix, 0) + 1
        if enabled:
            self.enabled = enabled      # One command is one turn of the switch.
        # Resolve against the entire command, regardless of Item / Effect order.
        for item, effect in briefs.items():
            launch = decode(self.latest.get("Item", {}).get(item, b"{}"))
            seat = launch.get("participation_id")
            participation = self.latest.get("Participation", {}).get(seat)
            if (launch.get("stage") == "ready" and launch.get("delivery_status") == "pending"
                    and not launch.get("reconciliation") and participation and not decode(participation).get("left_at")):
                self.pending_briefs[item] = (effect, seat)
            else:
                self.pending_briefs.pop(item, None)
        self.rows += 1

    def announce(self, job, why, actor, revision=None):
        """Keep the one notice an assignment still owes. Its text is written when it is sent.

        Journals from before these notices call the same steps "revision" and "cancelled".
        Those are history the participant has lived through, so they owe nothing."""
        key, status = job["id"], job["status"]
        waiting = self.work_notices.pop(key, None)
        old = work_notice(waiting)[0] if waiting else None
        seat = decode(self.latest["Participation"][job["participation_id"]])
        kind = None
        if old and status in NOTICES[old] and not (why == "go" and old == "revision"):
            kind = old
        elif why in ("handover", "assigned") and job["version"] == 1:
            kind = why
        elif why == "stopped":
            # A participant never told of the work has nothing to stop.
            kind = "cancel" if old not in ("handover", "assigned") else None
        elif why == "go" or (old and job.get("go_at")):
            kind = "go" if status in NOTICES["go"] else None
        elif why == "revised" and status in NOTICES["revision"]:
            kind = "revision"
        # Nobody is told of their own command.
        own = why in ("assigned", "go", "revised", "stopped") and seat["agent_id"] == actor
        if not kind or (own and kind != old):
            return
        if kind == old and why != "revised":
            self.work_notices[key] = waiting
        else:
            self.work_notices[key] = ":".join((REQUEST_PREFIX + kind, key, *([str(revision)] if revision else [])))

    def project(self, folder, *, every=False):
        """Write the files of the kinds that changed. One that could not be written stays due.
        ``every``: at startup, when a file may have been lost."""
        for kind, filename in PROJECTIONS.items():
            if not every and kind not in self.unprojected:
                continue
            path = folder / filename
            records = self.latest.get(kind, {})
            if records or path.exists():
                snapshot = {k: [decode(v) for v in (*self.history.get(k, ()), records[k])] for k in records}
                file_safety.edit_json(path, lambda _, data=snapshot: data)
            self.unprojected.discard(kind)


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
        self.append_s = 0.0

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

        started = time.perf_counter()
        try:
            csvio.append_checked(self.path, COLUMNS, dict(zip(COLUMNS, values)), check, held=True)
        finally:
            self.append_s += time.perf_counter() - started
        self.mark = None
        state.apply(values)
        self.mark = stamp(self.path)


@lru_cache(maxsize=8)
def journal(path):
    return Journal(path)


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
