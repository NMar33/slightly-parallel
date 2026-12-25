"""CSV read/append/rewrite primitives for the mutual tables.

Concurrency model: every mutating operation on ``<table>.csv`` takes an
exclusive ``flock`` on a *sidecar* lock file (``<table>.csv.lock``). The lock
file is never replaced, so the lock stays meaningful across the
write-temp-then-rename pattern used by :func:`rewrite_rows` — locking the data
file itself would leave a second writer holding a lock on a deleted inode.
"""

from __future__ import annotations

import csv
import errno
import io
import logging
import os
import shutil
import tempfile
from contextlib import contextmanager, nullcontext
from itertools import zip_longest
from pathlib import Path
from typing import IO, Any, Callable, Iterable, Iterator, NamedTuple, Sequence, cast

from . import file_safety
from .entities import DONE_MOVE_COLUMN, DONE_MOVE_REOPENED, ENTITIES, is_done
from .file_safety import acquire_flock

log = logging.getLogger(__name__)


def lock_path(csv_path: Path) -> Path:
    return csv_path.with_name(csv_path.name + ".lock")


def as_int(value: Any, default: int = 0) -> int:
    """A ledger cell as a whole number; ``default`` for an empty or damaged
    one (a hand-edited row never takes a whole reader down)."""
    try:
        return int(str(value or "").strip() or default)
    except (TypeError, ValueError):
        return default


def csv_escape(value: Any) -> str:
    """RFC-4180 minimal-quoting single-field encoder."""
    if value is None:
        return ""
    s = str(value)
    if any(ch in s for ch in (",", '"', "\n", "\r")):
        return '"' + s.replace('"', '""') + '"'
    return s


class DamagedFile(Exception):
    """A ledger that cannot be read row for row: rewriting it from what was
    read would lose the rows it hides. The server answers 409 with this text."""


class CsvReadUnavailable(OSError):
    """The ledger could not be read before a write."""


def read_rows_for_write(csv_path: Path) -> list[dict[str, str]]:
    """A validated snapshot for checks that precede a write."""
    return _read_for_write(csv_path)[1]


def swallowed_rows(csv_path: Path) -> list[int]:
    """Lines where a quote left open makes the reader take the next rows as
    part of one field: the record numbers (the header is 1) whose fields hold
    whole rows of this file. Empty when the file reads row for row, and for a
    file with no ``id`` column (nothing to tell a row from prose by).

    A text field may hold line breaks and commas — a note's paragraphs do.
    It does not hold a line that parses into as many fields as the header
    and starts with an id of this file's kind (``tk_…``, ``nt_…``).
    """
    if not csv_path.exists():
        return []
    out: list[int] = []
    with open(csv_path, encoding="utf-8-sig", newline="") as fh:
        reader = csv.reader(fh)
        header = [c.strip() for c in next(reader, [])]
        if len(header) < 4 or "id" not in header:
            return []
        width, at = len(header), header.index("id")
        kinds: set[str] = set()
        try:
            for n, row in enumerate(reader, start=2):
                if at < len(row) and "_" in row[at]:
                    kinds.add(row[at].split("_", 1)[0] + "_")
                for field in row:
                    if "\n" not in field:
                        continue
                    for ln in field.split("\n")[1:]:
                        cells = next(csv.reader([ln]), []) if ln.strip() else []
                        if len(cells) >= width - 1 and at < len(cells) and \
                                any(cells[at].startswith(k) and len(cells[at]) > len(k) + 2 for k in kinds):
                            out.append(n)
                            break
                    else:
                        continue
                    break
        except csv.Error:
            out.append(reader.line_num)
    return out


def read_rows(csv_path: Path, *, strict: bool = False) -> list[dict[str, str]]:
    """All rows as dicts (empty list if the file is missing)."""
    if not csv_path.exists():
        return []
    with open(csv_path, encoding="utf-8-sig", newline="") as fh:
        rd = csv.DictReader(fh, strict=strict)
        # A header cell with spaces around it ("id, title") names the same
        # column as the stripped header the writers use; keyed raw, every
        # r.get("title") read "" and the first rewrite emptied the column.
        rd.fieldnames = [f.strip() for f in rd.fieldnames or []]
        return list(rd)


