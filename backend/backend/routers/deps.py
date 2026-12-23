"""Shared request-scope helpers: store access, ETags, JSON responses."""

from __future__ import annotations

import time

import hashlib
import logging
from threading import Lock
from weakref import ReferenceType, ref
from datetime import date
from pathlib import Path
from typing import Any, Callable, TypeVar

from fastapi import HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError

from .. import gitwork
from ..server_address import DEFAULT_PORT, loopback_url
from .. import frontmatter, request_profile
from ..chatstore import PROJECT_CODE_RE  # noqa: F401 — one folder name under projects/, never a path; re-exported
from ..db import ViewStore
from ..docs_md import parse_sections, resolve_under
from ..entities import DONE_STATUSES
from ..file_safety import given_path
# Store readers the libraries use too, kept outside the routers (a library
# never imports a router); re-exported here for the routers that read them.
from ..date_utils import iso_moment  # noqa: F401
from ..viewrows import AGENT_ORIGIN_FIELDS, agents_by_id, attach_agent, clean, rows_or_empty  # noqa: F401
from ..actors import (  # noqa: F401
    AGENT_REFUSED, HOUSE_ACTORS, identity_of, is_agent, operator_only, refuse_agent, written_by_agent,
)
from ..answers import create_answer, mint_id, not_found  # noqa: F401
from ..rowedit import rewrite_one  # noqa: F401

log = logging.getLogger("sp.readers")

# A finished task in SQL, from the one list of done statuses (entities).
DONE_SQL = "(" + ", ".join(f"'{s}'" for s in DONE_STATUSES) + ")"

M = TypeVar("M", bound=BaseModel)

def agent_meta_path(agent: dict[str, Any]) -> Path:
    """Locate the agent's metadata before taking its write lock."""
    chat_path = given_path(agent.get("_chat_path"))
    if chat_path is None:
        raise HTTPException(status_code=422, detail="cannot read meta.json: missing chat path")
    return chat_path.parent / "meta.json"


# The ledgers keep a day as YYMM-DD and a stamp as ISO. These three are how
# a router reads either; each had four or five private copies.


def ymd(short: Any) -> str:
    """'2608-20' → '2026-08-20'. Anything else passes through as written."""
    s = str(short or "")
    return f"20{s[:2]}-{s[2:4]}-{s[5:7]}" if len(s) == 7 and s[4] == "-" else s


def day_date(value: Any) -> date | None:
    """The day of a YYMM-DD, an ISO day or an ISO stamp; None when it is none."""
    try:
        return date.fromisoformat(ymd(str(value))[:10])
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Whose request is this — Slightly Parallel's own pages, or somebody else's
# ---------------------------------------------------------------------------
#
# Slightly Parallel has no login: it listens on this computer only, and what keeps
# another site's page out is the browser's own word about where a request
# comes from. Three headers carry it. ``Host`` is the name the browser
# dialled — a page that re-points its own name at 127.0.0.1 (DNS rebinding)
# still sends its own name. ``Origin`` is the page that made the request.
# ``Sec-Fetch-Site`` is the browser's verdict on the two together.

LOOPBACK_NAMES: tuple[str, ...] = ("127.0.0.1", "localhost", "[::1]")


def own_origins(settings: Any) -> frozenset[str]:
    """The origins Slightly Parallel's pages are served from: the CORS list (the Vite
    dev server among them) and the address the server itself is bound to."""
    port = getattr(settings, "port", DEFAULT_PORT)
    out = {str(o).rstrip("/").lower() for o in getattr(settings, "cors_origins", ())}
    out.update(f"http://{name}:{port}" for name in LOOPBACK_NAMES)
    host = str(getattr(settings, "host", "") or "")
    if host and host not in ("0.0.0.0", "::"):
        out.add(f"http://{'[' + host + ']' if ':' in host else host}:{port}".lower())
    return frozenset(out)


def own_hosts(settings: Any) -> frozenset[str]:
    """Every ``Host`` a request to this server may name: the host part of
    each origin above. Anything else was dialled under a foreign name."""
    return frozenset(o.split("://", 1)[-1] for o in own_origins(settings))


