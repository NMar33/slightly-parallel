"""Use an existing directory without transferring responsibility for it."""
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from .. import termlib
from . import access, contract as c, existing_folder, mode, registry, registry_facts, registry_lifetime
from .spawn_directory import DirectoryChanged, same_directory
from .workspace import InvalidWorkspace, Occupied, checked, relative_directory


def pending(store, place):
    """An interrupted launch keeps its claim until reconciliation."""
    return next((item for item in store.all(c.Item) if item.workspace_id == place.id and (
        item.stage not in ("failed", "ready") or item.stage == "failed" and (
            item.reconciliation or item.error == c.ErrorCode.RECONCILIATION_REQUIRED))), None)


def free(store, resource, *, skip=None, folder=None):
    for place in store.all(c.Workspace):
        if place.id == skip or resource.id not in (*place.owned, *place.shared):
            continue
        launch = pending(store, place)
        if place.writer_id or (launch and (place.owned or launch.parameters["workspace"].get("access") == "writer")):
            raise Occupied("Workspace already has a writer")
        if folder and resource.id in place.owned:
            if place.directory != str(folder.path) or (place.ref and (
                    place.ref != folder.ref or place.base_sha != folder.sha)):
                raise InvalidWorkspace("Managed workspace branch or base revision changed")
            original = next((i for i in store.all(c.Item) if i.workspace_id == place.id), None)
            if original and place.workspace_type == "directory" and (
                    not same_directory(original.parameters.get("directory_identity"), folder.identity)):
                raise InvalidWorkspace("Managed directory changed")
        from .registry_transfer import existing_writer
        if registry_lifetime.needs_stop(store, place, writer=bool(place.owned or existing_writer(store, place))):
            raise Occupied("Confirm writer shutdown after operator input")


def resource_at(store, project, request):
    if request.resource_id:
        item = store.find(c.Resource, request.resource_id)
    else:
        if not request.root or Path(request.root) not in existing_folder.allowed_roots(registry.settings(store, project)):
            return None
        try:
            child = Path(".") if request.path == "." else relative_directory(request.path)
        except InvalidWorkspace:
            return None
        item = registry.existing(store, "directory", str(Path(request.root) / child))
    if item and item.project == project and item.kind in ("directory", "worktree"):
        return item
    return None


def describe(store, resource, agent=None):
    uses = (u for u in registry.active_uses(store, resource.id) if u.agent_id != agent)
    return {"owner_id": access.visible_agent(store.view_store, resource.owner, resource.project),
            "remaining_users": registry.remaining_users(uses).get(resource.id, 0)}


def details(store, item):
    data = item.parameters.get("workspace", {})
    if data.get("type") != "existing" or item.error not in (None, c.ErrorCode.OCCUPIED):
        return {}
    from .spawn import Place
    project = store.get(c.Launch, item.launch_id).project
    if not mode.flags(store.view_store.data_root, project, store=store).registry:
        return {}
    place = store.find(c.Workspace, item.workspace_id) if item.workspace_id else None
    if place:
        resource = next((r for key in place.shared if (r := store.find(c.Resource, key))
                         and r.kind in ("directory", "worktree") and r.address == place.directory), None)
    else:
        resource = resource_at(store, project, Place.model_validate(data))
    return describe(store, resource, item.agent_id) if resource and resource.project == project else {}


def select(store, runner, directory):
    project = runner.command.project
    request = runner.spec.workspace
    cfg = registry.settings(store, project)
    if not cfg or not mode.flags(runner.root, project, store=store).registry:
        raise InvalidWorkspace("Enable Registry and choose an existing folder")
    resource = resource_at(store, project, request)
    if request.resource_id:
        if not resource:
            raise InvalidWorkspace("Registered folder unavailable")
        store.expect(resource, request.resource_version)
        path = Path(resource.address)
        root = registry_facts.inside(path, existing_folder.allowed_roots(cfg))
        if not root:
            raise InvalidWorkspace("Registered folder outside allowed roots")
        relative = str(path.relative_to(root))
    else:
        root, relative = Path(request.root), request.path
    folder = existing_folder.inspect(cfg, directory, root, relative, writer=request.access == "writer")
    kind = "worktree" if folder.repository and folder.repository != folder.path else "directory"
    if resource:
        registry_lifetime.available(store, resource)
        if (resource.discrepancy or resource.kind != kind or Path(resource.address) != folder.path
                or resource.repository and Path(resource.repository) != folder.repository):
            raise InvalidWorkspace("Registered workspace has changed")
        if request.access == "writer":
            free(store, resource, folder=folder, skip=getattr(getattr(runner, "item", None), "workspace_id", None))
    else:
        registry.check_free(store, kind, str(folder.path))
    return cfg, folder, kind, resource


