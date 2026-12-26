"""Server-owned message database with separate transactions for every operation."""
from __future__ import annotations

import csv
import functools
import hashlib
import os
import shutil
import sqlite3
import sys
import threading
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager, nullcontext
from pathlib import Path
from typing import Any

NAME = "sp.sqlite"
RESTORE_LOCK = ".message-restore.lock"
RESTORE_GATE_LOCK = ".message-restore.gate.lock"
LOCK_TIMEOUT_S = 3.0
FIELDS = (
    "id", "project", "from_agent", "to_agent", "text", "sent_at", "reply_to",
    "delivered_at", "delivered_via", "landed_at", "landed_turn", "read_at",
    "strayed", "codex_thread", "codex_checked", "terminal_sid", "terminal_state",
    "wait_reason", "wait_reported_at", "wait_reminded_at", "_return_key",
)
FIELD_LIST = ", ".join(FIELDS)
PENDING = "archived=0 AND delivered_via=''"
INSERT = f"INSERT INTO messages ({FIELD_LIST}) VALUES ({', '.join('?' for _ in FIELDS)})"


REGISTRY_WORK_DIR = ".publish-registry"


@contextmanager
def _registry_workspace(root, *, reading):
    from .hookshared import lock_file

    parent = Path(root).resolve() / REGISTRY_WORK_DIR
    if parent.resolve() != parent:
        raise OSError("linked publication workspace")
    if reading:
        parent.mkdir(mode=0o700, exist_ok=True)
    elif not parent.exists():
        yield None
        return

    lock = parent / "reader.lock"
    if lock.resolve() != lock:
        raise OSError("linked publication lock")
    # A crashed process releases the OS lock. Startup never waits for a live
    # reader, and readers serialize only the SQLite portion of the scan.
    with lock_file(lock, timeout_s=None if reading else 0) as (_, held):
        if not held:
            if reading:
                raise OSError("publication workspace unavailable")
            yield None
            return
        folder = parent / "sp-registry-snapshot"
        if folder.resolve() != folder:
            raise OSError("linked publication snapshot")
        if folder.exists():
            shutil.rmtree(folder)
        if not reading:
            yield None
            return
        folder.mkdir(mode=0o700)
        try:
            yield folder
        finally:
            shutil.rmtree(folder)


@contextmanager
def registry_snapshot(root: Path) -> Iterator[Path]:
    with _registry_workspace(root, reading=True) as folder:
        if folder is None:
            raise OSError("publication workspace unavailable")
        yield folder


def clean_registry_snapshot(root):
    with _registry_workspace(root, reading=False):
        pass


class LedgerDamaged(csv.Error):
    """The message database needs repair or restoration before use."""


class LedgerReadUnavailable(OSError):
    """The message database could not be accessed."""


class LedgerBusy(TimeoutError):
    """Another database operation holds the write lock."""


