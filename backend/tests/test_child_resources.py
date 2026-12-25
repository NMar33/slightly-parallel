"""What a child process used, in the record of its end: its own numbers, once, whoever waits for it."""
from __future__ import annotations

import gc
import os
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from backend import request_profile, ultralog

LINUX = sys.platform.startswith("linux")
POSIX = os.name == "posix"
MB = 1024 * 1024
RUSAGE = {"cpu_user_ms", "cpu_system_ms", "minor_faults_count", "major_faults_count", "vol_switches_count", "invol_switches_count"}
IO = {"read_logical_bytes", "write_logical_bytes", "read_physical_bytes", "write_physical_bytes", "write_cancelled_bytes"}

# Writes so many MB, then burns until the whole process has used so much CPU: the truth is the child's own clock.
LOAD = """
import os, sys, time
with open(sys.argv[3], "wb", buffering=0) as out:
    for _ in range(int(sys.argv[2])):
        out.write(b"x" * 1048576)
while time.process_time() < float(sys.argv[1]):
    pass
"""


def load(cpu_s: float, mb: int, path) -> list[str]:
    return [sys.executable, "-I", "-S", "-c", LOAD, str(cpu_s), str(mb), str(path)]


def python(code: str) -> list[str]:
    return [sys.executable, "-I", "-S", "-c", code]


@pytest.fixture
def rows(monkeypatch):
    """The records, in memory. The writer's part, looking after dropped children, is called by the test."""
    kept: list[dict] = []
    recorder = SimpleNamespace(emit=lambda kind, **fields: kept.append({"kind": kind, **fields}), git_projects={}, git_label_key=b"test")
    monkeypatch.setattr(ultralog, "_recorder", recorder)
    monkeypatch.setattr(subprocess, "Popen", ultralog._MeasuredProcess)
    yield kept
    for _ in range(3000):
        ultralog._reap_abandoned(recorder, False)  # type: ignore[arg-type]
        if not ultralog._abandoned:
            return
        time.sleep(0.01)
    raise AssertionError("a child of this test is still running")


def ends(rows: list[dict]) -> list[dict]:
    return [row for row in rows if row["kind"] == "subprocess" and row["phase"] == "exit"]


def look_until(rows: list[dict], count: int) -> None:
    """Be the writer, until so many children have ended."""
    for _ in range(3000):
        ultralog._reap_abandoned(ultralog.current_recorder(), False)  # type: ignore[arg-type]
        if len(ends(rows)) >= count:
            return
        time.sleep(0.01)
    raise AssertionError(f"{len(ends(rows))} of {count} exit records")


def assert_used(row: dict, cpu_s: float, mb: int) -> None:
    # CPU: never less than the child burnt (its clock and the kernel's round apart by a few ms), and little more, its way out.
    assert cpu_s * 1000 - 10 <= row["cpu_user_ms"] + row["cpu_system_ms"] <= cpu_s * 1000 + 150
    if LINUX:
        assert row["io_missed"] is False
        assert mb * MB <= row["write_logical_bytes"] <= mb * MB + 4096
        assert row["read_logical_bytes"] > 0 and row["write_physical_bytes"] >= 0 and row["write_cancelled_bytes"] >= 0
    else:
        assert not (IO | {"io_missed"}) & row.keys()


@pytest.mark.skipif(not POSIX, reason="Windows has no wait4: a child's use is not measured there")
def test_a_child_that_burns_and_writes_a_known_amount_has_it_in_its_record(rows, tmp_path):
    subprocess.run(load(0.3, 5, tmp_path / "out"), check=True)
    row, = ends(rows)
    assert_used(row, 0.3, 5)
    assert (row["status"], row["exit_code"], row["schema"]) == (0, 0, 1) and RUSAGE <= row.keys()


