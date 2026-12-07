"""The terminal verification pilot's dispatch and result contracts."""

from __future__ import annotations

import importlib.util
from pathlib import Path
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

    def running(process):
        try:
            return process.is_running() and process.status() != psutil.STATUS_ZOMBIE
        except psutil.NoSuchProcess:
            return False

    try:
        deadline = time.monotonic() + 10
        while (not marker.exists() or not marker.stat().st_size) and time.monotonic() < deadline:
            time.sleep(0.01)
        descendant = psutil.Process(int(marker.read_text()))
        runner.stop_process(child)
        deadline = time.monotonic() + 2
        while running(descendant) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not running(descendant)
    finally:
        if descendant is not None and running(descendant):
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
    # These tests are about the lock; the machine's real free memory must not
    # decide them (the memory floor has its own tests). The floor is checked
    # before the lock since tk_f6cf2e16, so a busy machine would hold them.
    wrapper = (
        "import os, runpy, sys; from pathlib import Path; "
        "os.environ.setdefault('VERIFY_MIN_AVAILABLE_MIB', '1'); "
        "main = runpy.run_path(sys.argv.pop(1))['main']; "
        "lock = Path(sys.argv.pop(1)); main.__globals__['LOCK'] = lock; "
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
    monkeypatch.setattr(runner, "stop_scope", lambda: None)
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


# The queue's order (tk_f6cf2e16): waiters leave tickets, the memory wait is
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
    monkeypatch.setattr(runner, "stop_scope", lambda: None)
    monkeypatch.setattr(runner, "wait_for_memory", lambda deadline, entry=None: False)
    monkeypatch.setattr(runner, "scoped_command", lambda launch, timeout: launch)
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
    monkeypatch.setattr(runner, "queue_command", lambda command, timeout, priority: seen.update(p=priority) or 0)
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
