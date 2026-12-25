"""The saved draft is authoritative input corroborated by the actual screen."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import time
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

        # Antigravity needs 0 and an untouched file: it keeps the draft and its trailing spaces
        # then, and shows an error in its place after any other code. A server from before
        # "declined" asks for the same by another name.
        trailing = "keep trailing spaces  "
        source.write_bytes(trailing.encode())
        before_stat = source.stat()
        for operation, more in (("verify", {"declined": 0}), ("verify_keep", {})):
            assert drafteditor.transfer(folder, token, operation, "", trigger, lambda before: before == trailing, **more)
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


@pytest.mark.parametrize("agent,code", [("ag-01234567", 0), ("codex-01234567", 1), ("cc-01234567", 1), ("oc-01234567", 1)])
@pytest.mark.parametrize("why", ["a marker in the text", "a key of the operator", "no permission in time", "the publish is refused"])
def test_a_refused_editor_leaves_the_file_and_exits_as_the_tool_needs(tmp_path, monkeypatch, agent, code, why):
    """Antigravity shows an error over the draft after any code but 0; Codex trims the draft after 0."""
    folder, source, token = tmp_path / "bridge", tmp_path / "composer", "a" * 32
    text = b"first [Image #1]\nsecond  \n" if why == "a marker in the text" else b"first\nsecond  \n"
    source.write_bytes(text)
    before = source.stat()
    monkeypatch.setattr(drafteditor, "HANDOFF_TIMEOUT_SECONDS", 0.4)
    asked = []
    with ThreadPoolExecutor() as executor:
        ran = []

        def accept(found):
            asked.append(found)
            if why == "no permission in time":
                time.sleep(0.6)
            return why != "a key of the operator"

        assert drafteditor.transfer(
            folder, token, "stash", "", lambda: ran.append(executor.submit(drafteditor.handoff, folder, source, token)) or True,
            accept, publish=(lambda _grant: False) if why == "the publish is refused" else None,
            declined=msgdeliver._editor_declined(agent)) is False
        assert ran[0].result(timeout=5) == code
    assert asked == ([] if why == "a marker in the text" else [text.decode()])
    assert source.read_bytes() == text and source.stat().st_mtime_ns == before.st_mtime_ns
    # Another launch's editor, or one no longer asked for by this SP, gets no such leave.
    drafteditor.store(folder / "request.json", {"id": "r", "launch": "b" * 32, "expires": 1e99, "operation": "stash", "declined": 0})
    assert drafteditor.handoff(folder, source, token) == 1


class _Field:
    """One tab whose draft SP's real editor may take, and what the operator does meanwhile."""

    PATIENCE_S = 3      # a loaded machine writes the files of the exchange well within it

    def __init__(self, root, monkeypatch, agent, when):
        self.root, self.agent, self.when = root, agent, when
        self.folder, self.source, self.token = root / "bridge", root / "composer", "a" * 32
        self.source.write_bytes(b"first\nsecond\n")
        self.pane = {"id": "%1", "session": "$1", "pid": "9", "fg": "agy", "clients": "", "cursor_x": "2", "cursor_y": "3", "width": "80",
                     "draft_row": "3:2\nfirst"}
        self.ran, self.executor = [], ThreadPoolExecutor()
        monkeypatch.setattr(drafteditor, "HANDOFF_TIMEOUT_SECONDS", self.PATIENCE_S)
        monkeypatch.setattr(msgdeliver, "_draft_editor_key", self.open)
        monkeypatch.setattr(msgdeliver, "_pane", lambda *_a: self.pane)
        monkeypatch.setattr(msgdeliver, "_draft_check", lambda *_a, **_k: dict(self.pane))
        monkeypatch.setattr(msgdeliver, "_wait_for_empty_composer", lambda *_a, **_k: None)
        save, commit = draftdelivery.save, termlib.commit_operator_action

        def saved(*a, **k):
            save(*a, **k)
            if when == "a key right after the copy":
                self.press()
            if when == "the time ran out before the leave":
                time.sleep(self.PATIENCE_S + 0.1)

        def leave(root, sid, revision, publish):
            if when == "a key right before the leave":
                self.press()
            return commit(root, sid, revision, publish)

        monkeypatch.setattr(draftdelivery, "save", saved)
        monkeypatch.setattr(termlib, "commit_operator_action", leave)

    def press(self):
        with termlib.operator_intent(self.root, SID):
            pass

    def open(self, *_a):
        if self.when == "the leave was given and no answer came":
            # An editor that names the text, takes the leave and is never heard of again.
            request = drafteditor.load(self.folder / "request.json")
            drafteditor.store(self.folder / "prepared.json", {"id": request["id"], "text": "first\nsecond\n"})
            return True
        self.ran.append(self.executor.submit(drafteditor.handoff, self.folder, self.source, self.token))
        return True

    def move(self):
        return msgdeliver._transfer_via_editor(
            self.root, SID, self.agent, self.pane, draftdelivery.pane_identity(self.pane),
            termlib.operator_revision(self.root, SID), msgdeliver._tool_of_agent(self.agent), (self.folder, self.token))

    def codes(self):
        """How each editor ended; none is left running."""
        self.executor.shutdown()
        return [run.result() for run in self.ran]


@pytest.fixture
def editor_field(tmp_path, monkeypatch):
    fields = []

    def make(agent, when):
        fields.append(_Field(tmp_path, monkeypatch, agent, when))
        return fields[-1]

    yield make
    for field in fields:
        field.executor.shutdown()       # none is left running into the next test


@pytest.mark.parametrize("agent", ["ag-01234567", "codex-01234567", "oc-01234567"])
@pytest.mark.parametrize("when", ["a key right after the copy", "a key right before the leave", "the time ran out before the leave"])
def test_an_editor_without_leave_leaves_no_copy_in_the_tabs_way(tmp_path, editor_field, agent, when):
    """The draft is in the field, untouched: its copy held the tab until the operator dismissed it."""
    earlier = _keep(tmp_path, "an earlier draft")
    draftdelivery.keep_for_automatic_restore(tmp_path, SID, earlier)
    draftdelivery.manual(tmp_path, SID)
    field = editor_field(agent, when)
    before = field.source.stat().st_mtime_ns
    assert field.move() is False
    assert field.codes() == [0 if agent.startswith("ag-") else 1]
    assert field.source.read_bytes() == b"first\nsecond\n" and field.source.stat().st_mtime_ns == before
    assert draftdelivery.saved(tmp_path, SID) is None and not draftdelivery.holds_tab(tmp_path, SID)
    assert set(_listed(tmp_path)) == {"an earlier draft"}, "only the copy of this very try goes"


@pytest.mark.parametrize("agent", ["ag-01234567", "codex-01234567", "oc-01234567"])
def test_an_editor_with_leave_and_no_answer_keeps_the_copy(tmp_path, editor_field, agent):
    """It may have taken the draft: the copy may be the only one."""
    field = editor_field(agent, "the leave was given and no answer came")
    assert field.move() is None
    assert (draftdelivery.saved(tmp_path, SID) or {})["text"] == "first\nsecond\n"
    assert draftdelivery.holds_tab(tmp_path, SID)


@pytest.mark.parametrize("agent", ["ag-01234567", "codex-01234567", "oc-01234567"])
@pytest.mark.parametrize("when", ["a key right after the copy", "a key right before the leave", "the time ran out before the leave"])
def test_a_draft_read_whole_is_never_cut_to_the_screen_in_the_same_round(tmp_path, monkeypatch, editor_field, agent, when):
    """The time of the forced delivery has come. The editor read every row and may not take them: the
    forced way would keep the two on the screen and clear the rest."""
    from backend import app_settings, stall

    stall.forget()
    app_settings.save(tmp_path, {"agent.draft_idle_seconds": 1, "agent.draft_force_delivery": True, "agent.draft_force_minutes": 1})
    field = editor_field(agent, when)
    whole = "\n".join(f"row {n}" for n in range(200)) + "\n"
    field.source.write_bytes(whole.encode())
    cleared = []
    monkeypatch.setattr(draftdelivery, "observe_editor", lambda *_a: True)
    monkeypatch.setattr(msgdeliver, "_draft_connection", lambda *_a: (field.folder, field.token))
    monkeypatch.setattr(msgdeliver, "_extract_pane_screen_draft", lambda *_a: ("row 198\nrow 199", False))
    monkeypatch.setattr(msgdeliver, "_clear_composer_force", lambda *_a: cleared.append(1) or field.pane)
    monkeypatch.setattr(msgdeliver, "_guarded_pane_action", lambda *a, **_k: cleared.append(a[3]) or False)
    assert msgdeliver._move_draft(tmp_path, SID, agent) == (None, None)
    assert field.codes() and field.source.read_bytes() == whole.encode()
    assert cleared == [] and draftdelivery.recoveries(tmp_path) == []
    # A draft that stands still is told to be stuck, one the operator goes on with is not.
    stuck = stall.draft_stuck_for(tmp_path, SID)
    assert (stuck or {}).get("cause") == (None if "key" in when else "transfer_failed")


class _Rounds:
    """Rounds of ``_move_draft`` over a draft that stands in the field, with SP's real editor."""

    def __init__(self, root, monkeypatch, field, text):
        self.root, self.field, self.opened, self.cleared = root, field, 0, []
        self.starts, self.force_due = True, False
        field.source.write_bytes(text)
        monkeypatch.setattr(draftdelivery, "observe_editor", lambda *a: self.force_due or a[4] < 60 * 45)
        monkeypatch.setattr(msgdeliver, "_draft_connection", lambda *_a: (field.folder, field.token))
        monkeypatch.setattr(msgdeliver, "_extract_pane_screen_draft", lambda *_a: ("the last row", False))
        monkeypatch.setattr(msgdeliver, "_draft_editor_key", self.open)
        monkeypatch.setattr(msgdeliver, "_clear_composer_force", lambda *_a: self.cleared.append(1) or field.pane)

    def open(self, *a):
        self.opened += 1
        return self.field.open(*a) if self.starts else False

    def round(self):
        return msgdeliver._move_draft(self.root, SID, self.field.agent)


_REFUSED_TEXT = b"look at [Image #1]\nand tell\n"


@pytest.mark.parametrize("agent", ["ag-01234567", "codex-01234567", "oc-01234567"])
@pytest.mark.parametrize("text", [_REFUSED_TEXT, b"a\x07b\n", b"x" * (drafteditor.MAX_BYTES + 1)], ids=["marker", "control", "size"])
def test_an_editor_that_refused_the_text_is_not_opened_on_it_again_and_again(tmp_path, monkeypatch, editor_field, agent, text):
    """It was opened every 12 seconds for 45 minutes: each one flickers and moves the cursor."""
    rounds = _Rounds(tmp_path, monkeypatch, editor_field(agent, ""), text)
    for width in ("80", "80", "120"):
        rounds.field.pane["width"] = width      # another size of the window is no other draft
        assert rounds.round() == (None, None)
    assert rounds.opened == 1 and rounds.field.source.read_bytes() == text
    assert rounds.cleared == [] and draftdelivery.recoveries(tmp_path) == []


@pytest.mark.parametrize("then", ["a key of the operator", "ten minutes", "an empty field", "another launch of the tool"])
def test_a_refused_draft_is_tried_again_after(tmp_path, monkeypatch, editor_field, then):
    rounds = _Rounds(tmp_path, monkeypatch, editor_field("codex-01234567", ""), _REFUSED_TEXT)
    rounds.round()
    rounds.field.source.write_bytes(b"look\nand tell\n")       # the operator took the picture out
    if then == "a key of the operator":
        rounds.field.press()
        monkeypatch.setattr(termlib, "operator_editing", lambda *_a: False)
    elif then == "ten minutes":
        monkeypatch.setattr(draftdelivery, "REFUSED_PAUSE_S", 0)
    elif then == "another launch of the tool":
        rounds.field.token = "b" * 32
    else:
        # Typed past SP, as in a window of tmux: no revision tells that this is another draft.
        monkeypatch.setattr(msgdeliver, "_check", lambda *_a, **_k: (SID, rounds.field.pane, ""))
        monkeypatch.setattr(msgdeliver, "_type", lambda *_a: (True, ""))
        guard = type("Guard", (), {"bound": False})()
        assert msgdeliver._send_in_pane(tmp_path, SID, {"to_agent": "codex-01234567"}, guard) == (True, "")
    rounds.round()
    assert rounds.opened == 2 and rounds.field.source.read_bytes() == b""
    assert (draftdelivery.saved(tmp_path, SID) or {})["text"] == "look\nand tell\n"


