"""Registry policy and ownership transitions inside the launch transaction."""
from pathlib import Path

from . import contract as c
from .mode import flags
from .store import Store
from .workspace import InvalidWorkspace, Occupied


def settings(store: Store, project: str) -> c.ProjectSettings | None:
    matches = [s for s in store.all(c.ProjectSettings) if s.project == project]
    return matches[0] if len(matches) == 1 else None


def registry_enabled(root: Path, project: str) -> bool:
    return flags(root, project).registry


def check_free(store: Store, kind: str, address: str) -> None:
    kinds = {"worktree", "directory"} if kind in ("worktree", "directory") else {kind}
    if any(r.kind in kinds and r.address == address and r.status != "released"
           for r in store.all(c.Resource)):
        raise Occupied("Resource already registered")


def register(store: Store, item: c.Item, kind: str, address: str) -> c.Resource:
    check_free(store, kind, address)
    launch = store.get(c.Launch, item.launch_id)
    work = item.parameters.get("work")
    return store.add(c.Resource, "created", project=launch.project, kind=kind, address=address,
                     owner=item.coordinator_id, creator=launch.initiator, purpose=item.name,
                     created_at=c.timestamp(), status="active", work_ids=[work] if work else [])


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
