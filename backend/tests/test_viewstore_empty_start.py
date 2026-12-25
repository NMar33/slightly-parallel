"""The tables with no file behind them are made in one batch; the store they
give is the one the table-by-table way gives.

A new data folder has about 60 such tables, and each cost its own view, table
and drop. A file that exists, even empty or damaged, still takes that way,
with its errors. ``OneByOne`` is the slow way, kept here for the comparison.
"""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path
from typing import Any, Iterable

import duckdb
import pytest

from backend.db import FIXTURES, ViewStore
from backend.entities import ENTITIES, LEDGERS

TASKS, DECISIONS = ENTITIES["task"], ENTITIES["decision"]
LEDGER_VIEW, LEDGER_CSV, LEDGER_COLUMNS = LEDGERS[0]
NO_FILE_TABLES = {ent.view for ent in ENTITIES.values()} | {view for view, _, _ in LEDGERS} | {"scans"}
# The tables of the files these tests write, by hand or in _write_later_files.
WRITTEN = sorted([TASKS.view, DECISIONS.view, LEDGER_VIEW, "scans"])
# Whole seconds far apart, set by hand: the same on any file system and clock.
OLD_FILES, FIRST_BUILD, LATER_FILES = 1_600_000_000, 1_700_000_000, 1_750_000_000


class OneByOne(ViewStore):
    """Every table through ``_stage``, as if each had a file behind it."""

    @staticmethod
    def _no_file(sig: tuple) -> bool:
        return False


def _everything(store: ViewStore) -> dict[str, Any]:
    """All that the store publishes: the catalogue, the rows, the metadata."""
    relations = store.query("SELECT table_name, table_type FROM information_schema.tables ORDER BY table_name")
    columns = store.query("SELECT table_name, column_name, ordinal_position, data_type, is_nullable, column_default"
                          " FROM information_schema.columns ORDER BY table_name, ordinal_position")
    return {
        "relations": relations, "columns": columns,
        "rows": {r["table_name"]: store.query(f'SELECT * FROM "{r["table_name"]}"') for r in relations},
        "stamps": store.stamps, "view_mtime": store.view_mtime, "load_errors": store.load_errors,
        "projects": store.projects, "agents": store.agents(), "signatures": store._sigs,
        "table errors": store._view_errors,
    }


def _assert_equal(fast: ViewStore, slow: ViewStore) -> dict[str, Any]:
    got, want = _everything(fast), _everything(slow)
    for part, value in want.items():
        assert got[part] == value, part
    return got


