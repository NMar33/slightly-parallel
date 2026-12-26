"""One start of the server as a record of the ultra-log, with its phases (backend/startphases.py), and what sp.py tells it."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend import hookshared, request_profile, startphases, ultraindex, ultralog
from backend import ultraindex_schema as schema
from tests.conftest import make_chat
from tests.test_task_steps import recorder
from tests.test_ultraindex import BACKEND, START, request, started, write
from tests.test_ultraindex import rows as indexed
from tests.test_ultramarts import US, ask, index, number

linux = pytest.mark.skipif(sys.platform != "linux", reason="reads /proc")
LAUNCHER = BACKEND.parent / "sp.py"
PROJECT, CHAT, TITLE, FOLDER = "SECRETPROJECT", "cc-0000aaaa", "an invented secret title", "a-secret-folder"
CHILD_S = 240                   # a start that takes longer is stopped, and its test fails
TICK_S = 0.05                   # by this much the clocks of two processes and a process's start can differ
SLEPT_MS, BURNED_MS, READ_BYTES = 200, 100, 3_000_000
WAITED_S = 1.25
#: The phases of a first start of the served app, in order.
PHASES = [
    "start:interpreter", "start:imports", "start:web_server",
    "backend.backup:resume_pending_restore", "backend.turns:migrate_task_docs", "backend.entrypointlib:migrate", "backend.timelib:migrate_offsets",
    "backend.server:_open_store", "backend.disk_catalogue:load", "backend.db:ViewStore.rebuild", "backend.project_admin:resume_published_deletes",
    "backend.tasklib:migrate_legacy_board_lanes", "backend.gitmirror:migrate_legacy_choices", "backend.nowlib:stamp_starts",
    "backend.publishlib:migrate", "backend.examples:seed", "backend.skilllib:seed_builtin_skills",
    "backend.server:create_app", "backend.messagedb:server_session", "backend.ultralog:configure",
    # From here on the log is on.
    "backend.termlib:apply_scheme_at_start", "backend.server:create_app.<locals>.install_builtin_skills",
    "backend.server:create_app.<locals>.offer_example", "backend.server:hold_data_root", "backend.server:_recover_messages",
    "backend.server:_start_app_watchers", "backend.server:_start_disk_catalogue", "start:loops", "start:threads",
]
LOG_IS_ON_AT = PHASES.index("backend.termlib:apply_scheme_at_start")

#: The served app by its own ``main``, with a stand-in for the web server: it starts the app and stops it. Three small
#: jobs of the start are made to do something that can be told apart: one sleeps, one has a thread that Python does not
#: know of (as DuckDB's) work for it, beside one a thread of the server's is at work.
SERVED = """
import _thread, asyncio, functools, json, os, sys, threading, time
from backend import gitmirror, server, startphases, tasklib
imported = time.time()
import uvicorn
from uvicorn.importer import import_from_string

def with_more(fn, more):
    @functools.wraps(fn)
    def run(*args, **kwargs):
        more()
        return fn(*args, **kwargs)
    return run

def burn():
    until = time.thread_time() + {burned_ms} / 1000
    while time.thread_time() < until:
        sum(range(200))

def by_an_unknown_thread():
    over = threading.Event()
    def work():
        with open(os.environ["TEST_FILE"], "rb") as file:
            file.read()
        burn()
        over.set()
    _thread.start_new_thread(work, ())
    assert over.wait(60)

def beside_a_thread():
    over = threading.Event()
    threading.Thread(target=lambda: (burn(), over.set(), threading.Event().wait()), daemon=True).start()
    assert over.wait(60)

server.migrate_task_docs = with_more(server.migrate_task_docs, lambda: time.sleep({slept_ms} / 1000))
gitmirror.migrate_legacy_choices = with_more(gitmirror.migrate_legacy_choices, by_an_unknown_thread)
tasklib.migrate_legacy_board_lanes = with_more(tasklib.migrate_legacy_board_lanes, beside_a_thread)
seen = {{"imported": imported}}

def serve(target, **_options):
    app = import_from_string(target)
    async def once():
        async with app.router.lifespan_context(app):
            seen["ready"] = time.time()
            seen["kept"] = repr(startphases._start)
            seen["environment"] = [name for name in os.environ if "SUPERVISOR" in name]
    asyncio.run(once())

