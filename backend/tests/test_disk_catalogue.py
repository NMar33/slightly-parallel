"""The catalogue on disk, step 1 (disk_catalogue.py, tk_f6cf2e16): what the
server writes after a publication equals what it serves, unchanged tables
are links into the previous version, only two versions stay, and what a
killed writer leaves is cleaned by the next lock holder."""

import json
import os
from pathlib import Path

import duckdb
import pytest

from backend import disk_catalogue as dc
from backend.db import ViewStore
from tests.conftest import make_chat


def _turns(n: int, word: str = "question"):
    return [(f"2026-11-0{1 + i % 6}T{9 + i:02d}:00:00", f"#important the {word} {i}", f"answer {i}") for i in range(n)]


@pytest.fixture
def store(data_root: Path):
    make_chat(data_root, "ALPHA", "cc-00000001", _turns(3))
    make_chat(data_root, "BETA", "cc-00000002", _turns(2, "other"))
    s = ViewStore(data_root)
    s.rebuild()
    return s


@pytest.fixture
def writer(store):
    w = dc.DiskCatalogue(store)
    assert w.start()
    yield w
    w.stop()


def _rows(con, sql: str) -> list:
    return sorted(map(repr, con.execute(sql).fetchall()))


def test_a_written_version_holds_what_the_server_serves(store, writer, data_root: Path) -> None:
    number = writer.write()
    assert number == 1 and dc.pointed(data_root) == 1
    version = dc.folder(data_root) / "v000001"
    manifest = json.loads((version / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["format"] == dc.FORMAT and manifest["schema"] == dc.SCHEMA
    assert "sessions" in manifest["tables"] and "important_tags" in manifest["tables"]
    con = duckdb.connect()
    for name, file in manifest["tables"].items():
        path = str(version / file)
        assert _rows(con, f"SELECT * FROM read_parquet('{path}')") == _rows(store._con, f'SELECT * FROM "{name}"'), name
        assert manifest["rows"][name] == store._con.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]


def test_unchanged_tables_are_links_and_a_changed_one_is_new(store, writer, data_root: Path) -> None:
    writer.write()
    make_chat(data_root, "ALPHA", "cc-00000001", _turns(5))
    store.rebuild()
    writer.write()
    base = dc.folder(data_root)
    first, second = base / "v000001", base / "v000002"
    manifest = json.loads((second / "manifest.json").read_text(encoding="utf-8"))
    linked = [n for n in manifest["tables"]
              if (first / f"{n}.parquet").stat().st_ino == (second / f"{n}.parquet").stat().st_ino]
    assert "sessions" not in linked and "important_tags" not in linked
    assert linked, "the tables no chat change touches are links"
    con = duckdb.connect()
    assert con.execute(f"SELECT count(*) FROM read_parquet('{second / 'important_tags.parquet'}')").fetchone()[0] == 7


def test_where_links_fail_the_file_is_copied(store, writer, data_root: Path, monkeypatch) -> None:
    writer.write()

    def no_links(src, dst):
        raise OSError("this drive has no links")

    monkeypatch.setattr(dc.os, "link", no_links)
    store._published = store._published  # nothing changed: every table is carried over
    writer.write()
    second = dc.folder(data_root) / "v000002"
    first = dc.folder(data_root) / "v000001"
    assert all((second / f.name).stat().st_ino != f.stat().st_ino
               for f in first.glob("*.parquet"))
    assert all((second / f.name).read_bytes() == f.read_bytes() for f in first.glob("*.parquet"))


def test_only_the_current_and_the_previous_version_stay(store, writer, data_root: Path) -> None:
    for _ in range(4):
        writer.write()
    assert sorted(p.name for p in dc.folder(data_root).iterdir() if p.is_dir()) == ["v000003", "v000004"]
    assert dc.pointed(data_root) == 4


def test_what_a_killed_writer_leaves_is_cleaned_by_the_next_lock_holder(store, data_root: Path) -> None:
    first = dc.DiskCatalogue(store)
    assert first.start()
    first.write()
    first.stop()
    base = dc.folder(data_root)
    (base / "v000002.tmp").mkdir()             # killed while writing
    (base / "v000003").mkdir()                 # killed after the rename, before the pointer
    second = dc.DiskCatalogue(store)
    assert second.start()
    try:
        assert sorted(p.name for p in base.iterdir() if p.is_dir()) == ["v000001"]
        assert dc.pointed(data_root) == 1
        assert second.write() == 2
    finally:
        second.stop()


def test_one_writer_per_data_root(store, writer) -> None:
    other = dc.DiskCatalogue(store)
    assert not other.start()
    assert other.write() is None


def test_a_pointer_of_another_format_names_nothing(data_root: Path) -> None:
    base = dc.folder(data_root)
    base.mkdir(parents=True)
    (base / "current.json").write_text(json.dumps({"format": 99, "version": 3}), encoding="utf-8")
    assert dc.pointed(data_root) is None


def test_the_store_tells_its_writer_after_a_publication(data_root: Path) -> None:
    make_chat(data_root, "ALPHA", "cc-00000001", _turns(2))
    store = ViewStore(data_root)
    woken = []

    class Writer:
        def wake(self):
            woken.append(1)

    store.rebuild()
    store.disk_catalogue = Writer()
    make_chat(data_root, "ALPHA", "cc-00000001", _turns(3))
    store.rebuild()
    assert woken
    assert not os.path.exists(dc.folder(data_root)), "a store without the server writes nothing"


def test_a_burst_of_publications_writes_one_version_after_the_quiet(store, data_root: Path, monkeypatch) -> None:
    """171 rebuilds an hour on his server would mean ~4 GB of writes an hour:
    a version waits for QUIET_S without a publication and MIN_INTERVAL_S
    since the last one."""
    import time as clock

    monkeypatch.setattr(dc, "QUIET_S", 0.3)
    monkeypatch.setattr(dc, "MIN_INTERVAL_S", 0.0)
    w = dc.DiskCatalogue(store)
    assert w.start()
    try:
        for _ in range(5):
            w.wake()
            clock.sleep(0.1)
        assert w.written == 0, "still inside the quiet"
        deadline = clock.monotonic() + 5
        while w.written == 0 and clock.monotonic() < deadline:
            clock.sleep(0.05)
        assert w.written == 1
        clock.sleep(0.5)
        assert w.written == 1, "one burst, one version"
    finally:
        w.stop()


def test_versions_keep_their_minimum_interval(store, monkeypatch) -> None:
    monkeypatch.setattr(dc, "QUIET_S", 0.0)
    monkeypatch.setattr(dc, "MIN_INTERVAL_S", 300.0)
    w = dc.DiskCatalogue(store)
    assert w.start()
    try:
        w.write()
        w.wake()
        assert w._due_in() > 290
    finally:
        w._dirty = False
        w.stop()


def test_a_clean_stop_writes_the_publication_still_waiting(store, data_root: Path, monkeypatch) -> None:
    monkeypatch.setattr(dc, "QUIET_S", 3600.0)
    w = dc.DiskCatalogue(store)
    assert w.start()
    w.wake()
    w.stop()
    assert w.written == 1 and dc.pointed(data_root) == 1


# -- step 2: the start loads the pointed version when nothing moved -------


def _catalogue(con) -> dict[str, tuple[list, list]]:
    names = [r[0] for r in con.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'main' "
        "AND table_type = 'BASE TABLE' AND table_name NOT LIKE '\\_sp\\_%' ESCAPE '\\' "
        "AND table_name NOT LIKE '%\\_\\_n' ESCAPE '\\' ORDER BY 1").fetchall()]
    return {n: ([tuple(r[:2]) for r in con.execute(f'DESCRIBE "{n}"').fetchall()], _rows(con, f'SELECT * FROM "{n}"'))
            for n in names}


