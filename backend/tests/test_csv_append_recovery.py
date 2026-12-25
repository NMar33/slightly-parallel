"""An append failure preserves every byte of a ledger, including its old schema."""
import csv
import errno
import os
from pathlib import Path
import subprocess
import sys

import pytest

from backend import csvio

BACKEND = Path(__file__).parents[1]


@pytest.mark.parametrize("widen", [False, True])
def test_partial_append_can_be_retried(tmp_path, monkeypatch, widen):
    path = tmp_path / "ledger.csv"
    original = b"id,title\r\nold,Existing\r\n"
    path.write_bytes(original)
    columns = ["id", "title", "extra"] if widen else ["id", "title"]
    row = {"id": "new", "title": "New record", "extra": "value"}

    def short_write(target, mode="r", **options):
        stream = open(target, mode, **options)
        if mode in ("a", "w"):
            write = stream.write

            def fail_on_new_record(text):
                if "new,New record" in text:
                    write(text[:text.index("new,New record") + 5])
                    raise OSError(errno.ENOSPC, "short CSV write")
                return write(text)

            stream.write = fail_on_new_record
        return stream

    with monkeypatch.context() as patch:
        patch.setattr(csvio, "open", short_write, raising=False)
        with pytest.raises(OSError):
            csvio.append_row(path, columns, row)
    assert path.read_bytes() == original
    csvio.append_row(path, columns, row)
    assert csvio.read_rows(path) == [
        {key: {"id": "old", "title": "Existing"}.get(key, "") for key in columns},
        {key: row[key] for key in columns},
    ]


def test_failed_callback_restores_old_schema(tmp_path):
    path = tmp_path / "ledger.csv"
    original = b"id,title\r\nold,Existing"
    path.write_bytes(original)

    def reject():
        raise OSError(errno.ENOSPC, "cannot save detail")

    with pytest.raises(OSError):
        csvio.append_if_absent(path, ["id", "title", "extra"], {"id": "new"}, after_append=reject)
    assert path.read_bytes() == original


def _whole_reads(monkeypatch) -> list[str]:
    """The names of the files append_row reads whole from now on."""
    read: list[str] = []
    real = csvio._read_for_write
    monkeypatch.setattr(csvio, "_read_for_write", lambda path, **kw: read.append(path.name) or real(path, **kw))
    return read


def _hand_saved(path):
    with open(path, "ab") as fh:
        fh.write(b"x9,saved by hand")


def _cut_short(path):
    with open(path, "ab") as fh:
        fh.write(b"x9")


def _another_writer(path):
    with open(path, "ab") as fh:
        fh.write('x8,"two\nlines, ü"\n'.encode())


def _restored(path):
    other = path.with_name("restored")
    other.write_bytes(b"\xef\xbb\xbfid, title\r\nr1,Restored\r\n")
    other.replace(path)


def _emptied(path):
    path.write_bytes(b"")


def _gone(path):
    path.unlink()


BETWEEN = [_hand_saved, _cut_short, _another_writer, _restored, _emptied, _gone]


@pytest.mark.parametrize("start", [None, b"", b"id,title\r\nold,Existing\r\n", b"id,title\nold,No line break"])
@pytest.mark.parametrize("between", BETWEEN, ids=lambda f: f.__name__.strip("_"))
def test_an_append_that_skips_the_read_writes_the_same_bytes(tmp_path, monkeypatch, start, between):
    """The same steps in two folders; in one the file is read whole before every append."""
    folders = {}
    read = _whole_reads(monkeypatch)
    for name in ("whole", "kept"):
        read.clear()
        folder = tmp_path / name
        folder.mkdir()
        path = folder / "ledger.csv"
        if start is not None:
            path.write_bytes(start)

        def append(row, columns=("id", "title"), path=path, name=name):
            if name == "whole":
                csvio._left_whole.clear()
            csvio.append_row(path, columns, row)

        append({"id": "a1", "title": "first"})
        append({"id": "a2", "title": 'quoted, "twice"\nand a line'})
        between(path)
        append({"id": "a3", "title": "after"})
        append({"id": "a4", "title": "wider", "extra": "e"}, ("id", "title", "extra"))
        append({"id": "a5", "title": None}, ("title", "id"))
        append({"id": "a6", "title": "last"})
        # Whole: at each of the six, and once more to replace the file for "extra". Kept: at the first,
        # after the change between, for "extra", and after the file was replaced.
        assert len(read) == {"whole": 7, "kept": 4}[name]
        folders[name] = {f.name: f.read_bytes() for f in folder.iterdir()}
    assert folders["whole"] == folders["kept"]
    assert b"a6" in folders["kept"]["ledger.csv"]


