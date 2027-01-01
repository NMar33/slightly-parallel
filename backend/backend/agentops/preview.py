"""Validate command shapes and evaluate previews on a read-only snapshot."""
from fastapi import HTTPException
from pydantic import AwareDatetime, TypeAdapter, ValidationError

from . import access, contract as c, reasons
from .store import Store
from .tools import RESOURCE_FIELDS

EXPIRY = TypeAdapter(AwareDatetime | None)
COMMON = {"request_id", "project", "session_id", "agent_id", "expected_version", "preview"}
FIELDS = {
    "ops_replace": {"expected_cursor", "participation_id", "slot", "team_id", "to", "transfer", "workspace_version", "grant", "role_id", "role_version", "brief"},
    "ops_team": {"expected_cursor", "action", "team_id"},
    "ops_intent": {"work", "purpose", "role", "round", "model", "count", "intent_id", "external_id"},
    "ops_work": {"action", "request", "goal", "task_id", "participation_id", "to", "team_id", "start", "revision", "required_hubs", "required_slots", "assignment", "waiting_for", "reason", "result"},
    "ops_request": {"action", "work", "assignment", "from_hub", "to_hub", "to", "type_id", "connection_id", "trigger", "revision", "request"},
    "ops_result": {"request", "attempt", "round", "revision", "action", "waiting_for", "evidence", "findings", "outcome", "reason"},
    "ops_graph": {"name", "team_id", "changes", "language", "model_defaults"},
    "ops_config": {"settings"},
    "ops_access": {"expected_role_version", "to", "team_id", "role_id", "overrides", "catalog", "grant", "revoke_id"},
}
CHANGES = {
    "connection_type": {"type_id", "key", "rules", "expected_version"},
    "connect": {"from_hub", "to_hub", "from_slot", "to", "type_id", "key"},
    "disconnect": {"connection_id"},
    "inbound": {"hub_id", "slot", "type_id", "allow"},
    "subscribe": {"key", "recipient", "delivery", "events"},
    "unsubscribe": {"subscription_id"},
    "availability": {"participation_id", "slot", "availability", "capacity", "expected_version"},
    "hub": {"key", "name", "purpose", "role_ids", "manager_id", "manager"},
    "join": {"hub_id", "slot", "to", "agent_id", "name", "purpose", "role_ids"},
    "rename": {"hub_id", "slot", "name"},
    "manager": {"hub_id", "slot", "manager_id", "manager"},
    "add_project": {"project"},
    "remove_project": {"project"},
}


def validation_problem(label: str, exc: Exception) -> dict:
    fields: list[str] = []
    if isinstance(exc, KeyError):
        key = str(exc.args[0]) if exc.args else "parameter"
        fields = [key]
        detail = f"{label}: missing required field '{key}'"
    elif isinstance(exc, ValidationError):
        parts = []
        for err in exc.errors(include_url=False):
            loc = ".".join(str(p) for p in err.get("loc", ()))
            if loc and loc not in fields:
                fields.append(loc)
            msg = err.get("msg", "invalid value")
            parts.append(f"{loc}: {msg}" if loc else msg)
        detail = f"{label}: {'; '.join(parts)}" if parts else label
    else:
        text = str(exc).strip()
        detail = f"{label}: {text}" if text else label
    payload: dict = {"reason": label, "detail": detail}
    if fields:
        payload["fields"] = fields
    return payload


def shape(value, allowed):
    if not isinstance(value, dict):
        raise HTTPException(422, "Expected an object")
    unknown = sorted(str(k) for k in set(value) - allowed)
    if unknown:
        raise HTTPException(422, {"reason": "Unknown command parameter",
                                  "detail": f"Unknown command parameter: {', '.join(unknown)}",
                                  "fields": unknown})


