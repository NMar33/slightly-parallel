"""The coordinator's own verbs: start agents, replace one, end one. Each is one call with flat fields.

They add no rights. Every step goes through the same checks as the page's commands."""
import json
import re
import subprocess
from pathlib import Path

from fastapi import HTTPException

from .. import agent_roles, mcp_args, memberships, msgledger
from . import (access, commands, connections, contract as c, pool, reasons, registry, replacement,
               requests, roles, slots, spawn, spawn_repository, team_messages, team_models, workspace)
from .store import Store, refuse

#: Who changes files gets a copy of their own. Who only reads works in the project's folder.
WRITERS = ("worker", "bug-hunter")
AGENT_FIELDS = ("name", "role", "goal", "model", "reasoning", "cli")
WORKTREE = "worktree"


def key_of(body: dict) -> str:
    if not mcp_args.valid_request_id(body.get("request_id")):
        raise HTTPException(422, mcp_args.REQUEST_ID_RULE)
    return body["request_id"]


def version_of(view, agent: str, team_id: str) -> int:
    with Store.open(view.data_root, agent, view) as store:
        return store.get(c.Team, team_id).version


def own_team(store, project: str, agent: str, named: str | None = None) -> str | None:
    """The team a command without a name is about: the one this agent leads, or the only one it sits in."""
    if named:
        found = [team.id for team in store.all(c.Team) if access.serves(team, project)
                 and (team.id == named or slots.same(team.name, named))]
        if not found:
            refuse(c.ErrorCode.FORBIDDEN, "Team unavailable")
        if len(found) > 1:
            raise HTTPException(422, "You are in several teams. Name one in team_id")
        return found[0]
    seats = {seat.hub_id for seat in store.all(c.Participation) if seat.agent_id == agent and not seat.left_at}
    hubs = [hub for hub in store.all(c.Hub) if hub.id in seats and access.serves(store.get(c.Team, hub.team_id), project)]
    leads = {hub.team_id for hub in hubs if hub.purpose == "coordinate"}
    teams = leads or {hub.team_id for hub in hubs}
    if len(teams) > 1:
        raise HTTPException(422, "You are in several teams. Name one in team_id")
    return next(iter(teams), None)


def needed_team(store, project: str, agent: str, named: str | None = None) -> str:
    team = own_team(store, project, agent, named)
    if not team:
        raise HTTPException(422, "You are in no team here. Name one in team_id")
    return team


# -- team_spawn --------------------------------------------------------------------

def run_spawn(view, agent: str, body: dict, *, hub, api_url: str) -> dict:
    project, key = body["project"], key_of(body)
    wanted = body.get("agents")
    flat = {field: body[field] for field in AGENT_FIELDS if body.get(field)}
    if wanted is None:
        wanted = [flat]
    elif flat or not isinstance(wanted, list) or not wanted or any(
            not isinstance(one, dict) or one.keys() - set(AGENT_FIELDS) for one in wanted):
        raise HTTPException(422, f"Describe one agent by its fields, or several in agents. Fields: {', '.join(AGENT_FIELDS)}")
    if any(not isinstance(value, str) for one in wanted for value in one.values()):
        raise HTTPException(422, "Each field of an agent is text")
    with Store.open(view.data_root, agent, view) as store:
        commands.check_actor(store, body)
        saved = started(store, agent, key)
        team = None if saved else own_team(store, project, agent, body.get("team_id"))
    if saved:       # The names and the team were chosen for the first call. This one only reads what came of it.
        return answered(view, agent, project, saved)
    if team is None:
        team = commands.run(view, agent, "ops_graph", {
            "project": project, "request_id": key, "session_id": body["session_id"], "name": project, "changes": [
                {"op": "hub", "key": "coordinator", "name": "coordinator", "purpose": "coordinate"},
                {"op": "join", "hub_id": "coordinator", "to": agent}]})["team_id"]
    items = prepared(view, agent, project, team, wanted)
    result = spawn.run(view, agent, {"project": project, "team_id": team, "request_id": key, "items": items},
                       hub=hub, api_url=api_url)
    return answered(view, agent, project, [row["id"] for row in result["items"]])


