"""The dashboard's app with the series' read-out of its catalogue (test only).

Started by the series driver as `uvicorn --app-dir scripts/perf series_app:app`
over a scratch data root (SP_SANDBOX=1). Everything is the real server
except two GET routes no shipped build has:

- /series/catalogue?settle=S&full=0|1 — waits (up to S seconds) until no
  build runs and no change is noted, for two seconds in a row; with full=1
  first runs a full walk (store.rebuild()); answers series_compare.digest
  of the published catalogue.
- /series/catalogue/export?dir=D&tables=a,b — those relations as Parquet in D.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from urllib.parse import parse_qs

import series_compare

#: Quiet this long before the catalogue is read.
QUIET_S = 2.0
#: How often the quiet is looked at.
QUIET_POLL_S = 0.2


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
                   "/series/visible": _visible}.get(scope["path"])
        if handler is None:
            await _answer(send, 404, {"detail": "unknown series route"})
            return
        await _answer(send, 200, await asyncio.to_thread(handler, store, query))
        return
    await dashboard(scope, receive, send)