def preview(store, runner):
    request = runner.spec.workspace
    if request.type != "existing" or runner.problem:
        return {}
    project = runner.command.project
    try:
        directory = termlib.registered_project_dirs(runner.root).get(project)
        if not directory:
            raise InvalidWorkspace("Project unavailable")
        _, _, _, resource = select(store, runner, checked(directory))
        return describe(store, resource) if resource else {}
    except Occupied as error:
        resource = resource_at(store, project, request)
        return {"error": c.ErrorCode.OCCUPIED, "reason": str(error),
                **(describe(store, resource) if resource else {})}
    except InvalidWorkspace as error:
        return {"failure": c.LaunchFailure.INVALID_WORKSPACE, "reason": str(error)}
    except HTTPException as error:
        detail: Any = error.detail
        if not isinstance(detail, dict) or "code" not in detail:
            raise
        return {"error": detail["code"], "reason": detail["reason"]}


def prepare(runner, *, resuming=None):
    from contextlib import nullcontext
    with nullcontext(resuming) if resuming is not None else runner.transaction() as store:
        cfg, folder, kind, resource = select(store, runner, runner.directory)
        runner.policy_version = cfg.version
        runner.verify_access(store)
        runner.folder = folder
        runner.settings = cfg
        item = runner.item
        if item.workspace_id:
            place = store.get(c.Workspace, item.workspace_id)
            if (not resource or place.shared != [resource.id] or place.writer_id or place.owned
                    or not same_directory(runner.identity, folder.identity) or place.directory != str(folder.path)
                    or (place.repository, place.ref, place.base_sha) != git_info(folder)):
                raise DirectoryChanged()
        else:
            if not resource:
                launch = store.get(c.Launch, item.launch_id)
                resource = registry.register(store, None, kind, str(folder.path), project=launch.project,
                                             repository=git_info(folder)[0], owner=launch.initiator,
                                             ref=folder.ref if kind == "worktree" else None,
                                             creator=launch.initiator, purpose=runner.spec.workspace.purpose,
                                             work_ids=[runner.spec.work] if runner.spec.work else [])
            place = store.add(c.Workspace, "existing", project=resource.project, workspace_type="existing",
                              directory=str(folder.path), shared=[resource.id], repository=git_info(folder)[0],
                              ref=folder.ref, base_sha=folder.sha)
        if resuming is not None:
            return place
        runner.identity = list(folder.identity)
        runner.item = store.edit(item, "preparing", stage="preparing", reason=None, workspace_id=place.id,
                                 parameters=runner.parameters())
        return place


def git_info(folder):
    return str(folder.repository) if folder.repository else None, folder.ref, folder.sha


def verify(runner):
    folder = runner.folder
    settings = runner.settings
    roots = existing_folder.allowed_roots(settings)
    root = registry_facts.inside(folder.path, roots)
    if root is None or existing_folder.inspect(settings, runner.directory, root, str(folder.path.relative_to(root)),
                                               writer=runner.spec.workspace.access == "writer") != folder:
        raise DirectoryChanged()


def ready(store, runner, place, agent):
    resource = store.get(c.Resource, place.shared[0])
    registry_lifetime.available(store, resource)
    if resource.discrepancy:
        raise DirectoryChanged()
    if runner.spec.workspace.access == "writer":
        free(store, resource, skip=place.id)
        store.edit(place, "ready", writer_id=agent.agent_id)
    store.add(c.Use, "ready", resource_id=resource.id, agent_id=agent.agent_id, workspace_id=place.id)


def transfer_free(store, resource, place):
    from .store import refuse
    try:
        free(store, resource, skip=place.id)
    except Occupied as exc:
        refuse(c.ErrorCode.OCCUPIED, str(exc), 409)


def replace_user(store, place, old, new, active, writer):
    from .registry_transfer import uncertain
    resource = registry.existing(store, "directory", place.directory)
    if not resource or resource.project != place.project or resource.id not in place.shared or resource.discrepancy:
        uncertain("Workspace resource changed")
    registry_lifetime.available(store, resource)
    uses = [u for u in active if u.workspace_id == place.id and u.resource_id == resource.id]
    if len(uses) != 1 or uses[0].agent_id != old.agent_id:
        uncertain("Workspace use changed")
    if writer:
        transfer_free(store, resource, place)
    store.edit(uses[0], "transferred", ended_at=c.timestamp())
    store.add(c.Use, "transferred", resource_id=resource.id, workspace_id=place.id, agent_id=new.agent_id)
    return store.edit(place, "transferred", writer_id=new.agent_id if writer else None)
