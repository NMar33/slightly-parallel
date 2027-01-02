"""One message moves a team's work: ``task`` gives it, ``submit`` hands it over, ``pass`` and ``changes`` answer.

The sender names a place or nobody. Which work, round and revision a message is about follows from the journal
and from Git, never from the sender. A message without a kind is conversation and touches none of this."""
import subprocess
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException

from .. import clocktime, hookshared, mcp_args, memberships, msgledger, setup_work, task_refs, termlib
from . import access, connections, contract as c, lifecycle, mode, pool, reasons, requests, slots, spawn_repository, work, workspace
from .store import Store, refuse

KINDS = ("chat", "task", "submit", "pass", "changes")
STAT_LIMIT = 3000
GOAL_LIMIT = 2000
CHECK = "check"     # The purpose of a place a program holds: check_bot.py.
OFF = "off"         # The purpose of a check that was turned off. Its name stays its own.


def agent_like(value: str) -> bool:
    return bool(hookshared.AGENT_ID_LOOSE_RE.match(hookshared.fold_lane(value)))


# -- who is meant ----------------------------------------------------------------

def own_teams(store, agent: str, team_id: str | None = None) -> set[str]:
    """The live teams this agent sits in."""
    hubs = {seat.hub_id for seat in store.all(c.Participation) if seat.agent_id == agent and not seat.left_at}
    teams = {store.get(c.Hub, key).team_id for key in hubs}
    return {key for key in teams if team_id in (None, "", key) and store.get(c.Team, key).status != "archived"}


def target(store, agent: str, to: str, team_id: str | None = None) -> c.Participation:
    """The participant of the named place in the sender's own teams. ``coordinator`` is also the team's first
    place, whatever it is called."""
    teams = own_teams(store, agent, team_id)
    hubs = {hub.id: hub for hub in store.all(c.Hub) if hub.team_id in teams}
    seats = [seat for seat in store.all(c.Participation) if seat.hub_id in hubs and not seat.left_at]
    if agent_like(to):
        found = [seat for seat in seats if seat.agent_id == to]
    else:
        named = [hub for hub in hubs.values() if slots.same(hub.name, to)]
        if not named and slots.same(to, "coordinator"):
            named = [hub for hub in hubs.values() if hub.purpose == "coordinate" and not hub.manager_id]
        if not named:
            raise HTTPException(404, reasons.text("slot_not_found", name=to))
        if len(named) > 1:
            refuse(c.ErrorCode.REQUEST_CONFLICT, reasons.text("slot_ambiguous", name=to), 409)
        found = [seat for seat in seats if seat.hub_id == named[0].id]
    if not found:
        refuse(c.ErrorCode.REQUEST_CONFLICT, reasons.text("slot_empty", name=to), 409)
    if len(found) > 1:
        refuse(c.ErrorCode.REQUEST_CONFLICT, reasons.text("slot_ambiguous" if agent_like(to) else "slot_shared", name=to), 409)
    return found[0]


def recipient(view, agent: str, to: str) -> str | None:
    """The chat a place's name stands for, or None when the sender is in no team and the name means nothing."""
    if not mode.team_enabled(view.data_root) or not Store.exists(view.data_root):
        return None
    with Store.open(view.data_root, agent, view) as store:
        return target(store, agent, to).agent_id if own_teams(store, agent) else None


def scope_of(store, seat: c.Participation) -> str:
    """The project this seat works in: the first of its team's where its session is."""
    team = store.get(c.Team, store.get(c.Hub, seat.hub_id).team_id)
    project = pool.present(store, team, seat)
    if not project:
        refuse(c.ErrorCode.NO_MEMBERSHIP, "Current project member required")
    return project


def open_job(store, agent: str, team_id: str | None = None) -> c.Assignment | None:
    """The agent's newest open assignment that may be worked on."""
    teams = own_teams(store, agent, team_id)
    seats = {seat.id for seat in store.all(c.Participation) if seat.agent_id == agent and not seat.left_at
             and store.get(c.Hub, seat.hub_id).team_id in teams}
    order = pool.creation_order(store)
    jobs = [job for job in store.all(c.Assignment) if job.participation_id in seats and job.status not in c.ENDED
            and job.go_at and store.get(c.Work, job.work_id).status == "open"]
    return max(jobs, key=lambda job: order[job.id], default=None)