def _refused_like_a_full_read(path, columns, row):
    """The next append does what it does in a process that has never seen the file."""
    before = path.read_bytes()
    said = []
    for fresh in (False, True):
        if fresh:
            csvio._left_whole.clear()
        with pytest.raises(csvio.DamagedFile, match="near line [0-9]+: .* Nothing was written") as refused:
            csvio.append_row(path, columns, row)
        said.append(str(refused.value))
        assert path.read_bytes() == before
    assert said[0] == said[1]


@pytest.mark.parametrize("start", [b"\xef\xbb\xbf", b"\n", b"\r\n", b"   \n"], ids=["BOM", "LF", "CRLF", "blanks"])
def test_rows_under_a_header_without_names_are_refused_as_before(tmp_path, start):
    path = tmp_path / "ledger.csv"
    path.write_bytes(start)
    csvio.append_row(path, ["id", "title"], {"id": "a1", "title": "first"})
    _refused_like_a_full_read(path, ["id", "title"], {"id": "a2", "title": "second"})


def test_a_field_longer_than_the_reader_takes_is_refused_as_before(tmp_path):
    path = tmp_path / "ledger.csv"
    csvio.append_row(path, ["id", "msg"], {"id": "a1", "msg": "x" * (csv.field_size_limit() + 1)})
    _refused_like_a_full_read(path, ["id", "msg"], {"id": "a2", "msg": "short"})


@pytest.mark.parametrize("bytes_of_theirs", [b'bad,"unclosed\n', b"x9,no_nl"], ids=["open quote", "no line break"])
@pytest.mark.parametrize("step", ["_prepare_append", "_flush_csv"], ids=["before our row", "after our row"])
def test_a_writer_without_the_lock_during_our_append_is_noticed(tmp_path, monkeypatch, step, bytes_of_theirs):
    path = tmp_path / "ledger.csv"
    csvio.append_row(path, ["id", "title"], {"id": "a1", "title": "first"})
    real = getattr(csvio, step)

    def with_theirs(*args, **kwargs):
        done = real(*args, **kwargs)
        with open(path, "ab") as fh:
            fh.write(bytes_of_theirs)
        return done

    with monkeypatch.context() as patch:
        patch.setattr(csvio, step, with_theirs)
        csvio.append_row(path, ["id", "title"], {"id": "a2", "title": "second"})
    read = _whole_reads(monkeypatch)
    try:
        csvio.append_row(path, ["id", "title"], {"id": "a3", "title": "third"})
    except csvio.DamagedFile:
        pass
    assert read == ["ledger.csv"]


def test_a_torn_tail_set_aside_never_hides_a_change_before_it(tmp_path, monkeypatch):
    """Setting the tail aside gives the file its old size again; the clock may not have moved."""
    path = tmp_path / "ledger.csv"
    path.write_bytes(b"id,title\nold,Existing\n")
    csvio.append_row(path, ["id", "title"], {"id": "a1", "title": "first"})
    left = csvio._left_whole[path].state
    path.write_bytes(path.read_bytes().replace(b"Existing", b'"xisting') + b"x9")
    real = csvio._file_state
    monkeypatch.setattr(csvio, "_file_state", lambda p: (real(p)[0], *left[1:]))
    monkeypatch.setattr(csvio, "_set_torn_tail_aside", lambda p: os.truncate(p, left[0]))
    with pytest.raises(csvio.DamagedFile):
        csvio.append_row(path, ["id", "title"], {"id": "a2", "title": "second"})


