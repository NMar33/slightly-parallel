"""Tests for missed Stop-hook recovery through stall.stop_missed and TurnCapture.close_open_turn.

Uses real TurnCapture, termlib.listing / screen_prompt_idle, stall.stop_missed /
stall.stuck_turn / stall.reason, and msgdeliver._check / try_terminal.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest

from backend import chatstore, hookshared, msgdeliver, msgledger, spquotes, stall, tablink, termlib

REPO_ROOT = Path(__file__).resolve().parents[2]
HOOKS_DIR = REPO_ROOT / "scripts" / "hooks"


def _load_capture():
    spec = importlib.util.spec_from_file_location("sp_capture_stop_missed", HOOKS_DIR / "capture.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["sp_capture_stop_missed"] = mod
    spec.loader.exec_module(mod)
    return mod


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch).isoformat(timespec="seconds")


def _reset_caches(monkeypatch) -> None:
    stall.forget()
    monkeypatch.setattr(termlib, "_STARTUP_ANSWERS", {})
    monkeypatch.setattr(termlib, "_PANE_ERRORS", {})
    monkeypatch.setattr(termlib, "_PANE_PERMISSIONS", {})
    monkeypatch.setattr(termlib, "_PANE_PROMPT_IDLE", {})
    termlib._link_cache = (None, 0.0, {})
    termlib._link_meta_cache = (None, {})
    termlib._link_recent_cache = (None, 0.0, {})


def _codex_idle_screen() -> tuple[int, int, str]:
    rule = "─" * 30
    screen = (
        f"• Previous answer\n"
        f"{rule}\n"
        f"› \x1b[2mAsk Codex to do anything\x1b[0m\n"
        f"{rule}\n"
        f"  gpt-5 · /tmp/demo\n"
        f"  \x1b[1m?\x1b[0m for shortcuts\n"
    )
    return 2, 2, screen


def _codex_busy_screen() -> tuple[int, int, str]:
    rule = "─" * 30
    screen = (
        f"• Working (75s • esc to interrupt)\n"
        f"{rule}\n"
        f"› \x1b[2mAsk Codex to do anything\x1b[0m\n"
        f"{rule}\n"
        f"  gpt-5 · /tmp/demo\n"
        f"  \x1b[1m?\x1b[0m for shortcuts\n"
    )
    return 2, 2, screen


def _claude_idle_screen() -> tuple[int, int, str]:
    rule = "─" * 30
    screen = f"Answer finished.\n{rule}\n❯ \n{rule}\n"
    return 2, 2, screen


def _antigravity_idle_with_bg_tasks_screen() -> tuple[int, int, str]:
    rule = "─" * 30
    screen = (
        f"Done.\n"
        f"{rule}\n"
        f"> \n"
        f"{rule}\n"
        f"● [12:00:01] bg-check finished\n"
        f"{rule}\n"
        f"1 task(s) · /tasks\n"
    )
    return 2, 2, screen


def _antigravity_busy_screen() -> tuple[int, int, str]:
    rule = "─" * 30
    screen = (
        f"⢿ Thinking...\n"
        f"{rule}\n"
        f"> \n"
        f"{rule}\n"
        f"esc to cancel\n"
    )
    return 2, 2, screen


def _setup_open_chat(
    root: Path,
    *,
    project: str,
    agent: str,
    tool: str,
    sid: str,
    started_epoch: float,
    prompt_text: str = "check the status",
) -> Path:
    cap_mod = _load_capture()
    cap = cap_mod.TurnCapture(root, project, agent, lock_timeout_s=1.0)
    cap.note_origin(tool=tool, cwd=str(root))
    cap.open_turn(prompt_text, started_at=_iso(started_epoch), snapshot_work=False)
    meta_path = chatstore.folder(root, project, agent) / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["terminal"] = sid
    if tool == "codex":
        meta["prompt_hook"] = True
    meta["last_active"] = _iso(started_epoch)
    meta["pending_started"] = _iso(started_epoch)
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return meta_path


def _wire_fake_tmux(
    monkeypatch,
    root: Path,
    *,
    sid: str,
    agent: str,
    fg: str,
    pid: int,
    activity: float,
    cursor_row: int,
    cursor_col: int,
    screen: str,
    width: int = 120,
) -> None:
    termlib.put(root, {"id": sid, "project": "DEMO", "backend": "tmux", "agent_id": agent})
    monkeypatch.setattr(termlib, "tmux_path", lambda: "/usr/bin/tmux")
    monkeypatch.setattr(
        termlib,
        "tmux_panes",
        lambda _r: {
            sid: {"fg": fg, "activity": activity, "dead": False, "pid": str(pid)},
        },
    )
    monkeypatch.setattr(
        termlib,
        "_read_startup_screens",
        lambda _r, sids: {s: (str(cursor_row), str(cursor_col), screen) for s in sids},
    )
    pane = {
        "id": "%1",
        "session": "$1",
        "fg": fg,
        "pid": str(pid),
        "dead": "0",
        "active": "1",
        "window_active": "1",
        "cursor_x": str(cursor_col),
        "cursor_y": str(cursor_row),
        "width": str(width),
        "linked": "0",
        "sync": "0",
        "input_off": "0",
        "in_mode": "0",
    }
    monkeypatch.setattr(msgdeliver, "_pane", lambda _r, _s: dict(pane))
    monkeypatch.setattr(msgdeliver, "occupant_why", lambda *_a, **_k: "")
    monkeypatch.setattr(msgdeliver, "occupant_from_breadcrumbs", lambda *_a, **_k: "")
    monkeypatch.setattr(tablink, "occupant_from_breadcrumbs", lambda *_a, **_k: "")
    monkeypatch.setattr(msgdeliver, "_clients_owned", lambda *_a, **_k: True)
    monkeypatch.setattr(termlib, "operator_editing", lambda *_a, **_k: False)

    class _Proc:
        returncode = 0

        def __init__(self, stdout: str) -> None:
            self.stdout = stdout
            self.stderr = ""

    def fake_tmux_read(_r, *args):
        if args and args[0] == "capture-pane":
            if "-S" in args:
                idx = args.index("-S")
                start = int(args[idx + 1])
                tail = "\n".join(screen.split("\n")[start:])
                return _Proc(tail)
            return _Proc(screen)
        return _Proc("")

    monkeypatch.setattr(termlib, "tmux_read", fake_tmux_read)


def test_thinking_agent_with_busy_indicator_and_no_children_is_not_closed(tmp_path: Path, monkeypatch) -> None:
    """Mandatory case 1: agent thinking with 0 child processes, busy indicator on
    screen, quiet longer than STOP_MISSED_QUIET_S -> turn stays open."""
    _reset_caches(monkeypatch)
    root = tmp_path / "data"
    agent = "codex-11223344"
    sid = "t11223301"
    now = time.time()
    started = now - 180.0
    meta_path = _setup_open_chat(root, project="DEMO", agent=agent, tool="codex", sid=sid, started_epoch=started)
    row, col, screen = _codex_busy_screen()
    _wire_fake_tmux(
        monkeypatch, root, sid=sid, agent=agent, fg="codex", pid=os.getpid(),
        activity=now - 120.0, cursor_row=row, cursor_col=col, screen=screen,
    )
    monkeypatch.setattr(stall, "turn_processes", lambda *_a, **_k: {})

    assert stall.stuck_turn(root, agent) is None
    _sid, pane, why = msgdeliver._check(root, agent, idle_only=True, terminal_sid=sid)
    assert pane is None and why == msgdeliver.WHY_WORKING
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["pending_turn"] == 1


@pytest.mark.parametrize("way", ["delivery", "restored draft"])
@pytest.mark.parametrize("replaced", [False, True], ids=["alone", "replaced during the search"])
def test_a_turn_stays_open_when_its_agent_is_replaced_during_the_search(
        tmp_path: Path, monkeypatch, way: str, replaced: bool) -> None:
    from contextlib import ExitStack
    from threading import Lock
    from types import SimpleNamespace

    from backend import draftdelivery
    from backend.agentops import freeze

    _reset_caches(monkeypatch)
    root = tmp_path / "data"
    agent = "codex-22334477"
    sid = "t11223313"
    now = time.time()
    meta_path = _setup_open_chat(root, project="DEMO", agent=agent, tool="codex", sid=sid, started_epoch=now - 180.0)
    row, col, screen = _codex_idle_screen()
    _wire_fake_tmux(
        monkeypatch, root, sid=sid, agent=agent, fg="codex", pid=os.getpid(),
        activity=now - 120.0, cursor_row=row, cursor_col=col, screen=screen,
    )
    monkeypatch.setattr(stall, "turn_processes", lambda *_a, **_k: {})
    seen = msgdeliver._pane(root, sid)
    assert seen is not None
    pane = {**seen, "clients": ""}
    monkeypatch.setattr(msgdeliver, "_pane", lambda *_: dict(pane))
    draft = draftdelivery.Candidate(agent, "codex", draftdelivery.pane_identity(pane), 0, "kept draft", 0)
    draftdelivery.save(root, sid, draft, pane, method="screen")
    change = Lock()
    hub = SimpleNamespace(session_change=lambda _sid: change)
    find = stall.stuck_turn

    with ExitStack() as replacement:
        def found(*args):
            stuck = find(*args)
            assert stuck is not None
            if replaced:
                replacement.enter_context(freeze.freeze(hub, sid, "DEMO", root=root))
            return stuck

        monkeypatch.setattr(stall, "stuck_turn", found)
        if way == "delivery":
            msgdeliver._check(root, agent, idle_only=True, terminal_sid=sid)
        else:
            automatic = draftdelivery.AutomaticRestore(0, draftdelivery.pane_identity(pane), 0)
            msgdeliver.restore_draft(root, sid, automatic=automatic)
        turn = json.loads(meta_path.read_text(encoding="utf-8")).get("pending_turn")
        assert turn == (1 if replaced else None)
    assert not freeze.replacing(root, sid)


@pytest.mark.parametrize("listing_took, readable", [(0, True), (5, True), (0, False)],
                         ids=["quick listing", "slow listing", "processes unreadable"])
def test_a_child_started_after_the_shared_table_keeps_the_turn_open(
        tmp_path: Path, monkeypatch, listing_took: int, readable: bool) -> None:
    """The tab list reads one process table for all tabs. A tool the agent starts
    after that read is not in it, and closed a live turn."""
    import psutil

    _reset_caches(monkeypatch)
    root = tmp_path / "data"
    agent = "codex-22334466"
    sid = "t11223312"
    now = time.time()
    meta_path = _setup_open_chat(root, project="DEMO", agent=agent, tool="codex", sid=sid, started_epoch=now - 180.0)
    row, col, screen = _codex_idle_screen()
    _wire_fake_tmux(
        monkeypatch, root, sid=sid, agent=agent, fg="codex", pid=os.getpid(),
        activity=now - 120.0, cursor_row=row, cursor_col=col, screen=screen,
    )
    annotate, children, started = stall.annotate, psutil.Process.children, []

    def after_the_table(data_root, items, links, pids, now_s, *, display):
        assert display.children
        if readable:
            started.append(subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"]))
        annotate(data_root, items, links, pids, now_s - listing_took, display=display)

    def processes(process, recursive=False):
        if not readable:
            raise psutil.AccessDenied(process.pid)
        return children(process, recursive=recursive)

    monkeypatch.setattr(stall, "annotate", after_the_table)
    monkeypatch.setattr(psutil.Process, "children", processes)
    try:
        _sid, pane, why = msgdeliver._check(root, agent, idle_only=True, terminal_sid=sid)
        assert pane is None and why == msgdeliver.WHY_WORKING
        assert json.loads(meta_path.read_text(encoding="utf-8"))["pending_turn"] == 1
    finally:
        for child in started:
            child.kill()
            child.wait(timeout=5)


def test_agent_waiting_on_live_child_process_is_not_closed(tmp_path: Path, monkeypatch) -> None:
    """Mandatory case 2: agent waiting on a long tool (real live child process
    started during the turn) -> turn stays open even when screen is quiet."""
    _reset_caches(monkeypatch)
    root = tmp_path / "data"
    agent = "codex-22334455"
    sid = "t11223302"
    now = time.time()
    started = now - 180.0
    meta_path = _setup_open_chat(root, project="DEMO", agent=agent, tool="codex", sid=sid, started_epoch=started)
    row, col, screen = _codex_idle_screen()
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        _wire_fake_tmux(
            monkeypatch, root, sid=sid, agent=agent, fg="codex", pid=os.getpid(),
            activity=now - 120.0, cursor_row=row, cursor_col=col, screen=screen,
        )
        assert stall.stuck_turn(root, agent) is None
        _sid, pane, why = msgdeliver._check(root, agent, idle_only=True, terminal_sid=sid)
        assert pane is None and why == msgdeliver.WHY_WORKING
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        assert meta["pending_turn"] == 1
    finally:
        child.terminate()
        child.wait(timeout=5)


def test_stop_missed_closes_open_turn_and_delivers_waiting_message(tmp_path: Path, monkeypatch) -> None:
    """Mandatory case 3: Stop missed, screen idle at prompt, 0 child processes,
    quiet > 60s, message waiting -> turn closed with stop_missed and delivered."""
    _reset_caches(monkeypatch)
    root = tmp_path / "data"
    agent = "codex-33445566"
    sender = "cc-99887766"
    sid = "t11223303"
    now = time.time()
    started = now - 180.0
    meta_path = _setup_open_chat(root, project="DEMO", agent=agent, tool="codex", sid=sid, started_epoch=started)
    row, col, screen = _codex_idle_screen()
    _wire_fake_tmux(
        monkeypatch, root, sid=sid, agent=agent, fg="codex", pid=os.getpid(),
        activity=now - 120.0, cursor_row=row, cursor_col=col, screen=screen,
    )
    monkeypatch.setattr(stall, "turn_processes", lambda *_a, **_k: {})

    sent_msg = msgledger.add(root, project="DEMO", from_agent=sender, to_agent=agent, text="please review now")
    typed_rows: list[dict] = []
    monkeypatch.setattr(msgdeliver, "_codex_terminal", lambda _r, _a: sid)
    monkeypatch.setattr(
        msgdeliver,
        "_type",
        lambda _r, _s, _p, msg_row: (typed_rows.append(msg_row), (True, ""))[1],
    )

    ok, why = msgdeliver.try_terminal(root, sent_msg["id"])
    assert ok is True and why == ""
    assert [r["id"] for r in typed_rows] == [sent_msg["id"]]

    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta.get("pending_turn") is None
    chat_md = (chatstore.folder(root, "DEMO", agent) / "chat.md").read_text(encoding="utf-8")
    assert _load_capture().OPEN_TURN_REASONS["stop_missed"] in chat_md


def test_race_live_hook_opens_new_turn_before_close_cas_refuses(tmp_path: Path, monkeypatch) -> None:
    """Mandatory case 4: live hook closes old turn and opens a new turn between
    stall.stuck_turn check and close_open_turn acquiring meta.json.lock -> CAS
    refuses to close the new turn."""
    _reset_caches(monkeypatch)
    root = tmp_path / "data"
    agent = "codex-44556677"
    sid = "t11223304"
    now = time.time()
    started = now - 180.0
    meta_path = _setup_open_chat(root, project="DEMO", agent=agent, tool="codex", sid=sid, started_epoch=started)
    row, col, screen = _codex_idle_screen()
    _wire_fake_tmux(
        monkeypatch, root, sid=sid, agent=agent, fg="codex", pid=os.getpid(),
        activity=now - 120.0, cursor_row=row, cursor_col=col, screen=screen,
    )
    monkeypatch.setattr(stall, "turn_processes", lambda *_a, **_k: {})

    stuck = stall.stuck_turn(root, agent)
    assert stuck is not None and stuck["turn"] == 1

    # Simulate a live UserPromptSubmit hook landing AFTER stuck_turn observed
    # turn 1, right before _close_turn acquires meta.json.lock (open_turn takes
    # only meta.json.lock, so it commits turn 2 while closer holds capture-stamps).
    cap_mod = _load_capture()
    closer = cap_mod.TurnCapture(root, "DEMO", agent, lock_timeout_s=1.0)
    orig_close_turn = closer._close_turn

    def race_then_close(*args, **kwargs):
        live = cap_mod.TurnCapture(root, "DEMO", agent, lock_timeout_s=1.0)
        live.open_turn("Brand new operator prompt", started_at=_iso(now), snapshot_work=False)
        return orig_close_turn(*args, **kwargs)

    monkeypatch.setattr(closer, "_close_turn", race_then_close)
    closed = closer.close_open_turn(
        reason="stop_missed",
        expected_turn=stuck["turn"],
        expected_started=stuck["started"],
    )
    assert closed is False

    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["pending_turn"] == 2
    assert meta["pending_user_text"] == "Brand new operator prompt"


def test_antigravity_idle_with_background_tasks_and_busy_distinction(tmp_path: Path, monkeypatch) -> None:
    """Antigravity empty prompt with background-task footer counts as prompt_idle
    when not busy (while active spinner/esc-to-cancel is never prompt_idle)."""
    _reset_caches(monkeypatch)
    r_idle, c_idle, s_idle = _antigravity_idle_with_bg_tasks_screen()
    r_busy, c_busy, s_busy = _antigravity_busy_screen()
    assert termlib.screen_prompt_idle(s_idle, "antigravity", r_idle, c_idle) is True
    assert termlib.screen_prompt_idle(s_busy, "antigravity", r_busy, c_busy) is False


def test_unknown_inputs_and_pending_spool_never_close_open_turn(tmp_path: Path, monkeypatch) -> None:
    """Every unknown (unreadable process table, no screen probe / Windows plain
    terminal, pending capture spool, or busy meta lock) fails closed."""
    _reset_caches(monkeypatch)
    now = 1_800_000_000.0
    link = {
        "agent_id": "codex-55667788",
        "project": "DEMO",
        "last_active": _iso(now - 300),
        "last_stop": "",
        "pending_turn": 3,
        "pending_started": _iso(now - 300),
        "helper": False,
    }
    base_item = {
        "id": "t-unk",
        "agent_id": "codex-55667788",
        "state": "waiting",
        "last_output": now - 300,
        "prompt_idle": True,
    }
    # 1. Process table unreadable -> None
    assert stall.stop_missed(base_item, link=link, now=now, processes=lambda *_a: None) is None
    # 2. Missing screen probe (Windows plain terminal) -> None
    plain_item = {k: v for k, v in base_item.items() if k != "prompt_idle"}
    assert stall.stop_missed(plain_item, link=link, now=now, processes=lambda *_a: {}) is None
    # 3. Pending capture spool -> None
    assert stall.stop_missed(base_item, link=link, now=now, processes=lambda *_a: {}, has_pending_spool=True) is None
    # 4. Under STOP_MISSED_QUIET_S -> None
    recent_item = {**base_item, "last_output": now - 10}
    assert stall.stop_missed(recent_item, link=link, now=now, processes=lambda *_a: {}) is None
    # 5. All positive proofs present -> confirmed
    confirmed = stall.stop_missed(base_item, link=link, now=now, processes=lambda *_a: {})
    assert confirmed is not None and confirmed["turn"] == 3

    # 6. stall.reason with missed Stop + waiting message >= QUIET_S -> asleep(message_waits)
    long_quiet_item = {**base_item, "last_output": now - stall.QUIET_S - 10}
    got = stall.reason(
        long_quiet_item,
        link=link,
        now=now,
        offline_since=None,
        waiting_since=now - stall.QUIET_S - 5,
        processes=lambda *_a: {},
    )
    assert got is not None and got["code"] == "asleep" and got["why"] == "message_waits"

    # 7. close_open_turn(reason="stop_missed") does NOT spool if meta.json.lock is held by an active hook.
    root = tmp_path / "lock-data"
    agent = "cc-66778899"
    meta_path = _setup_open_chat(root, project="DEMO", agent=agent, tool="claude-code", sid="t11223305", started_epoch=now - 300)
    cap_mod = _load_capture()
    closer = cap_mod.TurnCapture(root, "DEMO", agent, lock_timeout_s=0.05)
    with hookshared.lock_file(hookshared.lock_path(meta_path), timeout_s=1.0) as (_, held):
        assert held
        assert closer.close_open_turn(reason="stop_missed", expected_turn=1, expected_started=_iso(now - 300)) is False
    spool_dir = chatstore.folder(root, "DEMO", agent) / hookshared.PENDING_CAPTURE_DIR
    assert not spool_dir.exists() or not list(spool_dir.glob("*.json"))


def test_claude_missed_stop_closes_before_delivery(tmp_path: Path, monkeypatch) -> None:
    """Claude Code open turn with missed Stop recovers via stall + close_open_turn
    so a later agent message starts cleanly instead of attaching to a stale turn."""
    _reset_caches(monkeypatch)
    root = tmp_path / "data"
    agent = "cc-77889900"
    sid = "t11223306"
    now = time.time()
    started = now - 180.0
    meta_path = _setup_open_chat(root, project="DEMO", agent=agent, tool="claude-code", sid=sid, started_epoch=started)
    row, col, screen = _claude_idle_screen()
    _wire_fake_tmux(
        monkeypatch, root, sid=sid, agent=agent, fg="claude", pid=os.getpid(),
        activity=now - 120.0, cursor_row=row, cursor_col=col, screen=screen,
    )
    monkeypatch.setattr(stall, "turn_processes", lambda *_a, **_k: {})

    got_sid, pane, why = msgdeliver._check(root, agent, idle_only=False)
    assert got_sid == sid and pane is not None and why == ""
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta.get("pending_turn") is None


def test_unreadable_pending_spool_blocks_stop_missed_and_preserves_spooled_answer(
    tmp_path: Path, monkeypatch,
) -> None:
    """When pending-capture/ raises PermissionError, stall fails closed (None),
    close_stuck_turn refuses to close, and draining once access returns writes
    the real spooled answer exactly once."""
    _reset_caches(monkeypatch)
    now = 1_800_000_000.0
    started = now - 300.0
    root = tmp_path / "perm-data"
    agent = "cc-88990011"
    sid = "t11223307"
    meta_path = _setup_open_chat(root, project="DEMO", agent=agent, tool="claude-code", sid=sid, started_epoch=started)
    folder = chatstore.folder(root, "DEMO", agent)
    spool_dir = folder / hookshared.PENDING_CAPTURE_DIR
    cap_mod = _load_capture()
    cap = cap_mod.TurnCapture(root, "DEMO", agent, lock_timeout_s=0.05)

    # Create a real spooled close while meta.json.lock is held.
    with hookshared.lock_file(hookshared.lock_path(meta_path), timeout_s=1.0) as (_, held):
        assert held
        cap.complete_turn("real synthetic answer")
    assert len(hookshared.pending_spool_files(folder)) == 1

    link = {
        "agent_id": agent,
        "project": "DEMO",
        "last_active": _iso(started),
        "last_stop": "",
        "pending_turn": 1,
        "pending_started": _iso(started),
        "helper": False,
    }
    assert stall._has_pending_spool(root, link) is True

    # Simulate temporary PermissionError on pending-capture/ only.
    real_scandir = os.scandir

    def denied_scandir(path="."):
        if os.fspath(path) == os.fspath(spool_dir):
            raise PermissionError(13, "Permission denied", os.fspath(path))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", denied_scandir)
    spool_state = stall._has_pending_spool(root, link)
    assert spool_state is None

    item = {
        "id": sid,
        "agent_id": agent,
        "state": "waiting",
        "last_output": now - 300.0,
        "prompt_idle": True,
    }
    assert stall.stop_missed(
        item, link=link, now=now, processes=lambda *_a: {}, has_pending_spool=spool_state,
    ) is None

    # Even a direct closer call must refuse while pending-capture/ is unreadable.
    stuck = {
        "agent_id": agent,
        "project": "DEMO",
        "turn": 1,
        "started": _iso(started),
        "since": _iso(started),
        "sid": sid,
    }
    assert msgdeliver.close_stuck_turn(root, stuck) is False
    meta_mid = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta_mid.get("pending_turn") == 1

    # Restore access and drain: the real spooled answer lands exactly once.
    monkeypatch.setattr(os, "scandir", real_scandir)
    assert len(hookshared.pending_spool_files(folder)) == 1
    assert cap.drain_spool() == 1
    assert hookshared.pending_spool_files(folder) == []

    meta_after = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta_after.get("pending_turn") is None
    chat_md = (folder / "chat.md").read_text(encoding="utf-8")
    assert chat_md.count("real synthetic answer") == 1
    assert cap_mod.OPEN_TURN_REASONS["stop_missed"] not in chat_md


def test_under_lock_spool_recheck_refuses_stop_missed_and_preserves_answer(
    tmp_path: Path, monkeypatch,
) -> None:
    """If a spooled close arrives after outer checks but before _close_turn
    acquires meta.json.lock, the under-lock recheck refuses stop_missed."""
    _reset_caches(monkeypatch)
    now = 1_800_000_000.0
    started = now - 300.0
    root = tmp_path / "race-spool-data"
    agent = "cc-99001122"
    sid = "t11223308"
    meta_path = _setup_open_chat(root, project="DEMO", agent=agent, tool="claude-code", sid=sid, started_epoch=started)
    folder = chatstore.folder(root, "DEMO", agent)
    cap_mod = msgdeliver._capture_module()
    assert cap_mod is not None

    # Inject a real spooled close right as _close_turn enters meta.json.lock.
    orig_close_turn = cap_mod.TurnCapture._close_turn
    injected = {"done": False}

    def spool_before_lock(self, *args, **kwargs):
        if not injected["done"]:
            injected["done"] = True
            self._spool_event("close", {
                "agent_text": "late spooled synthetic answer",
                "close_if_missing": True,
                "ended_at": _iso(now - 5.0),
            })
        return orig_close_turn(self, *args, **kwargs)

    monkeypatch.setattr(cap_mod.TurnCapture, "_close_turn", spool_before_lock)

    stuck = {
        "agent_id": agent,
        "project": "DEMO",
        "turn": 1,
        "started": _iso(started),
        "since": _iso(started),
        "sid": sid,
    }
    assert msgdeliver.close_stuck_turn(root, stuck) is False
    assert injected["done"] is True
    assert json.loads(meta_path.read_text(encoding="utf-8")).get("pending_turn") == 1

    monkeypatch.setattr(cap_mod.TurnCapture, "_close_turn", orig_close_turn)
    cap = cap_mod.TurnCapture(root, "DEMO", agent)
    assert cap.drain_spool() == 1
    assert hookshared.pending_spool_files(folder) == []
    assert json.loads(meta_path.read_text(encoding="utf-8")).get("pending_turn") is None
    chat_md = (folder / "chat.md").read_text(encoding="utf-8")
    assert chat_md.count("late spooled synthetic answer") == 1
    assert cap_mod.OPEN_TURN_REASONS["stop_missed"] not in chat_md


def test_real_complete_turn_after_last_lock_check_replaces_placeholder_without_bleeding(
    tmp_path: Path, monkeypatch,
) -> None:
    """When a real complete_turn races past the final under-lock spool check
    (inside _close_turn_locked), its spooled close replaces Turn 1's synthetic
    stop_missed placeholder exactly once and never bleeds into Turn 2."""
    _reset_caches(monkeypatch)
    now = 1_800_000_000.0
    started = now - 300.0
    root = tmp_path / "post-check-race"
    agent = "cc-11220033"
    sid = "t11223309"
    meta_path = _setup_open_chat(root, project="DEMO", agent=agent, tool="claude-code", sid=sid, started_epoch=started)
    folder = chatstore.folder(root, "DEMO", agent)
    cap_mod = msgdeliver._capture_module()
    assert cap_mod is not None

    orig_locked = cap_mod.TurnCapture._close_turn_locked
    raced = {"done": False}

    real_answer = "real synthetic answer with enough distinct words to populate the quote index cleanly"
    turn2_prompt = "Next operator question with enough distinct words so quote indexing records its byte offset"

    def race_real_stop_inside_locked(self, meta, *args, **kwargs):
        if not raced["done"] and kwargs.get("synthetic_reason") == "stop_missed":
            raced["done"] = True
            # capture-stamps.lock and meta.json.lock are already held by close_stuck_turn;
            # a real Stop hook times out and spools its genuine answer.
            real_stop = cap_mod.TurnCapture(root, "DEMO", agent, lock_timeout_s=0.05)
            real_stop.complete_turn(real_answer)
        return orig_locked(self, meta, *args, **kwargs)

    monkeypatch.setattr(cap_mod.TurnCapture, "_close_turn_locked", race_real_stop_inside_locked)

    stuck = {
        "agent_id": agent,
        "project": "DEMO",
        "turn": 1,
        "started": _iso(started),
        "since": _iso(started),
        "sid": sid,
    }
    assert msgdeliver.close_stuck_turn(root, stuck) is True
    assert raced["done"] is True
    assert len(hookshared.pending_spool_files(folder)) == 1
    assert json.loads(meta_path.read_text(encoding="utf-8")).get("pending_turn") is None

    monkeypatch.setattr(cap_mod.TurnCapture, "_close_turn_locked", orig_locked)

    # Even if Turn 2 opens before the spooled close for Turn 1 drains, draining
    # replaces Turn 1's placeholder in place and leaves Turn 2 open and clean.
    cap = cap_mod.TurnCapture(root, "DEMO", agent)
    with cap._meta_lock():
        m = cap._load_meta()
        cap._apply_open_locked(m, turn2_prompt, started_at=_iso(now - 2.0))
    assert json.loads(meta_path.read_text(encoding="utf-8")).get("pending_turn") == 2

    assert cap.drain_spool() == 1
    assert hookshared.pending_spool_files(folder) == []

    def _journal_turns(filename: str) -> list[int]:
        p = folder / filename
        if not p.is_file():
            return []
        return [int(json.loads(ln)["turn"]) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]

    # Replacing Turn 1's synthetic placeholder must not duplicate turns.jsonl or work.jsonl rows.
    assert _journal_turns("turns.jsonl") == [1]
    assert _journal_turns("work.jsonl") == [1]

    meta_mid = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta_mid.get("pending_turn") == 2
    assert meta_mid.get("pending_user_text") == turn2_prompt
    assert not meta_mid.get("synthetic_closes")

    # Turn 2 still completes cleanly at the updated chat_bytes boundary with no bleed.
    cap.complete_turn("second turn answer")
    meta_end = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta_end.get("pending_turn") is None
    assert not meta_end.get("capture_gaps")
    assert _journal_turns("turns.jsonl") == [1, 2]
    assert _journal_turns("work.jsonl") == [1, 2]

    chat_md = (folder / "chat.md").read_text(encoding="utf-8")
    assert chat_md.count(real_answer) == 1
    assert chat_md.count("second turn answer") == 1
    assert cap_mod.OPEN_TURN_REASONS["stop_missed"] not in chat_md
    turn1_part, _, turn2_part = chat_md.partition("## Turn 2")
    assert real_answer in turn1_part
    assert real_answer not in turn2_part
    assert "second turn answer" in turn2_part

    # Quote index offsets stay byte-exact for both Turn 1's replaced answer and shifted Turn 2 prompt.
    qidx_path = folder / spquotes.QUOTE_INDEX_FILE
    qrows = [json.loads(ln) for ln in qidx_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    by_key = {(int(r["t"]), str(r["r"])): r for r in qrows}
    assert (1, "a") in by_key and (2, "u") in by_key
    assert real_answer in spquotes._read_chat_slice(folder / "chat.md", by_key[(1, "a")]["o"], by_key[(1, "a")]["n"], "agent")
    assert turn2_prompt in spquotes._read_chat_slice(folder / "chat.md", by_key[(2, "u")]["o"], by_key[(2, "u")]["n"], "user")


def test_duplicate_codex_turn_id_does_not_overwrite_later_synthetic_close_and_journals_stay_unique(
    tmp_path: Path, monkeypatch,
) -> None:
    """Replaying an already-recorded codex_turn_id after Turn 2 was closed with
    stop_missed leaves Turn 2's placeholder intact so the genuine Turn 2 answer
    replaces it once, and both turns.jsonl and work.jsonl stay [1, 2]."""
    _reset_caches(monkeypatch)
    now = 1_800_000_000.0
    started1 = now - 600.0
    started2 = now - 300.0
    root = tmp_path / "codex-dup-synthetic"
    agent = "codex-22334455"
    sid = "t11223310"
    meta_path = _setup_open_chat(root, project="DEMO", agent=agent, tool="codex", sid=sid, started_epoch=started1)
    folder = chatstore.folder(root, "DEMO", agent)
    cap_mod = msgdeliver._capture_module()
    assert cap_mod is not None
    cap = cap_mod.TurnCapture(root, "DEMO", agent)

    cap.complete_turn("answer number one", codex_turn_id="turn-A")
    cap.open_turn("second operator question", started_at=_iso(started2), snapshot_work=False)

    stuck = {
        "agent_id": agent,
        "project": "DEMO",
        "turn": 2,
        "started": _iso(started2),
        "since": _iso(started2),
        "sid": sid,
    }
    assert msgdeliver.close_stuck_turn(root, stuck) is True

    # 1. Duplicate Stop from Turn 1 (known codex_turn_id) must be ignored.
    cap.complete_turn("answer number one", codex_turn_id="turn-A")
    # 2. A stale Stop with ended_at before Turn 2 started must also be ignored.
    cap.complete_turn("stale pre-turn-2 answer", ended_at=_iso(started2 - 10.0))

    meta_mid = json.loads(meta_path.read_text(encoding="utf-8"))
    assert len(meta_mid.get("synthetic_closes") or []) == 1
    assert cap_mod.OPEN_TURN_REASONS["stop_missed"] in (folder / "chat.md").read_text(encoding="utf-8")

    # 3. Genuine Turn 2 answer replaces Turn 2's placeholder cleanly.
    cap.complete_turn("real second answer", codex_turn_id="turn-B")

    meta_end = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta_end.get("pending_turn") is None
    assert not meta_end.get("synthetic_closes")
    assert "turn-A" in (meta_end.get("codex_turn_ids") or [])
    assert "turn-B" in (meta_end.get("codex_turn_ids") or [])

    chat_md = (folder / "chat.md").read_text(encoding="utf-8")
    assert chat_md.count("answer number one") == 1
    assert chat_md.count("real second answer") == 1
    assert "stale pre-turn-2 answer" not in chat_md
    assert cap_mod.OPEN_TURN_REASONS["stop_missed"] not in chat_md
    turn1_part, _, turn2_part = chat_md.partition("## Turn 2")
    assert "answer number one" in turn1_part
    assert "answer number one" not in turn2_part
    assert "real second answer" in turn2_part

    def _journal_turns(filename: str) -> list[int]:
        p = folder / filename
        return [int(json.loads(ln)["turn"]) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]

    assert _journal_turns("turns.jsonl") == [1, 2]
    assert _journal_turns("work.jsonl") == [1, 2]