def validate(operation, body):
    if operation == "ops_resource":
        action = body.get("action")
        if not isinstance(action, str) or action not in RESOURCE_FIELDS:
            raise HTTPException(422, {"reason": "Unknown resource action",
                                      "detail": f"Unknown resource action: {action}",
                                      "fields": ["action"]})
        shape(body, (COMMON - {"expected_version"}) | {"expected_cursor", "action"} | RESOURCE_FIELDS[action])
        if action == "register" and "repository" in body and body.get("kind") == "environment":
            raise HTTPException(422, "An environment has no repository")
        if "expires_at" in body:
            validate_expiry(body["expires_at"])
    else:
        shape(body, COMMON | FIELDS[operation])
    if type(body.get("preview", False)) is not bool:
        raise HTTPException(422, "preview must be a boolean")
    if "catalog" in body:
        shape(body, COMMON | {"catalog"})
        shape(body["catalog"], {"name", "role_id", "fields", "restore_version"})
    if body.get("grant") is not None:
        shape(body["grant"], {"duration_seconds", "actions", "delegable", "parent_id", "participation_id", "scope"})
    if not isinstance(body.get("changes", []), list):
        raise HTTPException(422, "Expected a list of changes")
    for change in body.get("changes", []):
        op = change.get("op") if isinstance(change, dict) else None
        if not isinstance(change, dict) or not isinstance(op, str) or op not in CHANGES:
            raise HTTPException(422, {"reason": "Unknown graph operation",
                                      "detail": f"Unknown graph operation: {op}",
                                      "fields": ["changes"]})
        shape(change, CHANGES[op] | {"op"})


class Preview(Store):
    """Use the same domain actions. Stage revisions locally with no database or commit path."""
    def __init__(self, source):
        super().__init__(source._state, source.actor, source.view_store, uncertain=source._uncertain)
        self._leases = source._leases.copy()
        self._resolved_revisions = getattr(source, "_resolved_revisions", {}).copy()
        self._auto_revision = getattr(source, "_auto_revision", None)

    def _write(self, record, transition):
        if isinstance(record, c.Effect):
            raise HTTPException(422, "Preview cannot issue effects")
        self._pending.append((self._id(c.Event), type(record).__name__, c.public(record), transition))
        return record

    def once(self, operation, body, apply):
        return apply()

    def response(self, result, project=None):
        if self._pending and not project:
            raise HTTPException(422, "Project required to preview changes")
        from .connections import find_rule, visible_rule
        changes = [{"type": kind, "id": row["id"], "version": row["version"], "reason": reason, "after": row}
                   for _, kind, row, reason in self._pending
                   if (kind not in ("Request", "Attempt")
                       or row["id"] in (result.get("request"), result.get("attempt")))]
        rules = {row["type_id"] for _, kind, row, _ in self._pending if kind == "Connection"}
        objects = []
        for key in sorted(rules):
            rule = visible_rule(self, project, find_rule(self, key) or self.get(c.ConnectionType, key))
            if rule:
                objects.append({"type": "ConnectionType", **rule.model_dump(mode="json")})
        for change in changes:
            if change["type"] == "Resource":
                row = change["after"].copy()
                for field in ("owner", "creator"):
                    if row.get(field) and not access.visible_agent(self.view_store, row[field], project):
                        row.pop(field)
                change["after"] = row
            if "previous" in result and change["type"] in ("Participation", "Grant", "AgentRole"):
                change["after"].pop("session_ref", None)
                if not result["previous"] and change["reason"] in ("replaced", "participation ended"):
                    change["after"].pop("agent_id", None)
            if change["type"] == "Request":
                req = c.Request.model_validate(change["after"])
                shown = visible_rule(self, project, req.rules, route=req)
                change["after"] = change["after"] | {"rules": shown.model_dump(mode="json") if shown else {}}
            if change["type"] == "ConnectionType":
                shown = visible_rule(self, project, c.ConnectionType.model_validate(change["after"]))
                change["after"] = shown.model_dump(mode="json") if shown else {}
            if change["type"] in ("Request", "Assignment"):
                # Last: a record with these codes beside it is no longer the record its model takes.
                change["after"] = change["after"] | reasons.of(change["after"].get("reason"))
        return {**result, "preview": True, "changes": changes, "objects": objects}


def validate_expiry(expiry):
    try:
        if expiry is not None and (not isinstance(expiry, str) or "T" not in expiry):
            raise ValueError
        EXPIRY.validate_python(expiry)
    except ValueError as exc:
        raise HTTPException(422, "Choose an expiry with a time zone or null") from exc
