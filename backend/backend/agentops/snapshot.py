"""Operator projection of the selected project. Never expose an unlinked chat."""
from fastapi import HTTPException

from .. import memberships, termlib
from . import access, mode
from . import roles
from . import contract as c
from .store import Store


def project_agents(view, project):
    current = memberships.current(view)
    agents = {}
    for key in sorted(memberships.origins_of(view.agents())):
        if project not in current.members(key):
            continue
        meta = access.member(view, key, project)
        if meta:
            agents[key] = c.Agent(agent_id=key, home=current.home(key),
                                  name=meta.get("agent_name") or meta.get("name"), session_ref=meta["session_ref"])
    return agents


def read(view, project: str, team_id: str | None = None) -> c.Snapshot:
    root = view.data_root
    enabled = mode.team_enabled(root)
    if not enabled and not mode.any_registry(root, {project}):
        return c.Snapshot(project=project, version=1, cursor=0)
    with Store.open(root, "operator", view) as store:
        settings = [cfg for cfg in store.all(c.ProjectSettings) if cfg.project == project]
        enabled, registry = mode.flags(root, project, store=store)
        if not enabled:
            return c.Snapshot(project=project, version=1, cursor=0, registry=registry,
                              objects=[wire(cfg) for cfg in settings])
        agents = project_agents(view, project)
        teams = {t.id: t for t in store.all(c.Team)
                 if project in t.projects and (team_id is None or t.id == team_id)}
        if team_id is not None and not teams:
            raise HTTPException(404, "Team unavailable")
        hubs = {h.id: h for h in store.all(c.Hub) if h.team_id in teams}
        actions = {key: c.Actions(allowed=["ops_access"]) for key in agents}
        for hub_id in hubs:
            actions[hub_id] = c.Actions(blocked={"replace": c.Block(
                code=c.ErrorCode.FORBIDDEN, reason="Замена состава пока недоступна")})
        seats = []
        for p in store.all(c.Participation):
            if p.hub_id not in hubs or p.left_at:
                continue
            if p.agent_id in agents and agents[p.agent_id].session_ref == p.session_ref:
                seats.append(p)
            else:
                actions[p.hub_id].blocked["open_terminal"] = c.Block(
                    code=c.ErrorCode.NO_MEMBERSHIP, reason="Session unavailable in this project")
        allowed = ["create_team", "add_current"]
        blocked = {}
        coordinated = {hubs[p.hub_id].team_id for p in seats
                       if hubs[p.hub_id].purpose == "coordinate" and not hubs[p.hub_id].manager_id
                       and teams[hubs[p.hub_id].team_id].status == "active"}
        missing = c.Block(code=c.ErrorCode.FORBIDDEN, reason="Нужен ответственный координатор",
                          next_step="Добавьте текущего агента или назначьте координатора")
        for team in teams:
            options = c.Actions(allowed=["ops_graph"], blocked={"replace": c.Block(
                code=c.ErrorCode.FORBIDDEN, reason="Замена состава пока недоступна")})
            if team in coordinated:
                options.allowed.append("spawn")
            else:
                options.blocked["spawn"] = missing
            actions[team] = options
        if coordinated:
            allowed.append("spawn")
        else:
            blocked["spawn"] = missing
        actions["project"] = c.Actions(allowed=allowed, blocked=blocked)
        records = [*settings, *teams.values(), *hubs.values(), *seats, *roles.catalog(store)]
        for key, agent in agents.items():
            binding = roles.visible(store, project, key, agent.session_ref)
            if binding:
                records.append(binding)
        records.extend(g for g in store.all(c.Grant) if g.agent_id in agents
                       and g.session_ref == agents[g.agent_id].session_ref and project in g.scope.projects)
        launches = {r.id: r for r in store.all(c.Launch) if r.team_id in teams and r.project == project}
        items = [r for r in store.all(c.Item) if r.launch_id in launches and r.hub_id in hubs
                 and (not r.agent_id or (r.agent_id in agents and r.session_ref == agents[r.agent_id].session_ref))]
        items = [item.model_copy(update={"retry": False, "error": c.ErrorCode.RECONCILIATION_REQUIRED,
                                         "reconciliation": "Требуется сверка"})
                 if store.needs_reconciliation(item) else item for item in items]
        for item in items:
            if item.error == c.ErrorCode.RECONCILIATION_REQUIRED:
                actions[item.id] = c.Actions(blocked={"retry": c.Block(code=item.error, reason="Требуется сверка")})
            elif item.retry:
                actions[item.id] = c.Actions(allowed=["retry"])
        places = {r.workspace_id for r in [*items, *seats]}
        participants = {s.id: s.agent_id for s in seats}
        jobs = [r for r in store.all(c.Assignment) if r.participation_id in participants]
        assigned = {j.work_id for j in jobs}
        works = {r.id: r for r in store.all(c.Work) if r.project == project and r.id in assigned}
        jobs = [j for j in jobs if j.work_id in works]
        records.extend([*launches.values(), *items, *jobs, *works.values()])
        records.extend(r for r in store.all(c.Workspace) if r.id in places and r.project == project)
        states = {}
        for job in jobs:
            agent = participants[job.participation_id]
            when = job.started_at if job.status == "started" else job.accepted_at
            if (when and job.status in ("started", "accepted")
                    and (agent not in states or when > states[agent].at)):
                states[agent] = c.State(status=job.status, source="agent", at=when)
        cursor = store.cursor
    sessions = []
    for sid, link in termlib.agent_links(root).items() if agents else ():
        key = link["agent_id"]
        if key in agents and not link.get("helper"):
            meta = access.member(view, key, project)
            if meta and meta["session_ref"] == agents[key].session_ref:
                sessions.append(c.Session(session_id=sid, agent_id=key, cli=meta.get("tool") or "unknown",
                                          model=meta.get("model")))
                actions[key] = c.Actions(allowed=["ops_access", "open_terminal"])
    return c.Snapshot(project=project, team_mode=True, registry=registry, team_id=team_id,
                      version=teams[team_id].version if team_id else max(1, cursor), cursor=cursor,
                      agents=list(agents.values()), sessions=sessions, actions=actions, states=states,
                      objects=[wire(r) for r in records])


def wire(record) -> c.Fields:
    return {"type": type(record).__name__, **record.model_dump(mode="json")}