def read_task_row(data_root: Path, task_id: str, *, for_write: bool = False) -> dict[str, str] | None:
    """The task's row as its file has it now, or None. The view (tasks_mutual) adds
    the overlays' columns, but under a write lock it can be behind the file."""
    read = read_rows_for_write if for_write else read_rows
    return next((r for r in read(data_root / ENTITIES["task"].csv) if r.get("id") == task_id), None)


def _damaged_csv(path: Path, line: int | None, reason: str) -> DamagedFile:
    location = f" near line {line}" if line is not None else ""
    repair = "Fix that line" if line is not None else "Fix the file"
    return DamagedFile(f"{path.name} is damaged{location}: {reason}. Nothing was written. "
                       f"{repair} or restore the file from a backup.")


@contextmanager
def _classify_read_error(csv_path: Path) -> Iterator[None]:
    try:
        yield
    except UnicodeDecodeError as exc:
        # Decoding reads ahead, so there is no reliable line number.
        raise _damaged_csv(csv_path, None, "the file contains invalid UTF-8") from exc
    except csv.Error as exc:
        raise _damaged_csv(csv_path, None, "the CSV cannot be parsed") from exc
    except OSError as exc:
        raise CsvReadUnavailable(f"{csv_path.name} cannot be read. Try again.") from exc


def _read_for_write(csv_path: Path, *, collect: bool = True) -> tuple[list[str], list[dict[str, str]]]:
    """Check every record under the writer's lock. Keep short legacy rows."""
    rows: list[dict[str, str]] = []
    with _classify_read_error(csv_path):
        try:
            source = open(csv_path, encoding="utf-8-sig", newline="")
        except FileNotFoundError:
            return [], rows
        with source as handle:
            records = _checked_records(csv_path, handle)
            header = [cell.strip() for cell in next(records, [])]
            for cells in records:
                if cells and collect:
                    # Like DictReader, missing cells in a short row are None.
                    rows.append(cast(dict[str, str], dict(zip_longest(header, cells))))
    return header, rows


def _checked_records(csv_path: Path, text: Iterable[str], width: int | None = None) -> Iterator[list[str]]:
    """Each record of a ledger's text, or DamagedFile: the one rule for what a writer accepts. The first
    record is the header, unless the ``width`` of the header above the text is given."""
    reader = csv.reader(text, strict=True)
    try:
        for cells in reader:
            if width is None:
                width = len(cells)
            elif len(cells) > width:
                raise _damaged_csv(csv_path, reader.line_num, "the record is wider than the header")
            yield cells
    except csv.Error as exc:
        reason = "a quote is left open or the CSV cannot be parsed"
        raise _damaged_csv(csv_path, max(reader.line_num, 1), reason) from exc


def append_row(csv_path: Path, columns: Sequence[str], row: dict[str, Any]) -> None:
    """Append one row, writing the header first when the file is new.

    The header check happens *inside* the lock so two concurrent creators
    cannot both write a header.

    A damaged file is refused wherever the damage is, so the file is read
    whole; but not again while it is exactly as this function left it.
    """
    with acquire_flock(lock_path(csv_path), mode="a"):
        left = _left_whole.pop(csv_path, None)   # whatever fails below, the next append reads the file whole
        found = _file_state(csv_path)
        _set_torn_tail_aside(csv_path)
        before = _file_state(csv_path)
        if left is not None and left.state == found == before:
            width = left.width
        else:
            width = len(_read_for_write(csv_path, collect=False)[0])
        written = _append_locked(csv_path, columns, row)
        width = _width_if_whole(csv_path, written, width if before and before[0] else None)
        after = _file_state(csv_path)
        size, number = (before[0], before[2]) if before else (0, after and after[2])
        # Whole before, and nothing but our own row since: anybody else's bytes make another size.
        if width and after and (after[0], after[2]) == (size + len(written.encode("utf-8")), number):
            if len(_left_whole) >= 2000:
                _left_whole.clear()
            _left_whole[csv_path] = _Left(after, width)


