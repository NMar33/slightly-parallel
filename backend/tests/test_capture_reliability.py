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
from datetime import datetime, timedelta, timezone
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


@pytest.mark.skipif(os.name == "nt", reason="fcntl.flock is POSIX only")
def test_restore_lock_allows_parallel_hooks_and_blocks_new_hooks_for_restore(tmp_path: Path):
    messagedb.initialize(tmp_path)

    entered = threading.Barrier(5)      # the four hooks, and this test
    release_hooks = threading.Event()
    hook_errors: list[BaseException] = []

    def reader() -> None:
        try:
            with msgledger.hook_restore_lock(tmp_path, timeout=2.0):
                entered.wait(timeout=10.0)
                release_hooks.wait(timeout=3.0)
        except BaseException as exc:  # noqa: BLE001
            hook_errors.append(exc)
            entered.abort()

    threads = [threading.Thread(target=reader) for _ in range(4)]
    for t in threads:
        t.start()

    # Wait until all 4 hooks simultaneously hold LOCK_SH (proves no mutual blocking).
    entered.wait(timeout=10.0)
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


def _said(kind: str, at: datetime, content: object) -> str:
    """A record of Claude Code's session file."""
    stamp = at.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    return json.dumps({"type": kind, "timestamp": stamp, "uuid": f"{kind}-{stamp}",
                       "message": {"role": kind, "content": content}}) + "\n"


