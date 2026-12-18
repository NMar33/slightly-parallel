"""When storage misbehaves: a ledger damaged by hand, a full disk, a
read-only data folder. Nothing already there is lost, the answer says what
to do, and the next write works once the fault is gone."""

from __future__ import annotations

import csv
import errno
import os
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import csvio, file_safety
from backend.server import FIXTURES, create_app


def _client(root: Path) -> TestClient:
    c = TestClient(create_app(data_root=root, watch=False, run_monitor=False, autoinstall_skills=False),
                   base_url="http://127.0.0.1:8123")
    c.__enter__()
    c.get("/api/health", headers={"Sec-Fetch-Site": "same-origin"})      # the page's cookie
    return c


def _ids(root: Path) -> list[str]:
    with open(root / "tasks.csv", encoding="utf-8", newline="") as fh:
        return [r["id"] for r in csv.DictReader(fh)]


_CSV_WRITERS = ("append", "unique", "checked", "raw", "receipt", "prepared", "rewrite", "version")


def _csv_writers(path: Path):
    columns = ("id", "title", "status", "note")
    values = ("tk_new", "New entry", "todo", "")
    row = dict(zip(columns, values, strict=True))
    return {
        "append": lambda: csvio.append_row(path, columns, row),
        "unique": lambda: csvio.append_if_absent(path, columns, row),
        "checked": lambda: csvio.append_checked(path, columns, row, lambda _rows: None),
        "raw": lambda: csvio.append_rows_raw(path, columns, [values]),
        "receipt": lambda: csvio.append_rows_raw(path, columns, [values], unique_by="id"),
        "prepared": lambda: csvio.append_rows_raw(path, columns, [values], unique_by="id", replace_receipt=False),
        "rewrite": lambda: csvio.rewrite_rows(path, columns, lambda _rows: True),
        "version": lambda: csvio.write_version_row(path, columns, row, lambda _row: False),
    }


@pytest.mark.parametrize("writer", _CSV_WRITERS)
@pytest.mark.parametrize(("record", "reason"), [
    (b'tk_earlier,old,todo,"cut off', "quote is left open"),
    (b"tk_earlier,old,todo,note,extra\n", "wider than the header"),
])
def test_csv_writers_refuse_damaged_records_before_writing(tmp_path, writer, record, reason) -> None:
    path = tmp_path / "ledger.csv"
    original = b"id,title,status,note\n" + record
    path.write_bytes(original)
    with pytest.raises(csvio.DamagedFile, match=f"ledger.csv.*{reason}.*Nothing was written"):
        _csv_writers(path)[writer]()
    assert path.read_bytes() == original


def test_append_tail_read_failure_cannot_upgrade_the_header(tmp_path, monkeypatch):
    path = tmp_path / "ledger.csv"
    original = b"id\nold\n"
    path.write_bytes(original)

    def fail_tail(target, mode="r", *args, **kwargs):
        if target == path and mode == "rb":
            raise OSError(errno.EIO, "injected tail read error")
        return open(target, mode, *args, **kwargs)

    monkeypatch.setattr(csvio, "open", fail_tail, raising=False)
    with pytest.raises(OSError, match=r"ledger.csv cannot be read"):
        csvio.append_row(path, ("id", "added_column"), {"id": "new"})

    assert path.read_bytes() == original
    assert list(tmp_path.glob("*.tmp")) == []


@pytest.mark.parametrize("writer", _CSV_WRITERS)
@pytest.mark.parametrize("durable", [True, False])
def test_csv_writers_sync_flushed_bytes_only_in_durable_mode(tmp_path, monkeypatch, writer, durable) -> None:
    sizes = []
    monkeypatch.setattr(file_safety, "DURABLE", durable)
    monkeypatch.setattr(os, "fsync", lambda fd: sizes.append(os.fstat(fd).st_size))
    path = tmp_path / "ledger.csv"
    _csv_writers(path)[writer]()
    if not durable:
        assert sizes == []
    elif writer in ("append", "unique", "checked"):
        assert len(sizes) == 2 and sizes[0] > 0 and sizes[1] == path.stat().st_size
        assert not file_safety.append_receipt_path(path).exists()
    else:
        assert sizes == [path.stat().st_size]


@pytest.mark.parametrize("fail_sync", [1, 2])
def test_failed_append_sync_does_not_publish_the_document_or_keep_its_row(tmp_path, monkeypatch, fail_sync) -> None:
    path = tmp_path / "ledger.csv"
    previous = b"id,title\ntk_prior,Already written\n"
    path.write_bytes(previous)
    sizes = []
    published = []
    monkeypatch.setattr(file_safety, "DURABLE", True)

    def fail_selected_sync(fd):
        sizes.append(os.fstat(fd).st_size)
        if len(sizes) == fail_sync:
            raise OSError(errno.EIO, "injected sync failure")

    monkeypatch.setattr(os, "fsync", fail_selected_sync)
    with pytest.raises(OSError, match="injected sync failure"):
        csvio.append_if_absent(path, ("id", "title"), {"id": "tk_new", "title": "New entry"},
                              after_append=lambda: published.append(True))
    assert not published and path.read_bytes() == previous
    assert not file_safety.append_receipt_path(path).exists()
    assert list(tmp_path.glob(".*.tmp")) == []
    if fail_sync == 1:
        assert len(sizes) == 1 and sizes[0] > 0
    else:
        assert sizes[0] > 0 and sizes[1] > len(previous) and sizes[2:] == [len(previous)]


