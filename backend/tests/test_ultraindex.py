"""The index over the Ultra-log (backend/ultraindex.py), on invented segments only."""

from __future__ import annotations

import gzip
import json
import os
import re
import signal
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Sequence
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from types import SimpleNamespace

import duckdb
import pytest

from watchdog.events import DirCreatedEvent, FileCreatedEvent, FileModifiedEvent

from backend import backup, ultraindex, ultralog, ultramarts
from backend import ultraindex_schema as schema
from backend.db import ViewStore
from backend.hookshared import lock_file
from backend.watcher import DebouncedHandler

BACKEND = Path(__file__).resolve().parents[1]
START = 1_700_000_000.0                 # any moment: nothing here depends on the day
HOME = "/home/somebody/data"            # a path the index must not keep
TRIES, PAUSE_S = 1200, 0.05            # how often a test looks for what it waits for, before it fails and names it
CHILD_S = 300                           # a child process that runs longer is stopped, and its test fails
A, B, C = "a" * 31 + "1", "b" * 31 + "2", "c" * 31 + "3"


def write(root: Path, number: int, pid: int, rows: Sequence[dict | str], *, sealed: bool = True) -> Path:
    """A segment as the recorder names it, `number` hours after the first."""
    root.mkdir(parents=True, exist_ok=True)
    name = f"segment-20231115T{number:02d}0000.000000Z-{pid}-{number:032x}.jsonl"
    data = "".join((row if isinstance(row, str) else json.dumps(row)) + "\n" for row in rows).encode()
    path = root / (name + (".gz" if sealed else ""))
    path.write_bytes(gzip.compress(data, mtime=0) if sealed else data)
    return path


def request(at: float, trace: str, ms: float, route: str = "/api/x", **more) -> dict:
    return {"kind": "request", "ts": at, "trace": trace, "method": "GET", "route": route, "status": 200, "complete": True, "ms": ms,
            "view_wait_ms": 0, "view_hold_ms": 0, "file_lock_wait_ms": 0, **more}


def log(at: float, message: str, logger: str = "sp.server", level: str = "INFO") -> dict:
    return {"kind": "log", "ts": at, "level": level, "logger": logger, "message": message}


def started(at: float) -> dict:
    return log(at, "Application startup complete.", "uvicorn.error")


def watched(at: float, path: str, mask: str = "IN_MODIFY") -> dict:
    return log(at, f"in-event <InotifyEvent: src_path=b'{path}', wd=3, mask={mask}, cookie=0, name='{path.rsplit('/', 1)[1]}'>",
               "watchdog.observers.inotify_buffer", "DEBUG")


def life(at: float, ms: float, calls: int = 12, owner: str = "/api/x") -> list[dict]:
    """A start, and after its first ten minutes requests of one price."""
    return [started(at)] + [request(at + 700 + i, f"{int(at) + i:032x}", ms, owner) for i in range(calls)]


def segments(root: Path) -> None:
    """Four segments of three server lives, with every kind of record that is written today."""
    stage = {"stage": "derive", "started_ms": 1.0, "finished_ms": 40.0, "wall_ms": 39.123, "thread_cpu_ms": 12.5}
    write(root, 1, 11, life(START, 50) + [
        request(START + 900, A, 400, view_wait_ms=3.5, worker={"queued_ms": 1, "entered_ms": 4, "thread_cpu_ms": 30}, rebuild_stages=[stage]),
        {"kind": "subprocess", "ts": START + 900.002, "trace": A, "executable": "tmux", "phase": "spawn", "ms": 2.0},
        {"kind": "subprocess", "ts": START + 900.010, "trace": A, "executable": "tmux", "phase": "exit", "ms": 10.0, "status": 0},
        {"kind": "tmux", "ts": START + 900.0101, "trace": A, "operation": "list-panes", "ms": 11.0, "status": 0},
        watched(START + 901, f"{HOME}/monitor/monitor.sqlite-wal"), watched(START + 902, f"{HOME}/tasks.csv"),
        watched(START + 903, f"{HOME}/projects/secret-name/chats/cc-0123abcd/chat.md"),
        watched(START + 904, f"{HOME}/My private title.md"), watched(START + 905, f"{HOME}/.catalogue/v000012.tmp/sessions.parquet"),
    ])
    write(root, 2, 11, [
        # The same stage again, in a request that ends in the next segment.
        request(START + 3700, B, 500, rebuild_stages=[{**stage, "finished_ms": 40.0004}]),
        {"kind": "loop", "ts": START + 3701, "operation": "pings", "ms": 5.0, "failed": False},
        {"kind": "delivery", "ts": START + 3702, "trace": B, "ms": 9.0, "delivered": False, "reason": "busy", "attempt": 2, "stages": {"meta": 4.0, "ledger": 1.0}},
        {"kind": "resources", "ts": START + 3703, "source": "monitor", "cpu_pct": 40.0, "process_cpu_pct": 5.0, "rss_bytes": 1e9},
        {"kind": "resources", "ts": START + 3704, "source": "server_minute", "rss_mb": 900.0, "threads": 41, "open_files": 30, "python_threads": {"MainThread": 1}},
        log(START + 3705, "catalogue version written", "sp.catalogue"), log(START + 3706, f"watching {HOME} (recursive=True)", "sp.watcher"),
    ])
    write(root, 3, 22, life(START + 7200, 60))
    write(root, 4, 33, life(START + 14400, 70))


def content(path: Path) -> dict[str, tuple[int, int]]:
    """Rows and an order-free checksum of every table; the segment's number, its moment and its price are the run's own."""
    out = {}
    with ultraindex.reader(path) as db:
        columns = set(db.execute("SELECT table_name, column_name FROM duckdb_columns() WHERE NOT internal").fetchall())
        for table in sorted(ultraindex._tables(db)):
            own = [c for c in ("segment_id", "indexed_at_us", "index_ms") if (table, c) in columns]
            left_out = f" EXCLUDE ({', '.join(own)})" if own else ""
            row = db.execute(f"SELECT count(*), coalesce(sum(CAST(hash(x)>>8 AS HUGEINT)), 0) FROM (SELECT *{left_out} FROM {table}) x").fetchone()
            assert row is not None
            out[table] = (row[0], int(row[1]))
    return out


def rows(path: Path, sql: str) -> list[tuple]:
    with ultraindex.reader(path) as db:
        return db.execute(sql).fetchall()


def listing(folder: Path) -> list[tuple]:
    return sorted((p.name, p.stat().st_size, p.stat().st_mtime_ns, p.read_bytes()) for p in folder.iterdir())