# Restore waits for open server connections, and prevents new ones during
# the swap. Normal reads and writes continue to use SQLite's own locks.
_gate = threading.Condition()
_active = 0
_local = threading.local()
_restoring = None
# No transaction is kept open. SQLite keeps its WAL index available between
# HTTP reads and each read-only connection sees the latest committed data.
def _ensure_query_indexes(db: sqlite3.Connection, *, in_tx: bool = False) -> None:
    """Create non-breaking partial indexes for inbox unread and waiting scans."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='messages'").fetchone():
        return
    sqls = (
        "CREATE INDEX IF NOT EXISTS inflight_terminal_messages ON messages(terminal_state) "
        "WHERE archived=0 AND terminal_state IN ('reserved','sending')",
        "CREATE INDEX IF NOT EXISTS inbox_unread_messages ON messages(to_agent) "
        "WHERE archived=0 AND read_at=''",
    )
    if in_tx:
        for stmt in sqls:
            db.execute(stmt)
        return
    try:
        for stmt in sqls:
            db.execute(stmt)
        db.commit()
    except sqlite3.OperationalError:
        pass


class ServerWAL:
    def __init__(self):
        self.root: Path | None = None
        self.db: sqlite3.Connection | None = None

    def _open(self):
        if self.root is None or self.db is not None or not (self.root / NAME).exists():
            return
        uri = (self.root / NAME).as_uri() + "?mode=rw"
        db = sqlite3.connect(uri, uri=True, check_same_thread=False)
        try:
            db.execute("SELECT count(*) FROM sqlite_master").fetchone()
            _ensure_query_indexes(db)
        except BaseException:
            db.close()
            raise
        self.db = db

    def _close(self):
        if self.db is not None:
            self.db.close()
            self.db = None

    def point_at(self, root):
        root = Path(root).resolve() if root is not None else None
        with access(), _gate:
            if self.root != root:
                self._close()
                self.root = root
            self._open()


_servers: set[ServerWAL] = set()


@contextmanager
def server_session():
    server = ServerWAL()
    with access(), _gate:
        _servers.add(server)
    try:
        yield server
    finally:
        with access(), _gate:
            server._close()
            _servers.remove(server)


@contextmanager
def access():
    global _active
    if getattr(_local, "access", False):
        yield
        return
    with _gate:
        _gate.wait_for(lambda: _restoring is None or _restoring == threading.get_ident())
        _active += 1
        _local.access = True
    try:
        yield
    finally:
        with _gate:
            _local.access = False
            _active -= 1
            _gate.notify_all()


@contextmanager
def restoring(root):
    global _restoring
    with _gate:
        _gate.wait_for(lambda: _restoring is None)
        _restoring = threading.get_ident()
        _gate.wait_for(lambda: _active == 0)
        root = Path(root).resolve()
        servers = [server for server in _servers if server.root == root]
        for server in servers:
            server._close()
    reopened = False

    @contextmanager
    def open_replacement():
        nonlocal reopened
        try:
            for server in servers:
                server._open()
            yield
        except BaseException:
            # A second app can fail after the first opened the replacement.
            # Release every handle so Windows can roll the tree back.
            for server in servers:
                server._close()
            raise
        reopened = True

    try:
        yield open_replacement
    finally:
        with _gate:
            try:
                if not reopened:
                    for server in servers:
                        server._open()  # the caller kept or rolled back to the old root
            finally:
                _restoring = None
                _gate.notify_all()



#: SQLite's result codes, with its own words for each: Python names the codes,
#: and tells the one of an error, from 3.11 on, and a hook may run under 3.9.
_BUSY, _LOCKED, _READONLY, _IOERR, _CORRUPT, _FULL, _CANTOPEN, _NOTADB = 5, 6, 8, 10, 11, 13, 14, 26
_WORDS = {
    "database is locked": _BUSY, "database table is locked": _LOCKED, "attempt to write a readonly database": _READONLY,
    "disk i/o error": _IOERR, "database disk image is malformed": _CORRUPT, "database or disk is full": _FULL,
    "unable to open database file": _CANTOPEN, "file is not a database": _NOTADB,
    "malformed database schema": _CORRUPT, "database schema is locked": _LOCKED, "unable to close due to": _BUSY,
}


def _code_of(exc: sqlite3.Error) -> int:
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None:
        return code & 255
    said = str(exc).lower()
    return next((code for words, code in _WORDS.items() if said.startswith(words)), 0)


@functools.lru_cache(maxsize=None)
def shared_files() -> Any:
    """hookshared, for a base that a hook loaded by path: the hook's own,
    whose locks are marked as a hook's, or one per process."""
    try:
        from . import hookshared
        return hookshared
    except ImportError:
        if (own := sys.modules.get("sp_hookshared")) is not None:      # so named by capture._backend_module
            return own
        import importlib.util
        spec = importlib.util.spec_from_file_location("sp_hookshared_for_base", Path(__file__).with_name("hookshared.py"))
        assert spec is not None and spec.loader is not None
        found = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(found)
        return found


@contextmanager
def restore_lock(root: Path, timeout: float | None, exclusive: bool = False) -> Iterator[None]:
    """Readers together, or a backup restore alone (``exclusive``).

    A reader passes the gate, takes the lock and lets the gate go. A restore
    takes the gate first, so that no new reader enters and starves it, then
    waits for the readers inside. A thread that is inside already goes on: at
    the gate it would wait for the restore that waits for it, or for itself.
    """
    files, key = shared_files(), os.path.realpath(root)
    inside = _local.__dict__.setdefault("inside", [])
    if key in inside and not exclusive:
        yield
        return
    alone = exclusive or files.fcntl is None
    with ExitStack() as held, ExitStack() as gate:
        if files.fcntl is not None:     # Windows has only locks for one: the lock alone, for each in turn
            _, passed = gate.enter_context(files.lock_file(root / RESTORE_GATE_LOCK, timeout_s=timeout, shared=not alone))
            if not passed:
                raise LedgerBusy("the message ledger is busy")
        _, taken = held.enter_context(files.lock_file(root / RESTORE_LOCK, timeout_s=timeout, shared=not alone))
        if not taken:
            raise LedgerBusy("the message ledger is busy")
        if not exclusive:
            gate.close()
        inside.append(key)
        held.callback(inside.remove, key)
        yield


