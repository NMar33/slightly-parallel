"""The saved draft is authoritative input corroborated by the actual screen."""

from __future__ import annotations

import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest

from backend import draftdelivery, drafteditor, msgdeliver, msgledger, termlib
from tests.test_agent_messages import _CLAUDE_COMPOSERS, _CODEX_WRAPPED_COMPOSERS


def test_draft_delivery_can_be_imported_before_settings():
    result = subprocess.run([sys.executable, "-c", "import backend.draftdelivery"],
                            cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


def test_existing_draft_screen_requires_the_exact_complete_recorded_line():
    frame = next(frame for frame in _CLAUDE_COMPOSERS if frame["name"] == "empty")
    text = "first half  stay"
    screen = frame["screen"].replace("❯\u00a0", "❯\u00a0" + text, 1)
    assert msgdeliver.draft_matches(screen, "claude-code", frame["cursor_row"], 2 + len(text), text)
    assert not msgdeliver.draft_matches(screen, "claude-code", frame["cursor_row"], 2, text)
    assert not msgdeliver.draft_matches(screen, "claude-code", frame["cursor_row"], 2 + len(text), "different")
    assert not msgdeliver.draft_matches(screen.replace(text, text + "\n  continuation"),
                                        "claude-code", frame["cursor_row"], 2 + len(text), text)
    assert not msgdeliver.draft_matches(screen + "\n  draft stashed", "claude-code", frame["cursor_row"], 2 + len(text), text,
                                        reject_stash=True)


def test_codex_screen_without_a_known_footer_is_ambiguous():
    frame = _CODEX_WRAPPED_COMPOSERS[-1]["screen"]
    text = "a long way"
    screen = frame.replace("\x1b[2mAsk Codex to do anything\x1b[0m", text, 1)
    assert msgdeliver.draft_matches(screen, "codex", 0, 2 + len(text), text)
    assert not msgdeliver.draft_matches(screen.replace("\n \n", "\n [Image #1]\n"),
                                        "codex", 0, 2 + len(text), text)


def test_draft_is_restored_even_when_inbox_takes_message_during_stash(tmp_path, monkeypatch):
    sid = "t01234567"
    agent = "cc-01234567"
    candidate = draftdelivery.Candidate(agent, "claude-code", ("%1",), 4, "operator draft", 0)
    row = {"id": "msg_123", "to_agent": agent, "delivered_via": "", "codex_thread": "", "terminal_sid": "",
           "terminal_state": ""}
    monkeypatch.setattr(msgledger, "find", lambda *_: row)
    monkeypatch.setattr(msgledger, "terminal_text", lambda *_: "automatic message")
    # The text goes into a tmux buffer before the claim; the inbox takes the
    # message in between.
    monkeypatch.setattr(termlib, "tmux", lambda *args, **_: subprocess.CompletedProcess(args, 0, "", ""))
    monkeypatch.setattr(msgledger, "claim_terminal", lambda *_: None)
    monkeypatch.setattr(msgdeliver, "_check", lambda *_, **__: (sid, None, msgdeliver.WHY_INPUT))
    monkeypatch.setattr(msgdeliver, "_move_draft", lambda *_: ({"id": "%1"}, candidate))

    assert msgdeliver._try_in_pane(tmp_path, sid, "msg_123") == (False, "taken by another way meanwhile")
    [(waiting_sid, waiting)] = draftdelivery.awaiting_automatic_restore(tmp_path)
    assert (waiting_sid, waiting.revision, waiting.pane) == (sid, 4, ("%1",))


def test_refused_guarded_delivery_restores_draft_and_keeps_copy_until_redraw(tmp_path, monkeypatch):
    text, frame = "operator draft", "1:16\n❯ operator draft"
    pane = {"id": "%1", "session": "$1", "pid": "123", "fg": "claude", "clients": ""}
    candidate = draftdelivery.Candidate(AGENT, "claude-code", draftdelivery.pane_identity(pane), 0, text, 0)
    row = {"id": "msg_123", "to_agent": AGENT, "delivered_via": "", "codex_thread": "",
           "terminal_sid": "", "terminal_state": ""}
    stashed = redrawn = False
    submitted, restored, ledger = [], [], []

    def move_draft(*_):
        nonlocal stashed
        draftdelivery.save(tmp_path, SID, candidate, pane, frame=frame)
        stashed = True
        return pane, candidate

    def check(*_, **__):
        return (SID, pane, "") if stashed else (SID, None, msgdeliver.WHY_INPUT)

    def draft_check(*_, draft_probe=False, **__):
        if draft_probe:
            return {**pane, "draft_row": frame} if redrawn else None
        return pane

    monkeypatch.setattr(msgledger, "find", lambda *_: row)
    monkeypatch.setattr(msgledger, "claim_terminal", lambda *_: row)
    monkeypatch.setattr(msgledger, "begin_terminal", lambda *_: True)
    monkeypatch.setattr(msgledger, "terminal_text", lambda *_: "automatic message")
    monkeypatch.setattr(msgledger, "finish_terminal", lambda *_, **state: ledger.append(state))
    monkeypatch.setattr(msgdeliver, "_check", check)
    monkeypatch.setattr(msgdeliver, "_move_draft", move_draft)
    monkeypatch.setattr(msgdeliver, "_submit", lambda *args: submitted.append(args[-1]) or False)
    monkeypatch.setattr(msgdeliver, "_draft_check", draft_check)
    monkeypatch.setattr(msgdeliver, "_claude_stash_present", lambda *_: not redrawn)
    monkeypatch.setattr(msgdeliver, "_guarded_pane_action", lambda *args: restored.append(args[-1]) or True)
    monkeypatch.setattr(termlib, "tmux", lambda *args, **_: subprocess.CompletedProcess(args, 0, "", ""))

    assert not msgdeliver._try_in_pane(tmp_path, SID, row["id"])[0]
    assert submitted == ["sp-msg_123"] and ledger == [{"sent": False, "untouched": True}]
    [(_, auto)] = draftdelivery.awaiting_automatic_restore(tmp_path)
    assert not msgdeliver.restore_draft(tmp_path, SID, automatic=auto)
    assert restored == ["send-keys -t %1 C-s"]
    assert draftdelivery.saved(tmp_path, SID)["text"] == text

    [(_, verifying)] = draftdelivery.awaiting_automatic_restore(tmp_path)
    redrawn = True
    assert msgdeliver.restore_draft(tmp_path, SID, automatic=verifying)
    assert draftdelivery.saved(tmp_path, SID) is None
    assert restored == ["send-keys -t %1 C-s"]


def test_draft_probe_failure_does_not_interrupt_operator_input(tmp_path, monkeypatch):
    sid = "t01234567"
    written = []

    def probe(*_):
        raise ValueError("composer changed")

    def write(data):
        written.append(data)
        return "written"

    monkeypatch.setattr(draftdelivery, "start_input", probe)
    with termlib.operator_intent(tmp_path, sid):
        assert termlib.write_operator(tmp_path, sid, write, b"operator input", typed=True) == "written"
    assert written == [b"operator input"]


def test_codex_draft_editor_only_clears_after_exact_export_is_saved(tmp_path):
    folder = tmp_path / "bridge"
    source = tmp_path / "composer"
    token = "a" * 32
    text = "  привет 🙂\n\n  second line \n"
    source.write_bytes(text.encode())
    accepted = []
    with ThreadPoolExecutor() as executor:
        pending = []

        def trigger():
            pending.append(executor.submit(drafteditor.handoff, folder, source, token))
            return True

        def accept(before):
            assert source.read_bytes() == text.encode()
            accepted.append(before)
            return True

        assert drafteditor.transfer(folder, token, "stash", "", trigger, accept)
        assert pending[-1].result() == 0
        assert accepted == [text]
        assert source.read_bytes() == b""

        source.write_bytes(text.encode())
        assert drafteditor.transfer(folder, token, "verify", "", trigger, accept)
        assert pending[-1].result() == 1
        assert source.read_bytes() == text.encode()

        # Antigravity verify_keep exits 0 without touching the file so agy keeps
        # the draft and trailing spaces instead of replacing the composer with an error.
        trailing = "keep trailing spaces  "
        source.write_bytes(trailing.encode())
        before_stat = source.stat()
        assert drafteditor.transfer(folder, token, "verify_keep", "", trigger, lambda before: before == trailing)
        assert pending[-1].result() == 0
        assert source.read_bytes() == trailing.encode()
        assert source.stat().st_mtime_ns == before_stat.st_mtime_ns


def test_codex_retries_exact_verification_without_reinserting_the_draft(tmp_path, monkeypatch):
    agent = "codex-01234567"
    text = "exact  draft"
    pane = {"id": "%1", "session": "$1", "pid": "123", "fg": "codex", "clients": ""}
    candidate = draftdelivery.Candidate(agent, "codex", draftdelivery.pane_identity(pane), 0, text, 0)
    draftdelivery.save(tmp_path, SID, candidate, pane)
    draftdelivery.keep_for_automatic_restore(tmp_path, SID, candidate)
    operations = []
    rendered = False

    def check(*_, **__):
        return (SID, None, msgdeliver.WHY_INPUT) if rendered else (SID, pane, "")

    def draft_check(*_, draft_probe=False):
        if draft_probe:
            return {**pane, "draft_row": text} if rendered else None
        return None if rendered else pane

    def transfer(_folder, _token, operation, replacement, _trigger, accept, **_):
        nonlocal rendered
        operations.append(operation)
        if operation == "restore":
            assert not rendered and replacement == text and accept("")
            rendered = True
            return True
        assert operation == "verify" and rendered
        if operations.count("verify") == 1:
            return False  # tmux deferred the first guarded Ctrl-G during redraw
        before = text + " " if operations.count("verify") == 2 else text
        return accept(before)

    monkeypatch.setattr(msgdeliver, "_check", check)
    monkeypatch.setattr(msgdeliver, "_draft_check", draft_check)
    monkeypatch.setattr(msgdeliver, "_draft_connection", lambda *_: (tmp_path, "token"))
    monkeypatch.setattr(drafteditor, "transfer", transfer)
    [(_, auto)] = draftdelivery.awaiting_automatic_restore(tmp_path)
    assert not msgdeliver.restore_draft(tmp_path, SID, automatic=auto)
    assert draftdelivery.saved(tmp_path, SID)["text"] == text
    [(_, verifying)] = draftdelivery.awaiting_automatic_restore(tmp_path)
    assert verifying.verifying
    assert not msgdeliver.restore_draft(tmp_path, SID, automatic=verifying)
    assert draftdelivery.saved(tmp_path, SID)["text"] == text
    assert msgdeliver.restore_draft(tmp_path, SID, automatic=verifying)
    assert draftdelivery.saved(tmp_path, SID) is None
    assert operations == ["restore", "verify", "verify", "verify"]


def test_codex_editor_does_not_take_attachment_markers(tmp_path):
    folder = tmp_path / "bridge"
    source = tmp_path / "composer"
    folder.mkdir()
    source.write_bytes(b"[Image #1]\n")
    drafteditor.store(folder / "request.json", {"id": "request", "launch": "token", "expires": 1e99, "operation": "stash"})
    assert drafteditor.handoff(folder, source, "token") == 1
    assert source.read_bytes() == b"[Image #1]\n"
    assert not (folder / "prepared.json").exists()


def test_draft_restore_verifies_on_later_frame_without_sending_again(tmp_path, monkeypatch):
    sid, agent = "t01234567", "cc-01234567"
    text = "start  text\n  second line\n"
    composer = "1:13\n❯ start  text\n    second line\n"
    pane = {"id": "%1", "session": "$1", "pid": "9", "fg": "claude", "clients": "", "draft_row": composer}
    candidate = draftdelivery.Candidate(agent, "claude-code", draftdelivery.pane_identity(pane), 0, text, 0)
    draftdelivery.save(tmp_path, sid, candidate, pane, frame=composer)
    draftdelivery.keep_for_automatic_restore(tmp_path, sid, candidate)
    [(_, waiting)] = draftdelivery.awaiting_automatic_restore(tmp_path)
    draftdelivery.verify_when_ready(tmp_path, sid, waiting)
    [(_, verifying)] = draftdelivery.awaiting_automatic_restore(tmp_path)
    monkeypatch.setattr(msgdeliver, "_draft_check", lambda *_, **__: pane)
    monkeypatch.setattr(msgdeliver, "_claude_stash_present", lambda *_: False)

    assert msgdeliver.restore_draft(tmp_path, sid, automatic=verifying)
    assert draftdelivery.saved(tmp_path, sid) is None
    assert not draftdelivery.awaiting_automatic_restore(tmp_path)


SID = "t01234567"
AGENT = "cc-01234567"


@pytest.mark.parametrize("capture", ["failure", "still_stashed", "confirmed"])
def test_claude_copy_retired_only_after_stash_check(tmp_path, monkeypatch, capture):
    fixture = next(f for f in _CLAUDE_COMPOSERS if f["name"] == "empty")
    text = "operator draft"
    display = fixture["screen"].replace("❯\u00a0", "❯\u00a0" + text, 1)
    row = fixture["cursor_row"]
    frame = msgdeliver._claude_draft_frame(display, 2 + len(text), row)
    assert frame, repr(display)
    pane = {"id": "%1", "session": "$1", "pid": "123", "fg": "claude", "clients": "", "draft_row": frame}
    candidate = draftdelivery.Candidate(AGENT, "claude-code", draftdelivery.pane_identity(pane), 0, text, 0)
    draftdelivery.save(tmp_path, SID, candidate, pane, frame=frame)
    draftdelivery.keep_for_automatic_restore(tmp_path, SID, candidate)
    [(_, auto)] = draftdelivery.awaiting_automatic_restore(tmp_path)
    draftdelivery.verify_when_ready(tmp_path, SID, auto)
    [(_, verifying)] = draftdelivery.awaiting_automatic_restore(tmp_path)
    monkeypatch.setattr(msgdeliver, "_draft_check", lambda *args, **kwargs: pane)

    def capture_status(root, *args):
        assert args[:2] == ("capture-pane", "-p")
        if capture == "failure":
            return subprocess.CompletedProcess(args, 1, "", "temporary capture failure")
        suffix = "\ndraft stashed" if capture == "still_stashed" else ""
        return subprocess.CompletedProcess(args, 0, display + suffix, "")

    monkeypatch.setattr(termlib, "tmux_read", capture_status)
    restored = msgdeliver.restore_draft(tmp_path, SID, automatic=verifying)
    assert restored is (capture == "confirmed")
    assert (draftdelivery.saved(tmp_path, SID) is None) is (capture == "confirmed")


def test_manual_native_restore_keeps_copy_if_stash_still_present(tmp_path, monkeypatch):
    text = "first\nsecond"
    frame = "1:8\n❯ first\n  second"
    empty = {"id": "%1", "session": "$1", "pid": "123", "fg": "claude", "clients": ""}
    ready = {**empty, "draft_row": frame}
    candidate = draftdelivery.Candidate(AGENT, "claude-code", draftdelivery.pane_identity(empty), 0, text, 0)
    draftdelivery.save(tmp_path, SID, candidate, empty, frame=frame)
    sent = []
    monkeypatch.setattr(msgdeliver, "_check", lambda *args, **kwargs: (SID, empty, ""))
    monkeypatch.setattr(msgdeliver, "_draft_check", lambda *args, **kwargs: ready if sent else empty)
    monkeypatch.setattr(msgdeliver, "_guarded_pane_action", lambda *args, **kwargs: sent.append(args[-1]) or True)
    monkeypatch.setattr(msgdeliver, "_DRAFT_REDRAW_ATTEMPTS", 1)
    monkeypatch.setattr(termlib, "tmux_read",
                        lambda *args: subprocess.CompletedProcess(args, 0, "draft stashed", ""))

    assert not msgdeliver.restore_saved_draft(tmp_path, SID)
    assert sent == ["send-keys -t %1 C-s"]
    assert draftdelivery.saved(tmp_path, SID)["text"] == text


def test_operator_intent_before_grant_does_not_clear_codex_source(tmp_path, monkeypatch):
    agent = "codex-01234567"
    folder, source = tmp_path / "bridge", tmp_path / "composer"
    original = "operator draft"
    source.write_text(original)
    pane = {"id": "%1", "session": "$1", "pid": "123", "fg": "codex", "clients": "", "draft_row": original}
    grant_pending, operator_entered = Event(), Event()
    token = "a" * 32
    store = drafteditor.store
    monkeypatch.setattr(msgdeliver, "_draft_check", lambda *args, **kwargs: pane)
    monkeypatch.setattr(msgdeliver, "_draft_connection", lambda *args: (folder, token))
    monkeypatch.setattr(msgdeliver, "_pane", lambda *args: pane)
    monkeypatch.setattr(draftdelivery, "observe_editor", lambda *args: True)

    def observe_grant(path, value):
        if path.name == "grant.pending":
            grant_pending.set()
            assert operator_entered.wait(1)
        store(path, value)

    monkeypatch.setattr(drafteditor, "store", observe_grant)

    def write_key():
        assert grant_pending.wait(1)
        with termlib.operator_intent(tmp_path, SID):
            operator_entered.set()

            def write(data):
                with source.open("ab") as stream:
                    stream.write(data)
                return "written"

            assert termlib.write_operator(tmp_path, SID, write, b"!") == "written"

    with ThreadPoolExecutor(3) as pool:
        handoffs = []

        def trigger(*args):
            handoffs.append(pool.submit(drafteditor.handoff, folder, source, token))
            return True

        monkeypatch.setattr(msgdeliver, "_draft_editor_key", trigger)
        writer = pool.submit(write_key)
        assert msgdeliver._move_editor_draft(tmp_path, SID, agent) == (None, None)
        writer.result(timeout=3)
        assert handoffs
        handoffs[0].result(timeout=3)
    saved = draftdelivery.saved(tmp_path, SID)
    assert saved is None or saved["text"] == original
    assert source.read_text() == original + "!"


def test_restored_cli_gets_scoped_editor_without_running_a_shell(tmp_path, monkeypatch):
    monkeypatch.setattr(drafteditor, "_launch_environment",
                        lambda *args: {drafteditor.ENV_KEY: "token", "VISUAL": "/editor", "EDITOR": "/editor"})
    monkeypatch.setattr(termlib, "tmux_read", lambda _root, *args:
                        subprocess.CompletedProcess(args, 0, f"{args[-1]}=/opt/editor --wait\n", ""))

    assert drafteditor.for_restore(tmp_path, SID, "/opt/agent bin/codex") == [
        "-e", "SP_DRAFT_EDITOR=token",
        "-e", "VISUAL=/editor",
        "-e", "EDITOR=/editor",
        "-e", "SP_DRAFT_EDITOR_DELEGATE=/opt/editor --wait",
    ]
    assert drafteditor.for_restore(tmp_path, SID, "/usr/local/bin/agy")[:2] == ["-e", "SP_DRAFT_EDITOR=token"]
    assert drafteditor.for_restore(tmp_path, SID, "/usr/local/bin/opencode")[:2] == ["-e", "SP_DRAFT_EDITOR=token"]
    assert drafteditor.for_restore(tmp_path, SID, r"C:\Program Files\OpenCode\opencode.exe")[:2] == ["-e", "SP_DRAFT_EDITOR=token"]
    assert drafteditor.for_restore(tmp_path, SID, "/opt/bin/agy.exe")[:2] == ["-e", "SP_DRAFT_EDITOR=token"]
    assert drafteditor.for_restore(tmp_path, SID, "/opt/bin/codex.cmd")[:2] == ["-e", "SP_DRAFT_EDITOR=token"]
    assert drafteditor.for_restore(tmp_path, SID, "CLAUDE.EXE")[:2] == ["-e", "SP_DRAFT_EDITOR=token"]
    assert "SP_DRAFT_EDITOR=" in drafteditor.for_launch(tmp_path, SID, "agy --conversation c1")
    assert "SP_DRAFT_EDITOR=" in drafteditor.for_launch(tmp_path, SID, "opencode --session s1")
    assert drafteditor.for_restore(tmp_path, SID, "python") == []


def test_antigravity_busy_task_bar_survey_and_error_classification(tmp_path, monkeypatch):
    """Antigravity busy spinner / task bar / survey / error screens (tk_91e72c49 + tk_653de388)."""
    rule = "─" * 50
    busy_screen = f"⢿  2/5 steps · Thinking... 11s\n{rule}\n> \n{rule}\nesc to cancel · Gemini 4 Neon · high"
    assert msgdeliver._antigravity_busy(busy_screen) is True
    assert msgdeliver._antigravity_error(busy_screen) == ""

    task_bar_screen = (
        f"Done.\n{rule}\n> \n{rule}\n"
        f"  ● [11:28:55] cd .worktrees/demo && pytest running\n"
        f"{rule}\n"
        "  Press up to edit queued messages    Gemini 4 · 1 task(s) · /tasks"
    )
    assert msgdeliver._input_state(task_bar_screen, "antigravity", cursor_row=2, cursor_column=2) is True

    draft_with_rule = f"{rule}\n> first line\n{rule}\nstill typing\n{rule}\n? for shortcuts"
    assert msgdeliver._input_state(draft_with_rule, "antigravity", cursor_row=1, cursor_column=12) is False

    survey_screen = (
        "⚠ NOT_FOUND (code 404): Requested entity was not found\n\n"
        f"{rule}\n"
        "How's the CLI experience so far?\n"
        "[1] Good  [2] Fine  [3] Bad  [0] Skip\n"
        f"{rule}"
    )
    assert msgdeliver._antigravity_modal(survey_screen) == ("action", "How's the CLI experience so far?")
    assert msgdeliver._antigravity_error(survey_screen) == "⚠ NOT_FOUND (code 404): Requested entity was not found"
    assert termlib.startup_question(survey_screen, "antigravity", 3, 0) == ""

    error_above_composer = f"⚠ UNAVAILABLE (code 503): Service unavailable\n{rule}\n> \n{rule}\n? for shortcuts"
    assert msgdeliver._antigravity_error(error_above_composer) == "⚠ UNAVAILABLE (code 503): Service unavailable"

    recovered_screen = (
        "⚠ UNAVAILABLE (code 503): Service unavailable\n"
        "● Recovered on next turn\n"
        f"{rule}\n> \n{rule}\n? for shortcuts"
    )
    assert msgdeliver._antigravity_error(recovered_screen) == ""

    # termlib.listing exposes action modal on survey screens (not startup_question='survey'),
    # and exposes agent_error once the composer is back without a blocking modal.
    sid = "t11223344"
    agent = "ag-11223344"
    termlib.put(tmp_path, {"id": sid, "backend": "tmux", "project": "alpha", "label": "AG", "agent_id": agent, "created": "1"})
    monkeypatch.setattr(termlib, "_link_cache", (None, 0.0, {}))
    monkeypatch.setattr(termlib, "_link_recent_cache", (None, 0.0, {}))
    monkeypatch.setattr(termlib, "_link_meta_cache", (None, {}))
    monkeypatch.setattr(termlib, "_STARTUP_ANSWERS", {})
    monkeypatch.setattr(termlib, "_PANE_ERRORS", {})
    monkeypatch.setattr(termlib, "_PANE_PERMISSIONS", {})
    monkeypatch.setattr(termlib, "tmux_panes", lambda _r: {sid: {"fg": "agy", "activity": 1700000123.0, "dead": False, "pid": "777"}})
    monkeypatch.setattr(termlib, "_read_startup_screens", lambda _r, _sids: {sid: ("3", "0", survey_screen)})
    listed = {r["id"]: r for r in termlib.listing(tmp_path, fresh_links=True, parents={})}
    assert "startup_question" not in listed[sid]
    assert listed[sid]["state"] == "waiting"
    assert listed[sid]["agent_permission"] == {"text": "How's the CLI experience so far?", "at": 1700000123.0, "kind": "action"}
    assert "agent_error" not in listed[sid]

    monkeypatch.setattr(termlib, "tmux_panes", lambda _r: {sid: {"fg": "agy", "activity": 1700000234.0, "dead": False, "pid": "777"}})
    monkeypatch.setattr(termlib, "_read_startup_screens", lambda _r, _sids: {sid: ("2", "2", error_above_composer)})
    listed_err = {r["id"]: r for r in termlib.listing(tmp_path, fresh_links=True, parents={})}
    assert "agent_permission" not in listed_err[sid]
    assert listed_err[sid]["agent_error"] == {"text": "⚠ UNAVAILABLE (code 503): Service unavailable", "at": 1700000234.0}


def test_opencode_input_state_and_busy_detection():
    """OpenCode ┃ / ╹▀▀▀ composer: empty, placeholder (… and ...), centered start screen,
    cursor column checks, aligned ┃/╹, draft, busy, and unreadable (tk_91e72c49)."""
    empty_oc = "\n".join([
        "  ┃                                              ",
        "  ┃                                              ",
        "  ┃  Build · Model-X                             ",
        "  ╹▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀",
        "   /tmp/demo (10%) ctrl+p commands",
    ])
    assert msgdeliver._input_state(empty_oc, "opencode", cursor_row=1, cursor_column=5) is True
    assert msgdeliver._input_state(empty_oc, "opencode", cursor_row=1, cursor_column=8) is False
    assert msgdeliver._input_state(empty_oc, "opencode", cursor_row=1, cursor_column=2) is None

    placeholder_ascii_dim = "\n".join([
        '  ┃  \x1b[2mAsk anything... "Fix broken tests"\x1b[0m          ',
        "  ┃  Build · Model-X                             ",
        "  ╹▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀",
    ])
    assert msgdeliver._input_state(placeholder_ascii_dim, "opencode", cursor_row=0, cursor_column=5) is True

    # Live opencode 1.19.3 home/start screen (256-color): centered ┃ at col 13, cursor at 16 (bar+3),
    # Unicode ellipsis U+2026 styled with theme.textMuted (38;5;8, matching footer `·`) while
    # model name and typed text use theme.text (38;5;255).
    pad = " " * 13
    footer_256 = f"{pad}\x1b[38;5;75m┃\x1b[38;5;15m  \x1b[38;5;75mBuild\x1b[38;5;15m \x1b[38;5;8m·\x1b[38;5;15m \x1b[38;5;255mModel-X\x1b[38;5;15m \x1b[38;5;8mProvider\x1b[38;5;15m"
    bottom_256 = f"{pad}\x1b[38;5;75m╹\x1b[38;5;234m" + "▀" * 47 + "\x1b[38;5;15m"
    centered_placeholder = "\n".join([
        f'{pad}\x1b[38;5;75m┃\x1b[38;5;15m  \x1b[38;5;8mAsk anything… "Explain the architecture"\x1b[38;5;15m',
        footer_256,
        bottom_256,
    ])
    assert msgdeliver._input_state(centered_placeholder, "opencode", cursor_row=0, cursor_column=16) is True
    assert msgdeliver._input_state(centered_placeholder, "opencode", cursor_row=0, cursor_column=20) is False
    assert msgdeliver._input_state(centered_placeholder, "opencode", cursor_row=0, cursor_column=5) is None

    # User typed the literal placeholder string and pressed Home (cursor at bar+3):
    # typed text uses theme.text (38;5;255 != muted 38;5;8) -> must be detected as a draft (False).
    typed_placeholder_home = "\n".join([
        f'{pad}\x1b[38;5;75m┃\x1b[38;5;15m  \x1b[38;5;255mAsk anything… "Explain the architecture"\x1b[38;5;15m',
        footer_256,
        bottom_256,
    ])
    assert msgdeliver._input_state(typed_placeholder_home, "opencode", cursor_row=0, cursor_column=16) is False
    assert msgdeliver._opencode_draft_frame(typed_placeholder_home, 16, 0)

    # Live opencode 1.19.3 truecolor (24-bit RGB): muted 38;2;128;128;128 vs text 38;2;238;238;238.
    footer_rgb = f"{pad}\x1b[38;2;92;156;245m┃\x1b[38;2;255;255;255m  \x1b[38;2;92;156;245mBuild\x1b[38;2;255;255;255m \x1b[38;2;128;128;128m·\x1b[38;2;255;255;255m \x1b[38;2;238;238;238mModel-X\x1b[38;2;255;255;255m"
    bottom_rgb = f"{pad}\x1b[38;2;92;156;245m╹\x1b[38;2;30;30;30m" + "▀" * 47 + "\x1b[38;2;255;255;255m"
    rgb_placeholder = "\n".join([
        f'{pad}\x1b[38;2;92;156;245m┃\x1b[38;2;255;255;255m  \x1b[38;2;128;128;128mAsk anything… "Fix broken tests"\x1b[38;2;255;255;255m',
        footer_rgb,
        bottom_rgb,
    ])
    rgb_typed_home = "\n".join([
        f'{pad}\x1b[38;2;92;156;245m┃\x1b[38;2;255;255;255m  \x1b[38;2;238;238;238mAsk anything… "Fix broken tests"\x1b[38;2;255;255;255m',
        footer_rgb,
        bottom_rgb,
    ])
    assert msgdeliver._input_state(rgb_placeholder, "opencode", cursor_row=0, cursor_column=16) is True
    assert msgdeliver._input_state(rgb_typed_home, "opencode", cursor_row=0, cursor_column=16) is False

    # Unstyled / monochrome screen matching the placeholder text cannot distinguish placeholder
    # from a typed draft with Home -> fail closed as unreadable (None).
    unstyled_placeholder = "\n".join([
        f'{pad}┃  Ask anything… "Explain the architecture"     ',
        f"{pad}┃  Build · Model-X                              ",
        f"{pad}╹▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀",
    ])
    assert msgdeliver._input_state(unstyled_placeholder, "opencode", cursor_row=0, cursor_column=16) is None

    centered_empty = "\n".join([
        f"{pad}┃                                               ",
        f"{pad}┃  Build · Model-X                              ",
        f"{pad}╹▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀",
    ])
    assert msgdeliver._input_state(centered_empty, "opencode", cursor_row=0, cursor_column=16) is True
    assert msgdeliver._input_state(centered_empty, "opencode", cursor_row=0, cursor_column=19) is False
    assert msgdeliver._input_state(centered_empty, "opencode", cursor_row=0, cursor_column=15) is None

    # Mismatched ┃ and ╹ columns must not be read as a composer.
    misaligned = "\n".join([
        "  ┃  \x1b[2mAsk anything…\x1b[0m                               ",
        "  ┃  Build · Model-X                             ",
        f"{pad}╹▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀",
    ])
    assert msgdeliver._input_state(misaligned, "opencode", cursor_row=0, cursor_column=5) is None

    draft_oc = "\n".join([
        "  ┃  finish the refactor                         ",
        "  ┃  Build · Model-X                             ",
        "  ╹▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀",
    ])
    assert msgdeliver._input_state(draft_oc, "opencode", cursor_row=0, cursor_column=24) is False
    assert msgdeliver._input_state(draft_oc, "opencode", cursor_row=0, cursor_column=5) is False
    assert msgdeliver._opencode_draft_frame(draft_oc, 24, 0)

    assert msgdeliver._opencode_busy("  esc again to interrupt") is True
    assert msgdeliver._input_state("Some modal menu without box", "opencode", cursor_row=0, cursor_column=0) is None


def test_draft_editor_key_selects_by_agent_tool_regardless_of_pane_fg(tmp_path, monkeypatch):
    """_draft_editor_key uses agent tool (not pane['fg']) so opencode under node/bun/opencode.exe
    still receives C-x e while other tools receive C-g."""
    sent: list[str] = []
    monkeypatch.setattr(termlib, "operator_editing", lambda *_a: False)
    monkeypatch.setattr(msgdeliver, "_guarded_pane_action", lambda _r, _s, _p, action: sent.append(action) or True)

    for fg in ("opencode", "opencode.exe", "node", "bun", "opencode-linux-x64"):
        pane = {"id": "%1", "fg": fg}
        assert msgdeliver._draft_editor_key(tmp_path, SID, "oc-55667788", pane) is True
        assert sent[-1] == "send-keys -t %1 C-x ; send-keys -t %1 e"

    for agent, fg in (("ag-11223344", "agy"), ("codex-01234567", "codex"), ("cc-01234567", "node")):
        pane = {"id": "%1", "fg": fg}
        assert msgdeliver._draft_editor_key(tmp_path, SID, agent, pane) is True
        assert sent[-1] == "send-keys -t %1 C-g"


@pytest.mark.parametrize("tool,agent,fg", [
    ("antigravity", "ag-11223344", "agy"),
    ("opencode", "oc-55667788", "opencode"),
])
def test_antigravity_and_opencode_move_and_restore_draft_via_editor_and_refuse_without_connection(
    tmp_path, monkeypatch, tool, agent, fg,
):
    """Unified editor draft move → deliver → restore for Antigravity and OpenCode;
    without SP_DRAFT_EDITOR connection, drafts are never touched."""
    from concurrent.futures import ThreadPoolExecutor

    draft_text = "keep this draft safe"
    token = "a" * 32
    folder = drafteditor.folder_for(tmp_path, SID, token)
    source = tmp_path / "draft.md"
    source.write_text(draft_text, encoding="utf-8")

    pane_draft = {
        "id": "%1", "session": "$1", "pid": "200", "fg": fg, "dead": "0",
        "cursor_x": "10", "cursor_y": "1", "width": "80", "attached": "0", "clients": "",
        "draft_row": f"0:10\n{draft_text}",
    }
    pane_empty = {**pane_draft, "cursor_x": "5" if tool == "opencode" else "2", "draft_row": ""}
    state = {"empty": False, "cleared": False, "restored": False}

    def fake_draft_check(root, sid, ag, **kwargs):
        if kwargs.get("draft_probe"):
            return None if state["empty"] else pane_draft
        return pane_empty if state["empty"] else None

    monkeypatch.setattr(msgdeliver, "_draft_check", fake_draft_check)
    monkeypatch.setattr(msgdeliver, "_pane", lambda _r, _s: pane_empty if state["empty"] else pane_draft)
    monkeypatch.setattr(msgdeliver, "_check", lambda _r, _a, **_k: (SID, pane_empty if state["empty"] else None, "" if state["empty"] else msgdeliver.WHY_INPUT))
    monkeypatch.setattr(msgdeliver.app_settings, "load", lambda _r: {"agent.draft_idle_seconds": 0})
    monkeypatch.setattr(draftdelivery, "observe_editor", lambda *_a, **_k: True)
    monkeypatch.setattr(msgdeliver, "_DRAFT_REDRAW_WAIT_S", 0.001)

    # Without SP_DRAFT_EDITOR connection (unsure about restore): never touch the draft.
    monkeypatch.setattr(msgdeliver, "_draft_connection", lambda *_a, **_k: None)
    assert msgdeliver._move_draft(tmp_path, SID, agent) == (None, None)
    assert draftdelivery.saved(tmp_path, SID) is None

    # With SP_DRAFT_EDITOR connection: export, clear, save durably, then restore and verify.
    monkeypatch.setattr(msgdeliver, "_draft_connection", lambda *_a, **_k: (folder, token))

    def fake_guarded(_r, _s, _p, action, **_k):
        if tool == "opencode" and "C-c" in action:
            state["empty"] = True
            state["cleared"] = True
            source.write_text("", encoding="utf-8")
            return True
        return True

    monkeypatch.setattr(msgdeliver, "_guarded_pane_action", fake_guarded)

    with ThreadPoolExecutor(2) as pool:
        handoff_rcs: list[int] = []
        futures = []

        def trigger(*_args):
            def run_handoff():
                rc = drafteditor.handoff(folder, source, token)
                handoff_rcs.append(rc)
                if rc == 0:
                    if source.read_text(encoding="utf-8") == "":
                        state["empty"] = True
                    elif source.read_text(encoding="utf-8") == draft_text:
                        state["empty"] = False
                        state["restored"] = True
                elif tool == "antigravity":
                    # Live agy replaces its composer with an error banner on any non-zero editor exit.
                    source.write_text('Editor "sp" failed: exit status 1', encoding="utf-8")
                    state["restored"] = False
            futures.append(pool.submit(run_handoff))
            return True

        monkeypatch.setattr(msgdeliver, "_draft_editor_key", trigger)
        moved_pane, candidate = msgdeliver._move_draft(tmp_path, SID, agent)
        for fut in futures:
            fut.result(timeout=3)
        assert moved_pane == pane_empty
        assert candidate is not None and candidate.text == draft_text and candidate.tool == tool
        assert draftdelivery.saved(tmp_path, SID)["text"] == draft_text
        if tool == "opencode":
            assert state["cleared"] is True

        # Restore into the proved empty editor and verify exact bytes.
        assert msgdeliver.restore_draft(tmp_path, SID) is True
        for fut in futures:
            fut.result(timeout=3)
        assert state["restored"] is True
        assert source.read_text(encoding="utf-8") == draft_text
        assert draftdelivery.saved(tmp_path, SID) is None
        if tool == "antigravity":
            assert handoff_rcs == [0, 0, 0]


def test_check_maps_antigravity_busy_survey_and_opencode_delivery_states(tmp_path, monkeypatch):
    """_check + waiting_reason: Antigravity spinner -> busy (never draft), survey -> action,
    task bar + empty > -> ready; OpenCode empty -> ready, busy -> busy."""
    rule = "─" * 50
    screens = {
        "ag_busy": f"⢿  2/5 steps · Running... 11s\n{rule}\n> \n{rule}\nesc to cancel · Gemini 4 · high",
        "ag_survey": f"⚠ NOT_FOUND (code 404)\n{rule}\nHow's the CLI experience so far?\n[1] Good  [2] Fine  [3] Bad  [0] Skip\n{rule}",
        "ag_taskbar": f"Done\n{rule}\n> \n{rule}\n  ● [11:28:55] pytest running\n{rule}\n  Press up · 1 task(s) · /tasks",
        "oc_empty": "  ┃                                          \n  ┃                                          \n  ┃  Build · Model-X                         \n  ╹▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀\n   /tmp/demo ctrl+p commands",
        "oc_busy": "  ┃                                          \n  ┃  Build · Model-X                         \n  ╹▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀\n   esc again to interrupt",
    }
    active = {"key": "ag_busy"}

    monkeypatch.setattr(termlib, "tmux_path", lambda: "tmux")
    monkeypatch.setattr(termlib, "get", lambda *_a: {"id": SID, "backend": "tmux"})
    monkeypatch.setattr(msgdeliver, "occupant_why", lambda *_a: "")
    monkeypatch.setattr(msgdeliver, "_clients_owned", lambda *_a: True)

    def fake_tmux_read(_root, *args):
        text = screens[active["key"]]
        if "-S" in args:
            y = int(args[args.index("-S") + 1])
            text = "\n".join(text.split("\n")[y:])
        return subprocess.CompletedProcess(args, 0, text, "")

    monkeypatch.setattr(termlib, "tmux_read", fake_tmux_read)

    def pane_for(fg: str, cx: str, cy: str) -> dict[str, str]:
        return {
            "id": "%1", "session": "$1", "pid": "300", "fg": fg, "dead": "0",
            "active": "1", "window_active": "1", "linked": "0", "sync": "0",
            "input_off": "0", "in_mode": "0", "cursor_x": cx, "cursor_y": cy,
            "width": "80", "attached": "0", "clients": "",
        }

    # Antigravity: busy spinner -> WHY_WORKING ("busy"), never "draft".
    monkeypatch.setattr(msgdeliver, "chat_meta", lambda _r, _a: {"tool": "antigravity", "terminal": SID})
    monkeypatch.setattr(msgdeliver, "_pane", lambda _r, _s: pane_for("agy", "2", "2"))
    _, pane, why = msgdeliver._check(tmp_path, "ag-11223344")
    assert pane is None and why == msgdeliver.WHY_WORKING
    assert msgdeliver.waiting_reason("ag-11223344", why) == "busy"

    # Antigravity: feedback survey -> WHY_ACTION ("action").
    active["key"] = "ag_survey"
    _, pane, why = msgdeliver._check(tmp_path, "ag-11223344")
    assert pane is None and why == msgdeliver.WHY_ACTION
    assert msgdeliver.waiting_reason("ag-11223344", why) == "action"

    # Antigravity: running background task bar with empty composer -> ready to type.
    active["key"] = "ag_taskbar"
    _, pane, why = msgdeliver._check(tmp_path, "ag-11223344")
    assert pane is not None and why == ""

    # OpenCode: empty composer -> ready to type; esc interrupt -> busy.
    monkeypatch.setattr(msgdeliver, "chat_meta", lambda _r, _a: {"tool": "opencode", "terminal": SID})
    monkeypatch.setattr(msgdeliver, "_pane", lambda _r, _s: pane_for("opencode", "5", "1"))
    active["key"] = "oc_empty"
    _, pane, why = msgdeliver._check(tmp_path, "oc-55667788")
    assert pane is not None and why == ""

    active["key"] = "oc_busy"
    monkeypatch.setattr(msgdeliver, "_pane", lambda _r, _s: pane_for("opencode", "5", "0"))
    _, pane, why = msgdeliver._check(tmp_path, "oc-55667788")
    assert pane is None and why == msgdeliver.WHY_WORKING
    assert msgdeliver.waiting_reason("oc-55667788", why) == "busy"


def test_antigravity_permission_prompt_detection_delivery_waiting_and_listing(tmp_path, monkeypatch):
    """Structural agy modal detector: recognizes all known agy 1.5.27 ToolConfirmationModel
    screens ('permission') and unknown/future agy modals ('action') by screen structure
    (numbered 1..N list with '>' cursor + '↑/↓ Navigate' + 'esc to cancel' at any width),
    never auto-clicks, preserves numbered drafts & agent_error, and surfaces tab/sender status."""
    rule = "─" * 80
    first_cmd_line = 'cd "/tmp/demo-app" && grep -rn "pattern" src/ 2>/dev/null'
    std_footer = "\n  ↑/↓ Navigate · tab Amend · ctrl+g edit/expand command\nesc to cancel                                             Claude Opus · high"
    perm_screen = "\n".join([
        "○ Thought for 12.4s (Checking build files...)",
        "● Ran 2 commands (ls src ×2) (ctrl+o to expand)",
        "",
        "Command",
        rule,
        "",
        "Requesting permission for:",
        f"   {first_cmd_line}",
        "| head; rm -rf /tmp/scratch-demo",
        "",
        "Run this command?",
        "> 1. Yes, run command",
        "  2. Yes, and always allow in this conversation for commands that start with 'rm'",
        "  3. Yes, and always allow for commands that start with 'rm' (Persist to settings.json)",
        "  4. No, cancel",
        "",
        "  ↑/↓ Navigate · tab Amend · ctrl+g edit/expand command",
        "esc to cancel                                             Claude Opus · high",
    ])

    # Table of all known ToolConfirmationModel screens from agy 1.5.27 (80/87/120 cols & wrapped).
    known_permission_cases = [
        ("command_default", perm_screen, first_cmd_line),
        ("command_cursor_on_4", perm_screen.replace("> 1. Yes, run command", "  1. Yes, run command").replace("  4. No, cancel", "> 4. No, cancel"), first_cmd_line),
        ("inline_target", "Requesting permission for: write_file /tmp/demo/config.json\n> 1. Yes, allow\n  2. No, cancel" + std_footer, "write_file /tmp/demo/config.json"),
        ("admin_escalation", "Requesting permission for a one-time admin escalation.\nAllow administrator elevation?\n> 1. Yes, elevate\n  2. No, cancel" + std_footer, "Allow administrator elevation?"),
        ("perm_to_file", "Requesting permission to access /tmp/outside-demo\nReason: outside workspace\nAllow access to this file?\n> 1. Yes, allow access\n  2. No, deny permission" + std_footer, "Allow access to this file?"),
        ("allow_url", "https://example.invalid/docs\nAllow access to this URL?\n> 1. Yes, allow access\n  2. No, cancel" + std_footer, "Allow access to this URL?"),
        ("allow_tool", "mcp.lookup_status\nAllow calling this tool?\n> 1. Yes, allow tool call\n  2. No, cancel" + std_footer, "Allow calling this tool?"),
        ("file_edit", f"Edit src/demo.py\n{rule}\n+ print('ok')\nReason: outside workspace\nAccept this file edit?\n> 1. Yes, approve\n  2. No, reject this change\n  ↑/↓ Navigate\nesc to cancel", "Edit src/demo.py"),
        ("file_create", f"Create\n{rule}\nNew file: src/created.py\n+ def run(): pass\nAllow creation of this file?\n> 1. Yes, allow creation\n  2. No, deny creation" + std_footer, "New file: src/created.py"),
        ("custom_permission", "Requested Permission: call external MCP tool\nGrant requested permission?\n> 1. Yes, allow\n  2. No, deny permission" + std_footer, "call external MCP tool"),
        ("sandbox_bypass", f"Command\n{rule}\ndocker build .\n🔓 Allow sandbox bypass for command execution?\n> 1. Yes, run command\n  2. No, cancel" + std_footer, "🔓 Allow sandbox bypass for command execution?"),
        ("long_diff_edit", "\n".join(["Edit src/large_module.py", rule, *[f"+ line_{i} = {i}" for i in range(32)], "Accept this file edit?", "> 1. Yes, approve", "  2. No, reject this change", "  ↑/↓ Navigate", "esc to cancel"]), "Edit src/large_module.py"),
        ("wrapped_80_col_footer", "\n".join([
            "Command", rule, "Requesting permission for:", f"   {first_cmd_line}", "Run this command?",
            "> 1. Yes, run command",
            "  2. Yes, and always allow for commands that start with 'cd'",
            "  3. No, and always deny for commands that start with 'cd'",
            "     (Persist to settings.json)",
            "",
            "  To make Auto the default, use /config → Agent Mode",
            "  ↑/↓ Navigate · tab Amend · ctrl+g",
            "  edit/expand command · Enter Submit · Review artifact",
            "esc to cancel",
            "                                          Claude Opus 5.5 · high",
        ]), first_cmd_line),
        ("wrapped_no_tell_agy", "\n".join([
            "Requesting permission for:", f"   {first_cmd_line}", "Run this command?",
            "> 1. Yes, run command", "  2. No, and tell Antigravity", "     what to do differently",
            "  ↑/↓ Navigate", "esc to cancel",
        ]), first_cmd_line),
        ("with_background_task_bar", "\n".join([
            perm_screen, rule, "  ● [11:28:55] pytest running", rule, "  esc to cancel · 1 task(s) · /tasks",
        ]), first_cmd_line),
    ]
    for name, screen, expected_title in known_permission_cases:
        assert msgdeliver._antigravity_modal(screen) == ("permission", expected_title), name
        assert msgdeliver._antigravity_permission(screen) == expected_title, name

    # Three synthetic unknown agy modal screens -> ('action', title), including narrow wrapped hints.
    unknown_modal_cases = [
        ("deployment_choice", "Select migration strategy:\n> 1. Incremental rollout\n  2. Blue-green switch\n  3. Abort\n\n  ↑/↓ Navigate · Enter Submit\nesc to cancel · Gemini 4 · high", "Select migration strategy:"),
        ("narrow_wrapped_nav", "Confirm cluster region change\n  1. eu-central-1\n> 2. us-east-1\n\n  ↑/↓\n  Navigate\nesc to cancel", "Confirm cluster region change"),
        ("future_prompt", "Future unknown confirmation prompt?\n> 1. Proceed anyway\n  2. Skip step\n  ↑/↓ Navigate\nesc to cancel", "Future unknown confirmation prompt?"),
    ]
    for name, screen, expected_title in unknown_modal_cases:
        assert msgdeliver._antigravity_modal(screen) == ("action", expected_title), name

    # Negative cases: non-modals, numbered drafts in composer, and stale scrollback prompts.
    assert msgdeliver._antigravity_modal("Pick a choice:\n> 1. Yes\n  2. No") is None
    assert msgdeliver._antigravity_modal(f"{rule}\n> 1. fix tests\n{rule}\n? for shortcuts") is None
    assert msgdeliver._antigravity_modal(f"{rule}\n> 1. first\n  2. second\n{rule}\nesc to cancel") is None
    assert msgdeliver._antigravity_modal(perm_screen + f"\n{rule}\n> \n{rule}\n? for shortcuts") is None
    assert msgdeliver._antigravity_modal(perm_screen + f"\n{rule}\n> 1. fix tests\n{rule}\n? for shortcuts") is None
    assert msgdeliver._antigravity_modal(perm_screen + "\n● Ran 1 command\n⚠ NOT_FOUND (code 404): Requested entity was not found") is None
    assert msgdeliver._antigravity_modal(perm_screen + "\n⢿  Running command... 2s") is None
    assert msgdeliver._antigravity_modal(perm_screen + "\nHow's the CLI experience so far?\n[1] Good  [0] Skip") is None
    assert msgdeliver._antigravity_modal(perm_screen + f"\n{rule}\nHow's the CLI experience so far?\n[1] Good  [0] Skip\n{rule}") == (
        "action",
        "How's the CLI experience so far?",
    )
    assert msgdeliver._antigravity_modal(perm_screen + "\nCommand cancelled.") is None

    # Delivery check returns WHY_PERMISSION (not WHY_WORKING despite 'esc to cancel') and never types.
    sid = "t55667788"
    agent = "ag-55667788"
    typed: list[tuple] = []
    monkeypatch.setattr(termlib, "tmux_path", lambda: "tmux")
    monkeypatch.setattr(termlib, "get", lambda *_a: {"id": sid, "backend": "tmux"})
    monkeypatch.setattr(termlib, "tmux", lambda *args, **kwargs: typed.append(args) or subprocess.CompletedProcess(args, 0, "", ""))
    monkeypatch.setattr(msgdeliver, "occupant_why", lambda *_a: "")
    monkeypatch.setattr(msgdeliver, "_clients_owned", lambda *_a: True)
    monkeypatch.setattr(msgdeliver, "chat_meta", lambda _r, _a: {"tool": "antigravity", "terminal": sid})
    monkeypatch.setattr(msgdeliver, "_pane", lambda _r, _s: {
        "id": "%1", "session": "$1", "pid": "400", "fg": "agy", "dead": "0",
        "active": "1", "window_active": "1", "linked": "0", "sync": "0",
        "input_off": "0", "in_mode": "0", "cursor_x": "2", "cursor_y": "11",
        "width": "80", "attached": "0", "clients": "",
    })
    monkeypatch.setattr(termlib, "tmux_read", lambda _r, *args: subprocess.CompletedProcess(args, 0, perm_screen, ""))

    _, pane, why = msgdeliver._check(tmp_path, agent)
    assert pane is None and why == msgdeliver.WHY_PERMISSION
    assert msgdeliver.waiting_reason(agent, why) == "permission"
    assert typed == []

    # Message ledger tracks 'permission' and surfaces it immediately in waiting_messages.
    msg = msgledger.add(tmp_path, project="alpha", from_agent="cc-00000001", to_agent=agent, text="review ping")
    msgdeliver.track_waiting(tmp_path, {msg["id"]: "permission"})
    waiting = msgledger.waiting_messages(tmp_path)
    assert any(w["id"] == msg["id"] and w["reason"] == "permission" for w in waiting)
    assert "permission" in msgledger.WAIT_REASONS

    # termlib.listing exposes state='waiting' and agent_permission={text, at, kind} on the tab.
    termlib.put(tmp_path, {"id": sid, "backend": "tmux", "project": "alpha", "label": "AG-Perm", "agent_id": agent, "created": "1"})
    monkeypatch.setattr(termlib, "_link_cache", (None, 0.0, {}))
    monkeypatch.setattr(termlib, "_link_recent_cache", (None, 0.0, {}))
    monkeypatch.setattr(termlib, "_link_meta_cache", (None, {}))
    monkeypatch.setattr(termlib, "_STARTUP_ANSWERS", {})
    monkeypatch.setattr(termlib, "_PANE_ERRORS", {})
    monkeypatch.setattr(termlib, "_PANE_PERMISSIONS", {})
    monkeypatch.setattr(termlib, "tmux_panes", lambda _r: {sid: {"fg": "agy", "activity": 1700000456.0, "dead": False, "pid": "400"}})
    monkeypatch.setattr(termlib, "_read_startup_screens", lambda _r, _sids: {sid: ("11", "2", perm_screen)})
    listed = {r["id"]: r for r in termlib.listing(tmp_path, fresh_links=True, parents={})}
    assert listed[sid]["state"] == "waiting"
    assert listed[sid]["agent_permission"] == {"text": first_cmd_line, "at": 1700000456.0, "kind": "permission"}
    assert "agent_error" not in listed[sid]

    # Unknown modal exposes kind='action' with its title.
    monkeypatch.setattr(termlib, "tmux_panes", lambda _r: {sid: {"fg": "agy", "activity": 1700000555.0, "dead": False, "pid": "400"}})
    monkeypatch.setattr(termlib, "_read_startup_screens", lambda _r, _sids: {sid: ("3", "2", unknown_modal_cases[0][1])})
    listed_act = {r["id"]: r for r in termlib.listing(tmp_path, fresh_links=True, parents={})}
    assert listed_act[sid]["state"] == "waiting"
    assert listed_act[sid]["agent_permission"] == {"text": "Select migration strategy:", "at": 1700000555.0, "kind": "action"}

    # Numbered draft below an old prompt in scrollback returns WHY_INPUT (draft), never WHY_PERMISSION.
    clean_old = perm_screen.replace("esc to cancel", "")
    draft_after_old = clean_old + f"\n{rule}\n> 1. fix tests\n{rule}\n? for shortcuts"
    monkeypatch.setattr(termlib, "tmux_read", lambda _r, *args: subprocess.CompletedProcess(args, 0, draft_after_old, ""))
    monkeypatch.setattr(msgdeliver, "_pane", lambda _r, _s: {
        "id": "%1", "session": "$1", "pid": "400", "fg": "agy", "dead": "0",
        "active": "1", "window_active": "1", "linked": "0", "sync": "0",
        "input_off": "0", "in_mode": "0", "cursor_x": "14", "cursor_y": "19",
        "width": "80", "attached": "0", "clients": "",
    })
    _, pane_d, why_d = msgdeliver._check(tmp_path, agent)
    assert pane_d is None and why_d == msgdeliver.WHY_INPUT

    # Stale prompt followed by an error must surface agent_error (never masked by agent_permission).
    error_after_old = clean_old + "\n● Ran 1 command\n⚠ NOT_FOUND (code 404): Requested entity was not found"
    monkeypatch.setattr(termlib, "tmux_panes", lambda _r: {sid: {"fg": "agy", "activity": 1700000789.0, "dead": False, "pid": "400"}})
    monkeypatch.setattr(termlib, "_read_startup_screens", lambda _r, _sids: {sid: ("19", "0", error_after_old)})
    listed_err = {r["id"]: r for r in termlib.listing(tmp_path, fresh_links=True, parents={})}
    assert "agent_permission" not in listed_err[sid]
    assert listed_err[sid]["agent_error"] == {"text": "⚠ NOT_FOUND (code 404): Requested entity was not found", "at": 1700000789.0}


def test_antigravity_survey_bracket_choice_action_wait_and_negatives(tmp_path, monkeypatch):
    """Structural bracketed-choice detector (tk_653de388): recognizes the live agy 1.5.27/1.5.28
    feedback survey and any bracketed [1]..[N]/[0] choice prompt in the input area without
    Navigate/esc as ('action', title), exposes tab/Agents/message wait reason 'action',
    never auto-types any key, and rejects scrollback/draft/busy/reference false positives."""
    rule = "─" * 87
    narrow_rule = "─" * 44
    # Live agy 1.5.27/1.5.28 ProactiveFeedbackModel.View snapshot (with ANSI SGR escapes).
    live_survey = "\n".join([
        "● Ran 1 command (git status) (ctrl+o to expand)",
        "● Ready for next step.",
        "",
        f"\x1b[2m{rule}\x1b[0m",
        "\x1b[1mHow's the CLI experience so far? Help us improve:\x1b[0m",
        "\x1b[36m[1]\x1b[0m Good  \x1b[36m[2]\x1b[0m Fine  \x1b[36m[3]\x1b[0m Bad  \x1b[36m[0]\x1b[0m Skip",
        f"\x1b[2m{rule}\x1b[0m",
        "\x1b[2m? for shortcuts                                                 Gemini 4 Carbon · medium\x1b[0m",
        "",
    ])
    wrapped_survey = "\n".join([
        narrow_rule,
        "How's the CLI experience so far? Help us",
        "improve:",
        "[1] Good  [2] Fine  [3] Bad",
        "[0] Skip",
        narrow_rule,
        "? for shortcuts",
        "Gemini 4 Carbon · medium",
    ])
    single_space_survey = "\n".join([
        rule,
        "How's the CLI experience so far? Help us improve:",
        "[1] Good [2] Fine [3] Bad [0] Skip",
        rule,
        "? for shortcuts                                                    Gemini 4 Neon · high",
    ])
    survey_with_taskbar = "\n".join([
        rule,
        "How's the CLI experience so far? Help us improve:",
        "[1] Good  [2] Fine  [3] Bad  [0] Skip",
        rule,
        "  ● [11:28:55] pytest running",
        rule,
        "  Press up to edit queued messages    Gemini 4 · 1 task(s) · /tasks",
    ])
    unknown_bracket_prompt = "\n".join([
        rule,
        "Choose how to continue this session:",
        "[1] Retry  [2] Switch model  [0] Cancel",
        rule,
        "? for shortcuts                                                    Claude Opus · high",
    ])
    ultra_narrow_framed = "\n".join([
        "──────────────",
        "Rate CLI:",
        "[1] Good",
        "[2] Fine",
        "[0] Skip",
        "──────────────",
        "? for shortcuts",
    ])

    for name, screen, expected in [
        ("live_ansi_survey", live_survey, "How's the CLI experience so far? Help us improve:"),
        ("narrow_wrapped", wrapped_survey, "How's the CLI experience so far? Help us improve:"),
        ("single_space", single_space_survey, "How's the CLI experience so far? Help us improve:"),
        ("with_taskbar", survey_with_taskbar, "How's the CLI experience so far? Help us improve:"),
        ("unknown_bracket_prompt", unknown_bracket_prompt, "Choose how to continue this session:"),
        ("ultra_narrow_framed", ultra_narrow_framed, "Rate CLI:"),
    ]:
        assert msgdeliver._antigravity_modal(screen) == ("action", expected), name
        assert termlib.startup_question(screen, "antigravity", 5, 0) == "", name

    # Real wrapped StatusLineModel second lines from agy 1.5.28 (capture-pane -pe without -J).
    status_lines = [
        "Gemini Flash",
        "Gemini 4 Carbon",
        "AI: 150 (/credits to add more)",
        "AI Credits: 150",
        "2 subagent(s)",
        "/agents",
        "(initializing...)",
        "MCP: 2 connected",
        "-- INSERT --",
        "-- NORMAL --",
    ]
    for status_line in status_lines:
        screen_with_status = "\n".join([
            rule,
            "How's the CLI experience so far? Help us improve:",
            "[1] Good  [2] Fine  [3] Bad  [0] Skip",
            rule,
            "? for shortcuts",
            status_line,
        ])
        assert msgdeliver._antigravity_modal(screen_with_status) == (
            "action",
            "How's the CLI experience so far? Help us improve:",
        ), status_line
        perm_with_status = "\n".join([
            "Allow calling this tool?",
            "> 1. Yes, allow tool call",
            "  2. No, cancel",
            "  ↑/↓ Navigate",
            "esc to cancel",
            status_line,
        ])
        assert msgdeliver._antigravity_modal(perm_with_status) == ("permission", "Allow calling this tool?"), status_line

    # Negative cases: scrollback above active composer, multi-line drafts inside composer
    # (including pasted turn prefixes or short rules), unframed model lists, mismatched rules, busy, prose.
    multiline_draft_with_turn_prefix = "\n".join([
        "● Prev.",
        rule,
        "> pasted log:",
        "● Ran 1 command",
        "How's the CLI experience so far? Help us improve:",
        "[1] Good  [2] Fine  [3] Bad  [0] Skip",
        rule,
        "? for shortcuts   Gemini 4 Carbon · high",
    ])
    multiline_draft_with_short_rule = "\n".join([
        rule,
        "> pasted note:",
        "────",
        "How's the CLI experience so far? Help us improve:",
        "[1] Good  [2] Fine  [3] Bad  [0] Skip",
        rule,
        "? for shortcuts   Gemini 4 Carbon · high",
    ])
    negatives = [
        ("scrollback_above_composer", f"● Quoted survey:\n{rule}\nHow's the CLI experience so far?\n[1] Good  [2] Fine  [3] Bad  [0] Skip\n{rule}\n{rule}\n> \n{rule}\n? for shortcuts"),
        ("multiline_draft_in_composer", f"{rule}\n> Compare options:\n[1] Good  [2] Fine  [3] Bad  [0] Skip\n{rule}\n? for shortcuts"),
        ("multiline_draft_with_turn_prefix", multiline_draft_with_turn_prefix),
        ("multiline_draft_with_short_rule", multiline_draft_with_short_rule),
        ("single_line_draft_in_composer", f"{rule}\n> [1] Good  [2] Fine  [3] Bad  [0] Skip\n{rule}\n? for shortcuts"),
        ("busy_spinner_below", f"{rule}\nHow's the CLI experience so far?\n[1] Good  [2] Fine  [3] Bad  [0] Skip\n{rule}\n⢿  Running command... 2s"),
        ("esc_to_cancel_below", f"{rule}\nHow's the CLI experience so far?\n[1] Good  [2] Fine  [3] Bad  [0] Skip\n{rule}\nesc to cancel · Gemini 4 · high"),
        ("text_after_options", f"{rule}\nHow's the CLI experience so far?\n[1] Good  [0] Skip\n{rule}\nThank you for your feedback!"),
        ("unframed_inline_refs", "● References:\n[1] Smith 2024  [2] Jones 2025"),
        ("unframed_inline_modes", "● Modes:\n[1] Read only  [2] Read write  [3] Dry run"),
        ("unframed_vertical_refs", "● References:\n[1] First paper\n[2] Second paper"),
        ("mismatched_rule_widths", f"{'─' * 20}\nRate:\n[1] Good  [2] Fine\n{rule}\n? for shortcuts"),
        ("url_refs", f"{rule}\n[1] https://example.invalid/a  [2] https://example.invalid/b\n{rule}"),
        ("single_option", f"{rule}\nOnly one:\n[1] Continue\n{rule}\n? for shortcuts"),
        ("non_sequential_digits", f"{rule}\nSkip numbers:\n[2] Two  [4] Four\n{rule}\n? for shortcuts"),
        ("prose_mention", f"{rule}\nSee [1] Good and [2] Fine in docs\n{rule}\n? for shortcuts"),
    ]
    for name, screen in negatives:
        assert msgdeliver._antigravity_modal(screen) is None, name

    # End-to-end delivery, message ledger, and termlib.listing on live_survey:
    # _try_delivery must NOT short-circuit to WHY_STARTUP; must record wait_reason='action' and type nothing.
    sid = "t11223399"
    agent = "ag-11223399"
    typed: list[tuple] = []
    termlib.put(tmp_path, {"id": sid, "backend": "tmux", "project": "alpha", "label": "AG-Survey", "agent_id": agent, "created": "1"})
    monkeypatch.setattr(termlib, "tmux_path", lambda: "tmux")
    monkeypatch.setattr(termlib, "tmux", lambda *args, **kwargs: typed.append(args) or subprocess.CompletedProcess(args, 0, "", ""))
    monkeypatch.setattr(termlib, "_link_cache", (None, 0.0, {}))
    monkeypatch.setattr(termlib, "_link_recent_cache", (None, 0.0, {}))
    monkeypatch.setattr(termlib, "_link_meta_cache", (None, {}))
    monkeypatch.setattr(termlib, "_STARTUP_ANSWERS", {})
    monkeypatch.setattr(termlib, "_PANE_ERRORS", {})
    monkeypatch.setattr(termlib, "_PANE_PERMISSIONS", {})
    monkeypatch.setattr(termlib, "tmux_panes", lambda _r: {sid: {"fg": "agy", "activity": 1700000600.0, "dead": False, "pid": "401"}})
    monkeypatch.setattr(termlib, "_read_startup_screens", lambda _r, _sids: {sid: ("5", "0", live_survey)})
    monkeypatch.setattr(termlib, "tmux_read", lambda _r, *args: subprocess.CompletedProcess(args, 0, live_survey, ""))
    monkeypatch.setattr(msgdeliver, "occupant_why", lambda *_a: "")
    monkeypatch.setattr(msgdeliver, "_clients_owned", lambda *_a: True)
    monkeypatch.setattr(msgdeliver, "chat_meta", lambda _r, _a: {"tool": "antigravity", "terminal": sid})
    monkeypatch.setattr(msgdeliver, "_pane", lambda _r, _s: {
        "id": "%2", "session": "$2", "pid": "401", "fg": "agy", "dead": "0",
        "active": "1", "window_active": "1", "linked": "0", "sync": "0",
        "input_off": "0", "in_mode": "0", "cursor_x": "0", "cursor_y": "5",
        "width": "87", "attached": "0", "clients": "",
    })

    msg = msgledger.add(tmp_path, project="alpha", from_agent="cc-00000001", to_agent=agent, text="wake up")
    ok, why = msgdeliver._try_delivery(tmp_path, msg["id"])
    assert not ok and why == msgdeliver.WHY_ACTION
    assert msgdeliver.waiting_reason(agent, why) == "action"
    assert typed == []

    msgdeliver.track_waiting(tmp_path, {msg["id"]: "action"})
    waiting = msgledger.waiting_messages(tmp_path)
    row_wait = next(w for w in waiting if w["id"] == msg["id"])
    assert row_wait["reason"] == "action"
    assert "action in agy" in msgledger.wait_notice(row_wait)

    listed = {r["id"]: r for r in termlib.listing(tmp_path, fresh_links=True, parents={})}
    assert listed[sid]["state"] == "waiting"
    assert "startup_question" not in listed[sid]
    assert listed[sid]["agent_permission"] == {
        "text": "How's the CLI experience so far? Help us improve:",
        "at": 1700000600.0,
        "kind": "action",
    }

    # Multi-line draft pasting survey text + turn prefix inside active composer stays WHY_INPUT (never WHY_ACTION)
    # and succeeds on draft_probe=True.
    monkeypatch.setattr(termlib, "tmux_read", lambda _r, *args: subprocess.CompletedProcess(args, 0, multiline_draft_with_turn_prefix, ""))
    monkeypatch.setattr(msgdeliver, "_pane", lambda _r, _s: {
        "id": "%2", "session": "$2", "pid": "401", "fg": "agy", "dead": "0",
        "active": "1", "window_active": "1", "linked": "0", "sync": "0",
        "input_off": "0", "in_mode": "0", "cursor_x": "14", "cursor_y": "2",
        "width": "87", "attached": "0", "clients": "",
    })
    _, draft_pane, draft_why = msgdeliver._check(tmp_path, agent)
    assert draft_pane is None and draft_why == msgdeliver.WHY_INPUT
    _, probe_pane, probe_why = msgdeliver._check(tmp_path, agent, draft_probe=True)
    assert probe_pane is not None and probe_why == ""


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="no tmux on Windows (the draft editor prepares its Unix socket directory)")
def test_draft_editor_can_prepare_the_private_socket_directory_before_tmux_starts(tmp_path, monkeypatch):
    socket_dir = tmp_path / "tmux-user"
    monkeypatch.setattr(termlib, "_socket_dir", lambda: socket_dir)
    env = drafteditor._launch_environment(tmp_path, SID)

    assert env[drafteditor.ENV_KEY]
    assert socket_dir.stat().st_mode & 0o777 == 0o700
    assert (socket_dir / f"{termlib.socket_of(tmp_path)}-draft-{SID}").is_file()
