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
        "How's the CLI experience so far?\n"
        "[1] Good  [2] Fine  [3] Bad  [0] Skip"
    )
    assert msgdeliver._antigravity_survey(survey_screen) is True
    assert msgdeliver._antigravity_error(survey_screen) == "⚠ NOT_FOUND (code 404): Requested entity was not found"
    assert termlib.startup_question(survey_screen, "antigravity", 3, 0) == "survey"

    error_above_composer = f"⚠ UNAVAILABLE (code 503): Service unavailable\n{rule}\n> \n{rule}\n? for shortcuts"
    assert msgdeliver._antigravity_error(error_above_composer) == "⚠ UNAVAILABLE (code 503): Service unavailable"

    recovered_screen = (
        "⚠ UNAVAILABLE (code 503): Service unavailable\n"
        "● Recovered on next turn\n"
        f"{rule}\n> \n{rule}\n? for shortcuts"
    )
    assert msgdeliver._antigravity_error(recovered_screen) == ""

    # termlib.listing exposes survey + agent_error on Antigravity tabs in one batch read.
    sid = "t11223344"
    agent = "ag-11223344"
    termlib.put(tmp_path, {"id": sid, "backend": "tmux", "project": "alpha", "label": "AG", "agent_id": agent, "created": "1"})
    monkeypatch.setattr(termlib, "_link_cache", (None, 0.0, {}))
    monkeypatch.setattr(termlib, "_link_recent_cache", (None, 0.0, {}))
    monkeypatch.setattr(termlib, "_link_meta_cache", (None, {}))
    monkeypatch.setattr(termlib, "_STARTUP_ANSWERS", {})
    monkeypatch.setattr(termlib, "_PANE_ERRORS", {})
    monkeypatch.setattr(termlib, "tmux_panes", lambda _r: {sid: {"fg": "agy", "activity": 1700000123.0, "dead": False, "pid": "777"}})
    monkeypatch.setattr(termlib, "_read_startup_screens", lambda _r, _sids: {sid: ("3", "0", survey_screen)})
    listed = {r["id"]: r for r in termlib.listing(tmp_path, fresh_links=True, parents={})}
    assert listed[sid]["startup_question"] == "survey"
    assert listed[sid]["agent_error"] == {"text": "⚠ NOT_FOUND (code 404): Requested entity was not found", "at": 1700000123.0}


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
    """_check + waiting_reason: Antigravity spinner -> busy (never draft), survey -> startup,
    task bar + empty > -> ready; OpenCode empty -> ready, busy -> busy."""
    rule = "─" * 50
    screens = {
        "ag_busy": f"⢿  2/5 steps · Running... 11s\n{rule}\n> \n{rule}\nesc to cancel · Gemini 4 · high",
        "ag_survey": "⚠ NOT_FOUND (code 404)\nHow's the CLI experience so far?\n[1] Good  [2] Fine  [3] Bad  [0] Skip",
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

    # Antigravity: feedback survey -> WHY_STARTUP ("startup").
    active["key"] = "ag_survey"
    _, pane, why = msgdeliver._check(tmp_path, "ag-11223344")
    assert pane is None and why == msgdeliver.WHY_STARTUP
    assert msgdeliver.waiting_reason("ag-11223344", why) == "startup"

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


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="no tmux on Windows (the draft editor prepares its Unix socket directory)")
def test_draft_editor_can_prepare_the_private_socket_directory_before_tmux_starts(tmp_path, monkeypatch):
    socket_dir = tmp_path / "tmux-user"
    monkeypatch.setattr(termlib, "_socket_dir", lambda: socket_dir)
    env = drafteditor._launch_environment(tmp_path, SID)

    assert env[drafteditor.ENV_KEY]
    assert socket_dir.stat().st_mode & 0o777 == 0o700
    assert (socket_dir / f"{termlib.socket_of(tmp_path)}-draft-{SID}").is_file()
