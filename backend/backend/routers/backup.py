"""Backups — list, take, verify, download, restore.

The engine is ``backend.backup``; this is the operator's hand on it. Two
rules shape everything below.

Never block the event loop. Tarring 30 MB takes seconds, hashing takes
more, and the browser fetches its data from this same server — a blocking
archive makes the dashboard hang while it is being protected. Every call
that touches the disk goes through ``asyncio.to_thread``.

Nothing here is cached. Every other endpoint ships an ETag off the store's
view clock; the backup root is outside the data root and outside the
watcher's view, so its clock says nothing about it. A stale backup list is
the one list an operator must never be shown.
"""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse

from .. import backup, example, limits
from ..db import ViewStore
from .deps import get_read_store, get_store, not_found

router = APIRouter()

#: Maximum wait for active background writers (and external collector) to finish
#: before refusing a restore cleanly instead of hanging.
RESTORE_LOCK_WAIT_SECONDS = 10.0
RESTORE_BUSY_DETAIL = "Slightly Parallel is busy writing background data; try restoring again in a moment."


def _roots(store: ViewStore) -> tuple[Path, Path]:
    try:
        dest = backup.backup_root_for(store.data_root)
        backup.check_roots(store.data_root, dest)
    except backup.BackupError as exc:
        raise _fail(exc) from exc
    return store.data_root, dest


def keep_budget(data_root: Path) -> dict[str, int]:
    return backup.keep_budget(data_root)


def _archive_name(name: str) -> str:
    """A path segment is not a name. Anything that is not one is a 404."""
    if backup.parse_name(name) is None:
        raise not_found("backup", name)
    return name


def _fail(exc: backup.BackupError) -> HTTPException:
    return HTTPException(status_code=409, detail=str(exc))


# ---------------------------------------------------------------------------
# Read
# ---------------------------------------------------------------------------


def _state(data_root: Path) -> dict[str, Any]:
    backup_root, root_source, root_error = backup.place(data_root)
    try:
        enabled, every = backup.strict_auto_settings(data_root)
        budget = backup.strict_keep_budget(data_root)
    except backup.BackupError as exc:
        enabled, every = False, 6
        budget = dict(backup.DEFAULT_KEEP)
        if not root_error:
            root_source = "setting"
            root_error = str(exc)
    src_files, src_bytes, src_mtime = backup.source_stats(data_root)
    former = backup.former_places(data_root, None if root_error else backup_root)
    if root_error:
        return {
            "data_root": str(data_root),
            "backup_root": str(backup_root),
            "root_source": root_source,
            "root_error": root_error,
            "former": former,
            "enabled": enabled,
            "every_hours": every,
            "keep": budget,
            "excluded": list(backup.EXCLUDE_GLOBS) + [d + "/" for d in backup.EXCLUDE_DIRS] + list(backup.EXCLUDE_SUBPATHS),
            "rungs": [{"name": r.name, "days": r.age.days} for r in backup.RUNGS],
            "source": {"files": src_files, "bytes": src_bytes, "mtime": src_mtime,
                       "skipped_links": len(backup.skipped_links(data_root))},
            "kept_aside": [],
            "due": False,
            "due_reason": root_error,
            "archives": [],
            "expiring": [],
            "total_bytes": 0,
            "count": 0,
        }
    archives = backup.list_archives(backup_root)
    keep, drop = backup.plan_prune(archives, datetime.now(), budget)
    ready, why = backup.due(archives, datetime.now(), every if enabled else 0, src_mtime)
    return {
        "data_root": str(data_root),
        "backup_root": str(backup_root),
        "root_source": root_source,
        "root_error": "",
        "former": former,
        "enabled": enabled,
        "every_hours": every,
        "keep": budget,
        "excluded": list(backup.EXCLUDE_GLOBS) + [d + "/" for d in backup.EXCLUDE_DIRS] + list(backup.EXCLUDE_SUBPATHS),
        "rungs": [{"name": r.name, "days": r.age.days} for r in backup.RUNGS],
        "source": {"files": src_files, "bytes": src_bytes, "mtime": src_mtime,
                   # Symbolic links in the data root: not followed, not archived.
                   "skipped_links": len(backup.skipped_links(data_root))},
        # Folders a failed restore left with the operator's data in them.
        "kept_aside": backup.kept_aside(backup_root),
        "due": ready,
        "due_reason": why,
        # Every archive on disk, kept or not — an archive the next rotation
        # will remove is exactly the one an operator might want to pin, and it
        # cannot be pinned from a list it is missing from.
        "archives": [
            a.as_dict() | {"expiring": a in drop}
            for a in sorted(keep + drop, key=lambda a: a.at, reverse=True)
        ],
        "expiring": [a.name for a in drop],
        "total_bytes": sum(a.bytes for a in archives),
        "count": len(archives),
    }


