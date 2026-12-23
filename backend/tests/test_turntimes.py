"""Agent time: when each answer ended, the working time inside it, and the
session's three numbers — session, agent, waiting on the person."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from backend import turntimes
from backend.sessions import derive_sessions

CHAT = """# chat

## Turn 1 · 2026-09-29T10:00:00
**User**: first
**Agent**: done

## Turn 2 · 2026-09-29T10:20:00
**User**: second
**Agent**: done too
"""


def _chat(tmp_path: Path, times: list[dict] | None = None, meta: dict | None = None) -> Path:
    folder = tmp_path / "data" / "projects" / "alpha" / "chats" / "cc-abc"
    folder.mkdir(parents=True)
    (folder / "chat.md").write_text(CHAT, encoding="utf-8")
    (folder / "meta.json").write_text(json.dumps(meta or {"tool": "claude-code"}), encoding="utf-8")
    if times is not None:
        (folder / "turns.jsonl").write_text("".join(json.dumps(t) + "\n" for t in times), encoding="utf-8")
    return folder


def _session(folder: Path):
    [s] = derive_sessions([("alpha", "cc-abc", folder / "chat.md")], gap_minutes=30)
    return s


def test_the_session_runs_to_the_last_answer_and_the_agent_only_worked_its_turns(tmp_path: Path) -> None:
    folder = _chat(tmp_path, [
        {"turn": 1, "start": "2026-09-29T10:00:00", "end": "2026-09-29T10:05:00", "active_sec": 300},
        # Ran to 10:50, but asleep for half an hour inside: 20 working minutes.
        {"turn": 2, "start": "2026-09-29T10:20:00", "end": "2026-09-29T10:50:00", "active_sec": 1200},
    ])
    s = _session(folder)
    # Waiting on the person: 10:05 → 10:20. Turn 2's half hour asleep is neither.
    assert (s.duration_min, s.agent_min, s.waiting_min, s.timed) == (50, 25, 15, "exact")
    assert s.end_time == "10:50"
    assert [t.get("worked_sec") for t in s.turns] == [300, 1200]


def test_an_old_chat_without_ends_is_an_estimate_and_says_so(tmp_path: Path) -> None:
    s = _session(_chat(tmp_path))
    # Turn 1 is counted to the next prompt, capped at 20 min; the last is unknown.
    assert (s.duration_min, s.agent_min, s.timed) == (20, 20, "approx")


def test_the_git_stamp_ends_a_turn_when_nothing_better_is_there(tmp_path: Path) -> None:
    folder = _chat(tmp_path)
    (folder / "work.jsonl").write_text(
        json.dumps({"turn": 1, "at": "2026-09-29T10:03:00"}) + "\n"
        + json.dumps({"turn": 2, "at": "2026-09-29T10:21:00"}) + "\n", encoding="utf-8")
    s = _session(folder)
    assert (s.duration_min, s.agent_min, s.waiting_min, s.timed) == (21, 4, 17, "exact")


def _rec(kind: str, at: str, content) -> dict:
    return {"type": kind, "timestamp": at, "message": {"content": content}}


def _transcript(tmp_path: Path) -> Path:
    """A Claude Code transcript answering both turns of CHAT."""
    claude = tmp_path / "claude" / "-work"
    claude.mkdir(parents=True)
    # Transcript times carry their zone; build them from local times.
    from datetime import datetime

    def utc(local: str) -> str:
        return datetime.fromisoformat(local).astimezone().isoformat()

    recs = [
        _rec("user", utc("2026-09-29T09:59:59"), "first"),
        _rec("assistant", utc("2026-09-29T10:01:00"), [{"type": "text", "text": "…"}]),
        _rec("user", utc("2026-09-29T10:02:00"), [{"type": "tool_result", "content": "ok"}]),
        _rec("assistant", utc("2026-09-29T10:04:00"), [{"type": "text", "text": "done"}]),
        # A task notification: work after it is not turn 1's.
        _rec("user", utc("2026-09-29T10:10:00"), "<task-notification>helper done</task-notification>"),
        _rec("assistant", utc("2026-09-29T10:11:00"), [{"type": "text", "text": "noted"}]),
        _rec("user", utc("2026-09-29T10:19:59"), "second"),
        _rec("assistant", utc("2026-09-29T10:25:00"), [{"type": "text", "text": "done too"}]),
    ]
    (claude / "sess-1.jsonl").write_text("".join(json.dumps(r) + "\n" for r in recs), encoding="utf-8")
    return tmp_path / "claude"


def test_the_backfill_reads_the_answer_out_of_the_transcript(tmp_path: Path) -> None:
    folder = _chat(tmp_path, meta={"tool": "claude-code", "session_ref": "sess-1"})
    _transcript(tmp_path)

    assert turntimes.backfill(tmp_path / "data", claude_dir=tmp_path / "claude") == 2
    got = turntimes.times(folder)
    assert got[1].end.strftime("%H:%M") == "10:04" and got[1].active_sec == 240
    assert got[2].end.strftime("%H:%M") == "10:25"
    # Twice is once.
    assert turntimes.backfill(tmp_path / "data", claude_dir=tmp_path / "claude") == 0
    assert _session(folder).timed == "exact"


def test_the_backfill_waits_for_the_hooks_lock_and_loses_no_line(tmp_path: Path) -> None:
    """The hook appends turns.jsonl under its lock; a backfill that cannot
    take it leaves the file as it is and tries again on the next start."""
    from backend.file_safety import acquire_flock, lock_path
    from backend.hookshared import append_locked

    folder = _chat(tmp_path, meta={"tool": "claude-code", "session_ref": "sess-1"})
    claude = _transcript(tmp_path)
    hook_line = {"turn": 9, "start": "", "end": "2026-09-29T11:00:00", "source": "hook", "busy": []}
    ledger = folder / "turns.jsonl"
    line = json.dumps(hook_line) + "\n"
    with acquire_flock(lock_path(ledger)):
        assert turntimes.backfill(tmp_path / "data", claude_dir=claude) == 0
        with pytest.raises(TimeoutError, match="could not lock turns.jsonl"):
            append_locked(ledger, line, timeout_s=0.05)
        assert not ledger.exists()
    append_locked(ledger, line)
    assert turntimes.backfill(tmp_path / "data", claude_dir=claude) == 2
    lines = [json.loads(x) for x in ledger.read_text(encoding="utf-8").splitlines()]
    assert lines.count(hook_line) == 1
    assert sorted(row["turn"] for row in lines) == [1, 2, 9]


def test_a_turn_ends_before_the_next_captured_turn_even_unseen_in_the_transcript(tmp_path: Path) -> None:
    # Turn 2's prompt reached the capture but is no prompt in the transcript
    # (a message the tool injected): turn 1 still ends before 10:20.
    folder = _chat(tmp_path, meta={"tool": "claude-code", "session_ref": "sess-2"})
    claude = tmp_path / "claude" / "-work"
    claude.mkdir(parents=True)
    from datetime import datetime

    def z(local: str) -> str:
        return datetime.fromisoformat(local).astimezone().isoformat()

    recs = [
        _rec("user", z("2026-09-29T09:59:59"), "first"),
        _rec("assistant", z("2026-09-29T10:03:00"), [{"type": "text", "text": "done"}]),
        _rec("assistant", z("2026-09-29T10:21:00"), [{"type": "text", "text": "turn two's work"}]),
        _rec("assistant", z("2026-09-29T10:30:00"), [{"type": "text", "text": "done too"}]),
    ]
    (claude / "sess-2.jsonl").write_text("".join(json.dumps(r) + "\n" for r in recs), encoding="utf-8")
    turntimes.backfill(tmp_path / "data", claude_dir=tmp_path / "claude")
    got = turntimes.times(folder)
    assert got[1].end.strftime("%H:%M") == "10:03"
    assert got[2].end.strftime("%H:%M") == "10:30"


def test_helpers_keep_the_chat_busy_and_their_work_adds_up(tmp_path: Path) -> None:
    folder = _chat(tmp_path, [
        # Turn 1 hands work to two helpers and answers at 10:02; they work
        # to 10:15 (busy for you: one stretch; the work: 2 × 13 minutes).
        {"turn": 1, "start": "2026-09-29T10:00:00", "end": "2026-09-29T10:02:00", "active_sec": 120,
         "helper_sec": 2 * 13 * 60, "busy": [["2026-09-29T10:00:00", "2026-09-29T10:02:00"]]},
        # Their stretch after the answer lands on turn 2's line, before its prompt.
        {"turn": 2, "start": "2026-09-29T10:20:00", "end": "2026-09-29T10:25:00", "active_sec": 300,
         "helper_sec": 0, "busy": [["2026-09-29T10:02:00", "2026-09-29T10:15:00"],
                                    ["2026-09-29T10:20:00", "2026-09-29T10:25:00"]]},
    ])
    s = _session(folder)
    # Session 25; busy 10:00–10:15 and 10:20–10:25 = 20; the helpers' work 26;
    # waiting on you only 10:15–10:20: before that the helpers were working.
    assert (s.duration_min, s.agent_min, s.helper_min, s.waiting_min) == (25, 20, 26, 5)


def test_a_helpers_report_in_the_chat_keeps_nothing(tmp_path: Path) -> None:
    folder = tmp_path / "data" / "projects" / "alpha" / "chats" / "cc-abc"
    folder.mkdir(parents=True)
    (folder / "chat.md").write_text(
        "# chat\n\n## Turn 1 · 2026-09-29T10:00:00\n"
        "**User**: Another Claude session sent a message:\n<agent-message from=\"a1\">\n"
        "#vision and #rule keep a message; #important stars it; #done closes tk_12345678.\n"
        "**Agent**: noted\n\n## Turn 2 · 2026-09-29T10:05:00\n"
        "**User**: #vision the board is the spine\n**Agent**: kept\n", encoding="utf-8")
    [s] = derive_sessions([("alpha", "cc-abc", folder / "chat.md")], gap_minutes=30)
    assert [m["turn"] for m in s.keep_marks] == [2]
    assert s.important_tags == [] and s.done_tags == []


def test_a_transcript_is_read_one_line_at_a_time_and_its_times_kept_by_use(tmp_path, monkeypatch) -> None:
    """A 330 MB transcript read whole took the server to 2.5 GB at start
    (docs/running.md); lines are read one at a time, and the files asked
    for last keep their times, up to a number of times held."""
    from backend import turntimes as tt
    files = []
    for i in range(3):
        f = tmp_path / f"t{i}.jsonl"
        f.write_text('{"type": "user", "timestamp": "2026-10-20T10:00:00"}\nnot json\n[1]\n'
                     '{"type": "assistant", "timestamp": "2026-10-20T10:01:00"}\n', encoding="utf-8")
        files.append(f)
    assert hasattr(tt._lines(files[0]), "__next__")          # a generator, not a list
    assert [r["type"] for r in tt._lines(files[0])] == ["user", "assistant"]
    assert list(tt._lines(tmp_path / "missing.jsonl")) == []
    monkeypatch.setattr(tt, "POINTS_KEPT", 100)
    monkeypatch.setattr(tt, "FILES_KEPT", 2)                  # two files at most
    monkeypatch.setattr(tt, "_points_cache", {})
    tt.points_of(files[0]); tt.points_of(files[1])
    tt.points_of(files[0])                                    # used again: kept
    tt.points_of(files[2])                                    # the least used goes
    assert set(tt._points_cache) == {str(files[0]), str(files[2])}


def test_one_file_too_large_to_keep_is_read_but_not_kept(tmp_path, monkeypatch) -> None:
    from backend import turntimes as tt
    f = tmp_path / "big.jsonl"
    f.write_text("".join('{"type": "user", "timestamp": "2026-10-20T10:00:0%d"}\n' % i for i in range(8)), encoding="utf-8")
    monkeypatch.setattr(tt, "POINTS_KEPT", 8)
    monkeypatch.setattr(tt, "_points_cache", {})
    assert len(tt.points_of(f)) == 8 and tt._points_cache == {}


def test_two_hook_stamps_for_one_turn_add_up(tmp_path: Path) -> None:
    """The reply after the tool woke the agent itself (a helper's report)
    is a second stamp for the same turn: the turn's stretches add up and
    its end is the later one; the last stamp used to replace the first."""
    folder = _chat(tmp_path, [
        {"turn": 1, "start": "2026-11-04T15:36:41", "end": "2026-11-04T15:40:09", "source": "hook",
         "busy": [["2026-11-04T15:36:41", "2026-11-04T15:40:09"]], "active_sec": 200, "helper_sec": 0},
        {"turn": 1, "start": "2026-11-04T15:40:09", "end": "2026-11-04T18:40:00", "source": "hook",
         "busy": [["2026-11-04T18:30:00", "2026-11-04T18:40:00"]], "active_sec": 600, "helper_sec": 1000},
    ])
    got = turntimes.times(folder)[1]
    assert got.end.isoformat() == "2026-11-04T18:40:00"
    assert len(got.busy or []) == 2 and got.active_sec == 800 and got.helper_sec == 1000


def test_unchanged_backfill_does_not_parse_chat_again(tmp_path, monkeypatch):
    from backend import sessions

    folder = _chat(tmp_path, meta={"tool": "claude-code", "session_ref": "sess-1"})
    claude = _transcript(tmp_path)
    root = tmp_path / "data"
    assert turntimes.backfill(root, claude_dir=claude) == 2
    output = folder / "turns.jsonl"
    original = output.read_bytes()
    monkeypatch.setattr(turntimes, "_points_cache", {})

    reads = []
    parse = sessions.parse_chat

    def tracked(path, **kwargs):
        reads.append(path)
        return parse(path, **kwargs)

    monkeypatch.setattr(sessions, "parse_chat", tracked)
    assert turntimes.backfill(root, claude_dir=claude) == 0
    # Usage backfill may update meta.json after turn timings were checked.
    meta = folder / "meta.json"
    contents = json.loads(meta.read_text(encoding="utf-8"))
    meta.write_text(json.dumps({**contents, "usage_backfill": {"result": "done"}}), encoding="utf-8")
    assert turntimes.backfill(root, claude_dir=claude) == 0
    assert output.read_bytes() == original
    assert reads == []


def test_backfill_checkpoint_rechecks_damaged_state_and_recovers_missing_output(tmp_path, monkeypatch):
    from backend import sessions

    folder = _chat(tmp_path, meta={"tool": "claude-code", "session_ref": "sess-1"})
    claude = _transcript(tmp_path)
    root = tmp_path / "data"
    output = folder / "turns.jsonl"
    checkpoint = folder / turntimes.BACKFILL_CHECKPOINT
    assert turntimes.backfill(root, claude_dir=claude) == 2
    original = output.read_bytes()
    reads = []
    parse = sessions.parse_chat

    def tracked(path, **kwargs):
        reads.append(path)
        return parse(path, **kwargs)

    monkeypatch.setattr(sessions, "parse_chat", tracked)
    checkpoint.write_text("{truncated", encoding="utf-8")
    assert turntimes.backfill(root, claude_dir=claude) == 0
    assert reads == [folder / "chat.md"]
    assert output.read_bytes() == original
    assert turntimes.backfill(root, claude_dir=claude) == 0
    assert reads == [folder / "chat.md"]

    output.unlink()
    assert turntimes.backfill(root, claude_dir=claude) == 2
    assert output.read_bytes() == original
    assert reads == [folder / "chat.md"] * 2


def test_backfill_checkpoint_rechecks_changed_session_and_new_helper(tmp_path):
    import os
    from datetime import datetime

    folder = _chat(tmp_path, meta={"tool": "claude-code", "session_ref": "sess-1"})
    claude = _transcript(tmp_path)
    root = tmp_path / "data"
    assert turntimes.backfill(root, claude_dir=claude) == 2
    transcript = claude / "-work" / "sess-1.jsonl"
    output = folder / "turns.jsonl"
    helper = transcript.with_suffix("") / "subagents" / "agent-new.jsonl"
    helper.parent.mkdir(parents=True)

    def activity(at):
        stamp = datetime.fromisoformat(f"2026-09-29T{at}").astimezone().isoformat()
        return json.dumps(_rec("assistant", stamp, "new activity")) + "\n"

    helper.write_text(activity("10:21:00") + activity("10:22:00"), encoding="utf-8")
    newer = output.stat().st_mtime_ns + 1_000_000
    os.utime(helper, ns=(newer, newer))
    assert turntimes.backfill(root, claude_dir=claude) == 2
    assert turntimes.times(folder)[2].helper_sec == 60
    with transcript.open("a", encoding="utf-8") as file:
        file.write(activity("10:27:00"))
    newer = output.stat().st_mtime_ns + 1_000_000
    os.utime(transcript, ns=(newer, newer))
    assert turntimes.backfill(root, claude_dir=claude) == 2
    assert turntimes.times(folder)[2].end.strftime("%H:%M") == "10:27"


def test_backfill_does_not_checkpoint_a_chat_that_moved_during_read(tmp_path, monkeypatch):
    from backend import sessions

    folder = _chat(tmp_path, meta={"tool": "claude-code", "session_ref": "sess-1"})
    claude = _transcript(tmp_path)
    root = tmp_path / "data"
    parse = sessions.parse_chat

    def moved(path, **kwargs):
        got = parse(path, **kwargs)
        path.write_text(CHAT.replace("T10:00:00", "T10:00:01"), encoding="utf-8")
        return got

    output = folder / "turns.jsonl"
    checkpoint = folder / turntimes.BACKFILL_CHECKPOINT
    with monkeypatch.context() as patch:
        patch.setattr(sessions, "parse_chat", moved)
        assert turntimes.backfill(root, claude_dir=claude) == 0
    assert not checkpoint.exists()
    assert not output.exists()
    assert turntimes.backfill(root, claude_dir=claude) == 2
    assert checkpoint.exists()
    row = json.loads(output.read_text(encoding="utf-8").splitlines()[0])
    assert row["start"] == "2026-09-29T10:00:01"


def test_same_size_chat_replacement_with_old_mtime_retimes(tmp_path):
    import os

    folder = _chat(tmp_path, meta={"tool": "claude-code", "session_ref": "sess-1"})
    claude = _transcript(tmp_path)
    root = tmp_path / "data"
    assert turntimes.backfill(root, claude_dir=claude) == 2
    chat = folder / "chat.md"
    before = chat.stat()
    replacement = chat.with_suffix(".tmp")
    replacement.write_text(CHAT.replace("T10:00:00", "T10:00:01"), encoding="utf-8")
    os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
    replacement.replace(chat)
    assert turntimes.backfill(root, claude_dir=claude) == 2
    row = json.loads((folder / "turns.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert row["start"] == "2026-09-29T10:00:01"


def test_backfill_checkpoint_rejects_future_timestamp_and_incomplete_shape(tmp_path):
    folder = _chat(tmp_path, meta={"tool": "claude-code", "session_ref": "sess-1"})
    claude = _transcript(tmp_path)
    root = tmp_path / "data"
    output = folder / "turns.jsonl"
    checkpoint = folder / turntimes.BACKFILL_CHECKPOINT
    assert turntimes.backfill(root, claude_dir=claude) == 2
    original = output.read_bytes()
    saved = json.loads(checkpoint.read_text(encoding="utf-8"))
    checkpoint.write_text(json.dumps({**saved, "checked_at": "9999-12-31T23:59:59-12:00"}), encoding="utf-8")
    assert turntimes.backfill(root, claude_dir=claude) == 0
    assert output.read_bytes() == original
    assert json.loads(checkpoint.read_text(encoding="utf-8"))["checked_at"] != "9999-12-31T23:59:59-12:00"

    saved = json.loads(checkpoint.read_text(encoding="utf-8"))
    del saved["output"]
    checkpoint.write_text(json.dumps(saved), encoding="utf-8")
    output.unlink()
    assert turntimes.backfill(root, claude_dir=claude) == 2
    assert output.read_bytes() == original


def _long_chat(tmp_path: Path, n: int) -> tuple[Path, Path, Path]:
    """A chat of ``n`` turns ten minutes apart that no hook timed, and its transcript."""
    root, claude = tmp_path / "data", tmp_path / "claude"
    folder = root / "projects" / "app" / "chats" / "cc-long"
    folder.mkdir(parents=True)
    (folder / "meta.json").write_text(json.dumps({"tool": "claude-code", "session_ref": "sess-l"}), encoding="utf-8")
    log = claude / "p" / "sess-l.jsonl"
    log.parent.mkdir(parents=True)
    for i in range(1, n + 1):
        _more(folder, log, i)
    return root, claude, log


def _more(folder: Path, log: Path, i: int, *, hook: bool = False, answered: bool = True) -> None:
    from datetime import datetime, timedelta

    at = datetime(2026, 9, 1, 9) + timedelta(minutes=10 * i)
    end = at + timedelta(minutes=3)
    with open(folder / "chat.md", "a", encoding="utf-8") as f:
        f.write(f"\n## Turn {i} \u00b7 {at.isoformat()}\n**User**: ask {i}\n**Agent**: said {i}\n")
    utc = lambda d: d.astimezone().isoformat()  # noqa: E731
    with open(log, "a", encoding="utf-8") as f:
        f.write(json.dumps(_rec("user", utc(at), f"ask {i}")) + "\n")
        if answered:
            f.write(json.dumps(_rec("assistant", utc(at + timedelta(minutes=1)), "working")) + "\n")
            f.write(json.dumps(_rec("assistant", utc(end), f"said {i}")) + "\n")
    if hook:
        with open(folder / "turns.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"turn": i, "start": at.isoformat(), "end": end.isoformat(), "active_sec": 180,
                                "helper_sec": 0, "busy": [[at.isoformat(), end.isoformat()]], "source": "hook"}) + "\n")


@pytest.fixture
def transcript_reads(monkeypatch):
    reads: list[Path] = []
    lines = turntimes._lines

    def counted(path, **kwargs):
        if "claude" in Path(path).parts:
            reads.append(Path(path))
        return lines(path, **kwargs)

    monkeypatch.setattr(turntimes, "_lines", counted)
    monkeypatch.setattr(turntimes, "_points_cache", {})
    monkeypatch.setattr(turntimes, "POINTS_KEPT", 4)      # a transcript too large to be kept, as the long chats' are
    return reads


def test_a_start_reads_a_transcript_once_and_not_at_all_when_its_turns_are_settled(tmp_path, transcript_reads):
    root, claude, log = _long_chat(tmp_path, 20)
    folder = root / "projects" / "app" / "chats" / "cc-long"
    assert turntimes.backfill(root, claude_dir=claude) == 20
    assert transcript_reads == [log]
    _more(folder, log, 21, hook=True)
    turntimes.backfill(root, claude_dir=claude)      # the twentieth turn has a next one now
    before = (folder / "turns.jsonl").read_bytes()
    transcript_reads.clear()
    for i in (22, 23):
        _more(folder, log, i, hook=True)
        before += (folder / "turns.jsonl").read_bytes()[len(before):]
        assert turntimes.backfill(root, claude_dir=claude) == 0
    assert transcript_reads == [] and (folder / "turns.jsonl").read_bytes() == before


@pytest.mark.parametrize("change", ["missed by the hook", "chat rewritten", "times damaged", "transcript replaced",
                                    "transcript cut", "helper", "old checkpoint"])
def test_settled_turns_are_timed_again_when_anything_they_came_from_changed(tmp_path, transcript_reads, change):
    root, claude, log = _long_chat(tmp_path, 4)
    folder = root / "projects" / "app" / "chats" / "cc-long"
    turntimes.backfill(root, claude_dir=claude)
    _more(folder, log, 5, hook=True)
    turntimes.backfill(root, claude_dir=claude)
    checkpoint = folder / turntimes.BACKFILL_CHECKPOINT
    saved = json.loads(checkpoint.read_text(encoding="utf-8"))
    _more(folder, log, 6, hook=change != "missed by the hook")
    chat, times = folder / "chat.md", folder / "turns.jsonl"
    if change == "chat rewritten":
        chat.write_text(chat.read_text(encoding="utf-8").replace("T09:20:00", "T09:21:00"), encoding="utf-8")
    elif change == "times damaged":
        times.write_text(times.read_text(encoding="utf-8").replace('"active_sec": 180', '"active_sec": 7', 1), encoding="utf-8")
    elif change == "transcript replaced":
        other = log.with_suffix(".new")
        other.write_bytes(log.read_bytes())
        other.replace(log)
    elif change == "transcript cut":
        saved["settled"]["logs"][str(log)][2] += 10_000
        checkpoint.write_text(json.dumps(saved), encoding="utf-8")
    elif change == "helper":
        helper = log.with_suffix("") / "subagents" / "agent-1.jsonl"
        helper.parent.mkdir(parents=True)
        helper.write_text(json.dumps(_rec("assistant", json.loads(log.read_text(encoding="utf-8").splitlines()[1])["timestamp"], "x")) + "\n",
                          encoding="utf-8")
    elif change == "old checkpoint":
        del saved["settled"]
        checkpoint.write_text(json.dumps(saved), encoding="utf-8")
    transcript_reads.clear()
    turntimes.backfill(root, claude_dir=claude)
    assert transcript_reads.count(log) == 1
    got = times.read_bytes()
    checkpoint.unlink()
    turntimes.backfill(root, claude_dir=claude)
    assert times.read_bytes() == got
