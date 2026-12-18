"""The stall reason on the product's path (tk_2a3fd762): a real server, real
tmux tabs with stand-in programs, and the reason read back from the tab list
(GET /api/terminal/sessions) and the SP check (GET /api/checkup) — never by
calling stall.reason. Screens are invented or taken from the programs on a
clean HOME. The server's network check is fed, not run: no test connects out."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from fastapi.testclient import TestClient

from backend import netcheck, stall, termlib
from backend.server import create_app

CODEX_SIGNIN = (
    "\x1b[2J\x1b[H  Welcome to Codex, OpenAI's command-line coding agent\n\n"
    "  Choose how you want to use Codex.\n\n"
    "> 1. Sign in with ChatGPT\n"
    "     Usage included with Plus, Pro, Business, and Enterprise plans\n"
    "  2. Sign in with Device Code\n"
    "  3. Sign in another way\n\n"
    "  Press enter to continue\n"
    # Codex leaves its cursor at the bottom, ten rows below «Welcome» (as taken on a clean HOME).
    "\x1b[30;2H"
)
RULE = "─" * 40
CLAUDE_IDLE = f"\x1b[2J\x1b[H{RULE}\n❯ \n{RULE}\x1b[2;3H"

STUB = (
    "import os, sys, time\n"
    "sys.stdout.write(os.environ['SCREEN'])\n"
    "sys.stdout.flush()\n"
    "time.sleep(600)\n"
)


@pytest.fixture()
def world(monkeypatch):
    real = termlib.tmux_path()
    if os.name == "nt" or real is None:
        pytest.skip("tmux is not installed")
    with TemporaryDirectory(prefix="sp-stall-", dir="/tmp") as directory:
        scratch = Path(directory)
        sockets, root, work = scratch / "s", scratch / "root", scratch / "w"
        for folder in (sockets, root / "projects" / "alpha", work):
            folder.mkdir(parents=True, mode=0o700)
        monkeypatch.setenv("TMUX_TMPDIR", str(sockets))
        monkeypatch.delenv("TMUX", raising=False)
        monkeypatch.delenv("TMUX_PANE", raising=False)
        stall.forget()
        netcheck.reset()
        stub = scratch / "stub.py"
        stub.write_text(STUB, encoding="utf-8")
        programs = {}
        for name in ("codex", "claude"):
            programs[name] = scratch / name
            programs[name].symlink_to(sys.executable)
        started: list[str] = []

        def tab(tid: str, agent: str, argv: list[str], screen: str = "") -> None:
            termlib.put(root, {"id": tid, "backend": "tmux", "project": "alpha", "label": tid, "agent_id": agent,
                               "created": str(len(started))})
            termlib.tmux(root, "new-session", "-d", "-s", termlib.PREFIX + tid, "-x", "100", "-y", "30", "-c", str(work),
                         "-e", f"SCREEN={screen}", *argv).check_returncode()
            started.append(tid)

        try:
            with TestClient(create_app(data_root=root, watch=False, run_monitor=False)) as client:
                yield client, root, tab, programs, stub
        finally:
            for tid in started:
                termlib.tmux(root, "kill-session", "-t", termlib.PREFIX + tid)
            netcheck.reset()
            stall.forget()


def _sessions(client) -> dict[str, dict]:
    got = client.get("/api/terminal/sessions").json()
    return {row["id"]: row for row in got["sessions"]}, got


def _until(read, ok, seconds: float = 15.0):
    deadline = time.time() + seconds
    got = read()
    while not ok(got) and time.time() < deadline:
        time.sleep(0.3)
        got = read()
    return got


def test_the_tab_list_and_the_sp_check_say_why_an_agent_stands_still(world) -> None:
    client, root, tab, programs, stub = world
    tab("tshell01", "cc-aaaa0001", ["/bin/sh", "-c", "while IFS= read -r _; do :; done"])
    tab("tcodex01", "codex-bbbb0002", [str(programs["codex"]), str(stub)], CODEX_SIGNIN)
    tab("tclaud01", "cc-cccc0003", [str(programs["claude"]), str(stub)], CLAUDE_IDLE)

    rows, _ = _until(lambda: _sessions(client), lambda got: (
        (got[0].get("tshell01", {}).get("stall") or {}).get("code") == "not_running"
        and (got[0].get("tcodex01", {}).get("stall") or {}).get("code") == "signin"))
    assert rows["tshell01"]["stall"]["code"] == "not_running", rows["tshell01"]
    assert rows["tcodex01"]["stall"]["code"] == "signin", rows["tcodex01"]
    # An agent at an empty prompt with nothing waiting for it: ordinary waiting, no stall.
    assert "stall" not in rows["tclaud01"], rows["tclaud01"]

    findings = {f["reason"]: f for f in client.get("/api/checkup").json()["findings"]}
    assert "tabs.stall_not_running" in findings and "cc-aaaa0001" in findings["tabs.stall_not_running"]["title"]
    assert "tabs.stall_signin" in findings and findings["tabs.stall_signin"]["recipe"]

    # The network check fails twice: every running agent stands still on it, and the page gets one band.
    netcheck.record(False)
    netcheck.record(False)
    rows, whole = _until(lambda: _sessions(client), lambda got: bool(got[1]["network"]["down_since"])
                         and (got[0]["tclaud01"].get("stall") or {}).get("code") == "offline")
    assert whole["network"]["down_since"]
    assert rows["tclaud01"]["stall"]["code"] == "offline"
    assert rows["tcodex01"]["stall"]["code"] == "signin"  # sign-in comes first on its tab
    assert rows["tshell01"]["stall"]["code"] == "not_running"
    # Delivery tells the sender why: the tab list's last answer, read for the message's wait reason.
    assert stall.wait_code(root, "cc-cccc0003") == "stall_offline"
    netcheck.record(True)
    rows, whole = _until(lambda: _sessions(client), lambda got: got[1]["network"]["down_since"] is None)
    assert whole["network"]["down_since"] is None and "stall" not in rows["tclaud01"]