uvicorn.run = serve
server.main()
print("SEEN " + json.dumps(seen))
""".format(burned_ms=BURNED_MS, slept_ms=SLEPT_MS)


def serve(folder: Path, *, on: bool, **more: str) -> dict:
    data, logs, file = folder / FOLDER, folder / "logs", folder / "file.bin"
    make_chat(data, PROJECT, CHAT, [("2026-09-01T10:00:00", TITLE, "an answer")])
    (data / "settings.json").write_text(json.dumps({"monitor": {"ultra_log": on}}), encoding="utf-8")
    file.write_bytes(bytes(READ_BYTES))
    # The server's own log is on: its thread that keeps the archives is there during the whole start.
    env = {**os.environ, "SP_DATA_ROOT": str(data), "SP_BACKUP_ROOT": str(folder / "backups"), "SP_LOG_DIR": str(logs), "SP_LOG_FILE": "1",
           "TEST_FILE": str(file), **more}
    launched = time.time()
    done = subprocess.run([sys.executable, "-c", SERVED], cwd=BACKEND, env=env, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=CHILD_S)
    assert done.returncode == 0, done.stderr[-4000:]
    [line] = [line for line in done.stdout.splitlines() if line.startswith("SEEN ")]
    return {"launched": launched, "logs": logs, "data": data, "rows": list(ultralog.read(logs / "ultralog")), **json.loads(line[5:])}


@pytest.fixture(scope="module")
def served(tmp_path_factory) -> dict:
    now = time.time()
    return serve(tmp_path_factory.mktemp("served"), on=True, **{startphases.STOP_AT: str(now - 5), startphases.LAUNCH_AT: str(now - 5 + WAITED_S)})


def the_start(served: dict) -> dict:
    [row] = [row for row in served["rows"] if row["kind"] == "start"]
    return row


def phases(served: dict) -> list[dict]:
    works = {row["work"]: row for row in served["rows"] if row["kind"] == "work"}
    return [works[work] for work in the_start(served)["phases"]]


def phase(served: dict, owner: str) -> dict:
    [row] = [row for row in phases(served) if row["owner"] == owner]
    return row


# ---------------------------------------------------------------- (A) one record, and phases without a hole


def test_a_start_is_one_record_and_its_phases_add_up_to_it(served):
    start, parts = the_start(served), phases(served)
    assert [row["owner"] for row in parts] == PHASES
    assert {(row["work_kind"], row["result"], row["partial"], row["slice"], row["schema"]) for row in parts} == {("start", "ok", False, 0, 1)}
    # Each begins where the one before ended, so only the rounding to a thousandth of a millisecond is left over.
    assert start["ms"] == pytest.approx(sum(row["ms"] for row in parts), abs=0.001 * (len(parts) + 1))
    assert start["schema"] == 1 and start["mono_ns"] > 0 and None not in start.values()


def test_it_goes_from_the_start_of_the_process_until_the_app_is_ready(served):
    start = the_start(served)
    assert served["launched"] - TICK_S <= start["started_ts"] <= served["imported"]
    ready = start["started_ts"] + start["ms"] / 1000
    assert served["imported"] < ready <= served["ready"] + TICK_S
    # What was told only when the log was on says itself when it ended.
    ended = [row["ts"] for row in phases(served)]
    assert ended == sorted(ended) and start["started_ts"] <= ended[0] <= served["imported"]


def test_a_phase_that_waits_shows_it(served):
    assert phase(served, "backend.turns:migrate_task_docs")["ms"] >= SLEPT_MS - 10       # a sleep may end a tick early


@linux
def test_before_the_log_is_on_a_phase_is_counted_for_the_whole_process(served):
    helped = phase(served, "backend.gitmirror:migrate_legacy_choices")
    assert helped["thread_kind"] == "process"
    assert helped["cpu_ms"] >= BURNED_MS and helped["read_logical_bytes"] >= READ_BYTES
    cold = phase(served, "backend.db:ViewStore.rebuild")
    assert cold["thread_kind"] == "process" and cold["cpu_ms"] > 0 and cold["read_logical_bytes"] > 0


@linux
def test_a_phase_beside_a_thread_at_work_has_only_its_own_cpu(served):
    beside = phase(served, "backend.tasklib:migrate_legacy_board_lanes")
    assert beside["thread_kind"] == "own" and beside["cpu_ms"] < BURNED_MS / 2


def test_once_the_log_is_on_a_phase_is_a_work_like_any_other(served):
    assert {row["thread_kind"] for row in phases(served)[LOG_IS_ON_AT:]} == {"loop"}
    assert not any("waits" in row or "lock_wait_ms" in row for row in phases(served)[:LOG_IS_ON_AT]), "not measured there, so not 0"
    # A start job that is a phase has one record, not two.
    assert [row["work"] for row in served["rows"] if row["kind"] == "work" and row["owner"] == "backend.server:_recover_messages"] == [
        phase(served, "backend.server:_recover_messages")["work"]]


def test_the_loops_of_the_server_are_no_part_of_its_start(served):
    loops = [row for row in served["rows"] if row["kind"] == "work" and row["work_kind"] == "task"]
    assert {"backend.server:_backup_loop", "backend.server:_memory_loop"} <= {row["owner"] for row in loops}
    assert not [row["owner"] for row in loops if "parent_work" in row]


def test_the_header_says_what_to_expect_of_this_life(served):
    start = the_start(served)
    assert start["version"].startswith("0.") and start["python"] == sys.version.split()[0] and start["platform"] == sys.platform
    assert start["loop"].endswith("Loop") and start["switch_interval_ms"] > 0 and start["page_bytes"] >= 4096
    assert start["clock_tick_ms"] > 0 and start["linux_counters"] == Path("/proc/thread-self/io").exists()


# ---------------------------------------------------------------- the rest of one start


def test_what_sp_py_told_is_in_the_record_and_no_longer_in_the_environment(served):
    start = the_start(served)
    assert start["supervisor_wait_ms"] == pytest.approx(1000 * WAITED_S, abs=1) and start["launcher_ms"] > 0
    assert served["environment"] == []


def test_neither_a_path_nor_a_name_of_the_users_is_in_it(served):
    said = json.dumps([the_start(served), *phases(served)], ensure_ascii=False)
    for secret in (PROJECT, CHAT, TITLE, FOLDER, served["data"].name, served["data"].parent.name, Path.home().name, "settings.json"):
        assert secret not in said
    assert not any("/" in str(value) or "\\" in str(value) for value in the_start(served).values())


def test_nothing_is_kept_or_written_when_the_log_is_off(tmp_path):
    off = serve(tmp_path, on=False)
    assert off["rows"] == [] and off["kept"] == "None" and not (off["logs"] / "ultralog").exists()


@pytest.fixture
def fresh(monkeypatch):
    monkeypatch.setattr(startphases, "_start", None)
    monkeypatch.setattr(startphases, "_begun", False)
    monkeypatch.setattr(request_profile, "_long", {})


def test_after_the_start_and_with_the_log_off_a_step_looks_at_nothing(fresh, monkeypatch):
    monkeypatch.setattr(ultralog, "_recorder", None)
    startphases.begin()
    startphases.step("start:web_server")
    startphases.hand_over()
    assert startphases._start is None
    monkeypatch.setattr(startphases, "_look", lambda: pytest.fail("a look at the counters"))
    startphases.step("start:web_server")
    startphases.hand_over()
    startphases.ready()
    startphases.begin()         # once for a process: a second app in it is no start of the server
    assert startphases._start is None


def test_an_app_that_is_not_the_served_one_has_no_start_record(fresh, monkeypatch, data_root):
    from backend.server import create_app

    kept: list[dict] = []
    monkeypatch.setattr(ultralog, "_recorder", recorder(kept))
    create_app(data_root, watch=False, run_monitor=False)
    assert startphases._start is None and not [row for row in kept if row["kind"] == "start" or row.get("work_kind") == "start"]


@linux
def test_the_looks_themselves_are_not_in_what_a_phase_read(fresh, monkeypatch):
    kept: list[dict] = []
    monkeypatch.setattr(ultralog, "_recorder", recorder(kept))
    startphases.begin()
    for _ in range(3):
        startphases.step("start:web_server")
    startphases.hand_over()
    assert [(row["read_calls_count"], row["read_logical_bytes"]) for row in kept[2:4]] == [(0, 0)] * 2


def test_a_reading_leaves_out_all_that_was_read_for_it():
    def counted(calls: int, size: int, text: int) -> startphases.Counted:
        said = b"syscr: %d\nrchar: %d\n" % (calls, size)
        return startphases.Counted(0.5, said + b"x" * (text - len(said)))

    # The process is asked first, then the thread, twice; each answer is counted once it is given. 7 calls of 1000 bytes between.
    before = request_profile.readings(counted(10, 5000, 90), counted(4, 2000 + 90, 70))
    after = request_profile.readings(counted(10 + 2 + 7, 5000 + 90 + 70 + 1000, 95), counted(4 + 1 + 7 + 1, 2090 + 70 + 1000 + 95, 75))
    for now, was in zip(after, before):
        assert now.since(was) == {"cpu_ms": 0, "read_calls_count": 7, "read_logical_bytes": 1000}


def test_on_a_system_without_thread_clocks_the_other_threads_have_no_cpu(monkeypatch):
    """Windows has no clock_gettime. A test that calls the platform Linux there must not make the start ask for it."""
    import threading

    from backend import request_profile, startphases

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(request_profile, "_read_clock", None)
    stay = threading.Event()
    other = threading.Thread(target=stay.wait, args=(10,))
    other.start()
    try:
        found = startphases._others()
        assert other.native_id in found and set(found.values()) == {None}
        assert request_profile.thread_cpu_ms(threading.get_native_id()) is None
    finally:
        stay.set()
        other.join()


def test_the_start_of_the_process_is_read_in_the_one_place(fresh, monkeypatch):
    asked = []
    monkeypatch.setattr(hookshared, "process_age_s", lambda pid: asked.append(pid) or 1_000_000.0)
    startphases.begin()
    start = startphases._start
    assert start is not None and asked == [os.getpid()]
    assert time.time() - start.started_ts == pytest.approx(1_000_000, abs=60)


@linux
def test_the_age_of_a_process_is_by_the_clock_its_start_is_kept_in(monkeypatch):
    ticks, per_s = hookshared._started_ticks(os.getpid()), os.sysconf("SC_CLK_TCK")
    assert ticks is not None
    now = ticks / per_s + 12.34
    monkeypatch.setattr(hookshared, "time", SimpleNamespace(CLOCK_BOOTTIME=time.CLOCK_BOOTTIME, clock_gettime={time.CLOCK_BOOTTIME: now}.__getitem__))
    assert hookshared.process_age_s(os.getpid()) == pytest.approx(12.34, abs=1e-6)
    monkeypatch.setattr(hookshared, "_started_ticks", lambda _pid: None)
    monkeypatch.setattr(hookshared, "process_run_start", lambda _pid: None)
    assert hookshared.process_age_s(os.getpid()) is None, "gone"


def test_without_that_clock_the_age_is_by_the_moment_of_the_start(monkeypatch):
    monkeypatch.setattr(hookshared, "time", SimpleNamespace(time=lambda: START + 30))
    monkeypatch.setattr(hookshared, "process_run_start", lambda _pid: START)
    assert hookshared.process_age_s(os.getpid()) == 30


# ---------------------------------------------------------------- (B) sp.py


@pytest.fixture
def launcher(tmp_path, monkeypatch):
    """sp.py with its state in a folder of the test's."""
    spec = importlib.util.spec_from_file_location("sp_launcher", LAUNCHER)
    assert spec is not None and spec.loader is not None
    sp = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sp)
    for name, value in {"ENV_FILE": ".env", "STATE": ".", "PID_FILE": "supervisor.pid", "MODE_FILE": "mode", "LOG_FILE": "server.log",
                        "CHILDREN": "children", "ROOT": "."}.items():
        monkeypatch.setattr(sp, name, tmp_path / value)
    monkeypatch.setattr(sp, "preflight", lambda dev: None)
    monkeypatch.setattr(sp, "record_launcher_python", lambda: None)
    for name in (sp.STOP_AT, sp.LAUNCH_AT):
        monkeypatch.setenv(name, "")        # so that whatever the test leaves there is taken away after it
        monkeypatch.delenv(name)
    return sp


