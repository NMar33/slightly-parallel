"""Registry policy and ownership transitions inside the launch transaction."""
from itertools import chain
from pathlib import Path

from .. import termlib
from . import contract as c
from .mode import flags
from .registry_transfer import edit as edit, stop_writer as stop_writer, transfer as transfer, workspace as workspace
from .store import Store
from .workspace import InvalidWorkspace, Occupied


def approved_repository(project, settings, selected):
    from fastapi import HTTPException

    from . import registry_facts
    from .store import refuse

    if selected is None or not selected.is_absolute() or ".." in selected.parts:
        raise HTTPException(422, "Choose a repository")
    if selected != project:
        roots = set(map(Path, settings.create_roots)) if settings else set()
        if not registry_facts.inside(selected, roots) or any(p.lower() == ".git" for p in selected.parts):
            refuse(c.ErrorCode.FORBIDDEN, "Repository outside project roots")
    return selected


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
        place = item.parameters.get("workspace")
        fields = dict(project=launch.project, owner=item.coordinator_id, creator=launch.initiator,
                      purpose=item.name, work_ids=[work] if work else [],
                      expires_at=place.get("expires_at") if isinstance(place, dict) else None)
    return store.add(c.Resource, "created", kind=kind, address=address, created_at=c.timestamp(),
                     status="active", repository=repository, **fields)


def handover(store: Store, item: c.Item, agent: c.Agent, place: c.Workspace) -> None:
    if place.writer_id or place.owned != item.resource_ids:
        raise Occupied("Workspace ownership changed")
    if place.owned:
        store.edit(place, "ready", writer_id=agent.agent_id)
    for key in place.owned:
        resource = store.get(c.Resource, key)
        if resource.owner != item.coordinator_id or resource.status not in c.LIVE_STATUSES:
            raise InvalidWorkspace("Resource ownership changed")
        store.edit(resource, "ready", owner=agent.agent_id, status="active", notification_key=None)
        store.add(c.Use, "ready", resource_id=key, agent_id=agent.agent_id, workspace_id=place.id)


def worktree_facts(resource: c.Resource, places):
    """Only the original owning workspace knows the base used at creation."""
    owner = next((p for p in places if resource.id in p.owned and p.project == resource.project), None)
    if owner:
        return {"ref": owner.ref, "base_sha": owner.base_sha}
    return {"ref": resource.ref, "base_sha": None}


def require_owned(store, key, owner):
    from .store import refuse

    record = store.get(c.Resource, key)
    initial = 2 if record.kind == "worktree" else 1
    # A deadline can pass during checkout or while a failed launch awaits retry.
    reasons = [e.reason for e in store.events() if e.object_id == key]
    review = record.status == "review" and record.expires_at is not None and reasons.count("expired") == 1
    expected = initial + reasons.count("retry owner") + int(review)
    if (record.status != "active" and not review) or record.owner != owner or record.version != expected:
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


def scan_recipients(store: Store, project: str) -> set[str]:
    """Use the same current coordinator sessions for Soft and candidate visibility."""
    from . import pool

    if not store.view_store:
        return set()
    enabled = flags(store.view_store.data_root, project, store=store)
    if not enabled.team or not enabled.registry:
        return set()
    return {seat.agent_id for hub, team in pool.coordinating_hubs(store) if project in team.projects
            for seat in pool.eligible(store, project, hub)}


def _scans(store: Store, project: str, *, visible_roots: set[str] | None = None):
    """Use publication order, including when two checks share the same timestamp."""
    scans = {o.id: o for o in store.all(c.Observation)
             if o.source == "timer" and o.external_id == project and o.fact.startswith("scan:")}
    if scans:
        config = settings(store, project) if visible_roots is not None else None
        for event in reversed(store.events()):
            # Do not reinterpret an older inventory under a newly allowed parent.
            if config and event.object_id == config.id and visible_roots is not None:
                previous = store.find(c.ProjectSettings, config.id, event.version - 1)
                visible_roots.intersection_update(previous.scan_roots if previous else ())
            if event.object_id in scans:
                yield scans[event.object_id]


def scan_candidates(store: Store, project: str, *, scans=None) -> list[c.ScanCandidate] | None:
    rows = _scans(store, project) if scans is None else scans
    return next((row.candidates for row in rows if row.candidates is not None), None)


def in_scan_roots(item: c.ScanCandidate, roots: list[str]) -> bool:
    """Inventory examines the root itself or its immediate children. Never follow paths on read."""
    def covered(value):
        if not value:
            return False
        path = Path(value)
        return (path.is_absolute() and ".." not in path.parts
                and any(root in (path, path.parent) for root in map(Path, roots)))

    if item.kind == "branch":
        return covered(item.repository)
    return covered(item.address) and (item.repository is None or covered(item.repository))


def shared_directory(store: Store, project: str) -> Path | None:
    root = getattr(store.view_store, "data_root", None)
    shared = termlib.registered_project_dirs(root).get(project) if root else None
    if shared is None:
        return None
    # Resolve only the trusted Setup entry, never an address from a saved scan.
    try:
        return shared.resolve(strict=True)
    except (OSError, ValueError, RuntimeError):
        return shared


def scan_state(store: Store, project: str) -> dict:
    config = settings(store, project)
    roots = set(config.scan_roots if config else ())
    scans = _scans(store, project, visible_roots=roots)
    row = next(scans, None)
    if row is None:
        return {"at": None, "status": "not_run", "errors": 0}
    status, _, count = row.fact.removeprefix("scan:").partition(":")
    try:
        errors = int(count)
    except ValueError:
        errors = -1
    if status not in c.SCAN_STATUSES or errors < 0:
        status, errors = "error", 1
    result: dict = {"at": row.at.isoformat(), "status": status, "errors": errors}
    if store.actor == "operator" or store.actor in scan_recipients(store, project):
        candidates = scan_candidates(store, project, scans=chain((row,), scans))
        if candidates is not None:
            allowed = list(roots)
            from .registry_facts import address_key
            live = {address_key(r) for r in store.all(c.Resource)
                    if r.project == project and r.status in c.LIVE_STATUSES}
            live.add(("directory", shared_directory(store, project)))
            result["candidates"] = [item.model_dump(mode="json") for item in candidates
                                    if address_key(item) not in live and in_scan_roots(item, allowed)]
    return result
