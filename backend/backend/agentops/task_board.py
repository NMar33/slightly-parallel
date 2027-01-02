"""What a team does shows on the card of the task it is done for: who works on it, at which commit, in which round.

The journal decides and the card follows. Each committed event after a saved position gives at most one step of one
card, under a key made from the event, so a retry or a restart repeats nothing. A card that cannot be written now
keeps the position where it is and never fails the team's command: the message tick tries again."""
from __future__ import annotations

import hashlib
import logging
import threading
from pathlib import Path
from typing import NamedTuple

from fastapi import HTTPException

from .. import csvio, taskreview, taskstep, taskteam
from ..entitylib import project_codes
from ..file_safety import FileSafetyError, atomic_write_json, safe_read_json
from . import contract as c, requests
from .store import Store

log = logging.getLogger("sp.agentops")
POSITION = "task_board.json"
AT_ONCE = 200       # Events one pass looks at. The tick takes the rest.
_passing = threading.Lock()


class Step(NamedTuple):
    """One event, as the card needs it."""
    task_id: str
    project: str        # Of the work. A card of another project is not this team's.
    key: str
    actor: str
    people: list[taskteam.Change]
    ball: str = ""
    headline: str = ""
    body: str = ""
    kind: str = "progress"
    sha: str = ""
    resumes: bool = False       # Work goes on after the coordinator was asked.
    escalates: bool = False     # The line stopped: the coordinator decides.


# -- the position ------------------------------------------------------------------

def begin(folder: Path, events: int) -> None:
    """Called under the journal's write lock, before the command. What a team did before this was there stays as it was."""
    path = folder / POSITION
    if not path.exists():
        atomic_write_json(path, {"events": events})


def position(root: Path) -> tuple[int | None, dict[str, list[int]]]:
    """The events seen, and by task those a damaged card still owes."""
    try:
        kept = safe_read_json(Path(root) / "agentops" / POSITION, retries=0)
        at = kept["events"]
        held = {str(key): [int(n) for n in rows] for key, rows in (kept.get("held") or {}).items()}
        return (at, held) if type(at) is int and at >= 0 else (None, {})
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None, {}


def repaired(root: Path, held: dict[str, list[int]]) -> list[str]:
    return [key for key in held if not taskreview._quarantined_op(Path(root), key)]


def behind(store) -> bool:
    root = store.view_store.data_root
    at, held = position(root)
    return at is not None and (at < len(store._state.events) or bool(repaired(root, held)))


# -- from an event to a step ---------------------------------------------------------

def place_fields(store, seat: c.Participation) -> dict[str, str]:
    """Where they work, and what the launch asked them to run on."""
    place = store.find(c.Workspace, seat.workspace_id) if seat.workspace_id else None
    item = next((row for row in store.all(c.Item) if row.participation_id == seat.id), None)
    asked = item.parameters if item else {}
    return {**({"worktree": place.directory, "branch": (place.ref or "").removeprefix("refs/heads/")} if place else {}),
            **{field: str(asked[key]) for field, key in (("model", "model"), ("effort", "reasoning")) if asked.get(key)}}


def holder(store, request: c.Request) -> c.Participation | None:
    job = store.find(c.Assignment, request.assignment_id)
    return store.find(c.Participation, job.participation_id) if job else None


def moved(store, request: c.Request, **fields: str) -> list[taskteam.Change]:
    """The author of the commit, after this event."""
    seat = holder(store, request)
    return [taskteam.Change(seat.agent_id, store.get(c.Hub, seat.hub_id).name, {"role": "working", **fields})] if seat else []


def assignment_step(store, job: c.Assignment, version: int) -> dict | None:
    seat = store.get(c.Participation, job.participation_id)
    slot = store.get(c.Hub, seat.hub_id).name
    before = store.find(c.Assignment, job.id, version - 1) if version > 1 else None
    if job.status in c.ENDED:
        if before and before.status in c.ENDED:
            return None
        return {"people": [taskteam.Change(seat.agent_id, slot, {"active": "", "substage": ""})]}
    if job.go_at and not (before and before.go_at):
        return {"people": [taskteam.Change(seat.agent_id, slot, {"role": "working", "substage": "working",
                                                                 "critic_round": "", **place_fields(store, seat)})],
                "ball": "agent", "resumes": True}
    if before is None:
        return {"people": [taskteam.Change(seat.agent_id, slot, {"role": "working", "substage": "", **place_fields(store, seat)})]}
    return None


def passed_everywhere(store, work: c.Work) -> bool:
    done = {row.to_hub for row in store.all(c.Request) if row.work_id == work.id and row.revision == work.revision
            and requests.is_review(row) and row.status == "completed" and row.reason == "pass"}
    return all(key in done or store.get(c.Hub, key).purpose == "off" for key in work.required_hubs or [])


