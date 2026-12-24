"""A Codex chat is tied to a terminal only when it is proven to run there.

Codex 0.170 runs the hooks of every chat in one app-server daemon, started
from one Slightly Parallel terminal: the daemon kept that terminal's
SP_TERMINAL, so every Codex chat recorded it, and the window gave the
terminal to whichever Codex chat was active last (tab title, rhythm, message
menu, chat card). Now the hook records no terminal under the daemon, and
the page links a Codex chat only when the processes above its hook include
the pane's shell — the proof messages are typed by (msgdeliver).
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import time
from pathlib import Path

import pytest

from backend import hookshared, termlib

_HOOKS = Path(__file__).resolve().parents[2] / "scripts" / "hooks"

# The daemon's command line as Codex 0.170 starts it (path shortened), and a
# Codex started directly in a pane.
DAEMON_ARGS = ["/home/u/.codex/packages/app-server-daemon/releases/0.170.0-x86_64-unknown-linux-musl/bin/codex",
               "app-server", "--listen", "unix://", "--analytics-default-enabled", "--managed-daemon"]
UPDATER_ARGS = [DAEMON_ARGS[0], "app-server", "daemon", "pid-update-loop"]
TUI_ARGS = ["/home/u/.nvm/versions/node/v24/lib/node_modules/@openai/codex/vendor/bin/codex", "resume"]


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, _HOOKS / filename)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _chat(root: Path, agent: str, tool: str, terminal: str, last_active: str) -> None:
    d = root / "projects" / "alpha" / "chats" / agent
    d.mkdir(parents=True, exist_ok=True)
    (d / "meta.json").write_text(json.dumps({
        "agent_id": agent, "project": "alpha", "tool": tool, "terminal": terminal,
        "last_active": last_active}), encoding="utf-8")


def _crumb(root: Path, agent: str, pids: list[int]) -> None:
    d = root / ".sessions" / "f00dfeedf00d"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{agent}.json").write_text(json.dumps({
        "agent_id": agent, "project": "alpha", "session_id": agent, "at": time.time(), "pids": pids}),
        encoding="utf-8")


@pytest.fixture()
def root(tmp_path: Path, monkeypatch) -> Path:
    r = tmp_path / "data"
    (r / "projects" / "alpha").mkdir(parents=True)
    monkeypatch.setattr(termlib, "_link_cache", (None, 0.0, {}))
    return r


def test_agent_links_only_rereads_changed_chat_metadata(root: Path, monkeypatch) -> None:
    agents = ("cc-a", "cc-b", "cc-c")
    for agent in agents:
        _chat(root, agent, "claude-code", agent, "2026-11-30T12:00:00")
    reads = []
    read = Path.read_text

    def watch(path, *args, **kwargs):
        if path.name == "meta.json":
            reads.append(path.parent.name)
        return read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", watch)
    assert set(termlib.agent_links(root, fresh=True)) == set(agents)
    assert sorted(reads) == list(agents)
    reads.clear()

    assert set(termlib.agent_links(root, fresh=True)) == set(agents)
    assert not reads
    _chat(root, "cc-b", "claude-code", "replacement", "2026-11-30T12:01:00")
    (root / "projects" / "alpha" / "chats" / "cc-c" / "meta.json").unlink()
    assert set(termlib.agent_links(root, fresh=True)) == {"cc-a", "replacement"}
    assert reads == ["cc-b"]


def test_codex_chats_under_the_daemon_are_not_given_its_terminal(root: Path, monkeypatch) -> None:
    # The pane of terminal t1: this test's parent is its shell. The daemon is
    # elsewhere: a process that is no ancestor of the pane's.
    pane, codex_in_pane = os.getppid(), os.getpid()
    daemon = 1 if os.name != "nt" else 4
    monkeypatch.setattr(termlib, "tmux_panes", lambda _root: {
        "t1": {"fg": "codex", "activity": 0.0, "dead": False, "pid": str(pane)}})
    # Two Codex chats whose hooks ran in the daemon, both naming t1 (the real
    # records: every Codex chat said t868b1baa).
    _chat(root, "codex-aaaa0001", "codex", "t1", "2026-11-19T22:00:00")
    _chat(root, "codex-bbbb0002", "codex", "t1", "2026-11-19T23:00:00")
    _crumb(root, "codex-aaaa0001", [daemon])
    _crumb(root, "codex-bbbb0002", [daemon])
    assert "t1" not in termlib.agent_links(root)

    # A Codex started in the pane: its hook's processes include the pane's
    # shell. It holds t1, though another Codex chat was active later.
    monkeypatch.setattr(termlib, "_link_cache", (None, 0.0, {}))
    _chat(root, "codex-cccc0003", "codex", "t1", "2026-11-19T21:00:00")
    _crumb(root, "codex-cccc0003", [codex_in_pane, pane])
    assert termlib.agent_links(root)["t1"]["agent_id"] == "codex-cccc0003"


def test_a_codex_chat_with_no_pane_has_no_link_and_claude_code_is_unchanged(root: Path, monkeypatch) -> None:
    monkeypatch.setattr(termlib, "tmux_panes", lambda _root: {})
    _chat(root, "codex-aaaa0001", "codex", "t2", "2026-11-19T22:00:00")
    _crumb(root, "codex-aaaa0001", [os.getpid(), os.getppid()])
    # A Claude Code chat's hook runs under its own tool in the pane: its
    # SP_TERMINAL is its terminal, as before, with no proof asked.
    _chat(root, "cc-dddd0004", "claude-code", "t3", "2026-11-19T22:00:00")
    links = termlib.agent_links(root)
    assert "t2" not in links
    assert links["t3"]["agent_id"] == "cc-dddd0004"


def test_the_daemon_is_found_above_the_hook() -> None:
    args = {10: ["/bin/sh", "-c", "python3 hook.py"], 11: DAEMON_ARGS, 12: UPDATER_ARGS,
            20: ["python3", "hook.py"], 21: TUI_ARGS, 22: ["/bin/bash", "-l"]}
    assert hookshared.codex_daemon_above([10, 11, 12], args_of=lambda p: args.get(p, []))
    # Codex in a pane, without the daemon: its SP_TERMINAL is the pane's.
    assert not hookshared.codex_daemon_above([20, 21, 22], args_of=lambda p: args.get(p, []))
    assert not hookshared.codex_daemon_above([12], args_of=lambda p: args.get(p, []))


def test_the_hook_records_no_terminal_under_the_daemon(tmp_path: Path, monkeypatch) -> None:
    capture = _load("sp_capture_link", "capture.py")
    root = tmp_path / "data"
    root.mkdir()
    monkeypatch.setenv("SP_TERMINAL", "t868b1baa")
    monkeypatch.setattr(capture.shared, "codex_daemon_above", lambda *a, **k: True)
    capture.TurnCapture(root, "alpha", "codex-aaaa0001").note_origin("codex", "thread-a", "")
    capture.TurnCapture(root, "alpha", "cc-dddd0004").note_origin("claude-code", "sess-d", "")
    meta = lambda a: json.loads((root / "projects/alpha/chats" / a / "meta.json").read_text(encoding="utf-8"))  # noqa: E731
    assert "terminal" not in meta("codex-aaaa0001")
    assert meta("cc-dddd0004")["terminal"] == "t868b1baa"
    # Codex started in the pane itself keeps its terminal.
    monkeypatch.setattr(capture.shared, "codex_daemon_above", lambda *a, **k: False)
    capture.TurnCapture(root, "alpha", "codex-cccc0003").note_origin("codex", "thread-c", "")
    assert meta("codex-cccc0003")["terminal"] == "t868b1baa"


def test_local_capture_survives_server_loss_but_cannot_claim_another_live_pane(root, monkeypatch):
    capture = _load("sp_capture_restore", "capture.py")
    monkeypatch.setenv("SP_TERMINAL", "t12345678")
    monkeypatch.setattr(capture.shared, "codex_daemon_above", lambda: False)
    cap = capture.TurnCapture(root, "alpha", "codex-aabb0011")
    cap.note_origin("codex", "session-aabb0011", "", session_start=True)
    monkeypatch.setattr(termlib, "tmux_panes", lambda _: {})
    link = termlib.agent_links(root, fresh=True)["t12345678"]
    assert link["agent_id"] == "codex-aabb0011"

    monkeypatch.setattr(termlib, "tmux_panes", lambda _: {"t12345678": {"pid": str(os.getpid())}})
    assert "t12345678" not in termlib.agent_links(root, fresh=True)


def test_cached_terminal_metadata_preserves_fields_used_by_restore(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "projects" / "alpha" / "chats" / "codex-aabb0011" / "meta.json"
    path.parent.mkdir(parents=True)
    metadata = {
        "terminal": "t12345678",
        "agent_id": "codex-aabb0011",
        "tool": "codex",
        "helper": False,
        "codex_tab": "t12345678",
        "codex_tab_at": "2026-11-19T22:00:00",
        "last_stop": {"at": "2026-11-19T22:00:00"},
        "future_field": {"value": "keep every field that restore may read"},
    }
    path.write_text(json.dumps(metadata), encoding="utf-8")
    monkeypatch.setattr(termlib, "tmux_panes", lambda _: {})
    links, cache = termlib._scan_agent_links(tmp_path, {})
    assert links[metadata["terminal"]]["agent_id"] == metadata["agent_id"]
    assert cache[str(path)][1] == metadata
    _, refreshed = termlib._scan_agent_links(tmp_path, cache)
    assert refreshed[str(path)][1] is cache[str(path)][1]


@pytest.mark.skipif(os.name != "posix", reason="Unix PTY process groups")
@pytest.mark.parametrize("child_group,expected", [(17, "codex-12345678"), (18, "")])
def test_node_launcher_only_links_a_codex_child_in_the_foreground_group(monkeypatch, child_group, expected):
    from types import SimpleNamespace

    import psutil

    thread = "01876543-2100-7000-abcd-123412345678"
    child = SimpleNamespace(pid=18, exe=lambda: "/opt/bin/codex", cmdline=lambda: ["codex"],
                            open_files=lambda: [SimpleNamespace(path=f"/tmp/thread-writer-locks/{thread}.lock")])
    node = SimpleNamespace(pid=17, exe=lambda: "/opt/bin/node", name=lambda: "MainThread", children=lambda: [child])
    monkeypatch.setattr(psutil, "Process", lambda pid: node)
    monkeypatch.setattr(Path, "is_file", lambda self: False)
    monkeypatch.setattr(termlib.subprocess, "check_output", lambda *args, **kwargs: "17")
    monkeypatch.setattr(os, "getpgid", lambda pid: child_group)
    assert termlib._codex_tui_agent({"pid": 17, "fg": "node"}) == expected


# ---------------------------------------------------------------------------
# Chat–terminal rebinding after manual resume and shell-less panes
# ---------------------------------------------------------------------------


def _write_rebind_meta(root: Path, agent_id: str, data: dict) -> Path:
    from backend.file_safety import atomic_write_json

    folder = root / "projects" / "alpha" / "chats" / agent_id
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "meta.json"
    atomic_write_json(path, {"agent_id": agent_id, "project": "alpha", **data}, fsync=False)
    return path


@pytest.mark.parametrize(("tool", "agent_id", "session_ref"), [
    ("claude-code", "cc-11112222", "11112222-0000-4000-8000-000000000001"),
    ("codex", "codex-33334444", "33334444-0000-4000-8000-000000000002"),
    ("antigravity", "ag-55556666", "55556666-0000-4000-8000-000000000003"),
])
@pytest.mark.parametrize("stale_env", ["t00000001", "", "t00000002"])
def test_note_origin_rebinds_by_process_tree_for_all_three_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str, agent_id: str, session_ref: str, stale_env: str,
) -> None:
    if str(_HOOKS) not in sys.path:
        sys.path.insert(0, str(_HOOKS))
    capture = _load("sp_capture_rebind_tools", "capture.py")
    root = tmp_path / "data"
    (root / "projects" / "alpha").mkdir(parents=True)
    _write_rebind_meta(root, agent_id, {
        "tool": tool, "session_ref": session_ref, "terminal": "t00000001",
        "last_active": "2026-12-09T10:00:00",
    })
    monkeypatch.setenv("SP_TERMINAL", stale_env)
    monkeypatch.setattr(capture.shared, "codex_daemon_above", lambda *_a, **_k: False)
    monkeypatch.setattr(capture, "_live_terminal_pids", lambda _root: ({101: "t00000001", 202: "t00000002"}, True))
    monkeypatch.setattr(capture.shared, "ancestors", lambda: [900, 303, 202, 1])

    cap = capture.TurnCapture(root, "alpha", agent_id)
    cap.note_origin(tool, session_ref, str(tmp_path), prompt_hook=True)

    meta = json.loads((root / "projects" / "alpha" / "chats" / agent_id / "meta.json").read_text(encoding="utf-8"))
    assert meta["terminal"] == "t00000002"
    assert meta["moved_from"] == "t00000001"
    assert meta["moved_at"]
    assert meta["terminal_at"]
    if tool == "codex":
        assert meta["codex_tab"] == "t00000002"
        assert meta["codex_tab_at"]


def test_resolve_terminal_uses_plain_shell_pid_and_rejects_stale_env_and_codex_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Windows / plain-PTY path: termlib.put sessions.json shell_pid + shell_pid_started
    proves the tab across OSes, rejects recycled PIDs, closed/asleep SP_TERMINAL,
    non-Codex helpers, and clears meta['terminal'] on external-terminal resume."""
    from types import SimpleNamespace
    from backend.terminal_hub import TerminalHub

    if str(_HOOKS) not in sys.path:
        sys.path.insert(0, str(_HOOKS))
    capture = _load("sp_capture_rebind_plain", "capture.py")
    root = tmp_path / "data"
    (root / "projects" / "alpha").mkdir(parents=True)
    termlib.put(root, {"id": "t00000001", "backend": "plain", "asleep": False, "shell_pid": 4100, "shell_pid_started": 1000.0})
    termlib.put(root, {"id": "t00000002", "backend": "plain", "asleep": False, "shell_pid": 4200, "shell_pid_started": 2000.0})
    termlib.put(root, {"id": "t00000003", "backend": "plain", "asleep": True, "shell_pid": 4300, "shell_pid_started": 3000.0})
    termlib.put(root, {"id": "t00000004", "backend": "plain", "asleep": False, "shell_pid": 4400, "shell_pid_started": 4000.0})

    started = {4100: 1000.0, 4200: 2000.0, 4300: 3000.0, 4400: 9999.0}  # 4400 recycled
    monkeypatch.setattr(capture.shared, "process_started", lambda pid: started.get(pid))
    monkeypatch.setenv("SP_TERMINAL", "t00000001")
    monkeypatch.setattr(capture.shared, "codex_daemon_above", lambda *_a, **_k: False)
    monkeypatch.setattr(capture.shared, "ancestors", lambda: [9999, 4200, 1])
    assert capture._resolve_terminal(root, "claude-code") == "t00000002"

    # Non-Codex helper (e.g. claude -p) must NOT resolve its parent's tab.
    assert capture._resolve_terminal(root, "claude-code", helper=True) == ""

    # Recycled PID (shell_pid_started mismatch) and asleep row are ignored.
    monkeypatch.setenv("SP_TERMINAL", "t00000004")
    monkeypatch.setattr(capture.shared, "ancestors", lambda: [9999, 4400, 1])
    assert capture._resolve_terminal(root, "claude-code") == ""
    monkeypatch.setenv("SP_TERMINAL", "t00000003")
    monkeypatch.setattr(capture.shared, "ancestors", lambda: [9999, 4300, 1])
    assert capture._resolve_terminal(root, "claude-code") == ""

    # Inherited SP_TERMINAL pointing to a live tab outside the pane tree must NOT
    # bind permanently (external manual resume with stale SP_TERMINAL clears meta['terminal']).
    monkeypatch.setattr(capture.shared, "ancestors", lambda: [9999, 1])
    monkeypatch.setenv("SP_TERMINAL", "t00000001")
    assert capture._resolve_terminal(root, "claude-code") == ""

    # Closed or asleep SP_TERMINAL must NOT be returned when ancestors miss live tabs.
    monkeypatch.setenv("SP_TERMINAL", "t99999999")
    assert capture._resolve_terminal(root, "claude-code") == ""
    monkeypatch.setenv("SP_TERMINAL", "t00000003")
    assert capture._resolve_terminal(root, "claude-code") == ""

    # Keep-alive ping is still recognized in open_turn after rebind to t00000002
    # even when SP_TERMINAL still holds stale t00000001 (or is empty).
    from backend import pingstate

    agent_ping = "cc-77770003"
    _write_rebind_meta(root, agent_ping, {
        "tool": "claude-code", "session_ref": "s-ping", "terminal": "t00000001", "message_count": 1,
    })
    pingstate.enroll(root, agent_ping, enabled=True)
    nonce, prompt_text = pingstate.envelope()
    assert pingstate.reserve(pingstate.state_path(root, agent_ping), nonce, "t00000002", time.time(), 60) is not None
    monkeypatch.setenv("SP_TERMINAL", "t00000001")
    monkeypatch.setattr(capture.shared, "ancestors", lambda: [9999, 4200, 1])
    cap_ping = capture.TurnCapture(root, "alpha", agent_ping)
    cap_ping.note_origin("claude-code", "s-ping", str(tmp_path), prompt_hook=True, keep_alive_prompt=prompt_text)
    cap_ping.open_turn(prompt_text, session_ref="s-ping")
    ping_meta = json.loads((root / "projects/alpha/chats" / agent_ping / "meta.json").read_text(encoding="utf-8"))
    assert ping_meta["terminal"] == "t00000002"
    assert ping_meta.get("pending_ping") is True
    assert " · ping\n" in (root / "projects/alpha/chats" / agent_ping / "chat.md").read_text(encoding="utf-8")

    # Separated keep-alive confirmation vs permanent owner binding:
    # (a) External manual resume with inherited stale SP_TERMINAL of a LIVE tab clears meta["terminal"].
    monkeypatch.setattr(capture.shared, "ancestors", lambda: [9999, 1])
    monkeypatch.setenv("SP_TERMINAL", "t00000001")
    _write_rebind_meta(root, "cc-77770002", {"tool": "claude-code", "session_ref": "s-ext-stale", "terminal": "t00000001"})
    capture.TurnCapture(root, "alpha", "cc-77770002").note_origin(
        "claude-code", "s-ext-stale", str(tmp_path), prompt_hook=True, keep_alive_prompt="regular prompt",
    )
    stale_ext_meta = json.loads((root / "projects/alpha/chats/cc-77770002/meta.json").read_text(encoding="utf-8"))
    assert stale_ext_meta["terminal"] == ""
    assert stale_ext_meta["terminal_at"]

    # (b) An active reserved keep-alive ping arriving with SP_TERMINAL=t00000001 preserves binding & consumes ping.
    agent_ka = "cc-77770004"
    _write_rebind_meta(root, agent_ka, {
        "tool": "claude-code", "session_ref": "s-ka", "terminal": "t00000001", "message_count": 1,
    })
    pingstate.enroll(root, agent_ka, enabled=True)
    nonce2, ka_prompt = pingstate.envelope()
    assert pingstate.reserve(pingstate.state_path(root, agent_ka), nonce2, "t00000001", time.time(), 60) is not None
    cap_ka = capture.TurnCapture(root, "alpha", agent_ka)
    cap_ka.note_origin("claude-code", "s-ka", str(tmp_path), prompt_hook=True, keep_alive_prompt=ka_prompt)
    cap_ka.open_turn(ka_prompt, session_ref="s-ka")
    ka_meta = json.loads((root / "projects/alpha/chats" / agent_ka / "meta.json").read_text(encoding="utf-8"))
    assert ka_meta["terminal"] == "t00000001"
    assert ka_meta.get("pending_ping") is True

    # (c) External manual resume with no SP_TERMINAL also clears meta["terminal"].
    monkeypatch.delenv("SP_TERMINAL", raising=False)
    _write_rebind_meta(root, "cc-77770001", {"tool": "claude-code", "session_ref": "s-ext", "terminal": "t00000001"})
    capture.TurnCapture(root, "alpha", "cc-77770001").note_origin("claude-code", "s-ext", str(tmp_path), prompt_hook=True)
    ext_meta = json.loads((root / "projects/alpha/chats/cc-77770001/meta.json").read_text(encoding="utf-8"))
    assert ext_meta["terminal"] == ""
    assert ext_meta["terminal_at"]

    # Helper chat with stale terminal in meta must not steal agent_links for non-Codex tools.
    _write_rebind_meta(root, "cc-88880001", {"tool": "claude-code", "terminal": "t00000002", "last_active": "2099-01-01T10:00:00"})
    _write_rebind_meta(root, "cc-88880002", {"tool": "claude-code", "terminal": "t00000002", "helper": True, "last_active": "2099-01-01T11:00:00"})
    monkeypatch.setattr(termlib, "tmux_panes", lambda _r: {})
    links, _ = termlib._scan_agent_links(root, {})
    assert links["t00000002"]["agent_id"] == "cc-88880001"

    # TerminalHub.reap_dead and close_all clear shell_pid / shell_pid_started.
    hub = TerminalHub(lambda *_a, **_k: None, lambda *_a, **_k: None)  # type: ignore[arg-type]
    dead_sess = SimpleNamespace(alive=lambda: False, close=lambda: None)
    live_sess = SimpleNamespace(alive=lambda: True, close=lambda: None)
    hub.sessions["t00000001"] = dead_sess  # type: ignore[assignment]
    hub.sessions["t00000002"] = live_sess  # type: ignore[assignment]
    hub._plain_roots["t00000001"] = root
    hub._plain_roots["t00000002"] = root
    hub.reap_dead()
    row1 = termlib.get(root, "t00000001")
    assert row1 is not None and row1["shell_pid"] == 0 and row1["shell_pid_started"] == 0.0
    hub.close_all()
    row2 = termlib.get(root, "t00000002")
    assert row2 is not None and row2["shell_pid"] == 0 and row2["shell_pid_started"] == 0.0

    monkeypatch.setattr(capture.shared, "codex_daemon_above", lambda *_a, **_k: True)
    monkeypatch.setattr(capture.shared, "ancestors", lambda: [9999, 4200, 1])
    assert capture._resolve_terminal(root, "codex") == ""