def test_an_index_grown_by_segments_equals_one_built_at_once(tmp_path):
    root, whole, grown, backwards = tmp_path / "ultralog", tmp_path / "a/i.duckdb", tmp_path / "b/i.duckdb", tmp_path / "c/i.duckdb"
    segments(root)
    assert len(ultraindex.update(root, whole).added) == 4
    for number in range(1, 5):
        assert len(ultraindex.update(root, grown, limit=1).added) == 1, number
    # A segment that an older process left open can be sealed after the newer ones.
    late = tmp_path / "late"
    late.mkdir()
    for path in sorted(root.iterdir(), reverse=True):
        (late / path.name).write_bytes(path.read_bytes())
        ultraindex.update(late, backwards)
    assert content(whole) == content(grown) == content(backwards)
    assert content(whole)["work_events"][0] > 40 and content(whole)["fs_events"][0] == 5
    assert ultraindex.update(root, whole).added == []
    before = content(whole)
    ultraindex.rebuild(root, whole)
    assert content(whole) == before


@pytest.mark.skipif(not hasattr(signal, "SIGKILL"), reason="no SIGKILL on Windows")
@pytest.mark.parametrize("step", [1, len(schema.STEPS) - 1])
def test_a_build_killed_inside_a_segment_leaves_no_part_of_it(tmp_path, step):
    root, whole, killed = tmp_path / "ultralog", tmp_path / "a/i.duckdb", tmp_path / "b/i.duckdb"
    segments(root)
    ultraindex.update(root, whole)
    code = textwrap.dedent("""
        import os, signal, sys
        from pathlib import Path
        from backend import ultraindex, ultraindex_schema
        ran = ultraindex._run_step
        count = 0
        def step(db, text, values):
            global count
            ran(db, text, values)
            count += 1
            if count == 2 * len(ultraindex_schema.STEPS) + int(sys.argv[3]):
                os.kill(os.getpid(), signal.SIGKILL)
        ultraindex._run_step = step
        ultraindex.update(Path(sys.argv[1]), Path(sys.argv[2]))
    """)
    child = subprocess.run([sys.executable, "-c", code, str(root), str(killed), str(step)], cwd=BACKEND, capture_output=True, text=True, timeout=CHILD_S)
    assert child.returncode == -signal.SIGKILL, child.stderr
    assert rows(killed, "SELECT count(*) FROM index_segments") == [(2,)]
    for table in schema.SEGMENT_TABLES:
        assert rows(killed, f"SELECT count(*) FROM {table} WHERE segment_id NOT IN (SELECT segment_id FROM index_segments)") == [(0,)], table
    assert len(ultraindex.update(root, killed).added) == 2
    assert content(killed) == content(whole)


def test_the_archive_is_only_read(tmp_path):
    root, path = tmp_path / "ultralog", tmp_path / "analytics/index.duckdb"
    segments(root)
    write(root, 5, 33, [request(START + 14500, A, 5)], sealed=False)
    write(root, 6, 33, [request(START + 14600, B, 5), '{"kind": "request", "ts": 17'])
    before, folder = listing(root), root.stat().st_mtime_ns
    ultraindex.update(root, path)
    with ultraindex.fresh(root, path):
        pass
    ultraindex.rebuild(root, path)
    assert listing(root) == before and root.stat().st_mtime_ns == folder


def test_a_segment_sealed_while_it_is_read_is_there_once(tmp_path, monkeypatch):
    root, path = tmp_path / "ultralog", tmp_path / "analytics/index.duckdb"
    segments(root)
    open_one = write(root, 5, 33, [request(START + 14500, A.replace("a", "e"), 5), '{"kind": "requ'], sealed=False)
    open_one.write_bytes(open_one.read_bytes().removesuffix(b"\n"))      # the writer is in the middle of a line
    ultraindex.update(root, path)
    count = "SELECT count(*) FROM {} WHERE work_id=" + str(int("e" * 16, 16))
    assert rows(path, count.format("work_events")) == [(0,)]

    listed = ultralog.segments
    def sealed_after_the_listing(folder):
        found = listed(folder)
        if open_one.exists():
            ultralog._compress(open_one)
        return found
    monkeypatch.setattr(ultralog, "segments", sealed_after_the_listing)
    with ultraindex.fresh(root, path) as db:                            # listed open, gone when it is opened
        assert db.execute(count.format("now_work_events")).fetchall() == [(1,)]
    assert not open_one.exists()

    both = open_one.with_name(open_one.name + ".gz")
    open_one.write_bytes(gzip.decompress(both.read_bytes()))            # the moment both files are there
    for _ in range(2):
        ultraindex.update(root, path)
        assert rows(path, count.format("work_events")) == [(1,)]
        with ultraindex.fresh(root, path) as db:                        # the index has it: not read again
            assert db.execute(count.format("now_work_events")).fetchall() == [(1,)]


def test_the_open_segment_is_read_without_entering_the_index(tmp_path):
    root, path = tmp_path / "ultralog", tmp_path / "analytics/index.duckdb"
    segments(root)
    ultraindex.update(root, path)
    before = content(path)
    write(root, 5, 33, [request(START + 16000, C, 5), watched(START + 16001, "/elsewhere/a.csv")], sealed=False)
    with ultraindex.fresh(root, path) as db:
        assert db.execute("SELECT max(ended_at_us) FROM now_work_events").fetchall() == [(int((START + 16000) * 1e6),)]
        assert db.execute("SELECT count(*) FROM now_fs_events").fetchall() == [(6,)]
    assert content(path) == before


def test_a_line_cut_anywhere_is_left_out_and_the_whole_ones_stay(tmp_path):
    """The writer can be in the middle of a line at any byte: inside a name, a string, an escape or a letter."""
    root, path = tmp_path / "ultralog", tmp_path / "analytics/index.duckdb"
    segments(root)
    ultraindex.update(root, path)
    last = json.dumps({**request(START + 16001, B, 7), "owner": 'я "é" \\ 語', "waits": [{"wait_kind": "lock", "wait_ms": 1.5}]}, ensure_ascii=False).encode()
    letter = last.index("語".encode())
    cuts = {1, 2, 9, len(last) - 1, last.index(b'"trace": "') + 14, last.index(b"16001") + 2, last.index(b"\\\\") + 1, letter + 1, letter + 2,
            last.index("я".encode()) + 1, last.index(b"1.5") + 1, *range(3, len(last), 17)}
    whole = [request(START + 16000 + i / 10, f"{i:032x}", 5) for i in range(3)]
    open_one = write(root, 5, 33, whole, sealed=False)
    lines = open_one.read_bytes()
    db = duckdb.connect()
    for cut in sorted(cuts):
        open_one.write_bytes(lines + last[:cut])
        assert ultraindex._load(db, open_one) == (3, 1), last[:cut]
        assert db.execute("SELECT ts FROM raw ORDER BY ts").fetchall() == [(row["ts"],) for row in whole], last[:cut]
    open_one.write_bytes(lines + last)                                  # all of it but the end of the line
    assert ultraindex._load(db, open_one) == (4, 0)
    db.close()
    open_one.write_bytes(lines + last[:letter + 1])
    with ultraindex.fresh(root, path) as db:
        assert db.execute(f"SELECT count(*) FROM now_work_events WHERE ended_at_us>={int((START + 16000) * 1e6)}").fetchall() == [(3,)]