def started(store, agent: str, key: str) -> list[str]:
    launches = {row.id for row in store.all(c.Launch) if row.request_id == key and row.initiator == agent}
    return [row.id for row in store.all(c.Item) if row.launch_id in launches]


def prepared(view, agent: str, project: str, team_id: str, wanted: list[dict], *, fixed: dict | None = None) -> list[dict]:
    """The launch's items. ``fixed``: what a replacement already decided about the place and the copy."""
    with Store.open(view.data_root, agent, view) as store:
        settings = registry.settings(store, project)
        cards = {role.id for role in roles.catalog(store)}
        taken = [hub.name for hub in store.all(c.Hub) if hub.team_id == team_id]
    git = in_git(view.data_root, project)
    items = []
    for one in wanted:
        role = one.get("role") or "worker"
        if role not in cards:
            raise HTTPException(422, f"Unknown role {role}. Choose one of {', '.join(sorted(cards))}")
        name = one.get("name") or free(role, taken)
        taken.append(name)
        choice = team_models.resolve(view, settings, one.get("model", ""), one.get("cli", ""))
        item = {"key": name, "name": name, "role_id": role, "start": "go", **choice,
                "workspace": {"type": WORKTREE if git and role in WRITERS else "project"}}
        if one.get("goal"):
            item["goal"] = one["goal"]
        if one.get("reasoning"):
            cli = choice.get("cli") or (settings.tiers[choice["tier"]]["cli"] if settings and "tier" in choice else "")
            item["reasoning"] = one["reasoning"].strip().casefold()
            if cli:
                item["reasoning"] = team_models.effort(str(cli), one["reasoning"])
            else:
                item["reasoning"] = fitted(view, agent, project, team_id, item)
        items.append({key: value for key, value in (item | (fixed or {})).items() if value != ""})
    return items


def fitted(view, agent: str, project: str, team_id: str, item: dict) -> str:
    """The effort for a CLI that the role, the team or the project chooses."""
    from .spawn_model import select
    wanted = item["reasoning"]
    plain = {key: value for key, value in item.items() if key != "reasoning"}
    with Store.open(view.data_root, agent, view) as store:
        command = spawn.Batch(project=project, request_id="choice", team_id=team_id, items=[plain])
        return team_models.effort(select(store, command, spawn.New.model_validate(plain), plain).cli, wanted)


def free(role: str, taken: list[str]) -> str:
    """The role's own name, then critic-2, critic-3."""
    name, number = role, 1
    while any(slots.same(name, other) for other in taken):
        number += 1
        name = f"{role}-{number}"
    return name


def in_git(root, project: str) -> bool:
    try:
        folder = spawn_repository.project_folder(root, project)
        return Path(workspace.git(folder, "rev-parse", "--show-toplevel")) == folder
    except Exception:  # noqa: BLE001 — no repository, no Git, no folder: the launch itself says what is wrong
        return False


def answered(view, agent: str, project: str, ids: list[str]) -> dict:
    """Link the new places to the critic, then say in a few words what runs."""
    with memberships.locked(view.data_root), Store.open(view.data_root, agent, view, write=True) as store:
        items = [store.get(c.Item, key) for key in ids]
        team_id = store.get(c.Launch, items[0].launch_id).team_id
        link_critic(store, project, team_id)
        return {"team_id": team_id, "agents": [described(store, item) for item in items]}