class _Left(NamedTuple):
    state: tuple[int, ...]
    width: int   # of the header


#: Each file append_row checked whole and wrote last, in the state it left it in. Kept by this process
#: only, and used under the file's lock. Another writer of ours takes that lock and appends (another
#: size) or replaces the file (another inode); so does a restore. What is not seen: an edit in place
#: that keeps the size, made during our own append or within one tick of the disk's clock after it. On
#: Windows, which keeps no time of change, also one that sets the old modification time again.
_left_whole: dict[Path, _Left] = {}


def _file_state(path: Path) -> tuple[int, ...] | None:
    """Size, modification time, file number, time of change, device."""
    try:
        return file_safety.file_stamp(path, include_ctime=True, include_device=True)
    except OSError:
        return None


def _width_if_whole(csv_path: Path, written: str, width: int | None) -> int:
    """The header's width when a full read would accept what was just written, else 0. ``width``: of the
    header already in the file; None when ``written`` begins with it."""
    try:
        records = list(_checked_records(csv_path, io.StringIO(written, newline=""), width))
    except DamagedFile:
        return 0
    return (len(records[0]) if width is None else width) if records else 0


def append_if_absent(
    csv_path: Path,
    columns: Sequence[str],
    row: dict[str, Any],
    same: "Callable[[dict[str, str]], bool] | None" = None,
    *,
    held: bool = False,
    replace_taken_id: "Callable[[set[str]], str] | None" = None,
    before_append: Callable[[], None] | None = None,
    after_append: Callable[[], None] | None = None,
) -> dict[str, str] | None:
    """Append ``row`` unless the file already holds it; the check and the
    write are one step under the lock.

    ``same`` says which stored row counts as this one (by default: the same
    ``id``). Returns the stored row when there is one — nothing is written —
    and ``None`` when the row was appended. A create that looked first and
    appended after let two identical posts both pass the look. A caller
    deduplicating by content can supply an ID allocator for a different row
    whose proposed ID is taken. The allocator also runs under the lock.
    ``before_append`` writes any required companion file under the same lock.
    ``after_append`` runs only for the appended row, under the same lock.
    With held=True the caller already holds the sidecar lock.
    If it fails, truncate the append back to its starting byte offset.
    """
    if same is None:
        rid = str(row.get("id") or "")
        same = lambda r: r.get("id") == rid  # noqa: E731
    with nullcontext() if held else acquire_flock(lock_path(csv_path), mode="a"):
        _set_torn_tail_aside(csv_path)
        _, stored = _read_for_write(csv_path)
        for r in stored:
            if same(r):
                return r
        if replace_taken_id is not None:
            taken = {r.get("id", "") for r in stored}
            if row.get("id") in taken:
                row["id"] = replace_taken_id(taken)
        if before_append is not None:
            before_append()
        _append_locked(csv_path, columns, row, after_append=after_append)
        return None


def append_checked(
    csv_path: Path,
    columns: Sequence[str],
    row: dict[str, Any],
    check: "Callable[[list[dict[str, str]]], str | None]",
    *,
    held: bool = False,
) -> str | None:
    """Append ``row`` when ``check`` passes on the rows already there; the
    read, the check and the write are one step under the lock.

    ``check`` gets the stored rows in file order and returns a refusal (one
    line) or None. A refusal is returned and nothing is written. A file that
    cannot be read raises: it is never taken for an empty one (P17).
    ``held``: the caller holds the file's lock already (``lock_path``)."""
    if held:
        return _check_then_append(csv_path, columns, row, check)
    with acquire_flock(lock_path(csv_path), mode="a"):
        return _check_then_append(csv_path, columns, row, check)