def test_the_newest_minutes_are_read_beside_the_writer_and_nothing_is_written(tmp_path, monkeypatch):
    root, path = tmp_path / "ultralog", tmp_path / "analytics/index.duckdb"
    segments(root)
    ultraindex.update(root, path)
    open_one = write(root, 5, 33, [request(START + 16000, C, 5)], sealed=False)
    before = listing(root), listing(path.parent)
    seen: list[object] = []
    names: set[str] = set()
    together = threading.Barrier(2)
    load = ultraindex._load

    def watched_load(db, source):
        names.update(p.name for folder in (root, path.parent) for p in folder.iterdir())
        return load(db, source)
    monkeypatch.setattr(ultraindex, "_load", watched_load)

    def ask() -> None:
        try:
            for _ in range(3):
                together.wait(timeout=CHILD_S)
                with ultraindex.fresh(root, path) as db:
                    seen.append(db.execute(f"SELECT count(*) FROM now_work_events WHERE work_id={int(C[:16], 16)}").fetchall())
        except BaseException as exc:                                    # shown by the assertion below
            seen.append(exc)
            together.abort()

    with open(open_one, "ab"):                                          # as the recorder holds it
        threads = [threading.Thread(target=ask) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=CHILD_S)
    assert seen == [[(1,)]] * 6
    assert names == {row[0] for folder in before for row in folder}     # no file came and went meanwhile
    assert (listing(root), listing(path.parent)) == before


def test_a_segment_that_is_gone_under_both_names_is_passed_over(tmp_path, monkeypatch):
    root, path = tmp_path / "ultralog", tmp_path / "analytics/index.duckdb"
    segments(root)
    ultraindex.update(root, path)
    gone = ultralog.Segment("segment-gone.jsonl", 1, root / "segment-gone.jsonl")
    monkeypatch.setattr(ultralog, "segments", lambda _root: [gone])
    with ultraindex.fresh(root, path) as db:
        assert db.execute("SELECT count(*) FROM temp.main.work_events").fetchall() == [(0,)]


@pytest.mark.parametrize("folder", [PurePosixPath("/srv/data"), PureWindowsPath("/srv/data"), PureWindowsPath("C:\\srv\\data"), PurePosixPath("/srv/данные")])
def test_the_data_folder_is_looked_for_as_the_watcher_writes_it(folder: PurePath):
    """Python prints the bytes of a path in those lines; ``/`` is what separates it, whatever system reads the log."""
    line = repr(folder.as_posix().encode() + b"/tasks.csv")[2:-1]
    assert line.removeprefix(ultraindex._path_prefix(folder)) == "tasks.csv"


def test_a_change_is_told_without_the_monitors_own_file_in_the_segment(tmp_path):
    root, path = tmp_path / "ultralog", tmp_path / "index/index.duckdb"
    write(root, 1, 11, [watched(START, f"{HOME}/tasks.csv"), watched(START + 1, f"{HOME}/{ultraindex.JOURNAL}"), watched(START + 2, "/elsewhere/tasks.csv")])
    ultraindex.update(root, path, data_root=Path(HOME))
    assert rows(path, "SELECT area, name, is_record_change FROM fs_events ORDER BY at_us") == [
        ("ledgers", "tasks.csv", True), ("other", "other*.jsonl", False), ("other", "tasks.csv", False)]


def test_a_file_has_one_name_in_the_index_and_in_the_records():
    secret = "an invented secret"
    suffixes = schema._SUFFIXES.partition("(?:")[2].partition(")")[0].split("|")
    kinds = {
        "input-t0000aaaa.lock": "input-t*.lock", "deliver-t0000aaaa.lock": "deliver-t*.lock", f"prog-{secret}.lock": "prog-*.lock",
        "cc-0000aaaa.lock": "chat-*.lock", f".claude-code-{secret}.tmp": ".claude-code-*.tmp", f"claude-code-{secret}.json": "claude-code-*.json",
        "tmp_pack_0aB": "tmp_pack_*", "tmp_obj_0aB": "tmp_pack_*", "tmp_idx_0aB": "tmp_pack_*", f"pack-{secret}.idx": "pack-*",
    }
    theirs = {
        "": "(folder)", "manifest.json": "manifest.json", "manifest.json.lock": "other*.lock", "tasks.csv.lock.lock": "other*.lock",
        secret: "other*", f"x.{secret}": "other*", f"{secret}.CSV": "other*", "TASKS.CSV": "other*", f"{secret}.csv\n": "other*",
        "tasks.csv\n": "other*", f"input-t{secret}\nx.lock": "other*.lock", f"{secret} chat.md": "other*.md", ".csv": "other*.csv",
    }
    expected = {
        **{name: name for known in schema.KNOWN_FILES for name in (known, known + ".lock")}, **kinds, **theirs,
        **{f"{secret}.{suffix}": f"other*.{suffix}" for suffix in suffixes},
    }
    every = {label for _, label in schema._NAME_KINDS} | {f"other*.{suffix}" for suffix in suffixes} | schema.KNOWN_FILES
    assert len(suffixes) > 9 and every | {"(folder)", "manifest.json", "other*"} <= set(expected.values()), "no branch is left out"
    with duckdb.connect() as db:
        for area in ("", "other", "catalogue"):
            told = dict(db.execute(f"SELECT base, {schema._name_sql()} FROM (SELECT unnest($names) AS base, $area AS area)",
                                   {"names": list(expected), "area": area}).fetchall())
            assert told == {name: schema.name_told(name, area) for name in expected}
            if area != "catalogue":     # its tables are files that only DuckDB opens, named by the server
                assert told == expected
    assert schema.name_told("sessions.parquet", "catalogue") == "sessions.parquet"


def zone_forms(hours: int) -> str:
    return rf"(?<![\d.]){hours * 3600}(?:000|000000)?(?![\d.])|\b{hours}\s*\*\s*3_?600\b|[+-]{hours:02d}:?00\b"


