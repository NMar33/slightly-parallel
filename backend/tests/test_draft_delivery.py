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
    assert drafteditor.for_restore(tmp_path, SID, "python") == []


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="no tmux on Windows (the draft editor prepares its Unix socket directory)")
def test_draft_editor_can_prepare_the_private_socket_directory_before_tmux_starts(tmp_path, monkeypatch):
    socket_dir = tmp_path / "tmux-user"
    monkeypatch.setattr(termlib, "_socket_dir", lambda: socket_dir)
    env = drafteditor._launch_environment(tmp_path, SID)

    assert env[drafteditor.ENV_KEY]
    assert socket_dir.stat().st_mode & 0o777 == 0o700
    assert (socket_dir / f"{termlib.socket_of(tmp_path)}-draft-{SID}").is_file()
