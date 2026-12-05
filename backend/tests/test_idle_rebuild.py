"""Watcher events which do not change the published data do not rebuild it."""

from pathlib import Path

import pytest
from watchdog.events import FileModifiedEvent

from backend.db import ViewStore
from backend.server import _watch_commands
from backend.watcher import DebouncedHandler


@pytest.mark.parametrize("kind", ["unrelated", "already-published"])
def test_idle_watcher_event_does_no_rebuild(tmp_path: Path, monkeypatch, kind: str) -> None:
    tasks = tmp_path / "tasks.csv"
    tasks.write_text("id,title\ntk_00000000,Before\n", encoding="utf-8")
    store = ViewStore(tmp_path)
    handler = DebouncedHandler(_watch_commands(store) or store.rebuild, root=tmp_path)
    # Run the same callback as a real watcher without sleeping for its debounce.
    monkeypatch.setattr(handler, "_schedule", handler._fire)
    before = store._published.revision
    tasks.write_text("id,title\ntk_00000000,Changed title\n", encoding="utf-8")
    handler.dispatch(FileModifiedEvent(str(tasks)))
    assert store.query_one("SELECT title FROM tasks_mutual") == {"title": "Changed title"}
    assert store._published.revision > before

    source = tmp_path / "unrelated.txt" if kind == "unrelated" else tasks
    if kind == "unrelated":
        source.write_text("this file is not consumed by a view", encoding="utf-8")
    else:
        tasks.write_text("id,title\ntk_00000000,Published synchronously\n", encoding="utf-8")
        store.rebuild_tasks()
        assert store.query_one("SELECT title FROM tasks_mutual") == {"title": "Published synchronously"}
    published = store._published
    handler.dispatch(FileModifiedEvent(str(source)))
    # Completion of the rebuild request and publication are distinct.
    # A waiting synchronous writer must still be signalled on a no-op.
    assert not store._built
    assert store._published is published


def test_stamp_only_change_publishes_without_rebuilding_aliases(tmp_path: Path, monkeypatch) -> None:
    import os

    store = ViewStore(tmp_path)
    before = store._published
    publish = store._commit_publication
    commits = []

    def record(publication, swaps, *, aliases=False):
        commits.append((swaps, aliases))
        return publish(publication, swaps, aliases=aliases)

    monkeypatch.setattr(store, "_commit_publication", record)
    direct = tmp_path / "marks.csv"
    direct.write_text("id\n", encoding="utf-8")
    os.utime(direct, (before.mtime + 1, before.mtime + 1))
    store.rebuild()
    assert commits == [({}, False)]
    assert store._published.revision == before.revision + 1
    assert store.view_mtime > before.mtime
    assert store.query_one("SELECT count(*) AS n FROM time_blocks") == {"n": 0}


def test_real_write_waiting_on_noop_is_published(tmp_path: Path, monkeypatch) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    tasks = tmp_path / "tasks.csv"
    tasks.write_text("id,title\ntk_00000000,Before\n", encoding="utf-8")
    store = ViewStore(tmp_path)
    initial = store._published
    build_views = store._build_views
    wait = store._build_cv.wait
    planned, waiting, release = Event(), Event(), Event()

    def pause_first_build(con):
        result = build_views(con)
        if not planned.is_set():
            planned.set()
            assert release.wait(5)
        return result

    def note_wait(timeout=None):
        waiting.set()
        return wait(timeout)

    monkeypatch.setattr(store, "_build_views", pause_first_build)
    monkeypatch.setattr(store._build_cv, "wait", note_wait)
    with ThreadPoolExecutor(max_workers=2) as pool:
        noop = pool.submit(store.rebuild)
        try:
            assert planned.wait(5)
            tasks.write_text("id,title\ntk_00000000,Changed while waiting\n", encoding="utf-8")
            write = pool.submit(store.rebuild)
            assert waiting.wait(5)
            assert store._published is initial
        finally:
            release.set()
        noop.result(timeout=5)
        write.result(timeout=5)
    assert store._published.revision == initial.revision + 1
    assert store.query_one("SELECT title FROM tasks_mutual") == {"title": "Changed while waiting"}
    assert ViewStore(tmp_path).query_one("SELECT title FROM tasks_mutual") == {"title": "Changed while waiting"}


def test_noop_does_not_restore_an_obsolete_source_error(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    path = tmp_path / "tasks.csv"
    path.write_bytes(b"\n")
    store = ViewStore(tmp_path)
    assert [entry["file"] for entry in store.load_errors] == [str(path)]
    staged, release = Event(), Event()
    build = store._build_views

    def pause(cursor):
        plan = build(cursor)
        assert not store._built
        staged.set()
        assert release.wait(5)
        return plan

    monkeypatch.setattr(store, "_build_views", pause)
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(store.rebuild)
        try:
            assert staged.wait(5)
            path.write_text("id,title\ntk_1,Repaired\n", encoding="utf-8")
            store.rebuild_tasks()
            assert store.load_errors == []
            repaired = store._published.revision
        finally:
            release.set()
        pending.result(timeout=5)
    assert store.query_one("SELECT title FROM tasks_mutual") == {"title": "Repaired"}
    assert (store._published.revision, store.load_errors) == (repaired, [])
