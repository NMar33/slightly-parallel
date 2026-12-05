"""The smart timer: away pauses, auto spans that top a manual timer up,
time on a task, and each project's mode."""

from __future__ import annotations

import ctypes
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from backend import app_settings, clocktime, idle, timeauto
from backend.timelib import _patch
from backend.server import create_app

# Now, not a fixed hour: a timer started through the API takes the real clock.
T0 = datetime.now().replace(microsecond=0).timestamp()


def test_sandbox_timer_does_not_read_the_host_idle_clock(monkeypatch):
    monkeypatch.setenv("SP_SANDBOX", "1")
    monkeypatch.setattr(idle, "_cache", (0.0, None, ""))
    monkeypatch.setattr(idle, "_read", lambda: (3600.0, "host"))
    assert idle.reading() == (None, "")
    monkeypatch.delenv("SP_SANDBOX")
    assert idle.reading() == (3600.0, "host")


@pytest.mark.parametrize(("current", "last"), [(2**31 + 5_000, 2**31 + 1_000), (1_000, 2**32 - 3_000)])
def test_windows_idle_handles_signed_boundary_and_tick_wrap(monkeypatch, current: int, last: int) -> None:
    class GetTickCount:
        restype = ctypes.c_int

        def __call__(self) -> int:
            return self.restype(current).value

    ticks = GetTickCount()

    def get_last_input(pointer) -> int:
        pointer._obj.dwTime = last
        return 1

    libraries = SimpleNamespace(kernel32=SimpleNamespace(GetTickCount=ticks),
                                user32=SimpleNamespace(GetLastInputInfo=get_last_input))
    monkeypatch.setattr(ctypes, "windll", libraries, raising=False)
    assert idle._windows() == 4.0
    assert ctypes.sizeof(ticks.restype) == 4 and ticks.restype(-1).value == 2**32 - 1


def _when(stored: str) -> float:
    """A stored moment as Unix time; it carries its UTC offset (tk_3a363c87)."""
    got = datetime.fromisoformat(stored)
    assert got.tzinfo is not None, f"{stored} has no offset"
    return got.timestamp()


class Clock:
    """Time and idle, moved by the test."""

    def __init__(self) -> None:
        self.now = T0
        self.idle: float | None = 0.0
        self.slept = 0.0   # seconds the machine was suspended, all told

    def __call__(self) -> float:
        return self.now

    def suspended(self) -> float:
        return self.slept

    def reading(self):
        return self.idle, "test"


@pytest.fixture()
def env(tmp_path: Path):
    # T0 is now, per test: an entry started below takes the real clock, and
    # a slow runner can take minutes from collecting the module to running it.
    global T0
    T0 = datetime.now().replace(microsecond=0).timestamp() - 1   # a second before any entry starts
    root = tmp_path / "data"
    (root / "projects" / "alpha").mkdir(parents=True)
    app = create_app(data_root=root, watch=False)
    clock = Clock()
    app.state.timer = timeauto.AutoTimer(app.state.store, read_idle=clock.reading, clock=clock,
                                           read_suspended=clock.suspended)
    with TestClient(app) as c:
        yield c, app.state.timer, clock


def _entries(c) -> list[dict]:
    return c.get("/api/time-entries").json()["time_entries"]


def _row(c, entry: dict) -> dict:
    return c.get(f"/api/time-entries/{entry['id']}").json()["metadata"]


def _at(clock: Clock, sec: float, timer, idle: float | None = 0.0, asleep: float = 0.0) -> None:
    """Tick at T0 + sec; `asleep` of the seconds since the last tick the
    machine was suspended (the monotonic clock stood still)."""
    clock.now = T0 + sec
    clock.slept += asleep
    clock.idle = idle
    timer.tick()


def test_a_project_is_reminded_by_default_and_takes_the_mode_it_is_given(env) -> None:
    c, _, _ = env
    assert c.get("/api/time/auto").json()["default_mode"] == "remind"
    assert c.post("/api/time/auto/mode", json={"project": "alpha", "mode": "auto"}).json()["mode"] == "auto"
    assert c.get("/api/time/auto").json()["modes"] == {"alpha": "auto"}
    assert c.post("/api/time/auto/mode", json={"project": "alpha", "mode": "sometimes"}).status_code == 422


