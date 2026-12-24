"""Terminals: off until switched on, the token only for Slightly Parallel's pages, tmux sessions that outlive a socket."""

from __future__ import annotations

import json
import shlex
import shutil
import os
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import termlib
from backend.server import create_app

TMUX = termlib.tmux_path() is not None

# The routes run on every system: a Unix pty on macOS and Linux, a ConPTY on
# Windows (tests/test_conpty.py runs the real one there; tests/test_terminal_
# windows.py the Windows path with a stand-in pywinpty, everywhere). A test
# that forks a Unix pty itself says so and skips on Windows.
unix_pty = pytest.mark.skipif(os.name == "nt", reason="a Unix pty (the Windows one: tests/test_conpty.py)")


@pytest.fixture()
def env(tmp_path: Path, monkeypatch):
    # A plain shell with no rc files: the operator's own bashrc may run
    # anything (on this machine it asks for a sudo password), and a test
    # must not depend on it.
    monkeypatch.setenv("SHELL", "/bin/sh")
    root = tmp_path / "data"
    (root / "projects" / "alpha").mkdir(parents=True)
    work = tmp_path / "work"
    work.mkdir()
    (root / "integrations.csv").write_text(f"project,path\nalpha,{work}\n", encoding="utf-8")
    with TestClient(create_app(data_root=root, watch=False)) as c:
        yield c, root, work
    if TMUX:
        termlib.tmux(root, "kill-server")


def _on(c) -> None:
    assert c.post("/api/settings", json={"values": {"terminal.enabled": True}}).status_code == 200


