"""Transfer one hub seat. The Registry adapter alone attests writer shutdown."""
from contextlib import contextmanager, nullcontext

from fastapi import HTTPException

from .. import msgdeliver, termlib
from . import access, mode, permissions, pool, reasons, requests, roles, slots
from . import contract as c
from .registry_transfer import chat_of
from .terminal_cwd import occupied_pane
from .store import refuse


def terminal_id(store, seat):
    """The terminal whose input a replacement freezes. A helper's counts here too: without it nothing would
    be frozen. ``tab`` leaves helpers out, for theirs is never closed."""
    meta = msgdeliver.chat_meta(store.view_store.data_root, seat.agent_id)
    if (meta and meta.get("agent_id") == seat.agent_id and meta.get("session_ref") == seat.session_ref):
        return meta.get("terminal")
    return None


def presence(root, hub, seat, seen=None):
    """What is known of the previous session. Reads every terminal: never under the journal's lock."""
    from .registry_transfer import stopped
    from .spawn_reconcile import live_agent

    meta = msgdeliver.chat_meta(root, seat.agent_id) or {}
    ended, why = None, reasons.text("stop_unconfirmed")
    if hub and meta.get("session_ref") == seat.session_ref:
        try:
            if (live_agent(root, hub, seat.agent_id, meta.get("tool"))
                    or termlib.running_resume_refs({seat.session_ref})):
                ended, why = False, reasons.text("previous_agent_still_running")
            elif stopped(root, hub, seat, meta.get("project"), seen):
                return {"session_stopped": True}
        except (HTTPException, OSError, RuntimeError, ValueError):
            pass
    return {"session_stopped": ended, "stop_reason": why, **reasons.named("stop_reason", why)}


def tab(root, seat):
    """The terminal this participant's chat is recorded in, while Slightly Parallel still keeps it."""
    meta = chat_of(root, seat) or {}
    return termlib.get(root, str(meta.get("terminal") or ""))


def nothing_beside(pane_pid):
    """A pane's shell runs one job only: no build in the background, no second chat over a suspended one.
    A pane without a shell is the agent's program itself."""
    import psutil

    shell = psutil.Process(pane_pid)
    return shell.name().lstrip("-") not in termlib.SHELLS or len(shell.children()) == 1


def closable(root, row, seat):
    """Whether closing this terminal is proven to end nothing but the participant.

    True for a terminal where nothing runs, for an idle shell, and for the very program the participant's
    hooks ran in when the shell runs nothing beside it. A terminal keeps the agent's id after the agent left, so the id proves nothing: the
    operator may have started a build there, or a new chat that has not spoken yet. What cannot be read
    is not proven. A typed but unsent line does not count, as it does in «Close unneeded» (closeList.ts):
    there the program picks the tabs, here the operator names one and is warned."""
    if row["state"] in ("ended", "asleep"):
        return True
    if row.get("backend") != "tmux":
        return False
    if row.get("idle_shell") is True:
        return True
    try:
        cli = (chat_of(root, seat) or {}).get("tool") or ""
        if not termlib.live_agent_program(row.get("program"), row["state"], seat.agent_id, cli=cli):
            return False
        pid = occupied_pane(root, row["id"], seat.agent_id)
        return pid is not None and nothing_beside(pid)
    except Exception:  # noqa: BLE001 — a process table that cannot be read proves nothing
        return False


def stop(view, data, hub):
    """Close the participant's terminal at the operator's word, then say whether the exit is proven.

    The terminal is found here, never named by the page. A program the agent detached from its terminal
    is not seen by this check, nor by any other."""
    from .registry_transfer import last_seen, stopped
    from .store import Store

    root, project = view.data_root, data["project"]
    with Store.open(root, "operator", view) as store:
        seat = store.get(c.Participation, data["participation_id"])
        authorize(store, project, seat)
        store.expect(seat, data.get("expected_version"))
    if kept := tab(root, seat):
        sid = kept["id"]
        row = hub.listed(root, sid, fresh_links=True)
        if row.get("agent_id") not in (None, "", seat.agent_id):
            refuse(c.ErrorCode.OCCUPIED, "Another agent works in this terminal", 409)
        if not closable(root, row, seat):
            refuse(c.ErrorCode.OCCUPIED, "Another program runs in this terminal", 409)
        # The hub compares these again under the terminal's lock and records a confirmed exit.
        hub.close(root, sid, expected={key: row[key] for key in ("state", "program", "agent_id", "idle_shell")})
    with Store.open(root, "operator", view) as store:
        seen = last_seen(store, seat)
    if stopped(root, hub, seat, (chat_of(root, seat) or {}).get("project"), seen):
        return {"stopped": True}
    why = reasons.text("stop_unconfirmed")
    return {"stopped": False, "reason": why, **reasons.of(why)}


