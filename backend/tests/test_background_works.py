"""Every background loop of the server is a unit of work, and every thread it starts has a name."""
from __future__ import annotations

import ast
import asyncio
import errno
import gc
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend import disk_catalogue, logbook, server, ultralog

SOURCE = Path(server.__file__).parent


@pytest.fixture
def rows(monkeypatch):
    kept: list[dict] = []
    monkeypatch.setattr(ultralog, "_recorder", SimpleNamespace(emit=lambda kind, **fields: kept.append({"kind": kind, **fields})))
    return kept


class Store:
    """An invented store: it says what was asked of it."""
    def __init__(self, root: Path) -> None:
        self.data_root, self.calls = root, []
        self.storage_sync = SimpleNamespace(refresh=lambda: self.calls.append("refresh"))

    def full_walk_due(self) -> bool:
        return True

    def build_state(self) -> tuple[int, bool, float]:
        return 1, False, 0.0

    def rebuild(self) -> None:
        self.calls.append("rebuild")


@pytest.fixture
def app(tmp_path):
    state = SimpleNamespace(store=Store(tmp_path), data_root_swap_lock=threading.Lock())
    held = SimpleNamespace(state=state)
    state.run_background_write = lambda job, **kw: server._run_background_write(held, job, **kw)  # type: ignore[arg-type]
    return held


def turn(monkeypatch, loop, *, sleeps: int = 1) -> None:
    """The loop itself, stopped when it sleeps after so many turns."""
    class Finished(BaseException):
        pass

    left = [sleeps]

    async def sleep(_seconds):
        left[0] -= 1
        if left[0] < 0:
            raise Finished

    names = {name: getattr(asyncio, name) for name in ("to_thread", "CancelledError", "all_tasks", "wait_for", "Event")}
    monkeypatch.setattr(server, "asyncio", SimpleNamespace(sleep=sleep, **names))
    with pytest.raises(Finished):
        asyncio.run(loop())


def loops(rows: list[dict], result: str = "ok") -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for row in rows:
        if row["kind"] == "loop":
            assert row["work"] and row["work_kind"] == "loop" and row["result"] == result, row
            found.setdefault(row["operation"], []).append(row["owner"])
    return found


def test_backup(app, rows, monkeypatch):
    monkeypatch.setattr(server.backup_engine, "strict_auto_settings", lambda _root: (True, 6))
    monkeypatch.setattr(server.backup_engine, "backup_root_for", lambda root: root)
    monkeypatch.setattr(server.backup_engine, "clean_leftovers", lambda *_args, **_kw: None)
    monkeypatch.setattr(server.backup_engine, "due_now", lambda *_args: (False, "invented", None))
    turn(monkeypatch, lambda: server._backup_loop(app))
    assert loops(rows) == {"backup": ["backend.server:_scheduled_backup"]}
    assert [row["owner"] for row in rows if row["kind"] == "work"] == ["backend.server:_clean_backup_leftovers"]


def test_mirror(app, rows, monkeypatch):
    from backend import checkup
    monkeypatch.setattr(server.app_settings, "load", lambda _root: {"mirror.enabled": True})
    monkeypatch.setattr(checkup, "_folders", lambda _store: [])
    monkeypatch.setattr(server.gitmirror, "any_on", lambda *_args: True)
    turn(monkeypatch, lambda: server._mirror_loop(app))
    assert loops(rows) == {"mirror": ["backend.gitmirror:sync_all"]}


@pytest.fixture
def memory(monkeypatch):
    done = []
    monkeypatch.setattr(logbook, "resource_sample", lambda tasks: {"asyncio_tasks": tasks, "seen": len(done)})
    monkeypatch.setattr(logbook, "record_resources", lambda history, sample: done.append(("recorded", sample["seen"], history.maxlen)))
    monkeypatch.setattr(logbook, "note_memory", lambda: done.append("noted"))
    monkeypatch.setattr(server.snapshots.Snapshots, "take", lambda *_args: None)     # test_snapshots.py
    return done


RECORD = "backend.server:_memory_loop.<locals>.record"


def said(caplog) -> list[str]:
    return [record.message for record in caplog.records if record.name == server.log.name]


def test_memory(app, rows, monkeypatch, memory):
    turn(monkeypatch, lambda: server._memory_loop(app))
    assert loops(rows) == {"memory": [RECORD] * 2}
    assert memory == [("recorded", 0, 3), "noted", ("recorded", 2, 3)]
    assert app.state.server_resources["seen"] == 2 and app.state.server_resources["asyncio_tasks"] >= 1


