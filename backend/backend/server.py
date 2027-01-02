"""FastAPI app assembly: middleware, routers, watchers, static frontend.

The filesystem is the source of truth; DuckDB views over it are a disposable
in-memory cache (see ``db.py``). Endpoints live in ``routers/``:

    core.py           health, snapshot, project, agent, chat, search,
                      timeline, heatmap
    scans.py          SCAN snapshots (list / detail / create)
    lenses.py         generic list / detail / create for every registered
                      entity (standups, goals, decisions, … — see entities.py)
    files_extra.py    file heatmap + checkpoint diff
    architecture.py   the architecture ledger folded into what stands
    prompts.py        the agent prompt files: edit, version, restore
    tasks_extra.py    task updates + event history, archive, create, detail
    task_links.py     links between tasks
    task_mentions.py  chat mentions of tasks + the task timeline
    sprints.py        sprint board, series, timeline, dossier
    sprint_deck.py    the cross-project sprint deck
    snippets_extra.py snippet update / delete
    terminal.py       opt-in pty shell over WebSocket

Every 200 ships an ETag; a matching ``If-None-Match`` short-circuits to 304.
Missing data degrades to empty payloads. Requests log as JSON lines.
"""

from __future__ import annotations

# The first import: it notes the moment before those that take long.
from . import startphases

import asyncio
import dataclasses
import errno
import gzip
import json
import logging
import os
import re
import sys
import threading
import time
import urllib.parse
from contextlib import ExitStack, asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, AsyncIterator, Callable

from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException

from .file_safety import given_path
from .keeplib import PartialWrite
from .server_address import DEFAULT_PORT
from . import __version__, app_settings, backup as backup_engine, gitmirror, gitwork, hookshared, logbook, memberships, msgledger, programs, request_profile, route_table, snapshots, sudolib, ultralog
from .entitylib import project_codes
from .csvio import CsvReadUnavailable, DamagedFile, read_rows
from . import chatstore
from .refusals import Reasons, Refused, refusal_response, refused_response
from .config import STOP_TIMEOUT_S, Settings, lan_refusal
from .db import FIXTURES, ViewStore
from .easychat import after_watch
from .routers import (
    deps,
    agents_extra,
    agent_roles,
    architecture,
    artifacts,
    backup as backup_router,
    mirror as mirror_router,
    boards,
    prompts,
    promptlib,
    doctor,
    schema_api,
    prefs,
    core,
    files_extra,
    integrate,
    entrypoints,
    notes,
    keep,
    lenses,
    logs,
    marks,
    memberships as memberships_routes,
    messages as messages_routes,
    pins,
    programs as programs_routes,
    done,
    sudo,
    undo,
    stats,
    analytics,
    monitor,
    scans,
    sessions_api,
    settings_api,
    setup,
    sets,
    skills,
    snippets_extra,
    story,
    standups,
    sprint_deck,
    sprints,
    task_links,
    task_mentions,
    tasks_extra,
    timelapse,
    tour,
    terminal,
    termlog as termlog_routes,
    termwin as termwin_routes,
    time_tracking,
    evidence,
    calendar,
    chat_memory,
    cores,
    publish,
    story_release,
    usage,
)
from .turns import migrate_task_docs
from .watcher import Watcher
from .worklocks import WorkLock

_REPO_ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# Logging: JSON lines to stdout, one per request
# ---------------------------------------------------------------------------


def _configure_logging() -> None:
    """The log lives in logbook.py: a ring in memory for the health page, a
    rotating file beside the server, warnings and errors to stdout."""
    logbook.install(file=os.environ.get("SP_LOG_FILE", "1") != "0")


_configure_logging()
log = logging.getLogger("sp.server")

MIN_GZIP_BODY_BYTES = 2048


# ---------------------------------------------------------------------------
# App factory (used by uvicorn AND by tests)
# ---------------------------------------------------------------------------


def _warm_git(store: ViewStore, stop: threading.Event | None = None) -> bool:
    """Discover the captured repositories and warm each commit log."""
    if stop is None:
        stop = threading.Event()
    t0 = time.perf_counter()
    gitwork.begin_history_discovery(stop)
    try:
        repos: dict[Path, None] = {}
        for a in store.agents():
            if stop.is_set():
                return False
            chat = given_path(a.get("_chat_path"))
            if chat is None or not chat.exists():
                continue
            try:
                repo = gitwork.repo_for_chat(chat)
            except Exception:  # noqa: BLE001 — a bad capture must not stop the warm-up
                continue
            if repo is not None:
                repos[repo] = None
        data_root = getattr(store, "data_root", None)
        repo_by_project: dict[str, Path] = {}
        if isinstance(data_root, Path):
            for row in read_rows(data_root / "integrations.csv"):
                if stop.is_set():
                    return False
                p = given_path(row.get("path"))
                if p is not None and p.is_dir():
                    repo = gitwork.find_git_root_fast(p)
                    if repo is not None:
                        repos[repo] = None
                        code = str(row.get("project") or "")
                        if code and code not in repo_by_project:
                            repo_by_project[code] = repo
        complete = gitwork.warm_histories(list(repos), stop)
        if isinstance(data_root, Path) and repo_by_project and not stop.is_set():
            project_of_task = {
                str(r.get("id") or ""): str(r.get("project") or "")
                for r in read_rows(data_root / "tasks.csv")
                if r.get("id")
            }
            shas_by_repo: dict[Path, set[str]] = {}
            for csv_name in ("commit_links.csv", "task_agent_state.csv"):
                for r in read_rows(data_root / csv_name):
                    sha = str(r.get("sha") or "").strip().lower()[:7]
                    if not sha:
                        continue
                    code = project_of_task.get(str(r.get("task_id") or ""), "")
                    repo = repo_by_project.get(code)
                    if repo is not None:
                        shas_by_repo.setdefault(repo, set()).add(sha)
            for repo, shas in shas_by_repo.items():
                if stop.is_set():
                    return False
                gitwork.warm_short_shas(repo, shas, stop)
                gitwork.save_history_to_disk(repo)
    finally:
        gitwork.end_history_discovery(stop)
    log.info("git logs warm: %d repositories", len(repos),
             extra={"ms": int((time.perf_counter() - t0) * 1000), "complete": complete})
    return complete


def _keep_git_history(data_root: Path) -> None:
    """Keep the confirmed git histories beside the catalogue on disk (gitwork.keep_history_on_disk).

    Machine-local like that folder: left out of backups, ignored by the
    watcher. Never in the shipped fixtures, which a run must not write to.
    """
    from . import disk_catalogue
    on = Path(data_root).resolve() != FIXTURES.resolve()
    gitwork.keep_history_on_disk(disk_catalogue.folder(data_root) / "git-history" if on else None)


#: The start's heavy background work waits until the server used less than
#: this share of a core for two samples in a row, or for the limit.
STARTUP_QUIET_SHARE = 0.6
STARTUP_QUIET_SAMPLE_S = 5.0
STARTUP_QUIET_LIMIT_S = 600.0
#: One such work at a time.
_startup_work = WorkLock("startup")


def _when_quiet(stop: threading.Event) -> bool:
    """Wait until the first pages after a start have their answers. False
    when the server stops first."""
    deadline = time.monotonic() + STARTUP_QUIET_LIMIT_S
    calm = 0
    while calm < 2 and time.monotonic() < deadline:
        at, used = time.monotonic(), time.process_time()
        if stop.wait(STARTUP_QUIET_SAMPLE_S):
            return False
        calm = calm + 1 if time.process_time() - used < STARTUP_QUIET_SHARE * (time.monotonic() - at) else 0
    return not stop.is_set()


def _breather(stop: threading.Event) -> Callable[[], None]:
    """For a long loop: after 50 ms of work, as long a rest for the requests."""
    since = time.monotonic()

    def rest() -> None:
        nonlocal since
        if (worked := time.monotonic() - since) >= 0.05:
            stop.wait(worked)
            since = time.monotonic()
    return rest


@request_profile.start_job
def _warm_task_statistics(store: ViewStore) -> None:
    """A work of its own, so that the wait for ``_startup_work`` is not in it."""
    from . import analytics
    analytics.schema(store)


@request_profile.start_job
def _warm_startup(store: ViewStore, stop: threading.Event, git_done: threading.Event,
                  quiet: Callable[[threading.Event], bool] | None = None) -> None:
    try:
        # What the last run knew of git, before the walk and before the first reads.
        gitwork.load_histories_from_disk(stop)
        complete = _warm_git(store, stop)
    finally:
        gitwork.end_history_discovery(stop)
        git_done.set()
    if stop.is_set() or not complete or (quiet is not None and not quiet(stop)):
        return
    # The task statistics and the analytics copy stand on those logs: the
    # first project page after a start paid 4–6 s for them. Same caches the
    # requests use, filled once here; a rebuild refills them as before.
    t1 = time.perf_counter()
    try:
        with _startup_work:
            _warm_task_statistics(store)
    except Exception:  # noqa: BLE001 — a request computes them again
        log.exception("task statistics not warmed")
    log.info("task statistics warm", extra={"ms": int((time.perf_counter() - t1) * 1000)})


#: Held by the server that serves a data folder (the served app, not a
#: test's): a second one on the same folder is refused, since two of them
#: would each rebuild, back up and time the same files. The lock goes with
#: the process, so a crash leaves nothing to clean; backups skip *.lock.
SERVER_LOCK = "server.lock"
ROOT_TAKEN = ("another Slightly Parallel server is using the data folder {root}. "
              "Stop that one (python sp.py down in its folder), or point this one at another data folder.")


def hold_data_root(root: Path) -> Any | None:
    """The open, locked ``server.lock`` of ``root``; None when another
    process holds it."""
    from .hookshared import try_lock
    root.mkdir(parents=True, exist_ok=True)
    fh = open(root / SERVER_LOCK, "a+", encoding="utf-8")
    if try_lock(fh):
        return fh
    fh.close()
    return None


from contextvars import ContextVar

_BACKFILL_WRITE_GATE: ContextVar[Any] = ContextVar("sp_backfill_write_gate", default=None)
_WATCH_WRITE_GATE: ContextVar[Any] = ContextVar("sp_watch_write_gate", default=None)


def _backfill_turn_times(root: Path, rest: Callable[[], None] | None = None) -> None:
    try:
        from .turntimes import backfill
        n = backfill(root, write_gate=_BACKFILL_WRITE_GATE.get(), rest=rest)
        if n:
            log.info("turn times: %d answers timed from the transcripts", n)
    except Exception:  # noqa: BLE001 — a missing time is shown as an estimate
        log.exception("turn times not backfilled")


def _backfill_usage(root: Path, rest: Callable[[], None] | None = None) -> None:
    from .usagebackfill import run_once
    run_once(root, write_gate=_BACKFILL_WRITE_GATE.get(), rest=rest)


@request_profile.start_job
def _backfill_times_and_usage(root: Path, stop: threading.Event | None) -> None:
    rest = _breather(stop) if stop is not None else None
    _backfill_turn_times(root, rest)
    _backfill_usage(root, rest)


@request_profile.start_job
def _backfill_from_logs(root: Path, *, write_gate: Any = None, stop: threading.Event | None = None) -> None:
    """The start's backfills from the tools' own logs, one after the other
    in one thread: the helper chats recorded before the hooks marked them
    (helperbackfill.py) first, so their commands stop acting soonest; the
    answers' ends; then the tokens of the chats recorded before the hooks
    kept them (usagebackfill.py). ``stop``: the server's; with it the two
    long ones wait for the first pages and give way to requests."""
    from .helperbackfill import run_once as mark_helpers
    t0 = time.perf_counter()
    token = _BACKFILL_WRITE_GATE.set(write_gate)
    try:
        mark_helpers(root, write_gate=write_gate)
        if stop is not None and not _when_quiet(stop):
            return
        with _startup_work:
            _backfill_times_and_usage(root, stop)
    finally:
        _BACKFILL_WRITE_GATE.reset(token)
    log.info("start backfills finished", extra={"ms": int((time.perf_counter() - t0) * 1000)})


def _watch_commands(
    store: ViewStore,
    *,
    write_gate: Callable[..., str] | None = None,
) -> Callable[..., str | None] | None:
    gate = write_gate if write_gate is not None else _WATCH_WRITE_GATE.get()
    easy_sync = after_watch(store, write_gate=gate)
    if easy_sync is None:
        return None

    def sync(*, build: bool = True) -> str | None:
        retry = easy_sync(build=build) == "retry"
        try:
            if gate is None:
                sudolib.reconcile(store)
            else:
                status = gate(
                    lambda _root: sudolib.reconcile(store),
                    blocking=False,
                    expected_root=store.data_root,
                )
                if status == "busy":
                    retry = True
        except Exception:  # noqa: BLE001 — retry on the next watcher event
            log.warning("Could not apply captured #sudo approval", exc_info=True)
        return "retry" if retry else None

    return sync


def _open_store(root: Path) -> ViewStore:
    """The store for a data root. Its catalogue is loaded from disk when no
    source file moved since that version was written (disk_catalogue.load),
    and a full build then parses the chats in the background, so later
    builds read only what moved; otherwise it is built from the files before
    the first answer, as before. Never from disk for the repository's
    fixtures."""
    from . import disk_catalogue
    from .storage_sync import StorageSync

    startphases.step(_open_store)
    storage = StorageSync(root)
    store = ViewStore(data_root=root, build=False)
    store.storage_sync = storage
    from . import taskreview
    from .routers.evidence import resume_evidence_writes
    from .routers.story_release import resume_story_writes

    recovered = False
    if root.resolve() != FIXTURES.resolve():
        recovered_evidence = resume_evidence_writes(store)
        recovered_story = resume_story_writes(store)
        recovered_task_ops = taskreview.resume_task_ops_root(root)
        recovered = recovered_evidence or recovered_story or recovered_task_ops
    startphases.step(disk_catalogue.load)
    if not recovered and root.resolve() != FIXTURES.resolve() and disk_catalogue.load(store):
        startphases.step(disk_catalogue.warm_in_background)     # another thread from here on
        disk_catalogue.warm_in_background(store)
    else:
        startphases.step(ViewStore.rebuild)
        store.rebuild()
    if root.resolve() != FIXTURES.resolve():
        from .project_admin import resume_published_deletes
        startphases.step(resume_published_deletes)
        resume_published_deletes(store)
    return store