def test_neither_the_queries_nor_the_index_hold_a_time_zone_or_a_path(tmp_path):
    root, path = tmp_path / "ultralog", tmp_path / "analytics/index.duckdb"
    segments(root)
    ultraindex.update(root, path, data_root=Path("/home/somebody/else"))
    texts = [(BACKEND / "backend" / name).read_text(encoding="utf-8") for name in ("ultraindex.py", "ultraindex_schema.py")]
    for text in texts:
        assert not re.search(r"/home/|/Users/|[A-Z]:\\\\Users", text)
        # START_TAKES_AT_MOST_S and the lives' minutes are durations, one hour at most: no offset of 2 to 14 hours.
        for hours in range(2, 15):
            assert not re.search(zone_forms(hours), text), hours
        assert not re.search(r"AT TIME ZONE|SET TimeZone|timezone\(|TIMESTAMPTZ|current_date|strftime", text, re.IGNORECASE)
    with ultraindex.reader(path) as db:
        for table, column in db.execute("SELECT table_name, column_name FROM duckdb_columns() WHERE NOT internal AND data_type LIKE 'VARCHAR%'").fetchall():
            for (value,) in db.execute(f"SELECT DISTINCT CAST({column} AS VARCHAR) FROM {table} WHERE {column} IS NOT NULL").fetchall():
                assert "/home" not in value and "somebody" not in value and "secret" not in value and "private" not in value, (table, column)
        assert db.execute("SELECT count(*) FROM duckdb_columns() WHERE NOT internal AND data_type LIKE 'TIME%'").fetchall() == [(0,)]
        names = {r[0] for r in db.execute("SELECT name FROM fs_events").fetchall()}
    assert names == {"monitor.sqlite-wal", "tasks.csv", "chat.md", "other*.md", "sessions.parquet"}
    assert b"somebody" not in path.read_bytes()


def test_what_a_record_leaves_out_is_null_and_what_nobody_knows_is_passed_over(tmp_path):
    root, path = tmp_path / "ultralog", tmp_path / "index/index.duckdb"
    write(root, 1, 11, [
        started(START), request(START + 1, A, 10, field_of_a_later_wave={"deep": [1, {"x": None}]}),
        {"kind": "a kind of a later wave", "ts": START + 2, "ms": 4},
        {"kind": "request", "schema": 1, "ts": START + 3, "work": B, "work_kind": "request", "owner": "tabs:read", "method": "GET", "route": "/api/x", "ms": 20, "cpu_ms": 0,
         "read_logical_bytes": 0, "lock_wait_ms": 6, "file_wait_ms": 0, "waits": [{"wait_kind": "lock", "resource": "view", "holder_work": A, "holder_owner": "db:build", "wait_ms": 6, "started_ms": 4}]},
    ])
    ultraindex.update(root, path)
    measured = "cpu_ms, cpu_scope, pool_queue_ms, notify_wait_ms, runq_ms, read_logical_bytes, cause_work_id, owner"
    assert rows(path, f"SELECT {measured} FROM work_events ORDER BY ended_at_us") == [
        (None,) * 8, (0.0, "work", None, None, None, 0, None, "tabs:read")]
    assert rows(path, "SELECT owner_key, slice, is_partial FROM work_events") == [("GET /api/x", 0, False)] * 2
    # The work began 20 ms before START + 3, and this wait 4 ms after that.
    assert rows(path, "SELECT work_id, holder_work_id, resource, wait_ms, wait_started_us FROM wait_edges") == [
        (int(B[:16], 16), int(A[:16], 16), "view", 6.0, int(START * 1e6) + 2_984_000)]
    assert rows(path, "SELECT lock_wait_ms, file_wait_ms FROM work_events ORDER BY ended_at_us") == [(None, None), (6.0, 0.0)]


def test_the_slices_of_a_long_work_are_one_work(tmp_path):
    root, path = tmp_path / "ultralog", tmp_path / "index/index.duckdb"
    slices = [{"kind": "work", "schema": 1, "ts": START + 60 * (i + 1), "work": A, "work_kind": "task", "owner": "hub:socket", "slice": i, "partial": i < 9, "ms": 60000,
               "cpu_ms": 100, "write_physical_bytes": 1000, "children_open_count": i, **({"result": "ok"} if i == 9 else {})} for i in range(10)]
    still = [{**slices[i], "work": B} for i in range(3)]
    write(root, 1, 11, [{"kind": "start", "ts": START, "version": "v7", "cpu_count": 8}, started(START + 5), *slices[:4], *still])
    write(root, 2, 11, slices[4:])
    ultraindex.update(root, path)
    assert rows(path, "SELECT count(*), count(DISTINCT (work_id, slice)), count(*) FILTER (NOT is_partial) FROM work_events") == [(13, 13, 1)]
    assert rows(path, f"SELECT ms, cpu_ms, write_physical_bytes, children_open_count, result, is_partial FROM ({schema.works_sql()}) ORDER BY ms") == [
        (180000.0, 300.0, 3000, 2, None, True), (600000.0, 1000.0, 10000, 9, "ok", False)]
    # The start record and the log line are one start, and the version is reached from the work.
    assert rows(path, f"SELECT DISTINCT code_version, start_us FROM ({schema.versions_sql()})") == [("v7", int(START * 1e6))]


def test_a_work_has_the_version_of_its_own_life_while_that_is_still_open(tmp_path):
    """The start of the running life is only in the open segment, that of the life before only in the index."""
    root, path = tmp_path / "ultralog", tmp_path / "index/index.duckdb"
    for number, (work, version) in enumerate(((A, "v1"), (B, "v2"))):
        at = START + 3600 * number
        write(root, number + 1, 11, [{"kind": "start", "ts": at + 5, "started_ts": at, "version": version, "ms": 5000}, request(at + 10, work, 5)], sealed=number == 0)
    ultraindex.update(root, path)
    lives = [("v1", int(START * 1e6)), ("v2", int((START + 3600) * 1e6))]
    with ultraindex.fresh(root, path) as db:
        assert db.execute(f"SELECT code_version, start_us FROM ({schema.versions_sql('now_work_events', 'now_server_starts')}) ORDER BY ended_at_us").fetchall() == lives
        ultramarts.prepare(db, tmp_path / "data", until_us=round((START + 9000) * 1e6))
        assert db.execute("SELECT code_version, started_at_us FROM lives ORDER BY started_at_us").fetchall() == lives      # what the marts ask


