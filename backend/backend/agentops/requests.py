"""Submit, withdraw, replace and report on a specific revision in a review lane."""
import re

from fastapi import HTTPException
from pydantic import TypeAdapter

from . import access, connections, pool, reasons
from . import contract as c
from .store import refuse

REVISION = TypeAdapter(c.Revision)
OPEN = ("queued", "assigned", "handover")


def revision_error(value):
    if isinstance(value, c.Code):
        if not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", value.sha):
            return reasons.text("use_full_lowercase_commit")
        if not value.repository.strip() or value.repository != value.repository.strip():
            return "Identify the repository"
    elif isinstance(value, c.Note):
        from ..notelib import NOTE_ID_RE
        if not NOTE_ID_RE.fullmatch(value.note_id):
            return "Identify the note by ID and version"
    elif not re.fullmatch(r"[^\s\x00-\x1f\x7f]+", value.result_id):
        return "Identify the agreed result by ID"
    return None


def revision(data):
    value = REVISION.validate_python(data, strict=True)
    reason = revision_error(value)
    if reason:
        raise HTTPException(422, reason)
    return value


def work_in(store, project, key):
    work = store.get(c.Work, key)
    if work.project != project:
        refuse(c.ErrorCode.FORBIDDEN, "Work outside project")
    return work


def result(store, key):
    request = store.get(c.Request, key)
    attempt = pool.active(store, request)
    return {"request": key, "status": request.status, "version": request.version, "round": request.round,
            "attempt": attempt.id if attempt else None, "executor": attempt.executor if attempt else None,
            "reason": request.reason, "replacement": request.replacement_id}


def submit(store, data):
    project = data["project"]
    work = work_in(store, project, data["work"])
    store.expect(work, data.get("expected_version"))
    if work.status != "open":
        raise HTTPException(409, "Work is closed")
    source = pool.address(store, project, data["from_hub"])
    job = pool.sender(store, project, work.id, source.id, data.get("assignment"))
    if data.get("action") == "resubmit" and not data.get("to_hub"):
        raise HTTPException(422, "Choose a target hub")
    if not data.get("to_hub"):
        return {"addresses": sorted({e.to_hub for e in store.all(c.Connection)
                                     if e.enabled and e.from_hub == source.id})}
    target = pool.address(store, project, data["to_hub"])
    rule = connections.rules_for(store, source, target, data)
    rev = revision(data["revision"])
    passed = None
    ordered = pool.in_order(store)
    if data.get("action") == "resubmit":
        candidate = next_rounds(ordered).get((work.id, target.id))
        block = resubmit_action(candidate, data.get("request"), work.status).blocked.get("resubmit")
        if block:
            refuse(block.code, block.reason, 409)
    for old in ordered:
        if old.work_id != work.id or old.to_hub != target.id:
            continue
        if (old.status == "completed" and old.revision == rev and old.reason == "pass"
                and old.from_hub == source.id):
            passed = old.id
        if old.status == "escalated":
            refuse(c.ErrorCode.REQUEST_CONFLICT, "Awaiting a coordinator decision", 409)
        if old.status in OPEN:
            if old.revision == rev and old.from_hub == source.id:
                return result(store, old.id)
            refuse(c.ErrorCode.REQUEST_CONFLICT, "Replace the active review explicitly", 409)
    if passed:
        return result(store, passed)
    request = store.add(c.Request, "submitted", work_id=work.id, assignment_id=job.id,
                        from_hub=source.id, to_hub=target.id, author=store.actor, rules=rule,
                        connection_id=data.get("connection_id"), revision=rev, status="queued")
    pool.dispatch(store, project)
    return result(store, request.id)


