"""Validate command shapes and evaluate previews on a read-only snapshot."""
from fastapi import HTTPException

from . import contract as c
from .store import Store

COMMON = {"request_id", "project", "session_id", "agent_id", "expected_version", "preview"}
FIELDS = {
    "ops_graph": {"name", "team_id", "changes", "language", "model_defaults"},
    "ops_config": {"settings"},
    "ops_access": {"to", "team_id", "role_id", "overrides", "catalog", "grant", "revoke_id"},
}
CHANGES = {
    "hub": {"key", "name", "purpose", "role_ids", "manager_id"},
    "join": {"hub_id", "to", "agent_id", "name"},
    "rename": {"hub_id", "name"},
    "manager": {"hub_id", "manager_id"},
}


def shape(value, allowed):
    if not isinstance(value, dict) or set(value) - allowed:
        raise HTTPException(422, "Unknown command parameter")


def validate(operation, body):
    shape(body, COMMON | FIELDS[operation])
    if type(body.get("preview", False)) is not bool:
        raise HTTPException(422, "preview must be a boolean")
    if "catalog" in body:
        shape(body, COMMON | {"catalog"})
        shape(body["catalog"], {"name", "role_id", "fields", "restore_version"})
    if "grant" in body:
        shape(body["grant"], {"duration_seconds", "actions", "delegable", "parent_id", "participation_id", "scope"})
    if not isinstance(body.get("changes", []), list):
        raise HTTPException(422, "Expected a list of changes")
    for change in body.get("changes", []):
        if not isinstance(change, dict) or not isinstance(change.get("op"), str) or change["op"] not in CHANGES:
            raise HTTPException(422, "Unknown graph operation")
        shape(change, CHANGES[change["op"]] | {"op"})


class Preview(Store):
    """Use the same domain actions. Stage revisions locally with no database or commit path."""
    def __init__(self, source):
        super().__init__(source._state, source.actor, source.view_store, uncertain=source._uncertain)

    def _write(self, record, transition):
        if isinstance(record, c.Effect):
            raise HTTPException(422, "Preview cannot issue effects")
        self._pending.append((self._id(c.Event), type(record).__name__, record.model_dump(mode="json"), transition))
        return record

    def once(self, operation, body, apply):
        return apply()

    def response(self, result):
        changes = [{"type": kind, "id": row["id"], "version": row["version"], "reason": reason, "after": row}
                   for _, kind, row, reason in self._pending]
        return {**result, "preview": True, "changes": changes}
