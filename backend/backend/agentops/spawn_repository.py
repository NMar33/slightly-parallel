"""Resolve a new worktree against the same repositories as branch-only creation."""
import subprocess
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from .. import gitmirror, termlib
from . import contract as c, reasons, registry, spawn_directory, workspace
from .store import refuse


def creation_root(settings: c.ProjectSettings | None, request):
    if not settings or not settings.registry or not settings.create_roots:
        raise workspace.InvalidWorkspace("Enable Registry and choose a creation root")
    root = request.root or settings.create_roots[0]
    if root not in settings.create_roots:
        raise workspace.InvalidWorkspace("Unknown creation root")
    return settings, root


def selected(runner, settings):
    from . import registry_branch

    request = runner.spec.workspace
    body = {"project": runner.command.project}
    if request.repository:
        body["repository"] = request.repository
    repo = registry_branch.repository(runner.view_store, settings, body)
    return workspace.checked(repo)


def plan(repository, root, request, base):
    from . import registry_branch

    if not base:
        raise workspace.InvalidWorkspace("Choose a base for the new worktree")
    branch = request.branch
    ref = "refs/heads/" + branch
    if not workspace.valid_branch(branch):
        raise workspace.InvalidWorkspace("Choose a short branch name")
    try:
        registry_branch.inspect(repository, branch, ref)
    except workspace.Occupied:
        raise
    except (OSError, ValueError, RuntimeError, gitmirror.MirrorError) as exc:
        raise workspace.InvalidWorkspace("Cannot verify repository metadata") from exc
    return workspace.Worktree.plan(repository, root, request.path, branch, base)


def project_folder(root, project):
    registered = termlib.registered_project_dirs(root).get(project)
    if registered is None or not registered.is_absolute():
        raise workspace.InvalidWorkspace("Project directory unavailable")
    return workspace.checked(registered)


def facts(tree):
    return {"repository": str(tree.repository), "ref": tree.ref, "base_sha": tree.sha}


def model_fields(expected):
    return {k: v for k, v in expected.items() if k not in ("repository", "ref", "base_sha")}


def confirm(runner, tree):
    expected = runner.direct.get("expected", {})
    current = facts(tree)
    if current.keys().isdisjoint(expected):
        return  # Older previews included only model fields.
    changed = sorted(key for key, value in current.items() if expected.get(key) != value)
    if changed:
        runner.fields = changed
        refuse(c.ErrorCode.VERSION_CONFLICT, "Preview changed: " + ", ".join(changed), 409, fields=changed)


def check_free(store, tree):
    registry.check_free(store, "branch", tree.ref, str(tree.repository))
    registry.check_free(store, "worktree", str(tree.path))


def preview(runner, settings, snapshot):
    request = runner.spec.workspace
    if request.type not in ("worktree", "directory") or runner.problem:
        return {}
    try:
        project_folder(runner.root, runner.command.project)
        settings, root = creation_root(settings, request)
        if request.type == "directory":
            path = spawn_directory.destination(Path(root), request)
            spawn_directory.check_free(snapshot, path)
            return {}
        repo = selected(runner, settings)
        tree = plan(repo, Path(root), request, request.base or settings.base)
        check_free(snapshot, tree)
        return facts(tree)
    except workspace.Occupied as error:
        return {"error": c.ErrorCode.OCCUPIED, "reason": str(error)}
    except workspace.InvalidWorkspace as error:
        return {"failure": c.LaunchFailure.INVALID_WORKSPACE, "reason": str(error)}
    except (OSError, ValueError, subprocess.SubprocessError):
        reason = (reasons.text("directory_changed_unavailable") if request.type == "directory"
                  else reasons.text("cannot_verify_repository_base"))
        return {"failure": c.LaunchFailure.INVALID_WORKSPACE, "reason": reason}
    except HTTPException as error:
        detail: Any = error.detail
        if isinstance(detail, dict):
            return {"error": detail["code"], "reason": detail["reason"]}
        return {"failure": c.LaunchFailure.INVALID_WORKSPACE, "reason": str(error.detail)}
