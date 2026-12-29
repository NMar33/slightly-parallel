"""Test fixtures: build a self-contained agents-directory in a tmp path.

Mirrors the on-disk layout of a real data root so tests never touch live
data. Two projects: one with a full agent, one bare.
"""

from __future__ import annotations

import atexit
import os
import shutil
import tempfile
from pathlib import Path
from contextlib import contextmanager
from functools import partial

# Before anything imports the backend: a test run never reads or writes the
# operator's data. Importing backend.server (or any create_app() a test makes
# without a data_root) would otherwise settle on ~/.slightly-parallel, or on
# whatever folder the shell exports. Every session gets a fresh folder of its
# own, removed when the session ends; the sandbox flag keeps skills out of
# the home folder and the system monitor off.
#
# The run starts from a clean environment, as on a CI machine. A shell inside
# Slightly Parallel's own terminal exports SP_ENABLE_TERMINAL, SP_TERMINAL,
# the data root, the port; an agent's shell exports its session (CLAUDE_*,
# CODEX_THREAD_ID) and tmux's. Left in place they switch the terminal on, aim
# the hooks at the operator's session, and four terminal tests fail for
# every agent working in that terminal. Every SP_* variable goes, except the
# knobs this suite reads itself to change how it runs (the clock job, the
# real-CLI jobs, golden files, seeds); a test that needs one of the others
# sets it with monkeypatch. test_clean_environment.py keeps this.
TEST_KNOBS = frozenset({
    "SP_TEST_CLOCK", "SP_CRASH_SEED", "SP_HYPOTHESIS", "SP_REAL_CLI",
    "SP_REAL_CODEX", "SP_REAL_INTERACTIVE", "SP_INTERACTIVE_ARTIFACTS", "SP_OPENCODE_SDK_SEED",
    "SP_GOLDEN_WRITE", "SP_UPDATE_GOLDEN",
})
#: Variables the backend or its hooks read that a developer's shell carries.
LEAKED_NAMES = frozenset({
    # the product's former names and the plain ones config.py still reads
    "SCAN_DATA_ROOT", "DATA_ROOT", "SCAN_PORT", "SCAN_CORS_ORIGINS",
    "PORT", "HOST", "RELOAD", "VITE_PORT",
    # an agent's session and its terminal (hookshared, termlib)
    "CLAUDECODE", "CLAUDE_PID", "CLAUDE_CONFIG_DIR", "CODEX_THREAD_ID",
    "CODEX_HOME", "TMUX", "TMUX_PANE", "TMUX_TMPDIR",
    # A new tmux server inherits pytest color overrides before new-session -e.
    "NO_COLOR", "FORCE_COLOR", "CLICOLOR", "CLICOLOR_FORCE", "NODE_DISABLE_COLORS",
})
LEAKED_PREFIXES = ("SP_", "CLAUDE_CODE_")


def leaked(name: str) -> bool:
    """A variable from the developer's shell the run must not see."""
    if name in TEST_KNOBS:
        return False
    return name in LEAKED_NAMES or name.startswith(LEAKED_PREFIXES)


for _name in [n for n in os.environ if leaked(n)]:
    del os.environ[_name]
os.environ["SP_SANDBOX"] = "1"
_SESSION_ROOT = tempfile.mkdtemp(prefix="sp-tests-")
# Setup and capture resolve some paths at import time. Children started by
# the tests must resolve the same defaults without consulting a login home.
_session_home = Path(_SESSION_ROOT) / "home"
_session_home.mkdir()
_session_data = Path(_SESSION_ROOT) / "data"
_session_data.mkdir()
_session_logs = Path(_SESSION_ROOT) / "logs"
os.environ.update(HOME=str(_session_home), USERPROFILE=str(_session_home),
                  SP_DATA_ROOT=str(_session_data), SP_LOG_DIR=str(_session_logs))
for _name in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR"):
    os.environ.pop(_name, None)
if os.name == "nt":
    for _name, _folder in (("APPDATA", "Roaming"), ("LOCALAPPDATA", "Local")):
        _path = _session_home / "AppData" / _folder
        _path.mkdir(parents=True)
        os.environ[_name] = str(_path)
