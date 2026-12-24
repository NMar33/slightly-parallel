"""Disposable leases. Loss of the checkpoint closes the gate on old work."""
from contextlib import closing, contextmanager
import logging
from pathlib import Path
import re
import sqlite3
import stat
from uuid import uuid4

from .. import clocktime, file_safety
from . import unchanged

_RUNTIME = re.compile(r"agentops\.sqlite(?:-journal|-shm|-wal)?(?:\.damaged-(?:([1-9][0-9]{9})-)?([a-f0-9]{32}))?")


def runtime_file(relative: Path):
    """Only this data root's disposable database and its own quarantine names."""
    return _RUNTIME.fullmatch(relative.name) if relative.parent == Path("agentops") else None


def maintain(root: Path) -> None:
    from .. import app_settings

    folder = root / "agentops"
    if (not folder.is_dir() or file_safety.cleanup_boundary(folder)
            or file_safety.contains_linux_mount(folder)):
        return
    for path in folder.iterdir():
        match = runtime_file(path.relative_to(root))
        if not match or not match[2]:
            continue
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or file_safety.cleanup_boundary(path):
                continue
            if not match[1]:
                # On Windows ctime is creation time. Date old names at first observation.
                dated = path.with_name(path.name[:-32] + f"{int(clocktime.now().timestamp())}-{match[2]}")
                if not dated.exists() and not dated.is_symlink() and path.lstat() == info:
                    path.rename(dated)
                continue
            with app_settings.retention_limit(root, "storage.agentops_damaged_days") as days:
                if days is None:
                    return
                age = clocktime.now().timestamp() - int(match[1])
                if age <= days * 86400:
                    continue
                if file_safety.cleanup_boundary(folder) or path.lstat() != info:
                    continue
                path.unlink()
            logging.getLogger(__name__).info("Removed agentops/%s, age %.2f days", path.name, age / 86400)
        except FileNotFoundError:
            continue


def _connect(path, cursor):
    db = sqlite3.connect(path)
    try:
        with db:
            if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
                raise sqlite3.DatabaseError("Damaged runtime")
            db.execute("CREATE TABLE IF NOT EXISTS checkpoint(singleton INTEGER PRIMARY KEY, "
                       "cursor INTEGER, uncertain INTEGER)")
            db.execute("CREATE TABLE IF NOT EXISTS leases(id TEXT PRIMARY KEY, object_id TEXT, "
                       "operation TEXT, owner TEXT, until_at TEXT)")
            db.execute("INSERT OR IGNORE INTO checkpoint VALUES(1,?,?)", (cursor, cursor))
            saved, uncertain = db.execute("SELECT cursor,uncertain FROM checkpoint WHERE singleton=1").fetchone()
            if saved != cursor:
                db.execute("DELETE FROM leases")
                db.execute("UPDATE checkpoint SET cursor=?, uncertain=?", (cursor, cursor))
                uncertain = cursor
        return db, uncertain
    except BaseException:
        db.close()
        raise


@contextmanager
def runtime(folder, cursor):
    path = folder / "agentops.sqlite"
    try:
        db, uncertain = _connect(path, cursor)
    except sqlite3.DatabaseError as exc:
        code = getattr(exc, "sqlite_errorcode", 0) & 255
        if code not in (sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_CORRUPT) and str(exc) != "Damaged runtime":
            raise
        suffix = f"{int(clocktime.now().timestamp())}-{uuid4().hex}"
        for extra in ("", "-journal", "-shm", "-wal"):
            part = folder / (path.name + extra)
            if part.exists():
                part.rename(folder / (part.name + ".damaged-" + suffix))
        db, uncertain = _connect(path, cursor)
    with closing(db), db:
        yield db, uncertain


def uncertainty(folder, cursor, leases=None):
    """A read never repairs files. A missing or unreadable checkpoint fails closed."""
    path = folder / "agentops.sqlite"

    def load():
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            return (db.execute("SELECT cursor,uncertain FROM checkpoint WHERE singleton=1").fetchone(),
                    db.execute("SELECT id,until_at FROM leases").fetchall())

    try:
        # Each commit writes the file itself: the database keeps a rollback journal, no WAL.
        row, held = unchanged.read(path, "checkpoint", load)
    except (sqlite3.DatabaseError, OSError):
        return cursor
    if not row or row[0] != cursor:
        return cursor
    if leases is not None:
        leases.update(held)
    return row[1]