def leads(store, agent: str) -> set[str]:
    teams = own_teams(store, agent)
    return {"coordinator"} | {hub.name for hub in store.all(c.Hub) if hub.team_id in teams
                              and hub.purpose == "coordinate" and not hub.manager_id}


def open_reviews(store, agent: str, team_id: str | None = None) -> list[tuple[c.Request, c.Attempt]]:
    found = []
    for attempt in store.all(c.Attempt):
        if attempt.executor == agent and attempt.status != "closed":
            request = store.get(c.Request, attempt.request_id)
            if request.status == "assigned" and team_id in (None, "", store.get(c.Hub, request.to_hub).team_id):
                found.append((request, attempt))
    return found


# -- the passport of a commit ------------------------------------------------------

def changed_files(folder: Path) -> list[str]:
    """What is not committed. The files Setup itself puts into a new copy do not count."""
    rows = iter(workspace.git(folder, "status", "--porcelain=v1", "-z", "--untracked-files=all").split("\0"))
    found = []
    for row in rows:
        if not row:
            continue
        if "R" in row[:2] or "C" in row[:2]:
            next(rows, None)
        if not setup_work.is_setup_artifact(folder, row[3:]):
            found.append(row[3:])
    return found


def passport(folder: Path, base: str | None, trunk: str | None, since_at: float) -> c.Fields:
    """The commit that is handed over. Read outside the journal's lock: Git may take its time."""
    try:
        top = Path(workspace.git(workspace.checked(folder), "rev-parse", "--show-toplevel"))
        dirty = changed_files(top)
        if dirty:
            shown = ", ".join(dirty[:10]) + (f" and {len(dirty) - 10} more" if len(dirty) > 10 else "")
            raise HTTPException(409, {"reason": "Commit your changes before you submit",
                                      "detail": f"Commit your changes before you submit. Not committed: {shown}"})
        try:
            sha = workspace.git(top, "rev-parse", "--verify", "HEAD^{commit}").strip().lower()
        except subprocess.CalledProcessError:
            raise HTTPException(409, "There is no commit to submit") from None
        since = started_from(top, sha, base, trunk, since_at)
        if since == sha:
            raise HTTPException(409, "There is no commit to submit")
        try:
            branch = workspace.git(top, "symbolic-ref", "--quiet", "--short", "HEAD")
        except subprocess.CalledProcessError:
            branch = ""
        stat = (workspace.git(top, "diff", "--stat", since, sha) if since
                else workspace.git(top, "show", "--stat", "--format=", sha))
    except (workspace.InvalidWorkspace, subprocess.SubprocessError, OSError) as exc:
        raise HTTPException(409, "Submit from a Git workspace with a commit") from exc
    return {"branch": branch, "sha": sha, "base": since, "stat": stat[-STAT_LIMIT:]}


def started_from(top: Path, sha: str, base: str | None, trunk: str | None, since_at: float) -> str | None:
    """Where the branch left the trunk: what master brought in by a merge is no work of this branch. On the trunk
    itself, with no base recorded, the work begins after the last commit older than the task. None: with the first."""
    joined = None
    if trunk:
        try:
            joined = workspace.git(top, "merge-base", sha, trunk).strip()
        except subprocess.CalledProcessError:
            joined = None
    if not base:
        if joined and joined != sha:
            return joined
        return workspace.git(top, "rev-list", "-1", f"--before=@{int(since_at) - 1}", sha).strip() or None
    if joined == sha:
        return sha      # Everything here is on the trunk already, a fast-forward included.
    if joined:
        try:
            workspace.git(top, "merge-base", "--is-ancestor", base, joined)
            return joined
        except subprocess.CalledProcessError:
            pass
    return base


def described(request: c.Request, goal: str, number: int | None = None) -> str:
    """The passport as the agent reads it."""
    card = request.passport or {}
    lines = [f"R{number or request.round or 1} · {card.get('branch') or 'no branch'} · {card.get('sha')}",
             "Goal: " + goal[:GOAL_LIMIT]]
    if request.note:
        lines.append(request.note)
    lines.append(str(card.get("stat") or ""))
    return "\n".join(line for line in lines if line)


