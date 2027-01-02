"""A place held by a program: a command that checks a submitted commit before a critic reads it.

It runs in a folder of its own that holds exactly the submitted commit, as a list of arguments without a shell,
and is stopped after its time. What the author does meanwhile cannot reach it. An exit code of 0 passes.
Anything else sends the end of its output back as changes."""
import json
import logging
import os
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from .. import memberships, msgledger
from ..conpty import kill_tree
from . import contract as c, pool, team_messages, workspace
from .store import Store

log = logging.getLogger("sp.agentops")
ACTOR = msgledger.TEAM_SENDER
OUTPUT_LIMIT = 4000
DEFAULT_TIMEOUT_S, LONGEST_S = 600, 3600
POLL_S = 0.1

class Run:
    """One command that runs in this process."""
    def __init__(self, hub: str) -> None:
        self.hub, self.stop = hub, threading.Event()
        self.thread: threading.Thread | None = None


#: By attempt. One that is open in the journal and not here was cut by a restart.
_running: dict[str, Run] = {}
_lock = threading.Lock()


def waiting(store) -> bool:
    bots = {hub.id for hub in store.all(c.Hub) if hub.purpose == team_messages.CHECK}
    return any(over(store, key) for key in tuple(_running)) or bool(bots) and any(
        request.to_hub in bots and (request.status == "queued" or cut(store, request)) for request in store.all(c.Request))


def over(store, key: str) -> bool:
    attempt = store.find(c.Attempt, key)
    return attempt is not None and attempt.status == "closed"


def cut(store, request: c.Request) -> c.Attempt | None:
    attempt = pool.active(store, request) if request.status == "assigned" else None
    return attempt if attempt and attempt.id not in _running else None


def direct(job, *, expected_root=None):
    """The gate where no server is: a test."""
    job(expected_root)


def tick(view, write_gate=None) -> None:
    """Called by the message tick when a commit waits. A program checks one commit at a time: a command whose
    commit was replaced is stopped first. ``write_gate``: the server's turn for background writes, so that none
    lands in a data folder that is being restored."""
    from .mode import team_enabled

    root = view.data_root
    with _lock, memberships.locked(root), Store.open(root, "operator", view, write=True) as store:
        if not team_enabled(root):
            return
        for key, one in _running.items():
            if over(store, key):
                one.stop.set()
        started = list(take(store, {one.hub for one in _running.values()}))
        _running.update({attempt: Run(hub) for hub, attempt, *_ in started})
    for _, attempt, *job in started:
        one = _running[attempt]
        one.thread = threading.Thread(target=run, args=(view, write_gate or direct, attempt, one, *job),
                                      name="sp-check-bot", daemon=True)
        one.thread.start()


def take(store, busy: set[str]):
    """Claim the next commit for each program that is free."""
    for hub in store.all(c.Hub):
        if (hub.purpose != team_messages.CHECK or not hub.argv or hub.id in busy
                or store.get(c.Team, hub.team_id).status != "active"):
            continue
        for request in pool.in_order(store):
            if request.to_hub == hub.id and (attempt := cut(store, request)):
                end_leftover(attempt)
                pool.close(store, attempt, "lost", outcome="lost")
                store.edit(request, "lost", status="queued")
        request = next((row for row in pool.in_order(store) if row.to_hub == hub.id and row.status == "queued"
                        and store.get(c.Work, row.work_id).status == "open"), None)
        job = request and store.find(c.Assignment, request.assignment_id)
        seat = job and store.find(c.Participation, job.participation_id)
        if not request or not seat:
            continue
        place = store.find(c.Workspace, seat.workspace_id) if seat.workspace_id else None
        folder = place.directory if place else str(team_messages.project_folder(store, request) or "")
        number = pool.next_round(store, request)
        store.edit(request, "assigned", round=number, status="assigned", reason=None)
        attempt = store.add(c.Attempt, "check", request_id=request.id, executor=ACTOR, round=number,
                            revision=request.revision, assigned_at=c.timestamp(), status="started")
        yield (hub.id, attempt.id, tuple(hub.argv), folder, str((request.passport or {}).get("sha") or ""),
               hub.timeout_s or DEFAULT_TIMEOUT_S)


def end_leftover(attempt: c.Attempt) -> None:
    """A command may outlive the server that started it. It is known by its number and its start together."""
    import psutil
    try:
        known = json.loads(attempt.evidence or "{}")
        if known and psutil.Process(known["pid"]).create_time() == known["began"]:
            end(known["pid"])
    except (psutil.Error, ValueError, KeyError, TypeError):
        pass


def end(pid: int) -> None:
    """The command, what it started, and what left it but stayed in its group."""
    kill_tree(pid)
    if os.name != "nt":
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            pass


