"""Register one observed address without opening the project inventory to its caller."""
import json
import os
from pathlib import Path

from fastapi import HTTPException

from .. import gitmirror
from . import commands, contract as c, existing_folder, preview, registry, registry_branch, registry_environment
from . import registry_facts, registry_folders, registry_refs, workspace
from .store import refuse


def authorize(store, project):
    if store.actor == "operator" or store.actor in registry.scan_recipients(store, project):
        return registry.settings(store, project)
    return registry_branch.authorize(store, project)


def selection(body):
    if "expires_at" not in body:
        raise HTTPException(422, "Choose an expiry or null")
    item = c.ScanCandidate(kind=body["kind"], address=body["address"], repository=body.get("repository"))
    if (not item.address or item.kind == "branch" and not item.repository
            or item.kind == "directory" and item.repository is not None):
        raise HTTPException(422, "Choose the address and repository of one resource")
    return item


def location(item, settings):
    value = item.repository if item.kind == "branch" else item.address
    path = Path(value)
    if str(path) != value or not registry_facts.inside(path, existing_folder.allowed_roots(settings)):
        raise HTTPException(422, "Choose a canonical address under a creation or scan root")
    return path


def confirm(item, settings, shared):
    roots = existing_folder.allowed_roots(settings)
    path = location(item, settings)
    try:
        existing_folder.check_path(path, roots)
        if item.kind == "branch":
            if item.address not in registry_refs.branches(path):
                raise HTTPException(422, "Branch not found")
        elif item.kind == "worktree":
            folder = existing_folder.inspect_path(path, roots, shared, False, require_commit=False)
            if not folder.repository or folder.repository == path:
                raise HTTPException(422, "Choose a linked worktree")
            if item.repository is not None and item.repository != str(folder.repository):
                raise HTTPException(422, "Worktree repository changed")
            return item.model_copy(update={"repository": str(folder.repository)}), folder.ref
        else:
            with registry_folders.directory(path) as fd:
                info = os.fstat(fd) if fd is not None else path.lstat()
                if not info.st_ino or existing_folder.is_project(path, shared, info):
                    raise workspace.InvalidWorkspace("Select a directory distinct from the project")
                if registry_folders.marker(path, fd) == "file":
                    raise HTTPException(422, "Choose worktree for a linked copy")
    except workspace.InvalidWorkspace as exc:
        raise HTTPException(422, str(exc)) from exc
    except (OSError, ValueError, RuntimeError, gitmirror.MirrorError) as exc:
        raise HTTPException(422, "Directory or repository missing or unsafe") from exc
    return item, None


def owner(store, body):
    if store.actor == "operator" and "to" not in body:
        return store.actor
    return registry_environment.target(store, body)[0]


def run(view, actor, body):
    project = body["project"]
    request = {k: v for k, v in body.items() if k != "preview"}
    with registry_branch.session(view, actor, body, policy=authorize) as (store, settings):
        _, receipt = store.check_receipt("ops_resource", request)
        if receipt and not body.get("preview"):
            return json.loads(receipt[1])
        commands.check_cursor(store, body)
        if receipt:
            result = json.loads(receipt[1])
            return preview.Preview(store).response(result | {"cursor": store.cursor}, project)
        item = selection(body)
        owner(store, body)
        registry_environment.registration(store, body)
        location(item, settings)
        try:
            registry.check_free(store, item.kind, item.address, item.repository)
        except workspace.Occupied as exc:
            refuse(c.ErrorCode.OCCUPIED, str(exc), 409)
        shared = registry.shared_directory(store, project) if item.kind != "branch" else None

    item, ref = confirm(item, settings, shared)
    with registry_branch.session(view, actor, body, policy=authorize, write=not body.get("preview")) as (current, latest):
        store = preview.Preview(current) if body.get("preview") else current

        def apply():
            commands.check_cursor(store, body)
            if latest != settings or (item.kind != "branch" and registry.shared_directory(current, project) != shared):
                refuse(c.ErrorCode.VERSION_CONFLICT, "Registry settings changed", 409)
            purpose, work_ids = registry_environment.registration(store, body)
            responsible = owner(store, body)
            if item.kind == "branch":
                registry_branch.reservation(store, Path(item.repository), item.address)
            try:
                resource = registry.register(store, None, item.kind, item.address, item.repository,
                                             project=project, creator=actor, owner=responsible, purpose=purpose, ref=ref,
                                             expires_at=body["expires_at"], work_ids=work_ids)
            except workspace.Occupied as exc:
                refuse(c.ErrorCode.OCCUPIED, str(exc), 409)
            return {"resource_id": resource.id, "version": resource.version}

        result = store.once("ops_resource", request, apply)
        if isinstance(store, preview.Preview):
            return store.response(result | {"cursor": current.cursor}, project)
        return result