@pytest.mark.skipif(not POSIX, reason="Windows has no wait4: a child's use is not measured there")
def test_children_that_run_together_keep_their_own_numbers(rows, tmp_path):
    amounts = {1: 0.3, 7: 0.1, 12: 0.6}
    threads = [threading.Thread(target=subprocess.run, args=(load(cpu, mb, tmp_path / str(mb)),)) for mb, cpu in amounts.items()]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    by_cpu = sorted(ends(rows), key=lambda row: row["cpu_user_ms"] + row["cpu_system_ms"])
    assert len(by_cpu) == 3
    for row, (mb, cpu) in zip(by_cpu, sorted(amounts.items(), key=lambda item: item[1])):
        assert_used(row, cpu, mb)


def test_a_dropped_child_is_recorded_once(rows):
    def drop(code: str) -> None:
        subprocess.Popen(python(code))

    drop("import sys; sys.stdin.close(); raise SystemExit(3)")
    held = subprocess.Popen(python("import sys; sys.stdin.read()"), stdin=subprocess.PIPE)
    pipe = held.stdin
    del held                                    # still running when nobody holds it any more
    gc.collect()
    look_until(rows, 1)
    assert [row["status"] for row in ends(rows)] == [3]
    assert pipe is not None
    pipe.close()
    look_until(rows, 2)
    subprocess.run(python("pass"), check=True)  # subprocess looks for its own forgotten children here
    ultralog._reap_abandoned(ultralog.current_recorder(), False)  # type: ignore[arg-type]
    assert [row["status"] for row in ends(rows)] == [3, 0, 0]
    assert all(RUSAGE <= row.keys() for row in ends(rows)) is POSIX


def test_the_writer_records_a_dropped_child_without_another_launch(tmp_path):
    with ultralog.Recorder(tmp_path / "log") as recorder, ultralog.configured(recorder):
        subprocess.Popen(python("raise SystemExit(5)"))
        for _ in range(3000):
            if not ultralog._abandoned:
                break
            time.sleep(0.01)
    assert [row["status"] for row in ends(list(ultralog.read(tmp_path / "log")))] == [5]


def test_a_child_that_outlives_the_log_goes_back_to_subprocess(tmp_path):
    with ultralog.Recorder(tmp_path / "log") as recorder, ultralog.configured(recorder):
        child = subprocess.Popen(python("import sys; sys.stdin.read()"), stdin=subprocess.PIPE)
        pipe, pid = child.stdin, child.pid
        del child
        gc.collect()
    assert not ultralog._abandoned and ends(list(ultralog.read(tmp_path / "log"))) == []
    assert pipe is not None
    pipe.close()
    if not POSIX:
        return
    for _ in range(3000):
        subprocess._cleanup()  # type: ignore[attr-defined]
        if not any(kept.pid == pid for kept in subprocess._active):  # type: ignore[attr-defined]
            return
        time.sleep(0.01)
    raise AssertionError("the child was never waited for")


@pytest.mark.skipif(not LINUX, reason="reads /proc, and only Linux opens a file per child")
def test_no_descriptor_stays_open(rows):
    # What stays open is the child's own file, so those are counted: another test's thread can open anything else.
    def open_accounts() -> int:
        found = 0
        for fd in os.listdir("/proc/self/fd"):
            try:
                found += os.readlink(f"/proc/self/fd/{fd}").endswith("/io")
            except OSError:
                pass
        return found

    before = open_accounts()
    alive = subprocess.Popen(python("import sys; sys.stdin.read()"), stdin=subprocess.PIPE)
    assert open_accounts() == before + 1, "the count sees an open one"
    alive.communicate()
    for n in range(200):
        if n % 4 == 0:
            subprocess.Popen(["true"])                      # dropped
        elif n % 4 == 1:
            subprocess.run(["true"], check=True)
        elif n % 4 == 2:
            subprocess.Popen(["true"]).wait(timeout=30)
        else:
            child = subprocess.Popen(["true"])
            for _ in range(3000):
                if child.poll() is not None:
                    break
                time.sleep(0.001)
    with pytest.raises(FileNotFoundError):
        subprocess.Popen(["/nowhere/invented"])
    look_until(rows, 201)
    assert len(ends(rows)) == 201 and open_accounts() == before


