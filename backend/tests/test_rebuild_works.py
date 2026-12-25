"""A rebuild of the views as a unit of work: why it ran, who asked, and that it is counted once."""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import threading
import time
from pathlib import Path

import pytest

from backend import app_settings, request_profile, ultraindex, ultralog
from backend import ultraindex_schema as schema
from backend.db import ViewStore
from tests.conftest import make_chat
from tests.test_ultraindex import START, content, log, write
from tests.test_work_records import clock, of, request, rows  # noqa: F401 — fixtures

REASONS = {"cold", "caller_full", "unknown_change", "full_walk_due", "partial", "nothing_told", "fallback_full"}
CHAT_REASONS = {"not_built", "parse_again", "chats_changed", "setting_changed"}
CHAT = "cc-0000aaaa"
WAIT_S = 60         # what a test waits for at most before it fails
TURNS = [("2026-09-01T10:00:00", "a plain question", "an answer")]


@pytest.fixture
def store(data_root: Path) -> ViewStore:
    """A store after its first build, with two chats and nothing left to tell."""
    make_chat(data_root, "ALPHA", CHAT, TURNS)
    make_chat(data_root, "ALPHA", "cc-0000bbbb", TURNS)
    built = ViewStore(data_root)
    built._take_changes()
    return built


def builds(rows: list[dict]) -> list[dict]:  # noqa: F811
    return [row for row in of(rows, "work") if row["work_kind"] == "rebuild"]


def chat_folder(store: ViewStore) -> Path:
    return store.data_root / "projects/ALPHA/chats" / CHAT


def another_turn(store: ViewStore, number: int = 2) -> None:
    with (chat_folder(store) / "chat.md").open("a", encoding="utf-8") as chat:
        chat.write(f"\n## Turn {number} · 2026-09-01T1{number}:00:00\n**User**: more\n**Agent**: said\n")


def test_a_turn_of_one_chat_says_which_branch_took_all_the_chat_tables(store, rows):  # noqa: F811
    another_turn(store)
    store.note_chat_changed(chat_folder(store))
    store.rebuild(partial_ok=True)
    [row] = builds(rows)
    # Only the told chat was read, and still every table made from the chats was made again: their signature is one for all.
    assert (row["reason"], row["chats_count"], row["sources"]) == ("partial", 1, {"chat.md": 1})
    assert (row["chat_tables_reason"], row["tables_count"], row["chat_tables_written"]) == ("chats_changed", len(ViewStore._DERIVED_TABLES), "changed_chats")
    assert (row["owner"], row["result"], row["partial"], row["slice"]) == ("backend.db:ViewStore._build_once", "ok", False, 0)
    assert row["ms"] > 0 and row["thread_kind"] == "own" and "cause_work" not in row


def test_every_reason_is_the_branch_the_build_took(store, rows, monkeypatch):  # noqa: F811
    def said() -> str:
        return builds(rows)[-1]["reason"]

    def told_of_a_chat() -> None:
        another_turn(store)
        store.note_chat_changed(chat_folder(store))

    walks = []
    collect = store._collect_stamps
    monkeypatch.setattr(store, "_collect_stamps", lambda projects: walks.append(1) or collect(projects))
    seen = {}
    told_of_a_chat()
    store.rebuild()
    seen[said()] = len(walks)
    told_of_a_chat()
    store.note_watch_event(str(store.data_root / "projects/ALPHA"), folder="moved")
    store.rebuild(partial_ok=True)
    seen[said()] = len(walks)
    store.rebuild(partial_ok=True)
    seen[said()] = len(walks)
    told_of_a_chat()
    store._last_full_walk = time.monotonic() - 2 * store.FULL_WALK_EVERY_S
    store.rebuild(partial_ok=True)
    seen[said()] = len(walks)
    told_of_a_chat()
    store.rebuild(partial_ok=True)
    seen[said()] = len(walks)
    make_chat(store.data_root, "ALPHA", "cc-0000cccc", TURNS)       # a new chat is not in the last list
    store.note_chat_changed(store.data_root / "projects/ALPHA/chats/cc-0000cccc")
    store.rebuild(partial_ok=True)
    seen[said()] = len(walks)
    assert builds(rows)[-1]["sources"] == {"chat.md": 1, "meta.json": 1}, "found by the walk that was not enough"
    ViewStore(store.data_root)
    seen[said()] = len(walks)
    assert "sources" not in builds(rows)[-1] and builds(rows)[-1]["chat_tables_reason"] == "not_built"
    assert seen == {"caller_full": 1, "unknown_change": 2, "nothing_told": 3, "full_walk_due": 4, "partial": 4, "fallback_full": 5, "cold": 5}
    assert set(seen) == REASONS