def request_step(store, request: c.Request, version: int, work: c.Work) -> dict | None:
    from .team_messages import CHECK

    if not requests.is_review(request):
        return None
    hub, card = store.get(c.Hub, request.to_hub), request.passport or {}
    sha = str(card.get("sha") or getattr(request.revision, "sha", ""))
    before = store.find(c.Request, request.id, version - 1) if version > 1 else None
    bot = hub.purpose == CHECK
    number = request.round or 1
    branch = {"branch": str(card["branch"])} if card.get("branch") else {}
    if before is None:
        first = not any(row.id != request.id and row.work_id == request.work_id and row.revision == request.revision
                        and requests.is_review(row) and created(store, row.id) < created(store, request.id)
                        for row in store.all(c.Request))
        step = {"people": moved(store, request, substage="verifying", sha=sha, **branch), "ball": "ci" if bot else "critic", "sha": sha}
        if first:       # The next place on the line reads the same commit.
            step |= {"kind": "handoff", "headline": f"Submitted for review · {card.get('branch') or 'no branch'} · {sha[:9]}",
                     "body": "\n\n".join(part for part in (request.note or "", fenced(str(card.get("stat") or ""))) if part)}
        return step
    attempts = sorted((row for row in store.all(c.Attempt) if row.request_id == request.id), key=lambda row: row.assigned_at)
    critics = [] if bot else list(dict.fromkeys(row.executor for row in attempts))

    def leave(but: str = "") -> list[taskteam.Change]:
        return [taskteam.Change(one, hub.name, {"active": "", "substage": ""}) for one in critics if one != but]

    if request.status == "assigned" and before.status != "assigned" and critics:
        now = attempts[-1].executor     # Who read it before and was replaced leaves.
        return {"people": [*leave(now), taskteam.Change(now, hub.name, {"role": "reviewing", "substage": "verifying", "sha": sha,
                                                                       "active": "yes", "critic_round": str(number)})]}
    if request.status == "queued" and before.status == "assigned" and critics:
        return {"people": leave()}
    if request.status == before.status or request.status not in ("completed", "escalated", "cancelled", "replaced"):
        return None
    left = leave()
    if before.status == "escalated":
        return {"people": moved(store, request, substage="working"), "ball": "agent", "resumes": True,
                "headline": request.reason or "The coordinator decided"} if work.status == "open" else None
    if request.status == "replaced":
        return {"people": left} if left else None
    if request.status == "cancelled":
        return {"people": [*left, *moved(store, request, substage="working")], "ball": "agent"} if work.status == "open" else {"people": left}
    last = next((row for row in reversed(attempts) if row.outcome in ("pass", "changes")), None)
    said = [] if last is None else last.findings if last.evidence in last.findings[:1] else [last.evidence or "", *last.findings]
    words = "\n".join(line for line in said if line)
    if request.status == "completed" and request.reason == "pass":
        end = passed_everywhere(store, work)
        return {"people": [*left, *(moved(store, request, substage="integrating") if end else [])],
                "ball": "coordinator" if end else "", "kind": "critic_round", "headline": f"R{number} passed by {hub.name}", "body": words}
    back = moved(store, request, substage="working", critic_round=str(number))
    return {"people": [*left, *back], "ball": "agent", "kind": "critic_round",
            "headline": f"R{number} changes from {hub.name}", "body": words, "escalates": request.status == "escalated"}


def work_step(store, work: c.Work, reason: str) -> dict | None:
    """A commit with no check and no critic goes straight to the coordinator."""
    if reason != "submitted" or work.required_hubs or not isinstance(work.revision, c.Code):
        return None
    jobs = [job for job in store.all(c.Assignment) if job.work_id == work.id and job.status not in c.ENDED]
    people = []
    for job in jobs:
        seat = store.get(c.Participation, job.participation_id)
        people.append(taskteam.Change(seat.agent_id, store.get(c.Hub, seat.hub_id).name,
                                      {"role": "working", "substage": "integrating", "sha": work.revision.sha}))
    return {"people": people, "ball": "coordinator", "kind": "handoff", "sha": work.revision.sha,
            "headline": f"Handed to the coordinator · {work.revision.sha[:9]}"}


def created(store, key: str) -> tuple[str, str]:
    times = store.transitions(key)
    return (times[0][0], key) if times else ("", key)


def fenced(stat: str) -> str:
    return f"```\n{stat.strip()}\n```" if stat.strip() else ""