atexit.register(shutil.rmtree, _SESSION_ROOT, True)

# Tests log to memory and stdout only; the real log file beside the
# server is not the place for their noise.
os.environ.setdefault("SP_LOG_FILE", "0")
# Nothing a test writes outlives it: skip waiting for the disk.
os.environ.setdefault("SP_FSYNC", "0")
# No test plays the example month by starting a server on an empty root;
# test_example.py turns it on where it is the subject.
os.environ.setdefault("SP_EXAMPLE", "0")

import json
import subprocess
import time
from typing import Iterator, NoReturn

import pytest
from fastapi.testclient import TestClient

from backend import termlib
from backend.server import create_app


@pytest.fixture(autouse=True)
def _restore_test_environment():
    """Restore product environment variables even after direct assignments."""
    before = {name: value for name, value in os.environ.items() if leaked(name)}
    yield
    for name in set(os.environ) - before.keys():
        if leaked(name):
            os.environ.pop(name, None)
    os.environ.update(before)


@pytest.fixture
def monkeypatch(_restore_test_environment, monkeypatch):
    """Undo monkeypatch changes before restoring the test environment."""
    return monkeypatch


@contextmanager
def moved_test_clock():
    """SP_TEST_CLOCK=<local ISO moment>: every test starts its clock there
    and the clock runs on (the "clock" CI job: a minute before midnight at
    the end of a month, and in the night the clocks go back). Two "now"s in
    one test are a boundary (the test suite case 7). Programs a test starts
    keep the real clock."""
    moment = os.environ.get("SP_TEST_CLOCK", "").strip()
    if not moment:
        yield
        return
    import time_machine
    from datetime import datetime
    at = datetime.fromisoformat(moment)
    if at.tzinfo is None:
        at = at.astimezone()          # a local moment, in the TZ of the run
    with time_machine.travel(at, tick=True):
        yield


@pytest.fixture(autouse=True)
def _moved_clock():
    with moved_test_clock():
        yield


#: Tests that fail under a moved clock for a known product bug, with its card.
#: Strict: the day the bug is fixed, the mark fails and is taken away.
KNOWN_UNDER_CLOCK: dict[str, tuple[str, set[str]]] = {
    # None now. The timer's naive local times in the hour the
    # clocks go back were fixed: its moments carry their UTC offset.
}


#: pytest keeps the running test's name in an environment variable. Windows holds 32767 characters there,
#: and a longer name hung a whole part of the suite with no output.
LONGEST_TEST_NAME = 1000


def refuse_long_names(items) -> None:
    """A case with such a name fails under a cut one, so the report says which it is on every system."""
    for number, item in enumerate(items):
        size = len(item.nodeid)
        if size > LONGEST_TEST_NAME:
            item.name, item._nodeid = (f"{long[:120]}...{number}" for long in (item.name, item.nodeid))
            item.runtest = partial(pytest.fail, f"This test's name has {size} characters. Give its cases short ids.", pytrace=False)


def pytest_collection_modifyitems(config, items) -> None:
    refuse_long_names(items)
    moment = os.environ.get("SP_TEST_CLOCK", "").strip()
    card, names = KNOWN_UNDER_CLOCK.get(moment, ("", set()))
    for item in items:
        if item.name in names and os.environ.get("TZ") == "America/Los_Angeles":
            item.add_marker(pytest.mark.xfail(strict=True, reason=f"known: {card}"))


def need(what: str) -> NoReturn:
    """A test that cannot run without ``what``: skipped on a laptop that
    lacks it, failed on a CI machine, where a skip hides code that was never
    tested (the test suite case 2)."""
    if os.environ.get("CI"):
        pytest.fail(f"{what} is missing on this CI machine: install it or give the right")
    pytest.skip(f"{what} is missing")


def symlink_or_need(link: Path, target: Path) -> None:
    """Make a symlink, or ``need`` the right to (Windows gives it to
    administrators and developer mode; CI's runners have it)."""
    try:
        link.symlink_to(target)
    except OSError:
        need("the right to make a symlink")


