"""One locked command with revisions, a receipt and disposable effect leases."""
from contextlib import contextmanager, nullcontext
import csv
from datetime import datetime
import hashlib
import json
import logging
from pathlib import Path
import sqlite3
import sys
import time
from typing import NoReturn, TypeVar

from fastapi import HTTPException

from .. import clocktime, csvio, file_safety
from . import contract as c, reasons
from .journal import BadCommand, Fold, encode, journal
from .runtime import runtime, uncertainty

log = logging.getLogger("sp.agentops")
R = TypeVar("R", bound=c.Record)
LONG_HOLD_S = 1.0


UNREADABLE = (sqlite3.Error, csvio.DamagedFile, OSError)


def unavailable(exc) -> NoReturn:
    """A file that cannot be read is said in one way, before the journal is locked and under the lock."""
    log.warning("AgentOps storage unavailable: %s: %s", type(exc).__name__, exc)
    refuse(c.ErrorCode.RECONCILIATION_REQUIRED, "AgentOps storage unavailable", 503)


@contextmanager
def watched(ledger, caller):
    """Say who kept every other command waiting: readers take the same exclusive lock.
    The code's own name only, never an agent, a project or a path."""
    ledger.append_s = 0.0
    started = time.perf_counter()
    try:
        yield
    finally:
        held = time.perf_counter() - started
        if held > LONG_HOLD_S:
            log.warning("AgentOps journal lock held %.1f s by %s, %.1f s of it writing the journal",
                        held, caller, ledger.append_s)


def refuse(code: c.ErrorCode, reason: str, status: int = 403, **details) -> NoReturn:
    raise HTTPException(status, {"code": code.value, "reason": reason, **details})


def missing(detail: str, *, fields: list[str] | None = None) -> NoReturn:
    label = reasons.text("object_unavailable")
    payload: dict = {"reason": label, "detail": f"{label}: {detail}"}
    if fields:
        payload["fields"] = fields
    raise HTTPException(404, payload)


