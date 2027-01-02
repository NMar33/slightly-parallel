"""Work revisions and assignment transitions, independent of Git and board status."""
from fastapi import HTTPException

from . import access, pool, requests, slots
from . import contract as c
from .journal import work_notice
from .store import refuse


def edit(store, data):
    project = data["project"]
    action = data["action"]
    if action == "decide":
        request = store.get(c.Request, data["request"])
        requests.authorize(store, project, request, action, command=data)
        if not data.get("reason"):
            raise HTTPException(409, "Choose an escalation and record the decision")
        updated = store.edit(request, "decision", status="completed", reason="Decision: " + data["reason"])
        return {"request": request.id, "version": updated.version, "status": updated.status}
    if action == "create":
        seat = pool.seat_of(store, project, slots.needed(data, "to", "participation_id"), team_id=data.get("team_id"))
        hub = pool.address(store, project, seat.hub_id)
        access.require(store, project, "graph", team_id=hub.team_id)
        if not pool.valid(store, project, seat):
            refuse(c.ErrorCode.NO_MEMBERSHIP, "Assignment needs a current participant")
        work = create(store, project, data)
        job = assign(store, project, seat, work, data.get("start", "go"), "assigned")
    else:
        job = store.get(c.Assignment, data["assignment"])
        work = authorize(store, project, job, action)
        if action == "revise":
            if "expected_version" in data:
                store.expect(work, data.get("expected_version"))
            work = store.edit(work, "revised", **revision_fields(store, project, data))
        else:
            # Slightly Parallel marks an assignment delivered while its agent is reading it.
            if action == "cancel" or "expected_version" in data:
                store.expect(job, data.get("expected_version"), besides=(c.DELIVERED,))
            check_state(job, action, awaited(store))
            job = advance(store, project, job, action, data)
            if job.status in c.ENDED:
                siblings = [j for j in store.all(c.Assignment) if j.work_id == work.id]
                if all(j.status in c.ENDED for j in siblings):
                    work = store.edit(work, action, status=job.status)
                pool.dispatch(store, project)
    return {"work": work.id, "work_version": work.version, "assignment": job.id, "version": job.version,
            "status": job.status, "reason": job.reason}


def once(memo, call, *key):
    """The same answer, a refusal included, for the rest of one snapshot. A command passes no memo."""
    if memo is None:
        return call()
    if key not in memo:
        try:
            memo[key] = call(), None
        except HTTPException as exc:
            memo[key] = None, exc
    value, refused = memo[key]
    if refused:
        raise refused
    return value


def authorize(store, project, job, action, *, memo=None):
    """Whether this actor may take the step at all. The command and the shown actions ask the same."""
    work = requests.work_in(store, project, job.work_id)
    seat = store.get(c.Participation, job.participation_id)
    hub = pool.address(store, project, seat.hub_id, issuing=action in ("go", "accept"))
    if not once(memo, lambda: pool.valid(store, project, seat), "seat", seat.id, project):
        refuse(c.ErrorCode.NO_MEMBERSHIP, "Participation ended")
    if work.status != "open" or job.status in c.ENDED:
        raise HTTPException(409, "Assignment closed")
    if action in ("go", "start") or (action in ("wait", "complete") and job.status in (*c.UNTAKEN, "accepted")):
        once(memo, lambda: require_writer(store, job, seat, work.project), "writer", job.id)
    if action in ("go", "cancel") or (action == "revise" and store.actor != seat.agent_id):
        once(memo, lambda: access.require(store, project, "graph", team_id=hub.team_id), "graph", hub.team_id, project)
    elif store.actor != seat.agent_id:
        refuse(c.ErrorCode.FORBIDDEN, "Only the assigned participant can report progress")
    return work


def awaited(store):
    """Assignments an open request still belongs to."""
    return {r.assignment_id for r in store.all(c.Request) if r.status in requests.OPEN}


def check_state(job, action, held):
    if action == "go" and job.go_at:
        refuse(c.ErrorCode.REQUEST_CONFLICT, "Already allowed to start", 409)
    if action in ("complete", "cancel") and job.id in held:
        refuse(c.ErrorCode.REQUEST_CONFLICT, "Withdraw open requests before closing the assignment", 409)


def actions(store, project, job, *, held, memo):
    """The steps a coordinator takes on an open assignment, and why one is closed to them."""
    options = c.Actions()
    for action in ("go", "cancel"):
        try:
            authorize(store, project, job, action, memo=memo)
            check_state(job, action, held)
        except HTTPException as exc:
            options.blocked[action] = requests.action_block(exc.detail)
        else:
            options.allowed.append(action)
    try:
        seat = store.get(c.Participation, job.participation_id)
        once(memo, lambda: require_writer(store, job, seat, project), "writer", job.id)
    except HTTPException as exc:
        options.blocked["start"] = requests.action_block(exc.detail)
    return options


def create(store, project, data):
    return store.add(c.Work, "work", project=project, goal=data["goal"], task_id=data.get("task_id"),
                     **revision_fields(store, project, data))