@contextmanager
def _opened(path: Path, write: bool, timeout: float) -> Iterator[sqlite3.Connection]:
    """The base, to write or only to read. The SQLite of macOS, which the
    system's own Python uses, does not read a base in WAL mode that no other
    program has open unless it may write: there it may, and is told not to.
    Files then come and go beside the base, which a restore must not meet."""
    uri = path.resolve().as_uri()
    if write or sys.platform != "darwin":
        with closing(sqlite3.connect(uri + ("?mode=rw" if write else "?mode=ro"), uri=True, timeout=timeout)) as db:
            yield db
        return
    with closing(sqlite3.connect(uri + "?mode=ro", uri=True, timeout=timeout)) as db:
        try:
            db.execute("PRAGMA schema_version").fetchone()
            readable = True
        except sqlite3.OperationalError as exc:
            if _code_of(exc) not in (_CANTOPEN, _READONLY):
                raise
            readable = False
        if readable:
            yield db
            return
    # Without the lock's file nothing restores here yet, and a new one would
    # tell the hooks that a restore is over. A folder closed to writes has none.
    lockable = (path.parent / RESTORE_LOCK).exists() and os.access(path.parent, os.W_OK)
    with (restore_lock(path.parent, timeout) if lockable else nullcontext(),
          closing(sqlite3.connect(uri + "?mode=rw", uri=True, timeout=timeout)) as db):
        db.execute("PRAGMA query_only=ON")
        yield db


@contextmanager
def connection(root, *, write=False, timeout: float = LOCK_TIMEOUT_S):
    path = Path(root) / NAME
    try:
        with access(), _opened(path, write, timeout) as db, db:
            db.row_factory = sqlite3.Row
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
    except sqlite3.DatabaseError as exc:
        code = _code_of(exc)
        if code in (_BUSY, _LOCKED):
            raise LedgerBusy("the message ledger is busy") from exc
        if code in (_CORRUPT, _NOTADB):
            raise LedgerDamaged(f"{NAME} is damaged. Restore it from a backup.") from exc
        if code in (_IOERR, _CANTOPEN, _READONLY, _FULL):
            raise LedgerReadUnavailable(f"{NAME} cannot be accessed. Try again.") from exc
        raise


def initialize(root):
    """Import a consistent set, commit, then retire each verified source.

    The manifest lets startup finish a partially completed rename. Changed
    sources and conflicting destinations require inspection.
    """
    root = Path(root)
    legacy = root / "messages.csv"
    from . import hookshared
    guard = hookshared.locked(legacy, timeout_s=LOCK_TIMEOUT_S) if legacy.exists() else nullcontext(True)
    with access(), guard as held:
        if not held:
            raise LedgerBusy("the legacy message ledger is busy during migration")
        _initialize(root)
        lock = root / RESTORE_LOCK
        if not lock.exists():
            lock.touch(exist_ok=True)
        # A bare archive restored into a live server can acquire its first
        # ledger later, when a message is actually written.
        with _gate:
            for server in _servers:
                if server.root == root.resolve():
                    server._open()


def _ensure_delivery_columns(db: sqlite3.Connection) -> None:
    """Keep v1 readable by older builds. Serialize upgrades with other writers."""
    def missing():
        columns = {row[1] for row in db.execute("PRAGMA table_info(messages)")}
        return {"delivery", "team_id"} - columns

    if not db.in_transaction:
        if not missing():
            return
        db.execute("BEGIN IMMEDIATE")
    pending = missing()
    if "delivery" in pending:
        db.execute("ALTER TABLE messages ADD COLUMN delivery TEXT NOT NULL DEFAULT 'normal'")
    if "team_id" in pending:
        db.execute("ALTER TABLE messages ADD COLUMN team_id TEXT NOT NULL DEFAULT ''")


