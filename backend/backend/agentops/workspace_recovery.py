"""Check a saved workspace outside the journal lock without invoking Git."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from fastapi import HTTPException

from .. import gitmirror, termlib
from . import access, contract as c, existing_folder, mode, reasons, registry, registry_facts, registry_folders
from . import spawn_directory
from .store import Store


@dataclass(frozen=True)
class Binding:
    place: c.Workspace
    settings: c.ProjectSettings | None
    item: c.Item | None
    work: c.Work | None
    seat: c.Participation | None


def binding(store, place, seat=None):
    item = next((i for i in store.all(c.Item) if i.workspace_id == place.id), None)
    work_id = item.parameters.get("work") if item else None
    work = store.find(c.Work, work_id) if isinstance(work_id, str) else None
    for key in (*place.owned, *place.shared):
        resource = store.find(c.Resource, key)
        if resource and resource.kind == "worktree" and resource.project == place.project:
            # An existing workspace's checkout SHA is an observation, not its creation base.
            facts = registry.worktree_facts(resource, store.all(c.Workspace) if key in place.shared else [place])
            place = place.model_copy(update={"base_sha": facts["base_sha"]})
            break
    return Binding(place, registry.settings(store, place.project), item, work, seat)


def managed(store, row):
    agent = row.get("agent_id")
    if not agent or termlib.role_of(row) == "server":
        return None
    for seat in store.all(c.Participation):
        if seat.agent_id != agent or not seat.workspace_id:
            continue
        place = store.find(c.Workspace, seat.workspace_id)
        if not place or place.project != row.get("project") or place.workspace_type not in (
                "worktree", "directory", "existing"):
            continue
        saved = binding(store, place, seat)
        if saved.item and saved.item.session_id == row["id"]:
            return saved
        if not seat.left_at and row.get("cwd") == place.directory:
            return saved
    return None


def inspect(root, saved: Binding) -> c.WorkspaceState:
    place, settings = saved.place, saved.settings
    path = Path(place.directory)
    roots = existing_folder.allowed_roots(settings)
    allowed = registry_facts.inside(path, roots)
    if not allowed or not settings or not settings.registry:
        return "unknown"
    try:
        existing_folder.check_path(path, roots)
        # A missing volume or inaccessible root does not prove a lost copy.
        with registry_folders.directory(allowed):
            try:
                with registry_folders.directory(path):
                    pass
            except FileNotFoundError:
                return "missing"
        project = termlib.registered_project_dirs(root).get(place.project)
        if place.workspace_type == "worktree":
            if not place.repository:
                return "unknown"
            repository = registry.approved_repository(project, settings, Path(place.repository))
            roots.add(repository)
        folder = existing_folder.inspect_path(path, roots, project, bool(place.writer_id))
        identity = saved.item.parameters.get("directory_identity") if saved.item else None
        if not identity:
            return "unknown"
        if not spawn_directory.same_directory(identity, folder.identity):
            return "changed"
        repository = str(folder.repository) if folder.repository else None
        if (repository, folder.ref) != (place.repository, place.ref):
            return "changed"
        return "present"
    except (HTTPException, OSError, ValueError, RuntimeError, gitmirror.MirrorError):
        return "unknown"


def summary(root, saved):
    place, work = saved.place, saved.work
    state = inspect(root, saved)
    revision = work.revision if work else None
    sha = revision.sha if isinstance(revision, c.Code) and revision.repository == place.repository else place.base_sha
    lost = {"missing": reasons.text("temporary_workspace_lost" if place.temporary else "workspace_missing"),
            "changed": reasons.text("saved_workspace_changed"),
            "unknown": reasons.text("cannot_verify_saved_workspace")}.get(state)
    return {"workspace_id": place.id, "directory": place.directory, "temporary": place.temporary,
            "work_id": work.id if work else None, "task_id": work.task_id if work else None,
            "ref": place.ref, "last_sha": sha, "state": state,
            **({"reason": lost, **reasons.of(lost)} if lost else {})}


def preview(root, workspace_id):
    try:
        with Store.open(root, "operator", timeout_s=0) as store:
            saved = binding(store, store.get(c.Workspace, workspace_id))
        return summary(root, saved)
    except (HTTPException, ValueError, OSError):
        lost = reasons.text("workspace_record_unavailable")
        return {"workspace_id": workspace_id, "state": "unknown", "directory": "", "ref": None,
                "work_id": None, "task_id": None, "last_sha": None, "temporary": None,
                "reason": lost, **reasons.of(lost)}


def closing(root, live, candidates):
    if not any(row.get("agent_id") for row in live) or not mode.team_enabled(root):
        return
    try:
        with Store.open(root, "operator", timeout_s=0) as store:
            saved = [managed(store, row) for row in live]
        annotate(root, candidates, saved)
    except (HTTPException, ValueError, OSError):
        return


def annotate(root, rows, bindings):
    for row, saved in zip(rows, bindings, strict=True):
        if saved:
            row["workspace_check"] = summary(root, saved)


def entitled(store, saved, refs):
    seat, place = saved.seat, saved.place
    if (not seat or seat.left_at or not seat.session_ref or refs.get(seat.agent_id) != seat.session_ref
            or not access.active_member(store, seat.agent_id, seat.session_ref, place.project)):
        return False
    from .registry_transfer import existing_writer

    if (place.owned or existing_writer(store, place)) and place.writer_id != seat.agent_id:
        return False
    uses = {use.resource_id for use in store.all(c.Use)
            if use.workspace_id == place.id and use.agent_id == seat.agent_id and not use.ended_at}
    return all(key in uses for key in (*place.owned, *place.shared))


def check_restore(view, row, refs):
    root = view.data_root
    if termlib.role_of(row) == "server" or not mode.team_enabled(root):
        return None
    saved = None
    reason = c.ErrorCode.RECONCILIATION_REQUIRED
    if not Store.exists(root):
        return {"restore_status": "failed", "restore_reason": reason} if row.get("spawn_workspace") else None
    try:
        with Store.open(root, "operator", view) as store:
            saved = managed(store, row)
        if not saved:
            return None
        state = inspect(root, saved)
        if state == "present" and row.get("cwd") == saved.place.directory:
            with Store.open(root, "operator", view) as store:
                if saved == managed(store, row) and entitled(store, saved, refs):
                    return termlib.ConfirmedFolder(saved.place.directory)
                reason = c.ErrorCode.NO_MEMBERSHIP
    except (HTTPException, OSError, ValueError):
        # Ordinary resumes also pin their working directory.
        if saved is None and not row.get("spawn_workspace"):
            return None
    return {"restore_status": "failed", "restore_reason": reason}