def test_the_chat_tables_say_why_they_were_made_again_or_are_not_named(store, rows):  # noqa: F811
    store.note_watch_event(str(store.data_root / "nothing-a-build-reads.txt"))
    store.rebuild(partial_ok=True)
    tasks = store.data_root / "tasks.csv"
    tasks.write_text("id,title,project\ntk_0000000a,Invented,ALPHA\n", encoding="utf-8")
    store.note_watch_event(str(tasks))
    store.rebuild(partial_ok=True)
    app_settings.save(store.data_root, {"sessions.gap_minutes": 45})
    store.rebuild()
    store._rederive = True
    store.rebuild()
    quiet, task, setting, again = builds(rows)
    assert quiet["tables_count"] == 0 and quiet["sources"] == {} and "chat_tables_reason" not in quiet
    assert task["tables_count"] == 1 and task["sources"] == {"tasks.csv": 1} and "chat_tables_reason" not in task
    assert (setting["chat_tables_reason"], again["chat_tables_reason"]) == ("setting_changed", "parse_again")
    assert {setting["chat_tables_reason"], again["chat_tables_reason"], "not_built", "chats_changed"} == CHAT_REASONS


def test_the_two_long_steps_of_a_build_are_stages_of_it(store, rows, monkeypatch):  # noqa: F811
    """Whether a request is slow beside it or not. A build that keeps the chat tables has none."""
    monkeypatch.setattr(request_profile, "FOLD_BELOW_MS", 0)
    another_turn(store)
    store.note_chat_changed(chat_folder(store))
    store.rebuild(partial_ok=True)
    store.rebuild(partial_ok=True)
    build, kept = builds(rows)
    stages = [row for row in of(rows, "work") if row["work_kind"] == "stage"]
    assert [row["owner"] for row in stages] == list(schema.REBUILD_STAGES.values())
    assert {row["parent_work"] for row in stages} == {build["work"]} and kept["children_open_count"] == 0
    assert all(row["result"] == "ok" and row["thread_kind"] == build["thread_kind"] for row in stages)
    assert 0 < sum(row["ms"] for row in stages) <= build["ms"] + 0.01


# ---------------------------------------------------------------- who asked


def test_a_rebuild_of_the_scans_alone_names_their_file(store, rows):  # noqa: F811
    (store.data_root / "scans.csv").write_text("scan_id\n", encoding="utf-8")
    store.rebuild()
    [row] = builds(rows)
    assert (row["tables_count"], row["sources"]) == (1, {"scans.csv": 1})


@pytest.mark.parametrize("ms, fails, results", [(request_profile.FOLD_BELOW_MS - 1, False, []), (request_profile.FOLD_BELOW_MS + 1, False, ["ok"]), (0, True, ["error"])],
                         ids=["fast", "slow", "failed"])
def test_a_publication_of_the_tasks_is_a_stage_when_it_is_slow_or_fails(store, rows, clock, monkeypatch, ms, fails, results):  # noqa: F811
    def publish(*_args):
        clock.pass_ms(ms)
        if fails:
            raise OSError("invented")
        return True
    monkeypatch.setattr(store, "_publish_task_files", publish)

    @request_profile.start_job
    def writes():
        with contextlib.suppress(OSError):
            store.rebuild_tasks()
    writes()
    stages = [row for row in of(rows, "work") if row["work_kind"] == "stage"]
    assert [(row["owner"], row["result"]) for row in stages] == [("backend.db:ViewStore.rebuild_tasks", result) for result in results]
    assert not builds(rows), "it is no rebuild"


def test_the_cause_is_the_request_that_asked(store, rows):  # noqa: F811
    async def body():
        await asyncio.to_thread(store.rebuild)

    asyncio.run(request(body))
    [asked], [build] = of(rows, "request"), builds(rows)
    assert build["cause_work"] == asked["work"] == build["root_work"] and build["trace"] == asked["work"]


def test_the_cause_of_the_watcher_s_build_is_the_hook_that_told_of_the_chat(store, rows):  # noqa: F811
    async def hook():
        store.note_chat_changed(chat_folder(store))

    another_turn(store)
    asyncio.run(request(hook))
    store.rebuild(partial_ok=True)          # the watcher's own thread, in no work
    store.rebuild(partial_ok=True)
    [asked], [build, later] = of(rows, "request"), builds(rows)
    assert build["cause_work"] == asked["work"] and build["reason"] == "partial" and "parent_work" not in build
    assert "cause_work" not in later, "one hook, one rebuild"


