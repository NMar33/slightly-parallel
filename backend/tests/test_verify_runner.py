"""The terminal verification pilot's dispatch and result contracts."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import os
import signal
import subprocess
import sys
import time
from threading import Event
from unittest.mock import Mock

import psutil
import pytest


ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("terminal_verify", ROOT / "scripts" / "verify.py")
assert SPEC and SPEC.loader
runner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runner)


@pytest.fixture(autouse=True)
def private_hub(tmp_path, monkeypatch):
    monkeypatch.setattr(runner.testhub, "directory", lambda: tmp_path / "registry")
    monkeypatch.setattr(runner, "LOCK", tmp_path / "queue.lock")
    # Never the machine's real test hub, and no hub at all unless a test starts
    # the stand-in one (stub_hub): connecting to a closed port takes about two
    # seconds on Windows, longer than some tests' whole wait (train 36).
    monkeypatch.setenv("VERIFY_HUB_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("VERIFY_HUB", "0")
    # These tests queue as a top-level caller, also when the suite itself runs
    # inside a queued job.
    monkeypatch.delenv("VERIFY_HUB_SLOT", raising=False)


def test_queue_fixture_uses_private_paths(tmp_path):
    assert runner.testhub.directory().is_relative_to(tmp_path)
    assert runner.LOCK.is_relative_to(tmp_path)


def _waves():
    return tuple((name, ((name, [], ".", 1),)) for name in ("logic", "window", "rest"))


@pytest.mark.parametrize("jobs", [1, 2])
def test_first_failure_is_kept_and_independent_waves_still_run(jobs):
    calls = []
    finished = {}

    def run(step):
        assert not calls or finished["logic"] == 1
        calls.append(step[0])
        return int(step[0] == "logic")

    code = runner.run_waves(run, finished.__setitem__, _waves(), jobs, Event())
    assert code == 1
    assert calls[0] == "logic"
    assert sorted(calls[1:]) == ["rest", "window"]
    assert finished == {"logic": 1, "window": 0, "rest": 0}


def test_parallel_mode_overlaps_independent_waves():
    window_started = Event()
    rest_started = Event()

    def run(step):
        if step[0] == "window":
            window_started.set()
            assert rest_started.wait(5)
        elif step[0] == "rest":
            rest_started.set()
            assert window_started.wait(5)
        return 0

    assert runner.run_waves(run, lambda *_: None, _waves(), 2, Event()) == 0


def test_a_timed_out_subprocess_returns_a_failure(tmp_path):
    probe = (
        "import os, runpy, sys; from pathlib import Path; from threading import Event; "
        "run_step = runpy.run_path(sys.argv[1])['run_step']; "
        "raise SystemExit(run_step([sys.executable, '-c', 'import time; time.sleep(60)'], "
        "Path.cwd(), Path('timeout.log'), dict(os.environ), 0.1, Event()))"
    )
    result = subprocess.run([sys.executable, "-c", probe, str(ROOT / "scripts" / "verify.py")],
                            cwd=tmp_path, timeout=20, check=False)
    assert result.returncode == 124


def test_a_direct_command_waits_for_the_same_lock_and_returns_its_status(tmp_path):
    lock = tmp_path / "queue.lock"
    ran = tmp_path / "ran"
    command = _queued_command(
        lock, "--", sys.executable, "-c",
        "import sys; from pathlib import Path; Path(sys.argv[1]).touch(); sys.exit(7)", str(ran),
    )
    queued = None
    try:
        with runner.machine_queue(lock):
            queued = subprocess.Popen(command)
            deadline = time.monotonic() + 10
            while not runner.testhub.snapshot() and time.monotonic() < deadline and queued.poll() is None:
                time.sleep(0.01)
            assert [row["status"] for row in runner.testhub.snapshot()] == ["queued"]
            with pytest.raises(subprocess.TimeoutExpired):
                queued.wait(timeout=0.5)
            assert not ran.exists()
        assert queued.wait(timeout=10) == 7
        assert ran.is_file()
    finally:
        if queued is not None and queued.poll() is None:
            queued.kill()
            queued.wait(timeout=5)


def _running(process):
    try:
        return process.is_running() and process.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def test_stopping_a_command_also_ends_a_child_that_ignores_term(tmp_path):
    marker = tmp_path / "descendant.pid"
    script = (
        "import os, signal, sys, time; from pathlib import Path; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(60)"
    )
    command = [sys.executable, "-c", (
        "import subprocess, sys, time; subprocess.Popen(sys.argv[1:]); time.sleep(60)"
    ), sys.executable, "-c", script, str(marker)]
    child = subprocess.Popen(command, start_new_session=not runner.WINDOWS,
                             creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if runner.WINDOWS else 0)
    descendant = None

    try:
        deadline = time.monotonic() + 10
        while (not marker.exists() or not marker.stat().st_size) and time.monotonic() < deadline:
            time.sleep(0.01)
        descendant = psutil.Process(int(marker.read_text()))
        runner.stop_process(child)
        deadline = time.monotonic() + 2
        while _running(descendant) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not _running(descendant)
    finally:
        if descendant is not None and _running(descendant):
            descendant.kill()
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)


@pytest.mark.parametrize("remaining", ["", "  42 Z+\n", "  42 Z+\n  42 S\n"])
def test_group_kill_permission_is_only_ignored_after_all_members_exit(monkeypatch, remaining):
    monkeypatch.setattr(runner, "WINDOWS", False)
    monkeypatch.setattr(signal, "SIGKILL", 9, raising=False)
    kill = Mock(side_effect=[None, PermissionError("Operation not permitted")])
    monkeypatch.setattr(runner.os, "killpg", kill, raising=False)
    monkeypatch.setattr(runner.subprocess, "check_output", lambda *_args, **_kwargs: f"  43 S\n{remaining}")
    child = Mock(pid=42)

    if "42 S" in remaining:
        with pytest.raises(PermissionError, match="Operation not permitted"):
            runner.stop_process(child)
    else:
        runner.stop_process(child)
        assert child.wait.call_count == 2
    assert [call.args for call in kill.call_args_list] == [(42, signal.SIGTERM), (42, signal.SIGKILL)]


def _queued_command(lock, *args):
    wrapper = (
        "import os, runpy, sys; from pathlib import Path; "
        "main = runpy.run_path(sys.argv.pop(1))['main']; "
        "lock = Path(sys.argv.pop(1)); main.__globals__['LOCK'] = lock; "
        # Exercise the runner's ordinary unscoped queue. The fixture has a
        # real lock, tickets, workers and timeout, and no user systemd bus.
        "main.__globals__['local_linux'] = lambda: False; "
        "main.__globals__['testhub'].directory = lambda: lock.parent / 'registry'; "
        "raise SystemExit(main())"
    )
    return [sys.executable, "-c", wrapper, str(ROOT / "scripts" / "verify.py"), str(lock), "queue", *args]


def test_queue_timeout_reports_hung_pytest_and_kills_workers_before_handoff(tmp_path):
    lock = tmp_path / "queue.lock"
    (tmp_path / "test_queue_hang.py").write_text(
        "import os, time\nfrom pathlib import Path\n"
        "def test_deliberate_queue_hang():\n"
        "    marker = Path('worker.tmp')\n"
        "    marker.write_text(str(os.getpid()))\n"
        "    marker.replace('worker.pid')\n"
        "    time.sleep(120)\n"
    )
    with (tmp_path / "queue.log").open("w+") as log:
        first = subprocess.Popen(
            _queued_command(lock, "--timeout", "12", "--", sys.executable, "-m", "pytest",
                            "-n", "1", "-q", "test_queue_hang.py"),
            cwd=tmp_path, stdout=log, stderr=subprocess.STDOUT,
        )
        worker = None
        try:
            worker_pid = tmp_path / "worker.pid"
            deadline = time.monotonic() + 11
            while not worker_pid.exists() and first.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            if not worker_pid.exists():
                log.seek(0)
                pytest.fail(log.read())
            worker = psutil.Process(int(worker_pid.read_text()))
            follower = (
                "import psutil, sys\n"
                "try:\n"
                "    assert psutil.Process(int(sys.argv[1])).status() == psutil.STATUS_ZOMBIE\n"
                "except psutil.NoSuchProcess:\n"
                "    pass\n"
                "print('next run started')\n"
            )
            second = subprocess.run(
                _queued_command(lock, "--", sys.executable, "-c", follower, str(worker.pid)),
                cwd=tmp_path, capture_output=True, text=True, timeout=20, check=False,
            )
            first_status = first.wait(timeout=5)
            log.seek(0)
            output = log.read()
            assert first_status == 124, output
            assert second.returncode == 0 and "next run started" in second.stdout, second.stdout + second.stderr
            assert "test_deliberate_queue_hang" in output
            assert "timed out" in output
        finally:
            if worker is not None and worker.is_running():
                try:
                    worker.kill()
                except psutil.NoSuchProcess:
                    pass
            if first.poll() is None:
                first.kill()
                first.wait(timeout=5)


def test_queue_recovers_after_holder_is_killed(tmp_path):
    lock = tmp_path / "queue.lock"
    held = tmp_path / "held"
    holder = (
        "import runpy, sys, time; from pathlib import Path\n"
        "with runpy.run_path(sys.argv[1])['machine_queue'](Path(sys.argv[2])):\n"
        "    Path(sys.argv[3]).touch()\n"
        "    time.sleep(120)\n"
    )
    first = subprocess.Popen(
        [sys.executable, "-c", holder, str(ROOT / "scripts" / "verify.py"), str(lock), str(held)],
    )
    try:
        deadline = time.monotonic() + 10
        while not held.exists() and first.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert held.exists()
        first.kill()
        first.wait(timeout=5)
        second = subprocess.run(
            _queued_command(lock, "--", sys.executable, "-c", "print('queue recovered')"),
            capture_output=True, text=True, timeout=10, check=False,
        )
        assert second.returncode == 0 and "queue recovered" in second.stdout
    finally:
        if first.poll() is None:
            first.kill()
            first.wait(timeout=5)


def test_windows_weekly_heavy_suite_has_a_runner_deadline():
    import yaml

    workflow = ROOT / ".github" / "workflows" / "weekly.yml"
    heavy = yaml.safe_load(workflow.read_text(encoding="utf-8"))["jobs"]["heavy"]
    step = next(step for step in heavy["steps"] if " -m heavy" in step.get("run", ""))
    assert step["timeout-minutes"] == 20
    assert step["env"]["PYTEST_ADDOPTS"] == (
        "${{ runner.os == 'Windows' && '-o faulthandler_timeout=0' || '' }}"
    )
    evidence = next(step for step in heavy["steps"] if step.get("run", "").startswith("python ../scripts/ci/check_skips"))
    assert evidence["run"].endswith("--minimum 2")


def test_memory_gate_times_out_before_start(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(runner, "LOCK", tmp_path / "slot")
    monkeypatch.setattr(runner, "local_linux", lambda: True)
    monkeypatch.setattr(runner, "stop_scope", lambda unit=None: None)
    monkeypatch.setattr(runner, "stale_scopes", lambda: [])
    monkeypatch.setattr(runner, "available_mib", lambda: 10240)
    monkeypatch.setenv("VERIFY_WAIT_SECONDS", "1")
    ran = tmp_path / "ran"
    assert runner.queue_command([sys.executable, "-c", f"open({str(ran)!r}, 'w').close()"]) == 124
    assert not ran.exists()
    assert "Waiting for memory" in capsys.readouterr().out


@pytest.mark.skipif(sys.platform != "linux", reason="legacy flock admission order runs on Linux")
def test_legacy_and_hub_waiters_enter_in_order_after_a_waiter_dies(tmp_path):
    import fcntl

    # Record each process's first lock attempt before bringing up its successor.
    waiter = """