class Store:
    def __init__(self, state, actor, view_store=None, db=None, uncertain=0):
        self._state = state
        self._db = db
        self._uncertain = uncertain
        self._leases = {}
        self.actor = actor
        self.view_store = view_store
        self._pending = []
        self._receipt = None
        self.input_guard: tuple[str, int, str] | None = None
        self._chat_roles = None
        self._team_mode = None

    @staticmethod
    def exists(root):
        return (Path(root) / "agentops" / "commands.csv").is_file()

    @classmethod
    @contextmanager
    def open(cls, root, actor, view_store=None, *, write=False, timeout_s=file_safety.FILE_LOCK_TIMEOUT_S):
        if not actor:
            raise ValueError("Actor required")
        folder = Path(root) / "agentops"
        path = folder / "commands.csv"
        code = sys._getframe(2).f_code  # Past contextlib, whoever wrote ``with Store.open``.
        if not write and not folder.exists():
            yield cls(Fold(), actor, view_store)
            return
        try:
            lock = csvio.lock_path(path)
            if write:
                folder.mkdir(exist_ok=True)
            guard = file_safety.acquire_flock(lock, mode="a" if write else "r", timeout_s=timeout_s)
            ledger = journal(path)
            with (guard if write or lock.exists() else nullcontext(),
                  watched(ledger, f"{Path(code.co_filename).stem}.{code.co_name}")):
                try:
                    if write:
                        if file_safety.settle_append_receipt(path).status == "refused":
                            raise OSError("Unconfirmed journal tail")
                        csvio._set_torn_tail_aside(path)
                    state = ledger.current()
                except BadCommand as exc:
                    refuse(c.ErrorCode.RECONCILIATION_REQUIRED, str(exc), 503)
                except (ValueError, TypeError, KeyError, csv.Error) as exc:
                    raise OSError("Invalid command journal") from exc
                if not write:
                    reader = cls(state, actor, view_store)
                    reader._uncertain = uncertainty(folder, len(state.events), reader._leases)
                    yield reader
                    return
                interrupted = False
                with runtime(folder, len(state.events)) as (db, uncertain):
                    store = cls(state, actor, view_store, db, uncertain)
                    yield store
                    if store._pending or store._receipt:
                        receipt = store._receipt or ("internal", "", "", "")
                        reason = store._pending[0][3] if store._pending else receipt[0]
                        values = (actor, c.timestamp(), *receipt, encode(store._pending), reason)
                        if any(len(cell) > csv.field_size_limit() for cell in values):
                            raise HTTPException(413, "Command exceeds CSV field size")
                        if store.input_guard is None:
                            ledger.append(state, values)
                        else:
                            from .. import termlib
                            sid, revision, seat_id = store.input_guard
                            if not termlib.commit_operator_action(
                                    root, sid, revision, lambda: ledger.append(state, values)):
                                # Still under the journal lock. Publish only the input fact,
                                # never the rejected command, its receipt or its draft changes.
                                db.rollback()
                                cls._record_input(ledger, state, db, seat_id)
                                interrupted = True
                        db.execute("UPDATE checkpoint SET cursor=?", (len(state.events),))
                        if not interrupted:
                            state.project(folder)
                if interrupted:
                    refuse(c.ErrorCode.RECONCILIATION_REQUIRED,
                           "Operator input during replacement. Confirm the writer stop again.", 409)
        except UNREADABLE as exc:
            unavailable(exc)

    @classmethod
    def _record_input(cls, ledger, state, db, seat_id):
        fact = cls(state, "operator", db=db)
        fact.add(c.Observation, "operator input", source="cli", external_id=seat_id,
                 at=c.timestamp(), fact="operator_input")
        ledger.append(state, ("operator", c.timestamp(), "internal", "", "", "",
                              encode(fact._pending), "operator input"))

    @property
    def cursor(self):
        return len(self._state.events) + len(self._pending)

    def events(self, after=0):
        return [c.Event(cursor=i, id=e, object_id=key, version=v, actor=a, at=t, reason=r)
                for i, (e, key, v, a, t, r) in enumerate(self._state.events[after:], after + 1)]

    def replacement(self, agent_id, session_ref, project) -> c.Replacement | None:
        from ..hookshared import agent_name
        from .access import member, visible_agent

        fact = self._state.replacements.get((agent_id, session_ref))
        if not fact:
            return None
        hub, successor, at = fact
        if project not in self.get(c.Team, self.get(c.Hub, hub).team_id).projects:
            return None
        if self.actor != "operator":
            if self.actor != agent_id:
                return None
            successor = visible_agent(self.view_store, successor, project)
        meta = member(self.view_store, successor, project) if self.actor == "operator" else None
        name = agent_name(meta) or None if meta else None
        return c.Replacement(successor_id=successor, successor_name=name, at=at)

    def chat_roles(self, read):
        """Roles assigned outside AgentOps, read at most once in this transaction."""
        if self._chat_roles is None:
            self._chat_roles = read()
        return self._chat_roles

    def team_mode(self, read):
        """The mode's setting: once for an answer, again at every step of a command that writes."""
        if self._db is not None:
            return read()
        if self._team_mode is None:
            self._team_mode = read()
        return self._team_mode

    def transitions(self, key: str) -> list[tuple[str, str]]:
        """Time and actor of each committed version, the first version first."""
        return self._state.times.get(key, [])

    def owner_history(self, resource: c.Resource) -> list[dict]:
        """Committed transitions in journal order."""
        result = []
        for at, owner, version in self._state.owners.get(resource.id, ()):
            if version > resource.version:
                break
            result.append({"at": at, "owner": owner, "version": version})
        return result

    def needs_reconciliation(self, record):
        if record is None:
            return False
        for intent in self.effects(record.id):
            if intent.status == "reconcile" or (
                    intent.status == "pending" and (self._lost(intent.id) or self._expired(intent.id))):
                return True
        if not self._uncertain:
            return False
        if isinstance(record, c.Item):
            if record.stage in ("ready", "failed") and record.delivery_status != "pending":
                return False
        elif not isinstance(record, c.Request) or record.status not in ("queued", "assigned", "handover"):
            return False
        return self._lost(record.id)

    def _lost(self, key):
        return any(self._state.events[i][1] == key for i in range(self._uncertain))

    def claim(self, effect: c.Effect) -> None:
        if self._db is None:
            raise RuntimeError("Write transaction required")
        if (effect.status != "claimed" or not effect.lease_owner or effect.lease_until is None
                or effect.version != 1 or effect.result_id is not None):
            raise ValueError("Expected a new leased effect")
        claimed = self.effects(effect.object_id)
        if any(i.object_id == effect.object_id and self.needs_reconciliation(i) for i in claimed):
            refuse(c.ErrorCode.RECONCILIATION_REQUIRED, "Unsettled intent", 409)
        for model in (c.Item, c.Request):
            if self.needs_reconciliation(self.find(model, effect.object_id)):
                refuse(c.ErrorCode.RECONCILIATION_REQUIRED, "Reconcile before retrying", 409)
        if (effect.id in self._state.ids or self.find(c.Effect, effect.id) or any(
                old.status != "cancelled" and old.object_id == effect.object_id
                and old.operation == effect.operation for old in claimed)
                or self._db.execute("SELECT 1 FROM leases WHERE id=? OR (object_id=? AND operation=?)",
                                    (effect.id, effect.object_id, effect.operation)).fetchone()):
            refuse(c.ErrorCode.RECONCILIATION_REQUIRED, "Effect already claimed or settled", 409)
        self._db.execute("INSERT INTO leases VALUES (?,?,?,?,?)",
                         (effect.id, effect.object_id, effect.operation, effect.lease_owner,
                          effect.lease_until.isoformat()))
        intent = c.Effect(id=effect.id, object_id=effect.object_id, operation=effect.operation)
        self._pending.append((self._id(c.Event), "Effect", intent.model_dump(mode="json"), "intent"))

    def finish(self, effect: c.Effect, status: str, result_id: str | None) -> bool:
        if self._db is None:
            raise RuntimeError("Write transaction required")
        if status not in {"done", "cancelled", "reconcile"}:
            raise ValueError("Invalid effect outcome")
        if effect.version != 1 or not effect.lease_until:
            return False
        if effect.lease_until <= clocktime.now():
            intent = self.find(c.Effect, effect.id)
            if intent is not None:
                self.expire(intent)
            return False
        result = self._db.execute(
            "DELETE FROM leases WHERE id=? AND object_id=? AND operation=? AND owner=? AND until_at=?",
            (effect.id, effect.object_id, effect.operation, effect.lease_owner, effect.lease_until.isoformat()))
        if not result.rowcount:
            return False
        # Resolve the durable intent without ever replaying a lease from a backup.
        intent = self.get(c.Effect, effect.id)
        self.expect(intent, effect.version)
        return self._outcome(intent, status, result_id)

    def _expired(self, key: str) -> bool:
        if self._db is None:
            until = self._leases.get(key)
        else:
            lease = self._db.execute("SELECT until_at FROM leases WHERE id=?", (key,)).fetchone()
            until = lease[0] if lease else None
        try:
            return not until or datetime.fromisoformat(until) <= clocktime.now()
        except (ValueError, TypeError):
            return True

    def expire(self, intent: c.Effect) -> bool:
        """Missing or expired ownership means reconcile, never repeat the effect."""
        if self._db is None:
            raise RuntimeError("Write transaction required")
        if intent.status != "pending" or self.find(c.Effect, intent.id) != intent:
            return False
        if not self._expired(intent.id):
            return False
        self._db.execute("DELETE FROM leases WHERE id=?", (intent.id,))
        return self._outcome(intent, "reconcile", None)

    def resolve(self, intent: c.Effect, status: str, result_id: str | None) -> bool:
        """Record an explicitly verified outcome against the exact disputed revision."""
        if self._db is None:
            raise RuntimeError("Write transaction required")
        if intent.status != "reconcile" or self.find(c.Effect, intent.id) != intent:
            return False
        if status not in ("done", "cancelled") or (status == "done" and not result_id):
            raise ValueError("Expected a verified outcome")
        return self._outcome(intent, status, result_id)

    def _outcome(self, intent, status, result_id):
        outcome = c.Effect.model_validate(dict(id=intent.id, object_id=intent.object_id,
                                              operation=intent.operation, version=intent.version + 1,
                                              status=status, result_id=result_id))
        self._pending.append((self._id(c.Event), "Effect", outcome.model_dump(mode="json"), status))
        return True

    def find(self, model: type[R], key: str, version: int | None = None) -> R | None:
        for _, kind, row, _ in reversed(self._pending):
            if kind == model.__name__ and row["id"] == key and version in (None, row["version"]):
                return model.model_validate(row)
        if key not in self._state.latest.get(model.__name__, {}):
            return None
        if version in (None, self._state.versions[key]):
            return self._decoded(model, key, self._state.latest[model.__name__][key])
        if version is None or not 1 <= version < self._state.versions[key]:
            return None
        return model.model_validate_json(self._state.history[key][version - 1])

    def get(self, model: type[R], key: str, version: int | None = None) -> R:
        obj = self.find(model, key, version)
        if obj is None:
            suffix = f" at version {version}" if version is not None else ""
            missing(f"{model.__name__} {key}{suffix} not found")
        return obj

    def all(self, model: type[R]) -> list[R]:
        rows = self._state.latest.get(model.__name__, {}).copy()
        for _, kind, row, _ in self._pending:
            if kind == model.__name__:
                rows[row["id"]] = encode(row)
        return [self._decoded(model, key, rows[key]) for key in sorted(rows)]

    def effects(self, name: str) -> list[c.Effect]:
        """The effects on this object, of this operation or with this id, without a look at all the others."""
        keys = {name} | self._state.effects.get(name, set())
        keys.update(row["id"] for _, kind, row, _ in self._pending
                    if kind == "Effect" and name in (row["object_id"], row["operation"]))
        return [effect for key in sorted(keys) if (effect := self.find(c.Effect, key))]

    def _decoded(self, model: type[R], key: str, text) -> R:
        """One record for all its readers, until its text changes. What this transaction has not written yet is
        decoded for it alone."""
        kept = self._state.records.get(key)
        if kept and kept[0] is text:
            return kept[1]
        record = model.model_validate_json(text)
        if self._state.latest.get(model.__name__, {}).get(key) is text:
            self._state.records[key] = text, c.frozen(record)
        return record

    def _id(self, model):
        while True:
            key = c.new_id(model, self._state.ids)
            if all(key not in (e, row["id"]) for e, _, row, _ in self._pending):
                return key

    def _write(self, record: R, transition: str) -> R:
        if self._db is None or isinstance(record, c.Effect) or not transition:
            raise RuntimeError("Use a write transaction for records and the outbox for effects")
        self._pending.append((self._id(c.Event), type(record).__name__, record.model_dump(mode="json"), transition))
        return record

    def add(self, record_type: type[R], transition: str, **fields) -> R:
        return self._write(record_type.model_validate({**fields, "id": self._id(record_type), "version": 1}),
                           transition)

    def edit(self, record: R, transition: str, **changes) -> R:
        self.expect(self.get(type(record), record.id), record.version)
        data = record.model_dump() | changes | {"id": record.id, "version": record.version + 1}
        return self._write(type(record).model_validate(data), transition)

    def expect(self, record: c.Record, expected, *, besides=()):
        """The caller saw this version. ``besides`` names changes that alter nothing they decided on."""
        if type(expected) is int and record.version == expected:
            return
        since = expected if type(expected) is int and 0 < expected < record.version else 0
        reasons = [r for _, key, v, _, _, r in self._state.events if key == record.id and v > since]
        if since and reasons and set(reasons) <= set(besides):
            return
        fields: list[str] = []
        if since:
            prior = self.find(type(record), record.id, since)
            if prior is not None:
                before, after = c.public(prior), c.public(record)
                fields = sorted(k for k in before.keys() | after.keys()
                                if k != "version" and before.get(k) != after.get(k))
        if not fields:
            fields = ["version"]
        refuse(c.ErrorCode.VERSION_CONFLICT, "Refresh before editing", 409,
               version=record.version, changed=reasons, fields=fields)

    def check_receipt(self, operation, body):
        digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
        existing = self._state.receipts.get((self.actor, operation, body["request_id"]))
        if existing and existing[0] != digest:
            refuse(c.ErrorCode.REQUEST_CONFLICT, "Use a new request_id", 409)
        return digest, existing

    def once(self, operation, body, apply):
        """Run after rechecking access. Memoize identifiers, never a private snapshot."""
        key = (self.actor, operation, body["request_id"])
        if self._db is None or self._receipt or not operation or not isinstance(key[2], str) or not key[2]:
            raise ValueError("Expected one command in a write transaction")
        digest, existing = self.check_receipt(operation, body)
        if existing:
            return json.loads(existing[1])
        result = apply()
        self._receipt = (operation, key[2], digest, encode(result))
        return result
