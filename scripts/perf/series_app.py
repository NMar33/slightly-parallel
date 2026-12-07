"""The dashboard's app with the series' read-out of its catalogue (test only).

Started by the series driver as `uvicorn --app-dir scripts/perf series_app:app`
over a scratch data root (SP_SANDBOX=1). Everything is the real server
except two GET routes no shipped build has:

- /series/catalogue?settle=S&full=0|1 — waits (up to S seconds) until no
  build runs and no change is noted, for two seconds in a row; with full=1
  first runs a full walk (store.rebuild()); answers series_compare.digest
  of the published catalogue.
- /series/catalogue/export?dir=D&tables=a,b — those relations as Parquet in D.
- /series/catalogue/disk — the catalogue on disk: the version the store
  loaded at start (or null: built), the pointed version, the versions kept.
- /series/catalogue/kill?at=write|rename|pointer|cleanup — the server kills
  itself (SIGKILL; TerminateProcess on Windows) at that step of its next
  catalogue version: inside the .tmp folder after the first Parquet file,
  after the folder is renamed and before the pointer, after the pointer and
  before cleanup, or in cleanup after one file of a doomed folder is gone.

The catalogue on disk writes a version after CATALOGUE_QUIET_S without a
publication and CATALOGUE_INTERVAL_S since the last (the shipped 60 s and
300 s would write none in a series), so every fault meets it.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import time
import types
from pathlib import Path
from urllib.parse import parse_qs

import series_compare

#: Quiet this long before the catalogue is read.
QUIET_S = 2.0
#: How often the quiet is looked at.
QUIET_POLL_S = 0.2
#: The catalogue on disk in a series: a version after this much quiet …
CATALOGUE_QUIET_S = 1.0
#: … and at most this often.
CATALOGUE_INTERVAL_S = 2.0


def _tune_catalogue() -> None:
    from backend import disk_catalogue as dc

    dc.QUIET_S = CATALOGUE_QUIET_S
    dc.MIN_INTERVAL_S = CATALOGUE_INTERVAL_S


_tune_catalogue()


def _die() -> None:
    os.kill(os.getpid(), getattr(signal, "SIGKILL", signal.SIGTERM))


def _arm(store, query: dict[str, list[str]]) -> dict:
    """Kill this process at one step of the next catalogue version."""
    from backend import disk_catalogue as dc

    at = query.get("at", [""])[0]
    if at == "write":
        fsync = dc._fsync

        def fsync_then_die(path):
            fsync(path)
            _die()
        dc._fsync = fsync_then_die
    elif at in ("rename", "pointer"):
        write_json = dc.atomic_write_json

        def pointer_write(path, data, *args, **kwargs):
            if os.path.basename(str(path)) == dc.POINTER and at == "rename":
                _die()
            write_json(path, data, *args, **kwargs)
            if os.path.basename(str(path)) == dc.POINTER:
                _die()
        dc.atomic_write_json = pointer_write
    elif at == "cleanup":
        def rmtree_half(path, ignore_errors=False, **kwargs):
            files = sorted(p for p in __import__("pathlib").Path(path).rglob("*") if p.is_file())
            if files:
                files[0].unlink()
            _die()
        dc.shutil = types.SimpleNamespace(rmtree=rmtree_half, copy2=shutil.copy2)
    else:
        return {"armed": None, "detail": "at= write, rename, pointer or cleanup"}
    return {"armed": at}


def _disk(store, query: dict[str, list[str]]) -> dict:
    from backend import disk_catalogue as dc

    base = dc.folder(store.data_root)
    kept = sorted(p.name for p in base.iterdir() if p.is_dir()) if base.is_dir() else []
    return {"loaded": store.loaded_version, "pointed": dc.pointed(store.data_root), "kept": kept}


def _quiet(store) -> bool:
    _, building, _ = store.build_state()
    with store._changes_lock:
        # Sources and unread files (when the store sorts them) are changes too.
        noted = (bool(store._changed_chats) or store._changes_unknown
                 or bool(getattr(store, "_changed_sources", ())) or getattr(store, "_changed_other", False))
    return not building and not noted


def _settle(store, limit_s: float) -> bool:
    deadline = time.monotonic() + limit_s
    since = None
    while time.monotonic() < deadline:
        if _quiet(store):
            since = since or time.monotonic()
            if time.monotonic() - since >= QUIET_S:
                return True
        else:
            since = None
        time.sleep(QUIET_POLL_S)
    return False


def _catalogue(store, query: dict[str, list[str]]) -> dict:
    if query.get("full", ["0"])[0] == "1":
        store.rebuild()
    settled = _settle(store, float(query.get("settle", ["150"])[0]))
    return {"settled": settled, "tables": series_compare.store_digest(store)}


def _visible(store, query: dict[str, list[str]]) -> dict:
    """The acknowledged writes listed in the JSON file ?file= that the live
    catalogue does not show (series_compare.missing_writes)."""
    writes = json.loads(Path(query["file"][0]).read_text(encoding="utf-8"))
    return {"missing": series_compare.missing_writes(store, store.data_root, writes)}


def _export(store, query: dict[str, list[str]]) -> dict:
    target = Path(query["dir"][0])
    names = [n for n in query.get("tables", [""])[0].split(",") if n]
    series_compare.export_parquet(store.query, names, target)
    return {"dir": str(target), "tables": names}


async def _answer(send, status: int, body: dict) -> None:
    data = json.dumps(body).encode("utf-8")
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(data)).encode())]})
    await send({"type": "http.response.body", "body": data})


async def app(scope, receive, send):
    from backend.server import app as dashboard

    if scope["type"] == "http" and scope["path"].startswith("/series/"):
        if os.environ.get("SP_SANDBOX") != "1":
            await _answer(send, 404, {"detail": "the series read-out runs only in a sandbox"})
            return
        store = dashboard.state.store
        query = parse_qs(scope.get("query_string", b"").decode("utf-8"))
        handler = {"/series/catalogue": _catalogue, "/series/catalogue/export": _export,
                   "/series/catalogue/disk": _disk, "/series/catalogue/kill": _arm,
                   "/series/visible": _visible}.get(scope["path"])
        if handler is None:
            await _answer(send, 404, {"detail": "unknown series route"})
            return
        await _answer(send, 200, await asyncio.to_thread(handler, store, query))
        return
    await dashboard(scope, receive, send)
