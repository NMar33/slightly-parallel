"""Operator projection of the selected project. Never expose an unlinked chat."""
import hashlib
import json
import time
from uuid import uuid4
from typing import get_args

from fastapi import HTTPException

from . import access, context_use, mode, observations, pool, reasons
from .. import agent_roles, app_settings, file_safety, memberships, termlib
from . import session_facts
from . import role_reader, roles
from . import contract as c
from .journal import journal, stamp
from .overview import Overview
from . import spawn_terminal
from .store import Store

RUN = uuid4().hex       # A page may keep a tag over a restart, and the new server may answer otherwise.
TAG_LIVES_S = 30


def with_membership(store, project, agent):
    facts = access.membership_facts(store, agent.agent_id, agent.session_ref, project)
    return agent.model_copy(update=dict(facts))


def seated(root) -> frozenset[str]:
    """Who has a seat by the journal as last read in this process: on purpose ``fold`` and
    not ``current``, which reads the disk and wants the lock. A hint of whose files to read
    before the lock; the answer goes by the journal under it."""
    seats = journal(root / "agentops" / "commands.csv").fold.latest.get("Participation", {}).copy()
    return frozenset(seat["agent_id"] for seat in map(json.loads, seats.values()) if not seat.get("left_at"))


def said_name(meta):
    """The list in memory gives a nameless chat its id for a name."""
    name = meta.get("agent_name")
    return name if name and name != meta["agent_id"] else meta.get("name")


def project_agents(view, project):
    current = memberships.current(view)
    agents = {}
    for key in sorted(memberships.origins_of(view.agents())):
        if project not in current.members(key):
            continue
        meta = access.member(view, key, project)
        if meta:
            agents[key] = c.Agent(agent_id=key, home=current.home(key),
                                  name=said_name(meta), session_ref=meta["session_ref"])
    return agents