@router.get("/api/backup")
async def backup_state(store: ViewStore = Depends(get_read_store)) -> dict:
    """Everything the Backups page needs: the ladder, the archives, the clock."""
    return await asyncio.to_thread(_state, store.data_root)


@router.get("/api/backup/{name}/download")
def backup_download(name: str, metadata: bool = False, store: ViewStore = Depends(get_read_store)) -> Response:
    """Download the archive or its checksum and count for a portable restore."""
    _archive_name(name)
    _, backup_root = _roots(store)
    archive = backup.find(backup_root, name)
    if archive is None or archive.path is None:
        raise not_found("backup", name)
    if metadata:
        if archive.sidecar_state != "ok" or not archive.sha256 or not archive.files:
            raise HTTPException(status_code=409, detail="The backup checksum or file count is unavailable")
        return JSONResponse(archive.as_dict(), headers={
            "Cache-Control": "no-store",
            "Content-Disposition": f'attachment; filename="{name}{backup.SIDECAR_SUFFIX}"',
        })
    return FileResponse(
        archive.path, media_type="application/gzip",
        filename=name + backup.ARCHIVE_SUFFIX,
        headers={"Cache-Control": "no-store"},
    )


@router.post("/api/backup/reveal")
async def backup_reveal(
    body: dict = Body(default={}), store: ViewStore = Depends(get_store),
) -> dict:
    """Open the backup folder in the file manager.

    ``{"name": "<archive>"}`` aims at one archive (selected in it, where the
    platform can); no name opens the folder itself. The path is resolved
    here from the server's own listing and never from the request, so this
    cannot be pointed at anything but the archives.
    """
    _, backup_root = _roots(store)
    name = str(body.get("name") or "")
    target = backup_root
    if name:
        _archive_name(name)
        archive = backup.find(backup_root, name)
        if archive is None or archive.path is None:
            raise not_found("backup", name)
        target = archive.path
    if not backup_root.exists():
        raise HTTPException(
            status_code=404,
            detail=f"The backup folder {backup_root} does not exist yet.",
        )
    opened, detail = await asyncio.to_thread(backup.reveal, target)
    return {"opened": opened, "path": str(target), "detail": detail}


# ---------------------------------------------------------------------------
# Write
# ---------------------------------------------------------------------------


def _run(data_root: Path, backup_root: Path, kind: str, label: str) -> dict[str, Any]:
    # One hold for both: a second Back up now waits for this one to finish.
    with backup.BUSY:
        archive = backup.create(data_root, backup_root, kind=kind, label=label)
        pruned = backup.prune(backup_root, datetime.now(), data_root=data_root)
    return {"archive": archive.as_dict(), "pruned": pruned}


@router.post("/api/backup/run")
async def backup_run(
    body: dict = Body(default={}), store: ViewStore = Depends(get_store),
) -> dict:
    """Take one now. ``{"kind": "manual"|"auto", "label": "…"}``.

    Manual by default: a backup somebody asked for is a bookmark, and gets
    kept by count rather than aged off the ladder in a day.
    """
    kind = str(body.get("kind") or "manual")
    if kind not in backup.KINDS:
        raise HTTPException(status_code=422, detail=f"kind must be one of {backup.KINDS}")
    label = str(body.get("label") or "")[:limits.MAX_TITLE]
    data_root, backup_root = _roots(store)
    try:
        result = await asyncio.to_thread(_run, data_root, backup_root, kind, label)
    except backup.BackupError as exc:
        raise _fail(exc) from exc
    result["state"] = await asyncio.to_thread(_state, data_root)
    return result


@router.post("/api/backup/{name}/trial")
async def backup_trial(name: str, store: ViewStore = Depends(get_store)) -> dict:
    """Restore the archive into a temporary folder and read it as the
    dashboard would (backup.trial); the result is kept as the last check."""
    _archive_name(name)
    _, backup_root = _roots(store)
    try:
        return await asyncio.to_thread(backup.trial, backup_root, name)
    except backup.BackupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.get("/api/backup/checked")
def backup_checked(store: ViewStore = Depends(get_read_store)) -> dict:
    """The last trial restore: which archive, when, and what it found."""
    dest, _, root_error = backup.place(store.data_root)
    if root_error:
        return {"checked": None}
    return {"checked": backup.last_trial(dest)}


