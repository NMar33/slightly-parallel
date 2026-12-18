"""Capture lock contention, unified spool replay, restore turnstile, and mid-turn grant preservation."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from backend import chatmove, hookshared, messagedb, msgdeliver, msgledger, undolib, watcher
from backend.csvio import read_rows
from backend.db import ViewStore
from tests.conftest import make_task
from tests.test_capture import capture
from tests.test_membership_tools import A, world  # noqa: F401

HOOK_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "hooks" / "claude-code-capture.py"


def _run_hook(data_root: Path, project: str, payload: dict, *, tool: str = "claude-code") -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(HOOK_SCRIPT), "--project", project, "--data-root", str(data_root), "--tool", tool],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        check=True,
        timeout=30,
    )


def _chat_folder(root: Path, project: str, session_id: str, prefix: str = "cc") -> Path:
    return root / "projects" / project / "chats" / f"{prefix}-{session_id[:8]}"


@pytest.mark.skipif(os.name == "nt", reason="POSIX flock shared lock semantics")
def test_restore_lock_allows_parallel_hooks_and_blocks_new_hooks_for_restore(tmp_path: Path):
    messagedb.initialize(tmp_path)

    entered = threading.Barrier(4)
    release_hooks = threading.Event()
    hook_errors: list[BaseException] = []

    def reader() -> None:
        try:
            with msgledger.hook_restore_lock(tmp_path, timeout=2.0):
                entered.wait(timeout=2.0)
                release_hooks.wait(timeout=3.0)
        except BaseException as exc:  # noqa: BLE001
            hook_errors.append(exc)

    threads = [threading.Thread(target=reader) for _ in range(4)]
    for t in threads:
        t.start()

    # Wait until all 4 hooks simultaneously hold LOCK_SH (proves no mutual blocking).
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and not hook_errors:
        if entered.n_waiting == 0:
            break
        time.sleep(0.01)
    assert not hook_errors

    # Start backup restore (exclusive=True): it must acquire gate immediately and block new hooks.
    restore_acquired = threading.Event()
    restore_done = threading.Event()

    def run_restore() -> None:
        with msgledger.hook_restore_lock(tmp_path, timeout=3.0, exclusive=True):
            restore_acquired.set()
            time.sleep(0.05)
        restore_done.set()

    rt = threading.Thread(target=run_restore)
    rt.start()
    time.sleep(0.05)  # allow restore to claim gate LOCK_EX while hooks hold lock LOCK_SH

    # A new hook arriving while restore waits must NOT starve restore (blocked at gate).
    with pytest.raises(msgledger.LedgerBusy):
        with msgledger.hook_restore_lock(tmp_path, timeout=0.05):
            pass

    assert not restore_acquired.is_set()
    release_hooks.set()
    for t in threads:
        t.join(timeout=3.0)
    rt.join(timeout=3.0)
    assert restore_acquired.is_set()
    assert restore_done.is_set()
    assert not hook_errors


def test_prompt_hook_spools_without_delay_when_meta_locked_and_stop_replays(tmp_path: Path):
    root = tmp_path / "data"
    root.mkdir()
    messagedb.initialize(root)
    session_id = "11112222-3333-4444-5555-666677778888"
    folder = _chat_folder(root, "DEMO", session_id)
    folder.mkdir(parents=True)
    meta_path = folder / "meta.json"
    meta_path.write_text(json.dumps({"agent_id": f"cc-{session_id[:8]}", "project": "DEMO", "message_count": 0}), encoding="utf-8")

    # Hold meta.json.lock while UserPromptSubmit runs: hook must stay fast and spool instead of losing the prompt.
    with hookshared.locked(meta_path, timeout_s=1.0) as held:
        assert held
        started = time.monotonic()
        res = _run_hook(root, "DEMO", {
            "hook_event_name": "UserPromptSubmit",
            "session_id": session_id,
            "cwd": str(tmp_path),
            "prompt": "Keep this prompt even under lock contention",
            "transcript_path": "",
        })
        elapsed = time.monotonic() - started

    assert "capture failed" not in res.stdout
    assert "capture failed" not in res.stderr
    assert elapsed < 2.0
    spool_dir = folder / hookshared.PENDING_CAPTURE_DIR
    spool_files = list(spool_dir.glob("*.json"))
    assert len(spool_files) == 1

    # Next Stop hook drains the spooled prompt first, then closes turn 1 cleanly.
    _run_hook(root, "DEMO", {
        "hook_event_name": "Stop",
        "session_id": session_id,
        "cwd": str(tmp_path),
        "last_assistant_message": "Reply after spooled prompt",
        "transcript_path": "",
    })

    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    chat = (folder / "chat.md").read_text(encoding="utf-8")
    assert meta["message_count"] == 1
    assert meta.get("pending_turn") is None
    assert "Keep this prompt even under lock contention" in chat
    assert "Reply after spooled prompt" in chat
    assert list(spool_dir.glob("*.json")) == []


def test_stop_spools_when_locked_and_server_drain_replays_start_and_end(tmp_path: Path):
    root = tmp_path / "data"
    root.mkdir()
    messagedb.initialize(root)
    agent = "cc-aa11bb22"
    cap = capture.TurnCapture(root, "DEMO", agent, lock_timeout_s=0.05)
    cap._ensure_folder()
    meta_path = cap.meta_path
    meta_path.write_text(json.dumps({"agent_id": agent, "project": "DEMO", "message_count": 0}), encoding="utf-8")

    with hookshared.locked(meta_path, timeout_s=1.0) as held:
        assert held
        cap.open_turn("Prompt under full lock", session_ref="sess-1", snapshot_work=False)
        cap.complete_turn("Answer under full lock", close_if_missing=True)

    spool_dir = cap.folder / hookshared.PENDING_CAPTURE_DIR
    assert len(list(spool_dir.glob("*.json"))) == 2

    # Server reconciliation drains both spooled events in order.
    drained = msgdeliver.drain_capture_spools(root)
    assert drained == 2
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    chat = cap.chat_path.read_text(encoding="utf-8")
    turns = [json.loads(line) for line in (cap.folder / "turns.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    assert meta["message_count"] == 1
    assert meta.get("pending_turn") is None
    assert "Prompt under full lock" in chat
    assert "Answer under full lock" in chat
    assert len(turns) == 1 and turns[0]["turn"] == 1
    assert list(spool_dir.glob("*.json")) == []


def test_spool_replay_is_idempotent_across_crash_and_concurrent_hooks(tmp_path: Path):
    root = tmp_path / "data"
    root.mkdir()
    messagedb.initialize(root)
    agent = "cc-bb22cc33"
    cap = capture.TurnCapture(root, "DEMO", agent, lock_timeout_s=0.05)
    cap._ensure_folder()
    cap.meta_path.write_text(json.dumps({"agent_id": agent, "project": "DEMO", "message_count": 0}), encoding="utf-8")

    with hookshared.locked(cap.meta_path, timeout_s=1.0) as held:
        assert held
        cap.open_turn("Single prompt", session_ref="sess-2", snapshot_work=False)

    spool_dir = cap.folder / hookshared.PENDING_CAPTURE_DIR
    spool_file = next(spool_dir.glob("*.json"))
    saved_bytes = spool_file.read_bytes()

    # First replay applies the spooled prompt and unlinks the file.
    drainer = capture.TurnCapture(root, "DEMO", agent, lock_timeout_s=1.0)
    assert drainer.drain_spool() == 1

    # Simulate a crash between meta.json commit and spool unlink by restoring the exact file.
    spool_file.write_bytes(saved_bytes)
    assert drainer.drain_spool() == 1

    # Also test two concurrent hooks racing to drain a newly spooled Stop event.
    with hookshared.locked(cap.meta_path, timeout_s=1.0) as held:
        assert held
        cap.complete_turn("Single answer", close_if_missing=True)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futs = [
            pool.submit(capture.TurnCapture(root, "DEMO", agent, lock_timeout_s=1.0).drain_spool)
            for _ in range(2)
        ]
        results = [f.result() for f in futs]

    assert sum(results) >= 1
    meta = json.loads(cap.meta_path.read_text(encoding="utf-8"))
    chat = cap.chat_path.read_text(encoding="utf-8")
    assert meta["message_count"] == 1
    assert meta.get("pending_turn") is None
    assert chat.count("## Turn 1 ·") == 1
    assert chat.count("Single prompt") == 1
    assert chat.count("Single answer") == 1
    assert list(spool_dir.glob("*.json")) == []


def test_stop_hook_survives_busy_message_claim_lock(tmp_path: Path):
    root = tmp_path / "data"
    root.mkdir()
    messagedb.initialize(root)
    session_id = "22223333-4444-5555-6666-777788889999"
    agent = f"cc-{session_id[:8]}"
    _run_hook(root, "DEMO", {
        "hook_event_name": "UserPromptSubmit",
        "session_id": session_id,
        "cwd": str(tmp_path),
        "prompt": "Operator question",
        "transcript_path": "",
    })
    msgledger.add(root, project="DEMO", from_agent="cc-peer0001", to_agent=agent, text="Waiting note")

    # Hold the per-agent message claim lock for longer than the Stop ledger timeout via a short-timeout cap,
    # or verify real Stop closes the turn even when stop_notice raises LedgerBusy.
    claim_path = root / ".message-claims" / agent
    claim_path.parent.mkdir(exist_ok=True)
    with hookshared.locked(claim_path, timeout_s=1.0) as held:
        assert held
        # Run real Stop hook in a background thread? Even simpler: Stop waits up to 3s for ledger, then degrades cleanly.
        res = _run_hook(root, "DEMO", {
            "hook_event_name": "Stop",
            "session_id": session_id,
            "cwd": str(tmp_path),
            "last_assistant_message": "Answer survives ledger contention",
            "transcript_path": "",
        })

    assert "this turn was not recorded" not in res.stderr
    folder = _chat_folder(root, "DEMO", session_id)
    meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    chat = (folder / "chat.md").read_text(encoding="utf-8")
    assert meta.get("pending_turn") is None
    assert "Answer survives ledger contention" in chat


def test_mid_turn_agent_message_preserves_operator_turn_and_due_grant(world, tmp_path: Path):  # noqa: F811
    tool, client, root = world
    messagedb.initialize(root)
    task = make_task(client, "Scheduled item", project="ALPHA")
    # world's agent A has agent_id "cc-aaaa1111".
    session_id = "aaaa1111-1111-2222-3333-444444444444"
    agent = f"cc-{session_id[:8]}"
    assert agent == A
    transcript = tmp_path / f"{session_id}.jsonl"
    transcript.write_text("", encoding="utf-8")

    # 1. Real UserPromptSubmit opens operator turn 1 with #due.
    _run_hook(root, "ALPHA", {
        "hook_event_name": "UserPromptSubmit",
        "session_id": session_id,
        "cwd": str(root),
        "prompt": f"#due {task} schedule for 2026-12-22",
        "transcript_path": str(transcript),
    })
    folder = _chat_folder(root, "ALPHA", session_id)
    meta_before = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    assert meta_before["pending_turn"] == 1

    # 2. Another agent sends a message that lands via terminal while operator turn 1 is still open.
    msg = msgledger.add(root, project="ALPHA", from_agent="cc-peer0002", to_agent=agent, text="Status update")
    wake = msgledger.wake_text(msg)
    wake_res = _run_hook(root, "ALPHA", {
        "hook_event_name": "UserPromptSubmit",
        "session_id": session_id,
        "cwd": str(root),
        "prompt": wake,
        "transcript_path": str(transcript),
    })

    # Operator turn 1 must remain open and untouched; message must still be landed and announced.
    meta_mid = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    chat_mid = (folder / "chat.md").read_text(encoding="utf-8")
    assert meta_mid["pending_turn"] == 1
    assert meta_mid["message_count"] == 1
    assert "## Turn 2" not in chat_mid
    assert capture.OPEN_TURN_REASONS["overtaken"] not in chat_mid
    assert msg["id"] in wake_res.stdout

    msgledger.reconcile(root, actor=agent)
    landed = msgledger.find(root, msg["id"])
    assert landed is not None and landed["landed_at"] and landed["landed_turn"] == "1"

    # 3. Calling task_due for turn 1 must succeed despite the mid-turn agent message.
    store = ViewStore(root)
    from backend import duelib, sudolib
    applied = duelib.apply(
        store,
        sudolib.Chat(agent=agent, project="ALPHA", session_ref=session_id),
        1,
        [{"id": task, "due_date": "2026-12-22"}],
    )
    assert applied["turn"] == 1
    rows = {r["id"]: r for r in read_rows(root / "tasks.csv")}
    assert rows[task]["due_date"] == "2026-12-22"

    # 4. A real new operator message still closes turn 1 as overtaken and opens turn 2.
    _run_hook(root, "ALPHA", {
        "hook_event_name": "UserPromptSubmit",
        "session_id": session_id,
        "cwd": str(root),
        "prompt": "Follow-up from operator",
        "transcript_path": str(transcript),
    })
    meta_after = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    chat_after = (folder / "chat.md").read_text(encoding="utf-8")
    assert meta_after["pending_turn"] == 2
    assert "## Turn 2 ·" in chat_after
    assert capture.OPEN_TURN_REASONS["overtaken"] in chat_after


def test_mid_turn_agent_message_preserves_standalone_sudo_grant(world, tmp_path: Path):  # noqa: F811
    _tool, client, root = world
    messagedb.initialize(root)
    task = make_task(client, "Sudo target", project="ALPHA")
    session_id = "aaaa1111-1111-2222-3333-444444444444"
    agent = f"cc-{session_id[:8]}"
    assert agent == A
    transcript = tmp_path / f"{session_id}.jsonl"
    transcript.write_text("", encoding="utf-8")

    _run_hook(root, "ALPHA", {
        "hook_event_name": "UserPromptSubmit",
        "session_id": session_id,
        "cwd": str(root),
        "prompt": "Please propose priority change",
        "transcript_path": str(transcript),
    })
    _run_hook(root, "ALPHA", {
        "hook_event_name": "Stop",
        "session_id": session_id,
        "cwd": str(root),
        "last_assistant_message": "Proposed",
        "transcript_path": str(transcript),
    })
    store = ViewStore(root)
    from backend import sudolib
    chat = sudolib.Chat(agent=agent, project="ALPHA", session_ref=session_id)
    sudolib.propose(store, chat, [{"task": task, "field": "priority", "from": "", "to": "high", "reason": "urgent"}])

    # Operator sends standalone #sudo, then a peer agent wake lands mid-turn before capture_outcome checks it.
    _run_hook(root, "ALPHA", {
        "hook_event_name": "UserPromptSubmit",
        "session_id": session_id,
        "cwd": str(root),
        "prompt": "#sudo",
        "transcript_path": str(transcript),
    })
    peer_msg = msgledger.add(root, project="ALPHA", from_agent="cc-peer0004", to_agent=agent, text="FYI")
    _run_hook(root, "ALPHA", {
        "hook_event_name": "UserPromptSubmit",
        "session_id": session_id,
        "cwd": str(root),
        "prompt": msgledger.wake_text(peer_msg),
        "transcript_path": str(transcript),
    })

    store.rebuild()
    out = sudolib.capture_outcome(store, chat, 2)
    assert out["state"] == "applied"
    rows = {r["id"]: r for r in read_rows(root / "tasks.csv")}
    assert rows[task]["priority"] == "p1"


def test_undo_ignores_inter_agent_message_turn_between_propose_and_confirm(world):  # noqa: F811
    tool, client, root = world
    messagedb.initialize(root)
    task = make_task(client, "Mistake task", project="ALPHA")
    cap = capture.TurnCapture(root, "ALPHA", A)
    cap.note_origin("claude-code", "session-a")

    cap.open_turn("#undo wrong task created", session_ref="session-a", snapshot_work=False)
    cap.complete_turn("Which one?", close_if_missing=True)
    store = ViewStore(root)
    undolib.propose(store, A, [task])

    # An inter-agent message arrives while chat is idle (opening a <sp-message> turn) before #undo-yes.
    peer_msg = msgledger.add(root, project="ALPHA", from_agent="cc-peer0003", to_agent=A, text="Ping")
    cap.open_turn(msgledger.wake_text(peer_msg), session_ref="session-a", snapshot_work=False)
    cap.complete_turn("Noted peer", close_if_missing=True)

    # Operator confirms with #undo-yes on the next operator turn: must NOT be cancelled by peer turn.
    cap.open_turn("#undo-yes", session_ref="session-a", snapshot_work=False)
    store.rebuild()
    result = undolib.apply(store, A)
    assert any(item["id"] == task for item in result["archived"])


def test_inbox_short_tx_and_waiting_uses_partial_indexes(tmp_path: Path):
    messagedb.initialize(tmp_path)
    m1 = msgledger.add(tmp_path, project="DEMO", from_agent="cc-sender01", to_agent="cc-recv0001", text="First")
    m2 = msgledger.add(tmp_path, project="DEMO", from_agent="cc-sender01", to_agent="cc-recv0001", text="Second")
    m3 = msgledger.add(tmp_path, project="DEMO", from_agent="cc-recv0001", to_agent="cc-sender01", text="Sent one")

    got = msgledger.inbox(tmp_path, "cc-recv0001", recent=10)
    assert [r["id"] for r in got["unread"]] == [m1["id"], m2["id"]]
    assert got["recent"] == []
    assert [r["id"] for r in got["sent"]] == [m3["id"]]

    # Second inbox call moves m1/m2 to recent and returns no unread.
    got2 = msgledger.inbox(tmp_path, "cc-recv0001", recent=10)
    assert got2["unread"] == []
    assert {r["id"] for r in got2["recent"]} == {m1["id"], m2["id"]}

    # Verify partial indexes exist and waiting() / inbox unread queries do not full-scan messages.
    with sqlite3.connect(tmp_path / messagedb.NAME) as db:
        plan_waiting = " ".join(
            row[3] for row in db.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM messages WHERE id IN ("
                "SELECT id FROM messages WHERE archived=0 AND delivered_via='' "
                "UNION "
                "SELECT id FROM messages WHERE archived=0 AND terminal_state IN ('reserved','sending')"
                ") ORDER BY rowid"
            ).fetchall()
        )
        plan_unread = " ".join(
            row[3] for row in db.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM messages WHERE archived=0 AND to_agent=? AND read_at='' ORDER BY rowid",
                ("cc-recv0001",),
            ).fetchall()
        )
    assert "USING INDEX pending_messages" in plan_waiting
    assert "USING INDEX inflight_terminal_messages" in plan_waiting
    assert not re.search(r"SCAN messages(?! USING INDEX)", plan_waiting)
    assert "USING INDEX inbox_unread_messages" in plan_unread
    assert not re.search(r"SCAN messages(?! USING INDEX)", plan_unread)


def test_spool_registered_in_chatmove_and_watcher(tmp_path: Path):
    folder = tmp_path / "projects" / "DEMO" / "chats" / "cc-11223344"
    spool = folder / hookshared.PENDING_CAPTURE_DIR
    spool.mkdir(parents=True)
    spool_file = spool / "0001-abcd.json"
    spool_file.write_text("{}", encoding="utf-8")

    # watcher ignores pending-capture files; chatmove refuses moving a chat with pending spool files.
    assert watcher.DebouncedHandler._relevant(str(spool_file), tmp_path) is False
    with pytest.raises(chatmove.MoveRefused, match="pending captured turns"):
        chatmove._check_quiet("cc-11223344", folder, {"pending_turn": None})