def test_old_tab_states_alive_closed_occupied_and_move_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Class test for old tab states when chat A moves from t_old to t_new:
    (1) t_old alive (with saved agent_id and as shell tab), (2) t_old closed,
    (3) t_old occupied by another chat B, plus moving back."""
    import subprocess
    from fastapi.testclient import TestClient
    from backend.server import create_app

    root = tmp_path / "data"
    (root / "projects" / "alpha").mkdir(parents=True)
    monkeypatch.setattr(termlib, "_link_cache", (None, 0.0, {}))
    monkeypatch.setattr(termlib, "_link_recent_cache", (None, 0.0, {}))
    monkeypatch.setattr(termlib, "_link_meta_cache", (None, {}))
    monkeypatch.setattr(termlib, "_startup_questions", lambda _r, panes: {p[0]: "" for p in panes})

    agent_a, agent_b = "cc-aaaa0001", "cc-bbbb0002"
    t_old, t_new = "t11111111", "t22222222"

    termlib.put(root, {"id": t_old, "backend": "tmux", "project": "alpha", "label": "Old", "agent_id": agent_a, "created": "1"})
    termlib.put(root, {"id": t_new, "backend": "tmux", "project": "alpha", "label": "New Tab", "agent_id": "", "created": "2"})
    _write_rebind_meta(root, agent_a, {
        "tool": "claude-code", "terminal": t_new, "terminal_at": "2026-12-10T10:00:00",
        "moved_from": t_old, "moved_at": "2026-12-10T10:00:00", "last_active": "2026-12-10T10:00:00",
    })
    panes = {
        t_old: {"fg": "bash", "activity": 100.0, "dead": False, "pid": "1001"},
        t_new: {"fg": "claude", "activity": 100.0, "dead": False, "pid": "1002"},
    }
    monkeypatch.setattr(termlib, "tmux_panes", lambda _r: panes)
    rows = {r["id"]: r for r in termlib.listing(root, fresh_links=True, parents={})}
    assert rows[t_new]["agent_id"] == agent_a
    assert rows[t_new]["remembered_agent"] == agent_a
    assert "moved_to" not in rows[t_new]
    assert rows[t_old]["agent_id"] == ""
    assert "remembered_agent" not in rows[t_old]
    assert rows[t_old]["moved_agent"] == agent_a
    assert rows[t_old]["moved_to"] == t_new
    assert rows[t_old]["moved_to_label"] == "New Tab"

    app = create_app(root, watch=False)
    client = TestClient(app)
    monkeypatch.setattr(termlib, "tmux", lambda *_a, **_k: subprocess.CompletedProcess([], 0, "", ""))
    monkeypatch.setattr(termlib, "tmux_read", lambda *_a, **_k: subprocess.CompletedProcess([], 0, "", ""))
    state = client.get("/api/terminal/tabs").json()["tabs"]
    assert state[t_old]["agent_id"] == ""
    assert state[t_new]["agent_id"] == agent_a

    # Shell tab without saved row agent_id still shows moved via moved_from.
    termlib.update(root, t_old, {"agent_id": ""})
    rows = {r["id"]: r for r in termlib.listing(root, fresh_links=True, parents={})}
    assert rows[t_old]["moved_agent"] == agent_a
    assert rows[t_old]["moved_to"] == t_new

    # Occupied by another chat B: B owns t_old, no moved banner.
    _write_rebind_meta(root, agent_b, {
        "tool": "antigravity", "terminal": t_old, "terminal_at": "2026-12-10T10:05:00",
        "last_active": "2026-12-10T10:05:00",
    })
    panes[t_old]["fg"] = "agy"
    rows = {r["id"]: r for r in termlib.listing(root, fresh_links=True, parents={})}
    assert rows[t_old]["agent_id"] == agent_b
    assert rows[t_old]["remembered_agent"] == agent_b
    assert "moved_to" not in rows[t_old]
    assert rows[t_new]["agent_id"] == agent_a

    # Closed old tab: t_new owns A cleanly.
    termlib.close(root, t_old)
    rows = {r["id"]: r for r in termlib.listing(root, fresh_links=True, parents={})}
    assert set(rows) == {t_new}
    assert rows[t_new]["agent_id"] == agent_a
    assert "moved_to" not in rows[t_new]

    # Move to a third tab and back to t_new: t_third shows moved to t_new, t_new has no self-move.
    t_third = "t33333333"
    termlib.put(root, {"id": t_third, "backend": "tmux", "project": "alpha", "label": "Third", "agent_id": "", "created": "3"})
    panes[t_third] = {"fg": "bash", "activity": 100.0, "dead": False, "pid": "1003"}
    _write_rebind_meta(root, agent_a, {
        "tool": "claude-code", "terminal": t_new, "terminal_at": "2026-12-10T10:10:00",
        "moved_from": t_third, "moved_at": "2026-12-10T10:10:00", "last_active": "2026-12-10T10:10:00",
    })
    rows = {r["id"]: r for r in termlib.listing(root, fresh_links=True, parents={})}
    assert rows[t_new]["agent_id"] == agent_a
    assert "moved_to" not in rows[t_new]
    assert rows[t_third]["moved_agent"] == agent_a
    assert rows[t_third]["moved_to"] == t_new
    assert rows[t_third]["moved_to_label"] == "New Tab"

    # Closing destination tab t_new: t_third must NOT show a dead-end raw-ID banner,
    # and a tab with saved agent_id keeps its Resume ownership.
    termlib.update(root, t_third, {"agent_id": agent_a})
    termlib.close(root, t_new)
    rows = {r["id"]: r for r in termlib.listing(root, fresh_links=True, parents={})}
    assert set(rows) == {t_third}
    assert rows[t_third]["agent_id"] == agent_a
    assert rows[t_third]["remembered_agent"] == agent_a
    assert "moved_to" not in rows[t_third]
    assert "moved_agent" not in rows[t_third]
    state = client.get("/api/terminal/tabs").json()["tabs"]
    assert state[t_third]["agent_id"] == agent_a


def test_direct_exec_pane_without_shell_passes_occupant_check_and_catches_rivals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shell-less direct-exec panes: pids[i - 1] is the dead ephemeral hook /bin/sh,
    while pane_pid itself is the live agent."""
    from types import SimpleNamespace
    import psutil
    from backend import msgdeliver

    now = time.time()
    pane_pid = 424242
    dead_hook_sh = 999999
    tmux_pid = 12345

    fake_proc = SimpleNamespace(name=lambda: "claude", cmdline=lambda: ["/usr/local/bin/claude", "-r", "ses-1"])
    monkeypatch.setattr(psutil, "Process", lambda pid: fake_proc if pid == pane_pid else (_ for _ in ()).throw(psutil.NoSuchProcess(pid)))
    monkeypatch.setattr(msgdeliver, "process_started", lambda pid: now - 30 if pid == pane_pid else None)

    crumbs = [{"agent_id": "cc-aaaa0001", "at": now - 5, "pids": [dead_hook_sh, pane_pid, tmux_pid]}]
    assert msgdeliver.occupant_from_breadcrumbs(crumbs, "cc-aaaa0001", pane_pid) == ""

    crumbs.append({"agent_id": "cc-bbbb0002", "at": now, "pids": [888888, pane_pid, tmux_pid]})
    assert "newer chat" in msgdeliver.occupant_from_breadcrumbs(crumbs, "cc-aaaa0001", pane_pid)
    assert msgdeliver.occupant_from_breadcrumbs(crumbs, "cc-bbbb0002", pane_pid) == ""

    monkeypatch.setattr(msgdeliver, "process_started", lambda _pid: None)
    assert "has quit" in msgdeliver.occupant_from_breadcrumbs(crumbs, "cc-bbbb0002", pane_pid)

    shell_proc = SimpleNamespace(name=lambda: "bash", cmdline=lambda: ["/bin/bash", "-l"])
    monkeypatch.setattr(psutil, "Process", lambda pid: shell_proc if pid == pane_pid else (_ for _ in ()).throw(psutil.NoSuchProcess(pid)))
    monkeypatch.setattr(msgdeliver, "process_started", lambda pid: now - 30 if pid == pane_pid else None)
    assert "has quit" in msgdeliver.occupant_from_breadcrumbs(
        [{"agent_id": "cc-aaaa0001", "at": now - 5, "pids": [dead_hook_sh, pane_pid, tmux_pid]}],
        "cc-aaaa0001", pane_pid,
    )

    # A generic long-lived Node launcher (or node -e) must NOT confirm
    # occupancy once its child agent process has exited.
    for cmd in (
        ["/usr/bin/node", "/opt/launcher.js"],
        ["/usr/bin/node", "-e", "spawn('claude')", "claude"],
    ):
        node_launcher = SimpleNamespace(name=lambda: "node", cmdline=lambda c=cmd: c)
        monkeypatch.setattr(psutil, "Process", lambda pid, nl=node_launcher: nl if pid == pane_pid else (_ for _ in ()).throw(psutil.NoSuchProcess(pid)))
        assert "has quit" in msgdeliver.occupant_from_breadcrumbs(
            [{"agent_id": "cc-aaaa0001", "at": now - 5, "pids": [dead_hook_sh, pane_pid, tmux_pid]}],
            "cc-aaaa0001", pane_pid,
        )
        assert "has quit" in msgdeliver.occupant_from_breadcrumbs(
            [{"agent_id": "cc-aaaa0001", "at": now - 5, "pids": [888888, dead_hook_sh, pane_pid, tmux_pid]}],
            "cc-aaaa0001", pane_pid,
        )

    # A Node agent entrypoint (codex.js or npm claude-code/cli.js) passes at i == 1,
    # but at i == 2 (wrapper spawned a native child that exited) it still rejects with "has quit".
    for cmd in (
        ["/usr/bin/node", "--no-warnings", "/opt/bin/codex.js", "resume", "s1"],
        ["/usr/bin/node", "/usr/local/lib/node_modules/@anthropic-ai/claude-code/cli.js", "-r", "s1"],
    ):
        node_agent = SimpleNamespace(name=lambda: "node", cmdline=lambda c=cmd: c)
        monkeypatch.setattr(psutil, "Process", lambda pid, na=node_agent: na if pid == pane_pid else (_ for _ in ()).throw(psutil.NoSuchProcess(pid)))
        assert msgdeliver.occupant_from_breadcrumbs(
            [{"agent_id": "codex-aaaa0001", "at": now - 5, "pids": [dead_hook_sh, pane_pid, tmux_pid]}],
            "codex-aaaa0001", pane_pid,
        ) == ""
        assert "has quit" in msgdeliver.occupant_from_breadcrumbs(
            [{"agent_id": "codex-aaaa0001", "at": now - 5, "pids": [888888, dead_hook_sh, pane_pid, tmux_pid]}],
            "codex-aaaa0001", pane_pid,
        )

    # Direct-exec child helper non-rival checks:
    # (a) depth == 0 (agy runs hook directly): child helper at j == 1 is NOT a rival.
    agy_proc = SimpleNamespace(name=lambda: "agy", cmdline=lambda: ["/usr/local/bin/agy"])
    child_pid = 555555
    child_proc = SimpleNamespace(name=lambda: "claude", cmdline=lambda: ["/usr/local/bin/claude", "-p"])
    monkeypatch.setattr(psutil, "Process", lambda pid: agy_proc if pid == pane_pid else (child_proc if pid == child_pid else (_ for _ in ()).throw(psutil.NoSuchProcess(pid))))
    monkeypatch.setattr(msgdeliver, "process_started", lambda pid: now - 30 if pid in (pane_pid, child_pid) else None)
    assert msgdeliver.occupant_from_breadcrumbs([
        {"agent_id": "ag-aaaa0001", "at": now - 5, "pids": [pane_pid, tmux_pid]},
        {"agent_id": "ag-bbbb0002", "at": now, "pids": [child_pid, pane_pid, tmux_pid]},
    ], "ag-aaaa0001", pane_pid) == ""
    assert "newer chat" in msgdeliver.occupant_from_breadcrumbs([
        {"agent_id": "ag-aaaa0001", "at": now - 5, "pids": [pane_pid, tmux_pid]},
        {"agent_id": "ag-bbbb0002", "at": now, "pids": [pane_pid, tmux_pid]},
    ], "ag-aaaa0001", pane_pid)

    # (b) depth == 1 (claude direct-exec via /bin/sh): child helper launched via bash -c execve
    # ([child_pid, pane_pid, tmux]) with live child agent or distinct tool_pid is NOT a rival.
    monkeypatch.setattr(psutil, "Process", lambda pid: fake_proc if pid == pane_pid else (child_proc if pid == child_pid else (_ for _ in ()).throw(psutil.NoSuchProcess(pid))))
    assert msgdeliver.occupant_from_breadcrumbs([
        {"agent_id": "cc-aaaa0001", "at": now - 5, "pids": [dead_hook_sh, pane_pid, tmux_pid], "tool_pid": pane_pid},
        {"agent_id": "cc-cccc0003", "at": now, "pids": [child_pid, pane_pid, tmux_pid], "tool_pid": child_pid},
    ], "cc-aaaa0001", pane_pid) == ""
    assert msgdeliver.occupant_from_breadcrumbs([
        {"agent_id": "cc-aaaa0001", "at": now - 5, "pids": [dead_hook_sh, pane_pid, tmux_pid]},
        {"agent_id": "codex-dddd0004", "at": now, "pids": [777777, pane_pid, tmux_pid]},
    ], "cc-aaaa0001", pane_pid) == ""

    # (c) Hook launch style switching in the same pane_pid (direct <-> via /bin/sh):
    # catches the newer chat in BOTH orders (with confirmed tool_pid and fail-closed
    # without tool_pid), while a helper with its own tool_pid == child_pid stays distinguishable.
    assert "newer chat" in msgdeliver.occupant_from_breadcrumbs([
        {"agent_id": "cc-aaaa0001", "at": now - 5, "pids": [pane_pid, tmux_pid], "tool_pid": pane_pid, "tool_started": now - 30},
        {"agent_id": "cc-bbbb0002", "at": now, "pids": [dead_hook_sh, pane_pid, tmux_pid], "tool_pid": pane_pid, "tool_started": now - 30},
    ], "cc-aaaa0001", pane_pid)
    assert "newer chat" in msgdeliver.occupant_from_breadcrumbs([
        {"agent_id": "cc-aaaa0001", "at": now - 5, "pids": [dead_hook_sh, pane_pid, tmux_pid], "tool_pid": pane_pid, "tool_started": now - 30},
        {"agent_id": "cc-bbbb0002", "at": now, "pids": [pane_pid, tmux_pid], "tool_pid": pane_pid, "tool_started": now - 30},
    ], "cc-aaaa0001", pane_pid)
    assert "newer chat" in msgdeliver.occupant_from_breadcrumbs([
        {"agent_id": "cc-aaaa0001", "at": now - 5, "pids": [pane_pid, tmux_pid]},
        {"agent_id": "cc-bbbb0002", "at": now, "pids": [dead_hook_sh, pane_pid, tmux_pid]},
    ], "cc-aaaa0001", pane_pid)
    assert "newer chat" in msgdeliver.occupant_from_breadcrumbs([
        {"agent_id": "cc-aaaa0001", "at": now - 5, "pids": [dead_hook_sh, pane_pid, tmux_pid]},
        {"agent_id": "cc-bbbb0002", "at": now, "pids": [pane_pid, tmux_pid]},
    ], "cc-aaaa0001", pane_pid)
    assert msgdeliver.occupant_from_breadcrumbs([
        {"agent_id": "cc-aaaa0001", "at": now - 5, "pids": [pane_pid, tmux_pid], "tool_pid": pane_pid, "tool_started": now - 30},
        {"agent_id": "cc-cccc0003", "at": now, "pids": [child_pid, pane_pid, tmux_pid], "tool_pid": child_pid, "tool_started": now - 30},
    ], "cc-aaaa0001", pane_pid) == ""
    assert msgdeliver.occupant_from_breadcrumbs([
        {"agent_id": "cc-aaaa0001", "at": now - 5, "pids": [dead_hook_sh, pane_pid, tmux_pid], "tool_pid": pane_pid, "tool_started": now - 30},
        {"agent_id": "cc-cccc0003", "at": now, "pids": [dead_hook_sh, child_pid, pane_pid, tmux_pid], "tool_pid": child_pid, "tool_started": now - 30},
    ], "cc-aaaa0001", pane_pid) == ""