def test_records_of_the_later_waves_have_their_tables(tmp_path):
    root, path = tmp_path / "ultralog", tmp_path / "index/index.duckdb"
    hist = [0] * 15
    hist[2], hist[11] = 40, 2
    write(root, 1, 11, [
        {"kind": "open_works", "ts": START, "works": [{"work": A, "owner": "m:f", "age_ms": 70000, "waiting_kind": "lock", "waiting_on_work": B}], "works_cut_count": 0},
        {"kind": "ws", "ts": START, "work": A, "phase": "first_frame", "route": "/ws/terminal/{sid}", "first_frame_ms": 80},
        {"kind": "snapshot", "ts": START, "version": "v7", "span_s": 60, "rss_bytes": 5, "chats_count": 7, "gc_collections_count": [3, 2, 1],
         "threads": [{"name": "sysmon", "thread_kind": "own", "cpu_ms": 4, "in_work_cpu_ms": 1}]},
        {"kind": "cpu", "ts": START, "span_s": 10, "samples_count": 5, "mode": "cpu", "lag_ms": {"p50": 1, "p95": 2, "max": 3}, "frames": {"1": "a:b", "2": "c:d"},
         "stacks": [{"work": A, "owner": "m:f", "frames": ["1", "2"], "weight_ms": 9}]},
        {"kind": "client", "schema": 1, "ts": START + 4, "t": int(START // 60 * 60), "where": "window",
         "routes": {"/kanban": {"active_ms": 5000, "frames": 300, "frames_over_50": 4, "frames_over_200": 2, "frame_max_ms": 340,
                                "longtasks": 3, "longtask_ms": 620, "longtask_max_ms": 280}},
         "api": {"/api/tasks/{task_id}": {"n": 3, "ms": 90, "max": 60, "failed": 1}},
         "longtasks": {"n": 3, "max": 280, "ms": 620}, "frames": {"scroll": {"h": hist, "max": 240}},
         "errors": {"js": 0, "fetch": 1}, "mem": {"heap": 1000, "heap_limit": 9000, "app_kb": 70}, "self": {"ms": 1.5, "events": 0}},
        {"kind": "reread", "ts": START, "span_s": 10, "rows": [{"work_owner": "m:f", "file": "chat.md", "opens_count": 3, "unchanged_opens_count": 2, "files_count": 1, "unchanged_bytes": 10}]},
        {"kind": "subprocess", "ts": START, "work": A, "executable": "git", "operation": "status", "phase": "exit", "ms": 5, "exit_code": 0, "cpu_user_ms": 2, "io_missed": True},
    ])
    write(root, 2, 11, [
        {"kind": "client", "schema": 1, "ts": START + 65, "t": int(START // 60 * 60) + 60, "where": "browser",
         "routes": {"/term": {"active_ms": 1200, "frames": 80, "frame_max_ms": 30}}},
    ], sealed=False)
    ultraindex.update(root, path)
    assert schema.VERSION == 6
    a, b = int(A[:16], 16), int(B[:16], 16)
    minute_us = int(START // 60 * 60) * 1_000_000
    assert rows(path, "SELECT work_id, age_ms, waiting_kind, waiting_on_work_id, cpu_ms FROM open_works") == [(a, 70000, "lock", b, None)]
    assert rows(path, "SELECT work_id, phase, first_frame_ms, ms FROM ws_events") == [(a, "first_frame", 80.0, None)]
    assert rows(path, "SELECT code_version, span_ms, chats_count, gc_collections_count, threads_count FROM server_snapshots") == [("v7", 60000.0, 7, [3, 2, 1], None)]
    assert rows(path, "SELECT record_kind, name, cpu_ms, in_work_cpu_ms FROM thread_cpu") == [("snapshot", "sysmon", 4.0, 1.0)]
    assert rows(path, "SELECT s.work_id, t.frames, s.weight_ms FROM cpu_stacks s JOIN stack_texts t USING (stack_id)") == [(a, ["a:b", "c:d"], 9.0)]
    assert rows(path, "SELECT lag_p95_ms FROM cpu_windows") == [(2.0,)]
    assert rows(path, "SELECT minute_us, surface, longtasks_count, longtask_ms, longtask_max_ms, fetch_errors_count, xterm_errors_count, app_bytes, self_ms FROM client_minutes") == [
        (minute_us, "window", 3, 620.0, 280.0, 1, None, 70 * 1024, 1.5)]
    assert rows(path, "SELECT route, frames_count, frames_over_200_count, frame_max_ms, longtasks_count, longtask_ms, longtask_max_ms FROM client_routes") == [
        ("/kanban", 300, 2, 340.0, 3, 620.0, 280.0)]
    assert rows(path, "SELECT route, calls_count, ms, max_ms, failed_count FROM client_api") == [("/api/tasks/{task_id}", 3, 90.0, 60.0, 1)]
    assert rows(path, "SELECT doing, frames_hist, frame_max_ms FROM client_frames") == [("scroll", hist, 240.0)]
    with ultraindex.fresh(root, path) as db:
        assert db.execute("SELECT route FROM now_client_routes ORDER BY minute_us").fetchall() == [("/kanban",), ("/term",)]
    assert rows(path, "SELECT file, unchanged_opens_count FROM file_rereads") == [("chat.md", 2)]
    assert rows(path, "SELECT work_id, operation, exit_code, cpu_user_ms, cpu_system_ms, is_io_missed FROM child_runs") == [(a, "status", 0, 2.0, None, True)]


def test_out_of_range_client_numbers_in_a_raw_segment_do_not_stall_the_index(tmp_path):
    root, path = tmp_path / "ultralog", tmp_path / "index/index.duckdb"
    good_min = int(START // 60 * 60)
    hist = [0] * 15
    write(root, 1, 11, [
        {"kind": "client", "schema": 1, "ts": START + 1, "t": 10**13, "where": "window",
         "routes": {"/kanban": {"active_ms": 1000, "frames": 60}}, "api": {"/api/x": {"n": 1, "ms": 10}},
         "frames": {"scroll": {"h": hist, "max": 20}}},
        {"kind": "client", "schema": 1, "ts": START + 2, "t": -60, "where": "window",
         "routes": {"/notes": {"active_ms": 1000, "frames": 60}}, "api": {"/api/x": {"n": 1, "ms": 10}},
         "frames": {"scroll": {"h": hist, "max": 20}}},
        {"kind": "client", "schema": 1, "ts": START + 3, "t": good_min, "where": "window",
         "mem": {"heap": 2048, "app_kb": 10**17}, "routes": {"/term": {"active_ms": 5000, "frames": 300}}},
        {"kind": "client", "schema": 1, "ts": START + 64, "t": good_min + 60, "where": "browser",
         "mem": {"heap": 4096, "app_kb": 80}, "routes": {"/agent": {"active_ms": 2000, "frames": 120}}},
    ])
    done = ultraindex.update(root, path)
    assert len(done.added) == 1
    assert rows(path, "SELECT minute_us, heap_bytes, app_bytes FROM client_minutes ORDER BY minute_us") == [
        (good_min * 1_000_000, 2048, None), ((good_min + 60) * 1_000_000, 4096, 80 * 1024)]
    assert rows(path, "SELECT route FROM client_routes ORDER BY minute_us") == [("/term",), ("/agent",)]
    assert rows(path, "SELECT count(*) FROM client_api") == [(0,)]
    assert rows(path, "SELECT count(*) FROM client_frames") == [(0,)]


def test_todays_records_fill_the_tables(tmp_path):
    root, path = tmp_path / "ultralog", tmp_path / "index/index.duckdb"
    segments(root)
    ultraindex.update(root, path)
    a, b = int(A[:16], 16), int(B[:16], 16)
    assert rows(path, f"SELECT cpu_ms, cpu_scope, pool_queue_ms FROM work_events WHERE work_id={a}") == [(30.0, "last_pool_job", 3.0)]
    assert rows(path, "SELECT work_id, wait_kind, resource, wait_ms FROM wait_edges") == [(a, "lock", "view", 3.5)]
    assert rows(path, "SELECT work_id, operation, round(spawn_ms, 3), ms FROM child_runs") == [(a, "list-panes", 2.0, 10.0)]
    # One stage, although two requests in two segments name it.
    assert rows(path, "SELECT owner_key, ms, cpu_ms FROM work_events WHERE record_kind='rebuild_stages'") == [("backend.db:ViewStore._derive", 39.123, 12.5)]
    assert rows(path, "SELECT parent_work_id, reason, attempt, is_delivered FROM work_events WHERE record_kind='delivery'") == [(b, "busy", 2, False)]
    assert rows(path, "SELECT owner_key, ms FROM work_events WHERE record_kind='log'") == [("catalogue:write", None)]
    assert rows(path, "SELECT source, rss_bytes, threads_count FROM server_snapshots ORDER BY at_us") == [("monitor", 10**9, None), ("server_minute", 900 * 2**20, 41)]
    changes = dict(rows(path, "SELECT name, is_record_change FROM fs_events"))
    assert changes == {"monitor.sqlite-wal": False, "tasks.csv": True, "chat.md": True, "other*.md": True, "sessions.parquet": False}


# ---------------------------------------------------------------- a child whose two records are in different segments

LONG_MS = 1_980_000.0                   # it lives on into the next segments
RUNS = "SELECT exit_code, spawn_ms, ms, server_pid FROM child_runs ORDER BY exit_code NULLS FIRST, spawn_ms, server_pid"


def child(start: float, code: int, *, spawn_ms: float = 2.0, ms: float = LONG_MS, **more) -> tuple[dict, dict]:
    """The two records of one child program, as the recorder writes them."""
    told = {"kind": "subprocess", "schema": 1, "executable": "invented", "work": A, "spawned_ts": start, **more}
    return ({**told, "ts": start + spawn_ms / 1000, "phase": "spawn", "ms": spawn_ms},
            {**told, "ts": start + ms / 1000, "phase": "exit", "ms": ms, "status": code, "exit_code": code})


@pytest.mark.parametrize("order", [(1, 2), (2, 1)])
def test_a_child_with_its_end_in_another_segment_is_one_run(tmp_path, order):
    """Whichever segment comes in first, and when either comes in again with another size."""
    root, path, anew = tmp_path / "ultralog", tmp_path / "a/i.duckdb", tmp_path / "b/i.duckdb"
    start, end = child(START, 7)
    held = {1: [started(START - 60), start, *child(START + 1, 8, ms=5.0)], 2: [end]}
    whole, inside = (7, 2.0, LONG_MS, 11), (8, 2.0, 5.0, 11)
    alone = {1: [(None, 2.0, None, 11), inside], 2: [(7, None, LONG_MS, 11)]}
    write(root, order[0], 11, held[order[0]])
    ultraindex.update(root, path)
    assert rows(path, RUNS) == alone[order[0]]
    write(root, order[1], 11, held[order[1]])
    ultraindex.update(root, path)
    assert rows(path, RUNS) == [whole, inside]
    assert rows(path, "SELECT (SELECT count(*) FROM child_records)-(SELECT count(*) FROM child_runs)") == [(1,)], "one row less for the one child that is split"
    assert ultraindex.update(root, path).added == []
    for number in (*order, *order):
        held[number].append(request(START + 3000 + len(held[number]), B, 5))
        write(root, number, 11, held[number])
        assert len(ultraindex.update(root, path).added) == 1
        assert rows(path, RUNS) == [whole, inside], number
    ultraindex.rebuild(root, anew)
    assert rows(anew, RUNS) == [whole, inside] and content(anew) == content(path)
    write(root, 2, 11, held[2][1:])                                     # what the end was joined to is not lost with it
    ultraindex.update(root, path)
    assert rows(path, RUNS) == alone[1]


def test_children_of_one_program_across_a_boundary_keep_each_its_own_end(tmp_path):
    """Also a microsecond apart, and also at the very same moment: two starts and two ends are two children."""
    root, path = tmp_path / "ultralog", tmp_path / "a/i.duckdb"
    near = round(START + 1e-6, 6)
    children = [child(START, 3, spawn_ms=1.0), child(near, 4), child(START + 9, 5, spawn_ms=3.0), child(START + 9, 6, spawn_ms=3.0, ms=LONG_MS + 1)]
    assert 0 < near - START < schema.SAME_START_S
    write(root, 1, 11, [start for start, _ in children])
    write(root, 2, 11, [end for _, end in reversed(children)])
    ultraindex.update(root, path)
    assert rows(path, RUNS) == [(3, 1.0, LONG_MS, 11), (4, 2.0, LONG_MS, 11), (5, 3.0, LONG_MS, 11), (6, 3.0, LONG_MS + 1, 11)]


@pytest.mark.parametrize("other", [{"executable": "another"}, {"work": B}, {"work": None}, {"tool": "Bash"}, {"pid": 22}, {"spawned_ts": round(START + 1e-6, 6)}, {"spawned_ts": None}])
def test_an_end_that_is_not_the_child_s_own_is_left_alone(tmp_path, other):
    root, path = tmp_path / "ultralog", tmp_path / "a/i.duckdb"
    start, end = child(START, 7)
    pid = other.get("pid", 11)                                          # of the server: no start of either is known
    write(root, 1, 11, [start])
    write(root, 2, pid, [{**end, **other}])
    ultraindex.update(root, path)
    assert rows(path, RUNS) == [(None, 2.0, None, 11), (7, None, LONG_MS, pid)]


@pytest.mark.parametrize("other", [{"executable": "another"}, {"work": B}, {"work": None}, {"spawned_ts": round(START + 1e-6, 6)}])
def test_inside_a_segment_a_child_is_told_by_the_same_key(tmp_path, other):
    root, path = tmp_path / "ultralog", tmp_path / "a/i.duckdb"
    start, end = child(START, 7)
    write(root, 1, 11, [start, {**end, **other}, *child(START + 1, 8, ms=5.0, work=None)])
    ultraindex.update(root, path)
    assert rows(path, RUNS) == [(None, 2.0, None, 11), (7, None, LONG_MS, 11), (8, 2.0, 5.0, 11)]


def test_old_records_and_those_of_hooks_are_joined_inside_a_segment_only(tmp_path):
    root, path = tmp_path / "ultralog", tmp_path / "a/i.duckdb"
    old, hook = child(START, 7, spawned_ts=None), child(START + 100, 8, tool="Bash")
    write(root, 1, 11, [old[0], hook[0], *child(START + 200, 9, ms=5.0, spawned_ts=None)])
    write(root, 2, 11, [old[1], hook[1]])
    ultraindex.update(root, path)
    assert rows(path, RUNS) == [(None, 2.0, None, 11), (None, 2.0, None, 11), (7, None, LONG_MS, 11), (8, None, LONG_MS, 11), (9, 2.0, 5.0, 11)]


@pytest.mark.parametrize("order", [(1, 2), (2, 1)])
@pytest.mark.parametrize("told", ["record", "line"])
@pytest.mark.parametrize("second_pid", [11, 22])
def test_another_life_of_the_server_has_children_of_its_own(tmp_path, order, told, second_pid):
    """In a container each life can have the same pid. The segment with the end holds the start of its life too."""
    root, path = tmp_path / "ultralog", tmp_path / "a/i.duckdb"

    def born(at: float) -> dict:
        return started(at) if told == "line" else {"kind": "start", "ts": at + 5, "started_ts": at, "version": "v7", "ms": 5000}

    start, end = child(START, 7)
    late_start, early_end = child(START + 10, 8, spawn_ms=1_000_000.0, ms=1000.0)       # an end before the second life, a start after it
    held = {1: (11, [born(START - 60), start, early_end]), 2: (second_pid, [born(START + 600), late_start, end])}
    for number in order:
        write(root, number, *held[number])
        ultraindex.update(root, path)
    assert rows(path, RUNS) == [(None, 2.0, None, 11), (None, 1_000_000.0, None, second_pid), (7, None, LONG_MS, second_pid), (8, None, 1000.0, 11)]


@pytest.mark.parametrize("still_open", [1, 2])
def test_a_child_is_whole_when_one_of_its_segments_is_still_open(tmp_path, still_open):
    root, path = tmp_path / "ultralog", tmp_path / "a/i.duckdb"
    children = [child(START + i, i) for i in range(3)]
    for number in (1, 2):
        write(root, number, 11, [pair[number - 1] for pair in children], sealed=number != still_open)
    ultraindex.update(root, path)
    before = content(path)
    with ultraindex.fresh(root, path) as db:
        assert db.execute(RUNS.replace("child_runs", "now_child_runs")).fetchall() == [(i, 2.0, LONG_MS, 11) for i in range(3)]
        ultramarts.prepare(db, tmp_path / "data", until_us=round((START + 9000) * 1e6), cores=8)
        [burst] = ultramarts.ask(db, next(m for m in ultramarts.MARTS if m.name == "child_bursts"))
        assert (burst["bursts"], burst["children"]) == (1, 3)
    assert content(path) == before


def test_a_rebuild_s_stage_has_one_name_in_old_records_and_in_new_ones(tmp_path):
    """An old request carries a copy of the stage; now it is a work, named by the function that the build calls."""
    root, path = tmp_path / "ultralog", tmp_path / "index/index.duckdb"
    now = {"derive": ultralog.function_name(ViewStore._derive), "materialize": ultralog.function_name(ViewStore._materialize_sessions)}
    assert schema.REBUILD_STAGES == now
    old = [{"stage": name, "started_ms": 1.0, "finished_ms": 41.0, "wall_ms": 40.0, "thread_cpu_ms": 25.0} for name in now]
    write(root, 1, 11, [request(START, A, 400, rebuild_stages=old)])
    write(root, 2, 12, [{"kind": "work", "schema": 1, "ts": START + i, "work": f"{i + 1:016x}", "parent_work": B, "work_kind": "stage", "owner": owner,
                         "thread_kind": "own", "result": "ok", "partial": False, "slice": 0, "ms": 40.0, "cpu_ms": 25.0} for i, owner in enumerate(now.values())])
    ultraindex.update(root, path)
    for pid in (11, 12):
        assert rows(path, f"SELECT owner_key, work_kind, ms, cpu_ms, cpu_scope FROM work_events WHERE server_pid={pid} AND work_kind='stage' ORDER BY owner_key") == [
            (owner, "stage", 40.0, 25.0, "work") for owner in sorted(now.values())], pid


def test_a_torn_line_is_left_out_and_counted(tmp_path):
    root, path = tmp_path / "ultralog", tmp_path / "index/index.duckdb"
    write(root, 1, 11, [request(START, A, 5), '{"kind": "request", "ts": 1700', request(START + 1, B, 5), {"kind": "loop", "ms": 3}])
    done = ultraindex.update(root, path)
    assert done.skipped_lines == 2                                       # the torn line, and a record without its moment
    assert rows(path, "SELECT records, skipped_lines FROM index_segments") == [(2, 2)]


def test_the_price_of_a_life_is_stored_when_it_is_over(tmp_path):
    root, path = tmp_path / "ultralog", tmp_path / "index/index.duckdb"
    slow = [request(START + 1500 + i, f"{i:031x}f", 6000, "/api/terminal/tabs") for i in range(12)]
    write(root, 1, 11, [*life(START, 50), request(START + 30, C, 9000), *slow])
    assert ultraindex.update(root, path).lives == 0                      # still running, as far as the archive says
    write(root, 2, 22, life(START + 7200, 60))
    assert ultraindex.update(root, path).lives == 1
    prices = "SELECT owner_key, calls, p50_ms, p95_ms, p50_cpu_ms FROM life_route_prices ORDER BY started_at_us, owner_key"
    assert rows(path, prices) == [("GET /api/terminal/tabs", 12, 6000.0, 6000.0, None), ("GET /api/x", 12, 50.0, 50.0, None)]     # the first ten minutes are left out
    assert rows(path, "SELECT server_pid, ended_at_us, harm_minutes FROM server_lives") == [(11, int((START + 7200) * 1e6), 5)]
    # A segment of that life sealed late: its price is counted again.
    write(root, 3, 11, [request(START + 2000 + i, f"{i:031x}e", 90) for i in range(30)])
    ultraindex.update(root, path)
    assert rows(path, prices)[1][:3] == ("GET /api/x", 42, 90.0)
    assert ultraindex.update(root, path).lives == 0


def test_the_journal_is_kept_in_the_data_folder_and_backed_up(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    entry = {"candidate": "GET /api/x", "mart": "price_jumps", "hypothesis": "h", "evidence_sql": "SELECT 1", "metric": "p50 ms", "value_before": 200, "value_forecast": 60}
    assert ultraindex.journal_add(data, entry) == 1 and ultraindex.journal_add(data, entry) == 2
    ultraindex.journal_add(data, {"entry_id": 1, "accepted_as_normal": True, "applied_start_us": 5})
    db = duckdb.connect()
    ultraindex.journal(db, data)
    assert db.execute("SELECT entry_id, value_before, accepted_as_normal, applied_start_us, value_after FROM optimizer_journal ORDER BY 1").fetchall() == [
        (1, 200.0, True, 5, None), (2, 200.0, False, None, None)]
    before = ultraindex.journal_path(data).read_bytes()
    for wrong in ({"entry_id": 9, "verdict": "open"}, {**entry, "colour": "red"}, {"candidate": "no hypothesis"}):
        with pytest.raises((ValueError, duckdb.ConstraintException)):
            ultraindex.journal_add(data, wrong)
    assert ultraindex.journal_path(data).read_bytes() == before
    assert f"{backup.ARCHIVE_ROOT}/{ultraindex.JOURNAL}" in {name for _, name in backup.walk_source(data)}


def test_an_entry_of_the_journal_rebuilds_nothing(tmp_path):
    path = ultraindex.journal_path(tmp_path)
    rebuilt: list[bool] = []
    handler = DebouncedHandler(lambda: None, root=tmp_path)
    handler._schedule = lambda: rebuilt.append(True)  # type: ignore[method-assign]
    ultraindex.journal_add(tmp_path, {"candidate": "x", "mart": "m", "hypothesis": "h", "evidence_sql": "s", "metric": "q", "value_before": 1, "value_forecast": 1})
    assert path.exists() and not DebouncedHandler._relevant(str(path), tmp_path)
    for event in (DirCreatedEvent(str(path.parent)), FileCreatedEvent(str(path)), FileModifiedEvent(str(path))):
        handler.on_any_event(event)
    assert rebuilt == []
    handler.on_any_event(FileModifiedEvent(str(tmp_path / "tasks.csv")))
    assert rebuilt == [True]
    # Only the folder at the top of the data folder: a project of that name is a project.
    assert DebouncedHandler._relevant(str(tmp_path / "projects/optimizer/tasks.csv"), tmp_path)


def test_an_index_in_the_data_folder_is_refused(tmp_path):
    root = tmp_path / "ultralog"
    segments(root)
    with pytest.raises(ultraindex.IndexProblem, match="data folder"):
        ultraindex.update(root, tmp_path / "data/logs/analytics/index.duckdb", data_root=tmp_path / "data")
    assert not (tmp_path / "data").exists()


def test_an_index_of_another_version_asks_for_a_rebuild(tmp_path, monkeypatch):
    root, path = tmp_path / "ultralog", tmp_path / "index/index.duckdb"
    segments(root)
    ultraindex.update(root, path)
    monkeypatch.setattr(schema, "VERSION", schema.VERSION + 1)
    with pytest.raises(ultraindex.IndexProblem, match="rebuild"):
        ultraindex.update(root, path)
    assert len(ultraindex.rebuild(root, path).added) == 4
    assert ultraindex.update(root, path).added == []


def test_a_rebuild_begins_again_in_a_file_another_version_left(tmp_path):
    root, path, whole = tmp_path / "ultralog", tmp_path / "index/index.duckdb", tmp_path / "whole/index.duckdb"
    segments(root)
    ultraindex.update(root, whole)
    path.parent.mkdir()
    left = path.with_name(f"building-{path.name}")
    db = duckdb.connect(str(left))
    db.execute("""CREATE TABLE index_info (version INTEGER); INSERT INTO index_info VALUES (0);
        CREATE TABLE work_events (work_id UBIGINT, a_column_of_then INTEGER); INSERT INTO work_events VALUES (1, 2);
        CREATE TABLE "a table of then" (x INTEGER); CREATE TABLE child_runs (x INTEGER); CREATE VIEW a_view AS SELECT * FROM work_events""")
    db.close()
    assert len(ultraindex.rebuild(root, path).added) == 4
    assert content(path) == content(whole) and not left.exists()
    with ultraindex.reader(path) as db:
        assert db.execute("SELECT view_name FROM duckdb_views() WHERE NOT internal").fetchall() == [("child_runs",)]    # its own, not `a_view`
    # One of this version is gone on with.
    ultraindex.update(root, left, limit=3)
    assert len(ultraindex.rebuild(root, path).added) == 1
    assert content(path) == content(whole)


def test_a_second_writer_is_told_that_the_index_is_taken(tmp_path, monkeypatch):
    root, path = tmp_path / "ultralog", tmp_path / "index/index.duckdb"
    segments(root)
    ultraindex.update(root, path)
    ready = tmp_path / "ready"
    code = "import sys, time, pathlib; from backend import ultraindex; db = ultraindex.open_index(pathlib.Path(sys.argv[1])); pathlib.Path(sys.argv[2]).touch(); time.sleep(600)"
    holder = subprocess.Popen([sys.executable, "-c", code, str(path), str(ready)], cwd=BACKEND)
    try:
        for _ in range(TRIES):
            if ready.exists():
                break
            assert holder.poll() is None, "the process that should hold the index ended"
            time.sleep(PAUSE_S)
        else:
            pytest.fail(f"the process that should hold the index did not open it in {TRIES} looks")
        with pytest.raises(ultraindex.IndexBusy, match="after 0 s"):
            ultraindex.update(root, path)
        slept = []
        monkeypatch.setattr(ultraindex, "time", SimpleNamespace(sleep=slept.append))
        with pytest.raises(ultraindex.IndexBusy, match="after 2 s"), ultraindex.reader(path, wait_s=2):
            pass
        assert len(slept) == 2 / ultraindex.OPEN_POLL_S                 # a holder that never lets go is not waited for forever
    finally:
        holder.kill()
        holder.wait(timeout=CHILD_S)


def test_a_journal_whose_lock_is_held_is_not_waited_for_forever(tmp_path, monkeypatch):
    monkeypatch.setattr(ultraindex, "JOURNAL_LOCK_WAIT_S", 0.0)
    path = ultraindex.journal_path(tmp_path)
    path.parent.mkdir()
    with lock_file(path.with_name(path.name + ".lock"), timeout_s=0.0) as (_, held):
        assert held
        with pytest.raises(ultraindex.IndexBusy, match="journal"):
            ultraindex.journal_add(tmp_path, {"candidate": "x"})
    assert not path.exists()


def test_the_command_builds_updates_and_tells(tmp_path):
    root = tmp_path / "logs/ultralog"
    segments(root)
    script = BACKEND.parent / "scripts/perf/ultra_index.py"
    env = {**os.environ, "SP_LOG_DIR": str(tmp_path / "logs"), "SP_DATA_ROOT": str(tmp_path / "data")}

    def run(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(script), "--data-root", str(tmp_path / "data"), *args], env=env, capture_output=True, text=True, timeout=CHILD_S)

    assert json.loads(run("--status").stdout) == {"exists": False}
    built = run()
    assert built.returncode == 0 and built.stdout.startswith("4 segments added"), built.stderr
    assert run().stdout.startswith("0 segments added")
    told = json.loads(run("--status").stdout)
    assert told["segments"] == 4 and told["finished_lives"] == 2 and told["first_ts"] == START
    inside = run("--index", str(tmp_path / "data/index.duckdb"))
    assert inside.returncode == 1 and "data folder" in inside.stderr


def test_the_columns_the_code_reads_from_the_schema_are_the_tables_own(tmp_path):
    path = tmp_path / "index/index.duckdb"
    ultraindex.open_index(path).close()
    with ultraindex.reader(path) as db:
        for table in (*schema.SEGMENT_TABLES, *schema.SHARED_TABLES):
            assert [r[0] for r in db.execute(f"DESCRIBE {table}").fetchall()] == schema.columns(schema.DDL, table)
        assert [r[0] for r in db.execute("DESCRIBE child_runs").fetchall()] == schema.columns(schema.DDL, "child_records")
