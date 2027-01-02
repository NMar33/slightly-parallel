"""Reserve one place per attempt, counting the executor's load across teams."""
from collections import Counter
from datetime import datetime, timezone
from fractions import Fraction

from fastapi import HTTPException

from . import access, reasons, roles, slots
from . import contract as c
from .store import refuse


def address(store, project, key, *, issuing=True, team_id=None, near=None):
    """The place by its ID or its name, when the project may use it. A team that is named holds for an ID too."""
    if team_id and project not in store.get(c.Team, team_id).projects:
        refuse(c.ErrorCode.FORBIDDEN, "Team unavailable")
    hub = slots.find(store, project, key, team_id=team_id, near=near)
    if team_id and hub.team_id != team_id:
        refuse(c.ErrorCode.FORBIDDEN, "Choose a hub in this team")
    team = store.get(c.Team, hub.team_id)
    if project not in team.projects:
        refuse(c.ErrorCode.FORBIDDEN, "Hub outside project")
    if reason := access.stopped(team, "issue" if issuing else "edit"):
        refuse(c.ErrorCode.TEAM_STOPPED, reason, 409)
    return hub


def seat_of(store, project, key, *, team_id=None):
    """The one participant of a place that is named. Or the participation by its ID."""
    if not isinstance(key, slots.Named):
        found = store.get(c.Participation, key)
    elif found := store.find(c.Participation, key):
        slots.unlike(key, slots.called(store, project, key, team_id=team_id))
    if found:
        if team_id:
            address(store, project, found.hub_id, issuing=False, team_id=team_id)
        return found
    hub = address(store, project, key, issuing=False, team_id=team_id)
    seats = [seat for seat in store.all(c.Participation) if seat.hub_id == hub.id and not seat.left_at]
    if len(seats) != 1:
        refuse(c.ErrorCode.REQUEST_CONFLICT, reasons.text("slot_shared" if seats else "slot_empty", name=hub.name), 409)
    return seats[0]


def held(store, project, seat):
    """Whether the session that took the seat is still in the project."""
    meta = access.member(store.view_store, seat.agent_id, project)
    return bool(meta and meta["session_ref"] == seat.session_ref)


def valid(store, project, seat):
    return not seat.left_at and held(store, project, seat)


def present(store, team, seat):
    """The first of the team's projects where the seat's session is, or None."""
    return next((project for project in team.projects if held(store, project, seat)), None)


def sender(store, project, work_id, origin, assignment=None):
    from .preview import Preview

    for job in store.all(c.Assignment):
        if job.work_id != work_id or (assignment and job.id != assignment):
            continue
        if job.status not in ("started", "waiting") and not (job.status in (*c.UNTAKEN, "accepted") and job.go_at):
            continue
        seat = store.get(c.Participation, job.participation_id)
        if seat.hub_id == origin and valid(store, project, seat) and store.actor in ("operator", seat.agent_id):
            if job.status in (*c.UNTAKEN, "accepted"):
                from . import work
                work.require_writer(store, job, seat, project)
                if store.actor == seat.agent_id and (store._db is not None or isinstance(store, Preview)):
                    now = c.timestamp()
                    job = store.edit(job, "started", status="started",
                                     accepted_at=job.accepted_at or now, started_at=job.started_at or now)
            return job
    refuse(c.ErrorCode.FORBIDDEN, "A current assignment in the sending hub is required")


def attempts_by_request(store):
    """Each request's attempts, in one look at them all. Whoever goes through the requests asks this once: asked
    for each of them, a page grew with the square of the work a team had done."""
    found = {}
    for attempt in store.all(c.Attempt):
        found.setdefault(attempt.request_id, []).append(attempt)
    return found


def active(store, request, tried=None):
    """The open attempt. ``tried``: attempts_by_request, for a caller that goes through many requests."""
    attempts = (attempts_by_request(store) if tried is None else tried).get(request.id, ())
    return next((a for a in attempts if a.status != "closed"), None)


def coordinating_hubs(store):
    for hub in store.all(c.Hub):
        if hub.purpose == "coordinate":
            team = store.get(c.Team, hub.team_id)
            if team.status != "archived":
                yield hub, team


def eligible(store, project, hub, agent=None):
    seats = []
    for seat in store.all(c.Participation):
        if seat.hub_id != hub.id or (agent and seat.agent_id != agent) or not valid(store, project, seat):
            continue
        if hub.role_ids:
            role = roles.visible(store, project, seat.agent_id, seat.session_ref)
            if not role or role.role_id not in hub.role_ids:
                continue
        seats.append(seat)
    return seats


def recipient(store, project, hub, request, *, answer=False):
    """The participant told about a request at this hub, and whether the work or the request is theirs.

    An answer nobody here asked for goes to the coordinator of the hub rather than to a bystander."""
    from .replacement import holder

    seats = eligible(store, project, hub)
    mine = holder(store, request, seats) or next((s for s in seats if s.agent_id == request.author), None)
    if mine:
        return mine, True
    if answer and hub.manager_id:
        manager = store.get(c.Hub, hub.manager_id)
        if access.serves(store.get(c.Team, manager.team_id), project):
            seats = eligible(store, project, manager) or seats
    return min(seats, key=lambda s: (s.availability != "available", s.id), default=None), False