def test_working_on_an_auto_project_writes_its_own_entry_on_the_task(env) -> None:
    c, timer, clock = env
    c.post("/api/time/auto/mode", json={"project": "alpha", "mode": "auto"})
    timer.beat("alpha", "tk_one", "page")
    _at(clock, 0, timer)
    for s in range(20, 300, 20):          # five minutes of beats
        clock.now = T0 + s
        timer.beat("alpha", "tk_one", "page")
        _at(clock, s, timer)
    running = [e for e in _entries(c) if not e.get("ended_at")]
    assert len(running) == 1 and running[0]["source"] == "auto" and running[0]["share_pct"] == 100
    assert running[0]["task_id"] == "tk_one"

    # A 40-second glance elsewhere is inside the grace: the span goes on.
    _at(clock, 320, timer)
    timer.beat("alpha", "tk_one", "page")
    _at(clock, 330, timer)
    assert len([e for e in _entries(c) if not e.get("ended_at")]) == 1

    # Gone past the grace: the span ends where the last beat was.
    _at(clock, 500, timer)
    [done] = _entries(c)
    assert _when(done["ended_at"]) == T0 + 320 and done["duration_min"] == 5
    got = c.get("/api/time/summary", params={"task_id": "tk_one"}).json()
    assert got["total_min"] == 5


def test_auto_time_tops_a_manual_timer_up_to_full(env) -> None:
    c, timer, clock = env
    c.post("/api/time/auto/mode", json={"project": "alpha", "mode": "auto"})
    manual = c.post("/api/time/start", json={"project": "alpha", "share_pct": 10}).json()
    timer.beat("alpha", "", "terminal")
    _at(clock, 0, timer)
    auto = [e for e in _entries(c) if e.get("source") == "auto"]
    # 10 % by hand + 90 % while working = the whole of the time, no overlap.
    assert [e["share_pct"] for e in auto] == [90]
    # The auto row never blocks a timer of its own block.
    assert manual["share_pct"] == 10


def test_a_glance_is_not_work(env) -> None:
    c, timer, clock = env
    c.post("/api/time/auto/mode", json={"project": "alpha", "mode": "auto"})
    timer.beat("alpha", "", "page")
    _at(clock, 0, timer)
    _at(clock, 200, timer)   # one beat, then nothing: under a minute
    assert _entries(c) == []


def test_a_remind_project_counts_nothing_by_itself(env) -> None:
    c, timer, clock = env
    timer.beat("alpha", "tk_one", "page")
    _at(clock, 0, timer)
    _at(clock, 30, timer)
    assert _entries(c) == []


def test_away_pauses_back_to_the_last_input_and_counting_it_gives_it_back(env) -> None:
    c, timer, clock = env
    entry = c.post("/api/time/start", json={"project": "alpha"}).json()
    # Twelve minutes with no input anywhere: paused where the input stopped.
    _at(clock, 12 * 60, timer, idle=12 * 60 - 1)
    row = _row(c, entry)
    assert row["paused_at"]
    # Back 23 minutes after leaving: resumed by itself, the gap noticed.
    _at(clock, 24 * 60, timer, idle=5)
    notice = c.get("/api/time/auto").json()["away"]
    assert len(notice) == 1 and not notice[0]["long"] and 22 * 60 <= notice[0]["sec"] <= 24 * 60
    row = _row(c, entry)
    assert not row["paused_at"] and row["paused_total_sec"] > 0
    counted = c.post(f"/api/time/auto/away/{entry['id']}", json={"action": "count"}).json()
    assert counted["paused_total_sec"] < 60
    assert c.get("/api/time/auto").json()["away"] == []


def test_a_long_absence_stays_paused_and_asks(env) -> None:
    c, timer, clock = env
    entry = c.post("/api/time/start", json={"project": "alpha"}).json()
    _at(clock, 15 * 60, timer, idle=14 * 60)
    _at(clock, 5 * 3600, timer, idle=3)
    [notice] = c.get("/api/time/auto").json()["away"]
    assert notice["long"]
    assert _row(c, entry)["paused_at"]
    stopped = c.post(f"/api/time/auto/away/{entry['id']}", json={"action": "stop"}).json()
    assert stopped["ended_at"] and stopped["duration_min"] <= 2


