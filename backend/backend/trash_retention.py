"""Remove whole, expired trash entries while keeping a minimum recovery volume."""

from __future__ import annotations

import re
import shutil
import stat
from datetime import datetime, timedelta
from pathlib import Path

from . import app_settings, memberships
from .file_safety import cleanup_boundary, contains_linux_mount


def _directory(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISDIR(info.st_mode) and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT


def _size(folder: Path) -> int:
    """Stay on this volume and refuse trees containing mounted directories."""
    size = 0
    for child in folder.iterdir():
        if cleanup_boundary(child):
            raise OSError("linked or mounted content inside trash")
        if _directory(child):
            if child.is_mount():
                raise OSError("mount inside trash")
            size += _size(child)
        else:
            size += child.lstat().st_size
    return size


def prune(root: Path, *, now: datetime, days: int, floor: int) -> None:
    trash = root / ".trash"
    if not trash.exists() or not _directory(trash) or trash.is_mount() or contains_linux_mount(trash):
        return
    cutoff = now - timedelta(days=days)
    with memberships.locked(root):
        entries = []
        for parent in (trash, trash / "tasks", trash / "sprints"):
            if not parent.exists() or not _directory(parent) or parent.is_mount():
                continue
            for path in parent.iterdir():
                match = re.fullmatch(r".+-(\d{8}-\d{6})", path.name)
                if not match or not _directory(path) or path.is_mount():
                    continue
                if path.with_name(path.name + ".unfinished").exists():
                    continue
                try:
                    at = datetime.strptime(match[1], "%Y%m%d-%H%M%S")
                    entries.append((at, path, _size(path)))
                except (ValueError, OSError):
                    continue
        remaining = sum(size for _, _, size in entries)
        for at, path, size in sorted(entries):
            if at >= cutoff or remaining - size < floor:
                break
            shutil.rmtree(path)
            remaining -= size


def maintain(root: Path) -> None:
    values = app_settings.load(root)
    prune(root, now=datetime.now(), days=values.get("storage.trash_days", 31),
          floor=values.get("storage.trash_floor_mb", 64) * 1024**2)
