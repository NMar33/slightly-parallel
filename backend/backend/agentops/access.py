"""Check current SP identity and the complete grant chain at the point of use."""
from datetime import timezone
from pathlib import Path

from fastapi import HTTPException

from .. import chatstore, clocktime, file_safety, memberships, msgdeliver, msgledger
from .mode import flags
from . import contract as c, reasons
from .store import Store, refuse


def visible_agent(view, agent_id, project):
    """Project-scoped identity for Registry conflicts, previews and reads.
    The operator is no project member, yet a resource of theirs is not ownerless."""
    if agent_id == "operator":
        return agent_id
    return agent_id if agent_id and member(view, agent_id, project) else None


def seat_index(store: Store):
    index = {}
    for seat in store.all(c.Participation):
        index.setdefault((seat.agent_id, seat.session_ref), []).append(seat)
    return index


def active_seats(store: Store, agent_id: str, session_ref: str, *, index=None) -> list[c.Participation]:
    seats = store.all(c.Participation) if index is None else index.get((agent_id, session_ref), ())
    return [p for p in seats
            if p.agent_id == agent_id and p.session_ref == session_ref and p.left_at is None]


def serves(team, project):
    """Whether this team works in the project now."""
    return project in team.projects and team.status != "archived"


def active_member(store: Store, agent_id: str, session_ref: str, project: str, *, index=None) -> bool:
    seats = active_seats(store, agent_id, session_ref, index=index)
    if not seats:
        return False
    binding = member_binding(store.view_store, agent_id, project)
    if not binding or binding[0]["session_ref"] != session_ref:
        return False
    for seat in seats:
        team = store.get(c.Team, store.get(c.Hub, seat.hub_id).team_id)
        if serves(team, project):
            return True
    return False


class MembershipFacts(c.Model):
    active_member: bool = False
    replacement: c.Replacement | None = None


def membership_facts(store: Store, agent: str, session: str, project: str, *, index=None) -> MembershipFacts:
    active = active_member(store, agent, session, project, index=index)
    replacement = store.replacement(agent, session, project)
    if replacement:
        binding = member_binding(store.view_store, agent, project)
        if not binding or binding[0]["session_ref"] != session:
            replacement = None
    return MembershipFacts(active_member=active, replacement=replacement)


def member(view_store, agent_id, project):
    binding = member_binding(view_store, agent_id, project)
    return binding[0] if binding else None


class OneReading:
    """A view for one answer about many agents: everybody from the store's own list in
    memory, and only the members of teams (``exact``) from their files.

    Asked one by one, each agent costs file calls. Beside a busy thread each call waits
    for the interpreter: the page of 432 chats took 27 s and slowed every other request.
    Use it for a single answer, never for a decision that writes. The list follows the
    disk by a rebuild: a second as a rule, two minutes when a file event was lost."""

    def __init__(self, view):
        self._view = view
        self._named = None
        self._from_disk = {}
        self.exact: frozenset[str] = frozenset()

    def __getattr__(self, name):
        return getattr(self._view, name)

    def ahead(self, members):
        """Read the files before the journal is locked: every command waits for that lock,
        and two pages would wait for each other. ``members``: who had a seat a moment ago."""
        self.exact = members
        self._read()

    def settle(self, members):
        """The members as the locked journal has them. Anyone new is read one by one."""
        if self._named is not None:
            for agent in members - self.exact:
                self._origins.pop(agent, None)
        self.exact = members

    def _read(self):
        """The chat in each folder's name, the first by project, as ``msgdeliver.chat_meta`` takes it."""
        if self._named is None:
            rows, named, folders = {}, {}, {}
            for row in self._view.agents():
                rows.setdefault(str(row["agent_id"] or ""), []).append(row)
                named.setdefault(row["_folder"], row)
                if row["_folder"] in self.exact:
                    folders.setdefault(row["_folder"], []).append(Path(row["_chat_path"]).parent)
            self._origins = memberships.origins_of(
                row for agent, chats in rows.items() for row in memberships.own_rows(agent, chats) or chats)
            for agent in self.exact:
                self._look(agent, named, folders.get(agent, ()))
            self._fold = memberships.fold_disk(self._view.data_root, self._origins)
            self._named = named
        return self._named

    def _look(self, agent, named, folders):
        """A member's file, read once from where the list in memory has it: a walk through
        the projects costs a file call for each. A chat that is not there any more, or does
        not plainly say whose it is and which project's, is left to ``on_disk``. The price:
        a second folder of the chat, in another project, shows after the list is rebuilt."""
        try:
            chats = [chat for folder in folders
                     for chat in file_safety.read_changed(folder / "meta.json", "chat", lambda at=folder: memberships.chats_in([at]))]
        except OSError:
            chats = []
        self._origins.pop(agent, None)
        if chats and all(meta.get("agent_id") == agent and meta.get("project") == origin
                         and not chatstore.project_folder_of(folder).startswith(".") for origin, folder, meta in chats):
            self._origins[agent] = tuple(dict.fromkeys(origin for origin, _, _ in chats))
            named[agent] = chats[0][2] | {"_says_whose": True}

    def found(self, agent_id):
        """The agent's projects and the chat in the folder of its own name, as ``on_disk``."""
        meta = self._read().get(agent_id)
        if agent_id not in self._origins:
            if agent_id not in self._from_disk:
                self._from_disk[agent_id] = on_disk(self._view, agent_id)
            return self._from_disk[agent_id]
        known = meta and meta["_says_whose"] and msgledger.AGENT_RE.match(agent_id)
        return self._fold.members(agent_id), meta if known else None


def on_disk(view_store, agent_id):
    current = memberships.agent_view(view_store, agent_id, for_write=True)
    return (current.members, msgdeliver.chat_meta(view_store.data_root, agent_id)) if current else ((), None)