def link_critic(store, project: str, team_id: str) -> None:
    """Draw the review route from each working place to the team's one critic, in whichever order they came.
    With a second critic nobody guesses: the routes that exist stay, and new ones are named."""
    critics = [hub for hub in store.all(c.Hub) if hub.team_id == team_id and hub.purpose == "review"]
    try:
        access.require(store, project, "graph", team_id=team_id)
    except HTTPException:
        return
    if len(critics) != 1:
        return
    # A route to a program is no review by the critic. One that was turned off stays off.
    linked = {edge.from_hub for edge in store.all(c.Connection)
              if edge.to_hub == critics[0].id or edge.enabled and store.get(c.Hub, edge.to_hub).purpose == "review"}
    readers = {seat.hub_id for seat in store.all(c.Participation) if not seat.left_at
               and (role := roles.current(store, seat.agent_id, seat.session_ref)) and role.role_id not in WRITERS
               and role.role_id in agent_roles.BUILTINS}
    rule = connections.find_rule(store, "review")
    for hub in store.all(c.Hub):
        if hub.team_id == team_id and hub.purpose == "work" and hub.id not in linked | readers and rule:
            store.add(c.Connection, "connected", from_hub=hub.id, to_hub=critics[0].id, type_id=rule.id,
                      type_version=rule.version)


def described(store, item: c.Item) -> dict:
    place = store.find(c.Workspace, item.workspace_id) if item.workspace_id else None
    reviewer = next((store.get(c.Hub, edge.to_hub).name for edge in store.all(c.Connection)
                     if edge.enabled and edge.from_hub == item.hub_id and store.get(c.Hub, edge.to_hub).purpose == "review"), None)
    parameters = item.parameters
    shown = {"slot": item.name, "agent_id": item.agent_id, "role": parameters.get("role_id"), "cli": parameters.get("cli"),
             "model": parameters.get("model"), "reasoning": parameters.get("reasoning"),
             "branch": (place.ref or "").removeprefix("refs/heads/") if place else None,
             "worktree": place.directory if place and place.workspace_type == WORKTREE else None,
             "reviewer": reviewer, "status": item.stage,
             "reason": item.reconciliation or item.reason
             if item.stage != "ready" or item.delivery_status == "failed" else None}
    return {key: value for key, value in shown.items() if value}


# -- the end of a seat ---------------------------------------------------------------

def seat_at(store, project: str, team_id: str, name: str, seen: str | None = None) -> c.Participation:
    """Who holds the place now. ``seen``: the participation the page showed, which also picks one of a pool.
    Somebody else there by now is never taken for them."""
    if not seen:
        return pool.seat_of(store, project, slots.Named(name), team_id=team_id)
    hub = pool.address(store, project, slots.Named(name), issuing=False, team_id=team_id)
    seat = store.find(c.Participation, seen)
    if not seat or seat.left_at or seat.hub_id != hub.id:
        refuse(c.ErrorCode.VERSION_CONFLICT, "Participation ended", 409)
    return seat


def seat_in(store, project: str, agent: str, body: dict) -> tuple[c.Participation, c.Hub]:
    """The one participant of the named place, when this agent may change it."""
    name = body.get("slot")
    if not isinstance(name, str) or not name.strip():
        raise HTTPException(422, "Name the place in slot")
    team = needed_team(store, project, agent, body.get("team_id"))
    seat = seat_at(store, project, team, name, body.get("participation_id"))
    hub, _, _ = replacement.authorize(store, project, seat)
    if seat.agent_id == agent:
        raise HTTPException(409, "Choose another participant")
    return seat, hub


def safe_to_end(view, hub, seat: c.Participation, place: c.Workspace | None, force: bool) -> None:
    """Refuse to lose unfinished work: a turn that runs now, or changes nobody committed."""
    if force:
        return
    if place and place.repository and Path(place.directory).is_dir():
        try:
            dirty = team_messages.changed_files(Path(place.directory))
        except (workspace.InvalidWorkspace, OSError, subprocess.SubprocessError):
            dirty = ["?"]
        if dirty:
            raise HTTPException(409, {"reason": "This place has uncommitted changes. Use force to go on without them",
                                      "detail": "This place has uncommitted changes. Use force to go on without them: "
                                                + ", ".join(dirty[:10])})
    row = terminal_of(view.data_root, hub, seat)
    if row and row.get("state") == "working":
        raise HTTPException(409, "This agent is working now. Wait, or use force to end its turn")


def terminal_of(root, hub, seat) -> dict | None:
    kept = replacement.tab(root, seat)
    return hub.listed(root, kept["id"], fresh_links=True) if kept and hub else None


