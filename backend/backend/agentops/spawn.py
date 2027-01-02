"""One launch with independent items. Every external effect has a separate committed intent."""
from __future__ import annotations

import json
import logging
import subprocess
from contextlib import nullcontext
from dataclasses import asdict, replace
from datetime import timedelta
from pathlib import Path
from typing import Any, Literal

from fastapi import HTTPException
from pydantic import Field, StrictBool, StrictInt, model_validator

from .. import chatstore, clocktime, memberships, msgledger, task_refs, termlib
from . import access, agent_card, contract as c, mode, naming, permissions, pool, registry, roles, slots, spawn_context, spawn_directory, spawn_existing
from . import brief_delivery, spawn_mcp, spawn_reconcile, spawn_repository, task_board
from .preview import Preview, validate_expiry, validation_problem
from .snapshot import saved_reason
from .spawn_model import Selection, select
from .spawn_terminal import MissingExecutable, Terminal, Unavailable, Unconfirmed, check_options
from . import reasons, work as assignments
from .store import Store, refuse
from .workspace import InvalidWorkspace, Occupied, UncertainWorkspace, Worktree, branch_head, checked, git as git, reserve as reserve_folder

LEASE = timedelta(minutes=5)


class Place(c.Model):
    type: c.WorkspaceType = "project"
    repository: str | None = None
    path: str = ""
    branch: str = ""
    root: str = ""
    base: str = ""
    access: Literal["reader", "writer"] | None = None
    resource_id: str = ""
    resource_version: StrictInt | None = None
    purpose: str = ""
    temporary: StrictBool = False
    expires_at: str | None = None

    @model_validator(mode="after")
    def selection(self):
        if "repository" in self.model_fields_set and (self.type != "worktree" or not (self.repository or "").strip()):
            raise HTTPException(422, "Choose a repository only for a new worktree")
        if self.type not in ("directory", "worktree") and self.model_fields_set & {"temporary", "expires_at"}:
            raise HTTPException(422, "Choose a lifetime only for a new directory or worktree")
        if self.temporary and self.expires_at is None:
            raise HTTPException(422, "Choose an expiry for a temporary workspace")
        validate_expiry(self.expires_at)
        if self.type != "existing":
            if self.model_fields_set & {"resource_id", "resource_version", "access", "purpose"}:
                raise ValueError("Only existing folders take a selection")
            return self
        if not self.access or self.branch or self.base:
            raise ValueError("Choose reader or writer without a branch or base")
        if self.resource_id or self.resource_version is not None:
            if (not self.resource_id.strip() or not self.resource_version or self.resource_version < 1
                    or self.path or self.root or self.purpose):
                raise ValueError("Choose one registered resource and version")
        elif not self.root or not self.path or not self.purpose.strip():
            raise ValueError("Choose a root, path and purpose")
        return self

    @property
    def creates_resource(self):
        return self.type in ("directory", "worktree") or (self.type == "existing" and not self.resource_id)


class New(c.Model):
    key: str = Field(min_length=1)
    name: str = Field(min_length=1, max_length=80)
    hub_id: str = ""
    pool: str = ""       # the name of an existing place, for an agent that joins others in it
    role_id: str
    cli: str = ""
    tier: str | None = Field(default=None, min_length=1)
    model: str = ""
    reasoning: str | StrictInt | StrictBool = ""
    overrides: c.Fields = {}
    source_agent_id: str | None = None
    mode: c.Mode = "new"
    start: c.Start = "go"
    workspace: Place = Field(default_factory=lambda: Place(type="project"))
    work: str | None = None
    goal: str | None = Field(default=None, min_length=1)
    grants: list[c.Fields] = []

    @model_validator(mode="after")
    def one_first_assignment(self):
        if self.work and self.goal is not None:
            raise ValueError("Choose existing work or a goal for new work")
        if self.goal is not None and not self.goal.strip():
            raise ValueError("Goal required")
        if self.pool and self.hub_id:
            raise ValueError("Name the place once")
        for grant in self.grants:
            if grant.keys() - {"duration_seconds", "actions", "delegable", "parent_id", "scope"}:
                raise ValueError("A launch grant names actions, scope, duration, delegation and its parent")
        return self


class Batch(c.Command):
    team_id: str
    defaults: c.Fields = {}
    items: list[c.Fields] = Field(min_length=1)
    retry: str | None = None

    def expand(self) -> list[New]:
        if self.retry is not None and (not self.retry or len(self.items) != 1):
            raise HTTPException(422, "Retry one item by ID")
        if "expected" in self.defaults or any("expected" in i and not isinstance(i["expected"], dict)
                                              for i in self.items):
            raise HTTPException(422, "Expected a preview per item")
        inputs = [{k: v for k, v in item.items() if k != "expected"} for item in self.items]
        if "key" in self.defaults:
            raise HTTPException(422, "Each item needs its own key")
        if self.defaults:
            # Validate shared values even if every item overrides a malformed field.
            New.model_validate(inputs[0] | self.defaults)
        specs = []
        for item in inputs:
            values = self.defaults | item
            if item.get("cli") and item.get("model") and "tier" not in item:
                values.pop("tier", None)
            specs.append(New.model_validate(values))
        if len({spec.key for spec in specs}) != len(specs) or any(not spec.key.strip() for spec in specs):
            raise HTTPException(422, "Expected distinct item keys")
        for spec in specs:
            added = spec.overrides.get("added_duties", [])
            if not all(isinstance(line, str) for line in ([added] if not isinstance(added, list) else added)):
                raise ValueError("Added duties are text or a list of texts")
            c.ModelSettings.choices({k: v for k, v in spec.overrides.items() if k != "added_duties"})
        return specs