def test_a_hard_delivery_waits_for_the_same_editor_too(tmp_path, monkeypatch, editor_field):
    """One that waits first in the line is tried every 12 seconds: the text is the same, and so is the answer."""
    rounds = _Rounds(tmp_path, monkeypatch, editor_field("codex-01234567", ""), _REFUSED_TEXT)
    monkeypatch.setattr(msgdeliver, "_hard_target", type("Hard", (), {"get": lambda _self: "codex-01234567"})())
    for _ in range(3):
        assert rounds.round() == (None, None)
    assert rounds.opened == 1 and rounds.cleared == []


def test_the_pause_does_not_hold_the_forced_delivery_and_the_editor_is_asked_first(tmp_path, monkeypatch, editor_field):
    rounds = _Rounds(tmp_path, monkeypatch, editor_field("codex-01234567", ""), _REFUSED_TEXT)
    rounds.round()
    assert draftdelivery.editor_refused(tmp_path, SID, termlib.operator_revision(tmp_path, SID), rounds.field.token)
    rounds.force_due = True
    monkeypatch.setattr(msgdeliver, "_check", lambda *_a, **_k: (SID, None, msgdeliver.WHY_INPUT))
    monkeypatch.setattr(msgdeliver, "_type", lambda *_a: (True, ""))
    guard = type("Guard", (), {"bound": False, "allowed": lambda *_a: True})()
    assert msgdeliver._send_in_pane(tmp_path, SID, {"to_agent": "codex-01234567"}, guard) == (True, "")
    assert rounds.opened == 2 and rounds.cleared == [1]
    assert not draftdelivery.editor_refused(tmp_path, SID, termlib.operator_revision(tmp_path, SID), rounds.field.token)


def test_an_editor_that_did_not_start_refused_nothing(tmp_path, monkeypatch, editor_field):
    """A draft longer than the screen would else be cut to its last rows by the forced way."""
    rounds = _Rounds(tmp_path, monkeypatch, editor_field("codex-01234567", ""), b"first\nsecond\n")
    rounds.starts = False
    rounds.round()
    rounds.starts = True
    rounds.round()
    assert rounds.opened == 2 and (draftdelivery.saved(tmp_path, SID) or {})["text"] == "first\nsecond\n"


def test_a_draft_brought_back_without_an_answer_is_not_put_in_twice(tmp_path, monkeypatch):
    agent, asked = "codex-01234567", []
    pane = {"id": "%1", "session": "$1", "pid": "9", "fg": "codex", "clients": ""}
    kept = draftdelivery.Candidate(agent, "codex", draftdelivery.pane_identity(pane), 0, "first\nsecond", 0)
    draftdelivery.save(tmp_path, SID, kept, pane, method="editor")
    draftdelivery.keep_for_automatic_restore(tmp_path, SID, kept)
    monkeypatch.setattr(drafteditor, "transfer", lambda *a, **_k: asked.append(a[2]))       # None: it did not answer
    monkeypatch.setattr(msgdeliver, "_check", lambda *_a, **_k: (SID, pane, ""))
    monkeypatch.setattr(msgdeliver, "_draft_check", lambda *_a, **_k: pane)
    monkeypatch.setattr(msgdeliver, "_draft_connection", lambda *_a: (tmp_path, "token"))
    for _ in range(3):
        for _sid, automatic in draftdelivery.awaiting_automatic_restore(tmp_path):
            assert not msgdeliver.restore_draft(tmp_path, SID, automatic=automatic)
    assert asked == ["restore"]
    assert (draftdelivery.saved(tmp_path, SID) or {})["text"] == "first\nsecond"


def test_antigravitys_editor_error_is_no_draft_and_no_key_goes_into_it():
    """The draft is under it, unseen: SP took the error for the draft, and would have cleared what it hides."""
    error = 'Editor "/tmp/sp-draft-t88ee99ff" failed: exit status 1'
    by_cell = [(width, [error[at:at + width - 3] for at in range(0, len(error), width - 3)]) for width in range(20, 100)]
    by_word = [(width, textwrap.wrap(error, width - 3, break_on_hyphens=False)) for width in range(20, 100)]
    for width, parts in by_cell + by_word:
        frame = "\n".join(["─" * width, "> " + parts[0], *("  " + part for part in parts[1:]), "─" * width, "  ? for shortcuts"])
        for column in (2, 2 + len(parts[0])):
            assert termlib._input_state(frame, "antigravity", cursor_row=1, cursor_column=column) is None, frame
            assert msgdeliver._screen_draft(frame, "antigravity", 1, column, width) is None
    said = "\n".join(["─" * 80, "> Editor failed: why?", "─" * 80, "  ? for shortcuts"])
    assert msgdeliver._screen_draft(said, "antigravity", 1, 21, 80) == ("Editor failed: why?", True)


@pytest.mark.parametrize("answer,kept", [(None, True), (False, False)])
def test_a_stash_in_doubt_keeps_the_exact_copy(tmp_path, monkeypatch, answer, kept):
    """tmux did not tell whether Ctrl+S went: the draft may have left the field."""
    pane = {"id": "%1", "session": "$1", "pid": "9", "fg": "claude", "clients": "", "draft_row": "1:2\nall of it"}

    def exported(*_a, **_k):
        _a[5]("all of it")
        return True

    monkeypatch.setattr(drafteditor, "transfer", exported)
    monkeypatch.setattr(msgdeliver, "_pane", lambda *_a: pane)
    monkeypatch.setattr(msgdeliver, "_draft_check", lambda *_a, **_k: pane)
    monkeypatch.setattr(msgdeliver, "_claude_stash_present", lambda *_a: False)
    monkeypatch.setattr(msgdeliver, "_guarded_pane_action", lambda *_a, **_k: answer)
    assert msgdeliver._move_claude_native_stash(
        tmp_path, SID, "cc-01234567", pane, draftdelivery.pane_identity(pane), 0, None, (tmp_path, "token")) is None
    assert ((draftdelivery.saved(tmp_path, SID) or {}).get("text") == "all of it") is kept


def test_a_stash_that_surely_did_not_go_opens_no_second_editor(tmp_path, monkeypatch):
    """Claude Code, many lines: the editor was opened again for the same stash, and its copy then held the tab."""
    from backend import app_settings

    app_settings.save(tmp_path, {"agent.draft_idle_seconds": 1, "agent.draft_force_delivery": False})
    pane = {"id": "%1", "session": "$1", "pid": "9", "fg": "claude", "clients": "", "cursor_x": "2", "cursor_y": "3", "width": "80",
            "draft_row": "3:2\nfirst"}
    opened = []

    def exported(*a, **_k):
        opened.append(a[2])
        return a[5]("first\nsecond")

    monkeypatch.setattr(drafteditor, "transfer", exported)
    monkeypatch.setattr(draftdelivery, "observe_editor", lambda *_a: True)
    monkeypatch.setattr(msgdeliver, "_pane", lambda *_a: pane)
    monkeypatch.setattr(msgdeliver, "_draft_check", lambda *_a, **_k: pane)
    monkeypatch.setattr(msgdeliver, "_draft_connection", lambda *_a: (tmp_path, "token"))
    monkeypatch.setattr(msgdeliver, "_extract_pane_screen_draft", lambda *_a: ("first\nsecond", False))
    monkeypatch.setattr(msgdeliver, "_claude_stash_present", lambda *_a: False)
    monkeypatch.setattr(msgdeliver, "_guarded_pane_action", lambda *_a, **_k: False)
    monkeypatch.setattr(termlib, "operator_editing", lambda *_a: False)
    assert msgdeliver._move_draft(tmp_path, SID, "cc-01234567") == (None, None)
    assert opened == ["verify"]
    assert draftdelivery.saved(tmp_path, SID) is None, "nothing left the field: no copy holds the tab"


def test_codex_editor_does_not_take_attachment_markers(tmp_path):
    folder = tmp_path / "bridge"
    source = tmp_path / "composer"
    folder.mkdir()
    source.write_bytes(b"[Image #1]\n")
    drafteditor.store(folder / "request.json", {"id": "request", "launch": "token", "expires": 1e99, "operation": "stash"})
    assert drafteditor.handoff(folder, source, "token") == 1
    assert source.read_bytes() == b"[Image #1]\n"
    assert drafteditor.load(folder / "prepared.json") == {"id": "request", "refused": True}, "the text goes nowhere"
    # A server from before "declined" needs 0 for Antigravity here too.
    drafteditor.store(folder / "request.json", {"id": "request", "launch": "token", "expires": 1e99, "operation": "verify_keep"})
    assert drafteditor.handoff(folder, source, "token") == 0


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
        assert msgdeliver._move_draft(tmp_path, SID, agent) == (None, None)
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
    """Antigravity busy spinner / task bar / survey / error screens."""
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

    # A real screen of Antigravity while an agent of its own runs, names changed.
    for running in ("  ● Agent(reviewer: Second look)  Reading file · 6m19s",
                    "  ● Agent(reviewer: Second look)  Reading file · 6m19s\n  ● [11:28:55] pytest running"):
        footer = "? for shortcuts                 Gemini 4 · medium · 1 subagent · /agents"
        assert msgdeliver._input_state(f"Done.\n{rule}\n>\n{rule}\n{running}\n{rule}\n{footer}", "antigravity",
                                       cursor_row=2, cursor_column=2) is True
        typed = f"Done.\n{rule}\n> fix it\n{rule}\n{running}\n{rule}\n{footer}"
        assert msgdeliver._screen_draft(typed, "antigravity", 2, 8, 80) == ("fix it", True)
        # The same rows with no word of running agents below them are what was typed.
        assert msgdeliver._input_state(f"{rule}\n> \n{rule}\n{running}\n{rule}\n? for shortcuts", "antigravity",
                                       cursor_row=1, cursor_column=2) is False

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
    cursor column checks, aligned ┃/╹, draft, busy, and unreadable."""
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
def test_antigravity_and_opencode_move_and_restore_draft_via_editor_and_signal_stuck_without_connection(
    tmp_path, monkeypatch, tool, agent, fg,
):
    """Unified editor draft move → deliver → restore for incomplete/multi-line drafts
    on Antigravity and OpenCode; without SP_DRAFT_EDITOR (and before force-delivery),
    an unmovable draft records stall ``draft_stuck`` instead of waiting silently."""
    from concurrent.futures import ThreadPoolExecutor
    from backend import stall

    stall.forget()
    draft_text = "first line of draft\nsecond line of draft"
    token = "a" * 32
    folder = drafteditor.folder_for(tmp_path, SID, token)
    source = tmp_path / "draft.md"
    source.write_bytes(draft_text.encode("utf-8"))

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
    monkeypatch.setattr(msgdeliver.app_settings, "load", lambda _r: {
        "agent.draft_idle_seconds": 0,
        "agent.draft_force_delivery": False,
        "agent.draft_force_minutes": 45,
    })
    monkeypatch.setattr(draftdelivery, "observe_editor", lambda *_a, **_k: True)
    monkeypatch.setattr(msgdeliver, "_DRAFT_REDRAW_WAIT_S", 0.001)

    # Without SP_DRAFT_EDITOR connection on an incomplete/multi-line draft (force off):
    # emit stall ``draft_stuck`` instead of waiting silently.
    monkeypatch.setattr(msgdeliver, "_draft_connection", lambda *_a, **_k: None)
    assert msgdeliver._move_draft(tmp_path, SID, agent) == (None, None)
    assert draftdelivery.saved(tmp_path, SID) is None
    stuck = stall.draft_stuck_for(tmp_path, SID)
    assert stuck is not None and stuck["agent_id"] == agent and stuck["cause"] == "no_editor_connection"

    # With SP_DRAFT_EDITOR connection: export, clear, save durably, clear draft_stuck, then restore and verify.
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
        "ag_agents": f"Done\n{rule}\n>\n{rule}\n  ● Agent(reviewer: Second look)  Reading file · 6m19s\n{rule}\n? for shortcuts   Gemini 4 · 1 subagent · /agents",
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
    for panel in ("ag_taskbar", "ag_agents"):
        active["key"] = panel
        _, pane, why = msgdeliver._check(tmp_path, "ag-11223344")
        assert pane is not None and why == "", panel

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
    """Structural bracketed-choice detector: recognizes the live agy 1.5.27/1.5.28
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


# ---------------------------------------------------------------------------
# Screen-copy primary path, hard delivery (45 min), draft_stuck, _ordinary_editor
# ---------------------------------------------------------------------------

