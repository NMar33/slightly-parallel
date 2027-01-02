"""Keep team transitions separate from sessions, Registry and task cards."""
from fastapi import HTTPException

from .. import hookshared, memberships
from . import access, pool, requests
from . import contract as c
from .store import refuse


def claim_name(store, projects, value: str, *, besides: str | None = None) -> str:
    """The name, when no other live team of these projects has it. An archived team gives its name up. Two live
    teams that already share one, from before this rule, both stay as they are."""
    folded = hookshared.fold_lane(value)
    if any(team.id != besides and team.status != "archived" and hookshared.fold_lane(team.name) == folded
           and set(team.projects).intersection(projects) for team in store.all(c.Team)):
        refuse(c.ErrorCode.REQUEST_CONFLICT, "Another team of this project has this name", 409)
    return value


def authorize(store, project, key, action):
    grant = access.require(store, project, "graph", team_id=key, team_wide=True)
    team = store.get(c.Team, key)
    before, after = {"pause": ("active", "paused"), "resume": ("paused", "active"),
                     "archive": (team.status, "archived")}[action]
    if before != team.status:
        raise HTTPException(409, "Invalid team transition")
    return team, grant, after


def actions(store, project, team):
    options = c.Actions()
    for action in ("pause", "resume", "archive"):
        try:
            authorize(store, project, team.id, action)
        except HTTPException as exc:
            options.blocked[action] = requests.action_block(exc.detail)
        else:
            options.allowed.append(action)
    if options.allowed:
        options.allowed.append("ops_team")
    else:
        options.blocked["ops_team"] = options.blocked["archive"]
    return options


def open_work(store, key):
    """The hubs and seats of a team, and its unfinished assignments and requests."""
    hubs = {h.id for h in store.all(c.Hub) if h.team_id == key}
    seats = {p.id for p in store.all(c.Participation) if p.hub_id in hubs}
    jobs = [j for j in store.all(c.Assignment) if j.participation_id in seats
            and j.status not in c.ENDED]
    pending = [r for r in store.all(c.Request) if r.status in (*requests.OPEN, "escalated")
               and hubs.intersection((r.from_hub, r.to_hub))]
    return hubs, seats, jobs, pending


def change_projects(store, project, team, op, code):
    """Membership and grants stay as they are: whoever is not in the project gets neither from its team."""
    access.require(store, project, "graph", team_id=team.id, team_wide=True)
    if op == "add_project":
        if code in team.projects:
            raise HTTPException(409, "The team is already in this project")
        if code not in memberships.existing_codes(store.view_store.data_root):
            raise HTTPException(404, "Project unavailable")
        access.require(store, code, "graph", team_wide=True)
        claim_name(store, [code], team.name, besides=team.id)
        return store.edit(team, op, projects=[*team.projects, code])
    if code not in team.projects:
        raise HTTPException(404, "The team is not in this project")
    if len(team.projects) == 1:
        raise HTTPException(409, "A team keeps at least one project")
    _, _, jobs, pending = open_work(store, team.id)
    count = sum(store.get(c.Work, row.work_id).project == code for row in (*jobs, *pending))
    if count:
        raise HTTPException(409, f"Close {count} open assignments and requests in {code} first")
    return store.edit(team, op, projects=[p for p in team.projects if p != code])


def transition(store, data):
    key, project, action = data["team_id"], data["project"], data["action"]
    team, grant, after = authorize(store, project, key, action)
    store.expect(team, data.get("expected_version"))
    hubs, seats, jobs, pending = open_work(store, key)
    saved = store.edit(team, action, status=after)
    if action == "archive":
        disconnect(store, key, hubs, pending)
        pool.dispatch(store, project)
    elif action == "resume":
        pool.dispatch(store, project)
    # A resume names the seats whose session is gone. It does not refuse them.
    missing = {"missing": [p.id for p in store.all(c.Participation) if p.id in seats and not p.left_at
                           and not pool.present(store, team, p)]} if action == "resume" else {}
    return {"team_id": key, "version": saved.version, "status": after, **missing,
            "request_count": len(pending), "issuer": grant.issuer if grant else "operator",
            "grant_id": grant.id if grant else None,
            "assignments": [j.id for j in jobs], "requests": [r.id for r in pending]}


def disconnect(store, key, hubs, pending):
    for edge in store.all(c.Connection):
        if edge.enabled and hubs.intersection((edge.from_hub, edge.to_hub)):
            store.edit(edge, "archive", enabled=False)
    for sub in store.all(c.Subscription):
        if sub.enabled and (key in (sub.scope.team_ids or []) or
                            (sub.recipient.kind == "hub" and sub.recipient.id in hubs)):
            retained = [t for t in sub.scope.team_ids or [] if t != key]
            if retained and not (sub.recipient.kind == "hub" and sub.recipient.id in hubs):
                store.edit(sub, "archive", scope=sub.scope.model_copy(update={"team_ids": retained}))
            else:
                store.edit(sub, "archive", enabled=False)
    for request in pending:
        pool.close(store, pool.active(store, request), "archive", outcome="archived")
        store.edit(request, "archive", status="cancelled", reason="Team archived")


