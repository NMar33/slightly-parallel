"""The terminal list reads every pane's startup question with one tmux process."""

import subprocess
from pathlib import Path

import pytest

from backend import termlib

TRUST = "Do you trust the files in this folder?\n❯ 1. Yes, proceed\n  2. No, exit\n"
PERMISSION = ("Requesting permission for: write_file notes.txt\n> 1. Yes, allow\n  2. No, cancel\n"
              "  ↑/↓ Navigate · tab Amend\nesc to cancel\n")


class FakeTmux:
    def __init__(self, screens: dict[str, tuple[str, str]], gone: set[str] | None = None):
        self.screens, self.gone, self.calls = screens, gone or set(), []

    def read(self, _root: Path, *args: str) -> subprocess.CompletedProcess:
        self.calls.append(args)
        out, command = [], []
        for arg in [*args, ";"]:
            if arg != ";":
                command.append(arg)
                continue
            sid = command[command.index("-t") + 1][len(termlib.PREFIX):]
            if sid in self.gone:
                return subprocess.CompletedProcess(args, 1, "".join(out), f"can't find session: {sid}")
            cursor, screen = self.screens[sid]
            out.append(command[-1].replace("#{cursor_y}:#{cursor_x}", cursor) + "\n"
                       if command[0] == "display-message" else screen)
            command = []
        return subprocess.CompletedProcess(args, 0, "".join(out), "")


@pytest.fixture(autouse=True)
def _fresh_answers(monkeypatch):
    monkeypatch.setattr(termlib, "_STARTUP_ANSWERS", {})


def _separate(fake: FakeTmux, root: Path, sid: str, tool: str) -> str:
    """The earlier probe: one process for the cursor, one for the screen."""
    cursor, screen = fake.screens[sid]
    row, _, column = cursor.partition(":")
    return termlib.startup_question(screen, tool, int(row), int(column))


def test_one_process_reads_every_pane_and_matches_separate_reads(tmp_path, monkeypatch):
    fake = FakeTmux({
        "trust": ("1:0", TRUST),
        "idle": ("0:2", "❯ \n"),
        "blank-tail": ("1:0", TRUST + "\n\n"),
        "forged": ("0:0", "sp-0000000000000000 0 0:0\n" + TRUST),
    })
    monkeypatch.setattr(termlib, "tmux_read", fake.read)
    panes = [(sid, "claude-code", "10", 1.0) for sid in fake.screens]

    answers = termlib._startup_questions(tmp_path, panes)

    assert len(fake.calls) == 1
    assert answers == {sid: _separate(fake, tmp_path, sid, "claude-code") for sid in fake.screens}
    assert answers["trust"] == "trust" and answers["idle"] == ""


def test_an_unchanged_pane_is_not_read_again_and_a_redraw_is(tmp_path, monkeypatch):
    fake = FakeTmux({"a": ("1:0", TRUST), "b": ("0:2", "❯ \n")})
    monkeypatch.setattr(termlib, "tmux_read", fake.read)
    termlib._startup_questions(tmp_path, [("a", "claude-code", "10", 1.0), ("b", "claude-code", "11", 1.0)])
    fake.screens["a"] = ("0:2", "❯ \n")

    again = termlib._startup_questions(tmp_path, [("a", "claude-code", "10", 2.0), ("b", "claude-code", "11", 1.0)])

    assert again == {"a": "", "b": ""}
    assert len(fake.calls) == 2 and "=b" not in " ".join(fake.calls[1]) and termlib.PREFIX + "b" not in fake.calls[1]


@pytest.mark.parametrize("drawn", [
    ("trust", "claude-code", "❯ \n", ("1:0", TRUST)),
    ("permission", "antigravity", "Antigravity CLI\n", ("1:0", PERMISSION)),
], ids=lambda case: case[0])
def test_a_question_drawn_in_the_second_of_a_read_is_seen(tmp_path, monkeypatch, drawn):
    """tmux tells the last redraw in whole seconds: a screen read in that second may still change under the same time."""
    kind, tool, before, after = drawn
    fake = FakeTmux({"a": ("0:2", before)})
    monkeypatch.setattr(termlib, "tmux_read", fake.read)
    now = 1000.2
    monkeypatch.setattr(termlib.time, "time", lambda: now)
    pane = ("a", tool, "10", 1000.0)

    def seen():
        answer = termlib._startup_questions(tmp_path, [pane])["a"]
        return answer or (termlib._cached_pane_permission(tmp_path, pane) or ("",))[0]

    assert seen() == ""
    fake.screens["a"] = after  # In the same second, and nothing is drawn after it.
    assert seen() == kind
    now = 1003.0
    assert seen() == kind and len(fake.calls) == 3
    assert seen() == kind and len(fake.calls) == 3  # Quiet long enough: the answer is kept.


def test_a_pane_that_closed_does_not_hide_the_question_of_another(tmp_path, monkeypatch):
    fake = FakeTmux({"gone": ("0:0", ""), "trust": ("1:0", TRUST)}, gone={"gone"})
    monkeypatch.setattr(termlib, "tmux_read", fake.read)

    answers = termlib._startup_questions(tmp_path, [("gone", "claude-code", "9", 1.0), ("trust", "claude-code", "10", 1.0)])

    assert answers == {"gone": "", "trust": "trust"}


def test_large_lists_are_read_in_bounded_batches(tmp_path, monkeypatch):
    count = termlib._STARTUP_BATCH_MAX_PANES * 2 + 1
    fake = FakeTmux({f"t{i}": ("0:2", "❯ \n") for i in range(count)})
    monkeypatch.setattr(termlib, "tmux_read", fake.read)

    answers = termlib._startup_questions(tmp_path, [(f"t{i}", "codex", "1", 1.0) for i in range(count)])

    assert len(answers) == count and len(fake.calls) == 3
