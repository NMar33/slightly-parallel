"""An index over the Ultra-log: its records as DuckDB tables, for questions that a walk over the segments is too slow for.

The segments (``ultralog.py``) stay the only source. This module reads them and never writes, renames or deletes
anything beside them; the index is derived, and a rebuild from the same segments gives the same rows.

- ``update`` takes every sealed segment the index does not have yet, each in one transaction: its rows and its line in
  ``index_segments`` appear together or not at all, so a killed run leaves whole segments and the next run goes on.
- ``fresh`` answers with the minutes that are still in the open segment: it reads that file into temporary tables,
  which end with the connection, and writes nothing. A segment enters the index for good only when it is sealed.
- When a server life is over, its price per route is stored once (``server_lives``, ``life_route_prices``).
- ``journal`` and ``journal_add`` keep what the optimizer supposed in a file of its own in the data folder: no segment
  holds it, so unlike the index it is backed up; its folder is one the watcher passes over, so an entry rebuilds nothing.

The index lies in ``<log folder>/analytics/index.duckdb``. The log folder is outside the data folder, whose watcher
would log every write to it and whose backups would copy it; an index inside the data folder is refused. No lock of the
server's is taken. DuckDB locks its own file: one process writes it, and readers of other processes wait for it.

The tables and the queries that fill them are in ``ultraindex_schema.py``; ``scripts/perf/ultra_index.py`` is the command.
"""

from __future__ import annotations

import json
import math
import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from typing import Any

import duckdb

from . import ultralog
from . import ultraindex_schema as schema
from .hookshared import lock_file, replace_file

FOLDER = "analytics"
FILE = "index.duckdb"
JOURNAL = "optimizer/journal.jsonl"      # in the data folder; watcher.DebouncedHandler.IGNORED_DIRS names the folder
MEMORY_LIMIT = "1GB"
SPILL_LIMIT = "2GB"
MAX_LINE_BYTES = 64 * 1024 * 1024
THREADS_MAX = 2                         # the server and the agents run on the same machine
OPEN_POLL_S = 0.2
JOURNAL_LOCK_WAIT_S = 30.0             # an append takes milliseconds


class IndexProblem(RuntimeError):
    """The index cannot be used, and the message says what to do."""


class IndexBusy(IndexProblem):
    """Another process writes the index."""


@dataclass
class Update:
    """What one run did."""

    added: list[str] = field(default_factory=list)
    skipped_lines: int = 0
    lives: int = 0
    seconds: float = 0.0


def index_path(logs: Path | None = None) -> Path:
    if logs is None:
        from .logbook import log_dir
        logs = log_dir()
    return logs / FOLDER / FILE


def _outside(path: Path, data_root: Path | None) -> None:
    if data_root is not None and path.resolve().is_relative_to(data_root.resolve()):
        raise IndexProblem("the index would lie inside the data folder, where every write to it is watched and backed "
                           "up: give a folder outside it")


def _connect(path: Path, *, read_only: bool, wait_s: float = 0.0) -> duckdb.DuckDBPyConnection:
    tries_left = math.ceil(wait_s / OPEN_POLL_S)
    while True:
        try:
            db = duckdb.connect(str(path), read_only=read_only)
            break
        except duckdb.IOException as exc:
            # DuckDB's own words for a file another process holds: Linux and macOS, then Windows.
            if "lock" not in str(exc).lower() and "being used by another process" not in str(exc).lower():
                raise
            if tries_left <= 0:
                raise IndexBusy(f"another process has the index open, and still had it after {wait_s:g} s: "
                                "try again when it is done") from exc
            tries_left -= 1
            time.sleep(OPEN_POLL_S)
    db.execute(f"SET threads={THREADS_MAX}")
    db.execute(f"SET memory_limit='{MEMORY_LIMIT}'")
    db.execute("SET temp_directory=$folder", {"folder": str(path.parent / "spill")})
    db.execute(f"SET max_temp_directory_size='{SPILL_LIMIT}'")
    return db


def _tables(db: duckdb.DuckDBPyConnection) -> set[str]:
    return {r[0] for r in db.execute("SELECT table_name FROM duckdb_tables() WHERE NOT temporary").fetchall()}


def _is_current(db: duckdb.DuckDBPyConnection) -> bool:
    return "index_info" in _tables(db) and _one(db, "SELECT version FROM index_info") == schema.VERSION


def _check_version(db: duckdb.DuckDBPyConnection) -> None:
    if not _is_current(db):
        raise IndexProblem("the index was made by another version of Slightly Parallel: rebuild it (--rebuild)")