@pytest.mark.parametrize("name, seen", [("record_resources", 1), ("note_memory", 2)])
def test_memory_shows_the_sample_when_the_log_does_not_take_it(app, rows, monkeypatch, memory, caplog, name, seen):
    def fails(*_args):
        memory.append("failed")
        raise RuntimeError("invented")

    monkeypatch.setattr(logbook, name, fails)
    turn(monkeypatch, lambda: server._memory_loop(app))
    assert memory.count("failed") == 2, "the loop goes on"
    assert app.state.server_resources["seen"] == seen, "the last sample, not the one before"
    assert loops(rows, "error") == {"memory": [RECORD] * 2}
    assert said(caplog) == ["server resources not recorded"] * 2


def test_memory_that_fails_after_the_cancel_warns_of_nothing(app, rows, monkeypatch, memory):
    """A plain to_thread has no task of its own that could end unseen."""
    entered, over, unseen = threading.Event(), threading.Event(), []

    def fails(*_args):
        entered.set()
        assert over.wait(30)
        raise OSError("invented")

    monkeypatch.setattr(logbook, "record_resources", fails)

    async def main():
        asyncio.get_running_loop().set_exception_handler(lambda _loop, context: unseen.append(context))
        task = asyncio.create_task(server._memory_loop(app))
        assert await asyncio.to_thread(entered.wait, 30)
        task.cancel()
        await asyncio.wait({task})
        over.set()
        await asyncio.get_running_loop().shutdown_default_executor()
        del task
        gc.collect()
        await asyncio.sleep(0)

    asyncio.run(main())
    assert unseen == [] and loops(rows, "error") == {"memory": [RECORD]}


def test_trim(app, rows, monkeypatch):
    from backend import memtrim
    trimmed = []
    trimmer = memtrim.Trimmer(lambda pad: trimmed.append(pad) or 1, clock=lambda: 1e6)
    monkeypatch.setattr(memtrim.Trimmer, "for_this_system", classmethod(lambda _cls: trimmer))
    turn(monkeypatch, lambda: server._trim_loop(app))
    assert loops(rows) == {"trim": ["backend.memtrim:Trimmer.maybe_trim"]} and trimmed == [0]


@pytest.fixture
def resumed(monkeypatch, app):
    from backend import project_admin
    from backend.routers import evidence, story_release
    for module, name in ((project_admin, "resume_published_deletes"), (evidence, "resume_evidence_writes"),
                         (story_release, "resume_story_writes")):
        monkeypatch.setattr(module, name, lambda store, name=name: vars(store).setdefault("calls", []).append(name))


STEPS = ["resume_published_deletes", "refresh", "resume_evidence_writes", "resume_story_writes", "rebuild"]


WALK = "backend.server:_full_walk_loop.<locals>.walk"


def walks(rows: list[dict]) -> list[dict]:
    return [row for row in rows if row["kind"] == "loop" and row["operation"] == "full_walk"]


def walk_until(app, done) -> None:
    """The loop itself, stopped when ``done``."""
    async def main():
        stop = asyncio.Event()
        task = asyncio.create_task(server._full_walk_loop(app, stop, threading.Event()))
        for _ in range(3000):
            if done():
                break
            await asyncio.sleep(0.01)
        stop.set()
        await task

    asyncio.run(main())


@pytest.fixture
def due(app, monkeypatch, resumed):
    """How many walks are due."""
    left = [1]

    def full_walk_due():
        left[0] -= 1
        return left[0] >= 0

    monkeypatch.setattr(server, "FULL_WALK_TICK_SECONDS", 0.001)
    monkeypatch.setattr(app.state.store, "full_walk_due", full_walk_due)
    return left


def test_full_walk_is_a_work_with_a_work_for_each_step(app, rows, due):
    walk_until(app, lambda: walks(rows))
    assert app.state.store.calls == STEPS
    assert list(loops(rows)) == ["walk_published_deletes", "walk_storage_refresh", "walk_evidence_writes", "walk_story_writes",
                                 "walk_rebuild", "full_walk"]
    walk, = walks(rows)
    assert walk["owner"] == WALK and {row["parent_work"] for row in rows if row["kind"] == "loop" and row is not walk} == {walk["work"]}