def packet_owner(store, command):
    project = command.project
    if not mode.flags(store.view_store.data_root, project, store=store).team:
        refuse(c.ErrorCode.TEAM_STOPPED, "Team mode disabled")
    if store.actor != "operator":
        now = clocktime.now()
        if not any(g.agent_id == store.actor and "spawn" in g.actions
                   and (g.scope.team_ids is None or command.team_id in g.scope.team_ids)
                   and access.live(store, g, project, now) for g in store.all(c.Grant)):
            refuse(c.ErrorCode.FORBIDDEN, "An active spawn grant is required")
    team = store.get(c.Team, command.team_id)
    if project not in team.projects or team.status != "active":
        refuse(c.ErrorCode.TEAM_STOPPED, "An active team in this project is required")
    leaders = {h.id for h in store.all(c.Hub)
               if h.team_id == team.id and h.manager_id is None and h.purpose == "coordinate"}
    owners = {p.agent_id for p in store.all(c.Participation)
              if p.hub_id in leaders and not p.left_at and p.session_ref
              and (meta := access.member(store.view_store, p.agent_id, project))
              and meta["session_ref"] == p.session_ref}
    if len(owners) != 1:
        refuse(c.ErrorCode.FORBIDDEN, "Assign a responsible coordinator first")
    return owners.pop()


def place_items(store: Store, command: Batch, runners) -> None:
    """The place each agent goes to. Named with ``pool`` or ``hub_id`` it exists already. Otherwise the agent
    gets one of its own under its name, which nobody in the team or in this batch may have."""
    names: list[str] = []
    for runner in runners:
        if runner.spec.pool:
            hub = pool.address(store, command.project, slots.Named(runner.spec.pool), issuing=False, team_id=command.team_id)
            runner.spec = runner.spec.model_copy(update={"pool": "", "hub_id": hub.id})
        elif not runner.spec.hub_id:
            names.append(slots.claim(store, command.team_id, runner.spec.name.strip(), also=names))


def authorize(store: Store, command: Batch | c.Launch, spec: New, count: int):
    grant = access.require(store, command.project, "spawn", team_id=command.team_id, role_id=spec.role_id,
                           model=spec.model or None, count=count)
    team = store.get(c.Team, command.team_id)
    project = command.project
    if spec.workspace.creates_resource:
        access.require(store, project, "create_resource", team_id=team.id, role_id=spec.role_id,
                       model=spec.model or None, auto_registry=spec.workspace.type == "worktree")
    if not any(r.id == spec.role_id for r in roles.catalog(store)):
        raise HTTPException(404, "Role unavailable")
    if spec.hub_id:
        hub = store.get(c.Hub, spec.hub_id)
        if (hub.team_id != team.id or (hub.purpose == "coordinate" and hub.manager_id is None)
                or (hub.role_ids and spec.role_id not in hub.role_ids)):
            refuse(c.ErrorCode.FORBIDDEN, "Incompatible team or role")
    if spec.work:
        work = store.get(c.Work, spec.work)
        if work.project != project or work.status != "open":
            refuse(c.ErrorCode.FORBIDDEN, "Work unavailable")
    if spec.goal or spec.work and spec.start == "go":
        # The same right as creating an assignment for a participant, or telling them to start.
        access.require(store, project, "graph", team_id=team.id)
    for wanted in spec.grants:
        permissions.propose(store, project, "", "", wanted)
    return grant


def occupancy(store, *, skip=None):
    launches = {launch.id for launch in store.all(c.Launch) if launch.initiator == store.actor}
    retried = {e.object_id: e.actor for e in store.events() if e.reason == "retry"}
    seats = {seat.id for seat in store.all(c.Participation) if not seat.left_at}
    return sum((retried[i.id] == store.actor if i.id in retried else i.launch_id in launches)
               and (i.stage not in ("failed", "ready") or i.participation_id in seats
                    or i.error == c.ErrorCode.RECONCILIATION_REQUIRED
                    or (i.stage == "failed" and i.session_id is not None))
               for i in store.all(c.Item) if i.id != skip)


def retry_owner(store: Store, item: c.Item, *, command: Batch | None = None) -> str:
    launch = store.get(c.Launch, item.launch_id)
    owner = packet_owner(store, launch)
    if store.actor not in ("operator", owner):
        refuse(c.ErrorCode.FORBIDDEN, "Only the current coordinator or the operator can retry")
    if command:
        if launch.team_id != command.team_id or launch.project != command.project:
            refuse(c.ErrorCode.FORBIDDEN, "Launch unavailable")
        store.expect(item, command.expected_version)
    Runner.require_reconciled(store, item)
    if not spawn_reconcile.candidate(item) and (not item.retry or item.stage != "failed"):
        refuse(c.ErrorCode.REQUEST_CONFLICT, "Cannot retry this item", 409)
    authorize(store, launch, Runner.saved_spec(item), occupancy(store, skip=item.id) + 1)
    for key in item.resource_ids:
        registry.require_owned(store, key, item.coordinator_id)
    return owner


def retryable(step, exc, *, uncertain=False):
    if isinstance(exc, MissingExecutable) and step == "preflight":
        return True
    return ((not uncertain and step in ("preflight", "workspace")
             and not isinstance(exc, (Unavailable, InvalidWorkspace, HTTPException)))
            or (isinstance(exc, Unavailable) and step == "session")
            or (isinstance(exc, Occupied) and step in ("workspace", "worktree", "directory")))