def test_claude_session_start_resume_rebinds_existing_chat(tmp_path: Path) -> None:
    """Manual `claude -r` fires SessionStart(source='resume') and rebinds before the first prompt."""
    import subprocess

    root = tmp_path / "data"
    work = tmp_path / "work"
    (root / "projects" / "alpha").mkdir(parents=True)
    work.mkdir()
    sid = "12345678-0000-4000-8000-000000000010"
    agent = "cc-12345678"
    _write_rebind_meta(root, agent, {"tool": "claude-code", "session_ref": sid, "terminal": "t11111111"})

    env = {k: v for k, v in os.environ.items() if k not in ("SP_TERMINAL", "TMUX", "TMUX_PANE")}
    env["SP_TERMINAL"] = "t22222222"
    payload = {"hook_event_name": "SessionStart", "source": "resume", "session_id": sid, "cwd": str(work)}
    got = subprocess.run(
        [sys.executable, str(_HOOKS / "claude-code-capture.py"), "--project", "alpha", "--data-root", str(root)],
        input=json.dumps(payload), capture_output=True, text=True, env=env, encoding="utf-8", check=False,
    )
    assert got.returncode == 0, got.stderr
    meta = json.loads((root / "projects" / "alpha" / "chats" / agent / "meta.json").read_text(encoding="utf-8"))
    assert meta["terminal"] == "t22222222"
    assert meta["moved_from"] == "t11111111"
    assert list((root / ".sessions").glob("*/*.json"))


