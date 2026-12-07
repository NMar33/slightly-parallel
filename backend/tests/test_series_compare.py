"""The series' comparer (scripts/perf/series_compare.py, tk_f6cf2e16): a
catalogue that missed a change differs from a cold build of the same files,
two builds of the same files do not, and a cluster's label is not compared."""

from pathlib import Path

import duckdb
import pytest

from backend.db import ViewStore
from tests.conftest import make_chat

PERF = Path(__file__).resolve().parents[2] / "scripts" / "perf"


@pytest.fixture
def sc(monkeypatch):
    monkeypatch.syspath_prepend(str(PERF))
    import series_compare
    return series_compare


def _turns(n: int, word: str = "question"):
    return [(f"2026-11-0{1 + i % 6}T{9 + i:02d}:00:00", f"#important the {word} {i}", f"answer {i}") for i in range(n)]


def _built(root: Path) -> ViewStore:
    store = ViewStore(root)
    store.rebuild()
    return store


def test_two_builds_of_the_same_files_are_equal(sc, data_root: Path) -> None:
    make_chat(data_root, "ALPHA", "cc-00000001", _turns(4))
    make_chat(data_root, "BETA", "cc-00000002", _turns(3, "other"))
    a, b = sc.store_digest(_built(data_root)), sc.store_digest(_built(data_root))
    assert a and sc.diff(a, b) == []
    assert a["sessions"]["rows"] > 0


def test_a_catalogue_that_missed_a_change_differs(sc, data_root: Path) -> None:
    make_chat(data_root, "ALPHA", "cc-00000001", _turns(4))
    live = _built(data_root)
    make_chat(data_root, "ALPHA", "cc-00000001", _turns(6))  # written, never built
    found = sc.diff(sc.store_digest(live), sc.store_digest(_built(data_root)))
    tables = {d["table"] for d in found}
    assert "sessions" in tables and "important_tags" in tables
    marks = next(d for d in found if d["table"] == "important_tags")
    assert marks["rows_live"] == 4 and marks["rows_cold"] == 6 and marks["only_cold"] == 2


def test_cluster_labels_are_compared_as_a_partition(sc) -> None:
    rows = [{"print": "p1", "cluster": "c7"}, {"print": "p2", "cluster": "c7"}, {"print": "p3", "cluster": "c9"}]
    renamed = [{"print": "p1", "cluster": "x"}, {"print": "p2", "cluster": "x"}, {"print": "p3", "cluster": "y"}]
    regrouped = [{"print": "p1", "cluster": "x"}, {"print": "p2", "cluster": "y"}, {"print": "p3", "cluster": "y"}]
    same = sc.digest_rows("turn_prints", rows)["sha"]
    assert sc.digest_rows("turn_prints", renamed)["sha"] == same
    assert sc.digest_rows("turn_prints", regrouped)["sha"] != same
    # Elsewhere a column named cluster is data like any other.
    assert sc.digest_rows("sessions", renamed)["sha"] != sc.digest_rows("sessions", rows)["sha"]


def test_row_order_does_not_count_but_a_duplicate_does(sc) -> None:
    rows = [{"a": 1}, {"a": 2}]
    assert sc.digest_rows("t", rows)["sha"] == sc.digest_rows("t", rows[::-1])["sha"]
    assert sc.diff({"t": sc.digest_rows("t", rows + [{"a": 2}])}, {"t": sc.digest_rows("t", rows)}) == [
        {"table": "t", "rows_live": 3, "rows_cold": 2, "only_live": 1, "only_cold": 0}]


def test_the_read_out_waits_for_a_quiet_store_and_answers_its_digest(sc, data_root: Path, monkeypatch) -> None:
    import series_app
    monkeypatch.setattr(series_app, "QUIET_S", 0.2)
    make_chat(data_root, "ALPHA", "cc-00000001", _turns(2))
    store = _built(data_root)
    answer = series_app._catalogue(store, {"settle": ["5"]})
    assert answer["settled"] is True
    assert sc.diff(answer["tables"], sc.store_digest(store)) == []
    store.note_watch_event(None)  # a change noted and never built: not quiet
    assert series_app._catalogue(store, {"settle": ["0.5"]})["settled"] is False


def test_a_mismatch_is_kept_as_parquet(sc, data_root: Path, tmp_path: Path) -> None:
    make_chat(data_root, "ALPHA", "cc-00000001", _turns(3))
    store = _built(data_root)
    sc.export_parquet(store.query, ["sessions", "important_tags"], tmp_path / "live")
    got = duckdb.connect().execute(f"SELECT count(*) FROM '{tmp_path / 'live' / 'important_tags.parquet'}'").fetchone()
    assert got is not None and got[0] == 3
    assert (tmp_path / "live" / "sessions.parquet").stat().st_size > 0


def test_each_acknowledged_write_is_asked_for_by_itself(sc, data_root: Path) -> None:
    """A write lost inside a broken file reads the same live and cold: the
    invariant cannot see it, the per-write check does."""
    make_chat(data_root, "ALPHA", "cc-00000001", [("2026-11-01T09:00:00", "[series-s000001] hello", "hi")])
    (data_root / "tasks.csv").write_text("id,project,title,status\ntk_00000001,ALPHA,Kept,todo\ntk_0000", encoding="utf-8")
    store = _built(data_root)
    writes = [
        {"project": "ALPHA", "agent": "cc-00000001", "marker": "[series-s000001]"},
        {"project": "ALPHA", "agent": "cc-00000001", "marker": "[series-s000002]"},  # never written
        {"kind": "task", "id": "tk_00000001"},
        {"kind": "task", "id": "tk_00000002"},  # appended onto the torn line, say: not in the table
    ]
    assert sc.missing_writes(store, data_root, writes) == [
        {"kind": "turn", "agent": "cc-00000001", "marker": "[series-s000002]"},
        {"kind": "task", "id": "tk_00000002"},
    ]


def test_acked_turns_leave_out_the_loads_other_writes(sc, tmp_path: Path) -> None:
    """The load puts message and note rows in the same list as turns; the
    «nothing lost» check reads turns only (it raised KeyError on them)."""
    import series_ctx

    ctx = series_ctx.Ctx(tmp_path, tmp_path / "data", series_ctx.Server(tmp_path, tmp_path / "data", 1))
    ctx.acked_turns += [{"project": "ALPHA", "agent": "cc-00000001", "sha": "s", "marker": "[series-s000001]"},
                        {"kind": "message", "id": "msg_00000001", "seq": 7}]
    ctx.ack("task", "tk_00000001")
    assert [m for _, _, m in ctx.acked()] == ["[series-s000001]"]
    assert [w.get("kind") or "turn" for w in ctx.writes()] == ["turn", "message", "task"]