@pytest.mark.parametrize("ends_with", ["a prompt in the middle of the turn", "Stop"])
def test_a_turn_with_activity_times_is_deferred_and_replayed(tmp_path: Path, ends_with: str):
    """The times of a Claude Code turn have no form in JSON: the hook failed, and the prompt was in no chat."""
    root = tmp_path / "data"
    root.mkdir()
    messagedb.initialize(root)
    session_id = "77778888-3333-4444-5555-666677778888"
    folder, transcript = _chat_folder(root, "DEMO", session_id), tmp_path / f"{session_id}.jsonl"
    event = {"session_id": session_id, "cwd": str(tmp_path), "transcript_path": str(transcript)}
    transcript.write_text("", encoding="utf-8")
    _run_hook(root, "DEMO", {**event, "hook_event_name": "UserPromptSubmit", "prompt": "The first prompt"})
    now = datetime.now()
    transcript.write_text(_said("user", now, "The first prompt")
                          + _said("assistant", now + timedelta(milliseconds=5), [{"type": "text", "text": "The first answer"}]),
                          encoding="utf-8")
    with hookshared.locked(folder / ("capture-stamps" if ends_with == "Stop" else "meta.json"), timeout_s=1.0) as held:
        assert held
        busy = _run_hook(root, "DEMO", {**event, "hook_event_name": "UserPromptSubmit", "prompt": "The second prompt"}
                         if ends_with != "Stop" else
                         {**event, "hook_event_name": "Stop", "last_assistant_message": "The first answer"})
    assert "capture failed" not in busy.stdout + busy.stderr
    events = [json.loads(path.read_text(encoding="utf-8")) for path in hookshared.pending_spool_files(folder)]
    assert [event["kind"] for event in events] == (["close"] if ends_with == "Stop" else ["close", "open"])
    said = [at.replace(microsecond=at.microsecond // 1000 * 1000) for at in (now, now + timedelta(milliseconds=5))]
    assert capture._spooled_times(events[0]["payload"]["points"]) == said

    assert msgdeliver.drain_capture_spools(root) == len(events)
    chat = (folder / "chat.md").read_text(encoding="utf-8")
    assert chat.count("The first answer") == 1
    assert chat.count("The second prompt") == (0 if ends_with == "Stop" else 1)
    [turn] = [json.loads(line) for line in (folder / "turns.jsonl").read_text(encoding="utf-8").splitlines()]
    assert turn["turn"] == 1 and "active_sec" in turn, "the times were measured as they are without a wait"


def _busy_chat(tmp_path: Path) -> tuple[Path, Path, dict]:
    """A Claude Code chat with one open turn, whose answer is in the session file."""
    root = tmp_path / "data"
    root.mkdir()
    messagedb.initialize(root)
    session_id = "88889999-3333-4444-5555-666677778888"
    transcript = tmp_path / f"{session_id}.jsonl"
    event = {"session_id": session_id, "cwd": str(tmp_path), "transcript_path": str(transcript)}
    transcript.write_text("", encoding="utf-8")
    _run_hook(root, "DEMO", {**event, "hook_event_name": "UserPromptSubmit", "prompt": "The first prompt"})
    now = datetime.now()
    transcript.write_text(_said("user", now, "The first prompt")
                          + _said("assistant", now, [{"type": "text", "text": "The first answer"}]), encoding="utf-8")
    return root, _chat_folder(root, "DEMO", session_id), event


def test_a_stop_is_deferred_when_the_chat_file_is_busy_all_along(tmp_path: Path):
    """The hook failed at a step before the turn's end: the answer waited for the next prompt to come."""
    root, folder, event = _busy_chat(tmp_path)
    stop = {**event, "hook_event_name": "Stop", "last_assistant_message": "The first answer"}
    with hookshared.locked(folder / "meta.json", timeout_s=1.0) as held:
        assert held
        began = time.monotonic()
        said = _run_hook(root, "DEMO", stop)
        took = time.monotonic() - began
    assert "capture failed" not in said.stdout + said.stderr
    assert took < 2 * hookshared.HOOK_STOP_LOCK_TIMEOUT_S, "it waits for the file once, not at each step"
    logged = (root / ".capture" / "errors.jsonl").read_text(encoding="utf-8")
    assert "transcript position not kept" in logged and "chat title" not in logged, "there was no title to keep"
    assert "The first answer" not in (folder / "chat.md").read_text(encoding="utf-8")
    assert msgdeliver.drain_capture_spools(root) == 1
    assert (folder / "chat.md").read_text(encoding="utf-8").count("The first answer") == 1
    assert json.loads((folder / "meta.json").read_text(encoding="utf-8")).get("pending_turn") is None


@pytest.mark.parametrize("working", [True, False], ids=["the agent works", "between turns"])
def test_usage_is_answered_and_recorded_when_the_chat_file_is_busy(tmp_path: Path, working: bool):
    """The hook failed: the command went to the model, and neither it nor its answer was in the chat."""
    root, folder, event = _busy_chat(tmp_path)
    stop = {**event, "hook_event_name": "Stop", "last_assistant_message": "The first answer"}
    if not working:
        _run_hook(root, "DEMO", stop)
    with hookshared.locked(folder / "meta.json", timeout_s=1.0) as held:
        assert held
        said = _run_hook(root, "DEMO", {**event, "hook_event_name": "UserPromptSubmit", "prompt": "#usage-off"})
    answer = json.loads(said.stdout)
    assert answer["decision"] == "block" and answer["reason"]
    assert msgdeliver.drain_capture_spools(root) == 1
    if working:
        assert "#usage-off" not in (folder / "chat.md").read_text(encoding="utf-8")
        _run_hook(root, "DEMO", stop)
    chat = (folder / "chat.md").read_text(encoding="utf-8")
    assert chat.index("The first answer") < chat.index("#usage-off") and chat.count("#usage-off") == 1
    meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    assert meta["usage_show"] is False and meta["message_count"] == 2 and meta.get("pending_turn") is None


def test_a_stop_waits_once_though_the_turns_end_is_busy_too(tmp_path: Path):
    """The server replays what is deferred: it holds the turn's end while it waits for the chat's file itself."""
    root, folder, event = _busy_chat(tmp_path)
    with (hookshared.locked(folder / "meta.json", timeout_s=1.0) as held,
          hookshared.locked(folder / "capture-stamps", timeout_s=1.0) as also):
        assert held and also
        began = time.monotonic()
        said = _run_hook(root, "DEMO", {**event, "hook_event_name": "Stop", "last_assistant_message": "The first answer"})
        took = time.monotonic() - began
    assert "capture failed" not in said.stdout + said.stderr and took < 2 * hookshared.HOOK_STOP_LOCK_TIMEOUT_S
    assert msgdeliver.drain_capture_spools(root) == 1
    assert (folder / "chat.md").read_text(encoding="utf-8").count("The first answer") == 1


def test_opencodes_answer_is_deferred_when_the_chat_file_is_busy(tmp_path: Path):
    """Its origin is noted first, and that failed: the answer was nowhere."""
    root = tmp_path / "data"
    root.mkdir()
    messagedb.initialize(root)
    cap = capture.TurnCapture(root, "DEMO", "oc-aabbccdd")
    cap.open_turn("The prompt", snapshot_work=False)
    with hookshared.locked(cap.meta_path, timeout_s=1.0) as held:
        assert held
        subprocess.run([sys.executable, str(HOOK_SCRIPT.with_name("capture-cli.py")), "--phase", "complete", "--project", "DEMO",
                        "--data-root", str(root), "--agent", "oc-aabbccdd", "--tool", "opencode", "--session", "ses_1",
                        "--cwd", str(tmp_path), "--text", "The answer"], check=True, capture_output=True, timeout=60)
    assert msgdeliver.drain_capture_spools(root) == 1
    assert "The answer" in cap.chat_path.read_text(encoding="utf-8")
    assert json.loads(cap.meta_path.read_text(encoding="utf-8"))["tool"] == "opencode", "the origin came along"
    assert not (root / ".capture" / "errors.jsonl").exists()


def test_a_helpers_first_prompt_is_a_helpers_though_the_chat_file_is_busy(tmp_path: Path):
    """meta.json does not say it yet: its #usage would have been answered as the operator's."""
    root = tmp_path / "data"
    root.mkdir()
    messagedb.initialize(root)
    cap = capture.TurnCapture(root, "DEMO", "cc-dd44eebb", lock_timeout_s=0.05)
    cap._ensure_folder()
    cap.meta_path.write_text(json.dumps({"agent_id": "cc-dd44eebb", "project": "DEMO", "message_count": 0}), encoding="utf-8")
    with hookshared.locked(cap.meta_path, timeout_s=1.0) as held:
        assert held
        cap.note_origin("claude-code", "s1", str(tmp_path), helper_kind="claude-print", prompt_hook=True)
        assert cap.is_helper()
        cap.open_turn("The task", snapshot_work=False)
        assert cap.is_helper()
    cap.drain_spool()
    assert json.loads(cap.meta_path.read_text(encoding="utf-8"))["helper"]


@pytest.mark.parametrize("first", ["capture-stamps", "meta.json"])
def test_the_later_steps_of_a_hook_wait_shortly_after_one_whole_wait(tmp_path: Path, first: str):
    """A server that replays lets go of one lock and holds the other: the hook waited three seconds for each."""
    cap = capture.TurnCapture(tmp_path, "DEMO", "cc-dd44eecc", lock_timeout_s=0.4)
    cap._ensure_folder()
    with hookshared.locked(cap.folder / first, timeout_s=1.0) as busy:
        assert busy
        if first == "meta.json":
            with pytest.raises(TimeoutError), cap._meta_lock():
                pass
        else:
            with cap._turn_end_lock() as held:
                assert not held
    with cap._turn_end_lock() as held, cap._meta_lock():
        assert held
    assert cap._turn_wait() == hookshared.HOOK_PROMPT_LOCK_TIMEOUT_S


def test_a_lost_answer_is_not_pushed_out_by_its_long_prompt(tmp_path: Path):
    said = capture.lost_text("p" * 40_000, "the answer")
    assert said.endswith("the answer") and len(said) <= capture._LOST_TEXT_MAX
    assert capture.lost_text(" ", "") == ""


def test_a_line_longer_than_the_log_keeps_does_not_empty_it(tmp_path: Path):
    log = tmp_path / ".capture" / "errors.jsonl"
    log.parent.mkdir()
    log.write_text(json.dumps({"error": "old", "text": "y" * 300_000}) + "\n", encoding="utf-8")
    capture.record_failure(tmp_path, "DEMO", "cc-" + "a" * 140_000, "cli", "the newest")
    [kept] = log.read_text(encoding="utf-8").splitlines()
    assert json.loads(kept)["error"] == "the newest"


@pytest.mark.parametrize("second", ["a prompt", "#usage"])
def test_a_new_chats_later_turns_are_recorded_behind_its_first_that_waits(tmp_path: Path, second: str):
    """What waited said that the chat was still empty: the second turn was taken for a damaged file, and left out."""
    root = tmp_path / "data"
    root.mkdir()
    messagedb.initialize(root)
    cap = capture.TurnCapture(root, "DEMO", "cc-dd44eedd", lock_timeout_s=0.05)
    cap._ensure_folder()
    cap.meta_path.write_text(json.dumps({"agent_id": "cc-dd44eedd", "project": "DEMO", "message_count": 0}), encoding="utf-8")
    with hookshared.locked(cap.meta_path, timeout_s=1.0) as held:
        assert held
        cap.note_origin("claude-code", "s1", str(tmp_path), prompt_hook=True)
        cap.open_turn("PROMPT 1", snapshot_work=False)
        cap.complete_turn("ANSWER 1")
        cap = capture.TurnCapture(root, "DEMO", "cc-dd44eedd", lock_timeout_s=0.05)
        cap.note_origin("claude-code", "s1", str(tmp_path), prompt_hook=True)
        if second == "#usage":
            cap.answer_usage("#usage")
        else:
            cap.open_turn("PROMPT 2", snapshot_work=False)
            cap.complete_turn("ANSWER 2")
    cap.drain_spool()
    chat = cap.chat_path.read_text(encoding="utf-8")
    words = ["PROMPT 1", "ANSWER 1", *(["#usage"] if second == "#usage" else ["PROMPT 2", "ANSWER 2"])]
    assert [word in chat for word in words] == [True] * len(words)
    meta = json.loads(cap.meta_path.read_text(encoding="utf-8"))
    assert meta["chat_bytes"] == cap.chat_path.stat().st_size and meta["message_count"] == 2
    log = root / ".capture" / "errors.jsonl"
    assert not log.exists() or "chat.md" not in log.read_text(encoding="utf-8")


@pytest.mark.parametrize("then", ["the turn's end", "#usage in the turn", "the same prompt again", "a new prompt", "an end with no turn"])
def test_the_origin_is_kept_when_the_chat_file_is_free_again_a_moment_later(tmp_path: Path, then: str):
    root = tmp_path / "data"
    root.mkdir()
    messagedb.initialize(root)
    cap = capture.TurnCapture(root, "DEMO", "oc-dd44eeee", lock_timeout_s=0.05)
    cap.open_turn("PROMPT 1", snapshot_work=False)
    if then == "an end with no turn":
        cap.complete_turn("ANSWER 1")
    cap = capture.TurnCapture(root, "DEMO", "oc-dd44eeee", lock_timeout_s=0.05)     # each hook is a process of its own
    with hookshared.locked(cap.meta_path, timeout_s=1.0) as held:
        assert held
        cap.note_origin("opencode", "s1", str(tmp_path))
    if then == "the turn's end":
        cap.complete_turn("ANSWER 1")
    elif then == "the same prompt again":
        assert cap.open_turn("PROMPT 1", snapshot_work=False)["turn_number"] == 1      # the turn writes nothing
    elif then == "a new prompt":
        cap.open_turn("PROMPT 2", snapshot_work=False)
    elif then == "an end with no turn":
        cap.complete_turn("", close_if_missing=False)
    else:
        cap.answer_usage("#usage")
    meta = json.loads(cap.meta_path.read_text(encoding="utf-8"))
    assert (meta["tool"], meta["session_ref"], meta["cwd"]) == ("opencode", "s1", str(tmp_path))
    assert cap._pending_origin is None


@pytest.mark.parametrize("ping", [True, False])
def test_the_deferred_end_of_a_turn_says_whether_it_was_a_ping(tmp_path: Path, ping: bool):
    cap = capture.TurnCapture(tmp_path, "DEMO", "cc-dd44eeff", lock_timeout_s=0.05)
    cap.open_turn("PROMPT 1", snapshot_work=False)
    meta = json.loads(cap.meta_path.read_text(encoding="utf-8"))
    cap.meta_path.write_text(json.dumps({**meta, "pending_ping": ping}), encoding="utf-8")
    with hookshared.locked(cap.meta_path, timeout_s=1.0) as held:
        assert held
        assert cap.complete_turn("ANSWER 1") is ping
        assert cap.complete_turn("OF THE NEXT TURN") is False, "of a turn behind it, it is not known"


@pytest.mark.parametrize("lost", [
    {"hook_event_name": "UserPromptSubmit", "prompt": "The lost prompt"},
    {"hook_event_name": "Stop"}], ids=["prompt", "an answer that is in the session file only"])
def test_a_turn_that_could_not_even_be_deferred_is_in_the_log(tmp_path: Path, lost: dict):
    root, folder, event = _busy_chat(tmp_path)
    with (hookshared.locked(folder / "meta.json", timeout_s=1.0) as held,
          hookshared.locked(folder / hookshared.PENDING_CAPTURE_DIR, timeout_s=1.0) as also):
        assert held and also
        said = _run_hook(root, "DEMO", {**event, **lost})
    assert "capture failed" in said.stdout + said.stderr
    logged = [json.loads(line) for line in (root / ".capture" / "errors.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [line["text"] for line in logged if "text" in line] == [lost.get("prompt", "The first answer")]


def test_a_deferred_turn_keeps_its_text_whatever_else_is_in_it(tmp_path: Path):
    root = tmp_path / "data"
    root.mkdir()
    messagedb.initialize(root)
    cap = capture.TurnCapture(root, "DEMO", "cc-aa11bb22", lock_timeout_s=0.05)
    cap._ensure_folder()
    circle: list = []
    circle.append(circle)
    cap.meta_path.write_text(json.dumps({"agent_id": "cc-aa11bb22", "project": "DEMO", "message_count": 0}), encoding="utf-8")
    with hookshared.locked(cap.meta_path, timeout_s=1.0) as held:
        assert held
        cap.open_turn("The prompt", snapshot_work=False)
        cap.complete_turn("The answer \ud83d", touched={"b.py", "a.py"}, committed=circle, commit_calls=[object()],
                          stop_observation=Path("a.py"))
    close = json.loads(hookshared.pending_spool_files(cap.folder)[1].read_text(encoding="utf-8"))["payload"]
    assert close["agent_text"] == "The answer ?" and close["touched"] == ["a.py", "b.py"]
    assert not {"committed", "commit_calls", "stop_observation"} & set(close)
    errors = (root / ".capture" / "errors.jsonl").read_text(encoding="utf-8")
    assert all(f"deferred turn close kept without {name}" in errors for name in ("committed", "commit_calls", "stop_observation"))
    assert msgdeliver.drain_capture_spools(root) == 2
    assert "The answer ?" in cap.chat_path.read_text(encoding="utf-8")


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


def test_spool_strict_fifo_order_when_stamps_busy_or_older_entry_unreadable(tmp_path: Path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    messagedb.initialize(root)
    agent = "cc-dd44ee55"
    cap = capture.TurnCapture(root, "DEMO", agent, lock_timeout_s=0.05)
    cap._ensure_folder()
    cap.meta_path.write_text(json.dumps({"agent_id": agent, "project": "DEMO", "message_count": 0}), encoding="utf-8")

    # 1. FIRST_PROMPT spools while meta.json.lock is held.
    with hookshared.locked(cap.meta_path, timeout_s=1.0) as held:
        assert held
        cap.open_turn("FIRST_PROMPT", session_ref="sess-1", snapshot_work=False)

    # 2. Release meta.json.lock, hold capture-stamps.lock: SECOND_PROMPT and Stop must NOT overtake FIRST_PROMPT.
    with hookshared.locked(cap.folder / "capture-stamps", timeout_s=1.0) as held:
        assert held
        cap.open_turn("SECOND_PROMPT", session_ref="sess-1", snapshot_work=False)
        cap.complete_turn("SECOND_ANSWER", close_if_missing=True)

    drainer = capture.TurnCapture(root, "DEMO", agent, lock_timeout_s=1.0)
    assert drainer.drain_spool() == 3
    chat = cap.chat_path.read_text(encoding="utf-8")
    meta = json.loads(cap.meta_path.read_text(encoding="utf-8"))
    assert chat.index("FIRST_PROMPT") < chat.index("SECOND_PROMPT") < chat.index("SECOND_ANSWER")
    assert "## Turn 1 ·" in chat and "## Turn 2 ·" in chat
    assert meta["message_count"] == 2
    assert meta.get("pending_turn") is None

    # 3. An older spool file the disk does not give now stops drain and prevents newer events from overtaking it.
    spool_dir = cap.folder / hookshared.PENDING_CAPTURE_DIR
    spool_dir.mkdir(exist_ok=True)
    held_back = spool_dir / "00000000000000000001-held.json"
    held_back.write_text("{}", encoding="utf-8")
    read = Path.read_text

    def read_text(path, *a, **k):
        if path == held_back:
            raise PermissionError("held by another program")
        return read(path, *a, **k)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", read_text)
        cap.open_turn("AFTER_HELD", session_ref="sess-1", snapshot_work=False)
    assert "AFTER_HELD" not in cap.chat_path.read_text(encoding="utf-8")
    assert len(list(spool_dir.glob("*.json"))) == 2


_CLOSE = {"agent_text": "THE ANSWER", "close_if_missing": True, "ended_at": "2026-12-25T20:00:00"}


@pytest.mark.parametrize("event", [
    "{not-json", "[]", {"kind": "of a later version", "payload": {}}, {"kind": "open", "payload": []},
    {"kind": "close", "payload": {**_CLOSE, "stop_observation": "<object>"}},
    {"kind": "close", "payload": {**_CLOSE, "stop_observation": {"other": 1}}},
    {"kind": "close", "payload": {**_CLOSE, "commit_calls": ["<object>"]}},
    {"kind": "close", "payload": {**_CLOSE, "expected_turn": "<object>"}},
], ids=["no json", "no object", "kind", "payload", "observation", "observation's shape", "commit calls", "turn"])
def test_a_deferred_event_that_cannot_be_replayed_never_holds_the_chat(tmp_path: Path, event):
    """It stopped the replay before its file was gone: every later prompt and answer of the chat failed there."""
    root = tmp_path / "data"
    root.mkdir()
    messagedb.initialize(root)
    cap = capture.TurnCapture(root, "DEMO", "cc-dd44ee66", lock_timeout_s=1.0)
    cap._ensure_folder()
    cap.meta_path.write_text(json.dumps({"agent_id": "cc-dd44ee66", "project": "DEMO", "message_count": 0, "cwd": str(tmp_path)}),
                             encoding="utf-8")
    cap.open_turn("BEFORE", snapshot_work=False)
    spool_dir = cap.folder / hookshared.PENDING_CAPTURE_DIR
    spool_dir.mkdir(exist_ok=True)
    raw = event if isinstance(event, str) else json.dumps({"v": 1, "key": "ev_1", "at": "2026-12-25T20:00:00", **event})
    (spool_dir / "00000000000000000001-bad.json").write_text(raw, encoding="utf-8")

    cap.open_turn("THE NEXT PROMPT", snapshot_work=False)
    cap.complete_turn("THE NEXT ANSWER")
    chat = cap.chat_path.read_text(encoding="utf-8")
    assert "THE NEXT PROMPT" in chat and "THE NEXT ANSWER" in chat
    assert not hookshared.pending_spool_files(cap.folder)
    [kept] = spool_dir.glob("00000000000000000001-bad.json.unreadable-*")
    assert kept.read_text(encoding="utf-8") == raw
    errors = (root / ".capture" / "errors.jsonl").read_text(encoding="utf-8").splitlines()
    [error] = [line for line in errors if "deferred turn not replayed in full, kept in" in line]
    assert kept.name in error


@pytest.mark.parametrize("damaged", ["{not-json", '{"kind": "open", "payload": []}'], ids=["no json", "no payload"])
@pytest.mark.parametrize("before_it", ["closed", "open"])
def test_an_answer_does_not_go_to_another_turn_when_its_prompt_is_set_aside(tmp_path: Path, before_it: str, damaged: str):
    root = tmp_path / "data"
    root.mkdir()
    messagedb.initialize(root)
    cap = capture.TurnCapture(root, "DEMO", "cc-dd44ee88", lock_timeout_s=0.05)
    cap.open_turn("PROMPT 1", snapshot_work=False)
    if before_it == "closed":
        cap.complete_turn("ANSWER 1")
    with hookshared.locked(cap.meta_path, timeout_s=1.0) as held:
        assert held
        cap.open_turn("PROMPT 2", snapshot_work=False)
        cap._spool_event("of a later version", {})      # these two are no prompts, and do not make the answer another's
        cap.answer_usage("#usage-off")
        cap.complete_turn("ANSWER 2", close_if_missing=True)
        cap.open_turn("PROMPT 3", snapshot_work=False)
        cap.complete_turn("ANSWER 3", close_if_missing=True)
    hookshared.pending_spool_files(cap.folder)[0].write_text(damaged, encoding="utf-8")
    cap.drain_spool()
    chat = cap.chat_path.read_text(encoding="utf-8")
    kept = [path.read_text(encoding="utf-8") for path in (cap.folder / hookshared.PENDING_CAPTURE_DIR).glob("*.unreadable-*")]
    assert "ANSWER 2" not in chat and sum("ANSWER 2" in text for text in kept) == 1 and len(kept) == 3
    assert chat.index("PROMPT 1") < chat.index("PROMPT 3") < chat.index("ANSWER 3")


def test_a_turn_half_finished_before_is_finished_behind_an_event_set_aside(tmp_path: Path, monkeypatch):
    """Its answer is in the chat already: only the rest of its end was missing."""
    root = tmp_path / "data"
    root.mkdir()
    messagedb.initialize(root)
    cap = capture.TurnCapture(root, "DEMO", "cc-dd44eeaa", lock_timeout_s=0.05)
    cap.open_turn("PROMPT 1", snapshot_work=False)
    with hookshared.locked(cap.meta_path, timeout_s=1.0) as held:
        assert held
        cap.complete_turn("ANSWER 1")

    def full_disk(*_a, **_k):
        raise OSError("no space")

    with monkeypatch.context() as patch:
        patch.setattr(cap, "_finish_closed_turn", full_disk)
        assert cap.drain_spool() == 0
    assert "ANSWER 1" in cap.chat_path.read_text(encoding="utf-8")
    bad = cap.folder / hookshared.PENDING_CAPTURE_DIR / "00000000000000000001-bad.json"
    bad.write_text("{not-json", encoding="utf-8")
    assert cap.drain_spool() == 1
    assert not hookshared.pending_spool_files(cap.folder)
    assert [json.loads(line)["turn"] for line in (cap.folder / "turns.jsonl").read_text(encoding="utf-8").splitlines()] == [1]
    assert cap.chat_path.read_text(encoding="utf-8").count("ANSWER 1") == 1


@pytest.mark.parametrize("values", [None, "", {}, ["no time"], [1]])
def test_activity_times_that_do_not_read_are_none(values):
    """None, not []: they are then read from the transcript."""
    assert capture._spooled_times(values) is None


def test_an_answer_behind_an_event_of_a_later_version_is_recorded(tmp_path: Path):
    """It is no prompt: the answer is still that of the open turn."""
    root = tmp_path / "data"
    root.mkdir()
    messagedb.initialize(root)
    cap = capture.TurnCapture(root, "DEMO", "cc-dd44ee99", lock_timeout_s=0.05)
    cap.open_turn("PROMPT 1", snapshot_work=False)
    with hookshared.locked(cap.meta_path, timeout_s=1.0) as held:
        assert held
        cap._spool_event("of a later version", {})
        cap.complete_turn("ANSWER 1")
    assert cap.drain_spool() == 1
    assert "ANSWER 1" in cap.chat_path.read_text(encoding="utf-8")


def test_a_failure_without_a_text_of_its_own_is_logged(tmp_path: Path):
    class Odd:
        def __str__(self):
            raise RuntimeError("no text for this")

    cap = capture.TurnCapture(tmp_path, "DEMO", "cc-dd44ee77")
    cap._lost("a part", ValueError(Odd()))
    cap._lost("another part", ValueError("bad \ud83d"))
    said = (tmp_path / ".capture" / "errors.jsonl").read_text(encoding="utf-8")
    assert "a part: ValueError: no text" in said and "another part: ValueError: bad ?" in said


def test_spool_resumes_finalization_after_crash_without_duplicating_stages(tmp_path: Path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    messagedb.initialize(root)
    agent = "cc-ee55ff66"
    cap = capture.TurnCapture(root, "DEMO", agent, lock_timeout_s=0.05)
    cap._ensure_folder()
    cap.meta_path.write_text(json.dumps({
        "agent_id": agent, "project": "DEMO", "message_count": 0, "cwd": str(tmp_path),
    }), encoding="utf-8")

    with hookshared.locked(cap.meta_path, timeout_s=1.0) as held:
        assert held
        cap.open_turn("Crash recovery prompt", session_ref="sess-3", snapshot_work=False)
        cap.complete_turn("Crash recovery answer", close_if_missing=True, touched=[str(tmp_path / "a.txt")])

    # 1. Simulate OSError at the start of _finish_closed_turn (after chat.md + meta.json committed).
    drainer1 = capture.TurnCapture(root, "DEMO", agent, lock_timeout_s=1.0)

    def fail_immediately(*args, **kwargs):
        raise OSError("simulated crash before finalization")

    monkeypatch.setattr(drainer1, "_finish_closed_turn", fail_immediately)
    assert drainer1.drain_spool() == 1  # open drained; close committed meta then failed finalization
    assert not (cap.folder / "turns.jsonl").exists()
    assert len(list((cap.folder / hookshared.PENDING_CAPTURE_DIR).glob("*.json"))) == 1

    # 2. Simulate crash BETWEEN turns.jsonl and work.jsonl on the second drain attempt.
    drainer2 = capture.TurnCapture(root, "DEMO", agent, lock_timeout_s=1.0)
    monkeypatch.setattr(drainer2, "_stamp_work", lambda *a, **kw: (_ for _ in ()).throw(OSError("crash before work")))
    assert drainer2.drain_spool() == 0
    turns_mid = [json.loads(l) for l in (cap.folder / "turns.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len(turns_mid) == 1 and turns_mid[0]["turn"] == 1
    assert not (cap.folder / "work.jsonl").exists()
    assert len(list((cap.folder / hookshared.PENDING_CAPTURE_DIR).glob("*.json"))) == 1

    # 3. Third drain completes work.jsonl cleanly with zero duplicates in chat.md, turns.jsonl, or work.jsonl.
    drainer3 = capture.TurnCapture(root, "DEMO", agent, lock_timeout_s=1.0)
    assert drainer3.drain_spool() == 1
    assert list((cap.folder / hookshared.PENDING_CAPTURE_DIR).glob("*.json")) == []
    turns_final = [json.loads(l) for l in (cap.folder / "turns.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    work_final = [json.loads(l) for l in (cap.folder / "work.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    chat = cap.chat_path.read_text(encoding="utf-8")
    meta = json.loads(cap.meta_path.read_text(encoding="utf-8"))
    assert len(turns_final) == 1
    assert len(work_final) == 1 and work_final[0]["turn"] == 1
    assert chat.count("Crash recovery answer") == 1
    assert "spooled_finishing" not in meta
    assert meta.get("pending_turn") is None


def test_spool_same_second_identical_close_and_open_do_not_collide(tmp_path: Path):
    root = tmp_path / "data"
    root.mkdir()
    messagedb.initialize(root)
    agent = "cc-ff66aa77"
    cap = capture.TurnCapture(root, "DEMO", agent, lock_timeout_s=0.05)
    cap._ensure_folder()
    cap.meta_path.write_text(json.dumps({"agent_id": agent, "project": "DEMO", "message_count": 0}), encoding="utf-8")

    stamp = "2026-12-18T17:16:48"
    with hookshared.locked(cap.meta_path, timeout_s=1.0) as held:
        assert held
        cap.open_turn("same prompt", session_ref="sess-4", snapshot_work=False, started_at=stamp)
        cap.complete_turn("OK", ended_at=stamp, close_if_missing=True)
        cap.open_turn("same prompt", session_ref="sess-4", snapshot_work=False, started_at=stamp)
        cap.complete_turn("OK", ended_at=stamp, close_if_missing=True)

    drainer = capture.TurnCapture(root, "DEMO", agent, lock_timeout_s=1.0)
    assert drainer.drain_spool() == 4
    chat = cap.chat_path.read_text(encoding="utf-8")
    meta = json.loads(cap.meta_path.read_text(encoding="utf-8"))
    turns = [json.loads(l) for l in (cap.folder / "turns.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    assert meta["message_count"] == 2
    assert meta.get("pending_turn") is None
    assert chat.count("**User**: same prompt") == 2
    assert chat.count("**Agent**: OK") == 2
    assert [t["turn"] for t in turns] == [1, 2]
    assert list((cap.folder / hookshared.PENDING_CAPTURE_DIR).glob("*.json")) == []


def test_spool_close_and_continuation_commit_keys_and_finishing_atomically(tmp_path: Path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    messagedb.initialize(root)
    agent = "cc-1234abcd"
    cap = capture.TurnCapture(root, "DEMO", agent, lock_timeout_s=0.05)
    cap._ensure_folder()
    cap.meta_path.write_text(json.dumps({"agent_id": agent, "project": "DEMO", "message_count": 0}), encoding="utf-8")

    with hookshared.locked(cap.meta_path, timeout_s=1.0) as held:
        assert held
        cap.open_turn("Atomic close prompt", session_ref="sess-5", snapshot_work=False)
        cap.complete_turn("Atomic close answer", ended_at="2026-12-18T17:10:00", close_if_missing=True)

    # Fail the single meta.json write that carries spooled_finishing (reproducing torn-write risk).
    real_write = capture._atomic_write_json
    failed_once = {"hit": False}

    def fail_on_finishing(path, obj, *args, **kwargs):
        if Path(path) == cap.meta_path and isinstance(obj, dict) and obj.get("spooled_finishing") and not failed_once["hit"]:
            failed_once["hit"] = True
            raise OSError("crash on close meta write")
        return real_write(path, obj, *args, **kwargs)

    monkeypatch.setattr(capture, "_atomic_write_json", fail_on_finishing)
    drainer1 = capture.TurnCapture(root, "DEMO", agent, lock_timeout_s=1.0)
    assert drainer1.drain_spool() == 1  # open drained; close failed before meta commit
    assert failed_once["hit"] is True
    # Because key + finishing are one atomic write, pending_turn is still open and spool file remains.
    meta_mid = json.loads(cap.meta_path.read_text(encoding="utf-8"))
    assert meta_mid.get("pending_turn") == 1
    assert len(list((cap.folder / hookshared.PENDING_CAPTURE_DIR).glob("*.json"))) == 1

    # Retry succeeds: single answer in chat.md, turns.jsonl written, spool drained.
    drainer2 = capture.TurnCapture(root, "DEMO", agent, lock_timeout_s=1.0)
    assert drainer2.drain_spool() == 1
    chat = cap.chat_path.read_text(encoding="utf-8")
    turns = [json.loads(l) for l in (cap.folder / "turns.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    meta_done = json.loads(cap.meta_path.read_text(encoding="utf-8"))
    assert chat.count("Atomic close answer") == 1
    assert len(turns) == 1 and turns[0]["end"] == "2026-12-18T17:10:00"
    assert meta_done.get("pending_turn") is None
    assert "spooled_finishing" not in meta_done
    assert list((cap.folder / hookshared.PENDING_CAPTURE_DIR).glob("*.json")) == []


def test_continuation_records_new_turn_and_work_segments_and_recovers_after_crash(tmp_path: Path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    messagedb.initialize(root)
    agent = "cc-5678ef90"
    cap = capture.TurnCapture(root, "DEMO", agent, lock_timeout_s=1.0)
    cap._ensure_folder()
    cap.meta_path.write_text(json.dumps({
        "agent_id": agent, "project": "DEMO", "message_count": 0, "cwd": str(tmp_path),
    }), encoding="utf-8")

    # 1. Normal (non-spooled) close + continuation must write BOTH segments to turns.jsonl and work.jsonl.
    cap.open_turn("Work prompt", session_ref="sess-6", snapshot_work=False)
    cap.complete_turn("OK", ended_at="2026-12-18T17:20:00", close_if_missing=True, touched=[str(tmp_path / "first.py")])
    cap.complete_turn("continued", continuation=True, close_if_missing=False,
                      ended_at="2026-12-18T17:21:00", touched=[str(tmp_path / "second.py")])

    turns = [json.loads(l) for l in (cap.folder / "turns.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    work = [json.loads(l) for l in (cap.folder / "work.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    assert [t["end"] for t in turns] == ["2026-12-18T17:20:00", "2026-12-18T17:21:00"]
    assert [w["touched"] for w in work] == [["first.py"], ["second.py"]]

    # 2. Spooled continuation crashing between turns.jsonl and work.jsonl resumes without duplicating turns.jsonl.
    short_cap = capture.TurnCapture(root, "DEMO", agent, lock_timeout_s=0.05)
    with hookshared.locked(cap.meta_path, timeout_s=1.0) as held:
        assert held
        short_cap.complete_turn("continued again", continuation=True, close_if_missing=False,
                                ended_at="2026-12-18T17:22:00", touched=[str(tmp_path / "third.py")])

    drainer1 = capture.TurnCapture(root, "DEMO", agent, lock_timeout_s=1.0)
    monkeypatch.setattr(drainer1, "_stamp_work", lambda *a, **kw: (_ for _ in ()).throw(OSError("crash before work")))
    assert drainer1.drain_spool() == 0
    turns_mid = [json.loads(l) for l in (cap.folder / "turns.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    assert [t["end"] for t in turns_mid] == ["2026-12-18T17:20:00", "2026-12-18T17:21:00", "2026-12-18T17:22:00"]
    assert len(list((cap.folder / hookshared.PENDING_CAPTURE_DIR).glob("*.json"))) == 1

    drainer2 = capture.TurnCapture(root, "DEMO", agent, lock_timeout_s=1.0)
    assert drainer2.drain_spool() == 1
    turns_final = [json.loads(l) for l in (cap.folder / "turns.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    work_final = [json.loads(l) for l in (cap.folder / "work.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    assert [t["end"] for t in turns_final] == ["2026-12-18T17:20:00", "2026-12-18T17:21:00", "2026-12-18T17:22:00"]
    assert [w["touched"] for w in work_final] == [["first.py"], ["second.py"], ["third.py"]]
    assert cap.chat_path.read_text(encoding="utf-8").count("continued again") == 1
    assert list((cap.folder / hookshared.PENDING_CAPTURE_DIR).glob("*.json")) == []
