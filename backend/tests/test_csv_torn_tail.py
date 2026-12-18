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
import subprocess
import sys
import time
from pathlib import Path

import pytest

from backend import csvio, file_safety
from backend.db import ViewStore
from backend.server import FIXTURES
from backend.tasklib import create_task


@pytest.mark.parametrize(("mode", "cut"), [
    ("atomic", "status"),
    ("keyed-append", "status"),
    ("unkeyed", "status"),
    ("keyed-append", "status,se"),
])
def test_a_batch_retried_after_a_killed_writer_keeps_each_event_once(tmp_path, mode, cut):
    path = tmp_path / "events.csv"
    columns = ("event_id", "field", "value")
    path.write_bytes(b"event_id,field,value\nev_0000000000,status,previous\n")
    rows = [("ev_1111111111", "status", "first"), ("ev_2222222222", "status", "second")]
    ready = tmp_path / "second-row-started"
    interrupted = """
import builtins
import os
import sys
from pathlib import Path

from backend import csvio, file_safety

path, ready, batch_mode, cut = sys.argv[1:]
path, ready = Path(path), Path(ready)


class CutWrite:
    def __init__(self, stream):
        self.stream = stream

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.stream.close()

    def __getattr__(self, key):
        return getattr(self.stream, key)

    def write(self, data):
        prefix = f"ev_2222222222,{cut}"
        if isinstance(data, bytes):
            prefix = prefix.encode()
        at = data.find(prefix)
        if at < 0:
            return self.stream.write(data)
        self.stream.write(data[:at + len(prefix)])
        self.stream.flush()
        ready.touch()
        sys.stdin.buffer.read()
        raise AssertionError("interrupted ledger writer was released")


real_fdopen = os.fdopen


def wrap_fdopen(fd, mode="r", *args, **kwargs):
    stream = real_fdopen(fd, mode, *args, **kwargs)
    if "w" in mode:
        return CutWrite(stream)
    return stream


def wrap_open(name, mode="r", *args, **kwargs):
    stream = builtins.open(name, mode, *args, **kwargs)
    p = Path(name)
    if mode.startswith(("a", "w")) and (p == path or p.name.endswith(".tmp")):
        return CutWrite(stream)
    return stream


csvio.open = wrap_open
file_safety.os.fdopen = wrap_fdopen
csvio.append_rows_raw(
    path, ("event_id", "field", "value"),
    [("ev_1111111111", "status", "first"), ("ev_2222222222", "status", "second")],
    unique_by="" if batch_mode == "unkeyed" else "event_id", replace_receipt=batch_mode == "atomic",
)
"""
    command = [sys.executable, "-c", interrupted, str(path), str(ready), mode, cut]
    with subprocess.Popen(command, cwd=Path(__file__).resolve().parents[1], stdin=subprocess.PIPE) as writer:
        try:
            deadline = time.monotonic() + 15
            while writer.poll() is None and not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert writer.poll() is None and ready.exists()
        finally:
            writer.kill()
            writer.communicate(timeout=10)

    csvio.append_rows_raw(path, columns, rows, unique_by="" if mode == "unkeyed" else "event_id",
                         replace_receipt=mode == "atomic")
    assert [(row["event_id"], row["value"]) for row in csvio.read_rows(path)] == [
        ("ev_0000000000", "previous"), ("ev_1111111111", "first"), ("ev_2222222222", "second"),
    ]