@router.post("/api/backup/{name}/verify")
async def backup_verify(name: str, store: ViewStore = Depends(get_store)) -> dict:
    """Re-hash it and read its table of contents — an unchecked backup is a belief."""
    _archive_name(name)
    _, backup_root = _roots(store)
    try:
        return await asyncio.to_thread(backup.verify, backup_root, name)
    except backup.BackupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/api/backup/{name}/pin")
async def backup_pin(
    name: str, body: dict = Body(default={}), store: ViewStore = Depends(get_store),
) -> dict:
    """``{"pinned": true}`` — exempt this archive from rotation, forever."""
    _archive_name(name)
    data_root, backup_root = _roots(store)
    pinned = bool(body.get("pinned", True))
    try:
        archive = await asyncio.to_thread(backup.set_pinned, backup_root, name, pinned)
    except backup.BackupMetadataError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except backup.BackupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"archive": archive.as_dict(),
            "state": await asyncio.to_thread(_state, data_root)}


@router.post("/api/backup/{name}/delete")
async def backup_delete(name: str, store: ViewStore = Depends(get_store)) -> dict:
    _archive_name(name)
    data_root, backup_root = _roots(store)
    try:
        await asyncio.to_thread(backup.delete, backup_root, name)
    except backup.BackupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"deleted": name,
            "state": await asyncio.to_thread(_state, data_root)}


def _pause_wait_collector(app: Any, timeout: float):
    collector = getattr(app.state, "wait_collector", None)
    if collector is None or not hasattr(collector, "pause_for_restore"):
        return nullcontext()
    return collector.pause_for_restore(timeout=timeout)


def _restore(data_root: Path, backup_root: Path, name: str) -> dict[str, Any]:
    # The state being replaced gets an archive of its own, once the archive
    # being restored has proved it will read (backup.restore_with_safety).
    report, safety = backup.restore_with_safety(backup_root, name, data_root)
    return {"restored": report, "safety": safety.as_dict()}


@router.post("/api/backup/{name}/restore")
async def backup_restore(
    name: str, request: Request, body: dict = Body(default={}),
    store: ViewStore = Depends(get_store),
) -> dict:
    """Put an archive back over the live data root.

    Guarded by an explicit ``{"confirm": "<name>"}`` echo — this is the one
    endpoint in Slightly Parallel that destroys data, and a mis-click on a list of
    similar-looking dates should not be able to reach it.
    """
    _archive_name(name)
    if str(body.get("confirm") or "") != name:
        raise HTTPException(
            status_code=422,
            detail=f'restoring replaces the data root — send {{"confirm": "{name}"}}',
        )
    data_root, backup_root = _roots(store)

    def restore_live() -> dict[str, Any]:
        # Strict lock order: data_root_swap_lock -> backup.BUSY ->
        # example.ready_for_restore -> wait_collector -> store locks.
        swap_lock = getattr(request.app.state, "data_root_swap_lock", None)
        if swap_lock is not None and not swap_lock.acquire(timeout=RESTORE_LOCK_WAIT_SECONDS):
            raise TimeoutError(RESTORE_BUSY_DETAIL)
        try:
            current_store = request.app.state.store
            try:
                same_root = Path(current_store.data_root).resolve() == Path(data_root).resolve()
            except OSError:
                same_root = False
            if current_store is not store or not same_root:
                raise backup.BackupError("The active data folder changed before restore started; try again.")
            # The example rebuilds the views before it releases its own slot.
            with (
                backup.BUSY,
                example.ready_for_restore(request.app),
                _pause_wait_collector(request.app, timeout=RESTORE_LOCK_WAIT_SECONDS),
                store.task_sources_lock,
                store.source_files_lock,
            ):
                out = _restore(data_root, backup_root, name)
                request.app.state.restore_epoch = getattr(request.app.state, "restore_epoch", 0) + 1
            # Rebuild the captured store while still holding data_root_swap_lock
            # (after releasing BUSY and store locks) so no swap or background
            # writer can observe stale views or race ahead of the rebuild.
            store.rebuild()
            return out
        finally:
            if swap_lock is not None:
                swap_lock.release()

    try:
        result = await asyncio.to_thread(restore_live)
    except backup.BackupError as exc:
        raise _fail(exc) from exc
    except example.ExampleBuildTimeout as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except TimeoutError as exc:
        raise HTTPException(status_code=409, detail=str(exc) or RESTORE_BUSY_DETAIL) from exc
    result["state"] = await asyncio.to_thread(_state, data_root)
    return result
