"""Opening a terminal counts the live ones without reading what each one runs."""

import itertools
import json
from pathlib import Path

import pytest

from backend import termlib


def _registry(root: Path, rows: list[dict]) -> None:
    path = termlib.registry_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"sessions": rows}), encoding="utf-8")


@pytest.fixture(autouse=True)
def _no_process_reads(monkeypatch):
    monkeypatch.setattr(termlib, "tmux_path", lambda: "/synthetic/tmux")
    monkeypatch.setattr(termlib, "agent_links", lambda *a, **k: {})
    monkeypatch.setattr(termlib, "_parent_pids", lambda: None)
    monkeypatch.setattr(termlib, "_codex_tui_agent", lambda *a, **k: "")
    monkeypatch.setattr(termlib, "_startup_questions", lambda _root, panes: {pane[0]: "" for pane in panes})


def test_live_ids_are_the_listing_rows_that_are_not_ended_or_asleep(tmp_path, monkeypatch):
    rows, panes, plain, pending = [], {}, {}, set()
    cases = itertools.product(("tmux", "plain"), (False, True), ("absent", "alive", "dead"), (False, True),
                              ("sh", "claude", ""))
    for number, (backend, asleep, held, opening, program) in enumerate(cases):
        sid = f"t{number:08x}"
        rows.append({"id": sid, "backend": backend, "created": str(number), **({"asleep": True} if asleep else {})})
        status = {"fg": program, "activity": 0.0, "pid": "100"}
        if backend == "tmux" and held != "absent":
            panes[sid] = {**status, "dead": held == "dead"}
        if backend == "plain" and held != "absent":
            plain[sid] = status
        if opening:
            pending.add(sid)
    _registry(tmp_path, rows)
    monkeypatch.setattr(termlib, "tmux_panes", lambda _root: panes)

    seen = set()
    for sample in (lambda: (plain, pending), plain, None):
        listed = termlib.listing(tmp_path, sample)
        expected = {row["id"] for row in listed if row["state"] not in ("ended", "asleep")}
        assert termlib.live_ids(tmp_path, sample) == expected
        assert expected and expected != {row["id"] for row in rows}
        seen |= {row["state"] for row in listed}
    assert seen == {"shell", "waiting", "ended", "asleep", "unknown"}


def test_live_ids_drop_a_plain_row_whose_failed_start_removed_it(tmp_path, monkeypatch):
    _registry(tmp_path, [{"id": "t00000001", "backend": "plain"}, {"id": "t00000002", "backend": "plain"}])

    def sample():
        # The start of t00000002 failed between the registry read and this snapshot.
        _registry(tmp_path, [{"id": "t00000001", "backend": "plain"}])
        return {"t00000001": {"fg": "sh", "activity": 0.0, "pid": 5}}, set()

    assert termlib.live_ids(tmp_path, sample) == {"t00000001"}


def test_an_empty_registry_asks_tmux_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(termlib, "tmux_panes", lambda _root: pytest.fail("tmux was asked"))
    assert termlib.live_ids(tmp_path) == set() and termlib.listing(tmp_path) == []