def test_real_tmux_direct_exec_and_manual_resume_rebind(monkeypatch: pytest.MonkeyPatch) -> None:
    """Real tmux end-to-end:
    (1) Manual resume in a new tab with stale SP_TERMINAL rebinds meta['terminal'] to t_new
        via tmux pane PIDs, delivers waiting messages directly to t_new, and marks t_old as moved.
    (2) Direct-exec shell-less tab (agent entrypoint as pane root spawning /bin/sh hook) passes
        occupant_why and receives real terminal delivery."""
    from tempfile import TemporaryDirectory
    from backend import msgdeliver, msgledger

    real_tmux = termlib.tmux_path()
    if os.name == "nt" or real_tmux is None:
        pytest.skip("tmux is not installed")

    with TemporaryDirectory(prefix="sp-rebind-", dir="/tmp") as directory:
        scratch = Path(directory)
        sockets = scratch / "sock"
        root = scratch / "root"
        work = scratch / "work"
        for folder in (sockets, root / "projects" / "alpha", work):
            folder.mkdir(parents=True, mode=0o700)

        monkeypatch.setenv("TMUX_TMPDIR", str(sockets))
        monkeypatch.delenv("TMUX", raising=False)
        monkeypatch.delenv("TMUX_PANE", raising=False)
        monkeypatch.setattr(termlib, "_link_cache", (None, 0.0, {}))
        monkeypatch.setattr(termlib, "_link_recent_cache", (None, 0.0, {}))
        monkeypatch.setattr(termlib, "_link_meta_cache", (None, {}))
        monkeypatch.setattr(termlib, "_startup_questions", lambda _r, panes: {p[0]: "" for p in panes})

        t_old, t_new, t_direct = "taaaa0001", "tbbbb0002", "tcccc0003"
        sid_rebind = "aaaa0001-0000-4000-8000-000000000011"
        agent_rebind = "cc-aaaa0001"
        sid_direct = "cccc0003-0000-4000-8000-000000000012"
        agent_direct = "cc-cccc0003"

        _write_rebind_meta(root, agent_rebind, {"tool": "claude-code", "session_ref": sid_rebind, "terminal": t_old})
        _write_rebind_meta(root, agent_direct, {"tool": "claude-code", "session_ref": sid_direct, "terminal": t_direct})
        termlib.put(root, {"id": t_old, "backend": "tmux", "project": "alpha", "label": "Old", "agent_id": agent_rebind, "created": "1"})
        termlib.put(root, {"id": t_new, "backend": "tmux", "project": "alpha", "label": "New", "agent_id": "", "created": "2"})
        termlib.put(root, {"id": t_direct, "backend": "tmux", "project": "alpha", "label": "Direct", "agent_id": agent_direct, "created": "3"})

        hook_cmd = f"{sys.executable!r} {str(_HOOKS / 'claude-code-capture.py')!r} --project alpha --data-root {str(root)!r}"
        payload_rebind = json.dumps({
            "hook_event_name": "SessionStart", "source": "resume", "session_id": sid_rebind, "cwd": str(work),
        })
        payload_direct = json.dumps({
            "hook_event_name": "SessionStart", "source": "resume", "session_id": sid_direct, "cwd": str(work),
        })
        done_rebind = scratch / "done_rebind"
        done_direct = scratch / "done_direct"
        recv_rebind = scratch / "recv_rebind.txt"
        recv_direct = scratch / "recv_direct.txt"
        rule = "─" * 40
        composer = f"\x1b[2J\x1b[H{rule}\n❯ \n{rule}\x1b[2;3H"

        claude_bin = scratch / "claude"
        claude_bin.symlink_to(sys.executable)
        py_agent = scratch / "agent_stub.py"
        py_agent.write_text(
            "import os, subprocess, sys, termios, tty\n"
            "subprocess.run(os.environ['HOOK_CMD'], shell=True, input=os.environ['HOOK_PAYLOAD'], text=True, check=True)\n"
            f"sys.stdout.write({composer!r})\n"
            "sys.stdout.flush()\n"
            "fd = sys.stdin.fileno()\n"
            "tty.setcbreak(fd)\n"
            "with open(os.environ['DONE_FILE'], 'w', encoding='utf-8') as f: f.write('ok')\n"
            "while True:\n"
            "    data = os.read(fd, 4096)\n"
            "    if not data: break\n"
            "    with open(os.environ['RECV_FILE'], 'ab') as f: f.write(data)\n",
            encoding="utf-8",
        )
        try:
            termlib.tmux(root, "new-session", "-d", "-s", termlib.PREFIX + t_old, "-x", "80", "-y", "24", "-c", str(work),
                         "/bin/sh", "-c", "while IFS= read -r _; do :; done").check_returncode()
            termlib.tmux(root, "new-session", "-d", "-s", termlib.PREFIX + t_new, "-x", "80", "-y", "24", "-c", str(work),
                         "-e", f"SP_TERMINAL={t_old}",
                         "-e", f"HOOK_CMD={hook_cmd}",
                         "-e", f"HOOK_PAYLOAD={payload_rebind}",
                         "-e", f"DONE_FILE={done_rebind}",
                         "-e", f"RECV_FILE={recv_rebind}",
                         "/bin/bash", "--noprofile", "--norc", "-i").check_returncode()
            termlib.tmux(root, "send-keys", "-t", termlib.PREFIX + t_new, "-l", f'"{claude_bin}" "{py_agent}"').check_returncode()
            termlib.tmux(root, "send-keys", "-t", termlib.PREFIX + t_new, "Enter").check_returncode()
            termlib.tmux(root, "new-session", "-d", "-s", termlib.PREFIX + t_direct, "-x", "80", "-y", "24", "-c", str(work),
                         "-e", f"SP_TERMINAL={t_direct}",
                         "-e", f"HOOK_CMD={hook_cmd}",
                         "-e", f"HOOK_PAYLOAD={payload_direct}",
                         "-e", f"DONE_FILE={done_direct}",
                         "-e", f"RECV_FILE={recv_direct}",
                         str(claude_bin), str(py_agent)).check_returncode()

            deadline = time.time() + 10
            while time.time() < deadline and not (done_rebind.exists() and done_direct.exists()):
                time.sleep(0.05)
            assert done_rebind.exists() and done_direct.exists()

            meta_rebind = json.loads((root / "projects/alpha/chats" / agent_rebind / "meta.json").read_text(encoding="utf-8"))
            assert meta_rebind["terminal"] == t_new
            assert meta_rebind["moved_from"] == t_old
            assert msgdeliver.terminal_of(root, agent_rebind) == t_new

            panes = termlib.tmux_panes(root)
            assert msgdeliver.occupant_why(root, agent_rebind, int(panes[t_new]["pid"])) == ""
            assert "does not run in this terminal" in msgdeliver.occupant_why(root, agent_rebind, int(panes[t_old]["pid"]))

            msg1 = msgledger.add(root, project="alpha", from_agent="cc-00000001", to_agent=agent_rebind, text="hello after rebind")
            assert msgdeliver.try_terminal(root, msg1["id"]) == (True, "")
            wait_recv = time.time() + 5
            while time.time() < wait_recv and (not recv_rebind.exists() or msg1["id"] not in recv_rebind.read_text(encoding="utf-8")):
                time.sleep(0.05)
            assert msg1["id"] in recv_rebind.read_text(encoding="utf-8")

            listed = {r["id"]: r for r in termlib.listing(root, fresh_links=True, parents={})}
            assert listed[t_new]["agent_id"] == agent_rebind
            assert listed[t_old]["agent_id"] == ""
            assert listed[t_old]["moved_agent"] == agent_rebind
            assert listed[t_old]["moved_to"] == t_new
            assert listed[t_old]["moved_to_label"] == "New"

            assert msgdeliver.occupant_why(root, agent_direct, int(panes[t_direct]["pid"])) == ""
            msg2 = msgledger.add(root, project="alpha", from_agent="cc-00000001", to_agent=agent_direct, text="hello direct exec")
            assert msgdeliver.try_terminal(root, msg2["id"]) == (True, "")
            wait_recv = time.time() + 5
            while time.time() < wait_recv and (not recv_direct.exists() or msg2["id"] not in recv_direct.read_text(encoding="utf-8")):
                time.sleep(0.05)
            assert msg2["id"] in recv_direct.read_text(encoding="utf-8")
        finally:
            termlib.tmux_read(root, "kill-server")


