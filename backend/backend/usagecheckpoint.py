"""Disposable checkpoints for the short-lived Stop process's append-only logs."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import zlib
from collections.abc import Callable
from pathlib import Path
from typing import Any, BinaryIO, ContextManager

MIN_CHECKPOINT_SIZE = 256 * 1024
REFRESH_BYTES = 128 * 1024
ANCHOR_BYTES = 256
FORMAT = 2
_WINDOWS = os.name == "nt"


class Replay(ValueError):
    """A change within the indexed prefix requires running the full parser."""


class _JournalChanged(Replay):
    """Concurrent journal update while reading; propagate instead of replaying a stale handle."""


def _stamp(stat: os.stat_result) -> list[int]:
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]


def _path_stamp(path: Path, stat: os.stat_result | None = None) -> list[int]:
    # On Windows, stat(path) may give the creation time as ctime while
    # fstat(fd) gives the change time. Use handle metadata for both sides.
    if _WINDOWS:
        with path.open("rb") as source:
            return _stamp(os.fstat(source.fileno()))
    return _stamp(stat if stat is not None else path.stat())


def _anchor(source: BinaryIO, offset: int) -> str:
    digest = hashlib.sha256()
    for start in (0, offset // 2, max(0, offset - ANCHOR_BYTES)):
        source.seek(start)
        digest.update(source.read(min(offset - start, ANCHOR_BYTES)))
    return digest.hexdigest()


def _write(path: Path, data: bytes, replace: Callable[[str, Path], None]) -> None:
    fd, name = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as target:
            target.write(data)
        replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _lineage_path(path: Path) -> Path:
    return path.with_name("." + path.name + ".append-lineage")


def _index_path(path: Path) -> Path:
    return path.with_name("." + path.name + ".stop-index")


def has_sidecar(path: Path, *, include_pending: bool = False) -> bool:
    for sidecar in (_index_path(path), _lineage_path(path)):
        if sidecar.exists() or (include_pending and next(path.parent.glob(sidecar.name + ".*"), None) is not None):
            return True
    return False


def discard(path: Path) -> None:
    """Clear materialized data before replacing the source, under its lock."""
    for sidecar in (_index_path(path), _lineage_path(path)):
        sidecar.unlink(missing_ok=True)
        for pending in path.parent.glob(sidecar.name + ".*"):
            pending.unlink(missing_ok=True)


def _lineage(path: Path, stamp: list[int]) -> str:
    marker = _lineage_path(path)
    if marker.is_symlink():
        return ""
    try:
        saved = json.loads(marker.read_bytes())
        run = saved.get("run")
        return run if saved.get("stamp") == stamp and isinstance(run, str) else ""
    except (OSError, ValueError, AttributeError):
        return ""


def before_append(path: Path, size: int) -> tuple[str, int, int] | None:
    """Stamp only appends to these journals, with the writer's lock held."""
    try:
        stat = path.stat()
        if stat.st_size + size >= MIN_CHECKPOINT_SIZE and not path.is_symlink():
            stamp = _path_stamp(path, stat)
            return _lineage(path, stamp) or os.urandom(16).hex(), stamp[0], stamp[1]
    except OSError:
        pass
    return None


def after_append(path: Path, previous: tuple[str, int, int] | None, replace: Callable[[str, Path], None]) -> None:
    if previous is not None:
        try:
            run, device, inode = previous
            stamp = _path_stamp(path)
            if stamp[:2] == [device, inode]:
                data = json.dumps({"stamp": stamp, "run": run}).encode()
                _write(_lineage_path(path), data, replace)
        except OSError:
            pass  # A missing or stale marker asks the reader to replay.


def _load_checkpoint(
    path: Path, source: BinaryIO, before: list[int], run: str, key: str,
    replay: Callable[[dict[str, Any] | None, bytes], Any],
) -> tuple[Any, int]:
    """Validate and replay an existing checkpoint sidecar from an open handle.

    Raises ``_JournalChanged`` if the journal moved while being read, or
    ``Replay`` / decode / OS errors when the sidecar is absent, stale or corrupt.
    """
    checkpoint = _index_path(path)
    size = before[2]
    packed = json.loads(zlib.decompress(checkpoint.read_bytes())) if not checkpoint.is_symlink() else {}
    old = packed["stamp"]
    appended = (run and run == packed.get("run") and 0 <= old[2] < size
                and packed["anchor"] == _anchor(source, old[2]))
    if (packed["format"] != FORMAT or packed["key"] != key or old[:2] != before[:2] or
            not (old == before or appended)):
        raise Replay
    source.seek(old[2])
    tail = source.read(size - old[2])
    saved = packed["state"]
    if not isinstance(saved, dict) or not saved or (tail and not tail.endswith(b"\n")):
        raise Replay
    value = replay(saved, tail)
    if before != _path_stamp(path):
        raise _JournalChanged("journal changed while it was being read")
    return value, len(tail)


def project_readonly(
    path: Path, key: str, replay: Callable[[dict[str, Any] | None, bytes], Any],
) -> Any:
    """Resume from a valid checkpoint if one exists, otherwise replay in full.

    Strictly read-only: never acquires a writer lock or creates/updates any
    sidecar file on disk.
    """
    with path.open("rb") as source:
        before = _stamp(os.fstat(source.fileno()))
        if before[2] < MIN_CHECKPOINT_SIZE or path.is_symlink():
            return replay(None, source.read())
        run = _lineage(path, before)
        try:
            value, _tail_len = _load_checkpoint(path, source, before, run, key, replay)
            return value
        except _JournalChanged:
            raise
        except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, zlib.error):
            source.seek(0)
            return replay(None, source.read())


def project(path: Path, key: str, replay: Callable[[dict[str, Any] | None, bytes], Any],
            save: Callable[[Any], dict[str, Any]], lock: Callable[[Path], ContextManager[bool]],
            replace: Callable[[str, Path], None]) -> Any:
    """Resume from a snapshot of complete lines, or build one from the source.

    Checkpoints are optional. Replacements and truncations invalidate them;
    journal writers append or publish a replacement with a different inode.
    """
    checkpoint = _index_path(path)
    with path.open("rb") as source:
        before = _stamp(os.fstat(source.fileno()))
        size = before[2]
        if size < MIN_CHECKPOINT_SIZE or path.is_symlink():
            return replay(None, source.read())
        run = _lineage(path, before)
        loaded = False
        try:
            value, tail_len = _load_checkpoint(path, source, before, run, key, replay)
            # Reuse the base while the tail is small. Writing a new index on
            # every reply costs more than replaying this bounded tail.
            if tail_len < REFRESH_BYTES:
                return value
            loaded = True
        except _JournalChanged:
            raise
        except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, zlib.error):
            source.seek(0)
            data = source.read(size)
            value = replay(None, data)
            if not data.endswith(b"\n"):
                return value
        if not loaded and before != _path_stamp(path):
            raise Replay("journal changed while it was being read")
        snapshot = {"format": FORMAT, "stamp": before, "anchor": _anchor(source, size), "run": run,
                    "key": key, "state": save(value)}
        try:
            data = zlib.compress(json.dumps(snapshot, separators=(",", ":")).encode(), level=1)
            with lock(path) as held:
                if held and before == _path_stamp(path):
                    _write(checkpoint, data, replace)
        except OSError:
            pass  # Stop still returns the correct projection on read-only disks.
        return value
