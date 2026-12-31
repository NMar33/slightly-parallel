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
    monkeypatch.setattr(termlib, "_PANE_ERRORS", {})
    monkeypatch.setattr(termlib, "_PANE_PERMISSIONS", {})
    monkeypatch.setattr(termlib, "_PANE_PROMPT_IDLE", {})
    monkeypatch.setattr(termlib, "_PANES_UNSETTLED", set())
    monkeypatch.setattr(termlib, "_PANE_LAST_SEEN", {})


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


def test_noisy_pane_activity_bumps_do_not_evict_quiet_pane_and_keep_cache_bounded(tmp_path, monkeypatch):
    """A single noisy pane bumping activity >256 times must not evict quiet panes, and
    the per-pane screen index stays bounded alongside _STARTUP_ANSWERS."""
    monkeypatch.setattr(termlib.time, "time", lambda: 1000.0)

    rule = "─" * 20
    idle_screen = f"{rule}\n> \n{rule}\n? for shortcuts\n"
    fake = FakeTmux({"quiet": ("1:0", TRUST), "noisy": ("1:2", idle_screen)})
    monkeypatch.setattr(termlib, "tmux_read", fake.read)

    quiet_pane = ("quiet", "claude-code", "10", 1.0)
    assert termlib._startup_questions(tmp_path, [quiet_pane]) == {"quiet": "trust"}
    assert len(fake.calls) == 1

    # Bump noisy pane's activity more than _STARTUP_ANSWERS_MAX_ENTRIES times without touching quiet.
    for tick in range(termlib._STARTUP_ANSWERS_MAX_ENTRIES + 40):
        termlib._startup_questions(tmp_path, [("noisy", "antigravity", "20", float(10 + tick))])
    assert len(termlib._STARTUP_ANSWERS) <= 1 + termlib._PANE_KEYS_PER_SID
    assert len(termlib._PANE_LAST_SEEN) <= 2

    # Quiet pane is still cached: zero additional tmux reads.
    calls_before = len(fake.calls)
    assert termlib._startup_questions(tmp_path, [quiet_pane]) == {"quiet": "trust"}
    assert len(fake.calls) == calls_before

    # Distinct sids beyond _STARTUP_ANSWERS_MAX_ENTRIES evict oldest entries from both maps.
    many = termlib._STARTUP_ANSWERS_MAX_ENTRIES + 20
    fake_many = FakeTmux({f"s{i}": ("0:2", "❯ \n") for i in range(many)})
    monkeypatch.setattr(termlib, "tmux_read", fake_many.read)
    termlib._startup_questions(tmp_path, [(f"s{i}", "claude-code", "1", 1.0) for i in range(many)])
    assert len(termlib._STARTUP_ANSWERS) <= termlib._STARTUP_ANSWERS_MAX_ENTRIES
    assert len(termlib._PANE_LAST_SEEN) <= termlib._STARTUP_ANSWERS_MAX_ENTRIES