@pytest.mark.parametrize("damage", [
    lambda b: b.replace(b"Existing", b'"xisting'), lambda b: b.replace(b"Existing", b"Exist\xffng"),
    lambda b: b.replace(b"old,Existing", b"old,E,x,t,ng"),
], ids=["open quote", "not UTF-8", "a wide record"])
def test_damage_made_between_two_appends_is_refused_wherever_it_is(tmp_path, damage):
    path = tmp_path / "ledger.csv"
    path.write_bytes(b"id,title\nold,Existing\n")
    csvio.append_row(path, ["id", "title"], {"id": "a1", "title": "first"})
    csvio.append_row(path, ["id", "title"], {"id": "a2", "title": "second"})
    whole = path.read_bytes()
    damaged = damage(whole)
    assert damaged != whole and len(damaged) == len(whole)
    path.write_bytes(damaged)
    later = path.stat().st_mtime + 5   # an edit made after the append, on a disk with any clock
    os.utime(path, (later, later))
    for _ in range(2):
        with pytest.raises(csvio.DamagedFile, match="Nothing was written"):
            csvio.append_row(path, ["id", "title"], {"id": "a3", "title": "third"})
        assert path.read_bytes() == damaged
    path.write_bytes(whole)
    csvio.append_row(path, ["id", "title"], {"id": "a3", "title": "third"})
    assert [r["id"] for r in csvio.read_rows(path)] == ["old", "a1", "a2", "a3"]


def test_another_process_between_two_appends_is_noticed(tmp_path, monkeypatch):
    path = tmp_path / "ledger.csv"
    csvio.append_row(path, ["id", "title"], {"id": "a1", "title": "first"})
    code = "import sys; from pathlib import Path; from backend import csvio; " \
           "csvio.append_row(Path(sys.argv[1]), ['id', 'title'], {'id': 'b1', 'title': 'theirs'}); " \
           "sys.argv[2:] and open(sys.argv[1], 'ab').write(b'b2,\"open\\nb3,x\\n')"
    read = _whole_reads(monkeypatch)
    subprocess.run([sys.executable, "-c", code, str(path)], check=True, cwd=BACKEND)
    csvio.append_row(path, ["id", "title"], {"id": "a2", "title": "second"})
    assert read == ["ledger.csv"] and [r["id"] for r in csvio.read_rows(path)] == ["a1", "b1", "a2"]
    subprocess.run([sys.executable, "-c", code, str(path), "damage"], check=True, cwd=BACKEND)
    before = path.read_bytes()
    with pytest.raises(csvio.DamagedFile, match="Nothing was written"):
        csvio.append_row(path, ["id", "title"], {"id": "a3", "title": "third"})
    assert path.read_bytes() == before


def test_a_failed_append_is_not_taken_for_a_checked_file(tmp_path, monkeypatch):
    path = tmp_path / "ledger.csv"
    csvio.append_row(path, ["id"], {"id": "a1"})
    with monkeypatch.context() as patch:
        patch.setattr(csvio, "_flush_csv", lambda _file: (_ for _ in ()).throw(OSError(errno.ENOSPC, "full")))
        with pytest.raises(OSError):
            csvio.append_row(path, ["id"], {"id": "a2"})
    read = _whole_reads(monkeypatch)
    csvio.append_row(path, ["id"], {"id": "a2"})
    assert read == ["ledger.csv"] and path.read_bytes() == b"id\na1\na2\n"


def test_the_program_log_is_read_whole_once_however_many_lines_follow(tmp_path, monkeypatch):
    from backend import programs

    programs.log(tmp_path, program="prog-a", by="program", action="inbox", message="first")
    csvio._left_whole.clear()   # a new server process
    read = _whole_reads(monkeypatch)
    for n in range(20):
        programs.log(tmp_path, program="prog-a", by="program", action="inbox", message=f"line {n}, «ü»")
    assert read == ["log.csv"]
    _another_writer(tmp_path / programs.LOG)
    programs.log(tmp_path, program="prog-a", by="program", action="inbox", message="last")
    assert read == ["log.csv", "log.csv"]
    assert [r["message"] for r in programs.log_rows(tmp_path)][:1] == ["first"] and len(programs.log_rows(tmp_path)) == 23