# -- what each kind does -----------------------------------------------------------

def give(store, data) -> dict:
    """Close what the place had open and start the new work there."""
    seat = target(store, store.actor, str(data["to"]), data.get("team_id"))
    project, hub = scope_of(store, seat), store.get(c.Hub, seat.hub_id)
    access.require(store, project, "graph", team_id=hub.team_id)
    pool.address(store, project, hub.id)
    if seat.agent_id == store.actor:
        raise HTTPException(409, "Choose another participant")
    for job in store.all(c.Assignment):
        if job.participation_id == seat.id and job.status not in c.ENDED:
            settle(store, job)
    named = task_refs.task_ids(data["text"])
    job_work = work.create(store, project, {"goal": data["text"], "task_id": named[0] if len(named) == 1 else None})
    work.require_writer(store, None, seat, project)
    now = c.timestamp()
    job = store.add(c.Assignment, "message", participation_id=seat.id, work_id=job_work.id, start="go", status="started",
                    go_at=now, accepted_at=now, started_at=now)
    pool.dispatch(store, project)
    return {"kind": "task", "slot": hub.name, "to": seat.agent_id, "project": project, "work": job_work.id,
            "assignment": job.id, "status": job.status}


def settle(store, job: c.Assignment) -> None:
    """End an assignment that new work replaces, with the reviews that still belong to it."""
    for request in store.all(c.Request):
        if request.assignment_id != job.id:
            continue
        if request.status in requests.OPEN:
            pool.close(store, pool.active(store, request), "withdrawn", outcome="withdrawn")
            store.edit(request, "withdrawn", status="cancelled")
        elif request.status == "escalated":
            store.edit(request, "decision", status="completed", reason=reasons.text("decision", decision="new task"))
    store.edit(job, "completed", status="completed", waiting_for=None, reason=None, result="Followed by a new task")
    siblings = [row for row in store.all(c.Assignment) if row.work_id == job.work_id]
    old = store.get(c.Work, job.work_id)
    if old.status == "open" and all(row.status in c.ENDED for row in siblings):
        store.edit(old, "complete", status="completed")


def review_routes(store) -> list[c.Connection]:
    """The enabled routes that ask for a review, the oldest first. A consultation is no gate."""
    order = pool.creation_order(store)
    return sorted((edge for edge in store.all(c.Connection) if edge.enabled
                   and (rule := connections.find_rule(store, edge.type_id)) and rule.purpose == "review"),
                  key=lambda edge: order[edge.id])


def gates(store, project: str, source: c.Hub, to: str | None, team_id: str | None) -> list[c.Hub]:
    """The places a submitted commit goes through, the programs first. The routes drawn from this place, else the
    team's programs and its one critic. Empty: it goes to the coordinator."""
    edges = review_routes(store)
    drawn = [hub for edge in edges if edge.from_hub == source.id and (hub := store.get(c.Hub, edge.to_hub)).purpose != OFF]
    routed = {edge.to_hub for edge in edges}
    bots = [hub for hub in store.all(c.Hub) if hub.team_id == source.team_id and hub.purpose == CHECK
            and hub.id not in routed]       # A program with a route of its own checks only who it is drawn from.
    critics = [hub for hub in drawn if hub.purpose != CHECK]
    if to and not any(slots.same(to, name) for name in leads(store, store.actor)):
        # A name chooses among critics or adds one. It never does without a check or a critic the team has drawn.
        chosen = store.get(c.Hub, target(store, store.actor, to, team_id).hub_id)
        if chosen.id not in {hub.id for hub in drawn} and not requests.criticizes(store, project, chosen):
            raise HTTPException(422, "Choose a target hub")
        critics.append(chosen)
    if not critics:     # A route to a program alone does not do without the critic.
        critics = requests.critics_of(store, project, source)
        if len(critics) > 1:
            raise HTTPException(422, reasons.text("critic_choose", names=", ".join(sorted(hub.name for hub in critics))))
    found = [*bots, *(hub for hub in drawn if hub.purpose == CHECK), *critics]
    unique = list({hub.id: hub for hub in found}.values())
    return sorted(unique, key=lambda hub: hub.purpose != CHECK)


