"""One New launch. Every external effect has a separate committed intent."""
from __future__ import annotations

import subprocess
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Literal

from fastapi import HTTPException
from pydantic import Field, ValidationError

from .. import clocktime, msgledger, termlib
from . import access, contract as c, mode, registry, roles
from .spawn_terminal import Terminal, Unavailable, Unconfirmed
from .store import Store, refuse
from .workspace import InvalidWorkspace, Occupied, UncertainWorkspace, Worktree, checked, git

LEASE = timedelta(minutes=5)


class Place(c.Model):
    type: Literal["project", "worktree"]
    path: str = ""
    branch: str = ""
    root: str = ""
    base: str = ""


class New(c.Model):
    key: str = Field(min_length=1)
    name: str = Field(min_length=1, max_length=80)
    hub_id: str
    role_id: str
    cli: str
    model: str = ""
    reasoning: str = ""
    mode: Literal["new"]
    start: c.Start
    workspace: Place
    work: str | None = None


class Single(c.Command):
    team_id: str
    items: list[New] = Field(min_length=1, max_length=1)
    retry: str | None = None


def authorize(store: Store, command: Single, spec: New, count: int) -> str:
    access.require(store, command.project, "spawn", team_id=command.team_id, role_id=spec.role_id,
                   model=spec.model or None, count=count)
    team = store.get(c.Team, command.team_id)
    project = command.project
    if project not in team.projects or team.status != "active":
        refuse(c.ErrorCode.TEAM_STOPPED, "An active team in this project is required")
    access.require(store, project, "connect", team_id=team.id, role_id=spec.role_id, model=spec.model or None)
    if spec.workspace.type == "worktree":
        access.require(store, project, "create_resource", team_id=team.id, role_id=spec.role_id, model=spec.model or None)
    hub = store.get(c.Hub, spec.hub_id)
    if not any(r.id == spec.role_id for r in roles.catalog(store)):
        raise HTTPException(404, "Role unavailable")
    if (hub.team_id != team.id or (hub.purpose == "coordinate" and hub.manager_id is None)
            or (hub.role_ids and spec.role_id not in hub.role_ids)):
        refuse(c.ErrorCode.FORBIDDEN, "Incompatible team or role")
    if spec.work:
        work = store.get(c.Work, spec.work)
        if work.project != project or work.status != "open":
            refuse(c.ErrorCode.FORBIDDEN, "Work unavailable")
    leaders = {h.id for h in store.all(c.Hub)
               if h.team_id == team.id and h.manager_id is None and h.purpose == "coordinate"}
    owners = {p.agent_id for p in store.all(c.Participation)
              if p.hub_id in leaders and not p.left_at and p.session_ref
              and (meta := access.member(store.view_store, p.agent_id, project))
              and meta["session_ref"] == p.session_ref}
    if len(owners) != 1:
        refuse(c.ErrorCode.FORBIDDEN, "Assign a responsible coordinator first")
    return owners.pop()


def observed(store: Store, item: c.Item, operation: str) -> str:
    """Observe only. An existing path, ref or process does not prove ownership."""
    if store.view_store is None:
        return "unconfirmed"
    root = store.view_store.data_root
    try:
        if operation == "session":
            return "terminal registered" if item.session_id and termlib.get(root, item.session_id) else "terminal unknown"
        if operation == "brief":
            return "brief recorded" if msgledger.find_return(root, "ops_spawn:" + item.id) else "brief unknown"
        if operation == "participation":
            return "participation recorded" if item.participation_id else "participation unknown"
        if item.workspace_id:
            place = store.get(c.Workspace, item.workspace_id)
            repo = termlib.registered_project_dirs(root).get(place.project)
            if repo and str(repo) == place.repository and place.ref:
                if operation == "branch":
                    sha = git(checked(repo), "rev-parse", "--verify", "--end-of-options", place.ref)
                    return "branch at planned SHA" if sha == place.base_sha else "branch changed"
                checked(Path(place.directory))
                return "directory present"
    except (OSError, InvalidWorkspace, subprocess.SubprocessError, HTTPException):
        pass
    return "unconfirmed"


