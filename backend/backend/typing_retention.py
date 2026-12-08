"""Keep daily typing reports and key totals when the terminal log reaches its size limit."""

from __future__ import annotations

import calendar
import hashlib
import os
import shutil
import sqlite3
import tempfile
from contextlib import closing
from datetime import date, datetime
from pathlib import Path
from typing import BinaryIO, Iterator

from . import app_settings
from .file_safety import acquire_flock, atomic_write, lock_path
from .hookshared import replace_file

HEADER = b"at,terminal,project,agent_id,keys\n"


def _quarantine(path: Path, data: bytes) -> None:
    # A retry after a crash keeps the same original bytes exactly once.
    dest = path.parent / "typing-recovery" / hashlib.sha256(data).hexdigest()
    atomic_write(dest, data, mode=0o600)


def repair_tail(path: Path, stream: BinaryIO) -> None:
    """Under the writer lock, isolate a partial final record before another append."""
    end = stream.seek(0, os.SEEK_END)
    if not end:
        return
    stream.seek(end - 1)
    if stream.read(1) == b"\n":
        return
    offset = end
    while offset:
        start = max(0, offset - 4096)
        stream.seek(start)
        split = stream.read(offset - start).rfind(b"\n")
        offset = start
        if split >= 0:
            offset += split + 1
            break
    stream.seek(offset)
    tail = stream.read()
    _quarantine(path, tail)
    stream.truncate(offset)
    stream.seek(0, os.SEEK_END)


def _reports(stream: BinaryIO, size: int) -> Iterator[tuple]:
    if stream.readline().rstrip(b"\r\n") != HEADER.rstrip():
        raise ValueError("unknown typing.csv header")
    while stream.tell() < size:
        line = stream.readline(size - stream.tell())
        if not line:
            raise OSError("typing history shrank while compacting")
        try:
            at, terminal, project, agent, keys = line.decode().rstrip("\r\n").split(",")
            datetime.strptime(at, "%Y-%m-%dT%H:%M:%S")
            count = int(keys)
        except ValueError:
            _quarantine(Path(stream.name), line)
            continue
        yield at[:16], terminal, project, agent, at, count


def compact(path: Path, *, high: int, target: int, months: int, today: date) -> None:
    try:
        if path.stat().st_size < high:
            return
    except FileNotFoundError:
        return
    month = today.year * 12 + today.month - 1 - months
    year, index = divmod(month, 12)
    cutoff = date(year, index + 1, min(today.day, calendar.monthrange(year, index + 1)[1])).isoformat()
    with tempfile.TemporaryDirectory(dir=path.parent) as scratch:
        result = Path(scratch) / "typing.csv"
        with closing(sqlite3.connect(Path(scratch) / "minutes.sqlite")) as db:
            db.execute("CREATE TABLE minutes (minute, terminal, project, agent, at, keys INTEGER, "
                       "PRIMARY KEY(minute, terminal, project, agent)) WITHOUT ROWID")
            with path.open("r+b") as stream:
                with acquire_flock(lock_path(path), mode="a"):
                    repair_tail(path, stream)
                    original = os.fstat(stream.fileno())
                    stream.seek(0)
                db.executemany("INSERT INTO minutes VALUES(?,?,?,?,?,?) "
                               "ON CONFLICT DO UPDATE SET at=max(at, excluded.at), keys=keys+excluded.keys",
                               _reports(stream, original.st_size))
            # SQLite counts bytes in UTF-8, including four commas and the newline.
            total = len(HEADER) + db.execute(
                "SELECT coalesce(sum(length(cast(at||terminal||project||agent||keys AS blob))+5),0) FROM minutes"
            ).fetchone()[0]
            with result.open("wb") as out:
                out.write(HEADER)
                for at, terminal, project, agent, keys in db.execute(
                    "SELECT at,terminal,project,agent,keys FROM minutes ORDER BY minute,at,terminal,project,agent"
                ):
                    line = f"{at},{terminal},{project},{agent},{keys}\n".encode()
                    if total > target and at[:10] < cutoff:
                        total -= len(line)
                    else:
                        out.write(line)
        with acquire_flock(lock_path(path), mode="a"):
            with path.open("rb") as current, result.open("ab") as out:
                stat = os.fstat(current.fileno())
                if not os.path.samestat(stat, original) or stat.st_size < original.st_size:
                    return
                current.seek(original.st_size)
                shutil.copyfileobj(current, out)
                out.flush()
                os.fsync(out.fileno())
            replace_file(result, path)


def maintain(root: Path) -> None:
    from . import termlib

    settings = app_settings.load(root)
    compact(root / termlib.FOLDER / termlib.TYPING, high=settings.get("storage.typing_high_mb", 200) * 1024**2,
            target=settings.get("storage.typing_low_mb", 150) * 1024**2,
            months=settings.get("storage.typing_months", 14), today=date.today())
