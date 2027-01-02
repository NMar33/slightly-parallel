"""Submit, withdraw, replace and report on a specific revision in a review lane."""
from pathlib import Path
import re
import subprocess

from fastapi import HTTPException
from pydantic import TypeAdapter

from . import access, connections, pool, reasons, roles, slots
from . import contract as c
from .store import refuse

REVISION = TypeAdapter(c.Revision)
OPEN = ("queued", "assigned", "handover")
FULL_HEX_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def _resolve_git_sha(repository: str, ref: str, *, view=None, project: str | None = None,
                     repo: Path | None = None, settings: c.ProjectSettings | None = None) -> str | None:
    if (not ref or ref != ref.strip() or ref.startswith("-")
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in ref)):
        return None
    from .. import termlib
    from . import registry_facts, spawn_repository, workspace

    candidates: list[Path] = []
    if repo is not None:
        candidates.append(repo)
    raw_repo = repository.strip()
    project_dir = None
    if view is not None and getattr(view, "data_root", None) and project:
        project_dir = termlib.registered_project_dirs(view.data_root).get(project)
    raw_path = Path(raw_repo) if raw_repo else None
    if raw_path and raw_path.is_absolute() and ".." not in raw_path.parts:
        if view is None:
            candidates.append(raw_path)
        elif project_dir is not None:
            allowed_roots: set[Path] = set()
            try:
                allowed_roots.add(spawn_repository.default_worktrees_root(project_dir))
            except workspace.InvalidWorkspace:
                pass
            if settings and settings.create_roots:
                allowed_roots.update(map(Path, settings.create_roots))
            if settings and settings.scan_roots:
                allowed_roots.update(map(Path, settings.scan_roots))
            if raw_path == project_dir or registry_facts.inside(raw_path, allowed_roots):
                candidates.append(raw_path)
    if project_dir is not None and project_dir not in candidates:
        candidates.append(project_dir)
    for candidate in candidates:
        try:
            checked_dir = workspace.checked(candidate)
            if Path(workspace.git(checked_dir, "rev-parse", "--show-toplevel")) != checked_dir:
                continue
            resolved = workspace.git(checked_dir, "rev-parse", "--verify", "--end-of-options",
                                     f"{ref}^{{commit}}").strip().lower()
            if FULL_HEX_SHA.fullmatch(resolved):
                return resolved
        except (workspace.InvalidWorkspace, subprocess.CalledProcessError, OSError, ValueError):
            continue
    return None


def revision_error(value):
    if isinstance(value, c.Code):
        if not FULL_HEX_SHA.fullmatch(value.sha):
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


def revision(data, *, store=None, view=None, project: str | None = None,
             repo: Path | None = None, settings: c.ProjectSettings | None = None):
    value = REVISION.validate_python(data, strict=True)
    if isinstance(value, c.Code) and value.repository.strip() == value.repository and value.repository.strip():
        if not FULL_HEX_SHA.fullmatch(value.sha):
            cached = getattr(store, "_resolved_revisions", {}).get(("code", value.repository, value.sha))
            if cached is not None:
                value = cached
            elif store is None:
                resolved = _resolve_git_sha(value.repository, value.sha, view=view,
                                            project=project, repo=repo, settings=settings)
                if resolved:
                    value = value.model_copy(update={"sha": resolved})
    reason = revision_error(value)
    if reason:
        raise HTTPException(422, reason)
    return value


def sender_workspace_folders(store, project: str, body: dict) -> list[tuple[Path, str]]:
    """Collect candidate Git folders from the journal snapshot without invoking Git under lock."""
    from .. import termlib

    action = body.get("action", "submit")
    from_hub = body.get("from_hub")
    work_id = body.get("work")
    assignment_id = body.get("assignment")
    if action == "replace" and body.get("request"):
        old = store.find(c.Request, str(body["request"]))
        if old is not None:
            from_hub = old.from_hub
            work_id = old.work_id
            assignment_id = assignment_id or old.assignment_id
    seat = None
    if work_id:
        for job in store.all(c.Assignment):
            if job.work_id != work_id or (assignment_id and job.id != assignment_id) or job.status in c.ENDED:
                continue
            candidate = store.find(c.Participation, job.participation_id)
            if (candidate and not candidate.left_at and (not from_hub or candidate.hub_id == from_hub)
                    and store.actor in ("operator", candidate.agent_id)):
                seat = candidate
                break
    if seat is None and from_hub:
        seat = next((p for p in store.all(c.Participation)
                     if p.hub_id == from_hub and not p.left_at
                     and store.actor in ("operator", p.agent_id)), None)
    folders: list[tuple[Path, str]] = []
    if seat and seat.workspace_id:
        place = store.find(c.Workspace, seat.workspace_id)
        if place and place.directory:
            folders.append((Path(place.directory), place.repository or project))
    root = getattr(store.view_store, "data_root", None)
    if root is not None:
        project_dir = termlib.registered_project_dirs(root).get(project)
        if project_dir is not None:
            folders.append((project_dir, project))
    return folders