import fcntl, runpy, sys, time
from pathlib import Path
runner, directory, number, kind = sys.argv[1:]
directory = Path(directory)
path = directory / 'slot'
flock = fcntl.flock
def attempted(fd, mode):
    (directory / number).touch()
    return flock(fd, mode)
fcntl.flock = attempted
def enter():
    with (directory / 'starts').open('a') as log:
        print(number, file=log)
    time.sleep(0.05)
if kind == 'legacy':
    with path.open('a+b') as lock:
        attempted(lock.fileno(), fcntl.LOCK_EX)
        enter()
else:
    with runpy.run_path(runner)['machine_queue'](path, time.monotonic() + 15):
        enter()
"""
    children = []
    try:
        with (tmp_path / "slot").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            for i, kind in enumerate(("hub", "legacy", "hub", "hub", "legacy")):
                child = subprocess.Popen([sys.executable, "-c", waiter, str(ROOT / "scripts/verify.py"),
                                          str(tmp_path), str(i), kind])
                children.append(child)
                limit = time.monotonic() + 5
                while not (tmp_path / str(i)).exists():
                    assert time.monotonic() < limit and child.poll() is None
                    time.sleep(0.01)
            children[2].kill()
            children[2].wait(timeout=5)
        for i in (0, 1, 3, 4):
            assert children[i].wait(timeout=10) == 0
        assert (tmp_path / "starts").read_text().splitlines() == ["0", "1", "3", "4"]
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl.flock is POSIX only; runs on Linux and macOS")
def test_blocked_native_wait_expires_and_releases_its_place(tmp_path):
    lock = tmp_path / "slot"
    with runner.machine_queue(lock):
        with pytest.raises(TimeoutError, match="machine test queue"):
            with runner.machine_queue(lock, time.monotonic() + 0.1):
                pytest.fail("entered a held slot")
    with runner.machine_queue(lock, time.monotonic() + 2):
        assert lock.exists()


def test_memory_gate_admits_above_ten_gib_by_default(monkeypatch):
    monkeypatch.delenv("VERIFY_MIN_AVAILABLE_MIB", raising=False)
    monkeypatch.setattr(runner, "available_mib", lambda: 10241)
    assert runner.wait_for_memory(time.monotonic() + 1) is False


# The queue's order: waiters leave tickets, the memory wait is
# outside the lock, a publish step goes first, one job at a time as before.

def _ticket(pid, priority="normal", arrived=0.0, floor=10240):
    return runner.Ticket(Path(f"/nonexistent/{pid}.json"), pid, "1", priority, arrived, floor)


def test_the_waiter_that_fits_goes_when_memory_is_between_two_floors():
    big = _ticket(1, arrived=100.0, floor=12000)
    small = _ticket(2, arrived=200.0, floor=8000)
    assert runner.next_turn([big, small], available=10000, now=300.0) == small
    assert runner.next_turn([big, small], available=13000, now=300.0) == big
    assert runner.next_turn([big, small], available=7000, now=300.0) is None


def test_a_passed_waiter_holds_the_turn_after_its_reserve_time():
    big = _ticket(1, arrived=0.0, floor=12000)
    small = _ticket(2, arrived=1.0, floor=8000)
    assert runner.next_turn([big, small], 10000, now=runner.RESERVE_AFTER_S - 1) == small
    assert runner.next_turn([big, small], 10000, now=runner.RESERVE_AFTER_S) == big


def test_a_publish_queued_after_two_normal_jobs_goes_first_and_low_ages_up():
    first, second = _ticket(1, arrived=0.0), _ticket(2, arrived=1.0)
    publish = _ticket(3, "publish", arrived=2.0)
    assert runner.next_turn([first, second, publish], 20000, now=3.0) == publish
    assert runner.next_turn([first, second], 20000, now=3.0) == first
    low = _ticket(4, "low", arrived=0.0)
    normal = _ticket(5, arrived=10.0)
    assert runner.next_turn([low, normal], 20000, now=11.0) == normal
    assert runner.next_turn([low, normal], 20000, now=runner.PRIORITY_AGE_S + 1) == low


def _scoped_without_systemd(monkeypatch):
    """The local machine's path (memory floor on), with the systemd scope
    replaced by a plain run so the test needs no user session."""
    monkeypatch.setattr(runner, "local_linux", lambda: True)
    monkeypatch.setattr(runner, "stop_scope", lambda unit=None: None)
    monkeypatch.setattr(runner, "stale_scopes", lambda: [])
    monkeypatch.setattr(runner, "wait_for_memory", lambda deadline, entry=None, threshold=None: False)
    monkeypatch.setattr(runner, "scoped_command", lambda launch, timeout, lane="heavy", limits=None: launch)
    def plain(lock, entry, env, launch, timeout):
        return subprocess.run(launch, env=env, timeout=timeout).returncode
    monkeypatch.setattr(runner, "guarded_run", plain)


def _sleeper():
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])


def _foreign_ticket(child, priority="normal", floor=10240, arrived=None):
    directory = runner.tickets_dir()
    directory.mkdir(exist_ok=True)
    path = directory / f"{child.pid}.json"
    import json
    path.write_text(json.dumps({"pid": child.pid, "started": runner.process_started(child.pid),
                                "priority": priority, "arrived": time.time() - 5 if arrived is None else arrived,
                                "floor": floor}))
    return path


@pytest.mark.skipif(sys.platform != "linux", reason="the ticket order reads /proc (Linux)")
def test_a_job_that_fits_runs_past_an_earlier_waiter_that_does_not(monkeypatch, tmp_path):
    _scoped_without_systemd(monkeypatch)
    monkeypatch.setenv("VERIFY_WAIT_SECONDS", "5")
    monkeypatch.setattr(runner, "available_mib", lambda: 10000)
    monkeypatch.setenv("VERIFY_MIN_AVAILABLE_MIB", "8000")
    waiter = _sleeper()
    try:
        _foreign_ticket(waiter, floor=12000)
        ran = tmp_path / "ran"
        assert runner.queue_command([sys.executable, "-c", f"open({str(ran)!r}, 'w').close()"]) == 0
        assert ran.exists()
        assert [t.pid for t in runner.live_tickets()] == [waiter.pid], "its own ticket is gone, the other stays"
    finally:
        waiter.kill(); waiter.wait(timeout=5)


@pytest.mark.skipif(sys.platform != "linux", reason="the ticket order reads /proc (Linux)")
def test_a_normal_job_waits_while_a_publish_waits(monkeypatch, tmp_path):
    monkeypatch.setattr(runner, "local_linux", lambda: False)
    monkeypatch.setattr(runner, "available_mib", lambda: 20000)
    monkeypatch.setenv("VERIFY_WAIT_SECONDS", "2")
    publisher = _sleeper()
    try:
        _foreign_ticket(publisher, "publish")
        ran = tmp_path / "ran"
        assert runner.queue_command([sys.executable, "-c", f"open({str(ran)!r}, 'w').close()"]) == 124
        assert not ran.exists()
        assert runner.queue_command([sys.executable, "-c", f"open({str(ran)!r}, 'w').close()"],
                                    priority="publish") == 124, "a later publish waits behind the earlier one"
        assert not ran.exists()
    finally:
        publisher.kill(); publisher.wait(timeout=5)


@pytest.mark.skipif(sys.platform != "linux", reason="the ticket order reads /proc (Linux)")
def test_a_killed_waiter_its_parent_has_not_reaped_does_not_block_the_rest(monkeypatch, tmp_path):
    monkeypatch.setattr(runner, "local_linux", lambda: False)
    monkeypatch.setattr(runner, "available_mib", lambda: 20000)
    monkeypatch.setenv("VERIFY_WAIT_SECONDS", "5")
    zombie = _sleeper()
    try:
        ticket = _foreign_ticket(zombie, "publish")
        zombie.send_signal(signal.SIGKILL)
        limit = time.monotonic() + 5
        while runner.process_started(zombie.pid) and time.monotonic() < limit:
            time.sleep(0.02)
        assert Path(f"/proc/{zombie.pid}").exists(), "still a zombie: not reaped"
        ran = tmp_path / "ran"
        assert runner.queue_command([sys.executable, "-c", f"open({str(ran)!r}, 'w').close()"]) == 0
        assert ran.exists() and not ticket.exists()
    finally:
        zombie.wait(timeout=5)


@pytest.mark.skipif(sys.platform != "linux", reason="the ticket order reads /proc (Linux)")
def test_a_killed_waiter_does_not_block_the_rest(monkeypatch, tmp_path):
    monkeypatch.setattr(runner, "local_linux", lambda: False)
    monkeypatch.setenv("VERIFY_WAIT_SECONDS", "5")
    monkeypatch.setattr(runner, "available_mib", lambda: 20000)
    dead = _sleeper()
    ticket = _foreign_ticket(dead, "publish")
    dead.kill(); dead.wait(timeout=5)
    ran = tmp_path / "ran"
    assert runner.queue_command([sys.executable, "-c", f"open({str(ran)!r}, 'w').close()"]) == 0
    assert ran.exists() and not ticket.exists()


@pytest.mark.skipif(sys.platform != "linux", reason="the ticket order reads /proc (Linux)")
def test_the_chosen_waiter_never_runs_while_the_lock_is_held(monkeypatch, tmp_path):
    import fcntl
    monkeypatch.setattr(runner, "local_linux", lambda: False)
    monkeypatch.setattr(runner, "available_mib", lambda: 20000)
    monkeypatch.setenv("VERIFY_WAIT_SECONDS", "2")
    ran = tmp_path / "ran"
    with runner.LOCK.open("a+b") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX)
        assert runner.queue_command([sys.executable, "-c", f"open({str(ran)!r}, 'w').close()"],
                                    priority="publish") == 124
    assert not ran.exists()
    assert runner.live_tickets() == []


@pytest.mark.skipif(sys.platform != "linux", reason="the ticket order reads /proc (Linux)")
def test_a_job_gives_the_lock_back_when_memory_goes_while_it_waited(monkeypatch, tmp_path):
    readings = iter([20000, 5000] + [20000] * 1000)  # the turn, then a drop once the lock is held
    _scoped_without_systemd(monkeypatch)
    monkeypatch.setenv("VERIFY_WAIT_SECONDS", "5")
    monkeypatch.setattr(runner, "available_mib", lambda: next(readings))
    entered = []
    real = runner.machine_queue
    def counting(*args, **kwargs):
        entered.append(1)
        return real(*args, **kwargs)
    monkeypatch.setattr(runner, "machine_queue", counting)
    ran = tmp_path / "ran"
    assert runner.queue_command([sys.executable, "-c", f"open({str(ran)!r}, 'w').close()"]) == 0
    assert ran.exists() and len(entered) == 2, "the first turn gave the lock back, the second ran"


def test_the_queue_flag_takes_only_known_classes(monkeypatch):
    seen = {}
    monkeypatch.setattr(runner, "queue_command", lambda command, timeout, priority, lane="heavy": seen.update(p=priority) or 0)
    monkeypatch.setattr(sys, "argv", ["verify.py", "queue", "--priority", "low", "--", "true"])
    assert runner.main() == 0 and seen["p"] == "low"
    monkeypatch.setattr(sys, "argv", ["verify.py", "queue", "--priority", "urgent", "--", "true"])
    with pytest.raises(SystemExit):
        runner.main()


@pytest.mark.skipif(sys.platform != "linux", reason="the ticket order reads /proc (Linux)")
def test_a_ci_runner_has_no_memory_floor(monkeypatch, tmp_path):
    monkeypatch.setattr(runner, "local_linux", lambda: False)
    monkeypatch.setattr(runner, "available_mib", lambda: 512)
    monkeypatch.setenv("VERIFY_WAIT_SECONDS", "5")
    ran = tmp_path / "ran"
    assert runner.queue_command([sys.executable, "-c", f"open({str(ran)!r}, 'w').close()"]) == 0
    assert ran.exists()


def test_an_unknown_priority_from_the_environment_is_refused_at_start(monkeypatch):
    monkeypatch.setenv("VERIFY_PRIORITY", "urgent")
    monkeypatch.setattr(sys, "argv", ["verify.py", "queue", "--", "true"])
    with pytest.raises(SystemExit) as stop:
        runner.main()
    assert stop.value.code == 2
    with pytest.raises(ValueError):
        runner.queue_command(["true"], priority="urgent")


@pytest.mark.skipif(sys.platform != "linux", reason="legacy flock admission order runs on Linux")
def test_a_new_waiter_keeps_its_place_among_older_launchers(tmp_path):
    """Older copies of verify.py (other worktrees) block on the same lock.
    A waiter of this version must be served in its arrival place among them,
    as before, not behind every later one."""
    import fcntl
    legacy = """