def occupied(store, team, hub, agent=None):
    """Somebody fit for the hub is in one of the team's projects. Being absent from another is no vacancy."""
    return any(eligible(store, project, hub, agent) for project in team.projects)


def load(store):
    archived = {t.id for t in store.all(c.Team) if t.status == "archived"}
    inactive = {h.id for h in store.all(c.Hub) if h.team_id in archived}
    seats = {p.id: p for p in store.all(c.Participation) if not p.left_at and p.hub_id not in inactive}
    active_ids = {r.id for r in store.all(c.Request) if r.from_hub not in inactive and r.to_hub not in inactive}
    busy = Counter(a.executor for a in store.all(c.Attempt) if a.status != "closed" and a.request_id in active_ids)
    busy.update(seats[j.participation_id].agent_id for j in store.all(c.Assignment)
                if j.status not in ("cancelled", "completed") and j.participation_id in seats)
    return busy


def select(store, project, hub, line, *, exclude=None):
    attempts = store.all(c.Attempt)
    past = [a for a in attempts if a.request_id in line]
    previous = max(past, key=lambda a: (a.round, a.assigned_at, a.id)).executor if past else None
    busy = load(store)
    if hub.purpose == "review":
        # A critic's own standing task is no review. Counted as one, it would keep every review away.
        mine = {seat.id: seat.agent_id for seat in store.all(c.Participation) if seat.hub_id == hub.id and not seat.left_at}
        busy.subtract(mine[j.participation_id] for j in store.all(c.Assignment)
                      if j.status not in c.ENDED and j.participation_id in mine)
    options = []
    for p in eligible(store, project, hub):
        if p.availability != "available" or p.agent_id in (exclude or ()):
            continue
        used = busy[p.agent_id]
        if used < p.capacity:
            options.append((Fraction(used, p.capacity), p.agent_id != previous,
                            p.idle_since or datetime.max.replace(tzinfo=timezone.utc), p.agent_id))
    return min(options)[-1] if options else None


def reserve(store, request, project):
    origin = address(store, project, request.from_hub)
    target = address(store, project, request.to_hub)
    if store.needs_reconciliation(request):
        return None
    if not eligible(store, project, origin):
        if request.reason != "Sending hub unavailable":
            store.edit(request, "queued", reason="Sending hub unavailable")
        return None
    line = [r for r in store.all(c.Request)
            if r.work_id == request.work_id and r.to_hub == request.to_hub]
    transferred = {a.executor for a in store.all(c.Attempt)
                   if a.request_id == request.id and a.outcome == "transferred"}
    agent = select(store, project, target, {r.id for r in line}, exclude=transferred)
    if not agent:
        if request.reason != "No available participant":
            store.edit(request, "queued", reason="No available participant")
        return None
    last = last_round(store, request)
    number = next_round(store, request)
    if request.rules.max_rounds and number > request.rules.max_rounds:
        store.edit(request, "escalated", status="escalated", round=last.round if last else None, reason="Round limit reached")
        return None
    store.edit(request, "assigned", round=number, status="assigned", reason=None)
    return store.add(c.Attempt, "reserved", request_id=request.id, executor=agent, round=number,
                     revision=request.revision, assigned_at=c.timestamp(), status="reserved")


def last_round(store, request):
    """The newest finished request of this kind for this work at this place."""
    order = creation_order(store)
    return max((r for r in store.all(c.Request) if r.work_id == request.work_id and r.to_hub == request.to_hub
                and r.rules.purpose == request.rules.purpose and r.status == "completed" and r.round), key=lambda r: order[r.id], default=None)


def next_round(store, request):
    last = last_round(store, request)
    return request.round or (1 + (last.round or 0) if last and last.reason not in ("pass", "answer") else 1)


def creation_order(store):
    """Creation order is journal order, including uncommitted rows of this command."""
    order = {}
    for index, (_, key, *_) in enumerate(store._state.events):
        order.setdefault(key, index)
    for index, (_, _, record, _) in enumerate(store._pending, len(store._state.events)):
        order.setdefault(record["id"], index)
    return order


def in_order(store):
    order = creation_order(store)
    return sorted(store.all(c.Request), key=lambda r: order[r.id])


def dispatch(store, project):
    # Releasing an executor in one project can make a place free in another.
    tried = attempts_by_request(store)
    for request in store.all(c.Request):
        if request.status != "assigned":
            continue
        attempt = active(store, request, tried)
        work = store.get(c.Work, request.work_id)
        target = store.get(c.Hub, request.to_hub)
        if target.argv:     # A program holds it, nobody sits there: check_bot.py.
            continue
        if attempt and not eligible(store, work.project, target, attempt.executor):
            if attempt.status in ("started", "waiting", "accepted"):
                store.edit(request, "handover", status="handover", reason="Executor unavailable")
            else:
                close(store, attempt, "lost", outcome="lost")
                store.edit(request, "lost", status="queued", reason="Executor unavailable")
    queued = (r for r in in_order(store) if r.status == "queued")
    for request in queued:
        work = store.get(c.Work, request.work_id)
        if work.status != "open" or store.get(c.Hub, request.to_hub).argv:
            continue
        try:
            reserve(store, request, work.project)
        except HTTPException as exc:
            if exc.status_code not in (403, 404, 409):
                raise


def close(store, attempt, reason, **fields):
    if attempt and attempt.status != "closed":
        store.edit(attempt, reason, status="closed", closed_at=c.timestamp(), **fields)