def plan(store, runners):
    """Validate common references first. Only successful reservations consume capacity."""
    owner = packet_owner(store, runners[0].command)
    place_items(store, runners[0].command, runners)
    accepted = 0
    remaining = len(runners)
    settings = registry.settings(store, runners[0].command.project)
    taken: dict[str, set[str]] = {"branch": set(), "path": set()}
    for runner in runners:
        try:
            available = runner.check(store, reserve=accepted + 1)
            runner.name_places(store, settings, taken=taken)
            runner.confirm_names()
            if accepted >= remaining:
                refuse(c.ErrorCode.FORBIDDEN, "Spawn limit reached")
            # Only inspect the executable and options here. No terminal effects.
            try:
                runner.preflight()
            except Unavailable:
                raise
            except Exception as exc:
                runner.problem = {"error": c.ErrorCode.CLI_UNAVAILABLE.value,
                                  "reason": f"preflight: {type(exc).__name__}", "retry": True}
                continue
        except Unavailable as exc:
            problem: dict[str, Any] = {"error": c.ErrorCode.CLI_UNAVAILABLE.value, "reason": str(exc)}
            if retryable("preflight", exc):
                problem["retry"] = True
            runner.problem = problem
        except HTTPException as exc:
            detail: Any = exc.detail
            if isinstance(detail, dict) and detail.get("code") == c.ErrorCode.VERSION_CONFLICT:
                if isinstance(detail.get("fields"), list):
                    runner.fields = list(detail["fields"])
                runner.problem = {"error": detail["code"], "reason": detail["reason"]}
                continue
            if not isinstance(detail, dict) or detail.get("code") != c.ErrorCode.FORBIDDEN:
                raise
            runner.problem = {"error": c.ErrorCode.FORBIDDEN.value, "reason": detail["reason"]}
        else:
            accepted += 1
            if available is not None:
                remaining = min(remaining, available)
    return owner


def observed(store: Store, item: c.Item, operation: str) -> str:
    """Observe only. An existing path, ref or process does not prove ownership."""
    if store.view_store is None:
        return "unconfirmed"
    root = store.view_store.data_root
    try:
        if operation.startswith("session"):
            return "terminal registered" if item.session_id and termlib.get(root, item.session_id) else "terminal unknown"
        if operation == "brief":
            return "brief recorded" if msgledger.find_return(root, "ops_spawn:" + item.id) else "brief unknown"
        if operation == "participation":
            return "participation recorded" if item.participation_id else "participation unknown"
        if item.workspace_id:
            place = store.get(c.Workspace, item.workspace_id)
            repo = termlib.registered_project_dirs(root).get(place.project)
            if place.repository and place.ref:
                repo = registry.approved_repository(repo, registry.settings(store, place.project), Path(place.repository))
                if operation == "branch":
                    sha = branch_head(repo, place.ref)
                    return "branch at planned SHA" if sha == place.base_sha else "branch changed"
                checked(Path(place.directory))
                return "directory present"
    except (OSError, InvalidWorkspace, subprocess.SubprocessError, HTTPException):
        pass
    return "unconfirmed"


def reconcile_launch(store: Store, item: c.Item, operation: str) -> c.Item:
    reason = f"{operation}: {observed(store, item, operation)}"
    return store.edit(item, "reconcile", error=c.ErrorCode.RECONCILIATION_REQUIRED,
                      retry=False, reconciliation=reasons.text("reconciliation_needed"), reason=reason)


def expire_launches(store: Store) -> None:
    items = store.all(c.Item)
    effects = store.all(c.Effect)
    unfinished = [item for item in items if item.stage not in ("ready", "failed") and not item.reconciliation]
    if unfinished:
        # Effects have independent leases. A completed step also advances the
        # package clock while the next member is still waiting its turn.
        launches = {item.id: item.launch_id for item in items}
        # Session and checkout completion can advance an effect alone.
        launches.update({effect.id: launches[effect.object_id] for effect in effects
                         if effect.object_id in launches})
        live = {effect.object_id for effect in effects if effect.status == "pending"}
        progress = {}
        for event in store.events():
            launch = launches.get(event.object_id)
            if launch:
                progress[launch] = event.at
        cutoff = clocktime.now() - LEASE
        for item in unfinished:
            at = progress.get(item.launch_id)
            if not at or at > cutoff or item.id in live or store.needs_reconciliation(item):
                continue
            if item.stage == "planned":
                store.edit(item, "expired", stage="failed", retry=True, last_stage="planned",
                           failed_step="preflight", reason="Launch reservation expired before preparation")
            else:
                reconcile_launch(store, item, item.stage)
    if isinstance(store, Preview):
        return  # Pending effects still consume capacity, including expired leases.
    for intent in effects:
        if intent.status != "pending":
            continue
        item = store.find(c.Item, intent.object_id)
        if item and store.expire(intent):
            reconcile_launch(store, item, intent.operation)