def _empty(db: duckdb.DuckDBPyConnection) -> None:
    for kind, names in (("VIEW", "SELECT view_name FROM duckdb_views() WHERE NOT internal AND NOT temporary"),
                        ("TABLE", "SELECT table_name FROM duckdb_tables() WHERE NOT temporary")):
        for (name,) in db.execute(names).fetchall():
            db.execute(f"DROP {kind} \"{name}\" CASCADE")


def open_index(path: Path, *, renew: bool = False) -> duckdb.DuckDBPyConnection:
    """The index for writing, its tables made if it is new. With ``renew`` an index of another version is emptied and
    made anew in its own file."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = _connect(path, read_only=False)
    try:
        if _tables(db) and not (renew and not _is_current(db)):
            _check_version(db)
        else:
            db.execute("BEGIN")
            _empty(db)
            db.execute(schema.DDL + schema.CURSOR_DDL + schema.LIVES_DDL)
            db.execute(f"CREATE VIEW child_runs AS {schema.child_runs_sql()}")
            db.execute("INSERT INTO index_info VALUES (?)", [schema.VERSION])
            db.execute("COMMIT")
        if os.name == "posix":
            os.chmod(path, 0o600)
    except BaseException:
        db.close()
        raise
    return db


# ---------------------------------------------------------------- one segment


def _load(db: duckdb.DuckDBPyConnection, source: Path) -> tuple[int, int]:
    """The segment's lines as the temporary table ``raw``: how many are records, and how many are not."""
    columns = "{" + ", ".join(f"'{name}': '{kind}'" for name, kind in schema.FIELDS.items()) + "}"

    # With ignore_errors a line that is not whole JSON, torn by a kill or still being written, is a row of NULLs, and a
    # value of another type is a NULL. A row without its moment or its kind is no record: it is counted and left out.
    db.execute(f"""CREATE OR REPLACE TEMP TABLE raw AS SELECT * FROM read_json($file, format='newline_delimited',
        columns={columns}, maximum_object_size={MAX_LINE_BYTES}, ignore_errors=true)""", {"file": str(source)})
    lines = _one(db, "SELECT count(*) FROM raw")
    db.execute("DELETE FROM raw WHERE ts IS NULL OR NOT isfinite(ts) OR kind IS NULL")
    records = _one(db, "SELECT count(*) FROM raw")
    return records, lines - records


def _path_prefix(data_root: PurePath | None) -> str:
    """The data folder as the watcher's lines begin a path in it. Only Linux writes those lines, with ``/`` and, for
    bytes that are not ASCII, as Python prints them; the index may be built from them on any system."""
    if data_root is None:
        return ""
    return repr(data_root.as_posix().encode("utf-8", "surrogateescape"))[2:-1].rstrip("/") + "/"


def _run_step(db: duckdb.DuckDBPyConnection, step: str, values: dict[str, Any]) -> None:
    db.execute(step, {k: v for k, v in values.items() if f"${k}" in step})


def _fill(db: duckdb.DuckDBPyConnection, name: str, pid: int, segment_id: int, data_root: Path | None) -> None:
    for step in schema.STEPS:
        _run_step(db, step, {"pid": pid, "seg": segment_id, "name": name, "root": _path_prefix(data_root)})


def _one(db: duckdb.DuckDBPyConnection, sql: str, values: list[Any] | None = None) -> Any:
    row = db.execute(sql, values or []).fetchone()
    return None if row is None else row[0]


def _add(db: duckdb.DuckDBPyConnection, segment: ultralog.Segment, data_root: Path | None) -> int:
    """One sealed segment in one transaction. Returns the lines left out."""
    began = time.perf_counter()
    size = segment.path.stat().st_size
    records, skipped = _load(db, segment.path)
    db.execute("BEGIN")
    try:
        old = _one(db, "SELECT segment_id FROM index_segments WHERE name=?", [segment.name])
        if old is not None:             # the same name with another size: what was there goes in the same transaction
            for table in (*schema.SEGMENT_TABLES, "index_segments"):
                db.execute(f"DELETE FROM {table} WHERE segment_id=?", [old])
        segment_id = old if old is not None else _one(db, "SELECT coalesce(max(segment_id), 0)+1 FROM index_segments")
        _fill(db, segment.name, segment.pid, segment_id, data_root)
        db.execute("""INSERT INTO index_segments SELECT ?, ?, ?, ?, ?, ?, CAST(min(ts)*1e6 AS BIGINT), CAST(max(ts)*1e6 AS BIGINT), ?, ?
            FROM raw""", [segment_id, segment.name, segment.pid, size, records, skipped, time.time_ns() // 1000,
                          1000 * (time.perf_counter() - began)])
        # A stored price that these rows belong to is counted again.
        db.execute("""DELETE FROM server_lives WHERE started_at_us<=(SELECT last_us FROM index_segments WHERE segment_id=$seg)
            AND ended_at_us>=(SELECT first_us FROM index_segments WHERE segment_id=$seg)""", {"seg": segment_id})
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise
    return skipped