_TUI_HARNESS = r"""
import codecs, json, os, select, sys, termios, tty

tool = sys.argv[1]
log_path = sys.argv[2]
WIDTH = 80
RULE = "─" * WIDTH
lines = [""]
cur_r = 0
cur_c = 0
stash = None
cc_count = 0
in_paste = False
paste_buf = []


def render():
    out = ["\x1b[H\x1b[2J"]
    if tool == "claude-code":
        out.append("  Claude synthetic TUI\r\n")
        if stash is not None:
            out.append("  \x1b[2mdraft stashed\x1b[0m\r\n")
        else:
            out.append("\r\n")
        out.append(RULE + "\r\n")
        for i, ln in enumerate(lines):
            prefix = "❯\u00a0" if i == 0 else "  "
            out.append(prefix + ln + "\r\n")
        out.append(RULE + "\r\n")
        out.append("  \x1b[2m? for shortcuts\x1b[0m")
        row_1 = 4 + cur_r
        col_1 = 3 + cur_c
    elif tool == "antigravity":
        out.append("  Antigravity synthetic TUI analog\r\n\r\n")
        out.append(RULE + "\r\n")
        for i, ln in enumerate(lines):
            prefix = "> " if i == 0 else "  "
            out.append(prefix + ln + "\r\n")
        out.append(RULE + "\r\n")
        out.append("  \x1b[2m? for shortcuts\x1b[0m")
        row_1 = 4 + cur_r
        col_1 = 3 + cur_c
    elif tool == "codex":
        out.append("  Codex synthetic TUI\r\n\r\n")
        out.append(RULE + "\r\n")
        if len(lines) == 1 and lines[0] == "":
            out.append("› \x1b[2mAsk Codex to do anything\x1b[0m\r\n")
        else:
            for i, ln in enumerate(lines):
                prefix = "› " if i == 0 else "  "
                out.append(prefix + ln + "\r\n")
        out.append(RULE + "\r\n")
        out.append("  stub-model · /demo\r\n")
        out.append("  \x1b[1m?\x1b[0m for shortcuts")
        row_1 = 4 + cur_r
        col_1 = 3 + cur_c
    else:  # opencode
        box_w = 60
        # An empty row above the text and one below it, as OpenCode 1.19.3 draws at every size.
        out.append("  OpenCode synthetic TUI\r\n\r\n  ┃\r\n")
        for i, ln in enumerate(lines):
            if i == 0 and len(lines) == 1 and ln == "":
                out.append("  ┃  \x1b[2mAsk anything...\x1b[0m\r\n")
            else:
                out.append("  ┃  " + ln + "\r\n")
        out.append("  ┃\r\n  ┃  Build · Model-X\r\n")
        out.append("  ╹" + "▀" * box_w + "\r\n")
        out.append("   /demo ctrl+p commands")
        row_1 = 4 + cur_r
        col_1 = 6 + cur_c
    out.append(f"\x1b[{row_1};{col_1}H")
    sys.stdout.write("".join(out))
    sys.stdout.flush()


def insert_text(s):
    global cur_r, cur_c
    parts = s.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    head = lines[cur_r][:cur_c]
    tail = lines[cur_r][cur_c:]
    if len(parts) == 1:
        lines[cur_r] = head + parts[0] + tail
        cur_c += len(parts[0])
    else:
        new_lines = [head + parts[0], *parts[1:-1], parts[-1] + tail]
        lines[cur_r:cur_r + 1] = new_lines
        cur_r += len(parts) - 1
        cur_c = len(parts[-1])


fd = sys.stdin.fileno()
old = termios.tcgetattr(fd)
tty.setraw(fd)
sys.stdout.write("\x1b[?2004h")
sys.stdout.flush()
dec = codecs.getincrementaldecoder("utf-8")("replace")
pending = ""
try:
    render()
    while True:
        rlist, _, _ = select.select([fd], [], [], 0.2)
        if not rlist:
            continue
        raw = os.read(fd, 4096)
        if not raw:
            break
        pending += dec.decode(raw)
        while pending:
            if in_paste:
                idx = pending.find("\x1b[201~")
                if idx >= 0:
                    paste_buf.append(pending[:idx])
                    insert_text("".join(paste_buf))
                    paste_buf.clear()
                    in_paste = False
                    cc_count = 0
                    pending = pending[idx + 6:]
                    continue
                if "\x1b" in pending:
                    cut = pending.rfind("\x1b")
                    if cut > 0:
                        paste_buf.append(pending[:cut])
                        pending = pending[cut:]
                    break
                paste_buf.append(pending)
                pending = ""
                break
            if pending.startswith("\x1b[200~"):
                in_paste = True
                pending = pending[6:]
                continue
            if pending.startswith("\x1b[B"):  # Down
                if cur_r + 1 < len(lines):
                    cur_r += 1
                    cur_c = min(cur_c, len(lines[cur_r]))
                pending = pending[3:]
                continue
            if pending.startswith("\x1b[A"):  # Up
                if cur_r > 0:
                    cur_r -= 1
                    cur_c = min(cur_c, len(lines[cur_r]))
                pending = pending[3:]
                continue
            if pending.startswith("\x1b[D"):  # Left
                if cur_c > 0:
                    cur_c -= 1
                pending = pending[3:]
                continue
            if pending.startswith("\x1b") and len(pending) < 6:
                break
            ch = pending[0]
            pending = pending[1:]
            if ch == "\x03":  # Ctrl+C
                if tool == "antigravity":
                    cc_count += 1
                    if cc_count >= 2:
                        sys.exit(0)
                else:
                    lines[:] = [""]
                    cur_r = cur_c = 0
            elif ch == "\x01":  # Ctrl+A
                cur_c = 0
            elif ch == "\x05":  # Ctrl+E
                cur_c = len(lines[cur_r])
            elif ch == "\x15":  # Ctrl+U
                lines[cur_r] = lines[cur_r][cur_c:]
                cur_c = 0
            elif ch == "\x0b":  # Ctrl+K
                lines[cur_r] = lines[cur_r][:cur_c]
            elif ch in ("\x7f", "\x08"):  # Backspace
                if cur_c > 0:
                    lines[cur_r] = lines[cur_r][:cur_c - 1] + lines[cur_r][cur_c:]
                    cur_c -= 1
                elif cur_r > 0:
                    prev_len = len(lines[cur_r - 1])
                    lines[cur_r - 1] += lines[cur_r]
                    del lines[cur_r]
                    cur_r -= 1
                    cur_c = prev_len
            elif ch == "\x13" and tool == "claude-code":  # Ctrl+S native stash
                has_text = any(lines)
                if has_text and stash is None:
                    stash = list(lines)
                    lines[:] = [""]
                    cur_r = cur_c = 0
                elif not has_text and stash is not None:
                    lines[:] = list(stash)
                    stash = None
                    cur_r = len(lines) - 1
                    cur_c = len(lines[cur_r])
            elif ch in ("\r", "\n"):
                submitted = "\n".join(lines)
                with open(log_path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"submitted": submitted}, ensure_ascii=False) + "\n")
                lines[:] = [""]
                cur_r = cur_c = 0
                cc_count = 0
            elif ord(ch) >= 32:
                insert_text(ch)
                cc_count = 0
        render()
finally:
    sys.stdout.write("\x1b[?2004l")
    sys.stdout.flush()
    termios.tcsetattr(fd, termios.TCSADRAIN, old)
"""


