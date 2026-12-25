"""whoami without a ps run per gone process.

A breadcrumb names the processes above a chat's hook when it was written;
most of them are long gone. Where /proc lists every process, a number
missing from it is a gone process, answered without starting ps. Where
there is no /proc (macOS), ps still answers, as before.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from backend import hookshared, mcp
from backend.routers import schema_api

ON_PROCFS = os.path.isdir("/proc/self")


def _gone_pid() -> int:
    """A number that was a process a moment ago and is not now."""
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


@pytest.mark.skipif(not ON_PROCFS, reason="reads /proc (Linux)")
def test_a_gone_process_is_answered_without_ps(monkeypatch):
    pid = _gone_pid()
    assert not os.path.isdir(f"/proc/{pid}")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail(f"ps was started for {a!r}"))
    assert hookshared.process_started(pid) is None
    assert hookshared.process_started(os.getpid()) is not None


@pytest.mark.skipif(not ON_PROCFS, reason="reads /proc (Linux)")
def test_a_start_and_the_mark_of_a_lock_read_it_in_one_place(monkeypatch):
    ticks = hookshared._started_ticks(os.getpid())
    assert ticks is not None and hookshared.process_started(os.getpid()) is not None
    monkeypatch.setattr(hookshared, "_started_ticks", lambda _pid: ticks + 100 * os.sysconf("SC_CLK_TCK"))
    later = hookshared.process_started(os.getpid())
    monkeypatch.undo()
    started = hookshared.process_started(os.getpid())
    assert later is not None and started is not None and round(later - started) == 100


def test_without_proc_the_answer_still_comes_from_ps(monkeypatch):
    """Another system, imitated: no /proc. The lookup goes through ps."""
    real_isdir = os.path.isdir
    monkeypatch.setattr(hookshared.os.path, "isdir", lambda p: False if str(p).startswith("/proc") else real_isdir(p))
    monkeypatch.setattr(hookshared, "_has_procfs", lambda: False)
    monkeypatch.setattr(hookshared.os, "name", "posix")
    calls: list[list[str]] = []

    def fake_ps(argv, **_kw):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="Sat Dec  5 10:00:00 2026\n", stderr="")
    monkeypatch.setattr(subprocess, "run", fake_ps)
    monkeypatch.setattr(hookshared.os, "kill", lambda pid, sig: None)  # the number is in use
    got = hookshared.process_started(4242)
    assert calls and calls[0][:2] == ["ps", "-o"] and calls[0][-1] == "4242"
    assert got is not None


def _no_proc(monkeypatch):
    real_isdir = os.path.isdir
    monkeypatch.setattr(hookshared.os.path, "isdir", lambda p: False if str(p).startswith("/proc") else real_isdir(p))
    monkeypatch.setattr(hookshared, "_has_procfs", lambda: False)
    monkeypatch.setattr(hookshared.os, "name", "posix")
    calls: list[list[str]] = []

    def fake_ps(argv, **_kw):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="Sat Dec  5 10:00:00 2026\n", stderr="")
    monkeypatch.setattr(subprocess, "run", fake_ps)
    return calls


def _kill_raising(error):
    def kill(pid, sig):
        assert sig == 0, "only asked whether the number is in use"
        if error is not None:
            raise error
    return kill


def test_without_proc_a_gone_number_is_answered_without_ps(monkeypatch):
    """macOS, imitated: os.kill(pid, 0) says the number is
    not in use, and ps is not started for it."""
    calls = _no_proc(monkeypatch)
    monkeypatch.setattr(hookshared.os, "kill", _kill_raising(ProcessLookupError()))
    assert hookshared.process_started(4242) is None
    assert calls == []


def test_without_proc_another_users_process_still_goes_to_ps(monkeypatch):
    """A live process this user may not signal (PermissionError) is alive:
    its start time still comes from ps, so a reused number is told apart."""
    calls = _no_proc(monkeypatch)
    monkeypatch.setattr(hookshared.os, "kill", _kill_raising(PermissionError()))
    assert hookshared.process_started(4242) is not None
    assert [c[-1] for c in calls] == ["4242"]


def test_linux_and_windows_do_not_ask_os_kill(monkeypatch):
    """Linux answers from /proc and Windows from its kernel call, as before."""
    monkeypatch.setattr(hookshared.os, "kill", lambda *a: pytest.fail("os.kill on a system that has its own answer"))
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("ps was started"))
    if os.path.isdir("/proc/self"):
        assert hookshared.process_started(os.getpid()) is not None
        assert hookshared.process_started(2 ** 22 + 12345) is None
    monkeypatch.setattr(hookshared.os, "name", "nt")
    monkeypatch.setattr(hookshared, "_win_started", lambda pid: 1234.5)
    assert hookshared.process_started(4242) == 1234.5


def _crumb(folder: Path, agent: str, pids: list[int], at: float) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{agent}.json").write_text(json.dumps({"agent_id": agent, "project": "alpha", "session_id": agent,
                                                      "pids": pids, "at": at}), encoding="utf-8")


@pytest.mark.skipif(not ON_PROCFS, reason="reads /proc (Linux)")
def test_the_lookup_checks_only_the_numbers_it_shares_with_the_caller(tmp_path, monkeypatch):
    """Many breadcrumbs full of gone processes: the chat is found, the same
    as before, and no ps is started for any of them."""
    me = os.getpid()
    parent = os.getppid()
    gone = [_gone_pid() for _ in range(5)]
    folder = tmp_path / "crumbs"
    import time
    now = time.time()
    _crumb(folder, "cc-0ld00001", gone + [999_999], now - 3600)
    _crumb(folder, "cc-0ld00002", list(reversed(gone)), now - 1800)
    _crumb(folder, "cc-m1ne0001", [me, parent] + gone, now)
    asked: list[int] = []
    real = hookshared.process_started
    monkeypatch.setattr(schema_api, "process_started", lambda pid: (asked.append(pid), real(pid))[1])
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("ps was started"))
    crumb, source = schema_api._crumb_by_process(folder, f"{me},{parent}")
    assert crumb is not None and crumb["agent_id"] == "cc-m1ne0001" and source == "process"
    assert set(asked) <= {me, parent}, f"looked up numbers the caller does not share: {set(asked) - {me, parent}}"


class _Api:
    def __init__(self):
        self.asked = 0

    def get(self, path):
        self.asked += 1
        return {"agent_id": "cc-aaaa0001", "project": "alpha", "identity_source": "process",
                "session_id": "s", "home": "alpha", "members": ["alpha"], "level": 2, "n": self.asked}


def test_whoami_is_asked_once_per_tool_call_and_again_for_the_next(monkeypatch):
    tr = mcp.Translator.__new__(mcp.Translator)
    tr.cwd, tr.thread, tr.client = "/somewhere", "", "claude-code"
    tr.api = _Api()
    seen: list[int] = []

    def tool(name, args):
        for _ in range(3):
            seen.append(tr.identity()["n"])
        return {}
    monkeypatch.setattr(tr, "_call_tool", tool)
    tr.call("any", {})
    tr.call("any", {})
    assert seen == [1, 1, 1, 2, 2, 2]
    assert tr.identity()["n"] == 3, "outside a tool call every ask is fresh"


def test_without_proc_zero_and_negative_numbers_keep_the_ps_path(monkeypatch):
    """kill() reads 0 and below as process groups: they are not asked, and
    ps answers them as before."""
    calls = _no_proc(monkeypatch)
    monkeypatch.setattr(hookshared.os, "kill", lambda *a: pytest.fail("os.kill for a group number"))
    hookshared.process_started(0)
    hookshared.process_started(-7)
    assert [c[-1] for c in calls] == ["0", "-7"]