class Runner:
    def __init__(self, view_store, actor, terminal, command: Batch, spec: New, direct):
        self.command = command
        self.direct = direct
        self.problem: dict[str, Any] = {}
        self.fields: list[str] = []
        self.names: dict[str, dict] = {}
        self.suggested: dict[str, str] = {}
        self.selection: Selection | None = None
        self.source: spawn_context.Source | None = None
        self.spec = spec
        self.root = Path(view_store.data_root)
        self.actor = actor
        self.terminal = terminal
        self.view_store = view_store
        self.step = "preflight"
        self.effect: c.Effect | None = None
        self.reserved = None
        self.identity = None
        self.resuming: c.Agent | None = None
        self.original_place: c.Workspace | None = None

    def transaction(self):
        return Store.open(self.root, self.actor, self.view_store, write=True)

    def name_places(self, store, settings, *, taken: dict[str, set[str]] | None = None):
        """Fill the names nobody typed from the project's templates. Only after ``check``:
        a name repeats the goal of the work, which may be another project's."""
        work = store.find(c.Work, self.spec.work) if self.spec.work else None
        place, self.names, self.suggested = naming.fill(settings, self.spec.workspace, {
            "agent": self.spec.name, "team": store.get(c.Team, self.command.team_id).name,
            "task": work.goal if work else self.spec.goal})
        if taken is not None:
            agent_slug = naming._part(self.spec.name)
            updates: dict[str, str] = {}
            for field in ("branch", "path"):
                current = getattr(place, field, "")
                if not current:
                    continue
                if field in self.suggested and current in taken[field]:
                    candidate = (f"{current}-{agent_slug}"
                                 if agent_slug and not current.endswith((f"-{agent_slug}", f"/{agent_slug}"))
                                 else "")
                    n = 2
                    while not candidate or candidate in taken[field]:
                        candidate = f"{current}-{n}"
                        n += 1
                    current = candidate
                    updates[field] = current
                    self.names[field] = dict(self.names[field], name=current)
                    self.suggested[field] = current
                taken[field].add(current)
            if updates:
                place = place.model_copy(update=updates)
        self.spec = self.spec.model_copy(update={"workspace": place})

    def confirm_names(self):
        """A template, team or work changed after the preview would give a name nobody saw."""
        if "expected" in self.direct and self.direct["expected"].get("names", {}) != self.suggested:
            self.fields = ["names"]
            refuse(c.ErrorCode.VERSION_CONFLICT, "Preview changed: " + ", ".join(self.fields), 409, fields=self.fields)

    def check(self, store, *, reserve=0):
        previous = self.selection
        choice = select(store, self.command, self.spec, self.direct)
        self.selection = choice
        self.spec = self.spec.model_copy(update={k: v for k, v in asdict(choice).items() if k in New.model_fields})
        if self.spec.mode != "new" and not self.spec.source_agent_id:
            raise Unavailable(f"{self.spec.mode} requires a source chat")

        def confirm(selection):
            if "expected" not in self.direct:
                return
            expected = {k: v for k, v in self.direct["expected"].items() if k != "names"}
            if self.spec.workspace.type == "worktree":
                expected = spawn_repository.model_fields(expected)
            known = selection.expected.keys() | {"team_version", "project_version"}
            if expected.keys() - known:
                raise HTTPException(422, "Unknown preview field")
            self.fields = sorted(k for k in selection.expected.keys() | expected.keys()
                                 if k not in expected or k not in selection.expected
                                 or type(expected[k]) is not type(selection.expected[k])
                                 or expected[k] != selection.expected[k])
            if self.fields:
                refuse(c.ErrorCode.VERSION_CONFLICT, "Preview changed: " + ", ".join(self.fields), 409,
                       fields=self.fields)

        if self.spec.mode != "fork" and previous is None:
            confirm(choice)
        if choice.problem:
            raise Unavailable(choice.problem)
        occupied = occupancy(store)
        grant = authorize(store, self.command, self.spec, max(1, occupied + reserve))
        source = spawn_context.resolve(store, self.command, self.spec)
        if source and source.cli:
            self.selection = choice = select(store, self.command, self.spec, self.direct, source_cli=source.cli)
            self.spec = self.spec.model_copy(update={"cli": choice.cli})
            if previous is None:
                confirm(choice)
        if previous is not None and choice != previous:
            self.fields = ["model"]
            refuse(c.ErrorCode.VERSION_CONFLICT, "Launch model changed", 409, fields=self.fields)
        if not choice.cli:
            raise Unavailable("No CLI selected")
        check_options(choice.model, choice.reasoning, choice.cli)
        if self.source and source != self.source:
            raise Unavailable("Context source changed")
        self.source = source
        if grant and "spawn" in grant.scope.limits:
            return grant.scope.limits["spawn"] - occupied
        return None

    def parameters(self) -> dict[str, Any]:
        assert self.selection is not None
        extra = {"fields": self.fields} if self.fields else {}
        if self.identity is not None:
            extra["directory_identity"] = self.identity
        # An option nobody chose stays out, so saved launches read as before.
        omit: dict[str, Any] = {key: True for key in ("source_agent_id", "goal", "grants", "pool")
                                if not getattr(self.spec, key)}
        place = self.spec.workspace
        if place.type != "existing":
            omit["workspace"] = {"access", "resource_id", "resource_version", "purpose"}
        elif place.resource_id:
            omit["workspace"] = {"root", "path", "branch", "base", "purpose"}
        else:
            omit["workspace"] = {"resource_id", "resource_version", "branch", "base"}
        if not place.repository:
            omit["workspace"].add("repository")
        if not place.temporary:
            omit["workspace"].add("temporary")
        if place.expires_at is None:
            omit["workspace"].add("expires_at")
        return self.spec.model_dump(mode="json", exclude=omit) | extra | {
            "model_source": self.selection.model_source, "cli_source": self.selection.cli_source}

    @staticmethod
    def require_reconciled(store: Store, item: c.Item):
        if item.reconciliation or store.needs_reconciliation(item):
            refuse(c.ErrorCode.RECONCILIATION_REQUIRED, "Reconcile this launch before retrying", 409)

    @staticmethod
    def saved_spec(item):
        return New.model_validate({k: v for k, v in item.parameters.items() if k in New.model_fields})

    def match(self, old):
        spec = self.spec
        previous = self.saved_spec(old)
        self.identity = old.parameters.get("directory_identity")
        # Chosen for the first attempt and not typed: a retry goes on with the same ones.
        chosen = {key: getattr(previous.workspace, key) for key in ("root", "branch", "path")
                  if getattr(previous.workspace, key) and not getattr(spec.workspace, key)}
        if chosen:
            spec = self.spec = spec.model_copy(update={"workspace": spec.workspace.model_copy(update=chosen)})
        allowed = previous
        if old.failed_step in ("workspace", "worktree", "directory") and previous.workspace.type != "existing":
            allowed = previous.model_copy(update={"workspace": previous.workspace.model_copy(
                update={"path": spec.workspace.path})})
        if old.failed_step == "preflight" and old.error == c.ErrorCode.CLI_UNAVAILABLE:
            # Nothing was started: another CLI may take the launch, with the model it runs.
            allowed = allowed.model_copy(update={key: getattr(spec, key) for key in ("cli", "tier", "model", "reasoning")})
        if allowed != self.spec:
            refuse(c.ErrorCode.REQUEST_CONFLICT, "Cannot retry this item", 409)

    def validate_retry(self, store, old):
        if self.spec.pool:
            place_items(store, self.command, [self])
        if not self.spec.hub_id and old.hub_id:
            self.spec = self.spec.model_copy(update={"hub_id": old.hub_id})
        owner = retry_owner(store, old, command=self.command)
        try:
            self.check(store, reserve=0 if spawn_reconcile.candidate(old) else 1)
        except Unavailable as exc:
            refuse(c.ErrorCode.CLI_UNAVAILABLE, str(exc), 409)
        self.match(old)
        return owner

    def retry(self, store, owner, old):
        if owner != old.coordinator_id:
            for key in old.resource_ids:
                store.edit(store.get(c.Resource, key), "retry owner", owner=owner)
        if not self.spec.hub_id:      # It failed before it got its place.
            hub = slots.create(store, self.command.team_id, self.spec.role_id, name=self.spec.name.strip())
            self.spec = self.spec.model_copy(update={"hub_id": hub.id})
        self.item = store.edit(old, "retry", hub_id=self.spec.hub_id, stage="starting" if self.resuming else "planned",
                              coordinator_id=owner, retry=False, error=None, failure=None, reason=None,
                              failed_step=None, parameters=old.parameters if self.resuming else self.parameters())
        if self.resuming:
            spawn_reconcile.connect(self, store)
        return self.item.id

    def launch(self):
        try:
            if self.resuming:
                self.step = "identity"
                self.join(self.resuming, self.original_place, self.item.session_id)
            else:
                self.execute()
        except Exception as exc:
            # An adapter failure is local to the item. A process interruption
            # instead leaves committed leases for expire_launches.
            self.failed(exc)

    def verify_access(self, store):
        store.expect(store.get(c.Item, self.item.id), self.item.version)
        self.require_reconciled(store, self.item)
        self.check(store)
        if packet_owner(store, self.command) != self.item.coordinator_id:
            self.fields = ["coordinator_id"]
            refuse(c.ErrorCode.VERSION_CONFLICT, "Coordinator changed", 409, fields=self.fields)
        if termlib.registered_project_dirs(self.root).get(self.command.project) != self.directory:
            raise InvalidWorkspace("Project directory changed")
        checked(self.directory)
        if self.spec.workspace.creates_resource or self.spec.workspace.type == "existing":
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
            past = sum(e.object_id == self.item.id and e.operation.partition(":")[0] == "session"
                       and e.status == "done" for e in store.all(c.Effect)) if operation == "session" else 0
            effect = c.Effect(id=c.new_id(c.Effect, set()), object_id=self.item.id,
                              # A settled terminal stays on record. The next one is a step of its own.
                              operation=f"session:{past + 1}" if past else operation, status="claimed", lease_owner=self.actor,
                              lease_until=clocktime.now() + LEASE)
            store.claim(effect)
        self.effect = effect

    def finish(self, store, result, status="done"):
        if self.effect and not store.finish(self.effect, status, result):
            raise Unconfirmed("Effect requires reconciliation")

    def prepare(self, *, resuming=None) -> c.Workspace:
        spec, project = self.spec, self.command.project
        self.directory = directory = spawn_repository.project_folder(self.root, project)
        self.tree = None
        base = root = ""
        planned_tree = None
        request = spec.workspace
        if request.type == "existing":
            return spawn_existing.prepare(self, resuming=resuming)
        if request.type == "worktree" and resuming is None:
            with Store.open(self.root, self.actor, self.view_store) as reader:
                cfg = registry.settings(reader, project)
                existing_place = reader.get(c.Workspace, self.item.workspace_id) if self.item.workspace_id else None
            directory = spawn_repository.selected(self, cfg)
            root, auto_root = spawn_repository.worktree_root(cfg, request, directory)
            if not existing_place:
                base = request.base or (cfg.base if cfg and cfg.base else "") or spawn_repository.default_base(directory)
                planned_tree = spawn_repository.plan(directory, Path(root), request, base, allow_missing_root=auto_root)
                spawn_repository.confirm(self, planned_tree)
                if auto_root:
                    reserve_folder(Path(root), exist_ok=True)
                    planned_tree = spawn_repository.plan(directory, Path(root), request, base)
        with nullcontext(resuming) if resuming is not None else self.transaction() as store:
            if request.creates_resource:
                cfg = registry.settings(store, project)
                if request.type == "worktree":
                    directory = spawn_repository.selected(self, cfg)
                    root, _ = spawn_repository.worktree_root(cfg, request, directory)
                    if planned_tree and (directory != planned_tree.repository or Path(root) != planned_tree.root):
                        refuse(c.ErrorCode.FORBIDDEN, "Workspace policy changed")
                    if resuming is None:
                        cfg = spawn_repository.ensure_worktree_settings(store, project, cfg, root)
                    elif not cfg or not cfg.registry:
                        raise InvalidWorkspace("Enable Registry and choose a creation root")
                    self.policy_version = cfg.version
                    base = request.base or (cfg.base if cfg and cfg.base else "") or base
                    self.tree = planned_tree or Worktree(directory, Path(root), request.path, request.branch, "")
                else:
                    cfg, root = spawn_repository.creation_root(cfg, request)
                    self.policy_version = cfg.version
                    base = request.base or cfg.base or ""
            elif any((request.branch, request.path, request.root, request.base)):
                raise InvalidWorkspace("Project launch cannot create resources")
            self.verify_access(store)
            parameters = self.parameters()
            if root:
                parameters["workspace"]["root"] = str(Path(root))
            if resuming is None:
                self.item = store.edit(self.item, "preparing", stage="preparing", reason=None, parameters=parameters)
            place = store.get(c.Workspace, self.item.workspace_id) if self.item.workspace_id else None
            if place:
                if place.writer_id or place.owned != self.item.resource_ids:
                    raise Occupied("Workspace ownership changed")
                for key in place.owned:
                    registry.require_owned(store, key, self.item.coordinator_id)
                    resource = store.get(c.Resource, key)
                    if resource.kind in ("directory", "worktree"):
                        spawn_existing.free(store, resource, skip=place.id)
            if place and request.type != "directory":
                if not self.tree:
                    if place.directory != str(directory):
                        raise InvalidWorkspace("Project moved")
                    return place
                self.tree = replace(self.tree, sha=place.base_sha or "")
                spawn_repository.confirm(self, self.tree)
                if str(directory) != place.repository or self.tree.ref != place.ref:
                    raise InvalidWorkspace("Repository changed")
                if len(place.owned) == 2:
                    if self.tree.path != Path(place.directory):
                        raise InvalidWorkspace("Workspace changed")
                    return place
                if len(place.owned) != 1 or store.get(c.Resource, place.owned[0]).kind != "branch":
                    raise InvalidWorkspace("Branch not confirmed")
        if request.type == "directory":
            place, self.reserved = spawn_directory.prepare(self, Path(root), place)
            return place
        if self.tree and not place and not self.tree.sha:
            self.tree = spawn_repository.plan(directory, self.tree.root, request, base or spawn_repository.default_base(directory))
            spawn_repository.confirm(self, self.tree)
        if not place:
            with self.transaction() as store:
                self.verify_access(store)
                if self.tree:
                    spawn_repository.check_free(store, self.tree)
                place = store.add(c.Workspace, "planned", project=project, workspace_type=request.type,
                                  temporary=request.temporary,
                                  directory=str(self.tree.path if self.tree else directory),
                                  repository=str(directory) if self.tree else None,
                                  ref=self.tree.ref if self.tree else None, base_sha=self.tree.sha if self.tree else None)
                self.item = store.edit(self.item, "workspace", workspace_id=place.id)
        if self.tree:
            if not place.owned:
                self.begin("branch")
                self.tree.create_branch()
                place = self.created(place, "branch", self.tree.ref)
            with self.transaction() as store:
                registry.check_free(store, "worktree", str(self.tree.path))
                if place.directory != str(self.tree.path):
                    place = store.edit(place, "retry path", directory=str(self.tree.path))
            self.begin("worktree")
            reserved = self.tree.reserve_directory()
            place = self.created(place, "directory", str(self.tree.path),
                                 directory_identity=list(spawn_directory.file_number(reserved)))
            self.begin("checkout")
            self.tree.create_tree(reserved)
            with self.transaction() as store:
                folder = store.get(c.Resource, place.owned[-1])
                registry.require_owned(store, folder.id, self.item.coordinator_id)
                store.edit(folder, "checkout", kind="worktree", repository=place.repository)
                self.finish(store, folder.id)
            self.effect = None
        return place

    def created(self, place: c.Workspace, kind: str, address: str, *, directory_identity=None) -> c.Workspace:
        with self.transaction() as store:
            try:
                repository = place.repository if kind == "branch" else None
                resource = registry.register(store, self.item, kind, address, repository)
            except Occupied as exc:
                raise UncertainWorkspace(f"Verify created {kind}: {address}") from exc
            self.finish(store, resource.id)
            params = self.item.parameters
            if directory_identity is not None:
                params = params | {"directory_identity": directory_identity}
            self.item = store.edit(self.item, kind, resource_ids=[*self.item.resource_ids, resource.id], parameters=params)
            place = store.edit(place, kind, owned=self.item.resource_ids)
        self.effect = None
        return place

    def preflight(self):
        spec = self.spec
        if spec.workspace.type != "project" and (problem := spawn_mcp.external_problem(spec.cli)):
            raise Unavailable(problem)
        self.terminal.check(spec.cli, spec.model, spec.reasoning)

    def verify_directory(self, directory):
        if self.spec.workspace.type == "existing":
            return spawn_existing.verify(self)
        if self.reserved:
            spawn_directory.verify(directory, self.reserved)
        else:
            checked(directory)
        if self.tree:
            self.tree.verify()

    def execute(self):
        spec, project = self.spec, self.command.project
        if self.command.retry:
            self.preflight()
        self.step = "workspace"
        place = self.prepare()
        directory = Path(place.directory)
        self.verify_directory(directory)
        sid = termlib.new_id()
        self.begin("session", stage="starting", session_id=sid)
        if spec.workspace.type == "existing":
            spawn_existing.verify(self)
        if self.reserved:
            spawn_directory.verify(directory, self.reserved)
        if self.source and self.source.command:
            self.terminal.start(sid, project, spec.name, directory, self.source.command)
        else:
            self.terminal.open(sid, project, spec.name, directory, spec.cli, spec.model, spec.reasoning)
        marker = spawn_reconcile.capture(self.root, sid)
        with self.transaction() as store:
            self.finish(store, sid)
            if marker:
                self.item = store.edit(self.item, "terminal marker",
                                       parameters=self.item.parameters | {"terminal_identity": marker})
        self.effect = None
        self.step = "identity"
        agent = self.terminal.identify(sid, project, spec.cli)
        with self.transaction() as store:
            self.connect(store, agent)
        self.join(agent, place, sid)

    def connect(self, store, agent):
        if self.source and (agent.agent_id == self.source.agent or agent.session_ref == self.source.session):
            raise Unconfirmed("Context source is not a fresh recipient")
        self.item = store.edit(self.item, "connected", stage="connected",
                               agent_id=agent.agent_id, session_ref=agent.session_ref)

    def join(self, agent, place, sid):
        """Everything after the identity is confirmed. It never opens a terminal."""
        spec, project = self.spec, self.command.project
        directory = Path(place.directory)
        self.name_chat(agent)
        context = ""
        if spec.mode == "inherit":
            self.begin("inherit", inherit="unknown")
            self.terminal.confirm(agent, sid)
            status, detail = spawn_context.inherit(self.view_store, self.source, agent, self.item.id)
            with self.transaction() as store:
                self.finish(store, status)
                self.item = store.edit(self.item, "inherit", inherit=status, reason=detail,
                                       parameters=self.item.parameters | {"context_reason": detail})
            self.effect = None
            context = f"Inherit · {detail}.\n"
            if status == "inherited":
                context += 'Read memory_context with entry_mode="handover" and target={"kind":"chat"}.\n'
        elif spec.mode == "fork":
            assert self.source
            detail = self.source.detail
            with self.transaction() as store:
                self.item = store.edit(self.item, "fork", reason=detail,
                                       parameters=self.item.parameters | {"context_reason": detail})
            context = f"Fork · {detail}.\n"
        self.begin("participation")
        self.terminal.confirm(agent, sid)
        self.verify_directory(directory)
        with self.transaction() as store:
            self.verify_access(store)
            store.expect(store.get(c.Workspace, place.id), place.version)
            if any(p.agent_id == agent.agent_id and not p.left_at for p in store.all(c.Participation)):
                raise Occupied("New requires a fresh session")
            now = c.timestamp()
            seat = store.add(c.Participation, "spawn", hub_id=spec.hub_id, agent_id=agent.agent_id,
                             session_ref=agent.session_ref, joined_at=now, availability="available",
                             idle_since=now, workspace_id=place.id)
            roles.assign(store, agent.agent_id, agent.session_ref, spec.role_id, spec.overrides)
            if spec.workspace.type == "existing":
                spawn_existing.ready(store, self, place, agent)
            else:
                registry.handover(store, self.item, agent, place)
            for wanted in spec.grants:
                permissions.issue(store, project, agent.agent_id, agent.session_ref, wanted)
            work = (store.get(c.Work, spec.work) if spec.work else
                    assignments.create(store, project, {"goal": spec.goal.strip(), "task_id": task_refs.only_task(spec.goal)})
                    if spec.goal else None)
            # The brief tells about it, so this assignment owes no notice of its own.
            job = assignments.assign(store, project, seat, work, spec.start, "sent") if work else None
            self.finish(store, seat.id)
            ready = store.edit(self.item, "ready", stage="ready", last_stage="ready", participation_id=seat.id,
                                   assignment_id=job.id if job else None, delivery_status="pending")
        self.effect = None
        self.item = ready
        self.begin("brief")
        directive = (assignments.directive(job, "assigned") if job else
                     "Start now." if spec.start == "go" else "Wait for an explicit go before starting.")
        if spec.workspace.access == "reader":
            context += "Read-only workspace. Do not change files here.\n"
        goal = ""
        if job:
            with self.transaction() as store:
                work = store.get(c.Work, job.work_id)
                goal, named = f"{work.id} · {work.goal[:2000]}", work.task_id
            context += (told + "\n" if (told := task_board.context(self.view_store, named)) else "")
        context += spawn_mcp.contract_hint(self.root, project, directory, spec.cli)
        text = (f"{spec.name} · {project} · role {spec.role_id} · hub {spec.hub_id} · "
                f"coordinator {self.item.coordinator_id}\nWorkspace {place.id}: {place.directory}\n"
                f"{context}{self.duties(agent)}\nAssignment: {job.id if job else 'none'} {goal}\n{directive}")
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
            self.item = (brief_delivery.mark(store, self.item) if delivered
                         else store.edit(self.item, "brief", delivery_status="pending"))
        self.effect = None

    def duties(self, agent) -> str:
        """The role in full and how work is handed over. Nothing here has to be asked for."""
        card = agent_card.text(agent_card.card(self.root, agent.agent_id, self.command.project, agent.session_ref))
        answer = ('Answer a review with message {kind: "pass" | "changes", text}.' if self.spec.role_id == "critic"
                  else 'When your work is committed, hand it over with message {kind: "submit", text}.')
        return f"{card}\n{answer}\nRead the project contract."

    def name_chat(self, agent):
        """The launch names the chat as Rename does. A launch never fails over its name."""
        try:
            # The watcher indexes the file, as it does after every hook. A rebuild here would cost one per launch.
            for _, folder, meta in memberships.chats_on_disk(self.root, agent.agent_id):
                if meta.get("session_ref") == agent.session_ref:
                    chatstore.set_name(folder / "meta.json", chatstore.checked_name(self.spec.name), keep=True)
        except (OSError, ValueError, HTTPException) as exc:
            logging.getLogger(__name__).warning("Chat of %s stays unnamed: %s", self.item.id, exc)

    def failed(self, exc):
        item = self.item
        code = None
        failure = None
        reason = f"{self.step}: {type(exc).__name__}"
        uncertain = bool(self.effect) or self.step == "identity"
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
        elif self.step in ("branch", "worktree", "workspace", "checkout", "directory"):
            failure = c.LaunchFailure.WORKSPACE_FAILED
        if isinstance(exc, UncertainWorkspace):
            reason = str(exc)
        if (self.spec.workspace.type == "existing" and item.session_id and item.stage != "ready"
                and self.step != "session"):
            uncertain = True
        reconciliation = item.reconciliation
        if isinstance(exc, spawn_directory.DirectoryChanged):
            uncertain = True
            reconciliation = reasons.text("reconciliation_needed")
        if uncertain:
            code = c.ErrorCode.RECONCILIATION_REQUIRED
        with self.transaction() as store:
            current = store.get(c.Item, item.id)
            if current.version > item.version:
                self.item = current
                return
            item = current
            if self.effect and store.needs_reconciliation(item):
                expire_launches(store)
                self.item = store.get(c.Item, item.id)
                return
            try:
                self.finish(store, None, "reconcile" if uncertain else "cancelled")
            except Unconfirmed:
                # The lease may expire after the check above. Commit that outcome
                # with this item and let the remaining siblings run.
                self.item = reconcile_launch(store, item, self.step)
                return
            params = item.parameters | ({"fields": self.fields} if self.fields else {})
            if item.stage == "ready":
                self.item = store.edit(item, "brief failed", delivery_status="failed", delivery_error="delivery_failed",
                                       reason=reason, error=code, parameters=params)
            else:
                retry = retryable(self.step, exc, uncertain=uncertain)
                self.item = store.edit(item, "failed", stage="failed", last_stage=item.stage, failed_step=self.step,
                                       failure=failure, error=code, reason=reason, retry=retry, parameters=params,
                                       reconciliation=reconciliation,
                                       session_id=None if retry else item.session_id)