def run(view, write_gate, attempt: str, one: Run, argv: tuple[str, ...], folder: str, sha: str, timeout: int) -> None:
    try:
        outcome, words, stuck = execute(argv, folder, sha, timeout, one.stop, lambda pid: write_gate(
            lambda _: remember(view, attempt, pid), expected_root=view.data_root))
        if not one.stop.is_set():
            write_gate(lambda _: finish(view, attempt, outcome, words, stuck), expected_root=view.data_root)
    except Exception:  # noqa: BLE001 — the tick finds the attempt again and repeats the check
        log.warning("A check of %s was not recorded", attempt, exc_info=True)
    finally:
        with _lock:
            _running.pop(attempt, None)


def remember(view, key: str, pid: int) -> None:
    import psutil
    try:
        mark = json.dumps({"pid": pid, "began": psutil.Process(pid).create_time()})
    except psutil.Error:
        return      # It has ended already.
    with memberships.locked(view.data_root), Store.open(view.data_root, "operator", view, write=True) as store:
        attempt = store.get(c.Attempt, key)
        if attempt.status != "closed":
            store.edit(attempt, "process", evidence=mark)


def snapshot(folder: str, sha: str, into: Path) -> Path:
    """The submitted commit in a repository of its own, and the author's folder in it. It borrows the objects and
    leaves nothing in the author's: no branch, no worktree record."""
    top = workspace.git(Path(folder), "rev-parse", "--show-toplevel")
    inside = workspace.git(Path(folder), "rev-parse", "--show-prefix")
    workspace.git(Path(top), "clone", "--quiet", "--shared", "--no-checkout", "--", top, str(into))
    workspace.git(into, "checkout", "--quiet", "--detach", sha)
    if workspace.git(into, "rev-parse", "HEAD") != sha:
        raise OSError("Another commit was checked out")
    if not (into / inside).is_dir():
        raise OSError("The author's folder is not in the commit")
    return into / inside


def execute(argv, folder: str, sha: str, timeout: int, stop: threading.Event, began) -> tuple[str, str, bool]:
    """``(outcome, words, stuck)``. ``stuck``: the command itself is at fault, so the coordinator is asked."""
    with tempfile.TemporaryDirectory(prefix="sp-check-", ignore_cleanup_errors=True) as room:
        try:
            place = snapshot(folder, sha, Path(room) / "commit")
        except (OSError, subprocess.SubprocessError):
            return "changes", "The submitted commit cannot be read from the author's copy.", True
        return command(argv, place, timeout, stop, began)


def command(argv, place: Path, timeout: int, stop: threading.Event, began) -> tuple[str, str, bool]:
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    with tempfile.TemporaryFile() as output:
        try:
            with subprocess.Popen(list(argv), cwd=place, env=env, stdin=subprocess.DEVNULL, stdout=output,
                                  stderr=subprocess.STDOUT, start_new_session=os.name != "nt") as process:
                try:
                    began(process.pid)
                    until = time.monotonic() + timeout
                    while process.poll() is None and not stop.is_set() and time.monotonic() < until:
                        stop.wait(POLL_S)
                    code = process.poll()
                finally:
                    if process.poll() is None:      # Once it has ended, its number may be another program's.
                        end(process.pid)
        except OSError as exc:
            return "changes", f"{argv[0]} did not start: {exc.strerror or type(exc).__name__}", True
        words = tail(output)
    if code is None:
        return "changes", f"{argv[0]}: stopped after {timeout} s.\n{words}", True
    return ("changes", f"{argv[0]}: exit code {code}\n{words}", False) if code else ("pass", f"{argv[0]}: passed", False)


def tail(output) -> str:
    size = output.seek(0, os.SEEK_END)
    output.seek(max(0, size - OUTPUT_LIMIT))
    return output.read().decode("utf-8", "replace").replace("\0", "").strip()


def finish(view, key: str, outcome: str, words: str, stuck: bool) -> None:
    from .delivery import flush

    root = view.data_root
    with memberships.locked(root), Store.open(root, "operator", view, write=True) as store:
        attempt = store.get(c.Attempt, key)
        request = store.get(c.Request, attempt.request_id)
        if attempt.status == "closed" or request.status != "assigned":
            return      # A newer commit took its place meanwhile.
        lines = [line for line in words.splitlines() if line.strip()]
        pool.close(store, attempt, "result", outcome=outcome, evidence=lines[0], findings=lines if outcome == "changes" else [])
        limit = request.rules.max_rounds
        over = outcome == "changes" and (stuck or limit is not None and attempt.round >= limit)
        request = store.edit(request, "result", status="escalated" if over else "completed",
                             reason="Round limit reached" if over else outcome)
        if outcome == "pass":
            team_messages.forward(store, request)
        pool.dispatch(store, store.get(c.Work, request.work_id).project)
    flush(view, None)