def _start_disk_catalogue(store: ViewStore) -> None:
    """The catalogue on disk (disk_catalogue.py): the writer, for a store
    the server watches; never for the repository's fixtures."""
    from .disk_catalogue import DiskCatalogue

    if store.data_root.resolve() == FIXTURES.resolve():
        return
    writer = DiskCatalogue(store)
    if writer.start():
        store.disk_catalogue = writer
        writer.wake()


def _stop_disk_catalogue(store: ViewStore, *, catch_up: bool = False) -> None:
    """Stop the writer; it writes the newest catalogue once more. With
    ``catch_up`` (the server's own stop, its watchers already stopped) what
    moved since the last build is built first, so the next start loads it."""
    from .disk_catalogue import catch_up as build_what_moved

    if catch_up and store.disk_catalogue is not None:
        build_what_moved(store)
    store.closed = True
    writer, store.disk_catalogue = store.disk_catalogue, None
    if writer is not None:
        writer.stop()


def _start_watchers(
    root: Path, store: ViewStore, on_change: Callable[..., Any] | None = None,
    *, write_gate: Callable[..., str] | None = None,
) -> list[Watcher]:
    """Watch a data root: one recursive watcher on the root itself.

    Mutual CSVs, *_details folders, projects/ and snapshots/ all live under
    the root, so one watcher sees every write once. There were three, with
    projects/ and snapshots/ watched twice over — every hook write started
    two or three rebuilds — and the debounce coalesces the rest.
    """
    gate = write_gate if write_gate is not None else _WATCH_WRITE_GATE.get()
    (root / "snapshots").mkdir(parents=True, exist_ok=True)
    watchers = [Watcher(root, on_change=on_change or (lambda: store.rebuild(partial_ok=True)), recursive=True,
                        on_event=getattr(store, "note_watch_event", None), write_gate=gate)]
    for w in watchers:
        w.start()
    if on_change is not None:
        # The first sync: the commands captured while the server was away.
        # After a load from disk the published catalogue is the files
        # (nothing moved), so it applies them at once without a build — a
        # build would wait for the warm build (~10 s on his data) and hold
        # the start. Otherwise it builds first, as always.
        if store.loaded_version is not None:
            result = on_change(build=False)
        else:
            result = on_change()
        if result == "retry":
            watchers[0]._handler._schedule()
    return watchers


def _start_app_watchers(
    root: Path, store: ViewStore, write_gate: Callable[..., str] | None,
) -> list[Watcher]:
    """Start watchers with ``write_gate`` propagated via ContextVar so callers
    and test monkeypatches keep the original positional signatures of
    ``_start_watchers`` and ``_watch_commands``."""
    token = _WATCH_WRITE_GATE.set(write_gate)
    try:
        return _start_watchers(root, store, _watch_commands(store))
    finally:
        _WATCH_WRITE_GATE.reset(token)


# How often the scheduler wakes to ask whether a backup is due. The interval
# itself is a setting in hours; this is only the resolution of the question,
# and it is cheap — a look at the clock; the stat walk of the data root only
# once the interval has passed, and no archive unless the data changed too.
BACKUP_TICK_SECONDS = 300


@ultralog.measured("loop", "backup")
def _scheduled_backup(root: Path, dest: Path, every: int) -> tuple[Any, str]:
    """One scheduled turn: (the archive taken or None, why)."""
    # A backup or restore the operator started is running: this turn is
    # skipped, the next tick asks again. A trial of theirs does not hold
    # BUSY: the archive is made, and its own trial waits for that one.
    if not backup_engine.BUSY.acquire(blocking=False):
        log.info("scheduled backup skipped: another backup operation is running")
        return None, "another backup operation is running"
    with ExitStack() as kept:
        try:
            now = datetime.now()
            # The clock first; the data root is walked only when it says yes.
            ready, why, _ = backup_engine.due_now(root, dest, now, every)
            if not ready:
                return None, why
            made = backup_engine.create(root, dest, kind="auto", now=now)
            kept.enter_context(backup_engine.on_trial(dest, made.name))
            backup_engine.prune(dest, now, data_root=root)
        finally:
            backup_engine.BUSY.release()
        # Proved, not assumed: the new archive is restored into a
        # temporary folder and read as the dashboard would. BUSY is free
        # again by now: task writes wait for it.
        checked = backup_engine.trial(dest, made.name)
        if not checked["ok"]:
            log.warning("backup %s failed its trial restore: %s", made.name, "; ".join(checked["problems"][:3]))
        return made, why


async def _memory_loop(app: FastAPI) -> None:
    from collections import deque

    history: deque = deque(maxlen=3)
    next_memory = 0.0
    began, snapshot = time.time(), None

    @ultralog.measured("loop", "memory")
    def record(asyncio_tasks: int) -> dict[str, Any]:
        nonlocal next_memory
        # The monitor's page shows the sample also when the log does not take it.
        app.state.server_resources = sample = logbook.resource_sample(asyncio_tasks)
        logbook.record_resources(history, sample)
        if time.monotonic() >= next_memory:
            logbook.note_memory()
            next_memory = time.monotonic() + logbook.MEMORY_EVERY_S
        return sample

    try:
        while True:
            sample = None
            try:
                sample = await asyncio.to_thread(record, len(asyncio.all_tasks()))
            except Exception:
                log.exception("server resources not recorded")
            if ultralog.enabled():
                try:
                    snapshot = snapshot or snapshots.Snapshots(began)
                    await asyncio.to_thread(snapshot.take, app.state.store, sample)
                except Exception:  # noqa: BLE001 — one failed round must not end the loop
                    log.exception("server snapshot not recorded")
            await asyncio.sleep(logbook.RESOURCE_EVERY_S)
    finally:        # a cancel ends the waiting for a thread, not the thread: a census in it is cut short
        if snapshot is not None:
            snapshot.stopping.set()


#: How often the trimmer looks whether the store is quiet after rebuilds.
TRIM_TICK_SECONDS = 5.0


async def _trim_loop(app: FastAPI) -> None:
    """Give freed heap pages back after a series of rebuilds (memtrim.py).
    Nothing to do where there is no malloc_trim: the loop ends at once."""
    from .memtrim import Trimmer
    trimmer = Trimmer.for_this_system()
    if not trimmer.active:
        return
    while True:
        await asyncio.sleep(TRIM_TICK_SECONDS)
        try:
            store = app.state.store
            if trimmer.due(*store.build_state()):
                await asyncio.to_thread(trimmer.maybe_trim, store)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — one failed round must not end the loop
            log.exception("memory not given back")


#: How often the server asks whether a full walk of the data root is due
#: (ViewStore.FULL_WALK_EVERY_S): builds the watcher starts read only the
#: chats they were told about, and this walk catches a change nobody told.
FULL_WALK_TICK_SECONDS = 15.0
#: How long a stop of the server gives a full walk under way, in all, from its first moment. sp.py kills a
#: server STOP_TIMEOUT_S (config.py) after it asked it to stop: the rest is for the folder's lock and the log.
WALK_STOP_S = max(0.5, STOP_TIMEOUT_S - 2.5)
#: The same for the log's writer, the stop's last wait, from the same first moment: 1.5 s after a walk that took all its
#: time. The last second is for the message database, which is closed after it, and the end of the process.
LOG_STOP_S = max(0.5, STOP_TIMEOUT_S - 1.0)


FULL_WALK_FAILED = "full walk of the data root failed"


async def _full_walk_loop(app: FastAPI, stop: asyncio.Event, no_more: threading.Event) -> None:
    """``stop`` ends the schedule. ``no_more`` is for the walk's thread: from then on no step begins, and once
    ``data_root_swap_lock`` was had after it none writes. This ends, cancelled or not, when the step under way has ended."""
    task = asyncio.current_task()
    assert task is not None

    @ultralog.measured("loop", "full_walk")
    def walk(store: ViewStore) -> None:
        from .project_admin import resume_published_deletes
        from .routers.evidence import resume_evidence_writes
        from .routers.story_release import resume_story_writes

        # Each step is a work inside the walk's: one that is not over when the log ends is named by its last record.
        def resumed(operation: str, job: Callable[[ViewStore], Any]) -> None:
            def write(_root: Path) -> None:
                if not no_more.is_set():        # asked again under the lock
                    ultralog.measured("loop", operation)(job)(app.state.store)
            _run_background_write(app, write, blocking=False)

        steps: list[Callable[[], Any]] = [lambda: resumed("walk_published_deletes", resume_published_deletes)]
        if store.storage_sync is not None:
            steps.append(ultralog.measured("loop", "walk_storage_refresh")(store.storage_sync.refresh))
        steps += [lambda: resumed("walk_evidence_writes", resume_evidence_writes),
                  lambda: resumed("walk_story_writes", resume_story_writes),
                  ultralog.measured("loop", "walk_rebuild")(store.rebuild)]
        for step in steps:
            # A cancel counts from the call, not from when the task next runs.
            if no_more.is_set() or task.cancelling():
                raise asyncio.CancelledError("the server stops")      # its record must not say the walk was done
            step()

    async def walked(store: ViewStore) -> None:
        # A cancel ends the waiting for a thread, not the thread: so the thread is waited for apart.
        thread = asyncio.create_task(asyncio.to_thread(walk, store))
        try:
            await asyncio.shield(thread)
        except asyncio.CancelledError:
            while not thread.done():
                try:
                    await asyncio.wait({thread})
                except asyncio.CancelledError:      # cancelled again: the first one is raised at the end
                    pass
            if not thread.cancelled() and (failure := thread.exception()) is not None:
                log.error(FULL_WALK_FAILED, exc_info=failure)
            raise

    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=FULL_WALK_TICK_SECONDS)
            return
        except TimeoutError:
            pass
        store = app.state.store
        try:
            if store.full_walk_due() and not no_more.is_set():
                await walked(store)
        except asyncio.CancelledError:
            if task.cancelling():
                raise
            return              # no_more cut the walk short
        except Exception:
            log.exception(FULL_WALK_FAILED)


#: How often a message that waits is tried in its chat's terminal again.
MESSAGE_TICK_SECONDS = 3.0


def _run_background_write(
    app: FastAPI,
    job: Callable[[Path], Any],
    *,
    blocking: bool = True,
    expected_root: Path | None = None,
    expected_epoch: int | None = None,
) -> str:
    """Run one background write turn under ``app.state.data_root_swap_lock``.

    Returns ``"ran"``, ``"busy"`` (when ``blocking=False`` and the lock is
    currently held by another turn, swap, or restore), or ``"stopped"``
    (server shutting down, active data root switched away from ``expected_root``,
    or ``restore_epoch`` advanced past ``expected_epoch``).
    """
    lock = app.state.data_root_swap_lock
    if not lock.acquire(blocking=blocking):
        return "busy"
    try:
        if getattr(app.state, "message_storage_stopped", False):
            return "stopped"
        if expected_epoch is not None and getattr(app.state, "restore_epoch", 0) != expected_epoch:
            return "stopped"
        root = app.state.store.data_root
        if expected_root is not None:
            try:
                if Path(expected_root).resolve() != Path(root).resolve():
                    return "stopped"
            except OSError:
                return "stopped"
        job(root)
        return "ran"
    finally:
        lock.release()


def _run_storage_job(app: FastAPI, job: Callable[[Path], Any], *, blocking: bool = True) -> str:
    return _run_background_write(app, job, blocking=blocking)


def _final_message_export(app):
    from . import msgarchive
    with app.state.data_root_swap_lock:
        app.state.message_storage_stopped = True
        root = app.state.store.data_root
        if msgledger.ledger_path(root).exists():
            from . import msgdeliver
            msgdeliver.drain_capture_spools(root)
            msgledger.reconcile(root)
            msgarchive.export_completed(root)


async def _message_loop(app: FastAPI) -> None:
    """Messages between agents that could not be typed into their chat's
    terminal (the operator was typing, the agent showed a menu): tried
    again, off the request path."""
    from . import msgdeliver, notesubs
    deadlines: list[float] = []

    @ultralog.measured("loop", "note_deliveries")
    def deliver_notes(root: Path) -> None:
        notesubs.flush_due_root(root, deadlines=deadlines)

    @ultralog.measured("loop", "agentops_deliveries")
    def deliver_agentops(_root: Path) -> None:
        from .agentops.delivery import retry
        retry(app.state.store, app.state.run_background_write)

    while True:
        delay = MESSAGE_TICK_SECONDS
        if deadlines:
            delay = min(delay, max(0.0, min(deadlines) - time.time()))
        await asyncio.sleep(delay)
        deadlines.clear()
        try:
            await asyncio.to_thread(_run_storage_job, app, deliver_notes)
            await asyncio.to_thread(_run_storage_job, app, msgdeliver.retry_waiting)
            await asyncio.to_thread(_run_storage_job, app, deliver_agentops)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — one failed round must not end the loop
            log.exception("waiting messages not tried")


#: The message archive (msgarchive.move): a minute after start, then daily.
ARCHIVE_FIRST_SECONDS = 60.0
ARCHIVE_EVERY_SECONDS = 24 * 3600.0