def tag(view, project: str, team_id: str | None = None) -> str | None:
    """What the page's answer is made of, without making it. The same tag says the page has it already. None when
    that cannot be told: another process wrote the journal, or a launch waits for a look at its terminal.

    Take it before the answer is read: a change in between then gives the next question another tag. A chat
    outside the teams counts from the rebuild of the list, as in the answer. What only time changes (a lease that
    ran out) shows with the next ``TAG_LIVES_S``."""
    from . import spawn_reconcile

    root = view.data_root
    path = root / "agentops" / "commands.csv"
    ledger, written = journal(path), stamp(path)
    if ledger.mark != written:
        return None
    if written:
        launches = ledger.fold.latest.get("Item", {}).copy()
        try:
            if file_safety.read_changed(path, "launches to look at", lambda: any(
                    spawn_reconcile.candidate(c.Item.model_validate_json(row)) for row in launches.values())):
                return None
        except OSError:
            return None
    links, seats = {}, []
    if mode.shown(root):
        links = termlib.agent_links(root, recent=True)
        # The answer takes the members of teams from their files, before the list is rebuilt. So does the tag.
        if members := seated(root):
            once = access.OneReading(view)
            try:
                once.ahead(members)
                seats = [(agent, once.found(agent)) for agent in sorted(members)]
            except (OSError, ValueError):
                return None
    files = (path.with_name("agentops.sqlite"), root / app_settings.SETTINGS_FILENAME, memberships.ledger(root))
    parts = (RUN, str(root), project, team_id, written, [stamp(file) for file in files], view.view_mtime, seats,
             spawn_terminal.clis(), int(time.time() // TAG_LIVES_S),
             sorted((sid, link["agent_id"], bool(link.get("helper"))) for sid, link in links.items()))
    return '"ao-' + hashlib.sha256(repr(parts).encode("utf-8", "surrogateescape")).hexdigest()[:32] + '"'


def read(view, project: str, team_id: str | None = None, *, terminal_id=None,
         terminal_hub=None, finish_terminal_id=None, overview: bool = False) -> c.Snapshot:
    from .commands import review_records
    from . import lifecycle, replacement, registry_read, spawn_reconcile

    disk, view = view, access.OneReading(view)
    root = view.data_root
    links = None
    affected = None
    if finish_terminal_id and mode.team_enabled(root):
        links = termlib.agent_links(root, fresh=True)
    config = {"project": c.Actions(allowed=["ops_config"])}
    team_mode = mode.shown(root)
    if team_mode:
        view.ahead(seated(root))
    with Store.open(root, "operator", view) as store:
        store.team_mode(lambda: team_mode)
        view.settle(frozenset(p.agent_id for p in store.all(c.Participation) if not p.left_at))
        settings = [cfg for cfg in store.all(c.ProjectSettings) if cfg.project == project]
        enabled, registry = mode.flags(root, project, store=store)
        if not enabled:
            objects = context_use.shown(store, project, operator_objects(store, settings))
            cursor = store.cursor if registry else 0
            scan = registry_read.project_records(store, project, objects, config) if registry else None
            return c.Snapshot(project=project, version=max(1, cursor), cursor=cursor, registry=registry,
                              agents=list(project_agents(view, project).values()) if registry else [],
                              actions=config, objects=objects, scan=scan)
        agents = {key: with_membership(store, project, agent)
                  for key, agent in project_agents(view, project).items()}
        if links is not None and finish_terminal_id:
            target = links.get(finish_terminal_id)
            if target and not target.get("helper") and target["agent_id"] in agents:
                affected = session_facts.affected(store, agents[target["agent_id"]])
        teams = {t.id: t for t in store.all(c.Team)
                 if project in t.projects and (team_id is None or t.id == team_id)}
        if team_id is not None and not teams:
            raise HTTPException(404, "Team unavailable")
        hubs = {h.id: h for h in store.all(c.Hub) if h.team_id in teams}
        actions = {key: c.Actions(allowed=["ops_access"]) for key in agents}
        for hub_id in hubs:
            actions[hub_id] = c.Actions()
        vacant = {}
        seats = []
        for p in store.all(c.Participation):
            if p.hub_id not in hubs or p.left_at:
                continue
            replacement.add_actions(store, project, p, actions)
            if p.agent_id in agents and agents[p.agent_id].session_ref == p.session_ref:
                seats.append(p)
            else:
                hub = hubs[p.hub_id]
                next_step = None
                elsewhere = pool.occupied(store, teams[hub.team_id], hub, p.agent_id)
                if not elsewhere:
                    vacant.setdefault(hub.id, []).append({"id": p.id, "version": p.version})
                if not elsewhere and hub.purpose == "coordinate" and teams[hub.team_id].status != "archived":
                    next_step = reasons.text("choose_replacement", participation=p.id, version=p.version)
                actions[p.hub_id].blocked["open_terminal"] = c.Block(
                    code=c.ErrorCode.NO_MEMBERSHIP, reason="Session unavailable in this project", next_step=next_step)
        allowed = ["ops_config", "catalog", "preview_access", "create_team", "add_current"]
        blocked = {}
        coordinated = {hubs[p.hub_id].team_id for p in seats
                       if hubs[p.hub_id].purpose == "coordinate" and not hubs[p.hub_id].manager_id
                       and not access.stopped(teams[hubs[p.hub_id].team_id], "spawn")}
        missing = c.Block(code=c.ErrorCode.FORBIDDEN, reason=reasons.text("assign_responsible_coordinator"),
                          next_step=reasons.text("add_current_agent"))
        for team in teams:
            options = lifecycle.actions(store, project, teams[team])
            if teams[team].status != "archived":
                options.allowed.append("ops_graph")
            if any(h.team_id == team and "replace" in actions[h.id].allowed for h in hubs.values()):
                options.allowed.append("replace")
            if reason := access.stopped(teams[team], "issue"):
                stopped = c.Block(code=c.ErrorCode.TEAM_STOPPED, reason=reason,
                                  next_step=reasons.text("resume_team_first") if teams[team].status == "paused" else None)
                options.blocked.update(dict.fromkeys(("ops_work", "ops_request", "spawn"), stopped))
            else:
                options.allowed.extend(["ops_work", "ops_request"])
                if team in coordinated:
                    options.allowed.extend(["spawn", "preview_spawn"])
                else:
                    options.blocked["spawn"] = missing
            actions[team] = options
        if coordinated:
            allowed.append("spawn")
        else:
            blocked["spawn"] = missing
        actions["project"] = c.Actions(allowed=allowed, blocked=blocked)
        records = [*settings, *teams.values(), *hubs.values(), *seats, *roles.catalog(store)]
        with_role = role_reader.holders(store)
        for key, agent in agents.items():
            binding = key in with_role and roles.visible(store, project, key, agent.session_ref)
            if binding:
                records.append(binding)
        records.extend(g for g in store.all(c.Grant) if g.agent_id in agents
                       and g.session_ref == agents[g.agent_id].session_ref and project in g.scope.projects)
        launches = {r.id: r for r in store.all(c.Launch) if r.team_id in teams and r.project == project}
        items = [r for r in store.all(c.Item) if r.launch_id in launches and (not r.hub_id or r.hub_id in hubs)    # One refused before it got a place.
                 and (not r.agent_id or (r.agent_id in agents and r.session_ref == agents[r.agent_id].session_ref))]
        items = [item.model_copy(update={"retry": False, "error": c.ErrorCode.RECONCILIATION_REQUIRED,
                                         "reconciliation": reasons.text("reconciliation_needed")})
                 if store.needs_reconciliation(item) else item for item in items]
        for item in items:
            if item.stage == "failed" or item.reconciliation:
                actions[item.id] = retry_actions(store, item)
        places = {r.workspace_id for r in [*items, *seats]}
        participants = {s.id: s.agent_id for s in seats}
        jobs = [r for r in store.all(c.Assignment) if r.participation_id in participants]
        assigned = {j.work_id for j in jobs}
        works = {r.id: r for r in store.all(c.Work) if r.project == project and r.id in assigned}
        jobs = [j for j in jobs if j.work_id in works]
        records.extend(review_records(store, project, set(hubs), {w.id for w in store.all(c.Work) if w.project == project}))
        records.extend(s for s in store.all(c.Subscription) if project in s.scope.projects
                       and set(s.scope.team_ids or []).intersection(teams))
        records.extend([*launches.values(), *items, *jobs, *works.values()])
        records.extend(r for r in store.all(c.Workspace) if r.id in places and r.project == project)
        records.extend(observations.records(store, works, set(participants.values())))
        states = {}
        for job in jobs:
            agent = participants[job.participation_id]
            when = job.started_at if job.status == "started" else job.accepted_at
            if (when and job.status in ("started", "accepted")
                    and (agent not in states or when > states[agent].at)):
                states[agent] = c.State(status=job.status, source="agent", at=when)

        objects = summarize(store, context_use.shown(store, project, operator_objects(store, records)), actions)
        later = later_ready(store, items)
        for obj in objects:
            if obj["id"] in later:
                obj["later_ready"] = later[obj["id"]]
        scan = registry_read.project_records(store, project, objects, actions) if registry else None
        for obj in objects:
            if obj.get("type") == "Hub" and obj["id"] in vacant:
                obj["vacant_seats"] = vacant[obj["id"]]
        cursor = store.cursor
        facts = Overview(store, project, seats, hubs) if overview else None
        enabled = mode.last_enabled(store, teams)       # The operator's page: an agent is answered by commands.read_own.
    spawn_reconcile.terminals(root, terminal_hub, project, items, objects, actions)
    if facts:
        facts.complete(view, objects)
    sessions = []
    if links is None:
        links = termlib.agent_links(root, recent=terminal_id is None) if agents else {}
    for sid, link in links.items():
        key = link["agent_id"]
        if key in agents and not link.get("helper"):
            # The terminal asked about is checked again after the look at it: never from this answer's reading.
            session = session_facts.session_for(disk if sid in (terminal_id, finish_terminal_id) else view,
                                                project, agents[key], sid,
                                                terminal_hub if sid == terminal_id else None,
                                                affected if sid == finish_terminal_id else None)
            if session:
                sessions.append(session)
                actions[key] = c.Actions(allowed=["ops_access", "open_terminal"])
    return c.Snapshot(project=project, team_mode=True, registry=registry, team_id=team_id,
                      clis=spawn_terminal.clis(),
                      version=teams[team_id].version if team_id else max(1, cursor), cursor=cursor,
                      agents=list(agents.values()), sessions=sessions, actions=actions, states=states,

                      objects=objects, scan=scan, mode_enabled=enabled)


def wire(record) -> c.Fields:
    untaken = {"untaken": record.status in c.UNTAKEN} if isinstance(record, c.Assignment) else {}
    return {"type": type(record).__name__, **c.public(record), **saved_reason(record), **untaken}


def later_ready(store, items):
    """For a failed launch, the later one of the same hub and name that became ready. A launch that never got a
    place is known by its name alone, which one place of a team has. One that still has
    its terminal or waits to be reconciled may hide a live agent, so it never gets this."""
    ready = [item for item in items if item.stage == "ready"]
    failed = [item for item in items if item.stage == "failed" and not item.session_id and not item.reconciliation
              and any(same_place(store, item, r) for r in ready)]
    if not failed:
        return {}
    order = pool.creation_order(store)
    return {item.id: r.id for item in failed for r in ready
            if same_place(store, item, r) and order[r.id] > order[item.id]}


def same_place(store, failed, ready):
    if failed.name != ready.name:
        return False
    return failed.hub_id == ready.hub_id if failed.hub_id else (
        store.get(c.Launch, failed.launch_id).team_id == store.get(c.Launch, ready.launch_id).team_id)


def saved_reason(record):
    found = reasons.of(record.reason) if isinstance(record, (c.Item, c.Request, c.Assignment)) else {}
    return found | reasons.named("reconciliation", record.reconciliation) if isinstance(record, c.Item) else found



def workspace_types(records):
    """Use only visible launch items for workspaces created before the type was recorded."""
    types = {}
    for item in records:
        if not isinstance(item, c.Item) or not item.workspace_id:
            continue
        place = item.parameters.get("workspace")
        kind = place.get("type") if isinstance(place, dict) else None
        if kind not in get_args(c.WorkspaceType) or types.setdefault(item.workspace_id, kind) != kind:
            types[item.workspace_id] = None
    return types


def operator_objects(store, records):
    types = workspace_types(records)
    cards = {r.id: r for r in records if isinstance(r, c.Role)}
    result = []
    for record in records:
        row = wire(record)
        if isinstance(record, c.ProjectSettings):
            row["scan_active"] = record.scan_active
        if isinstance(record, c.Workspace) and record.workspace_type is None:
            row["workspace_type"] = types.get(record.id)
        if isinstance(record, c.Role):
            row["builtin"] = record.id in agent_roles.BUILTINS
        if isinstance(record, c.AgentRole):
            card = cards.get(record.role_id) or store.find(c.Role, record.role_id)
            if card:
                row["role_version"] = card.version
                fields, sources = roles.effective(card, record.overrides)
                row["role_name"] = card.name
                fields.pop("name", None)
                sources.pop("name", None)
                row["effective"] = {**fields}
                row["sources"] = {**sources}
        result.append(row)
    return result


def summarize(store, objects, actions):
    from . import requests

    from . import work

    held, memo = work.awaited(store), {}
    for row in objects:
        if row["type"] != "Assignment" or row["status"] in c.ENDED:
            continue
        job = store.get(c.Assignment, row["id"])
        options = work.actions(store, store.get(c.Work, job.work_id).project, job, held=held, memo=memo)
        if store.actor != "operator":
            # A participant without the right does not need to read about it on every assignment.
            options = c.Actions(allowed=options.allowed, blocked={
                k: v for k, v in options.blocked.items() if v.code != c.ErrorCode.FORBIDDEN})
        if options.allowed or options.blocked:
            actions[job.id] = options

    for row in objects:
        if row["type"] != "Request" or row["status"] != "queued":
            continue
        # The pause itself is the reason, whatever kept the request waiting before it.
        teams = (store.get(c.Team, store.get(c.Hub, row[key]).team_id) for key in ("from_hub", "to_hub"))
        if reason := next(filter(None, (access.stopped(team, "issue") for team in teams)), None):
            row.pop("reason_args", None)
            row.update(reason=reason, **reasons.of(reason))

    ordered = pool.in_order(store)
    annotate(objects, pool.load(store), ordered, store.all(c.Attempt), actions)
    projects = {w.id: w.project for w in store.all(c.Work)}
    for request in ordered:
        if request.id in actions:
            requests.add_actions(store, projects[request.work_id], request, actions[request.id])
    return objects


def annotate(objects, busy, ordered, attempts, actions):
    """Use only the latest request for each required hub at this exact revision."""
    from . import requests

    candidates = requests.next_rounds(ordered)
    works = {row["id"]: row for row in objects if row["type"] == "Work"}
    findings = requests.with_findings(attempts)
    reviews = requests.current_reviews({key: row["revision"] for key, row in works.items()}, ordered)
    for row in objects:
        if row["type"] == "Request":
            candidate = candidates.get((row["work_id"], row["to_hub"]))
            status = works.get(row["work_id"], {}).get("status")
            actions[row["id"]] = requests.resubmit_action(candidate, row["id"], status)
        if row["type"] == "Participation":
            row["busy"] = busy[row["agent_id"]]
        if row["type"] == "Work":
            row["checks"], ready = requests.checks(row["required_hubs"], reviews.get(row["id"], {}), findings)
            if ready is not None:
                row["ready"] = ready
    return objects


def retry_actions(store, item):
    from pydantic import ValidationError
    from . import requests, spawn, spawn_reconcile

    action = "reconcile" if spawn_reconcile.candidate(item) else "retry"
    blocked = {}
    if action == "reconcile":
        blocked["retry"] = c.Block(code=c.ErrorCode.RECONCILIATION_REQUIRED,
                                   reason="Check the existing terminal before retrying")
    try:
        spawn.retry_owner(store, item)
    except HTTPException as exc:
        blocked[action] = requests.action_block(exc.detail)
    except ValidationError:
        blocked[action] = c.Block(code=c.ErrorCode.REQUEST_CONFLICT, reason="Invalid saved launch parameters")
    return c.Actions(allowed=[] if action in blocked else [action], blocked=blocked)



def writer_places(store, project, session, team_id):
    from . import registry
    from .registry_transfer import existing_writer

    for seat in access.active_seats(store, store.actor, session):
        if not seat.workspace_id:
            continue
        hub = store.get(c.Hub, seat.hub_id)
        if team_id and hub.team_id != team_id:
            continue
        if project not in store.get(c.Team, hub.team_id).projects:
            continue
        place = registry.workspace(store, seat)
        if place and place.project == project and place.writer_id in (store.actor, None) and (
                place.owned or existing_writer(store, place)):
            yield {"type": "Workspace", "id": place.id, "version": place.version,
                   "participation_id": seat.id, "writer_id": place.writer_id}