# The server answers only to a name of this computer (server.OwnPagesOnly).
# Starlette's test client dials "testserver" unless told otherwise: every
# test client dials the loopback address instead, as a real page does.
_client_init = TestClient.__init__


def _loopback_client(self, app, base_url: str = "http://127.0.0.1:8123", *args, **kwargs):
    _client_init(self, app, base_url, *args, **kwargs)
    # A test client stands in for the operator's pages: it carries the
    # operator's cookie (server.OperatorCookie). test_operator_cookie.py
    # clears it to see the refusal.
    if getattr(getattr(app, "state", None), "operator_token", ""):
        from backend.server import operator_cookie
        self.cookies.set(*operator_cookie(app))


TestClient.__init__ = _loopback_client

# Its socket dials "testserver" by a constant of its own.
_client_socket = TestClient.websocket_connect


def _loopback_socket(self, url: str, *args, **kwargs):
    if url.startswith("/"):
        url = "ws://127.0.0.1:8123" + url
    return _client_socket(self, url, *args, **kwargs)


TestClient.websocket_connect = _loopback_socket


# ---------------------------------------------------------------------------
# Helpers shared by several test files (import from tests.conftest)
# ---------------------------------------------------------------------------


@contextmanager
def closed_folder(path: Path, mode: int = 0) -> Iterator[None]:
    """A folder, or a file, the server has no right to open."""
    before = path.stat().st_mode
    path.chmod(mode)
    try:
        yield
    finally:
        path.chmod(before)


#: Beside every test that uses it. test_backup, test_delete_move_failures, test_storage_faults,
#: test_setup and test_settings still write this skip out by hand.
needs_closed_folders = pytest.mark.skipif(
    os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), reason="permissions do not stop this user: Windows, or root")


def make_chat(root: Path, project: str, agent: str, turns: list[tuple[str, str, str]], *,
              session_ref: str = "", stamp_session: bool = False, **meta: str) -> None:
    """Write a chat.md the way the capture hook does; turns are (at, user, agent).
    ``meta``: more fields of meta.json, or other values for the usual ones."""
    d = root / "projects" / project / "chats" / agent
    d.mkdir(parents=True, exist_ok=True)
    (d / "meta.json").write_text(json.dumps({
        "agent_id": agent, "agent_name": agent, "project": project,
        "created_date": "2609-01", "last_active": "2026-09-01T10:00:00",
        **({"session_ref": session_ref} if session_ref else {}), **meta,
    }), encoding="utf-8")
    from backend.hookshared import turn_session_marker

    marker = turn_session_marker(session_ref) if stamp_session else ""
    body = [f"# Chat log — {agent}\n"]
    for i, (at, user, said) in enumerate(turns, start=1):
        body.append(f"\n## Turn {i} · {at}\n{marker}**User**: {user}\n**Agent**: {said}\n")
    (d / "chat.md").write_text("".join(body), encoding="utf-8")


def choose_new_topic(store, root: Path, project: str, agent: str, turns: list[tuple[str, str, str]],
                     name: str = "") -> str:
    """The operator's #entrypoint in ``turns`` (the last turn that has it),
    the agent's question, and the operator's answer choosing the new-topic
    line, as in a chat (entrypointask.py). The new topic's id."""
    from datetime import datetime, timedelta

    from backend import entrypointask, keeplib
    make_chat(root, project, agent, turns)
    store.rebuild()
    keeplib.adopt(store)
    n = max(i for i, (_at, user, _said) in enumerate(turns, start=1) if "#entrypoint" in user)
    cmd = keeplib.keep_id("entrypoint", project, agent, n)
    asked = entrypointask.ask(store, agent, cmd, name or None)
    k = len(asked["lines"])
    at = (datetime.fromisoformat(turns[-1][0]) + timedelta(minutes=1)).isoformat(timespec="seconds")
    make_chat(root, project, agent, [*turns, (at, str(k), "made")])
    store.rebuild()
    got = entrypointask.answer(store, agent, k)
    assert got["id"] == cmd, got
    return cmd


def make_task(client: TestClient, title: str, status: str = "todo", **more: str) -> str:
    """An operator's task in project alpha, made over the API; its id."""
    r = client.post("/api/tasks", json={
        "created_date": "2608-19", "created_time": "10:00", "project": "alpha",
        "agent_id": "operator", "title": title, "status": status, **more,
    })
    assert r.status_code == 201, r.text
    return r.json()["metadata"]["id"]