async def _archive_loop(app: FastAPI) -> None:
    """Run daily storage maintenance for the active data folder."""
    from . import msgarchive, trash_retention, typing_retention, usage_retention, writekeys

    from .agentops import runtime as agentops_runtime

    archive = ultralog.measured("loop", "archive")       # one work a job: its owner says which
    await asyncio.sleep(ARCHIVE_FIRST_SECONDS)
    while True:
        def reconcile_launches(root):
            from .agentops.mode import recover
            recover(root, app.state.store, startup=False)

        jobs = [msgarchive.export_completed, msgarchive.prune_database, reconcile_launches]
        if msgarchive.AUTOMATIC:
            jobs.append(msgarchive.move)
        jobs.extend([typing_retention.maintain, trash_retention.maintain, writekeys.maintain,
                     agentops_runtime.maintain])
        for job in jobs:
            try:
                await asyncio.to_thread(_run_storage_job, app, archive(job))
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — each job is independently retryable
                log.exception("storage job %s.%s failed", job.__module__, job.__name__)
        try:
            root = app.state.store.data_root
            await asyncio.to_thread(
                archive(usage_retention.maintain), root, write_gate=app.state.run_background_write,
            )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — each job is independently retryable
            log.exception("storage job backend.usage_retention.maintain failed")
        await asyncio.sleep(ARCHIVE_EVERY_SECONDS)


PING_TICK_SECONDS = 60.0


async def _ping_loop(app: FastAPI) -> None:
    """Try keep-alives once a minute without blocking the server."""
    from . import msgdeliver
    from .agentops.scan_tick import Schedule

    scans = Schedule()
    while True:
        await asyncio.sleep(PING_TICK_SECONDS)
        try:
            await asyncio.to_thread(_run_storage_job, app, msgdeliver.ping_due)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — one failed round must not end the loop
            log.exception("keep-alives not tried")
        try:
            await scans.run(app.state)
        except Exception:  # noqa: BLE001 — retry next minute
            log.exception("Registry scans not completed")


RESURFACE_INTERVAL_SECONDS = 60