def expire_launches(store: Store) -> None:
    for intent in store.all(c.Effect):
        if intent.status != "pending":
            continue
        item = store.find(c.Item, intent.object_id)
        if item and store.expire(intent):
            reason = f"{intent.operation}: {observed(store, item, intent.operation)}"
            store.edit(item, "reconcile", error=c.ErrorCode.RECONCILIATION_REQUIRED,
                       retry=False, reconciliation="Требуется сверка", reason=reason)


class Runner:
    def __init__(self, view_store, actor, terminal):
        self.root = Path(view_store.data_root)
        self.actor = actor
        self.terminal = terminal
        self.view_store = view_store
        self.step = "preflight"
        self.effect: c.Effect | None = None

    def transaction(self):
        return Store.open(self.root, self.actor, self.view_store, write=True)

    def check(self, store, *, reserve=False):
        if not mode.flags(self.root, self.command.project, store=store).team:
            refuse(c.ErrorCode.TEAM_STOPPED, "Team mode disabled")
        launches = {launch.id for launch in store.all(c.Launch) if launch.initiator == self.actor}
        seats = {seat.id for seat in store.all(c.Participation) if not seat.left_at}
        occupied = sum(i.launch_id in launches and (i.stage not in ("failed", "ready")
                       or i.participation_id in seats or (i.stage == "failed" and i.session_id is not None))
                       for i in store.all(c.Item))
        return authorize(store, self.command, self.spec, max(1, occupied + int(reserve)))

    @staticmethod
    def require_reconciled(store: Store, item: c.Item):
        if store.needs_reconciliation(item):
            refuse(c.ErrorCode.RECONCILIATION_REQUIRED, "Reconcile this launch before retrying", 409)

    def run(self, body):
        if not mode.team_enabled(self.root):
            refuse(c.ErrorCode.TEAM_STOPPED, "Team mode disabled")
        try:
            self.command = cmd = Single.model_validate(body)
        except ValidationError as exc:
            raise HTTPException(422, "Expected a single New launch") from exc
        self.spec = spec = cmd.items[0]
        if cmd.retry == "" or not cmd.request_id.strip():
            raise HTTPException(422, "Missing request_id")
        # Commit recovery separately: refusing a replay must not roll back expiry.
        with self.transaction() as store:
            self.check(store)
            expire_launches(store)
        with self.transaction() as store:
            owner = self.check(store)
            execute = False

            def reserve():
                nonlocal execute
                self.check(store, reserve=True)
                execute = True
                if cmd.retry:
                    old = store.get(c.Item, cmd.retry)
                    launch = store.get(c.Launch, old.launch_id)
                    if (launch.team_id != cmd.team_id or launch.project != cmd.project
                            or launch.initiator != self.actor or old.coordinator_id != owner):
                        refuse(c.ErrorCode.FORBIDDEN, "Launch unavailable")
                    self.require_reconciled(store, old)
                    store.expect(old, cmd.expected_version)
                    previous = New.model_validate(old.parameters)
                    if previous.workspace.root and not spec.workspace.root:
                        self.spec = spec.model_copy(update={"workspace": spec.workspace.model_copy(
                            update={"root": previous.workspace.root})})
                    allowed = previous
                    if old.failed_step in ("workspace", "worktree"):
                        allowed = previous.model_copy(update={"workspace": previous.workspace.model_copy(
                            update={"path": spec.workspace.path})})
                    if not old.retry or old.stage != "failed" or allowed != self.spec:
                        refuse(c.ErrorCode.REQUEST_CONFLICT, "Cannot retry this item", 409)
                    item = store.edit(old, "retry", stage="planned", retry=False, error=None,
                                      failure=None, reason=None, failed_step=None, parameters=self.spec.model_dump(mode="json"))
                else:
                    launch = store.add(c.Launch, "spawn", request_id=cmd.request_id, project=cmd.project,
                                       team_id=cmd.team_id, initiator=self.actor)
                    item = store.add(c.Item, "planned", launch_id=launch.id, coordinator_id=owner,
                                     parameters=spec.model_dump(mode="json"), key=spec.key, name=spec.name,
                                     mode="new", start=spec.start, hub_id=spec.hub_id, stage="planned")
                return item.id

            self.item = store.get(c.Item, store.once("ops_spawn", body, reserve))
            if not execute:
                self.require_reconciled(store, self.item)
        if execute:
            try:
                self.execute()
            except (InvalidWorkspace, Unavailable, Unconfirmed, HTTPException, subprocess.SubprocessError,
                    OSError, termlib.CwdChangedError, termlib.CwdControlError) as exc:
                self.failed(exc)
        return {"launch_id": self.item.launch_id, "items": [self.item.model_dump(mode="json")]}

    def verify_access(self, store):
        store.expect(store.get(c.Item, self.item.id), self.item.version)
        self.require_reconciled(store, self.item)
        if self.check(store) != self.item.coordinator_id:
            refuse(c.ErrorCode.VERSION_CONFLICT, "Coordinator changed", 409)
        if termlib.registered_project_dirs(self.root).get(self.command.project) != self.directory:
            raise InvalidWorkspace("Project directory changed")
        checked(self.directory)
        if self.spec.workspace.type == "worktree":
            policy = registry.settings(store, self.command.project)
            if (not mode.flags(self.root, self.command.project, store=store).registry
                    or not policy or policy.version != self.policy_version):
                refuse(c.ErrorCode.FORBIDDEN, "Workspace policy changed")

    def begin(self, operation, **changes):
        self.step = operation
        with self.transaction() as store:
            self.verify_access(store)
            if changes:
                self.item = store.edit(self.item, operation, **changes)
            effect = c.Effect(id=c.new_id(c.Effect, set()), object_id=self.item.id,
                              operation=operation, status="claimed", lease_owner=self.actor,
                              lease_until=clocktime.now() + LEASE)
            store.claim(effect)
        self.effect = effect

    def finish(self, store, result, status="done"):
        if self.effect and not store.finish(self.effect, status, result):
            raise Unconfirmed("Effect requires reconciliation")

    def prepare(self) -> c.Workspace:
        spec, project = self.spec, self.command.project
        registered = termlib.registered_project_dirs(self.root).get(project)
        if registered is None or not registered.is_absolute():
            raise InvalidWorkspace("Project directory unavailable")
        self.directory = directory = checked(registered)
        self.tree = None
        base = ""
        request = spec.workspace
        with self.transaction() as store:
            if request.type == "worktree":
                cfg = registry.settings(store, project)
                if not mode.flags(self.root, project, store=store).registry or not cfg or not cfg.create_roots:
                    raise InvalidWorkspace("Enable Registry and choose a creation root")
                self.policy_version = cfg.version
                base = request.base or cfg.base or ""
                root = request.root or cfg.create_roots[0]
                if root not in cfg.create_roots:
                    raise InvalidWorkspace("Unknown creation root")
                self.tree = Worktree(directory, Path(root), request.path, request.branch, "")
            elif any((request.branch, request.path, request.root, request.base)):
                raise InvalidWorkspace("Project launch cannot create resources")
            self.verify_access(store)
            parameters = spec.model_dump(mode="json")
            if self.tree:
                parameters["workspace"]["root"] = str(self.tree.root)
            self.item = store.edit(self.item, "preparing", stage="preparing", parameters=parameters)
            place = store.get(c.Workspace, self.item.workspace_id) if self.item.workspace_id else None
            if place:
                if place.writer_id or place.owned != self.item.resource_ids:
                    raise Occupied("Workspace ownership changed")
                for key in place.owned:
                    record = store.get(c.Resource, key)
                    if record.status != "active" or record.owner != self.item.coordinator_id or record.version != (2 if record.kind == "worktree" else 1):
                        raise InvalidWorkspace("Resource changed")
                if not self.tree:
                    if place.directory != str(directory):
                        raise InvalidWorkspace("Project moved")
                    return place
                self.tree = replace(self.tree, sha=place.base_sha or "")
                if str(directory) != place.repository or self.tree.ref != place.ref:
                    raise InvalidWorkspace("Repository changed")
                if len(place.owned) == 2:
                    if self.tree.path != Path(place.directory):
                        raise InvalidWorkspace("Workspace changed")
                    return place
                if len(place.owned) != 1 or store.get(c.Resource, place.owned[0]).kind != "branch":
                    raise InvalidWorkspace("Branch not confirmed")
        if self.tree and not place:
            self.tree = Worktree.plan(directory, self.tree.root, request.path, request.branch,
                                      base)
        if not place:
            with self.transaction() as store:
                self.verify_access(store)
                if self.tree:
                    registry.check_free(store, "branch", str(directory) + ":" + self.tree.ref)
                    registry.check_free(store, "worktree", str(self.tree.path))
                place = store.add(c.Workspace, "planned", project=project,
                                  directory=str(self.tree.path if self.tree else directory),
                                  repository=str(directory) if self.tree else None,
                                  ref=self.tree.ref if self.tree else None, base_sha=self.tree.sha if self.tree else None)
                self.item = store.edit(self.item, "workspace", workspace_id=place.id)
        if self.tree:
            if not place.owned:
                self.begin("branch")
                self.tree.create_branch()
                place = self.created(place, "branch", str(directory) + ":" + self.tree.ref)
            with self.transaction() as store:
                registry.check_free(store, "worktree", str(self.tree.path))
                if place.directory != str(self.tree.path):
                    place = store.edit(place, "retry path", directory=str(self.tree.path))
            self.begin("worktree")
            reserved = self.tree.reserve_directory()
            place = self.created(place, "directory", str(self.tree.path))
            self.begin("checkout")
            self.tree.create_tree(reserved)
            with self.transaction() as store:
                folder = store.get(c.Resource, place.owned[-1])
                store.expect(folder, 1)
                store.edit(folder, "checkout", kind="worktree")
                self.finish(store, folder.id)
            self.effect = None
        return place

    def created(self, place: c.Workspace, kind: str, address: str) -> c.Workspace:
        with self.transaction() as store:
            try:
                resource = registry.register(store, self.item, kind, address)
            except Occupied as exc:
                raise UncertainWorkspace(f"Verify created {kind}: {address}") from exc
            self.finish(store, resource.id)
            self.item = store.edit(self.item, kind, resource_ids=[*self.item.resource_ids, resource.id])
            place = store.edit(place, kind, owned=self.item.resource_ids)
        self.effect = None
        return place

    def execute(self):
        spec, project = self.spec, self.command.project
        self.terminal.check(spec.cli, spec.model, spec.reasoning)
        self.step = "workspace"
        place = self.prepare()
        directory = checked(Path(place.directory))
        if self.tree:
            self.tree.verify()
        sid = termlib.new_id()
        self.begin("session", stage="starting", session_id=sid)
        self.terminal.open(sid, project, spec.name, directory, spec.cli, spec.model)
        with self.transaction() as store:
            self.finish(store, sid)
        self.effect = None
        self.step = "identity"
        agent = self.terminal.identify(sid, project, spec.cli)
        with self.transaction() as store:
            self.item = store.edit(self.item, "connected", stage="connected",
                                   agent_id=agent.agent_id, session_ref=agent.session_ref)
        self.begin("participation")
        self.terminal.confirm(agent, sid)
        checked(directory)
        if self.tree:
            self.tree.verify()
        with self.transaction() as store:
            self.verify_access(store)
            store.expect(store.get(c.Workspace, place.id), place.version)
            if any(p.agent_id == agent.agent_id and not p.left_at for p in store.all(c.Participation)):
                raise Occupied("New requires a fresh session")
            seat = store.add(c.Participation, "spawn", hub_id=spec.hub_id, agent_id=agent.agent_id,
                             session_ref=agent.session_ref, joined_at=c.timestamp(), workspace_id=place.id)
            roles.assign(store, agent.agent_id, agent.session_ref, spec.role_id, {})
            registry.handover(store, self.item, agent, place)
            job = store.add(c.Assignment, "sent", work_id=spec.work, participation_id=seat.id,
                            start=spec.start, status="sent") if spec.work else None
            self.finish(store, seat.id)
            ready = store.edit(self.item, "ready", stage="ready", last_stage="ready", participation_id=seat.id,
                                   assignment_id=job.id if job else None, delivery_status="pending")
        self.effect = None
        self.item = ready
        self.begin("brief")
        directive = "Start now." if spec.start == "go" else "Wait for an explicit go before starting."
        goal = ""
        if job:
            with self.transaction() as store:
                work = store.get(c.Work, job.work_id)
                goal = f"{work.id} · {work.goal[:2000]}"
        text = (f"{spec.name} · {project} · role {spec.role_id} · hub {spec.hub_id} · "
                f"coordinator {self.item.coordinator_id}\nWorkspace {place.id}: {place.directory}\n"
                f"Read my_role and the project contract.\nAssignment: {job.id if job else 'none'} {goal}\n{directive}")
        self.terminal.confirm(agent, sid)
        with self.transaction() as store:
            self.verify_access(store)
            current = store.get(c.Participation, seat.id)
            if job and store.get(c.Assignment, job.id).status != "sent":
                refuse(c.ErrorCode.FORBIDDEN, "Assignment no longer pending")
            if current.left_at or current.session_ref != agent.session_ref:
                refuse(c.ErrorCode.FORBIDDEN, "Participation ended")
        mid, delivered = self.terminal.brief(self.actor, agent, self.item.id, text)
        with self.transaction() as store:
            self.finish(store, mid)
            if job and delivered and store.get(c.Assignment, job.id).status == "sent":
                store.edit(job, "delivered", status="delivered")
            self.item = store.edit(self.item, "brief", delivery_status="delivered" if delivered else "pending")
        self.effect = None

    def failed(self, exc):
        item = self.item
        code = None
        failure = None
        reason = "Launch failed"
        uncertain = bool(self.effect)
        if isinstance(exc, (Unavailable, Occupied, InvalidWorkspace)):
            uncertain = False
            reason = str(exc)
        if isinstance(exc, Unavailable):
            code = c.ErrorCode.CLI_UNAVAILABLE
        elif isinstance(exc, Occupied):
            code = c.ErrorCode.OCCUPIED
        elif isinstance(exc, InvalidWorkspace):
            failure = c.LaunchFailure.INVALID_WORKSPACE
        elif isinstance(exc, Unconfirmed):
            reason = str(exc)
            failure = c.LaunchFailure.IDENTITY_UNCONFIRMED
        elif isinstance(exc, HTTPException) and isinstance(exc.detail, dict):
            code = exc.detail.get("code")
            reason = exc.detail.get("reason", reason)
        elif self.step in ("branch", "worktree", "workspace", "checkout"):
            failure = c.LaunchFailure.WORKSPACE_FAILED
        if isinstance(exc, UncertainWorkspace):
            reason = str(exc)
        if uncertain:
            code = c.ErrorCode.RECONCILIATION_REQUIRED
        with self.transaction() as store:
            if self.effect and store.needs_reconciliation(store.get(c.Item, item.id)):
                expire_launches(store)
                self.item = store.get(c.Item, item.id)
                return
            self.finish(store, None, "reconcile" if uncertain else "cancelled")
            if item.stage == "ready":
                self.item = store.edit(item, "brief failed", delivery_status="failed", delivery_error="delivery_failed",
                                       reason=reason, error=code)
            else:
                retry = ((isinstance(exc, Unavailable) and self.step == "session")
                         or (isinstance(exc, Occupied) and self.step in ("workspace", "worktree")))
                self.item = store.edit(item, "failed", stage="failed", last_stage=item.stage, failed_step=self.step,
                                       failure=failure, error=code, reason=reason, retry=retry,
                                       session_id=None if retry else item.session_id)


def run(view_store, actor, body, *, hub):
    return Runner(view_store, actor, Terminal(view_store, hub)).run(body)
