"""The server's own state once a minute, for the ultra-log (backend/snapshots.py)."""
from __future__ import annotations

import asyncio
import gc
import json
import sys
import threading
import time
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend import census, logbook, request_profile, server, snapshots, termlib, ultraindex, ultralog, ultramarts
from backend.db import ViewStore
from tests.conftest import make_chat
from tests.test_task_steps import CPU, burn, loop_factories, recorder
from tests.test_ultraindex import START, started, write
from tests.test_ultraindex import rows as indexed
from tests.test_ultramarts import US, ask, index, number

linux = pytest.mark.skipif(sys.platform != "linux", reason="reads /proc")
PROJECT, CHAT, TITLE, TAB = "ALPHA", "cc-0000aaaa", "an invented secret title", "t-invented"
TURNS = [("2026-09-01T10:00:00", TITLE, "an answer")]
SAMPLE = {"threads": 41, "open_files": 30}
#: What only Linux gives.
LINUX_ONLY = {"swap_bytes", "threads", "loop_cpu_ms", "loop_named_cpu_ms", "observer_cpu_ms",
              "psi_cpu_some_pct", "psi_io_some_pct", "psi_memory_some_pct"}
LEVELS = {"schema", "mono_ns", "started_ts", "version", "span_s", "rss_bytes", "vm_bytes", "allocated_blocks_count", "gc_collections_count",
          "gc_collected_count", "threads_count", "fds_count", "dropped_records_count", "projects_count", "chats_count", "chat_bytes_total",
          "chat_bytes_max", "tabs_count"}
OF_THE_MINUTE = {"loop_steps_count", "data_changes_count"}
SLACK_MS = 60          # of a thread's CPU: what a slow machine spends around the invented work


@pytest.fixture
def rows(monkeypatch):
    """The records, in memory."""
    kept: list[dict] = []
    log = recorder(kept)
    log.dropped = 0
    monkeypatch.setattr(ultralog, "_recorder", log)
    monkeypatch.setattr(request_profile, "_long", {})
    return kept


class Data:
    """An invented store of the server, as far as a snapshot asks."""
    def __init__(self, root: Path) -> None:
        self.data_root, self.published_revision = root, 7
        self.projects, self.sizes = [PROJECT], [30, 12]

    def agent_snapshot(self) -> list[dict]:
        return [{"agent_id": CHAT}, {"agent_id": "cc-0000bbbb"}]

    def chat_sizes(self) -> list[int] | None:
        return self.sizes


def taken(rows: list[dict]) -> list[dict]:
    return [row for row in rows if row["kind"] == "snapshot"]


def twice(data, rows, between=lambda: None) -> dict:
    """The second of two snapshots, taken on this thread."""
    held = snapshots.Snapshots(0)
    held.take(data, SAMPLE)
    between()
    held.take(data, SAMPLE)
    return taken(rows)[-1]


def write_tabs(root: Path, tabs: list[dict]) -> None:
    path = termlib.registry_path(root)
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"sessions": tabs}), encoding="utf-8")


def test_a_snapshot_tells_what_the_server_holds_and_what_changed_since_the_last(data_root, rows, monkeypatch):
    make_chat(data_root, PROJECT, CHAT, TURNS)
    make_chat(data_root, PROJECT, "cc-0000bbbb", TURNS * 3)
    write_tabs(data_root, [{"id": TAB, "name": TITLE}, {"id": "t-2"}])
    store = ViewStore(data_root)
    walks = []
    monkeypatch.setattr(store, "_walk_and_build", lambda: walks.append(1))
    held = snapshots.Snapshots(0)
    held.take(store, SAMPLE)
    [first] = taken(rows)
    sizes = [file.stat().st_size for file in data_root.glob("projects/*/chats/*/chat.md")]
    assert (first["chats_count"], first["chat_bytes_total"], first["chat_bytes_max"]) == (len(store.agent_snapshot()), sum(sizes), max(sizes))
    assert (first["projects_count"], first["tabs_count"]) == (len(store.projects), 2) and first["projects_count"] >= 1
    assert (first["threads_count"], first["fds_count"], first["schema"], first["span_s"]) == (41, 30, 1, 0.0)
    assert min(first["rss_bytes"], first["vm_bytes"]) > 2**20 and first["allocated_blocks_count"] > 10_000
    assert first["version"] == snapshots.code_version() and first["version"].startswith("0.")
    assert LEVELS <= first.keys() <= LEVELS | LINUX_ONLY | {"kind"}, "nothing of the minute yet"
    before = gc.get_stats()
    gc.collect()
    held.take(store, SAMPLE)
    second = taken(rows)[-1]
    assert second["gc_collections_count"][2] > before[2]["collections"] and len(second["gc_collected_count"]) == 3
    assert second["span_s"] >= 0 and second["data_changes_count"] == 0 and second.keys() >= LEVELS | OF_THE_MINUTE
    assert not walks, "nothing is walked for a snapshot"
    assert None not in second.values()