def run(view_store, actor, body, *, hub, api_url: str = ""):
    if not mode.team_enabled(view_store.data_root):
        refuse(c.ErrorCode.TEAM_STOPPED, "Team mode disabled")
    preview = body.get("preview", False)
    if not isinstance(preview, bool):
        raise HTTPException(422, "preview must be a boolean")
    body = {k: v for k, v in body.items() if k != "preview"}
    try:
        cmd = Batch.model_validate(body)
        specs = cmd.expand()
    except ValueError as exc:
        raise HTTPException(422, validation_problem(reasons.text("invalid_launch_parameters"), exc)) from exc
    if not cmd.request_id.strip():
        raise HTTPException(422, "Missing request_id")
    terminal = Terminal(view_store, hub, api_url)
    runners = [Runner(view_store, actor, terminal, cmd, spec, direct)
               for spec, direct in zip(specs, cmd.items, strict=True)]
    if preview:
        if cmd.retry:
            raise HTTPException(422, "Preview a new launch")
        with Store.open(view_store.data_root, actor, view_store, write=False) as current:
            snapshot = Preview(current)
            _, receipt = current.check_receipt("ops_spawn", body)
            if receipt:
                return snapshot.response(readback(current, json.loads(receipt[1])))
            expire_launches(snapshot)
            plan(snapshot, runners)
            settings = registry.settings(current, cmd.project)
            result = Preview(current).response({"items": [
                {"parameters": r.parameters(), "key": r.spec.key, "expected": r.selection.expected if r.selection else {},
                 **r.problem, **spawn_existing.preview(current, r),
                 **({"fields": r.fields} if r.fields else {})} for r in runners]})
        for row, runner in zip(result["items"], runners, strict=True):
            details = spawn_repository.preview(runner, settings, snapshot)
            row.update(details)
            if runner.names:
                row["names"] = runner.names
            if runner.suggested:
                row["expected"]["names"] = runner.suggested
            if "base_sha" in details:
                row["expected"].update(details)
            row.update(reasons.of(row.get("reason")))
        return result
    # Commit recovery separately so disputed effects remain recorded on conflict.
    with runners[0].transaction() as store:
        _, receipt = store.check_receipt("ops_spawn", body)
        if receipt:
            ids = json.loads(receipt[1])
            saved = [store.get(c.Item, key) for key in ([ids] if isinstance(ids, str) else ids)]
            if all(i.stage in ("ready", "failed") and i.delivery_status != "pending" for i in saved):
                return readback(store, ids)
        else:
            packet_owner(store, cmd)
        expire_launches(store)
    runner = runners[0]
    pending = None
    if cmd.retry and not receipt:
        with Store.open(runner.root, actor, view_store) as store:
            old = store.get(c.Item, cmd.retry)
            if spawn_reconcile.candidate(old):
                runner.validate_retry(store, old)
                pending = old
    with spawn_reconcile.probe(runner, pending) as reason, runner.transaction() as store:
        if reason and pending:
            store.expect(store.get(c.Item, pending.id), pending.version)
            runner.validate_retry(store, pending)
            return {"launch_id": pending.launch_id, "items": [item_result(pending.model_copy(update={"reason": reason}))]}
        execute = False

        def reserve():
            nonlocal execute
            execute = True
            if cmd.retry:
                old = store.get(c.Item, cmd.retry)
                owner = runners[0].validate_retry(store, old)
                if spawn_reconcile.candidate(old):
                    if pending != old:
                        refuse(c.ErrorCode.VERSION_CONFLICT, "Refresh before editing", 409, fields=["version"])
                    if not runners[0].resuming:
                        execute = False
                        return [spawn_reconcile.ended(store, old).id]
                return [runners[0].retry(store, owner, old)]
            owner = plan(store, runners)
            for runner in runners:
                if not runner.problem and not runner.spec.hub_id:
                    hub = slots.create(store, cmd.team_id, runner.spec.role_id, name=runner.spec.name.strip())
                    runner.spec = runner.spec.model_copy(update={"hub_id": hub.id})
            launch = store.add(c.Launch, "spawn", request_id=cmd.request_id, project=cmd.project,
                               team_id=cmd.team_id, initiator=actor, defaults=cmd.defaults)
            ids = []
            for index, runner in enumerate(runners):
                spec = runner.spec
                outcome = (dict(stage="failed", failed_step="preflight", last_stage="planned", **runner.problem)
                           if runner.problem else dict(stage="planned",
                                                       reason="Waiting for a turn in this batch" if index else None))
                ids.append(store.add(c.Item, "planned", launch_id=launch.id, coordinator_id=owner,
                                     parameters=runner.parameters(), key=spec.key, name=spec.name,
                                     mode=spec.mode, start=spec.start, hub_id=spec.hub_id, **outcome).id)
            return ids

        ids = store.once("ops_spawn", body, reserve)
        if not execute:
            return readback(store, ids)
        for runner, key in zip(runners, ids, strict=True):
            runner.item = store.get(c.Item, key)
    for runner in runners:
        if not runner.problem:
            runner.launch()
    if any(r.spec.workspace.type == "existing" for r in runners):
        with Store.open(view_store.data_root, actor, view_store, write=False) as current:
            return {"launch_id": runners[0].item.launch_id,
                    "items": [item_result(r.item) | spawn_existing.details(current, r.item) for r in runners]}
    return {"launch_id": runners[0].item.launch_id,
            "items": [item_result(runner.item) for runner in runners]}


def item_result(item):
    result = c.public(item) | saved_reason(item) | spawn_reconcile.advice(item)
    if item.error == c.ErrorCode.VERSION_CONFLICT and "fields" in item.parameters:
        result["fields"] = item.parameters["fields"]
    return result


def readback(store, ids):
    if isinstance(ids, str):  # Receipts written before batch support.
        ids = [ids]
    items = []
    for key in ids:
        item = store.get(c.Item, key)
        if store.needs_reconciliation(item):
            if len(ids) == 1:
                Runner.require_reconciled(store, item)
            item = item.model_copy(update={"retry": False, "error": c.ErrorCode.RECONCILIATION_REQUIRED})
        items.append(item_result(item) | spawn_existing.details(store, item))
    return {"launch_id": items[0]["launch_id"], "items": items}