import fcntl, sys, time
from pathlib import Path
directory, name = Path(sys.argv[1]), sys.argv[2]
with (directory / 'queue.lock').open('a+b') as lock:
    (directory / (name + '.waiting')).touch()
    fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
    with (directory / 'starts').open('a') as log:
        print(name, file=log)
    time.sleep(0.3)
"""
    record = ("import sys; from pathlib import Path; "
              "open(Path(sys.argv[1]) / 'starts', 'a').write('new' + chr(10))")
    children = []
    env = {**__import__("os").environ, "VERIFY_PRIORITY": "publish", "VERIFY_MIN_AVAILABLE_MIB": "1"}
    def start_legacy(name):
        child = subprocess.Popen([sys.executable, "-c", legacy, str(tmp_path), name])
        children.append(child)
        limit = time.monotonic() + 5
        while not (tmp_path / (name + ".waiting")).exists():
            assert time.monotonic() < limit and child.poll() is None
            time.sleep(0.01)
        time.sleep(0.3)  # in the kernel's queue
    try:
        with (tmp_path / "queue.lock").open("a+b") as held:
            fcntl.flock(held.fileno(), fcntl.LOCK_EX)
            start_legacy("old1")
            new = subprocess.Popen(_queued_command(tmp_path / "queue.lock", "--", sys.executable, "-c", record,
                                                   str(tmp_path)), env=env)
            children.append(new)
            limit = time.monotonic() + 5
            while not list((tmp_path / "queue.lock.waiting").glob("*.json")):
                assert time.monotonic() < limit and new.poll() is None
                time.sleep(0.01)
            time.sleep(0.5)  # in the kernel's queue
            for name in ("old2", "old3", "old4"):
                start_legacy(name)
        for child in children:
            assert child.wait(timeout=30) == 0
        order = (tmp_path / "starts").read_text().splitlines()
        assert order.index("new") <= 1, order
    finally:
        for child in children:
            if child.poll() is None:
                child.kill(); child.wait(timeout=5)


# The light lane: small checks beside the one heavy job.

def _hold(path):
    fcntl = pytest.importorskip("fcntl", reason="fcntl.flock is POSIX only; runs on Linux and macOS")
    handle = path.open("a+b")
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    return handle


def _touch(tmp_path):
    ran = tmp_path / "ran"
    return ran, [sys.executable, "-c", f"open({str(ran)!r}, 'w').close()"]


@pytest.mark.skipif(sys.platform != "linux", reason="the ticket order reads /proc (Linux)")
def test_a_light_job_runs_while_the_heavy_job_holds_its_lock(monkeypatch, tmp_path):
    _scoped_without_systemd(monkeypatch)
    monkeypatch.setattr(runner, "available_mib", lambda: 20000)
    monkeypatch.setenv("VERIFY_WAIT_SECONDS", "5")
    ran, command = _touch(tmp_path)
    with _hold(runner.LOCK):
        assert runner.queue_command(command, 60, lane="light") == 0
    assert ran.exists()


@pytest.mark.skipif(sys.platform != "linux", reason="the ticket order reads /proc (Linux)")
def test_two_light_jobs_take_turns(monkeypatch, tmp_path):
    _scoped_without_systemd(monkeypatch)
    monkeypatch.setattr(runner, "available_mib", lambda: 20000)
    monkeypatch.setenv("VERIFY_WAIT_SECONDS", "2")
    ran, command = _touch(tmp_path)
    with _hold(runner.lane_lock("light")):
        assert runner.queue_command(command, 60, lane="light") == 124
    assert not ran.exists()


@pytest.mark.skipif(sys.platform != "linux", reason="the ticket order reads /proc (Linux)")
def test_a_light_job_waits_for_its_own_memory_floor(monkeypatch, tmp_path):
    _scoped_without_systemd(monkeypatch)
    monkeypatch.setattr(runner, "available_mib", lambda: runner.LIGHT_FLOOR_MIB)
    monkeypatch.setenv("VERIFY_WAIT_SECONDS", "2")
    ran, command = _touch(tmp_path)
    assert runner.queue_command(command, 60, lane="light") == 124
    assert not ran.exists()


@pytest.mark.skipif(sys.platform != "linux", reason="the ticket order reads /proc (Linux)")
def test_off_the_local_machine_a_light_job_takes_the_heavy_lock(monkeypatch, tmp_path):
    monkeypatch.setattr(runner, "local_linux", lambda: False)
    monkeypatch.setattr(runner, "available_mib", lambda: 20000)
    monkeypatch.setenv("VERIFY_WAIT_SECONDS", "2")
    ran, command = _touch(tmp_path)
    with _hold(runner.LOCK):
        assert runner.queue_command(command, 60, lane="light") == 124
    assert not ran.exists()


def test_a_light_job_is_bounded(monkeypatch):
    with pytest.raises(ValueError, match="at most"):
        runner.queue_command(["true"], runner.LIGHT_MAX_S + 1, lane="light")
    with pytest.raises(ValueError, match="lane"):
        runner.queue_command(["true"], 60, lane="medium")
    seen = {}
    monkeypatch.setattr(runner, "queue_command", lambda command, timeout, priority, lane="heavy": seen.update(t=timeout, l=lane) or 0)
    monkeypatch.delenv("VERIFY_TIMEOUT_SECONDS", raising=False)
    monkeypatch.setattr(sys, "argv", ["verify.py", "queue", "--lane", "light", "--", "true"])
    assert runner.main() == 0 and seen == {"t": runner.LIGHT_MAX_S, "l": "light"}
    monkeypatch.setattr(sys, "argv", ["verify.py", "queue", "--lane", "light", "--timeout", "900", "--", "true"])
    with pytest.raises(SystemExit) as stop:
        runner.main()
    assert stop.value.code == 2


def test_the_light_scope_is_small_and_on_cores_the_heavy_scope_never_gets(monkeypatch):
    # Linux only in os; the light lane is computed here for a 14-core machine on any system.
    monkeypatch.setattr(runner.os, "sched_getaffinity", lambda _pid: set(range(14)), raising=False)
    for name in ("CPUS", "MEMORY_MIB", "SWAP_MIB", "TASKS"):
        monkeypatch.delenv("VERIFY_" + name, raising=False)
    heavy, light = runner.lane_cores("heavy"), runner.lane_cores("light")
    assert heavy == list(range(12)) and light == [12, 13]
    assert runner.resource_limits(len(light), "light") == (2, 2048, 0, 256)
    command = runner.scoped_command(["true"], 60, "light")
    assert "MemoryMax=2048M" in command and "CPUQuota=200%" in command and "12,13" in command


def test_each_job_has_its_own_scope_and_only_dead_ones_are_stopped(monkeypatch):
    me, started = os.getpid(), runner.process_started(os.getpid())
    assert runner.scope_name(me, started) != runner.scope_name(me + 1, started)
    prefix = runner.scope_prefix()
    listing = "\n".join([f"{prefix}-{me}-{started}.scope loaded active running x",
                         f"{prefix}-999999-123.scope loaded active running x",
                         f"{prefix}.scope loaded active running an older launcher's"])
    monkeypatch.setattr(runner.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, listing, ""))
    assert runner.stale_scopes() == [f"{prefix}-999999-123.scope"]


@pytest.mark.skipif(sys.platform != "linux", reason="the ticket order reads /proc (Linux)")
def test_every_job_is_logged_from_enqueue_to_end(monkeypatch, tmp_path):
    import json
    if not runner.WINDOWS:
        pytest.importorskip("fcntl", reason="fcntl.flock is POSIX only; runs on Linux and macOS")
    monkeypatch.setattr(runner, "local_linux", lambda: False)
    monkeypatch.setattr(runner, "available_mib", lambda: 20000)
    _, command = _touch(tmp_path)
    assert runner.queue_command(command, 60) == 0
    assert runner.queue_command([sys.executable, "-c", "raise SystemExit(3)"], 60) == 3
    rows = [json.loads(line) for line in runner.testhub.log_path().read_text().splitlines()]
    assert [r["event"] for r in rows] == ["enqueue", "start", "end"] * 2
    assert rows[0]["job"] == rows[1]["job"] == rows[2]["job"] != rows[3]["job"]
    assert rows[2]["exit"] == 0 and rows[5]["exit"] == 3
    assert rows[2]["run_s"] is not None and rows[2]["wait_s"] >= 0 and rows[0]["lane"] == "heavy"
    assert rows[0]["command"] == Path(sys.executable).name


def test_a_dead_waiters_entry_is_removed_and_logged_as_abandoned(tmp_path):
    import json
    hub = runner.testhub.directory()
    hub.mkdir(parents=True)
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    (hub / "gone.json").write_text(json.dumps({"pid": dead.pid, "submitted": time.time() - 60, "status": "queued",
                                               "command": "pytest", "owner": "cc-test"}))
    (hub / "mine.json").write_text(json.dumps({"pid": os.getpid(), "submitted": time.time(), "status": "running"}))
    assert runner.testhub.sweep() == 1
    assert not (hub / "gone.json").exists() and (hub / "mine.json").exists()
    row = json.loads(runner.testhub.log_path().read_text().splitlines()[-1])
    assert row["event"] == "abandoned" and row["job"] == "gone" and row["status"] == "queued" and row["waited_s"] >= 59


def test_off_linux_a_light_job_takes_the_heavy_lock_and_no_linux_call(monkeypatch, tmp_path):
    """macOS and Windows have no light lane: the job waits for the heavy lock,
    and nothing on the way calls a Linux-only API (train 25: sched_getaffinity
    on macOS and Windows)."""
    monkeypatch.setattr(runner.sys, "platform", "darwin")
    monkeypatch.delattr(runner.os, "sched_getaffinity", raising=False)
    def linux_only(*_args, **_kwargs):
        raise AssertionError("a Linux-only path was taken off Linux")
    for name in ("lane_cores", "scoped_command", "stale_scopes", "write_ticket"):
        monkeypatch.setattr(runner, name, linux_only)
    monkeypatch.setenv("VERIFY_WAIT_SECONDS", "1")
    ran, command = _touch(tmp_path)
    # Held the way this system's queue holds it (msvcrt on Windows, flock
    # elsewhere: machine_queue), not with fcntl: Windows has none, and
    # sys.platform is faked above, so it cannot pick the branch.
    if not runner.WINDOWS:
        # Off Windows the lock is flock; a host without fcntl (a Windows
        # check run on Linux with fcntl blocked) cannot hold it at all.
        pytest.importorskip("fcntl", reason="fcntl.flock is POSIX only; runs on Linux and macOS")
    with runner.machine_queue(runner.LOCK):
        assert runner.queue_command(command, 60, lane="light") == 124
    assert not ran.exists()
    assert runner.queue_command(command, 60, lane="light") == 0 and ran.exists()


# The bridge to the machine's test hub (the operator, 7 Dec: «1, делим машину
# по измеренным ресурсам»). A stand-in hub over HTTP: the real one lives in
# another repository and is not on CI.

class _StubHub:
    def __init__(self, answers):
        import http.server
        import json as _json
        import threading

        self.calls, self.answers = [], list(answers)
        hub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                hub.calls.append((self.path, None))
                answer = hub.answers.pop(0)
                data = answer if isinstance(answer, bytes) else _json.dumps(answer).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):  # noqa: N802 - the http.server hook
                body = _json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                hub.calls.append((self.path, body))
                if self.path.endswith("/release"):
                    answer = {"id": "ls_test", "state": "released"}
                else:
                    answer = hub.answers.pop(0) if len(hub.answers) > 1 else hub.answers[0]
                if answer is None:  # silent: close without an answer
                    self.close_connection = True
                    return
                if isinstance(answer, int):
                    self.send_error(answer)
                    return
                data = _json.dumps(answer).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def paths(self):
        return [path for path, _ in self.calls]

    def released(self, lease="ls_test"):
        """What the runner said when it gave the slot back: the body of its one release.

        Not "the last call": the runner's heartbeat thread may have a call on its way when
        the job ends, and on a slow machine the hub takes it after the release. Whatever
        follows the release is a heartbeat and nothing else."""
        path = f"/api/slots/{lease}/release"
        calls = list(self.calls)
        at = [number for number, (called, _) in enumerate(calls) if called == path]
        assert len(at) == 1, [called for called, _ in calls]
        late = [called for called, _ in calls[at[0] + 1:]]
        assert all(called == f"/api/slots/{lease}/heartbeat" for called in late), late
        return calls[at[0]][1]

    def since(self, before, lease="ls_test"):
        """What the runner asked the hub after its first ``before`` calls, a heartbeat of the
        slot it held before apart: one that was on its way when that job ended may be taken
        any time later, and it is no new question to the hub. "The hub is not asked" is
        ``since(before) == []`` — not a count of the calls that stands still."""
        return [called for called, _ in list(self.calls)[before:] if called != f"/api/slots/{lease}/heartbeat"]

    def close(self):
        self.server.shutdown()


GRANTED = {"id": "ls_test", "state": "granted", "wait_s": 0.0,
           "env": {"HUB_LEASE": "ls_test", "VERIFY_TEST_FROM_HUB": "yes", "LD_PRELOAD": "/nowhere.so"},
           "unset": ["VERIFY_TEST_DROPPED", "HOME"]}
WAITING = {"id": "ls_test", "state": "waiting", "position": 1, "reason": "CPU: needs 4 cores"}


@pytest.mark.parametrize(("env", "expected"), [
    ({"SP_AGENT_ID": "oc-3456abcd", "CLAUDE_CODE_SESSION_ID": "a1234567-example"}, "oc-3456abcd"),
    ({"CLAUDE_CODE_SESSION_ID": "b1234567-1234-4321-9876-c2abcdef4321"}, "cc-b1234567"),
    ({"CODEX_THREAD_ID": "019b0000-0000-7000-8000-10001234abcd"}, "codex-1234abcd"),
    ({"CODEX_THREAD_ID": "019b0000-0000-7000-8000-10004321dcba"}, "codex-4321dcba"),
])
def test_hub_request_keeps_terminal_and_agent_separate(monkeypatch, tmp_path, stub_hub, env, expected):
    for key in runner.HUB_WHO_ENV:
        monkeypatch.delenv(key, raising=False)
    started = tmp_path / "self"
    started.mkdir()
    (started / "environ").write_bytes(b"SP_TERMINAL=t12341234\0PRIVATE_VALUE=private\0")
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    identity = runner.hub_identity
    monkeypatch.setattr(runner, "hub_identity", lambda: identity(tmp_path))
    hub = stub_hub(GRANTED)
    for path in ("/api/slots/request", "/api/admit"):
        runner.hub_call(path, {"owner": "business-as-usual", "pid": 123})
        assert hub.calls[-1] == (path, {"owner": "business-as-usual", "pid": 123,
                                        "who": {"SP_TERMINAL": "t12341234", **env},
                                        "terminal_id": "t12341234", "agent_id": expected})
    runner.hub_call("/api/slots/ls_test/heartbeat", {})
    assert hub.calls[-1][1] == {}


def test_hub_identity_without_session_sends_parent_names(monkeypatch, tmp_path):
    for key in runner.HUB_WHO_ENV:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("SP_TERMINAL", "t11112222")
    monkeypatch.setattr(runner.os, "getppid", lambda: 100)
    for pid, name, parent in [(100, "sh (wrapper)", 99), (99, "codex", 98)]:
        folder = tmp_path / str(pid)
        folder.mkdir()
        (folder / "stat").write_text(f"{pid} ({name}) S {parent} 0", encoding="utf-8")
    assert runner.hub_identity(tmp_path) == {
        "who": {"SP_TERMINAL": "t11112222"}, "terminal_id": "t11112222",
        "chain": [[100, "sh (wrapper)"], [99, "codex"]]}


@pytest.fixture
def stub_hub(monkeypatch):
    hubs = []

    def start(*answers):
        hub = _StubHub(answers)
        hubs.append(hub)
        monkeypatch.setenv("VERIFY_HUB_URL", hub.url)
        return hub

    for name in ("VERIFY_NEED_CPUS", "VERIFY_NEED_MIB", "VERIFY_HUB"):
        monkeypatch.delenv(name, raising=False)  # a run that sets them must not change the expected need
    monkeypatch.setattr(runner, "HUB_POLL_S", 0.05)
    monkeypatch.setattr(runner, "HUB_BEAT_S", 0.05)
    monkeypatch.setattr(runner, "SCREEN_GUARD_S", 0.05)
    yield start
    for hub in hubs:
        hub.close()


@pytest.mark.skipif(sys.platform != "linux", reason="the local Linux queue uses user scopes")
@pytest.mark.parametrize("via_hub", [False, True])
def test_unavailable_scope_manager_releases_admission_before_start(tmp_path, monkeypatch, stub_hub, capsys, via_hub):
    # A sandbox without a user bus cannot have started the workload. Starting
    # its guardian here would retry cleanup of a nonexistent scope forever.
    systemctl = tmp_path / "systemctl"
    systemctl.write_text("#!/bin/sh\necho 'Failed to connect to bus: Permission denied' >&2\nexit 1\n")
    systemctl.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setattr(runner, "local_linux", lambda: True)
    monkeypatch.setattr(runner, "available_mib", lambda: 65536)
    monkeypatch.setattr(runner, "guarded_run", lambda *args: pytest.fail("started a guardian"))
    hub = stub_hub(GRANTED) if via_hub else None
    if not via_hub:
        monkeypatch.setenv("VERIFY_HUB", "0")
    assert runner.queue_command([sys.executable, "-c", "pass"], timeout=10) == 1
    assert "Failed to connect to bus" in capsys.readouterr().err
    assert runner.testhub.snapshot() == []
    if hub:
        assert hub.released()["exit"] == 1
    else:
        with runner.machine_queue(runner.LOCK, deadline=time.monotonic() + 1):
            pass


def _echo_env(tmp_path, *names):
    out = tmp_path / "env.txt"
    code = "import os; open(%r, 'w').write(repr({k: os.environ.get(k) for k in %r}))" % (str(out), names)
    return out, [sys.executable, "-c", code]


@pytest.mark.skipif(sys.platform != "linux", reason="the ticket order reads /proc (Linux)")
def test_a_granted_slot_runs_beside_the_lock_holder_and_is_released(monkeypatch, tmp_path, stub_hub):
    import ast
    import json
    _scoped_without_systemd(monkeypatch)
    monkeypatch.setattr(runner, "available_mib", lambda: 20000)
    monkeypatch.setenv("VERIFY_WAIT_SECONDS", "5")
    monkeypatch.setenv("VERIFY_TEST_DROPPED", "was here")
    hub = stub_hub(GRANTED)
    out, command = _echo_env(tmp_path, "HUB_LEASE", "VERIFY_TEST_FROM_HUB", "VERIFY_TEST_DROPPED", "VERIFY_LANE_RUN",
                             "VERIFY_FLOOR_MIB", "LD_PRELOAD", "HOME")
    with runner.machine_queue(runner.LOCK):  # another agent's heavy job holds the lock
        assert runner.queue_command(command, 60) == 0
    seen = ast.literal_eval(out.read_text())
    # The hub may set or unset only the names a test run reads from it;
    # LD_PRELOAD and HOME are left as they were.
    assert seen == {"HUB_LEASE": "ls_test", "VERIFY_TEST_FROM_HUB": "yes", "VERIFY_TEST_DROPPED": None,
                    "VERIFY_LANE_RUN": "slot", "VERIFY_FLOOR_MIB": str(runner.NEED_MIB + runner.SCREEN_MIB),
                    "LD_PRELOAD": os.environ.get("LD_PRELOAD"), "HOME": os.environ.get("HOME")}
    request = hub.calls[0][1]
    assert hub.paths()[0] == "/api/slots/request"
    assert (request["cpu"], request["mem_mib"], request["priority"], request["kind"]) == (4.0, 4096, "normal", "script")
    assert request["pid"] == os.getpid() and "--" not in request["command"]
    assert hub.released()["exit"] == 0
    rows = [json.loads(line) for line in runner.testhub.log_path().read_text().splitlines()]
    assert [r["event"] for r in rows if r.get("lease") == "ls_test"] == ["enqueue", "start", "end"]
    assert rows[-1]["exit"] == 0 and rows[0]["via"] == "hub"


@pytest.mark.skipif(sys.platform != "linux", reason="the ticket order reads /proc (Linux)")
def test_a_job_waits_in_the_hub_then_runs(monkeypatch, tmp_path, stub_hub):
    _scoped_without_systemd(monkeypatch)
    monkeypatch.setattr(runner, "available_mib", lambda: 20000)
    monkeypatch.setenv("VERIFY_WAIT_SECONDS", "5")
    hub = stub_hub(WAITING, WAITING, GRANTED)
    ran, command = _touch(tmp_path)
    assert runner.queue_command(command, 60) == 0 and ran.exists()
    assert hub.paths()[:3] == ["/api/slots/request", "/api/slots/ls_test/heartbeat", "/api/slots/ls_test/heartbeat"]


@pytest.mark.skipif(sys.platform != "linux", reason="the ticket order reads /proc (Linux)")
@pytest.mark.parametrize("answers", [
    pytest.param((None,), id="the hub does not answer"),
    pytest.param(({"error": "cpu: a number"},), id="the hub refuses"),
    pytest.param((WAITING, {"id": "ls_test", "state": "withdrawn", "reason": "x"}), id="the hub ends the request"),
    pytest.param((WAITING, None), id="the hub falls silent while the job waits"),
])
def test_without_a_slot_the_job_takes_the_lock_as_before(monkeypatch, tmp_path, stub_hub, answers):
    import json
    _scoped_without_systemd(monkeypatch)
    monkeypatch.setattr(runner, "available_mib", lambda: 20000)
    monkeypatch.setattr(runner, "HUB_SILENT_S", 0.2)
    monkeypatch.setenv("VERIFY_WAIT_SECONDS", "4")
    stub_hub(*answers)
    ran, command = _touch(tmp_path)
    # Runs, through the lock, before its wait deadline (a job that waited it
    # out returns 124): the hub's silence or refusal hands the job to the lock.
    assert runner.queue_command(command, 60) == 0 and ran.exists()
    rows = [json.loads(line) for line in runner.testhub.log_path().read_text().splitlines()]
    assert [r for r in rows if r["event"] == "enqueue" and "via" not in r], "the lock path ran"


@pytest.mark.skipif(sys.platform != "linux", reason="the ticket order reads /proc (Linux)")
def test_the_light_lane_declares_its_own_need_and_verify_hub_0_skips_the_hub(monkeypatch, tmp_path, stub_hub):
    _scoped_without_systemd(monkeypatch)
    monkeypatch.setattr(runner, "available_mib", lambda: 20000)
    hub = stub_hub(GRANTED)
    _, command = _touch(tmp_path)
    assert runner.queue_command(command, 60, lane="light") == 0
    assert (hub.calls[0][1]["cpu"], hub.calls[0][1]["mem_mib"]) == (2.0, 2048)
    monkeypatch.setenv("VERIFY_NEED_CPUS", "6")
    monkeypatch.setenv("VERIFY_NEED_MIB", "6144")
    assert runner.queue_command(command, 60) == 0
    # The last request (heartbeats of the running job may come after it).
    asked = [body for path, body in hub.calls if path == "/api/slots/request"][-1]
    assert (asked["cpu"], asked["mem_mib"]) == (6.0, 6144)
    before = len(hub.calls)
    monkeypatch.setenv("VERIFY_HUB", "0")
    assert runner.queue_command(command, 60) == 0 and hub.since(before) == []


@pytest.mark.skipif(sys.platform != "linux", reason="the ticket order reads /proc (Linux)")
def test_below_2_gib_available_the_queue_goes_back_to_one_heavy_job(monkeypatch, tmp_path, stub_hub):
    import json
    _scoped_without_systemd(monkeypatch)
    hub = stub_hub(GRANTED)
    monkeypatch.setattr(runner, "available_mib", lambda: runner.SCREEN_MIB - 1)
    command = [sys.executable, "-c", "import time; time.sleep(0.5)"]
    assert runner.queue_command(command, 60) == 0
    mark = runner.hub_off_mark()
    assert mark.exists() and json.loads(mark.read_text())["available_mib"] == runner.SCREEN_MIB - 1
    rows = [json.loads(line) for line in runner.testhub.log_path().read_text().splitlines()]
    assert any(r["event"] == "screen-guard" for r in rows)
    # From now on: the lock, one heavy job at a time; the hub is not asked.
    monkeypatch.setattr(runner, "available_mib", lambda: 20000)
    before = len(hub.calls)
    monkeypatch.setenv("VERIFY_WAIT_SECONDS", "2")
    ran, command = _touch(tmp_path)
    with runner.machine_queue(runner.LOCK):
        assert runner.queue_command(command, 60) == 124
    assert {path.partition("?")[0] for path, _ in hub.calls[before:]} <= {"/api/machine"} and not ran.exists()
    monkeypatch.setattr(sys, "argv", ["verify.py", "hub-on"])
    assert runner.main() == 0 and not mark.exists()


NOW = 1_800_000_000.0


def _guard_events():
    import json
    path = runner.testhub.log_path()
    rows = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
    return [r["event"] for r in rows if r["event"].startswith("screen-guard")]


def _mark(**fields):
    import json
    mark = runner.hub_off_mark()
    mark.parent.mkdir(parents=True, exist_ok=True)
    mark.write_text(json.dumps({"at": NOW - 3600, "available_mib": 1918, **fields}))
    return mark


def _samples(monkeypatch, *samples):
    """The clock stands still, and the hub's history holds these (seconds ago, MiB available)."""
    total = 32768
    answer = {"now": {"mem_total_mib": total}, "series": {
        "ts": [NOW - ago for ago, _ in samples], 
        "mem_used_pct": [None if mib is None else 100 * (1 - mib / total) for _, mib in samples]}}
    monkeypatch.setattr(runner.time, "time", lambda: NOW)
    monkeypatch.setattr(runner, "hub_call", lambda path, body, timeout=3: answer)