def test_both_sides_use_the_same_names(launcher):
    assert (launcher.STOP_AT, launcher.LAUNCH_AT) == (startphases.STOP_AT, startphases.LAUNCH_AT)


def test_a_server_that_crashed_is_not_started_with_the_moments_of_the_first_start(launcher, monkeypatch):
    class Over(BaseException):
        pass

    given, stops = [], []

    class Server:
        def __init__(self, _run, *, env, **_options):
            given.append({name: float(env[name]) for name in (launcher.STOP_AT, launcher.LAUNCH_AT) if name in env})
            assert not any(name in os.environ for name in (launcher.STOP_AT, launcher.LAUNCH_AT))

        def wait(self, timeout):
            return 1

    def sleep(_seconds):
        if len(given) == 3:
            raise Over

    monkeypatch.setattr(launcher, "stop_children", lambda: stops.append(time.time()))
    monkeypatch.setattr(launcher, "time", SimpleNamespace(time=time.time, strftime=time.strftime, sleep=sleep))
    monkeypatch.setattr(launcher.subprocess, "Popen", Server)
    monkeypatch.setenv(launcher.STOP_AT, "1000.5")
    monkeypatch.setenv(launcher.LAUNCH_AT, "1002.5")
    with pytest.raises(Over):
        launcher._supervise("prod")
    assert given[0] == {launcher.STOP_AT: 1000.5, launcher.LAUNCH_AT: 1002.5}
    for turn in (1, 2):         # its own: around the stop of what the crashed one left
        assert given[turn][launcher.STOP_AT] <= stops[turn] <= given[turn][launcher.LAUNCH_AT]