def lines_run(fn, module_file: str) -> int:
    """How many lines of one module a call runs (sys.settrace), the same on
    every machine: a test of "this stays fast" counts work, not seconds a
    busy runner stretches."""
    import sys
    count = 0

    def tracer(frame, event, _arg):
        nonlocal count
        if frame.f_code.co_filename != module_file:
            return None
        if event == "line":
            count += 1
        return tracer

    old = sys.gettrace()
    sys.settrace(tracer)
    try:
        fn()
    finally:
        sys.settrace(old)
    return count


def _git_home() -> str:
    """One empty home for every git the run starts (it was one folder per
    call, never removed: thousands under /tmp), gone when the run ends."""
    import atexit
    import shutil
    import tempfile
    global _GIT_HOME
    if _GIT_HOME is None:
        _GIT_HOME = tempfile.mkdtemp(prefix="sp-git-home-")
        atexit.register(shutil.rmtree, _GIT_HOME, True)
    return _GIT_HOME


_GIT_HOME: str | None = None

# Every git the suite runs, through git_env or not (thirteen test files call
# `git commit` directly), sees no user or system config — a developer's
# commit.gpgsign asked for a key and failed nine tests — and has an identity.
os.environ.update({
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
})


def git_env(**overrides: str) -> dict[str, str]:
    """The environment for a git the tests run: the machine's own, with
    every GIT_* variable dropped (a run from inside a git hook would
    otherwise act on the outer repository), no user or system config
    (a developer's commit.gpgsign would ask for a key), and the
    overrides on top."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    home = _git_home()
    env.update({"HOME": home, "USERPROFILE": home, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull})
    env.update(overrides)
    return env


def free_port() -> int:
    """A port nothing listens on right now, for a test that starts a server
    of its own (the helper lived in three files)."""
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


#: Only a hang: a tmux server ends at once, on a loaded machine in seconds.
TMUX_END_S = 45.0
TMUX_ASK_S = 5.0
# As they are before any test: a test may put its own in their place, and the clean-up must still reach tmux.
_TMUX, _run, _sleep, _clock = termlib.tmux_path(), subprocess.run, time.sleep, time.monotonic
_socket_of, _tmux_user_dir = termlib.socket_of, termlib._tmux_user_dir


def _tmux_answers(socket: Path, command: str) -> bool:
    """The server behind this socket took the command; one that is slow to answer is there too."""
    try:
        return _run([_TMUX, "-S", str(socket), command], capture_output=True, timeout=TMUX_ASK_S).returncode == 0
    except subprocess.TimeoutExpired:
        return True


def _end_tmux(socket: Path) -> None:
    """End the server behind this socket and remove the socket's file, also when the server does not end."""
    deadline = _clock() + TMUX_END_S
    try:
        while _TMUX is not None and _tmux_answers(socket, "kill-server"):
            if _clock() >= deadline:    # the last one may have ended it, only late
                assert not _tmux_answers(socket, "list-sessions"), f"the test's tmux server is still there: {socket}"
                return
            _sleep(0.05)
    finally:
        socket.unlink(missing_ok=True)


@contextmanager
def own_tmux(data_root: Path) -> Iterator[None]:
    """The tmux server of this data root ends with the block, whatever failed inside, and so does its socket file,
    which tmux leaves in /tmp. Both are named by the data root: no other server is touched. A test may set
    TMUX_TMPDIR for a while inside: every folder the product looked for a socket in is remembered and cleaned.
    What failed inside is what the test reports: a clean-up that fails after it is a note on that error."""
    folders = {_tmux_user_dir("/tmp")}
    before = termlib._tmux_user_dir

    def remembered(fallback: str) -> Path:
        folder = before(fallback)
        folders.add(folder)
        return folder

    termlib._tmux_user_dir = remembered         # each tmux command asks it for its socket's name
    failed: BaseException | None = None
    try:
        yield
    except BaseException as exc:
        failed = exc
    if termlib._tmux_user_dir is remembered:    # else a test has its own there, and puts this one back later
        termlib._tmux_user_dir = before
    name = _socket_of(data_root)
    for folder in sorted({*folders, _tmux_user_dir("/tmp")}):
        try:
            _end_tmux(folder / name)
        except Exception as exc:  # noqa: BLE001 — the first error is the one to tell, and the other places come too
            if failed is None:
                failed = exc
            else:
                failed.add_note(f"and the clean-up failed: {exc!r}")
    if failed is not None:
        raise failed