def test_capture_cli_explicit_terminal_override_vs_inherited_env(tmp_path: Path, monkeypatch):
    """capture-cli.py binds an explicit --terminal flag (used by E2E fixtures)
    while still rejecting inherited SP_TERMINAL of a live tab outside ancestors()."""
    import subprocess

    root = tmp_path / "data"
    root.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    sid = "t12345678"
    termlib.put(root, {
        "id": sid, "backend": "plain", "project": "alpha", "label": "Tab",
        "created": "1", "shell_pid": 999999, "shell_pid_started": 0.0,
    })
    cli = Path(__file__).resolve().parents[2] / "scripts" / "hooks" / "capture-cli.py"
    env = {**os.environ, "SP_TERMINAL": sid}

    # Inherited SP_TERMINAL without --terminal: refused because current process is not under shell_pid.
    r1 = subprocess.run(
        [sys.executable, str(cli), "--phase", "full", "--project", "alpha", "--data-root", str(root),
         "--agent", "cc-11111111", "--tool", "claude-code", "--session", "s-env", "--cwd", str(work),
         "--text", "hi", "--agent-text", "ok"],
        env=env, capture_output=True, text=True, check=True,
    )
    assert r1.returncode == 0
    meta1 = json.loads((root / "projects/alpha/chats/cc-11111111/meta.json").read_text(encoding="utf-8"))
    assert not meta1.get("terminal")

    # Explicit --terminal binds the requested tab even when invoked from outside the terminal.
    r2 = subprocess.run(
        [sys.executable, str(cli), "--phase", "full", "--project", "alpha", "--data-root", str(root),
         "--agent", "cc-22222222", "--tool", "claude-code", "--session", "s-flag", "--cwd", str(work),
         "--terminal", sid, "--text", "hi", "--agent-text", "ok"],
        env=env, capture_output=True, text=True, check=True,
    )
    assert r2.returncode == 0
    meta2 = json.loads((root / "projects/alpha/chats/cc-22222222/meta.json").read_text(encoding="utf-8"))
    assert meta2.get("terminal") == sid