def test_idle_that_cannot_be_read_never_pauses(env) -> None:
    c, timer, clock = env
    entry = c.post("/api/time/start", json={"project": "alpha"}).json()
    _at(clock, 3600, timer, idle=None)
    assert not _row(c, entry)["paused_at"]
    assert c.get("/api/time/auto").json()["idle_sec"] is None


def test_a_restart_closes_the_span_where_it_was_last_seen(env) -> None:
    c, timer, clock = env
    c.post("/api/time/auto/mode", json={"project": "alpha", "mode": "auto"})
    for s in range(0, 181, 20):
        clock.now = T0 + s
        timer.beat("alpha", "", "page")
        _at(clock, s, timer)
    fresh = timeauto.AutoTimer(timer.store, read_idle=clock.reading, clock=clock,
                               read_suspended=clock.suspended)
    fresh.recover()
    [row] = _entries(c)
    assert _when(row["ended_at"]) == T0 + 180 and row["duration_min"] == 3


# ------------------------------------------------------------------ the terminal window
#
# The terminal window (/term) sends the pages' beat with source "window"
# while it is in front on a tab of the project and there is input.


def _window(c, project: str, task_id: str = "") -> None:
    got = c.post("/api/time/auto/beat", json={"project": project, "task_id": task_id, "source": "window"})
    assert got.status_code == 200, got.text


def test_a_window_beat_starts_the_projects_span_and_more_beats_extend_it(env) -> None:
    c, timer, clock = env
    c.post("/api/time/auto/mode", json={"project": "alpha", "mode": "auto"})
    _window(c, "alpha", "tk_w")
    _at(clock, 0, timer)
    [span] = c.get("/api/time/auto").json()["working"]
    assert span["project"] == "alpha" and span["task_id"] == "tk_w"
    assert c.get("/api/time/auto").json()["signals"] == [{"project": "alpha", "source": "window", "task_id": "tk_w", "sec_ago": 0}]
    for s in range(20, 181, 20):
        clock.now = T0 + s
        _window(c, "alpha", "tk_w")
        _at(clock, s, timer)
    assert [s["entry_id"] for s in c.get("/api/time/auto").json()["working"]] == [span["entry_id"]]
    _at(clock, 400, timer)                    # no beat past the grace: it ends at the last one
    [done] = _entries(c)
    assert done["source"] == "auto" and done["duration_min"] == 3 and done["task_id"] == "tk_w"


def test_idle_stops_a_window_span_even_with_a_fresh_beat(env) -> None:
    c, timer, clock = env
    c.post("/api/time/auto/mode", json={"project": "alpha", "mode": "auto"})
    for s in range(0, 121, 20):
        clock.now = T0 + s
        _window(c, "alpha")
        _at(clock, s, timer)
    clock.now = T0 + 140
    _window(c, "alpha")
    _at(clock, 140, timer, idle=11 * 60)      # the computer says nobody is here
    assert c.get("/api/time/auto").json()["working"] == []
    [done] = _entries(c)
    assert done["ended_at"] and done["duration_min"] == 2


def test_switching_the_tab_to_another_project_moves_the_time_there(env) -> None:
    c, timer, clock = env
    for p in ("alpha", "beta"):
        c.post("/api/time/auto/mode", json={"project": p, "mode": "auto"})
    for s in range(0, 121, 20):
        clock.now = T0 + s
        _window(c, "alpha")
        _at(clock, s, timer)
    for s in range(140, 321, 20):             # the tab of beta in front from here
        clock.now = T0 + s
        _window(c, "beta")
        _at(clock, s, timer)
    working = c.get("/api/time/auto").json()["working"]
    assert [w["project"] for w in working] == ["beta"]
    alpha = [e for e in _entries(c) if e["project"] == "alpha"]
    assert len(alpha) == 1 and alpha[0]["ended_at"] and alpha[0]["duration_min"] == 2
    _at(clock, 500, timer)
    beta = [e for e in _entries(c) if e["project"] == "beta"]
    assert len(beta) == 1 and beta[0]["duration_min"] == 3


