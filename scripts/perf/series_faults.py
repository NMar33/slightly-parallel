"""Failures for the store and processes series (tk_f6cf2e16): the series' failures.

Each fault is injected into a scratch server on an invented data root, never
the live one; then the server is started again, the time until it answers
/api/health is measured, every acknowledged turn is looked for, and the
driver's comparer is asked whether the catalogue equals one built from
scratch.

    run_fault(name, ctx, rng) -> {"fault", "recover_s", "lost", "compare", "ok", "detail"}

``ctx`` is the driver's (scripts/perf/series_ctx.py): ``data_root``,
``start_server()`` (waits for /api/health), ``stop_server(server, kill=False)``
(kill: SIGKILL / TerminateProcess), ``hook(payload, kill_after)`` (the real
capture hook), ``acked()`` ([(chat folder, sha256 of the turn's prompt)]) and
``compare()`` (a dict with "equal"). ``LocalCtx`` below is a stand-in on the
fixture root, for this module's own tests and for a run by hand.

The faults:

- server-kill-build: turns written through the hook, then the server killed
  while it rebuilds its catalogue from them.
- server-kill-append: tasks appended through the API, the server killed
  between appends.
- server-kill-swap: one task rewritten again and again (a whole-file replace),
  the server killed during the rewrites.
- hook-kill: the capture hook killed at a random moment of its write.
- torn-chat: a chat.md cut in the middle of its last line while the server is
  down.
- torn-csv: tasks.csv cut in the middle of its last row while the server is
  down.
- stale-tmp: temporary files of every writer left beside their targets while
  the server is down.
- catalogue-kill-write / -rename / -pointer / -cleanup: the server killed at
  that step of writing a catalogue version on disk (series_app.py's kill
  points); after the restart the catalogue equals a cold build, whether the
  start loaded a version or built.
- catalogue-restart: a clean stop (it writes the newest version) and a
  start that loads it when nothing moved.
- catalogue-open-reader: a version's Parquet file held open by another
  process while the server writes newer versions and cleans the old ones
  (Windows: the delete fails and is retried later; the server goes on).

What a cut file loses is by design: its torn tail is not counted as lost,
everything before it is. A killed process is not a power cut: the system
still writes what it was given. macOS and Windows: the same (a kill is
TerminateProcess there); no fault here needs Linux-only tools.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import random
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
HOOK = ROOT / "scripts" / "hooks" / "claude-code-capture.py"
PROJECT = "alpha-labs"
HEALTH_WAIT_S = 120
KILL_DELAY_MAX_S = 2.0          # the latest a server kill comes after its trigger
HOOK_KILL_MAX_S = 0.25          # the latest a hook kill comes after its start
ACKED_MIN_COUNT = 3             # acknowledged writes before a server kill
REQUEST_TIMEOUT_S = 30          # one API call of a fault
WRITES_WAIT_S = 60              # the longest wait for the first acknowledged writes
POLL_S = 0.05                   # how often the wait looks
PROCESS_WAIT_S = 60             # a process ending (hook, server, writer thread)
HEALTH_POLL_S = 0.25
HEALTH_REQUEST_TIMEOUT_S = 2
CHECK_TIMEOUT_S = 60            # the data check of the stand-in comparer
BUILD_TURNS_COUNT = 4           # turns written before a kill during the rebuild they start
HOOK_TURNS_COUNT = 6            # turns of the hook-kill fault, every other one killed
STALE_CHATS_MAX = 3             # chat folders given a stray temp file
WRITERS_COUNT = 2               # threads writing while the server is killed
DOWN_TURNS_COUNT = 4            # turns written while the server sleeps or is down
SECOND_SERVER_WAIT_S = 60       # the longest a second server may take to refuse
CLOCK_BACK_S = 86400            # how far back a moved clock sets the files
MEMORY_CAP_MB = 400             # the server's memory under the memory-cap fault
CATALOGUE_KILL_WAIT_S = 60      # the longest a catalogue kill point may take to be reached
CATALOGUE_ROUND_S = 3.0         # a turn, then this long for a version to be written
CATALOGUE_VERSIONS = 3          # versions written while a reader holds an old one


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# -- what was acknowledged, and is it there ---------------------------------------

def missing_turns(data_root: Path, acked: list[tuple], spared: set[tuple] | frozenset[tuple] = frozenset()) -> list[tuple]:
    """The acknowledged turns not found in their chat's chat.md. Each is
    (chat folder, sha256 of the prompt as it went into UserPromptSubmit) and,
    from the driver's generator, a third field: a marker the prompt carries,
    looked for in the file when the parsed prompt's whitespace differs.
    ``spared``: turns a torn-file fault cut on purpose."""
    sys.path.insert(0, str(BACKEND))
    from backend.sessions import parse_turns

    seen: dict[str, tuple[set[str], str]] = {}
    missing = []
    for item in acked:
        folder, sha = item[0], item[1]
        marker = item[2] if len(item) > 2 else ""
        if (folder, sha) in spared:
            continue
        if folder not in seen:
            chat = Path(folder) / "chat.md"
            if not chat.is_absolute():
                chat = data_root / chat
            try:
                prompts = {_sha(t.user_summary) for t in parse_turns(chat)}
                body = chat.read_text(encoding="utf-8", errors="replace")
            except OSError:
                prompts, body = set(), ""
            seen[folder] = (prompts, body)
        prompts, body = seen[folder]
        if sha not in prompts and not (marker and marker in body):
            missing.append((folder, sha))
    return missing


def _titles(data_root: Path) -> set[str]:
    try:
        with open(data_root / "tasks.csv", encoding="utf-8", newline="") as fh:
            return {str(r.get("title")) for r in csv.DictReader(fh)}
    except FileNotFoundError:
        return set()


# -- the faults -----------------------------------------------------------------------

@dataclass
class _Run:
    ctx: Any
    rng: random.Random
    server: Any = None
    detail: dict[str, Any] = field(default_factory=dict)
    spared: set[tuple[str, str]] = field(default_factory=set)
    tasks: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)   # the server refused a write of the fault
    turns: list[tuple[str, str]] = field(default_factory=list)   # (session, prompt) this fault wrote


def _operator_cookie(server: Any, data_root: Path) -> str:
    """The operator's cookie for this scratch server: the server's own
    (LocalCtx keeps it from /api/health), else built from the token the
    server keeps in its data root, read again after every restart."""
    if getattr(server, "cookie", ""):
        return server.cookie
    port = urllib.parse.urlsplit(server.url).port
    try:
        token = (data_root / "operator.token").read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return f"sp_operator_{port}={token}"


def _post(server: Any, path: str, body: dict, data_root: Path, timeout: float = REQUEST_TIMEOUT_S) -> dict:
    req = urllib.request.Request(server.url + path, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json",
                                          "Cookie": _operator_cookie(server, data_root),
                                          "Origin": server.url, "Sec-Fetch-Site": "same-origin"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _kill_while(run: _Run, work: Callable[[threading.Event], None]) -> None:
    """Run ``work`` in two threads against the live server; kill the server
    after it acknowledged a few writes, at a random moment."""
    stop = threading.Event()
    threads = [threading.Thread(target=work, args=(stop,), daemon=True) for _ in range(WRITERS_COUNT)]
    start = len(run.tasks)
    for t in threads:
        t.start()
    deadline = time.monotonic() + WRITES_WAIT_S
    while len(run.tasks) - start < ACKED_MIN_COUNT and time.monotonic() < deadline:
        time.sleep(POLL_S)
    delay = run.rng.uniform(0.1, KILL_DELAY_MAX_S)
    time.sleep(delay)
    run.ctx.stop_server(run.server, kill=True)
    stop.set()
    for t in threads:
        t.join(PROCESS_WAIT_S)
    run.detail.update(killed_after_s=round(delay, 3), acked=len(run.tasks) - start)
    if len(run.tasks) - start < ACKED_MIN_COUNT:
        run.errors.append(f"only {len(run.tasks) - start} writes acknowledged before the kill: nothing was tested")


def _server_kill_append(run: _Run) -> None:
    def write(stop: threading.Event) -> None:
        n = 0
        while not stop.is_set():
            title = f"series append {threading.get_ident() % 1000}-{n}-{run.rng.random():.6f}"
            try:
                created = _post(run.server, "/api/tasks", {"project": PROJECT, "title": title, "status": "todo",
                                                           "actor": "operator"}, run.ctx.data_root)
                run.tasks.append(title)
                _ack(run, "task", created)
            except urllib.error.HTTPError as exc:
                run.errors.append(f"{exc.code} {exc.reason}")   # the server answered: refused, not gone
                return
            except OSError:
                return
            n += 1
    _kill_while(run, write)


def _ack(run: _Run, kind: str, answer: dict) -> None:
    """Tell the driver about a write the server acknowledged (its second
    check: every acknowledged write is visible), when its context listens."""
    ident = answer.get("metadata", {}).get("id") or answer.get("id")
    if ident and hasattr(run.ctx, "ack"):
        run.ctx.ack(kind, ident)


def _server_kill_swap(run: _Run) -> None:
    created = _post(run.server, "/api/tasks", {"project": PROJECT, "title": "series swap", "status": "todo",
                                               "actor": "operator"}, run.ctx.data_root)
    task_id = created.get("metadata", {}).get("id") or created.get("id")
    run.tasks.append("series swap")
    _ack(run, "task", created)
    run.detail["task"] = task_id

    def rewrite(stop: threading.Event) -> None:
        n = 0
        while not stop.is_set():
            try:
                _post(run.server, f"/api/tasks/{task_id}/update", {"description": f"rewrite {n}", "actor": "operator"},
                      run.ctx.data_root)
                run.tasks.append("series swap")
            except urllib.error.HTTPError as exc:
                run.errors.append(f"{exc.code} {exc.reason}")
                return
            except OSError:
                return
            n += 1
    _kill_while(run, rewrite)


def _server_kill_build(run: _Run) -> None:
    session = f"5e{run.rng.getrandbits(24):06x}-0000-4000-8000-000000000000"
    folder = run.ctx.data_root.parent / "work"
    folder.mkdir(exist_ok=True)
    written = 0
    for n in range(BUILD_TURNS_COUNT):
        prompt = f"series build turn {n} {run.rng.random():.6f}"
        if run.ctx.hook({"hook_event_name": "UserPromptSubmit", "session_id": session, "cwd": str(folder),
                         "prompt": prompt}, None):
            written += 1
            run.ctx.hook({"hook_event_name": "Stop", "session_id": session, "cwd": str(folder),
                          "last_assistant_message": f"answer {n}"}, None)
    delay = run.rng.uniform(0.0, KILL_DELAY_MAX_S)
    time.sleep(delay)          # the hook signal starts a rebuild; it runs now
    run.ctx.stop_server(run.server, kill=True)
    run.detail.update(turns=written, killed_after_s=round(delay, 3))


def _hook_kill(run: _Run) -> None:
    session = f"5f{run.rng.getrandbits(24):06x}-0000-4000-8000-000000000000"
    folder = run.ctx.data_root.parent / "work"
    folder.mkdir(exist_ok=True)
    kills = []
    for n in range(HOOK_TURNS_COUNT):
        kill = run.rng.uniform(0.0, HOOK_KILL_MAX_S) if n % 2 == 1 else None
        run.ctx.hook({"hook_event_name": "UserPromptSubmit", "session_id": session, "cwd": str(folder),
                      "prompt": f"series hook turn {n}"}, kill)
        if kill is None:
            run.ctx.hook({"hook_event_name": "Stop", "session_id": session, "cwd": str(folder),
                          "last_assistant_message": f"answer {n}"}, None)
        else:
            kills.append(round(kill, 3))
    run.detail["killed_after_s"] = kills
    run.ctx.stop_server(run.server)


def _chat_files(data_root: Path) -> list[Path]:
    """Every chat.md under the root, through chatstore (the one place chat
    paths are built)."""
    sys.path.insert(0, str(BACKEND))
    from backend import chatstore
    return [folder / "chat.md" for _p, _a, folder in chatstore.iter_chats(data_root, has="chat.md")]


def _cut_tail(path: Path, rng: random.Random) -> int:
    """Cut a file in the middle of its last line; the bytes removed."""
    data = path.read_bytes()
    body = data.rstrip(b"\n")
    last = body.rfind(b"\n") + 1
    if len(body) - last < 2:
        return 0
    cut = rng.randint(last + 1, len(body) - 1)
    path.write_bytes(data[:cut])
    return len(data) - cut


def _torn_chat(run: _Run) -> None:
    run.ctx.stop_server(run.server)
    chats = sorted(_chat_files(run.ctx.data_root), key=lambda p: p.stat().st_size)
    if not chats:
        run.detail["skipped"] = "no chat.md"
        return
    chat = run.rng.choice(chats[-10:])
    removed = _cut_tail(chat, run.rng)
    after = chat.read_text(encoding="utf-8", errors="replace")
    # A turn whose prompt the cut reached is lost by design.
    # A turn whose prompt the cut reached is lost by design: no longer found
    # in what is left of the file.
    sys.path.insert(0, str(BACKEND))
    from backend.sessions import parse_turns
    kept = {_sha(t.user_summary) for t in parse_turns(chat)}
    for item in run.ctx.acked():
        folder, sha = item[0], item[1]
        marker = item[2] if len(item) > 2 else ""
        if Path(folder).resolve() == chat.parent.resolve() and sha not in kept and not (marker and marker in after):
            run.spared.add((folder, sha))
    run.detail.update(file=str(chat.relative_to(run.ctx.data_root)), bytes_cut=removed)


def _torn_csv(run: _Run) -> None:
    run.ctx.stop_server(run.server)
    path = run.ctx.data_root / "tasks.csv"
    if not path.exists():
        run.detail["skipped"] = "no tasks.csv"
        return
    rows = path.read_text(encoding="utf-8").rstrip("\n").splitlines()
    torn_id = rows[-1].split(",", 1)[0] if len(rows) > 1 else ""
    run.detail.update(file="tasks.csv", bytes_cut=_cut_tail(path, run.rng))
    if torn_id:
        # The row cut on purpose: lost by design, as a torn turn is.
        run.spared.add(("task", torn_id))
        run.detail["task"] = torn_id


_STALE = (
    ("tasks.csv", ".tasks.csv.{n}.tmp"),
    ("messages.csv", ".messages-{n}.tmp"),
    ("notes.csv", "notes.csv.tmp"),
)


def _stale_tmp(run: _Run) -> None:
    run.ctx.stop_server(run.server)
    left = []
    for _target, name in _STALE:
        p = run.ctx.data_root / name.format(n=run.rng.getrandbits(16))
        p.write_text("half a file, never renamed\n", encoding="utf-8")
        left.append(p.name)
    for chat in _chat_files(run.ctx.data_root)[:STALE_CHATS_MAX]:
        p = chat.with_name(f".chat.md.{run.rng.getrandbits(16)}.tmp")
        p.write_text("## a turn that never landed\n", encoding="utf-8")
        left.append(str(p.relative_to(run.ctx.data_root)))
    run.detail["left"] = left


# -- the second slice: sleep, hooks with no server, a second server, a clock
# moved back, a memory cap (a full disk needs a mount: see FULL_DISK) ------------

def _write_turns(run: _Run, label: str, count: int = DOWN_TURNS_COUNT) -> int:
    """Turns through the real hook, remembered to be looked for after the
    restart; the hook needs no server to write them."""
    session = f"5b{run.rng.getrandbits(24):06x}-0000-4000-8000-000000000000"
    folder = run.ctx.data_root.parent / "work"
    folder.mkdir(exist_ok=True)
    written = 0
    for n in range(count):
        prompt = f"series {label} turn {n} {run.rng.random():.6f}"
        if run.ctx.hook({"hook_event_name": "UserPromptSubmit", "session_id": session, "cwd": str(folder),
                         "prompt": prompt}, None):
            run.turns.append((session, prompt))
            written += 1
            run.ctx.hook({"hook_event_name": "Stop", "session_id": session, "cwd": str(folder),
                          "last_assistant_message": f"answer {n}"}, None)
    return written


def _wait_health(url: str, limit_s: float = HEALTH_WAIT_S) -> float | None:
    """Seconds until /api/health answers, or None."""
    started = time.monotonic()
    while time.monotonic() - started < limit_s:
        try:
            req = urllib.request.Request(url + "/api/health", headers={"Sec-Fetch-Site": "same-origin"})
            with urllib.request.urlopen(req, timeout=HEALTH_REQUEST_TIMEOUT_S):
                return time.monotonic() - started
        except OSError:
            time.sleep(HEALTH_POLL_S)
    return None


def _sleep(seconds: float) -> Callable[[_Run], None]:
    """The laptop sleeps: the server stopped (SIGSTOP) while the hook writes,
    then woken (SIGCONT). POSIX only."""
    def fault(run: _Run) -> None:
        if not hasattr(signal, "SIGSTOP"):
            run.detail["skipped"] = "no SIGSTOP on this system"
            run.ctx.stop_server(run.server)
            return
        os.kill(run.server.proc.pid, signal.SIGSTOP)
        started = time.monotonic()
        try:
            run.detail["turns"] = _write_turns(run, f"sleep {int(seconds)}")
            time.sleep(max(0.0, seconds - (time.monotonic() - started)))
        finally:
            os.kill(run.server.proc.pid, signal.SIGCONT)
        woke = _wait_health(run.server.url)
        run.detail.update(slept_s=round(time.monotonic() - started, 1),
                          health_after_wake_s=None if woke is None else round(woke, 3))
        if woke is None:
            run.errors.append("no answer from /api/health after the wake")
        run.ctx.stop_server(run.server)
    return fault


def _hooks_while_down(run: _Run) -> None:
    run.ctx.stop_server(run.server)
    run.detail["turns"] = _write_turns(run, "down")


def _root_files(data_root: Path) -> dict[str, tuple[int, int]]:
    out = {}
    for p in data_root.rglob("*"):
        try:
            if p.is_file():
                st = p.stat()
                out[str(p.relative_to(data_root))] = (st.st_size, st.st_mtime_ns)
        except OSError:
            continue
    return out


def _two_servers(run: _Run) -> None:
    """A second server on the same root must refuse and write nothing; the
    first goes on taking writes."""
    root = run.ctx.data_root
    work = root.parent / "second-server"
    work.mkdir(exist_ok=True)
    before = _root_files(root)
    env = {**os.environ, "SP_DATA_ROOT": str(root), "SP_PORT": str(_free_port()), "SP_SANDBOX": "1",
           "SP_EXAMPLES": "0", "SP_LOG_DIR": str(work / "logs"), "SP_BACKUP_ROOT": str(work / "backups")}
    with open(work / "server.log", "w", encoding="utf-8") as log_file:
        proc = subprocess.Popen([sys.executable, "-m", "backend.server"], cwd=BACKEND, env=env,
                                stdout=log_file, stderr=subprocess.STDOUT)
        started = time.monotonic()
        try:
            code = proc.wait(SECOND_SERVER_WAIT_S)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            code = None
    said = (work / "server.log").read_text(encoding="utf-8", errors="replace")
    after = _root_files(root)
    changed = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
    run.detail.update(second_exit=code, second_refused_s=round(time.monotonic() - started, 3),
                      root_files_changed=changed[:10])
    if code is None:
        run.errors.append("the second server did not stop: it runs on the same root")
    elif "another Slightly Parallel server is using the data folder" not in said:
        run.errors.append(f"the second server stopped ({code}) without saying the folder is taken")
    if changed:
        run.errors.append(f"the second server changed {len(changed)} file(s) of the root")
    # The first goes on.
    try:
        created = _post(run.server, "/api/tasks", {"project": PROJECT, "title": f"after a second server {run.rng.random():.6f}",
                                                   "status": "todo", "actor": "operator"}, root)
        run.tasks.append(created.get("metadata", {}).get("title", ""))
        _ack(run, "task", created)
    except OSError as exc:
        run.errors.append(f"the first server refused a write after the second one: {exc}")
    run.ctx.stop_server(run.server)


def _clock_back(run: _Run) -> None:
    """Writes whose files carry a time before the last one the server saw
    (a clock moved back; libfaketime where installed, else the files' times).
    The running server must still show them."""
    run.detail["turns"] = _write_turns(run, "clock back")
    moved = 0
    for session, _prompt in run.turns:
        for chat in _chat_files(run.ctx.data_root):
            if chat.parent.name.startswith("cc-" + session[:8]):
                past = time.time() - CLOCK_BACK_S
                os.utime(chat, (past, past))
                moved += 1
    run.detail["files_moved_back"] = moved
    time.sleep(KILL_DELAY_MAX_S)       # the server's walk and rebuild see the files now
    live = run.ctx.compare()
    run.detail["compare_live"] = live
    if live.get("equal") is False:
        run.errors.append("the running server's catalogue differs after files moved back in time")
    elif live.get("equal") is None:
        # The stand-in context compares nothing: this fault's point (a walk
        # still sees turns whose files carry old times) is not checked here.
        run.detail["not_compared"] = "the context has no comparer: run under the series driver"
    run.ctx.stop_server(run.server)


def _memory_cap(run: _Run) -> None:
    """The server under a memory cap (systemd-run --user --scope -p
    MemoryMax): it answers and takes writes, or the system kills it; either
    way nothing acknowledged is lost after a normal start."""
    systemd_run = shutil.which("systemd-run")
    if not systemd_run or os.name != "posix":
        run.detail["skipped"] = "no systemd-run --user here"
        run.ctx.stop_server(run.server)
        return
    url = run.server.url
    port = urllib.parse.urlsplit(url).port
    run.ctx.stop_server(run.server)
    work = run.ctx.data_root.parent / "memory-cap"
    work.mkdir(exist_ok=True)
    env = {**os.environ, "SP_DATA_ROOT": str(run.ctx.data_root), "SP_PORT": str(port), "SP_SANDBOX": "1",
           "SP_EXAMPLES": "0", "SP_LOG_DIR": str(work / "logs"), "SP_BACKUP_ROOT": str(work / "backups")}
    with open(work / "server.log", "w", encoding="utf-8") as log_file:
        proc = subprocess.Popen([systemd_run, "--user", "--scope", "--quiet", "-p", f"MemoryMax={MEMORY_CAP_MB}M",
                                 "-p", "MemorySwapMax=0", sys.executable, "-m", "backend.server"],
                                cwd=BACKEND, env=env, stdout=log_file, stderr=subprocess.STDOUT)
        health = _wait_health(url)
        run.detail.update(cap_mb=MEMORY_CAP_MB, health_s=None if health is None else round(health, 3))
        if health is not None:
            run.detail["turns"] = _write_turns(run, "memory cap")
            time.sleep(KILL_DELAY_MAX_S)
        alive = proc.poll() is None
        run.detail["outcome"] = "answered" if alive and health is not None else f"exited {proc.returncode}"
        if alive:
            proc.terminate()
            try:
                proc.wait(PROCESS_WAIT_S)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


#: A full disk needs a small filesystem as the data root: a tmpfs or loop
#: mount, which needs root, or an unprivileged user namespace (closed on
#: systems that restrict them, such as Ubuntu's AppArmor default). Not run
#: here; the series reports it as not available.
FULL_DISK = "needs a mount (sudo, or unprivileged user namespaces)"


# -- the catalogue on disk (tk_f6cf2e16, step 2) ----------------------------------

def _get(server: Any, path: str, data_root: Path) -> dict:
    req = urllib.request.Request(server.url + path, headers={"Cookie": _operator_cookie(server, data_root),
                                                              "Sec-Fetch-Site": "same-origin"})
    with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_S) as r:
        return json.loads(r.read())


def _disk(run: _Run) -> dict | None:
    """series_app's read-out of the catalogue on disk, or None (a server
    without it: the stand-in context)."""
    try:
        return _get(run.server, "/series/catalogue/disk", run.ctx.data_root)
    except (OSError, ValueError):
        return None


def _catalogue_kill(at: str) -> Callable[[_Run], None]:
    def fault(run: _Run) -> None:
        if _disk(run) is None:
            run.detail["skipped"] = "this server has no catalogue kill points"
            run.ctx.stop_server(run.server)
            return
        _get(run.server, f"/series/catalogue/kill?at={at}", run.ctx.data_root)
        deadline = time.monotonic() + CATALOGUE_KILL_WAIT_S
        rounds = 0
        while run.server.proc.poll() is None and time.monotonic() < deadline:
            _write_turns(run, f"catalogue {at}", 1)   # a publication, then a version
            rounds += 1
            end = time.monotonic() + CATALOGUE_ROUND_S
            while run.server.proc.poll() is None and time.monotonic() < end:
                time.sleep(POLL_S)
        died = run.server.proc.poll() is not None
        run.detail.update(at=at, rounds=rounds, died=died)
        if not died:
            run.errors.append(f"the kill point «{at}» was not reached in {CATALOGUE_KILL_WAIT_S} s")
            run.ctx.stop_server(run.server, kill=True)
    return fault


def _catalogue_restart(run: _Run) -> None:
    before = _disk(run)
    run.ctx.stop_server(run.server)
    run.server = run.ctx.start_server()
    after = _disk(run)
    run.detail.update(pointed_at_stop=(before or {}).get("pointed"), loaded=(after or {}).get("loaded"),
                      pointed=(after or {}).get("pointed"))
    run.ctx.stop_server(run.server)


def _catalogue_open_reader(run: _Run) -> None:
    disk = _disk(run)
    if disk is None:
        run.detail["skipped"] = "this server has no catalogue read-out"
        run.ctx.stop_server(run.server)
        return
    deadline = time.monotonic() + CATALOGUE_KILL_WAIT_S
    while disk.get("pointed") is None and time.monotonic() < deadline:
        _write_turns(run, "catalogue reader", 1)
        time.sleep(CATALOGUE_ROUND_S)
        disk = _disk(run) or {}
    held_version = disk.get("pointed")
    if held_version is None:
        run.errors.append("no catalogue version was written")
        run.ctx.stop_server(run.server)
        return
    base = run.ctx.data_root / ".catalogue" / f"v{held_version:06d}"
    held = open(next(base.glob("*.parquet")), "rb")  # noqa: SIM115 — held across the writes on purpose
    try:
        while (disk.get("pointed") or 0) < held_version + CATALOGUE_VERSIONS and time.monotonic() < deadline:
            _write_turns(run, "catalogue reader", 1)
            time.sleep(CATALOGUE_ROUND_S)
            disk = _disk(run) or {}
        alive = run.server.proc.poll() is None and _wait_health(run.server.url, HEALTH_REQUEST_TIMEOUT_S) is not None
    finally:
        held.close()
    run.detail.update(held=held_version, pointed=disk.get("pointed"), kept=disk.get("kept"), alive=alive)
    if not alive:
        run.errors.append("the server stopped answering while a version was held open")
    if (disk.get("pointed") or 0) < held_version + CATALOGUE_VERSIONS:
        run.errors.append(f"{CATALOGUE_VERSIONS} newer versions were not written while one was held open")
    run.ctx.stop_server(run.server)


FAULTS: dict[str, Callable[[_Run], None]] = {
    "server-kill-build": _server_kill_build,
    "server-kill-append": _server_kill_append,
    "server-kill-swap": _server_kill_swap,
    "hook-kill": _hook_kill,
    "torn-chat": _torn_chat,
    "torn-csv": _torn_csv,
    "stale-tmp": _stale_tmp,
    "server-sleep-30": _sleep(30),
    "server-sleep-300": _sleep(300),
    "hooks-while-down": _hooks_while_down,
    "two-servers": _two_servers,
    "clock-back": _clock_back,
    "memory-cap": _memory_cap,
    "catalogue-kill-write": _catalogue_kill("write"),
    "catalogue-kill-rename": _catalogue_kill("rename"),
    "catalogue-kill-pointer": _catalogue_kill("pointer"),
    "catalogue-kill-cleanup": _catalogue_kill("cleanup"),
    "catalogue-restart": _catalogue_restart,
    "catalogue-open-reader": _catalogue_open_reader,
}


#: Turns a torn-file fault cut on purpose, per data root: never counted as
#: lost by a later fault on the same root either.
_SPARED: dict[str, set[tuple]] = {}


def spared(data_root: Path | str) -> set[tuple]:
    """The (chat folder, prompt sha) a torn-file fault cut on purpose on this
    root so far: the driver's «nothing lost» leaves them out."""
    return set(_SPARED.get(str(data_root), set()))