def _setup_real_tmux_tui(tmp_path: Path, *, sid: str, agent: str, tool: str):
    """Start our real TUI harness inside an isolated tmux session with NO SP_DRAFT_EDITOR,
    register the real terminal row + chat meta + process breadcrumb, and return
    (pane_id, submitted_log_path, cleanup_fn)."""
    import json
    import time

    from datetime import datetime, timedelta

    from backend import chatstore, stall

    stall.forget()
    draftdelivery.forget(tmp_path, sid)
    harness = tmp_path / f"tui_{tool}.py"
    harness.write_text(_TUI_HARNESS, encoding="utf-8")
    submitted_log = tmp_path / f"submitted_{sid}.jsonl"
    termlib.put(tmp_path, {"id": sid, "backend": "tmux", "kind": "shell", "project": "alpha",
                           "label": f"TUI-{tool}", "agent_id": agent, "created": "1"})
    chat_dir = chatstore.folder(tmp_path, "alpha", agent)
    chat_dir.mkdir(parents=True, exist_ok=True)
    meta = {
        "agent_id": agent, "project": "alpha", "tool": tool, "terminal": sid,
        "message_count": 1, "last_active": (datetime.now() - timedelta(hours=2)).isoformat(timespec="seconds"),
    }
    if tool == "codex":
        meta["prompt_hook"] = True
    (chat_dir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    (chat_dir / "chat.md").write_text("## Turn 1\n**User**: hello\n**Agent**: hi\n", encoding="utf-8")

    sess_name = termlib.PREFIX + sid
    opened = termlib.tmux(
        tmp_path, "new-session", "-d", "-s", sess_name, "-x", "80", "-y", "24",
        "-e", "TERM=xterm-256color", "-e", f"SP_TERMINAL={sid}",
        sys.executable, str(harness), tool, str(submitted_log),
    )
    assert opened.returncode == 0, opened.stderr

    def cleanup():
        termlib.tmux(tmp_path, "kill-server")
        stall.forget()
        draftdelivery.forget(tmp_path, sid)

    # Wait until the TUI draws its initial empty composer and write a real process breadcrumb.
    pane_id = ""
    pane_pid = 0
    end = time.monotonic() + 8.0
    while time.monotonic() < end:
        pane = msgdeliver._pane(tmp_path, sid)
        if pane and pane["pid"].isdecimal():
            pane_id = pane["id"]
            pane_pid = int(pane["pid"])
            cap = termlib.tmux_read(tmp_path, "capture-pane", "-peJ", "-t", pane_id)
            if cap.returncode == 0 and msgdeliver._input_state(cap.stdout or "", tool, cursor_column=int(pane["cursor_x"])) is True:
                break
        time.sleep(0.05)
    assert pane_pid > 0, "real tmux TUI did not become ready"

    # Real breadcrumb matching the pane process (written AFTER the pane process started,
    # matching how hooks record ancestry — zero monkeypatch of occupant_why / _check / _pane).
    sess_dir = tmp_path / ".sessions" / "alpha"
    sess_dir.mkdir(parents=True, exist_ok=True)
    # Wait past _CRUMB_SETTLED_S (1s) or stamp at pane start + 0.5s while keeping at >= start.
    import psutil

    started = psutil.Process(pane_pid).create_time()
    (sess_dir / f"{agent}.json").write_text(
        json.dumps({"agent_id": agent, "pids": [pane_pid, pane_pid], "at": max(time.time(), started + 0.5)}),
        encoding="utf-8",
    )
    return pane_id, submitted_log, cleanup


@pytest.mark.skipif(os.name == "nt", reason="no tmux on Windows")
@pytest.mark.parametrize("tool,agent,sid", [
    ("claude-code", "cc-11aa22bb", "t11aa22bb"),
    ("codex", "codex-22bb33cc", "t22bb33cc"),
    ("opencode", "oc-33cc44dd", "t33cc44dd"),
    ("antigravity", "ag-44dd55ee", "t44dd55ee"),
])
def test_real_tmux_screen_draft_delivery_and_restore_all_four_tools(tmp_path, monkeypatch, tool, agent, sid):
    """Real tmux end-to-end delivery over a Cyrillic draft typed outside SP with NO SP_DRAFT_EDITOR
    (no mocks of _check, _draft_check, _pane, observe_editor, tmux or settings):
    copy from screen -> save -> clear -> deliver -> paste back -> verify exact screen match."""
    import json
    import time

    from backend import app_settings, codexdelivery, stall

    if termlib.tmux_path() is None:
        pytest.skip("tmux is not installed")
    # Force Codex onto the terminal path (no local Codex app-server socket in test).
    if tool == "codex":
        monkeypatch.setattr(codexdelivery, "try_delivery", lambda *_a, **_k: (_ for _ in ()).throw(codexdelivery.SocketUnavailable()))

    app_settings.save(tmp_path, {"agent.draft_idle_seconds": 1, "agent.draft_force_delivery": False})
    pane_id, submitted_log, cleanup = _setup_real_tmux_tui(tmp_path, sid=sid, agent=agent, tool=tool)
    try:
        # Type Cyrillic draft "abвг" outside SP (via tmux directly).
        draft_text = "abвг"
        assert termlib.tmux(tmp_path, "load-buffer", "-b", "ext", "-", input=draft_text).returncode == 0
        assert termlib.tmux(tmp_path, "paste-buffer", "-p", "-d", "-b", "ext", "-t", pane_id).returncode == 0
        end = time.monotonic() + 5.0
        while time.monotonic() < end:
            if msgdeliver._check(tmp_path, agent, idle_only=True, terminal_sid=sid if tool == "codex" else "")[2] == msgdeliver.WHY_INPUT:
                break
            time.sleep(0.05)

        msg = msgledger.add(tmp_path, project="alpha", from_agent="cc-00001111", to_agent=agent, text="deliver over draft")
        # First attempt starts the idle clock -> defers with normal WHY_INPUT (NOT draft_stuck).
        ok1, why1 = msgdeliver.try_delivery(tmp_path, msg["id"])
        assert not ok1 and why1 == msgdeliver.WHY_INPUT
        assert stall.draft_stuck_for(tmp_path, sid) is None

        # Wait past real agent.draft_idle_seconds = 1s (real observe_editor clock, no mock!).
        time.sleep(1.15)
        ok2, why2 = msgdeliver.try_delivery(tmp_path, msg["id"])
        assert ok2 and why2 == "", f"expected delivery on {tool}, got ok={ok2} why={why2!r}"
        assert stall.draft_stuck_for(tmp_path, sid) is None

        # Verify the TUI actually received and submitted the delivered message.
        end = time.monotonic() + 3.0
        rows = []
        while time.monotonic() < end:
            if submitted_log.is_file():
                rows = [json.loads(line) for line in submitted_log.read_text(encoding="utf-8").splitlines() if line.strip()]
                if rows:
                    break
            time.sleep(0.05)
        assert len(rows) == 1 and msg["id"] in rows[0]["submitted"]

        # Automatic restore puts exact "abвг" back and verifies it on screen without SP_DRAFT_EDITOR.
        waiting = draftdelivery.awaiting_automatic_restore(tmp_path)
        assert len(waiting) == 1 and waiting[0][0] == sid
        restored = False
        for _ in range(5):
            if msgdeliver.restore_draft(tmp_path, sid, automatic=waiting[0][1]):
                restored = True
                break
            waiting = draftdelivery.awaiting_automatic_restore(tmp_path)
            if not waiting:
                break
            time.sleep(0.1)
        assert restored is True, f"draft did not restore on {tool}"
        assert draftdelivery.saved(tmp_path, sid) is None

        # Confirm the live tmux pane literally shows "abвг" again.
        final_cap = termlib.tmux_read(tmp_path, "capture-pane", "-pe", "-t", pane_id)
        final_pane = msgdeliver._pane(tmp_path, sid)
        assert final_pane is not None
        got = msgdeliver._screen_draft(final_cap.stdout or "", tool,
                                       int(final_pane["cursor_y"]), int(final_pane["cursor_x"]), int(final_pane["width"]))
        assert got == (draft_text, True)
    finally:
        cleanup()


@pytest.mark.skipif(os.name == "nt", reason="no tmux on Windows")
def test_claude_native_stash_moves_multiline_cyrillic_losslessly_without_editor(tmp_path):
    """Claude Code's native Ctrl+S stashes a multi-line Cyrillic draft losslessly at
    draft_idle_seconds even with NO SP_DRAFT_EDITOR and force_delivery disabled."""
    import json
    import time

    from backend import app_settings

    if termlib.tmux_path() is None:
        pytest.skip("tmux is not installed")
    sid, agent = "t55aa66bb", "cc-55aa66bb"
    app_settings.save(tmp_path, {"agent.draft_idle_seconds": 1, "agent.draft_force_delivery": False})
    pane_id, submitted_log, cleanup = _setup_real_tmux_tui(tmp_path, sid=sid, agent=agent, tool="claude-code")
    try:
        multi = "первая строка черновика\nвторая строка черновика"
        assert termlib.tmux(tmp_path, "load-buffer", "-b", "ext", "-", input=multi).returncode == 0
        assert termlib.tmux(tmp_path, "paste-buffer", "-p", "-d", "-b", "ext", "-t", pane_id).returncode == 0
        time.sleep(0.15)

        msg = msgledger.add(tmp_path, project="alpha", from_agent="cc-00001111", to_agent=agent, text="claude multi")
        assert msgdeliver.try_delivery(tmp_path, msg["id"]) == (False, msgdeliver.WHY_INPUT)
        time.sleep(1.15)
        ok, why = msgdeliver.try_delivery(tmp_path, msg["id"])
        assert ok and why == ""

        time.sleep(0.15)
        rows = [json.loads(ln) for ln in submitted_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(rows) == 1 and msg["id"] in rows[0]["submitted"]

        # Restore pops Claude's native stash (both lines back, draft-recovery retired).
        for _ in range(5):
            waiting = draftdelivery.awaiting_automatic_restore(tmp_path)
            if not waiting:
                break
            if msgdeliver.restore_draft(tmp_path, sid, automatic=waiting[0][1]):
                break
            time.sleep(0.1)
        assert draftdelivery.saved(tmp_path, sid) is None
        final_screen = termlib.tmux_read(tmp_path, "capture-pane", "-p", "-t", pane_id).stdout or ""
        assert "первая строка черновика" in final_screen and "вторая строка черновика" in final_screen
    finally:
        cleanup()


@pytest.mark.skipif(os.name == "nt", reason="no tmux on Windows")
@pytest.mark.parametrize("tool,agent,sid", [
    ("codex", "codex-66cc77dd", "t66cc77dd"),
    ("opencode", "oc-77dd88ee", "t77dd88ee"),
    ("antigravity", "ag-88ee99ff", "t88ee99ff"),
])
def test_real_tmux_draft_stuck_and_two_consecutive_force_deliveries(tmp_path, monkeypatch, caplog, tool, agent, sid):
    """Multi-line draft with NO SP_DRAFT_EDITOR:
    1. After draft_idle_seconds (< draft_force_minutes): emits stall draft_stuck + warning log
       (ZERO draft text in log/stall/checkup!) and immediate stall_draft_stuck in waiting_messages.
    2. After draft_force_minutes: force-delivers cleanly (without killing agy via Ctrl+C!),
       pastes best-effort copy back, archives lossy copy without blocking next move, and arms
       the one-time force_delivery_notice once.
    3. A SECOND force-delivery WITHOUT dismissing the first succeeds too and keeps BOTH lossy copies.
    4. Dismissing the notice (or changing settings) retires force_delivery_notice permanently."""
    import json
    import logging
    import time

    from backend import app_settings, checkup, codexdelivery, stall
    from backend.db import ViewStore

    if termlib.tmux_path() is None:
        pytest.skip("tmux is not installed")
    if tool == "codex":
        monkeypatch.setattr(codexdelivery, "try_delivery", lambda *_a, **_k: (_ for _ in ()).throw(codexdelivery.SocketUnavailable()))

    app_settings.save(tmp_path, {"agent.draft_idle_seconds": 1})
    pane_id, submitted_log, cleanup = _setup_real_tmux_tui(tmp_path, sid=sid, agent=agent, tool=tool)
    try:
        clock = [1000.0]
        monkeypatch.setattr(draftdelivery.time, "monotonic", lambda: clock[0])

        multi1 = "секретный черновик строка 1\nсекретный черновик строка 2"
        assert termlib.tmux(tmp_path, "load-buffer", "-b", "ext", "-", input=multi1).returncode == 0
        assert termlib.tmux(tmp_path, "paste-buffer", "-p", "-d", "-b", "ext", "-t", pane_id).returncode == 0
        time.sleep(0.15)

        msg1 = msgledger.add(tmp_path, project="alpha", from_agent="cc-00001111", to_agent=agent, text="first force")
        # t = 1000: starts idle observation -> normal draft wait, NOT stuck yet.
        assert msgdeliver.try_delivery(tmp_path, msg1["id"]) == (False, msgdeliver.WHY_INPUT)
        assert stall.draft_stuck_for(tmp_path, sid) is None

        # t = 1005: past draft_idle_seconds (1s), before draft_force_minutes (60s) -> draft_stuck!
        clock[0] = 1005.0
        with caplog.at_level(logging.WARNING, logger="sp.messages"):
            assert msgdeliver.try_delivery(tmp_path, msg1["id"]) == (False, msgdeliver.WHY_INPUT)

        stuck = stall.draft_stuck_for(tmp_path, sid)
        assert stuck is not None and stuck["agent_id"] == agent and stuck["cause"] == "no_editor_connection"
        assert msgdeliver.delivery_wait_reason(tmp_path, agent, msgdeliver.WHY_INPUT) == "stall_draft_stuck"
        msgdeliver.track_waiting(tmp_path, {msg1["id"]: "stall_draft_stuck"})
        waiting = msgledger.waiting_messages(tmp_path)
        assert any(w["id"] == msg1["id"] and w["reason"] == "stall_draft_stuck" for w in waiting)

        # Checkup reports tabs.stall_draft_stuck and NEVER leaks draft text!
        findings = checkup.stalls(ViewStore(tmp_path), time.time())
        assert isinstance(findings, list) and any(f["reason"] == "tabs.stall_draft_stuck" for f in findings)
        log_blob = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "draft blocks delivery" in log_blob
        assert "секретный черновик" not in log_blob
        assert "секретный черновик" not in json.dumps(stuck, ensure_ascii=False)
        assert "секретный черновик" not in json.dumps(findings, ensure_ascii=False)

        # t = 3705: past default draft_force_minutes (45 min = 2700s) -> force delivery runs!
        clock[0] = 1000.0 + 45 * 60 + 5
        ok1, why1 = msgdeliver.try_delivery(tmp_path, msg1["id"])
        assert ok1 and why1 == "", f"first force delivery failed on {tool}: {why1}"
        assert stall.draft_stuck_for(tmp_path, sid) is None
        notice = draftdelivery.force_delivery_notice(tmp_path)
        assert notice == {"agent_id": agent, "minutes": 45}

        # The copy stands among the saved drafts, holds nothing back and is never pasted by itself.
        assert draftdelivery.awaiting_automatic_restore(tmp_path) == []
        assert draftdelivery.saved(tmp_path, sid) is None
        recs1 = draftdelivery.recoveries(tmp_path)
        assert len(recs1) == 1 and recs1[0]["lossy"] is True and recs1[0]["restored"] is False
        assert recs1[0]["terminal_id"] == sid
        assert (draftdelivery.read_recovery(tmp_path, recs1[0]["id"]) or {})["text"] == multi1

        # Confirm agy (and all tools) is still alive.
        pane_after = msgdeliver._pane(tmp_path, sid)
        assert pane_after is not None and pane_after["dead"] == "0"

        # Dismiss the one-time notice permanently.
        draftdelivery.dismiss_force_notice(tmp_path)
        assert draftdelivery.force_delivery_notice(tmp_path) is None

        # SECOND consecutive force delivery WITHOUT dismissing the first lossy copy: copy #1 blocks nothing.
        assert termlib.tmux(tmp_path, "load-buffer", "-b", "ext", "-", input=multi1 + " и ещё").returncode == 0
        assert termlib.tmux(tmp_path, "paste-buffer", "-p", "-d", "-b", "ext", "-t", pane_id).returncode == 0
        time.sleep(0.15)
        msg2 = msgledger.add(tmp_path, project="alpha", from_agent="cc-00001111", to_agent=agent, text="second force")
        clock[0] = 5000.0
        assert msgdeliver.try_delivery(tmp_path, msg2["id"]) == (False, msgdeliver.WHY_INPUT)
        clock[0] += 45 * 60 + 5
        ok2, why2 = msgdeliver.try_delivery(tmp_path, msg2["id"])
        assert ok2 and why2 == "", f"second force delivery failed on {tool}: {why2}"

        # Both unseen lossy copies survive side by side, and the one-time notice stays dismissed!
        recs2 = draftdelivery.recoveries(tmp_path)
        assert len(recs2) == 2 and all(r["lossy"] is True for r in recs2)
        assert draftdelivery.force_delivery_notice(tmp_path) is None
        # Dismissing one removes only that copy.
        assert draftdelivery.dismiss_recovery(tmp_path, recs2[0]["id"]) is True
        assert len(draftdelivery.recoveries(tmp_path)) == 1

        rows = [json.loads(ln) for ln in submitted_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(rows) == 2 and msg1["id"] in rows[0]["submitted"] and msg2["id"] in rows[1]["submitted"]
    finally:
        cleanup()


def test_screen_draft_is_one_row_seen_in_full_wherever_the_cursor_is():
    """Tool suggestions (dim), markers ([Image]/[Pasted]), right-edge lines and a field
    higher than one row are never taken for a one-line draft."""
    rule = "─" * 40

    def agy(line: str, below: str = "") -> str:
        return f"{rule}\n> {line}\n{below}{rule}\n? for shortcuts"

    def codex(line: str, below: str = "") -> str:
        return f"\x1b[2m{rule}\x1b[0m\n› {line}\n{below}\x1b[2m{rule}\x1b[0m\n  stub-model · /demo\n  \x1b[1m?\x1b[0m for shortcuts"

    def opencode(*lines: str) -> str:
        bar = "\x1b[38;5;33m┃\x1b[0m  "
        return "\n".join([*(bar + line for line in lines), bar, "\x1b[38;5;33m╹\x1b[0m" + "▀" * 38])

    # 1. Dim suggestion in Claude/Antigravity -> NOT a draft (None).
    assert msgdeliver._screen_draft(agy("\x1b[2mTry asking something\x1b[0m"), "antigravity", 1, 2, 40) is None
    # 2. One row -> (text, True) at its end, inside it, and past it, where spaces are that nobody sees.
    for column in (3, 4, 6, 8):
        assert msgdeliver._screen_draft(agy("abвг"), "antigravity", 1, column, 40) == ("abвг", True)
        assert msgdeliver._screen_draft(codex("abвг  "), "codex", 1, column, 40) == ("abвг", True)
        assert msgdeliver._screen_draft(opencode("", "abвг", ""), "opencode", 1, 3 + column, 40) == ("abвг", True)
    # 2b. Nothing seen and the cursor past the start: so many spaces, and nothing else.
    assert msgdeliver._screen_draft(agy(""), "antigravity", 1, 4, 40) == ("  ", True)
    assert msgdeliver._screen_draft("\n".join(REAL_CODEX_SPACE), "codex", 1, 3, 80) == (" ", True)
    assert msgdeliver._screen_draft(opencode("", "", ""), "opencode", 1, 4, 40) == (" ", True)
    # 3. A row more, though it shows nothing -> not one line.
    for tool, screen, row, column in (
        ("antigravity", agy("abвг", "  \n"), 1, 6), ("codex", codex("abвг", "\n"), 1, 6), ("codex", codex("", "\n"), 1, 3),
        ("opencode", opencode("", "abвг", "", ""), 1, 9), ("opencode", opencode("", "", "abвг", ""), 2, 9),
        ("opencode", opencode("", "", "abвг", "", ""), 2, 9), ("opencode", opencode("", "", "", ""), 1, 6),
        # OpenCode always has its two empty rows; without them the field is not the one known.
        ("opencode", opencode("abвг"), 0, 9), ("opencode", opencode("", "abвг"), 1, 9),
    ):
        got = msgdeliver._screen_draft(screen, tool, row, column, 40)
        assert got is None or got[1] is False, (tool, screen)
    # Codex, a rule in the chat right above a field without rules, and a field whose lower rule is off the screen.
    status = "\x1b[38;5;223mstub-model default\x1b[39m · \x1b[38;5;151m/demo\x1b[39m"
    for above in ("  " + "─" * 30, "─" * 20, "─" * 80):
        frame = "\n".join([above, "› first line", " ", " ", f"  {status}"])
        got = msgdeliver._screen_draft(frame, "codex", 1, 4, 80)
        assert got is None or got[1] is False, above
    inner = "  " + "─" * 25
    for above, below in (("  " + "─" * 30, [" ", f"  {status}"]), ("─" * 80, ["─" * 80, f"  {status}"]), ("─" * 80, [])):
        frame = "\n".join([above, "› first line", "  second line", inner, "  fourth line", *below])
        got = msgdeliver._screen_draft(frame, "codex", 2, 13, 80)
        assert got == ("first line\nsecond line\n" + "─" * 25 + "\nfourth line", False), (above, got)
    # Codex, a first row that shows nothing: the text below it is told, and is never the whole.
    ruled = "\x1b[2m" + "─" * 80 + "\x1b[0m"
    assert msgdeliver._screen_draft("\n".join([ruled, "›", "  second line", "", ruled, f"  {status}"]), "codex", 3, 2, 80) == ("\nsecond line", False)
    # Codex without rules, on a shaded field or none: one empty row before the status line, or a line of the draft.
    for shade in ("\x1b[48;5;237m ", " "):
        for line in ("abвг", "", "abвг  "):
            for below, one in (((), True), ((shade,), False), (("",), False), ((shade, shade), False)):
                frame = "\n".join([shade, f"{shade.rstrip()}› {line}", *below, f"{shade}\x1b[0m", f"  {status}", "  \x1b[1m?\x1b[0m for shortcuts"])
                got = msgdeliver._screen_draft(frame, "codex", 1, 6, 80)
                assert (got == (line.rstrip() or " " * 4, True)) if one else (got is None or got[1] is False), (frame, got)
    # 4. Attachment marker -> complete=False.
    marker_screen = f"{rule}\n> look [Image #1]\n{rule}\n? for shortcuts"
    assert msgdeliver._screen_draft(marker_screen, "antigravity", 1, 17, 40) == ("look [Image #1]", False)
    # 5. Reaches right margin (end_col >= width - 1) -> complete=False.
    near_edge = "a" * 37
    edge_screen = f"{rule}\n> {near_edge}\n{rule}\n? for shortcuts"
    assert msgdeliver._screen_draft(edge_screen, "antigravity", 1, 39, 40) == (near_edge, False)


def test_a_kept_copy_is_never_written_over(tmp_path):
    pane = {"id": "%1", "session": "$1", "pid": "100", "fg": "codex", "clients": ""}

    def draft(text: str) -> draftdelivery.Candidate:
        return draftdelivery.Candidate("codex-11223344", "codex", draftdelivery.pane_identity(pane), 0, text, 0)

    with pytest.raises(ValueError):
        draftdelivery.save(tmp_path, SID, draft(""), pane)          # nothing was read: nothing may be cleared
    assert draftdelivery.saved(tmp_path, SID) is None
    draftdelivery.save(tmp_path, SID, draft("the whole draft"), pane)
    with pytest.raises(ValueError):
        draftdelivery.save(tmp_path, SID, draft("a part of it"), pane)
    assert (draftdelivery.saved(tmp_path, SID) or {})["text"] == "the whole draft"
    draftdelivery.discard_saved(tmp_path, SID)
    draftdelivery.save(tmp_path, SID, draft("another"), pane)
    assert (draftdelivery.saved(tmp_path, SID) or {})["text"] == "another"


def test_saved_draft_pending_emits_draft_stuck_not_silence(tmp_path, monkeypatch):
    """While SP still brings a copy back, _move_draft surfaces stall draft_stuck
    (saved_draft_pending) instead of returning silently, and the copy stays the tab's."""
    from backend import stall

    stall.forget()
    pane = {"id": "%1", "session": "$1", "pid": "100", "fg": "agy", "clients": ""}
    cand = draftdelivery.Candidate("ag-11223344", "antigravity", draftdelivery.pane_identity(pane), 0, "old draft", 0)
    draftdelivery.save(tmp_path, SID, cand, pane)
    draftdelivery.keep_for_automatic_restore(tmp_path, SID, cand)
    assert msgdeliver._move_draft(tmp_path, SID, "ag-11223344") == (None, None)
    assert (draftdelivery.saved(tmp_path, SID) or {})["text"] == "old draft"
    stuck = stall.draft_stuck_for(tmp_path, SID)
    assert stuck is not None and stuck["cause"] == "saved_draft_pending"
    assert "old draft" not in str(stuck)


def _keep(root, text, **more):
    pane = {"id": "%1", "session": "$1", "pid": "100", "fg": "agy", "clients": ""}
    kept = draftdelivery.Candidate("ag-11223344", "antigravity", draftdelivery.pane_identity(pane), 0, text, 0)
    draftdelivery.save(root, SID, kept, pane, **more)
    return kept


def _listed(root):
    return {(draftdelivery.read_recovery(root, r["id"]) or {})["text"]: r for r in draftdelivery.recoveries(root)}


def test_only_the_operator_deletes_a_kept_copy(tmp_path):
    """Copies moved out of the tab's way stand side by side through later moves
    and a restart, each under its own label; Dismiss takes away that one only."""
    for text, more in (("complete", {}), ("a part", {"lossy": True}), ("complete again", {})):
        _keep(tmp_path, text, **more)
        draftdelivery.archive(tmp_path, SID, restored=False)
        assert draftdelivery.saved(tmp_path, SID) is None
    _keep(tmp_path, "in the tab")
    draftdelivery._automatic.clear()        # what a restart forgets
    draftdelivery._editors.clear()
    listed = _listed(tmp_path)
    assert {text: bool(r.get("lossy")) for text, r in listed.items()} == {
        "complete": False, "a part": True, "complete again": False, "in the tab": False}
    assert [r["terminal_id"] for text, r in listed.items() if text != "in the tab"] == [SID] * 3
    copy = listed["in the tab"]["copy"]
    assert listed["in the tab"] == {"id": SID, "agent_id": "ag-11223344", "copy": copy} and copy

    assert draftdelivery.dismiss_recovery(tmp_path, listed["complete"]["id"]) is True
    assert set(_listed(tmp_path)) == {"a part", "complete again", "in the tab"}
    assert draftdelivery.dismiss_recovery(tmp_path, SID, copy) is True
    assert set(_listed(tmp_path)) == {"a part", "complete again"}


def test_a_copy_that_cannot_be_moved_stays_where_it_was(tmp_path, monkeypatch):
    _keep(tmp_path, "the only copy")

    def full(*_a, **_k):
        raise OSError("no space left")

    monkeypatch.setattr(draftdelivery, "replace_file", full)
    with pytest.raises(OSError):
        draftdelivery.archive(tmp_path, SID, restored=False)
    assert set(_listed(tmp_path)) == {"the only copy"}


@pytest.mark.parametrize("operator_typed", [True, False])
def test_a_disk_that_refuses_holds_up_no_other_message(tmp_path, monkeypatch, operator_typed):
    """SP gives up bringing a draft back and cannot move its copy: the round
    goes on to the other messages, and the operator sees the copy."""
    kept = _keep(tmp_path, "the only copy", method="claude_stash", lossy=True)
    draftdelivery.keep_for_automatic_restore(tmp_path, SID, kept)

    def refused(*_a, **_k):
        raise PermissionError("the file is open")

    monkeypatch.setattr(draftdelivery, "replace_file", refused)
    monkeypatch.setattr(termlib, "operator_revision", lambda *_a: 1 if operator_typed else 0)
    if not operator_typed:
        monkeypatch.setattr(msgdeliver, "_check", refused)
    reconciled: list[object] = []
    monkeypatch.setattr(msgdeliver.msgledger, "reconcile", reconciled.append)
    msgdeliver.retry_waiting(tmp_path)
    assert reconciled == [tmp_path]
    assert draftdelivery.awaiting_automatic_restore(tmp_path) == []
    assert set(_listed(tmp_path)) == {"the only copy"}

    draftdelivery.keep_for_automatic_restore(tmp_path, SID, kept)
    monkeypatch.setattr(msgdeliver, "restore_draft", refused)       # nor does any other fault of one tab
    msgdeliver.retry_waiting(tmp_path)
    assert reconciled == [tmp_path] * 2


@pytest.mark.parametrize("name", [None, "../elsewhere", "1000"])
def test_a_copy_with_no_proper_name_is_still_listed_after_its_move(tmp_path, name):
    _keep(tmp_path, "from an older SP")
    path = draftdelivery._path(tmp_path, SID)
    path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), "copy": name}), encoding="utf-8")
    draftdelivery.archive(tmp_path, SID, restored=False)
    assert set(_listed(tmp_path)) == {"from an older SP"} and not path.exists()