_RACE_PROLOGUE = """
import json
import socket
import sys
import time

sys.path.insert(0, sys.argv[1])
"""

_RACE_PROTOCOL = """
with socket.create_connection(("127.0.0.1", int(sys.argv[2])), timeout=60) as peer:
    with peer.makefile("rb") as reader:
        for line in reader:
            start, args = json.loads(line)
            while time.perf_counter_ns() < start:
                pass
            answer = write(*args)
            peer.sendall(json.dumps(answer).encode() + b"\\n")
"""


@contextmanager
def race_pair(script: str):
    """Feed each round to two independent, already-started Python processes."""
    import socket
    import subprocess
    import sys
    import time
    from contextlib import ExitStack

    backend = str(Path(__file__).resolve().parents[1])
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    with ExitStack() as scope:
        listener = scope.enter_context(socket.create_server(("127.0.0.1", 0)))
        listener.settimeout(60)
        port = str(listener.getsockname()[1])
        procs = []
        for _ in range(2):
            proc = scope.enter_context(subprocess.Popen(
                [sys.executable, "-c", _RACE_PROLOGUE + script + _RACE_PROTOCOL, backend, port],
                stderr=subprocess.PIPE, text=True, encoding="utf-8", env=env,
            ))
            scope.callback(proc.kill)
            procs.append(proc)

        peers = []
        for _ in procs:
            peer, _addr = listener.accept()
            peer.settimeout(60)
            peers.append(scope.enter_context(peer))
        first, second = peers
        first_reader, second_reader = [scope.enter_context(peer.makefile("rb")) for peer in peers]

        def run_round(one: tuple[str, ...], two: tuple[str, ...]) -> tuple[str, str]:
            # Both imports are finished. Give the sockets only enough lead
            # time to deliver the same start to both processes.
            start = time.perf_counter_ns() + 10_000_000
            first.sendall(json.dumps([start, one]).encode() + b"\n")
            second.sendall(json.dumps([start, two]).encode() + b"\n")
            return json.loads(first_reader.readline()), json.loads(second_reader.readline())

        yield run_round

        for peer in peers:
            peer.shutdown(socket.SHUT_WR)
        for proc in procs:
            _, err = proc.communicate(timeout=60)
            assert proc.returncode == 0, err