def close_terminal(view, hub, seat: c.Participation, project: str) -> bool:
    """Whether the program is proven gone. The rights were checked with the seat."""
    try:
        return bool(replacement.stop(view, {"project": project, "participation_id": seat.id,
                                            "expected_version": seat.version}, hub)["stopped"])
    except HTTPException:
        return False


def leave(store, project: str, seat: c.Participation, successor: c.Assignment | None = None) -> None:
    """End a seat. Its open work goes to the successor's assignment, or stops with it."""
    for job in store.all(c.Assignment):
        if job.participation_id != seat.id or job.status in c.ENDED:
            continue
        follows = successor if successor and successor.work_id == job.work_id else None
        for request in store.all(c.Request):
            if request.assignment_id == job.id and request.status in (*requests.OPEN, "escalated"):
                if follows:
                    store.edit(request, "handover", assignment_id=follows.id)
                else:
                    pool.close(store, pool.active(store, request), "withdrawn", outcome="withdrawn")
                    store.edit(request, "withdrawn", status="cancelled")
        store.edit(job, "left", status="cancelled", reason=reasons.text("replaced"))
        siblings = [row for row in store.all(c.Assignment) if row.work_id == job.work_id]
        old = store.get(c.Work, job.work_id)
        if old.status == "open" and all(row.status in c.ENDED for row in siblings):
            store.edit(old, "left", status="cancelled")
    for request in store.all(c.Request):
        attempt = pool.active(store, request)
        if request.to_hub == seat.hub_id and attempt and attempt.executor == seat.agent_id:
            pool.close(store, attempt, "handover", outcome="transferred")
            store.edit(request, "handover", status="queued")
    place = store.find(c.Workspace, seat.workspace_id) if seat.workspace_id else None
    if place and place.writer_id == seat.agent_id:
        store.edit(place, "left", writer_id=None)
    try:
        access.require(store, project, "transfer", team_id=store.get(c.Hub, seat.hub_id).team_id)
        may_own = True
    except HTTPException:       # Without the right the records stay as they are, for somebody who has it.
        may_own = False
    for use in store.all(c.Use):
        if use.agent_id == seat.agent_id and not use.ended_at and place and use.workspace_id == place.id:
            store.edit(use, "left", ended_at=c.timestamp())
            resource = store.get(c.Resource, use.resource_id)
            if resource.owner == seat.agent_id and may_own:       # Somebody has to answer for the branch and the folder.
                store.edit(resource, "left", owner=store.actor)
    for grant in store.all(c.Grant):
        if grant.participation_id == seat.id and not grant.revoked_at:
            store.edit(grant, "participation ended", revoked_at=c.timestamp())
    store.edit(seat, "left", left_at=c.timestamp())
    pool.dispatch(store, project)


def settle_on(view, agent: str, body: dict, operation: str, seen: c.Participation, may) -> None:
    """Tie this request to the participant who leaves, before anything happens to them. A repeat finds the same one,
    whoever sits there by then, and the same request with other fields is refused."""
    with memberships.locked(view.data_root), Store.open(view.data_root, agent, view, write=True) as store:
        def choose():
            current, _ = seat_in(store, body["project"], agent, body)
            if current.id != seen.id:
                refuse(c.ErrorCode.VERSION_CONFLICT, "Participation ended", 409)
            may(store, current)
            return {"participation_id": current.id}

        store.once(operation, said(body), choose)


def said(body: dict) -> dict:
    return {key: value for key, value in body.items() if key not in ("agent_id", "session_id")}


def settled_on(store, body: dict, operation: str) -> c.Participation | None:
    _, done = store.check_receipt(operation, said(body))
    return store.get(c.Participation, json.loads(done[1])["participation_id"]) if done else None