@pytest.mark.parametrize("ends", ["cleared", "untouched", "partly cleared"])
@pytest.mark.parametrize("read", ["", "typed now"])
def test_a_forced_delivery_leaves_the_copy_of_an_earlier_draft(tmp_path, monkeypatch, ends, read):
    """The forced way may read nothing in the field: then it has no copy of
    its own, and the one in the tab is an earlier draft's, wherever it ends."""
    from backend import app_settings

    app_settings.save(tmp_path, {"agent.draft_idle_seconds": 1, "agent.draft_force_delivery": True})
    kept = _keep(tmp_path, "an earlier draft")
    draftdelivery.keep_for_automatic_restore(tmp_path, SID, kept)
    draftdelivery.manual(tmp_path, SID)
    pane = {"id": "%1", "session": "$1", "pid": "100", "fg": "agy", "clients": "", "cursor_x": "2", "cursor_y": "3",
            "width": "80", "draft_row": "3:2\n\n"}
    seen = [pane]
    monkeypatch.setattr(msgdeliver, "_draft_check", lambda *_a, **_k: seen[0])
    monkeypatch.setattr(msgdeliver, "_draft_connection", lambda *_a: None)
    monkeypatch.setattr(msgdeliver, "_extract_pane_screen_draft", lambda *_a: (read, False) if read else None)
    monkeypatch.setattr(draftdelivery, "observe_editor", lambda *_a: True)

    def clear(*_a):
        if ends == "partly cleared":
            seen[0] = {**pane, "draft_row": "3:2\nthe rest"}
        return pane if ends == "cleared" else None

    monkeypatch.setattr(msgdeliver, "_clear_composer_force", clear)
    monkeypatch.setattr(termlib, "operator_editing", lambda *_a: False)
    moved = msgdeliver._move_draft(tmp_path, SID, "ag-11223344")
    assert moved == ((pane if ends == "cleared" else None), None)
    assert set(_listed(tmp_path)) == {"an earlier draft", *([read] if read and ends != "untouched" else [])}
    if not read:
        assert (draftdelivery.saved(tmp_path, SID) or {})["text"] == "an earlier draft"