def test_unkeyed_append_aligns_stored_columns_and_append_if_absent_keeps_hand_saved_last_row(
    tmp_path: Path,
) -> None:
    reordered = tmp_path / "reordered.csv"
    reordered.write_bytes(b"b,a\n2,1\n")
    csvio.append_rows_raw(reordered, ("a", "b"), [("3", "4")])
    assert csvio.read_rows(reordered) == [{"b": "2", "a": "1"}, {"b": "4", "a": "3"}]

    missing_col = tmp_path / "missing.csv"
    missing_col.write_bytes(b"a\n1\n")
    with pytest.raises(csvio.DamagedFile, match="missing required columns"):
        csvio.append_rows_raw(missing_col, ("a", "b"), [("2", "3")])

    hand_saved = tmp_path / "hand.csv"
    hand_saved.write_bytes(b"id,title\n1,Review")
    # Even a truncated/corrupt leftover .append.tmp must not truncate hand.csv.
    file_safety.append_receipt_path(hand_saved).write_bytes(b"1")
    existing = csvio.append_if_absent(
        hand_saved, ("id", "title"), {"id": "1", "title": "Review notes"},
    )
    assert existing == {"id": "1", "title": "Review"}
    assert hand_saved.read_bytes() == b"id,title\n1,Review"
    assert not file_safety.append_receipt_path(hand_saved).exists()
    assert not csvio.torn_path(hand_saved).exists()

    hand_saved_batch = tmp_path / "hand_batch.csv"
    hand_saved_batch.write_bytes(b"id,title\n1,Review")
    csvio.append_rows_raw(
        hand_saved_batch, ("id", "title"), [("1", "Review notes")],
        unique_by="id", replace_receipt=False,
    )
    assert csvio.read_rows(hand_saved_batch) == [{"id": "1", "title": "Review"}]
    assert hand_saved_batch.read_bytes() == b"id,title\n1,Review"
    assert not csvio.torn_path(hand_saved_batch).exists()

    cut_last = tmp_path / "cut_last.csv"
    cut_last.write_bytes(b"id,title,note\n")
    ready = tmp_path / "cut-last-ready"
    interrupted = """
import builtins
import sys
from pathlib import Path

from backend import csvio

path, ready = Path(sys.argv[1]), Path(sys.argv[2])


class CutLastCell:
    def __init__(self, stream):
        self.stream = stream

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.stream.close()

    def __getattr__(self, key):
        return getattr(self.stream, key)

    def write(self, data):
        cut = "row_2,Same,Review"
        at = data.find(cut)
        if at >= 0:
            self.stream.write(data[: at + len(cut)])
            self.stream.flush()
            ready.touch()
            sys.stdin.buffer.read()
            raise AssertionError("interrupted append_if_absent was released")
        return self.stream.write(data)


def wrap_open(name, mode="r", *args, **kwargs):
    stream = builtins.open(name, mode, *args, **kwargs)
    if mode.startswith("a") and Path(name) == path:
        return CutLastCell(stream)
    return stream


csvio.open = wrap_open
csvio.append_if_absent(path, ("id", "title", "note"), {"id": "row_2", "title": "Same", "note": "Review notes"})
"""
    with subprocess.Popen(
        [sys.executable, "-c", interrupted, str(cut_last), str(ready)],
        cwd=Path(__file__).resolve().parents[1], stdin=subprocess.PIPE,
    ) as child:
        try:
            deadline = time.monotonic() + 15
            while child.poll() is None and not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert child.poll() is None and ready.exists()
        finally:
            child.kill()
            child.communicate(timeout=10)

    # If reading the receipt or moving the torn tail fails with OSError, the receipt stays on disk.
    receipt_file = file_safety.append_receipt_path(cut_last)
    assert receipt_file.exists()
    real_read_text = Path.read_text

    def fail_receipt_read(self: Path, *args, **kwargs):
        if self == receipt_file:
            raise OSError("simulated receipt read error")
        return real_read_text(self, *args, **kwargs)

    Path.read_text = fail_receipt_read  # type: ignore[method-assign]
    try:
        with pytest.raises(OSError):
            csvio.append_if_absent(
                cut_last, ("id", "title", "note"), {"id": "row_2", "title": "Same", "note": "Review notes"},
            )
    finally:
        Path.read_text = real_read_text  # type: ignore[method-assign]
    assert receipt_file.exists()

    real_move = csvio._move_tail_bytes

    def fail_move_once(*args, **kwargs):
        raise OSError("simulated disk error while moving torn tail")

    csvio._move_tail_bytes = fail_move_once
    try:
        with pytest.raises(OSError, match="simulated disk error"):
            csvio.append_if_absent(
                cut_last, ("id", "title", "note"), {"id": "row_2", "title": "Same", "note": "Review notes"},
            )
    finally:
        csvio._move_tail_bytes = real_move
    assert receipt_file.exists()

    assert csvio.append_if_absent(
        cut_last, ("id", "title", "note"), {"id": "row_2", "title": "Same", "note": "Review notes"},
    ) is None
    assert not receipt_file.exists()
    assert csvio.torn_path(cut_last).read_bytes() == b"row_2,Same,Review\n"
    assert csvio.read_rows(cut_last) == [{"id": "row_2", "title": "Same", "note": "Review notes"}]


@pytest.mark.parametrize(("mode", "initial"), [
    ("empty", None),
    ("normal", b"id,title,note\nrow_1,First,one\n"),
    ("no_lf", b"id,title,note\nrow_1,First,one"),
])
def test_multiline_quoted_append_recovers_at_every_byte_offset(
    tmp_path: Path, mode: str, initial: bytes | None,
) -> None:
    cols = ("id", "title", "note")
    row = {"id": "row_2", "title": "Second", "note": "line 1\nline 2\r\nline 3"}
    line = ",".join(csvio.csv_escape(row[c]) for c in cols) + "\n"
    prefix = ",".join(cols) + "\n" if initial is None else ("\n" if not initial.endswith(b"\n") else "")
    payload_bytes = (prefix + line).encode("utf-8")
    start = 0 if initial is None else len(initial)

    for k in range(len(payload_bytes) + 1):
        case_dir = tmp_path / f"{mode}-{k}"
        case_dir.mkdir()
        path = case_dir / "ledger.csv"
        if initial is not None:
            path.write_bytes(initial)
        file_safety.write_append_receipt(path, start, payload_bytes, store_payload=True)
        if k > 0 or initial is not None:
            base = initial or b""
            path.write_bytes(base + payload_bytes[:k])

        got = csvio.append_if_absent(path, cols, dict(row))
        rows = csvio.read_rows(path)
        expected_rows = (
            [row]
            if initial is None
            else [{"id": "row_1", "title": "First", "note": "one"}, row]
        )
        assert rows == expected_rows, (mode, k, got)
        assert not file_safety.append_receipt_path(path).exists()
        if k == len(payload_bytes):
            assert got == row
        else:
            assert got is None