def test_a_publication_of_the_data_is_one_change(data_root, rows):
    store = ViewStore(data_root)

    def writes():
        make_chat(data_root, PROJECT, CHAT, TURNS)
        store.rebuild()
        store.rebuild()     # nothing moved: no publication

    assert twice(store, rows, writes)["data_changes_count"] == 1


def test_what_is_not_known_yet_is_left_out(tmp_path, rows):
    store = ViewStore(tmp_path, build=False)
    snapshots.Snapshots(0).take(store, None)
    [row] = taken(rows)
    assert not {"chat_bytes_total", "chat_bytes_max", "threads_count", "fds_count"} & row.keys()
    assert row["tabs_count"] == 0, "no list of tabs is a list of none"
    store.rebuild()
    snapshots.Snapshots(0).take(store, {"threads": 3, "open_files": 0})
    row = taken(rows)[-1]
    assert (row["chat_bytes_total"], row["chat_bytes_max"], row["threads_count"]) == (0, 0, 3) and "fds_count" not in row
    termlib.registry_path(tmp_path).parent.mkdir()
    termlib.registry_path(tmp_path).write_text("not a list", encoding="utf-8")
    snapshots.Snapshots(0).take(store, None)
    assert "tabs_count" not in taken(rows)[-1], "a list that cannot be read is not an empty one"


def test_another_system_leaves_its_fields_out(tmp_path, rows, monkeypatch):
    monkeypatch.setattr(snapshots, "_STATUS", None)
    monkeypatch.setattr(snapshots, "_PRESSURE", None)
    monkeypatch.setattr(snapshots, "_THREAD_CLOCKS", False)
    monkeypatch.setattr(request_profile, "thread_cpu_ms", None)
    row = twice(Data(tmp_path), rows)
    assert row.keys() == LEVELS | OF_THE_MINUTE | {"kind"}


def test_the_kernels_files_are_read_as_they_are_written(tmp_path, rows, monkeypatch):
    status, pressure = tmp_path / "status", tmp_path / "pressure"
    pressure.mkdir()
    status.write_text("Name:\tpython\nVmRSS:\t  900 kB\nVmSwap:\t    2048 kB\nThreads:\t3\n", encoding="utf-8")
    line = "some avg10=1.00 avg60={} avg300=3.00 total=4\nfull avg10=5.00 avg60=6.00 avg300=7.00 total=8\n"
    (pressure / "cpu").write_text(line.format("12.34"), encoding="utf-8")
    (pressure / "io").write_text(line.format("0.00"), encoding="utf-8")
    monkeypatch.setattr(snapshots, "_STATUS", status)
    monkeypatch.setattr(snapshots, "_PRESSURE", pressure)
    snapshots.Snapshots(0).take(Data(tmp_path), SAMPLE)
    row = taken(rows)[-1]
    assert (row["swap_bytes"], row["psi_cpu_some_pct"], row["psi_io_some_pct"]) == (2048 * 1024, 12.34, 0.0)
    assert "psi_memory_some_pct" not in row, "that file is not there"


@pytest.mark.parametrize("factory", loop_factories(), ids=lambda factory: factory.__module__.partition(".")[0])
def test_the_cpu_of_the_event_loop_and_the_part_of_it_in_works(tmp_path, rows, factory):
    spent = {}

    async def work():
        for _ in range(4):
            spent["named"] = spent.get("named", 0) + burn(20)
            await asyncio.sleep(0)

    async def main():
        loop = asyncio.get_running_loop()
        request_profile.follow_ultra_log(loop)
        held = await asyncio.create_task(made())
        await asyncio.to_thread(held.take, Data(tmp_path), SAMPLE)
        loop.call_soon(lambda: spent.update(outside=burn(50)))      # of no task, so of no work
        await asyncio.create_task(work())
        await asyncio.to_thread(held.take, Data(tmp_path), SAMPLE)

    async def made():
        return snapshots.Snapshots(0)

    with asyncio.Runner(loop_factory=factory) as runner:
        runner.run(main())
    row = taken(rows)[-1]
    assert row["loop_steps_count"] >= 5
    if snapshots._THREAD_CLOCKS and CPU:
        assert spent["named"] <= row["loop_named_cpu_ms"] + 0.01 <= spent["named"] + SLACK_MS / 2
        assert spent["named"] + spent["outside"] <= row["loop_cpu_ms"] + 0.01 <= spent["named"] + spent["outside"] + SLACK_MS
        [loop] = [thread for thread in row["threads"] if thread.get("thread_kind") == "loop"]
        assert (loop["name"], loop["cpu_ms"], loop["in_work_cpu_ms"]) == ("MainThread", row["loop_cpu_ms"], row["loop_named_cpu_ms"])