def _fresh(data_root: Path) -> ViewStore:
    return ViewStore(data_root, build=False)


def test_the_start_check_signatures_equal_a_builds(store) -> None:
    sigs, chats_sig = store.source_sigs(store._discover_projects())
    assert sigs == store._sigs and chats_sig == store._chats_sig


def test_a_start_loads_what_was_written_when_nothing_moved(store, writer, data_root: Path) -> None:
    writer.write()
    loaded = _fresh(data_root)
    assert dc.load(loaded)
    assert _catalogue(loaded._con) == _catalogue(store._con)
    assert loaded.agents() == store.agents()
    assert loaded._sigs == store._sigs and loaded.load_errors == store.load_errors
    assert loaded.query("SELECT count(*) AS n FROM sessions") == store.query("SELECT count(*) AS n FROM sessions")


@pytest.mark.parametrize("move", ["a chat", "a csv", "a new chat"])
def test_anything_moved_means_a_build(store, writer, data_root: Path, move: str) -> None:
    writer.write()
    if move == "a chat":
        make_chat(data_root, "ALPHA", "cc-00000001", _turns(4))
    elif move == "a new chat":
        make_chat(data_root, "ALPHA", "cc-00000009", _turns(1))
    else:
        scans = store._scans_csv()
        scans.parent.mkdir(parents=True, exist_ok=True)
        with open(scans, "a", encoding="utf-8") as fh:
            fh.write("")
        os.utime(scans, ns=(1, 1))
    loaded = _fresh(data_root)
    assert not dc.load(loaded)
    assert loaded._published.revision == 0, "nothing published: the caller builds"


def test_a_version_written_by_other_code_is_not_loaded(store, writer, data_root: Path, monkeypatch) -> None:
    """Same files, an updated server: its tables may have other columns or
    meanings, so it builds."""
    writer.write()
    assert dc.load(_fresh(data_root)), "the same code loads it"
    monkeypatch.setattr(dc, "_CODE", "another release")
    loaded = _fresh(data_root)
    assert not dc.load(loaded)
    assert loaded._published.revision == 0


