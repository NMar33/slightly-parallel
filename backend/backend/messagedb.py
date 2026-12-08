"""Server-owned message database. All connections have operation-local lifetimes."""
import csv
import hashlib
import os
import sqlite3
import threading
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path

NAME = "sp.sqlite"
LOCK_TIMEOUT_S = 3.0
FIELDS = (
    "id", "project", "from_agent", "to_agent", "text", "sent_at", "reply_to",
    "delivered_at", "delivered_via", "landed_at", "landed_turn", "read_at",
    "strayed", "codex_thread", "codex_checked", "terminal_sid", "terminal_state",
    "wait_reason", "wait_reported_at", "wait_reminded_at", "_return_key",
)
FIELD_LIST = ", ".join(FIELDS)
INSERT = f"INSERT INTO messages ({FIELD_LIST}) VALUES ({', '.join('?' for _ in FIELDS)})"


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
def restoring():
    global _restoring
    with _gate:
        _gate.wait_for(lambda: _restoring is None)
        _restoring = threading.get_ident()
        _gate.wait_for(lambda: _active == 0)
    try:
        yield
    finally:
        with _gate:
            _restoring = None
            _gate.notify_all()


@contextmanager
def connection(root, *, write=False, timeout: float = LOCK_TIMEOUT_S):
    path = Path(root) / NAME
    uri = path.resolve().as_uri() + ("?mode=rw" if write else "?mode=ro")
    try:
        with access(), closing(sqlite3.connect(uri, uri=True, timeout=timeout)) as db, db:
            db.row_factory = sqlite3.Row
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
    except sqlite3.DatabaseError as exc:
        code = getattr(exc, "sqlite_errorcode", 0) & 255
        if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise LedgerBusy("the message ledger is busy") from exc
        if code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
            raise LedgerDamaged(f"{NAME} is damaged. Restore it from a backup.") from exc
        if code in (sqlite3.SQLITE_IOERR, sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_READONLY, sqlite3.SQLITE_FULL):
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
            return
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("BEGIN IMMEDIATE")
        columns = ", ".join(f"{field} TEXT NOT NULL DEFAULT ''" for field in FIELDS)
        db.execute(f"CREATE TABLE IF NOT EXISTS messages ({columns}, attempt INTEGER DEFAULT 0, archived INTEGER NOT NULL DEFAULT 0, exported INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(id))")
        for field in ("from_agent", "to_agent", "_return_key", "sent_at", "project"):
            db.execute(f"CREATE INDEX IF NOT EXISTS messages_{field} ON messages({field})")
        db.execute("CREATE INDEX IF NOT EXISTS pending_messages ON messages(to_agent, from_agent) "
                   "WHERE archived=0 AND delivered_via=''")
        db.execute("CREATE TABLE IF NOT EXISTS imports (source TEXT PRIMARY KEY, digest TEXT, rows INTEGER)")
        db.execute("CREATE TABLE IF NOT EXISTS receipts (id TEXT, attempt INTEGER, kind TEXT, PRIMARY KEY(id,attempt,kind))")
        db.execute("CREATE TABLE IF NOT EXISTS csv_exports (project TEXT PRIMARY KEY, written INTEGER "
                   "NOT NULL DEFAULT 0, pending BLOB NOT NULL DEFAULT X'', rewrite INTEGER NOT NULL DEFAULT 0, "
                   "removed INTEGER NOT NULL DEFAULT 0, cutoff TEXT NOT NULL DEFAULT '')")
        db.execute("CREATE INDEX IF NOT EXISTS complete_messages ON messages(read_at) WHERE exported=0 AND read_at!=''")
        sources = [root / "messages.csv", *sorted((root / "messages-archive").glob("*.csv"))]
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


def backup(path, output):
    with connection(Path(path).parent) as source, closing(sqlite3.connect(output)) as dest:
        source.backup(dest)
