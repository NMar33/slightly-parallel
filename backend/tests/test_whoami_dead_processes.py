"""whoami without a ps run per gone process (tk_ba12a431).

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


def test_without_proc_the_answer_still_comes_from_ps(monkeypatch):
    """Another system, imitated: no /proc. The lookup goes through ps."""
    real_isdir = os.path.isdir
    monkeypatch.setattr(hookshared.os.path, "isdir", lambda p: False if str(p).startswith("/proc") else real_isdir(p))
    monkeypatch.setattr(hookshared.os, "name", "posix")
    calls: list[list[str]] = []

    def fake_ps(argv, **_kw):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="Sat Dec  5 10:00:00 2026\n", stderr="")
    monkeypatch.setattr(subprocess, "run", fake_ps)
    got = hookshared.process_started(4242)
    assert calls and calls[0][:2] == ["ps", "-o"] and calls[0][-1] == "4242"
    assert got is not None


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