def hand_over(store, data, card: c.Fields, job_id: str, repository: str) -> dict:
    """Put the commit before the first place that has not passed it yet."""
    job = store.get(c.Assignment, job_id)
    job_work = store.get(c.Work, job.work_id)
    if job.status in c.ENDED or job_work.status != "open":
        refuse(c.ErrorCode.REQUEST_CONFLICT, "Assignment changed", 409)
    project, seat = job_work.project, store.get(c.Participation, job.participation_id)
    source = pool.address(store, project, seat.hub_id)
    job = pool.sender(store, project, job_work.id, source.id, job.id)
    line = gates(store, project, source, data.get("to"), data.get("team_id"))
    revision = c.Code(repository=repository, sha=str(card["sha"]))
    for old in store.all(c.Request):
        if old.work_id != job_work.id or not requests.is_review(old):
            continue
        if old.status == "escalated":
            refuse(c.ErrorCode.REQUEST_CONFLICT, "Awaiting a coordinator decision", 409)
        if old.status in requests.OPEN and old.revision != revision:
            pool.close(store, pool.active(store, old), "withdrawn", outcome="withdrawn")
            store.edit(old, "withdrawn", status="replaced")
    job_work = store.edit(job_work, "submitted", revision=revision, required_hubs=[hub.id for hub in line] or None)
    shown = {"kind": "submit", "project": project, "work": job_work.id, "branch": card["branch"], "sha": card["sha"]}
    if not line:
        lead = connections.team_coordinator_hub(store, source.team_id)
        found = pool.eligible(store, project, store.get(c.Hub, lead)) if lead else []
        if not found:
            refuse(c.ErrorCode.REQUEST_CONFLICT, reasons.text("slot_empty", name="coordinator"), 409)
        return shown | {"status": "sent", "slot": store.get(c.Hub, lead).name, "to": found[0].agent_id,
                        "goal": job_work.goal, "assignment": job.id}
    return shown | next_gate(store, job_work, job, source, card, data["text"], store.actor)


def next_gate(store, job_work, job, source, card, note, author) -> dict:
    """Ask the first place on the line that has not passed this commit. Nobody left: it is accepted."""
    asked = {request.to_hub: request for request in pool.in_order(store)
             if request.work_id == job_work.id and request.revision == job_work.revision and requests.is_review(request)}
    for key in job_work.required_hubs or []:
        prior = asked.get(key)
        if prior and prior.status == "completed" and prior.reason == "pass":
            continue
        hub = store.get(c.Hub, key)
        if hub.purpose == OFF:
            continue
        if not prior or prior.status not in requests.OPEN:
            kind = next((edge.type_id for edge in review_routes(store) if (edge.from_hub, edge.to_hub) == (source.id, hub.id)),
                        "review")
            rule = connections.rules_for(store, source, hub, {"project": job_work.project, "type_id": kind})
            prior = store.add(c.Request, "submitted", work_id=job_work.id, assignment_id=job.id, from_hub=source.id,
                              to_hub=hub.id, author=author, rules=rule, revision=job_work.revision, status="queued",
                              passport=card, note=note or None)
            pool.dispatch(store, job_work.project)
        row = requests.result(store, prior.id)
        return {"slot": hub.name, "request": prior.id, "status": row["status"], "round": row["round"],
                **({"reason": row["reason"]} if row["reason"] else {})}
    return {"status": "passed"}