async def _resurface_loop(app: FastAPI, stop: asyncio.Event) -> None:
    """Return due tasks at startup and once a minute while the server runs."""
    from .tasklib import resurface_sweep

    @ultralog.measured("loop", "resurface")
    def run_current_store() -> None:
        _run_background_write(app, lambda _root: resurface_sweep(app.state.store))

    while not stop.is_set():
        try:
            await asyncio.to_thread(run_current_store)
        except Exception:  # noqa: BLE001 — one failed sweep must not end the schedule
            log.exception("resurface sweep failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=RESURFACE_INTERVAL_SECONDS)
        except TimeoutError:
            continue


USAGE_UNITS_INTERVAL_SECONDS = 5 * 60
#: Delay the first calibration pass past the startup storm when a non-empty
#: units.json from the previous server life is already on disk.
USAGE_UNITS_STARTUP_DELAY_SECONDS = 3 * 60


async def _usage_units_loop(app: FastAPI, stop: asyncio.Event) -> None:
    """Refresh the hook's calibration at startup and on the Usage poll cadence."""
    from . import usagewarn
    from .usageanalysis import compute_units

    @ultralog.measured("loop", "usage_units")
    def run_current_store() -> None:
        if app.state.data_root_swap_lock.locked():
            return
        store = app.state.store
        root = store.data_root
        if root.resolve() == FIXTURES.resolve():
            return
        before_epoch = getattr(app.state, "restore_epoch", 0)
        # Compute read-only outside data_root_swap_lock so a restore never waits
        # seconds on chat-slot scanning; hold the lock only for the atomic write.
        computed = compute_units(store)

        def write_if_current(active_root: Path) -> None:
            if getattr(app.state, "restore_epoch", 0) != before_epoch:
                return
            usagewarn.write_units(active_root, computed)

        _run_background_write(app, write_if_current, expected_root=root)

    def has_existing_units() -> bool:
        try:
            initial_root = app.state.store.data_root
            if initial_root.resolve() == FIXTURES.resolve():
                return False
            existing = usagewarn.read_units(initial_root)
            return existing is not None and (bool(existing.get("models")) or existing.get("fallback") is not None)
        except OSError:
            return False

    if has_existing_units():
        delay = min(USAGE_UNITS_STARTUP_DELAY_SECONDS, USAGE_UNITS_INTERVAL_SECONDS)
        if delay > 0:
            try:
                await asyncio.wait_for(stop.wait(), timeout=delay)
                return
            except TimeoutError:
                pass

    while not stop.is_set():
        try:
            await asyncio.to_thread(run_current_store)
        except Exception:  # noqa: BLE001 — retry on the next refresh
            log.exception("usage calibration refresh failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=USAGE_UNITS_INTERVAL_SECONDS)
        except TimeoutError:
            continue


@request_profile.start_job
def _clean_backup_leftovers(root: Path) -> None:
    if not backup_engine.BUSY.acquire(blocking=False):
        return
    try:
        backup_engine.clean_leftovers(backup_engine.backup_root_for(root), data_root=root)
    finally:
        backup_engine.BUSY.release()


async def _backup_loop(app: FastAPI) -> None:
    """Scheduled archives of the data root, taken off the request path.

    Tarring and hashing tens of megabytes is seconds of solid CPU, and the
    browser reads its data from this same process — so the work happens in a
    thread and the loop only ever awaits. One failed run must not end the
    schedule, which is why everything below the sleep is inside the guard.
    """
    # What an interrupted run left (a .part, an unpacking folder) is
    # removed once at the start, and again at every prune.
    try:
        root = app.state.store.data_root
        await asyncio.to_thread(_clean_backup_leftovers, root)
    except Exception:
        log.exception("could not clean the backup folder's leftovers")

    while True:
        await asyncio.sleep(BACKUP_TICK_SECONDS)
        try:
            root = app.state.store.data_root
            try:
                enabled, every = backup_engine.strict_auto_settings(root)
            except backup_engine.BackupError as exc:
                log.warning("backup settings unreadable or invalid — skipping auto backup: %s", exc)
                continue
            if not enabled:
                continue
            dest = backup_engine.backup_root_for(root)

            made, why = await asyncio.to_thread(_scheduled_backup, root, dest, every)
            if made is not None:
                log.info(
                    "scheduled backup %s — %d files, %d bytes (%s)",
                    made.name, made.files, made.bytes, why,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("scheduled backup failed — the schedule continues")


async def _mirror_loop(app: FastAPI) -> None:
    """Git backup (gitmirror.py): the branches of every project that is on, by the setting or by its own answer.

    A turn is git reading each connected repository and writing its mirror:
    in a thread, off the request path, as the backups are. The first turn
    comes one tick after the start, so a restart catches up at once; a turn
    that fails is on record for the check-up and the schedule goes on.
    """
    last = 0.0
    while True:
        await asyncio.sleep(gitmirror.TICK_SECONDS)
        try:
            root = app.state.store.data_root
            values = app_settings.load(root)
            general = bool(values.get("mirror.enabled", False))
            every = max(1, int(values.get("mirror.every_minutes", 15))) * 60
            if last and time.monotonic() - last < every - gitmirror.TICK_SECONDS / 2:
                continue
            from .checkup import _folders
            folders = _folders(app.state.store)
            # The setting is the answer for all; a project may have its own. Nothing on: nothing is looked at.
            if not gitmirror.any_on(root, general, [code for code, _ in folders]):
                continue
            last = time.monotonic()
            turns = await asyncio.to_thread(gitmirror.sync_all, root, folders, general=general,
                                            chosen=str(values.get("mirror.folder") or ""))
            for turn in turns:
                if turn.error:
                    log.warning("branch mirror of %s failed: %s", turn.source, turn.error)
                elif turn.kept or turn.dropped:
                    log.info("branch mirror of %s — %d branches, kept %d, dropped %d",
                             turn.source, turn.branches, len(turn.kept), len(turn.dropped))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("the branch mirror's turn failed — the schedule continues")


# The largest JSON body the server reads: a story with its pictures is the
# biggest write, well under it. Uploads are not JSON and do not pass here.
MAX_JSON_BODY = 64 * 1024 * 1024

MCP_VIA_HEADER = hookshared.MCP_VIA_HEADER
MCP_VIA_HEADERS = hookshared.MCP_VIA_HEADERS
from .mcp import TOOLS as _MCP_TOOLS  # noqa: E402 — the one tool list

_WRITE_TOOLS = ("write_entry", "update_entry", "task_update", "task_report", "task_agent_move", "task_takeover", "task_assess",
                "task_entry_write", "control_center_batch",
                "easy_take", "propose_changes", "task_due", "task_evidence",
                "task_story", "task_move", "interpret", "skill_draft", "artifact_write", "doc_version",
                "architecture_page", "map_write", "standup_postpone", "undo_propose", "undo_apply", "undo_restore", "task_commits",
                "task_done", "next_tasks",
                "core_new", "core_note", "core_attach", "core_off", "publish_write", "usage_prices_write",
                "entrypoint_stop", "entrypoint_way", "entrypoint_shot", "entrypoint_ask", "entrypoint_answer",
                "task_topic", "carry_brief", "note_write", "note_image", "note_subscribe", "message", "messages", "chat_mark")
assert set(_WRITE_TOOLS) <= set(_MCP_TOOLS), "a write tool named here is not served"
MCP_REFUSAL = (
    f"agents write through the Slightly Parallel MCP tools ({', '.join(_WRITE_TOOLS)}), not by HTTP. "
    "The `slightly-parallel` MCP server is wired into the project by Setup; if it is "
    "not connected in this session, tell the user."
)


# The one MCP write that names no agent: putting off the standup question
# for some hours. A forged request can do that and nothing else.
MCP_WITHOUT_AGENT: frozenset[str] = frozenset({"/api/standups/postpone"})
MCP_NEEDS_AGENT = (
    "a request marked as the Slightly Parallel MCP server names the agent it writes for; "
    "this one names none. The MCP tools stamp it themselves: write through them."
)

# The writes the MCP translator makes (mcp.Translator.call), and only those.
# The mark is a header anyone on this computer can send: without this list a
# marked agent write reached every router that does not refuse agents itself
# (settings, setup, backup, terminals, boards …).
_MCP_WRITE_PATHS = (
    r"/api/(visions|rules|problems|entrypoints)/[^/]+/interpretation",
    r"/api/artifacts/[^/]+/write",
    r"/api/docs/[^/]+/versions",
    r"/api/skills/[^/]+/draft",
    r"/api/tasks/[^/]+/(update|report|evidence|story|commits|move|agent-move|takeover|assess|entries)",
    r"/api/control-center/batches",
    r"/api/standups/(claim|postpone)",
    r"/api/architecture/page",
    r"/api/map",
    r"/api/undo/(propose|apply|restore)",
    r"/api/done-tags",
    r"/api/next-tasks/make",
    r"/api/cores",
    r"/api/cores/[^/]+/(notes|links|off)",
    r"/api/publishing/cards/[^/]+/write",
    r"/api/entrypoints/[^/]+/(stops|ways|shots)",
    r"/api/entrypoints/(ask|answer)",
    r"/api/tasks/[^/]+/topic",
    r"/api/tasks/[^/]+/easy-take",
    r"/api/sudo/proposals",
    r"/api/tasks/due",
    r"/api/usage/prices",
    r"/api/carries/brief",
    r"/api/notes/write",
    r"/api/notes/[^/]+/images",
    r"/api/notes/[^/]+/read",
    r"/api/notes/[^/]+/subscribe",
    r"/api/messages",
    r"/api/messages/inbox",
    r"/api/agentops/team_(?:status|spawn|replace|control)",
    rf"{chatstore.CHATS_API_PREFIX}[^/]+/memory/mark",
    rf"{chatstore.CHATS_API_PREFIX}[^/]+/memory/context",
    rf"{chatstore.CHATS_API_PREFIX}[^/]+/memory/observe",
)
from .routers.messages import PROGRAM_KEY_NEEDED  # noqa: E402 — one sentence for both gates
MCP_PATH_REFUSAL = (
    "the Slightly Parallel MCP tools do not write here, so an agent cannot either. "
    "This is a change for the operator to make on Slightly Parallel's own pages."
)
_mcp_paths: "re.Pattern[str] | None" = None


def mcp_may_write(path: str) -> bool:
    """Is ``path`` one the MCP translator posts to? The lens writes
    (write_entry, update_entry) go to each lens's base, read from the same
    schema the translator builds its tools from."""
    global _mcp_paths
    if _mcp_paths is None:
        from .routers.schema_api import build_schema
        bases = sorted({re.escape(str(l["base"])) for l in build_schema()["lenses"]})
        lens = rf"/api/({'|'.join(bases)})(/[^/]+/update)?"
        _mcp_paths = re.compile("|".join((lens, *_MCP_WRITE_PATHS)))
    return _mcp_paths.fullmatch(path) is not None


_lens_creates: "re.Pattern[str] | None" = None


def lens_create(path: str) -> bool:
    """Is ``path`` a lens's create (POST /api/<base>)? There the translator's
    stamp (created_date, created_time) is in the body, and a lens's own
    columns are checked by entitylib."""
    global _lens_creates
    if _lens_creates is None:
        from .routers.schema_api import build_schema
        bases = sorted({re.escape(str(l["base"])) for l in build_schema()["lenses"]})
        _lens_creates = re.compile(rf"/api/({'|'.join(bases)})")
    return _lens_creates.fullmatch(path) is not None


def stamped_in_body(path: str, data: Any, *, via_mcp: bool = False) -> list[str]:
    """Identity an agent's body names besides who it is (agent_id/actor):
    refused by name, as the MCP tools refuse it (mcp_args.IDENTITY). Routers
    used to drop it without a word (tk_0b8a32d2)."""
    if not isinstance(data, dict) or not mcp_may_write(path):
        # Outside the MCP's writes the routes keep their own rules: the
        # page's star names the chat's session, the prompt library refuses
        # an agent with its own reason.
        return []
    from . import mcp_args
    # A lens create's own dates are the body's: the translator stamps them
    # there. The task, scan and architecture creates have routes of their
    # own and dropped the rest without a word.
    own = ("agent_id", "actor", *(("created_date", "created_time") if lens_create(path) else ()))
    if via_mcp and (path.startswith("/api/agentops/") or path in ("/api/messages", "/api/tasks/due", "/api/sudo/proposals", "/api/undo/propose", "/api/undo/apply")):
        own += ("session_id",)  # The translator stamps the calling session.
    return sorted(k for k in data if k in mcp_args.STAMPED and k not in own and data[k] not in (None, ""))


def nested_in_body(path: str, data: Any) -> list[str]:
    """The refusals for identity inside an object of an agent's body on the
    MCP's writes (an evidence item, a map row): it was dropped without a
    word (tk_0b8a32d2). The same reading as the translator's; every hit is
    a line (tk_90c1ba5f)."""
    if not isinstance(data, dict) or not mcp_may_write(path):
        return []
    from . import mcp_args
    out: list[str] = []
    for where, keys in mcp_args.nested_by_object(data, allow_change_from=path == "/api/sudo/proposals"):
        stamped = [k for k in keys if k != "project"]
        if stamped:
            out.append(f"{mcp_args.stamped_refusal(stamped)} (inside {where})")
        if "project" in keys:
            out.append(f"put project next to the other fields, not inside {where}")
    return out


def _json_body(content_type: bytes | None) -> bool:
    """Would FastAPI read this body as JSON? Its own rule: no content type
    at all, or a subtype that is ``json`` or ends in ``+json``. The gate
    looked for the literal ``application/json`` and let the rest through."""
    if content_type is None:
        return True
    main, _, sub = content_type.decode("latin-1").split(";")[0].strip().lower().partition("/")
    return main == "application" and (sub == "json" or sub.endswith("+json"))


# ---------------------------------------------------------------------------
# The operator's cookie
# ---------------------------------------------------------------------------
#
# Slightly Parallel has no login, so a write that names no agent is the
# operator's. Before this, any program on the computer — an agent's curl
# among them — could post as the operator by leaving the agent out. Now the
# operator's pages carry a cookie the server hands to a browser page of its
# own, and a write as the operator without it is refused. A program that
# loads the page first and replays the cookie still gets through: this
# stops a plain request, not a deliberate one (the decision: option A).

OPERATOR_TOKEN_FILE = "operator.token"
OPERATOR_REFUSAL = (
    "a write as the operator comes from Slightly Parallel's own pages. Open the page "
    "again in the browser; an agent writes through the Slightly Parallel MCP tools."
)
# The browser's word that a page of this site, or the person at the address
# bar, made the request. A plain HTTP client sends no Sec-Fetch-Site.
_OWN_FETCH_SITES = ("same-origin", "none")


def load_operator_token(root: Path) -> str:
    """The token kept in the data root, made on the first start. Kept across
    restarts, so an open page's writes keep working; readable by the owner
    only. A root that cannot be written to gets one for this run."""
    import secrets
    path = Path(root) / OPERATOR_TOKEN_FILE
    try:
        tok = path.read_text(encoding="utf-8").strip()
        if len(tok) >= 32:
            return tok
    except OSError:
        pass
    tok = secrets.token_urlsafe(32)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(tok + "\n")
    except OSError as exc:
        log.warning("operator token not saved (%s): open pages need a reload after a restart", exc)
    return tok


def operator_cookie_name(app: Any) -> str:
    # By port: a sandbox on another port of 127.0.0.1 keeps its own cookie.
    return f"sp_operator_{getattr(app.state.settings, 'port', DEFAULT_PORT)}"


def operator_cookie(app: Any) -> tuple[str, str]:
    """(name, value): for an in-process client that acts as the operator's
    pages — the tests and the demo builder."""
    return operator_cookie_name(app), app.state.operator_token


def has_operator_cookie(headers: dict, app: Any) -> bool:
    import hmac
    from http.cookies import SimpleCookie
    raw = headers.get(b"cookie", b"").decode("latin-1")
    if not raw:
        return False
    jar = SimpleCookie()
    try:
        jar.load(raw)
    except Exception:  # noqa: BLE001 — a cookie header we cannot read holds no token
        return False
    got = jar.get(operator_cookie_name(app))
    tok = getattr(app.state, "operator_token", "")
    # As bytes: compare_digest raises on a str that is not ASCII, and a
    # cookie value may be any Latin-1 text.
    return bool(got and tok) and hmac.compare_digest(got.value.encode("utf-8"), tok.encode("utf-8"))


class OperatorCookie:
    """Hand the operator's cookie to a page of Slightly Parallel's own.

    A read the browser marks as this site's (or as typed at the address
    bar) and that does not carry the cookie yet gets it on the answer.
    HttpOnly, so no script reads it; SameSite=Strict, so no other site's
    page sends it. Pure ASGI, below the Host and Origin check.
    """

    def __init__(self, app, app_ref) -> None:
        self.app = app
        self.app_ref = app_ref

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") not in ("GET", "HEAD"):
            await self.app(scope, receive, send)
            return
        headers = {k.lower(): v for k, v in scope.get("headers") or []}
        site = headers.get(b"sec-fetch-site", b"").decode("latin-1").lower()
        if site not in _OWN_FETCH_SITES or has_operator_cookie(headers, self.app_ref):
            await self.app(scope, receive, send)
            return
        cookie = (
            f"{operator_cookie_name(self.app_ref)}={self.app_ref.state.operator_token}; "
            "Path=/; HttpOnly; SameSite=Strict; Max-Age=31536000"
        ).encode("latin-1")

        async def with_cookie(message):
            if message["type"] == "http.response.start":
                message = {**message, "headers": [*message.get("headers", []), (b"set-cookie", cookie)]}
            await send(message)

        await self.app(scope, receive, with_cookie)


def _task_project(store: ViewStore, task_id: str) -> tuple[str, ...] | None:
    """The projects a task is worked in: its project first, then the codes
    of its ``projects`` (the operator's answer (a) to B3: a member of any of
    them works on it, as the boards show it there)."""
    from .entitylib import project_codes
    row = store.query_one("SELECT project, projects FROM tasks_mutual WHERE id = ?", (task_id,))
    if row is None:
        return None
    main = str(row.get("project") or "")
    return tuple(dict.fromkeys([main, *project_codes(row.get("projects"))]))


def _via_task(sql: str) -> "Any":
    """A row that belongs to a task (its note, link, evidence item): the task's project."""
    def resolve(store: ViewStore, rid: str) -> tuple[str, ...] | None:
        row = store.query_one(sql, (rid,))
        return None if row is None else _task_project(store, str(row.get("task_id") or ""))
    return resolve


def _link_projects(store: ViewStore, rid: str) -> list[tuple[str, ...]] | None:
    """A link joins two tasks: each task's projects, both checked."""
    row = store.query_one("SELECT from_id, to_id FROM task_links_mutual WHERE id = ?", (rid,))
    if row is None:
        return None
    got = [_task_project(store, str(row.get(k) or "")) for k in ("from_id", "to_id")]
    return [p for p in got if p is not None]


def _in_view(view: str) -> "Any":
    def resolve(store: ViewStore, rid: str) -> str | None:
        row = store.query_one(f"SELECT project FROM {view} WHERE id = ?", (rid,))
        return None if row is None else str(row.get("project") or "")
    return resolve


def _core_project(store: ViewStore, rid: str) -> str | None:
    from .corelib import CORES_FILE
    from .csvio import read_rows
    row = next((r for r in read_rows(store.data_root / CORES_FILE) if r.get("id") == rid), None)
    return None if row is None else str(row.get("project") or "")


def _lens_project(store: ViewStore, rid: str, base: str) -> str | None:
    from .entities import ENTITIES
    ent = next((e for e in ENTITIES.values() if e.view.removesuffix("_mutual") == base.replace("-", "_")), None)
    if ent is None or "project" not in ent.columns:
        return None
    return _in_view(ent.view)(store, rid)


#: The writes on one row by its id, and how the gate finds that row's project
#: (note nt_258a7ed7 §2: writes by id are checked against the row). Tried in
#: order; the first pattern that matches decides. A row not found passes: its
#: router answers 404 (or, for a new id, the create is checked by its body).
#: Notes' pictures, publishing cards, entry point stops and ways and the lens
#: updates check their row in their libraries too (memberships.may_write_row).
_ROW_WRITES: tuple[tuple["re.Pattern[str]", str, Any], ...] = (
    (re.compile(r"/api/tasks/notes/([^/]+)/.+"), "task",
     _via_task("SELECT task_id FROM task_notes_mutual WHERE id = ?")),
    (re.compile(r"/api/tasks/links/([^/]+)/.+"), "task", _link_projects),
    (re.compile(r"/api/tasks/evidence/([^/]+)/.+"), "task",
     _via_task("SELECT task_id FROM task_evidence_mutual WHERE id = ?")),
    (re.compile(r"/api/tasks/([^/]+)/.+"), "task", _task_project),
    (re.compile(r"/api/cores/([^/]+)/.+"), "core", _core_project),
    (re.compile(r"/api/scans/([^/]+)/update"), "scan", _in_view("scans")),
    (re.compile(r"/api/snippets/([^/]+)/update"), "snippet", _in_view("snippets_mutual")),
    (re.compile(r"/api/docs/([^/]+)/.+"), "document", _in_view("docs_mutual")),
    (re.compile(r"/api/(visions|rules|problems|entrypoints|artifacts|skills)/([^/]+)/.+"), "",
     None),
)
#: The MCP write paths that name a row by its id and are checked in their
#: libraries instead (the guard test reads both lists).
ROW_CHECKED_IN_LIBRARIES: tuple[str, ...] = (
    "/api/publishing/cards/", "/api/notes/", "/api/entrypoints/", chatstore.CHATS_API_PREFIX,
)


#: What finish-a-task writes after a #done: on a task the operator's #done
#: closed in this chat, these go through in any project (answer 2,
#: dc_f6ec18c8: an id next to #done closes a task in any project).
_DONE_FOLLOWUP = re.compile(r"/api/tasks/([^/]+)/(report|evidence|story)")


def closed_here(store: ViewStore, actor: str, path: str) -> bool:
    """Did the operator's #done in this agent's chat close the task this
    report, evidence or story is for? Only a #done that moved it (done.csv
    result «moved»): one naming a task already done or archived closed
    nothing, and gives no rights on it."""
    hit = _DONE_FOLLOWUP.fullmatch(path)
    if hit is None:
        return False
    from . import donelib
    task_id = urllib.parse.unquote(hit.group(1))
    return any(r.get("agent_id") == actor and r.get("task_id") == task_id
               and r.get("result") == "moved" for r in donelib.rows(store))


def row_of_write(store: ViewStore, path: str) -> tuple[list[tuple[str, ...]], str] | None:
    """``(groups, what)`` of the row a by-id write names: one group of
    project codes per row (a task's project and projects; a link's two
    tasks are two groups), a member of any code of a group may write on
    that row. None: no such route, or no such row."""
    for pattern, what, resolve in _ROW_WRITES:
        hit = pattern.fullmatch(path)
        if hit is None:
            continue
        if resolve is None:
            base, rid = hit.group(1), urllib.parse.unquote(hit.group(2))
            got = _lens_project(store, rid, base)
            what = {"entrypoints": "topic"}.get(base, base.rstrip("s"))
        else:
            got = resolve(store, urllib.parse.unquote(hit.group(1)))
        if got is None:
            return None
        groups = got if isinstance(got, list) else [got]
        return [g if isinstance(g, tuple) else (g,) for g in groups], what
    return None
PROJECTS_SHAPE = "projects is project codes: comma-separated text or a list of texts"


def membership_refusal(store: ViewStore, path: str, data: Any, actor: str) -> Reasons:
    """Why an agent's write may not go where it names (tk_d1d25a4d step 3,
    note nt_258a7ed7 §2): every reason, or none.

    The codes in ``project``, ``project_code`` and ``projects`` must be the
    agent's member projects (memberships.may_write); a write on a task by
    its id must be on a task of a member project (the operator's answer 1,
    dc_f59e2918). Writes on other rows by id are checked in their libraries
    (memberships.may_write_row).

    Every code and every row the agent is not a member of is named in one
    answer (tk_90c1ba5f), and no access ends it: the route's own checks are
    not run. A body of the wrong shape is the only reason; so is an agent
    Slightly Parallel has not recorded (the same line for every code)."""
    out = Reasons()
    if not isinstance(data, dict):
        return out
    codes: list[str] = []
    for field in ("project", "project_code"):
        project = data.get(field)
        if project in (None, ""):
            continue
        if not isinstance(project, str):
            return out.add(f"{field} is one project code, as text", code="shape", field=field)
        code = project.strip()
        if code not in codes:
            codes.append(code)
    raw = data.get("projects")
    if raw not in (None, ""):
        if not (isinstance(raw, str) or (isinstance(raw, list) and all(isinstance(x, str) for x in raw))):
            return out.add(PROJECTS_SHAPE, code="shape", field="projects")
        codes += [c for c in project_codes(raw) if c not in codes]

    def deny(ok: bool, line: str) -> bool:
        """Add a refusal line once; True when nothing more is to be said
        (the agent is not recorded at all)."""
        if ok:
            return False
        unindexed = line == memberships.UNINDEXED.format(agent=actor)
        if unindexed:
            out.items.clear()
        if line not in out.lines():
            out.add(line, status=403, code="unindexed" if unindexed else "not_member")
        return unindexed

    fresh_capture = (
        path in ("/api/tasks", "/api/control-center/batches")
        or bool(re.fullmatch(r"/api/tasks/[^/]+/(?:move|update|agent-move|takeover|assess|entries)", path))
        or bool(_FRESH_CAPTURE_MEMORY.fullmatch(path))
    )
    for code in codes:
        if deny(*memberships.may_write(store, actor, code, for_write=fresh_capture)):
            return out
    row = row_of_write(store, path)
    if row is not None and closed_here(store, actor, path):
        return out
    for group in (row[0] if row is not None else []):
        if deny(*memberships.may_write_row(store, actor, group[0], row[1] if row else "", also=group[1:],
                                         for_write=fresh_capture)):
            return out
    if path == "/api/control-center/batches" and isinstance(data.get("task_ids"), list):
        for tid in data["task_ids"]:
            if isinstance(tid, str) and tid.strip():
                tproj = _task_project(store, tid.strip())
                if tproj is not None and deny(
                    *memberships.may_write_row(store, actor, tproj[0], "task", also=tproj[1:], for_write=True)
                ):
                    return out
    if _LINK_CREATE.fullmatch(path) and isinstance(data.get("to"), str):
        # A link joins two tasks: the other end is checked as the delete checks both.
        other = _task_project(store, data["to"].strip())
        if other is not None:
            deny(*memberships.may_write_row(store, actor, other[0], "task", also=other[1:]))
    return out


_LINK_CREATE = re.compile(r"/api/tasks/[^/]+/link")
_FRESH_CAPTURE_MEMORY = re.compile(rf"{chatstore.CHATS_API_PREFIX}[^/]+/memory/(?:mark|observe)")
_HOOK_MEMORY_PATH = re.compile(rf"{chatstore.CHATS_API_PREFIX}([^/]+)/memory/(context|ack)")
_HOOK_TEAM_TAG_PATH = "/api/agentops/capture_tag"
_STOP_PROOF_HEADER_BYTES = msgledger.STOP_PROOF_HEADER.lower().encode("latin-1")
HOOK_MEMORY_REFUSAL = "a chat memory hook call is for its own capture hook"
HOOK_TEAM_TAG_REFUSAL = "a team tag capture call is for its own capture hook"


mcp_marked = hookshared.mcp_marked


# ---------------------------------------------------------------------------
# Programs (programs.py): a key of their own, three routes, every call logged
# ---------------------------------------------------------------------------

PROGRAM_KEY_HEADER = programs.KEY_HEADER.lower().encode("latin-1")
PROGRAM_ROUTE_REFUSAL = (
    "a program may only ask who it is (whoami), read its own mailbox (messages) and answer "
    "a message sent to it (message); {what} is none of them"
)
PROGRAM_VIA_REFUSAL = (
    "a program talks to Slightly Parallel only through its MCP translator (python -m backend.mcp), "
    "as agents do"
)


def _json_of(raw: bytes) -> Any:
    try:
        return json.loads(raw.decode("utf-8")) if raw else {}
    except (ValueError, UnicodeDecodeError):
        return {}


def _refusal_text(answer: Any) -> str:
    """The reason of a refusal answer: its ``detail``, or its numbered reasons."""
    if not isinstance(answer, dict):
        return ""
    reasons = answer.get("reasons")
    if isinstance(reasons, list) and len(reasons) > 1:
        return "; ".join(str(r.get("reason") or "") for r in reasons if isinstance(r, dict))
    return str(answer.get("detail") or "")


class ProgramGate:
    """A request that carries a program's key (``X-SP-Program-Key``) is the
    program's, and the program's rights are these: the key is one the
    operator issued and did not revoke, the request came through the MCP
    translator, and it is one of the three routes of ``programs.ROUTES``.
    Anything else is refused here, before any router. A request let in
    carries the program's id in ``request.state.sp_program``: the message
    routes and the whoami answer read it, and AgentsViaMcp holds the body's
    identity to it. Every call and every refusal is one line of
    programs/log.csv. Pure ASGI, outside AgentsViaMcp."""

    def __init__(self, app, app_ref) -> None:
        self.app = app
        self.app_ref = app_ref

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        raw = [v for k, v in scope.get("headers") or [] if k.lower() == PROGRAM_KEY_HEADER]
        if not raw:
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 4403,
                        "reason": PROGRAM_ROUTE_REFUSAL.format(what="a socket")})
            return
        root = self.app_ref.state.settings.data_root
        method, path = scope.get("method") or "", scope.get("path") or ""
        action = programs.ROUTES.get((method, path), "")
        row, why = await asyncio.to_thread(programs.identify, root, raw[0].decode("latin-1").strip())
        who = row["id"] if row is not None else ""
        if not why and len(raw) > 1:
            why = "a request carries one program key"
        if not why and not mcp_marked(scope.get("headers") or []):
            why = PROGRAM_VIA_REFUSAL
        if not why and not action:
            why = PROGRAM_ROUTE_REFUSAL.format(what=f"{method} {path}")
        if why:
            await self._log(root, program=who or "?", by="program" if who else "unknown key",
                            action=action or "other", method=method, path=path, status=403,
                            result="refused", reason=why)
            await refusal_response(why, 403)(scope, receive, send)
            return
        scope.setdefault("state", {})["sp_program"] = who
        asked: list[bytes] = []
        answered: list[bytes] = []
        status = 0

        async def tee():
            message = await receive()
            if message.get("type") == "http.request":
                asked.append(message.get("body", b""))
            return message

        zipped = False

        async def kept(message):
            nonlocal status, zipped
            if message["type"] == "http.response.start":
                status = int(message.get("status") or 0)
                zipped = any(k.lower() == b"content-encoding" and b"gzip" in v.lower()
                             for k, v in message.get("headers") or [])
            elif message["type"] == "http.response.body":
                answered.append(message.get("body", b""))
            await send(message)

        line = {"program": who, "by": "program", "action": action, "method": method, "path": path}
        try:
            await self.app(scope, tee, kept)
        except Exception:
            await self._log(root, **line, status=500, result="error", reason="the server failed on this call")
            raise
        raw_answer = b"".join(answered)
        if zipped:
            try:
                raw_answer = gzip.decompress(raw_answer)
            except (OSError, EOFError):
                raw_answer = b""
        body, answer = _json_of(b"".join(asked)), _json_of(raw_answer)
        body = body if isinstance(body, dict) else {}
        answer = answer if isinstance(answer, dict) else {}
        line.update(status=status, result="ok" if status < 400 else "refused")
        if status >= 400:
            line.update(reason=_refusal_text(answer), to=body.get("to") or "", reply_to=body.get("reply_to") or "")
        elif action == "message":
            sent = answer.get("message") if isinstance(answer.get("message"), dict) else {}
            line.update(to=sent.get("to_agent", ""), message=sent.get("id", ""), reply_to=sent.get("reply_to", ""))
        elif action == "messages":
            unread = [m.get("id", "") for m in answer.get("unread") or [] if isinstance(m, dict)]
            line.update(count=len(unread), message=" ".join(unread))
        await self._log(root, **line)

    @staticmethod
    async def _log(root: Path, **fields: Any) -> None:
        try:
            await asyncio.to_thread(programs.log, root, **fields)
        except Exception:  # noqa: BLE001 — the answer stands; the server's own log says the line is missing
            log.exception("programs/log.csv: a line was not written", extra={"line": fields})


class AgentsViaMcp:
    """Refuse an agent's write that did not come through the MCP translator.

    The decision behind it: every agent write goes through one path that
    stamps identity and checks vocabulary before a request exists, so no
    agent copies an endpoint out of the docs and finds a side door. The
    operator's pages carry a house actor and pass; a body with no identity
    is the board's own. Pure ASGI, so the body is read once and replayed.
    """

    def __init__(self, app, app_ref) -> None:
        self.app = app
        self.app_ref = app_ref

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") not in ("POST", "PUT", "PATCH", "DELETE"):
            await self.app(scope, receive, send)
            return
        path = scope.get("path") or ""
        if not path.startswith("/api/"):
            await self.app(scope, receive, send)
            return
        headers = {k.lower(): v for k, v in scope.get("headers") or []}
        via_mcp = any(headers.get(h, b"").decode("latin-1").lower() == "mcp" for h in MCP_VIA_HEADERS)
        if via_mcp and path in MCP_WITHOUT_AGENT:
            await self.app(scope, receive, send)
            return
        if via_mcp and not mcp_may_write(path) and self._enforced():
            await refusal_response(MCP_PATH_REFUSAL, 403)(scope, receive, send)
            return
        operator = has_operator_cookie(headers, self.app_ref)
        if not _json_body(headers.get(b"content-type")):
            # An upload or a form: only the operator's pages send those.
            if not operator:
                await refusal_response(OPERATOR_REFUSAL, 403)(scope, receive, send)
                return
            await self.app(scope, receive, send)
            return
        # Chunks gathered once, not concatenated per chunk (each += copied the
        # body so far), and a ceiling: no JSON write here is near it.
        chunks: list[bytes] = []
        size = 0
        more = True
        while more:
            message = await receive()
            chunk = message.get("body", b"")
            size += len(chunk)
            if size > MAX_JSON_BODY:
                detail = f"a JSON body is at most {MAX_JSON_BODY // 1_000_000} MB"
                await refusal_response(detail, 413)(scope, receive, send)
                return
            chunks.append(chunk)
            more = message.get("more_body", False)
        body = b"".join(chunks)

        async def replay():
            return {"type": "http.request", "body": body, "more_body": False}

        try:
            data = json.loads(body.decode("utf-8")) if body else {}
        except (ValueError, UnicodeDecodeError):
            data = {}
        actor = deps.identity_of(data)
        program = str((scope.get("state") or {}).get("sp_program") or "")
        if program or programs.is_program(actor):
            # A program writes as itself, with its key (ProgramGate); a body
            # that names a program without it, or anyone else with it, is refused.
            why = ("" if program and actor == program
                   else f"a program writes as itself ({program}), not as {actor or 'the operator'}" if program
                   else PROGRAM_KEY_NEEDED)
            if why:
                if not program:
                    await ProgramGate._log(self.app_ref.state.settings.data_root, program=actor,
                                           by="no key", action="other", method=scope.get("method") or "",
                                           path=path, status=403, result="refused", reason=why)
                await refusal_response(why, 403)(scope, replay, send)
                return
        if isinstance(data, dict):
            claims = {str(data.get(k) or "").strip() for k in ("actor", "agent_id")}
            agents = sorted(c for c in claims if deps.is_agent(c))
            if len(agents) > 1:
                # Two agents named as the writer: the actor used to win in
                # silence (tk_0b8a32d2). One writer, one name.
                detail = f"actor and agent_id name different agents ({', '.join(agents)}): send one of them"
                await refusal_response(detail, 422)(scope, replay, send)
                return
        m_hook = _HOOK_MEMORY_PATH.fullmatch(path)
        is_team_hook = path == _HOOK_TEAM_TAG_PATH
        if (
            not via_mcp
            and scope.get("method") == "POST"
            and (
                (m_hook is not None and (_STOP_PROOF_HEADER_BYTES in headers or (operator and m_hook.group(2) == "ack")))
                or (is_team_hook and _STOP_PROOF_HEADER_BYTES in headers)
            )
        ):
            url_agent = urllib.parse.unquote(m_hook.group(1)) if m_hook is not None else actor
            proof = headers.get(_STOP_PROOF_HEADER_BYTES, b"").decode("latin-1").strip()
            root = self.app_ref.state.settings.data_root
            owned_projs = (
                await asyncio.to_thread(msgledger.stop_proof_projects, root, url_agent, proof)
                if (proof and not program and deps.is_agent(actor) and actor == url_agent)
                else ()
            )
            if not owned_projs:
                refusal_msg = HOOK_TEAM_TAG_REFUSAL if is_team_hook else HOOK_MEMORY_REFUSAL
                await refusal_response(refusal_msg, 403)(scope, replay, send)
                return
            if isinstance(data, dict):
                proj_check = dict(data)
                for field in ("project", "project_code"):
                    raw_p = proj_check.get(field)
                    if isinstance(raw_p, str) and raw_p.strip() in owned_projs:
                        proj_check.pop(field, None)
                refused_hook = membership_refusal(self.app_ref.state.store, path, proj_check, actor)
                if refused_hook:
                    await refused_hook.as_response()(scope, replay, send)
                    return
            scope.setdefault("state", {})["sp_hook_memory_projects"] = owned_projs
            await self.app(scope, replay, send)
            return
        if via_mcp:
            # The MCP translator stamps the agent on every write. The mark
            # with no agent is a hand-made request: anyone can send the
            # header, and it is not a way to write as the operator.
            if not deps.is_agent(actor):
                await refusal_response(MCP_NEEDS_AGENT, 403)(scope, replay, send)
                return
        elif actor and deps.is_agent(actor) and self._enforced():
            # The same status every other refusal of an agent carries
            # (routers/deps.refuse_agent); this ASGI gate sends the answer directly.
            await refusal_response(MCP_REFUSAL, deps.AGENT_REFUSED)(scope, replay, send)
            return
        if not operator and (not deps.is_agent(actor) or not mcp_may_write(path)):
            # Raw HTTP mode changes how agents reach their tools. A write
            # outside the tools still requires the operator's cookie.
            await refusal_response(OPERATOR_REFUSAL, 403)(scope, replay, send)
            return
        if deps.is_agent(actor):
            # Every agent writer, through the MCP or (agents.mcp_only off)
            # over plain HTTP: the projects it names must be its own. A
            # program has no chat and no project: ProgramGate checked it.
            refused = Reasons() if program else membership_refusal(self.app_ref.state.store, path, data, actor)
            if refused:
                await refused.as_response()(scope, replay, send)
                return
            if not program and memberships.agent_view(
                self.app_ref.state.store,
                actor,
                for_write=bool(_FRESH_CAPTURE_MEMORY.fullmatch(path)),
            ) is None:
                # A writer Slightly Parallel has no chat of: the project gate
                # refused it, a write that names no project took it as it came
                # (usage prices, messages; tk_0b8a32d2).
                await refusal_response(memberships.UNINDEXED.format(agent=actor), 403)(scope, replay, send)
                return
            # Identity in the body, top level and nested, all at once.
            stray = stamped_in_body(path, data, via_mcp=via_mcp)
            why = Reasons()
            if stray:
                from . import mcp_args
                why.add(mcp_args.stamped_refusal(stray), code="stamped")
            for line in nested_in_body(path, data):
                why.add(line, code="stamped")
            if why:
                await why.as_response()(scope, replay, send)
                return
        await self.app(scope, replay, send)

    def _enforced(self) -> bool:
        try:
            root = self.app_ref.state.settings.data_root
            return bool(app_settings.load(root).get("agents.mcp_only", True))
        except Exception:  # noqa: BLE001 — a setting we cannot read is the default
            return True


class OwnPagesOnly:
    """Refuse a browser request that another site's page made.

    Slightly Parallel has no login; it is reached on this computer only. Two things a
    hostile web page could still do are closed here. A page whose own name
    is re-pointed at 127.0.0.1 (DNS rebinding) sends that name as ``Host``:
    a Host that is not this computer's is refused, for every path. A page
    that posts across origins names itself in ``Origin``: a write whose
    Origin is not one of Slightly Parallel's is refused. The hooks and the MCP
    translator send neither header and pass. Pure ASGI, so sockets are
    covered too.
    """

    _READS = ("GET", "HEAD", "OPTIONS")

    def __init__(self, app, app_ref) -> None:
        self.app = app
        self.app_ref = app_ref

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        settings = self.app_ref.state.settings
        raw_headers = scope.get("headers") or []
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in raw_headers}
        path = scope.get("path") or ""
        why = ""
        if deps.foreign_host(headers.get("host", ""), settings):
            why = "this address is not Slightly Parallel's: open it as http://127.0.0.1 or list the name in SP_CORS_ORIGINS"
        elif scope["type"] == "http" and scope.get("method") not in self._READS and deps.foreign_origin(headers, settings):
            why = "another site's page cannot change anything in Slightly Parallel"
        elif scope["type"] == "http" and (path == "/api/backup" or path.startswith("/api/backup/")):
            # Decide from headers and the in-memory cookie before the write
            # middleware can open settings or a backup dependency touches data.
            if mcp_marked(raw_headers):
                why = ("only the operator's pages can use backups"
                       if scope.get("method") in self._READS else MCP_PATH_REFUSAL)
            elif not has_operator_cookie(dict(raw_headers), self.app_ref):
                why = "only the operator's pages can use backups"
        elif scope["type"] == "websocket" and deps.foreign_origin(headers, settings):
            # A socket carries no CORS: every one is refused here, not only
            # the terminal's, which checks again after its token.
            why = "another site's page cannot open a socket to Slightly Parallel"
        if not why:
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 4403, "reason": why})
            return
        await refusal_response(why, 403)(scope, receive, send)