def test_nothing_more_is_pressed_once_the_editor_took_the_text(tmp_path, monkeypatch):
    """The editor's copy is made, but the field was not seen empty in time:
    the time for a forced delivery has come, and still the copy stays."""
    pane = {"id": "%1", "session": "$1", "pid": "100", "fg": "codex", "clients": "", "cursor_x": "2", "cursor_y": "3",
            "width": "80", "draft_row": "3:2\n\n"}
    monkeypatch.setattr(msgdeliver, "_draft_check", lambda *_a, **_k: pane)
    monkeypatch.setattr(msgdeliver, "_draft_connection", lambda *_a: (tmp_path, "token"))
    monkeypatch.setattr(msgdeliver, "_extract_pane_screen_draft", lambda *_a: None)
    monkeypatch.setattr(msgdeliver, "_transfer_via_editor", lambda *_a: _keep(tmp_path, "all the lines") and None)
    monkeypatch.setattr(draftdelivery, "observe_editor", lambda *_a: True)
    monkeypatch.setattr(termlib, "operator_editing", lambda *_a: False)
    pressed: list[str] = []
    monkeypatch.setattr(msgdeliver, "_clear_composer_force", lambda *_a: pressed.append("clear"))
    for _ in range(2):
        assert msgdeliver._move_draft(tmp_path, SID, "codex-11223344") == (None, None)
    assert pressed == []
    assert (draftdelivery.saved(tmp_path, SID) or {})["text"] == "all the lines"


def test_only_a_draft_seen_to_leave_the_field_makes_room_for_the_next(tmp_path):
    """A copy of a move that was cut off holds the tab: the field may still
    hold that draft, or the rest of it. So no round makes one more copy."""
    kept = _keep(tmp_path, "in doubt")
    for _ in range(3):
        with pytest.raises(ValueError, match="already kept"):
            _keep(tmp_path, "what the screen shows")
    assert set(_listed(tmp_path)) == {"in doubt"}

    draftdelivery.keep_for_automatic_restore(tmp_path, SID, kept)      # the field was empty and the message went in
    draftdelivery._automatic.clear()                                   # a restart
    _keep(tmp_path, "the next draft")
    assert (draftdelivery.saved(tmp_path, SID) or {})["text"] == "the next draft"
    assert set(_listed(tmp_path)) == {"in doubt", "the next draft"}


def test_a_copy_of_an_older_sp_makes_room_and_is_kept(tmp_path):
    """One of 24 December held its tab for good: a space, taken out by a forced delivery."""
    kept = _keep(tmp_path, " ", method="force", lossy=True)
    path = draftdelivery._path(tmp_path, SID)
    record = json.loads(path.read_text(encoding="utf-8"))
    del record["copy"]
    path.write_text(json.dumps(record), encoding="utf-8")
    assert not draftdelivery.holds_tab(tmp_path, SID)
    _keep(tmp_path, "the next draft")
    assert {text: bool(row.get("lossy")) for text, row in _listed(tmp_path).items()} == {" ": True, "the next draft": False}
    assert draftdelivery.holds_tab(tmp_path, SID), "this one is named: it waits until its draft is seen to leave"
    assert kept.text == " "


def test_dismiss_deletes_the_copy_the_operator_saw_and_no_other(tmp_path):
    from backend.file_safety import FileSafetyError

    kept = _keep(tmp_path, "the first draft")
    draftdelivery.keep_for_automatic_restore(tmp_path, SID, kept)
    draftdelivery.manual(tmp_path, SID)
    seen = _listed(tmp_path)["the first draft"]["copy"]
    _keep(tmp_path, "the second draft")
    for copy in (seen, ""):
        with pytest.raises(FileSafetyError):
            draftdelivery.dismiss_recovery(tmp_path, SID, copy)
    assert set(_listed(tmp_path)) == {"the first draft", "the second draft"}


def test_a_copy_is_not_dismissed_while_sp_still_needs_it(tmp_path):
    from backend.file_safety import FileSafetyError, acquire_flock

    kept = _keep(tmp_path, "moved out")
    copy = _listed(tmp_path)["moved out"]["copy"]
    with acquire_flock(termlib.delivery_lock(tmp_path, SID), timeout_s=0):      # a delivery is under way
        with pytest.raises(FileSafetyError):
            draftdelivery.dismiss_recovery(tmp_path, SID, copy)
    draftdelivery.keep_for_automatic_restore(tmp_path, SID, kept)               # and then SP brings it back
    with pytest.raises(FileSafetyError):
        draftdelivery.dismiss_recovery(tmp_path, SID, copy)
    assert (draftdelivery.saved(tmp_path, SID) or {})["text"] == "moved out"
    draftdelivery.manual(tmp_path, SID)
    assert draftdelivery.dismiss_recovery(tmp_path, SID, copy) is True


def test_ordinary_editor_uses_delegate_or_falls_back_to_system_editor(tmp_path, monkeypatch):
    """When the operator opens Ctrl+G manually (no SP request.json):
    - with SP_DRAFT_EDITOR_DELEGATE set, execs the delegate;
    - without a delegate (neither VISUAL nor EDITOR configured), falls back to an available
      system editor instead of failing with 'Neither VISUAL nor EDITOR was configured'."""
    target = tmp_path / "note.md"
    target.write_text("hi", encoding="utf-8")
    calls: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(drafteditor.os, "execvp", lambda prog, argv: calls.append((prog, list(argv))))

    # Case 1: delegate configured -> uses delegate.
    monkeypatch.setenv(drafteditor._DELEGATE, "code --wait")
    drafteditor._ordinary_editor(target)
    assert calls == [("code", ["code", "--wait", str(target)])]

    # Case 2: delegate empty -> falls back to first available system editor.
    calls.clear()
    monkeypatch.delenv(drafteditor._DELEGATE, raising=False)
    fallback_name = "notepad" if os.name == "nt" else "nano"
    fallback_path = str(tmp_path / fallback_name)
    monkeypatch.setattr(drafteditor.shutil, "which", lambda name: fallback_path if name == fallback_name else None)
    drafteditor._ordinary_editor(target)
    assert calls == [(fallback_path, [fallback_path, str(target)])]

    # Case 3: connection() refuses when an SP-launched tab (with SP_DRAFT_EDITOR_DELEGATE)
    # has VISUAL/EDITOR overridden away from the SP launcher.
    class FakeProc:
        def __init__(self, pid):
            self.pid = pid

        def environ(self):
            return {drafteditor.ENV_KEY: "a" * 32, drafteditor._DELEGATE: "", "EDITOR": "/usr/bin/vim"}

    monkeypatch.setattr(drafteditor.psutil, "Process", FakeProc)
    assert drafteditor.connection(tmp_path, SID, 1234) is None

    # Case 4: synthetic process carrying only SP_DRAFT_EDITOR (no delegate) still resolves
    # even when the host environment sets EDITOR.
    class SyntheticProc:
        def __init__(self, pid):
            self.pid = pid

        def environ(self):
            return {drafteditor.ENV_KEY: "a" * 32, "EDITOR": "/usr/bin/vim"}

    monkeypatch.setattr(drafteditor.psutil, "Process", SyntheticProc)
    assert drafteditor.connection(tmp_path, SID, 1234) == (drafteditor.folder_for(tmp_path, SID, "a" * 32), "a" * 32)


def test_draft_settings_defaults_and_force_notice_cleared_on_setting_save(tmp_path):
    """Default draft idle time is 60s, force delivery is on at 45 min, explicit saved values stay,
    and saving either force-delivery setting permanently dismisses the one-time notice."""
    from backend import app_settings

    defaults = app_settings.load(tmp_path)
    assert defaults["agent.draft_idle_seconds"] == 60
    assert defaults["agent.draft_force_delivery"] is True
    assert defaults["agent.draft_force_minutes"] == 45

    # Explicit value preserved across load.
    app_settings.save(tmp_path, {"agent.draft_idle_seconds": 30})
    assert app_settings.load(tmp_path)["agent.draft_idle_seconds"] == 30

    # Arm one-time notice, then change force setting -> permanently dismissed.
    assert draftdelivery.note_force_delivery(tmp_path, "ag-11223344", 45) is True
    assert draftdelivery.force_delivery_notice(tmp_path) == {"agent_id": "ag-11223344", "minutes": 45}
    app_settings.save(tmp_path, {"agent.draft_force_minutes": 30})
    assert draftdelivery.force_delivery_notice(tmp_path) is None
    assert draftdelivery.note_force_delivery(tmp_path, "ag-11223344", 30) is False