def test_up_alone_tells_of_no_old_server_and_leaves_nothing_behind(launcher, monkeypatch):
    given = {}

    def detached(_args, _log):
        given.update({name: value for name, value in os.environ.items() if name in (launcher.STOP_AT, launcher.LAUNCH_AT)})
        return os.getpid()

    monkeypatch.setattr(launcher, "detached", detached)
    monkeypatch.setattr(launcher, "health", lambda: "ok" if given else "")
    monkeypatch.setattr(launcher, "app_url", lambda: "")
    before = time.time()
    launcher.cmd_up([])
    assert list(given) == [launcher.LAUNCH_AT] and before <= float(given[launcher.LAUNCH_AT]) <= time.time()
    assert not any(name in os.environ for name in (launcher.STOP_AT, launcher.LAUNCH_AT)), "a window started next would hand it on"


def test_a_server_nobody_launched_is_told_nothing(monkeypatch):
    for name in (startphases.STOP_AT, startphases.LAUNCH_AT):
        monkeypatch.delenv(name, raising=False)
    assert startphases._told_by_launcher(START) == {}
    monkeypatch.setenv(startphases.LAUNCH_AT, str(START - 3))
    assert startphases._told_by_launcher(START) == {"launcher_ms": 3000}
    monkeypatch.setenv(startphases.STOP_AT, "no moment")
    monkeypatch.setenv(startphases.LAUNCH_AT, str(START + 60))      # the clock was set back meanwhile
    assert startphases._told_by_launcher(START) == {} and startphases.LAUNCH_AT not in os.environ