def test_real_caller_create_task_every_byte_cut_stale_receipt_and_two_processes(tmp_path: Path) -> None:
    """Generative byte-offset cuts through real caller create_task, stale-receipt
    protection when a file was rewritten by another writer, and two concurrent
    processes appending and retrying simultaneously."""
    from backend.entities import ENTITIES

    base_root = tmp_path / "base-data"
    shutil.copytree(FIXTURES, base_root)
    tasks_base = base_root / "tasks.csv"
    header_bytes = (",".join(ENTITIES["task"].columns) + "\n").encode("utf-8")
    tasks_base.write_bytes(header_bytes)

    probe_root = tmp_path / "probe-data"
    shutil.copytree(base_root, probe_root)
    probe_store = ViewStore(probe_root)
    probe_store.rebuild()
    body = {
        "project": "alpha-labs",
        "title": "multiline \"quoted\" title",
        "description": "first line\nsecond line",
        "status": "todo",
        "actor": "operator",
    }
    first = create_task(probe_store, dict(body))
    full_bytes = (probe_root / "tasks.csv").read_bytes()
    assert full_bytes.startswith(header_bytes)
    payload_bytes = full_bytes[len(header_bytes):]
    expected_id = first["metadata"]["id"]

    # 1. Generative cut at every byte offset 0..len(payload_bytes) through real create_task.
    case_root = tmp_path / "real-cut-shared"
    shutil.copytree(base_root, case_root)
    ledger = case_root / "tasks.csv"
    details_dir = case_root / "task_details"
    store = ViewStore(case_root)
    store.rebuild()
    for cut in range(len(payload_bytes) + 1):
        if details_dir.exists():
            shutil.rmtree(details_dir)
        csvio.torn_path(ledger).unlink(missing_ok=True)
        file_safety.write_append_receipt(ledger, len(header_bytes), payload_bytes, store_payload=True)
        ledger.write_bytes(header_bytes + payload_bytes[:cut])
        store.rebuild()
        res = create_task(store, dict(body))
        assert res["metadata"]["id"] == expected_id, (cut, res)
        rows = csvio.read_rows(ledger)
        assert len(rows) == 1 and rows[0]["id"] == expected_id, (cut, rows)
        assert not file_safety.append_receipt_path(ledger).exists()
        if cut == len(payload_bytes):
            assert res["existing"] is True
        elif cut > 0:
            assert csvio.torn_path(ledger).exists()

    # 2. Stale receipt after another writer shortened/rewrote tasks.csv must NOT slice the new row.
    stale_csv = tmp_path / "stale.csv"
    stale_head = b"id,title,note\nrow_1,First,long_initial_value\n"
    stale_payload = b"row_2,Second,another_very_long_payload_value\n"
    file_safety.write_append_receipt(stale_csv, len(stale_head), stale_payload, store_payload=True)
    rewritten = b"id,title,note\nrow_9,Rewritten,slightly_longer_than_stale_head\n"
    assert len(stale_head) < len(rewritten) < len(stale_head) + len(stale_payload)
    stale_csv.write_bytes(rewritten)
    csvio.append_if_absent(stale_csv, ("id", "title", "note"), {"id": "row_3", "title": "Third", "note": "ok"})
    assert [r["id"] for r in csvio.read_rows(stale_csv)] == ["row_9", "row_3"]
    assert not csvio.torn_path(stale_csv).exists()
    assert not file_safety.append_receipt_path(stale_csv).exists()

    # 3. Two concurrent processes appending overlapping + distinct rows after a partial cut.
    shared = tmp_path / "concurrent.csv"
    shared_head = b"id,title\n"
    torn_payload = b"item_00,ZeroTitle\n"
    file_safety.write_append_receipt(shared, len(shared_head), torn_payload, store_payload=True)
    shared.write_bytes(shared_head + torn_payload[:11])
    worker = """
import sys
from pathlib import Path
from backend import csvio

p = Path(sys.argv[1])
tag = sys.argv[2]
for i in range(25):
    csvio.append_if_absent(p, ("id", "title"), {"id": f"shared_{i:02d}", "title": f"Shared {i}"})
    csvio.append_if_absent(p, ("id", "title"), {"id": f"{tag}_{i:02d}", "title": f"Own {tag} {i}"})
"""
    cwd = Path(__file__).resolve().parents[1]
    p1 = subprocess.Popen([sys.executable, "-c", worker, str(shared), "p1"], cwd=cwd)
    p2 = subprocess.Popen([sys.executable, "-c", worker, str(shared), "p2"], cwd=cwd)
    assert p1.wait(timeout=30) == 0 and p2.wait(timeout=30) == 0
    final_rows = csvio.read_rows(shared)
    final_ids = [r["id"] for r in final_rows]
    assert len(final_ids) == 75 and len(set(final_ids)) == 75
    assert not file_safety.append_receipt_path(shared).exists()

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