def member_binding(view_store, agent_id, project):
    members, meta = (view_store.found(agent_id) if isinstance(view_store, OneReading)
                     else on_disk(view_store, agent_id))
    if (project not in members or not meta or meta.get("helper") or meta.get("agent_id") != agent_id
            or not meta.get("session_ref")):
        return None
    return meta, members


def authentic(store: Store, grant: c.Grant) -> bool:
    """Every revision needs an authorized writer. Revocation is permanent."""
    authors = {version: actor for _, key, version, actor, _, _ in store._state.events if key == grant.id}
    authors.update({row["version"]: store.actor for _, kind, row, _ in store._pending
                    if kind == "Grant" and row["id"] == grant.id})
    if authors.get(1) != grant.issuer or len(authors) != grant.version:
        return False
    for version, author in authors.items():
        if author not in ("operator", grant.issuer):
            return False
        prior = store.get(c.Grant, grant.id, version)
        if (prior.revoked_at or prior.issuer != grant.issuer or prior.parent_id != grant.parent_id
                or prior.agent_id != grant.agent_id or prior.session_ref != grant.session_ref):
            return False
    return True


def live(store: Store, grant: c.Grant, project: str, now, *, required=None, proposed=False, team_wide=False, replacing=None) -> bool:
    seen = set()
    while True:
        if grant.id in seen or grant.revoked_at or project not in grant.scope.projects:
            return False
        if team_wide and grant.scope.role_ids is not None:
            return False
        if replacing and (grant.participation_id == replacing.id or grant.issuer == replacing.agent_id):
            return False
        if proposed:
            if grant.issuer != store.actor:
                return False
            proposed = False
        elif not authentic(store, grant):
            return False
        seen.add(grant.id)
        if required and not covers(grant, *required):
            return False
        if grant.expires_at and now >= grant.expires_at.astimezone(timezone.utc).replace(microsecond=0):
            return False
        meta = member(store.view_store, grant.agent_id, project)
        if not meta or meta["session_ref"] != grant.session_ref:
            return False
        if grant.participation_id:
            seat = store.find(c.Participation, grant.participation_id)
            if (not seat or seat.left_at or seat.agent_id != grant.agent_id
                    or seat.session_ref != grant.session_ref):
                return False
            bound = store.get(c.Hub, seat.hub_id)
            if store.get(c.Team, bound.team_id).status == "archived":
                return False
        if not grant.parent_id:
            return grant.issuer == "operator"
        parent = store.find(c.Grant, grant.parent_id)
        if not parent or parent.agent_id != grant.issuer:
            return False
        if ("delegate" not in parent.actions or not set(grant.actions) <= set(parent.delegable)
                or (grant.delegable and "redelegate" not in parent.actions)):
            return False
        grant = parent


def covers(grant, action, team_id, role_id, model, count):
    if action not in grant.actions and not (action == "manage" and "spawn" in grant.actions):
        return False
    scope = grant.scope
    if scope.team_ids is not None and team_id not in scope.team_ids:
        return False
    if action == "spawn":
        if scope.models is not None and model not in scope.models:
            return False
        if type(count) is not int or count <= 0 or count > scope.limits.get("spawn", count):
            return False
    if role_id is not None or action == "spawn":
        if scope.role_ids is not None and role_id not in scope.role_ids:
            return False
    return True


def stopped(team: c.Team, action: str) -> str | None:
    """Why a team's own state rules out an action, whoever asks."""
    if team.status == "archived":
        return "Team is archived"
    return "Team is paused" if team.status == "paused" and action in ("spawn", "issue") else None


def require(store: Store, project: str, action: c.Action, *, team_id=None,
            role_id=None, model=None, count=1, work_only=False, team_wide=False, replacing=None) -> c.Grant | None:
    view = store.view_store
    if view is None:
        refuse(c.ErrorCode.FORBIDDEN, "Project unavailable")
    enabled = flags(view.data_root, project, store=store)
    registry_action = action == "create_resource" or action == "transfer" and not work_only
    if not (enabled.registry if registry_action else enabled.team):
        refuse(c.ErrorCode.TEAM_STOPPED, reasons.text("registry_off_in", project=project) if registry_action else "Team mode is off", 409)
    if store.actor != "operator" and not member(view, store.actor, project):
        refuse(c.ErrorCode.NO_MEMBERSHIP, "Project membership required")
    if team_id:
        team = store.find(c.Team, team_id)
        if not team or project not in team.projects:
            refuse(c.ErrorCode.FORBIDDEN, "Team unavailable")
        if reason := stopped(team, action):
            refuse(c.ErrorCode.TEAM_STOPPED, reason, 409)
    if store.actor == "operator":
        return None
    now = clocktime.now().astimezone(timezone.utc)
    for grant in store.all(c.Grant):
        if (grant.agent_id == store.actor and live(
                store, grant, project, now, team_wide=team_wide, replacing=replacing,
                required=(action, team_id, role_id, model, count))):
            return grant
    refuse(c.ErrorCode.FORBIDDEN, f"An active {action} grant is required")
    return None


def require_all(store: Store, project: str, team_id: str, action: c.Action, **scope) -> c.Grant | None:
    """The right in each project of a shared team. A grant covers one project, so each needs its own.

    The team's structure and state take this check. Work, requests, launches and roles in one project take ``require``."""
    grant = require(store, project, action, team_id=team_id, **scope)
    for other in store.get(c.Team, team_id).projects:
        if other == project:
            continue
        try:
            require(store, other, action, team_id=team_id, **scope)
        except HTTPException as exc:
            if exc.status_code != 403:
                raise
            refuse(c.ErrorCode.FORBIDDEN, reasons.text("right_in_every_project", project=other))
    return grant