def resolve_head_revision(folders: list[tuple[Path, str]]) -> c.Code | None:
    """Resolve current HEAD of the sender's Git workspace strictly outside journal locks."""
    from . import workspace

    for folder, repo_label in folders:
        try:
            checked_dir = workspace.checked(folder)
            if Path(workspace.git(checked_dir, "rev-parse", "--show-toplevel")) != checked_dir:
                continue
            sha = workspace.git(checked_dir, "rev-parse", "--verify", "HEAD^{commit}").strip().lower()
            if FULL_HEX_SHA.fullmatch(sha):
                return c.Code(kind="code", repository=repo_label, sha=sha)
        except (workspace.InvalidWorkspace, subprocess.CalledProcessError, OSError, ValueError):
            continue
    return None


def request_revision(store, project: str, data: dict) -> c.Revision:
    if data.get("revision") is not None:
        return revision(data["revision"], store=store, project=project)
    auto = getattr(store, "_auto_revision", None)
    if auto is not None:
        return auto
    raise HTTPException(422, "Supply a revision or work in a Git workspace with a commit")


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
    if "expected_version" in data:
        store.expect(work, data.get("expected_version"))
    if work.status != "open":
        raise HTTPException(409, "Work is closed")
    source = pool.address(store, project, data.get("from_hub") or sending_place(store, project, work.id, data.get("assignment")))
    job = pool.sender(store, project, work.id, source.id, data.get("assignment"))
    target = receiving_place(store, project, source, data)
    rule = connections.rules_for(store, source, target, data)
    rev = request_revision(store, project, data)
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


def sending_place(store, project, work_id, assignment=None):
    """Where the actor holds this work. The operator holds none: then whoever does."""
    seats = {job.participation_id for job in store.all(c.Assignment)
             if job.work_id == work_id and job.status not in c.ENDED and assignment in (None, job.id)}
    hubs = {seat.hub_id for key in seats if (seat := store.get(c.Participation, key))
            and store.actor in ("operator", seat.agent_id) and pool.valid(store, project, seat)}
    if not hubs:
        refuse(c.ErrorCode.FORBIDDEN, "A current assignment in the sending hub is required")
    if len(hubs) > 1:
        raise HTTPException(422, reasons.text("sender_unclear"))
    return hubs.pop()


def receiving_place(store, project, source, data):
    """The place that is named, first in the sender's own team, or the team's one critic."""
    key = slots.one_of(data, "to", "to_hub")
    if key:
        return pool.address(store, project, key, near=source.team_id)
    if data.get("action") == "resubmit" and data.get("request"):
        return pool.address(store, project, store.get(c.Request, data["request"]).to_hub)
    if data.get("type_id") not in (None, "", "review"):
        raise HTTPException(422, "Choose a target hub")
    critics = critics_of(store, project, source)
    if not critics:
        raise HTTPException(422, reasons.text("critic_missing"))
    if len(critics) > 1:
        raise HTTPException(422, reasons.text("critic_choose", names=", ".join(sorted(hub.name for hub in critics))))
    return pool.address(store, project, critics[0].id)


def critics_of(store, project, source):
    return [hub for hub in store.all(c.Hub)
            if hub.team_id == source.team_id and hub.id != source.id and criticizes(store, project, hub)]


def criticizes(store, project, hub):
    if hub.purpose == "review" or "critic" in hub.role_ids:
        return True
    held = (roles.visible(store, project, seat.agent_id, seat.session_ref) for seat in pool.eligible(store, project, hub))
    return any(role and role.role_id == "critic" for role in held)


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
        else:
            origin = store.get(c.Hub, old.from_hub)
            if not connections.one_time_allowed(store, origin, target, old.rules.id):
                refuse(c.ErrorCode.FORBIDDEN, "One-time entry no longer allowed")
    elif action != "cancel":
        raise HTTPException(422, "Choose cancel, replace or handover")
    return job