def _check_then_append(csv_path: Path, columns: Sequence[str], row: dict[str, Any],
                       check: "Callable[[list[dict[str, str]]], str | None]") -> str | None:
    _set_torn_tail_aside(csv_path)
    _, stored = _read_for_write(csv_path)
    refusal = check(stored)
    if refusal:
        return refusal
    _append_locked(csv_path, columns, row)
    return None


def _flush_csv(file: IO[Any]) -> None:
    file.flush()
    if file_safety.DURABLE:
        os.fsync(file.fileno())


def prepare_append(csv_path: Path, columns: Sequence[str]) -> Callable[[dict[str, Any]], None]:
    """Validate an append now and return its writer. The caller holds the lock
    from preparation through the last append."""
    _set_torn_tail_aside(csv_path)
    _read_for_write(csv_path, collect=False)
    append = _prepare_append(csv_path, columns)

    def write(row: dict[str, Any]) -> None:
        append(row)

    return write


def _append_locked(csv_path: Path, columns: Sequence[str], row: dict[str, Any], *,
                   after_append: Callable[[], None] | None = None) -> str:
    return _prepare_append(csv_path, columns, after_append=after_append)(row)


def _prepare_append(csv_path: Path, columns: Sequence[str], *,
                    after_append: Callable[[], None] | None = None) -> Callable[[dict[str, Any]], str]:
    """The writer of the next rows. It returns what it added to the file; "" when it replaced the file."""
    write_header = not csv_path.exists() or csv_path.stat().st_size == 0
    separator = not write_header and _ends_open(csv_path)
    cols = list(columns)
    upgrade = None
    if not write_header:
        cols, upgrade = _header_upgrade(csv_path, columns)
        if upgrade is not None:
            separator = False  # The replacement ends with a line break.

    def append(row: dict[str, Any]) -> str:
        nonlocal write_header, separator, upgrade
        payload = ""
        line = ",".join(csv_escape(row.get(c, "")) for c in cols) + "\n"
        if upgrade is not None:
            # Publish the widened schema and its first new row in one rename.
            if after_append is None:
                _write_header_upgrade(csv_path, upgrade + line)
            else:
                # Reserve the original bytes before publication. Restoring
                # them after a failed detail write requires only a rename.
                with tempfile.TemporaryDirectory(dir=csv_path.parent) as backup_dir:
                    backup = Path(backup_dir) / csv_path.name
                    shutil.copy2(csv_path, backup)
                    _write_header_upgrade(csv_path, upgrade + line)
                    try:
                        after_append()
                    except BaseException:
                        file_safety.replace_file(backup, csv_path)
                        raise
            upgrade = None
        else:
            existed = csv_path.exists()
            start = csv_path.stat().st_size if existed else 0
            prefix = ",".join(cols) + "\n" if write_header else "\n" if separator else ""
            payload = prefix + line
            receipt = file_safety.write_append_receipt(
                csv_path, start, payload.encode("utf-8"), store_payload=True
            )
            try:
                with open(csv_path, "a", encoding="utf-8", newline="") as fh:
                    if fh.write(payload) != len(payload):
                        raise OSError(errno.EIO, "short CSV append", csv_path)
                    _flush_csv(fh)
                if after_append is not None:
                    after_append()
                receipt.unlink(missing_ok=True)
            except BaseException:
                # Flush and close can also fail after writing a prefix; keep the
                # append receipt until rollback completes.
                if not existed:
                    csv_path.unlink(missing_ok=True)
                elif csv_path.exists() and csv_path.stat().st_size != start:
                    with open(csv_path, "r+b") as rollback:
                        rollback.truncate(start)
                        _flush_csv(rollback)
                try:
                    receipt.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
        write_header = separator = False
        return payload

    return append


#: Where a torn last record goes: a file beside the ledger, «tasks.csv.torn»
#: for tasks.csv; appended to, never written over. One place to change.
TORN_SUFFIX = ".torn"


