"""On-disk Parquet cache for the server's catalogue: stores versioned
Parquet directories alongside the data root so startup can reload it
without rebuilding from every source file (the source files stay truth).

After a publication (once the store is quiet; see QUIET_S) the server writes
the tables it built as a new version under ``<data root>/.catalogue/`` and
points ``current.json`` at it. At start (load) it reads the pointed version
instead of building, only when a stat of every source file finds nothing
moved since that version was written; otherwise it builds as before. The
catalogue stays in memory as before: no query reads these files.

    .catalogue/current.json        {"format": 1, "version": N}
    .catalogue/builder.lock        held by the one process that writes
    .catalogue/vNNNNNN/manifest.json, <table>.parquet
    .catalogue/vNNNNNN.tmp/        a version being written, never read

A version is written once under a name nobody reads, renamed into place, and
only then named by the pointer; a table that did not change since the
previous version is hard-linked from it (copied where the drive has no
links), so each folder is complete and deleting an old one never takes a
file another needs. Only the holder of ``builder.lock`` deletes: ``.tmp``
folders, folders newer than the pointer (never published), and folders
older than the one before the current one. The folder is a dot folder: the
watcher ignores it, and backups leave it out (step 3).
"""

from __future__ import annotations

import atexit
import hashlib
import json
import logging
import os
import re
import shutil
import threading
import time
import weakref
from pathlib import Path
from typing import Any

import duckdb

from . import request_profile, ultralog
from .config import STOP_TIMEOUT_S
from .file_safety import atomic_write_json
from .hookshared import replace_file, try_lock

log = logging.getLogger("sp.catalogue")

FOLDER = ".catalogue"
POINTER = "current.json"
LOCK = "builder.lock"
MANIFEST = "manifest.json"
#: The layout of this folder.
FORMAT = 1
#: The stored tables' columns and meaning: bump on any change to them, and a
#: copy written by other code is not used (step 2 reads this).
SCHEMA = 1

#: A version is written once the store has had no publication for this long
#: (the newest catalogue is what a start needs, not every one) …
QUIET_S = 60.0
#: … and at most this often; and once more at a clean stop.
MIN_INTERVAL_S = 300.0

_VERSION = re.compile(r"^v(\d{6})$")
_TEMP = re.compile(r"^v(\d{6})\.tmp$")
#: Tables of the store that are build bookkeeping, not catalogue.
_SKIPPED = ("_sp_",)
_STAGED = ("__n", "__c")


def folder(data_root: Path) -> Path:
    return Path(data_root) / FOLDER


def _versions(base: Path) -> list[int]:
    out = []
    for p in base.iterdir() if base.is_dir() else ():
        if (m := _VERSION.match(p.name)) and p.is_dir():
            out.append(int(m.group(1)))
    return sorted(out)