@pytest.mark.skipif(os.name == "nt", reason="no tmux on Windows")
@pytest.mark.parametrize("answer,tab", [("silent", "t00000001"), ("error", "t00000001"), ("empty", ""), ("no server", "")])
def test_only_an_answer_of_tmux_takes_a_tab_from_a_chat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str, tab: str) -> None:
    import hashlib
    import subprocess

    if str(_HOOKS) not in sys.path:
        sys.path.insert(0, str(_HOOKS))
    capture = _load("sp_capture_late_tmux", "capture.py")
    root = tmp_path / "data"
    (root / "projects" / "alpha").mkdir(parents=True)
    agent, session = "cc-11112222", "11112222-0000-4000-8000-000000000001"
    _write_rebind_meta(root, agent, {"tool": "claude-code", "session_ref": session, "terminal": "t00000001"})
    termlib.put(root, {"id": "t00000002", "backend": "tmux", "asleep": False})
    termlib.put(root, {"id": "t00000003", "backend": "tmux", "asleep": True})
    sockets = tmp_path / f"tmux-{os.getuid()}"
    sockets.mkdir()
    (sockets / ("sp-" + hashlib.sha1(str(root.resolve()).encode()).hexdigest()[:8])).touch()
    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path))
    monkeypatch.setenv("SP_TERMINAL", "t00000002")
    monkeypatch.setattr("shutil.which", lambda *_a, **_k: "/usr/bin/tmux")

    def run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        if answer == "silent":
            raise subprocess.TimeoutExpired(cmd, 1.0)
        said = {"error": "lost server", "no server": "no server running on /tmp/x"}.get(answer, "")
        return subprocess.CompletedProcess(cmd, 1 if said else 0, "", said)

    monkeypatch.setattr(subprocess, "run", run)

    def recorded(name: str, ref: str) -> str:
        capture.TurnCapture(root, "alpha", name).note_origin("claude-code", ref, str(tmp_path), prompt_hook=True)
        return json.loads((root / "projects/alpha/chats" / name / "meta.json").read_text(encoding="utf-8")).get("terminal") or ""

    assert recorded(agent, session) == tab
    # A chat with no tab yet takes the one its environment names, but not one that sleeps.
    fresh = "t00000002" if tab else ""
    assert recorded("cc-33334444", "33334444-0000-4000-8000-000000000002") == fresh
    monkeypatch.setenv("SP_TERMINAL", "t00000003")
    assert recorded("cc-55556666", "55556666-0000-4000-8000-000000000003") == ""