def test_a_build_for_one_who_waited_names_the_one_who_wanted_every_file(store, rows, monkeypatch):  # noqa: F811
    """The thread that builds goes on for those who came meanwhile: the watcher, two loops that want
    every file, and the watcher again. The first that wanted every file is why it is a full one."""
    under_way, go_on = threading.Event(), threading.Event()
    build = store._walk_and_build

    def held():
        if not under_way.is_set():
            under_way.set()
            assert go_on.wait(WAIT_S)
        build()

    monkeypatch.setattr(store, "_walk_and_build", held)

    @ultralog.measured("loop", "impatient")
    def impatient() -> None:
        store.rebuild(partial_ok=True)

    @ultralog.measured("loop", "walk")
    def walk() -> None:
        store.rebuild()

    @ultralog.measured("loop", "later_walk")
    def later_walk() -> None:
        store.rebuild()

    threads = [threading.Thread(target=store.rebuild)]
    threads[0].start()
    assert under_way.wait(WAIT_S)
    for expected, waiter in ((2, impatient), (3, walk), (4, later_walk), (5, impatient)):
        threads.append(threading.Thread(target=waiter))
        threads[-1].start()
        for _ in range(100 * WAIT_S):
            if store._requested >= expected + 1:
                break
            time.sleep(0.01)
        assert store._requested == expected + 1
    go_on.set()
    for thread in threads:
        thread.join(WAIT_S)
        assert not thread.is_alive()
    first, second = builds(rows)
    loops = {row["work"]: row["operation"] for row in of(rows, "loop")}
    assert "cause_work" not in first
    assert loops[second["cause_work"]] == "walk" and second["reason"] == "caller_full"


# ---------------------------------------------------------------- what may be in a record


def test_a_record_holds_no_title_path_or_chat(store, rows):  # noqa: F811
    root = store.data_root
    for path in (root / "My private plan.json", root / "task_details/tk_0000000a.md", root / "projects/ALPHA/architecture/My private page.md"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}", encoding="utf-8")
        store.note_watch_event(str(path))
    another_turn(store)
    store.note_chat_changed(chat_folder(store))
    store.rebuild(partial_ok=True)
    store.note_watch_event(str(root / "projects/My private project"), folder="created")
    store.rebuild(partial_ok=True)
    told, unknown = builds(rows)
    assert told["sources"] == {"chat.md": 1, "other": 3} and told["reason"] == "partial" and unknown["reason"] == "unknown_change"
    text = json.dumps([told, unknown])
    for secret in ("private", "ALPHA", CHAT, "tk_", str(root), os.sep + "chats"):
        assert secret not in text, secret
    for row in (told, unknown):
        assert row["reason"] in REASONS and row.get("chat_tables_reason", "not_built") in CHAT_REASONS
        assert set(row["sources"]) <= schema.KNOWN_FILES | {"other"}


def test_a_failed_rebuild_says_so_and_keeps_the_views(store, rows, monkeypatch):  # noqa: F811
    before = store.query("SELECT count(*) AS n FROM sessions")
    monkeypatch.setattr(store, "_discover_projects", lambda: 1 / 0)
    store.rebuild()
    [row] = builds(rows)
    assert row["result"] == "error" and "tables_count" not in row and store._build_work is None
    assert store.query("SELECT count(*) AS n FROM sessions") == before


def test_nothing_of_it_runs_while_the_ultra_log_is_off(store, monkeypatch):
    calls = []
    for owner, name in ((request_profile, "Counts"), (request_profile, "current_work"), (request_profile, "asked_by"),
                        (ViewStore, "_build_recorded"), (ViewStore, "_known_sources"), (ViewStore, "_why_chat_tables")):
        monkeypatch.setattr(owner, name, lambda *_a, _name=name, **_k: calls.append(_name))
    assert not ultralog.enabled()
    another_turn(store)
    store.note_chat_changed(chat_folder(store))
    store.rebuild(partial_ok=True)
    store.rebuild()
    assert calls == [] and store._asker is None and store._told_by == "" and not store._build_sources
    assert store.query(f"SELECT sum(turns_n) AS n FROM sessions WHERE agent_id='{CHAT}'")[0]["n"] == 2


# ---------------------------------------------------------------- one rebuild is counted once