def test_a_beat_from_an_unknown_source_is_refused_and_counts_nothing(env) -> None:
    c, timer, clock = env
    c.post("/api/time/auto/mode", json={"project": "alpha", "mode": "auto"})
    got = c.post("/api/time/auto/beat", json={"project": "alpha", "source": "terminal"})
    assert got.status_code == 422
    _at(clock, 0, timer)
    assert c.get("/api/time/auto").json()["working"] == []


# ------------------------------------------------------------------ the laptop slept
#
# Asleep, the server does not tick, and on wake the idle reading says
# seconds: the gap since the last tick is the absence (tk_4b371500).


def test_a_sleep_longer_than_away_pauses_back_to_the_last_tick_and_the_notice_follows(env) -> None:
    c, timer, clock = env
    entry = c.post("/api/time/start", json={"project": "alpha"}).json()
    _at(clock, 60, timer, idle=2)
    # Asleep 40 minutes; on wake the idle clock reads a few seconds.
    _at(clock, 60 + 40 * 60, timer, idle=3, asleep=40 * 60 - 15)
    [notice] = c.get("/api/time/auto").json()["away"]
    assert notice["entry_id"] == entry["id"] and not notice["long"]
    assert _when(notice["from"]) == T0 + 60
    assert 39 * 60 <= notice["sec"] <= 40 * 60
    row = _row(c, entry)
    assert not row["paused_at"] and 39 * 60 <= int(row["paused_total_sec"]) <= 40 * 60


def test_a_sleep_with_no_input_after_wake_stays_paused_from_the_last_tick(env) -> None:
    c, timer, clock = env
    entry = c.post("/api/time/start", json={"project": "alpha"}).json()
    _at(clock, 60, timer, idle=2)
    _at(clock, 60 + 40 * 60, timer, idle=90, asleep=40 * 60 - 15)   # woke, nobody at the keys yet
    assert _when(_row(c, entry)["paused_at"]) == T0 + 60
    assert c.get("/api/time/auto").json()["away"] == []


def test_a_gap_below_away_changes_nothing(env) -> None:
    c, timer, clock = env
    entry = c.post("/api/time/start", json={"project": "alpha"}).json()
    _at(clock, 60, timer, idle=2)
    _at(clock, 60 + 9 * 60, timer, idle=3, asleep=9 * 60 - 15)
    row = _row(c, entry)
    assert not row["paused_at"] and int(row["paused_total_sec"] or 0) == 0
    assert c.get("/api/time/auto").json()["away"] == []


def test_ticks_after_a_sleep_pause_once(env) -> None:
    c, timer, clock = env
    entry = c.post("/api/time/start", json={"project": "alpha"}).json()
    _at(clock, 60, timer, idle=2)
    _at(clock, 60 + 40 * 60, timer, idle=90, asleep=40 * 60 - 15)
    first = _row(c, entry)["paused_at"]
    for s in (15, 30, 45):
        _at(clock, 60 + 40 * 60 + s, timer, idle=90 + s)
    assert _row(c, entry)["paused_at"] == first
    _at(clock, 60 + 41 * 60, timer, idle=4)
    _at(clock, 60 + 41 * 60 + 15, timer, idle=19)
    [notice] = c.get("/api/time/auto").json()["away"]
    row = _row(c, entry)
    assert not row["paused_at"]
    # Banked to the resume; the notice runs to the input that woke it.
    assert notice["sec"] <= int(row["paused_total_sec"]) <= notice["sec"] + 4
    assert _when(notice["from"]) == T0 + 60


def test_a_timer_started_or_restarted_during_the_gap_is_not_touched(env) -> None:
    c, timer, clock = env
    kept = c.post("/api/time/start", json={"project": "alpha", "share_pct": 50}).json()
    _at(clock, 60, timer, idle=2)
    # During the gap: this one paused two minutes and resumed by hand, a new
    # one started on another block.
    _patch(timer.store, kept["id"], {"paused_at": clocktime.iso(clocktime.at(time.time() - 120))})
    c.post(f"/api/time/{kept['id']}/resume")
    fresh = c.post("/api/time/start", json={"project": "alpha", "share_pct": 50, "sprint_id": "sp_x"}).json()
    before = {e["id"]: _row(c, e) for e in (kept, fresh)}
    _at(clock, 60 + 40 * 60, timer, idle=3, asleep=40 * 60 - 15)
    for e in (kept, fresh):
        got = _row(c, e)
        assert not got["paused_at"]
        assert got["paused_total_sec"] == before[e["id"]]["paused_total_sec"]
    assert c.get("/api/time/auto").json()["away"] == []