def assign(store, project, seat, work, start, reason):
    """Give work to a participant the caller has checked. A go needs a workspace they may write in."""
    if start == "go":
        require_writer(store, None, seat, project)
    return store.add(c.Assignment, reason, participation_id=seat.id, work_id=work.id, start=start,
                     go_at=c.timestamp() if start == "go" else None, status="sent")


def revision_fields(store, project, data):
    fields = {}
    if "revision" in data:
        fields["revision"] = requests.revision(data["revision"], store=store, project=project)
    if "required_hubs" in data or "required_slots" in data:
        named = slots.one_of(data, "required_slots", "required_hubs") or []
        fields["required_hubs"] = [pool.address(store, project, key, team_id=data.get("team_id")).id for key in named]
    return fields


def advance(store, project, job, action, data):
    now = c.timestamp()
    if action == "go" and not job.go_at:
        return store.edit(job, "go", go_at=now)
    if action == "accept" and job.status in c.UNTAKEN:
        return store.edit(job, "accepted", status="accepted", accepted_at=now)
    if action == "start" and job.status in (*c.UNTAKEN, "accepted", "waiting") and job.go_at:
        return store.edit(job, "started", status="started", accepted_at=job.accepted_at or now,
                          started_at=job.started_at or now, waiting_for=None, reason=None)
    if action == "wait" and (job.status == "started" or (job.status in (*c.UNTAKEN, "accepted") and job.go_at)) and data.get("reason"):
        address = c.Address.model_validate(data["waiting_for"])
        if address.kind == "hub":
            address = c.Address(kind="hub", id=pool.address(store, project, slots.Named(address.id), issuing=False).id)
        elif not access.member(store.view_store, address.id, project):
            refuse(c.ErrorCode.NO_MEMBERSHIP, "Waiting address unavailable")
        return store.edit(job, "waiting", status="waiting", accepted_at=job.accepted_at or now,
                          started_at=job.started_at or now, waiting_for=address, reason=data["reason"])
    if action == "complete" and (job.status in ("started", "waiting") or (job.status in (*c.UNTAKEN, "accepted") and job.go_at)) and data.get("result"):
        return store.edit(job, "completed", status="completed", accepted_at=job.accepted_at or now,
                          started_at=job.started_at or now, waiting_for=None, reason=None, result=data["result"])
    if action == "cancel":
        return store.edit(job, "stopped", status="cancelled", reason=data.get("reason"))
    raise HTTPException(409, "Invalid assignment transition")


def require_writer(store, job, seat, project):
    if seat.workspace_id:
        place = store.find(c.Workspace, seat.workspace_id)
        if not place or place.project != project:
            refuse(c.ErrorCode.OCCUPIED, "Workspace unavailable", 409)
        if place.writer_id == seat.agent_id:
            return
        if place.owned or place.writer_id or any(
                store.get(c.Workspace, place.id, version).writer_id for version in range(1, place.version)):
            refuse(c.ErrorCode.OCCUPIED, "Workspace writer unavailable", 409)
    elif job and any(key == job.id and version == 1 and reason == "handover"
             for _, key, version, _, _, reason in store._state.events):
        refuse(c.ErrorCode.OCCUPIED, "Assign a suitable workspace before go", 409)


def pending(store, project):
    """Notices the participants still owe a reading. They survive a failure between the command and the message."""
    for key, notice in store._state.work_notices.items():
        job = store.get(c.Assignment, key)
        seat = store.get(c.Participation, job.participation_id)
        work = store.get(c.Work, job.work_id)
        if project is not None and work.project != project:
            continue
        team = store.get(c.Team, store.get(c.Hub, seat.hub_id).team_id)
        kind = work_notice(notice)[0]
        ready = ("active", "paused") if kind == "cancel" else ("active",)
        if team.status in ready and pool.valid(store, work.project, seat):
            yield notice, kind, job, work, seat


def notify(store, project):
    from itertools import islice

    from . import lifecycle, replacement, task_board

    for key, kind, job, work, seat in islice(pending(store, project), 100):
        about = f"Assignment {job.id}, hub {seat.hub_id}."
        lines = [work.goal, job.reason or ""]
        if kind == "cancel":
            lines.append(about + " Cancelled. Stop this work.")
        else:
            lines.append(about + " " + directive(job, kind))
            if seat.workspace_id:
                lines.append(store.get(c.Workspace, seat.workspace_id).directory)
            if work.revision:
                lines.append(work.revision.model_dump_json())
            if kind == "handover":
                lines.extend(replacement.handed_over(store, work, seat))
                if told := task_board.context(store.view_store, work.task_id):
                    lines.append(told)
        lifecycle.record(store, work.project, seat.agent_id, "\n".join(lines), key)


def directive(job, kind):
    if kind == "revision":
        return "Revised. Check it before you continue."
    return "Start now." if job.go_at else "Wait for the coordinator's word before you start."
