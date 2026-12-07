"""A ledger whose last record a crash cut short (tk_7b2c6c3a).

The series' first run found it: the server killed mid-append left
«tk_70845411,,,alpha-l» at the end of tasks.csv. The create repeated with
the same payload mints the same id, the cut row read as that task, nothing
was written, and the task never showed (500 «saved, but the list does not
show it yet») however often it was repeated.

Every write that goes through csvio now first moves such a record to
«<file>.torn» and cuts the ledger back to the line before it. What was
acknowledged before stays byte for byte; a full row saved by hand without a
final line break is not touched.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from backend import csvio
from backend.db import ViewStore
from backend.server import FIXTURES
from backend.tasklib import create_task

COLUMNS = ["id", "title", "note"]
HEAD = b"id,title,note\n"
KEPT = b"tk_00000001,first,a\ntk_00000002,second,\"two\nlines\"\n"


def _ledger(tmp_path: Path, tail: bytes) -> Path:
    path = tmp_path / "things.csv"
    path.write_bytes(HEAD + KEPT + tail)
    return path


TORN = {
    "short row with its id": b"tk_00000003,thi",
    "id only": b"tk_00000003",
    "a closed quote, short": b"tk_00000003,\"thi\"",
}

WRITES = {
    "append_row": lambda p: csvio.append_row(p, COLUMNS, {"id": "tk_00000003", "title": "third", "note": "c"}),
    "append_if_absent": lambda p: csvio.append_if_absent(p, COLUMNS, {"id": "tk_00000003", "title": "third", "note": "c"}),
    "append_checked": lambda p: csvio.append_checked(p, COLUMNS, {"id": "tk_00000003", "title": "third", "note": "c"},
                                                     lambda rows: None),
    "append_rows_raw": lambda p: csvio.append_rows_raw(p, COLUMNS, [["tk_00000003", "third", "c"]]),
    "rewrite_rows": lambda p: csvio.rewrite_rows(
        p, COLUMNS, lambda rows: rows.append({"id": "tk_00000003", "title": "third", "note": "c"}) or True),
}


def _prepared(p: Path) -> None:
    with csvio.acquire_flock(csvio.lock_path(p), mode="a"):
        csvio.prepare_append(p, COLUMNS)({"id": "tk_00000003", "title": "third", "note": "c"})


WRITES["prepare_append"] = _prepared


@pytest.mark.parametrize("write", WRITES)
@pytest.mark.parametrize("torn", TORN)
def test_every_write_moves_a_cut_last_record_aside_and_keeps_every_earlier_one(tmp_path, write, torn):
    path = _ledger(tmp_path, TORN[torn])
    WRITES[write](path)
    data = path.read_bytes()
    # Every earlier record, byte for byte; the cut one is not in the ledger.
    assert data.startswith(HEAD + KEPT)
    rows = csvio.read_rows(path)
    assert [r["id"] for r in rows] == ["tk_00000001", "tk_00000002", "tk_00000003"]
    assert rows[-1]["title"] == "third"
    # The fragment, whole, beside it.
    assert csvio.torn_path(path).read_bytes() == TORN[torn] + b"\n"


def test_a_full_last_row_saved_without_a_line_break_is_left_alone(tmp_path):
    path = _ledger(tmp_path, b"tk_00000003,third,c")
    csvio.append_row(path, COLUMNS, {"id": "tk_00000004", "title": "fourth", "note": "d"})
    assert [r["id"] for r in csvio.read_rows(path)] == ["tk_00000001", "tk_00000002", "tk_00000003", "tk_00000004"]
    assert not csvio.torn_path(path).exists()


def test_a_second_cut_is_added_to_the_same_torn_file(tmp_path):
    path = _ledger(tmp_path, b"tk_00000003,thi")
    csvio.append_row(path, COLUMNS, {"id": "tk_00000004", "title": "fourth", "note": "d"})
    with open(path, "ab") as fh:
        fh.write(b"tk_00000005,fif")
    csvio.append_row(path, COLUMNS, {"id": "tk_00000006", "title": "sixth", "note": "f"})
    assert csvio.torn_path(path).read_bytes() == b"tk_00000003,thi\ntk_00000005,fif\n"
    assert [r["id"] for r in csvio.read_rows(path)][-2:] == ["tk_00000004", "tk_00000006"]


def test_an_intact_ledger_is_not_touched(tmp_path):
    path = _ledger(tmp_path, b"")
    before = path.read_bytes()
    csvio.rewrite_rows(path, COLUMNS, lambda rows: False)
    assert path.read_bytes() == before and not csvio.torn_path(path).exists()


@pytest.mark.parametrize("tail", ["tk_70845411,,,alpha-l", "tk_70845411", "tk_70845411,,,alpha-labs,,series sw"])
def test_a_create_repeated_after_a_crash_cut_its_row_now_lands(tmp_path, tail):
    """The series' finding: the same payload mints the same id; the cut row
    no longer reads as that task."""
    root = tmp_path / "data"
    shutil.copytree(FIXTURES, root)
    tasks = root / "tasks.csv"
    head = tasks.read_bytes().split(b"\n", 1)[0]
    tasks.write_bytes(head + b"\n" + tail.encode())
    store = ViewStore(root)
    store.rebuild()
    body = {"project": "alpha-labs", "title": "series swap", "status": "todo", "actor": "operator"}
    out = create_task(store, dict(body))
    assert out["metadata"]["id"] == "tk_70845411" and out["metadata"]["title"] == "series swap"
    assert csvio.torn_path(tasks).read_bytes() == tail.encode() + b"\n"
    # The same create again is the same task, not a second one.
    again = create_task(store, dict(body))
    assert again["existing"] and again["metadata"]["id"] == "tk_70845411"
    assert [r["id"] for r in csvio.read_rows(tasks)] == ["tk_70845411"]


@pytest.mark.parametrize("write", WRITES)
def test_a_quote_left_open_at_the_end_is_still_refused_and_not_moved(tmp_path, write):
    """The writers' earlier rule (test_storage_faults): a record that leaves a
    quote open is refused, nothing written, for the operator to look at."""
    tail = b"tk_00000003,third,\"half\nof a"
    path = _ledger(tmp_path, tail)
    before = path.read_bytes()
    with pytest.raises(csvio.DamagedFile, match="quote is left open"):
        WRITES[write](path)
    assert path.read_bytes() == before and not csvio.torn_path(path).exists()


def test_a_complete_older_row_narrower_than_the_header_is_not_moved(tmp_path):
    """The critic's case: the header grew after the row was written; saved
    by hand without a final line break. As wide as its neighbour: complete."""
    path = tmp_path / "tasks.csv"
    path.write_bytes(b"id,title,status,priority\ntk_1,older row,todo\ntk_2,older row,todo")
    csvio.append_row(path, ["id", "title", "status", "priority"],
                     {"id": "tk_3", "title": "new", "status": "todo", "priority": "1"})
    assert [r["id"] for r in csvio.read_rows(path)] == ["tk_1", "tk_2", "tk_3"]
    assert b"tk_2,older row,todo\ntk_3," in path.read_bytes()
    assert not csvio.torn_path(path).exists()


def test_a_row_cut_shorter_than_its_neighbour_is_moved_even_when_older_rows_are_narrow(tmp_path):
    path = tmp_path / "tasks.csv"
    path.write_bytes(b"id,title,status,priority\ntk_1,older row,todo\ntk_2,older")
    csvio.append_row(path, ["id", "title", "status", "priority"],
                     {"id": "tk_2", "title": "older row", "status": "todo", "priority": ""})
    assert csvio.torn_path(path).read_bytes() == b"tk_2,older\n"
    assert [r["id"] for r in csvio.read_rows(path)] == ["tk_1", "tk_2"]