def torn_path(csv_path: Path) -> Path:
    return csv_path.with_name(csv_path.name + TORN_SUFFIX)


def _last_record_start(data: bytes) -> int:
    """The byte where the file's last record starts (a quoted field may hold
    line breaks, so this is not always the last line)."""
    lines = data.splitlines(keepends=True)
    offsets, at = [], 0
    for line in lines:
        offsets.append(at)
        at += len(line)
    text = [line.decode("utf-8", errors="replace") for line in lines]
    reader = csv.reader(iter(text), strict=True)
    last = 0
    while True:
        before = reader.line_num          # the lines every earlier record took
        try:
            if next(reader, None) is None:
                break
        except csv.Error:
            last = before                 # a quote left open at the end: it began here
            break
        last = before
    return offsets[last] if last < len(offsets) else len(data)


def _set_torn_tail_aside(csv_path: Path) -> int:
    """Under the writer's lock, before it writes: settle any append receipt
    left by a killed writer (moving verified incomplete payload prefix bytes to
    «<file>.torn» before truncating), and otherwise move a structural last
    record cut short (no line break after it, and fewer cells than its
    neighbour) aside. A full last row saved by hand without a line break is
    never touched.

    Not caught without an append receipt: a hand-saved row cut inside the last
    field leaves as many cells as the record before it, so it reads as a
    complete row and is preserved rather than guessed by prefix."""

    def _rescue_receipt_tail(target: Path, start: int, tail_bytes: bytes) -> tuple[int | None, int]:
        if start == 0:
            first_break = tail_bytes.find(b"\n")
            if first_break < 0:
                return None, len(tail_bytes)
            row_tail = tail_bytes[first_break + 1 :].rstrip(b"\r\n")
            if row_tail:
                _move_tail_bytes(target, first_break + 1, row_tail, truncate_file=False)
            return first_break + 1, len(row_tail)
        row_tail = tail_bytes.lstrip(b"\r\n").rstrip(b"\r\n")
        if row_tail:
            _move_tail_bytes(target, start, row_tail, truncate_file=False)
            return start, len(row_tail)
        return start, len(tail_bytes)

    settled = file_safety.settle_append_receipt(
        csv_path, strict=False, before_truncate=_rescue_receipt_tail
    )
    if settled.status == "rolled_back" and settled.moved_bytes:
        return settled.moved_bytes
    try:
        if csv_path.stat().st_size == 0 or not _ends_open(csv_path):
            return 0
    except FileNotFoundError:
        return 0
    data = csv_path.read_bytes()
    first_break = data.find(b"\n")
    if first_break < 0:
        return 0                # the header alone, unfinished: nothing to move
    start = max(_last_record_start(data), first_break + 1)
    tail = data[start:]
    # An append writes as many cells as the record before it: a last row as
    # wide as its neighbour is complete (an older row, before the header
    # grew, saved by hand without a line break), however narrow next to the
    # header.
    before = list(csv.reader(io.StringIO(data[:start].decode("utf-8-sig", errors="replace"), newline="")))
    width = len(before[-1]) if before else 0
    try:
        cells = list(csv.reader([tail.decode("utf-8", errors="replace")], strict=True))
    except csv.Error:
        return 0                # a quote left open: refused by the read that follows
    if not tail or len(cells) != 1 or len(cells[0]) >= width:
        return 0
    return _move_tail_bytes(csv_path, start, tail)


def _move_tail_bytes(csv_path: Path, start: int, tail: bytes, *, truncate_file: bool = True) -> int:
    with open(torn_path(csv_path), "ab") as fh:
        fh.write(tail + b"\n")
        _flush_csv(fh)
    if truncate_file:
        with open(csv_path, "r+b") as fh:
            fh.truncate(start)
            _flush_csv(fh)
    log.warning("%s: its last record was cut short (%d bytes, a crash mid-append); "
                "moved to %s", csv_path.name, len(tail), torn_path(csv_path).name)
    return len(tail)