@pytest.mark.skipif(os.name == "nt", reason="no tmux on Windows")
def test_ping_due_moves_idle_draft_and_restores_it(tmp_path):
    """Keep-alive ping_due uses the same _move_draft + keep_for_automatic_restore path
    so an idle draft does not block keep-alive pings either."""
    import json
    import time
    from datetime import datetime, timedelta

    from backend import app_settings, pingstate

    if termlib.tmux_path() is None:
        pytest.skip("tmux is not installed")
    sid, agent = "t99aa00bb", "ag-99aa00bb"
    app_settings.save(tmp_path, {"agent.draft_idle_seconds": 1, "ping.interval_minutes": 5, "ping.quiet_hours": ""})
    pane_id, submitted_log, cleanup = _setup_real_tmux_tui(tmp_path, sid=sid, agent=agent, tool="antigravity")
    try:
        pingstate.enroll(tmp_path, agent, enabled=True)
        assert termlib.tmux(tmp_path, "load-buffer", "-b", "ext", "-", input="abвг").returncode == 0
        assert termlib.tmux(tmp_path, "paste-buffer", "-p", "-d", "-b", "ext", "-t", pane_id).returncode == 0
        end = time.monotonic() + 5.0
        while time.monotonic() < end:
            if msgdeliver._check(tmp_path, agent, idle_only=True)[2] == msgdeliver.WHY_INPUT:
                break
            time.sleep(0.05)

        future = datetime.now() + timedelta(minutes=10)
        assert msgdeliver.ping_due(tmp_path, now=future) == 0
        time.sleep(1.15)
        assert msgdeliver.ping_due(tmp_path, now=future + timedelta(seconds=2)) == 1

        rows = []
        end = time.monotonic() + 5.0
        while time.monotonic() < end:
            if submitted_log.is_file():
                rows = [json.loads(ln) for ln in submitted_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
                if rows:
                    break
            time.sleep(0.05)
        assert len(rows) == 1 and "SP" in rows[0]["submitted"]

        [(w_sid, auto)] = draftdelivery.awaiting_automatic_restore(tmp_path)
        assert w_sid == sid and msgdeliver.restore_draft(tmp_path, sid, automatic=auto) is True
        assert draftdelivery.saved(tmp_path, sid) is None
    finally:
        cleanup()


def test_retry_waiting_clears_stale_draft_stuck_unless_ping_still_waits(tmp_path):
    """When a message is delivered another way (Stop hook / inbox), the next retry_waiting
    round clears draft_stuck so the amber word does not stick forever — while preserving
    draft_stuck for an agent whose keep-alive ping still has draft_wait active."""
    from backend import pingstate, stall

    stall.forget()
    sid_msg, agent_msg = "t11aa22bb", "ag-11aa22bb"
    sid_ping, agent_ping = "t22bb33cc", "ag-22bb33cc"

    # Message agent: stuck on draft, then message is claimed by a hook.
    msg = msgledger.add(tmp_path, project="alpha", from_agent="cc-00001111", to_agent=agent_msg, text="via hook")
    stall.note_draft_stuck(tmp_path, sid_msg, agent_msg, "no_editor_connection")
    claimed = msgledger.claim_for_hook(tmp_path, agent_msg)
    assert [r["id"] for r in claimed] == [msg["id"]]

    # Ping agent: stuck on draft with active ping draft_wait.
    pingstate.enroll(tmp_path, agent_ping, enabled=True)
    ping_path = tmp_path / pingstate.DIRECTORY / f"{agent_ping}.json"
    pingstate.record_draft_wait(ping_path, sid_ping, 100.0, 200.0, 300)
    stall.note_draft_stuck(tmp_path, sid_ping, agent_ping, "no_editor_connection")

    msgdeliver.retry_waiting(tmp_path)

    assert stall.draft_stuck_for(tmp_path, sid_msg) is None
    assert stall.draft_stuck_for(tmp_path, sid_ping) is not None
    stall.forget()


def test_claude_partial_stash_backup_marked_lossy_and_archived_if_native_restore_fails(tmp_path, monkeypatch):
    """When Claude C-s stashes a draft without an exact SP_DRAFT_EDITOR export — whether
    multi-line OR single-line with unproved end-of-line (e.g. cursor before trailing spaces) —
    the disk backup is marked lossy=True so if native C-s restore later fails, recovery
    archives it as incomplete rather than pasting an unproved copy as exact."""
    agent = "cc-11aa22bb"
    rule = "─" * 40
    spaced_screen = f"{rule}\n❯ abвг  \n{rule}\n? for shortcuts"
    extracted_spaced = msgdeliver._screen_draft(spaced_screen, "claude-code", 1, 6, 40)
    assert extracted_spaced == ("abвг", True)

    for idx, (draft_row, extracted) in enumerate((
        ("1:8\nline one\nline two", ("line one\nline two", False)),
        ("0:6\nabвг", extracted_spaced),
    )):
        case_root = tmp_path / f"case_{idx}"
        case_root.mkdir()
        pane = {
            "id": "%1", "session": "$1", "pid": "200", "fg": "claude", "dead": "0",
            "cursor_x": "6", "cursor_y": "1", "width": "40", "attached": "0", "clients": "",
            "draft_row": draft_row,
        }
        identity = draftdelivery.pane_identity(pane)
        empty_pane = {**pane, "cursor_x": "2", "cursor_y": "1", "draft_row": ""}
        stashed = {"done": False}

        def fake_draft_check(_root, _sid, _ag, _p=pane, _e=empty_pane, _st=stashed, **kwargs):
            if kwargs.get("draft_probe"):
                return None if _st["done"] else _p
            return _e if _st["done"] else None

        monkeypatch.setattr(msgdeliver, "_draft_check", fake_draft_check)
        monkeypatch.setattr(msgdeliver, "_claude_stash_present", lambda _r, _p, _st=stashed: _st["done"])
        monkeypatch.setattr(msgdeliver, "_guarded_pane_action", lambda *_a, _st=stashed, **_k: (_st.__setitem__("done", True) or True))
        monkeypatch.setattr(msgdeliver, "_DRAFT_REDRAW_WAIT_S", 0.001)

        moved = msgdeliver._move_claude_native_stash(
            case_root, SID, agent, pane, identity, 0, extracted, None,
        )
        assert moved is not None
        saved = draftdelivery.saved(case_root, SID)
        assert saved is not None and saved["method"] == "claude_stash" and saved["lossy"] is True

        # Simulate Claude restarting (stash gone): restore must NOT paste unproved text as exact;
        # instead it archives as a lossy copy and clears draft-recovery/<sid>.json.
        stashed["done"] = False
        monkeypatch.setattr(msgdeliver, "_check", lambda *_a, _e=empty_pane, **_k: (SID, _e, ""))
        assert msgdeliver.restore_draft(case_root, SID) is False
        assert draftdelivery.saved(case_root, SID) is None
        recs = draftdelivery.recoveries(case_root)
        assert len(recs) == 1 and recs[0]["lossy"] is True and recs[0]["restored"] is False


def test_opencode_wide_window_right_sidebar_does_not_block_empty_or_pollute_draft():
    """Real OpenCode 1.19.3 wide-window (160 cols) capture with right sidebar (Context / MCP /
    LSP / project path / branch) aligned on the same rows as the ┃ / ╹▀▀▀ composer box:
    empty box must report _input_state True, and a Cyrillic draft inside the box must extract
    only the draft inside bar_col..box_end without sidebar text."""
    import json

    fixtures = json.loads(
        (Path(__file__).parent / "fixtures" / "opencode_composers.json").read_text(encoding="utf-8")
    )
    by_name = {entry["name"]: entry for entry in fixtures}

    empty_entry = by_name["wide-sidebar-empty-160"]
    assert msgdeliver._input_state(
        empty_entry["screen"], "opencode",
        cursor_row=empty_entry["cursor_row"], cursor_column=empty_entry["cursor_column"],
    ) is True
    assert msgdeliver._input_state(
        empty_entry["screen"], "opencode", cursor_column=empty_entry["cursor_column"],
    ) is True
    assert msgdeliver._screen_draft(
        empty_entry["screen"], "opencode",
        empty_entry["cursor_row"], empty_entry["cursor_column"], empty_entry["width"],
    ) is None

    bottom_text_entry = by_name["wide-sidebar-bottom-row-text-160"]
    assert msgdeliver._input_state(
        bottom_text_entry["screen"], "opencode",
        cursor_row=bottom_text_entry["cursor_row"], cursor_column=bottom_text_entry["cursor_column"],
    ) is True

    draft_entry = by_name["wide-sidebar-cyrillic-draft-160"]
    assert msgdeliver._input_state(
        draft_entry["screen"], "opencode",
        cursor_row=draft_entry["cursor_row"], cursor_column=draft_entry["cursor_column"],
    ) is False
    assert msgdeliver._screen_draft(
        draft_entry["screen"], "opencode",
        draft_entry["cursor_row"], draft_entry["cursor_column"], draft_entry["width"],
    ) == ("abвг", True)
    frame_snapshot = msgdeliver._opencode_draft_frame(
        draft_entry["screen"], draft_entry["cursor_column"], draft_entry["cursor_row"],
    )
    assert frame_snapshot and "abвг" in frame_snapshot
    assert "demo-project-alpha" not in frame_snapshot and "sample:master" not in frame_snapshot


@pytest.mark.parametrize("width", [80, 120, 160, 200, 260])
def test_width_generator_opencode_and_codex_composers(width: int):
    """Generative width matrix (80 / 120 / 160 / 200 / 260 columns) for OpenCode (with right
    sidebar at >= 120 cols) and Codex (between rules, SGR-shaded, and 0.170 unshaded/unruled,
    with 1-line and 2-line wrapped status + warnings footer)."""
    draft = "abвг"

    # --- OpenCode across widths ---
    bar_col = 2
    has_sidebar = width >= 120
    sidebar_w = 38 if has_sidebar else 0
    gap_w = 5 if has_sidebar else 0
    box_w = width - bar_col - 1 - gap_w - sidebar_w
    assert box_w >= 40
    box_end = bar_col + 1 + box_w
    start_col = bar_col + 3

    def oc_row(inner: str, side: str = "", glyph: str = "┃") -> str:
        body = ("  " + inner).ljust(box_w) if glyph == "┃" else inner
        base = " " * bar_col + glyph + body
        if not has_sidebar:
            return base.ljust(width)
        return (base + " " * gap_w + side).ljust(width)

    oc_empty = "\n".join([
        oc_row("", "Context"),
        oc_row("", "/workspace/demo-project-alpha/"),
        oc_row("Build · Demo-Model-4.5 ExampleOrg", "sample:master"),
        oc_row("▀" * box_w, "LSPs disabled", glyph="╹"),
    ])
    assert msgdeliver._input_state(oc_empty, "opencode", cursor_row=1, cursor_column=start_col) is True
    assert msgdeliver._screen_draft(oc_empty, "opencode", 1, start_col, width) is None
    if has_sidebar:
        assert msgdeliver._input_state(oc_empty, "opencode", cursor_row=1, cursor_column=box_end + 2) is None

    oc_draft = "\n".join([
        oc_row("", "Context"),
        oc_row(draft, "/workspace/demo-project-alpha/"),
        oc_row(""),
        oc_row("Build · Demo-Model-4.5 ExampleOrg", "sample:master"),
        oc_row("▀" * box_w, "LSPs disabled", glyph="╹"),
    ])
    assert msgdeliver._input_state(oc_draft, "opencode", cursor_row=1, cursor_column=start_col + len(draft)) is False
    assert msgdeliver._screen_draft(oc_draft, "opencode", 1, start_col + len(draft), width) == (draft, True)

    # Draft reaching within 1 cell of box_end (cursor at box_end - 1, even when box_end << width)
    # must be complete=False, while cursor at box_end (outside the box) returns None.
    near_edge = "x" * (box_w - 3)
    oc_near_edge = "\n".join([
        oc_row(near_edge, "/workspace/demo-project-alpha/"),
        oc_row("Build · Demo-Model-4.5 ExampleOrg", "sample:master"),
        oc_row("▀" * box_w, "", glyph="╹"),
    ])
    assert msgdeliver._screen_draft(
        oc_near_edge, "opencode", 0, start_col + len(near_edge), width,
    ) == (near_edge, False)
    assert msgdeliver._screen_draft(
        oc_near_edge, "opencode", 0, box_end, width,
    ) is None

    # --- Codex across widths, 3 shapes, 1-or-2 status lines, and warnings ---
    warn_plain = "⚠ 1 warning · f2 to view"
    warn_ansi = "⚠ \x1b[38;5;179m1 warning\x1b[39m · \x1b[1mf2\x1b[0m to view"
    right_warn_row = " " * max(4, width - len(warn_plain) - 1) + warn_ansi
    shortcuts_plain = "  ← for agents · ? for shortcuts"
    shortcuts_ansi = "  \x1b[1m←\x1b[0m for agents · \x1b[1m?\x1b[0m for shortcuts"
    pad_between = max(2, width - len(shortcuts_plain) - len(warn_plain) - 1)
    shortcuts_plus_warn = shortcuts_ansi + " " * pad_between + warn_ansi
    status_lines_2 = [
        "  \x1b[38;5;223mstub-model default\x1b[39m · \x1b[38;5;151m/workspace/demo-project-alpha/submodules/sample\x1b[39m ·",
        "  \x1b[38;5;224mSay hello for demo-alpha-turn.\x1b[39m",
    ]
    rule = "─" * width

    for shape in ("between_rules", "shaded_bg", "unshaded_0170"):
        for status_block in (status_lines_2[:1], status_lines_2):
            if shape == "between_rules":
                empty_lines = [rule, "\x1b[1m›\x1b[0m \x1b[2mAsk Codex to do anything\x1b[0m", rule, *status_block, shortcuts_plus_warn]
                draft_lines = [rule, f"\x1b[1m›\x1b[0m {draft}", rule, *status_block, right_warn_row]
                prompt_row = 1
                expected_top = 0
            elif shape == "shaded_bg":
                empty_lines = [
                    "\x1b[48;5;237m ",
                    "\x1b[1m\x1b[48;5;237m›\x1b[0m\x1b[48;5;237m \x1b[2mAsk Codex to do anything\x1b[0m\x1b[48;5;237m ",
                    "\x1b[0m\x1b[48;5;237m ",
                    "\x1b[49m" + status_block[0],
                    *status_block[1:],
                    shortcuts_plus_warn,
                ]
                draft_lines = [
                    "\x1b[48;5;237m ",
                    f"\x1b[1m\x1b[48;5;237m\x1b[38;5;45m›\x1b[0m\x1b[48;5;237m \x1b[38;5;0m{draft}   ",
                    "\x1b[0m\x1b[48;5;237m ",
                    "\x1b[49m" + status_block[0],
                    *status_block[1:],
                    right_warn_row,
                ]
                prompt_row = 1
                expected_top = 0
            else:
                empty_lines = [
                    " ",
                    "\x1b[1m›\x1b[0m \x1b[2mAsk Codex to do anything\x1b[0m",
                    " ",
                    *status_block,
                    shortcuts_plus_warn,
                ]
                draft_lines = [
                    " ",
                    f"\x1b[1m›\x1b[0m {draft}",
                    " ",
                    *status_block,
                    right_warn_row,
                ]
                prompt_row = 1
                expected_top = 1

            empty_screen = "\n".join(empty_lines)
            assert msgdeliver._input_state(empty_screen, "codex", cursor_column=2) is True, (width, shape, len(status_block))
            boundary_empty = termlib._codex_composer_boundary(empty_screen)
            assert boundary_empty is not None and boundary_empty[0] == expected_top, (width, shape, boundary_empty)

            draft_screen = "\n".join(draft_lines)
            assert msgdeliver._screen_draft(
                draft_screen, "codex", prompt_row, 2 + len(draft), width,
            ) == (draft, True), (width, shape, len(status_block))
            boundary_draft = termlib._codex_composer_boundary(draft_screen)
            assert boundary_draft is not None and boundary_draft[0] == expected_top, (width, shape, boundary_draft)


def test_codex_screen_draft_sgr_foreground_overlap_and_unstyled_second_paragraph(tmp_path):
    """Unified SGR + Codex footer rules:
    1) 38;5;N, 38;2;R;G;B, 58;5;N, 58;2;R;G;B and single-cell glyph bg never truncate multiline drafts;
    2) An unstyled second paragraph '  second · paragraph' below a blank line with cursor on row 0
       is NOT stripped as a status row (remains complete=False), while an SGR-colored status row is;
    3) tablink._positive_epoch uses hookshared._finite_or_none (rejecting strings/<=0/bool), while
       tablink._read_breadcrumb still converts string 'at': '20' to 20.0."""
    import json

    from backend import tablink

    draft = "abвг"
    col = 2 + len(draft)
    width = 160

    for prefix in ("\x1b[38;5;40m", "\x1b[38;2;40;45;100m", "\x1b[58;5;40m", "\x1b[58;2;40;45;100m", "\x1b[44m"):
        unshaded_multi = "\n".join([
            f"{prefix}›\x1b[0m {draft}",
            "  second line",
            " ",
            "  \x1b[38;5;223mstub-model default\x1b[39m · \x1b[38;5;151m/workspace/sample\x1b[39m",
        ])
        assert msgdeliver._screen_draft(unshaded_multi, "codex", 0, col, width) == (
            f"{draft}\nsecond line", False,
        ), repr(prefix)

    unstyled_second_paragraph = "\n".join([
        "› one",
        " ",
        "  second · paragraph",
    ])
    assert msgdeliver._screen_draft(unstyled_second_paragraph, "codex", 0, 5, width) == (
        "one\n\nsecond · paragraph", False,
    )

    unstyled_two_indented_paragraphs = "\n".join([
        "\x1b[1m›\x1b[0m one",
        " ",
        "  second · paragraph",
        "    indented paragraph",
    ])
    assert msgdeliver._screen_draft(unstyled_two_indented_paragraphs, "codex", 0, 5, width) == (
        "one\n\nsecond · paragraph\n  indented paragraph", False,
    )

    unstyled_paragraphs_above_real_footer = "\n".join([
        "\x1b[1m›\x1b[0m one",
        " ",
        "  second · paragraph",
        "    indented paragraph",
        " ",
        "  \x1b[38;5;223mstub-model · /workspace\x1b[0m",
    ])
    assert msgdeliver._screen_draft(unstyled_paragraphs_above_real_footer, "codex", 0, 5, width) == (
        "one\n\nsecond · paragraph\n  indented paragraph", False,
    )

    styled_status_and_styled_right_tail = "\n".join([
        "\x1b[1m›\x1b[0m one",
        " ",
        "  \x1b[38;5;223mstub-model default\x1b[39m · \x1b[38;5;151m/workspace/sample\x1b[39m",
        " " * 90 + "\x1b[2m98% context left\x1b[0m · \x1b[1mf2\x1b[0m details",
    ])
    assert msgdeliver._screen_draft(styled_status_and_styled_right_tail, "codex", 0, 5, width) == ("one", True)

    for partial_unstyled in (
        "\x1b[1m›\x1b[0m one\n \n  second · paragraph\n    \x1b[1mindented\x1b[0m paragraph",
        "\x1b[1m›\x1b[0m one\n \n  \x1b[38;5;223msecond · paragraph\x1b[0m\n    indented paragraph",
    ):
        assert msgdeliver._screen_draft(partial_unstyled, "codex", 0, 5, width) == (
            "one\n\nsecond · paragraph\n  indented paragraph", False,
        )

    styled_status_no_warnings = "\n".join([
        "› one",
        " ",
        "  \x1b[38;5;223mstub-model default\x1b[39m · \x1b[38;5;151m/workspace/sample\x1b[39m",
    ])
    assert msgdeliver._screen_draft(styled_status_no_warnings, "codex", 0, 5, width) == ("one", True)

    assert tablink._positive_epoch(12.5) == 12.5
    for bad in ("20", 0, 0.0, -1, True, False, None, float("nan"), float("inf")):
        assert tablink._positive_epoch(bad) is None, repr(bad)
    sess = tmp_path / ".sessions" / "alpha"
    sess.mkdir(parents=True)
    (sess / "str_ok.json").write_text(json.dumps({"agent_id": "cc-00000002", "at": "20", "pids": [21]}), encoding="utf-8")
    (sess / "str_zero.json").write_text(json.dumps({"agent_id": "cc-00000003", "at": "0", "pids": [31]}), encoding="utf-8")
    assert [(c["agent_id"], c["at"]) for c in tablink.process_breadcrumbs(tmp_path)] == [("cc-00000002", 20.0)]


def test_generative_codex_draft_paragraphs_indents_dots_blanks_cross_footers():
    """Generative lossless matrix: drafts with multiple paragraphs, 0/2/4-space indents,
    middle dots ' · ', blank lines, and plain unstyled footer-like words crossed with
    presence/absence of every Codex footer variant (none, 1-line styled status, 2-line
    wrapped styled status, status + warnings, status + shortcuts, status + styled right
    tail, with or without blank spacer before status) must NEVER return complete=True on
    a multi-line draft or lose any non-empty draft line."""
    width = 160
    draft_bodies: list[tuple[str, list[str]]] = [
        ("single", ["one"]),
        ("two_lines_plain", ["one", "two"]),
        ("blank_then_dotted", ["one", "", "second · paragraph"]),
        ("blank_dotted_and_indented", ["one", "", "second · paragraph", "  indented paragraph"]),
        ("deep_indents_and_dots", ["one · head", "  two · mid", "", "    three · tail"]),
        ("plain_pasted_warning_words", ["one", "", "    ⚠ 2 warnings · f2 to view"]),
        ("plain_pasted_shortcut_words", ["one", "", "? for shortcuts"]),
        ("double_blank_paragraphs", ["alpha", "", "", "beta · gamma", "  delta · epsilon"]),
    ]
    styled_status_1 = ["  \x1b[38;5;223mstub-model default\x1b[39m · \x1b[38;5;151m/workspace/sample\x1b[39m"]
    styled_status_2 = [
        "  \x1b[38;5;223mstub-model default\x1b[39m · \x1b[38;5;151m/workspace/demo-project-alpha\x1b[39m ·",
        "  \x1b[38;5;224mcontinued-segment\x1b[39m",
    ]
    warn_row = " " * 110 + "⚠ \x1b[38;5;179m1 warning\x1b[39m · \x1b[1mf2\x1b[0m to view"
    shortcuts_row = "  \x1b[1m←\x1b[0m for agents · \x1b[1m?\x1b[0m for shortcuts"
    right_tail_row = " " * 95 + "\x1b[2m98% context left\x1b[0m · \x1b[1mf2\x1b[0m details"

    footers: list[tuple[str, list[str]]] = [
        ("no_footer", []),
        ("spacer_status1", [" ", *styled_status_1]),
        ("spacer_status2", [" ", *styled_status_2]),
        ("spacer_status1_warn", [" ", *styled_status_1, warn_row]),
        ("spacer_status2_warn", [" ", *styled_status_2, warn_row]),
        ("spacer_status1_shortcuts", [" ", *styled_status_1, shortcuts_row]),
        ("spacer_status1_right_tail", [" ", *styled_status_1, right_tail_row]),
        ("no_spacer_status1_warn", [*styled_status_1, warn_row]),
        ("no_spacer_status1_shortcuts", [*styled_status_1, shortcuts_row]),
    ]

    cases_checked = 0
    for body_name, logical_lines in draft_bodies:
        rendered_draft = [
            f"\x1b[1m›\x1b[0m {logical_lines[0]}",
            *[f"  {ln}" if ln else " " for ln in logical_lines[1:]],
        ]
        expected_text = "\n".join(logical_lines)
        is_single = len(logical_lines) == 1
        cursor_col = 2 + len(logical_lines[0])
        for footer_name, footer_rows in footers:
            screen = "\n".join([*rendered_draft, *footer_rows])
            got = msgdeliver._screen_draft(screen, "codex", 0, cursor_col, width)
            assert got is not None, (body_name, footer_name)
            text_out, complete_out = got
            cases_checked += 1
            if is_single:
                if footer_name.startswith("no_spacer_"):
                    assert (text_out == expected_text) or (
                        complete_out is False and text_out.startswith(expected_text)
                    ), (body_name, footer_name, got)
                else:
                    # With nothing at all below it the field's height is not known: read, not moved.
                    assert (text_out, complete_out) == (expected_text, footer_name != "no_footer"), (body_name, footer_name, got)
            else:
                assert complete_out is False, (body_name, footer_name, got)
                if footer_name.startswith("no_spacer_"):
                    assert text_out.startswith(expected_text), (body_name, footer_name, got, expected_text)
                else:
                    assert text_out == expected_text, (body_name, footer_name, got, expected_text)
    assert cases_checked == len(draft_bodies) * len(footers)


def test_a_codex_field_of_many_rows_is_a_draft_even_when_its_first_row_shows_nothing():
    """After a resize Codex draws an empty first row as the glyph alone."""
    rule, glyph, *_, status, below = REAL_CODEX_SPACE
    for body in (["  second line"], ["", "  third line"], ["  second line", ""]):
        frame = "\n".join([rule, glyph, *body, rule, status, below])
        assert termlib._input_state(frame, "codex", cursor_column=2) is False, body
        got = msgdeliver._screen_draft(frame, "codex", 1, 2, 80)
        assert got == ("\n".join(["", *(line[2:] for line in body)]).rstrip("\n"), False)
    for rows in (
        [rule, glyph, rule, status, below],                                 # one row alone
        [rule, glyph, rule, status, rule],                                  # and another rule on the screen
        [rule, glyph, rule, "  a panel", rule, status, below],
        [rule, glyph, "  second line", "", status, below],                  # nothing closes the field
        [rule, glyph, "  second line", "  third line", rule],               # nothing is under it
        [rule, glyph, "  second line", rule, "   "],
        [rule, glyph, "  second line", rule, "\x1b[0m ", " "],
        [rule, "›foo", "  bar", rule, status, below],                       # no prompt of Codex
        [rule, "›\tfoo", "  bar", rule, status, below],
    ):
        assert termlib._input_state("\n".join(rows), "codex", cursor_column=2) is None, rows
    # Only spaces are free to the right of a rule: anything else is not this frame, and never an empty field.
    hint, keys = "\x1b[1m\x1b[39m›\x1b[0m \x1b[2mAsk Codex to do anything\x1b[0m", "  \x1b[1m?\x1b[0m for shortcuts"
    assert termlib._input_state("\n".join([rule + "  ", hint, rule, status, keys]), "codex", cursor_column=2) is True
    for tail in ("\xa0", "\t"):
        for upper, lower in ((rule + tail, rule), (rule, rule + tail)):
            assert termlib._input_state("\n".join([upper, hint, lower, status, keys]), "codex", cursor_column=2) is False
    # The nearest rule closes the field: what stands below it is not the draft's.
    panel = "\n".join([rule, glyph, "  second line", rule, "  a panel", rule, status, below])
    assert msgdeliver._screen_draft(panel, "codex", 1, 2, 80) == ("\nsecond line", False)


def test_a_hint_or_a_menu_of_codex_is_not_kept_as_a_draft():
    rule, _glyph, *_, status, below = REAL_CODEX_SPACE
    hint = "\x1b[1m\x1b[39m›\x1b[0m \x1b[2mAsk Codex to do anything\x1b[0m"
    for rows in ([rule, hint, rule, status, below], [rule, hint, rule, status]):
        assert msgdeliver._screen_draft("\n".join(rows), "codex", 1, 2, 80) is None
    menu = [rule, "› 1. Update now", "  2. Skip until next version", rule, status, below]
    for column in (0, 1):
        assert msgdeliver._screen_draft("\n".join(menu), "codex", 1, column, 80) is None
    # Dim text is the draft's when the cursor is past it, or when it is not all the field holds.
    dim = "\x1b[1m›\x1b[0m \x1b[2m[Pasted]\x1b[0m"
    assert msgdeliver._screen_draft("\n".join([rule, dim, rule, status, below]), "codex", 1, 10, 80) == ("[Pasted]", False)
    assert msgdeliver._screen_draft("\n".join([rule, dim, "  more", rule, status, below]), "codex", 1, 2, 80) == ("[Pasted]\nmore", False)
    typed = [rule, "\x1b[1m›\x1b[0m typed \x1b[2mdim\x1b[0m", rule, status, below]
    assert msgdeliver._screen_draft("\n".join(typed), "codex", 1, 11, 80) == ("typed dim", False)


# Codex 0.179 with one space typed: its hint is gone and the row ends at the glyph.
REAL_CODEX_SPACE = [
    '\x1b[38;5;244m────────────────────────────────────────────────────────────────────────────────',
    '\x1b[1m\x1b[39m›\x1b[0m',
    '\x1b[38;5;244m────────────────────────────────────────────────────────────────────────────────',
    '\x1b[39m  \x1b[38;5;223mstub-model default\x1b[39m · \x1b[38;5;151m/demo\x1b[39m',
    '                                                      ⚠ \x1b[38;5;179m2 warnings\x1b[39m · \x1b[1mf2\x1b[0m to view',
]