@pytest.mark.skipif(not LINUX, reason="reads /proc: the account of a child somebody else waited for")
def test_a_child_somebody_else_waited_for_leaves_nothing_open(rows):
    child = subprocess.Popen(["true"])
    os.waitpid(child.pid, 0)
    assert child.wait() == 0 and child._sp_io is None  # type: ignore[attr-defined]
    row, = ends(rows)
    assert row["io_missed"] is True and not (RUSAGE | IO) & row.keys()


@pytest.mark.parametrize("no_wait4", [False, True], ids=["no account of io", "nor wait4"])
def test_what_a_system_does_not_measure_is_absent(rows, monkeypatch, no_wait4):
    def never(*_args):
        raise AssertionError("opened")

    monkeypatch.setattr(ultralog, "_child_io", None)
    monkeypatch.setattr(ultralog, "_open_child_io", never)
    if no_wait4:
        monkeypatch.setattr(ultralog, "_wait4", None)
    subprocess.run(python("pass"), check=True)
    child = subprocess.Popen(python("raise SystemExit(4)"))
    for _ in range(3000):
        if child.poll() is not None:
            break
        time.sleep(0.01)
    subprocess.Popen(python("raise SystemExit(6)"))
    look_until(rows, 3)
    assert [row["status"] for row in ends(rows)] == [0, 4, 6]
    for row in ends(rows):
        assert not (IO | {"io_missed"}) & row.keys() and None not in row.values()
        assert (RUSAGE <= row.keys()) is (POSIX and not no_wait4) and (POSIX and not no_wait4 or not RUSAGE & row.keys())


def test_an_account_that_cannot_be_opened_is_said_so(rows, monkeypatch, tmp_path):
    monkeypatch.setattr(ultralog, "_child_io", str(tmp_path / "{pid}" / "io"))
    subprocess.run(python("pass"), check=True)
    row, = ends(rows)
    assert row["io_missed"] is True and not IO & row.keys()


def test_nothing_of_it_runs_while_the_log_is_off(monkeypatch):
    calls: list[str] = []
    for name in ("_open_child_io", "_wait4", "_reap_abandoned", "_tmux_operation"):
        monkeypatch.setattr(ultralog, name, lambda *_args, name=name: calls.append(name))
    assert not ultralog.enabled() and subprocess.Popen is ultralog._popen
    assert not issubclass(subprocess.Popen, ultralog._MeasuredProcess)
    subprocess.run(python("pass"), check=True)
    subprocess.Popen(python("pass")).wait()
    assert calls == [] and not ultralog._abandoned


def test_a_child_names_the_work_that_started_it_and_its_operation(rows, tmp_path):
    @ultralog.measured("loop", "invented")
    def turn():
        subprocess.run(["git", "--no-pager", "-C", str(tmp_path), "status", "private"], capture_output=True)

    turn()
    subprocess.run(python("pass"), check=True)
    work, = [row["work"] for row in rows if row["kind"] == "loop"]
    of_git, alone = ends(rows)
    assert (of_git["work"], of_git["operation"], of_git["git_subcommand"]) == (work, "status", "status")
    assert not {"work", "operation"} & alone.keys()
    assert [row["work"] for row in rows if row.get("phase") == "spawn" and "work" in row] == [work]
    assert request_profile.current() is None


@pytest.mark.parametrize("argv, operation", [
    (["tmux", "-L", "private", "-f", "kill-session", "list-panes", "-a"], "list-panes"),
    (["tmux", "-L", "private", "private-name"], "unknown"),
    (["tmux", "-V"], "unknown"),
])
def test_a_tmux_call_is_named_by_its_command_only(argv, operation):
    assert ultralog._tmux_operation(argv) == operation


def test_the_flags_the_server_gives_tmux_do_not_hide_the_command(tmp_path, monkeypatch):
    from backend import termlib
    monkeypatch.setattr(termlib.subprocess, "run", lambda *_args, **_kw: None)      # no tmux is told of the new settings
    assert ultralog._tmux_operation(termlib.tmux_argv(tmp_path, "list-panes")) == "list-panes"