def answer(store, data) -> dict:
    """Settle the sender's one open review, then move the commit on or send it back."""
    found = open_reviews(store, store.actor, data.get("team_id"))
    if data.get("reply_to"):
        found = [row for row in found if row[1].message_id == data["reply_to"]]
        if not found:
            refuse(c.ErrorCode.STALE_ATTEMPT, "That review is over. Read messages for the newer commit", 409)
    named = str(data.get("to") or "")
    if named and not any(slots.same(named, name) for name in leads(store, store.actor)):
        # The coordinator hears of every answer, so that name chooses nothing. Any other one must fit.
        found = [row for row in found if named == row[0].author
                 or slots.same(store.get(c.Hub, row[0].from_hub).name, named)]
    if not found:
        refuse(c.ErrorCode.STALE_ATTEMPT, "You have no open review. Leave out kind to send a plain message", 409)
    if len(found) > 1:
        names = ", ".join(sorted({store.get(c.Hub, row[0].from_hub).name for row in found}))
        raise HTTPException(409, {"reason": "You have several open reviews. Name the place in to or answer its message",
                                  "detail": f"You have several open reviews, from {names}. "
                                            "Name the place in to, or the review's message in reply_to"})
    request, attempt = found[0]
    asked = msgledger.find(store.view_store.data_root, attempt.message_id) if attempt.message_id else None
    if not asked or not asked["read_at"]:
        # A newer commit replaced the one the critic has read. The words are about the old one.
        refuse(c.ErrorCode.STALE_ATTEMPT, "You have not read this review yet. Call messages, then answer", 409)
    job_work = store.get(c.Work, request.work_id)
    lines = [line.strip() for line in data["text"].splitlines() if line.strip()]
    row = requests.report(store, {"project": job_work.project, "request": request.id, "attempt": attempt.id,
                                  "action": "result", "evidence": lines[0],
                                  # What is said to a question is an answer, whatever the kind. It passes nothing.
                                  "outcome": data["kind"] if requests.is_review(request) else "answer",
                                  "findings": lines if data["kind"] == "changes" else lines[1:]})
    shown = {"kind": data["kind"], "project": job_work.project, "work": job_work.id, "request": request.id,
             "round": attempt.round, "slot": store.get(c.Hub, request.from_hub).name}
    if not row["credited"]:
        return shown | {"status": "late"}
    if not requests.is_review(request):
        return shown | {"status": "answered"}
    if data["kind"] == "changes":
        return shown | {"status": "stopped" if row["status"] == "escalated" else "returned"}
    return shown | forward(store, request)


def forward(store, request: c.Request) -> dict:
    """After a pass: the next place on the line, when this commit is still the one that is submitted."""
    job_work = store.get(c.Work, request.work_id)
    if not request.passport or job_work.status != "open" or job_work.revision != request.revision:
        return {"status": "passed"}
    jobs = [job for job in store.all(c.Assignment) if job.work_id == job_work.id and job.status not in c.ENDED]
    job = next((row for row in jobs if row.id == request.assignment_id), jobs[0] if jobs else None)
    if job is None:
        return {"status": "passed"}
    moved = next_gate(store, job_work, job, store.get(c.Hub, request.from_hub), request.passport, request.note, request.author)
    return {"status": "passed"} if moved["status"] == "passed" else {"status": "passed", "next": moved}


# -- the command ---------------------------------------------------------------------