def _calm(seconds=615, mib=12000):
    return [(ago, mib) for ago in range(seconds, -1, -5)]


def test_ten_calm_minutes_lift_the_screen_guard(monkeypatch, capsys):
    mark = _mark()
    _samples(monkeypatch, *_calm())
    assert "above 6 GiB for 10 of 10 min" in runner.slots_off() and mark.exists(), "only a queued job lifts"
    assert runner.slots_off(lift=True) == "" and not mark.exists()
    assert _guard_events() == ["screen-guard-lifted"]
    assert "slots are on again" in capsys.readouterr().out


@pytest.mark.parametrize(("samples", "last_low", "says"), [
    pytest.param([*_calm()[:80], (217, 6144), *_calm()[80:]], 3600, "for 3 of 10 min", id="one low sample"),
    pytest.param(_calm(), 300, "for 4 of 10 min", id="samples before the last low reading do not count"),
    pytest.param(_calm(590), 3600, "for 9 of 10 min", id="the history is too short"),
    pytest.param([], 3600, "cannot tell", id="an empty history"),
    pytest.param([(ago + 31, mib) for ago, mib in _calm()], 3600, "cannot tell", id="the newest sample is old"),
    pytest.param([s for s in _calm() if not 200 < s[0] < 265], 3600, "cannot tell", id="a gap"),
    pytest.param([(ago, None if 200 < ago < 265 else mib) for ago, mib in _calm()], 3600, "cannot tell",
                 id="a minute without readings"),
    pytest.param([(615, 12000), (0, 12000)], 3600, "cannot tell", id="two samples far apart"),
])
def test_the_screen_guard_stays_without_ten_calm_minutes(monkeypatch, samples, last_low, says):
    mark = _mark(last_low=NOW - last_low)
    _samples(monkeypatch, *samples)
    assert says in runner.slots_off(lift=True) and mark.exists()
    assert _guard_events() == []