def foreign_host(host: str, settings: Any) -> bool:
    """The request was dialled under a name that is not this computer's and
    not one of Slightly Parallel's. A loopback name passes on any port (the Vite dev
    server forwards its own): no other site can make a browser send it."""
    name = host.strip().lower()
    bare = name.rsplit(":", 1)[0] if name.rsplit(":", 1)[-1].isdigit() else name
    if bare in LOOPBACK_NAMES:
        return False
    return name not in own_hosts(settings)


def foreign_origin(headers: Any, settings: Any) -> bool:
    """Another site's page made this request: it names an origin that is not
    one of Slightly Parallel's (``null`` — a sandboxed page — included), or the browser
    marks it cross-site. A request with neither header is not a browser's."""
    origin = str(headers.get("origin", "") or "").strip().lower()
    if origin and origin not in own_origins(settings):
        return True
    return str(headers.get("sec-fetch-site", "") or "").strip().lower() == "cross-site"



#: Names Windows keeps for devices, with or without an extension: a folder
#: ``projects/con`` cannot be made there, and ``nul`` swallows what is written.
WINDOWS_DEVICE_NAMES = frozenset(
    {"con", "prn", "aux", "nul"} | {f"{d}{i}" for d in ("com", "lpt") for i in "123456789¹²³"})


def windows_reserved(code: str) -> bool:
    """A name Windows refuses or changes as a folder: a device name (``con``,
    ``COM1``, ``nul.txt``) or one that ends in a dot or a space."""
    return code.split(".", 1)[0].strip().lower() in WINDOWS_DEVICE_NAMES or code.endswith((".", " "))


def material_for(store: ViewStore, code: str, agent_id: str, cwd: str) -> dict[str, str]:
    """What a scan's, a map's or an architecture page's material adds for
    the agent that asks: refused (403) when ``code`` is
    not one of its projects; ``folder_warning`` when the project's folder is
    not where it works. Nothing when no agent or no folder is named."""
    from .. import memberships
    from ..file_entries import folder_warning
    agent = str(agent_id or "").strip()
    if agent and is_agent(agent):
        ok, line = memberships.may_write(store, agent, code)
        if not ok:
            raise HTTPException(status_code=403, detail=line)
    warning = folder_warning(store, code, str(cwd or "").strip())
    return {"folder_warning": warning} if warning else {}


def api_url(request: Request) -> str:
    """The backend's canonical address for agents.

    Derived from settings, not request.base_url — in dev the request arrives
    through the Vite proxy and base_url would name the dev server's port.
    """
    settings = request.app.state.settings
    return loopback_url(settings.port, host=settings.host)


def known_project(store: ViewStore, project: Any) -> str:
    """The code of a project that exists, or 404. The one guard.

    Three byte-identical copies of it lived in ``standups``,
    ``architecture`` and (inlined) ``scans``; none of them rejected ``..``.
    """
    from ..entitylib import project_canonical, project_code
    code = project_code(project)
    found = None if windows_reserved(code) else project_canonical(store, code)
    if found is None:
        raise not_found("project", code)
    return found