class _ProfiledApp(FastAPI):
    def build_middleware_stack(self):
        # Include the final 500 sent by Starlette's outer error handler.
        return request_profile.RequestProfile(super().build_middleware_stack(), owner=self)


def _register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(ValueError)
    def _bad_value(request: Request, exc: ValueError) -> JSONResponse:
        """A ``ValueError`` is the caller's mistake, not a server fault.

        Eighteen routers already catch one and answer 422 with its own
        sentence. The ones that do not — a date parser deep in a helper, a
        validator in a library — handed it to the catch-all below, and a
        malformed date came back as an opaque ``error_id`` and a 500. This
        handler is the floor under all of them: the same 422 and the same
        ``detail`` key, so nothing a library raises is ever a 500 again.
        A router that wants a different status still catches it itself.
        """
        log.info(
            "invalid value: %s %s: %s", request.method, request.url.path, exc,
            extra={"method": request.method, "path": request.url.path,
                   "status": 422, "client": request.client.host if request.client else None},
        )
        return refusal_response(str(exc) or f"invalid value in {request.method} {request.url.path}", 422)

    @app.exception_handler(msgledger.LedgerDamaged)
    @app.exception_handler(DamagedFile)
    def _damaged(request: Request, exc: DamagedFile | msgledger.LedgerDamaged) -> JSONResponse:
        log.warning("refused: %s", exc, extra={"method": request.method, "path": request.url.path, "status": 409})
        return refusal_response(str(exc), 409)

    @app.exception_handler(msgledger.LedgerReadUnavailable)
    @app.exception_handler(CsvReadUnavailable)
    def _read_unavailable(request: Request, exc: CsvReadUnavailable | msgledger.LedgerReadUnavailable) -> JSONResponse:
        log.warning("refused: %s", exc, extra={"method": request.method, "path": request.url.path, "status": 503})
        return refusal_response(str(exc), 503)

    @app.exception_handler(Refused)
    def _refused(request: Request, exc: Refused) -> JSONResponse:
        """Every reason of a refusal (refusals.py): ``detail`` as always, plus
        ``reasons``, one object each."""
        return refused_response(exc)

    @app.exception_handler(StarletteHTTPException)
    async def _http_refusal(request: Request, exc: StarletteHTTPException) -> Response:
        if (request.url.path.startswith("/api/agentops/") or request.url.path == "/api/messages" and isinstance(exc.detail, dict)) \
                and isinstance(exc.detail, (dict, str)):
            from .routers.agentops import refusal
            if (response := refusal(exc.status_code, exc.detail)) is not None:
                return response
        if 400 <= exc.status_code < 500:
            detail = exc.detail if isinstance(exc.detail, str) and exc.detail else "Request refused."
            headers = dict(exc.headers) if exc.headers is not None else None
            return refusal_response(detail, exc.status_code, headers=headers)
        return await http_exception_handler(request, exc)

    @app.exception_handler(RequestValidationError)
    def _invalid_request(_request: Request, exc: RequestValidationError) -> JSONResponse:
        reasons = Reasons()
        for error in exc.errors():
            loc = error["loc"]
            field = ".".join(map(str, loc[1:] or loc))
            reasons.add(f"{field} — {error['msg']}", code=error["type"], field=field)
        return reasons.as_response()

    # The disk or the folder refuses a write: what to do, not an error id.
    # Atomic writes leave the old file as it was.
    _DISK = {errno.ENOSPC: (507, "The disk is full: nothing was written. Free some space and try again."),
             errno.EROFS: (503, "The data folder is read-only: nothing was written. Check where it is mounted."),
             errno.EACCES: (503, "The data folder cannot be written (permission denied): nothing was written. Check its permissions."),
             errno.EPERM: (503, "The data folder cannot be written (not permitted): nothing was written. Check its permissions.")}
    if hasattr(errno, "EDQUOT"):
        _DISK[errno.EDQUOT] = (507, "The disk quota is used up: nothing was written. Free some space and try again.")

    @app.exception_handler(OSError)
    def _os_error(request: Request, exc: OSError) -> JSONResponse:
        known = _DISK.get(exc.errno or -1)
        if known is None and not isinstance(exc, PartialWrite):
            raise exc               # any other OSError is a bug: the catch-all below takes it
        status, detail = known or (500, "")
        if isinstance(exc, PartialWrite):
            detail = exc.detail
        log.warning("write refused by the system: %s %s: %s", request.method, request.url.path, exc,
                    extra={"method": request.method, "path": request.url.path, "status": status})
        return JSONResponse(status_code=status, content={"detail": detail})

    @app.exception_handler(Exception)
    def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        """Any bug becomes a traceable JSON error, never a bare 500.

        The id ties what the user sees to the full traceback in the log, so
        "the page broke" is diagnosable from either end.
        """
        error_id = uuid4().hex[:8]
        log.error(
            "unhandled error %s: %s %s",
            error_id, request.method, request.url.path,
            exc_info=exc,
            extra={"method": request.method, "path": request.url.path,
                   "status": 500, "client": request.client.host if request.client else None},
        )
        return JSONResponse(
            status_code=500,
            content={
                "detail": f"internal error — id {error_id} (see server log)",
                "error_id": error_id,
            },
        )