def test_one_sample_without_a_reading_does_not_hold_the_mark(monkeypatch):
    mark = _mark()
    _samples(monkeypatch, *[(ago, None if ago == 300 else mib) for ago, mib in _calm()])
    assert runner.slots_off(lift=True) == "" and not mark.exists()


def test_status_answers_soon_while_the_hub_is_silent(monkeypatch, capsys):
    """The hub shows this line itself: it exits 0 with one line, and asks for the history with a short wait."""
    mark = _mark()
    waits = []
    monkeypatch.setattr(runner, "hub_call", lambda path, body, timeout=3: waits.append(timeout))
    monkeypatch.setattr(sys, "argv", ["verify.py", "status"])
    assert runner.main() == 0 and mark.exists() and waits == [1]
    line, = capsys.readouterr().out.splitlines()
    assert line.startswith("Slots OFF since") and "the hub does not answer, cannot tell" in line


@pytest.mark.parametrize("answer", [None, {}, {"now": {}, "series": {}},
                                    {"now": {"mem_total_mib": 9}, "series": {"ts": [1], "mem_used_pct": []}}])
def test_the_screen_guard_stays_when_the_history_cannot_be_read(monkeypatch, answer):
    mark = _mark()
    monkeypatch.setattr(runner, "hub_call", lambda path, body, timeout=3: answer)
    assert "cannot tell" in runner.slots_off(lift=True) and mark.exists()