def test_a_step_that_fails_ends_the_walk_and_not_the_loop(app, rows, due, caplog):
    def refresh():
        app.state.store.calls.append("refresh")
        raise RuntimeError("invented")

    due[0] = 2
    app.state.store.storage_sync.refresh = refresh
    walk_until(app, lambda: len(said(caplog)) == 2)
    assert app.state.store.calls == STEPS[:2] * 2
    assert [row["result"] for row in walks(rows)] == ["error"] * 2
    assert said(caplog) == ["full walk of the data root failed"] * 2


class Step:
    """A step of the walk that is under way until the test lets it end."""
    def __init__(self, store) -> None:
        self.entered, self.over, self.store = threading.Event(), threading.Event(), store
        store.storage_sync.refresh = self

    def __call__(self) -> None:
        self.store.calls.append("refresh")
        self.entered.set()
        assert self.over.wait(30)


def look_for(done) -> None:
    """Without giving the event loop a turn, as when it is busy: other threads go on alone."""
    for _ in range(3000):
        if done():
            return
        threading.Event().wait(0.01)


@pytest.mark.parametrize("how", ["cancelled", "stopped"])
def test_no_step_begins_after_the_stop_while_the_event_loop_is_busy(app, rows, due, how):
    step, no_more = Step(app.state.store), threading.Event()

    async def main():
        task = asyncio.create_task(server._full_walk_loop(app, asyncio.Event(), no_more))
        assert await asyncio.to_thread(step.entered.wait, 30)
        if how == "cancelled":
            task.cancel()
        else:
            no_more.set()
        step.over.set()         # at once: the task itself has not run since
        look_for(lambda: walks(rows))
        assert not task.done()
        await asyncio.wait({task})
        assert task.cancelled() is (how == "cancelled")

    asyncio.run(main())
    assert app.state.store.calls == STEPS[:2]
    assert [(row["result"], row["failed"]) for row in walks(rows)] == [("cancelled", True)]


@pytest.mark.parametrize("cancels", [1, 2])
def test_a_cancelled_loop_ends_only_after_the_step_in_its_thread(app, rows, due, cancels):
    step = Step(app.state.store)

    async def main():
        task = asyncio.create_task(server._full_walk_loop(app, asyncio.Event(), threading.Event()))
        assert await asyncio.to_thread(step.entered.wait, 30)
        for _ in range(cancels):
            task.cancel()
            for _ in range(10):         # what a cancel sets off happens in these
                await asyncio.sleep(0)
        await asyncio.sleep(0.05)
        assert not task.done() and not walks(rows)
        step.over.set()
        await asyncio.wait({task})
        assert [row["result"] for row in walks(rows)] == ["cancelled"], "written when the loop has ended"
        assert task.cancelled()

    asyncio.run(main())
    assert app.state.store.calls == STEPS[:2]


def test_a_step_that_fails_after_the_cancel_is_in_the_log(app, rows, due, caplog):
    unseen: list[dict] = []
    step = Step(app.state.store)

    def fails():
        step()
        raise OSError("invented")

    app.state.store.storage_sync.refresh = fails

    async def main():
        asyncio.get_running_loop().set_exception_handler(lambda _loop, context: unseen.append(context))
        task = asyncio.create_task(server._full_walk_loop(app, asyncio.Event(), threading.Event()))
        assert await asyncio.to_thread(step.entered.wait, 30)
        task.cancel()
        await asyncio.sleep(0)
        step.over.set()
        await asyncio.wait({task})
        assert task.cancelled()
        del task
        gc.collect()            # asyncio says then what nobody asked for
        await asyncio.sleep(0)

    asyncio.run(main())
    assert said(caplog) == ["full walk of the data root failed"] and unseen == []
    failed, = [record for record in caplog.records if record.name == server.log.name]
    assert failed.exc_info is not None and isinstance(failed.exc_info[1], OSError)
    assert [row["result"] for row in walks(rows)] == ["error"] and app.state.store.calls == STEPS[:2]


def test_a_step_that_writes_asks_again_under_the_lock(app, rows, due):
    """The flag is set under the lock: a step that asked before it and gets the lock after it writes nothing."""
    no_more, real = threading.Event(), app.state.data_root_swap_lock

    class Late:
        """The stop comes between the walk's question and its lock."""
        def acquire(self, blocking=True):
            no_more.set()
            return real.acquire(blocking=blocking)

        def release(self):
            real.release()

    app.state.data_root_swap_lock = Late()

    async def main():
        await server._full_walk_loop(app, asyncio.Event(), no_more)

    asyncio.run(main())
    assert app.state.store.calls == [] and [row["result"] for row in walks(rows)] == ["cancelled"]