def rebuild_record(at: float, name: str, ms: float = 900, **more) -> dict:
    return {"kind": "work", "schema": 1, "ts": at, "work": name * 32, "work_kind": "rebuild", "owner": "backend.db:ViewStore._build_once", "ms": ms, "cpu_ms": 700,
            "result": "ok", "partial": False, "slice": 0, "reason": "partial", "chats_count": 1, "sources": {"chat.md": 1, "other": 2}, "tables_count": 11,
            "chat_tables_reason": "chats_changed", "chat_tables_written": "changed_chats", **more}


def line(at: float) -> dict:
    return log(at, "views rebuilt: projects=2 tables=11 view_mtime=1.000", "sp.db")


COUNT = f"SELECT count(*), count(ms) FROM work_events WHERE owner_key='{schema.REBUILD_KEY}'"


def test_a_rebuild_with_a_record_and_a_line_is_one_in_the_index(tmp_path):
    root, path = tmp_path / "ultralog", tmp_path / "analytics/index.duckdb"
    write(root, 1, 11, [line(START)])                               # the old server: only the line
    write(root, 2, 12, [line(START + 99.95), rebuild_record(START + 100, "a"), line(START + 200), line(START + 299.5), rebuild_record(START + 300, "b")])
    write(root, 3, 13, [line(START + 299.6)])                       # another process at the same time
    ultraindex.update(root, path)
    with ultraindex.reader(path) as db:
        assert db.execute(COUNT).fetchone() == (5, 2)
        assert db.execute(COUNT + " AND server_pid=12").fetchone() == (3, 2), "two with a record, and a line that no record covers"
        assert db.execute("SELECT DISTINCT reason, chats_count, tables_count, chat_tables_reason, chat_tables_written, map_extract(sources, 'other')[1] "
                          "FROM work_events WHERE record_kind='work'").fetchall() == [("partial", 1, 11, "chats_changed", "changed_chats", 2)]


def test_the_line_and_the_record_can_lie_in_two_segments(tmp_path):
    root = tmp_path / "ultralog"
    first = write(root, 1, 12, [line(START + 99.9), rebuild_record(START + 50, "c")])
    second = write(root, 2, 12, [rebuild_record(START + 100, "a")])
    whole, backwards, half = (tmp_path / f"{name}/index.duckdb" for name in ("whole", "backwards", "half"))
    ultraindex.update(root, whole)
    late = tmp_path / "late"
    late.mkdir()
    for path in (second, first):
        (late / path.name).write_bytes(path.read_bytes())
        ultraindex.update(late, backwards)
    assert content(whole) == content(backwards)
    with ultraindex.reader(whole) as db:
        assert db.execute(COUNT).fetchone() == (2, 2)
    # One of the two is in the index, and the other is not yet.
    for number, pair in enumerate(((first, second), (second, first))):
        folder, index = tmp_path / f"part{number}", half.with_name(f"{number}.duckdb")
        folder.mkdir()
        (folder / pair[0].name).write_bytes(pair[0].read_bytes())
        ultraindex.update(folder, index)
        (folder / pair[1].name).write_bytes(pair[1].read_bytes())
        with ultraindex.fresh(folder, index) as db:
            assert db.execute(COUNT.replace("work_events", "now_work_events")).fetchone() == (2, 2)


def test_the_slices_of_a_long_rebuild_are_one_with_one_line(tmp_path):
    root, path = tmp_path / "ultralog", tmp_path / "analytics/index.duckdb"
    slices = [rebuild_record(START + 60 * (i + 1), "a", 60_000, slice=i, partial=i < 2) for i in range(3)]
    write(root, 1, 12, [*slices[:2], line(START + 179), slices[2]])
    ultraindex.update(root, path)
    with ultraindex.reader(path) as db:
        assert db.execute(f"SELECT ms, chats_count, tables_count FROM ({schema.works_sql()})").fetchall() == [(180_000.0, 1, 11)]


def test_the_writer_and_the_index_agree_on_a_real_rebuild(store, tmp_path, monkeypatch):
    """The record as the server's own writer puts it on disk, beside its own line."""
    logs = tmp_path / "logs"
    monkeypatch.setattr("backend.logbook.log_dir", lambda: logs)
    ultralog.configure(True, data_root=store.data_root)
    try:
        another_turn(store)
        store.note_chat_changed(chat_folder(store))
        store.rebuild(partial_ok=True)
    finally:
        ultralog.configure(False)
    path = tmp_path / "analytics/index.duckdb"
    ultraindex.update(ultralog.directory(), path)
    with ultraindex.reader(path) as db:
        assert db.execute(COUNT).fetchone() == (1, 1)
        assert db.execute("SELECT count(*) FROM log_marks WHERE mark='views_rebuilt'").fetchone() == (1,)
