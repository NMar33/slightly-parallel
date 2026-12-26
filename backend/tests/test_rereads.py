"""Files opened again unchanged, as the ultra-log counts them (backend/rereads.py)."""
from __future__ import annotations

import builtins
import inspect
import io
import json
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from backend import csvio, logbook, request_profile, rereads, ultralog
from backend.entities import KNOWN_FILES
from tests.test_task_steps import recorder

ME = __name__
SECRET = "an invented secret"


@pytest.fixture
def rows(monkeypatch):
    kept: list[dict] = []
    log: Any = recorder(kept)
    log._worker = SimpleNamespace(ident=None)
    monkeypatch.setattr(ultralog, "_recorder", log)
    monkeypatch.setattr(request_profile, "_long", {})
    monkeypatch.setattr(logbook, "_warned_at", {})
    rereads.start(log)
    yield kept
    rereads.stop()
    assert builtins.open is io.open is rereads._built_in_open


@pytest.fixture
def file(tmp_path) -> Path:
    path = tmp_path / "chat.md"
    path.write_text("invented", encoding="utf-8")
    return path


def read(path: Path, times: int = 1) -> None:
    for _ in range(times):
        with open(path, encoding="utf-8") as stream:
            stream.read()


def in_a_work(fn, *args) -> None:
    pool = request_profile.WorkPool(1)
    pool.submit(fn, *args).result()
    pool.shutdown()


def told(rows: list[dict]) -> list[dict]:
    """What the next record says."""
    rows[:] = [row for row in rows if row["kind"] != "reread"]
    assert rereads._opens is not None
    rereads._opens.write()
    return [row for record in rows if record["kind"] == "reread" for row in record["rows"]]


def test_opens_of_one_file_in_a_work(rows, file):
    in_a_work(read, file, 5)
    assert told(rows) == [{"work_owner": f"{ME}:read", "file": "chat.md", "opens_count": 5, "unchanged_opens_count": 4,
                           "files_count": 1, "unchanged_bytes": 4 * file.stat().st_size}]
    record, = [row for row in rows if row["kind"] == "reread"]
    assert record.keys() == {"kind", "schema", "mono_ns", "started_ts", "span_s", "rows", "rows_cut_count"} and record["schema"] == 1
    in_a_work(read, file)
    assert told(rows)[0]["unchanged_opens_count"] == 1, "remembered past the record"


def test_a_changed_file_is_not_unchanged(rows, file):
    info = file.stat()
    read(file)
    file.write_text("invented!", encoding="utf-8")
    os.utime(file, ns=(info.st_atime_ns, info.st_mtime_ns))
    read(file)
    os.utime(file, ns=(info.st_atime_ns, info.st_mtime_ns + 10**9))
    read(file)
    assert not told(rows), "another size, then another time: and without an unchanged open there is no record"
    read(file)
    assert told(rows)[0]["unchanged_opens_count"] == 1


def look_up(path: Path) -> None:
    """As a function does that has only a file to ask, and asks it again for every answer."""
    read(path, 4)


def test_a_table_that_is_read_whole_again_and_again(rows, tmp_path):
    path = tmp_path / "tasks.csv"
    path.write_text("id\ninvented\n", encoding="utf-8")
    for _ in range(5):
        in_a_work(look_up, path)
    assert told(rows) == [{"work_owner": f"{ME}:look_up", "file": "tasks.csv", "opens_count": 20, "unchanged_opens_count": 19,
                           "files_count": 1, "unchanged_bytes": 19 * path.stat().st_size}]


def append(path: Path) -> None:
    csvio.append_row(path, ["id", "text"], {"id": "a", "text": "invented"})


def test_a_row_that_is_appended_opens_the_table_again_and_does_not_read_it_whole(rows, tmp_path, monkeypatch):
    path, whole = tmp_path / "tasks.csv", []
    append(path)
    told(rows)
    monkeypatch.setattr(csvio, "_read_for_write", lambda *args, read=csvio._read_for_write, **kwargs: whole.append(1) or read(*args, **kwargs))
    for _ in range(5):
        in_a_work(append, path)
    [row] = told(rows)
    assert (row["work_owner"], row["file"], row["files_count"]) == (f"{ME}:append", "tasks.csv", 1)
    # Each call looks at the end and at the header. Its first open finds the row of the call before, so that one is not
    # unchanged and all others are: opens, whatever was read. That the whole file was not is seen in csvio only.
    assert row["unchanged_opens_count"] == row["opens_count"] - 5 >= 5 and not whole
    read_before = row["opens_count"]
    for _ in range(5):
        with path.open("a", encoding="utf-8") as stream:        # another writer: the table is read whole again
            stream.write("b,invented\n")
        in_a_work(append, path)
    [row] = told(rows)
    assert len(whole) == 5 and row["opens_count"] == read_before + 5
    assert row["unchanged_opens_count"] == row["opens_count"] - 5