def _ends_open(csv_path: Path) -> bool:
    """True when the file's last line has no line break: a file saved by
    hand without one, or an append cut short. The next row written straight
    after it would be glued onto that line."""
    with _classify_read_error(csv_path), open(csv_path, "rb") as fh:
        fh.seek(-1, os.SEEK_END)
        return fh.read(1) not in (b"\n", b"\r")


def _header_upgrade(csv_path: Path, columns: Sequence[str]) -> tuple[list[str], str | None]:
    """Return the column order and, when needed, the replacement CSV."""
    with _classify_read_error(csv_path), open(csv_path, encoding="utf-8-sig", newline="") as fh:
        first = next(csv.reader(fh), [])
    existing = [c.strip() for c in first if c.strip()]
    missing = [c for c in columns if c not in existing]
    if not existing:
        return list(columns), None
    if not missing:
        return existing, None
    merged = existing + missing
    rows = read_rows_for_write(csv_path)
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=merged, extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return merged, buf.getvalue()


def _write_header_upgrade(csv_path: Path, upgrade: str) -> None:
    tmp = csv_path.with_suffix(csv_path.suffix + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8", newline="") as fh:
            if fh.write(upgrade) != len(upgrade):
                raise OSError(errno.EIO, "short CSV replacement", tmp)
            _flush_csv(fh)
        file_safety.replace_file(tmp, csv_path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _upgrade_header(csv_path: Path, columns: Sequence[str]) -> list[str]:
    """Extend the schema for callers that migrate a ledger under its lock."""
    cols, upgrade = _header_upgrade(csv_path, columns)
    if upgrade is not None:
        _write_header_upgrade(csv_path, upgrade)
    return cols


class LedgerWriteError(OSError):
    """The ledger changed and its own incomplete write could not be undone."""

    def __init__(self, cause: OSError, *, schema_only: bool = False) -> None:
        super().__init__(cause.errno, cause.strerror or str(cause))
        self.schema_only = schema_only


class RowUndo:
    """Undo one ledger record using its original byte position.

    An append after our record stays on disk. Any change to the prefix or
    to our record makes us refuse the splice and let the caller report what
    landed, rather than taking a chance on another record's bytes.
    """

    def __init__(self, path: Path, before: bytes | None, prefix: bytes, old: bytes,
                 new: bytes, *, schema_changed: bool = False) -> None:
        self.path = path
        self.before = before
        self.prefix = prefix
        self.old = old
        self.new = new
        self.schema_changed = schema_changed

    def __call__(self) -> None:
        with acquire_flock(lock_path(self.path), mode="a"):
            data = self.path.read_bytes()
            written = self.prefix + self.new
            if not data.startswith(written):
                raise OSError(f"{self.path.name}: the record or its prefix changed during rollback")
            if data == written and not self.old:
                if self.before is None:
                    self.path.unlink()
                else:
                    os.truncate(self.path, len(self.before))
            else:
                file_safety.atomic_write(self.path, self.prefix + self.old + data[len(written):])
            if self.schema_changed:
                raise LedgerWriteError(OSError(f"{self.path.name}: the header was extended"), schema_only=True)


def _append_version_row(csv_path: Path, columns: Sequence[str], row: dict[str, Any],
                        before: bytes | None, header: list[str]) -> RowUndo:
    """Append a version row with the same format as the regular writer."""
    schema_changed = bool(header and any(c not in header for c in columns))
    if before:
        cols, upgrade = _header_upgrade(csv_path, columns)
        if upgrade is not None:
            _write_header_upgrade(csv_path, upgrade)
            before = upgrade.encode("utf-8")
    else:
        cols = list(columns)
    if not before:
        lead = (",".join(cols) + "\n").encode("utf-8")
    else:
        lead = b"" if before.endswith((b"\r", b"\n")) else b"\n"
    line = (",".join(csv_escape(row.get(c, "")) for c in cols) + "\n").encode("utf-8")
    try:
        with open(csv_path, "ab") as fh:
            fh.write(lead + line)
            _flush_csv(fh)
    except BaseException as exc:
        try:
            if before is None:
                csv_path.unlink(missing_ok=True)
            elif csv_path.stat().st_size != len(before):
                os.truncate(csv_path, len(before))
        except OSError as undo_error:
            if isinstance(exc, OSError):
                raise LedgerWriteError(exc) from undo_error
            raise
        if schema_changed and isinstance(exc, OSError):
            raise LedgerWriteError(exc, schema_only=True) from exc
        raise
    return RowUndo(csv_path, before, (before or b"") + lead, b"", line, schema_changed=schema_changed)


def write_version_row(csv_path: Path, columns: Sequence[str], row: dict[str, Any],
                      whole: Callable[[dict[str, str]], bool]) -> "RowUndo | None":
    """Keep one version's ledger row and return its undo. A complete row
    already there needs no write. A torn row is repaired in place without
    serializing its neighbors. The check and change hold the ledger lock.
    """
    rid = str(row["id"])
    with acquire_flock(lock_path(csv_path), mode="a"):
        _read_for_write(csv_path, collect=False)
        with _classify_read_error(csv_path):
            try:
                before = csv_path.read_bytes()
            except FileNotFoundError:
                before = None
        lines = (before or b"").splitlines(keepends=True)
        reader = csv.reader(line.decode("utf-8-sig" if i == 0 else "utf-8", "replace")
                            for i, line in enumerate(lines))
        header = [c.strip() for c in next(reader, [])]
        last_line = reader.line_num
        offset = sum(map(len, lines[:last_line]))
        for cells in reader:
            old = b"".join(lines[last_line:reader.line_num])
            parsed = dict(zip(header, cells))
            if parsed.get("id") == rid:
                if whole(parsed):
                    return None
                body = old.rstrip(b"\r\n")
                new = ",".join(csv_escape(row.get(c, "")) for c in header).encode("utf-8")
                assert before is not None
                prefix = before[:offset]
                file_safety.atomic_write(csv_path, prefix + new + before[offset + len(body):])
                return RowUndo(csv_path, before, prefix, body, new)
            offset += len(old)
            last_line = reader.line_num
        return _append_version_row(csv_path, columns, row, before, header)


def rewrite_rows(
    csv_path: Path,
    columns: Sequence[str],
    mutate: Callable[[list[dict[str, str]]], bool],
    *,
    then: Callable[[], None] | None = None,
) -> bool:
    """Read-modify-write the whole file under the sidecar lock.

    ``mutate`` receives the row list (dicts) and edits it in place, returning
    True when a change was made. Columns present in the file but missing from
    ``columns`` are preserved, so a rewrite never silently drops data written
    by a newer schema.

    Returns ``mutate``'s result. The read happens inside the lock, so
    concurrent rewrites cannot lose each other's changes.

    ``then`` runs still under the lock, after the file is replaced (or left
    as it was, when ``mutate`` changed nothing): a file that follows the
    rows (a task's document) is written only once the rows have landed,
    and never when the replace failed.
    """
    with acquire_flock(lock_path(csv_path), mode="a"):
        _set_torn_tail_aside(csv_path)
        existing_cols, rows = _read_for_write(csv_path)
        fieldnames = list(columns) + [c for c in existing_cols if c and c not in columns]

        closed = {}
        if csv_path.name == ENTITIES["task"].csv:
            closed = {row["id"]: mark for row in rows
                      if (mark := row.get(DONE_MOVE_COLUMN)) and not mark.endswith(DONE_MOVE_REOPENED)
                      and row.get("id") and is_done(row.get("status"))}
        changed = mutate(rows)
        if not changed:
            if then is not None:
                then()
            return False

        # Record the status transition with the row, even when its history
        # is written later. Only a fresh #done replaces the move identity.
        for row in rows if closed else ():
            mark = closed.get(row.get("id", ""))
            if mark and row.get(DONE_MOVE_COLUMN) == mark and not is_done(row.get("status")):
                row[DONE_MOVE_COLUMN] = mark + DONE_MOVE_REOPENED

        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=fieldnames, lineterminator="\n")
        writer.writeheader()
        for r in rows:
            writer.writerow({k: r.get(k, "") for k in fieldnames})

        tmp = csv_path.with_suffix(".csv.tmp")
        try:
            with open(tmp, "w", encoding="utf-8", newline="") as fh:
                fh.write(buf.getvalue())
                _flush_csv(fh)
            file_safety.replace_file(tmp, csv_path)
        except BaseException:
            # A write the system refused (a full disk) leaves the file as it
            # was and no temp file beside it; still under the lock, so the
            # temp is this write's own (tk_109ea48c).
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        if then is not None:
            then()
        return True


def append_rows_raw(
    csv_path: Path, columns: Sequence[str], rows: Iterable[Sequence[Any]], *, unique_by: str = "",
    replace_receipt: bool = True, held: bool = False,
) -> None:
    """Append pre-ordered rows. With ``unique_by``, dedupe under the lock.

    Receipt batches default to atomic replacement and repair of torn rows.
    Set ``replace_receipt=False`` to append missing IDs without replacement.
    With ``held=True`` the caller already holds ``lock_path(csv_path)``.
    """
    if unique_by and replace_receipt:
        pending = {}
        for row in rows:
            entry = {key: "" if value is None else str(value) for key, value in zip(columns, row)}
            pending.setdefault(entry[unique_by], entry)

        def merge_receipt(stored: list[dict[str, str]]) -> bool:
            changed = False
            for old in stored:
                entry = pending.pop(old.get(unique_by, ""), None)
                # An older append may have written the ID and only part of
                # the payload. Another rewrite can pad missing cells, so
                # compare the receipt's values rather than the row's width.
                if entry is not None and any(old.get(key) != value for key, value in entry.items()):
                    old.update(entry)
                    changed = True
            stored.extend(pending.values())
            return changed or bool(pending)

        rewrite_rows(csv_path, columns, merge_receipt)
        return
    batch = list(rows)
    with nullcontext() if held else acquire_flock(lock_path(csv_path), mode="a"):
        _set_torn_tail_aside(csv_path)
        _, stored = _read_for_write(csv_path, collect=bool(unique_by))
        if unique_by:
            index = columns.index(unique_by)
            known = {row.get(unique_by) for row in stored}
            fresh = []
            for row in batch:
                key = "" if row[index] is None else str(row[index])
                if key not in known:
                    fresh.append(row)
                    known.add(key)
            if not fresh:
                return
            batch = fresh
        existing = b""
        if csv_path.exists():
            with _classify_read_error(csv_path), open(csv_path, "rb") as source:
                existing = source.read()
        if existing:
            batch = _align_rows_to_stored_columns(csv_path, columns, batch)
        if not batch and existing:
            return
        lead = (",".join(columns) + "\n").encode("utf-8") if not existing else (
            existing if existing.endswith((b"\n", b"\r")) else existing + b"\n"
        )
        addition = "".join(",".join(csv_escape(v) for v in row) + "\n" for row in batch).encode("utf-8")
        file_safety.atomic_write(csv_path, lead + addition)


def _align_rows_to_stored_columns(
    csv_path: Path, columns: Sequence[str], rows: list[Sequence[Any]],
) -> list[Sequence[Any]]:
    with _classify_read_error(csv_path), open(csv_path, encoding="utf-8-sig", newline="") as source:
        stored_columns = [field.strip() for field in next(csv.reader(source), [])]
    if not set(columns).issubset(stored_columns):
        raise DamagedFile(f"{csv_path.name} is missing required columns. Nothing was written.")
    if stored_columns != list(columns):
        positions = {field: index for index, field in enumerate(columns)}
        return [[row[positions[field]] if field in positions else "" for field in stored_columns] for row in rows]
    return rows