@pytest.mark.parametrize("text", ["{", "[]", '{"at": 1e30}'])
def test_an_unreadable_mark_stays(monkeypatch, text):
    mark = _mark()
    mark.write_text(text)
    _samples(monkeypatch, *_calm())
    assert "cannot be read" in runner.slots_off(lift=True) and mark.exists()


def test_a_lift_leaves_a_mark_renewed_meanwhile(monkeypatch):
    mark = _mark()
    _samples(monkeypatch, *_calm())
    calm = runner.calm_seconds

    def renewed(last_low):
        seconds = calm(last_low)
        _mark(last_low=NOW)
        return seconds

    monkeypatch.setattr(runner, "calm_seconds", renewed)
    assert runner.slots_off(lift=True) and mark.exists()
    assert _guard_events() == []


def test_the_screen_guard_renews_its_mark_and_watches_on_after_a_lift(monkeypatch):
    """One job's guard, one reading a step: low, low again, lifted by another job, calm, low."""
    clock = [NOW]
    monkeypatch.setattr(runner.time, "time", lambda: clock[0])
    readings = iter([1900, 1800, 20000, 1700])
    monkeypatch.setattr(runner, "available_mib", lambda: next(readings))
    seen = []

    class Steps:
        def wait(self, _seconds):
            seen.append(runner.read_mark())
            if len(seen) == 3:
                runner.hub_off_mark().unlink()
            clock[0] += 10
            return len(seen) == 5

    runner.screen_guard(Steps(), {"job": "j"})
    first, renewed, calm, again = seen[1:]
    assert (first["at"], first["last_low"], first["available_mib"]) == (NOW + 10, NOW + 10, 1900)
    assert (renewed["at"], renewed["last_low"], renewed["available_mib"]) == (NOW + 10, NOW + 20, 1900)
    assert calm is None and again["at"] == again["last_low"] == NOW + 40
    assert _guard_events() == ["screen-guard", "screen-guard"]