def test_two_reads_and_an_append_repeated(rows, tmp_path):
    path = tmp_path / "tasks.csv"
    path.write_text("id\n", encoding="utf-8")

    def call() -> None:
        read(path, 2)
        with open(path, "a", encoding="utf-8") as stream:
            stream.write("invented\n")

    sizes = []
    for _ in range(4):
        sizes.append(path.stat().st_size)
        in_a_work(call)
    [row] = told(rows)
    assert (row["opens_count"], row["unchanged_opens_count"], row["files_count"], row["unchanged_bytes"]) == (8, 4, 1, sum(sizes))


def test_an_open_outside_a_work_has_no_owner(rows, file):
    read(file, 2)
    [row] = told(rows)
    assert "work_owner" not in row and row["opens_count"] == 2


def handler() -> None:
    """The invented route's own function."""


def test_an_open_requests_owner_is_its_handler(rows, file):
    token = request_profile.counts.set(request_profile.Counts(work="a" * 32, scope={"endpoint": handler}))
    read(file, 2)
    request_profile.counts.reset(token)
    assert told(rows)[0]["work_owner"] == f"{ME}:handler"


def test_only_names_of_the_servers_own_files_are_told(rows, tmp_path):
    folder = tmp_path / SECRET
    folder.mkdir()
    for name in ("chat.md", f"{SECRET}.md", f"{SECRET}.jsonl", f"{SECRET}.parquet", f"x.{SECRET}", SECRET):
        (folder / name).write_text("invented", encoding="utf-8")
        read(folder / name, 2)
    found = told(rows)
    assert {row["file"] for row in found} == {"chat.md", "other*.md", "other*.jsonl", "other*.parquet", "other*"} and "chat.md" in KNOWN_FILES
    text = json.dumps([row for row in rows if row["kind"] == "reread"])
    assert SECRET not in text and tmp_path.name not in text


def test_every_way_to_open_for_reading_counts_and_writing_does_not(rows, file):
    file.read_text(encoding="utf-8")
    file.read_bytes()
    with io.open(file, mode="rb"), open(file=file), builtins.open(str(file)), open(os.fsencode(file)):
        pass
    assert told(rows)[0]["opens_count"] == 6
    with open(file, "a", encoding="utf-8"), open(file, "r+", encoding="utf-8"), open(os.open(file, os.O_RDONLY)):
        pass
    file.with_name("empty.md").touch()
    read(file.with_name("empty.md"), 3)
    assert not told(rows)


def test_the_kernels_own_files_are_not_unchanged_files(rows, file, monkeypatch):
    if os.path.ismount("/sys"):
        assert rereads._KERNEL_DEVICES == {os.stat("/sys").st_dev}
    monkeypatch.setattr(rereads, "_KERNEL_DEVICES", {file.stat().st_dev})
    read(file, 3)
    assert not told(rows)


def test_an_open_that_fails_fails_as_ever(rows, tmp_path):
    with pytest.raises(FileNotFoundError):
        open(tmp_path / "absent.md")
    with pytest.raises(ValueError):
        open(tmp_path / "absent.md", "no such mode")
    assert open.__name__ == "open" and inspect.signature(open) == inspect.signature(rereads._built_in_open)


def test_an_open_inside_the_counting_of_another_one(rows, file, monkeypatch):
    other = file.with_name("meta.json")
    other.write_text("{}", encoding="utf-8")

    class Opens(rereads._Row):
        """As an object does that is thrown away under the lock and reads a file at its end."""
        __slots__ = ()

        def __init__(self) -> None:
            super().__init__()
            if not started:
                started.append(1)
                read(other, 2)

    started: list[int] = []
    monkeypatch.setattr(rereads, "_Row", Opens)
    done = threading.Thread(target=read, args=(file, 2), daemon=True)
    done.start()
    done.join(60)
    assert not done.is_alive(), "it waits for its own lock"
    assert {row["file"]: row["opens_count"] for row in told(rows)} == {"meta.json": 2, "chat.md": 2}


def test_many_threads_lose_no_open(rows, file):
    readers = [threading.Thread(target=read, args=(file, 200)) for _ in range(8)]
    for reader in readers:
        reader.start()
    for reader in readers:
        reader.join()
    [row] = told(rows)
    assert (row["opens_count"], row["unchanged_opens_count"], row["files_count"]) == (1600, 1599, 1)