def rows_as(
    model: type[M],
    rows: list[dict[str, Any]],
    *,
    source: str,
    prepare: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> list[M]:
    """Validate rows into models, skipping what cannot be read.

    The read side is where one malformed row used to take a whole aggregate
    endpoint down — the Overview, the sidebar and search all died together.
    A row that fails validation is logged and dropped instead: the page
    renders without it, and /api/doctor names it.
    """
    out: list[M] = []
    prep = prepare or clean
    for r in rows:
        try:
            out.append(model(**prep(r)))
        except ValidationError as exc:
            bad = ", ".join(str(e["loc"][0]) for e in exc.errors()[:3])
            log.warning(
                "skipping unreadable %s row id=%s in %s (fields: %s)",
                model.__name__, r.get("id") or r.get("agent_id"), source, bad,
            )
    return out


async def get_read_store(request: Request) -> ViewStore:
    """Return the view without running maintenance in the request."""
    if (profile := request_profile.counts.get()) is not None and profile.dispatch_ms is None:
        profile.dispatch_ms = round((time.perf_counter() - profile.started) * 1000, 3)
    return request.app.state.store


get_store = get_read_store


def adopt_when_changed(store: ViewStore, name: str, adopt: Callable[[ViewStore], Any]) -> Any:
    """Run an adoption (keeplib, donelib, promptlib, marklib) unless it
    already ran on exactly this data.

    The list reads adopt on the way past, and every page asks its lists
    again whenever a file moves — so each adoption ran once per request,
    re-reading its ledgers, before the ETag could answer 304. An adoption
    is idempotent: on data it has seen it finds nothing. The stamps say
    whether the data is the data it saw. A run that added something is not
    remembered, so the next read runs it once more on what it wrote.
    """
    seen: dict[str, Any] = store.__dict__.setdefault("_adopted_on", {})
    key = (store.view_mtime, tuple(sorted(store.stamps.items())))
    if seen.get(name) == key:
        return []
    try:
        added = adopt(store)
    except Exception:
        # A write on the way past never fails the read it rides on: the
        # list answers from what is there, and the log says what was refused.
        # Remembered as seen, so it is tried again on the next change to the
        # data, not on every read of the same data.
        log.warning("adoption %r failed; the list answers without it", name, exc_info=True)
        seen[name] = key
        return []
    if not added:
        seen[name] = key
    return added


def etag_for(endpoint: str, store: ViewStore, *areas: str) -> str:
    """The tag for an answer: the endpoint and when its data last changed.

    Named ``areas`` (chats, tasks, scans, rest — db.ViewStore._area) key
    the tag on those areas' stamps, so a change elsewhere still answers
    304. Without them the tag follows the whole store, which is never
    wrong. An answer that names areas must read nothing outside them.
    """
    if areas:
        stamps = store.stamps
        selected = tuple((area, stamps.get(area, 0.0)) for area in sorted(set(areas)))
        if any(stamp for _, stamp in selected):
            # Areas publish independently. A later timestamp in one area
            # must never hide a change in another that this answer reads.
            clocks = ",".join(f"{area}={stamp:.6f}" for area, stamp in selected)
        else:
            clocks = f"{store.view_mtime:.6f}"
    else:
        clocks = f"{store.view_mtime:.6f}"
    raw = f"{clocks}:{endpoint}".encode()
    return 'W/"' + hashlib.sha256(raw).hexdigest()[:16] + '"'


GIT_ETAGS_LIMIT = 1024
_git_etags: dict[str, tuple[ReferenceType[ViewStore], str, tuple[tuple[Path, str, int], ...], tuple[Path, ...]]] = {}
_git_etags_lock = Lock()


def maybe_304(request: Request, etag: str, *, git_store: ViewStore | None = None) -> Response | None:
    inm = request.headers.get("if-none-match")
    if not inm:
        return None
    if git_store is None:
        if inm != etag:
            return None
    else:
        with _git_etags_lock:
            known = _git_etags.get(inm)
        if known is None or known[0]() is not git_store or known[1] != etag:
            return None
        if any(gitwork.chat_repository(chat) != (None, True) for chat in known[3]):
            return None
        if any(not gitwork.history_cache_current(repo, sha, count) or gitwork.history_head(repo) != sha
               for repo, sha, count in known[2]):
            return None
    resp = Response(status_code=304)
    resp.headers["ETag"] = inm
    return resp


def _git_etag(store: ViewStore, etag: str) -> str:
    heads = gitwork.history_dependencies()
    without_repo = gitwork.history_without_repo()
    digest = hashlib.sha256(str((id(store), etag, heads, without_repo)).encode("utf-8", errors="surrogateescape"))
    tag = 'W/"' + digest.hexdigest()[:16] + '"'
    with _git_etags_lock:
        if tag not in _git_etags and len(_git_etags) >= GIT_ETAGS_LIMIT:
            del _git_etags[next(iter(_git_etags))]
        _git_etags[tag] = (ref(store), etag, heads, without_repo)
    return tag


def json_response(payload: Any, etag: str, *, git_store: ViewStore | None = None) -> Response:
    if hasattr(payload, "model_dump"):
        payload = payload.model_dump(mode="json")
    if (profile := request_profile.counts.get()) is not None:
        if isinstance(payload, list):
            profile.response_rows = len(payload)
        elif isinstance(payload, dict):
            collections = [value for value in payload.values() if isinstance(value, list)]
            if collections:
                profile.response_rows = sum(map(len, collections))
    resp = JSONResponse(payload)
    if gitwork.history_complete():
        resp.headers["ETag"] = _git_etag(git_store, etag) if git_store is not None else etag
        resp.headers["Cache-Control"] = "no-cache"
    else:
        resp.headers["Cache-Control"] = "no-store"
    return resp


def clean_agent(a: dict[str, Any]) -> dict[str, Any]:
    """Strip private ``_*`` keys and explicit nulls before model validation."""
    return {
        k: v for k, v in a.items() if not k.startswith("_") and v is not None
    }


# path and kind → (what the file was when read, what was made of it).
_PARSED: dict[tuple[str, str], tuple[tuple[int, int, int], Any]] = {}
_PARSED_MAX = 8192


def parsed_file(path: Path | None, kind: str, parse: Callable[[str], Any], missing: Any = None) -> Any:
    """What ``parse`` makes of a file's text, kept until the file changes
    (its time, size or inode — a rewrite is a new file).

    For the reads that open one document per row: the scans page, the file
    heatmap, a list with its descriptions. They parsed every document again
    whenever any file anywhere moved. ``missing`` is the answer for a file
    that is not there or cannot be read. What comes back is shared with the
    next caller: read it, do not change it.
    """
    if path is None:
        return missing
    try:
        st = path.stat()
    except OSError:
        return missing
    key, sig = (str(path), kind), (st.st_mtime_ns, st.st_size, st.st_ino)
    hit = _PARSED.get(key)
    if hit is not None and hit[0] == sig:
        return hit[1]
    try:
        value = parse(path.read_text(encoding="utf-8"))
    except OSError:
        return missing
    if len(_PARSED) >= _PARSED_MAX:
        _PARSED.clear()
    _PARSED[key] = (sig, value)
    return value


def detail_cached(data_root: Path, md_ref: str) -> tuple[str, list[str], str]:
    """``docs_md.read_detail`` for a loop over many rows: parsed once per
    version of the document."""
    l2, l3, l4 = parsed_file(resolve_under(data_root, md_ref), "detail", parse_sections, ("", [], ""))
    return l2, list(l3), l4


def frontmatter_cached(data_root: Path, md_ref: str) -> dict[str, Any] | None:
    """A detail document's frontmatter as YAML, parsed once per version of
    the document. None when there is no document or no readable block."""
    return parsed_file(resolve_under(data_root, md_ref), "frontmatter",
                       lambda text: frontmatter.meta(text)[0], None)


def to_int(v: Any, default: int = 0) -> int:
    """A whole number out of a CSV cell or a query value; ``default`` when
    there is none or it is not one."""
    try:
        return int(v) if v not in (None, "") else default
    except (TypeError, ValueError):
        return default


def task_brief(store: ViewStore, task_id: str) -> dict[str, Any] | None:
    """The few fields a note, a story or a document needs of a task."""
    return store.query_one(
        "SELECT id, title, status, project, projects, md_ref FROM tasks_mutual WHERE id = ?",
        (task_id,),
    )


def scalar(store: ViewStore, sql: str, params: tuple = ()) -> Any:
    row = store.query_one(sql, params) or {}
    if not row:
        return 0
    return next(iter(row.values()))


def scalar_str(store: ViewStore, sql: str, params: tuple = ()) -> str:
    v = scalar(store, sql, params)
    return str(v) if v not in (None, 0) else ""