@linux
def test_a_job_that_ended_is_counted_and_one_still_going_on_so_far(tmp_path, rows):
    entered, over = threading.Barrier(2), threading.Barrier(2)
    burned = []

    def job():
        entered.wait(30)
        burned.append(burn(60))
        over.wait(30)
        entered.wait(30)

    held = snapshots.Snapshots(0)
    with request_profile.WorkPool(1, thread_name_prefix="asyncio") as pool:
        held.take(Data(tmp_path), SAMPLE)
        ended = pool.submit(burn, 40).result(30)
        future = pool.submit(job)
        entered.wait(30)
        over.wait(30)
        held.take(Data(tmp_path), SAMPLE)
        entered.wait(30)
        future.result(30)
    [thread] = [thread for thread in taken(rows)[-1]["threads"] if thread["name"] == "asyncio"]
    assert thread["thread_kind"] == "pool"
    assert ended + burned[0] <= thread["in_work_cpu_ms"] + 0.01 <= thread["cpu_ms"] + 0.02 <= ended + burned[0] + SLACK_MS


@linux
def test_a_step_still_going_on_is_counted_so_far(tmp_path, rows):
    """A step of minutes must not look like the CPU of nobody until it ends."""
    burned = []

    async def main():
        request_profile.follow_ultra_log(asyncio.get_running_loop())

        async def step():
            here = snapshots.Snapshots(0)
            here.take(Data(tmp_path), SAMPLE)
            burned.append(burn(60))
            thread = threading.Thread(target=here.take, args=(Data(tmp_path), SAMPLE))
            thread.start()
            thread.join(30)         # the step goes on
        await asyncio.create_task(step())

    asyncio.run(main())
    row = taken(rows)[-1]
    assert burned[0] <= row["loop_named_cpu_ms"] + 0.01 <= row["loop_cpu_ms"] + 0.02


@linux
def test_every_thread_has_its_own_row_and_the_log_pays_for_itself(tmp_path, rows):
    go, done, end = threading.Event(), threading.Barrier(4), threading.Event()
    burned = {}

    def busy(name: str, ms: float) -> None:
        go.wait(30)
        burned[name] = burn(ms)
        done.wait(30)
        end.wait(30)

    others = [threading.Thread(target=busy, args=(name, ms), name=name, daemon=True)
              for name, ms in (("sp-ultralog", 40), ("sp-cpuprofile", 100), ("sp-invented-7 of somebody", 80))]
    idle = threading.Thread(target=end.wait, args=(30,), name="sp-idle", daemon=True)
    gone = threading.Thread(target=burn, args=(30,), name="sp-gone", daemon=True)
    for thread in (*others, idle):
        thread.start()

    def between():
        gone.start()
        gone.join(30)
        go.set()
        done.wait(30)

    try:
        row = twice(Data(tmp_path), rows, between)
    finally:
        end.set()
    found = {thread["name"]: thread for thread in row["threads"]}
    assert "sp-idle" not in found and "sp-gone" not in found
    assert found["sp-invented"]["in_work_cpu_ms"] == 0 and "thread_kind" not in found["sp-invented"], "no work was ever in it"
    assert burned["sp-invented-7 of somebody"] <= found["sp-invented"]["cpu_ms"] + 0.01 <= burned["sp-invented-7 of somebody"] + SLACK_MS
    observers = burned["sp-ultralog"] + burned["sp-cpuprofile"]
    assert snapshots.OBSERVERS == {"sp-ultralog", "sp-cpuprofile"}
    assert observers < row["observer_cpu_ms"] <= observers + SLACK_MS, "and the snapshot's own"