def git_repo(repo: Path) -> Path:
    """A new git repository on branch main with a committer identity of its own."""
    import subprocess
    repo.mkdir(parents=True, exist_ok=True)
    env = git_env()
    for args in (["init", "-q", "-b", "main"], ["config", "user.email", "t@t"], ["config", "user.name", "t"]):
        subprocess.run(["git", *args], cwd=repo, check=True, env=env)
    return repo


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def load_sp_py(monkeypatch):
    """The launcher, ``sp.py``, loaded into this process, for the tests that call its commands there.

    A stop tells the next start its moments through the environment (``STOP_AT``, ``LAUNCH_AT``), which in a test is
    the worker's own: whatever a test leaves there is taken away when ``monkeypatch`` is undone, or a later test of
    the worker finds it."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("sp_launcher", Path(__file__).resolve().parents[2] / "sp.py")
    assert spec is not None and spec.loader is not None
    launcher = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(launcher)
    for name in (launcher.STOP_AT, launcher.LAUNCH_AT):
        monkeypatch.setenv(name, "")        # set and taken away: the undo then puts back what was there before
        monkeypatch.delenv(name)
    return launcher


@pytest.fixture()
def sp_py(monkeypatch):
    return load_sp_py(monkeypatch)


@pytest.fixture()
def data_root(tmp_path: Path) -> Path:
    """Two projects: ALPHA (full), BETA (goals+decisions only, no agents)."""
    root = tmp_path / "00-agents"

    alpha = root / "projects" / "ALPHA"
    _write(
        alpha / "goals.csv",
        (
            "id,goal_text,parent_goal_id,related,time_est,confidence_pct,"
            "success_comment,created_date,agent_id,status,retro_date,retro_notes\n"
            "g_alpha_root,Ship Alpha MVP,,mvp,5 days,70,rough plan,2608-01,"
            "alpha-lead-2608-01,in_progress,,\n"
            "g_alpha_child,Wire alpha auth,g_alpha_root,auth,1 day,90,,"
            "2608-02,alpha-lead-2608-01,done,2608-03,hit — done in 4 hours\n"
            "g_alpha_cyr,рекогниция интеграций,g_alpha_root,integrations,2 days,60,,"
            "2608-04,alpha-lead-2608-01,in_progress,,\n"
        ),
    )
    _write(
        alpha / "decisions.csv",
        (
            "id,decision_text,rationale,date,agent_id,related_goal_id,source\n"
            "d_alpha_stack,Chose FastAPI over Flask,async story is cleaner,"
            "2608-02,alpha-lead-2608-01,g_alpha_root,explicit_slash\n"
            "d_alpha_db,DuckDB for materialised views,CSV-native no ETL,"
            "2608-03,alpha-lead-2608-01,g_alpha_root,auto_detected\n"
        ),
    )
    _write(
        alpha / "activity_log.csv",
        (
            "date,start_time,end_time,duration_min,goal_id,summary,agent_id\n"
            "2608-01,09:00,12:00,180,g_alpha_root,Kickoff and plan,"
            "alpha-lead-2608-01\n"
            "2608-02,10:00,11:00,60,g_alpha_child,Wire OAuth flow,"
            "alpha-lead-2608-01\n"
            "2608-04,14:00,16:00,120,g_alpha_cyr,Матолимп-style rec check,"
            "alpha-lead-2608-01\n"
        ),
    )
    _write(alpha / "log.md", "# ALPHA log\n\n- 2608-01 kickoff\n")

    meta = {
        "agent_id": "alpha-lead-2608-01",
        "agent_name": "alpha-lead",
        "project": "ALPHA",
        "parent_agent_id": None,
        "created_date": "2608-01",
        "last_active": "2608-04T16:00:00",
        "message_count": 42,
        "root_goal_id": "g_alpha_root",
        "goals_declared": ["g_alpha_root", "g_alpha_child", "g_alpha_cyr"],
        "decisions_made": ["d_alpha_stack", "d_alpha_db"],
        "files_touched": ["src/auth.py", "src/db.py", "README.md"],
        "tags": ["kickoff", "auth"],
        "l1_headline": "Alpha kickoff — chose FastAPI+DuckDB, OAuth wired",
    }
    _write(
        alpha / "chats" / "alpha-lead-2608-01" / "meta.json",
        json.dumps(meta, indent=2),
    )
    _write(
        alpha / "chats" / "alpha-lead-2608-01" / "chat.md",
        "# alpha-lead chat\n\n" + "line body\n" * 250,
    )

    # child agent with parent link — proves timeline connectors
    meta2 = dict(meta)
    meta2.update(
        {
            "agent_id": "alpha-followup-2608-05",
            "agent_name": "alpha-followup",
            "parent_agent_id": "alpha-lead-2608-01",
            "created_date": "2608-05",
            "last_active": "2608-05T18:00:00",
            "message_count": 8,
            "root_goal_id": "g_alpha_cyr",
            "goals_declared": ["g_alpha_cyr"],
            "decisions_made": [],
            "files_touched": ["src/db.py"],
            "tags": ["followup"],
            "l1_headline": "Followup on рекогниция integrations",
        }
    )
    _write(
        alpha / "chats" / "alpha-followup-2608-05" / "meta.json",
        json.dumps(meta2, indent=2),
    )

    # Tasks live in the root ledger, one row per task across projects.
    # ALPHA: one doing, one done (closed 2026-08-30 in the event log), one
    # archived; BETA: one todo. The endpoints count open = not done and not
    # archived, done_7d = closed in the last week and still done.
    _write(
        root / "tasks.csv",
        (
            "id,created_date,created_time,project,agent_id,title,status,priority,"
            "assignee,due_date,lane,tags,position,impact,effort,tokens,novelty,"
            "projects,sprint_id,archived_at,resurface_on,resurface_to,"
            "resurface_every_days,resurfaced_at,remember,today_on,stack_id,"
            "stack_head_at,md_ref\n"
            "tk_alpha_auth,2608-02,09:00,ALPHA,operator,Wire alpha auth,doing,high,"
            ",,,auth,10,,,,,ALPHA,,,,,,,,,,,\n"
            "tk_alpha_cyr,2608-03,09:00,ALPHA,operator,рекогниция интеграций,done,med,"
            ",,,,20,,,,,ALPHA,,,,,,,,,,,\n"
            "tk_alpha_old,2608-01,09:00,ALPHA,operator,Old archived chore,done,low,"
            ",,,,30,,,,,ALPHA,,2026-08-05T10:00:00,,,,,,,,,\n"
            "tk_beta_x,2608-03,10:00,BETA,operator,Beta lone task,todo,med,"
            ",,,,10,,,,,BETA,,,,,,,,,,,\n"
        ),
    )
    _write(
        root / "task_events.csv",
        (
            "event_id,task_id,timestamp,actor,field,old_value,new_value\n"
            "ev_1,tk_alpha_cyr,2026-08-30T12:00:00,operator,status,doing,done\n"
            "ev_2,tk_alpha_old,2026-08-04T12:00:00,operator,status,doing,done\n"
        ),
    )

    # BETA — CSVs only, no chats. Should degrade gracefully.
    beta = root / "projects" / "BETA"
    _write(
        beta / "goals.csv",
        (
            "id,goal_text,parent_goal_id,related,time_est,confidence_pct,"
            "success_comment,created_date,agent_id,status,retro_date,retro_notes\n"
            "g_beta_x,Beta lone goal,,x,1 day,50,,2608-03,beta-lone,new,,\n"
        ),
    )
    _write(
        beta / "decisions.csv",
        (
            "id,decision_text,rationale,date,agent_id,related_goal_id,source\n"
        ),
    )
    return root


def prepared_test_data(root: Path) -> dict[Path, bytes | None]:
    """Take the stable directories and file bytes, without lock sidecars."""
    return {path.relative_to(root): None if path.is_dir() else path.read_bytes()
            for path in sorted(root.rglob("*")) if not path.name.endswith(".lock")}


def app_with_copied_data(files: dict[Path, bytes | None], root: Path):
    """Open a fresh app and store over a private copy of prepared test data.

    The data already has its built-in skills from a real startup. Avoid
    reseeding that copy while building the app. Other roots and reseeds
    requested after startup still take the ordinary path.
    """
    from backend import skilllib

    root.mkdir()
    for relative, contents in files.items():
        path = root / relative
        if contents is None:
            path.mkdir()
        else:
            path.write_bytes(contents)
    seed = skilllib.seed_builtin_skills

    def seed_unprepared_root(store, templates=None):
        if store.data_root == root and templates is None:
            return []
        return seed(store, templates)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(skilllib, "seed_builtin_skills", seed_unprepared_root)
        return create_app(data_root=root, watch=False, run_monitor=False)


@pytest.fixture()
def client(data_root: Path) -> TestClient:
    app = create_app(data_root=data_root, watch=False)
    with TestClient(app) as c:
        # Agent writes come through the MCP translator, which marks them so;
        # the suite writes as agents everywhere, so it carries the mark.
        # test_mcp_only.py takes it off to prove the refusal.
        c.headers["X-SP-Via"] = "mcp"
        # Only on a write that names an agent, as the translator sends it: a
        # body with no agent is the operator's page, which never carries the
        # mark (server.MCP_NEEDS_AGENT refuses the mark without an agent).
        c.event_hooks["request"].append(_mark_only_agent_writes)
        yield c


def _mark_only_agent_writes(request) -> None:
    from backend.routers import deps
    if request.method == "GET" or "x-sp-via" not in request.headers:
        return
    try:
        body = json.loads(request.content or b"{}")
    except (ValueError, UnicodeDecodeError, Exception):  # noqa: BLE001 — a stream or a form keeps the mark
        return
    if not deps.is_agent(deps.identity_of(body)):
        del request.headers["x-sp-via"]


@pytest.fixture(autouse=True)
def _faked_process_table_is_read(monkeypatch):
    """Tests fake the process table through psutil._ppid_map. On Linux the
    product reads it with one ``ps`` run (terminal_limit._ps_parents); a test
    that replaced psutil's table gets its own table, not the machine's."""
    import psutil

    from backend import terminal_limit

    real_table, real_ps = getattr(psutil, "_ppid_map", None), terminal_limit._ps_parents
    monkeypatch.setattr(terminal_limit, "_ps_parents",
                        lambda: real_ps() if getattr(psutil, "_ppid_map", None) is real_table else None)


@pytest.fixture(autouse=True)
def _hooks_signal_no_server(monkeypatch):
    """The capture hooks tell the server which chats they wrote (capture.py
    signal_changed_chats); the suite's hooks must never reach the operator's
    own server on 127.0.0.1. The tests of the signal turn it back on."""
    monkeypatch.setenv("SP_CHAT_SIGNAL", "0")


@pytest.fixture(autouse=True)
def _agents_may_write_over_http(monkeypatch):
    """The suite posts as agents over plain HTTP everywhere; in the product
    those writes come through the MCP translator. The gate is off here and
    switched on by name in test_cleanup.py, which proves the refusal."""
    from backend import server as _server
    monkeypatch.setattr(_server.AgentsViaMcp, "_enforced", lambda self: False)


class _EveryProject(list):
    """The member projects of an agent the suite never recorded: every one."""

    def __contains__(self, _code: object) -> bool:
        return True


@pytest.fixture(autouse=True)
def _unrecorded_agents_write_anywhere(request, monkeypatch):
    """The suite posts as agents it never gave a chat (``cc-test``, ``x``):
    in the product an agent Slightly Parallel has not recorded is refused
    (memberships.may_write). Here such an agent is a
    member of every project; a recorded agent is checked as in the product.
    Tests marked ``strict_membership`` see the product's refusal."""
    if request.node.get_closest_marker("strict_membership") is not None:
        return
    from backend import memberships
    monkeypatch.setattr(memberships, "unrecorded",
                        lambda agent: memberships.AgentView(agent, _EveryProject(), "", 2))