def test_a_timer_stopped_during_the_gap_is_not_touched(env) -> None:
    c, timer, clock = env
    entry = c.post("/api/time/start", json={"project": "alpha"}).json()
    _at(clock, 60, timer, idle=2)
    stopped = c.post(f"/api/time/{entry['id']}/stop").json()
    _at(clock, 60 + 40 * 60, timer, idle=3, asleep=40 * 60 - 15)
    row = _row(c, entry)
    assert row["ended_at"] == stopped["ended_at"] and not row["paused_at"]
    assert c.get("/api/time/auto").json()["away"] == []


def test_a_sleep_leaves_auto_spans_as_they_were(env) -> None:
    c, timer, clock = env
    c.post("/api/time/auto/mode", json={"project": "alpha", "mode": "auto"})
    for s in range(0, 181, 20):
        clock.now = T0 + s
        timer.beat("alpha", "", "page")
        _at(clock, s, timer)
    _at(clock, 180 + 40 * 60, timer, idle=3, asleep=40 * 60 - 15)
    [row] = _entries(c)
    assert row["source"] == "auto" and _when(row["ended_at"]) == T0 + 180 and row["duration_min"] == 3
    assert c.get("/api/time/auto").json()["away"] == []


def test_a_second_sleep_right_after_a_resume_is_paused_too(env) -> None:
    c, timer, clock = env
    entry = c.post("/api/time/start", json={"project": "alpha"}).json()
    _at(clock, 60, timer, idle=2)
    _at(clock, 60 + 40 * 60, timer, idle=3, asleep=40 * 60 - 15)    # woke, resumed by itself
    first = int(_row(c, entry)["paused_total_sec"])
    assert 39 * 60 <= first <= 40 * 60
    _at(clock, 60 + 80 * 60, timer, idle=3, asleep=40 * 60 - 15)    # lid closed again before the next tick
    row = _row(c, entry)
    assert not row["paused_at"]
    assert int(row["paused_total_sec"]) >= first + 39 * 60


def test_a_sleep_right_after_an_idle_resume_is_paused_too(env) -> None:
    c, timer, clock = env
    entry = c.post("/api/time/start", json={"project": "alpha"}).json()
    _at(clock, 12 * 60, timer, idle=12 * 60 - 1)   # away by the idle clock
    _at(clock, 24 * 60, timer, idle=5)             # back: resumed
    first = int(_row(c, entry)["paused_total_sec"])
    _at(clock, 24 * 60 + 40 * 60, timer, idle=3, asleep=40 * 60 - 15)   # asleep before the next tick
    row = _row(c, entry)
    assert not row["paused_at"]
    assert int(row["paused_total_sec"]) >= first + 39 * 60


def test_a_late_tick_while_typing_is_not_a_sleep(env) -> None:
    # A stalled tick: wall and monotonic both 61 s on, Away at its minimum.
    c, timer, clock = env
    timer._cfg = lambda: {**app_settings.defaults(), "time.idle_minutes": 1}
    entry = c.post("/api/time/start", json={"project": "alpha"}).json()
    _at(clock, 30, timer, idle=1)
    _at(clock, 30 + 61, timer, idle=1)
    row = _row(c, entry)
    assert not row["paused_at"] and int(row["paused_total_sec"] or 0) == 0
    assert c.get("/api/time/auto").json()["away"] == []


def test_a_clock_jump_is_not_a_sleep(env) -> None:
    # The wall clock stepped 15 minutes on (NTP); 15 s really passed, awake.
    c, timer, clock = env
    entry = c.post("/api/time/start", json={"project": "alpha"}).json()
    _at(clock, 60, timer, idle=2)
    _at(clock, 60 + 15 * 60, timer, idle=3)
    row = _row(c, entry)
    assert not row["paused_at"] and int(row["paused_total_sec"] or 0) == 0
    assert c.get("/api/time/auto").json()["away"] == []
