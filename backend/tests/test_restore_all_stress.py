"""Restore saved chat tabs in a private tmux server, and check actual outcomes."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from backend import termlib
from backend.server import create_app

pytestmark = pytest.mark.skipif(os.name != "posix" or termlib.tmux_path() is None, reason="tmux is not installed")
CLI = Path(__file__).with_name("fixtures") / "restore_all_cli.py"


@pytest.fixture
def restore_environment(monkeypatch):
    # A short private directory keeps the server's socket within macOS's path
    # limit. Even tmux's socket directory and the shell profile are test-owned.
    with TemporaryDirectory(prefix="sp-restore-", dir="/tmp") as directory:
        scratch = Path(directory)
        root = scratch / "data"
        home = scratch / "home"
        sockets = scratch / "sockets"
        for folder in (root, home, sockets):
            folder.mkdir(mode=0o700)
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(home))
        monkeypatch.setenv("TMUX_TMPDIR", str(sockets))
        monkeypatch.setenv("SHELL", "/bin/sh")
        monkeypatch.delenv("TMUX", raising=False)
        monkeypatch.delenv("TMUX_PANE", raising=False)
        (root / "integrations.csv").write_text(f"project,path\nstress,{scratch}\n", encoding="utf-8")
        try:
            yield root, scratch
        finally:
            termlib.tmux_read(root, "kill-server")


def _saved_tab(root, scratch, sid, tool, mode, previous_server):
    session_ref = str(uuid4())
    agent = ("codex-" if tool == "codex" else "cc-") + session_ref[-8:]
    chat = root / "projects" / "stress" / "chats" / agent
    chat.mkdir(parents=True)
    (chat / "meta.json").write_text(json.dumps({
        "agent_id": agent, "tool": tool, "session_ref": session_ref,
        "project": "stress", "cwd": str(scratch), "terminal": sid,
    }), encoding="utf-8")
    termlib.put(root, {
        "id": sid, "kind": "resume", "role": "chat", "backend": "tmux",
        "project": "stress", "label": sid, "cwd": str(scratch),
        "agent_id": agent, "server": previous_server,
    })
    session = scratch / f"{session_ref}.session"
    session.write_text("ready" if mode == "missing" else mode, encoding="utf-8")
    transcript = scratch / f"{session_ref}.input"
    return session, transcript


def _blocking_default_shell(scratch, monkeypatch):
    consumed = scratch / "profile-input"
    shell = scratch / "blocking-shell"
    shell.write_text(
        "#!/bin/sh\nprintf '[sudo] password for test profile: '\n"
        f'IFS= read -r line && printf "%s" "$line" > {shlex.quote(str(consumed))}\n',
        encoding="utf-8",
    )
    shell.chmod(0o700)
    # Check that the planted startup path really consumes input before the
    # test asks Restore all to bypass it.
    probe = "profile calibration"
    completed = subprocess.run([str(shell)], input=probe + "\n", text=True, capture_output=True, check=True, timeout=5)
    assert "[sudo] password" in completed.stdout
    assert consumed.read_text(encoding="utf-8") == probe
    consumed.unlink()
    monkeypatch.setenv("SHELL", str(shell))
    return consumed


def _prove_live_input(root, ready):
    # The restore response alone would pass if it merely echoed dispatch.
    # A distinct submitted line must reach the fixture CLI in each live pane.
    remaining = {}
    for sid, transcript in ready.items():
        assert termlib.alive_tmux(root, sid), sid
        line = f"receipt for {sid}"
        args = ("send-keys", "-t", termlib.PREFIX + sid)
        termlib.tmux(root, *args, "-l", line, ";", *args, "Enter").check_returncode()
        remaining[sid] = (transcript, line + "\n")
    deadline = time.monotonic() + 8
    while remaining and time.monotonic() < deadline:
        remaining = {sid: (path, expected) for sid, (path, expected) in remaining.items()
                     if not path.is_file() or path.read_text(encoding="utf-8") != expected}
        if remaining:
            time.sleep(0.05)
    assert not remaining, f"CLI did not acknowledge input: {sorted(remaining)}"


@pytest.mark.parametrize("case", ("24-tabs", "blocked-shell", "early-exit", "missing-session"))
def test_restore_all_verifies_running_chats_and_reports_refusals(restore_environment, monkeypatch, case):
    root, scratch = restore_environment
    termlib.tmux_starting(root, "new-session", "-d", "-s", "before-restore", "/bin/sh")
    previous_server = termlib.tmux_server_pid(root)
    assert previous_server
    failing_mode = {"blocked-shell": "password", "early-exit": "exit", "missing-session": "missing"}
    if case == "24-tabs":
        modes = {f"saved-{number:02d}": "ready" for number in range(24)}
    else:
        modes = {"interrupted": failing_mode[case], "next-chat": "ready"}

    launches = {}
    tabs = {}
    for number, (sid, mode) in enumerate(modes.items()):
        tool = "claude-code" if number % 2 == 0 else "codex"
        session, transcript = _saved_tab(root, scratch, sid, tool, mode, previous_server)
        launches[tool, session.stem] = shlex.join([sys.executable, str(CLI), str(session), str(transcript), tool])
        tabs[sid] = (session, transcript)

    monkeypatch.setattr(termlib, "resume_command", lambda tool, ref: launches[tool, ref])
    termlib.tmux(root, "kill-server").check_returncode()
    if case == "missing-session":
        tabs["interrupted"][0].unlink()
    consumed = _blocking_default_shell(scratch, monkeypatch) if case == "blocked-shell" else None

    with TestClient(create_app(data_root=root, watch=False)) as client:
        settings = client.post("/api/settings", json={
            "values": {"terminal.enabled": True, "terminal.max_sessions": 0},
        })
        assert settings.is_success, settings.text
        offer = client.get("/api/terminal/restore").json()
        assert {row["id"] for row in offer["sessions"]} == set(tabs)

        response = client.post("/api/terminal/restore", json={})
        assert response.is_success, response.text
        report = response.json()
        assert len(report["results"]) == len(tabs), report
        results = {row["id"]: row for row in report["results"]}
        assert set(results) == set(tabs), report
        running = {sid: transcript for sid, (_, transcript) in tabs.items() if modes[sid] == "ready"}
        assert report["restored"] == len(running), report
        for sid in running:
            assert results[sid]["ok"] and results[sid]["status"] == "restored", results[sid]
        _prove_live_input(root, running)
        assert termlib.tmux_server_pid(root) not in ("", previous_server)
        for session, transcript in tabs.values():
            assert transcript.with_suffix(".attempt").read_text(encoding="utf-8") == session.stem

        still_lost = client.get("/api/terminal/restore").json()["sessions"]
        if case != "24-tabs":
            session, transcript = tabs["interrupted"]
            result = results["interrupted"]
            assert result["ok"] is False
            assert not transcript.exists(), "a refused CLI received input"
            if case == "blocked-shell":
                assert consumed is not None and not consumed.exists()
                assert result["status"] == "waiting", result
                assert result["error"] == "The terminal is waiting for a password.", result
                assert not still_lost
            else:
                reason = ("Resume handshake failed before the composer opened." if case == "early-exit"
                          else f"No saved session file for {session.stem}.")
                assert result["status"] == "failed" and "The agent exited" in result["error"], result
                assert reason in result["error"], result
                retained = client.post("/api/terminal/sessions/interrupted/capture", json={"mode": "screen"})
                assert retained.is_success and reason in retained.json()["text"], retained.text
                assert {row["id"] for row in still_lost} == {"interrupted"}
        else:
            assert not still_lost