#: sp.py whole, in processes of its own, with a stand-in for the server. That one says what it was told, and when it is
#: asked to stop it says so, takes a while, and says when it was gone.
SHIM = '''
import importlib.util, json, os, runpy, signal, sys, time
from pathlib import Path

here, launcher = Path(__file__).parent, Path({launcher!r})
spec = importlib.util.spec_from_file_location("launcher", launcher)
sp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sp)
locked = runpy.run_path(str(launcher.parent / "backend/backend/hookshared.py"))["locked"]
sp.__file__ = __file__
sp.ROOT = here
sp.STATE = here / "state"
sp.PID_FILE, sp.MODE_FILE, sp.LOG_FILE, sp.CHILDREN, sp.ENV_FILE = (
    sp.STATE / name for name in ("supervisor.pid", "mode", "server.log", "children", "env"))
sp._state_lock = lambda: locked
sp.check_python_prerequisites = sp.record_launcher_python = lambda: None
sp.preflight = lambda dev: None
sp.health = lambda: "ok" if (here / "healthy").exists() else ""

def say(**facts):
    with open(here / "said.jsonl", "a", encoding="utf-8") as out:
        out.write(json.dumps(facts) + "\\n")

if sys.argv[1] == "run":
    told = {{name: float(os.environ[name]) for name in (sp.STOP_AT, sp.LAUNCH_AT) if name in os.environ}}

    def stop(*_):
        asked = time.time()
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        (here / "healthy").unlink(missing_ok=True)
        time.sleep(0.1)
        say(asked=asked, gone=time.time())
        os._exit(0)

    signal.signal(signal.SIGTERM, stop)
    sp.CHILDREN.write_text(sp.stamp(os.getpid()), encoding="utf-8")
    say(started=time.time(), told=told)
    (here / "healthy").touch()
    time.sleep(120)
else:
    up = sp.cmd_up
    sp.cmd_up = lambda args: (say(up=time.time()), up(args))
    if sys.argv[1] != "__supervise":
        say(command=time.time())
    sp.main(sys.argv[1:])
'''


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group kill")
def test_a_restart_tells_the_new_server_how_long_the_old_one_was_waited_for(tmp_path):
    shim = tmp_path / "launch.py"
    shim.write_text(SHIM.format(launcher=str(LAUNCHER)), encoding="utf-8")

    def sp(*args: str) -> None:
        done = subprocess.run([sys.executable, str(shim), *args], cwd=tmp_path, capture_output=True, text=True, timeout=90)
        assert done.returncode == 0, done.stdout + done.stderr

    try:
        sp("up")
        sp("restart")
    finally:
        sp("down")
    said = [json.loads(line) for line in (tmp_path / "said.jsonl").read_text(encoding="utf-8").splitlines()]
    cold, new = [facts for facts in said if "started" in facts]
    old = next(facts for facts in said if "asked" in facts)
    _up, restart, _down = [facts["command"] for facts in said if "command" in facts]
    assert list(cold["told"]) == [startphases.LAUNCH_AT], "nothing was stopped"
    stop, launch = new["told"][startphases.STOP_AT], new["told"][startphases.LAUNCH_AT]
    # From the moment it was asked until it was gone, and no more: what `up` does after that is not in it.
    [up_after] = [facts["up"] for facts in said if facts.get("up", 0) > restart]
    assert restart <= stop <= old["asked"] and old["gone"] <= launch <= up_after < new["started"]