def _store_lives(db: duckdb.DuckDBPyConnection) -> int:
    """The prices of every life that is over and not stored. All of them or none."""
    db.execute("BEGIN")
    try:
        db.execute(schema.FINISHED_LIVES)
        db.execute("""DELETE FROM server_lives l WHERE NOT EXISTS (SELECT 1 FROM finished f WHERE f.server_pid=l.server_pid
            AND f.started_at_us=l.started_at_us AND f.ended_at_us=l.ended_at_us)""")
        db.execute("""DELETE FROM life_route_prices p WHERE NOT EXISTS (SELECT 1 FROM server_lives l
            WHERE l.server_pid=p.server_pid AND l.started_at_us=p.started_at_us)""")
        before = _one(db, "SELECT count(*) FROM server_lives")
        if _one(db, "SELECT count(*) FROM finished") > before:
            for step in schema.STORE_LIVES:
                db.execute(step)
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise
    return _one(db, "SELECT count(*) FROM server_lives") - before


# ---------------------------------------------------------------- the index


def update(root: Path, path: Path, *, data_root: Path | None = None, limit: int | None = None, renew: bool = False,
           told: Callable[[int, int], None] | None = None) -> Update:
    """Bring the index at ``path`` up to the sealed segments in ``root``; ``renew`` as in ``open_index``."""
    _outside(path, data_root)
    began = time.perf_counter()
    done = Update()
    db = open_index(path, renew=renew)
    try:
        known = dict(db.execute("SELECT name, disk_bytes FROM index_segments").fetchall())
        wanted = [s for s in ultralog.segments(root) if s.sealed and known.get(s.name) != s.path.stat().st_size][:limit]
        for number, segment in enumerate(wanted, 1):
            done.skipped_lines += _add(db, segment, data_root)
            done.added.append(segment.name)
            if told is not None:
                told(number, len(wanted))
        done.lives = _store_lives(db)
        db.execute("CHECKPOINT")
    finally:
        db.close()
    done.seconds = time.perf_counter() - began
    return done


def rebuild(root: Path, path: Path, *, data_root: Path | None = None, told: Callable[[int, int], None] | None = None) -> Update:
    """The index made anew beside the old one, which it replaces when it is whole. A killed rebuild is gone on with;
    one that another version left is begun again in the same file."""
    _outside(path, data_root)
    new = path.with_name(f"building-{path.name}")
    done = update(root, new, data_root=data_root, renew=True, told=told)
    replace_file(new, path)
    return done


def status(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"exists": False}
    with reader(path) as db:
        row = db.execute("SELECT count(*), sum(records), sum(skipped_lines), min(first_us), max(last_us) FROM index_segments").fetchone()
        lives = _one(db, "SELECT count(*) FROM server_lives")
    segments, records, skipped, first, last = row or (0, 0, 0, None, None)
    return {"exists": True, "bytes": path.stat().st_size, "segments": segments, "records": int(records or 0),
            "skipped_lines": int(skipped or 0), "first_ts": first and first / 1e6, "last_ts": last and last / 1e6, "finished_lives": lives}


@contextmanager
def reader(path: Path, wait_s: float = 0.0) -> Iterator[duckdb.DuckDBPyConnection]:
    """The index for questions only; ``wait_s`` is how long to wait for a run that writes it."""
    if not path.exists():
        raise IndexProblem("there is no index yet: build it first")
    db = _connect(path, read_only=True, wait_s=wait_s)
    try:
        _check_version(db)
        yield db
    finally:
        db.close()


def _load_unsealed(db: duckdb.DuckDBPyConnection, segment: ultralog.Segment) -> bool:
    """The open segment's lines, without the one the writer is in the middle of. The writer may seal the segment
    between the listing and this: then it is read under its sealed name. False: it is there under neither."""
    for source in (segment.path, segment.path.with_name(segment.name + ".gz")):
        try:
            _load(db, source)
            return True
        except duckdb.IOException:
            if source.exists():
                raise
    return False