def run_stop(view, agent: str, body: dict, *, hub) -> dict:
    project, _ = body["project"], key_of(body)
    with Store.open(view.data_root, agent, view) as store:
        chosen = settled_on(store, body, "team_stop")
        seat = chosen or seat_in(store, project, agent, body)[0]
        place_hub = store.get(c.Hub, seat.hub_id)
        place = store.find(c.Workspace, seat.workspace_id) if seat.workspace_id else None
    shown = {"slot": place_hub.name, "agent_id": seat.agent_id, "status": "stopped"}
    if seat.left_at:
        return shown
    safe_to_end(view, hub, seat, place, body.get("force", False))      # On a repeat too: it may have begun new work.
    if not chosen:
        settle_on(view, agent, body, "team_stop", seat, lambda *_: None)
    with Store.open(view.data_root, agent, view) as store:
        replacement.authorize(store, project, store.get(c.Participation, seat.id))
    closed = close_terminal(view, hub, seat, project)
    with memberships.locked(view.data_root), Store.open(view.data_root, agent, view, write=True) as store:
        current = store.get(c.Participation, seat.id)
        if not current.left_at:
            replacement.authorize(store, project, current)
            leave(store, project, current)
    return shown | ({} if closed else {"terminal": "still open"})


# -- team_replace --------------------------------------------------------------------

def run_replace(view, agent: str, body: dict, *, hub, api_url: str) -> dict:
    """Start the successor first. The old participant leaves only when the new one is ready, so a launch that
    fails costs nothing. The new copy begins at the commit where the old one stands."""
    project, key, root = body["project"], key_of(body), view.data_root
    with Store.open(root, agent, view) as store:
        commands.check_actor(store, body)
        ids = started(store, agent, key)
        # Who leaves was settled by the first call. The place may have somebody else by now.
        chosen = settled_on(store, body, "team_replace")
        if ids and not chosen:
            refuse(c.ErrorCode.REQUEST_CONFLICT, "Use a new request_id", 409)
        old = chosen or seat_in(store, project, agent, body)[0]
        place_hub = store.get(c.Hub, old.hub_id)
        if not old.left_at:
            may_hand_over(store, project, old)
        place = store.find(c.Workspace, old.workspace_id) if old.workspace_id else None
        before = next((row for row in store.all(c.Item) if row.participation_id == old.id), None)
        role = roles.visible(store, project, old.agent_id, old.session_ref)
        job = newest_job(store, old)
        meta = access.member(view, old.agent_id, project)
    if not ids:
        if old.left_at:
            refuse(c.ErrorCode.NO_MEMBERSHIP, "Participation ended")
        safe_to_end(view, hub, old, place, body.get("force", False))
        was = before.parameters if before else {}
        same = not (body.get("model") or body.get("cli"))
        one = {"name": place_hub.name, "role": role.role_id if role else "worker",
               "model": body.get("model") or (str(was.get("model") or (meta or {}).get("model") or "") if same else ""),
               "cli": body.get("cli") or (str(was.get("cli") or (meta or {}).get("tool") or "") if same else ""),
               "reasoning": body.get("reasoning") or (str(was.get("reasoning") or "") if same else "")}
        fixed: dict = {"hub_id": place_hub.id}
        if body.get("goal"):
            fixed["goal"] = body["goal"]
        elif job:
            fixed["work"] = job.work_id
        if place and place.workspace_type == WORKTREE:
            fixed["workspace"] = {"type": WORKTREE, **next_copy(place)}
        items = prepared(view, agent, project, place_hub.team_id, [one], fixed=fixed)
        if not chosen:
            settle_on(view, agent, body, "team_replace", old, lambda store, seat: may_hand_over(store, project, seat))
        result = spawn.run(view, agent, {"project": project, "team_id": place_hub.team_id, "request_id": key, "items": items},
                           hub=hub, api_url=api_url)
        ids = [result["items"][0]["id"]]
    return settled(view, agent, project, ids[0], old, place, hub)