def run(view, agent: str, body: dict) -> dict:
    """One message with a kind, from an identified chat. The words it causes are committed with it and sent from
    the journal under a stable key, so neither a retry nor a restart loses or repeats them."""
    from .commands import check_actor
    from .delivery import flush

    root = view.data_root
    kind, text = body["kind"], msgledger.clean_text(body.get("text") or "")
    if not mode.team_enabled(root):
        refuse(c.ErrorCode.TEAM_STOPPED, "Team mode is off", 409)
    if not text and kind != "submit":
        raise HTTPException(422, "text is the message, and it is empty")
    if len(text) > msgledger.TEXT_MAX:
        raise HTTPException(422, f"a message is at most {msgledger.TEXT_MAX} characters: put the long part in a note")
    if kind == "task" and not body.get("to"):
        raise HTTPException(422, "Name the place the task is for in to")
    key = body.get("request_id") or uuid4().hex
    if not mcp_args.valid_request_id(key):
        raise HTTPException(422, mcp_args.REQUEST_ID_RULE)
    data = {"request_id": key, "kind": kind, "text": text,
            **{name: body[name] for name in ("to", "team_id", "reply_to") if body.get(name)}}
    job = folder = card = None
    repository = ""
    with Store.open(root, agent, view) as store:
        if not own_teams(store, agent, data.get("team_id")):
            refuse(c.ErrorCode.NO_MEMBERSHIP, "You are in no live team. Leave out kind to send a plain message")
        _, done = store.check_receipt("message", data)
        if kind == "submit" and not done:
            job = open_job(store, agent, data.get("team_id"))
            if job is None:
                refuse(c.ErrorCode.REQUEST_CONFLICT,
                       "You have no open task to submit. Ask the coordinator to send one with kind task", 409)
            job_work, seat = store.get(c.Work, job.work_id), store.get(c.Participation, job.participation_id)
            folders = requests.sender_workspace_folders(store, job_work.project, {"work": job.work_id, "assignment": job.id})
            if not folders:
                raise HTTPException(409, "Submit from a Git workspace with a commit")
            folder, repository = folders[0]
            place = store.find(c.Workspace, seat.workspace_id) if seat.workspace_id else None
            settings = next((row for row in store.all(c.ProjectSettings) if row.project == job_work.project), None)
            base = place.base_sha if place else None
            trunk = settings.base if settings else None
    if folder is not None:
        assert job is not None
        card = passport(folder, base, trunk or trunk_of(root, job_work.project),
                        (job.started_at or job.go_at or clocktime.now()).timestamp())
    with memberships.locked(root), Store.open(root, agent, view, write=True) as store:
        def perform():
            if kind == "task":
                done = give(store, data)
            elif kind == "submit":
                assert job is not None and card is not None
                done = hand_over(store, data, card, job.id, repository)
            else:
                return answer(store, data)
            if words := announced(data, done, card):
                lifecycle.owe(store, done["project"], agent, done["to"], words,
                              f"ao:{kind}:{done['assignment']}:{done.get('sha', '')}")
            return done

        teams = own_teams(store, agent, data.get("team_id"))
        seats = [seat for seat in store.all(c.Participation) if seat.agent_id == agent and not seat.left_at
                 and store.get(c.Hub, seat.hub_id).team_id in teams]
        if not seats:
            refuse(c.ErrorCode.NO_MEMBERSHIP, "You are in no live team. Leave out kind to send a plain message")
        check_actor(store, {"project": scope_of(store, seats[0]), "session_id": body.get("session_id")})
        result = store.once("message", data, perform)
    flush(view, result["project"])
    return {name: value for name, value in result.items() if name not in ("goal", "project")}


def project_folder(store, request: c.Request) -> Path | None:
    return termlib.registered_project_dirs(store.view_store.data_root).get(store.get(c.Work, request.work_id).project)


def trunk_of(root: Path, project: str) -> str | None:
    repository = termlib.registered_project_dirs(root).get(project)
    try:
        return spawn_repository.default_base(repository) if repository else None
    except (workspace.InvalidWorkspace, subprocess.SubprocessError, OSError):
        return None


def announced(data, result, card) -> str:
    """The words this command sends itself. A review and its answer are sent by delivery.py from the journal."""
    if data["kind"] == "task":
        return (f"{data['text']}\n\nAssignment {result['assignment']}. Commit your work, then hand it over with "
                'message {kind: "submit", text}.')
    if data["kind"] == "submit" and "goal" in result:
        card = card or {"branch": result["branch"], "sha": result["sha"]}
        lines = [f"Submitted · {card['branch'] or 'no branch'} · {card['sha']}", "Goal: " + result["goal"][:GOAL_LIMIT],
                 data["text"], str(card.get("stat") or "")]
        return "\n".join(line for line in lines if line)
    return ""


def hint(view, agent: str, to: str) -> str:
    """One line for a plain message that looks like an answer to a review, or like a hand-over."""
    root = view.data_root
    if not mode.team_enabled(root) or not Store.exists(root):
        return ""
    with Store.open(root, agent, view) as store:
        if any(to == request.author for request, _ in open_reviews(store, agent)):
            return 'Your review is still open. To settle it, send message {kind: "pass" | "changes", text}.'
        job = open_job(store, agent)
        if job is None:
            return ""
        source = store.get(c.Hub, store.get(c.Participation, job.participation_id).hub_id)
        critics = {hub.id for hub in requests.critics_of(store, store.get(c.Work, job.work_id).project, source)}
        if any(seat.hub_id in critics and seat.agent_id == to and not seat.left_at for seat in store.all(c.Participation)):
            return 'This did not hand your work over. To submit it for review, send message {kind: "submit", text}.'
    return ""