class Contested:
    """The lock of the data folder. ``first`` runs between the stop's asking for it and its getting it."""
    def __init__(self, lock) -> None:
        self.lock, self.first = lock, lambda: None

    def __getattr__(self, name):
        return getattr(self.lock, name)

    def __enter__(self):
        first, self.first = self.first, lambda: None
        first()
        return self.lock.__enter__()

    def __exit__(self, *exc):
        return self.lock.__exit__(*exc)


class Served:
    """The real server, started and stopped by its own code, on an invented folder. ``order``: how the parts of the stop came."""
    def __init__(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("SP_LOG_DIR", str(tmp_path / "logs"))
        self.root, self.logs, self.order = tmp_path / "served", tmp_path / "logs" / "ultralog", []
        self.root.mkdir()
        server.app_settings.save(self.root, {ultralog.KEY: True})
        self.app = server.create_app(data_root=self.root, watch=True, run_monitor=False)
        self.store = self.app.state.store
        self.store.calls = []
        self.entered, self.over, self.walk_ended = threading.Event(), threading.Event(), threading.Event()
        self.at_close = self.stopping = lambda: None
        self.waits: list[float] = []
        self.monkeypatch = monkeypatch
        monkeypatch.setattr(server, "FULL_WALK_TICK_SECONDS", 0.01)
        monkeypatch.setattr(self.store, "full_walk_due", lambda: not self.entered.is_set())
        for owner, name, said_as in ((server, "_stop_disk_catalogue", "catalogue"), (server, "_final_message_export", "export"),
                                     (ultralog, "shutdown", "log")):
            self.after(owner, name, lambda said_as=said_as: self.order.append(said_as))
        from backend import request_profile
        end_long, wait = request_profile._end_long, asyncio.wait

        def ended(work, result, **more):
            end_long(work, result, **more)
            if work.owner == WALK:
                self.walk_ended.set()

        monkeypatch.setattr(request_profile, "_end_long", ended)

        async def waited(tasks, *, timeout=None, **kwargs):
            if timeout is not None and self.app.state.walk_task in tasks:
                self.waits.append(timeout)
                self.order.append("walk")
                timeout = 30 if self.over.is_set() else 0.01      # by the clock of the test
            return await wait(tasks, timeout=timeout, **kwargs)

        monkeypatch.setattr(asyncio, "wait", waited)

    def after(self, owner, name, then) -> None:
        real = getattr(owner, name)

        def run(*args, **kwargs):
            try:
                return real(*args, **kwargs)
            finally:
                then()
        self.monkeypatch.setattr(owner, name, run)

    def before(self, owner, name, first) -> None:
        real = getattr(owner, name)
        self.monkeypatch.setattr(owner, name, lambda *args, **kwargs: (first(), real(*args, **kwargs))[1])

    def close(self) -> None:
        """In the place of the open lock file of the folder."""
        self.held.close()
        self.order.append("folder")
        self.at_close()

    def hold_the_refresh(self) -> None:
        self.monkeypatch.setattr(self.store, "storage_sync", SimpleNamespace())
        step = Step(self.store)
        self.entered, self.over = step.entered, step.over

    def no_step_after_the_refresh(self) -> None:
        # The first step may have been skipped: its lock can be somebody else's at a start.
        assert self.store.calls in (STEPS[:2], STEPS[1:2]), self.store.calls
        assert not self.turns("walk_rebuild"), "a build of somebody else is not the walk's"
        walk = self.last("full_walk")
        assert (walk["result"], walk["partial"]) == ("cancelled", False)

    def hold_a_build(self) -> None:
        """The build of the walk stays under way until ``over``; other builds do not."""
        from backend import request_profile
        real = self.store._build_views

        def build(con):
            work = request_profile.counts.get()
            while work is not None and not work.owner.endswith("ViewStore.rebuild"):
                work = work.parent      # the build is a work of its own, inside the walk's
            if work is not None and not self.entered.is_set():
                self.entered.set()
                assert self.over.wait(30)
            return real(con)
        self.monkeypatch.setattr(self.store, "_build_views", build)

    def run(self) -> None:
        async def main():
            async with self.app.router.lifespan_context(self.app):
                self.held, self.app.state.root_lock = self.app.state.root_lock, self
                assert await asyncio.to_thread(self.entered.wait, 30)
                self.stopping()
        asyncio.run(main())             # waits for the walk's thread, as the end of the program does

    def turns(self, operation: str) -> list[dict]:
        return [row for row in ultralog.read(self.logs) if row["kind"] == "loop" and row["operation"] == operation]

    def last(self, operation: str) -> dict:
        return self.turns(operation)[-1]


def test_the_stop_with_a_step_that_ends_while_the_event_loop_is_busy(tmp_path, monkeypatch, resumed):
    served = Served(tmp_path, monkeypatch)
    served.hold_the_refresh()

    def busy():
        served.over.set()
        assert served.walk_ended.wait(30)

    served.before(server, "_stop_disk_catalogue", busy)
    served.run()
    assert [part for part in served.order if part != "walk"] == ["catalogue", "export", "folder", "log"]
    served.no_step_after_the_refresh()


@pytest.mark.parametrize("lock", ["held by another writer", "free, and the walk's step is quicker"])
def test_no_step_begins_while_the_stop_waits_for_the_folder_s_lock(tmp_path, monkeypatch, resumed, lock):
    """The stop has begun when it asks for the lock. Until it has it, the walk is told already."""
    served = Served(tmp_path, monkeypatch)
    served.hold_the_refresh()

    def stopping():
        contested = Contested(served.app.state.data_root_swap_lock)
        if lock == "held by another writer":
            assert contested.lock.acquire(timeout=30)

        def first():
            served.over.set()
            assert served.walk_ended.wait(30)
            if lock == "held by another writer":
                contested.lock.release()

        contested.first = first
        served.app.state.data_root_swap_lock = contested

    served.stopping = stopping
    served.run()
    served.no_step_after_the_refresh()


def test_the_stop_in_the_middle_of_a_build_longer_than_it_can_wait(tmp_path, monkeypatch, resumed):
    """The stop goes on in its order; the build that goes on alone is named by its last record and changes nothing in the folder."""
    monkeypatch.setattr(disk_catalogue, "STOP_BUILD_S", 0.05)
    served, before = Served(tmp_path, monkeypatch), {}
    served.hold_a_build()

    def files() -> dict:
        # Not the message database's -wal and -shm: its session is closed after the whole stop, walk or no walk.
        return {path.relative_to(served.root).as_posix(): (path.stat().st_size, path.stat().st_mtime_ns)
                for path in sorted(served.root.rglob("*")) if path.is_file() and not path.name.startswith("sp.sqlite-")}

    def let_go():
        before.update(files())
        served.store.calls.append("folder let go")

    served.at_close = let_go
    served.after(ultralog, "shutdown", served.over.set)
    served.run()
    for thread in list(disk_catalogue._WARMING):        # the stop's own build, begun before the folder was let go
        thread.join(30)
    assert served.order == ["catalogue", "export", "walk", "folder", "log"]
    assert served.store.calls[-1] == "folder let go", "no step after it"
    assert before and files() == before, {name for name in before.keys() | files().keys() if before.get(name) != files().get(name)}
    walk, build = served.last("full_walk"), served.last("walk_rebuild")
    assert walk["partial"] is build["partial"] is True and build["parent_work"] == walk["work"]
    assert build["owner"].endswith(":ViewStore.rebuild") and build["ms"] > 0


@pytest.mark.parametrize("past, left, for_the_log", [(1.0, 6.5, 8.0), (6.5, 1.0, 2.5), (9.0, 0.1, 0.1)])
def test_the_stop_waits_for_what_is_left_of_one_limit(tmp_path, monkeypatch, resumed, past, left, for_the_log):
    """The catalogue's own waiting for the same build counts in it, and in the time of the ultra-log."""
    monkeypatch.setattr(disk_catalogue, "STOP_BUILD_S", 0.05)
    served, now = Served(tmp_path, monkeypatch), [1000.0]
    served.hold_a_build()

    def passes():
        now[0] += past

    served.stopping = lambda: monkeypatch.setattr(server, "time", SimpleNamespace(**{**vars(server.time), "monotonic": lambda: now[0]}))
    served.after(server, "_stop_disk_catalogue", passes)
    served.at_close = served.over.set
    shutdown, log = ultralog.shutdown, []       # which divides it between the CPU profile and the writer
    monkeypatch.setattr(ultralog, "shutdown", lambda timeout_s: (log.append(timeout_s), shutdown())[1])
    served.run()
    assert served.waits == [pytest.approx(left)]
    assert log == [pytest.approx(for_the_log)]


def test_a_build_that_ends_in_time_has_its_record_before_the_log_ends(tmp_path, monkeypatch, resumed):
    monkeypatch.setattr(disk_catalogue, "STOP_BUILD_S", 0.05)
    served = Served(tmp_path, monkeypatch)
    served.hold_a_build()
    served.after(server, "_final_message_export", served.over.set)
    served.run()
    assert [part for part in served.order if part != "walk"] == ["catalogue", "export", "folder", "log"]
    assert (served.last("walk_rebuild")["partial"], served.last("walk_rebuild")["result"]) == (False, "ok")
    assert (served.last("full_walk")["partial"], served.last("full_walk")["result"]) == (False, "ok"), "it was the last step"


def test_the_stop_begins_after_a_write_of_the_walk_under_way(tmp_path, monkeypatch, resumed):
    """A step that writes holds the lock the stop takes first, and the stop sets the walk's flag before it lets the lock go."""
    from backend.routers import evidence, story_release
    served = Served(tmp_path, monkeypatch)

    def writes(_store):
        served.entered.set()
        assert served.over.wait(30)
        served.order.append("written")

    def let_it_end():
        assert served.app.state.data_root_swap_lock.locked()
        threading.Timer(0.2, served.over.set).start()

    monkeypatch.setattr(evidence, "resume_evidence_writes", writes)
    monkeypatch.setattr(story_release, "resume_story_writes", lambda _store: served.order.append("written"))
    served.stopping = let_it_end
    configure = server.logbook.configure_retention

    def first_of_the_stop(limits, **kwargs):
        if limits is None:
            served.order.append("stop begins")
            flagged.append(flags[0].is_set() and served.app.state.data_root_swap_lock.locked())
        return configure(limits, **kwargs)

    walk_loop, flags, flagged = server._full_walk_loop, [], []
    monkeypatch.setattr(server, "_full_walk_loop", lambda app, stop, no_more: (flags.append(no_more), walk_loop(app, stop, no_more))[1])

    monkeypatch.setattr(server.logbook, "configure_retention", first_of_the_stop)
    served.run()
    began = served.order.index("stop begins")
    assert "written" in served.order[:began] and "written" not in served.order[began:], served.order
    assert flagged == [True]


def test_an_open_loop_is_written_when_the_log_ends(tmp_path, monkeypatch):
    entered, over = threading.Event(), threading.Event()

    @ultralog.measured("loop", "invented")
    def turn_of_it():
        entered.set()
        assert over.wait(30)

    monkeypatch.setattr(ultralog, "_recorder", ultralog.Recorder(tmp_path))
    thread = threading.Thread(target=turn_of_it)
    thread.start()
    assert entered.wait(30)
    ultralog.shutdown()
    over.set()
    thread.join(30)
    row, = [row for row in ultralog.read(tmp_path) if row["kind"] == "loop"]
    assert (row["operation"], row["partial"], row["slice"]) == ("invented", True, 0)


def test_archive(app, rows, monkeypatch):
    from backend import msgarchive, trash_retention, typing_retention, usage_retention, writekeys
    from backend.agentops import mode, runtime
    done = []

    def stand_in(module, name):
        def job(*_args, **_kw):
            done.append(name)
        job.__module__, job.__qualname__ = module.__name__, name
        monkeypatch.setattr(module, name, job)

    for module, name in ((msgarchive, "export_completed"), (msgarchive, "prune_database"), (msgarchive, "move"),
                         (typing_retention, "maintain"), (trash_retention, "maintain"), (writekeys, "maintain"),
                         (runtime, "maintain"), (usage_retention, "maintain"), (mode, "recover")):
        stand_in(module, name)
    monkeypatch.setattr(msgarchive, "AUTOMATIC", True)
    turn(monkeypatch, lambda: server._archive_loop(app))
    assert set(loops(rows)) == {"archive"} and len(done) == 9
    assert loops(rows)["archive"] == [
        "backend.msgarchive:export_completed", "backend.msgarchive:prune_database",
        "backend.server:_archive_loop.<locals>.reconcile_launches", "backend.msgarchive:move",
        "backend.typing_retention:maintain", "backend.trash_retention:maintain", "backend.writekeys:maintain",
        "backend.agentops.runtime:maintain", "backend.usage_retention:maintain"]


def test_usage_units(app, rows, monkeypatch):
    from backend import usageanalysis, usagewarn
    written = []
    monkeypatch.setattr(usageanalysis, "compute_units", lambda _store: {"invented": 1})
    monkeypatch.setattr(usagewarn, "write_units", lambda _root, units: written.append(units))

    async def once():
        stop = asyncio.Event()
        task = asyncio.create_task(server._usage_units_loop(app, stop))
        for _ in range(3000):
            if loops(rows):
                break
            await asyncio.sleep(0.01)
        stop.set()
        await task

    asyncio.run(once())
    assert loops(rows) == {"usage_units": ["backend.server:_usage_units_loop.<locals>.run_current_store"]} and written == [{"invented": 1}]


def test_messages(app, rows, monkeypatch):
    from backend import notesubs
    from backend.agentops import delivery
    done = []
    monkeypatch.setattr(notesubs, "flush_due_root", lambda _root, deadlines: done.append("notes"))
    monkeypatch.setattr(delivery, "retry", lambda _view, write_gate: done.append("agentops"))
    turn(monkeypatch, lambda: server._message_loop(app))
    assert done == ["notes", "agentops"]
    assert loops(rows) == {
        "note_deliveries": ["backend.server:_message_loop.<locals>.deliver_notes"],
        "retry_messages": ["backend.msgdeliver:retry_waiting"],
        "agentops_deliveries": ["backend.server:_message_loop.<locals>.deliver_agentops"]}


def test_registry_scans(app, rows, monkeypatch):
    from backend.agentops import scan_tick
    monkeypatch.setattr(scan_tick, "journal", lambda path: SimpleNamespace(path=path, mark=1))
    asyncio.run(scan_tick.Schedule().run(app.state))
    assert loops(rows) == {"registry_scans": ["backend.agentops.scan_tick:Schedule.run.<locals>.run"]}


def test_the_catalogue_writer(rows, tmp_path):
    from backend import disk_catalogue
    from backend.db import ViewStore
    store = ViewStore(tmp_path / "data")
    writer = disk_catalogue.DiskCatalogue(store)
    assert writer.start()
    try:
        assert writer.write()
    finally:
        writer.stop()
    assert loops(rows) == {"catalogue_write": ["backend.disk_catalogue:DiskCatalogue._write"]}


def test_the_network_check(rows):
    from backend import netcheck
    stop = threading.Event()

    def no_root():
        stop.set()

    netcheck.loop(no_root, stop, interval_s=0)
    assert loops(rows) == {"network_check": ["backend.netcheck:step"]}


def test_the_system_monitor(rows, tmp_path, monkeypatch):
    from backend import sysmon
    real = sysmon.settings
    monkeypatch.setattr(sysmon, "settings", lambda root: {**real(root), "monitor.ping_seconds": 0, "monitor.enabled": True})
    monitor = sysmon.Monitor(tmp_path)
    monkeypatch.setattr(monitor, "interval", lambda: monitor._stop.set() or 0)
    monitor._run()
    assert loops(rows) == {"system_monitor": ["backend.sysmon:Monitor.tick"]}
    assert {row["operation"] for row in rows if row["kind"] == "process_table"} <= {"system_monitor"}


def test_the_watcher_s_work_is_a_burst_and_not_an_event(rows, tmp_path, monkeypatch):
    from backend import watcher
    timers = []

    class Timer:
        """Fires when the test says so."""
        def __init__(self, _delay, function):
            self.function, self.cancelled = function, False
            timers.append(self)

        def start(self):
            pass

        def cancel(self):
            self.cancelled = True

    monkeypatch.setattr(watcher.threading, "Timer", Timer)
    changed = []
    handler = watcher.DebouncedHandler(lambda: changed.append(1), root=tmp_path)
    for n in range(500):
        handler.on_any_event(watcher.FileModifiedEvent(str(tmp_path / f"{n}.md")))
    due = [timer for timer in timers if not timer.cancelled]
    assert len(timers) == 500 and len(due) == 1
    due[0].function()
    assert changed == [1] and loops(rows) == {"watch_changed": ["backend.watcher:DebouncedHandler._changed"]}

    def fails():
        raise RuntimeError("invented")

    handler._on_change = fails
    handler._fire()
    assert [row["result"] for row in rows if row["kind"] == "loop"] == ["ok", "error"]


def test_a_long_loop_is_written_in_slices_and_counted_once(rows, tmp_path, monkeypatch):
    import duckdb

    from backend import request_profile, ultraindex, ultraindex_schema
    monkeypatch.setattr(request_profile, "SLICE_EVERY_S", 0)
    recorder = ultralog.current_recorder()
    assert recorder is not None

    @ultralog.measured("loop", "invented")
    def turn_of_it(long: bool) -> None:
        for _ in range(2 if long else 0):       # the writer looks, and a minute has passed
            request_profile.write_slices(recorder, False)

    turn_of_it(True)
    turn_of_it(False)
    assert [(row["slice"], row["partial"], row["failed"]) for row in rows] == [(0, True, False), (1, True, False), (2, False, False), (0, False, False)]
    assert len({row["work"] for row in rows}) == 2 and not request_profile._long
    with ultralog.Recorder(tmp_path / "log") as written:
        for row in rows:
            written.emit(**row)
    index = tmp_path / "index" / "index.duckdb"
    ultraindex.update(tmp_path / "log", index)
    with duckdb.connect(str(index), read_only=True) as con:
        works = con.execute(f"SELECT owner_key, count(*), sum(ms) FROM ({ultraindex_schema.works_sql()}) GROUP BY 1").fetchall()
    assert works == [("loop:invented", 2, pytest.approx(sum(row["ms"] for row in rows)))]
    stats = ultralog.request_stats(tmp_path / "log", 0, float("inf"))
    assert stats["paths"] == [] and stats["slowest"] == []


def test_a_loop_has_no_work_while_the_log_is_off(app, monkeypatch, due):
    from backend import request_profile
    begun = []
    monkeypatch.setattr(request_profile.Counts, "begin", lambda *args, **_kw: begun.append(args))
    assert not ultralog.enabled()
    walk_until(app, lambda: app.state.store.calls == STEPS)
    assert app.state.store.calls == STEPS and begun == []


# ---------------------------------------------------------------- names of threads

def _name_of(node: ast.expr | None) -> str:
    """The beginning of a name written in the source, "" for anything else."""
    if isinstance(node, ast.JoinedStr) and node.values:
        node = node.values[0] if isinstance(node.values[0], ast.expr) else None
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else ""


def unnamed(source: str) -> list[int]:
    """Lines that start a thread without a name of ours. A Timer takes no name: it is set on the next line."""
    lines = []
    tree = ast.parse(source)
    set_after = {node.lineno - 1 for node in ast.walk(tree) if isinstance(node, ast.Assign)
                 and isinstance(node.targets[0], ast.Attribute) and node.targets[0].attr == "name"
                 and _name_of(node.value).startswith("sp-")}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        called = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
        given = {kw.arg: kw.value for kw in node.keywords}
        if called == "Timer" and node.end_lineno in set_after:
            continue
        if called in ("Thread", "Timer") and not _name_of(given.get("name")).startswith("sp-"):
            lines.append(node.lineno)
    return sorted(lines)


def test_every_thread_of_the_server_has_a_name():
    found = {path.relative_to(SOURCE).as_posix(): lines for path in sorted(SOURCE.rglob("*.py"))
             if (lines := unnamed(path.read_text(encoding="utf-8")))}
    assert not found


def test_the_check_sees_a_thread_without_a_name():
    assert unnamed("import threading\nthreading.Thread(target=f).start()\nThread(target=f, name='worker')\n") == [2, 3]
    assert unnamed("t = threading.Timer(1, f)\nt.start()\n") == [1]
    assert unnamed("t = Timer(1, f)\nt.name = 'sp-x'\nThread(target=f, name=f'sp-x-{n}')\n") == []


@pytest.mark.parametrize("observes", ["as it is here", "watchdog's own classes", "polling"])
def test_the_watcher_s_threads_have_names(tmp_path, monkeypatch, observes):
    from backend import watcher as module
    polls = observes == "polling"
    if observes == "watchdog's own classes":        # as with a watchdog that ours were not checked with
        monkeypatch.setattr(module, "_ClosingInotifyObserver", None)
    if polls:       # as when the system has no more inotify watches or instances to give
        def full(_observer):
            raise OSError(errno.EMFILE, "invented")
        monkeypatch.setattr(module, "_new_observer", lambda: type("Full", (module.PollingObserver,), {"start": full})())
    before = set(threading.enumerate())
    watcher = module.Watcher(tmp_path, lambda: None)
    watcher.start()
    try:
        names = sorted(thread.name for thread in set(threading.enumerate()) - before)
        observer = watcher._observer
    finally:
        watcher.stop()
    assert isinstance(observer, module.PollingObserver) or not polls
    # An inotify observer has a reader beside the two threads of every kind.
    reads = module._InotifyObserver is not None and isinstance(observer, module._InotifyObserver)
    if reads or polls:
        assert names == ["sp-watch", "sp-watch-emit"] + ["sp-watch-read"] * reads
    else:
        assert {"sp-watch", "sp-watch-emit"} <= set(names)