def test_the_code_fingerprint_follows_the_sources(monkeypatch, tmp_path: Path) -> None:
    first = dc.code_fingerprint()
    assert first == dc.code_fingerprint(), "read once, stable"
    fake = tmp_path / "backend"
    fake.mkdir()
    (fake / "disk_catalogue.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(dc, "__file__", str(fake / "disk_catalogue.py"))
    monkeypatch.setattr(dc, "_CODE", None)
    one = dc.code_fingerprint()
    (fake / "disk_catalogue.py").write_text("x = 2\n", encoding="utf-8")
    monkeypatch.setattr(dc, "_CODE", None)
    assert dc.code_fingerprint() not in (one, first)


@pytest.mark.parametrize("damage", ["size", "missing", "schema", "step 1 manifest", "pointer"])
def test_a_version_this_code_cannot_trust_means_a_build(store, writer, data_root: Path, damage: str) -> None:
    number = writer.write()
    version = dc.folder(data_root) / f"v{number:06d}"
    manifest_path = version / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if damage == "size":
        with open(version / "sessions.parquet", "ab") as fh:
            fh.write(b"x")
    elif damage == "missing":
        (version / "sessions.parquet").unlink()
    elif damage == "schema":
        manifest["schema"] = dc.SCHEMA + 1
    elif damage == "step 1 manifest":
        del manifest["sizes"]
    else:
        (dc.folder(data_root) / "current.json").write_text('{"format": 1, "version": 99}', encoding="utf-8")
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    assert not dc.load(_fresh(data_root))


def test_the_warm_build_after_a_load_changes_nothing_and_later_builds_are_partial(
        store, writer, data_root: Path) -> None:
    writer.write()
    loaded = _fresh(data_root)
    assert dc.load(loaded)
    assert loaded.parsed_sessions() == []
    before = _catalogue(loaded._con)
    loaded.warm()
    assert loaded.parsed_sessions(), "the chats are parsed"
    assert _catalogue(loaded._con) == before
    # A chat moves: the watcher's partial build, then a cold build of the same files.
    make_chat(data_root, "ALPHA", "cc-00000001", _turns(6))
    chat = next(p for p in data_root.rglob("cc-00000001") if (p / "chat.md").is_file())
    loaded.note_chat_changed(chat)
    walks = []
    real = loaded._rebuild_inner

    def spy() -> None:
        walks.append(loaded._partial)
        real()

    loaded._rebuild_inner = spy  # type: ignore[method-assign]
    loaded.rebuild(partial_ok=True)
    assert walks == [{chat}], "only the moved chat is read"
    assert _catalogue(loaded._con) == _catalogue(ViewStore(data_root)._con)


def test_the_server_opens_a_root_from_disk_and_warms_it(store, writer, data_root: Path) -> None:
    from backend import server

    writer.write()
    opened = server._open_store(data_root)
    assert opened._published.revision >= 1
    for thread in [t for t in __import__("threading").enumerate() if t.name == "sp-catalogue-warm"]:
        thread.join(20)   # the warm build's swap ends before the tables are read
    assert opened.parsed_sessions()
    assert _catalogue(opened._con) == _catalogue(store._con)


# -- Windows fsync, the end of the process ---------------------------------


def test_versions_are_fsynced_through_a_handle_that_may_write(store, writer, data_root: Path, monkeypatch) -> None:
    """Windows' fsync fails with EBADF on a handle opened read-only."""
    import errno

    real = os.fsync
    modes = []

    def windows_fsync(fd: int) -> None:
        if os.name != "nt":
            import fcntl
            mode = fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE
            modes.append(mode)
            if mode == os.O_RDONLY:
                raise OSError(errno.EBADF, "Bad file descriptor")
        real(fd)

    monkeypatch.setattr(dc.os, "fsync", windows_fsync)
    assert writer.write() == 1
    assert dc.load(_fresh(data_root))


_EXIT_SCRIPT = r'''
import sys, threading, time
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from backend import disk_catalogue as dc
from backend.db import ViewStore

store = ViewStore(Path(sys.argv[2]))
# A table big enough that its COPY is still running when the interpreter exits.
store._con.execute("CREATE TABLE big AS SELECT range AS i, md5(range::VARCHAR) AS s FROM range(4000000)")
writer = dc.DiskCatalogue(store)
assert writer.start()
writer.wake()
# The server stopped from a daemon thread (uvicorn in a test): its stop writes
# the last version while the main thread ends.
threading.Thread(target=writer.stop, daemon=True).start()
time.sleep(0.3)
print("main ends", flush=True)
'''


def test_the_process_ends_cleanly_while_a_version_is_written(data_root: Path) -> None:
    """A daemon thread inside DuckDB at interpreter exit aborts the process
    («terminate called without an active exception», 134): the exit waits
    for the write under way."""
    import subprocess
    import sys

    make_chat(data_root, "ALPHA", "cc-00000001", _turns(2))
    backend = Path(dc.__file__).resolve().parents[1]
    r = subprocess.run([sys.executable, "-c", _EXIT_SCRIPT, str(backend), str(data_root)],
                       capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, (r.returncode, r.stderr[-1500:])
    assert dc.pointed(data_root) == 1, "the stop's version was finished, not cut"