@pytest.mark.skipif(sys.platform != "linux", reason="the ticket order reads /proc (Linux)")
def test_the_job_that_lifts_the_mark_takes_a_slot(monkeypatch, tmp_path, stub_hub):
    _scoped_without_systemd(monkeypatch)
    monkeypatch.setattr(runner, "available_mib", lambda: 20000)
    hub = stub_hub(GRANTED)
    mark = _mark()
    monkeypatch.setattr(runner, "calm_seconds", lambda last_low: 600)
    ran, command = _touch(tmp_path)
    assert runner.queue_command(command, 60) == 0 and ran.exists() and not mark.exists()
    assert hub.paths()[0] == "/api/slots/request"


def test_status_says_why_slots_are_off_and_leaves_the_mark(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["verify.py", "status"])
    assert runner.main() == 0 and capsys.readouterr().out == "Slots on\n"
    mark = _mark()
    since = time.strftime("%H:%M", time.localtime(NOW - 3600))
    _samples(monkeypatch, *_calm(240))
    assert runner.main() == 0 and mark.exists()
    assert capsys.readouterr().out == f"Slots OFF since {since} (1918 MiB); above 6 GiB for 4 of 10 min\n"


def test_a_slot_scope_is_capped_at_what_the_job_declared(monkeypatch):
    monkeypatch.setattr(runner.os, "sched_getaffinity", lambda _pid: set(range(14)), raising=False)
    command = runner.scoped_command(["true"], 60, "slot", runner.ResourceLimits(4, 4096, 0, 1024))
    assert "MemoryMax=4096M" in command and "CPUQuota=400%" in command and "MemorySwapMax=0M" in command
    assert ",".join(map(str, range(14))) in command  # the hub counts the sum; no core numbers


def _clear_runner_env(monkeypatch):
    # Keep the queue and OS environment. A surrounding pytest, CI job or
    # developer shell must not decide whether this invented command redirects.
    for key in tuple(os.environ):
        if key in ("CI", "TZ", "BROWSER") or key.startswith(
                ("PYTEST", "PYTHON", "HYPOTHESIS", "COV", "NODE_", "VITE", "PW", "PLAYWRIGHT_", "ELECTRON_", "SP_")):
            monkeypatch.delenv(key)


@pytest.mark.parametrize(("area", "command", "kind", "args", "redirect"), [
    ("backend", ["python3", "-m", "pytest", "-n2", "tests"], "pytest", ["-n2", "tests"], True),
    ("backend", [str(ROOT / "backend/.venv/Scripts/python.exe"), "-m", "pytest", "-q"], "pytest", ["-q"], True),
    ("backend", ["pytest", "--junitxml=report.xml"], "pytest", ["--junitxml=report.xml"], False),
    ("frontend", ["npm", "test", "--", "one.test.ts"], "vitest", ["run", "one.test.ts"], True),
    ("frontend", ["npx", "playwright", "test"], "playwright", ["test"], True),
    ("desktop", ["npm", "run", "e2e"], "electron", [], True),
    ("desktop", ["npm", "run", "e2e:x11"], "electron", ["--private-x11"], False),
    ("desktop", ["node", "--test", "one.js"], "node-test", ["one.js"], True),
    ("frontend", ["npm", "run", "build"], "build", [], False),
])
def test_admit_recognizes_queue_commands(monkeypatch, area, command, kind, args, redirect):
    _clear_runner_env(monkeypatch)
    monkeypatch.chdir(ROOT / area)
    assert runner.queue_admit.suite(command, ROOT) == (kind, args, ROOT / area, redirect)
    assert runner.queue_admit.suite(["echo", "playwright", "e2e"], ROOT) is None


@pytest.mark.parametrize("first", ["now", "wait", "refused", "disconnect", "lost_waiter"])
def test_admit_runs_in_exactly_one_slot(monkeypatch, stub_hub, capsys, first):
    _scoped_without_systemd(monkeypatch)
    monkeypatch.setattr(runner, "available_mib", lambda: 20000)
    granted = {**GRANTED, "env": {"VERIFY_HUB_SLOT": "hub-ls_test"}}
    waiting = {"wait": True, "slot_request": "ls_first", "reason": "short lane busy"}
    response = {"now": {"run": "now", "slot": granted}, "wait": {**waiting, "slot_request": "ls_test"},
                "lost_waiter": waiting, "refused": 400, "disconnect": None}[first]
    hub = stub_hub(response, *([None] if first == "lost_waiter" else []), granted)
    calls = []
    def run(lock, entry, env, argv, timeout):
        calls.append((env["VERIFY_HUB_SLOT"], argv[1:]))
        return 7
    monkeypatch.setattr(runner, "guarded_run", run)
    assert runner.queue_command(["pytest", "-q"], 40, priority="publish", lane="light") == 7
    fallback = first in ("refused", "disconnect", "lost_waiter")
    assert calls == [(str(os.getpid()) if fallback else "hub-ls_test", ["-q"])]
    path, body = hub.calls[0]
    assert (path, body["purpose"], body["args"], body["light"]) == ("/api/admit", "merge", ["-q"], True)
    assert (body["timeout_s"], body["allow_redirect"]) == (40, False)
    assert ("/api/slots/request" in hub.paths()) == fallback
    if first == "lost_waiter":
        assert hub.paths().index("/api/slots/ls_first/release") < hub.paths().index("/api/slots/request")
    if first == "wait":
        assert "short lane busy" in capsys.readouterr().out
    assert hub.released() == {"exit": 7, "reason": "done"}


@pytest.mark.parametrize("state, code, output", [("done", 17, b"test output\n"), ("reused", 0, b"")])
def test_admit_redirect_relays_output_and_exit_without_local_run(monkeypatch, stub_hub, capfd, state, code, output):
    _clear_runner_env(monkeypatch)
    monkeypatch.chdir(ROOT / "backend")
    _scoped_without_systemd(monkeypatch)
    hub = stub_hub({"redirect": "run_42", "joined": True}, output,
                   {"state": state, "exit": code, "notice": "reused from run_3" if state == "reused" else ""})
    assert runner.queue_command(["pytest", "-q"]) == code
    assert hub.paths() == ["/api/admit", "/api/runs/run_42/log?follow=1", "/api/runs/run_42"]
    assert hub.calls[0][1]["allow_redirect"] and hub.calls[0][1]["reuse"]
    assert (output.decode() if output else "reused from run_3") in capfd.readouterr().out


def test_admit_runs_pytest_environment_selection_locally(monkeypatch, tmp_path, stub_hub):
    _clear_runner_env(monkeypatch)
    backend = tmp_path / "backend"
    backend.mkdir()
    (backend / "pyproject.toml").write_text("[tool.pytest.ini_options]\n", encoding="utf-8")
    (backend / "test_suite.py").write_text("def test_smoke(): pass\ndef test_rest(): assert False\n", encoding="utf-8")
    monkeypatch.chdir(backend)
    monkeypatch.setattr(runner, "REPO", tmp_path)
    _scoped_without_systemd(monkeypatch)
    monkeypatch.setattr(runner, "available_mib", lambda: 20000)
    assert runner.queue_admit.suite(["pytest", "-q"], tmp_path).allow_redirect
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k smoke")
    reuse = Mock(wraps=runner.queue_admit.reuse_command)
    monkeypatch.setattr(runner.queue_admit, "reuse_command", reuse)
    hub = stub_hub({"run": "now", "slot": {**GRANTED, "env": {"VERIFY_HUB_SLOT": "hub-ls_test"}},
                    "reused_failed": [{"source": "older hub", "tests": ["test_suite.py::test_smoke"]}]})
    assert runner.queue_command([sys.executable, "-m", "pytest", "-q"], 30) == 0
    path, body = hub.calls[0]
    assert (path, body["args"]) == ("/api/admit", ["-q"])
    assert (body["allow_redirect"], body["reuse"], body["in_slot"]) == (False, False, True)
    assert reuse.call_args.args[-1] is False
    assert hub.released()["exit"] == 0


@pytest.mark.parametrize("area,command,variable", [
    ("backend", ["pytest"], "PYTEST_PLUGINS"), ("backend", ["pytest"], "TZ"),
    ("frontend", ["npx", "vitest", "run"], "VITEST_MAX_THREADS"),
    ("frontend", ["npx", "playwright", "test"], "PLAYWRIGHT_TEST_BASE_URL"),
    ("desktop", ["node", "--test"], "NODE_OPTIONS"), ("desktop", ["npm", "run", "e2e"], "CI"),
])
def test_admit_keeps_runner_environment_local(monkeypatch, area, command, variable):
    _clear_runner_env(monkeypatch)
    monkeypatch.chdir(ROOT / area)
    monkeypatch.setenv(variable, "example")
    assert not runner.queue_admit.suite(command, ROOT).allow_redirect


def test_admit_keeps_nonstandard_config_local(monkeypatch, tmp_path):
    _clear_runner_env(monkeypatch)
    backend = tmp_path / "backend"
    tests = backend / "tests"
    tests.mkdir(parents=True)
    (backend / "pyproject.toml").write_text("[tool.pytest.ini_options]\n", encoding="utf-8")
    monkeypatch.chdir(backend)
    command = ["pytest", "tests"]
    assert runner.queue_admit.suite(command, tmp_path).allow_redirect
    assert not runner.queue_admit.suite([*command, "-c", "../custom.ini"], tmp_path).allow_redirect
    (tests / "pytest.ini").touch()
    assert not runner.queue_admit.suite(command, tmp_path).allow_redirect