def _register_routers(app: FastAPI) -> None:
    # Order matters: specific routes (files/heatmap, tasks/{id}/events)
    # must register before the generic /api/<base>/{id} lens routes.
    app.include_router(core.router)
    app.include_router(doctor.router)
    app.include_router(schema_api.router)
    app.include_router(logs.router)
    app.include_router(marks.router)
    app.include_router(pins.router)
    app.include_router(messages_routes.router)
    app.include_router(programs_routes.router)
    app.include_router(done.router)
    app.include_router(sudo.router)
    app.include_router(undo.router)
    app.include_router(stats.router)
    app.include_router(analytics.router)
    app.include_router(monitor.router)
    app.include_router(settings_api.router)
    app.include_router(setup.router)
    app.include_router(scans.router)
    app.include_router(sessions_api.router)
    app.include_router(time_tracking.router)
    app.include_router(files_extra.router)
    app.include_router(architecture.router)
    app.include_router(prompts.router)
    app.include_router(promptlib.router)
    app.include_router(tasks_extra.router)
    app.include_router(task_mentions.router)
    app.include_router(task_links.router)
    app.include_router(sprints.router)
    app.include_router(sprint_deck.router)
    app.include_router(evidence.router)
    app.include_router(agents_extra.router)
    app.include_router(chat_memory.router)
    app.include_router(memberships_routes.router)
    app.include_router(boards.router)
    app.include_router(sets.router)
    app.include_router(integrate.router)
    app.include_router(prefs.router)
    app.include_router(story.router)
    app.include_router(story_release.router)
    app.include_router(calendar.router)
    app.include_router(agent_roles.router)
    from .routers.agentops import router as agentops_router
    app.include_router(agentops_router)
    app.include_router(cores.router)
    app.include_router(publish.router)
    app.include_router(usage.router)
    app.include_router(snippets_extra.router)
    app.include_router(tasks_extra.detail_router)
    app.include_router(keep.router)
    app.include_router(entrypoints.router)  # before the lens router: /api/entrypoints/desk
    app.include_router(notes.router)  # before the lens router: /api/notes/feed, /api/notes/write
    app.include_router(standups.router)  # before the lens router: /api/standups/material
    app.include_router(skills.router)
    app.include_router(artifacts.router)
    app.include_router(lenses.router)
    app.include_router(timelapse.router)
    app.include_router(tour.router)
    app.include_router(backup_router.router)
    app.include_router(mirror_router.router)

    # The terminal is always routed and answers only while it is switched on
    # (setting terminal.enabled, or SP_ENABLE_TERMINAL); the token is
    # made here and handed to Slightly Parallel's own pages (routers/terminal.py).
    terminal_router = terminal.build_router(app)
    app.include_router(terminal_router)
    # The terminal's own log (termlog.py): answers whether the terminal is on or not.
    app.include_router(termlog_routes.router)
    # The window's tab strip (termwin.py): titles, chat facts, the "+" menu's reads.
    app.include_router(termwin_routes.router)
    # Every router above but the terminal's is a module object, the same for every app:
    # from the second app of a process on, their built routes are shared.
    route_table.build_module_routes_once(app, own_routers=(terminal_router,))


@request_profile.start_job
def _recover_messages(app: FastAPI, data_root: Path) -> None:
    """What the last run left half done, before the first request."""
    from . import msgdeliver
    msgdeliver.drain_capture_spools(data_root)
    msgledger.messagedb.initialize(data_root)
    msgledger.reconcile(data_root)
    from .agentops.mode import recover
    recover(data_root, app.state.store)
    app.state.message_wal.point_at(data_root)