@pytest.fixture(autouse=True)
def _never_touch_real_env(tmp_path, monkeypatch):
    """No test may write the repo's real .env — redirect it wholesale.

    The data-root endpoint persists SCAN_DATA_ROOT to setup.ENV_PATH; without
    this guard a test exercising it would poison the operator's live config
    (it happened once — this fixture is the tombstone).
    """
    from backend.routers import setup as setup_router

    monkeypatch.setattr(setup_router, "ENV_PATH", tmp_path / "dot-env-guard")
    # Fixture data roots start without the example entries; tests that want
    # them turn this back on.
    monkeypatch.setenv("SP_EXAMPLES", "0")


@pytest.fixture(autouse=True)
def _codex_config_in_tmp(tmp_path, monkeypatch):
    """Setup writes Codex's MCP server into ~/.codex/config.toml: in tests,
    never the real one."""
    from backend.routers import setup as setup_router
    monkeypatch.setattr(setup_router, "CODEX_CONFIG_PATH", tmp_path / "codex-home" / "config.toml")
    # Start at login and the shortcut: never the real login or desktop.
    monkeypatch.setattr(setup_router, "AUTOSTART_HOME", tmp_path / "home")
    monkeypatch.setattr(setup_router, "AUTOSTART_ROOT", tmp_path / "app")
    # The user's Claude Code and Antigravity CLI settings: never the real ones.
    monkeypatch.setattr(setup_router, "CLAUDE_USER_SETTINGS", tmp_path / "claude-home" / "settings.json")
    monkeypatch.setattr(setup_router, "ANTIGRAVITY_SETTINGS_PATH", tmp_path / "antigravity-home" / "settings.json")
