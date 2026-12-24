"""A row of a captured screen is parsed once however many questions are asked of it."""

import json
from pathlib import Path

import pytest

from backend import msgdeliver, termlib

FIXTURES = Path(__file__).parent / "fixtures"
TOOLS = ("claude-code", "codex", "antigravity", "opencode")


def _recorded() -> list[tuple[str, int, int]]:
    """Real screens of the tools, each with its cursor."""
    out = []
    for name in ("claude_composers", "codex_composers", "opencode_composers"):
        for entry in json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8")):
            out.append((entry["screen"], int(entry.get("cursor_row") or 0), int(entry.get("cursor_column", entry.get("column", 2)))))
    rule = "─" * 40
    out.append((f"{rule}\n> \n{rule}\n? for shortcuts", 1, 2))
    return out


def _answers(screen: str, row: int, column: int) -> list:
    """What one look at the tabs asks of a screen, and what a delivery asks after it."""
    return [termlib._antigravity_modal(screen), termlib._antigravity_error(screen), *(
        ask for tool in TOOLS for ask in (
            termlib.screen_busy(screen, tool), termlib.startup_question(screen, tool, row, column),
            termlib.screen_prompt_idle(screen, tool, row, column),
            termlib.input_empty(screen, tool, cursor_row=row, cursor_column=column),
            msgdeliver._screen_draft(screen, tool, row, column, 160))
    )]


@pytest.fixture(autouse=True)
def forgotten():
    termlib._styled_cells.cache_clear()
    termlib._cells.cache_clear()


def test_each_row_is_parsed_once_and_the_answers_are_those_of_a_fresh_parse(monkeypatch):
    screens = _recorded()
    with monkeypatch.context() as fresh:
        fresh.setattr(termlib, "_styled_cells", termlib._styled_cells.__wrapped__)
        fresh.setattr(termlib, "_cells", termlib._cells.__wrapped__)
        fresh.setattr(msgdeliver, "_styled_cells", termlib._styled_cells)
        fresh.setattr(msgdeliver, "_cells", termlib._cells)
        expected = [_answers(*screen) for screen in screens]
    parsed: list[str] = []
    real = termlib._styled_rows
    monkeypatch.setattr(termlib, "_styled_rows", lambda text: parsed.append(text) or real(text))

    assert [_answers(*screen) for screen in screens] == expected
    assert [_answers(*screen) for screen in screens] == expected
    rows = [text for text in parsed if "\n" not in text]
    assert len(rows) == len(set(rows)) > 50


def test_nobody_can_change_a_row_the_next_question_reads():
    assert isinstance(termlib._styled_cells("abc"), tuple) and isinstance(termlib._cells("abc"), tuple)
    assert termlib._cells("abc") is termlib._cells("abc")


def test_the_same_row_in_a_narrower_window_is_judged_by_that_width():
    """A row's parse holds no width: the window's width is asked for each time."""
    rule = "─" * 6
    screen = f"{rule}\n> abcd\n{rule}\n? for shortcuts"
    assert msgdeliver._screen_draft(screen, "antigravity", 1, 6, 40) == ("abcd", True)
    assert msgdeliver._screen_draft(screen, "antigravity", 1, 6, 7) == ("abcd", False)
    assert msgdeliver._screen_draft(screen, "antigravity", 1, 6, 40) == ("abcd", True)


def test_only_so_many_rows_are_kept():
    for n in range(termlib._PARSED_ROWS_KEPT + 50):
        termlib._cells(f"row {n}")
    assert termlib._cells.cache_info().currsize == termlib._styled_cells.cache_info().currsize == termlib._PARSED_ROWS_KEPT