def authorize(store, project, old, action, assignment=None, *, command=None):
    """Check the same rights and stage for a snapshot, preview and write."""
    work_in(store, project, old.work_id)
    if action == "decide":
        target = pool.address(store, project, old.rules.escalation_hub_id or old.from_hub, issuing=False)
        access.require(store, project, "graph", team_id=target.team_id)
        if command is not None:
            store.expect(old, command.get("expected_version"))
        if old.status != "escalated":
            refuse(c.ErrorCode.REQUEST_CONFLICT, "Choose an escalation", 409)
        return None
    if command is not None:
        store.expect(old, command.get("expected_version"))
    if old.status not in OPEN:
        refuse(c.ErrorCode.STALE_ATTEMPT, "Request is no longer active", 409)
    pool.address(store, project, old.from_hub, issuing=action == "replace")
    target = pool.address(store, project, old.to_hub, issuing=action == "replace")
    if action == "handover":
        access.require(store, project, "graph", team_id=target.team_id)
        if not pool.active(store, old):
            refuse(c.ErrorCode.REQUEST_CONFLICT, "No current executor", 409)
        return None
    job = pool.sender(store, project, old.work_id, old.from_hub, assignment)
    if action == "replace":
        if old.connection_id:
            if not store.get(c.Connection, old.connection_id).enabled:
                refuse(c.ErrorCode.FORBIDDEN, "Route unavailable")
        elif old.rules.id not in target.inbound:
            refuse(c.ErrorCode.FORBIDDEN, "One-time entry no longer allowed")
    elif action != "cancel":
        raise HTTPException(422, "Choose cancel, replace or handover")
    return job


def action_block(detail):
    if isinstance(detail, dict):
        return c.Block(code=detail["code"], reason=detail["reason"])
    return c.Block(code=c.ErrorCode.FORBIDDEN, reason=detail)


def add_actions(store, project, request, options):
    for action in ("cancel", "replace", "handover", "decide"):
        try:
            authorize(store, project, request, action)
        except HTTPException as exc:
            options.blocked[action] = action_block(exc.detail)
        else:
            options.allowed.append(action)


def withdraw(store, data):
    project = data["project"]
    old = store.get(c.Request, data["request"])
    action = data["action"]
    if action == "decide":
        raise HTTPException(422, "Use ops_work to record a decision")
    job = authorize(store, project, old, action, data.get("assignment"), command=data)
    attempt = pool.active(store, old)
    if action == "handover":
        pool.close(store, attempt, "transferred", outcome="transferred")
        store.edit(old, "transfer", status="queued")
        pool.dispatch(store, project)
        return result(store, old.id)
    replacement = None
    if action == "replace" and job:
        rev = revision(data["revision"])
        new = store.add(c.Request, "replacement", work_id=old.work_id, assignment_id=job.id,
                        from_hub=old.from_hub, to_hub=old.to_hub, author=store.actor, rules=old.rules,
                        connection_id=old.connection_id, revision=rev, status="queued", round=old.round)
        replacement = new.id
    pool.close(store, attempt, "withdrawn", outcome="withdrawn")
    store.edit(old, "withdrawn", status="replaced" if replacement else "cancelled", replacement_id=replacement)
    pool.dispatch(store, project)
    return result(store, replacement or old.id)