@pytest.mark.skipif(not TMUX, reason="tmux is not installed")
@pytest.mark.parametrize("kill_refused", (False, True))
def test_tmux_open_cleans_up_when_initialization_fails(env, monkeypatch, kill_refused) -> None:
    from subprocess import CompletedProcess

    client, root, _ = env
    _on(client)
    sid = "failed-open"
    monkeypatch.setattr(termlib, "new_id", lambda: sid)
    tmux = termlib.tmux

    def fail_after_start(_root):
        assert termlib.alive_tmux(root, sid)
        raise OSError("injected registry setup failure")

    def refuse_kill(data_root, *args, **kwargs):
        if args[0] == "kill-session":
            return CompletedProcess(args, 1, "", "injected kill failure")
        return tmux(data_root, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(termlib, "tmux_server_pid", fail_after_start)
        if kill_refused:
            patch.setattr(termlib, "tmux", refuse_kill)
        reply = client.post("/api/terminal/sessions", json={"kind": "shell", "project": "alpha"})
        assert reply.status_code == 500
        assert termlib.alive_tmux(root, sid) is kill_refused
        assert (termlib.get(root, sid) is not None) is kill_refused
    if kill_refused:
        # The surviving session is still addressable by the operator.
        assert client.post(f"/api/terminal/sessions/{sid}/close").status_code == 200
        assert not termlib.alive_tmux(root, sid)


@pytest.mark.skipif(not TMUX, reason="tmux is not installed")
def test_tmux_wake_rolls_back_when_the_final_registry_write_fails(env, monkeypatch) -> None:
    client, root, work = env
    _on(client)
    sid = "failed-wake"
    saved = {"id": sid, "kind": "shell", "role": "server", "backend": "plain",
             "project": "alpha", "cwd": str(work), "command": "true", "wake": "true",
             "asleep": True, "created": "2026-11-30T10:00:00.000"}
    termlib.put(root, saved)
    update = termlib.update

    def fail_wake(data_root, terminal_id, fields, **options):
        if "woken_at" in fields:
            assert termlib.alive_tmux(root, sid)
            raise OSError("injected registry write failure")
        return update(data_root, terminal_id, fields, **options)

    monkeypatch.setattr(termlib, "update", fail_wake)
    reply = client.post(f"/api/terminal/sessions/{sid}/wake")
    assert reply.status_code == 500
    assert not termlib.alive_tmux(root, sid)
    assert termlib.get(root, sid) == saved


@pytest.mark.skipif(not TMUX, reason="tmux is not installed")
def test_tmux_close_keeps_the_row_when_the_session_survives(env, monkeypatch) -> None:
    from subprocess import CompletedProcess

    client, root, _ = env
    _on(client)
    reply = client.post("/api/terminal/sessions", json={"kind": "shell", "project": "alpha"})
    assert reply.status_code == 201, reply.text
    sid = reply.json()["session"]["id"]
    tmux = termlib.tmux

    def refuse_kill(data_root, *args, **kwargs):
        if args[0] == "kill-session":
            return CompletedProcess(args, 1, "", "injected kill failure")
        return tmux(data_root, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(termlib, "tmux", refuse_kill)
        refused = client.post(f"/api/terminal/sessions/{sid}/close")
        assert refused.status_code == 503
        assert termlib.get(root, sid) is not None
        assert termlib.alive_tmux(root, sid)
        # A failed kill is harmless once the session is positively gone.
        assert tmux(root, "kill-session", "-t", termlib.PREFIX + sid).returncode == 0
        assert client.post(f"/api/terminal/sessions/{sid}/close").status_code == 200
        assert termlib.get(root, sid) is None


@pytest.mark.skipif(not TMUX, reason="tmux is not installed")
@pytest.mark.parametrize(("entry", "limit", "second_status"), (
    ("open", 2, 201), ("wake", 2, 201), ("restore", 2, 201), ("open", 1, 429), ("spawn", 1, 429),
    ("restore-agent", 2, 201), ("restore-agent", 1, 429),
))
def test_tmux_prompt_wait_leaves_capacity_available(env, monkeypatch, entry, limit, second_status) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    client, root, work = env
    assert client.post("/api/settings", json={
        "values": {"terminal.enabled": True, "terminal.max_sessions": limit},
    }).status_code == 200
    waiting = Event()
    finish_wait = Event()

    def wait_for_prompt(_root, _sid):
        waiting.set()
        assert finish_wait.wait(12)

    if entry == "spawn":
        start = termlib.tmux_starting

        def wait_to_spawn(*args, **kwargs):
            wait_for_prompt(None, None)
            return start(*args, **kwargs)

        monkeypatch.setattr(termlib, "tmux_starting", wait_to_spawn)
    elif entry in ("restore", "restore-agent"):
        verify = termlib._verify_restored_agent

        def wait_to_verify(data_root, terminal_id, argv, tool, *, service=False):
            assert service == (entry == "restore")
            assert termlib.alive_tmux(data_root, terminal_id)
            wait_for_prompt(data_root, terminal_id)
            if service:
                return "restored", ""
            return verify(data_root, terminal_id, argv, tool)

        monkeypatch.setattr(termlib, "_verify_restored_agent", wait_to_verify)
    else:
        monkeypatch.setattr(termlib, "wait_for_prompt", wait_for_prompt)
    sid = "slow-startup"
    opens_new = entry in ("open", "spawn")
    if opens_new:
        route = "/api/terminal/sessions"
        body = {"kind": "shell", "project": "alpha", "command": "true"}
    else:
        role = "chat" if entry == "restore-agent" else "server"
        if entry == "restore-agent":
            code = f"import time; print({_RESTORE_COMPOSER!r}, end='', flush=True); time.sleep(60)"
            command = shlex.join([sys.executable, "-c", code])
        elif entry == "restore":
            command = shlex.join([sys.executable, "-c", "import time; time.sleep(60)"])
        else:
            command = "true"
        termlib.put(root, {"id": sid, "kind": "resume" if role == "chat" else "shell",
                           "role": role, "backend": "tmux", "project": "alpha", "cwd": str(work),
                           "command": command, "wake": command, "asleep": entry == "wake", "server": "previous-server",
                           "agent_id": "cc-aabbccdd" if role == "chat" else ""})
        route = f"/api/terminal/sessions/{sid}/wake" if entry == "wake" else "/api/terminal/restore"
        body = {} if entry == "wake" else {"ids": [sid]}
    with ThreadPoolExecutor(max_workers=2) as threads:
        first = threads.submit(client.post, route, json=body)
        try:
            assert waiting.wait(6)
            second = threads.submit(client.post, "/api/terminal/sessions",
                                    json={"kind": "shell", "project": "alpha"})
            reply = second.result(timeout=4)
            assert reply.status_code == second_status, reply.text
            if second_status == 429:
                assert reply.json()["count"] == 1
            assert not first.done()
        finally:
            finish_wait.set()
        response = first.result(timeout=6)
        assert response.status_code == (201 if opens_new else 200), response.text
        if entry in ("restore", "restore-agent"):
            assert response.json()["restored"] == 1, response.text


def test_tmux_prompt_timeout_is_logged(tmp_path, monkeypatch, caplog) -> None:
    from subprocess import CompletedProcess

    monkeypatch.setattr(termlib, "tmux_read", lambda *_: CompletedProcess([], 0, "odd prompt λ ", ""))
    monkeypatch.setattr(termlib, "SHELL_PROMPT_POLL_INTERVAL_S", 0.001)
    termlib.wait_for_prompt(tmp_path, "odd-prompt", timeout=0.02)
    assert "odd-prompt" in caplog.text and "prompt" in caplog.text


def test_a_rename_after_close_cannot_restore_the_registry_row(env, monkeypatch) -> None:
    client, root, work = env
    _on(client)
    sid = termlib.new_id()
    termlib.put(root, {"id": sid, "label": "old", "cwd": str(work), "backend": "plain"})
    edit = termlib._edit

    def close_before_edit(data_root, change, **options):
        monkeypatch.setattr(termlib, "_edit", edit)
        assert termlib.forget(root, sid)
        return edit(data_root, change, **options)

    monkeypatch.setattr(termlib, "_edit", close_before_edit)
    response = client.post(f"/api/terminal/sessions/{sid}/rename", json={"label": "late"})
    assert response.status_code == 404
    assert termlib.get(root, sid) is None


@pytest.mark.parametrize("entry", ("open", "wake", "restore"))
@pytest.mark.parametrize("invalid", ("control", "missing", "noncanonical"))
def test_confirmed_terminal_entries_refuse_the_same_folders(env, monkeypatch, entry, invalid) -> None:
    from backend.db import ViewStore
    from backend.routers import terminal

    client, root, work = env
    assert client.post("/api/settings", json={
        "values": {"terminal.enabled": True, "terminal.keep": "plain"},
    }).status_code == 200
    owner, sid = "cc-confirmed", "confirmed"
    approved = str(work.resolve())
    cwd = {
        "control": approved + os.sep + "bad\nfolder",
        "missing": approved + os.sep + "missing",
        "noncanonical": approved + os.sep + ".",
    }[invalid]
    detail = termlib.CWD_CONTROL_ERROR if invalid == "control" else str(termlib.CwdChangedError())
    status = 422 if invalid == "control" else 409
    monkeypatch.setattr(ViewStore, "agents", lambda _self: [{
        "agent_id": owner, "tool": "claude-code", "session_ref": "demo",
        "project": "alpha", "cwd": approved,
    }])
    launched = []

    def try_launch(*args, **_kwargs):
        launched.append(args)
        raise AssertionError("no PTY should open in a refused folder")

    monkeypatch.setattr(terminal, "open_pty", try_launch)
    saved = {"id": sid, "kind": "resume", "project": "alpha", "cwd": cwd,
             "agent_id": owner, "strict_cwd": True, "backend": "plain", "asleep": True}
    if entry == "open":
        preview = client.get(f"/api/terminal/resume/{owner}").json()
        reply = client.post("/api/terminal/sessions", json={
            "kind": "resume", "agent": owner, "expected_cwd": cwd,
            "resume_revision": preview["resume_revision"],
        })
    elif entry == "wake":
        termlib.put(root, saved)
        reply = client.post(f"/api/terminal/sessions/{sid}/wake", json={
            "expected_agent": owner, "wake_revision": termlib.wake_revision(saved), "expected_cwd": cwd,
        })
    else:
        saved.update(backend="tmux", asleep=False, server="previous")
        termlib.put(root, saved)
        monkeypatch.setattr(termlib, "lost", lambda *_args: [saved])
        monkeypatch.setattr(termlib, "alive_tmux", lambda *_args: False)
        reply = client.post("/api/terminal/restore", json={"ids": [sid]})
        assert reply.status_code == 200
        (result,) = reply.json()["results"]
        assert not result["ok"] and result["error"] == detail
    assert not launched
    if entry != "restore":
        assert reply.status_code == status, reply.text
        assert reply.json()["detail"] == detail
    assert termlib.rows(root) == ([] if entry == "open" else [saved])


@unix_pty
def test_confirmed_plain_command_uses_its_bash_adapter_on_posix(tmp_path: Path) -> None:
    import subprocess

    folder = termlib.confirm_folder(str(tmp_path.resolve()))
    command = termlib.session_command("printf confirmed-probe", "/usr/bin/pwsh", folder)
    result = subprocess.run(shlex.split(command), capture_output=True, text=True, timeout=5, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "confirmed-probe"


@unix_pty
@pytest.mark.parametrize("mode, expected, attempted", [
    ("closed", "failed", []),
    ("error", "failed", [b"abc\r"]),
    ("short-then-error", "uncertain", [b"abc\r", b"c\r"]),
    ("short-then-zero", "uncertain", [b"abc\r", b"c\r"]),
    ("short-then-complete", "written", [b"abc\r", b"c\r"]),
])
def test_pty_write_reports_closed_or_partial_input_without_replaying_enter(
    tmp_path, monkeypatch, mode, expected, attempted,
) -> None:
    from threading import Lock
    from types import SimpleNamespace

    from backend import terminal_pty

    pty = object.__new__(terminal_pty.PtySession)
    pty.fd = os.open(tmp_path / "pty-input", os.O_CREAT | os.O_WRONLY)
    pty.closed = mode == "closed"
    pty._fd_lock = Lock()
    calls = []

    def write(_fd, data):
        calls.append(data)
        assert len(calls) <= 2, "a stopped write must not try again"
        if mode == "error" or (mode == "short-then-error" and len(calls) == 2):
            raise OSError("test PTY hung up")
        if len(calls) == 1:
            return 2
        return 0 if mode == "short-then-zero" else len(data)

    monkeypatch.setattr(terminal_pty, "os", SimpleNamespace(write=write, dup=os.dup, close=os.close))
    try:
        assert termlib.write_operator(tmp_path, "test", pty.write, b"abc\r") == expected
        assert calls == attempted
    finally:
        os.close(pty.fd)


def test_unreadable_note_stamp_keeps_both_polls_available(env, monkeypatch) -> None:
    c, root, _ = env
    _on(c)
    paths = ("/api/health", "/api/terminal/sessions")
    revision = c.get(paths[0]).json()["notes_revision"]
    assert revision and c.get(paths[1]).json()["notes_revision"] == revision
    stat = Path.stat

    def unreadable(path, *args, **kwargs):
        if path == root / "note_marks.csv":
            raise PermissionError("note ledger unavailable")
        return stat(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", unreadable)
        for path in paths:
            response = c.get(path)
            assert response.status_code == 200
            assert response.json()["notes_revision"] == ""
    assert all(c.get(path).json()["notes_revision"] == revision for path in paths)


def test_off_until_switched_on(env) -> None:
    c, _, _ = env
    st = c.get("/api/terminal/state").json()
    assert st["enabled"] is False and st["token"] == ""
    assert c.post("/api/terminal/sessions", json={"kind": "shell", "project": "alpha"}).status_code == 409
    _on(c)
    st = c.get("/api/terminal/state").json()
    assert st["enabled"] and len(st["token"]) > 20 and st["projects"]["alpha"]


def test_the_token_is_only_for_slightly_parallels_pages(env) -> None:
    c, _, _ = env
    _on(c)
    assert c.get("/api/terminal/state", headers={"Origin": "https://evil.example"}).status_code == 403
    assert c.get("/api/terminal/state", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert c.get("/api/terminal/state", headers={"Origin": "http://127.0.0.1:5173"}).status_code == 200


def test_a_bad_token_or_origin_is_refused_on_the_socket(env) -> None:
    c, _, _ = env
    _on(c)
    from starlette.websockets import WebSocketDisconnect
    with pytest.raises(WebSocketDisconnect) as e:
        with c.websocket_connect("/ws/terminal/t1?token=nope") as ws:
            ws.receive_bytes()
    assert e.value.code == 4401


def test_resume_needs_a_resumable_chat_and_start_a_task(env) -> None:
    c, _, _ = env
    _on(c)
    assert c.post("/api/terminal/sessions", json={"kind": "resume", "agent": "nobody"}).status_code == 404
    assert c.post("/api/terminal/sessions", json={"kind": "start", "task_id": "tk_nope"}).status_code == 404
    assert c.post("/api/terminal/sessions", json={"kind": "shell", "actor": "cc-x"}).status_code == 422
    # An agent named in agent_id is an agent too, whatever `actor` says.
    assert c.post("/api/terminal/sessions", json={"kind": "shell", "actor": "operator",
                                                  "agent_id": "cc-x1234567"}).status_code == 422
    assert c.post("/api/terminal/sessions", json={"kind": "nope"}).status_code == 422


def test_commands() -> None:
    assert termlib.resume_command("claude-code", "abc-1") == "claude -r abc-1"
    assert termlib.resume_command("codex", "abc; rm -rf /") == ""
    cmd = termlib.start_command("claude", {"id": "tk_1", "title": "It's \"quoted\"", "description": "line1\nline2"}, "bash")
    assert cmd.startswith("claude $'") and "\\n" in cmd and "\n" not in cmd and "\\'" in cmd


def test_state_of() -> None:
    now = 1000.0
    assert termlib.state_of("bash", now, now, None, False) == "shell"
    assert termlib.state_of("claude", now - 1, now, None, False) == "working"
    assert termlib.state_of("claude", now - 30, now, None, False) == "waiting"
    assert termlib.state_of("npm", now - 30, now, None, False) == "running"
    link = {"last_active": "2026-09-27T10:00:00", "last_stop": "2026-09-27T10:01:00"}
    assert termlib.state_of("node", now - 3, now, link, False) == "waiting"
    assert termlib.state_of("", 0, now, None, True) == "ended"


@pytest.mark.skipif(not TMUX, reason="tmux is not installed")
def test_a_tmux_terminal_runs_a_command_and_outlives_its_socket(env) -> None:
    c, root, work = env
    _on(c)
    tok = c.get("/api/terminal/state").json()["token"]
    got = c.post("/api/terminal/sessions", json={"kind": "shell", "project": "alpha", "command": "echo mk-$((6*7))", "label": "calc"})
    assert got.status_code == 201
    sid = got.json()["session"]["id"]
    # Resolved: on macOS a temp folder lives under /private/var.
    assert got.json()["session"]["cwd"] == str(work.resolve())
    deadline = time.time() + 5
    seen = b""
    with c.websocket_connect(f"/ws/terminal/{sid}?token={tok}&cols=80&rows=24") as ws:
        while b"mk-42" not in seen and time.time() < deadline:
            seen += ws.receive_bytes()
    assert b"mk-42" in seen
    # The socket is gone; the terminal is not.
    assert termlib.alive_tmux(root, sid)
    items = c.get("/api/terminal/sessions?project=alpha").json()["sessions"]
    assert [(x["id"], x["label"], x["state"]) for x in items] == [(sid, "calc", "shell")]
    c.post(f"/api/terminal/sessions/{sid}/rename", json={"label": "maths"})
    assert c.get("/api/terminal/sessions").json()["sessions"][0]["label"] == "maths"
    c.post(f"/api/terminal/sessions/{sid}/close", json={})
    assert not termlib.alive_tmux(root, sid) and c.get("/api/terminal/sessions").json()["sessions"] == []


def test_the_capture_hook_ties_an_agent_to_its_terminal(env) -> None:
    c, root, _ = env
    d = root / "projects" / "alpha" / "chats" / "cc-aaaa1111"
    d.mkdir(parents=True)
    (d / "meta.json").write_text(json.dumps({"agent_id": "cc-aaaa1111", "project": "alpha", "terminal": "tq1",
                                             "last_active": "2026-09-27T10:00:00"}), encoding="utf-8")
    assert termlib.agent_links(root)["tq1"]["agent_id"] == "cc-aaaa1111"
    assert termlib.agent_links(root / "other") == {}


def test_the_page_opens_a_resume_through_the_agents_gate(tmp_path: Path, monkeypatch) -> None:
    from backend import server as _server
    monkeypatch.setattr(_server.AgentsViaMcp, "_enforced", lambda self: True)
    root = tmp_path / "data"
    (root / "projects" / "alpha").mkdir(parents=True)
    with TestClient(create_app(data_root=root, watch=False)) as c:
        _on(c)
        # Not refused as an agent: it reaches the router, which knows no such agent.
        r = c.post("/api/terminal/sessions", json={"kind": "resume", "agent": "cc-aaaa1111", "actor": "operator"})
        assert r.status_code == 404, r.text


def test_a_replay_carries_no_questions_for_the_new_screen() -> None:
    from backend.routers.terminal import _QUERIES
    raw = b"hello\x1b[c there\x1b[>0c\x1b[6n \x1b[1;31mred\x1b[0m"
    assert _QUERIES.sub(b"", raw) == b"hello there \x1b[1;31mred\x1b[0m"


def test_a_folder_cannot_walk_out_of_the_allowlist(env) -> None:
    _, root, work = env
    (work / "src").mkdir()
    assert termlib.resolve_cwd(root, "", str(work / "src")) == (work / "src").resolve()
    # `..` inside an allowed folder, and a symlink out of it, both end at the data root.
    assert termlib.resolve_cwd(root, "", str(work / ".." / ".." / "..")) == root
    try:
        (work / "out").symlink_to("/")
    except OSError:  # pragma: no cover — Windows without the right to make one
        pytest.skip("a symlink needs privileges on Windows")
    assert termlib.resolve_cwd(root, "", str(work / "out")) == root


def test_a_ref_that_looks_like_an_option_is_not_resumed() -> None:
    assert termlib.resume_command("claude-code", "--dangerously-skip-permissions") == ""
    assert "\x1b" not in termlib.start_command("claude", {"id": "tk_1", "title": "a\x1b[2Jb", "description": "x\x15y"})


def test_a_closed_terminal_stays_closed(env) -> None:
    c, _, _ = env
    _on(c)
    tok = c.get("/api/terminal/state").json()["token"]
    from starlette.websockets import WebSocketDisconnect
    with pytest.raises(WebSocketDisconnect) as e:
        with c.websocket_connect(f"/ws/terminal/tgone123?token={tok}") as ws:
            ws.receive_bytes()
    assert e.value.code == 4000
    assert c.get("/api/terminal/sessions").json()["sessions"] == []


def test_terminals_opened_in_the_same_second_keep_their_order(tmp_path: Path) -> None:
    # `created` orders the tabs. In whole seconds, two terminals opened in the
    # same second tied and their random ids decided which tab came first: the
    # window's "+" put the new shell first or second by chance.
    root = tmp_path / "data"
    root.mkdir()
    ids = []
    previous_ms = 0
    for _ in range(4):
        deadline = time.monotonic() + 1
        while int(time.time() * 1000) <= previous_ms and time.monotonic() < deadline:
            time.sleep(0.0001)
        assert int(time.time() * 1000) > previous_ms, "the creation clock did not advance"
        opened = termlib.open_session(root, {"terminal.keep": "plain"}, kind="shell", project="", cwd="")
        ids.append(opened["id"])
        previous_ms = round(datetime.fromisoformat(opened["created"]).timestamp() * 1000)
    rows = [termlib.get(root, i) for i in ids]
    assert all(len(r["created"]) == 23 and r["created"][19] == "." for r in rows)
    assert [r["id"] for r in sorted(rows, key=lambda r: (r["created"], r["id"]))] == ids


@pytest.mark.skipif(not TMUX, reason="tmux is not installed")
def test_a_middle_click_is_not_a_second_paste_from_tmux(tmp_path: Path) -> None:
    # The page pastes on a middle click (the browser's selection); tmux's own
    # binding pasted its buffer as well, and a line just copied in the
    # terminal reached the shell twice. A mouse-reading program keeps the click.
    root = tmp_path / "data"
    root.mkdir()
    try:
        assert termlib.tmux(root, "new-session", "-d", "-s", "mk-probe", "sleep 30").returncode == 0
        keys = termlib.tmux(root, "list-keys", "-T", "root", "MouseDown2Pane").stdout
        assert "MouseDown2Pane" in keys
        assert "paste" not in keys
        assert "send -M" in keys or "send-keys -M" in keys
    finally:
        termlib.tmux(root, "kill-server")


@pytest.mark.skipif(not TMUX, reason="tmux is not installed")
def test_tmux_mouse_bindings_select_without_copying(tmp_path: Path) -> None:
    root = tmp_path / "data"
    root.mkdir()
    try:
        termlib.tmux(root, "new-session", "-d", "-s", "mk-probe", "printf 'selected text\\n'; exec cat")
        for table in ("copy-mode", "copy-mode-vi"):
            keys = termlib.tmux(root, "list-keys", "-T", table).stdout
            assert "MouseDragEnd1Pane" not in keys
            assert "S-MouseDown1Pane" in keys
            assert all("copy-pipe" not in line for line in keys.splitlines()
                       if "DoubleClick1Pane" in line or "TripleClick1Pane" in line)
        assert not termlib.copy_selection(root, "probe")
        assert "selected text" in _wait_screen(root, "probe", "selected text")
        termlib.tmux(root, "copy-mode", "-t", "mk-probe")
        for key in ("history-top", "start-of-line", "begin-selection", "end-of-line"):
            termlib.tmux(root, "send-keys", "-X", "-t", "mk-probe", key)
        assert termlib.pane_pos(root, "probe")["selecting"]
        assert termlib.copy_selection(root, "probe").strip() == "selected text"
        assert termlib.tmux(root, "show-buffer").stdout.strip() == "selected text"
        assert not termlib.copy_selection(root, "probe")
    finally:
        termlib.tmux(root, "kill-server")


@pytest.mark.skipif(not TMUX, reason="tmux is not installed")
def test_typed_text_keeps_its_semicolons_and_dashes(env) -> None:
    c, root, _ = env
    _on(c)
    sid = c.post("/api/terminal/sessions", json={"kind": "shell", "project": "alpha"}).json()["session"]["id"]
    termlib.wait_for_prompt(root, sid)
    # POSIX printf, so the test holds in any $SHELL; the leading - and the ; are the point.
    assert c.post(f"/api/terminal/sessions/{sid}/type", json={"text": "printf -- mk; printf ok;", "enter": True}).status_code == 200
    deadline = time.time() + 4
    while time.time() < deadline and "mkok" not in termlib.tmux(root, "capture-pane", "-p", "-t", termlib.PREFIX + sid).stdout:
        time.sleep(0.1)
    assert "mkok" in termlib.tmux(root, "capture-pane", "-p", "-t", termlib.PREFIX + sid).stdout
    last = c.post(f"/api/terminal/sessions/{sid}/capture", json={"mode": "last"})
    assert last.status_code == 200 and last.json()["text"].startswith("mkok")
    c.post(f"/api/terminal/sessions/{sid}/close", json={})
    assert c.post(f"/api/terminal/sessions/{sid}/type", json={"text": "x"}).status_code == 404


@pytest.mark.skipif(not TMUX, reason="tmux is not installed")
def test_rejected_http_enter_keeps_the_last_successful_anchor(env, monkeypatch):
    import subprocess

    client, root, _ = env
    _on(client)
    sid = _open(client)['id']
    termlib.wait_for_prompt(root, sid)
    path = f'/api/terminal/sessions/{sid}'
    assert client.post(path + '/type', json={'text': 'printf "%s\\n" first-output', 'enter': True}).status_code == 200
    assert '\nfirst-output\n' in _wait_screen(root, sid, '\nfirst-output\n')
    hub = client.app.state.terminal_hub
    initial = hub.last_enter[sid]
    original_tmux = termlib.tmux

    def reject_enter(root, *args, **kwargs):
        if args[0] == 'send-keys' and args[-1] == 'Enter':
            return subprocess.CompletedProcess(args, 1, '', 'failed to deliver Enter')
        return original_tmux(root, *args, **kwargs)

    monkeypatch.setattr(termlib, 'tmux', reject_enter)
    assert client.post(path + '/type', json={'text': 'true', 'enter': True}).status_code == 409
    assert hub.last_enter[sid] == initial
    assert client.post(path + '/capture', json={'mode': 'last'}).json()['text'].startswith('first-output')


@pytest.mark.skipif(not TMUX, reason="tmux is not installed")
def test_http_enter_without_a_pane_position_falls_back_to_screen(env, monkeypatch):
    c, root, _ = env
    _on(c)
    sid = _open(c)["id"]
    termlib.wait_for_prompt(root, sid)
    path = f"/api/terminal/sessions/{sid}"
    hub = c.app.state.terminal_hub
    hub.last_enter[sid] = 2
    import subprocess

    real_read = termlib.tmux_read

    def no_position(root, *args, **kwargs):
        if args[0] == "display-message":
            return subprocess.CompletedProcess(args, 1, "", "")
        return real_read(root, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(termlib, "tmux_read", no_position)
        assert c.post(path + "/type", json={"text": "true", "enter": True}).status_code == 200
    assert c.post(path + "/capture", json={"mode": "last"}).json()["mode"] == "screen"


def _pane_state(root: Path, sid: str, log: Path) -> str:
    """What a failure on a machine we can only reach through CI has to say:
    the shell's pid (a new one: the shell was replaced), the size, the history
    (grown: tmux moved the text), the cursor, all the text, the shell's bytes."""
    target = termlib.PREFIX + sid
    fmt = "pid=#{pane_pid} h=#{window_height} w=#{window_width} hist=#{history_size} cy=#{cursor_y} tmux=#{version}"
    state = termlib.tmux(root, "list-panes", "-t", target, "-F", fmt).stdout.strip()
    text = termlib.tmux(root, "capture-pane", "-p", "-S", "-", "-t", target).stdout
    raw = log.read_bytes() if log.exists() else b""
    return f"{state}\ntext: {text!r}\nbytes: {raw!r}"


@pytest.mark.skipif(not TMUX, reason="tmux is not installed")
@pytest.mark.parametrize("early_query", [False, True])
def test_first_socket_input_survives_tmux_initializing_its_tty(env, monkeypatch, early_query) -> None:
    c, root, _ = env
    _on(c)
    sid = c.post("/api/terminal/sessions", json={"kind": "shell", "project": "alpha"}).json()["session"]["id"]
    termlib.wait_for_prompt(root, sid)
    argv = termlib.attach_argv(root, sid)
    # Model a slow tmux client that flushes the tty before drawing. If input
    # arrives early, select wakes immediately and the flush discards it.
    query = "os.write(1, b'\\x1b[6n'); " if early_query else ""
    startup = (
        "import os, select, sys, termios; "
        "mode = termios.tcgetattr(0); mode[3] |= termios.ICANON; termios.tcsetattr(0, termios.TCSANOW, mode); "
        f"{query}"
        "select.select([0], [], [], 1); "
        "termios.tcflush(0, termios.TCIFLUSH); "
        "os.execvp(sys.argv[1], sys.argv[1:])"
    )
    monkeypatch.setattr(termlib, "attach_argv", lambda *_: [sys.executable, "-c", startup, *argv])
    token = c.get("/api/terminal/state").json()["token"]
    with c.websocket_connect(f"/ws/terminal/{sid}?token={token}") as ws:
        # Split the marker so its full form only appears in command output.
        ws.send_text(json.dumps({"type": "input", "data": "printf '%s%s\\n' sp-early- input\r"}))
        screen = _wait_screen(root, sid, "sp-early-input")
        assert "sp-early-input" in screen, screen


@pytest.mark.skipif(not TMUX, reason="tmux is not installed")
@pytest.mark.parametrize("enable_raw", [True, False])
def test_first_socket_input_reaches_a_client_that_goes_raw_after_its_only_frame(env, monkeypatch, enable_raw) -> None:
    from backend.routers import terminal

    c, _, work = env
    _on(c)
    sid = c.post("/api/terminal/sessions", json={"kind": "shell", "project": "alpha"}).json()["session"]["id"]
    armed = work / "enable-raw"
    received = work / "received-input"
    startup = """
import os
from pathlib import Path
import sys
import time
import tty

os.write(1, b'only frame before raw mode')
while not Path(sys.argv[1]).exists():
    time.sleep(0.01)
tty.setraw(0)
out = Path(sys.argv[2])
temp = out.with_suffix('.tmp')
temp.write_bytes(os.read(0, 4096))
temp.replace(out)
"""
    monkeypatch.setattr(termlib, "attach_argv", lambda *_: [sys.executable, "-c", startup, str(armed), str(received)])
    monkeypatch.setattr(terminal, "TMUX_INPUT_READY_TIMEOUT_S", 1)
    token = c.get("/api/terminal/state").json()["token"]
    with c.websocket_connect(f"/ws/terminal/{sid}?token={token}") as ws:
        assert ws.receive_bytes() == b"only frame before raw mode"
        ws.send_json({"type": "input", "data": "first input", "typed": True})
        if not enable_raw:
            assert ws.receive()["code"] == 4500
            assert not received.exists()
            return
        armed.touch()
        deadline = time.monotonic() + 2
        while not received.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert received.is_file(), "the first input was never written after the client's raw-mode transition"
        assert received.read_bytes() == b"first input"


def _set_range_test_prompt(root: Path, sid: str) -> None:
    # GitHub's macOS hostname once included A5. Keep that collision in both
    # fixtures so a prompt on its own cannot pass for the command's output.
    row = termlib.get(root, sid)
    assert row and termlib.type_into(root, row, "PS1='runner-A5$ '", enter=True)
    termlib.wait_for_prompt(root, sid)
    assert termlib.capture(root, sid)["text"].splitlines()[-1].strip() == "runner-A5$"


@pytest.mark.skipif(not TMUX, reason="tmux is not installed")
def test_a_wrapped_line_above_does_not_shift_the_lines_cut_out(env) -> None:
    """What the page copies goes by the screen's rows. A command wider than the
    pane takes two of them; on CI's macOS a long machine name in the prompt did
    this now and then, and only then did the test above fail."""
    c, root, _ = env
    _on(c)
    sid = c.post("/api/terminal/sessions", json={"kind": "shell", "project": "alpha"}).json()["session"]["id"]
    termlib.wait_for_prompt(root, sid)
    _set_range_test_prompt(root, sid)
    tok = c.get("/api/terminal/state").json()["token"]
    with c.websocket_connect(f"/ws/terminal/{sid}?token={tok}") as ws:
        ws.send_text(json.dumps({"type": "input", "data": f"printf 'A%s\\n' 1 2 3 4 5 # {'x' * 240}\r"}))
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and "A5" not in termlib.capture(root, sid)["text"].splitlines():
            time.sleep(0.1)
    target = termlib.PREFIX + sid
    rows = termlib.tmux(root, "capture-pane", "-p", "-t", target).stdout.split("\n")
    joined = termlib.capture(root, sid)["text"].split("\n")
    # When it fails, say what the pane held (CI's macOS, 2026-11-10: no row was "A2").
    assert any(l.strip() == "A2" for l in rows), f"the pane:\n{chr(10).join(rows)}\njoined:\n{chr(10).join(joined)}"
    row = next(i for i, l in enumerate(rows) if l.strip() == "A2")
    assert row > next(i for i, l in enumerate(joined) if l.strip() == "A2")      # it does take more rows
    pos = c.get(f"/api/terminal/sessions/{sid}/pos").json()
    a = pos["history"] - pos["scroll"] + row
    got = c.post(f"/api/terminal/sessions/{sid}/capture", json={"mode": "range", "from": a, "to": a + 2}).json()
    assert got["text"].split("\n") == ["A2", "A3", "A4"]
    c.post(f"/api/terminal/sessions/{sid}/close", json={})


@pytest.mark.skipif(not TMUX, reason="tmux is not installed")
def test_lines_are_cut_out_by_their_absolute_ids(env) -> None:
    c, root, _ = env
    _on(c)
    sid = c.post("/api/terminal/sessions", json={"kind": "shell", "project": "alpha"}).json()["session"]["id"]
    termlib.wait_for_prompt(root, sid)
    _set_range_test_prompt(root, sid)
    tok = c.get("/api/terminal/state").json()["token"]
    log = root / "pane-bytes.log"
    termlib.tmux(root, "pipe-pane", "-t", termlib.PREFIX + sid, f"cat >> {shlex.quote(str(log))}")
    # Typed over the socket, as the page types: the Enter stamps the history.
    with c.websocket_connect(f"/ws/terminal/{sid}?token={tok}") as ws:
        ws.send_text(json.dumps({"type": "input", "data": "printf 'A%s\\n' 1 2 3 4 5\r"}))
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and "A5" not in termlib.capture(root, sid)["text"].splitlines():
            time.sleep(0.1)
        inside = _pane_state(root, sid, log)
    screen = termlib.capture(root, sid)
    after = _pane_state(root, sid, log)
    assert screen["lines"] >= 5 and "A5" in screen["text"].splitlines(), f"INSIDE THE SOCKET\n{inside}\nAFTER IT\n{after}"

    # The row that shows A2, anchored to an absolute id, survives arithmetic.
    pos = c.get(f"/api/terminal/sessions/{sid}/pos").json()
    # Counted on the screen's own rows, as the page counts them: the screen's
    # text joins a wrapped line, so its lines can sit a row above the screen's.
    rows = termlib.tmux(root, "capture-pane", "-p", "-t", termlib.PREFIX + sid).stdout.split("\n")
    idx = next(i for i, l in enumerate(rows) if l.strip() == "A2")
    a = pos["history"] - pos["scroll"] + idx
    got = c.post(f"/api/terminal/sessions/{sid}/capture", json={"mode": "range", "from": a, "to": a + 2}).json()
    assert got["text"].split("\n") == ["A2", "A3", "A4"] and got["truncated"] is False, (
        f"INSIDE THE SOCKET\n{inside}\nAFTER IT\n{after}\nNOW\n{_pane_state(root, sid, log)}\npos {pos} a {a} idx {idx}")

    # "last": everything since that Enter — the output, not the command line.
    last = c.post(f"/api/terminal/sessions/{sid}/capture", json={"mode": "last"}).json()
    assert last["mode"] == "last"
    assert last["text"].split("\n")[0] == "A1" and "printf" not in last["text"]

    bad = c.post(f"/api/terminal/sessions/{sid}/capture", json={"mode": "range", "from": "x"})
    assert bad.status_code == 422
    c.post(f"/api/terminal/sessions/{sid}/close", json={})


@pytest.mark.skipif(not TMUX, reason="tmux is not installed")
def test_a_pane_keeps_the_history_it_was_born_with_and_comes_back_to_the_bottom(env) -> None:
    c, root, _ = env
    _on(c)
    c.post("/api/settings", json={"values": {"terminal.scrollback": "10000"}})
    assert c.get("/api/terminal/state").json()["scrollback"] == 10000
    sid = c.post("/api/terminal/sessions", json={"kind": "shell", "project": "alpha"}).json()["session"]["id"]
    termlib.wait_for_prompt(root, sid)
    limit = termlib.tmux(root, "display-message", "-p", "-t", termlib.PREFIX + sid, "#{history_limit}").stdout.strip()
    assert limit == "10000"

    # Output enough to scroll, climb into it, and come back.
    termlib.type_into(root, termlib.get(root, sid), "seq 1 200", enter=True)
    screen = _wait_screen(root, sid, "\n200\n")
    assert "\n200\n" in screen, screen
    termlib.tmux(root, "copy-mode", "-t", termlib.PREFIX + sid)
    termlib.tmux(root, "send-keys", "-X", "-t", termlib.PREFIX + sid, "-N", "30", "scroll-up")
    assert termlib.pane_pos(root, sid)["scroll"] > 0
    back = c.post(f"/api/terminal/sessions/{sid}/bottom", json={}).json()
    assert back["scroll"] == 0
    c.post(f"/api/terminal/sessions/{sid}/close", json={})


@pytest.mark.skipif(not TMUX, reason="tmux is not installed")
def test_a_printed_path_opens_in_the_editor_where_the_shell_stands(env, monkeypatch) -> None:
    c, root, work = env
    _on(c)
    (work / "sub").mkdir()
    (work / "sub" / "app.ts").write_text("x\n", encoding="utf-8")
    launched: list[list[str]] = []
    real_which = termlib.shutil.which
    # VS Code "installed", nothing else; tmux stays the real one.
    monkeypatch.setattr(termlib.shutil, "which", lambda name: "/usr/bin/code" if name == "code"
                        else (real_which(name) if name == "tmux" else None))
    monkeypatch.setattr(termlib, "_spawn", launched.append)
    assert c.get("/api/terminal/state").json()["editor"] == "vscode"

    sid = c.post("/api/terminal/sessions", json={"kind": "shell", "project": "alpha"}).json()["session"]["id"]
    termlib.wait_for_prompt(root, sid)
    # The shell moves; a relative path it prints now means sub/…
    termlib.type_into(root, termlib.get(root, sid), "cd sub && echo changed-$((3+4))", enter=True)
    assert "changed-7" in _wait_screen(root, sid, "changed-7")
    got = c.post(f"/api/terminal/sessions/{sid}/open", json={"path": "app.ts", "line": 42, "col": 3})
    assert got.status_code == 200, got.text
    assert launched == [["/usr/bin/code", "-g", f"{(work / 'sub' / 'app.ts').resolve()}:42:3"]]

    assert c.post(f"/api/terminal/sessions/{sid}/open", json={"path": "nope.ts"}).status_code == 404
    c.post("/api/settings", json={"values": {"terminal.editor": "off"}})
    assert c.get("/api/terminal/state").json()["editor"] == ""
    assert c.post(f"/api/terminal/sessions/{sid}/open", json={"path": "app.ts"}).status_code == 409
    c.post(f"/api/terminal/sessions/{sid}/close", json={})


def test_the_snapshot_says_the_terminal_is_on_when_the_setting_says_so(env) -> None:
    # The project's Terminals tab reads the snapshot: it must agree with /state.
    c, _, _ = env
    assert c.get("/api/snapshot").json()["capabilities"]["terminal_enabled"] is False
    _on(c)
    assert c.get("/api/terminal/state").json()["enabled"] is True
    assert c.get("/api/snapshot").json()["capabilities"]["terminal_enabled"] is True


def test_a_server_on_any_port_trusts_its_own_pages(monkeypatch) -> None:
    from backend.config import Settings
    monkeypatch.delenv("SP_CORS_ORIGINS", raising=False)
    monkeypatch.delenv("SCAN_CORS_ORIGINS", raising=False)
    monkeypatch.setenv("SP_PORT", "8129")
    got = Settings.from_env().cors_origins
    assert "http://127.0.0.1:8129" in got and "http://127.0.0.1:5173" in got


def test_idle_terminals_do_not_take_the_threads_the_server_works_on() -> None:
    """Each pump waits in a blocking read for its terminal's life. In the
    default executor, about eight idle terminals left asyncio.to_thread no
    thread to run on."""
    import asyncio
    from types import SimpleNamespace
    from backend.routers.terminal import _pump

    async def main() -> None:
        pipes = [os.pipe() for _ in range(40)]
        sessions = [SimpleNamespace(closed=False, buffer=bytearray(), subscribers=set(),
                                    read_chunk=lambda fd=r: os.read(fd, 8192)) for r, _ in pipes]
        pumps = [asyncio.create_task(_pump(s)) for s in sessions]
        try:
            await asyncio.sleep(0.1)
            assert await asyncio.wait_for(asyncio.to_thread(lambda: 7), 3) == 7
            for _, w in pipes:
                os.write(w, b"x")
        finally:
            for _, w in pipes:
                os.close(w)
            try:
                await asyncio.wait_for(asyncio.gather(*pumps), 3)
            finally:
                for r, _ in pipes:
                    os.close(r)
        assert all(s.buffer == b"x" for s in sessions)

    asyncio.run(main())


@unix_pty
def test_a_terminal_gets_its_environment_without_the_server_changing_its_own() -> None:
    from backend.routers.terminal import PtySession

    s = PtySession("tq-env", ["/bin/sh", "-c", "echo got-$SP_TERMINAL-$HOME"], "/", 80, 24,
                   {"SP_TERMINAL": "tq-env"})
    seen = b""
    deadline = time.time() + 5
    while b"got-" not in seen or not seen.endswith(b"\n") and time.time() < deadline:
        try:
            chunk = os.read(s.fd, 1024)
        except OSError:
            break
        if not chunk:
            break
        seen += chunk
    s.close()
    assert f"got-tq-env-{os.environ.get('HOME', '')}".encode() in seen
    assert os.environ.get("SP_TERMINAL") != "tq-env"


@unix_pty
def test_close_skips_signalling_and_reaping_an_exited_child(monkeypatch) -> None:
    from types import SimpleNamespace

    from backend import terminal_pty

    session = terminal_pty.PtySession("tq-exit", ["/bin/sh", "-c", "exit 7"], "/", 80, 24, {})
    deadline = time.monotonic() + 5
    try:
        while session.alive():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        calls = []
        monkeypatch.setattr(terminal_pty, "os", SimpleNamespace(
            close=os.close,
            kill=lambda *args: calls.append(("kill", args)),
            waitpid=lambda *args: calls.append(("waitpid", args)),
        ))
        session.close()
        assert not calls
    finally:
        session.release()


@unix_pty
def test_the_foreground_program_is_named_without_proc(monkeypatch) -> None:
    """macOS has no /proc: the program comes from ps there."""
    from backend.routers.terminal import PtySession

    s = PtySession("tq-fg", ["sleep", "5"], "/", 80, 24, {})
    try:
        deadline = time.time() + 3
        while termlib.foreground_of_fd(s.fd) != "sleep" and time.time() < deadline:
            time.sleep(0.05)
        monkeypatch.setattr(termlib, "_PROC", "/nonexistent-proc")
        assert termlib.foreground_of_fd(s.fd) == "sleep"
    finally:
        s.close()


@pytest.mark.skipif(not TMUX, reason="tmux is not installed")
def test_a_text_frame_that_is_json_but_no_message_is_typed_not_fatal(env) -> None:
    """"5", "null", "[]" parse as JSON and are no message: they ended the
    socket with an AttributeError. They are typed, as text that is no JSON is."""
    c, root, work = env
    _on(c)
    tok = c.get("/api/terminal/state").json()["token"]
    sid = c.post("/api/terminal/sessions", json={"kind": "shell", "project": "alpha", "label": "t"}).json()["session"]["id"]
    deadline = time.time() + 5
    seen = b""
    with c.websocket_connect(f"/ws/terminal/{sid}?token={tok}&cols=80&rows=24") as ws:
        for frame in ("[]", "null"):
            ws.send_text(frame)
        ws.send_text(json.dumps({"type": "input", "data": "\x15echo mk-$((6*7))-alive\r"}))
        while b"mk-42-alive" not in seen and time.time() < deadline:
            seen += ws.receive_bytes()
    assert b"mk-42-alive" in seen
    c.post(f"/api/terminal/sessions/{sid}/close", json={})


def test_a_refused_token_is_told_after_the_handshake_so_the_page_reads_4401(env) -> None:
    """Closed before the handshake, a socket fails with HTTP 403 and a browser
    reports 1006: the page kept the old token after a restart and reconnected
    with it for good. Now the handshake completes, then 4401 says why; a
    token that is not ASCII is a refusal too, not an error."""
    c, _, _ = env
    _on(c)
    from starlette.websockets import WebSocketDisconnect
    for bad in ("nope", "токен", "x" * 5000):
        opened = False
        with pytest.raises(WebSocketDisconnect) as e:
            with c.websocket_connect(f"/ws/terminal/t1?token={bad}") as ws:
                opened = True
                ws.receive_bytes()
        assert opened and e.value.code == 4401, bad
    # Another site's page is still turned away at the handshake itself.
    opened = False
    with pytest.raises(WebSocketDisconnect):
        with c.websocket_connect("/ws/terminal/t1?token=nope", headers={"Origin": "https://evil.example"}):
            opened = True
    assert not opened


def test_the_token_is_new_at_each_start_and_never_cached(tmp_path: Path, monkeypatch) -> None:
    from backend.routers import terminal
    monkeypatch.delenv("SP_TOKEN", raising=False)
    root = tmp_path / "data"
    (root / "projects").mkdir(parents=True)
    a, b = create_app(data_root=root, watch=False), create_app(data_root=root, watch=False)
    assert terminal.token_of(a) == terminal.token_of(a) != terminal.token_of(b)
    # SP_TOKEN no longer fixes it: a set one is ignored.
    monkeypatch.setenv("SP_TOKEN", "fixed-token-for-this-test")
    assert terminal.token_of(create_app(data_root=root, watch=False)) != "fixed-token-for-this-test"
    with TestClient(a) as c:
        _on(c)
        r = c.get("/api/terminal/state")
        assert r.headers["cache-control"] == "no-store" and r.json()["token"] == terminal.token_of(a)


# ---------------------------------------------------------------------------
# Roles, sleep and wake, restore after a restart, groups, typing
# ---------------------------------------------------------------------------

needs_tmux = pytest.mark.skipif(not TMUX, reason="tmux is not installed")


def _open(c, **body) -> dict:
    r = c.post("/api/terminal/sessions", json={"kind": "shell", "project": "alpha", **body})
    assert r.status_code == 201, r.text
    return r.json()["session"]


_BOTH_KEEPS = pytest.mark.parametrize("keep", [
    "plain", pytest.param("tmux", marks=pytest.mark.skipif(not TMUX, reason="tmux is not installed"))])


def _outwaits_the_registry(root: Path, monkeypatch, request):
    """Hold the registry past the ordinary lock timeout, counted from the moment
    ``request`` reaches it, and return its answer."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from backend import file_safety

    reached, real = Event(), termlib.edit_json

    def edit(*args, **kwargs):
        reached.set()
        return real(*args, **kwargs)

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as pool:
        patch.setattr(termlib, "edit_json", edit)
        with file_safety.acquire_flock(file_safety.lock_path(termlib.registry_path(root))):
            answer = pool.submit(request)
            assert reached.wait(20)
            time.sleep(file_safety.FILE_LOCK_TIMEOUT_S + 0.5)
            assert not answer.done()
        return answer.result(timeout=20)


@_BOTH_KEEPS
def test_a_close_outwaits_a_busy_registry_and_can_be_sent_again(env, monkeypatch, keep) -> None:
    """23 Dec: the disk stood still for 18 seconds under the registry's lock,
    and three closes that waited for it answered 500 after five."""
    from backend import file_safety

    c, root, _work = env
    assert c.post("/api/settings", json={"values": {"terminal.enabled": True, "terminal.keep": keep}}).status_code == 200
    first, second = _open(c)["id"], _open(c)["id"]
    lock = file_safety.lock_path(termlib.registry_path(root))

    def close(sid: str):
        return c.post(f"/api/terminal/sessions/{sid}/close", json={"actor": "operator"})

    assert _outwaits_the_registry(root, monkeypatch, lambda: close(first)).status_code == 200
    assert termlib.get(root, first) is None

    monkeypatch.setattr(termlib, "OPEN_CLOSE_WAIT_S", 0.2)
    with file_safety.acquire_flock(lock):
        busy = close(second)
    assert busy.status_code == 503 and "disk is busy" in busy.json()["detail"]
    assert termlib.get(root, second) is not None
    assert close(second).status_code == 200
    assert termlib.get(root, second) is None
    if keep == "tmux":
        assert not termlib.alive_tmux(root, second)


@_BOTH_KEEPS
def test_an_open_outwaits_a_busy_registry_and_can_be_sent_again(env, monkeypatch, keep) -> None:
    from backend import file_safety

    c, root, _work = env
    assert c.post("/api/settings", json={"values": {"terminal.enabled": True, "terminal.keep": keep}}).status_code == 200
    termlib.folder(root)
    lock = file_safety.lock_path(termlib.registry_path(root))
    sid = _outwaits_the_registry(root, monkeypatch, lambda: _open(c))["id"]
    assert _row(c, sid)["state"] != "ended"

    monkeypatch.setattr(termlib, "OPEN_CLOSE_WAIT_S", 0.2)
    with file_safety.acquire_flock(lock):
        busy = c.post("/api/terminal/sessions", json={"kind": "shell", "project": "alpha"})
    assert busy.status_code == 503 and "disk is busy" in busy.json()["detail"]
    assert [row["id"] for row in termlib.rows(root)] == [sid]
    again = _open(c)["id"]
    assert _row(c, again)["state"] != "ended"
    for opened in (sid, again):
        assert c.post(f"/api/terminal/sessions/{opened}/close", json={}).status_code == 200


def _busy_when(monkeypatch, name: str, writes) -> None:
    """The registry refuses the writes ``writes(fields)`` names, as after 20 seconds of waiting."""
    from backend import file_safety

    real = getattr(termlib, name)

    def write(*args, **kwargs):
        if writes(args[-1]):
            raise file_safety.FileSafetyError("could not acquire flock on /private/sessions.json.lock")
        return real(*args, **kwargs)

    monkeypatch.setattr(termlib, name, write)


@pytest.mark.parametrize("field", ["shell_pid", "typed", "both"])
@pytest.mark.parametrize("entry", ["open", "wake"])
def test_a_busy_disk_after_the_shell_started_keeps_the_tab_and_its_command(env, monkeypatch, field, entry) -> None:
    c, root, work = env
    assert c.post("/api/settings", json={"values": {"terminal.enabled": True, "terminal.keep": "plain"}}).status_code == 200
    marker = work / "ran"
    command = f"echo ran >> {marker}"
    if entry == "wake":
        sid = "tbeef0001"
        termlib.put(root, {"id": sid, "kind": "shell", "role": "server", "backend": "plain", "project": "alpha",
                           "cwd": str(work), "command": command, "wake": command, "asleep": True,
                           "created": "2026-11-30T10:00:00.000"})
    hub = c.app.state.terminal_hub

    def lost(fields) -> bool:
        # The claim carries the pid too: «shell_pid» is the note written alone.
        first = "typed" not in fields and "shell_pid" in fields
        return "woken_at" not in fields and (first and field != "typed" or "typed" in fields and field != "shell_pid")

    with monkeypatch.context() as disk:
        _busy_when(disk, "update", lost)
        if entry == "open":
            sid = _open(c, command=command)["id"]
        else:
            assert c.post(f"/api/terminal/sessions/{sid}/wake", json={}).status_code == 200
        # A live shell and its row, never one without the other.
        assert hub.sessions[sid].alive() and [row["id"] for row in termlib.rows(root)] == [sid]
        token = c.get("/api/terminal/state").json()["token"]
        if field != "shell_pid":
            time.sleep(1)
            assert not marker.exists()
            with c.websocket_connect(f"/ws/terminal/{sid}?token={token}") as view:
                closed = view.receive()
            assert closed["code"] == 4500 and "disk is busy" in closed["reason"] and "/private" not in closed["reason"]
            assert hub.sessions[sid].alive()
    with c.websocket_connect(f"/ws/terminal/{sid}?token={token}"):
        deadline = time.time() + 10
        # The shell makes the file before the command writes into it.
        while not (marker.exists() and marker.read_text()) and time.time() < deadline:
            time.sleep(0.05)
        time.sleep(0.5)
    assert marker.read_text() == "ran\n"      # once
    # The first view also writes which process holds the tab: AgentOps confirms
    # a Codex without tmux only by it.
    from backend import hookshared, tablink
    from backend.agentops import spawn_reconcile

    row = termlib.get(root, sid)
    assert row["shell_pid"] == hub.sessions[sid].pid and hookshared.process_runs(row["shell_pid"], row["shell_pid_started"])
    agent = "codex-aabbccdd"
    monkeypatch.setattr(tablink, "chat_meta", lambda *_: {"terminal": sid, "tool": "codex"})
    monkeypatch.setattr(tablink, "recorded_tab_holds", lambda *_args, **_kwargs: "process")
    links = {sid: {"agent_id": agent, "by": "remembered"}}
    running = {**row, "program": "codex", "state": "waiting", "agent_id": agent}
    assert spawn_reconcile.live_link(root, sid, running, "codex", links)
    assert not spawn_reconcile.live_link(root, sid, {**running, "shell_pid_started": 1.0}, "codex", links)


def test_a_view_completes_the_shell_note_and_never_spoils_it(env, monkeypatch) -> None:
    from backend import hookshared

    c, root, _work = env
    assert c.post("/api/settings", json={"values": {"terminal.enabled": True, "terminal.keep": "plain"}}).status_code == 200
    with monkeypatch.context() as disk:
        _busy_when(disk, "update", lambda fields: "shell_pid" in fields)
        sid = _open(c)["id"]      # no command: nothing to claim, the note goes alone
    pid = c.app.state.terminal_hub.sessions[sid].pid
    known = {"shell_pid": pid, "shell_pid_started": hookshared.process_run_start(pid)}
    token = c.get("/api/terminal/state").json()["token"]

    def after_a_view() -> dict:
        with c.websocket_connect(f"/ws/terminal/{sid}?token={token}") as view:
            view.receive_bytes()
        row = termlib.get(root, sid)
        return {key: row.get(key) for key in known}

    assert after_a_view() == known
    termlib.update(root, sid, {"shell_pid_started": 0.0})
    assert after_a_view() == known
    with monkeypatch.context() as unreadable:
        unreadable.setattr(hookshared, "process_run_start", lambda _pid: None)
        assert after_a_view() == known


def test_a_plain_tab_proves_its_shell_where_ps_prints_whole_seconds(env, monkeypatch) -> None:
    """macOS: the start came from ps without a fraction, and the exact check of
    the same process then never matched."""
    import math

    from backend import hookshared

    c, root, _work = env
    assert c.post("/api/settings", json={"values": {"terminal.enabled": True, "terminal.keep": "plain"}}).status_code == 200
    exact = hookshared.process_started
    monkeypatch.setattr(hookshared, "_has_procfs", lambda: False)
    monkeypatch.setattr(hookshared, "process_started", lambda pid: (got := exact(pid)) and float(math.floor(got)) - 1)
    row = termlib.get(root, _open(c)["id"])
    assert hookshared.process_runs(row["shell_pid"], row["shell_pid_started"])


@pytest.mark.skipif(not TMUX, reason="tmux is not installed")
@pytest.mark.parametrize("launch, ending", [("run", ""), ("type", ""), ("type", "\r"), ("type", "\n")],
                         ids=["run", "type", "type with CR", "type with LF"])
@pytest.mark.parametrize("entry", ["open", "wake"])
def test_a_command_that_may_have_run_is_never_sent_again_blindly(env, monkeypatch, entry, launch, ending) -> None:
    """tmux gets the command before the registry's last write. When that write
    fails, «open it again» would run the command twice."""
    c, root, work = env
    # bash gets the text as it is written; for sh it is quoted, and a line end stays inside.
    # The home folder is empty: nobody's profile runs.
    monkeypatch.setenv("SHELL", shutil.which("bash") or "bash")
    monkeypatch.setenv("HOME", str(work))
    assert c.post("/api/settings", json={"values": {"terminal.enabled": True, "terminal.launch": launch}}).status_code == 200
    marker = work / "ran"
    command = f"echo ran >> {marker}{ending}"
    runs = launch == "run" or bool(ending)
    sid = "tbeef0002"
    if entry == "wake":
        termlib.put(root, {"id": sid, "kind": "shell", "role": "shell", "backend": "tmux", "project": "alpha",
                           "cwd": str(work), "command": command, "wake": command, "asleep": True,
                           "created": "2026-11-30T10:00:00.000"})

    def last_write(fields) -> bool:
        if ("woken_at" if entry == "wake" else "server") not in fields:
            return False
        deadline = time.time() + 10
        while runs and not (marker.exists() and marker.read_text()) and time.time() < deadline:
            time.sleep(0.05)
        return True

    with monkeypatch.context() as disk:
        _busy_when(disk, "update" if entry == "wake" else "put", last_write)
        if entry == "wake":
            busy = c.post(f"/api/terminal/sessions/{sid}/wake", json={})
        else:
            busy = c.post("/api/terminal/sessions", json={"kind": "shell", "project": "alpha", "command": command})
    assert busy.status_code == 503, busy.text
    detail = busy.json()["detail"]
    assert "disk is busy" in detail and "/private" not in detail
    if runs:
        assert marker.read_text() == "ran\n" and "may have run" in detail and "Open it again" not in detail
    else:
        assert not marker.exists() and "Open it again" in detail
    assert not termlib.tmux_panes(root)
    assert [row["id"] for row in termlib.rows(root)] == ([sid] if entry == "wake" else [])


def _row(c, sid: str) -> dict:
    return next(x for x in c.get("/api/terminal/sessions").json()["sessions"] if x["id"] == sid)


def _screen(root: Path, sid: str, *, ansi: bool = False) -> str:
    flags = ("-p", "-e") if ansi else ("-p",)
    return termlib.tmux(root, "capture-pane", *flags, "-t", termlib.PREFIX + sid).stdout


def _wait_screen(root: Path, sid: str, text: str, timeout: float = 5.0, *, ansi: bool = False) -> str:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        got = _screen(root, sid, ansi=ansi)
        if text in got:
            return got
        time.sleep(0.1)
    return _screen(root, sid, ansi=ansi)


@needs_tmux
@pytest.mark.parametrize("apply_resize", [True, False])
def test_tmux_input_after_resize_waits_for_the_shells_actual_size(env, monkeypatch, apply_resize: bool) -> None:
    import termios
    from threading import Event
    from types import SimpleNamespace

    from backend.routers import terminal

    c, root, work = env
    _on(c)
    sid = _open(c)["id"]
    target = termlib.PREFIX + sid
    # Tmux may redraw at the outer size before resizing the shell's own tty.
    # Hold its inner width manually until the test releases it.
    window = termlib.tmux(root, "resize-window", "-t", target, "-x", "63", "-y", "33")
    assert window.returncode == 0, window.stderr
    size_file = work / "typed-size"
    pending = shlex.quote(str(size_file.with_suffix(".pending")))
    command = f"stty size > {pending} && mv {pending} {shlex.quote(str(size_file))}\r"
    barrier = ":\r"
    waiting_or_written, release_poll, barrier_written = Event(), Event(), Event()
    sizes = []
    writes = []
    clock = None

    def monotonic():
        return time.monotonic() if clock is None else clock

    def observe_size(fd):
        size = termios.tcgetwinsize(fd)
        sizes.append(size)
        return size

    def poll(seconds):
        nonlocal clock
        waiting_or_written.set()
        assert release_poll.wait(5), "the test did not release the pane-size poll"
        if not apply_resize and clock is not None:
            clock += seconds
        else:
            time.sleep(seconds)

    write = terminal.PtySession.write

    def observe_write(session, data):
        if session.session_id == sid:
            if data == command.encode():
                writes.append(monotonic())
                waiting_or_written.set()
            elif data == barrier.encode():
                barrier_written.set()
        return write(session, data)

    monkeypatch.setattr(terminal, "termios", SimpleNamespace(tcgetwinsize=observe_size, error=termios.error))
    monkeypatch.setattr(terminal, "time", SimpleNamespace(monotonic=monotonic, sleep=poll, time=time.time))
    monkeypatch.setattr(terminal.PtySession, "write", observe_write)
    token = c.get("/api/terminal/state").json()["token"]
    with c.websocket_connect(f"/ws/terminal/{sid}?token={token}&cols=63&rows=33") as ws:
        ws.receive_bytes()
        clock = 0.0
        try:
            ws.send_json({"type": "resize", "cols": 128, "rows": 33})
            ws.send_json({"type": "input", "data": command, "typed": True})
            assert waiting_or_written.wait(5), "the socket did not process the input"
            assert writes == [], "input reached the shell while its tty still had the old size"
            assert sizes == [(33, 63)]
            if apply_resize:
                window = termlib.tmux(root, "resize-window", "-t", target, "-x", "128", "-y", "33")
                assert window.returncode == 0, window.stderr
            release_poll.set()
            # The next input is handled only after the tested frame is finished.
            ws.send_json({"type": "input", "data": barrier, "typed": True})
            assert barrier_written.wait(5), "the socket did not finish delivering the input"
            assert writes == pytest.approx([0.0 if apply_resize else 0.4])
            deadline = time.monotonic() + 5
            while not size_file.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert size_file.read_text(encoding="utf-8").split() == ["33", "128" if apply_resize else "63"]
        finally:
            clock = None
            release_poll.set()


@needs_tmux
def test_a_terminal_has_a_role(env) -> None:
    c, _, _ = env
    _on(c)
    shell = _open(c)
    server = _open(c, role="server", command="echo serving", label="web")
    rows = {x["id"]: x for x in c.get("/api/terminal/sessions").json()["sessions"]}
    assert rows[shell["id"]]["role"] == "shell" and rows[server["id"]]["role"] == "server"


@needs_tmux
def test_a_server_sleeps_and_wakes_running_its_command_again(env) -> None:
    c, root, _ = env
    _on(c)
    s = _open(c, role="server", command="echo up-$((6*7))", label="web")
    assert "up-42" in _wait_screen(root, s["id"], "up-42")
    got = c.post(f"/api/terminal/sessions/{s['id']}/sleep", json={}).json()["session"]
    assert got["state"] == "asleep" and got["wake"] == "echo up-$((6*7))"
    assert not termlib.alive_tmux(root, s["id"])
    from starlette.websockets import WebSocketDisconnect
    tok = c.get("/api/terminal/state").json()["token"]
    with pytest.raises(WebSocketDisconnect) as refused:
        with c.websocket_connect(f"/ws/terminal/{s['id']}?token={tok}") as ws:
            ws.receive_bytes()
    assert refused.value.code == 4000 and refused.value.reason == "asleep"
    assert not termlib.alive_tmux(root, s["id"])
    assert _row(c, s["id"])["command"] == s["command"]
    assert _row(c, s["id"])["created"] == s["created"]
    listed = c.get("/api/terminal/sessions").json()
    assert listed["counts"]["asleep"] == 1 and listed["counts"]["ended"] == 0
    # Asleep is not lost: Restore does not offer it.
    assert c.get("/api/terminal/restore").json()["needed"] == 0
    woke = c.post(f"/api/terminal/sessions/{s['id']}/wake", json={}).json()["session"]
    assert woke["id"] == s["id"] and woke["state"] != "asleep" and woke["label"] == "web" and woke["role"] == "server"
    assert "up-42" in _wait_screen(root, s["id"], "up-42")
    # Waking one that is awake changes nothing.
    assert c.post(f"/api/terminal/sessions/{s['id']}/wake", json={}).json()["session"]["state"] != "asleep"
    termlib.tmux(root, "kill-session", "-t", termlib.PREFIX + s["id"])
    bare = c.post(f"/api/terminal/sessions/{s['id']}/wake", json={"shell": True}).json()["session"]
    assert bare["id"] == s["id"] and bare["command"] == s["command"] and bare["wake"] == ""
    assert "up-42" not in _screen(root, s["id"])


@needs_tmux
def test_a_plain_shell_wakes_empty(env) -> None:
    c, root, _ = env
    _on(c)
    s = _open(c, command="echo once-$((2*3))")
    assert "once-6" in _wait_screen(root, s["id"], "once-6")
    assert c.post(f"/api/terminal/sessions/{s['id']}/sleep", json={}).json()["session"]["wake"] == ""
    c.post(f"/api/terminal/sessions/{s['id']}/wake", json={})
    termlib.type_into(root, termlib.get(root, s["id"]), "echo awake-$((3+4))", enter=True)
    screen = _wait_screen(root, s["id"], "awake-7")
    assert "awake-7" in screen
    assert "once-6" not in screen
    # The command it was opened with is still on its row.
    assert _row(c, s["id"])["command"] == "echo once-$((2*3))"


def test_what_a_terminal_runs_when_it_comes_back() -> None:
    wc = termlib.wake_command
    assert wc({"kind": "resume", "command": "claude -r abc"}) == "claude -r abc"
    # A terminal that started an agent on a task: the agent's session, never a second start.
    assert wc({"kind": "start", "command": "claude 'do the task'"}, "claude -r xyz") == "claude -r xyz"
    assert wc({"kind": "start", "command": "claude 'do the task'"}) == ""
    assert wc({"kind": "shell", "role": "server", "command": "npm run dev"}) == "npm run dev"
    assert wc({"kind": "shell", "command": "ls"}) == ""


# A Claude input box with the physical cursor on its editable row.
_RESTORE_COMPOSER = "─" * 40 + "\n❯\u00a0\n" + "─" * 40 + "\n\x1b[2A\x1b[3G"


@needs_tmux
def test_after_a_restart_restore_brings_back_what_was_not_asleep(env, monkeypatch) -> None:
    c, root, _ = env
    _on(c)
    command = "echo back-$((5*5)); exec sleep 30;"
    web = _open(c, role="server", command=command, label="web")
    sh = _open(c, label="scratch")
    from backend.db import ViewStore
    monkeypatch.setattr(termlib, "agent_links", lambda _root, **_options: {sh["id"]: {"agent_id": "cc-aaaa1111"}})
    monkeypatch.setattr(ViewStore, "agents", lambda _self: [
        {"agent_id": "cc-aaaa1111", "tool": "claude-code", "session_ref": "captured"},
    ])
    screen = "linked-6\n" + _RESTORE_COMPOSER
    resume = shlex.join([sys.executable, "-c", f"import time; print({screen!r}, end='', flush=True); time.sleep(90)"])
    monkeypatch.setattr(termlib, "resume_command", lambda tool, ref:
                        resume if (tool, ref) == ("claude-code", "captured") else "")
    napping = _open(c, role="server", command="echo nap", label="docs")
    c.post(f"/api/terminal/sessions/{napping['id']}/sleep", json={})
    assert c.get("/api/terminal/restore").json()["needed"] == 0
    # The computer restarts: the tmux server and every session in it are gone.
    termlib.tmux(root, "kill-server")
    time.sleep(0.3)
    from starlette.websockets import WebSocketDisconnect
    tok = c.get("/api/terminal/state").json()["token"]
    with pytest.raises(WebSocketDisconnect) as refused:
        with c.websocket_connect(f"/ws/terminal/{web['id']}?token={tok}") as ws:
            ws.receive_bytes()
    assert refused.value.code == 4000
    assert _row(c, web["id"])["created"] == web["created"]
    assert _row(c, web["id"])["command"] == web["command"]
    state = c.get("/api/terminal/restore").json()
    assert {x["id"] for x in state["sessions"]} == {web["id"], sh["id"]}
    assert next(x for x in state["sessions"] if x["id"] == web["id"])["wake"] == command
    done = c.post("/api/terminal/restore", json={}).json()
    assert done["restored"] == 2 and all(r["ok"] for r in done["results"]), done
    assert _row(c, sh["id"])["agent_id"] == "cc-aaaa1111"
    assert "back-25" in _wait_screen(root, web["id"], "back-25")
    assert "linked-6" in _wait_screen(root, sh["id"], "linked-6")
    assert _row(c, napping["id"])["state"] == "asleep"
    assert c.get("/api/terminal/restore").json()["needed"] == 0


def test_restore_refreshes_a_cached_link_after_the_pane_disappears(tmp_path, monkeypatch):
    root = tmp_path / "data"
    sid, agent = "test-restore", "codex-aabb0011"
    registry = termlib.registry_path(root)
    registry.parent.mkdir(parents=True)
    registry.write_text(json.dumps({"sessions": [
        {"id": sid, "backend": "tmux", "server": "before", "kind": "shell"},
    ]}), encoding="utf-8")
    chat = root / "projects" / "alpha" / "chats" / agent
    chat.mkdir(parents=True)
    (chat / "meta.json").write_text(json.dumps({
        "agent_id": agent, "tool": "codex", "terminal": sid,
    }), encoding="utf-8")
    crumb = root / ".sessions" / "fixture" / "live.json"
    crumb.parent.mkdir(parents=True)
    crumb.write_text(json.dumps({
        "agent_id": agent, "at": time.time(), "pids": [os.getpid()],
    }), encoding="utf-8")
    panes = {sid: {"fg": "codex", "activity": time.time(), "dead": False, "pid": str(os.getpid())}}
    monkeypatch.setattr(termlib, "tmux_panes", lambda _: panes)
    monkeypatch.setattr(termlib, "tmux_server_pid", lambda _: "after")
    monkeypatch.setattr(termlib, "_link_cache", (None, 0.0, {}))
    app = create_app(data_root=root, watch=False, run_monitor=False)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        links = termlib.agent_links(root, fresh=True)
        assert links[sid]["agent_id"] == agent
        # Keep the positive entry in its TTL regardless of test host load.
        monkeypatch.setattr(termlib, "_link_cache", (root, float("inf"), links))
        panes.clear()
        response = client.get("/api/terminal/restore")
        assert response.status_code == 200, response.text
        assert response.json()["needed"] == 1
        assert response.json()["sessions"][0]["agent_id"] == ""


@needs_tmux
def test_a_restored_server_that_exits_is_down_with_its_reason_and_can_be_retried(env):
    c, root, work = env
    _on(c)
    startup = work / "run-dev.sh"
    startup.write_text("printf 'configuration unavailable\\n'; exit 9\n", encoding="utf-8")
    tab = _open(c, role="server", command=f"sh {shlex.quote(str(startup))}", label="broken dev")
    termlib.tmux(root, "kill-server")

    reply = c.post("/api/terminal/restore", json={}).json()
    assert reply["restored"] == 0 and reply["results"][0]["status"] == "failed", reply
    assert "configuration unavailable" in reply["results"][0]["error"]
    service = next(row for row in c.get("/api/terminal/services").json()["services"] if row["id"] == tab["id"])
    assert service["state"] == "down" and service["reason"] == "restore_failed"
    assert "configuration unavailable" in service["error"]
    assert c.get("/api/terminal/restore").json()["needed"] == 1

    startup.write_text("exec sleep 30\n", encoding="utf-8")
    retry = c.post("/api/terminal/restore", json={}).json()
    assert retry["restored"] == 1 and retry["results"][0]["status"] == "restored", retry


@pytest.mark.parametrize(("snapshot", "image", "descendant_group", "launcher", "expected"), [
    ("  140   142\n", "/bin/bash", 142, False, (142, 3.0)),
    ("  140   140\n", "/bin/bash", 140, False, None),
    ("  140   140\n", "/bin/bash", 142, False, None),
    ("  140   140\n", "/bin/bash", None, False, None),
    ("  140   140\n", "/Library/Frameworks/Python.framework/Versions/3.12/bin/python3.12", None, True, None),
    ("  140   140\n", "/usr/bin/env", None, False, None),
    ("  140   140\n", "/bin/sleep", None, False, (140, 1.0)),
    ("  140     0\n", "/bin/sleep", None, False, None),
    ("  140    -1\n", "/bin/sleep", None, False, None),
    ("", "/bin/sleep", None, False, None),
], ids=["foreground-child", "unseparated-child", "background-child", "shell-path", "bootstrap", "env-shim",
        "exec-in-pane", "no-tty-group", "lost-tty", "unavailable"])
def test_service_process_requires_a_verified_foreground_job(monkeypatch, snapshot, image, descendant_group, launcher, expected):
    import subprocess
    from types import SimpleNamespace

    import psutil

    # BSD ps renders the terminal's pgrp and tpgid as space-padded columns.
    def ps(args, **options):
        assert args == ["/bin/ps", "-p", "140", "-o", "pgid=", "-o", "tpgid="] or args == [
            "/bin/ps", "-p", "140", "-o", "tpgid="]
        fields = snapshot.split()
        output = snapshot if "pgid=" in args else fields[-1] + "\n" if fields else ""
        return subprocess.CompletedProcess(args, 0, output, "")

    child = SimpleNamespace(pid=142, name=lambda: "sleep", exe=lambda: "/bin/sleep",
                            status=lambda: psutil.STATUS_SLEEPING, create_time=lambda: 3.0)
    pane = SimpleNamespace(
        pid=140, name=lambda: image if descendant_group is None else "bash", exe=lambda: image,
        status=lambda: psutil.STATUS_SLEEPING, create_time=lambda: 1.0,
        cmdline=lambda: [image, "-I", "-c", termlib._RESTORE_BOOTSTRAP] if launcher else [image],
        children=lambda recursive: [child] if descendant_group is not None else [],
    )
    groups = {pane.pid: 140, child.pid: descendant_group}
    monkeypatch.setattr(termlib.subprocess, "run", ps)
    monkeypatch.setattr(psutil, "Process", lambda _pid: pane)
    monkeypatch.setattr(termlib, "os", SimpleNamespace(name="posix", getpgid=groups.__getitem__))
    assert termlib.service_process("sleep", "140") == expected


def test_service_process_requires_a_pane_pid() -> None:
    assert termlib.service_process("sleep", "") is None


@pytest.fixture(params=(False, True), ids=("native-shell", "invocation-monitor-reset"))
def service_shell(request, env, monkeypatch):
    import shutil

    _, _, work = env
    if request.param:
        # Reproduce an older shell clearing invocation-time monitor mode.
        # The real shell still runs the command and reports actual tty groups.
        bash = shutil.which("bash")
        assert bash is not None
        shim = work / "bash"
        shim.write_text(
            "#!/bin/sh\n"
            'if [ "${3-}" = "-m" ]; then shift 3; set -- --noprofile --norc "$@"; fi\n'
            f'exec {shlex.quote(bash)} "$@"\n',
            encoding="utf-8",
        )
        shim.chmod(0o755)
        monkeypatch.setenv("PATH", str(work) + os.pathsep + os.environ["PATH"])
    return env


@needs_tmux
def test_restore_verifies_a_service_under_a_foreground_shell(service_shell, monkeypatch):
    import socket
    import subprocess
    from collections import deque
    from urllib.request import ProxyHandler, build_opener

    import psutil

    c, root, work = service_shell
    _on(c)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    service = work / "serve.py"
    # HTTPServer resolves its hostname between bind and listen. The fixture
    # needs a real HTTP response on loopback without waiting for reverse DNS.
    service.write_text(
        "import sys\n"
        "from http.server import SimpleHTTPRequestHandler\n"
        "from socketserver import TCPServer\n"
        "with TCPServer(('127.0.0.1', int(sys.argv[1])), SimpleHTTPRequestHandler) as server:\n"
        "    server.serve_forever()\n",
        encoding="utf-8",
    )
    wrapper = work / "run-service.sh"
    server = shlex.join([sys.executable, str(service), str(port)])
    # A command after Python keeps the shell in the foreground process group.
    wrapper.write_text(server + "\nprintf 'service exited\\n'\n", encoding="utf-8")
    tab = _open(c, role="server", command=shlex.join(["/bin/sh", str(wrapper)]))
    termlib.tmux(root, "kill-server").check_returncode()
    opener = build_opener(ProxyHandler({}))
    url = f"http://127.0.0.1:{port}/"
    observed = []
    attempts = deque(maxlen=8)
    first_verified = None
    service_process = termlib.service_process

    def process_snapshot(pid):
        if not pid.isdecimal():
            return "No pane PID was reported."
        pids = [pid]
        try:
            pids.extend(str(child.pid) for child in psutil.Process(int(pid)).children(recursive=True))
        except psutil.Error as exc:
            children_error = f"Child lookup failed: {exc}\n"
        else:
            children_error = ""
        try:
            ps = subprocess.run(
                ["/bin/ps", "-ww", "-p", ",".join(pids), "-o", "pid,ppid,pgid,tpgid,state,tty,command"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, timeout=1,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return f"{children_error}ps failed for {pids}: {exc}"
        return f"{children_error}ps exit={ps.returncode} for {pids}\n{ps.stdout}{ps.stderr}"

    def observe_service(foreground, pid=""):
        nonlocal first_verified
        try:
            with opener.open(url, timeout=0.3) as response:
                observed.append(response.status)
                http = f"HTTP {response.status}"
        except OSError as exc:
            http = repr(exc)
        identity = service_process(foreground, pid)
        attempts.append(f"pane_pid={pid!r} foreground={foreground!r} verified={identity!r} http={http}")
        if identity is not None and 200 not in observed and first_verified is None:
            first_verified = process_snapshot(pid)
        return identity

    def diagnostics(result):
        target = termlib.PREFIX + tab["id"]
        info = termlib.tmux_read(
            root, "display-message", "-p", "-t", target,
            "#{pane_pid} #{pane_current_command} dead=#{pane_dead} tty=#{pane_tty}",
        )
        screen = termlib.tmux_read(root, "capture-pane", "-p", "-S", "-20", "-t", target)
        pid = info.stdout.split(maxsplit=1)[0] if info.returncode == 0 and info.stdout.strip() else ""
        return "\n".join((
            f"HTTP probe URL: {url}",
            f"Restore result: {result!r}",
            "Recent process/HTTP probes:", *attempts,
            "ps when the first process was verified before HTTP 200:", first_verified or "(none)",
            f"Current pane: {info.stdout.strip() or info.stderr.strip()}",
            process_snapshot(pid),
            "Pane text and errors:", (screen.stdout + screen.stderr).rstrip(),
        ))

    monkeypatch.setattr(termlib, "service_process", observe_service)
    monkeypatch.setattr(termlib, "RESTORE_VERIFY_SECONDS", 4)
    response = c.post("/api/terminal/restore", json={"ids": [tab["id"]]})
    result = response.json()["results"][0]
    if 200 not in observed or result["status"] != "restored" or not termlib.alive_tmux(root, tab["id"]):
        pytest.fail(diagnostics(result), pytrace=False)
    try:
        with opener.open(url, timeout=0.4) as response:
            assert response.status == 200, diagnostics(result)
    except OSError as exc:
        pytest.fail(f"HTTP probe after Restore: {exc!r}\n{diagnostics(result)}", pytrace=False)


@needs_tmux
def test_restore_all_starts_each_service_linked_to_the_same_agent(env):
    c, root, _ = env
    _on(c)
    agent = "cc-aabbccdd"
    tabs = [_open(c, role="server", agent=agent, label=f"service {number}", command="exec sleep 30")
            for number in range(2)]
    ids = {tab["id"] for tab in tabs}
    assert {_row(c, sid)["agent_id"] for sid in ids} == {agent}
    termlib.tmux(root, "kill-server").check_returncode()
    offer = c.get("/api/terminal/restore").json()
    assert {row["id"] for row in offer["sessions"]} == ids

    result = c.post("/api/terminal/restore", json={}).json()
    assert result["restored"] == 2, result
    services = c.get("/api/terminal/services").json()["services"]
    assert {service["id"] for service in services if service["state"] == "up"} >= ids


@needs_tmux
@pytest.mark.parametrize("same_tab", (False, True), ids=("resume-list", "remembered-tab"))
def test_restored_service_does_not_hold_its_associated_chat(env, monkeypatch, same_tab):
    from backend.db import ViewStore

    client, root, work = env
    _on(client)
    agent = "cc-aabbccdd"
    monkeypatch.setattr(ViewStore, "agents", lambda _: [
        {"agent_id": agent, "tool": "claude-code", "session_ref": "fixture", "project": "alpha", "cwd": str(work)},
    ])
    service = _open(client, role="server", agent=agent, command="exec sleep 30")
    target = termlib.PREFIX + service["id"]
    termlib.tmux(root, "kill-server").check_returncode()
    restored = client.post("/api/terminal/restore", json={"ids": [service["id"]]}).json()
    assert restored["restored"] == 1, restored
    marker = termlib.tmux_read(root, "display-message", "-p", "-t", target,
                              "#{@sp_resumed_agent}").stdout.strip()
    offered = client.get("/api/terminal/resumable", params={"project": "alpha"}).json()["chats"]
    # A marker from an earlier release must not make a live service reusable as a chat.
    termlib.tmux(root, "set-option", "-p", "-t", target, "@sp_resumed_agent", agent).check_returncode()

    script = work / "resume_fixture.py"
    script.write_text(f"import time\nprint({_RESTORE_COMPOSER!r}, end='', flush=True)\ntime.sleep(60)\n", encoding="utf-8")
    monkeypatch.setattr(termlib, "resume_command", lambda *_: shlex.join([sys.executable, str(script)]))
    if same_tab:
        shell = _open(client, agent=agent)
        sid = shell["id"]
        response = client.post(f"/api/terminal/sessions/{sid}/resume-agent", json={"agent": agent})
        assert response.is_success, response.text
        assert response.json()["status"] == "restored"
    else:
        response = client.post("/api/terminal/sessions", json={"kind": "resume", "agent": agent})
        assert response.is_success, response.text
        assert not response.json()["existing"], response.text
        sid = response.json()["session"]["id"]
    assert sid != service["id"]
    assert "❯" in _wait_screen(root, sid, "❯")
    assert termlib.alive_tmux(root, service["id"])
    assert marker == ""
    assert agent in {chat["agent_id"] for chat in offered}


@needs_tmux
def test_a_service_under_a_foreground_shell_wrapper_is_restored(env):
    c, root, work = env
    _on(c)
    wrapper = work / "service.sh"
    # The statement after sleep prevents the noninteractive shell from
    # replacing itself with the foreground command as an optimization.
    wrapper.write_text("printf 'server ready\\n'; sleep 30; printf 'server exited\\n'\n", encoding="utf-8")
    tab = _open(c, role="server", command=shlex.join(["sh", str(wrapper)]), label="service wrapper")
    assert "server ready" in _wait_screen(root, tab["id"], "server ready", timeout=15)
    termlib.tmux(root, "kill-server")
    reply = c.post("/api/terminal/restore", json={}).json()
    assert reply["restored"] == 1, reply
    assert "server ready" in _wait_screen(root, tab["id"], "server ready", timeout=15)
    service = next(row for row in c.get("/api/terminal/services").json()["services"] if row["id"] == tab["id"])
    assert service["state"] == "up"


@needs_tmux
def test_a_background_helper_does_not_verify_a_server_restore(service_shell):
    c, root, _ = service_shell
    _on(c)
    command = "sleep 30 & (printf 'server failed to bind\\n'; exit 9); wait"
    tab = _open(c, role="server", command=command, label="broken dev with helper")
    assert "server failed to bind" in _wait_screen(root, tab["id"], "server failed to bind")
    termlib.tmux(root, "kill-server")
    reply = c.post("/api/terminal/restore", json={}).json()
    service = next(row for row in c.get("/api/terminal/services").json()["services"] if row["id"] == tab["id"])
    assert reply["results"][0]["status"] == "failed" and service["state"] == "down", (reply, service)
    assert "server failed to bind" in service["error"]


@needs_tmux
def test_restore_verifies_chat_programs_and_never_types_into_a_blocked_bashrc(env, monkeypatch):
    from backend.db import ViewStore

    c, root, work = env
    _on(c)
    states = {"ready": "restored", "trust": "waiting", "exits": "failed"}
    tabs = {mode: _open(c, label=mode) for mode in states}
    agents = []
    for i, (mode, tab) in enumerate(tabs.items()):
        agent = f"cc-{i:08x}"
        termlib.put(root, {"id": tab["id"], "agent_id": agent, "kind": "resume"})
        agents.append({"agent_id": agent, "tool": "claude-code", "session_ref": mode})
    monkeypatch.setattr(ViewStore, "agents", lambda _self: agents)
    agent_script = work / "resume_fixture.py"
    agent_script.write_text(
        "import sys, time\n"
        "mode = sys.argv[1]\n"
        "if mode == 'exits':\n"
        "    print('session file missing', flush=True)\n"
        "    time.sleep(0.15)\n"
        "    sys.exit(7)\n"
        f"print('Do you trust this folder?' if mode == 'trust' else {_RESTORE_COMPOSER!r}, end='', flush=True)\n"
        "while True: time.sleep(1)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(termlib, "resume_command", lambda _tool, ref:
                        shlex.join([sys.executable, str(agent_script), ref]))
    captured = work / "password-input"
    rc = work / "blocking-bashrc"
    rc.write_text(
        "printf '[sudo] password for fixture: '\n"
        f'IFS= read -r input && printf "%s" "$input" > {shlex.quote(str(captured))}\n',
        encoding="utf-8",
    )
    startup = work / "bash-startup"
    startup.write_text("#!/bin/sh\nexec bash --noprofile --rcfile "
                       + shlex.quote(str(rc)) + " -i\n", encoding="utf-8")
    startup.chmod(0o755)
    monkeypatch.setenv("SHELL", str(startup))
    termlib.tmux(root, "kill-server")
    response = c.post("/api/terminal/restore", json={})
    assert response.is_success, response.text
    assert not captured.exists(), "the resume command was swallowed by the fake password prompt"
    results = {r["label"]: r for r in response.json()["results"]}
    assert {mode: row["status"] for mode, row in results.items()} == states, [row["error"] for row in results.values()]
    assert response.json()["restored"] == 1
    assert "session file missing" in results["exits"]["error"]
    output = c.post(f"/api/terminal/sessions/{tabs['exits']['id']}/capture", json={"mode": "screen"}).json()
    assert "session file missing" in output["text"]
    assert _row(c, tabs["exits"]["id"])["restore_screen"] is True
    assert "trust" in results["trust"]["error"].lower()
    assert "❯" in _screen(root, tabs["ready"]["id"])
    assert {r["id"] for r in c.get("/api/terminal/restore").json()["sessions"]} == {tabs["exits"]["id"]}



@needs_tmux
def test_restore_codex_update_waits_for_operator_and_never_types_into_menu(env, monkeypatch):
    from backend.db import ViewStore
    from tests.test_agent_messages import _chat

    c, root, work = env
    _on(c)
    agent = "codex-79e13264"
    tab = _open(c, label="Codex update")
    termlib.put(root, {"id": tab["id"], "agent_id": agent, "kind": "resume"})
    _chat(root, agent, session_ref="01972459-401c-7167-960b-79e179e13264")
    monkeypatch.setattr(ViewStore, "agents", lambda _self: [
        {"agent_id": agent, "tool": "codex", "session_ref": "fixture"},
    ])
    script = work / "codex_update.py"
    input_log = work / "unexpected-input"
    # Captured from the installed Codex 0.170.0 in a clean profile.
    frame = '  \x1b[1mUpdate available\x1b[0;2m · 0.170.0 → 0.173.0\x1b[0m\n  \x1b[2mRelease notes: \x1b[4m\x1b]8;;https://github.com/openai/codex/releases/latest\x1b\\https://github.com/openai/codex/releases/latest\x1b[0m\x1b]8;;\x1b\\\n\x1b[1;7m› 1. Update now (runs `npm install -g @openai/codex`)\n\x1b[0m  2. Skip\n  3. Skip until next version\n  \x1b[1menter\x1b[0;2m continue · \x1b[0;1mesc\x1b[0;2m skip\x1b[0m\n'
    script.write_text(
        "import os, sys, tty\nfrom pathlib import Path\n"
        "tty.setraw(sys.stdin.fileno())\n"
        f"print({frame.replace(chr(10), chr(13) + chr(10))!r} + '\\x1b[48;2H', end='', flush=True)\n"
        f"Path({str(input_log)!r}).write_bytes(os.read(sys.stdin.fileno(), 4096))\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(termlib, "resume_command", lambda *_: shlex.join([sys.executable, str(script), "fixture"]))
    monkeypatch.setattr(termlib, "RESTORE_VERIFY_SECONDS", 2)
    termlib.tmux(root, "kill-server")

    result = c.post("/api/terminal/restore", json={}).json()
    outcome, = result["results"]
    assert outcome["status"] == "waiting", result
    assert "update decision" in outcome["error"].lower(), result
    assert _row(c, tab["id"])["startup_question"] == "update"
    message = c.post("/api/messages", json={"to": agent, "text": "wait for the update decision"}).json()
    assert message["message"]["wait_reason"] == "startup", message
    assert not input_log.exists()



@needs_tmux
def test_restore_hides_old_tab_when_its_chat_already_runs_elsewhere(env, monkeypatch):
    from backend.db import ViewStore

    c, root, _work = env
    _on(c)
    old = _open(c, command="sleep 30", label="old chat")
    agent = "codex-aabbccdd"
    session = "01972459-401c-7167-960b-79e1aabbccdd"
    termlib.put(root, {"id": old["id"], "agent_id": agent, "kind": "resume", "role": "chat"})
    monkeypatch.setattr(ViewStore, "agents", lambda _self: [
        {"agent_id": agent, "tool": "codex", "session_ref": session},
    ])
    termlib.tmux(root, "kill-server")
    monkeypatch.setattr(termlib, "running_resume_refs", lambda refs: refs & {session})
    assert c.get("/api/terminal/restore").json()["sessions"] == []
    assert c.post("/api/terminal/restore", json={}).json()["results"] == []
    assert not termlib.alive_tmux(root, old["id"])


@needs_tmux
def test_restore_second_request_joins_active_restore_and_get_sees_progress(env, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    c, root, _work = env
    _on(c)
    tab = _open(c, command="sleep 30", label="saved service", role="server")
    termlib.tmux(root, "kill-server")
    wake = termlib.wake
    entered, release = Event(), Event()
    starts = []

    def slow_wake(*args, **kwargs):
        starts.append(args[2])
        entered.set()
        assert release.wait(10)
        return wake(*args, **kwargs)

    monkeypatch.setattr(termlib, "wake", slow_wake)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(c.post, "/api/terminal/restore", json={})
        try:
            assert entered.wait(10)
            second = pool.submit(c.post, "/api/terminal/restore", json={})
            progress = c.get("/api/terminal/restore").json()["progress"]
            assert progress == {"total": 1, "current": "saved service", "results": []}
            assert not second.done()
        finally:
            release.set()
        assert first.result(15).json() == second.result(15).json()
    assert starts == [tab["id"]]
    assert c.get("/api/terminal/restore").json()["progress"] is None

@needs_tmux
@pytest.mark.parametrize("history", [
    "❯ earlier user question",
    "─" * 40 + "\n❯\u00a0\n" + "─" * 40,
], ids=["history-line", "framed-history"])
def test_restore_history_line_is_not_an_input_prompt(env, monkeypatch, history):
    from backend.db import ViewStore

    c, root, work = env
    _on(c)
    tab = _open(c, label="history only")
    agent = "cc-fa001111"
    termlib.put(root, {"id": tab["id"], "agent_id": agent, "kind": "resume"})
    monkeypatch.setattr(ViewStore, "agents", lambda _self: [
        {"agent_id": agent, "tool": "claude-code", "session_ref": "fixture"},
    ])
    script = work / "history_only.py"
    script.write_text(
        "import time\n"
        f"print({history!r}, flush=True)\n"
        "print('Loading session…', flush=True)\n"
        "time.sleep(2)\n"
        "print('session could not load', flush=True)\n"
        "time.sleep(0.15)\n"
        "raise SystemExit(7)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(termlib, "resume_command", lambda *_: shlex.join([sys.executable, str(script), "fixture"]))
    termlib.tmux(root, "kill-server")
    result = c.post("/api/terminal/restore", json={}).json()
    assert result["restored"] == 0, result
    assert result["results"][0]["status"] == "failed"
    assert "session could not load" in result["results"][0]["error"]
    assert c.get("/api/terminal/restore").json()["needed"] == 1


@pytest.mark.parametrize(("version", "script", "session", "matches"), [
    ("3.12", "restore_agent.py", "saved-session", True),
    ("3.13", "restore_agent.py", "saved-session", False),
    ("3.12", "other.py", "saved-session", False),
    ("3.12", "restore_agent.py", "other-session", False),
])
def test_restore_proves_the_framework_python_program(monkeypatch, tmp_path, version, script, session, matches):
    from types import SimpleNamespace

    import psutil

    versions = tmp_path / "Python.framework/Versions"
    image = versions / version / "Resources/Python.app/Contents/MacOS/Python"
    launcher = versions / "3.12/bin/python3.12"
    monkeypatch.setattr(psutil, "Process", lambda _pid: SimpleNamespace(
        exe=lambda: str(image), cmdline=lambda: [str(image), script, session],
    ))
    argv = [str(launcher), "restore_agent.py", "saved-session"]
    assert termlib._pane_matches_agent("Python", "123", argv, launcher) is matches


@pytest.mark.parametrize(("script", "session", "foreground", "matches"), [
    ("bin/codex.js", "saved-session", "node", True),
    ("other/codex.js", "saved-session", "node", False),
    ("bin/codex.js", "other-session", "node", False),
    ("bin/codex.js", "saved-session", "bash", False),
])
def test_restore_proves_the_npm_launcher_program(monkeypatch, tmp_path, script, session, foreground, matches):
    from types import SimpleNamespace

    import psutil

    image = tmp_path / "node/bin/node"
    launcher = tmp_path / "bin/codex.js"
    monkeypatch.setattr(psutil, "Process", lambda _pid: SimpleNamespace(
        exe=lambda: str(image), cmdline=lambda: [str(image), str(tmp_path / script), "resume", session],
    ))
    argv = [str(launcher), "resume", "saved-session"]
    assert termlib._pane_matches_agent(foreground, "123", argv, launcher) is matches


@pytest.mark.parametrize(("status", "signal", "detail"), [
    ("7", "", "code 7"), ("", "15", "signal 15"), ("", "", "exit status unavailable"),
])
def test_restore_exit_reports_metadata_when_tmux_provides_it(tmp_path, monkeypatch, status, signal, detail):
    import subprocess

    def read(_root, command, *_args):
        text = f"claude\t1\t{status}\t123\t0\t0\t{signal}\n"
        if command == "capture-pane":
            text = "session could not load\nPane is dead (fixture)\n"
        return subprocess.CompletedProcess([command], 0, text, "")

    monkeypatch.setattr(termlib, "tmux_read", read)
    monkeypatch.setattr(termlib, "RESTORE_SETTLE_SECONDS", 0)
    with pytest.raises(termlib.TmuxError) as error:
        termlib._verify_restored_agent(tmp_path, "t12345678", ["claude", "-r", "fixture"], "claude-code")
    assert str(error.value) == f"The agent exited ({detail}). session could not load"


@needs_tmux
def test_restore_checks_twenty_agent_starts_one_at_a_time(env, monkeypatch):
    from backend.db import ViewStore

    c, root, work = env
    _on(c)
    count = 20
    agents = []
    for i in range(count):
        agent = f"cc-{i:08x}"
        termlib.put(root, {"id": f"t{i:08x}", "agent_id": agent, "kind": "resume",
                           "project": "alpha", "cwd": str(work), "backend": "tmux",
                           "server": "before-reboot", "created": f"{i:02d}", "label": str(i)})
        agents.append({"agent_id": agent, "tool": "claude-code", "session_ref": agent})
    monkeypatch.setattr(ViewStore, "agents", lambda _self: agents)
    monkeypatch.setattr(termlib, "RESTORE_SETTLE_SECONDS", 0.15)
    started = work / "startup-in-progress"
    attempts = work / "startup-attempts"
    fixture = work / "resume_many.py"
    fixture.write_text(
        "from pathlib import Path\nimport sys, time\n"
        "gate = Path(sys.argv[1])\n"
        "with open(sys.argv[3], 'a') as log: print(sys.argv[2], file=log)\n"
        "with gate.open('x') as running:\n"
        "    running.write(sys.argv[2])\n"
        "time.sleep(0.10)\n"
        "gate.unlink()\n"
        f"print({_RESTORE_COMPOSER!r}, end='', flush=True)\n"
        "while True: time.sleep(1)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(termlib, "resume_command", lambda _tool, ref:
                        shlex.join([sys.executable, str(fixture), str(started), ref, str(attempts)]))
    response = c.post("/api/terminal/restore", json={})
    assert response.is_success, response.text
    batch = response.json()
    assert [row["label"] for row in batch["results"]] == [str(i) for i in range(count)]
    assert batch["restored"] == count, batch["results"]
    assert attempts.read_text(encoding="utf-8").splitlines() == [a["agent_id"] for a in agents]
    assert c.get("/api/terminal/restore").json()["needed"] == 0


@needs_tmux
def test_a_shell_left_with_exit_is_not_offered_back(env) -> None:
    c, root, _ = env
    _on(c)
    keep = _open(c, label="keep")
    gone = _open(c, label="gone")
    termlib.tmux(root, "kill-session", "-t", termlib.PREFIX + gone["id"])
    assert _row(c, gone["id"])["state"] == "ended"
    assert termlib.alive_tmux(root, keep["id"])
    assert c.get("/api/terminal/restore").json()["needed"] == 0


@pytest.mark.parametrize("ids", [5, True, "abc", {"id": "t1234"}, None, ["t1234", 5]])
def test_restore_rejects_ids_other_than_a_list_of_strings(env, ids) -> None:
    client, _, _ = env
    _on(client)
    response = client.post("/api/terminal/restore", json={"ids": ids})
    assert response.status_code == 422
    assert response.json()["detail"] == "ids must be a list of strings"


@needs_tmux
def test_restore_takes_only_the_named_ones(env) -> None:
    c, root, _ = env
    _on(c)
    a, b = _open(c, label="a"), _open(c, label="b")
    termlib.tmux(root, "kill-server")
    time.sleep(0.3)
    done = c.post("/api/terminal/restore", json={"ids": [a["id"]]}).json()
    assert [r["id"] for r in done["results"]] == [a["id"]]
    assert _row(c, b["id"])["state"] == "ended"


@needs_tmux
def test_groups_hold_terminals_of_any_project(env) -> None:
    c, _, _ = env
    _on(c)
    assert c.get("/api/terminal/groups").json() == {"groups": []}
    g = c.post("/api/terminal/groups", json={"name": "Release week", "color": 3}).json()["group"]
    assert g["name"] == "Release week" and g["color"] == 3 and g["id"]
    s = _open(c)
    moved = c.post(f"/api/terminal/sessions/{s['id']}/group", json={"group": g["id"]}).json()["session"]
    assert moved["group"] == g["id"] and moved["project"] == "alpha"
    born = _open(c, group=g["id"])
    assert _row(c, born["id"])["group"] == g["id"]
    assert c.post(f"/api/terminal/sessions/{s['id']}/group", json={"group": "nope"}).status_code == 422
    assert c.post("/api/terminal/sessions", json={"kind": "shell", "project": "alpha", "group": "nope"}).status_code == 422
    g2 = c.post(f"/api/terminal/groups/{g['id']}", json={"name": "Launch", "color": 5}).json()["group"]
    assert g2["name"] == "Launch" and g2["color"] == 5
    assert c.post(f"/api/terminal/groups/{g['id']}", json={"color": 9}).status_code == 422
    assert c.post("/api/terminal/groups", json={"name": " "}).status_code == 422
    assert c.post("/api/terminal/groups/nope", json={"name": "x"}).status_code == 404
    # Removing a group returns its terminals to their projects.
    assert c.post(f"/api/terminal/groups/{g['id']}/remove", json={}).json() == {"removed": g["id"]}
    assert _row(c, s["id"])["group"] == "" and _row(c, born["id"])["group"] == ""
    assert c.get("/api/terminal/groups").json() == {"groups": []}
    assert c.post(f"/api/terminal/groups/{g['id']}/remove", json={}).status_code == 404


def test_tab_groups_keep_their_project_on_create_move_and_rename(env) -> None:
    c, *_ = env
    _on(c)
    g = c.post("/api/terminal/groups", json={"name": "Release", "project": "alpha"}).json()["group"]
    gid = g["id"]
    assert g["project"] == "alpha"
    assigned = _open(c, project="alpha", group=gid)
    other = _open(c, project="")
    assert c.post("/api/terminal/sessions", json={"kind": "shell", "project": "", "group": gid}).status_code == 422
    assert c.post(f"/api/terminal/sessions/{other['id']}/group", json={"group": gid}).status_code == 422
    assert not _row(c, other["id"]).get("group")
    rename = c.post(f"/api/terminal/groups/{gid}", json={"name": "Launch", "project": ""}).json()["group"]
    assert rename["project"] == "alpha" and rename["name"] == "Launch"
    assert c.get("/api/terminal/groups").json()["groups"] == [rename]
    assert c.post(f"/api/terminal/groups/{gid}/remove", json={}).is_success
    assert _row(c, assigned["id"])["group"] == ""


def test_tab_group_batch_assignments_validate_every_tab_before_moving(env) -> None:
    c, root, _ = env
    _on(c)
    a, b = _open(c)["id"], _open(c)["id"]
    other = _open(c, project="")["id"]
    create = "/api/terminal/groups"
    move = f"{create}/move"
    invalid = {"project": "alpha", "tabs": [a, other]}
    assert c.post(create, json={"name": "Mixed", **invalid}).status_code == 422
    assert c.get(create).json()["groups"] == []
    assert not (termlib.registry_path(root).parent / termlib.GROUPS).exists()
    assert not _row(c, a).get("group")
    group = c.post(create, json={"name": "Pair", "project": "alpha", "tabs": [a, b]}).json()["group"]["id"]
    assert _row(c, a)["group"] == _row(c, b)["group"] == group
    assert c.post(move, json={"group": "", **invalid}).status_code == 422
    assert c.post(move, json={"group": "", "project": "alpha", "tabs": [a, "missing"]}).status_code == 422
    assert _row(c, a)["group"] == _row(c, b)["group"] == group
    assert c.post(move, json={"group": "", "project": "alpha", "tabs": [a, b]}).is_success
    assert _row(c, a)["group"] == _row(c, b)["group"] == ""


def test_codex_uses_its_own_app_server_if_the_cli_supports_it(env, monkeypatch) -> None:
    from subprocess import CompletedProcess

    c, *_ = env
    _on(c)
    monkeypatch.setattr(termlib.shutil, "which", lambda exe: "/test/codex" if exe == "codex" else None)
    with monkeypatch.context() as m:
        m.setattr(termlib.subprocess, "run", lambda args, **kw: CompletedProcess(args, 0, "      --no-daemon\n", ""))
        assert termlib.codex_in_terminal() == "codex --no-daemon"
        assert termlib.resume_command("codex", "session1") == "codex --no-daemon resume session1"

    monkeypatch.setattr(termlib, "uses_tmux", lambda settings: False)
    assert _open(c, command="codex")["command"] == "codex --no-daemon"
    with monkeypatch.context() as m:
        m.setattr(termlib.subprocess, "run", lambda args, **kw: CompletedProcess(args, 0, "codex help\n", ""))
        termlib._codex_has_no_daemon.cache_clear()
        assert termlib.codex_in_terminal() == "codex"
    termlib._codex_has_no_daemon.cache_clear()


def test_typing_minutes_reads_only_the_append_between_polls(tmp_path, monkeypatch) -> None:
    path = termlib.folder(tmp_path) / termlib.TYPING
    header = "at,terminal,project,agent_id,keys\n"
    path.write_text(header + "2025-06-01T10:00:00,t,old,cc-a,1\n" * 100
                    + "2026-11-30T12:00:00,t,alpha,cc-a,1\n", encoding="utf-8")
    reads = []
    original_open = Path.open

    class WatchedFile:
        def __init__(self, inner):
            self.inner = inner

        def __enter__(self):
            self.inner.__enter__()
            return self

        def __exit__(self, *args):
            return self.inner.__exit__(*args)

        def __getattr__(self, key):
            return getattr(self.inner, key)

        def read(self, *args):
            content = self.inner.read(*args)
            reads.append(len(content))
            return content

        def readline(self, *args):
            content = self.inner.readline(*args)
            reads.append(len(content))
            return content

    def watch(p, mode="r", *args, **kwargs):
        stream = original_open(p, mode, *args, **kwargs)
        return WatchedFile(stream) if p == path and mode.startswith("r") else stream

    monkeypatch.setattr(Path, "open", watch)
    day = "2026-11-30"
    assert termlib.typing_minutes(tmp_path, day) == {"alpha": 1}
    reads.clear()
    assert termlib.typing_minutes(tmp_path, day) == {"alpha": 1}
    assert sum(reads) == 0
    append = "2026-11-30T12:01:00,t,alpha,cc-a,1\n"
    previous_size = path.stat().st_size
    with path.open("a", encoding="utf-8") as stream:
        stream.write(append)
    appended_bytes = path.stat().st_size - previous_size
    reads.clear()
    assert termlib.typing_minutes(tmp_path, day) == {"alpha": 2}
    assert appended_bytes <= sum(reads) <= appended_bytes + 256
    assert termlib.typing_minutes(tmp_path, "2025-06-01") == {"old": 1}
    replacement = path.with_suffix(".copy")
    replacement.write_text(header + "2026-11-30T12:02:00,t,new,cc-a,1\n", encoding="utf-8")
    replacement.replace(path)
    assert termlib.typing_minutes(tmp_path, day) == {"new": 1}


def test_typing_minutes_rebuilds_after_in_place_truncate_and_regrow(tmp_path) -> None:
    path = termlib.folder(tmp_path) / termlib.TYPING
    header = "at,terminal,project,agent_id,keys\n"
    day = "2026-11-30"
    path.write_text(header + f"{day}T12:00:00,t,alpha,cc-a,1\n", encoding="utf-8")
    assert termlib.typing_minutes(tmp_path, day) == {"alpha": 1}

    inode = path.stat().st_ino
    path.write_text(header + f"{day}T12:01:00,t,omega,cc-a,1\n"
                    + f"{day}T12:02:00,t,omega,cc-a,1\n", encoding="utf-8")
    assert path.stat().st_ino == inode
    assert termlib.typing_minutes(tmp_path, day) == {"omega": 2}


@needs_tmux
def test_typing_is_counted_never_kept(env) -> None:
    c, root, _ = env
    _on(c)
    s = _open(c)
    assert c.post("/api/terminal/typing", json={"sid": s["id"], "keys": 12}).json() == {"noted": True}
    assert c.post("/api/terminal/typing", json={"sid": s["id"], "keys": 0}).json() == {"noted": False}
    assert c.post("/api/terminal/typing", json={"sid": "nope", "keys": 5}).json() == {"noted": False}
    assert c.post("/api/terminal/typing", json={"sid": s["id"], "keys": "abc"}).json() == {"noted": False}
    day = c.get("/api/terminal/typing").json()
    assert day["minutes"] == {"alpha": 1} and day["total"] == 1
    lines = (root / "terminal" / "typing.csv").read_text().splitlines()
    assert lines[0] == "at,terminal,project,agent_id,keys" and lines[1].endswith(f",{s['id']},alpha,,12")
    assert c.get("/api/terminal/typing?day=2020-01-01").json()["total"] == 0


def test_an_agent_cannot_sleep_wake_restore_or_group(env) -> None:
    c, _, _ = env
    _on(c)
    who = {"agent_id": "cc-1"}
    for path in ("/api/terminal/sessions/x/sleep", "/api/terminal/sessions/x/wake", "/api/terminal/restore",
                 "/api/terminal/groups", "/api/terminal/groups/x", "/api/terminal/groups/x/remove",
                 "/api/terminal/sessions/x/group", "/api/terminal/typing"):
        assert c.post(path, json=who).status_code in (403, 422), path


def test_the_new_writes_are_off_with_the_terminal(env) -> None:
    c, _, _ = env
    for path in ("/api/terminal/sessions/x/sleep", "/api/terminal/sessions/x/wake", "/api/terminal/restore",
                 "/api/terminal/groups", "/api/terminal/typing"):
        assert c.post(path, json={}).status_code == 409, path


def test_a_terminal_from_before_the_server_was_recorded_is_not_offered_back() -> None:
    old = {"id": "a", "state": "ended", "backend": "tmux"}
    new = {"id": "b", "state": "ended", "backend": "tmux", "server": "100"}
    assert termlib.lost([old, new], "") == [new]
    assert termlib.lost([old, new], "200") == [new]
    assert termlib.lost([old, new], "100") == []


@needs_tmux
def test_a_terminal_opens_while_the_last_one_closes(tmp_path: Path, monkeypatch) -> None:
    # tmux's server quits when its last session ends; a new-session that
    # reaches it in that moment came back "server exited unexpectedly" (exit
    # 1) and the page said "the terminal could not open". The bench saw it 4
    # times in one run. Here the close and the open race 60 times.
    import subprocess
    monkeypatch.setenv("SHELL", "/bin/sh")
    root = tmp_path / "data"
    root.mkdir()
    settings = {"terminal.keep": "tmux"}
    failed: list[str] = []
    try:
        for i in range(60):
            first = termlib.open_session(root, settings, kind="shell", project="", cwd="")
            closing = subprocess.Popen(termlib.tmux_argv(root, "kill-session", "-t", termlib.PREFIX + first["id"]),
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(0.001 * (i % 10))
            try:
                second = termlib.open_session(root, settings, kind="shell", project="", cwd="")
            except subprocess.CalledProcessError as exc:
                failed.append(exc.stderr.strip())
                second = None
            closing.wait()
            if second:
                termlib.tmux(root, "kill-session", "-t", termlib.PREFIX + second["id"])
    finally:
        termlib.tmux(root, "kill-server")
    assert failed == []


def test_only_a_server_going_away_is_tried_again(tmp_path: Path, monkeypatch) -> None:
    import subprocess
    calls: list[tuple[str, ...]] = []
    answers: list[tuple[int, str]] = []

    def fake(_root, *args, check=False):
        calls.append(args)
        code, err = answers.pop(0)
        return subprocess.CompletedProcess(["tmux", *args], code, "", err)

    monkeypatch.setattr(termlib, "tmux", fake)
    monkeypatch.setattr(termlib.time, "sleep", lambda _s: None)
    answers[:] = [(1, "server exited unexpectedly\n"), (1, "lost server\n"), (0, "")]
    assert termlib.tmux_starting(tmp_path, "new-session", "-d").returncode == 0
    assert len(calls) == 3
    calls.clear()
    answers[:] = [(1, "duplicate session: mk-a\n"), (0, "")]
    with pytest.raises(subprocess.CalledProcessError):
        termlib.tmux_starting(tmp_path, "new-session", "-d")
    assert len(calls) == 1
    calls.clear()
    answers[:] = [(1, "server exited unexpectedly\n")] * 4
    with pytest.raises(subprocess.CalledProcessError):
        termlib.tmux_starting(tmp_path, "new-session", "-d")
    assert len(calls) == 4


# ------------------------------------------------- a tmux that does not answer

@pytest.fixture()
def hanging_tmux(tmp_path: Path, monkeypatch):
    """A `tmux` on the PATH that never answers — a server busy dying (CI on
    macOS: list-panes timed out while the e2e killed tmux, and the list
    answered 500). `exec` so the timeout's kill reaches the sleeper itself
    and no grandchild holds the pipes open."""
    if os.name == "nt":
        pytest.skip("no tmux on Windows")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "tmux"
    fake.write_text("#!/bin/sh\nexec sleep 30\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("SHELL", "/bin/sh")
    monkeypatch.setattr(termlib, "READ_TIMEOUT", 0.3)
    monkeypatch.setattr(termlib, "WRITE_TIMEOUT", 0.3)
    assert termlib.tmux_path() == str(fake)
    root = tmp_path / "data"
    (root / "projects" / "alpha").mkdir(parents=True)
    with TestClient(create_app(data_root=root, watch=False)) as c:
        _on(c)
        for sid in ("hang1", "hang2"):
            termlib.put(root, {"id": sid, "kind": "shell", "label": sid, "project": "alpha", "cwd": str(tmp_path),
                               "command": "", "created": f"2026-11-17T09:40:0{sid[-1]}", "backend": "tmux",
                               "server": "4242", "asleep": False})
        yield c, root


def test_a_hanging_tmux_still_lists_the_terminals(hanging_tmux) -> None:
    c, _ = hanging_tmux
    t0 = time.time()
    got = c.get("/api/terminal/sessions")
    assert got.status_code == 200
    body = got.json()
    assert [s["id"] for s in body["sessions"]] == ["hang1", "hang2"]
    assert {s["state"] for s in body["sessions"]} == {"ended"}
    assert body["counts"]["ended"] == 2
    # The restore offer works from the same answer: tmux's server is not the one recorded.
    offer = c.get("/api/terminal/restore")
    assert offer.status_code == 200 and offer.json()["needed"] == 2
    assert c.get("/api/terminal/state").status_code == 200
    assert time.time() - t0 < 10  # each read waits READ_TIMEOUT, not tmux's 30 s


def test_a_hanging_tmux_reads_a_pane_as_empty(hanging_tmux) -> None:
    c, _ = hanging_tmux
    pos = c.get("/api/terminal/sessions/hang1/pos")
    assert pos.status_code == 200 and pos.json() == {
        "history": 0, "scroll": 0, "rows": 0, "cursor": 0, "cols": 0,
        "alt": False, "mouse": False, "in_mode": False, "selecting": False,
    }
    cap = c.post("/api/terminal/sessions/hang1/capture", json={"mode": "screen"})
    assert cap.status_code == 200 and cap.json()["text"] == ""


def test_a_hanging_tmux_fails_a_write_with_a_message(hanging_tmux) -> None:
    c, root = hanging_tmux
    typed = c.post("/api/terminal/sessions/hang1/type", json={"text": "ls", "enter": True})
    assert typed.status_code == 503 and "tmux did not answer" in typed.json()["detail"]
    closed = c.post("/api/terminal/sessions/hang1/close", json={})
    assert closed.status_code == 503 and "was not closed" in closed.json()["detail"]
    assert termlib.get(root, "hang1") is not None  # not forgotten while its session may live
    bottom = c.post("/api/terminal/sessions/hang1/bottom")
    assert bottom.status_code == 503
    opened = c.post("/api/terminal/sessions", json={"kind": "shell", "project": "alpha"})
    assert opened.status_code == 500 and "tmux did not answer" in opened.json()["detail"]


def test_a_tmux_timeout_never_leaves_tmux_read(tmp_path: Path, monkeypatch) -> None:
    import subprocess

    def timing_out(argv, **kw):
        raise subprocess.TimeoutExpired(argv, kw.get("timeout"))

    monkeypatch.setattr(termlib.shutil, "which", lambda name: "/usr/bin/tmux" if name == "tmux" else None)
    monkeypatch.setattr(termlib, "WINDOWS", False)
    monkeypatch.setattr(termlib.subprocess, "run", timing_out)
    (tmp_path / "terminal").mkdir()
    assert termlib.tmux_panes(tmp_path) == {}
    assert termlib.alive_tmux(tmp_path, "x") is False
    assert termlib.tmux_server_pid(tmp_path) == ""
    assert termlib.tmux_version() == ""
    assert termlib.pane_pos(tmp_path, "x")["history"] == 0
    with pytest.raises(termlib.TmuxError):
        termlib.tmux(tmp_path, "kill-session", "-t", "x")


@pytest.mark.skipif(not TMUX, reason="tmux is not installed")
def test_the_reader_gets_the_pane_rows_with_colours_and_the_wheel_knows_what_the_pane_shows(env) -> None:
    """The page's smooth reader (Screen.tsx, reader.ts): mode history gives the
    last rows of the history and the screen, one row per line, colours kept,
    with the anchor (history) and what the pane shows (alt, mouse, in_mode)."""
    c, root, _ = env
    _on(c)
    sid = c.post("/api/terminal/sessions", json={"kind": "shell", "project": "alpha"}).json()["session"]["id"]
    termlib.wait_for_prompt(root, sid)
    termlib.type_into(root, termlib.get(root, sid), "i=1; while [ $i -le 120 ]; do printf '\\033[31mR%03d\\033[0m\\n' $i; i=$((i+1)); done", enter=True)
    deadline = time.time() + 5
    while time.time() < deadline and "R120" not in termlib.capture(root, sid)["text"]:
        time.sleep(0.1)
    pos = c.get(f"/api/terminal/sessions/{sid}/pos").json()
    assert pos["alt"] is False and pos["mouse"] is False and pos["in_mode"] is False and pos["cols"] > 0, pos

    got = c.post(f"/api/terminal/sessions/{sid}/capture", json={"mode": "history", "rows": 50}).json()
    rows = got["text"].split("\n")
    assert got["mode"] == "history" and got["above"] == 50 and got["complete"] is False
    # 50 rows of history, then the screen: the reader's last rows are the live screen.
    assert len(rows) == 50 + got["rows"], (len(rows), got["rows"])
    assert any("\x1b[31m" in r and "R1" in r for r in rows), "the colours are kept"
    # Row i of the answer is absolute line history - above + i: the same as a range capture of it.
    i = next(k for k, r in enumerate(rows) if "R100" in r)
    a = got["history"] - got["above"] + i
    assert c.post(f"/api/terminal/sessions/{sid}/capture", json={"mode": "range", "from": a, "to": a}).json()["text"] == "R100"

    everything = c.post(f"/api/terminal/sessions/{sid}/capture", json={"mode": "history", "rows": 10**9}).json()
    assert everything["complete"] is True and everything["above"] == everything["history"]
    assert c.post(f"/api/terminal/sessions/{sid}/capture", json={"mode": "history", "rows": "x"}).status_code == 422

    # A full-screen program: the wheel goes to it, not to a reader.
    termlib.type_into(root, termlib.get(root, sid), "printf '\\033[?1049h'; sleep 30", enter=True)
    deadline = time.time() + 5
    while time.time() < deadline and not c.get(f"/api/terminal/sessions/{sid}/pos").json()["alt"]:
        time.sleep(0.1)
    assert c.get(f"/api/terminal/sessions/{sid}/pos").json()["alt"] is True
    c.post(f"/api/terminal/sessions/{sid}/close", json={})


@pytest.mark.skipif(not TMUX, reason="tmux is not installed")
def test_the_wheel_over_a_full_screen_program_without_the_mouse_sends_arrow_keys(env) -> None:
    """tmux's default enters copy mode there, which has no history on the
    alternate screen: less, man and vim without the mouse did not move at all."""
    c, root, _ = env
    _on(c)
    sid = c.post("/api/terminal/sessions", json={"kind": "shell", "project": "alpha"}).json()["session"]["id"]
    termlib.wait_for_prompt(root, sid)
    keys = termlib.tmux(root, "list-keys", "-T", "root").stdout
    up = next(l for l in keys.splitlines() if " WheelUpPane " in l)
    down = next(l for l in keys.splitlines() if " WheelDownPane " in l)
    assert "alternate_on" in up and "send-keys -t = Up" in up and "copy-mode -e" in up and "send-keys -M" in up
    assert "alternate_on" in down and "send-keys -t = Down" in down
    c.post(f"/api/terminal/sessions/{sid}/close", json={})


# ------------------------------------------------- typing, not xterm's replies
# A click in a tmux terminal (tmux runs with the mouse on) made xterm send
# mouse reports through the socket, and attaching made it answer tmux's
# questions; the server took each for typing and beat the timer, so the
# window's own beat (source "window") was overwritten by "terminal" at once
# (desktop/e2e/timer.spec.ts, 2026-11-18). What xterm sent then:
SEEN_ON_A_CLICK = ["\x1b[?1;2c", "\x1b[>0;276;0c", "\x1b]10;rgb:e6e6/e8e8/ebeb\x1b\\",
                   "\x1b]11;rgb:0e0e/1010/1313\x1b\\", "\x1b[I", "\x1b[O", "\x1b[<0;65;17M", "\x1b[<0;65;17m"]


@pytest.mark.parametrize("data", SEEN_ON_A_CLICK + [
    "\x1b[12;40R", "\x1b[?12;40;1R", "\x1b[0n", "\x1b[?2004;2$y", "\x1b[8;34;128t", "\x1b[?0u",
    "\x1bP1$r0m\x1b\\", "\x1b]4;1;rgb:ffff/0000/0000\x07", "\x1b[64;10;5M", "\x1b[M !!",
    "\x1b[<0;1;1M\x1b[<0;1;1m\x1b[<64;3;3M",
])
def test_reports_and_replies_are_not_typing(data: str) -> None:
    assert termlib.is_terminal_reply(data)
    assert termlib.is_terminal_reply(data.encode())


@pytest.mark.parametrize("data", ["a", "ls\r", "\r", "\x7f", "\x03", "\x1b", "\x1b[A", "\x1bOP", "\x1b[15~",
                                  "\x1b[200~pasted\x1b[201~", "привет", "\x1b[Ix", "x\x1b[<0;1;1M", ""])
def test_keys_and_pastes_are_typing(data: str) -> None:
    assert not termlib.is_terminal_reply(data)


def test_only_keys_and_pastes_on_the_socket_beat_the_timer(env, monkeypatch) -> None:
    """Marked by the page (`typed`) or, unmarked, read by the bytes: a report
    or a reply never beats; a key or a paste does, once each."""
    from backend import timeauto
    from backend.routers import terminal

    c, root, _ = env
    _on(c)
    beats: list[tuple[str, str]] = []
    monkeypatch.setattr(timeauto.of(c.app), "beat", lambda project, task_id="", source="page": beats.append((project, source)))
    # Ignore the bytes while reporting a healthy terminal write.
    monkeypatch.setattr(terminal.PtySession, "write", lambda self, data: "written")
    monkeypatch.setattr(terminal.WinPtySession, "write", lambda self, data: "written")
    sid = c.post("/api/terminal/sessions", json={"kind": "shell", "project": "alpha"}).json()["session"]["id"]
    tok = c.get("/api/terminal/state").json()["token"]

    def wait(n: int) -> None:
        deadline = time.time() + 5
        while len(beats) < n and time.time() < deadline:
            time.sleep(0.02)
        assert len(beats) == n, beats

    with c.websocket_connect(f"/ws/terminal/{sid}?token={tok}") as ws:
        for data in SEEN_ON_A_CLICK:
            ws.send_text(json.dumps({"type": "input", "data": data}))               # unmarked: the bytes say
            ws.send_text(json.dumps({"type": "input", "data": data, "typed": False}))
            ws.send_text(data)                                                    # a raw text frame
            ws.send_bytes(data.encode())                                          # a binary frame
        # The page's word wins: a "reply" that came from a key (Ctrl+F3) is typing,
        # and a key the page says is not typing (its own wheel report) is not.
        ws.send_text(json.dumps({"type": "input", "data": "x", "typed": False}))
        ws.send_text(json.dumps({"type": "input", "data": "\x1b[1;5R", "typed": True}))
        wait(1)
        ws.send_text(json.dumps({"type": "input", "data": "ls\r", "typed": True}))
        wait(2)
        ws.send_text(json.dumps({"type": "input", "data": "\x1b[200~a paste\x1b[201~"}))
        wait(3)
        ws.send_bytes(b"q")
        wait(4)
        ws.send_text("y")
        wait(5)
    assert beats == [("alpha", "terminal")] * 5
    c.post(f"/api/terminal/sessions/{sid}/close", json={})


# ---------------------------------------------------------------------------
# The terminal's colours, told to programs before any page is attached
# ---------------------------------------------------------------------------

# What Codex does at its start: the device attributes, then the
# text and ground colours (OSC 10/11), answers read raw within a moment. It
# draws its input box in a shade of the ground; told nothing, no box. The
# script prints the answers it got as plain text.
ASK_GROUND = r"""
import os, select, sys, termios, time, tty
fd = os.open('/dev/tty', os.O_RDWR)
old = termios.tcgetattr(fd)
tty.setraw(fd)
os.write(fd, b'\x1b[c\x1b]10;?\x1b\\\x1b]11;?\x1b\\')
got, end = b'', time.time() + 1.0
while time.time() < end:
    r, _, _ = select.select([fd], [], [], 0.05)
    if r:
        got += os.read(fd, 1000)
termios.tcsetattr(fd, termios.TCSADRAIN, old)
import re
told = dict(re.findall(rb'\x1b\](1[01]);(rgb:[0-9a-f/]+)', got))
print('told-' + sys.argv[1], 'text=' + told.get(b'10', b'none').decode(), 'ground=' + told.get(b'11', b'none').decode())
"""


def test_scheme_colours_are_known_for_every_scheme_the_server_accepts() -> None:
    from backend import app_settings
    spec = next(s for s in app_settings.SPECS if s.key == "terminal.scheme")
    assert sorted(termlib.SCHEME_COLOURS) == sorted(spec.options)
    assert termlib.window_style({"terminal.scheme": "sp-paper"}) == "fg=#1F2522,bg=#F6F5F1"
    # No scheme, or one the server no longer knows: the default scheme's colours.
    assert termlib.window_style({}) == termlib.window_style({"terminal.scheme": "gone"}) == "fg=#D3D9D6,bg=#171B1E"
    assert spec.default == app_settings.DEFAULT_TERMINAL_SCHEME == "sp-graphite"


@needs_tmux
def test_a_program_started_before_any_page_attaches_is_told_the_schemes_colours(env) -> None:
    c, root, work = env
    _on(c)
    (work / "ask.py").write_text(ASK_GROUND, encoding="utf-8")
    import sys
    ask = f"{shlex.quote(sys.executable)} ask.py"
    # No socket is ever opened: tmux has no client to ask, as when an agent's
    # terminal opens and its command starts before the window attaches.
    s = _open(c, command=f"{ask} first", label="agent")
    got = _wait_screen(root, s["id"], "told-first")
    # The default scheme, sp-graphite.
    assert "told-first text=rgb:d3d3/d9d9/d6d6 ground=rgb:1717/1b1b/1e1e" in got, got
    # A new scheme reaches the terminal already open: a program started now hears it.
    assert c.post("/api/settings", json={"values": {"terminal.scheme": "sp-paper"}}).status_code == 200
    termlib.type_into(root, _row(c, s["id"]) | {"backend": "tmux"}, f"{ask} again", enter=True)
    got = _wait_screen(root, s["id"], "told-again")
    assert "told-again text=rgb:1f1f/2525/2222 ground=rgb:f6f6/f5f5/f1f1" in got, got
    # And a terminal opened after the change is born with it.
    t = _open(c, command=f"{ask} new", label="next")
    assert "told-new text=rgb:1f1f/2525/2222 ground=rgb:f6f6/f5f5/f1f1" in _wait_screen(root, t["id"], "told-new")


@needs_tmux
def test_terminals_from_before_a_server_start_are_told_the_scheme_in_force(env) -> None:
    """A terminal that outlives the server keeps tmux's last colours; the next
    start tells tmux the scheme in force (a default that changed)."""
    c, root, work = env
    _on(c)
    (work / "ask.py").write_text(ASK_GROUND, encoding="utf-8")
    import sys
    ask = f"{shlex.quote(sys.executable)} ask.py"
    s = _open(c, label="kept")
    row = _row(c, s["id"]) | {"backend": "tmux"}
    # As an older version left it: sp-now's colours, no scheme stored.
    assert termlib.tmux(root, "set-option", "-g", "window-style", "fg=#E6E8EB,bg=#0E1013").returncode == 0
    termlib.type_into(root, row, f"{ask} before", enter=True)
    assert "told-before text=rgb:e6e6/e8e8/ebeb ground=rgb:0e0e/1010/1313" in _wait_screen(root, s["id"], "told-before")
    assert "scheme" not in json.loads((root / "settings.json").read_text(encoding="utf-8")).get("terminal", {})

    with TestClient(create_app(data_root=root, watch=False)):   # the server starts again
        termlib.type_into(root, row, f"{ask} after", enter=True)
        got = _wait_screen(root, s["id"], "told-after")
    assert "told-after text=rgb:d3d3/d9d9/d6d6 ground=rgb:1717/1b1b/1e1e" in got, got


def test_legacy_tmux_socket_when_python_has_a_private_tmpdir(tmp_path, monkeypatch):
    import tempfile

    monkeypatch.delenv("TMUX_TMPDIR", raising=False)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(os, "getuid", lambda: 501, raising=False)
    present = set()
    monkeypatch.setattr(Path, "exists", lambda path: path in present)
    new = termlib.socket_of(tmp_path)
    old = new.replace(termlib.SOCKET, termlib.OLD_SOCKET, 1)
    directory = Path("/tmp/tmux-501")
    present.add(directory / old)
    assert termlib.socket_of(tmp_path) == old
    assert termlib._tmux_socket_exists(tmp_path)
    present.add(directory / new)
    assert termlib.socket_of(tmp_path) == new
    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path))
    assert not termlib._tmux_socket_exists(tmp_path)
    present.add(tmp_path / "tmux-501" / old)
    assert termlib.socket_of(tmp_path) == old


def test_a_server_start_with_no_tmux_socket_runs_no_tmux(env, monkeypatch) -> None:
    c, root, _ = env
    calls = []
    real = termlib._tmux
    monkeypatch.setattr(termlib, "_tmux", lambda root, args, **kw: calls.append((args, kw)) or real(root, args, **kw))
    with TestClient(create_app(data_root=root, watch=False)):
        pass
    assert calls == []      # a data root that never had a terminal: no tmux process at start
    if TMUX:
        assert termlib.tmux_read(root, "list-sessions").returncode != 0


@needs_tmux
def test_a_server_start_beside_a_dead_tmux_socket_starts_no_server(env, monkeypatch) -> None:
    c, root, _ = env
    _on(c)
    _open(c, label="gone")
    assert termlib.tmux(root, "kill-server").returncode == 0
    socket = next(p for p in (Path(os.environ.get("TMUX_TMPDIR") or "/tmp") / f"tmux-{os.getuid()}", termlib._socket_dir())
                  if (p / termlib.socket_of(root)).exists()) / termlib.socket_of(root)
    calls = []
    real = termlib._tmux
    monkeypatch.setattr(termlib, "_tmux", lambda root, args, **kw: calls.append((args, kw)) or real(root, args, **kw))
    with TestClient(create_app(data_root=root, watch=False)):
        start = [(args[0], kw.get("read_only")) for args, kw in calls]
    # One call, of the kind that reaches a running server only and loads no config.
    assert start[0] == ("set-option", True) and socket.exists()
    assert termlib.tmux_read(root, "list-sessions").returncode != 0      # and no server was started


def test_a_new_scheme_with_no_tmux_running_changes_nothing(env) -> None:
    c, root, _ = env
    # No terminal was opened: no tmux server, and none is started for this.
    assert c.post("/api/settings", json={"values": {"terminal.scheme": "nord"}}).status_code == 200
    if TMUX:
        assert termlib.tmux(root, "list-sessions").returncode != 0


@pytest.mark.parametrize("change", ["owner", "saved_command", "link"])
def test_confirmed_agent_wake_defers_when_the_selected_terminal_changes(env, monkeypatch, change):
    client, root, work = env
    _on(client)
    owner = "cc-11223344"
    sid = "t1234abcd"
    termlib.put(root, {"id": sid, "cwd": str(work), "project": "alpha", "kind": "shell",
                       "backend": "plain", "asleep": True, "agent_id": owner,
                       "created": "2026-09-18T12:00:00", "wake": ""})
    links = {}
    monkeypatch.setattr(termlib, "agent_links", lambda *_args, **_kwargs: links)
    before = _row(client, sid)
    if change == "owner":
        termlib.put(root, {"id": sid, "agent_id": "cc-55667788"})
    elif change == "saved_command":
        termlib.put(root, {"id": sid, "wake": "echo changed"})
    else:
        links[sid] = {"agent_id": "cc-55667788"}

    resp = client.post(f"/api/terminal/sessions/{sid}/wake", json={
        "actor": "operator", "expected_agent": owner, "wake_revision": before["wake_revision"],
        "expected_cwd": before["wake_cwd"],
    })

    assert resp.status_code == 409, resp.text
    assert termlib.get(root, sid)["asleep"] is True


def test_confirmed_wake_stops_if_the_displayed_worktree_disappears(env):
    client, root, work = env
    _on(client)
    checkout = work / "checkout"
    checkout.mkdir()
    owner = "cc-11223344"
    sid = "t1234abcd"
    termlib.put(root, {"id": sid, "cwd": str(checkout.resolve()), "project": "alpha", "kind": "shell",
                       "backend": "plain", "asleep": True, "agent_id": owner, "wake": ""})
    selected = _row(client, sid)
    checkout.rmdir()

    resp = client.post(f"/api/terminal/sessions/{sid}/wake", json={
        "actor": "operator", "expected_agent": owner, "wake_revision": selected["wake_revision"],
        "expected_cwd": selected["wake_cwd"],
    })

    assert resp.status_code == 409, resp.text
    assert termlib.get(root, sid)["asleep"] is True


def test_resume_shows_the_fallback_folder_and_refuses_a_changed_destination(env, monkeypatch):
    from backend.db import ViewStore

    client, root, work = env
    _on(client)
    owner = "cc-11223344"
    monkeypatch.setattr(ViewStore, "agents", lambda _self: [
        {"agent_id": owner, "tool": "claude-code", "session_ref": "capture",
         "project": "alpha", "cwd": str(work / "gone-checkout")},
    ])
    monkeypatch.setattr(termlib, "resume_command", lambda _tool, _ref: "echo resumed-fixture")

    preview = client.get(f"/api/terminal/resume/{owner}")
    assert preview.status_code == 200, preview.text
    assert preview.json()["cwd"] == str(work.resolve())
    # The command the terminal will run, for the confirm to show.
    assert preview.json()["command"] == "echo resumed-fixture"
    # A program that only knows the port gets the folder, not the command.
    from fastapi.testclient import TestClient
    plain = TestClient(client.app)
    plain.cookies.clear()
    bare = plain.get(f"/api/terminal/resume/{owner}")
    assert bare.status_code == 200 and "command" not in bare.json()
    alternate = root / "alternate"
    alternate.mkdir()
    (root / "integrations.csv").write_text(f"project,path\nalpha,{alternate}\n", encoding="utf-8")

    resp = client.post("/api/terminal/sessions", json={
        "actor": "operator", "kind": "resume", "agent": owner,
        "expected_cwd": preview.json()["cwd"], "resume_revision": preview.json()["resume_revision"],
    })

    assert resp.status_code == 409, resp.text
    assert termlib.rows(root) == []

    updated = client.get(f"/api/terminal/resume/{owner}").json()
    assert updated["cwd"] == str(alternate.resolve())
    opened = client.post("/api/terminal/sessions", json={
        "actor": "operator", "kind": "resume", "agent": owner,
        "expected_cwd": updated["cwd"], "resume_revision": updated["resume_revision"],
    })
    assert opened.status_code == 201, opened.text
    assert opened.json()["session"]["cwd"] == updated["cwd"]


def test_confirmed_wake_binds_a_recorded_alias_to_its_resolved_folder(env):
    client, root, work = env
    _on(client)
    alias = root / "checkout"
    try:
        alias.symlink_to(work, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            raise
        pytest.skip("a symlink needs privileges on Windows")
    owner = "cc-11223344"
    sid = "t1234abcd"
    termlib.put(root, {"id": sid, "cwd": str(alias), "project": "alpha", "kind": "shell",
                       "backend": "plain", "asleep": True, "agent_id": owner, "wake": ""})

    selected = _row(client, sid)
    assert selected.get("wake_cwd") == str(work.resolve())
    body = {"actor": "operator", "expected_agent": owner, "wake_revision": selected["wake_revision"],
            "expected_cwd": selected["wake_cwd"]}
    other = work / "other"
    other.mkdir()
    alias.unlink()
    alias.symlink_to(other, target_is_directory=True)

    response = client.post(f"/api/terminal/sessions/{sid}/wake", json=body)
    assert response.status_code == 409, response.text
    assert termlib.get(root, sid)["asleep"] is True

    alias.unlink()
    alias.symlink_to(work, target_is_directory=True)
    response = client.post(f"/api/terminal/sessions/{sid}/wake", json=body)
    assert response.status_code == 200, response.text
    assert response.json()["session"]["cwd"] == str(work.resolve())


@unix_pty
@pytest.mark.parametrize("keep", ["plain", pytest.param("tmux", marks=needs_tmux)])
def test_confirmed_resume_runs_in_the_shown_folder_after_a_profile_changes_cwd(env, monkeypatch, keep):
    from backend.db import ViewStore

    client, root, work = env
    _on(client)
    assert client.post("/api/settings", json={"values": {"terminal.keep": keep}}).status_code == 200
    checkout = work / "the chat's worktree"
    checkout.mkdir()
    profile_folder = root / "profile-default"
    profile_folder.mkdir()
    profile = root / "shell-profile"
    profile.write_text(f"cd -- {shlex.quote(str(profile_folder))}\n", encoding="utf-8")
    shell = root / "bash"
    shell.write_text(
        f"#!/bin/sh\nexec /bin/bash --noprofile --rcfile {shlex.quote(str(profile))} -i\n",
        encoding="utf-8",
    )
    shell.chmod(0o755)
    monkeypatch.setenv("SHELL", str(shell))
    owner = "cc-11223344"
    output = root / "resume-directory"
    monkeypatch.setattr(ViewStore, "agents", lambda _self: [
        {"agent_id": owner, "tool": "claude-code", "session_ref": "capture",
         "project": "alpha", "cwd": str(checkout)},
    ])
    monkeypatch.setattr(termlib, "resume_command", lambda _tool, _ref: f"pwd -P > {shlex.quote(str(output))}")
    preview = client.get(f"/api/terminal/resume/{owner}").json()
    assert preview["cwd"] == str(checkout.resolve())

    response = client.post("/api/terminal/sessions", json={
        "actor": "operator", "kind": "resume", "agent": owner, "expected_cwd": preview["cwd"],
        "resume_revision": preview["resume_revision"],
    })

    assert response.status_code == 201, response.text
    end = time.monotonic() + 8
    while time.monotonic() < end and (not output.exists() or output.stat().st_size == 0):
        time.sleep(0.05)
    assert output.read_text(encoding="utf-8").strip() == str(checkout.resolve())


def test_simultaneous_resume_confirmations_reuse_one_terminal(env, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, Lock

    from backend.db import ViewStore

    client, root, work = env
    _on(client)
    assert client.post("/api/settings", json={"values": {"terminal.keep": "plain"}}).status_code == 200
    owner = "cc-11223344"
    monkeypatch.setattr(ViewStore, "agents", lambda _self: [
        {"agent_id": owner, "tool": "claude-code", "session_ref": "capture",
         "project": "alpha", "cwd": str(work)},
    ])
    monkeypatch.setattr(termlib, "resume_command", lambda _tool, _ref: "echo resumed-fixture")
    preview = client.get(f"/api/terminal/resume/{owner}").json()
    body = {"actor": "operator", "kind": "resume", "agent": owner, "expected_cwd": preview["cwd"],
            "resume_revision": preview["resume_revision"]}
    first_entered, second_entered, release_first = Event(), Event(), Event()
    counter_lock = Lock()
    opens = 0
    open_session = termlib.open_session

    def pause_first(*args, **kwargs):
        nonlocal opens
        with counter_lock:
            opens += 1
            first = opens == 1
        if first:
            first_entered.set()
            assert release_first.wait(10)
        else:
            second_entered.set()
        return open_session(*args, **kwargs)

    monkeypatch.setattr(termlib, "open_session", pause_first)

    def approve():
        return client.post("/api/terminal/sessions", json=body)

    with ThreadPoolExecutor(max_workers=2) as threads:
        first = threads.submit(approve)
        try:
            assert first_entered.wait(10)
            second = threads.submit(approve)
            second_entered.wait(2)
        finally:
            release_first.set()
        responses = [first.result(timeout=15), second.result(timeout=15)]

    assert opens == 1
    assert all(resp.status_code == 201 for resp in responses)
    results = [resp.json() for resp in responses]
    assert results[0]["session"]["id"] == results[1]["session"]["id"]
    assert sorted(r["existing"] for r in results) == [False, True]
    assert len(termlib.rows(root)) == 1


@unix_pty
def test_confirmed_command_aborts_if_a_component_is_replaced_after_confirmation(tmp_path):
    import subprocess

    parent = tmp_path / "chosen-parent"
    checkout = parent / "the chat's worktree"
    checkout.mkdir(parents=True)
    alternative = tmp_path / "alternate-parent"
    (alternative / checkout.name).mkdir(parents=True)
    marker = tmp_path / "launched"
    approved = str(checkout.resolve())
    command = termlib.launch_in_cwd(f"printf ran > {shlex.quote(str(marker))}", approved, "bash")

    parent.rename(tmp_path / "previous-parent")
    parent.symlink_to(alternative, target_is_directory=True)
    outcome = subprocess.run(["/bin/bash", "-c", command], cwd=tmp_path,
                             capture_output=True, timeout=5, check=False)

    assert outcome.returncode != 0 and not marker.exists()


@pytest.mark.skipif(not TMUX, reason="tmux is not installed")
def test_terminal_diagnostic_is_operator_only_and_changes_only_its_own_file(env) -> None:
    c, root, work = env
    _on(c)
    tok = c.get("/api/terminal/state").json()["token"]
    got = c.post("/api/terminal/sessions", json={
        "kind": "shell", "project": "alpha", "command": "printf '\\033[31mdiagnostic-marker\\033[0m\\n'; read -r diagnostic_hold",
    })
    assert got.status_code == 201
    sid = got.json()["session"]["id"]
    route = f"/api/terminal/sessions/{sid}/diagnostics"
    browser = {
        "capturedAt": "2026-11-28T00:00:00.000Z",
        "xterm": {"live": {"rows": 24, "cols": 80, "viewportY": 0, "rowsByIndex": []}, "reader": None},
        "dom": {"live": ["diagnostic-marker"], "reader": None},
        "scrollLayer": {"live": {"pos": 0, "target": 0, "max": 0, "rowH": 19}, "reader": None},
    }
    target = termlib.PREFIX + sid

    def files(folder: Path) -> dict:
        return {p.relative_to(folder): p.read_bytes() for p in folder.rglob("*") if p.is_file()}

    with c.websocket_connect(f"/ws/terminal/{sid}?token={tok}&cols=80&rows=24") as ws:
        ws.receive_bytes()
        coloured = "\x1b[31mdiagnostic-marker"
        tmux_before = _wait_screen(root, sid, coloured, ansi=True)
        assert coloured in tmux_before
        # The attach records last_opened in a batch. Drain that write before
        # taking the snapshot used to check the diagnostics routes.
        assert c.portal is not None
        c.portal.call(c.app.state.terminal_hub.finish_opened)
        before = files(root)
        before_work = files(work)
        pane_before = termlib.pane_pos(root, sid)
        other = TestClient(c.app)
        try:
            other.cookies.clear()
            refused = other.post(route, json=browser)
        finally:
            other.close()
        assert refused.status_code == 403
        assert files(root) == before

        response = c.post(route, json={**browser, "path": str(work / "outside.json")})
        assert response.status_code == 201, response.text
        assert response.json()["owner_only"] is (os.name != "nt")
        path = Path(response.json()["path"])
        assert path.parent == root.resolve() / "diagnostics" and sid in path.name
        saved = json.loads(path.read_text(encoding="utf-8"))
        assert saved["terminal"] == sid and saved["browser"] == browser
        assert saved["server"]["pane"]["flags"]["alternate_on"] is False
        assert "mouse_any_flag" in saved["server"]["pane"]["flags"]
        assert saved["server"]["panePty"] == {"rows": 24, "cols": 80}
        assert any(client["pty"] == {"rows": 24, "cols": 80} for client in saved["server"]["tmuxClients"])
        assert saved["server"]["tmuxCapture"] == tmux_before
        assert termlib.pane_pos(root, sid) == pane_before
        assert termlib.tmux_read(root, "capture-pane", "-p", "-e", "-t", target).stdout == tmux_before
        assert files(root) == {**before, path.relative_to(root.resolve()): path.read_bytes()}
        assert files(work) == before_work


@pytest.mark.skipif(os.name == "nt", reason="a symlink needs privileges on Windows")
def test_terminal_diagnostic_rejects_a_diagnostics_folder_outside_the_data_root(env) -> None:
    c, root, work = env
    _on(c)
    got = c.post("/api/terminal/sessions", json={"kind": "shell", "project": "alpha"})
    assert got.status_code == 201
    sid = got.json()["session"]["id"]
    (root / "diagnostics").symlink_to(work, target_is_directory=True)
    response = c.post(f"/api/terminal/sessions/{sid}/diagnostics", json={
        "capturedAt": "2026-11-28T00:00:00.000Z", "xterm": {}, "dom": {}, "scrollLayer": {},
    })
    assert response.status_code == 409
    assert list(work.iterdir()) == []


@pytest.mark.skipif(os.open not in os.supports_dir_fd, reason="requires POSIX directory descriptors")
def test_terminal_diagnostics_refuse_a_folder_changed_during_capture(tmp_path, monkeypatch) -> None:
    from fastapi import HTTPException

    from backend import terminal_diagnostics

    root = tmp_path / "data"
    folder = root / "diagnostics"
    previous = root / "previous-diagnostics"
    other = tmp_path / "other"
    folder.mkdir(parents=True)
    other.mkdir()

    def changed_directory(*_args):
        folder.rename(previous)
        folder.symlink_to(other, target_is_directory=True)
        return {}

    monkeypatch.setattr(terminal_diagnostics, "_tmux_snapshot", changed_directory)
    with pytest.raises(HTTPException) as error:
        terminal_diagnostics.save(root, "te2e", "tmux", {}, None)
    assert error.value.status_code == 409
    assert list(other.iterdir()) == list(previous.iterdir()) == []


def test_terminal_diagnostics_refusal_does_not_create_folder_or_modify_files(tmp_path, monkeypatch) -> None:
    """Invalid browser payload (NaN/Infinity/non-JSON -> 422) or failed tmux capture (409)
    must refuse before mkdir so diagnostics/ is neither created nor modified."""
    from fastapi import HTTPException

    from backend import terminal_diagnostics

    root = tmp_path / "data"
    root.mkdir()
    folder = root / "diagnostics"
    assert not folder.exists()

    for bad_browser in (
        {"capturedAt": "2026-12-13T00:00:00Z", "xterm": {"v": float("nan")}, "dom": {}, "scrollLayer": {}},
        {"capturedAt": "2026-12-13T00:00:00Z", "xterm": {"v": float("inf")}, "dom": {}, "scrollLayer": {}},
        {"capturedAt": "2026-12-13T00:00:00Z", "xterm": {"v": object()}, "dom": {}, "scrollLayer": {}},
    ):
        with pytest.raises(HTTPException) as exc:
            terminal_diagnostics.save(root, "t-bad", "plain", bad_browser, None)
        assert exc.value.status_code == 422
        assert not folder.exists()

    def fail_tmux(*_args):
        raise HTTPException(status_code=409, detail="the tmux pane could not be captured")

    monkeypatch.setattr(terminal_diagnostics, "_tmux_snapshot", fail_tmux)
    with pytest.raises(HTTPException) as exc_tmux:
        terminal_diagnostics.save(root, "t-tmux", "tmux", {"capturedAt": "2026-12-13T00:00:00Z"}, None)
    assert exc_tmux.value.status_code == 409
    assert not folder.exists()

    # When diagnostics/ already exists, refused saves leave existing files byte-for-byte unchanged.
    saved = terminal_diagnostics.save(root, "t-ok", "plain", {"capturedAt": "2026-12-13T00:00:00Z"}, None)
    before = {p.name: p.read_bytes() for p in sorted(folder.iterdir())}
    with pytest.raises(HTTPException) as exc2:
        terminal_diagnostics.save(root, "t-bad", "plain", {"xterm": {"v": float("nan")}}, None)
    assert exc2.value.status_code == 422
    assert {p.name: p.read_bytes() for p in sorted(folder.iterdir())} == before
    assert saved.name in before


def test_terminal_limit_reports_live_sessions_and_can_be_raised(env, monkeypatch) -> None:
    import subprocess

    from backend.routers import terminal

    c, _root, _work = env
    monkeypatch.setattr(terminal, "SUPPORTED", True)
    _on(c)
    assert c.get("/api/terminal/state").json().get("max_sessions") == 32
    for invalid in (-1, 257, 2.5, "2", True):
        refused = c.post("/api/settings", json={"values": {"terminal.max_sessions": invalid}})
        assert refused.status_code == 422
        assert "terminal.max_sessions" in refused.json()["detail"]
    assert c.post("/api/settings", json={"values": {"terminal.max_sessions": 2}}).status_code == 200
    live = [
        {"id": "recent", "state": "working", "project": "alpha", "agent_id": "cc-recent",
         "label": "Recent", "backend": "tmux", "created": "2026-11-26T12:00:00", "last_output": 200.0},
        {"id": "idle", "state": "shell", "project": "alpha",
         "label": "Idle", "created": "2026-11-25T12:00:00", "last_output": 100.0},
        {"id": "asleep", "state": "asleep", "last_output": 0.0},
    ]
    opened = []
    monkeypatch.setattr(termlib, "listing", lambda *_: live)
    # The count before an open reads only which terminals are alive.
    monkeypatch.setattr(termlib, "live_ids", lambda *_: {row["id"] for row in live if row["state"] != "asleep"})
    monkeypatch.setattr(termlib, "tmux_read", lambda *_: subprocess.CompletedProcess(
        [], 0, stdout=f"{termlib.PREFIX}recent\t1\t150\n", stderr=""))

    def open_session(*_args, **kwargs):
        opened.append(kwargs)
        return {"id": "new", "backend": "tmux"}

    monkeypatch.setattr(termlib, "open_session", open_session)
    req = {"kind": "shell", "project": "alpha"}
    refused = c.post("/api/terminal/sessions", json=req)
    assert refused.status_code == 429
    body = refused.json()
    assert isinstance(body["detail"], str)
    assert (body["count"], body["limit"]) == (2, 2)
    assert [row["id"] for row in body["sessions"]] == ["idle", "recent"]
    recent = body["sessions"][1]
    assert recent["agent_id"] == "cc-recent"
    assert recent["created"] == "2026-11-26T12:00:00"
    assert recent["last_activity"] == 200.0
    assert recent["running"] is True
    assert recent["attached"] is True
    assert not opened
    # A limit under the number already open (a lower default after an upgrade):
    # the open ones stay and are listed, a new one is refused.
    assert c.post("/api/settings", json={"values": {"terminal.max_sessions": 1}}).status_code == 200
    under = c.post("/api/terminal/sessions", json=req)
    assert under.status_code == 429
    assert (under.json()["count"], under.json()["limit"]) == (2, 1)
    assert [row["id"] for row in under.json()["sessions"]] == ["idle", "recent"]
    assert not opened
    assert c.post("/api/settings", json={"values": {"terminal.max_sessions": 3}}).status_code == 200
    assert c.post("/api/terminal/sessions", json=req).status_code == 201
    assert len(opened) == 1
    assert c.post("/api/settings", json={"values": {"terminal.max_sessions": 0}}).status_code == 200
    assert c.get("/api/terminal/state").json()["max_sessions"] == 0
    assert c.post("/api/terminal/sessions", json=req).status_code == 201
    assert len(opened) == 2


@pytest.mark.parametrize(("state", "attached"), [("working", False), ("shell", True)])
def test_closing_from_the_terminal_limit_requires_confirmation(env, monkeypatch, state, attached) -> None:
    import subprocess

    c, _root, _work = env
    monkeypatch.setattr(termlib, "listing", lambda *_: [
        {"id": "sid", "state": state, "backend": "tmux"},
    ])
    monkeypatch.setattr(termlib, "tmux_read", lambda *_: subprocess.CompletedProcess(
        [], 0, stdout=f"{termlib.PREFIX}sid\t{int(attached)}\t100\n", stderr=""))
    closed = []
    monkeypatch.setattr(termlib, "close", lambda _root, sid: closed.append(sid))
    path = "/api/terminal/sessions/sid/close"
    assert c.post(path, json={"from_limit": True}).status_code == 409
    assert closed == []
    assert c.post(path, json={"from_limit": True, "confirmed": True}).status_code == 200
    assert closed == ["sid"]


@pytest.mark.parametrize("host_readable", [True, False])
def test_terminal_limit_memory_counts_live_process_trees_without_writing(env, monkeypatch, host_readable) -> None:
    from types import SimpleNamespace

    import psutil

    c, root, _work = env
    now = time.time()
    termlib.put(root, {"id": "claude", "label": "Review", "project": "alpha",
                       "backend": "tmux", "kind": "start", "agent_id": "cc-aaaa1111",
                       "last_opened": now - 20})
    termlib.put(root, {"id": "shell", "label": "Shell", "project": "alpha",
                       "backend": "tmux", "kind": "shell"})
    termlib.put(root, {"id": "sleep", "backend": "tmux", "asleep": True})
    monkeypatch.setattr(termlib, "tmux_panes", lambda _root: {
        "claude": {"pid": "11", "fg": "claude", "activity": now - 1, "dead": False},
        "shell": {"pid": "21", "fg": "sh", "activity": now - 1200, "dead": False},
    })
    monkeypatch.setattr(termlib, "agent_links", lambda _root, **_: {})
    class Process:
        def __init__(self, pid):
            self.pid = pid

        def memory_info(self):
            return SimpleNamespace(rss={11: 120, 12: 80, 21: 5}[self.pid])

    snapshots = []

    def parent_snapshot():
        snapshots.append(True)
        return {11: 1, 12: 11, 21: 1}

    def host_memory():
        if not host_readable:
            raise OSError("host memory unavailable")
        return SimpleNamespace(total=1000, available=500)

    monkeypatch.setattr(psutil, "Process", Process)
    monkeypatch.setattr(psutil, "_ppid_map", parent_snapshot, raising=False)
    monkeypatch.setattr(psutil, "virtual_memory", host_memory)
    registry = termlib.registry_path(root)
    before = registry.read_bytes(), registry.stat().st_mtime_ns
    response = c.get("/api/terminal/limit")
    assert response.status_code == 200, response.text
    data = response.json()
    assert (data["count"], data["limit"]) == (2, 32)
    assert snapshots == [True]
    assert data["memory"]["total"] == (1000 if host_readable else None)
    assert data["memory"]["available"] == (500 if host_readable else None)
    assert data["memory"]["used"] == 205
    assert data["memory"]["kinds"]["claude"] == {"count": 1, "bytes": 200, "measured": 1}
    assert data["memory"]["kinds"]["shell"] == {"count": 1, "bytes": 5, "measured": 1}
    sessions = {row["id"]: row for row in data["sessions"]}
    assert sessions["claude"]["last_opened"] == now - 20
    assert sessions["claude"]["recent_output"] is True
    assert sessions["shell"]["recent_output"] is False
    assert (registry.read_bytes(), registry.stat().st_mtime_ns) == before


def _usage_machine(c, root, monkeypatch, monitor):
    """Four live tabs on an invented process table, and the monitor given.

    claude 11 → 12 → 13; nested 31 (a tab started inside claude's tree, under
    12) → 32; shell 21; gone 41 (its shell has exited). 14 was 12's child at
    the monitor's last scan and has exited since."""
    from types import SimpleNamespace

    import psutil

    now = time.time()
    termlib.put(root, {"id": "claude", "label": "Review", "project": "alpha", "backend": "tmux",
                       "kind": "start", "agent_id": "cc-aaaa1111"})
    termlib.put(root, {"id": "nested", "label": "Build", "project": "alpha", "backend": "tmux", "kind": "shell"})
    termlib.put(root, {"id": "shell", "label": "Shell", "project": "beta", "backend": "tmux", "kind": "shell"})
    termlib.put(root, {"id": "gone", "backend": "tmux", "kind": "shell"})
    termlib.put(root, {"id": "sleep", "backend": "tmux", "asleep": True})
    monkeypatch.setattr(termlib, "tmux_panes", lambda _root: {
        sid: {"pid": pid, "fg": "sh", "activity": now - 1, "dead": False}
        for sid, pid in (("claude", "11"), ("nested", "31"), ("shell", "21"), ("gone", "41"))
    })
    monkeypatch.setattr(termlib, "agent_links", lambda _root, **_: {})
    rss = {11: 100, 12: 50, 13: 10, 21: 5, 31: 1000, 32: 7}

    class Process:
        def __init__(self, pid):
            if pid not in rss:
                raise psutil.NoSuchProcess(pid)
            self.pid = pid

        def memory_info(self):
            return SimpleNamespace(rss=rss[self.pid])

    monkeypatch.setattr(psutil, "Process", Process)
    monkeypatch.setattr(psutil, "_ppid_map", lambda: {11: 1, 12: 11, 13: 12, 31: 12, 32: 31, 21: 1}, raising=False)
    # The app's own monitor stops now: the server's shutdown sees the fake.
    if (running := getattr(c.app.state, "monitor", None)) is not None:
        running.stop()
    c.app.state.monitor = monitor


def _fake_monitor(scan, at, server=None):
    from types import SimpleNamespace

    return SimpleNamespace(process_cpu=lambda: (scan, at) if scan is not None else None,
                           server_memory=lambda: server, stop=lambda *_, **__: None)


def test_terminal_usage_sums_each_tab_tree_once_from_the_last_scan(env, monkeypatch) -> None:
    c, root, _work = env
    scan = {11: 1.0, 12: 2.0, 13: 3.0, 14: 50.0, 21: 0.5, 31: 4.0, 32: 1.0, 99: 70.0}
    server = {"self_rss": 300.0, "self_cpu": 1.5, "measured_at": 1234.0}
    _usage_machine(c, root, monkeypatch, _fake_monitor(scan, 1200.0, server))
    registry = termlib.registry_path(root)
    before = registry.read_bytes(), registry.stat().st_mtime_ns
    started = time.time()
    reply = c.get("/api/terminal/usage")
    assert reply.status_code == 200, reply.text
    assert reply.headers["cache-control"] == "no-store"
    data = reply.json()
    assert set(data) == {"sessions", "measured_at", "cpu_measured_at", "server"}
    assert started <= data["measured_at"] <= time.time()
    assert data["cpu_measured_at"] == 1200.0
    assert data["server"] == server
    rows = data["sessions"]
    # Heaviest first; the asleep tab is not live; a tab nothing could be read for is last.
    assert [row["id"] for row in rows] == ["nested", "claude", "shell", "gone"]
    by_id = {row["id"]: row for row in rows}
    assert set(by_id["claude"]) == {"id", "label", "project", "agent_id", "role", "state",
                                    "memory_bytes", "cpu_pct", "procs_n"}
    assert (by_id["claude"]["label"], by_id["claude"]["project"], by_id["claude"]["agent_id"]) == \
        ("Review", "alpha", "cc-aaaa1111")
    assert by_id["shell"]["agent_id"] == ""
    # The nested tab is its own: neither its memory nor its CPU is claude's too,
    # and 14, gone since the scan, is nobody's.
    got = {sid: (row["memory_bytes"], row["cpu_pct"], row["procs_n"]) for sid, row in by_id.items()}
    # A tab none of whose processes the scan saw has no CPU yet: unknown, not 0.
    assert got == {"claude": (160, 6.0, 3), "nested": (1007, 5.0, 2), "shell": (5, 0.5, 1), "gone": (None, None, 0)}
    # The same numbers /api/terminal/limit gives.
    limit = {row["id"]: row["memory_bytes"] for row in c.get("/api/terminal/limit").json()["sessions"]}
    assert limit == {sid: row["memory_bytes"] for sid, row in by_id.items()}
    assert (registry.read_bytes(), registry.stat().st_mtime_ns) == before


def test_tree_cpu_tells_a_tree_the_scan_never_saw_from_one_at_rest() -> None:
    from backend import terminal_limit

    trees = {"idle": [1, 2], "busy": [3, 4], "new": [5, 6], "empty": []}
    # 1 and 2 were scanned at rest; 4 started after the scan; 5 and 6 belong to a tab opened since.
    scan = {1: 0.0, 2: 0.0, 3: 12.5}
    assert terminal_limit.tree_cpu(trees, scan) == {"idle": 0.0, "busy": 12.5, "new": None, "empty": None}
    assert terminal_limit.tree_cpu(trees, None) == dict.fromkeys(trees)


@pytest.mark.parametrize("monitor", ["off", "no_scan"])
def test_terminal_usage_cpu_is_null_without_a_monitor_scan(env, monkeypatch, monitor) -> None:
    c, root, _work = env
    _usage_machine(c, root, monkeypatch, None if monitor == "off" else _fake_monitor(None, 0.0))
    data = c.get("/api/terminal/usage").json()
    assert data["cpu_measured_at"] is None and data["server"] is None
    assert [(row["id"], row["memory_bytes"], row["cpu_pct"]) for row in data["sessions"]] == [
        ("nested", 1007, None), ("claude", 160, None), ("shell", 5, None), ("gone", None, None)]


def test_terminal_usage_refuses_other_sites(env) -> None:
    c, root, _work = env
    termlib.put(root, {"id": "private", "label": "Private terminal", "backend": "plain"})
    refused = c.get("/api/terminal/usage", headers={"Origin": "https://evil.example"})
    assert refused.status_code == 403
    assert "Private terminal" not in refused.text


def test_terminal_limit_excerpts_are_read_only(env, monkeypatch) -> None:
    from tests.conftest import make_chat

    c, root, _work = env
    agent = "cc-aaaa1111"
    make_chat(root, "alpha", agent, [
        (f"2026-11-20T10:0{i}:00", f"User prompt {i}", f"Agent output {i}") for i in range(1, 9)
    ])
    c.app.state.store.rebuild()
    termlib.put(root, {"id": "chat", "backend": "tmux", "project": "alpha",
                       "kind": "resume", "agent_id": agent})
    termlib.put(root, {"id": "shell", "backend": "tmux", "project": "alpha", "kind": "shell"})
    monkeypatch.setattr(termlib, "agent_links", lambda _root, **_: {})
    monkeypatch.setattr(termlib, "pane_pos", lambda *_: {"history": 50, "cursor": 22})
    monkeypatch.setattr(termlib, "capture", lambda _root, sid, a, b: {
        "text": "\n".join(f"Line {i}" for i in range(a, b + 1)),
    })

    def tree():
        return {p.relative_to(root): (p.read_bytes(), p.stat().st_mtime_ns)
                for p in root.rglob("*") if p.is_file()}

    before = tree()
    chat = c.get("/api/terminal/sessions/chat/excerpts")
    shell = c.get("/api/terminal/sessions/shell/excerpts")
    assert chat.status_code == shell.status_code == 200
    assert [item["text"] for item in chat.json()["first"]] == [f"User prompt {i}" for i in range(1, 4)]
    assert [item["text"] for item in chat.json()["last"]] == [f"User prompt {i}" for i in range(6, 9)]
    assert [item["text"] for item in shell.json()["first"]] == ["Line 0", "Line 1", "Line 2"]
    assert [item["text"] for item in shell.json()["last"]] == ["Line 70", "Line 71", "Line 72"]
    assert tree() == before


@pytest.mark.parametrize("path", ["/api/terminal/limit", "/api/terminal/usage", "/api/terminal/sessions/private/excerpts", "/api/terminal/sessions/private/input-line"])
def test_terminal_recovery_reads_require_the_operator_cookie(env, path) -> None:
    c, root, _work = env
    termlib.put(root, {"id": "private", "label": "Private terminal", "backend": "plain"})
    allowed = c.get(path)
    assert allowed.status_code == 200
    assert allowed.headers["cache-control"] == "no-store"

    c.cookies.clear()
    refused = c.get(path)
    assert refused.status_code in (401, 403)
    assert "Private terminal" not in refused.text


@needs_tmux
def test_typed_input_blocks_delivery_while_waiting_for_the_write_worker(tmp_path, monkeypatch):
    from threading import Event
    from anyio import CapacityLimiter
    from backend import msgdeliver
    from backend.routers import terminal

    root = tmp_path / "data"
    (root / "projects" / "alpha").mkdir(parents=True)
    monkeypatch.setenv("SHELL", "/bin/sh")
    limiter = CapacityLimiter(1)
    monkeypatch.setattr(terminal, "CapacityLimiter", lambda _: limiter)
    monkeypatch.setattr(termlib, "OPERATOR_EDIT_SECONDS", 0)
    held, release, finished = Event(), Event(), Event()
    events = []
    write = terminal.PtySession.write

    def record_write(session, data):
        if data == b"hold worker":
            held.set()
            assert release.wait(10)
        if data in (b"first", b"terminal reply", b"last"):
            events.append(data)
        outcome = write(session, data)
        if data == b"last":
            finished.set()
        return outcome

    monkeypatch.setattr(terminal.PtySession, "write", record_write)
    try:
        with TestClient(create_app(data_root=root, watch=False, run_monitor=False)) as client:
            _on(client)
            held_sid, sid = _open(client)["id"], _open(client)["id"]
            token = client.get("/api/terminal/state").json()["token"]
            with (client.websocket_connect(f"/ws/terminal/{held_sid}?token={token}") as other,
                  client.websocket_connect(f"/ws/terminal/{sid}?token={token}") as operator):
                other.receive_bytes()
                operator.receive_bytes()
                try:
                    other.send_json({"type": "input", "data": "hold worker", "typed": True})
                    assert held.wait(6)
                    operator.send_json({"type": "input", "data": "first", "typed": True})
                    operator.send_json({"type": "input", "data": "terminal reply", "typed": False})
                    operator.send_json({"type": "input", "data": "last", "typed": True})
                    deadline = time.monotonic() + 6
                    while not limiter.statistics().tasks_waiting and time.monotonic() < deadline:
                        time.sleep(0.01)
                    assert limiter.statistics().tasks_waiting == 1
                    assert events == []
                    assert termlib.operator_revision(root, sid) == 1
                    pane = {"id": "%1", "session": "$1", "pid": "1"}
                    monkeypatch.setattr(msgdeliver, "_check", lambda *args, **kwargs: (sid, pane, ""))
                    assert msgdeliver._submit_checked(root, sid, pane, "cc-test", "unused") == (False, msgdeliver.WHY_BUSY)
                finally:
                    release.set()
                assert finished.wait(6)
                assert events == [b"first", b"terminal reply", b"last"]
                assert termlib.operator_revision(root, sid) == 2
    finally:
        termlib.tmux(root, "kill-server")


@needs_tmux
def test_failed_guarded_startup_keeps_the_draft_editor_scope_and_rolls_back(env, monkeypatch):
    from backend import app_settings

    client, root, work = env
    _on(client)
    sid = "t672139ab"
    commands = []

    def refuse_input(_root, row, command, **_):
        assert row["id"] == sid
        commands.append(command)
        return False

    monkeypatch.setattr(termlib, "type_into", refuse_input)
    with pytest.raises(termlib.TmuxError, match="startup command"):
        termlib.open_session(root, app_settings.load(root), kind="shell", project="alpha", cwd=str(work),
                             command="claude", sid=sid, expected_cwd=str(work))
    assert len(commands) == 1
    assert "SP_DRAFT_EDITOR=" in commands[0]
    assert str(work) in commands[0]
    assert not termlib.alive_tmux(root, sid)
    assert termlib.get(root, sid) is None


def test_saved_draft_is_available_to_the_operator_after_its_tab_closes(env):
    from backend import draftdelivery

    c, root, _work = env
    sid, agent = "taaaa1111", "cc-aaaa1111"
    text = "Private draft\n  with trailing space "
    keys = ("id", "session", "pid", "fg", "clients")
    pane = dict(zip(keys, ("%1", "$1", "101", "claude", ""), strict=True))
    candidate = draftdelivery.Candidate(agent, "claude-code", draftdelivery.pane_identity(pane), 1, text, 0)
    draftdelivery.save(root, sid, candidate, pane)
    path = f"/api/terminal/drafts/{sid}"

    listing = c.get("/api/terminal/drafts")
    [listed] = listing.json()["drafts"]
    copy = listed.pop("copy")
    assert listed == {"id": sid, "agent_id": agent}
    assert text not in listing.text
    saved = c.get(path)
    assert saved.json() == {"text": text}
    assert saved.headers["cache-control"] == "no-store"
    draftdelivery.keep_for_automatic_restore(root, sid, candidate)
    assert c.post(f"{path}/dismiss", json={"copy": copy}).status_code == 409      # SP still brings it back
    draftdelivery.manual(root, sid)
    assert c.post(f"{path}/dismiss", json={"copy": "another"}).status_code == 409
    assert c.get(path).json() == {"text": text}
    c.cookies.clear()
    refused = c.get(path)
    assert refused.status_code in (401, 403)
    assert text not in refused.text


@pytest.mark.parametrize("path", ["/api/terminal/limit", "/api/terminal/usage", "/api/terminal/sessions/idle/excerpts", "/api/terminal/sessions/idle/input-line"])
def test_terminal_recovery_reads_leave_due_tasks_untouched(env, path) -> None:
    from backend import csvio
    from backend.entities import ENTITIES

    c, root, _work = env
    termlib.put(root, {"id": "idle", "backend": "plain"})
    tasks = root / "tasks.csv"
    csvio.append_row(tasks, ENTITIES["task"].columns, {
        "id": "tk_scheduled", "project": "alpha", "title": "Scheduled",
        "status": "done", "resurface_on": "2000-01-01", "resurface_to": "todo",
    })
    before = tasks.read_bytes(), tasks.stat().st_mtime_ns

    reply = c.get(path)
    assert reply.status_code == 200
    assert (tasks.read_bytes(), tasks.stat().st_mtime_ns) == before


def test_terminal_recovery_activity_counts_indexed_turns(env, monkeypatch) -> None:
    from datetime import datetime, timedelta

    from tests.conftest import make_chat

    c, root, _work = env
    agent = "cc-aaaa1111"
    recent = datetime.now().replace(second=0, microsecond=0) - timedelta(hours=1)
    old = recent - timedelta(days=8)
    make_chat(root, "alpha", agent, [
        (old.isoformat(), "An older prompt", "Older answer"),
        (recent.isoformat(), "A current prompt", "Current answer"),
    ])
    c.app.state.store.rebuild()
    termlib.put(root, {"id": "chat", "project": "alpha", "agent_id": agent,
                       "backend": "tmux", "kind": "resume"})
    monkeypatch.setattr(termlib, "agent_links", lambda _root, **_: {})
    monkeypatch.setattr(termlib, "tmux_panes", lambda _root: {
        "chat": {"fg": "claude", "activity": recent.timestamp() - 60, "dead": False},
    })

    reply = c.get("/api/terminal/limit")
    assert reply.status_code == 200, reply.text
    (session,) = reply.json()["sessions"]
    assert 1 <= session["activity"] < 2
    assert session["last_activity"] == recent.timestamp()


@pytest.mark.parametrize("observation", ["tmux_timeout", "missing_pane", "attachment_timeout"])
def test_limit_close_requires_confirmation_when_tmux_state_is_unknown(env, monkeypatch, observation) -> None:
    from subprocess import CompletedProcess

    c, root, _work = env
    sid = "protected"
    termlib.put(root, {"id": sid, "backend": "tmux"})
    panes = {} if observation != "attachment_timeout" else {
        sid: {"fg": "sh", "activity": 0, "dead": False},
    }
    monkeypatch.setattr(termlib, "tmux_panes", lambda _root: panes)
    lookup = (CompletedProcess([], 0, stdout=f"{termlib.PREFIX}{sid}\t0\t0\n", stderr="")
              if observation == "missing_pane" else CompletedProcess([], 1, stdout="", stderr="tmux timed out"))
    monkeypatch.setattr(termlib, "tmux_read", lambda *_: lookup)
    closed = []
    monkeypatch.setattr(termlib, "close", lambda _root, name: closed.append(name))

    path = f"/api/terminal/sessions/{sid}/close"
    assert c.post(path, json={"from_limit": True}).status_code == 409
    assert not closed
    assert c.post(path, json={"from_limit": True, "confirmed": True}).status_code == 200
    assert closed == [sid]


@unix_pty
@pytest.mark.parametrize("observation", ["foreground", "registry"])
def test_limit_close_preserves_a_quiet_pty_when_observation_fails(env, monkeypatch, observation) -> None:
    from backend.routers import terminal

    c, root, _work = env
    _on(c)
    monkeypatch.setattr(termlib, "uses_tmux", lambda _settings: False)
    open_pty = terminal.open_pty
    held = {}

    def quiet_pty(sid, _argv, cwd, cols, rows, child_env):
        session = open_pty(sid, [sys.executable, "-c", "import time; time.sleep(30)"], cwd, cols, rows, child_env)
        session.last_output = 0
        held[sid] = session
        return session

    monkeypatch.setattr(terminal, "open_pty", quiet_pty)
    opened = c.post("/api/terminal/sessions", json={"kind": "shell", "project": "alpha"})
    assert opened.status_code == 201, opened.text
    sid = opened.json()["session"]["id"]
    session = held[sid]
    assert session.alive() and not session.subscribers

    with monkeypatch.context() as failed:
        if observation == "foreground":
            failed.setattr(termlib, "foreground_of_fd", lambda _fd: "")
            (candidate,) = c.get("/api/terminal/limit").json()["sessions"]
            assert candidate["foreground_known"] is False
        else:
            read_json = termlib.safe_read_json

            def unreadable(path, **kwargs):
                if path == termlib.registry_path(root):
                    raise PermissionError("terminal registry unreadable")
                return read_json(path, **kwargs)

            failed.setattr(termlib, "safe_read_json", unreadable)
            # A missing handle alone cannot rule out an off-process tmux session.
            unknown = c.post("/api/terminal/sessions/unknown/close", json={"from_limit": True})
            assert unknown.status_code == 409, unknown.text

        path = f"/api/terminal/sessions/{sid}/close"
        reply = c.post(path, json={"from_limit": True})
        assert reply.status_code == 409, reply.text
        assert not session.closed and session.alive()

    assert termlib.get(root, sid) is not None
    assert c.post(path, json={"from_limit": True, "confirmed": True}).status_code == 200
    assert session.closed


@unix_pty
def test_limit_close_sees_a_plain_view_attaching_before_replay(env, monkeypatch) -> None:
    import threading

    from backend.routers import terminal

    c, root, work = env
    _on(c)
    sid = "attaching"
    termlib.put(root, {"id": sid, "backend": "plain", "cwd": str(work)})
    monkeypatch.setattr(termlib, "listing", lambda *_: [
        {"id": sid, "backend": "plain", "state": "shell", "last_output": 0},
    ])
    attached = threading.Event()
    proceed = threading.Event()
    run_sync = terminal.to_thread.run_sync

    async def pause_before_replay(function, *args, **kwargs):
        result = await run_sync(function, *args, **kwargs)
        if function == c.app.state.terminal_hub.attach:
            attached.set()
            await run_sync(proceed.wait, 15)
        return result

    monkeypatch.setattr(terminal.to_thread, "run_sync", pause_before_replay)
    token = c.get("/api/terminal/state").json()["token"]
    with c.websocket_connect(f"/ws/terminal/{sid}?token={token}"):
        try:
            assert attached.wait(10)
            refused = c.post(f"/api/terminal/sessions/{sid}/close", json={"from_limit": True})
            assert refused.status_code == 409, refused.text
            assert termlib.get(root, sid)
        finally:
            proceed.set()


def _resume_and_limit_close(root: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from backend.db import ViewStore
    from backend.server import operator_cookie

    os.environ["SHELL"] = "/bin/sh"
    work = root / "projects" / "alpha"
    work.mkdir(parents=True)
    owner = "cc-11223344"
    app = create_app(data_root=root, watch=False)
    with pytest.MonkeyPatch.context() as patch, TestClient(app, base_url="http://127.0.0.1:8123") as client:
        client.cookies.set(*operator_cookie(app))
        patch.setattr(ViewStore, "agents", lambda _self: [
            {"agent_id": owner, "tool": "claude-code", "session_ref": "capture",
             "project": "alpha", "cwd": str(work)},
        ])
        patch.setattr(termlib, "resume_command", lambda _tool, _ref: "echo resumed-fixture")
        _on(client)
        configured = client.post("/api/settings", json={"values": {
            "terminal.keep": "plain", "terminal.max_sessions": 2,
        }})
        assert configured.status_code == 200, configured.text
        previous = _open(client, agent=owner, role="chat")
        preview = client.get(f"/api/terminal/resume/{owner}").json()
        start = Barrier(2)

        def resume():
            start.wait(timeout=10)
            return client.post("/api/terminal/sessions", json={
                "kind": "resume", "actor": "operator", "agent": owner,
                "expected_cwd": preview["cwd"], "resume_revision": preview["resume_revision"],
            })

        def panel_close():
            start.wait(timeout=10)
            return client.post(f"/api/terminal/sessions/{previous['id']}/close", json={
                "actor": "operator", "from_limit": True, "confirmed": True,
            })

        with ThreadPoolExecutor(max_workers=2) as threads:
            resuming = threads.submit(resume)
            closing = threads.submit(panel_close)
            opened = resuming.result(timeout=10)
            closed = closing.result(timeout=10)
        assert opened.status_code == 201, opened.text
        assert closed.status_code == 200, closed.text
        current = opened.json()["session"]
        assert current["id"] != previous["id"] and current["agent_id"] == owner
        assert [row["id"] for row in termlib.rows(root)] == [current["id"]]


def test_resume_and_limit_panel_close_finish_without_deadlocking(tmp_path):
    import subprocess

    # A deadlock in server threads must not stall pytest's TestClient teardown.
    fixture = ("import runpy, sys; from pathlib import Path; "
               "runpy.run_path(sys.argv[1])['_resume_and_limit_close'](Path(sys.argv[2]))")
    result = subprocess.run(
        [sys.executable, "-c", fixture, str(Path(__file__).resolve()), str(tmp_path / "data")],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=35, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("point", ["preflight", "launch"])
def test_confirmed_windows_paths_compare_canonical_spelling_exactly(tmp_path, monkeypatch, point):
    import pathlib

    class WindowsFolder(pathlib.PureWindowsPath):
        def resolve(self, *, strict=False):
            return self

        def is_dir(self):
            return True

    approved = r"C:\projects\Agent"
    changed = r"C:\projects\agent"
    assert WindowsFolder(approved) == WindowsFolder(changed)

    if point == "preflight":
        monkeypatch.setattr(termlib, "Path", WindowsFolder)
        monkeypatch.setattr(termlib, "resolve_cwd", lambda *_args: WindowsFolder(changed))
        monkeypatch.setattr(termlib, "uses_tmux", lambda _settings: False)
        monkeypatch.setattr(termlib, "put", lambda _root, row: row)
        with pytest.raises(termlib.CwdChangedError):
            termlib.open_session(tmp_path, {}, kind="resume", project="alpha", cwd=changed, expected_cwd=approved)
    else:
        with monkeypatch.context() as isolated:
            isolated.setenv(termlib.CONFIRMED_CWD_ENV, approved)
            isolated.setattr(sys, "argv", ["-c", changed])
            isolated.setattr(pathlib, "Path", WindowsFolder)
            with pytest.raises(SystemExit) as result:
                exec(termlib.WINDOWS_CWD_CHECK, {})
        assert result.value.code == 1


@needs_tmux
def test_confirmed_empty_shell_preserves_its_login_profile(env, monkeypatch):
    _client, root, work = env
    alternate = root / "elsewhere"
    alternate.mkdir()
    moved = root / "profile-moved"
    profile = root / "shell-profile"
    profile.write_text(
        f"cd {shlex.quote(str(alternate))}\n"
        f"touch {shlex.quote(str(moved))}\n"
        "PS1='$ '\n", encoding="utf-8",
    )
    shell = root / "bash"
    shell.write_text(f"#!/bin/sh\nexec /bin/bash --noprofile --rcfile {shlex.quote(str(profile))} -i\n",
                     encoding="utf-8")
    shell.chmod(0o755)
    monkeypatch.setenv("SHELL", str(shell))

    def no_paste(*_args, **_kwargs):
        pytest.fail("an empty shell must leave terminal input to its profile")

    monkeypatch.setattr(termlib, "type_into", no_paste)
    approved = str(work.resolve())
    session = termlib.open_session(root, {"terminal.keep": "tmux"}, kind="shell", project="alpha",
                                   cwd=approved, expected_cwd=approved)
    deadline = time.monotonic() + 5
    while not moved.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert moved.exists()
    assert termlib.alive_tmux(root, session["id"])
    assert termlib.pane_dir(root, session) == alternate.resolve()


@unix_pty
@pytest.mark.parametrize("suffix", ["\n", "\x7f"])
def test_terminal_confirmation_refuses_a_folder_with_an_ambiguous_name(env, monkeypatch, suffix):
    from backend.db import ViewStore

    client, root, work = env
    _on(client)
    unsafe = work / f"checkout{suffix}"
    unsafe.mkdir()
    owner = "cc-11223344"
    monkeypatch.setattr(ViewStore, "agents", lambda _self: [
        {"agent_id": owner, "tool": "claude-code", "session_ref": "capture",
         "project": "alpha", "cwd": str(unsafe)},
    ])
    response = client.get(f"/api/terminal/resume/{owner}")
    assert response.status_code == 422, response.text
    assert "control character or line break" in response.json()["detail"]

    sid = "t1234abcd"
    termlib.put(root, {"id": sid, "cwd": str(unsafe), "project": "alpha", "kind": "shell",
                       "backend": "plain", "asleep": True, "agent_id": owner, "wake": ""})
    selected = _row(client, sid)
    assert selected["wake_cwd_has_controls"] is True and "wake_cwd" not in selected
    refused = client.post(f"/api/terminal/sessions/{sid}/wake", json={
        "actor": "operator", "expected_agent": owner, "wake_revision": selected["wake_revision"],
        "expected_cwd": str(unsafe.resolve()),
    })
    assert refused.status_code == 422, refused.text
    assert termlib.get(root, sid)["asleep"] is True


@needs_tmux
@unix_pty
def test_confirmed_tmux_agent_wrapper_ignores_bash_env_and_env(env, monkeypatch):
    _client, root, work = env
    elsewhere = root / "elsewhere"
    elsewhere.mkdir()
    startup = root / "bash-startup"
    sourced = root / "startup-source"
    launched = root / "launch-directory"
    startup.write_text(
        f"cd {shlex.quote(str(elsewhere))}\nprintf sourced > {shlex.quote(str(sourced))}\n",
        encoding="utf-8",
    )
    # The outer interactive shell has no startup files. Naming the shim
    # sh still exercises the child-Bash adapter used for POSIX shells.
    shell = root / "sh"
    shell.write_text("#!/bin/sh\nexec /bin/bash --norc --noprofile -i\n", encoding="utf-8")
    shell.chmod(0o755)
    monkeypatch.setenv("SHELL", str(shell))
    monkeypatch.setenv("BASH_ENV", str(startup))
    monkeypatch.setenv("ENV", str(startup))
    approved = str(work.resolve())
    # Redirection creates an empty file before pwd writes its output.
    pending = shlex.quote(str(launched.with_suffix(".tmp")))
    command = f"pwd -P > {pending} && mv {pending} {shlex.quote(str(launched))}"
    termlib.open_session(root, {"terminal.keep": "tmux"}, kind="resume", project="alpha",
                         cwd=approved, command=command, expected_cwd=approved)
    deadline = time.monotonic() + 5
    while not launched.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert launched.read_text(encoding="utf-8").strip() == approved
    assert not sourced.exists()


def test_a_shell_with_a_child_process_is_not_idle(tmp_path) -> None:
    """«Close unneeded»: a running script shows as bash in front; only «no child at all» is idle."""
    import subprocess

    if termlib.WINDOWS:
        # ConPTY cannot read the input line, even on a bare shell.
        assert termlib.shell_idle(os.getpid()) is None
        return
    # A parent that starts a
    # child and waits for it, and a process with no child at all.
    sleeper = [sys.executable, "-c", "import time; time.sleep(100)"]
    shell = subprocess.Popen([sys.executable, "-c", f"import subprocess; subprocess.run({sleeper!r})"])
    bare = subprocess.Popen(sleeper)
    try:
        deadline = time.time() + 5
        while termlib.shell_idle(shell.pid) and time.time() < deadline:
            time.sleep(0.05)
        assert termlib.shell_idle(shell.pid) is False
        assert termlib.shell_idle(bare.pid) is True
        assert termlib.shell_idle(2 ** 22 + 12345) is None
    finally:
        for p in (shell, bare):
            for k in __import__("psutil").Process(p.pid).children(recursive=True):
                k.kill()
            p.kill()
            p.wait()


@needs_tmux
def test_the_input_line_and_idle_shell_of_a_tmux_terminal(env) -> None:
    """A bare shell is idle with an empty line; typed text shows after the prompt; a running command is not idle."""
    c, root, _ = env
    _on(c)
    sid = _open(c)["id"]
    termlib.wait_for_prompt(root, sid)
    got = c.get(f"/api/terminal/sessions/{sid}/input-line").json()
    assert got["readable"] is True and got["idle_shell"] is True
    assert got["line"].rstrip().endswith("$") and got["x"] == len(got["line"].rstrip()) + 1
    assert _row(c, sid)["idle_shell"] is True

    termlib.tmux(root, "send-keys", "-t", termlib.PREFIX + sid, "-l", "echo 50%")
    deadline = time.time() + 5
    while "echo 50%" not in got["line"] and time.time() < deadline:
        time.sleep(0.05)
        got = c.get(f"/api/terminal/sessions/{sid}/input-line").json()
    assert got["line"].rstrip().endswith("$ echo 50%") and got["x"] == len(got["line"].rstrip())

    termlib.tmux(root, "send-keys", "-t", termlib.PREFIX + sid, "C-u", "sleep 100", "Enter")
    deadline = time.time() + 5
    listed = _row(c, sid)
    while (got["idle_shell"] or listed["idle_shell"]) and time.time() < deadline:
        time.sleep(0.05)
        got = c.get(f"/api/terminal/sessions/{sid}/input-line").json()
        listed = _row(c, sid)
    assert got["idle_shell"] is False
    assert listed["idle_shell"] is False


def test_the_terminal_list_scans_the_process_table_once_per_call(env, monkeypatch) -> None:
    """idle_shell must not cost one /proc scan per shell row on every poll."""
    c, root, _ = env
    rows = {f"sh{i}": {"pid": str(100 + i), "fg": "bash", "activity": time.time() - 600, "dead": False} for i in range(12)}
    for sid in rows:
        termlib.put(root, {"id": sid, "backend": "tmux", "project": "alpha", "kind": "shell"})
    monkeypatch.setattr(termlib, "tmux_panes", lambda _root: rows)
    monkeypatch.setattr(termlib, "agent_links", lambda _root, **_: {})
    scans = []

    def parents() -> set[int]:
        scans.append(1)
        return {1, 103}  # sh3's shell has a child

    monkeypatch.setattr(termlib, "_parent_pids", parents)
    monkeypatch.setattr(termlib, "shell_idle", lambda _pid: pytest.fail("listing must not read one process per row"))
    listed = {x["id"]: x for x in termlib.listing(root)}
    assert len(scans) == 1
    assert listed["sh3"]["idle_shell"] is False
    assert all(listed[f"sh{i}"]["idle_shell"] is True for i in range(12) if i != 3)

    monkeypatch.setattr(termlib, "_parent_pids", lambda: None)
    assert not any(x["idle_shell"] for x in termlib.listing(root)), "an unreadable process table makes no shell idle"


@needs_tmux
def test_a_wrapped_input_line_is_reported(env) -> None:
    c, root, _ = env
    _on(c)
    sid = _open(c)["id"]
    termlib.wait_for_prompt(root, sid)
    assert c.get(f"/api/terminal/sessions/{sid}/input-line").json()["wrapped"] is False
    termlib.tmux(root, "send-keys", "-t", termlib.PREFIX + sid, "-l", "echo " + "x" * 260 + " $ ")
    deadline = time.time() + 5
    got = c.get(f"/api/terminal/sessions/{sid}/input-line").json()
    while not got["wrapped"] and time.time() < deadline:
        time.sleep(0.05)
        got = c.get(f"/api/terminal/sessions/{sid}/input-line").json()
    assert got["wrapped"] is True


@needs_tmux
@pytest.mark.parametrize("failure", ["line", "physical", "joined"])
def test_incomplete_input_capture_never_reports_an_empty_shell(env, monkeypatch, failure):
    import subprocess

    c, root, _ = env
    _on(c)
    sid = _open(c)["id"]
    termlib.wait_for_prompt(root, sid)
    original = termlib.tmux_read

    def read(root, *args, **kwargs):
        if args[0] == "capture-pane":
            start, end = (args[args.index(flag) + 1] for flag in ("-S", "-E"))
            part = "joined" if "-J" in args else "line" if start == end else "physical"
            if part == failure:
                return subprocess.CompletedProcess(args, 1, "", "timed out")
        return original(root, *args, **kwargs)

    monkeypatch.setattr(termlib, "tmux_read", read)
    response = c.get(f"/api/terminal/sessions/{sid}/input-line")
    assert response.status_code == 503 or response.json()["readable"] is False


@pytest.mark.parametrize("count", [0, 1, 3, 4, 6, 9])
def test_excerpt_windows_match_full_parser(tmp_path, count):
    from backend import sessions
    from backend.sessions import HEADER_SUFFIX

    path = tmp_path / "chat.md"
    content = []
    for i in range(count):
        content.append(f"## Turn {i} · 2026-12-01T01:02:03\n**User**: first\ncontinued {i} Ω\n"
                       + "**Agent**: " + "x" * 20000 + "\n")
        content.append(f"## Turn {i} · 2026-12-01T01:02:03{HEADER_SUFFIX}\n**User**: ping\n")
    path.write_bytes("".join(content).replace("\n", "\r\n").encode())
    full = [t.user_summary for t in sessions.parse_turns(path) if t.user_summary]
    first, last = sessions.user_turn_edges(path, 3)
    assert [t.user_summary for t in first] == full[:3]
    assert [t.user_summary for t in last] == full[3:][-3:]


@pytest.mark.parametrize("shape", ["large-middle", "short-chat", "oversized-edge", "split-utf8", "one-byte-gap"])
def test_excerpt_edges_read_only_disjoint_ranges(tmp_path, monkeypatch, shape):
    from backend import sessions

    path = tmp_path / "chat.md"
    turn_count = {"short-chat": 5, "one-byte-gap": 6}.get(shape, 9)
    prompts = [f"Turn {i}" for i in range(turn_count)]
    answers = ["a" * 20_000 if shape == "short-chat" else "Response" for _ in prompts]
    if shape == "large-middle":
        answers[4] = "A" * 4_000_000
    elif shape == "oversized-edge":
        answers[0] = "a" * 70_000
        prompts[-1] = "последняя реплика " * 5_000
    elif shape == "split-utf8":
        heading = "## Turn 0 · 2026-12-01T01:02:03\n**User**: "
        prompts[0] = "a" * (16_383 - len(heading.encode())) + "🙂 edge"
        prompts[-1] = "конец" + "é" * 10_000

    content = "".join(
        f"## Turn {i} · 2026-12-01T01:02:03\n**User**: {prompt}\n**Agent**: {answer}\n"
        for i, (prompt, answer) in enumerate(zip(prompts, answers, strict=True))
    ).encode("utf-8")
    if shape == "one-byte-gap":
        # A one-byte read joining the windows must not prefetch the tail again.
        content += b"A" * (32_769 - len(content))
    path.write_bytes(content)

    def shown(turns):
        return [(t.at, t.user_summary.encode("utf-8")) for t in turns if t.user_summary]

    expected = shown(sessions.parse_turns(path))
    size = path.stat().st_size
    reads = []
    original_open = Path.open

    class ReadCounter:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            self.stream.__enter__()
            return self

        def __exit__(self, *args):
            return self.stream.__exit__(*args)

        def seek(self, *args):
            return self.stream.seek(*args)

        def read(self, count):
            descriptor = getattr(self.stream, "raw", self.stream)
            offset = descriptor.tell()
            data = self.stream.read(count)
            reads.append((offset, descriptor.tell()))
            return data

    def traced_open(open_path, *args, **kwargs):
        stream = original_open(open_path, *args, **kwargs)
        return ReadCounter(stream) if open_path == path and args == ("rb",) else stream

    monkeypatch.setattr(Path, "open", traced_open)
    first, last = sessions.user_turn_edges(path, 3)
    assert shown(first) == expected[:3]
    assert shown(last) == expected[3:][-3:]
    if shape == "large-middle":
        assert sum(end - start for start, end in reads) <= 2 * 16_384, reads
    nonempty = sorted((start, end) for start, end in reads if start != end)
    assert all(end <= following for (_, end), (following, _) in zip(nonempty, nonempty[1:])), reads
    assert sum(end - start for start, end in reads) <= size


def test_existing_socket_types_while_another_pty_is_starting(env, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from backend import timeauto
    from backend.routers import terminal

    client, _, _ = env
    _on(client)
    client.post("/api/settings", json={"values": {"terminal.keep": "plain"}}).raise_for_status()
    first = _open(client)
    token = client.get("/api/terminal/state").json()["token"]
    opening, release, typed = Event(), Event(), Event()
    real_open = terminal.open_pty

    def delayed(*args, **kwargs):
        opening.set()
        assert release.wait(10)
        return real_open(*args, **kwargs)

    monkeypatch.setattr(timeauto.of(client.app), "beat", lambda *args: typed.set())
    with client.websocket_connect(f"/ws/terminal/{first['id']}?token={token}") as ws:
        ws.send_json({"type": "input", "data": "x", "typed": True})
        assert typed.wait(5)
        typed.clear()
        monkeypatch.setattr(terminal, "open_pty", delayed)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(_open, client)
            try:
                assert opening.wait(5)
                ws.send_json({"type": "input", "data": "y", "typed": True})
                assert typed.wait(2), "an unrelated shell start blocked this terminal's input"
            finally:
                release.set()
            pending.result(timeout=10)


@pytest.mark.parametrize("fail", [False, True])
@pytest.mark.parametrize("finish_during_listing", [False, True])
def test_new_plain_shell_is_not_listed_as_ended_while_it_starts(env, monkeypatch, fail, finish_during_listing):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from backend.routers import terminal

    client, _, _ = env
    _on(client)
    client.post("/api/settings", json={"values": {"terminal.keep": "plain"}}).raise_for_status()
    opening, release = Event(), Event()
    real_open = terminal.open_pty

    def delayed(*args, **kwargs):
        opening.set()
        assert release.wait(10)
        if fail:
            raise OSError("no PTY")
        return real_open(*args, **kwargs)

    read_rows, sample_ptys = Event(), Event()
    hub = client.app.state.terminal_hub
    snapshot = hub._plain_snapshot

    def delayed_snapshot(*args):
        read_rows.set()
        assert sample_ptys.wait(10)
        return snapshot(*args)

    monkeypatch.setattr(terminal, "open_pty", delayed)
    with ThreadPoolExecutor(max_workers=2) as pool:
        start = pool.submit(client.post, "/api/terminal/sessions", json={"kind": "shell", "project": "alpha"})
        try:
            assert opening.wait(5)
            if finish_during_listing:
                monkeypatch.setattr(hub, "_plain_snapshot", delayed_snapshot)
            listing = pool.submit(client.get, "/api/terminal/sessions")
            if finish_during_listing:
                assert read_rows.wait(3)
                release.set()
                start.result(timeout=5)
                sample_ptys.set()
            response = listing.result(timeout=3)
            response.raise_for_status()
            assert response.json()["counts"]["ended"] == 0
            if not finish_during_listing or fail:
                assert response.json()["sessions"] == []
        finally:
            release.set()
            sample_ptys.set()
        result = start.result(timeout=5)
    # This GET starts after the POST response, so failed startup has
    # removed its row and successful startup has published a live PTY.
    # Its shell need not have taken the foreground by the first observation.
    after = client.get("/api/terminal/sessions").json()
    if fail:
        assert result.status_code == 500
        assert after["sessions"] == []
    else:
        assert result.status_code == 201
        (session,) = after["sessions"]
        assert session["id"] == result.json()["session"]["id"]
        assert session["state"] in ("shell", "working", "waiting", "running", "unknown")
    assert after["counts"]["ended"] == 0



@unix_pty
@pytest.mark.parametrize("next_observation", ["shell", "timeout", "slow_liveness", "foreign_pid", "ended"])
def test_plain_display_shows_starting_during_the_first_unresolved_foreground_read(env, monkeypatch, next_observation):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from types import SimpleNamespace

    from backend import terminal_hub

    client, root, _ = env
    _on(client)
    client.post("/api/settings", json={"values": {"terminal.keep": "plain"}}).raise_for_status()
    now = 10.0
    monkeypatch.setattr(terminal_hub, "time", SimpleNamespace(monotonic=lambda: now, time=time.time))
    sid = _open(client)["id"]
    session = client.app.state.terminal_hub.plain_session(sid)
    assert session is not None and session.alive()
    reading, release = Event(), Event()

    def slow_foreground(fd):
        assert fd == session.fd
        reading.set()
        assert release.wait(5)
        return ""

    monkeypatch.setattr(termlib, "foreground_of_fd", slow_foreground)
    with ThreadPoolExecutor(max_workers=1) as pool:
        display = pool.submit(client.get, "/api/terminal/sessions")
        try:
            assert reading.wait(5)
            assert session.alive()
        finally:
            release.set()
        payload = display.result(5).json()

    (row,) = payload["sessions"]
    assert row["id"] == sid and row["state"] == "unknown"
    assert payload["counts"]["ended"] == 0
    assert row.get("starting") is True
    assert sum(payload["counts"].values()) == 0

    if next_observation == "ended":
        session.close()
        termlib.put(root, {"id": "foreign-session", "backend": "plain", "pid": os.getpid()})
        rows = client.get("/api/terminal/sessions").json()["sessions"]
        assert {item["id"] for item in rows} == {sid, "foreign-session"}
        assert all(item["state"] == "ended" and "starting" not in item for item in rows)
        return

    if next_observation == "foreign_pid":
        stale_pid = os.getpid()
        assert stale_pid != session.pid
        termlib.update(root, sid, {"pid": stale_pid})
        (current,) = client.get("/api/terminal/sessions").json()["sessions"]
        assert current["state"] == "unknown" and "starting" not in current
        return

    if next_observation == "slow_liveness":
        now += terminal_hub.PLAIN_DISPLAY_STARTING_S - 0.01
        (current,) = client.get("/api/terminal/sessions").json()["sessions"]
        assert current["starting"] is True
        alive = session.alive

        def delayed_alive():
            nonlocal now
            now += 1
            return alive()

        monkeypatch.setattr(session, "alive", delayed_alive)
        (current,) = client.get("/api/terminal/sessions").json()["sessions"]
        assert current["state"] == "unknown" and "starting" not in current
        return

    observed = "sh" if next_observation == "shell" else ""
    monkeypatch.setattr(termlib, "foreground_of_fd", lambda fd: observed)
    now += (terminal_hub.PLAIN_POLL_CACHE_S if observed else terminal_hub.PLAIN_DISPLAY_STARTING_S) + 1
    (current,) = client.get("/api/terminal/sessions").json()["sessions"]
    assert current["state"] == ("shell" if observed else "unknown")
    assert "starting" not in current
    if observed:
        # A later failed observation is no longer the first observation.
        observed = ""
        now += terminal_hub.PLAIN_POLL_CACHE_S + 0.01
        (current,) = client.get("/api/terminal/sessions?project=alpha").json()["sessions"]
        assert current["state"] == "unknown" and "starting" not in current


@unix_pty
def test_plain_starting_label_is_only_for_display(env, monkeypatch):
    from backend import msgdeliver, msgledger

    client, root, _ = env
    _on(client)
    client.post("/api/settings", json={"values": {"terminal.keep": "plain"}}).raise_for_status()
    sid = _open(client)["id"]
    hub = client.app.state.terminal_hub
    agent = "cc-aaaa1111"
    termlib.put(root, {"id": sid, "agent_id": agent})
    monkeypatch.setattr(termlib, "foreground_of_fd", lambda _fd: "")
    route = "/api/terminal/sessions"
    (display,) = client.get(route).json()["sessions"]
    assert display["state"] == "unknown" and display["starting"] is True
    (fresh,) = client.get(route + "?fresh=true").json()["sessions"]
    assert fresh["state"] == "unknown" and "starting" not in fresh
    assert "starting" not in hub.listed(root, sid)

    close_candidates = hub.close_candidates

    def inspect_close(data_root, rows):
        (row,) = rows
        assert row["state"] == "unknown" and "starting" not in row
        return close_candidates(data_root, rows)

    monkeypatch.setattr(hub, "close_candidates", inspect_close)
    assert client.post(f"{route}/{sid}/close", json={"from_limit": True}).status_code == 409
    (candidate,) = client.get("/api/terminal/limit").json()["sessions"]
    assert candidate["foreground_known"] is False

    # A lost tmux tab for this agent must stay off Restore while its plain
    # tab is live, even though its foreground cannot be read.
    termlib.put(root, {"id": "previous-tab", "agent_id": agent, "backend": "tmux", "server": "old"})
    monkeypatch.setattr(termlib, "tmux_panes", lambda _root: {})
    monkeypatch.setattr(termlib, "tmux_server_pid", lambda _root: "new")
    lost = termlib.lost

    def inspect_restore(rows, pid):
        (row,) = (row for row in rows if row["id"] == sid)
        assert row["state"] == "unknown" and "starting" not in row
        assert [tab["id"] for tab in lost(rows, pid)] == ["previous-tab"]
        return lost(rows, pid)

    monkeypatch.setattr(termlib, "lost", inspect_restore)
    assert client.get("/api/terminal/restore").json()["sessions"] == []

    # The display hint neither records an agent-startup prompt nor makes a
    # plain PTY eligible for message delivery through tmux.
    monkeypatch.setattr(termlib, "tmux_path", lambda: "tmux")
    monkeypatch.setattr(msgdeliver, "chat_meta", lambda *_: {"terminal": sid, "tool": "claude-code"})
    monkeypatch.setattr(msgdeliver, "_pane", lambda *_: pytest.fail("message delivery inspected an unverified pane"))
    message = msgledger.add(root, project="alpha", from_agent="operator", to_agent=agent, text="A fixture message")
    assert msgdeliver.try_delivery(root, message["id"]) == (False, msgdeliver.WHY_NO_TERMINAL)
    assert not msgledger.find(root, message["id"])["delivered_via"]


def test_opening_a_view_invalidates_a_warm_terminal_display_response(env, monkeypatch):
    from threading import Event

    client, _, _ = env
    _on(client)
    client.post("/api/settings", json={"values": {"terminal.keep": "plain"}}).raise_for_status()
    sid = _open(client)["id"]
    token = client.get("/api/terminal/state").json()["token"]
    hub = client.app.state.terminal_hub
    attached = Event()
    note_opened = hub.note_opened

    def note(*args):
        note_opened(*args)
        attached.set()

    monkeypatch.setattr(hub, "note_opened", note)
    route = "/api/terminal/sessions"
    assert client.get(route).json()["sessions"][0].get("last_opened") is None
    with client.websocket_connect(f"/ws/terminal/{sid}?token={token}"):
        assert attached.wait(3)
        expected = client.get(route + "?project=alpha").json()["sessions"][0]["last_opened"]
        assert client.get(route).json()["sessions"][0]["last_opened"] == expected


@pytest.mark.parametrize("backend", ["tmux", "plain"])
def test_terminal_action_read_bypasses_the_warm_display(env, monkeypatch, backend):
    from types import SimpleNamespace

    from backend import terminal_hub
    from backend.routers import terminal

    client, root, _ = env
    _on(client)
    sid = termlib.new_id()
    termlib.put(root, {"id": sid, "kind": "shell", "project": "alpha", "backend": backend})
    pane = {"fg": "sleep", "activity": 0.0, "dead": False, "pid": 0}
    clock = SimpleNamespace(monotonic=lambda: 100.0)
    monkeypatch.setattr(terminal, "time", clock)
    monkeypatch.setattr(terminal_hub, "time", clock)
    monkeypatch.setattr(termlib, "tmux_panes", lambda *_: {sid: dict(pane)})
    hub = client.app.state.terminal_hub
    monkeypatch.setattr(hub, "_plain_snapshot", lambda *_: ({sid: dict(pane)}, set()))
    route = "/api/terminal/sessions"

    assert client.get(route).json()["sessions"][0]["program"] == "sleep"
    pane["fg"] = "cat"
    assert client.get(route).json()["sessions"][0]["program"] == "sleep"
    fresh = client.get(route, params={"fresh": True})
    assert fresh.headers["cache-control"] == "no-store"
    assert fresh.json()["sessions"][0]["program"] == "cat"
    assert client.get(route).json()["sessions"][0]["program"] == "sleep"


def test_close_rechecks_the_expected_terminal_state_instead_of_using_the_display(env, monkeypatch):
    from types import SimpleNamespace

    from backend.routers import terminal

    client, root, _ = env
    _on(client)
    sid = termlib.new_id()
    termlib.put(root, {"id": sid, "kind": "shell", "project": "alpha", "backend": "tmux"})
    pane = {"fg": "sleep", "activity": 0.0, "dead": False, "pid": 0}
    monkeypatch.setattr(terminal, "time", SimpleNamespace(monotonic=lambda: 100.0))
    monkeypatch.setattr(termlib, "tmux_panes", lambda *_: {sid: dict(pane)})
    monkeypatch.setattr(termlib, "close", lambda data_root, terminal_id: termlib.forget(data_root, terminal_id))
    route = "/api/terminal/sessions"
    displayed = client.get(route).json()["sessions"][0]
    expected = {field: displayed[field] for field in ("state", "program", "agent_id", "idle_shell")}
    pane["fg"] = "cat"
    closed = client.post(f"{route}/{sid}/close", json={"expected": expected})
    assert closed.status_code == 409, closed.text
    assert termlib.get(root, sid) is not None

    expected["program"] = "cat"
    closed = client.post(f"{route}/{sid}/close", json={"expected": expected})
    assert closed.status_code == 200, closed.text
    assert termlib.get(root, sid) is None


@needs_tmux
@pytest.mark.parametrize("case", ["unobservable", "dead", "gone"])
def test_guarded_close_requires_evidence_a_tmux_tab_ended(env, monkeypatch, case):
    from subprocess import CompletedProcess

    client, root, _ = env
    _on(client)
    sid = _open(client)["id"]
    target = termlib.PREFIX + sid
    if case == "unobservable":
        read = termlib.tmux_read

        def missing_snapshot(data_root, *args, **options):
            if args[0] == "list-panes":
                return CompletedProcess(args, 1, "", "injected read timeout")
            return read(data_root, *args, **options)

        monkeypatch.setattr(termlib, "tmux_read", missing_snapshot)
    elif case == "dead":
        termlib.tmux(root, "set-option", "-w", "-t", target, "remain-on-exit", "on").check_returncode()
        termlib.tmux(root, "respawn-pane", "-k", "-t", target, "/bin/sh", "-c", "exit 7").check_returncode()
        deadline = time.monotonic() + 4
        while not termlib.tmux_panes(root)[sid]["dead"] and time.monotonic() < deadline:
            time.sleep(0.05)
    else:
        termlib.tmux(root, "kill-session", "-t", target).check_returncode()

    route = "/api/terminal/sessions"
    row, = client.get(route, params={"fresh": True}).json()["sessions"]
    assert row["state"] == "ended"
    expected = {field: row[field] for field in ("state", "program", "agent_id", "idle_shell")}
    if case == "unobservable":
        assert termlib.alive_tmux(root, sid)
        refused = client.post(f"{route}/{sid}/close", json={"from_limit": True})
        assert refused.status_code == 409, refused.text

    closed = client.post(f"{route}/{sid}/close", json={"expected": expected})
    if case == "unobservable":
        assert closed.status_code == 409 and termlib.alive_tmux(root, sid), closed.text
        # The separate, explicit manual close still works.
        assert client.post(f"{route}/{sid}/close").status_code == 200
    else:
        assert closed.status_code == 200, closed.text
    assert termlib.get(root, sid) is None


@needs_tmux
def test_restore_batch_restores_two_unlinked_services(env):
    c, root, _work = env
    _on(c)
    tabs = [_open(c, command="sleep 30", label=f"service {i}", role="server") for i in range(2)]
    termlib.tmux(root, "kill-server")
    expected = {tab["id"] for tab in tabs}
    assert {row["id"] for row in c.get("/api/terminal/restore").json()["sessions"]} == expected
    result = c.post("/api/terminal/restore", json={}).json()
    assert result["restored"] == 2, result
    assert all(termlib.alive_tmux(root, tab["id"]) for tab in tabs)


@needs_tmux
def test_restore_queues_a_parallel_request_with_different_tabs(env, monkeypatch):
    from backend.routers import terminal
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    c, root, _work = env
    _on(c)
    left = _open(c, command="sleep 30", label="left", role="server")
    right = _open(c, command="sleep 30", label="right", role="server")
    termlib.tmux(root, "kill-server")
    entered, release, joined = Event(), Event(), Event()
    wake = termlib.wake

    def waiting_wake(*args, **kwargs):
        if args[2] == left["id"]:
            entered.set()
            assert release.wait(10)
        return wake(*args, **kwargs)

    monkeypatch.setattr(termlib, "wake", waiting_wake)
    import threading
    from types import SimpleNamespace

    def tracked_event():
        event = Event()
        wait = event.wait
        def observe_wait():
            joined.set()
            return wait()
        event.wait = observe_wait
        return event

    monkeypatch.setattr(terminal, "threading", SimpleNamespace(Event=tracked_event, Lock=threading.Lock))

    with ThreadPoolExecutor(2) as pool:
        lead = pool.submit(c.post, "/api/terminal/restore", json={"ids": [left["id"]]})
        try:
            assert entered.wait(10)
            follow = pool.submit(c.post, "/api/terminal/restore", json={"ids": [right["id"]]})
            assert joined.wait(5)
        finally:
            release.set()
        first, second = lead.result(10).json(), follow.result(10).json()
    assert [r["id"] for r in first["results"]] == [left["id"]]
    assert [r["id"] for r in second["results"]] == [right["id"]], second


@needs_tmux
def test_codex_resume_reuses_tmux_while_foreground_is_still_starting(env, monkeypatch):
    from backend.db import ViewStore

    c, root, work = env
    _on(c)
    aid = "codex-1234abcd"
    agent = {"agent_id": aid, "session_ref": "01972459-401c-7167-960b-79e1aabbccdd",
             "tool": "codex", "cwd": str(work), "project": "alpha"}
    monkeypatch.setattr(ViewStore, "agents", lambda _store: [agent])
    monkeypatch.setattr(termlib, "resume_command", lambda *_args: "sleep 3")
    monkeypatch.setattr(termlib, "type_into", lambda *_args, **_kwargs: True)

    request = {"kind": "resume", "agent": aid}
    first = c.post("/api/terminal/sessions", json=request)
    assert first.status_code == 201, first.text
    sid = first.json()["session"]["id"]
    assert termlib.tmux_panes(root)[sid]["fg"] in termlib.SHELLS
    second = c.post("/api/terminal/sessions", json=request).json()
    assert second["existing"] and second["session"]["id"] == sid
    assert len(termlib.rows(root)) == 1

    panes = termlib.tmux_panes

    def unknown_foreground(data_root):
        snapshot = panes(data_root)
        snapshot[sid]["fg"] = ""
        return snapshot

    with monkeypatch.context() as patch:
        patch.setattr(termlib, "tmux_panes", unknown_foreground)
        pending = c.post("/api/terminal/sessions", json=request).json()
        assert pending["existing"] and pending["session"]["id"] == sid
        assert pending["session"]["state"] == "unknown"

    launched = []

    def resume_again(*args):
        launched.append(args)
        return "restored", ""

    monkeypatch.setattr(termlib, "resume_in_window", resume_again)
    via_tab = c.post(f"/api/terminal/sessions/{sid}/resume-agent", json={"agent": aid})
    assert via_tab.status_code == 409 and not launched, via_tab.text

    hub = c.app.state.terminal_hub
    with hub.lock:
        hub._starting_tmux_codex[root][sid] = 0
    after = c.post("/api/terminal/sessions", json=request).json()
    assert not after["existing"] and after["session"]["id"] != sid


@needs_tmux
def test_resume_remembered_agent_starts_in_same_tab_and_rechecks_ownership(env, monkeypatch):
    from backend.db import ViewStore

    client, root, work = env
    _on(client)
    tab = _open(client)
    aid = "cc-aabb1234"
    sid = tab["id"]
    termlib.put(root, {"id": sid, "agent_id": aid})
    agent = {"agent_id": aid, "tool": "claude-code", "session_ref": "remembered"}
    monkeypatch.setattr(ViewStore, "agents", lambda _: [agent])
    script = work / "agent.py"
    script.write_text(f"import time\nprint({_RESTORE_COMPOSER!r}, end='', flush=True)\ntime.sleep(60)\n")
    monkeypatch.setattr(termlib, "resume_command", lambda *_: shlex.join([sys.executable, str(script)]))
    url = f"/api/terminal/sessions/{sid}/resume-agent"
    assert client.post(url, json={"agent": "cc-other"}).status_code == 409
    response = client.post(url, json={"agent": aid})
    assert response.is_success, response.text
    assert response.json()["status"] == "restored"
    assert "❯" in _screen(root, sid)
    assert client.post(url, json={"agent": aid}).status_code == 409
    termlib.tmux(root, "kill-pane", "-t", termlib.PREFIX + sid)
    assert _row(client, sid)["state"] == "shell"
    with monkeypatch.context() as disk:
        # The agent runs already: the answer must not send the operator to start another.
        _busy_when(disk, "put", lambda row: row == {"id": sid, "agent_id": aid})
        response = client.post(url, json={"agent": aid})
    assert response.status_code == 503 and "was started" in response.json()["detail"], response.text
    assert "❯" in _screen(root, sid)
    assert client.post(url, json={"agent": aid}).status_code == 409
    for switch in (False, True):
        if switch:
            termlib.tmux(root, "last-window", "-t", termlib.PREFIX + sid)
            assert _row(client, sid)["state"] == "shell"
        response = client.post("/api/terminal/sessions", json={"kind": "resume", "agent": aid})
        assert response.json().get("existing") and response.json()["session"]["id"] == sid, response.text
        assert "❯" in _screen(root, sid)
    assert len(termlib.rows(root)) == 1
    termlib.tmux(root, "kill-session", "-t", termlib.PREFIX + sid)
    response = client.post(url, json={"agent": aid})
    assert response.is_success, response.text
    assert response.json()["status"] == "restored"
    assert "❯" in _screen(root, sid)


@needs_tmux
@pytest.mark.parametrize("owner_changes", (False, True), ids=("same-owner", "changed-owner"))
def test_resume_tab_waits_for_a_starting_shell_and_launches_once(env, monkeypatch, owner_changes):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from backend.db import ViewStore

    client, root, work = env
    _on(client)
    aid = "cc-aabb1234"
    ready, release = work / "launcher-ready", work / "start-shell"
    launcher = work / "shell-launcher"
    entry = work / "launcher.py"
    entry.write_text(
        "import os, time\nfrom pathlib import Path\n"
        f"Path({str(ready)!r}).touch()\n"
        f"while not Path({str(release)!r}).exists(): time.sleep(0.01)\n"
        "os.execv('/bin/sh', ['sh', '-l'])\n",
        encoding="utf-8",
    )
    launcher.write_text(f"#!/bin/sh\nexec {shlex.join([sys.executable, str(entry)])}\n", encoding="utf-8")
    launcher.chmod(0o700)
    monkeypatch.setenv("SHELL", str(launcher))
    agent = {"agent_id": aid, "tool": "claude-code", "session_ref": "remembered", "cwd": str(work)}
    monkeypatch.setattr(ViewStore, "agents", lambda _: [agent])
    script = work / "agent.py"
    script.write_text(f"import time\nprint({_RESTORE_COMPOSER!r}, end='', flush=True)\ntime.sleep(60)\n", encoding="utf-8")
    monkeypatch.setattr(termlib, "resume_command", lambda *_: shlex.join([sys.executable, str(script)]))
    sid = _open(client, agent=aid)["id"]
    url = f"/api/terminal/sessions/{sid}/resume-agent"

    observed = Event()
    panes = termlib.tmux_panes
    samples = []

    def observe(data_root):
        snapshot = panes(data_root)
        if pane := snapshot.get(sid):
            samples.append(pane["fg"])
            if not pane["dead"] and termlib.state_of(pane["fg"], 0, 0, None, False) not in ("shell", "unknown"):
                observed.set()
        return snapshot

    try:
        deadline = time.monotonic() + 5
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready.exists()
        monkeypatch.setattr(termlib, "tmux_panes", observe)
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(client.post, url, json={"agent": aid})
            try:
                assert observed.wait(5), samples
                if owner_changes:
                    termlib.put(root, {"id": sid, "agent_id": "cc-aabb5678"})
                else:
                    second = pool.submit(client.post, url, json={"agent": aid})
            finally:
                release.touch()
            reply = first.result(10)
            if owner_changes:
                assert reply.status_code == 409, reply.text
                assert "remembered by this tab changed" in reply.json()["detail"]
            else:
                assert reply.status_code == 200, reply.text
                assert reply.json()["status"] == "restored"
                assert second.result(10).status_code == 409
    finally:
        release.touch()

    target = termlib.PREFIX + sid
    windows = termlib.tmux_read(root, "list-windows", "-t", target, "-F", "#{window_id}").stdout.splitlines()
    assert len(windows) == (1 if owner_changes else 2)


def _resume_tab_with_scripted_panes(env, monkeypatch, programs):
    """A remembered tab with a real shell; the listing reads the front program from ``programs``, then the real one."""
    from backend.db import ViewStore

    client, root, work = env
    _on(client)
    aid = "cc-aabb1234"
    agent = {"agent_id": aid, "tool": "claude-code", "session_ref": "remembered", "cwd": str(work)}
    monkeypatch.setattr(ViewStore, "agents", lambda _: [agent])
    script = work / "agent.py"
    script.write_text(f"import time\nprint({_RESTORE_COMPOSER!r}, end='', flush=True)\ntime.sleep(60)\n", encoding="utf-8")
    monkeypatch.setattr(termlib, "resume_command", lambda *_: shlex.join([sys.executable, str(script)]))
    sid = _open(client, agent=aid)["id"]
    termlib.wait_for_prompt(root, sid)
    panes, wait = termlib.tmux_panes, termlib.wait_for_tmux_shell
    shown, waits = iter(programs), []

    def scripted(data_root):
        snapshot = panes(data_root)
        if sid in snapshot and (program := next(shown, None)) is not None:
            snapshot[sid] = {**snapshot[sid], "fg": program}
        return snapshot

    def counted(data_root, tab, timeout=termlib.SHELL_PROMPT_TIMEOUT_S):
        waits.append(timeout)
        return wait(data_root, tab, timeout)

    monkeypatch.setattr(termlib, "tmux_panes", scripted)
    monkeypatch.setattr(termlib, "wait_for_tmux_shell", counted)
    return client, root, sid, aid, waits


@needs_tmux
def test_resume_tab_waits_again_when_the_login_shell_is_still_running_its_profile(env, monkeypatch):
    # The starting program, then the shell (seen by the wait), then a program of the login profile.
    client, root, sid, aid, waits = _resume_tab_with_scripted_panes(env, monkeypatch, ["python3", "id", "locale"])

    reply = client.post(f"/api/terminal/sessions/{sid}/resume-agent", json={"agent": aid})

    assert reply.status_code == 200, reply.text
    assert reply.json()["status"] == "restored"
    assert len(waits) == 3
    assert termlib.SHELL_PROMPT_TIMEOUT_S >= waits[0] > waits[1] > waits[2] > 0  # one limit for all of them


@needs_tmux
def test_resume_tab_refuses_a_program_that_stays_in_front_within_the_same_limit(env, monkeypatch):
    monkeypatch.setattr(termlib, "SHELL_PROMPT_TIMEOUT_S", 0.6)
    client, root, sid, aid, waits = _resume_tab_with_scripted_panes(env, monkeypatch, ["vim"] * 10_000)
    started = time.monotonic()

    reply = client.post(f"/api/terminal/sessions/{sid}/resume-agent", json={"agent": aid})

    assert reply.status_code == 409, reply.text
    assert "already a program running in this tab" in reply.json()["detail"]
    assert time.monotonic() - started < 3
    assert waits and all(0 < limit <= 0.6 for limit in waits)
    target = termlib.PREFIX + sid
    assert len(termlib.tmux_read(root, "list-windows", "-t", target, "-F", "#{window_id}").stdout.splitlines()) == 1


@needs_tmux
@pytest.mark.parametrize("foreground", ("", "/", None), ids=("empty", "no-basename", "missing-pane"))
def test_resume_tab_requires_observed_shell_before_launch(env, monkeypatch, foreground):
    from backend.db import ViewStore

    client, root, work = env
    _on(client)
    sid = _open(client, command="sleep 60")["id"]
    aid = "cc-aabb1234"
    termlib.put(root, {"id": sid, "agent_id": aid})
    agent = {"agent_id": aid, "session_ref": "remembered", "tool": "claude-code", "cwd": str(work)}
    monkeypatch.setattr(ViewStore, "agents", lambda _: [agent])
    monkeypatch.setattr(termlib, "resume_command", lambda *_: "sleep 30")
    panes = termlib.tmux_panes
    launches = []

    def observe(data_root):
        snapshot = panes(data_root)
        if foreground is None:
            snapshot.pop(sid)
        else:
            snapshot[sid]["fg"] = foreground
        return snapshot

    def launch(_root, row, *_args):
        launches.append(row["id"])
        return "restored", ""

    monkeypatch.setattr(termlib, "tmux_panes", observe)
    monkeypatch.setattr(termlib, "resume_in_window", launch)

    row = _row(client, sid)
    result = client.post(f"/api/terminal/sessions/{sid}/resume-agent", json={"agent": aid})
    assert result.status_code == 409, result.text
    assert not launches
    assert row["state"] != "shell" and not row["idle_shell"]
    assert termlib.alive_tmux(root, sid)


@needs_tmux
@pytest.mark.parametrize("foreground", ("", "/", None), ids=("empty", "no-basename", "missing-pane"))
def test_ordinary_resume_requires_known_foreground_before_reuse_or_launch(env, monkeypatch, foreground):
    from backend.db import ViewStore

    client, root, work = env
    _on(client)
    sid = _open(client, command="sleep 60")["id"]
    aid = "codex-aabb1234"
    termlib.put(root, {"id": sid, "agent_id": aid})
    agent = {"agent_id": aid, "session_ref": "01972459-401c-7167-960b-79e1aabbccdd", "tool": "codex", "cwd": str(work)}
    monkeypatch.setattr(ViewStore, "agents", lambda _: [agent])
    monkeypatch.setattr(termlib, "resume_command", lambda *_: "sleep 30")
    panes = termlib.tmux_panes

    def observe(data_root):
        snapshot = panes(data_root)
        if foreground is None:
            snapshot.pop(sid, None)
        elif sid in snapshot:
            snapshot[sid]["fg"] = foreground
        return snapshot

    monkeypatch.setattr(termlib, "tmux_panes", observe)

    result = client.post("/api/terminal/sessions", json={"kind": "resume", "agent": aid})
    assert result.status_code == 409, result.text
    assert [row["id"] for row in termlib.rows(root)] == [sid]
    assert termlib.alive_tmux(root, sid)


@needs_tmux
def test_resume_tab_preserves_foreign_process_and_refuses_owner_running_elsewhere(env):
    client, root, _ = env
    _on(client)
    aid = "cc-aabb2222"
    stopped = _open(client)
    busy = _open(client, command="sleep 60")
    for tab in (stopped, busy):
        termlib.put(root, {"id": tab["id"], "agent_id": aid})
    deadline = time.monotonic() + 5
    while termlib.tmux_panes(root)[busy["id"]]["fg"] != "sleep" and time.monotonic() < deadline:
        time.sleep(0.05)
    assert termlib.tmux_panes(root)[busy["id"]]["fg"] == "sleep"
    for tab in (stopped, busy):
        response = client.post(f"/api/terminal/sessions/{tab['id']}/resume-agent", json={"agent": aid})
        assert response.status_code == 409, response.text
    assert termlib.tmux_panes(root)[busy["id"]]["fg"] == "sleep"


@needs_tmux
@pytest.mark.parametrize("observation", ("missing", "shell", "exit"))
def test_restore_uses_proof_of_exit_after_verifying_the_agent(env, monkeypatch, observation):
    client, root, work = env
    _on(client)
    sid = "restore-foreground"
    target = termlib.PREFIX + sid
    script = work / "restore_agent.py"
    script.write_text(f"import time\nprint({_RESTORE_COMPOSER!r}, end='', flush=True)\ntime.sleep(60)\n", encoding="utf-8")
    command = shlex.join([sys.executable, str(script)])
    termlib.put(root, {"id": sid, "kind": "resume", "role": "chat", "backend": "tmux",
                       "project": "alpha", "cwd": str(work), "command": command,
                       "wake": command, "agent_id": "cc-aabbccdd", "server": "previous-server"})
    wake = termlib.wake
    panes = termlib.tmux_panes
    report_pending = False
    sampled = []

    def verify_then_observe(*args, **kwargs):
        nonlocal report_pending
        woken = wake(*args, **kwargs)
        assert woken["restore_status"] == "restored", woken
        pane = panes(root)[sid]
        assert not pane["dead"] and pane["fg"] not in termlib.SHELLS
        if observation == "exit":
            termlib.tmux(root, "kill-session", "-t", target).check_returncode()
        report_pending = True
        return woken

    def observe(data_root):
        nonlocal report_pending
        snapshot = panes(data_root)
        if report_pending:
            report_pending = False
            sampled.append(observation)
            if observation == "missing":
                snapshot.pop(sid)
            elif observation == "shell":
                snapshot[sid] = {**snapshot[sid], "fg": "sh"}
        return snapshot

    monkeypatch.setattr(termlib, "wake", verify_then_observe)
    monkeypatch.setattr(termlib, "tmux_panes", observe)
    response = client.post("/api/terminal/restore", json={"ids": [sid]})
    assert response.status_code == 200, response.text
    assert sampled == [observation]
    result = response.json()
    if observation == "exit":
        assert result["restored"] == 0 and "stopped before restore completed" in response.text
        assert not termlib.alive_tmux(root, sid)
        assert termlib.get(root, sid)["server"] == "previous-server"
    else:
        running = termlib.alive_tmux(root, sid)
        assert result["restored"] == 1 and running, (result, running)
        assert "❯" in _screen(root, sid)
        windows = termlib.tmux_read(root, "list-windows", "-t", target, "-F", "#{window_id}").stdout.splitlines()
        assert len(windows) == 1


@unix_pty
def test_plain_session_starts_with_a_controlling_tty_without_pty_fork(monkeypatch):
    import pty
    import select
    import sys
    from backend.terminal_pty import PtySession

    def refuse_fork():
        pytest.fail("pty.fork runs Python in a copy of the threaded server")

    monkeypatch.setattr(pty, "fork", refuse_fork)
    probe = "import os; print(os.tcgetpgrp(0) == os.getpid(), os.get_terminal_size(0).columns)"
    session = PtySession("tty-probe", [sys.executable, "-c", probe], "/", 93, 24, {})
    try:
        assert select.select([session.fd], [], [], 5)[0]
        assert session.read_chunk().strip() == b"True 93"
    finally:
        session.close()


@unix_pty
def test_terminal_attach_uses_dedicated_capacity_limiter(env, monkeypatch) -> None:
    """WS reconnect hub.attach runs under its own CapacityLimiter(MAX_TERMINAL_VIEWS),
    distinct from write_workers and separate from the default HTTP threadpool limiter."""
    from anyio import CapacityLimiter
    from backend.routers import terminal

    c, root, work = env
    _on(c)
    sid = "limtest1"
    termlib.put(root, {"id": sid, "backend": "plain", "cwd": str(work)})
    monkeypatch.setattr(termlib, "listing", lambda *_: [
        {"id": sid, "backend": "plain", "state": "shell", "last_output": 0},
    ])
    seen: list[tuple[str, object]] = []
    real_run_sync = terminal.to_thread.run_sync

    async def spy_run_sync(func, *args, **kwargs):
        if func == c.app.state.terminal_hub.attach:
            seen.append(("attach", kwargs.get("limiter")))
        elif getattr(func, "__name__", "") == "write":
            seen.append(("write", kwargs.get("limiter")))
        return await real_run_sync(func, *args, **kwargs)

    monkeypatch.setattr(terminal.to_thread, "run_sync", spy_run_sync)
    token = c.get("/api/terminal/state").json()["token"]
    with c.websocket_connect(f"/ws/terminal/{sid}?token={token}") as ws:
        ws.send_json({"type": "input", "data": "\r", "typed": True})
        ws.receive_bytes()

    attach_lims = [lim for kind, lim in seen if kind == "attach"]
    write_lims = [lim for kind, lim in seen if kind == "write"]
    assert len(attach_lims) == 1 and isinstance(attach_lims[0], CapacityLimiter)
    assert attach_lims[0].total_tokens == terminal.MAX_TERMINAL_VIEWS
    assert len(write_lims) >= 1 and isinstance(write_lims[0], CapacityLimiter)
    assert attach_lims[0] is not write_lims[0]


from backend.routers.terminal import PLAIN_POLL_CACHE_S as _POLL_CACHE_S  # noqa: E402


class _BoundOutsideTheRegistry:
    """A terminal whose agent is bound the way a chat's hook or Codex's
    process proof binds it: nothing of the registry changes, so no part of
    the list's cache key does. A read looks at the binding first and can
    then be held (tmux and the processes taking their time)."""

    def __init__(self, c, root: Path, work: Path, monkeypatch) -> None:
        import threading

        _on(c)
        self.c, self.sid, self.agent = c, "tbind001", ""
        self.reads: list[str] = []                    # what each read saw, in the order they began
        self.hold: dict[int, threading.Event] = {}    # read number -> released when set
        termlib.put(root, {"id": self.sid, "backend": "plain", "kind": "shell", "project": "alpha", "cwd": str(work)})
        monkeypatch.setattr(c.app.state.terminal_hub, "listing", self._listing)

    def _listing(self, data_root, *_a, **_kw):
        seen = self.agent
        self.reads.append(seen)
        number = len(self.reads)
        held = self.hold.get(number)
        if held is not None:
            assert held.wait(30), "the held read was never released"
        return [{"id": self.sid, "backend": "plain", "state": "working" if seen else "shell", "agent_id": seen}]

    def poll(self) -> str:
        return self.c.get("/api/terminal/sessions").json()["sessions"][0]["agent_id"]

    def poll_held(self) -> tuple[tuple, dict]:
        """Start a poll whose read is held; returns when the read has begun."""
        import threading

        number, answer = len(self.reads) + 1, {}
        self.hold[number] = threading.Event()
        thread = threading.Thread(target=lambda: answer.update(agent=self.poll()))
        thread.start()
        deadline = time.monotonic() + 30
        while len(self.reads) < number:
            assert time.monotonic() < deadline, "the held read never began"
            time.sleep(0.005)
        return (thread, self.hold[number]), answer


class _TickingRarely:
    """The router's clock as Windows has it at its worst: it stands still
    until the test moves it, so reads begun and ended within one tick get
    equal times. Everything else of ``time`` is the real module."""

    def __init__(self) -> None:
        self.now = time.monotonic()

    def monotonic(self) -> float:
        return self.now

    def __getattr__(self, name: str):
        return getattr(time, name)


@pytest.mark.parametrize("clock", ("the system's", "one tick for it all"))
def test_terminal_sessions_poll_begun_after_a_binding_is_not_answered_by_a_read_begun_before_it(env, monkeypatch, clock) -> None:
    """A slow read is running; an agent takes the tab outside the registry;
    a poll that begins after that reads for itself and shows the agent.

    The promise is the route's: past its 0.25 s cache every request calls
    hub.listing itself. How fresh that read's sources are is as on master
    and not tested here (the listing is replaced): termlib keeps the agent
    links for up to 3 s, longer while they are being refreshed."""
    from backend.routers import terminal as router

    tab = _BoundOutsideTheRegistry(*env, monkeypatch)
    assert tab.poll() == ""                           # the page's earlier poll; cached
    if clock == "the system's":
        time.sleep(_POLL_CACHE_S + 0.1)
    else:
        # The order of the reads must not come from the clock: on Windows two reads within
        # one tick (~16 ms) have equal times, and the older one took the cache (train 80).
        ticking = _TickingRarely()
        monkeypatch.setattr(router, "time", ticking)
        ticking.now += _POLL_CACHE_S + 0.1            # the cache is over; from here the clock stands still
    (thread, release), early = tab.poll_held()        # a poll begins a read, which is held
    tab.agent = "codex-0000beef"                      # the agent takes the tab
    try:
        assert tab.poll() == "codex-0000beef"         # begun after the binding
    finally:
        release.set()
        thread.join(30)
    assert early == {"agent": ""} and tab.reads == ["", "", "codex-0000beef"]
    assert tab.poll() == "codex-0000beef"             # the early read, ending last, did not put its answer in the cache


def test_terminal_sessions_never_returns_empty_agent_after_binding_under_random_interleavings(env, monkeypatch) -> None:
    """Property test: under random interleavings of agent bindings (registry
    mutations and hub lifecycle changes) and concurrent GET /api/terminal/sessions
    polls across threads, no GET started after a session is bound ever returns
    an empty agent_id for that session."""
    import random
    import threading

    c, root, work = env
    _on(c)
    hub = c.app.state.terminal_hub
    rng = random.Random(20261214)

    sid = "tprop001"
    termlib.put(root, {"id": sid, "backend": "plain", "kind": "shell", "project": "alpha", "cwd": str(work), "agent_id": ""})

    def fast_listing(data_root, *_a, **_kw):
        time.sleep(rng.uniform(0.0005, 0.003))
        rows = termlib.rows(data_root)
        return [
            {
                "id": r["id"],
                "backend": r.get("backend", "plain"),
                "state": "working" if r.get("agent_id") else "shell",
                "agent_id": r.get("agent_id") or "",
            }
            for r in rows
        ]

    monkeypatch.setattr(hub, "listing", fast_listing)

    # Warm initial unbound cache.
    assert c.get("/api/terminal/sessions").json()["sessions"][0]["agent_id"] == ""

    bound_event_lock = threading.Lock()
    bound_since: list[tuple[int, str]] = []  # (generation_seq, expected_agent)
    stop = threading.Event()
    violations: list[str] = []
    polls_after_bind = {"count": 0}

    def reader(worker_idx: int) -> None:
        local_rng = random.Random(9000 + worker_idx)
        while not stop.is_set():
            with bound_event_lock:
                min_seq = bound_since[-1][0] if bound_since else 0
            resp = c.get("/api/terminal/sessions").json()
            row = next((s for s in resp["sessions"] if s["id"] == sid), None)
            if min_seq > 0:
                with bound_event_lock:
                    polls_after_bind["count"] += 1
                if row is None or not row["agent_id"]:
                    violations.append(f"worker={worker_idx} min_seq={min_seq} got={row!r}")
                else:
                    got_seq = int(row["agent_id"].rsplit("-", 1)[-1])
                    if got_seq < min_seq:
                        violations.append(f"worker={worker_idx} stale agent {row['agent_id']} < seq {min_seq}")
            time.sleep(local_rng.uniform(0.0, 0.002))

    readers = [threading.Thread(target=reader, args=(i,)) for i in range(4)]
    for t in readers:
        t.start()
    try:
        for step in range(1, 26):
            time.sleep(rng.uniform(0.001, 0.006))
            aid = f"codex-{step:08d}"
            if step % 3 == 0:
                termlib.put(root, {"id": sid, "backend": "plain", "kind": "shell", "project": "alpha", "cwd": str(work), "agent_id": aid})
            else:
                termlib.update(root, sid, {"agent_id": aid})
            if step % 2 == 0:
                hub.display_revision += 1
            with bound_event_lock:
                bound_since.append((step, aid))
        wait_deadline = time.monotonic() + 5.0
        while time.monotonic() < wait_deadline:
            with bound_event_lock:
                if polls_after_bind["count"] >= 60:
                    break
            time.sleep(0.01)
    finally:
        stop.set()
        for t in readers:
            t.join(timeout=10)
            assert not t.is_alive()

    assert polls_after_bind["count"] >= 60, f"expected >= 60 post-bind polls, got {polls_after_bind['count']}"
    assert not violations, f"generation invariant violated: {violations[:5]}"