def step_of(store, event: c.Event) -> Step | None:
    fields: dict | None = None
    kind = event.object_id.partition("_")[0] + "_"
    if kind == c.PREFIXES[c.Assignment]:
        job = store.get(c.Assignment, event.object_id, event.version)
        work, fields = store.get(c.Work, job.work_id), assignment_step(store, job, event.version)
    elif kind == c.PREFIXES[c.Request]:
        request = store.get(c.Request, event.object_id, event.version)
        work = store.get(c.Work, request.work_id)
        fields = request_step(store, request, event.version, work) if work.task_id else None
    elif kind == c.PREFIXES[c.Work]:
        work = store.get(c.Work, event.object_id, event.version)
        fields = work_step(store, work, event.reason)
    else:
        return None
    if not fields or not work.task_id or not (fields.get("people") or fields.get("headline")):
        return None
    key = hashlib.sha256(f"{event.id}:{work.task_id}".encode()).hexdigest()[:20]
    return Step(work.task_id, work.project, key, event.actor, **fields)


# -- onto the card -------------------------------------------------------------------

def catch_up(view) -> None:
    """Every step the cards still miss. Never raises: the team's work does not depend on a card."""
    if not _passing.acquire(blocking=False):
        return      # Another pass is on it and reads the same events.
    try:
        while _pass(view):
            pass
    except (HTTPException, OSError, FileSafetyError, csvio.DamagedFile) as exc:
        log.warning("The task cards wait for the next pass: %s", type(exc).__name__)
    except Exception:  # noqa: BLE001 — the command this follows is committed and must answer so
        log.exception("The task cards wait for the next pass")
    finally:
        _passing.release()


def _pass(view) -> bool:
    """One stretch of events. Whether there is another."""
    root = view.data_root
    at, held = position(root)
    if at is None or not Store.exists(root):
        return False
    with Store.open(root, "operator", view) as store:
        every = len(store._state.events)
        ready = sorted(n for key in repaired(root, held) for n in held[key])
        events = [*(event for n in ready for event in store.events(n - 1)[:1]), *store.events(at)[:AT_ONCE]]
        steps = []
        for event in events:
            try:
                steps.append((event.cursor, step_of(store, event)))
            except (HTTPException, KeyError, ValueError, AttributeError) as exc:
                log.warning("An event gives no step for its card: %s", type(exc).__name__)
                steps.append((event.cursor, None))
    if at > every:      # A journal from before, restored under a newer position.
        _keep(root, every, {})
        return False
    done, owed = at, {key: list(rows) for key, rows in held.items()}
    try:
        for cursor, step in steps:
            if step is not None and taskreview._quarantined_op(root, step.task_id):
                # Its card is damaged. The others go on, and this one gets its steps in order once it is repaired.
                if cursor not in owed.setdefault(step.task_id, []):
                    owed[step.task_id].append(cursor)
            elif step is not None:
                apply(view, step)
            if cursor <= at:
                owed = {key: left for key, rows in owed.items()
                        if (left := [n for n in rows if n != cursor or step is not None and key == step.task_id
                                     and taskreview._quarantined_op(root, key)])}
            done = max(done, cursor)
    finally:
        if (done, owed) != (at, held):
            _keep(root, done, owed)
    return done < every


def _keep(root, at: int, held: dict[str, list[int]]) -> None:
    atomic_write_json(Path(root) / "agentops" / POSITION, {"events": at, **({"held": held} if held else {})})


def apply(view, step: Step) -> None:
    """Write one step. A card that is closed, gone or the operator's to think through takes none."""
    row = csvio.read_task_row(view.data_root, step.task_id)
    if row is None or step.project not in (row.get("project"), *project_codes(row.get("projects"))):
        return
    try:
        taskstep.record(view, step.task_id, "op_ao_" + step.key, people=step.people, ball=step.ball, sha=step.sha,
                        kind=step.kind, headline=step.headline, body=step.body, actor=step.actor,
                        resumes=step.resumes, escalates=step.escalates)
    except taskreview.TaskOpIntegrityError:
        log.warning("A step of %s does not match what its card holds", step.task_id)
    except HTTPException as exc:
        if exc.status_code >= 500:
            raise
        log.info("%s takes no step of its team: %s", step.task_id, exc.status_code)


def context(view, task_id: str | None) -> str:
    """What a successor needs of the task at once. The rest is one task_read away."""
    if not task_id:
        return ""
    lines = [f'Task {task_id}. Read it whole with task_read {{id: "{task_id}"}}.']
    try:
        rows = [row for row in csvio.read_rows(view.data_root / taskreview.TASK_ENTRIES_CSV) if row.get("task_id") == task_id]
    except (OSError, ValueError):
        return lines[0]
    for entry in taskreview._fold_task_entries(rows)[-5:]:
        if entry["headline"]:
            lines.append(f"- {entry['at'][:16]} {entry['headline'][:200]}")
    return "\n".join(lines)