def _initialize(root):
    path = root / NAME
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        pass
    else:
        os.close(fd)
    with access(), closing(sqlite3.connect(path)) as db, db:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version > 1:
            raise ValueError(f"Unsupported message database version: {version}")
        if version == 1:
            _ensure_delivery_columns(db)
            return
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("BEGIN IMMEDIATE")
        columns = ", ".join(f"{field} TEXT NOT NULL DEFAULT ''" for field in FIELDS)
        db.execute(f"CREATE TABLE IF NOT EXISTS messages ({columns}, attempt INTEGER DEFAULT 0, archived INTEGER NOT NULL DEFAULT 0, exported INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(id))")
        _ensure_delivery_columns(db)
        for field in ("from_agent", "to_agent", "_return_key", "sent_at", "project"):
            db.execute(f"CREATE INDEX IF NOT EXISTS messages_{field} ON messages({field})")
        db.execute("CREATE INDEX IF NOT EXISTS pending_messages ON messages(to_agent, from_agent) "
                   f"WHERE {PENDING}")
        _ensure_query_indexes(db, in_tx=True)
        db.execute("CREATE TABLE IF NOT EXISTS imports (source TEXT PRIMARY KEY, digest TEXT, rows INTEGER)")
        db.execute("CREATE TABLE IF NOT EXISTS receipts (id TEXT, attempt INTEGER, kind TEXT, PRIMARY KEY(id,attempt,kind))")
        db.execute("CREATE TABLE IF NOT EXISTS csv_exports (project TEXT PRIMARY KEY, written INTEGER "
                   "NOT NULL DEFAULT 0, pending BLOB NOT NULL DEFAULT X'', rewrite INTEGER NOT NULL DEFAULT 0, "
                   "removed INTEGER NOT NULL DEFAULT 0, cutoff TEXT NOT NULL DEFAULT '')")
        db.execute("CREATE INDEX IF NOT EXISTS complete_messages ON messages(read_at) WHERE exported=0 AND read_at!=''")
        from .storage_sync import conflict_copy

        archive = (root / "messages-archive").glob("*.csv")
        sources = [root / "messages.csv", *sorted(path for path in archive if not conflict_copy(path))]
        retire = []
        for source in sources:
            if not source.exists():
                continue
            name = source.relative_to(root).as_posix()
            digest = hashlib.sha256(source.read_bytes()).hexdigest()
            target = source.with_suffix(".csv.imported")
            if target.exists():
                raise ValueError(f"Import destination already exists: {target}")
            previous = db.execute("SELECT digest FROM imports WHERE source=?", (name,)).fetchone()
            if previous:
                if previous[0] != digest:
                    raise ValueError(f"Source changed after import: {source}")
            else:
                seen = set()
                with source.open(encoding="utf-8-sig", newline="") as fh:
                    reader = csv.DictReader(fh, strict=True)
                    if not {"id", "from_agent", "to_agent", "text"}.issubset(reader.fieldnames or ()):
                        raise ValueError(f"Invalid message header: {source}")
                    for row in reader:
                        key = row["id"]
                        if not key or key in seen or None in row or None in row.values():
                            raise ValueError(f"Invalid or repeated message in {source}, line {reader.line_num}")
                        seen.add(key)
                        # A cut-off archive move may leave the current row in both files.
                        inserted = db.execute(INSERT + " ON CONFLICT(id) DO NOTHING", tuple(row.get(f, "") for f in FIELDS))
                        if name != "messages.csv" and inserted.rowcount:
                            db.execute("UPDATE messages SET archived=1 WHERE id=?", (key,))
                        if (inserted.rowcount and row.get("read_at") and row.get("delivered_via")
                                and not row.get("codex_thread") and row.get("terminal_state") not in ("reserved", "sending")):
                            db.execute("UPDATE messages SET exported=1 WHERE id=?", (key,))
                count = sum(1 for row in db.execute("SELECT id FROM messages") if row[0] in seen)
                if count != len(seen):
                    raise ValueError(f"Message count mismatch: {source}")
                db.execute("INSERT INTO imports VALUES (?,?,?)", (name, digest, count))
            retire.append((source, target))
    for source, target in retire:
        source.rename(target)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA user_version=1")


def check_snapshot(root):
    """Validate and upgrade only the staged private copy before the restore records its fingerprint."""
    uri = (Path(root) / NAME).resolve().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        if db.execute("PRAGMA user_version").fetchone()[0] != 1:
            raise LedgerDamaged("unsupported message database version")
        if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise LedgerDamaged("damaged message database")
        db.execute(f"SELECT {FIELD_LIST},attempt,archived,exported FROM messages LIMIT 0")
        db.execute("SELECT source,digest,rows FROM imports LIMIT 0")
        db.execute("SELECT id,attempt,kind FROM receipts LIMIT 0")
        db.execute("SELECT project,written,pending,rewrite,removed,cutoff FROM csv_exports LIMIT 0")
    # Changing the installed file after fingerprinting would break interrupted restore recovery.
    _initialize(Path(root))


def backup(path, output):
    with connection(Path(path).parent) as source, closing(sqlite3.connect(output)) as dest:
        source.backup(dest)