@pytest.fixture()
def root(tmp_path: Path) -> Path:
    r = tmp_path / "data"
    shutil.copytree(FIXTURES, r)
    return r


def test_a_ledger_with_a_quote_left_open_is_not_rewritten_and_the_data_check_names_it(root: Path) -> None:
    """One stray quote made the reader take four tasks as one field; a task
    edit then wrote the file back without them, for good."""
    raw = (root / "tasks.csv").read_text(encoding="utf-8").split("\n")
    raw[len(raw) // 2] = raw[len(raw) // 2].replace(",", ',"left open', 1)
    (root / "tasks.csv").write_text("\n".join(raw), encoding="utf-8")
    before = (root / "tasks.csv").read_bytes()
    c = _client(root)
    tid = _ids(root)[0]
    r = c.post(f"/api/tasks/{tid}/update", json={"title": "an edit", "actor": "operator"})
    assert r.status_code == 409 and "quote is left open" in r.json()["detail"], r.text
    assert (root / "tasks.csv").read_bytes() == before                     # not a byte lost
    issues = c.get("/api/doctor").json()["issues"]
    assert any(i["kind"] == "swallowed-rows" and i["file"] == "tasks.csv" for i in issues)


@pytest.mark.parametrize("fault", ["encoding", "io"])
@pytest.mark.parametrize("edit", [False, True])
def test_task_write_classifies_csv_read_failures(root, monkeypatch, fault, edit):
    path = root / "tasks.csv"
    tid = _ids(root)[0]
    c = _client(root)
    try:
        if fault == "encoding":
            path.write_bytes(path.read_bytes() + b"\xff\n")
        else:
            def read_fault(target, *args, **kwargs):
                if target == path:
                    raise OSError(errno.EIO, "injected read error")
                return open(target, *args, **kwargs)

            monkeypatch.setattr(csvio, "open", read_fault, raising=False)
        before = path.read_bytes()
        url = f"/api/tasks/{tid}/update" if edit else "/api/tasks"
        body = {"title": "a change", "actor": "operator"}
        if not edit:
            body.update(project="alpha-labs", status="todo")
        response = c.post(url, json=body)
    finally:
        c.__exit__(None, None, None)

    assert response.status_code == (409 if fault == "encoding" else 503), response.text
    detail = response.json()["detail"]
    assert path.name in detail
    assert ("invalid UTF-8" if fault == "encoding" else "cannot be read") in detail
    assert "codec" not in detail and "injected" not in detail
    assert path.read_bytes() == before


def test_a_full_disk_says_so_and_changes_nothing(root: Path, monkeypatch) -> None:
    c = _client(root)
    before = (root / "tasks.csv").read_bytes()

    def full(*a, **k):
        raise OSError(errno.ENOSPC, "No space left on device")
    monkeypatch.setattr(file_safety, "replace_file", full)
    r = c.post("/api/tasks", json={"project": "alpha-labs", "title": "no space", "status": "todo", "actor": "operator"})
    assert r.status_code == 507 and "disk is full" in r.json()["detail"]
    tid = _ids(root)[0]
    r = c.post(f"/api/tasks/{tid}/update", json={"title": "no space either", "actor": "operator"})
    assert r.status_code == 507
    assert (root / "tasks.csv").read_bytes() == before
    monkeypatch.undo()
    r = c.post("/api/tasks", json={"project": "alpha-labs", "title": "space again", "status": "todo", "actor": "operator"})
    assert r.status_code in (200, 201), r.text


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                    reason="read-only by permissions: POSIX, not as root")
def test_a_read_only_data_folder_says_so_and_changes_nothing(root: Path) -> None:
    c = _client(root)
    before = (root / "tasks.csv").read_bytes()
    paths = [root, *root.rglob("*")]
    try:
        for p in paths:
            os.chmod(p, 0o555 if p.is_dir() else 0o444)
        r = c.post("/api/tasks", json={"project": "alpha-labs", "title": "read only", "status": "todo", "actor": "operator"})
        assert r.status_code == 503 and "cannot be written" in r.json()["detail"], r.text
        assert c.get("/api/health").status_code == 200
        assert (root / "tasks.csv").read_bytes() == before
    finally:
        for p in paths:
            os.chmod(p, 0o755 if p.is_dir() else 0o644)
    r = c.post("/api/tasks", json={"project": "alpha-labs", "title": "writable again", "status": "todo", "actor": "operator"})
    assert r.status_code in (200, 201), r.text


def test_csv_append_accepts_a_quoted_field_containing_record_like_text(tmp_path: Path) -> None:
    path = tmp_path / "ledger.csv"
    columns = ("id", "project", "title", "description")
    first = dict(zip(columns, ("tk_first", "ALPHA", "First", "The original export contained:\ntk_example,ALPHA,Example,Note"),
                     strict=True))
    second = dict(zip(columns, ("tk_second", "ALPHA", "Second", "Another entry"), strict=True))

    csvio.append_row(path, columns, first)
    assert csvio.read_rows(path, strict=True) == [first]
    csvio.append_row(path, columns, second)
    assert csvio.read_rows(path, strict=True) == [first, second]