@asynccontextmanager
async def _running_app(
    app: FastAPI, *, watch: bool, run_monitor: bool,
    install_builtin_skills: Callable[[], None], offer_example: Callable[[], None],
) -> AsyncIterator[None]:
    # An embedded Uvicorn may configure its handlers after app import.
    logbook.protect_uvicorn_logs()
    startphases.step(ultralog.configure)
    data_root = app.state.store.data_root
    app.state.message_storage_stopped = False
    start_settings = app_settings.load(data_root)
    with app.state.data_root_swap_lock:
        app.state.retention_active = True
        logbook.configure_retention(app_settings.server_log_limit_source(app.state.store.data_root))
    ultralog.configure(bool(start_settings[ultralog.KEY]), data_root=data_root)
    from . import termlib
    startphases.hand_over()
    startphases.step(termlib.apply_scheme_at_start)
    loop = asyncio.get_running_loop()
    request_profile.install_loop_pool(loop)
    request_profile.follow_ultra_log(loop)
    # Terminals kept by tmux from before this start wear the scheme in force now.
    termlib.apply_scheme_at_start(data_root, start_settings)
    background_stop = asyncio.Event()
    walk_stop = threading.Event()
    git_warm_stop = threading.Event()
    network_stop = threading.Event()
    git_warm_done = threading.Event()
    resurface_task = None
    usage_units_task = None
    startphases.step(install_builtin_skills)
    install_builtin_skills()
    startphases.step(offer_example)
    offer_example()
    if watch:
        startphases.step(hold_data_root)
        held = hold_data_root(app.state.settings.data_root)
        if held is None:
            log.error(ROOT_TAKEN.format(root=app.state.settings.data_root))
            raise RuntimeError(ROOT_TAKEN.format(root=app.state.settings.data_root))
        app.state.root_lock = held
    try:
        if data_root.resolve() != FIXTURES.resolve():
            startphases.step(_recover_messages)
            _recover_messages(app, data_root)
    except BaseException:
        if watch:
            app.state.root_lock.close()
        raise
    if watch:
        startphases.step(_start_app_watchers)
        app.state.watchers = _start_app_watchers(
            app.state.settings.data_root,
            app.state.store,
            app.state.run_background_write,
        )
        startphases.step(_start_disk_catalogue)
        _start_disk_catalogue(app.state.store)
        startphases.step("start:loops", makes_tasks=True)
        app.state.backup_task = asyncio.create_task(_backup_loop(app))
        app.state.mirror_task = asyncio.create_task(_mirror_loop(app))
        app.state.memory_task = asyncio.create_task(_memory_loop(app))
        # Freed heap pages go back to the system once the rebuilds stop
        # (memtrim.py; Linux with glibc only).
        app.state.trim_task = asyncio.create_task(_trim_loop(app))
        app.state.walk_task = asyncio.create_task(_full_walk_loop(app, background_stop, walk_stop))
        # Messages between agents that wait for their chat's terminal
        # (msgdeliver.py): tried again every few seconds.
        app.state.message_task = asyncio.create_task(_message_loop(app))
        app.state.ping_task = asyncio.create_task(_ping_loop(app))
        app.state.archive_task = asyncio.create_task(_archive_loop(app))
        resurface_task = asyncio.create_task(_resurface_loop(app, background_stop))
        usage_units_task = asyncio.create_task(_usage_units_loop(app, background_stop))
        startphases.step("start:threads")
        # The system monitor samples the machine in the background; it
        # reads its own settings and idles while they say off.
        try:
            if not run_monitor:
                raise RuntimeError("off for this server (SP_SANDBOX)")
            from .sysmon import Monitor
            app.state.monitor = Monitor(app.state.settings.data_root)
            app.state.monitor.start()
        except Exception as exc:  # noqa: BLE001 — no psutil, no monitor; the rest runs
            log.warning("system monitor not started: %s", exc)
        # The smart timer reads the operator's idle time and pauses their
        # timers: the served app only, never a sandbox's demo data — but
        # SP_SMART_TIMER=1 runs it on a sandbox too (the terminal window's
        # end-to-end suite checks that typing there counts).
        if run_monitor or os.environ.get("SP_SMART_TIMER") == "1":
            from . import timeauto
            timeauto.of(app).start()
        if run_monitor:
            # Old Claude Code chats get their answers' ends from the
            # transcripts, once, off the request path (turntimes.py);
            # then old chats their tokens, once each (usagebackfill.py).
            threading.Thread(
                target=_backfill_from_logs,
                args=(app.state.settings.data_root,),
                kwargs={"write_gate": app.state.run_background_write, "stop": network_stop},
                name="sp-start-backfill", daemon=True,
            ).start()
            # A folder connected before the status line existed gets it
            # now, beside its hooks: Claude Code's plan limits need it.
            from .routers.setup import ensure_statuslines
            threading.Thread(target=ensure_statuslines, args=(app.state.settings.data_root,),
                             name="sp-start-statuslines", daemon=True).start()
            # The server's own network check (netcheck.py): a tab says «no
            # network» by this measure. The served app only — never a test
            # or a sandbox — and off by its setting. Reads the active root
            # from the server on every check (never a fixed startup path).
            from . import netcheck

            def _netcheck_root() -> Path | None:
                with app.state.data_root_swap_lock:
                    return None if network_stop.is_set() else app.state.store.data_root

            threading.Thread(target=netcheck.loop, args=(_netcheck_root, network_stop),
                             name="sp-netcheck", daemon=True).start()
            # Codex's plan limits, read on a schedule through codex
            # app-server (no chat, no tokens): the Usage page's Codex row.
            from . import toolwaits
            if toolwaits.enabled():
                try:
                    collector = toolwaits.Collector(app.state.settings.data_root)
                    collector.start()
                    app.state.wait_collector = collector
                except (OSError, RuntimeError) as exc:
                    log.warning("tool wait collection unavailable: %s", exc)
            from .codexlimits import Poller
            app.state.codex_poller = Poller(
                app.state.settings.data_root,
                write_gate=app.state.run_background_write,
            )
            app.state.codex_poller.start()
    app.state.tab_rhythm.start()
    if watch:
        _keep_git_history(app.state.settings.data_root)
        gitwork.begin_history_discovery(git_warm_stop)
        threading.Thread(
            target=_warm_startup, args=(app.state.store, git_warm_stop, git_warm_done, _when_quiet),
            name="sp-start-warm", daemon=True,
        ).start()
    startphases.ready()
    try:
        yield
    finally:
        # Before the lock, which somebody else can hold for long; then the lock, so that a step writing now has ended.
        walk_stop.set()
        stop_started = time.monotonic()
        with app.state.data_root_swap_lock:
            app.state.retention_active = False
            logbook.configure_retention(None, reason="server stopped")
        background_stop.set()
        git_warm_stop.set()
        network_stop.set()
        from . import netcheck
        netcheck.reset()
        if watch:
            await asyncio.to_thread(git_warm_done.wait)
        await asyncio.to_thread(app.state.tab_rhythm.stop)
        # The threads must finish writing before we release the data-root lock.
        for task in (resurface_task, usage_units_task):
            if task is not None:
                await task
        collector = getattr(app.state, "wait_collector", None)
        if collector is not None:
            collector.stop()
        for w in app.state.watchers:
            w.stop()
        mon = getattr(app.state, "monitor", None)
        if mon is not None:
            mon.stop()
        poller = getattr(app.state, "codex_poller", None)
        if poller is not None:
            poller.stop()
        timer = getattr(app.state, "timer", None)
        if timer is not None:
            timer.stop()
        await app.state.terminal_hub.finish_opened()
        app.state.close_terminals()
        held = getattr(app.state, "root_lock", None)
        _stop_disk_catalogue(app.state.store, catch_up=True)
        if held is not None:
            try:
                await asyncio.to_thread(_final_message_export, app)
            except Exception:
                log.exception("could not finish project message exports")
        # After the last writes. The walk writes nothing by now, but a build of it can read on for longer than sp.py waits.
        walk_task = getattr(app.state, "walk_task", None)
        if walk_task is not None and not walk_task.done():
            await asyncio.wait({walk_task}, timeout=max(0.1, WALK_STOP_S - (time.monotonic() - stop_started)))
            if not walk_task.done():
                log.info("the full walk goes on alone: its step under way took longer than the stop could wait")
        if held is not None:
            held.close()
            app.state.root_lock = None
        for name in ("backup_task", "mirror_task", "memory_task", "trim_task", "message_task", "ping_task", "archive_task",
                     "walk_task"):
            task = getattr(app.state, name, None)
            if task is not None:
                task.cancel()
        await asyncio.to_thread(ultralog.shutdown, max(0.1, LOG_STOP_S - (time.monotonic() - stop_started)))

def _register_middleware(app: FastAPI, settings: Settings) -> None:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.cors_origins),
        allow_credentials=False,
        allow_methods=["GET", "HEAD", "POST", "OPTIONS"],
        allow_headers=["*"],
        expose_headers=["ETag"],
    )
    app.add_middleware(AgentsViaMcp, app_ref=app)
    app.add_middleware(OperatorCookie, app_ref=app)
    # The whole-history chat view is 3.6 MB of text in one answer and the
    # sessions list 170 KB; both go down to a fifth. Small answers are left
    # as they are.
    app.add_middleware(GZipMiddleware, minimum_size=MIN_GZIP_BODY_BYTES)
    # Added last, so it is asked first.
    app.add_middleware(OwnPagesOnly, app_ref=app)
    # Before it: a program's key is checked, and every call of a program
    # logged, whoever refuses it after (programs.py).
    app.add_middleware(ProgramGate, app_ref=app)

    class PublishedViewRequests:
        def __init__(self, app):
            self.app = app

        async def __call__(self, scope, receive, send):
            if scope["type"] == "http" and scope["path"].startswith("/api/"):
                with app.state.store.read_request():
                    if scope["method"] == "GET":
                        with gitwork.history_request():
                            await self.app(scope, receive, send)
                    else:
                        await self.app(scope, receive, send)
            else:
                await self.app(scope, receive, send)

    app.add_middleware(PublishedViewRequests)

    @app.middleware("http")
    async def _access_log(request: Request, call_next):  # type: ignore[override]
        t0 = time.perf_counter()
        try:
            resp = await call_next(request)
            status = resp.status_code
        except Exception:
            log.exception(
                "request failed",
                extra={
                    "method": request.method,
                    "path": request.url.path,
                    "status": 500,
                    "client": request.client.host if request.client else None,
                },
            )
            raise
        ms = int((time.perf_counter() - t0) * 1000)
        # A slow one is named, so the health page and the file say so
        # without anyone summing the numbers.
        log.log(
            logging.WARNING if ms >= logbook.SLOW_REQUEST_MS else logging.INFO,
            "req",
            extra={
                "method": request.method,
                "path": request.url.path,
                "status": status,
                "ms": ms,
                "client": request.client.host if request.client else None,
                **({"why": "slow"} if ms >= logbook.SLOW_REQUEST_MS else {}),
            },
        )
        return resp


def _configure_root_switch(
    app: FastAPI, *, watch: bool, install_builtin_skills: Callable[[], None], offer_example: Callable[[], None],
) -> None:
    from .tasklib import migrate_legacy_board_lanes

    app.state.data_root_swap_lock = threading.Lock()
    app.state.restore_epoch = 0
    app.state.retention_active = False

    def run_background_write(
        job: Callable[[Path], Any],
        *,
        blocking: bool = True,
        expected_root: Path | None = None,
        expected_epoch: int | None = None,
    ) -> str:
        return _run_background_write(
            app, job, blocking=blocking, expected_root=expected_root, expected_epoch=expected_epoch,
        )

    run_background_write.current_epoch = lambda: getattr(app.state, "restore_epoch", 0)  # type: ignore[attr-defined]
    app.state.run_background_write = run_background_write

    def refresh_log_retention() -> None:
        """Re-read the active data root's retention source (no path argument)."""
        with app.state.data_root_swap_lock:
            if not app.state.retention_active:
                return
            logbook.refresh_retention()

    def swap_data_root(new_root: Path) -> None:
        # A pass must finish before the old data-root lock is released.
        with app.state.data_root_swap_lock:
            install_data_root(new_root)

    def install_data_root(new_root: Path) -> None:
        """Re-point the running app at another data root, no restart needed.

        Stops the old watchers, materialises a fresh ViewStore, swaps
        ``app.state``, and starts watchers on the new root. Requests only
        ever read the store/settings through ``app.state``, so the swap is
        visible immediately.
        """
        from . import netcheck
        netcheck.reset()
        previous_root = app.state.store.data_root
        logbook.configure_retention(None, reason="switching data folder")
        held = None
        if watch:
            held = hold_data_root(new_root)
            if held is None:
                if app.state.retention_active:
                    logbook.configure_retention(app_settings.server_log_limit_source(previous_root))
                raise ValueError(ROOT_TAKEN.format(root=new_root))
        try:
            backup_engine.resume_pending_restore(new_root)
            if new_root.resolve() != FIXTURES.resolve():
                from . import msgdeliver
                msgdeliver.drain_capture_spools(new_root)
                msgledger.messagedb.initialize(new_root)
                msgledger.reconcile(new_root)
        except BaseException:
            if held is not None:
                held.close()
            if app.state.retention_active:
                logbook.configure_retention(app_settings.server_log_limit_source(previous_root))
            raise
        for w in app.state.watchers:
            w.stop()
        if held is not None:
            old = getattr(app.state, "root_lock", None)
            app.state.root_lock = held
            if old is not None:
                old.close()
        new_store = _open_store(new_root)
        if new_root.resolve() != FIXTURES.resolve():
            from .agentops.mode import recover
            recover(new_root, new_store)
            try:
                migrate_legacy_board_lanes(new_store)
            except OSError as exc:
                log.warning("board lane migration skipped on swap: %s", exc)
            try:
                gitmirror.migrate_legacy_choices(new_root)
            except OSError as exc:
                log.warning("git backup choices migration skipped on swap: %s", exc)
        cfg = app_settings.load(new_root)
        ultralog.configure(bool(cfg[ultralog.KEY]), data_root=new_root)
        app.state.tab_rhythm.reset(new_store)
        _stop_disk_catalogue(app.state.store)
        if getattr(app.state, "message_wal", None) is not None:
            app.state.message_wal.point_at(None if new_root.resolve() == FIXTURES.resolve() else new_root)
        app.state.store = new_store
        app.state.restore_epoch = getattr(app.state, "restore_epoch", 0) + 1
        app.state.settings = dataclasses.replace(
            app.state.settings, data_root=new_root
        )
        netcheck.reset()
        if app.state.retention_active:
            logbook.configure_retention(app_settings.server_log_limit_source(new_root))
        app.state.watchers = (
            _start_app_watchers(
                new_root,
                new_store,
                app.state.run_background_write,
            ) if watch else []
        )
        if watch:
            _start_disk_catalogue(new_store)
        # A root switched into at runtime gets what a root started on gets,
        # in create_app's order: its example entries, then the skills
        # Slightly Parallel ships with — now, not at the next restart.
        if os.environ.get("SP_EXAMPLES", "1") != "0":
            try:
                from .examples import seed as seed_examples
                seed_examples(new_store)
            except OSError as exc:
                log.warning("examples skipped on swap: %s", exc)
        try:
            from .skilllib import seed_builtin_skills
            seed_builtin_skills(new_store)
        except (OSError, ValueError) as exc:
            log.warning("built-in skills skipped on swap: %s", exc)
        install_builtin_skills()
        offer_example()
        # The monitor keeps its record in the data root: follow it there.
        old_mon = getattr(app.state, "monitor", None)
        if old_mon is not None:
            old_mon.stop()
            from .sysmon import Monitor
            app.state.monitor = Monitor(new_root)
            app.state.monitor.start()
        # So does the smart timer: it held the old store and the old root,
        # and went on pausing and writing entries there until a restart.
        old_timer = getattr(app.state, "timer", None)
        if old_timer is not None:
            was_running = getattr(old_timer, "_thread", None) is not None
            old_timer.stop()
            from . import timeauto
            new_timer = timeauto.AutoTimer(
                app.state.store,
                write_gate=app.state.run_background_write,
            )
            app.state.timer = new_timer
            if was_running:
                new_timer.start()
        # Four module caches are keyed on the old root's facts and one
        # repo's HEAD; each has a ``forget()`` written for exactly this
        # moment (the search index held the old root's text until now).
        try:
            from . import gitwork, projectfacts, repomap, searchlib
            kept_history = gitwork._history_disk is not None
            gitwork.forget()
            if kept_history:
                _keep_git_history(new_root)
            projectfacts.forget()
            repomap.forget()
            searchlib.forget()
        except OSError as exc:  # pragma: no cover — a cache that will not clear
            log.warning("caches not cleared on swap: %s", exc)
        log.info("data root swapped to %s", new_root)

    app.state.swap_data_root = swap_data_root
    app.state.refresh_log_retention = refresh_log_retention