@linux
def test_what_a_snapshot_and_a_census_cost_is_the_observers(tmp_path, rows, monkeypatch):
    """A census is after its snapshot's record: the next one has its cost."""
    burned = {}
    monkeypatch.setattr(census.GrowthWatch, "add", lambda _self, _at, _rss: census.Growth("ceiling", 1) if "census" not in burned else None)
    monkeypatch.setattr(census, "take", lambda *_args: burned.update(census=burn(40)))
    data = Data(tmp_path)
    monkeypatch.setattr(data, "agent_snapshot", lambda: burned.update(snapshot=burn(30)) or [])
    row = twice(data, rows)
    assert burned["census"] + burned["snapshot"] <= row["observer_cpu_ms"] + 0.01 <= burned["census"] + burned["snapshot"] + SLACK_MS


def test_a_switched_log_and_another_data_folder_begin_anew(tmp_path, rows, monkeypatch):
    first, second = Data(tmp_path), Data(tmp_path)
    second.published_revision = 1
    held = snapshots.Snapshots(0)
    held.take(first, SAMPLE)
    first.published_revision = 9
    held.take(first, SAMPLE)
    held.take(second, SAMPLE)
    assert [row.get("data_changes_count") for row in taken(rows)] == [None, 2, None]
    assert "loop_steps_count" in taken(rows)[-1]
    monkeypatch.setattr(ultralog, "_recorder", None)
    held.take(second, SAMPLE)
    log = recorder(rows)
    log.dropped = 0
    monkeypatch.setattr(ultralog, "_recorder", log)
    held.take(second, SAMPLE)
    assert len(taken(rows)) == 4 and taken(rows)[-1]["span_s"] == 0 and not OF_THE_MINUTE & taken(rows)[-1].keys()
    del first, second
    gc.collect()
    assert held._before is not None and held._before.store() is None, "a store the server let go is not kept"


def test_no_name_of_the_operators_is_in_a_record(data_root, rows, monkeypatch):
    """What there is to leak is all here: a folder, a project, a chat, a title, a tab, and types and threads named after them."""
    make_chat(data_root, "SECRETPROJ", CHAT, TURNS)
    write_tabs(data_root, [{"id": TAB, "name": TITLE, "cwd": str(data_root)}])
    monkeypatch.setattr(census.GrowthWatch, "add", lambda _self, _at, _rss: census.Growth("ceiling", 1))
    made = type(TITLE, (), {"text": TITLE})
    kept, end = [made() for _ in range(1000)], threading.Event()
    thread = threading.Thread(target=lambda: burn(5) and end.wait(30), name=f"{TITLE} {CHAT}", daemon=True)
    thread.start()
    try:
        twice(ViewStore(data_root), rows, lambda: burn(1))
    finally:
        end.set()
    kinds = {row["kind"] for row in rows}
    assert kinds >= {"snapshot", "census", "loop"} and len(kept) == 1000
    said = json.dumps([row for row in rows if row["kind"] in ("snapshot", "census", "loop")])
    for secret in (TITLE, "SECRETPROJ", CHAT, TAB, json.dumps(str(data_root))[1:-1], json.dumps(str(Path.home()))[1:-1]):
        assert secret not in said, secret
    assert None not in [value for row in rows if row["kind"] in ("snapshot", "census") for value in row.values()]


# ---------------------------------------------------------------- the loop of the server


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setattr(logbook, "record_resources", lambda _history, _sample: None)
    monkeypatch.setattr(logbook, "note_memory", lambda: None)
    monkeypatch.setattr(logbook, "RESOURCE_EVERY_S", 0.001)
    return SimpleNamespace(state=SimpleNamespace(store=Data(tmp_path)))


def until(app, done) -> None:
    """The server's own loop, cancelled when ``done``."""
    async def main():
        request_profile.follow_ultra_log(asyncio.get_running_loop())
        task = asyncio.create_task(server._memory_loop(app))
        for _ in range(3000):
            if done():
                break
            await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.wait({task})
        assert task.cancelled()

    asyncio.run(main())


def test_the_server_takes_them_and_one_that_fails_does_not_end_the_loop(app, rows, monkeypatch, caplog):
    fails = [True]
    monkeypatch.setattr(app.state.store, "agent_snapshot", lambda: 1 / 0 if fails and fails.pop() else [])
    until(app, lambda: len(taken(rows)) >= 2)
    assert taken(rows)[0]["threads_count"] >= 1 and taken(rows)[1]["span_s"] > 0
    assert [record.message for record in caplog.records if record.name == server.log.name] == ["server snapshot not recorded"]
    owners = {row["owner"] for row in rows if row["kind"] == "loop" and row["operation"] == "snapshot"}
    assert owners == {"backend.snapshots:Snapshots.take"}, "what it costs is a work of its own"