def pointed(data_root: Path) -> int | None:
    """The version current.json names, or None."""
    try:
        got = json.loads((folder(data_root) / POINTER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    v = got.get("version") if isinstance(got, dict) else None
    return v if isinstance(v, int) and got.get("format") == FORMAT else None


def _name(v: int) -> str:
    return f"v{v:06d}"


def _fsync(path: Path) -> None:
    # Windows' fsync (_commit) needs a handle that may write: "rb" fails there
    # with EBADF. Nothing is written through it.
    with open(path, "r+b") as fh:
        os.fsync(fh.fileno())


# -- the end of the process -------------------------------------------------
#
# A thread still inside DuckDB when the interpreter exits aborts the process
# («terminate called without an active exception», exit 134): DuckDB's
# native threads are torn down under it. Every catalogue thread is a daemon
# (a stuck write must never keep the server alive), so at exit no new work
# starts and the work under way is waited for: a writer's version, a stop's
# last version (a server stopped from a daemon thread, as uvicorn in a test),
# and a warm build.

#: Set at exit: no new version, no stop's last version.
_CLOSING = threading.Event()
_WRITERS: weakref.WeakSet[DiskCatalogue] = weakref.WeakSet()
_WARMING: set[threading.Thread] = set()
#: How long after a load from disk the warm build waits.
WARM_DELAY_S = 10.0
#: The longest the exit waits for a write or a warm build under way.
EXIT_WAIT_S = 120.0


def _at_exit() -> None:
    _CLOSING.set()
    for writer in list(_WRITERS):
        writer.stop(wait=EXIT_WAIT_S)
    for thread in list(_WARMING):
        thread.join(EXIT_WAIT_S)


atexit.register(_at_exit)




def _warm_delay() -> bool:
    """Wait out WARM_DELAY_S; True when the process is closing meanwhile."""
    return _CLOSING.wait(WARM_DELAY_S)


def warm_in_background(store: Any) -> threading.Thread:
    """store.warm() on a daemon thread the exit waits for."""
    def run() -> None:
        try:
            # The start's own work first (the first answers, the backfills):
            # the warm build parses every chat and would share the processor
            # with it; it serves nobody until a chat moves.
            if not _warm_delay() and not getattr(store, "closed", False):
                request_profile.start_job(store.warm)()
        finally:
            _WARMING.discard(thread)
    thread = threading.Thread(target=run, name="sp-catalogue-warm", daemon=True)
    _WARMING.add(thread)
    thread.start()
    return thread


#: At a clean stop, the longest the build of what moved may take before the
#: last version is written. sp.py waits STOP_TIMEOUT_S (config.py) after
#: SIGTERM, then kills the group: this wait and the last write must end
#: before that, so 4 s are left for the write and the rest of the stop.
#: (Windows: sp.py stops with taskkill /F, so no stop work runs there; the
#: next start builds when files moved.)
STOP_BUILD_S = min(6.0, max(0.5, STOP_TIMEOUT_S - 4.0))


def catch_up(store: Any) -> bool:
    """Before a clean stop's last version: build what moved since the last
    build (the start's backfills, a write the watcher had not built yet), so
    the version matches the files and the next start loads it. Waits at
    most STOP_BUILD_S; a build still running then goes on (the exit waits
    for it) and the version written is the older one, which the next start
    refuses and builds — as before. True when the build was in."""
    if _CLOSING.is_set():
        return False

    def run() -> None:
        try:
            store.rebuild()
        except Exception:  # noqa: BLE001 — a stop goes on; the next start builds
            log.exception("build before the last catalogue version failed")
        finally:
            _WARMING.discard(thread)
    thread = threading.Thread(target=run, name="sp-catalogue-stop-build", daemon=True)
    _WARMING.add(thread)
    thread.start()
    thread.join(STOP_BUILD_S)
    if thread.is_alive():
        log.info("catalogue: the build before the stop took over %.0f s; the last version is the older one",
                 STOP_BUILD_S)
        return False
    return True


_CODE: str | None = None
_CATALOGUE_CODE: str | None = None

#: Every Python source file of this package that builds or serialises the
#: catalogue tables (ViewStore SQL/CSVs, session/tag derivation, turn times,
#: quote spans, skill uses, TaskAppend, and DiskCatalogue itself). Held in sync
#: with the imports and runtime calls by test_disk_catalogue.py.
CATALOGUE_SOURCES: tuple[str, ...] = tuple(sorted((
    # Catalogue persistence and DuckDB table builders
    "disk_catalogue.py", "db.py", "entities.py", "csvio.py", "chatstore.py", "membership_fold.py",
    # Chat transcript parsing, turn timing, quotes, tags and skill uses
    "sessions.py", "turntimes.py", "spquotes.py", "task_refs.py", "pingstate.py",
    "hookshared.py", "msgledger.py", "skilllib.py",
)))


def _sources_fingerprint(package: Path, files: Any) -> str:
    """Hash of the given Python sources under ``package`` (names and bytes).
    An unreadable or missing file marks its name in the hash; where no source
    can be read (a frozen build), the release's version stands in."""
    h = hashlib.sha256()
    read = 0
    for f in sorted(files):
        rel = f.relative_to(package).as_posix().encode("utf-8")
        try:
            data = f.read_bytes()
        except OSError:
            h.update(rel + b"\0missing\0")
            continue
        read += 1
        h.update(rel + b"\0")
        h.update(hashlib.sha256(data).digest())
    if not read:
        from . import __version__
        h = hashlib.sha256(f"release {__version__}".encode())
    return h.hexdigest()[:24]


def code_fingerprint() -> str:
    """The whole package's code: a hash of this package's Python sources
    (names and bytes), read once (used by snapshots.code_version())."""
    global _CODE
    if _CODE is None:
        package = Path(__file__).resolve().parent
        _CODE = _sources_fingerprint(package, package.rglob("*.py"))
    return _CODE


def catalogue_fingerprint() -> str:
    """The code that builds the catalogue tables: a hash of CATALOGUE_SOURCES
    (names and bytes), read once. An update that touches a view's SQL, a
    column, the session parse, clustering or DiskCatalogue itself moves this
    hash and triggers a rebuild, while edits to unrelated modules keep the
    on-disk catalogue usable."""
    global _CATALOGUE_CODE
    if _CATALOGUE_CODE is None:
        package = Path(__file__).resolve().parent
        _CATALOGUE_CODE = _sources_fingerprint(package, (package / rel for rel in CATALOGUE_SOURCES))
    return _CATALOGUE_CODE


def _sig_hash(sig: Any) -> str:
    return hashlib.sha256(repr(sig).encode("utf-8", errors="surrogateescape")).hexdigest()[:24]


class DiskCatalogue:
    """Writes the store's published tables as versions, on its own thread."""

    def __init__(self, store: Any) -> None:
        self.store = store
        self.base = folder(store.data_root)
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._lock_fh: Any = None
        self._thread: threading.Thread | None = None
        self.written = 0
        # When the last publication was told, when a version was last
        # written, and whether a publication waits for one.
        self._told_at = 0.0
        self._written_at = float("-inf")
        self._dirty = False
        self._write_lock = threading.Lock()

    # -- life ---------------------------------------------------------

    def start(self) -> bool:
        """Take builder.lock and start the writer; False (and nothing
        written) when another process holds the lock or the folder cannot
        be made."""
        try:
            self.base.mkdir(parents=True, exist_ok=True)
            fh = open(self.base / LOCK, "a+", encoding="utf-8")  # noqa: SIM115 — held for the writer's life
        except OSError as exc:
            log.warning("catalogue on disk off: %s", exc)
            return False
        if not try_lock(fh):
            fh.close()
            log.warning("catalogue on disk off: another process holds %s", self.base / LOCK)
            return False
        self._lock_fh = fh
        _WRITERS.add(self)
        self.cleanup()
        self._thread = threading.Thread(target=self._run, name="sp-catalogue", daemon=True)
        self._thread.start()
        return True

    def stop(self, wait: float = 10.0) -> None:
        """Stop the writer; a publication not yet written is written now,
        so a clean stop leaves the newest catalogue on disk."""
        self._stop.set()
        self._wake.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(wait)
        if self._dirty and self._lock_fh is not None and not _CLOSING.is_set():
            try:
                self.write()
            except Exception:  # noqa: BLE001 — the files stay the truth
                log.exception("catalogue version not written at stop")
        # A write under way on another thread (a stop at exit while the
        # server's own stop writes) ends before the lock is let go.
        if self._write_lock.acquire(timeout=wait):
            try:
                if self._lock_fh is not None:
                    self._lock_fh.close()
                    self._lock_fh = None
            finally:
                self._write_lock.release()
        _WRITERS.discard(self)

    def wake(self) -> None:
        """A publication happened: a version is due once the store has been
        quiet for QUIET_S and MIN_INTERVAL_S have passed since the last."""
        self._told_at = time.monotonic()
        self._dirty = True
        self._wake.set()

    def _due_in(self) -> float:
        now = time.monotonic()
        return max(self._told_at + QUIET_S - now, self._written_at + MIN_INTERVAL_S - now, 0.0)

    def _run(self) -> None:
        while not self._stop.is_set():
            self._wake.wait()
            self._wake.clear()
            # Wait out the quiet and the interval; a new publication moves
            # the quiet on, a stop ends the wait (stop() writes then).
            while not self._stop.is_set() and (wait := self._due_in()) > 0:
                self._stop.wait(wait)
            if self._stop.is_set():
                return
            if not self._dirty:
                continue  # a wake the last write already covered
            try:
                self.write()
            except Exception:  # noqa: BLE001 — the files stay the truth; the next publication tries again
                log.exception("catalogue version not written")

    # -- one version --------------------------------------------------

    def _tables(self, cur: duckdb.DuckDBPyConnection) -> list[str]:
        rows = cur.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'main' AND table_type = 'BASE TABLE' ORDER BY table_name").fetchall()
        return [r[0] for r in rows if not r[0].startswith(_SKIPPED) and not r[0].endswith(_STAGED)]

    def write(self) -> int | None:
        """Write the published catalogue as the next version and point at
        it; the number written, or None when nothing was written."""
        if self._lock_fh is None:
            return None
        with self._write_lock:
            if self._lock_fh is None:
                return None   # stopped while this write waited
            return self._write()

    @ultralog.measured("loop", "catalogue_write")
    def _write(self) -> int | None:
        store = self.store
        self._dirty = False
        cur = store._con.cursor()
        try:
            # The signatures and the snapshot of one publication: taken
            # together under the store's lock, so a table is never filed
            # under a signature newer or older than its rows.
            with request_profile.view_lock(store._lock):
                sigs = {name: _sig_hash(sig) for name, sig in store._sigs.items()}
                view_errors = {name: list(errs) for name, errs in store._view_errors.items() if errs}
                chats = store.chat_entries()
                gap = store._chats_sig[1] if store._chats_sig is not None else None
                published = store._published
                cur.execute("BEGIN TRANSACTION")
                cur.execute("SELECT revision FROM _sp_publication").fetchall()
            tables = self._tables(cur)
            have = _versions(self.base)
            previous = pointed(store.data_root)
            prev_manifest = self._manifest(previous) if previous is not None else None
            if previous is not None and prev_manifest is not None and _usable(prev_manifest, self.base / _name(previous)):
                # Never hard-link Parquet files written by other builder code,
                # another schema/DuckDB version or a damaged version.
                prev_manifest = None
            number = max([*have, previous or 0]) + 1
            tmp = self.base / f"{_name(number)}.tmp"
            if tmp.exists():
                shutil.rmtree(tmp)
            tmp.mkdir()
            manifest: dict[str, Any] = {
                "format": FORMAT, "schema": SCHEMA, "version": number,
                "made": time.strftime("%Y-%m-%dT%H:%M:%S"), "duckdb": duckdb.__version__,
                "code": catalogue_fingerprint(),
                "revision": published.revision, "stamps": dict(published.stamps),
                "errors": list(published.errors),
                # Each chat file behind the chat tables: a start re-parses
                # only the chats whose files moved since (load).
                "chats": chats, "gap": gap,
                "tables": {}, "rows": {}, "sizes": {}, "sigs": {}, "view_errors": {},
            }
            linked = written = 0
            for name in tables:
                target = tmp / f"{name}.parquet"
                sig = sigs.get(name)
                old = (prev_manifest or {}).get("sigs", {}).get(name)
                source = self.base / _name(previous) / f"{name}.parquet" if previous is not None else None
                if sig is not None and sig == old and source is not None and source.is_file():
                    try:
                        os.link(source, target)
                    except OSError:
                        shutil.copy2(source, target)
                    rows = (prev_manifest or {}).get("rows", {}).get(name)
                    linked += 1
                else:
                    escaped = str(target).replace("'", "''")
                    cur.execute(f"COPY \"{name}\" TO '{escaped}' (FORMAT parquet)")
                    _fsync(target)
                    rows = cur.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]  # type: ignore[index]
                    written += 1
                manifest["tables"][name] = target.name
                manifest["rows"][name] = rows
                manifest["sizes"][name] = target.stat().st_size
                if name in view_errors:
                    manifest["view_errors"][name] = view_errors[name]
                if sig is not None:
                    manifest["sigs"][name] = sig
            cur.execute("COMMIT")
            atomic_write_json(tmp / MANIFEST, manifest)
            final = self.base / _name(number)
            replace_file(tmp, final)
            atomic_write_json(self.base / POINTER, {"format": FORMAT, "version": number})
            self.written += 1
            self._written_at = time.monotonic()
            log.info("catalogue version written", extra={"profile": {
                "version": number, "tables": len(tables), "written": written, "linked": linked}})
        finally:
            cur.close()
        self.cleanup()
        return number

    def _manifest(self, v: int) -> dict[str, Any] | None:
        try:
            got = json.loads((self.base / _name(v) / MANIFEST).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return got if isinstance(got, dict) and got.get("format") == FORMAT else None

    # -- cleanup ------------------------------------------------------

    def cleanup(self) -> None:
        """Delete what no reader needs: .tmp folders, folders newer than the
        pointer (never published), and folders older than the one before
        the pointer's. Only the lock holder runs this; a folder that cannot
        be deleted now (Windows: a file open somewhere) is left for the
        next try, never waited on."""
        if self._lock_fh is None or not self.base.is_dir():
            return
        current = pointed(self.store.data_root)
        have = _versions(self.base)
        older = [v for v in have if current is not None and v < current]
        keep = {current, older[-1] if older else None}
        for p in self.base.iterdir():
            doomed = False
            if _TEMP.match(p.name):
                doomed = True
            elif (m := _VERSION.match(p.name)) and p.is_dir():
                v = int(m.group(1))
                doomed = v not in keep if current is not None else False
            if doomed:
                shutil.rmtree(p, ignore_errors=True)


# -- the start --------------------------------------------------------


def _usable(manifest: Any, version: Path) -> str:
    """Why this manifest cannot be loaded by this code, or "" when it can."""
    if not isinstance(manifest, dict) or manifest.get("format") != FORMAT:
        return "manifest of another format"
    if manifest.get("schema") != SCHEMA:
        return f"schema {manifest.get('schema')}, this code reads {SCHEMA}"
    if str(manifest.get("duckdb", "")).split(".")[:1] != duckdb.__version__.split(".")[:1]:
        return f"written by DuckDB {manifest.get('duckdb')}"
    if manifest.get("code") != catalogue_fingerprint():
        return "written by other code (another version of the server)"
    tables, sizes, sigs = (manifest.get(k) for k in ("tables", "sizes", "sigs"))
    if not (isinstance(tables, dict) and isinstance(sizes, dict) and isinstance(sigs, dict)) or not tables:
        return "manifest without tables, sizes or signatures"
    for name, file in tables.items():
        try:
            size = (version / str(file)).stat().st_size
        except OSError:
            return f"{file} missing"
        if size != sizes.get(name):
            return f"{file} is {size} bytes, the manifest says {sizes.get(name)}"
    return ""


def _moved_chats(manifest: dict[str, Any], store: Any, chats_sig: tuple) -> set[Path] | None:
    """The chat folders whose signed files moved since the version, or None
    when that cannot be told or a chat came or went (a full build)."""
    old = manifest.get("chats")
    if not isinstance(old, dict) or manifest.get("gap") != chats_sig[1]:
        return None
    new = {key: [*meta, *entry] for key, (meta, entry) in store._sig_entries.items()}

    def folders(entries: dict[str, Any]) -> set[str]:
        return {os.path.dirname(str(e[3])) for e in entries.values()}

    if folders(old) != folders(new):
        return None
    return {Path(os.path.dirname(str((new.get(k) or old.get(k))[3])))
            for k in set(old) | set(new) if old.get(k) != new.get(k)}


#: A table whose files moved since the version: the start's build restages it.
_MOVED = ("moved since the catalogue version",)


def load(store: Any) -> bool:
    """Publish the pointed version as the store's first catalogue: True when
    loaded; False (and the store untouched) when the caller must build as
    before.

    The check is the store's own: each table's signature (the stat of the
    files it is built from) as a build would record it now, against the one
    the version was written under. When every one is equal the version is
    published as it is. When only chats moved (a turn, a meta, its turn
    times — the hooks write while the server is away), the version is
    published, those chats alone are parsed again and their rows replaced
    (splice_chats), and a table over CSV files that moved is built again
    (milliseconds): all before the first answer. A chat that came or went,
    the gap setting moved, a version this code cannot read or a file of
    another size means a build; the reason is logged once."""
    t0 = time.perf_counter()
    root = Path(store.data_root)
    number = pointed(root)
    if number is None:
        return False
    version = folder(root) / _name(number)
    try:
        manifest = json.loads((version / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.info("catalogue on disk not loaded: %s", exc)
        return False
    if why := _usable(manifest, version):
        log.info("catalogue on disk not loaded: %s", why)
        return False
    spliced = 0
    try:
        projects = store._discover_projects()
        sigs, chats_sig = store.source_sigs(projects)
        now = {name: _sig_hash(sig) for name, sig in sigs.items()}
        stored = manifest["sigs"]
        moved = {n for n in set(now) | set(stored) if now.get(n) != stored.get(n)}
        derived = set(store._DERIVED_TABLES)
        chats: set[Path] = set()
        if set(manifest["tables"]) != set(now):
            why = "tables of another set"
        elif moved & derived and (found := _moved_chats(manifest, store, chats_sig)) is None:
            why = "a chat came or went, or the gap setting moved"
        else:
            why = ""
            chats = found if moved & derived else set()
        if why:
            log.info("catalogue on disk not loaded: %s since version %d (%s)", why, number,
                     ", ".join(sorted(moved)[:8]) + (" …" if len(moved) > 8 else ""))
            return False
        stamps = store._collect_stamps(projects)
        agents = store._load_agents(projects)
        if not chats <= {Path(str(a["_chat_path"])).parent for a in agents if a.get("_chat_path")}:
            log.info("catalogue on disk not loaded: a moved chat folder has no chat")
            return False
        store.publish_loaded(
            {name: version / str(file) for name, file in manifest["tables"].items()},
            {name: (_MOVED if name in moved - derived else sig) for name, sig in sigs.items()},
            chats_sig, projects, agents, stamps,
            list(manifest.get("errors") or []), dict(manifest.get("view_errors") or {}))
    except Exception:  # noqa: BLE001 — the files stay the truth: build instead
        log.exception("catalogue on disk not loaded")
        return False
    try:
        if chats:
            spliced = store.splice_chats(chats)
        if moved - derived:
            store.rebuild()             # the CSV tables that moved: milliseconds
    except Exception:  # noqa: BLE001 — published already: build every chat again, before the first answer
        log.exception("catalogue on disk: the moved chats could not be spliced — building in full")
        store._chats_sig = None
        store.rebuild()
    store.loaded_version = number
    log.info("catalogue loaded from disk", extra={
        "ms": int((time.perf_counter() - t0) * 1000),
        "profile": {"version": number, "tables": len(sigs), "chats_spliced": spliced,
                    "tables_rebuilt": len(moved - derived)}})
    return True