def drop_copy_advice(preview):
    """The folder itself goes over when its writer has stopped or need not stop. No copy is needed."""
    if preview["session_stopped"] or not preview["stop_required"]:
        preview["next_step"] = None
        preview.pop("next_step_code", None)


def barrier(view, actor, data, hub):
    """Validate before revoking input. Never take a terminal lock under the writer lock."""
    from importlib import import_module
    from .commands import check_actor
    from .preview import Preview
    from .store import Store

    with Store.open(view.data_root, actor, view) as store:
        check_actor(store, data)
        if store.check_receipt("ops_replace", data)[1]:
            return nullcontext()
        replace(Preview(store), data | {"preview": True}, hub)
        old = pool.seat_of(store, data["project"], slots.needed(data, "slot", "participation_id"), team_id=data.get("team_id"))
        sid = terminal_id(store, old)
    if not sid:
        return nullcontext()
    try:
        mirrors = import_module(".mirrors", __package__)
    except ModuleNotFoundError:
        refuse(c.ErrorCode.RECONCILIATION_REQUIRED, "Input arbitration unavailable", 409)
    return frozen(mirrors, hub, sid, data["project"], view, old.id)


@contextmanager
def frozen(mirrors, hub, sid, project, view, seat_id):
    with mirrors.freeze(hub, sid, project, root=view.data_root) as revision:
        if type(revision) is not int:
            refuse(c.ErrorCode.RECONCILIATION_REQUIRED, "Terminal revision unavailable", 409)
        yield sid, revision, seat_id


def registry_api():
    from importlib import import_module

    try:
        registry = import_module(".registry", __package__)
        if all(hasattr(registry, name) for name in ("workspace", "stop_writer", "transfer")):
            return registry
        refuse(c.ErrorCode.RECONCILIATION_REQUIRED, "Workspace verification unavailable", 409)
    except ModuleNotFoundError:
        refuse(c.ErrorCode.RECONCILIATION_REQUIRED, "Workspace verification unavailable", 409)


def authorize(store, project, old, target=None):
    hub = pool.address(store, project, old.hub_id, issuing=False)
    team = store.get(c.Team, hub.team_id)
    access.require(store, project, "graph", team_id=team.id, replacing=old)
    if hub.purpose == "coordinate" and store.actor != "operator":
        manager = pool.address(store, project, hub.manager_id) if hub.manager_id else None
        if (not manager or store.actor in (old.agent_id, target)
                or not pool.eligible(store, project, manager, store.actor)):
            refuse(c.ErrorCode.FORBIDDEN, "Only the managing hub or operator may replace a coordinator")
    old_role = roles.visible(store, project, old.agent_id, old.session_ref) if old.session_ref else None
    access.require(store, project, "graph", team_id=team.id, replacing=old, role_id=old_role.role_id if old_role else "")
    if old.left_at:
        raise HTTPException(409, "Participation ended")
    return hub, team, old_role


def project_place(store, old, project):
    if not old.workspace_id:
        return None
    place = store.get(c.Workspace, old.workspace_id)
    if place.project != project:
        refuse(c.ErrorCode.FORBIDDEN, "Workspace outside project")
    if place.workspace_type == "existing":
        return None
    if not place.owned and not place.writer_id and not place.repository and not place.ref and not any(
            store.get(c.Workspace, place.id, version).writer_id for version in range(1, place.version)):
        return place
    return None


def transferable(shared):
    if shared:
        refuse(c.ErrorCode.FORBIDDEN, reasons.text("shared_project_directory"), 409)


def add_actions(store, project, old, actions):
    options = actions[old.id] = c.Actions()
    hub = actions[old.hub_id]
    try:
        authorize(store, project, old)
    except HTTPException as exc:
        options.blocked["replace"] = requests.action_block(exc.detail)
        if "replace" not in hub.allowed:
            hub.blocked["replace"] = options.blocked["replace"]
        return
    options.allowed.append("replace")
    if "replace" not in hub.allowed:
        hub.allowed.append("replace")
        hub.blocked.pop("replace", None)
    try:
        transferable(project_place(store, old, project))
    except HTTPException as exc:
        options.blocked["transfer"] = requests.action_block(exc.detail)