def test_evicting_latest_key_after_earlier_key_promotion_invalidates_fingerprint(tmp_path, monkeypatch):
    """If an earlier key k1 is promoted by a concurrent hit and k2 (keys[-1]) is later
    evicted by LRU, the remaining k1 must never be paired with k2's screen fingerprint."""
    monkeypatch.setattr(termlib, "_STARTUP_ANSWERS_MAX_ENTRIES", 4)
    monkeypatch.setattr(termlib.time, "time", lambda: 1000.0)

    rule = "─" * 20
    idle_screen = f"{rule}\n❯ \n{rule}\n"
    fake = FakeTmux({"a": ("1:0", TRUST), "b": ("1:2", idle_screen), "c": ("1:2", idle_screen), "d": ("1:2", idle_screen)})
    monkeypatch.setattr(termlib, "tmux_read", fake.read)

    # 1. Pane A at t1 has TRUST (k1).
    pane_a1 = ("a", "claude-code", "10", 1.0)
    assert termlib._startup_questions(tmp_path, [pane_a1]) == {"a": "trust"}
    # 2. Pane A redraws at t2 to idle_screen (k2).
    fake.screens["a"] = ("1:2", idle_screen)
    pane_a2 = ("a", "claude-code", "10", 2.0)
    assert termlib._startup_questions(tmp_path, [pane_a2]) == {"a": ""}
    # 3. Concurrent caller hits k1, promoting k1 ahead of k2 in LRU order.
    assert termlib._startup_questions(tmp_path, [pane_a1]) == {"a": "trust"}
    # 4. Three other panes fill the cache (max=4) and evict k2 before k1.
    termlib._startup_questions(tmp_path, [
        ("b", "claude-code", "11", 1.0),
        ("c", "claude-code", "12", 1.0),
        ("d", "claude-code", "13", 1.0),
    ])
    assert (tmp_path, *pane_a2) not in termlib._STARTUP_ANSWERS
    assert (tmp_path, *pane_a1) in termlib._STARTUP_ANSWERS
    # 5. Next probe of A at t3 still showing idle_screen MUST re-parse and return "", never stale "trust".
    pane_a3 = ("a", "claude-code", "10", 3.0)
    assert termlib._startup_questions(tmp_path, [pane_a3]) == {"a": ""}
    assert termlib._cached_pane_prompt_idle(tmp_path, pane_a3) is True


def test_unchanged_screen_skips_reparsing_on_activity_bump_and_unsettled_and_reparses_on_change(tmp_path, monkeypatch):
    """Identical (tool, row, column, screen) reuses parsed results without re-running
    screen parsers, while cursor/screen/tool changes or clearing any cache dict forces a re-parse."""
    rule = "─" * 20
    idle_screen = f"{rule}\n> \n{rule}\n? for shortcuts\n"
    fake = FakeTmux({"a": ("1:2", idle_screen)})
    monkeypatch.setattr(termlib, "tmux_read", fake.read)
    now = 1000.2
    monkeypatch.setattr(termlib.time, "time", lambda: now)

    parse_calls = 0
    real_probe_screen = termlib._probe_screen

    def spy_probe_screen(*args, **kwargs):
        nonlocal parse_calls
        parse_calls += 1
        return real_probe_screen(*args, **kwargs)

    monkeypatch.setattr(termlib, "_probe_screen", spy_probe_screen)

    # First read (unsettled): parsed ONCE (not 3x!).
    pane1 = ("a", "antigravity", "10", 1000.0)
    assert termlib._startup_questions(tmp_path, [pane1]) == {"a": ""}
    assert parse_calls == 1
    assert termlib._cached_pane_prompt_idle(tmp_path, pane1) is True

    # Still unsettled -> tmux re-reads, identical (tool, row, col, screen) -> 0 re-parses.
    now = 1000.4
    assert termlib._startup_questions(tmp_path, [pane1]) == {"a": ""}
    assert len(fake.calls) == 2 and parse_calls == 1

    # Activity bumps with identical screen -> tmux re-reads, 0 re-parses, BOTH keys stay readable.
    now = 1001.2
    pane2 = ("a", "antigravity", "10", 1001.0)
    assert termlib._startup_questions(tmp_path, [pane2]) == {"a": ""}
    assert len(fake.calls) == 3 and parse_calls == 1
    assert termlib._cached_pane_prompt_idle(tmp_path, pane2) is True
    assert termlib._cached_pane_prompt_idle(tmp_path, pane1) is True

    # Cursor column moves -> must re-parse (draft cursor column != 2).
    fake.screens["a"] = ("1:4", idle_screen)
    pane3 = ("a", "antigravity", "10", 1002.0)
    assert termlib._startup_questions(tmp_path, [pane3]) == {"a": ""}
    assert parse_calls == 2

    # Permission modal appears -> must re-parse and surface permission.
    fake.screens["a"] = ("1:0", PERMISSION)
    pane4 = ("a", "antigravity", "10", 1003.0)
    assert termlib._startup_questions(tmp_path, [pane4]) == {"a": ""}
    assert parse_calls == 3
    assert termlib._cached_pane_permission(tmp_path, pane4) is not None
    assert termlib._cached_pane_prompt_idle(tmp_path, pane4) is False

    # Tool changes with identical (row, col, screen) -> must re-parse.
    pane5 = ("a", "codex", "10", 1004.0)
    assert termlib._startup_questions(tmp_path, [pane5]) == {"a": ""}
    assert parse_calls == 4

    # Clearing ANY ONE of the four cache dicts must invalidate reuse and force re-parse.
    for attr in ("_STARTUP_ANSWERS", "_PANE_ERRORS", "_PANE_PERMISSIONS", "_PANE_PROMPT_IDLE"):
        getattr(termlib, attr).clear()
        before = parse_calls
        pane_next = ("a", "codex", "10", 1010.0 + before)
        termlib._startup_questions(tmp_path, [pane_next])
        assert parse_calls == before + 1, f"clearing {attr} must disable screen-fingerprint reuse"