@pytest.mark.parametrize("args, failed, code", [
    ([], False, 0), (["-k", "test_one_again"], False, 0), (["-k", "missing"], False, 5),
    (["-k", "test_one and not again"], False, 0), ([], True, 1),
    (["-n", "1", "-k", "test_one and not again"], False, 0),
])
def test_admit_reuses_only_exact_selected_pytest_ids(monkeypatch, tmp_path, stub_hub, args, failed, code):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "test_names.py").write_text(
        "def test_one(): assert False\n"
        "def test_one_again(): pass\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], check=True)
    subprocess.run(["git", "add", "test_names.py"], check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                    "-c", "commit.gpgSign=false", "commit", "-qm", "fixture"], check=True)
    tree = subprocess.check_output(["git", "rev-parse", "HEAD^{tree}"], text=True).strip()
    monkeypatch.setattr(runner.queue_admit, "suite", lambda *unused:
                        runner.queue_admit.Suite("pytest", args, tmp_path, True))
    monkeypatch.setattr(runner.testhub, "directory", lambda: tmp_path.parent / (tmp_path.name + "-registry"))
    _scoped_without_systemd(monkeypatch)
    monkeypatch.setattr(runner, "available_mib", lambda: 20000)
    monkeypatch.setenv("PYTEST_ADDOPTS", "")
    hub = stub_hub({"run": "now", "slot": {**GRANTED, "env": {"VERIFY_HUB_SLOT": "hub-ls_test"}},
                    "key": {"tree": tree}, "reused_failed" if failed else "reused":
                    [{"source": "invented report", "tests": ["test_names.py::test_one"]}]})
    # A real pytest starts here, once with a worker process: a loaded runner needs more than the
    # half minute this had. 124 is the queue's own "ran out of time", said as such.
    got = runner.queue_command([sys.executable, "-m", "pytest", "-q", *args], timeout=180)
    assert got != 124, "the inner pytest did not finish in 180 s"
    assert got == code
    assert hub.released()["exit"] == code



@pytest.mark.skipif(sys.platform != "linux", reason="the ticket order reads /proc (Linux)")
def test_a_job_queued_from_inside_a_queued_job_runs_in_its_slot(monkeypatch, tmp_path):
    """A job that itself queues (prereview run through the queue) used to wait
    for the lock or slot its own parent holds, forever."""
    import json
    monkeypatch.setattr(runner, "available_mib", lambda: 20000)
    monkeypatch.setenv("VERIFY_WAIT_SECONDS", "2")
    ran = tmp_path / "ran"
    inner = [sys.executable, "-c", f"open({str(ran)!r}, 'w').close()"]
    with runner.machine_queue(runner.LOCK):  # the parent holds the lock
        monkeypatch.setenv("VERIFY_HUB_SLOT", str(os.getpid()))  # this test process stands for the queue
        monkeypatch.setattr(runner.os, "getppid", lambda: os.getpid())
        assert runner.queue_command(inner, 60) == 0 and ran.exists()
    rows = [json.loads(line) for line in runner.testhub.log_path().read_text().splitlines()]
    assert rows[-1]["event"] == "nested" and rows[-1]["parent"] == str(os.getpid())


@pytest.mark.skipif(sys.platform != "linux", reason="the slot guardian check reads /proc (Linux)")
def test_nested_pytest_with_clean_env_does_not_queue_behind_the_next_heavy_job(tmp_path):
    """The outer queue owns the lock until the wrapper returns. Its pytest
    must finish before the second job can start, even across env -i."""
    import json

    # Private lock and registry. Keep the real CLI, ticket order and
    # docker_slot guardian, replacing only the user systemd manager.
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "systemctl").symlink_to("/bin/true")
    verify = scripts / "verify.py"
    verify.write_text(
        "from pathlib import Path\nimport runpy\n"
        f"main = runpy.run_path({str(ROOT / 'scripts/verify.py')!r})['main']\n"
        "group = Path(__file__).parents[1] / 'group'\n"
        "main.__globals__.update(current_cgroup=lambda: Path(group.read_text()) if group.exists() else Path('/'),\n"
        "    LOCK=Path(__file__).parents[1] / 'queue.lock',\n"
        "    local_linux=lambda: True, prepare_scopes=lambda: True,\n"
        "    scoped_command=lambda launch, timeout, lane: launch)\n"
        "raise SystemExit(main())\n", encoding="utf-8")
    backend = tmp_path / "backend"
    backend.mkdir()
    (backend / "test_slot.py").write_text(
        "import os\nfrom pathlib import Path\n"
        "def test_slot():\n"
        "    Path(__file__).with_name('marker').write_text(os.environ['VERIFY_HUB_SLOT'])\n", encoding="utf-8")
    parent = (
        "import os, sys, time\nfrom pathlib import Path\n"
        "Path('ready').touch()\n"
        "while not Path('go').exists(): time.sleep(.05)\n"
        "assert 'VERIFY_HUB_SLOT' not in os.environ\n"
        "os.execv(sys.executable, [sys.executable, 'scripts/verify.py', 'queue', '--',\n"
        "    sys.executable, '-m', 'pytest', '-q', 'backend/test_slot.py'])\n")
    env = {"HOME": str(tmp_path), "PATH": str(scripts) + os.pathsep + os.environ["PATH"],
           "VERIFY_HUB": "0", "VERIFY_MIN_AVAILABLE_MIB": "1", "VERIFY_WAIT_SECONDS": "45"}
    queue = [sys.executable, str(verify), "queue", "--timeout", "40", "--"]
    clean = ["env", "-i", *(f"{k}={v}" for k, v in env.items()), "VERIFY_WAIT_SECONDS=5"]
    log = tmp_path / ".slightly-parallel/test-hub/log.jsonl"
    with subprocess.Popen([*queue, *clean, sys.executable, "-c", parent], cwd=tmp_path, env=env) as first:
        for _ in range(200):
            if (tmp_path / "ready").exists() or first.poll() is not None:
                break
            time.sleep(.05)
        assert (tmp_path / "ready").exists()
        with subprocess.Popen([*queue, sys.executable, "-c", "pass"], cwd=tmp_path, env=env) as second:
            for _ in range(200):
                if log.read_text().count('"enqueue"') >= 2:
                    break
                time.sleep(.05)
            (tmp_path / "group").write_text(runner.scope_name(first.pid))
            (tmp_path / "go").touch()
            assert first.wait(timeout=45) == 0
            assert second.wait(timeout=45) == 0
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    assert [r["event"] for r in rows] == ["enqueue", "start", "enqueue", "nested", "end", "start", "end"]
    assert rows[3]["parent"] == (backend / "marker").read_text() == str(first.pid)


@pytest.mark.skipif(sys.platform != "linux", reason="the ticket order reads /proc (Linux)")
def test_a_slot_number_counts_only_as_a_live_ancestor(monkeypatch):
    monkeypatch.setenv("VERIFY_HUB_SLOT", "999999999")  # a stale number: not this process's queue
    assert not runner.queued_parent()
    monkeypatch.setenv("VERIFY_HUB_SLOT", str(os.getppid()))  # the process that started this one
    assert runner.queued_parent()
    monkeypatch.setenv("VERIFY_HUB_SLOT", "hub-ls_test")  # a lease or a harness's mark
    assert runner.queued_parent()
    monkeypatch.delenv("VERIFY_HUB_SLOT")
    assert not runner.queued_parent()


@pytest.mark.parametrize("cancel", ["external", "outer_timeout", "nested_timeout"])
def test_nested_queue_cancellation_stops_the_workload_and_its_child(tmp_path, cancel):
    marker = tmp_path / "ready"
    grandchild = (
        "import os, signal, sys, time; from pathlib import Path; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "Path(sys.argv[1]).write_text(str(os.getppid()) + ' ' + str(os.getpid())); time.sleep(60)"
    )
    workload = "import subprocess, sys; sys.exit(subprocess.call(sys.argv[1:]))"
    cmd = _queued_command(tmp_path / "lock", "--timeout", "8" if cancel == "nested_timeout" else "60",
                          "--", sys.executable, "-c", workload, sys.executable, "-c", grandchild, str(marker))
    env = {**os.environ, "VERIFY_HUB_SLOT": "test-slot"}
    if cancel == "outer_timeout":
        # The real outer timer, using the hosted runner's unscoped lock path.
        cmd = _queued_command(tmp_path / "lock", "--timeout", "8", "--", *cmd)
        del env["VERIFY_HUB_SLOT"]
        env["GITHUB_ACTIONS"] = "true"
    launcher = subprocess.Popen(cmd, env=env,
                                start_new_session=not runner.WINDOWS)
    processes = []
    try:
        deadline = time.monotonic() + 15
        while not (marker.exists() and marker.stat().st_size) and time.monotonic() < deadline:
            time.sleep(0.02)
        processes = [psutil.Process(int(pid)) for pid in marker.read_text().split()]
        if cancel == "external":
            if runner.WINDOWS:
                launcher.terminate()
            else:
                os.killpg(launcher.pid, signal.SIGTERM)
        code = launcher.wait(timeout=15)
        if cancel != "external":
            assert code == 124
        deadline = time.monotonic() + 8
        while any(_running(p) for p in processes) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not any(_running(p) for p in processes)
    finally:
        for p in processes:
            if _running(p):
                p.kill()
        if launcher.poll() is None:
            launcher.kill()
        launcher.wait(timeout=5)