def test_while_the_ultra_log_is_off_nothing_of_it_is_made(app, monkeypatch):
    made, turns = [], []
    monkeypatch.setattr(ultralog, "_recorder", None)
    for owner, name in ((snapshots, "Snapshots"), (snapshots, "_Seen"), (census, "GrowthWatch"), (census, "take"), (gc, "get_objects")):
        monkeypatch.setattr(owner, name, lambda *_args, _name=name: made.append(_name))
    monkeypatch.setattr(logbook, "record_resources", lambda _history, _sample: turns.append(1))
    until(app, lambda: len(turns) >= 3)
    assert len(turns) >= 3 and made == []


def test_a_stop_cuts_a_census_short(app, rows, monkeypatch):
    """The loop is cancelled while its thread counts: the thread ends after the piece it is at, and writes no census."""
    counting, pieces = threading.Event(), []
    held = [[] for _ in range(1000)]
    monkeypatch.setattr(census, "PIECE", 1)
    monkeypatch.setattr(census.gc, "get_objects", lambda: list(held))
    monkeypatch.setattr(census.GrowthWatch, "add", lambda _self, _at, _rss: census.Growth("ceiling", 1))
    stopping = []

    def pause(_seconds):
        pieces.append(1)
        counting.set()
        assert stopping[0].wait(30)

    monkeypatch.setattr(census, "time", SimpleNamespace(**{**vars(time), "sleep": pause}))
    real = snapshots.Snapshots.__init__
    monkeypatch.setattr(snapshots.Snapshots, "__init__", lambda self, began: (real(self, began), stopping.append(self.stopping))[0])
    until(app, counting.is_set)
    assert len(pieces) == 1 and [row for row in rows if row["kind"] == "census"] == []
    assert [(row["operation"], row["result"]) for row in rows if row["kind"] == "loop"][-2:] == [("census", "ok"), ("snapshot", "ok")], "told of the stop"


# ---------------------------------------------------------------- read again


def test_real_records_come_through_the_index_to_the_marts(tmp_path, monkeypatch):
    """Written by the recorder itself, then two lives of them with an invented growth."""
    data = Data(tmp_path)
    grown = [census.Growth("slope", 101, 212.34, 0.91), None]
    monkeypatch.setattr(census.GrowthWatch, "add", lambda _self, _at, _rss: grown.pop())
    with ultralog.Recorder(tmp_path / "ultralog") as log, ultralog.configured(log):
        held = snapshots.Snapshots(0)
        held.take(data, SAMPLE)
        burn(2)
        held.take(data, SAMPLE)
    written = list(ultralog.read(tmp_path / "ultralog"))
    first, second = taken(written)
    path = tmp_path / "index/index.duckdb"
    ultraindex.update(tmp_path / "ultralog", path)
    columns = ["rss_bytes", "vm_bytes", "allocated_blocks_count", "gc_collections_count", "gc_collected_count", "threads_count", "fds_count",
               "loop_steps_count", "data_changes_count", "dropped_records_count", "projects_count", "chats_count", "chat_bytes_total",
               "chat_bytes_max", "tabs_count", *sorted(LINUX_ONLY - {"threads"})]
    stored = indexed(path, f"SELECT code_version, span_ms, {', '.join(columns)} FROM server_snapshots WHERE record_kind='snapshot' ORDER BY at_us")
    assert stored == [(row["version"], pytest.approx(1000 * row["span_s"]), *(row.get(name) for name in columns)) for row in (first, second)]
    assert len(indexed(path, "SELECT * FROM thread_cpu WHERE record_kind='snapshot'")) == len(second.get("threads", []))
    [counted] = [row for row in written if row["kind"] == "census"]
    assert indexed(path, "SELECT rule, rss_bytes, slope_mb_per_h, slope_r2, slope_minutes_count, listing_ms, ms, objects_count, types_cut_count FROM censuses") == [
        ("slope", second["rss_bytes"], 212.3, 0.91, 101, counted["listing_ms"], counted["ms"], counted["objects_count"], counted["types_cut_count"])]
    assert indexed(path, "SELECT type, objects_count FROM census_types ORDER BY objects_count DESC, type") == [
        (row["type"], row["objects_count"]) for row in counted["types"]]

    many = [started(START)]
    for minute in range(200):
        many.append({**second, "ts": START + 60 * minute + 1, "rss_bytes": round((1000 + 5 * minute) * 2**20), "chats_count": 100 + minute})
        many.append({"kind": "work", "ts": START + 60 * minute + 2, "work": number(minute + 1), "owner": "m:f", "ms": 900, "cpu_ms": (100 + minute) ** 2 / 100})
    with index(tmp_path / "marts", many) as db:
        assert [row["mb_per_h"] for row in ask(db, "memory_slopes")] == [300.0]
        assert [(row["rule"], row["mb_per_h"]) for row in ask(db, "census_fires")] == [("slope", 300.0)]
        [law] = ask(db, "scaling")
        assert (law["owner_key"], law["b"], law["verdict"]) == ("m:f", 2.0, "grows")