def replace(store, data, terminal, frozen_sid=None):
    project, target = data["project"], data["to"]
    old = pool.seat_of(store, project, slots.needed(data, "slot", "participation_id"), team_id=data.get("team_id"))
    hub, team, old_role = authorize(store, project, old, target)
    store.expect(old, data.get("expected_version"))
    if not data.get("preview") and terminal_id(store, old) != frozen_sid:
        refuse(c.ErrorCode.RECONCILIATION_REQUIRED, "Terminal changed during handover", 409)
    if old.agent_id == target or target == store.actor:
        raise HTTPException(409, "Choose another participant")
    if type(data.get("transfer", True)) is not bool:
        raise HTTPException(422, "Choose whether to transfer the workspace")
    if any(p.hub_id == hub.id and p.agent_id == target and not p.left_at for p in store.all(c.Participation)):
        raise HTTPException(409, "Already participating")
    meta = access.member(store.view_store, target, project)
    if not meta or meta.get("helper"):
        refuse(c.ErrorCode.NO_MEMBERSHIP, "Choose a captured member")
    session = meta["session_ref"]
    role = roles.visible(store, project, target, session)
    if data.get("role_id"):
        role = promote(store, data, team, role, session, old)
    access.require(store, project, "graph", team_id=team.id, replacing=old, role_id=role.role_id if role else "")
    if hub.role_ids and (not role or role.role_id not in hub.role_ids):
        raise HTTPException(409, "Role incompatible with hub")
    shared = project_place(store, old, project)
    if data.get("transfer"):
        transferable(shared)
    new = store.add(c.Participation, "replacement", agent_id=target, session_ref=session,
                    hub_id=hub.id, joined_at=c.timestamp(), availability="available", capacity=old.capacity,
                    workspace_id=shared.id if shared else None)
    unfinished = any(j.participation_id == old.id and j.status not in c.ENDED
                     for j in store.all(c.Assignment))
    reviews = {r.id for r in store.all(c.Request) if r.to_hub == old.hub_id}
    reviewing = any(a.executor == old.agent_id and a.status != "closed" and a.request_id in reviews
                    for a in store.all(c.Attempt))
    place = None
    registry = mode.flags(store.view_store.data_root, project, store=store).registry
    moving = bool(not shared and old.workspace_id and registry and data.get("transfer", True))
    for binding in (old_role, role):
        role_id = binding.role_id if binding else ""
        if unfinished or reviewing:  # The work may lie in any project of the team, the workspace only in this one.
            access.require(store, project, "transfer", team_id=team.id, replacing=old, role_id=role_id, work_only=True)
        if moving:
            access.require(store, project, "transfer", team_id=team.id, replacing=old, role_id=role_id)
    separate = reasons.text("use_separate_copy")
    if unfinished and not shared and not moving and not data.get("preview") and data.get("transfer", True):
        refuse(c.ErrorCode.RECONCILIATION_REQUIRED, separate, 409, separate_copy=True)
    if moving:
        try:
            place = move_workspace(store, old, new, terminal, data)
        except HTTPException as error:
            if error.status_code == 409 and isinstance(error.detail, dict):
                raise HTTPException(409, {**error.detail, "separate_copy": True, "next_step": separate}) from error
            raise
    ended = [g for g in store.all(c.Grant) if g.participation_id == old.id and not g.revoked_at]
    dependent = {key for g in ended for key in permissions.dependents(store, g.id)}
    store.edit(old, "replaced", left_at=c.timestamp())
    for grant in ended:
        store.edit(grant, "participation ended", revoked_at=c.timestamp())
    issued = None
    if "grant" in data:
        issued = permissions.issue(store, project, target, session, data["grant"] | {"participation_id": new.id}).id
    jobs, returned = obligations(store, old, new, data)
    saved = store.edit(team, "replaced")
    pool.dispatch(store, project)
    notice = None if registry else reasons.text("resources_stay_registry_off")
    if shared:
        notice = reasons.text("previous_participant_can_write")
    next_step = separate if unfinished and not shared and (not moving or data.get("preview")) else None
    previous = old.agent_id if pool.present(store, team, old) else None
    return {"participation_id": new.id, "previous": previous, "to": target, "team_id": team.id,
            "version": saved.version, "projects": team.projects, "assignments": jobs, "requests": returned,
            "separate_copy": bool(unfinished and not shared and not moving),
            "stop_required": bool(moving and place and place["writer"] and data.get("preview")),
            "next_step": next_step, **reasons.named("next_step", next_step),
            "resource_notice": notice, **reasons.named("resource_notice", notice), "session_stopped": None,
            "workspace": place, "grant_id": issued, "ended": [g.id for g in ended],
            "dependent_ids": sorted(dependent), "awaiting_acceptance": bool(jobs)}