def report(store, data):
    project = data["project"]
    request = store.get(c.Request, data["request"])
    work_in(store, project, request.work_id)
    target = pool.address(store, project, request.to_hub, issuing=data["action"] == "accept")
    pool.address(store, project, request.from_hub, issuing=data["action"] == "accept")
    attempt = store.get(c.Attempt, data["attempt"])
    if (attempt.request_id != request.id or attempt.executor != store.actor
            or type(data["round"]) is not int or data["round"] != attempt.round or revision(data["revision"]) != attempt.revision):
        refuse(c.ErrorCode.STALE_ATTEMPT, "Wrong attempt, executor, round or revision", 409)
    action = data["action"]
    if (attempt.status == "closed" or request.status != "assigned"
            or not pool.eligible(store, project, target, store.actor)):
        if action == "result":
            late = {"outcome": data["outcome"], "evidence": data.get("evidence"),
                    "findings": data.get("findings", [])}
            if late not in attempt.late_results:
                store.edit(attempt, "late result", late_results=[*attempt.late_results, late])
        return {"attempt": attempt.id, "credited": False, "code": c.ErrorCode.STALE_ATTEMPT.value}
    if action == "result":
        if attempt.status != "started":
            refuse(c.ErrorCode.STALE_ATTEMPT, "Start the attempt before reporting", 409)
        outcome = data["outcome"]
        if outcome not in ("pass", "changes", "answer") or not data.get("evidence"):
            raise HTTPException(422, "Supply an outcome and its evidence")
        pool.close(store, attempt, "result", outcome=outcome, evidence=data["evidence"],
                   findings=data.get("findings", []))
        limit = request.rules.max_rounds
        escalation = outcome == "changes" and limit is not None and attempt.round >= limit
        store.edit(request, "result", status="escalated" if escalation else "completed",
                   reason="Round limit reached" if escalation else outcome)
        pool.dispatch(store, project)
        return result(store, request.id) | {"credited": True}
    transitions = {"accept": ("accepted", ("delivered",)), "start": ("started", ("accepted", "waiting")),
                   "wait": ("waiting", ("started",))}
    if action not in transitions or attempt.status not in transitions[action][1]:
        refuse(c.ErrorCode.STALE_ATTEMPT, "Invalid attempt transition", 409)
    changes = {}
    if action == "wait":
        changes["evidence"] = c.Address.model_validate(data["waiting_for"]).model_dump_json()
    updated = store.edit(attempt, action, status=transitions[action][0], **changes)
    return {"attempt": updated.id, "status": updated.status}


def next_rounds(ordered):
    """Key the latest completed review by work and destination, never by sender or ID."""
    completed, blocked = {}, set()
    for row in ordered:
        line = row.work_id, row.to_hub
        if row.status in (*OPEN, "escalated"):
            blocked.add(line)
        if row.status == "completed":
            completed[line] = row
    return {key: row for key, row in completed.items() if key not in blocked and row.reason == "changes"}


def resubmit_action(candidate, key, status):
    if status != "open":
        return c.Actions(blocked={"resubmit": c.Block(code=c.ErrorCode.REQUEST_CONFLICT, reason="Work is closed")})
    if candidate and candidate.id == key:
        return c.Actions(allowed=["resubmit"])
    block = c.Block(code=c.ErrorCode.REQUEST_CONFLICT,
                    reason="Only the latest review with changes can restart an idle review line")
    return c.Actions(blocked={"resubmit": block})


def with_findings(attempts):
    return {a.request_id for a in attempts if a.status == "closed" and a.outcome == "changes"}


def current_reviews(revisions, ordered):
    """The latest request to each hub about exactly the revision each work has now."""
    reviews: dict[str, dict[str, c.Request]] = {}
    for request in ordered:
        if (revisions.get(request.work_id) and not revision_error(request.revision)
                and revisions[request.work_id] == request.revision.model_dump(mode="json")):
            reviews.setdefault(request.work_id, {})[request.to_hub] = request
    return reviews


def checks(required, results, findings):
    """Each hub's answer, and whether all the required ones passed. None without required hubs."""
    answers = {key: outcome(results.get(key), findings) for key in required or results}
    ready = all(key in results and answers[key] == expected(results[key]) for key in required) if required else None
    return answers, ready


def expected(request):
    value = request.rules.expected_result.strip().casefold()
    return c.Check.ANSWER if value == c.Check.ANSWER else c.Check.PASS


def outcome(request, findings):
    if request:
        if request.status == "completed" and request.reason in ("pass", "answer"):
            return c.Check(request.reason)
        if ((request.status == "escalated" and request.id in findings) or
                (request.status == "completed" and request.reason == "changes")):
            return c.Check.FINDINGS
        if request.status in ("queued", "assigned", "handover"):
            return c.Check.PENDING
    return c.Check.UNKNOWN