# ---------------------------------------------------------------- one rule, asked in two places

LEAK = [1000 + 4 * m for m in range(300)]
SHAPES = {
    "a steady leak": (LEAK, "slope"),
    "a leak that begins late": ([1000] * 150 + LEAK[:150], "slope"),
    "a leak in steps": ([1000 + 40 * (m // 10) for m in range(300)], "slope"),
    "a leak below the limit": ([1000 + 3.2 * m for m in range(300)], None),
    "a sawtooth": ([1000 + 20 * (m % 60) for m in range(300)], None),
    "a slow sawtooth, back before two hours": ([1000 + 12 * (m % 90) for m in range(300)], None),
    # Known, and what the rule says: one step in the middle of two hours is close enough to a line (r² of 0.75).
    "one jump that stays": ([1000] * 150 + [2000] * 150, "slope"),
    "the first minutes only": ([1000 + 100 * m for m in range(10)] + [2000] * 290, None),
    "above the ceiling, flat": ([4096] * 300, "ceiling"),
    "just below it": ([4095.9] * 300, None),
    "above it only while it starts": ([5000] * 9 + [1000] * 291, None),
}


def told(memory: Sequence[float], *, gaps: frozenset[int] = frozenset()) -> list[tuple[int, census.Growth]]:
    """Minute by minute what the server's own rule says."""
    watch, found = census.GrowthWatch(START), []
    for minute, mb in enumerate(memory):
        if minute not in gaps and (growth := watch.add(START + 60 * minute + 1, mb * 2**20)) is not None:
            found.append((minute, growth))
    return found


@pytest.mark.parametrize("name", SHAPES)
def test_the_server_and_the_mart_name_the_same_minute(tmp_path, name):
    memory, rule = SHAPES[name]
    fired = told(memory)
    assert (fired[0][1].rule if fired else None) == rule
    with index(tmp_path, [started(START), *({"kind": "snapshot", "ts": START + 60 * m + 1, "rss_bytes": round(mb * 2**20)} for m, mb in enumerate(memory))]) as db:
        asked = ask(db, "census_fires")
    if rule is None:
        assert asked == []
        return
    [row] = [row for row in asked if row["rule"] == rule]
    minute, growth = fired[0]
    assert row["fired_at_us"] == int((START + 60 * minute + 1) // 60) * 60 * US
    if growth.mb_per_h is None or growth.r2 is None:
        assert growth.minutes == 1 and row["mb_per_h"] is None, "one minute has no slope"
    else:
        assert (round(growth.mb_per_h), round(growth.r2, 2)) == (row["mb_per_h"], row["r2"])


def test_the_mart_has_no_limits_of_its_own():
    text = Path(ultramarts.__file__).read_text(encoding="utf-8")
    assert "CENSUS_CEILING_MB," in text and "CENSUS_CEILING_MB =" not in text and "CENSUS_MB_PER_H, CENSUS_R2, CENSUS" not in text


def test_a_leak_that_goes_on_is_counted_every_two_hours():
    fired = told([1000 + 4 * m for m in range(1000)])
    assert [minute for minute, _ in fired] == [109 + 120 * n for n in range(8)] and {growth.rule for _, growth in fired} == {"slope"}
    # A second reason does not shorten the rest.
    assert [(minute, growth.rule) for minute, growth in told([1000 + 30 * m for m in range(230)])] == [(104, "ceiling"), (224, "slope")]


@pytest.mark.parametrize("length, fired", [(105, []), (200, [109])])
def test_a_restart_inside_the_window_begins_a_new_line(tmp_path, length, fired):
    """Two processes that grow as one line: neither of the lives, too short alone, is made longer by the other."""
    lives = ((0, 90), (90, length))
    told_by_each, segments = [], []
    for since, minutes in lives:
        memory = [1000 + 4 * (since + m) for m in range(minutes)]
        told_by_each.append([minute for minute, _ in told(memory)][:1])
        segments.append([started(START + 60 * since), *({"kind": "snapshot", "ts": START + 60 * (since + m) + 1, "rss_bytes": mb * 2**20}
                                                       for m, mb in enumerate(memory))])
    assert told_by_each == [[], fired]
    write(tmp_path / "ultralog", 2, 12, segments[1])
    with index(tmp_path, segments[0]) as db:
        assert db.execute("SELECT DISTINCT server_pid FROM snapshots ORDER BY 1").fetchall() == [(11,), (12,)]
        asked = [(row["started_at_us"], row["fired_at_us"]) for row in ask(db, "census_fires")]
    began = round((START + 60 * 90) * US)
    assert asked == [(began, int((START + 60 * (90 + minute) + 1) // 60) * 60 * US) for minute in fired]


def test_a_start_and_a_log_with_holes_do_not_fire(tmp_path):
    assert told([9000] * 10) == [], "the first ten minutes of a life are its start"
    assert [minute for minute, _ in told([9000] * 30)] == [10]
    # 119 minutes back there are only 99 with a snapshot, then 100.
    assert [minute for minute, _ in told(LEAK, gaps=frozenset(range(20, 40)))][0] == 129


def test_a_census_that_fails_is_not_tried_every_minute(tmp_path, rows, monkeypatch):
    now, tries = [START], []
    monkeypatch.setattr(snapshots, "time", SimpleNamespace(**{**vars(time), "time": lambda: now[0]}))
    monkeypatch.setattr(snapshots, "_memory", lambda: {"rss_bytes": 5000 * 2**20, "vm_bytes": 1})

    def fails(*_args):
        tries.append(round((now[0] - START) / 60))
        raise MemoryError

    monkeypatch.setattr(census, "take", fails)
    held = snapshots.Snapshots(START)
    for minute in range(200):
        now[0] = START + 60 * minute
        try:
            held.take(Data(tmp_path), SAMPLE)
        except MemoryError:
            pass
    assert tries == [10, 130] and len(taken(rows)) == 200


# ---------------------------------------------------------------- the census


class Leaked:
    """What an invented leak leaves."""
    __slots__ = ("held",)

    def __init__(self) -> None:
        self.held: list[int] = []


class Outer:
    class Inner(list):
        pass


def count(rows: list[dict], stopping: threading.Event | None = None) -> dict:
    log = ultralog.current_recorder()
    assert log is not None
    census.take(log, census.Growth("ceiling", 1), 5, stopping or threading.Event())
    return next((row for row in reversed(rows) if row["kind"] == "census"), {})


def test_a_census_counts_every_object_of_each_type(rows):
    before = {row["type"]: row["objects_count"] for row in count(rows)["types"]}
    kept = [Leaked() for _ in range(60_000)] + [Outer.Inner() for _ in range(20_000)]
    row = count(rows)
    after = {row["type"]: row["objects_count"] for row in row["types"]}
    assert len(kept) == 80_000
    assert (after[f"{__name__}:Leaked"], after[f"{__name__}:Outer.Inner"]) == (60_000, 20_000)
    assert abs(after["builtins:list"] - before["builtins:list"] - 60_000) < 2_000, "the rest of the program goes on"
    assert row["objects_count"] >= sum(after.values()) and 0 <= row["listing_ms"] <= row["ms"]
    assert (row["rule"], row["rss_bytes"], row["schema"], row["slope_minutes_count"]) == ("ceiling", 5, 1, 1)
    assert not {"slope_mb_per_h", "slope_r2"} & row.keys(), "too few minutes for a slope"
    assert [r["objects_count"] for r in row["types"]] == sorted(after.values(), reverse=True)


def test_only_the_types_with_the_most_objects_have_rows(rows, monkeypatch):
    monkeypatch.setattr(census, "TYPES_MAX", 3)
    monkeypatch.setattr(census.gc, "get_objects", lambda: [[], [], [], {}, {}, (), set(), Leaked()])
    row = count(rows)
    assert row["types"] == [{"type": "builtins:list", "objects_count": 3}, {"type": "builtins:dict", "objects_count": 2},
                            {"type": "builtins:set", "objects_count": 1}] and row["types_cut_count"] == 2


def test_the_others_get_a_turn_after_every_piece(rows, monkeypatch):
    turns = []
    monkeypatch.setattr(census, "PIECE", 10)
    monkeypatch.setattr(census.gc, "get_objects", lambda: [[] for _ in range(95)])
    monkeypatch.setattr(census, "time", SimpleNamespace(**{**vars(time), "sleep": turns.append}))
    assert count(rows)["types"] == [{"type": "builtins:list", "objects_count": 95}] and turns == [0] * 10


def test_no_census_begins_once_the_server_stops(rows, monkeypatch):
    listed, stopping = [], threading.Event()
    stopping.set()
    monkeypatch.setattr(census.gc, "get_objects", lambda: listed.append(1) or [])
    assert count(rows, stopping) == {} and listed == []


def test_a_type_is_named_by_the_code_that_defines_it_or_not_at_all():
    class Asked(type):
        def __getattribute__(cls, name):
            raise AssertionError("a census runs no code of a type")

        __module__ = property(lambda cls: 1 / 0)       # type: ignore[assignment]

    class Local(metaclass=Asked):
        pass

    borrowed = type("Leaked", (), {"__module__": __name__})
    strange = type("x", (), {"__module__": 7})
    lost = type("x", (), {"__module__": "/home/somebody/x"})
    assert [census.type_name(kind) for kind in (Local, borrowed, strange, lost, type(TITLE, (), {}))] == [census.UNNAMED] * 5
    assert [census.type_name(kind) for kind in (Leaked, Outer.Inner, dict, type(lambda: 0), type(census), Path)] == [
        f"{__name__}:Leaked", f"{__name__}:Outer.Inner", "builtins:dict", "builtins:function", "builtins:module", f"{Path.__module__}:Path"]


#: A thread's name, how a ``snapshot`` names it, and what ``resources`` counts it as: as it always did.
THREADS = [
    ("MainThread", "MainThread", "MainThread"), ("asyncio_3", "asyncio", "asyncio"), ("uvloop_12", "uvloop", "other"), ("pty_0", "pty", "pty"),
    ("AnyIO worker thread", "AnyIO worker thread", "AnyIO"), ("AnyIO something new", "AnyIO", "AnyIO"),
    ("ThreadPoolExecutor-0_1", "ThreadPoolExecutor", "Thread"), ("Thread-7 (run)", "Thread", "Thread"),
    ("sp-sysmon", "sp-sysmon", "sysmon"), ("sp-ultralog", "sp-ultralog", "ultra"), ("sp-ultralogger", "sp-ultralog", "ultra"),
    ("sp-conpty-close-4711", "sp-conpty-close", "other"), ("sp-", "other", "other"), (f"{CHAT} {TITLE}", "other", "other"), ("", "other", "other")]


def grouped_before(name: str) -> str:
    """What ``resources`` said before both records asked one function."""
    prefixes = ("pty", "asyncio", "AnyIO", "Thread", "MainThread", "sp-sysmon", "sp-ultralog")
    found = next((prefix for prefix in prefixes if name.startswith(prefix)), "other")
    return {"sp-sysmon": "sysmon", "sp-ultralog": "ultra"}.get(found, found)


def test_both_records_name_a_thread_the_same_and_resources_as_before(tmp_path, rows, monkeypatch):
    class Named:
        def __init__(self, name: str, native_id: int) -> None:
            self.name, self.native_id = name, native_id

    clock = iter(range(1, 1000))
    threads = [Named(name, -number) for number, (name, _, _) in enumerate(THREADS, 1)]
    monkeypatch.setattr(threading, "enumerate", lambda: list(threads))
    monkeypatch.setattr(snapshots, "_THREAD_CLOCKS", True)
    monkeypatch.setattr(request_profile, "thread_cpu_ms", lambda _tid: float(next(clock)))
    assert [thread["name"] for thread in twice(Data(tmp_path), rows)["threads"]] == [shown for _, shown, _ in THREADS]
    assert logbook.resource_sample(0)["python_threads"] == Counter(group for _, _, group in THREADS)
    assert [grouped_before(name) for name, _, _ in THREADS] == [group for _, _, group in THREADS]
    # The group is a matter of the name a snapshot gives: one name is never in two groups.
    assert len({(shown, group) for _, shown, group in THREADS if shown != "other"}) == len({shown for _, shown, _ in THREADS if shown != "other"})


def test_the_memory_in_both_records_is_one_reading(tmp_path, rows, monkeypatch):
    monkeypatch.setattr(logbook, "memory_info", lambda: SimpleNamespace(rss=3 * 2**20 + 600_000, vms=9 * 2**20))
    snapshots.Snapshots(0).take(Data(tmp_path), SAMPLE)
    [row] = taken(rows)
    assert (row["rss_bytes"], row["vm_bytes"], logbook.process_memory()["rss_mb"]) == (3 * 2**20 + 600_000, 9 * 2**20, 3.6)