def may_hand_over(store, project: str, seat: c.Participation) -> None:
    """The rights the page's replacement asks for: ``graph``, and ``transfer`` for open work or a review."""
    hub, team, role = replacement.authorize(store, project, seat)
    working = any(job.participation_id == seat.id and job.status not in c.ENDED for job in store.all(c.Assignment))
    if working or any(request.to_hub == hub.id and attempt.executor == seat.agent_id
                      for request, attempt in team_messages.open_reviews(store, seat.agent_id)):
        access.require(store, project, "transfer", team_id=team.id, replacing=seat, role_id=role.role_id if role else "",
                       work_only=True)


def next_copy(place: c.Workspace) -> dict:
    """The commit where the old copy stands, and the first free branch and folder name after its own."""
    if not place.repository:
        raise HTTPException(409, "Neither the old copy nor its branch can be read")
    repository, branch = Path(place.repository), (place.ref or "").removeprefix("refs/heads/")
    try:
        try:
            base = workspace.git(Path(place.directory), "rev-parse", "--verify", "HEAD")
        except (OSError, subprocess.SubprocessError):       # The folder is gone. Its branch holds what was committed.
            base = workspace.branch_head(repository, place.ref or "")
        taken = set(workspace.git(repository, "for-each-ref", "--format=%(refname:short)", "refs/heads").splitlines())
    except (workspace.InvalidWorkspace, OSError, subprocess.SubprocessError) as exc:
        raise HTTPException(409, "Neither the old copy nor its branch can be read") from exc
    folder = Path(place.directory)
    stem, name = re.sub(r"-r\d+$", "", branch), re.sub(r"-r\d+$", "", folder.name)
    number = 2
    while f"{stem}-r{number}" in taken or (folder.parent / f"{name}-r{number}").exists():
        number += 1
    return {"base": base, "branch": f"{stem}-r{number}", "path": f"{name}-r{number}"}


def newest_job(store, seat: c.Participation) -> c.Assignment | None:
    order = pool.creation_order(store)
    return max((job for job in store.all(c.Assignment) if job.participation_id == seat.id and job.status not in c.ENDED
                and store.get(c.Work, job.work_id).status == "open"), key=lambda job: order[job.id], default=None)


def settled(view, agent: str, project: str, key: str, old: c.Participation, place, hub) -> dict:
    root = view.data_root
    with Store.open(root, agent, view) as store:
        item = store.get(c.Item, key)
        fresh = store.find(c.Participation, item.participation_id) if item.participation_id else None
        old = store.get(c.Participation, old.id)
        if item.stage != "ready":
            return described(store, item) | {"replaced": False}
        # Pending with a message is on its way and arrives by itself. Without one the launch was cut before it.
        unsent = item.delivery_status == "pending" and not msgledger.find_return(root, "ops_spawn:" + item.id)
        if unsent and not store.needs_reconciliation(item):
            return described(store, item) | {"status": "pending", "replaced": False}
    if item.delivery_status == "failed" or unsent:
        # It sits there and knows nothing of its task. Take it out again and leave everything to the old one.
        if fresh and not fresh.left_at and not old.left_at:
            close_terminal(view, hub, fresh, project)
            with memberships.locked(root), Store.open(root, agent, view, write=True) as store:
                current = store.get(c.Participation, fresh.id)
                replacement.authorize(store, project, current)
                leave(store, project, current)
        with Store.open(root, agent, view) as store:
            return described(store, item) | {"status": "failed", "replaced": False}
    if old.left_at:
        with Store.open(root, agent, view) as store:
            return described(store, item) | {"replaced": True}
    closed = close_terminal(view, hub, old, project)
    with memberships.locked(root), Store.open(root, agent, view, write=True) as store:
        current = store.get(c.Participation, old.id)
        if not current.left_at:
            may_hand_over(store, project, current)
            leave(store, project, current, store.find(c.Assignment, item.assignment_id) if item.assignment_id else None)
            copy = store.find(c.Workspace, item.workspace_id) if item.workspace_id else None
            if place and copy and copy.id != place.id and place.base_sha and copy.base_sha != place.base_sha:
                # The work began where the first copy began: a commit handed over shows all of it.
                store.edit(copy, "continued", base_sha=place.base_sha)
        return described(store, item) | {"replaced": True, **({} if closed else {"previous_terminal": "still open"})}
