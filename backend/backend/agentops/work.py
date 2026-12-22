"""Work revisions and assignment transitions, independent of Git and board status."""
from fastapi import HTTPException

from . import access, pool, requests
from . import contract as c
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
        seat = store.get(c.Participation, data["participation_id"])
        hub = pool.address(store, project, seat.hub_id)
        access.require(store, project, "graph", team_id=hub.team_id)
        if not pool.valid(store, project, seat):
            refuse(c.ErrorCode.NO_MEMBERSHIP, "Assignment needs a current participant")
        work = store.add(c.Work, "work", project=project, goal=data["goal"], task_id=data.get("task_id"),
                         **revision_fields(store, project, data))
        start = data.get("start", "wait")
        if start == "go":
            require_writer(store, None, seat, project)
        job = store.add(c.Assignment, "assigned", participation_id=seat.id, work_id=work.id,
                        start=start, go_at=c.timestamp() if start == "go" else None, status="sent")
    else:
        job = store.get(c.Assignment, data["assignment"])
        work = requests.work_in(store, project, job.work_id)
        seat = store.get(c.Participation, job.participation_id)
        hub = pool.address(store, project, seat.hub_id, issuing=action in ("go", "accept"))
        if not pool.valid(store, project, seat):
            refuse(c.ErrorCode.NO_MEMBERSHIP, "Participation ended")
        if work.status != "open" or job.status in ("completed", "cancelled"):
            raise HTTPException(409, "Assignment closed")
        if action in ("go", "start"):
            require_writer(store, job, seat, work.project)
        if action in ("go", "cancel") or (action == "revise" and store.actor != seat.agent_id):
            access.require(store, project, "graph", team_id=hub.team_id)
        elif store.actor != seat.agent_id:
            refuse(c.ErrorCode.FORBIDDEN, "Only the assigned participant can report progress")
        if action == "revise":
            store.expect(work, data.get("expected_version"))
            work = store.edit(work, "revision", **revision_fields(store, project, data))
        else:
            store.expect(job, data.get("expected_version"))
            if action in ("complete", "cancel") and any(
                    r.assignment_id == job.id and r.status in requests.OPEN for r in store.all(c.Request)):
                refuse(c.ErrorCode.REQUEST_CONFLICT, "Withdraw open requests before closing the assignment", 409)
            job = advance(store, project, job, action, data)
            if job.status in ("completed", "cancelled"):
                siblings = [j for j in store.all(c.Assignment) if j.work_id == work.id]
                if all(j.status in ("completed", "cancelled") for j in siblings):
                    work = store.edit(work, action, status=job.status)
                pool.dispatch(store, project)
    return {"work": work.id, "work_version": work.version, "assignment": job.id, "version": job.version,
            "status": job.status, "reason": job.reason}


def revision_fields(store, project, data):
    fields = {}
    if "revision" in data:
        fields["revision"] = requests.revision(data["revision"])
    if "required_hubs" in data:
        fields["required_hubs"] = [pool.address(store, project, key).id for key in data["required_hubs"]]
    return fields


def advance(store, project, job, action, data):
    if action == "go" and not job.go_at:
        return store.edit(job, "go", go_at=c.timestamp())
    if action == "accept" and job.status in ("sent", "delivered"):
        return store.edit(job, "accepted", status="accepted", accepted_at=c.timestamp())
    if action == "start" and job.status in ("accepted", "waiting") and job.go_at:
        return store.edit(job, "started", status="started", started_at=c.timestamp(), waiting_for=None, reason=None)
    if action == "wait" and job.status == "started" and data.get("reason"):
        address = c.Address.model_validate(data["waiting_for"])
        if address.kind == "hub":
            pool.address(store, project, address.id, issuing=False)
        elif not access.member(store.view_store, address.id, project):
            refuse(c.ErrorCode.NO_MEMBERSHIP, "Waiting address unavailable")
        return store.edit(job, "waiting", status="waiting", waiting_for=address, reason=data["reason"])
    if action == "complete" and job.status == "started" and data.get("result"):
        return store.edit(job, "completed", status="completed", result=data["result"])
    if action == "cancel":
        return store.edit(job, "cancelled", status="cancelled", reason=data.get("reason"))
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