# ---------------------------------------------------------------- (E) the index


def test_the_index_has_the_start_and_finds_its_phases(served, tmp_path):
    path = tmp_path / "analytics/index.duckdb"
    ultraindex.update(served["logs"] / "ultralog", path)
    start = the_start(served)
    kept = "server_pid, started_at_us, ms, supervisor_wait_ms, launcher_ms"
    [(pid, began, *numbers)] = indexed(path, f"SELECT {kept} FROM ({schema.starts_sql()})")
    assert began == round(start["started_ts"] * US) and numbers == [start["ms"], start["supervisor_wait_ms"], start["launcher_ms"]]
    parts = indexed(path, """SELECT w.owner, w.ms, w.server_pid, w.ended_at_us>=s.started_at_us FROM (SELECT started_at_us, unnest(phase_work_ids) AS work_id,
        generate_subscripts(phase_work_ids, 1) AS n FROM server_starts WHERE record_kind='start') s JOIN work_events w USING (work_id) ORDER BY n""")
    assert parts == [(row["owner"], row["ms"], pid, True) for row in phases(served)]


def test_the_phases_are_in_the_life_they_began_and_not_in_the_one_before(tmp_path):
    ready, told = START + 7200 + 30, [number(50 + n) for n in range(3)]
    parts = [{"kind": "work", "ts": START + 7200 + 10 * (n + 1), "work": work, "work_kind": "start", "owner": f"m:phase{n}", "ms": 10_000.0,
              "partial": False, "slice": 0} for n, work in enumerate(told)]
    rows = [started(START), request(START + 700, number(1), 5), *parts,
            {"kind": "start", "ts": ready, "started_ts": START + 7200, "version": "v2", "ms": 30_000.0, "phases": told, "supervisor_wait_ms": 1200.0},
            started(ready + 0.1), request(ready + 900, number(2), 5)]
    with index(tmp_path, rows) as db:
        def asked(sql: str) -> list[tuple]:
            return db.execute(sql).fetchall()

        second = round((START + 7200) * US)
        assert asked("SELECT started_at_us, code_version FROM lives ORDER BY 1") == [(round(START * US), None), (second, "v2")]
        inside = asked("""SELECT l.started_at_us, w.owner FROM works w JOIN lives l ON w.ended_at_us>=l.started_at_us AND w.ended_at_us<l.ended_at_us
            WHERE work_kind='start' ORDER BY 2""")
        assert inside == [(second, f"m:phase{n}") for n in range(3)]
        assert ask(db, "start_budget") == []
    versions = indexed(tmp_path / "analytics/index.duckdb", f"SELECT DISTINCT code_version, start_us FROM ({schema.versions_sql()}) WHERE work_kind='start'")
    assert versions == [("v2", second)]


def test_a_start_whose_moment_is_not_told_is_put_at_its_record(tmp_path):
    root, path = tmp_path / "ultralog", tmp_path / "analytics/index.duckdb"
    write(root, 1, 11, [{"kind": "start", "ts": START, "version": "v1"}])
    ultraindex.update(root, path)
    assert indexed(path, "SELECT started_at_us, ms, phase_work_ids, supervisor_wait_ms FROM server_starts") == [(round(START * US), None, None, None)]