def test_probe_screen_matches_separate_checks_including_wrapped_trust_and_fixtures(monkeypatch):
    """Single-pass _probe_screen must match separate checks identically across all composer
    fixtures, modals, errors, busy screens, invalid cursors, and wrapped_trust."""
    import json

    from backend.agentops.codex_forms import mcp_permission

    fixtures = Path(__file__).parent / "fixtures"
    cases: list[tuple[str, str, str, str]] = [
        ("claude-code", "1", "0", TRUST),
        ("antigravity", "1", "0", PERMISSION),
        ("antigravity", "0", "0", "Antigravity CLI\nesc to cancel\n"),
        ("antigravity", "1", "0", "⚠ Request failed (code 500)\n"),
        ("antigravity", "", "", TRUST),
        ("codex", "bad", "0", "❯ \n"),
        ("codex", "1", "bad", "Run tool?\n› 1. Yes\n  2. No\n"),
        ("codex", "-1", "0", "❯ \n"),
        ("codex", " 1", "0", "❯ \n"),
        ("codex", "²", "0", "❯ \n"),
        ("claude-code", "0", "0", ""),
    ]
    for name in ("claude_composers", "codex_composers", "opencode_composers"):
        for entry in json.loads((fixtures / f"{name}.json").read_text(encoding="utf-8")):
            row = str(int(entry.get("cursor_row") or 0))
            col = str(int(entry.get("cursor_column", entry.get("column", 2))))
            for tool in ("claude-code", "codex", "antigravity", "opencode"):
                cases.append((tool, row, col, entry["screen"]))

    for tool, row, col, screen in cases:
        valid = row.isdecimal() and col.isdecimal()
        exp_ans = termlib._active_startup_form(screen, tool, int(row), int(col)) if valid else ""
        exp_err, exp_perm, exp_idle = "", None, None
        if tool == "antigravity" and screen:
            exp_perm = termlib._antigravity_modal(screen)
            exp_err = "" if exp_perm else termlib._antigravity_error(screen)
        elif tool == "codex" and row.isdecimal():
            exp_perm = mcp_permission(screen, int(row), lambda line: termlib._text(termlib._cells(line)), termlib._MENU_OPTION_RE)
        if screen and valid:
            exp_idle = termlib.screen_prompt_idle(screen, tool, int(row), int(col))
        assert termlib._probe_screen(tool, row, col, screen) == (exp_ans, exp_err, exp_perm, exp_idle)

    # Guardrail: wrapped_trust is suppressed by startup_question(), so screen_prompt_idle must NOT
    # short-circuit to False on wrapped_trust when a draft composer is present and not busy.
    rule = "─" * 20
    draft_screen = f"{rule}\n❯ draft\n{rule}\n"
    monkeypatch.setattr(termlib, "_active_startup_form", lambda *_a, **_kw: "wrapped_trust")
    assert termlib.screen_prompt_idle(draft_screen, "claude-code", 1, 7) is True
    got = termlib._probe_screen("claude-code", "1", "7", draft_screen)
    assert got == ("wrapped_trust", "", None, True)