def promote(store, data, team, previous, session, old):
    project, target = data["project"], data["to"]
    key = data["role_id"]
    access.require(store, project, "graph", team_id=team.id, replacing=old, role_id=key)
    if previous:
        access.require(store, project, "graph", team_id=team.id, replacing=old, role_id=previous.role_id)
        if "role_version" in data:      # The page names what it showed. An agent names the place alone.
            store.expect(previous, data["role_version"])
    if not previous or previous.role_id != key:
        seats = {s.id for s in store.all(c.Participation) if s.agent_id == target and not s.left_at}
        if (any(j.participation_id in seats and j.status not in c.ENDED
                for j in store.all(c.Assignment))
                or any(a.executor == target and a.status != "closed" for a in store.all(c.Attempt))):
            raise HTTPException(409, "Resolve existing assignments before promotion")
    return roles.assign(store, target, session, key, {}, expected_version=data.get("role_version"),
                        check_expected="role_version" in data)


def move_workspace(store, old, new, terminal, data):
    from .registry_transfer import existing_writer

    api = registry_api()
    place = api.workspace(store, old)
    if not place or place.project != data["project"] or any(
            p.id != old.id and not p.left_at and p.workspace_id == old.workspace_id
            for p in store.all(c.Participation)):
        refuse(c.ErrorCode.OCCUPIED, "Separate shared workspace before transfer", 409)
    store.expect(place, data.get("workspace_version"))
    # A reader hands over its use of an existing folder. It never had the right to write.
    reader = place.workspace_type == "existing" and not existing_writer(store, place)
    if not data.get("preview"):
        stopped = api.stop_writer(store, old, expected_version=place.version, hub=terminal)
        if stopped.id != place.id or stopped.writer_id is not None:
            refuse(c.ErrorCode.RECONCILIATION_REQUIRED, "Stop unconfirmed", 409)
        place = api.transfer(store, old, new, expected_version=stopped.version)
        if place.id != old.workspace_id or place.writer_id != (None if reader else new.agent_id):
            refuse(c.ErrorCode.RECONCILIATION_REQUIRED, "Transfer unconfirmed", 409)
    store.edit(new, "workspace", workspace_id=place.id)
    return {"id": place.id, "writer": place.writer_id, "owned": place.owned, "shared": place.shared}


def obligations(store, old, new, data):
    jobs, returned = [], []
    for job in store.all(c.Assignment):
        if job.participation_id != old.id or job.status in c.ENDED:
            continue
        scope = store.get(c.Work, job.work_id).project
        if not pool.valid(store, scope, new):
            refuse(c.ErrorCode.NO_MEMBERSHIP, reasons.text("successor_outside_project", project=scope))
        store.edit(job, "handover", status="cancelled", reason=reasons.text("replaced"))
        successor = store.add(c.Assignment, "handover", participation_id=new.id, work_id=job.work_id,
                              status="sent", start="wait", reason=data.get("brief") or reasons.text("handover"))
        jobs.append(successor.id)
        for request in store.all(c.Request):
            if request.assignment_id == job.id and request.status in ("queued", "assigned", "handover", "escalated"):
                store.edit(request, "handover", assignment_id=successor.id)
    tried = pool.attempts_by_request(store)
    for request in store.all(c.Request):
        attempt = pool.active(store, request, tried)
        if request.to_hub == old.hub_id and attempt and attempt.executor == old.agent_id:
            pool.close(store, attempt, "handover", outcome="transferred")
            store.edit(request, "handover", status="queued")
            returned.append(request.id)
    return jobs, returned


def holder(store, request, seats):
    """Who of these holds the work a review was asked for: its assignment, or after a handover the one that took it on."""
    here = {seat.id: seat for seat in seats}
    later = [job for job in store.all(c.Assignment) if job.work_id == request.work_id and job.status not in c.ENDED]
    jobs = [store.get(c.Assignment, request.assignment_id), *reversed(later)]
    return next((here[job.participation_id] for job in jobs
                 if job.status != "cancelled" and job.participation_id in here), None)


def handed_over(store, work, seat):
    """What a successor needs beside the assignment itself."""
    lines = [old.waiting_for.model_dump_json() for old in store.all(c.Assignment)
             if old.work_id == work.id and reasons.find(old.reason).get("reason_code") == "replaced" and old.waiting_for]
    for request in store.all(c.Request):
        if request.work_id != work.id or request.from_hub != seat.hub_id:
            continue
        lines.append(f"{request.to_hub} {request.id} R{request.round} {request.status}")
        for attempt in store.all(c.Attempt):
            if attempt.request_id == request.id and attempt.outcome == "changes":
                lines.extend(attempt.findings)
    return lines