def test_an_open_is_counted_under_the_lock(rows, file):
    opens: Any = rereads._opens
    owned: list[bool] = []

    class Seen(dict):
        def pop(self, *args):
            owned.append(opens._lock._is_owned())
            return super().pop(*args)

    opens._seen = Seen()
    read(file, 2)
    assert owned == [True, True]


def test_what_the_writer_reads_is_not_counted(rows, file):
    log = ultralog.current_recorder()
    assert log is not None

    def write() -> None:
        assert rereads._opens is not None
        rereads._opens._writer = threading.get_ident()
        read(file, 3)

    writer = threading.Thread(target=write)
    writer.start()
    writer.join()
    assert not told(rows)


def test_the_real_recorders_writer_is_the_one_left_out(tmp_path):
    with ultralog.Recorder(tmp_path) as log:
        assert rereads.Opens(log)._writer == log._worker.ident is not None


def test_only_so_many_files_are_remembered_and_rows_written(rows, tmp_path, monkeypatch):
    monkeypatch.setattr(rereads, "SEEN_MAX", 3)
    files = [tmp_path / f"{i}.md" for i in range(4)]
    for path in files:
        path.write_text("invented", encoding="utf-8")
        read(path)
    read(files[0])
    assert not told(rows), "the oldest was forgotten"
    read(files[3])
    assert told(rows)
    monkeypatch.setattr(rereads, "ROWS_MAX", 1)
    for name in ("chat.md", "meta.json"):
        (tmp_path / name).write_text("invented" * len(name), encoding="utf-8")
        read(tmp_path / name, 2)
    assert [row["file"] for row in told(rows)] == ["meta.json"]
    assert rows[-1]["rows_cut_count"] == 1


def test_an_error_in_the_counting_is_said_once_without_the_path_and_the_file_opens(rows, file, monkeypatch, caplog):
    def fails(_name):
        raise OSError(2, "invented", str(file))

    monkeypatch.setattr(rereads, "name_told", fails)
    read(file, 5)
    said = [row.getMessage() for row in caplog.records if row.name == "sp.rereads"]
    assert said == ["an opened file could not be counted: FileNotFoundError"]
    monkeypatch.setattr(logbook, "WARN_AGAIN_S", 0.0)
    read(file)
    assert len([row for row in caplog.records if row.name == "sp.rereads"]) == 2


def test_open_kept_as_an_attribute_of_a_class_is_no_method_and_outlives_the_log(rows, file):
    class Reader:
        opener: Any = open

    with Reader().opener(file, encoding="utf-8") as stream:
        assert stream.read() == "invented"
    rereads.stop()
    with Reader().opener(file, encoding="utf-8") as stream:
        assert stream.read() == "invented"


def test_patches_undone_out_of_order_do_not_call_each_other_for_ever(rows, file, monkeypatch, caplog):
    log = ultralog.current_recorder()
    assert log is not None
    rereads.stop()
    monkeypatch.setattr(builtins, "open", builtins.open)        # both put back whatever happens below
    monkeypatch.setattr(io, "open", io.open)
    rereads.start(log)
    ours = builtins.open

    def another(*args, **kwargs):
        return ours(*args, **kwargs)

    builtins.open = io.open = another       # type: ignore[assignment]
    rereads.stop()
    assert builtins.open is io.open is another, "another's patch is not ours to undo"
    read(file)
    rereads.start(log)
    assert builtins.open is another and "replaced by something else" in caplog.text
    rereads.stop()
    builtins.open = io.open = ours          # the other one puts back what it found
    read(file)
    rereads.start(log)
    read(file)
    rereads.stop()
    assert builtins.open is io.open is rereads._built_in_open


@pytest.mark.skipif(not hasattr(os, "fork"), reason="no fork on Windows")
@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_a_forked_child_opens_files_whoever_held_the_lock(rows, file):
    held, release = threading.Event(), threading.Event()
    opens = rereads._opens
    assert opens is not None

    def hold() -> None:
        with opens._lock:
            held.set()
            release.wait()

    holder = threading.Thread(target=hold)
    holder.start()
    held.wait()
    child = os.fork()
    if not child:
        try:
            read(file)
            os._exit(0)
        finally:
            os._exit(1)
    status = None
    for _ in range(600):
        pid, found = os.waitpid(child, os.WNOHANG)
        if pid:
            status = found
            break
        time.sleep(0.05)
    release.set()
    holder.join()
    if status is None:
        os.kill(child, 9)
        os.waitpid(child, 0)
    assert status == 0