def _own_turns(data_root: Path, turns: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """(chat folder, prompt sha) of the turns a fault wrote itself; a turn
    whose chat folder is nowhere counts as lost (folder named by its session)."""
    chats = _chat_files(data_root)
    out = []
    for session, prompt in turns:
        folder = next((c.parent for c in chats if c.parent.name.startswith("cc-" + session[:8])),
                      data_root / f"(no chat for session {session[:8]})")
        out.append((str(folder), _sha(prompt)))
    return out


def run_fault(name: str, ctx: Any, rng: random.Random, server: Any = None) -> dict[str, Any]:
    """Inject one fault into the running server (``server``, or a fresh one),
    start it again, and check what the series promises."""
    spared = _SPARED.setdefault(str(ctx.data_root), set())
    run = _Run(ctx, rng, server or ctx.start_server(), spared=spared)
    at = time.time()
    FAULTS[name](run)
    started = time.monotonic()
    run.server = ctx.start_server()
    recover = time.monotonic() - started
    titles = _titles(ctx.data_root)
    lost_tasks = sorted({t for t in run.tasks if t not in titles})
    if name == "torn-csv":
        lost_tasks = []                      # its torn row is lost by design
    lost_turns = missing_turns(ctx.data_root, [*ctx.acked(), *_own_turns(ctx.data_root, run.turns)], run.spared)
    # The next write works.
    session = f"5a{rng.getrandbits(24):06x}-0000-4000-8000-000000000000"
    folder = ctx.data_root.parent / "work"
    folder.mkdir(exist_ok=True)
    after = f"after {name} {rng.random():.6f}"
    next_ok = ctx.hook({"hook_event_name": "UserPromptSubmit", "session_id": session, "cwd": str(folder),
                        "prompt": after}, None)
    compare = ctx.compare()
    result = {"fault": name, "at": round(at, 3), "recover_s": round(recover, 3),
              "lost": [*lost_tasks, *(f"{f}:{s[:12]}" for f, s in lost_turns)],
              "compare": compare, "next_write": next_ok, "detail": run.detail}
    if run.errors:
        result["errors"] = sorted(set(run.errors))
    result["ok"] = not result["lost"] and not run.errors and next_ok and compare.get("equal") is not False
    ctx.stop_server(run.server)
    return result


# -- a stand-in context on the fixture root ------------------------------------------------

def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _Server:
    def __init__(self, data_root: Path, work: Path, port: int):
        self.url = f"http://127.0.0.1:{port}"
        env = {**os.environ, "SP_DATA_ROOT": str(data_root), "SP_PORT": str(port), "SP_SANDBOX": "1",
               "SP_EXAMPLES": "0", "SP_LOG_DIR": str(work / "logs"), "SP_BACKUP_ROOT": str(work / "backups")}
        self.log = open(work / "server.log", "a", encoding="utf-8")
        self.proc = subprocess.Popen([sys.executable, "-m", "backend.server"], cwd=BACKEND, env=env,
                                     stdout=self.log, stderr=subprocess.STDOUT)
        self.cookie = ""
        deadline = time.monotonic() + HEALTH_WAIT_S
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError("the server exited: " + (work / "server.log").read_text(encoding="utf-8")[-800:])
            try:
                req = urllib.request.Request(self.url + "/api/health", headers={"Sec-Fetch-Site": "same-origin"})
                with urllib.request.urlopen(req, timeout=HEALTH_REQUEST_TIMEOUT_S):
                    pass   # no cookie kept, as the driver's server: writes use the root's token
                return
            except OSError:
                time.sleep(HEALTH_POLL_S)
        raise RuntimeError("the server did not answer /api/health")


class LocalCtx:
    """The driver's context, on a copy of the fixture root in ``work``."""

    def __init__(self, work: Path):
        sys.path.insert(0, str(BACKEND))
        from backend.server import FIXTURES

        self.work = work
        self.data_root = work / "data"
        shutil.copytree(FIXTURES, self.data_root)
        self.port = _free_port()
        self._acked: list[tuple[str, str]] = []

    def start_server(self) -> _Server:
        return _Server(self.data_root, self.work, self.port)

    def stop_server(self, server: _Server, kill: bool = False) -> None:
        if server.proc.poll() is None:
            server.proc.kill() if kill else server.proc.terminate()
            try:
                server.proc.wait(PROCESS_WAIT_S)
            except subprocess.TimeoutExpired:
                server.proc.kill()
                server.proc.wait()
        server.log.close()

    def hook(self, payload: dict, kill_after: float | None) -> bool:
        proc = subprocess.Popen([sys.executable, str(HOOK), "--project", PROJECT, "--data-root", str(self.data_root)],
                                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                text=True, encoding="utf-8", env={**os.environ, "SP_PORT": str(self.port)})
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(payload))
        proc.stdin.close()
        if kill_after is not None:
            time.sleep(kill_after)
            proc.kill()
            proc.wait(PROCESS_WAIT_S)
            return False
        ok = proc.wait(PROCESS_WAIT_S) == 0
        if ok and payload.get("hook_event_name") == "UserPromptSubmit":
            prefix = "cc-" + str(payload["session_id"])[:8]
            folder = next((c.parent for c in _chat_files(self.data_root) if c.parent.name.startswith(prefix)), None)
            if folder is not None:
                self._acked.append((str(folder), _sha(str(payload["prompt"]))))
        return ok

    def acked(self) -> list[tuple[str, str]]:
        return list(self._acked)

    def compare(self) -> dict[str, Any]:
        """A stand-in for the driver's comparer: the data check of the running
        server finds nothing damaged. ``equal`` stays None: not compared."""
        server = _Server.__new__(_Server)
        server.url, server.cookie = f"http://127.0.0.1:{self.port}", ""
        try:
            req = urllib.request.Request(server.url + "/api/doctor", headers={"Sec-Fetch-Site": "same-origin"})
            with urllib.request.urlopen(req, timeout=CHECK_TIMEOUT_S) as r:
                issues = json.loads(r.read()).get("issues", [])
        except OSError as exc:
            return {"equal": False, "error": str(exc)}
        errors = [i for i in issues if i.get("severity") == "error"]
        return {"equal": None if not errors else False, "doctor_errors": errors[:5]}


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Run the series' faults once each on a scratch fixture root.")
    parser.add_argument("--faults", default=",".join(FAULTS), help="comma-separated names")
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--work", type=Path, required=True, help="an empty scratch folder, never the data root")
    args = parser.parse_args(argv)
    args.work.mkdir(parents=True, exist_ok=False)
    ctx = LocalCtx(args.work)
    rng = random.Random(args.seed)
    results = [run_fault(name.strip(), ctx, rng) for name in args.faults.split(",") if name.strip()]
    print(json.dumps(results, indent=2, default=str))
    return 0 if all(r["ok"] for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
