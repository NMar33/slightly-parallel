"""Registry policy and ownership transitions inside the launch transaction."""
from pathlib import Path

from . import contract as c
from .mode import flags
from .registry_transfer import edit as edit, stop_writer as stop_writer, transfer as transfer, workspace as workspace
from .store import Store
from .workspace import InvalidWorkspace, Occupied


def settings(store: Store, project: str) -> c.ProjectSettings | None:
    matches = [s for s in store.all(c.ProjectSettings) if s.project == project]
    return matches[0] if len(matches) == 1 else None


def registry_enabled(root: Path, project: str) -> bool:
    return flags(root, project).registry


def resource_key(kind: str, address: str, repository: str | None = None) -> tuple:
    # Workspace has already confirmed physical paths. Never follow a stored path again for comparison.
    if kind in ("worktree", "directory"):
        return "directory", Path(address)
    if kind == "branch":
        if repository is None:
            # Legacy repository:ref. Git forbids colons in refs, paths may contain them.
            prefix, separator, ref = address.rpartition(":")
            if separator and ref.startswith("refs/heads/"):
                repository, address = prefix, ref
        return kind, Path(repository) if repository else None, address
    return kind, address


def existing(store, kind, address, repository=None):
    key = resource_key(kind, address, repository)
    return next((r for r in store.all(c.Resource) if r.status != "released"
                 and resource_key(r.kind, r.address, r.repository) == key), None)


def check_free(store: Store, kind: str, address: str, repository: str | None = None) -> None:
    if existing(store, kind, address, repository):
        raise Occupied("Resource already registered")


def register(store: Store, item: c.Item | None, kind: str, address: str,
             repository: str | None = None, **fields) -> c.Resource:
    check_free(store, kind, address, repository)
    if item is not None:
        launch = store.get(c.Launch, item.launch_id)
        work = item.parameters.get("work")
        fields = dict(project=launch.project, owner=item.coordinator_id, creator=launch.initiator,
                      purpose=item.name, work_ids=[work] if work else [])
    return store.add(c.Resource, "created", kind=kind, address=address, created_at=c.timestamp(),
                     status="active", repository=repository, **fields)


def handover(store: Store, item: c.Item, agent: c.Agent, place: c.Workspace) -> None:
    if place.writer_id or place.owned != item.resource_ids:
        raise Occupied("Workspace ownership changed")
    if place.owned:
        store.edit(place, "ready", writer_id=agent.agent_id)
    for key in place.owned:
        resource = store.get(c.Resource, key)
        if resource.owner != item.coordinator_id or resource.status != "active":
            raise InvalidWorkspace("Resource ownership changed")
        store.edit(resource, "ready", owner=agent.agent_id)
        store.add(c.Use, "ready", resource_id=key, agent_id=agent.agent_id, workspace_id=place.id)


def require_owned(store, key, owner):
    from .store import refuse

    record = store.get(c.Resource, key)
    initial = 2 if record.kind == "worktree" else 1
    moves = sum(e.object_id == key and e.reason == "retry owner" for e in store.events())
    if record.status != "active" or record.owner != owner or record.version != initial + moves:
        refuse(c.ErrorCode.VERSION_CONFLICT, "Resource changed", 409)


def active_uses(store: Store, resource_id: str | None = None) -> list[c.Use]:
    return [use for use in store.all(c.Use) if use.ended_at is None
            and (resource_id is None or use.resource_id == resource_id)]


def remaining_users(uses) -> dict[str, int]:
    """Count people before applying reader-specific visibility to their use records."""
    users: dict[str, set[str]] = {}
    for use in uses:
        if use.ended_at is None:
            users.setdefault(use.resource_id, set()).add(use.agent_id)
    return {key: len(agents) for key, agents in users.items()}


def scan_state(store: Store, project: str) -> dict:
    """Use publication order, including when two checks share the same timestamp."""
    scans = {o.id: o for o in store.all(c.Observation)
             if o.source == "timer" and o.external_id == project and o.fact.startswith("scan:")}
    if scans:
        for event in reversed(store.events()):
            row = scans.get(event.object_id)
            if row is None:
                continue
            status, _, count = row.fact.removeprefix("scan:").partition(":")
            try:
                errors = int(count)
            except ValueError:
                errors = -1
            if status not in ("ok", "partial", "error", "not_run") or errors < 0:
                status, errors = "error", 1
            return {"at": row.at.isoformat(), "status": status, "errors": errors}
    return {"at": None, "status": "not_run", "errors": 0}