def notices(store, project):
    """``(key, project, agent, text, team)``. Without an agent it is a fact for the journal, not a message."""
    state = store._state
    for notice, (key, version) in state.seat_notices.items():
        seat = store.get(c.Participation, key, version)
        hub = store.get(c.Hub, seat.hub_id)
        team = store.get(c.Team, hub.team_id)
        # Told once, in the first of the team's projects where the agent is.
        scope = pool.present(store, team, seat)
        if not scope or project and project != scope or team.status == "archived":
            continue
        if seat.left_at:
            yield notice, scope, seat.agent_id, f"{hub.id}: participation ended. Stop work at this seat.", team.id
        elif pool.valid(store, scope, store.get(c.Participation, key)):
            yield notice, scope, seat.agent_id, f"{hub.id}: participation transferred to you. Wait for instructions.", team.id
    for request in store.all(c.Request):
        if request.status != "cancelled" or request.reason != "Team archived":
            continue
        work = store.get(c.Work, request.work_id)
        if project and work.project != project:
            continue
        for address in (request.from_hub, request.to_hub):
            hub = store.get(c.Hub, address)
            if store.get(c.Team, hub.team_id).status == "archived":
                continue
            key = f"ao:archive:{request.id}:{hub.id}"
            if key in state.notified:
                continue
            target, _ = pool.recipient(store, work.project, hub, request)
            if target:
                yield key, work.project, target.agent_id, f"{request.id} cancelled. Team archived.", hub.team_id
    for hub, team in pool.coordinating_hubs(store):
        if not hub.manager_id:
            continue
        manager = store.get(c.Hub, hub.manager_id)
        parent = store.get(c.Team, manager.team_id)
        for scope in team.projects:
            if project and scope != project or not access.serves(parent, scope):
                continue
            occupied = pool.occupied(store, team, hub)
            for seat in store.all(c.Participation):
                if seat.hub_id != hub.id or seat.left_at:
                    continue
                key = f"ao:vacant:{scope}:{seat.id}"
                count = state.returns.get(key, 0)
                prefix = key
                key += f":{count}"
                if key in state.notified:
                    if occupied:
                        yield prefix, scope, None, "coordinator_returned", team.id
                    continue
                if occupied:
                    continue
                recipients = pool.eligible(store, scope, manager)
                if recipients:
                    yield key, scope, recipients[0].agent_id, f"{hub.id}: coordinator unavailable. Choose a replacement.", team.id


def notify(store, project):
    from itertools import islice

    for key, scope, target, text, _ in islice(notices(store, project), 100):
        if target is None:
            store.add(c.Observation, text, source="timer", at=c.timestamp(), external_id=key, fact=text)
            continue
        record(store, scope, target, text, key)


def owe(store, project, sender, target, text, key):
    """Keep a message with the command that causes it. ``send_owed`` sends it, now or after a restart."""
    store.add(c.Observation, "message due", source="parent", at=c.timestamp(), fact="message_due", notification_key=key,
              outgoing={"sender": sender, "to": target, "project": project, "text": text})


def send_owed(store):
    from itertools import islice

    for key, due in list(islice(store._state.outgoing.items(), 100)):
        words = store.get(c.Observation, due).outgoing
        record(store, words["project"], words["to"], words["text"], key, sender=words["sender"])


def record(store, project, target, text, key, *, delivery: c.Delivery = "normal", sender: str = ""):
    """The message commits first. A lost acknowledgement replays its stable return key."""
    from .. import msgledger

    root = store.view_store.data_root
    conflict = None
    try:
        message, replay = msgledger.record(root, project=project, from_agent=sender or msgledger.TEAM_SENDER,
                                           to_agent=target, text=text, return_key=key, delivery=delivery)
    except ValueError as exc:
        if str(exc) != "return key is already in use":
            raise
        conflict = c.ErrorCode.REQUEST_CONFLICT
    else:
        if replay and not message.get("project"):
            conflict = c.ErrorCode.RECONCILIATION_REQUIRED
        elif replay and message["project"] != project:
            conflict = c.ErrorCode.REQUEST_CONFLICT
    # Close this intent even on conflict so another address can still be served.
    store.add(c.Observation, conflict.value if conflict else "notice recorded", source="timer", at=c.timestamp(),
              fact="notice_conflict" if conflict else "notice_recorded", notification_key=key)
    return conflict
