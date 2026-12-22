"""Create and record a branch, without checking it out or replaying an uncertain effect."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

from fastapi import HTTPException

from .. import clocktime, gitmirror, memberships, termlib
from . import access, commands, contract as c, preview, registry, registry_facts, registry_folders, registry_refs
from . import workspace
from .graph import name
from .store import Store, refuse


def authorize(store, project):
    access.require(store, project, "create_resource")
    return registry.settings(store, project)


@contextmanager
def session(view, actor, body, *, write=False, policy=authorize):
    root = view.data_root
    with memberships.locked(root), Store.open(root, actor, view, write=write) as store:
        commands.check_actor(store, body)
        commands.admit(root, "ops_resource", body, store=store)
        yield store, policy(store, body["project"])


def replay(store, receipt):
    key = json.loads(receipt[1])["effect_id"]
    effect = store.get(c.Effect, key)
    if effect.status == "done":
        return {"resource_id": effect.result_id, "version": 1}
    if effect.status == "cancelled":
        prior = store.find(c.Effect, key, effect.version - 1)
        if prior and prior.status == "reconcile":
            refuse(c.ErrorCode.RECONCILIATION_REQUIRED, "Unknown outcome. Check the branch before a new request", 409)
        refuse(c.ErrorCode.OCCUPIED, "Branch name already exists or conflicts with nested refs", 409)
    if effect.status == "pending" and not store.needs_reconciliation(effect):
        return {"effect_id": key, "status": "pending"}
    refuse(c.ErrorCode.RECONCILIATION_REQUIRED, "Verify branch creation before proceeding", 409)


def repository(view, settings, body):
    project = termlib.registered_project_dirs(view.data_root).get(body["project"])
    selected = Path(name(body["repository"])) if "repository" in body else project
    if selected is None or not selected.is_absolute() or ".." in selected.parts:
        raise HTTPException(422, "Choose a repository")
    if selected != project:
        roots = set(map(Path, settings.create_roots))
        if not registry_facts.inside(selected, roots) or any(p.lower() == ".git" for p in selected.parts):
            refuse(c.ErrorCode.FORBIDDEN, "Repository outside project roots")
    return selected


def release_unknown(store, operation):
    """A ref, even at the planned commit, cannot prove that our Git created it."""
    for effect in store.all(c.Effect):
        if effect.operation != operation:
            continue
        if effect.status == "pending" and store.expire(effect):
            effect = store.get(c.Effect, effect.id)
        if effect.status == "reconcile":
            store.resolve(effect, "cancelled", None)


def operation_key(repo, ref):
    kind, path, name = registry.resource_key("branch", ref, str(repo))
    address = json.dumps([kind, os.path.normcase(path), name])
    return "create_branch:" + hashlib.sha256(address.encode()).hexdigest()


def reservation(store, repo, ref):
    operation = operation_key(repo, ref)
    for effect in store.all(c.Effect):
        if effect.operation != operation or effect.status in ("done", "cancelled"):
            continue
        if store.needs_reconciliation(effect):
            refuse(c.ErrorCode.RECONCILIATION_REQUIRED, "Verify the previous branch creation", 409)
        refuse(c.ErrorCode.OCCUPIED, "Branch creation in progress", 409)
    return operation


def inspect(repo, branch, ref):
    # rev-parse may also follow tags, remote-tracking refs and symbolic targets.
    workspace.check_branch(ref, registry_refs.branches(repo, all_refs=True))
    path = repo / ".git"
    for part in ("logs", "refs", "heads", *branch.split("/")[:-1]):
        path /= part
        try:
            with registry_folders.directory(path):
                pass
        except FileNotFoundError:
            return
    try:
        registry_refs.metadata(path / branch.split("/")[-1])
    except FileNotFoundError:
        pass


def run(view, actor, body):
    project = body["project"]
    branch = name(body.get("branch"))
    purpose = name(body.get("purpose"))
    if "expires_at" not in body or branch.startswith("refs/heads/") or termlib.cwd_has_controls(branch):
        raise HTTPException(422, "Choose a short branch name and expiry or null")
    ref = "refs/heads/" + branch
    if not gitmirror._is_valid_full_refname(ref.encode()):
        raise HTTPException(422, "Invalid branch name")
    request = {k: v for k, v in body.items() if k != "preview"}
    if not body.get("preview"):
        # A later conflict must not roll the expired claim back into service.
        with session(view, actor, body, write=True) as (store, cfg):
            store.check_receipt("ops_resource", request)
            release_unknown(store, operation_key(repository(view, cfg, body), ref))
    with session(view, actor, body) as (store, settings):
        _, receipt = store.check_receipt("ops_resource", request)
        if receipt:
            return replay(store, receipt)
        commands.check_cursor(store, body)
        repo = repository(view, settings, body)
        base = name(body.get("base") or settings.base)
        reservation(store, repo, ref)
        cursor = store.cursor
    try:
        inspect(repo, branch, ref)
        sha = workspace.branch_sha(repo, branch, base)
    except workspace.Occupied as conflict:
        # Another call with the same request may have won while Git was being inspected.
        with session(view, actor, body) as (store, _):
            _, receipt = store.check_receipt("ops_resource", request)
            if receipt:
                return replay(store, receipt)
        refuse(c.ErrorCode.OCCUPIED, str(conflict), 409)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        raise HTTPException(422, "Invalid repository, branch or base") from exc
    with session(view, actor, body, write=not body.get("preview")) as (store, current):
        _, receipt = store.check_receipt("ops_resource", request)
        if receipt:
            return replay(store, receipt)
        commands.check_cursor(store, body)
        if current != settings or repository(view, current, body) != repo:
            refuse(c.ErrorCode.VERSION_CONFLICT, "Repository settings changed", 409)
        try:
            registry.check_free(store, "branch", ref, str(repo))
        except workspace.Occupied as conflict:
            refuse(c.ErrorCode.OCCUPIED, str(conflict), 409)
        operation = reservation(store, repo, ref)
        if body.get("preview"):
            return preview.Preview(store).response({"cursor": cursor, "ref": ref, "base_sha": sha}, project)
        key = store._id(c.Effect)
        effect = c.Effect(id=key, object_id=key, operation=operation, status="claimed", lease_owner=actor,
                          lease_until=clocktime.now() + timedelta(seconds=2 * workspace.GIT_TIMEOUT_S))

        def reserve():
            store.claim(effect)
            return {"effect_id": key}

        store.once("ops_resource", request, reserve)

    status = "done"
    reason = ""
    try:
        workspace.create_branch(repo, branch, sha)
        if workspace.branch_head(repo, ref) != sha:
            status = "reconcile"
    except workspace.Occupied as conflict:
        reason = str(conflict)
        status = "cancelled"
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError):
        status = "reconcile"
    with session(view, actor, body, write=True) as (store, current):
        if status == "done" and (current != settings or registry.existing(store, "branch", ref, str(repo))):
            status = "reconcile"
        resource = None
        if status == "done":
            resource = registry.register(store, None, "branch", ref, str(repo), project=project, creator=actor,
                                         owner=actor, purpose=purpose, expires_at=body["expires_at"])
        if not store.finish(effect, status, resource.id if resource else None):
            refuse(c.ErrorCode.RECONCILIATION_REQUIRED, "Branch creation lease expired", 409)
    if resource:
        return {"resource_id": resource.id, "version": resource.version}
    if status == "cancelled":
        refuse(c.ErrorCode.OCCUPIED, reason, 409)
    refuse(c.ErrorCode.RECONCILIATION_REQUIRED, "Verify branch creation before proceeding", 409)