def create_app(
    data_root: Path | None = None, *, watch: bool = True, prompt_root: Path | None = None,
    autoinstall_skills: bool = False,
    run_monitor: bool = True,
) -> FastAPI:
    settings = Settings.from_env()
    if data_root is not None:
        settings = dataclasses.replace(settings, data_root=Path(data_root))
    root = settings.data_root
    startphases.step(backup_engine.resume_pending_restore)
    backup_engine.resume_pending_restore(root)
    # Task documents written in the old L2-with-markers shape are rewritten
    # into Description/Turn sections once, before the store reads anything.
    startphases.step(migrate_task_docs)
    try:
        migrated = migrate_task_docs(root)
        if migrated:
            log.info("task documents migrated to Description/Turn sections: %d", migrated)
    except OSError as exc:
        log.warning("task document migration skipped: %s", exc)
    # Entry points written before ways in existed: their ways read out of
    # the record once (entrypointlib.migrate), never on the shipped fixtures.
    if root.resolve() != FIXTURES.resolve():
        try:
            from .entrypointlib import migrate as migrate_entrypoints
            startphases.step(migrate_entrypoints)
            got = migrate_entrypoints(root)
            if got["migrated"]:
                log.info("entry points migrated: %d, ways in read from their records: %d",
                         len(got["migrated"]), got["ways"])
        except (OSError, RuntimeError) as exc:
            log.warning("entry point migration skipped: %s", exc)
    # Time entries written before their moments carried a UTC offset get it,
    # once (timelib.migrate_offsets, tk_3a363c87; the file is copied to the
    # backup folder first). Never on the shipped fixtures.
    if root.resolve() != FIXTURES.resolve():
        try:
            from .timelib import migrate_offsets
            startphases.step(migrate_offsets)
            got = migrate_offsets(root)
            if got["changed"]:
                log.info("time entries migrated: %d of %d rows given their UTC offset (copy before: %s)",
                         got["changed"], got["rows"], got["backup"])
        except (OSError, RuntimeError, ValueError, DamagedFile) as exc:
            log.warning("time entry migration skipped: %s", exc)
    store = _open_store(root)
    from .tasklib import migrate_legacy_board_lanes
    if root.resolve() != FIXTURES.resolve():
        startphases.step(migrate_legacy_board_lanes)
        try:
            migrate_legacy_board_lanes(store)
        except OSError as exc:
            log.warning("board lane migration skipped: %s", exc)
        startphases.step(gitmirror.migrate_legacy_choices)
        try:
            gitmirror.migrate_legacy_choices(root)
        except OSError as exc:
            log.warning("git backup choices migration skipped: %s", exc)
    # The moments #now, #done, #think and #easy became commands here, made now if
    # missing (nowlib.stamp_starts); never on the shipped fixtures.
    if root.resolve() != FIXTURES.resolve():
        from .nowlib import stamp_starts
        startphases.step(stamp_starts)
        try:
            stamp_starts(root)
        except OSError as exc:
            log.warning("command since-stamps not made at start: %s", exc)
    # Publish cards whose task the server used to guess at every read: the
    # sound guesses frozen into stored links once (publishlib.migrate).
    if root.resolve() != FIXTURES.resolve():
        try:
            from .publishlib import migrate as migrate_publish
            startphases.step(migrate_publish)
            got = migrate_publish(store)
            if got["frozen"] or got["dropped"]:
                log.info("publish cards migrated: %d task links kept, %d of another project dropped",
                         got["frozen"], got["dropped"])
        except (OSError, RuntimeError, ValueError) as exc:
            log.warning("publish migration skipped: %s", exc)
    # A new data root starts with example visions, rules and problems, once.
    if os.environ.get("SP_EXAMPLES", "1") != "0":
        try:
            from .examples import seed as seed_examples
            startphases.step(seed_examples)
            seed_examples(store)
        except OSError as exc:
            log.warning("examples skipped: %s", exc)
    # The skills Slightly Parallel ships with (templates/skills): every data root has
    # them, and a changed template is the next version on the next start.
    try:
        from .skilllib import seed_builtin_skills
        startphases.step(seed_builtin_skills)
        seed_builtin_skills(store)
    except (OSError, ValueError) as exc:
        log.warning("built-in skills skipped: %s", exc)
    startphases.step(create_app)        # the app itself: routes, middleware, the page

    def install_builtin_skills() -> None:
        """Built-in skills are on from the start: each goes into All projects
        once. Only the served app does this — it writes under the home
        folder, which a test must never reach. Not on the shipped demo data
        inside the repository: the ledger of what was installed would be
        written into the fixtures."""
        if not autoinstall_skills or app.state.store.data_root.resolve() == FIXTURES.resolve():
            return
        try:
            from .skilllib import autoinstall_builtin
            for note in autoinstall_builtin(app.state.store):
                log.info("built-in skill %s: %s %s", note["skill"], note["action"], note["why"])
        except (OSError, ValueError) as exc:
            log.warning("built-in skills not installed: %s", exc)

    def offer_example() -> None:
        """A data root made empty gets the example project (example.py);
        never the shipped fixtures inside the repository."""
        if app.state.store.data_root.resolve() == FIXTURES.resolve():
            return
        from . import example
        example.on_start(app)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        startphases.step(msgledger.messagedb.server_session)
        try:
            msgledger.messagedb.clean_registry_snapshot(app.state.store.data_root)
        except OSError:
            log.warning("Could not clean the publication registry snapshot", exc_info=True)
        with msgledger.messagedb.server_session() as session:
            app.state.message_wal = session
            try:
                async with _running_app(app, watch=watch, run_monitor=run_monitor,
                                        install_builtin_skills=install_builtin_skills, offer_example=offer_example):
                    yield
            finally:
                app.state.message_wal = None

    app = _ProfiledApp(
        title="Slightly Parallel API",
        version=__version__,
        description=(
            "Read-mostly projection of an agents filesystem. The filesystem "
            "is the source of truth; DuckDB views are a disposable cache."
        ),
        lifespan=lifespan,
    )
    from .rhythm import TabRhythm

    app.state.store = store
    app.state.tab_rhythm = TabRhythm(store)
    app.state.settings = settings
    app.state.operator_token = load_operator_token(settings.data_root)
    # The terminal's token, made once before the first request, new at every
    # start: two first asks made two before.
    terminal.token_of(app)
    app.state.monitor = None
    app.state.timer = None
    from . import timeauto
    timeauto.of(app)
    # Where the agent prompt files live (the repo); tests point it elsewhere.
    app.state.prompt_root = Path(prompt_root) if prompt_root else None
    app.state.watchers = []
    app.state.backup_task = None
    app.state.mirror_task = None

    _register_exception_handlers(app)

    _configure_root_switch(app, watch=watch, install_builtin_skills=install_builtin_skills, offer_example=offer_example)
    _register_middleware(app, settings)
    _register_routers(app)
    _mount_frontend(app)
    return app


PAGE_HEADERS = {
    "X-Frame-Options": "SAMEORIGIN",
    "Content-Security-Policy": "frame-ancestors 'self'",
    "Cache-Control": "no-cache",
}


def _served_dist() -> Path:
    """The built frontend this server serves: its checkout's frontend/dist, or
    the folder SP_FRONTEND_DIST names — an e2e run's own build, which a
    `vite build` in the checkout does not rewrite under the running suite."""
    given = (os.environ.get("SP_FRONTEND_DIST") or "").strip()
    return Path(given).expanduser().resolve() if given else _REPO_ROOT / "frontend" / "dist"


def _mount_frontend(app: FastAPI) -> None:
    """Serve the production frontend build when present (SPA fallback)."""
    frontend_dist = _served_dist()
    dev_ui = (os.environ.get("SP_UI_DEV") or "").strip().rstrip("/")
    if dev_ui:
        # The hot-reload start (sp.py with no --prod): the UI lives on the
        # Vite port, and a page asked of this port goes there, with its
        # path and query. frontend/dist here is whatever was built last.
        from fastapi.responses import RedirectResponse

        @app.get("/{full_path:path}", include_in_schema=False)
        def _to_dev_ui(full_path: str, request: Request):
            if full_path.startswith("api/"):
                raise HTTPException(status_code=404, detail=f"no API route {full_path}")
            query = f"?{request.url.query}" if request.url.query else ""
            return RedirectResponse(f"{dev_ui}/{full_path}{query}", status_code=307)

        log.info("hot-reload UI at %s: page requests are sent there", dev_ui)
        return
    if not frontend_dist.exists():
        @app.get("/", include_in_schema=False)
        def _root() -> dict[str, Any]:
            return {
                "name": "Slightly Parallel API",
                "docs": "/docs",
                "health": "/api/health",
                "note": f"frontend build not present at {frontend_dist}",
            }
        return

    index_file = frontend_dist / "index.html"
    dist_resolved = frontend_dist.resolve()

    @app.get("/{full_path:path}", include_in_schema=False)
    def _spa_fallback(full_path: str):
        if full_path.startswith("api/"):
            # A sentence, like every other 404 in the backend: the SPA
            # fallback must not answer an unknown API path with a bare
            # "Not Found" that reads like the page failed to load.
            raise HTTPException(
                status_code=404, detail=f"no API route {full_path}"
            )
        candidate = (frontend_dist / full_path).resolve()
        # Containment check — the URL path must never escape dist/.
        if (
            full_path
            and candidate.is_file()
            and dist_resolved in candidate.parents
        ):
            return FileResponse(candidate, headers=PAGE_HEADERS if candidate.suffix == ".html" else None)
        # The page itself is never drawn inside another site's frame: one
        # framed under a decoy, a click there would be the operator's own
        # (clickjacking). Slightly Parallel's own frames stay allowed.
        return FileResponse(index_file, headers=PAGE_HEADERS)

    # No /assets mount: the route above is registered first and answers
    # every path, the built assets included, so a mount after it never ran.
    log.info("serving static frontend from %s (SPA fallback active)", frontend_dist)


# ---------------------------------------------------------------------------
# Module-level app for `uvicorn backend.server:app` / `python -m backend.server`
# ---------------------------------------------------------------------------

# SP_SANDBOX=1 — a server for tests (the browser tests start this very
# app on the demo fixtures): it neither installs skills into the home folder
# nor runs the system monitor, so it leaves nothing outside its data root and
# nothing new inside it.
#
# The app is built on first use of ``backend.server.app`` (uvicorn's
# getattr), not on import: importing this module for create_app or a helper
# must not settle on the default data folder and write into it.
_app: FastAPI | None = None

# How often a thread that runs Python hands the interpreter over. A thread
# coming back from a file read or a process listing waits for its turn; at
# Python's default of 5 ms, a rebuild that stats ~29 000 files while one
# request runs Python took 46 s instead of 0.3 s, and every file-reading
# request waited the same way (measured 6 Dec, tk_dbee23ec). Set for the
# server process only, where it starts, and only where it was measured:
# Linux. macOS and Windows keep Python's default (tk_5db912fd: Windows CI
# lost its server after a data folder switch with 0.5 ms). SP_SWITCH_INTERVAL_S
# is a measuring aid, not a setting, and wins on every system.
SERVER_SWITCH_INTERVAL_S = 0.0005
PYTHON_SWITCH_INTERVAL_S = 0.005


def _server_switch_interval() -> float:
    default = SERVER_SWITCH_INTERVAL_S if sys.platform.startswith("linux") else PYTHON_SWITCH_INTERVAL_S
    try:
        wanted = float(os.environ.get("SP_SWITCH_INTERVAL_S") or default)
    except ValueError:
        wanted = default
    return wanted if 0 < wanted <= 1 else default


def __getattr__(name: str) -> Any:
    if name == "app":
        global _app
        if _app is None:
            startphases.begin()
            sys.setswitchinterval(_server_switch_interval())
            sandbox = os.environ.get("SP_SANDBOX") == "1"
            _app = create_app(autoinstall_skills=not sandbox, run_monitor=not sandbox)
        return _app
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def main() -> None:  # pragma: no cover
    startphases.begin()
    startphases.step("start:web_server")
    import uvicorn

    settings = Settings.from_env()
    refusal = lan_refusal(settings.host)
    if refusal:
        raise SystemExit(refusal)
    uvicorn.run(
        "backend.server:app",
        host=settings.host,
        port=settings.port,
        reload=settings.reload,
        log_config=None,  # keep our JSON formatter
    )


if __name__ == "__main__":  # pragma: no cover
    main()