@contextmanager
def fresh(root: Path, path: Path, *, data_root: Path | None = None, wait_s: float = 0.0) -> Iterator[duckdb.DuckDBPyConnection]:
    """The index with the segments that are not in it yet: views ``now_<table>`` over both. Each segment is there once,
    from the index if the index has it."""
    with reader(path, wait_s) as db:
        stored = f'"{_one(db, "SELECT current_database()")}".main'
        db.execute(schema.DDL.replace("CREATE TABLE", "CREATE TEMP TABLE"))     # an unqualified name means these from here on
        known = {r[0] for r in db.execute("SELECT name FROM index_segments").fetchall()}
        waiting = [s for s in ultralog.segments(root) if s.name not in known]
        for number, segment in enumerate(waiting, 1):
            if _load_unsealed(db, segment):
                _fill(db, segment.name, segment.pid, -number, data_root)
        # A rebuild's record and its line, one of them in the index and one not yet.
        both = [schema.recorded_rebuilds_sql(a, b) for a, b in ((f"{stored}.work_events", "temp.main.work_events"), ("temp.main.work_events", f"{stored}.work_events"))]
        db.execute(f"CREATE TEMP TABLE recorded_rebuilds AS {' UNION ALL '.join(both)}")
        for table in (*schema.SEGMENT_TABLES, *schema.SHARED_TABLES):
            twice = {"work_events": f" WHERE NOT (record_kind='rebuild_stages' AND work_id IN (SELECT work_id FROM {stored}.work_events))",
                     "stack_texts": f" WHERE stack_id NOT IN (SELECT stack_id FROM {stored}.stack_texts)"}.get(table, "")
            told = " WHERE work_id NOT IN (SELECT work_id FROM temp.main.recorded_rebuilds)" if table == "work_events" else ""
            db.execute(f"CREATE TEMP VIEW now_{table} AS SELECT * FROM (SELECT * FROM {stored}.{table} UNION ALL SELECT * FROM temp.main.{table}{twice}){told}")
        # Over both again: a child can have its start in the index and its end in the segment that is still open.
        db.execute(f"CREATE TEMP VIEW now_child_runs AS {schema.child_runs_sql('now_child_records', 'now_server_starts')}")
        yield db


# ---------------------------------------------------------------- the optimizer's journal


def journal_path(data_root: Path) -> Path:
    return data_root / JOURNAL


def _journal_fields() -> dict[str, str]:
    db = duckdb.connect()
    try:
        db.execute(schema.JOURNAL_DDL)
        return {name: kind for name, kind, *_ in db.execute("DESCRIBE optimizer_journal").fetchall()}
    finally:
        db.close()


def journal(db: duckdb.DuckDBPyConnection, data_root: Path) -> None:
    """The journal as the temporary table ``optimizer_journal`` of ``db``: of the lines of one entry, the last word on
    each field."""
    db.execute("DROP TABLE IF EXISTS temp.optimizer_journal")
    db.execute(schema.JOURNAL_DDL)
    path = journal_path(data_root)
    entries: dict[int, dict[str, Any]] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                row = json.loads(line)
                entries.setdefault(row["entry_id"], {}).update(row)
    names = schema.columns(schema.JOURNAL_DDL, "optimizer_journal")
    for row in entries.values():
        known = {k: v for k, v in row.items() if k in names}
        db.execute(f"INSERT INTO optimizer_journal ({', '.join(known)}) VALUES ({', '.join('?' * len(known))})", list(known.values()))


def journal_add(data_root: Path, entry: dict[str, Any]) -> int:
    """Append an entry, or with the ``entry_id`` of one the fields that are new. Nothing written before is changed."""
    if unknown := set(entry) - set(_journal_fields()):
        raise ValueError(f"not a field of the journal: {', '.join(sorted(unknown))}")
    path = journal_path(data_root)
    path.parent.mkdir(exist_ok=True)
    with lock_file(path.with_name(path.name + ".lock"), timeout_s=JOURNAL_LOCK_WAIT_S) as (_, held):
        if not held:
            raise IndexBusy(f"another process has held the journal's lock for {JOURNAL_LOCK_WAIT_S:g} s: nothing was written")
        db = duckdb.connect()
        try:
            journal(db, data_root)
            last = _one(db, "SELECT coalesce(max(entry_id), 0) FROM optimizer_journal")
            number = entry.get("entry_id", last + 1)
            if "entry_id" in entry and _one(db, "SELECT count(*) FROM optimizer_journal WHERE entry_id=?", [number]) == 0:
                raise ValueError(f"the journal has no entry {number}")
            row = {**entry, "entry_id": number}
            if "entry_id" not in entry:
                row.setdefault("written_at_us", time.time_ns() // 1000)
                needed = {k: row.get(k) for k in schema.columns(schema.JOURNAL_DDL, "optimizer_journal") if k in row}
                db.execute(f"INSERT INTO optimizer_journal ({', '.join(needed)}) VALUES ({', '.join('?' * len(needed))})", list(needed.values()))
        finally:
            db.close()
        with open(path, "a", encoding="utf-8") as stream:
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
    return number