def _staged(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The names ``_stage`` is called with from here on, the slow store's left out."""
    names: list[str] = []
    stage = ViewStore._stage

    def record(self, con, name, *rest):
        if not isinstance(self, OneByOne):
            names.append(name)
        return stage(self, con, name, *rest)

    monkeypatch.setattr(ViewStore, "_stage", record)
    return names


def _batched(monkeypatch: pytest.MonkeyPatch) -> tuple[list[str], list[str]]:
    """The names made in a batch from here on: the fast store's, and the slow
    store's, which must stay empty."""
    batch = ViewStore._stage_batch

    def recorded(store: type[ViewStore]) -> list[str]:
        names: list[str] = []

        def record(con, selects):
            names.extend(selects)
            return batch(con, selects)

        monkeypatch.setattr(store, "_stage_batch", staticmethod(record))
        return names

    return recorded(ViewStore), recorded(OneByOne)


def _set_times(paths: Iterable[Path], at: int) -> None:
    for path in paths:
        os.utime(path, (at, at))


def _write_later_files(root: Path) -> None:
    """One file of each kind, dated LATER_FILES: an entity's, a new
    project's, a ledger, the scans."""
    (root / TASKS.csv).write_text("id,title,status,project\ntk_00000001,Paint the fence,todo,garden\n", encoding="utf-8")
    project = root / "projects" / "garden"
    project.mkdir(parents=True)
    (project / "decisions.csv").write_text("id,decision_text\nde_00000001,Green paint\n", encoding="utf-8")
    (root / LEDGER_CSV).write_text(f"{LEDGER_COLUMNS[0]}\nfirst\n", encoding="utf-8")
    (root / "scans.csv").write_text(
        "id,created_date,created_time,project,agent_id,l1,files_n,lines_add,lines_del,decisions_n,scope,md_ref\n"
        "sc_00000001,2611-01,10:00,garden,cc-00000001,Fence,2,10,3,1,all,\n", encoding="utf-8")
    _set_times([root / TASKS.csv, project / "decisions.csv", root / LEDGER_CSV, root / "scans.csv"], LATER_FILES)


@pytest.mark.parametrize("filled", [False, True], ids=["empty folder", "folder with records"])
def test_the_batch_publishes_what_the_table_by_table_way_does(tmp_path: Path, monkeypatch, filled: bool) -> None:
    root = tmp_path / "data"
    if filled:
        shutil.copytree(FIXTURES, root)
    else:
        root.mkdir()
    _set_times((path for path in root.rglob("*") if path.is_file()), OLD_FILES)
    # An empty folder's version is the time of the build: one for both stores.
    monkeypatch.setattr(time, "time", lambda: float(FIRST_BUILD))
    fast, slow = ViewStore(root), OneByOne(root)
    first = _assert_equal(fast, slow)
    assert {r["table_name"] for r in first["relations"]} >= NO_FILE_TABLES | {"scans_mutual", "time_blocks"}
    assert bool(first["rows"][TASKS.view]) is filled
    assert first["view_mtime"] == (OLD_FILES if filled else FIRST_BUILD)

    _write_later_files(root)
    fast.rebuild()
    slow.rebuild()
    later = _assert_equal(fast, slow)
    assert [r["title"] for r in later["rows"][TASKS.view]] == ["Paint the fence"]
    assert later["view_mtime"] == later["stamps"]["tasks"] == LATER_FILES
    assert first["stamps"]["tasks"] < LATER_FILES
    assert "Green paint" in [r["decision_text"] for r in later["rows"][DECISIONS.view]]

    # The files go, the last project's decisions too: their tables are empty
    # again, and made in the batch.
    gone = [root / TASKS.csv, root / LEDGER_CSV, root / "scans.csv",
            *root.glob(DECISIONS.csv), *root.glob("projects/*/decisions.csv")]
    for path in gone:
        path.unlink()
    staged, (batched, slow_batched) = _staged(monkeypatch), _batched(monkeypatch)
    fast.rebuild()
    slow.rebuild()
    last = _assert_equal(fast, slow)
    for view in WRITTEN:
        assert last["rows"][view] == [], view
    assert staged == []
    assert sorted(batched) == WRITTEN
    assert slow_batched == []


def test_an_empty_or_damaged_file_keeps_its_own_way_and_its_errors(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / TASKS.csv).write_bytes(b"")
    (tmp_path / LEDGER_CSV).write_bytes(b"")
    (tmp_path / "scans.csv").write_bytes(b"")
    (tmp_path / DECISIONS.csv).write_bytes(b"\xff\xfe\x00id,decision_text\n")
    slow = OneByOne(tmp_path)
    staged = _staged(monkeypatch)
    fast = ViewStore(tmp_path)
    assert sorted(staged) == WRITTEN
    errors = _assert_equal(fast, slow)["load_errors"]
    assert {"file": str(tmp_path / DECISIONS.csv), "stage": "header", "error": "no readable header row"} in errors
    assert {Path(e["file"]).name for e in errors} == {DECISIONS.csv, "scans.csv"}

    # The files go: their tables join the batch and their errors go with them.
    staged.clear()
    batched, slow_batched = _batched(monkeypatch)
    for name in (TASKS.csv, LEDGER_CSV, "scans.csv", DECISIONS.csv):
        (tmp_path / name).unlink()
    fast.rebuild()
    slow.rebuild()
    after = _assert_equal(fast, slow)
    assert staged == []
    assert sorted(batched) == WRITTEN
    assert slow_batched == []
    assert after["load_errors"] == []
    assert not any(after["table errors"].values())


def test_a_file_that_appears_later_is_read_by_the_next_rebuild(tmp_path: Path, monkeypatch) -> None:
    marks = tmp_path / "marks.csv"   # behind no table: it dates the first build
    marks.write_text("id\n", encoding="utf-8")
    _set_times([marks], OLD_FILES)
    store = ViewStore(tmp_path)
    assert store.view_mtime == OLD_FILES
    before = store.stamps
    staged = _staged(monkeypatch)
    _write_later_files(tmp_path)
    store.rebuild()
    assert store.view_mtime == LATER_FILES
    assert sorted(staged) == WRITTEN
    assert store.query(f"SELECT title FROM {TASKS.view}") == [{"title": "Paint the fence"}]
    assert store.query(f"SELECT project, decision_text FROM {DECISIONS.view}") == [
        {"project": "garden", "decision_text": "Green paint"}]
    assert store.query(f"SELECT {LEDGER_COLUMNS[0]} AS first FROM {LEDGER_VIEW}") == [{"first": "first"}]
    assert store.query("SELECT files_n FROM scans_mutual") == [{"files_n": 2}]
    assert store.stamps["tasks"] > before["tasks"]


def test_an_empty_folder_takes_one_batch_not_a_cycle_per_table(tmp_path: Path, monkeypatch) -> None:
    """Statements are counted while the tables are staged, not timed."""
    batches: list[list[str]] = []
    calls: list[str] = []
    counting = False
    execute, batch, build = duckdb.DuckDBPyConnection.execute, ViewStore._stage_batch, ViewStore._build_views

    def count_execute(con, sql, *rest):
        if counting:
            calls.append(sql)
        return execute(con, sql, *rest)

    def count_batch(con, selects):
        batches.append(sorted(selects))
        return batch(con, selects)

    def count_build(self, con):
        nonlocal counting
        counting = True
        try:
            return build(self, con)
        finally:
            counting = False

    monkeypatch.setattr(duckdb.DuckDBPyConnection, "execute", count_execute)
    monkeypatch.setattr(ViewStore, "_stage_batch", staticmethod(count_batch))
    monkeypatch.setattr(ViewStore, "_build_views", count_build)
    staged = _staged(monkeypatch)
    ViewStore(tmp_path)
    assert staged == []
    assert batches == [sorted(NO_FILE_TABLES)]
    # The batch is three calls; each table derived from the chats is one.
    assert len(calls) == 3 + len(ViewStore._DERIVED_TABLES)


def test_a_batch_that_fails_with_its_transaction_reports_the_real_cause(tmp_path: Path, monkeypatch) -> None:
    """A failed COMMIT ends the transaction: the ROLLBACK after it fails too,
    and must not take the place of the error that is recorded."""
    store = ViewStore(tmp_path, build=False)
    execute = duckdb.DuckDBPyConnection.execute
    failed: list[str] = []

    def fail_the_first_commit(con, sql, *rest):
        if sql == "COMMIT" and not failed:
            failed.append(sql)
            execute(con, "ROLLBACK")
            raise duckdb.IOException("the disk went away")
        return execute(con, sql, *rest)

    monkeypatch.setattr(duckdb.DuckDBPyConnection, "execute", fail_the_first_commit)
    store.rebuild()
    assert failed
    assert [(e["stage"], e["error"]) for e in store.load_errors] == [("rebuild", "IOException: the disk went away")]
    store.rebuild()   # and the next build is whole
    assert store.load_errors == []
    assert store.query(f"SELECT * FROM {TASKS.view}") == []