def action_block(detail):
    if isinstance(detail, dict):
        return c.Block(code=detail.get("code", c.ErrorCode.FORBIDDEN), reason=detail["reason"])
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
        rev = request_revision(store, project, data)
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
    action = data.get("action", "result")
    request = store.get(c.Request, data["request"])
    work_in(store, project, request.work_id)
    active_attempt = pool.active(store, request)
    attempt_id = data.get("attempt") or (active_attempt.id if active_attempt else None)
    if not attempt_id:
        refuse(c.ErrorCode.STALE_ATTEMPT, "Wrong attempt, executor, round or revision", 409)
    attempt = store.get(c.Attempt, attempt_id)
    auto_accept = action == "accept" or (action in ("start", "result") and attempt.status in ("reserved", "delivered"))
    target = pool.address(store, project, request.to_hub, issuing=auto_accept)
    pool.address(store, project, request.from_hub, issuing=auto_accept)
    round_no = attempt.round if "round" not in data else data["round"]
    rev = attempt.revision if "revision" not in data else revision(data["revision"], store=store, project=project)
    if (attempt.request_id != request.id or attempt.executor != store.actor
            or type(round_no) is not int or round_no != attempt.round or rev != attempt.revision):
        refuse(c.ErrorCode.STALE_ATTEMPT, "Wrong attempt, executor, round or revision", 409)
    if (attempt.status == "closed" or request.status != "assigned"
            or not pool.eligible(store, project, target, store.actor)):
        if action == "result":
            late = {"outcome": data["outcome"], "evidence": data.get("evidence"),
                    "findings": data.get("findings", [])}
            if late not in attempt.late_results:
                store.edit(attempt, "late result", late_results=[*attempt.late_results, late])
        return {"attempt": attempt.id, "credited": False, "code": c.ErrorCode.STALE_ATTEMPT.value}
    if action == "result":
        outcome = data.get("outcome")
        if outcome not in ("pass", "changes", "answer") or not data.get("evidence"):
            raise HTTPException(422, "Supply an outcome and its evidence")
        if attempt.status in ("reserved", "delivered"):
            attempt = store.edit(attempt, "accepted", status="accepted")
        if attempt.status in ("accepted", "waiting"):
            attempt = store.edit(attempt, "started", status="started")
        pool.close(store, attempt, "result", outcome=outcome, evidence=data["evidence"],
                   findings=data.get("findings", []))
        limit = request.rules.max_rounds
        escalation = outcome == "changes" and limit is not None and attempt.round >= limit
        store.edit(request, "result", status="escalated" if escalation else "completed",
                   reason="Round limit reached" if escalation else outcome)
        pool.dispatch(store, project)
        return result(store, request.id) | {"credited": True}
    transitions = {"accept": ("accepted", ("reserved", "delivered")),
                   "start": ("started", ("reserved", "delivered", "accepted", "waiting")),
                   "wait": ("waiting", ("started",))}
    if action not in transitions or attempt.status not in transitions[action][1]:
        refuse(c.ErrorCode.STALE_ATTEMPT, "Invalid attempt transition", 409)
    if action == "start" and attempt.status in ("reserved", "delivered"):
        attempt = store.edit(attempt, "accepted", status="accepted")
    changes = {}
    if action == "wait":
        address = c.Address.model_validate(data["waiting_for"])
        if address.kind == "hub":
            address = c.Address(kind="hub", id=pool.address(store, project, slots.Named(address.id), issuing=False).id)
        changes["evidence"] = address.model_dump_json()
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


def is_review(request):
    """A review decides about a commit. A consultation is answered and decides nothing."""
    return request.rules.purpose == "review"


def with_findings(attempts):
    return {a.request_id for a in attempts if a.status == "closed" and a.outcome == "changes"}


def current_reviews(revisions, ordered):
    """The latest request to each hub about exactly the revision each work has now."""
    reviews: dict[str, dict[str, c.Request]] = {}
    for request in ordered:
        if (revisions.get(request.work_id) and not revision_error(request.revision)
                and revisions[request.work_id] == request.revision.model_dump(mode="json")):
            known = reviews.setdefault(request.work_id, {})
            if request.to_hub in known and is_review(known[request.to_hub]) and not is_review(request):
                continue        # A question asked beside a review says nothing about it.
            known[request.to_hub] = request
    return reviews


def checks(required, results, findings):
    """Each hub's answer, and whether all the required ones passed. None without required hubs."""
    if required:        # Only a review opens a gate. A question answered there leaves it pending on one.
        results = {key: request for key, request in results.items() if is_review(request)}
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
