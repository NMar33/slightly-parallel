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
    """A stored moment as Unix time; it carries its UTC offset."""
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


def test_a_project_counts_by_itself_by_default_and_takes_the_mode_it_is_given(env) -> None:
    c, timer, clock = env
    assert c.get("/api/time/auto").json()["default_mode"] == "auto"
    c.post("/api/time/auto/beat", json={"project": "alpha", "source": "window"})
    _at(clock, 0, timer)
    assert [e["source"] for e in _entries(c)] == ["auto"]
    assert c.post("/api/time/auto/mode", json={"project": "alpha", "mode": "manual"}).json()["mode"] == "manual"
    assert c.get("/api/time/auto").json()["modes"] == {"alpha": "manual"}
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


@pytest.mark.parametrize("mode", ["remind", "manual"])
def test_a_remind_or_manual_project_counts_nothing_by_itself(env, mode: str) -> None:
    c, timer, clock = env
    c.post("/api/time/auto/mode", json={"project": "alpha", "mode": mode})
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
# seconds: the gap since the last tick is the absence.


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


# ------------------------------------------------------------------ one project at a time


def _register_folders(root: Path, folders: dict[str, Path]) -> None:
    lines = ["project,path,created_date,statusline"]
    for code, folder in folders.items():
        folder.mkdir(parents=True, exist_ok=True)
        (root / "projects" / code).mkdir(parents=True, exist_ok=True)
        lines.append(f"{code},{folder},2612-10,")
    (root / "integrations.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_terminal_work_in_project_a_wins_over_agents_editing_project_b_files(
    env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Typing in project A's terminal while agents continuously change files in
    project B gives ALL auto-time to A (and zero to B, even during a 3-min read
    pause inside the quiet window, and even when A itself is in remind mode)."""
    from backend import gitwork

    c, timer, clock = env
    dir_a, dir_b = tmp_path / "repo-a", tmp_path / "repo-b"
    _register_folders(timer.root, {"alpha": dir_a, "beta": dir_b})
    for p in ("alpha", "beta"):
        c.post("/api/time/auto/mode", json={"project": p, "mode": "auto"})

    # Agents rewrite a file in repo-b on every single tick; repo-a has no git edits.
    step = [0]

    def fake_git(folder: Path, *args: str) -> str:
        if folder == dir_b:
            step[0] += 1
            return f" M agent_edit_{step[0]}.py\n"
        return ""

    monkeypatch.setattr(gitwork, "git", fake_git)

    # 10 minutes typing in alpha's terminal (including a 3-minute read pause at 300..480 < 5 min quiet).
    for s in range(0, 601, 20):
        clock.now = T0 + s
        if not (300 < s < 480):
            timer.beat("alpha", "tk_work", "terminal")
        _at(clock, s, timer, idle=2.0)
        assert len(timer.spans) <= 1
        assert "beta" not in timer.spans

    _at(clock, 700, timer, idle=2.0)
    entries = _entries(c)
    assert entries and all(e["project"] == "alpha" for e in entries)
    assert [e for e in entries if e["project"] == "beta"] == []

    # Even if alpha is in remind mode (not auto), explicit terminal beats in alpha
    # still suppress beta's file signal so background agents in beta steal nothing.
    c.post("/api/time/auto/mode", json={"project": "alpha", "mode": "remind"})
    for s in range(720, 961, 20):
        clock.now = T0 + s
        timer.beat("alpha", "", "terminal")
        _at(clock, s, timer, idle=2.0)
        assert timer.spans == {}
    assert [e for e in _entries(c) if e["project"] == "beta"] == []


def test_external_editor_without_explicit_beats_counts_changing_project_one_at_a_time(
    env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without explicit SP beats (editor outside SP), file changes count for the
    changing auto project — still at most one project at a time — and after an
    explicit beat, file changes count only once FILE_FALLBACK_QUIET_SEC has elapsed."""
    from backend import gitwork

    c, timer, clock = env
    dir_a, dir_b = tmp_path / "ed-a", tmp_path / "ed-b"
    _register_folders(timer.root, {"alpha": dir_a, "beta": dir_b})
    for p in ("alpha", "beta"):
        c.post("/api/time/auto/mode", json={"project": p, "mode": "auto"})

    state = {"alpha": "v0", "beta": "v0"}

    def fake_git(folder: Path, *args: str) -> str:
        if folder == dir_a:
            return f" M {state['alpha']}.py\n"
        if folder == dir_b:
            return f" M {state['beta']}.py\n"
        return ""

    monkeypatch.setattr(gitwork, "git", fake_git)

    # Baseline fingerprint at t=0 (no change yet).
    _at(clock, 0, timer, idle=1.0)
    assert timer.spans == {}

    # External editor edits alpha from t=20..200 with zero explicit beats → alpha counts.
    for s in range(20, 201, 20):
        state["alpha"] = f"v{s}"
        _at(clock, s, timer, idle=2.0)
        assert list(timer.spans) == ["alpha"]

    # Both alpha and beta change on the same tick at t=220: still strictly 1 active span (alpha kept).
    state["alpha"] = "v220"
    state["beta"] = "v220"
    _at(clock, 220, timer, idle=2.0)
    assert len(timer.spans) == 1 and list(timer.spans) == ["alpha"]

    # Explicit beat arrives in alpha at t=240; then alpha goes quiet.
    clock.now = T0 + 240
    timer.beat("alpha", "", "window")
    _at(clock, 240, timer, idle=2.0)
    assert list(timer.spans) == ["alpha"]

    # Inside the quiet window (240 + 300 = 540): beta edits at t=360 and t=525 do NOT trigger beta,
    # even right after wall crosses 540 at t=550 (the t=525 change happened inside the quiet window).
    for s in (360, 525):
        state["beta"] = f"v{s}"
        _at(clock, s, timer, idle=2.0)
        assert "beta" not in timer.spans
    _at(clock, 550, timer, idle=2.0)
    assert timer.spans == {}

    # A new edit in beta AFTER the quiet window (t=560..740) counts for beta.
    for s in range(560, 741, 20):
        state["beta"] = f"v{s}"
        _at(clock, s, timer, idle=2.0)
        assert list(timer.spans) == ["beta"]
    _at(clock, 840, timer, idle=2.0)

    entries = sorted(_entries(c), key=lambda e: _when(e["started_at"]))
    assert [e["project"] for e in entries] == ["alpha", "beta"]
    assert _when(entries[0]["ended_at"]) <= _when(entries[1]["started_at"])


def test_alternating_explicit_signals_between_two_projects_never_overlap_and_sum_le_wall(env) -> None:
    """Alternating explicit beats between two auto projects (even inside grace or on the
    same timestamp) always keeps at most one span open, closes the prior span without
    overlap, and keeps total attributed seconds <= wall-clock time at the computer."""
    c, timer, clock = env
    for p in ("alpha", "beta"):
        c.post("/api/time/auto/mode", json={"project": p, "mode": "auto"})

    # Segment 1: alpha 0..180 (terminal)
    for s in range(0, 181, 20):
        clock.now = T0 + s
        timer.beat("alpha", "tk_a", "terminal")
        _at(clock, s, timer, idle=1.0)
        assert list(timer.spans) == ["alpha"]

    # Rapid switch within grace (only 10 s later!): beta 190..370 (window)
    for s in range(190, 371, 20):
        clock.now = T0 + s
        _window(c, "beta", "tk_b")
        _at(clock, s, timer, idle=1.0)
        assert list(timer.spans) == ["beta"]

    # Same-timestamp switch at t=370: alpha beat right after beta beat at the same second.
    clock.now = T0 + 370
    timer.beat("alpha", "tk_a2", "page")
    _at(clock, 370, timer, idle=1.0)
    assert list(timer.spans) == ["alpha"]

    # Continue alpha 390..550
    for s in range(390, 551, 20):
        clock.now = T0 + s
        timer.beat("alpha", "tk_a2", "page")
        _at(clock, s, timer, idle=1.0)
        assert list(timer.spans) == ["alpha"]

    # Close everything past grace.
    _at(clock, 650, timer, idle=1.0)
    assert timer.spans == {}

    entries = sorted(_entries(c), key=lambda e: _when(e["started_at"]))
    assert [e["project"] for e in entries] == ["alpha", "beta", "alpha"]
    total_sec = 0.0
    for idx, entry in enumerate(entries):
        start_ts, end_ts = _when(entry["started_at"]), _when(entry["ended_at"])
        assert end_ts >= start_ts
        total_sec += end_ts - start_ts
        if idx > 0:
            assert _when(entries[idx - 1]["ended_at"]) <= start_ts
    assert total_sec <= 550.0


def test_close_is_idempotent_after_crash_between_close_and_save(env) -> None:
    """If the server closed an auto span in time_entries.csv and crashed before
    saving state.json, recover() must not overwrite its ended_at with a stale span.last."""
    c, timer, clock = env
    c.post("/api/time/auto/mode", json={"project": "alpha", "mode": "auto"})
    for s in range(0, 181, 20):
        clock.now = T0 + s
        timer.beat("alpha", "", "page")
        _at(clock, s, timer)
    entry_id = timer.spans["alpha"].entry_id
    # Simulate a crash after closing alpha at T0 + 120 in CSV while state.json still holds last=T0+180.
    _patch(timer.store, entry_id, {"ended_at": clocktime.iso(clocktime.at(T0 + 120)), "duration_min": "2"})
    fresh = timeauto.AutoTimer(timer.store, read_idle=clock.reading, clock=clock,
                               read_suspended=clock.suspended)
    fresh.recover()
    [row] = _entries(c)
    assert _when(row["ended_at"]) == T0 + 120 and row["duration_min"] == 2


def test_clock_step_backward_and_forward_between_two_projects(
    env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Signal ordering uses monotonic seq (not wall-clock at) and treats future
    timestamps (at > wall) as stale, so stepping the wall clock backward or
    forward between projects never traps the slot on the previous project."""
    from backend import gitwork

    c, timer, clock = env
    for p in ("alpha", "beta"):
        c.post("/api/time/auto/mode", json={"project": p, "mode": "auto"})

    # 20 min of window beats on alpha (T0..T0+1200).
    for s in range(0, 1201, 20):
        clock.now = T0 + s
        _window(c, "alpha")
        _at(clock, s, timer, idle=1.0)
    assert [w["project"] for w in c.get("/api/time/auto").json()["working"]] == ["alpha"]

    # Wall clock steps BACK 30 min (T0 - 600); 10 min of window beats on beta.
    for s in range(-600, 1, 20):
        clock.now = T0 + s
        _window(c, "beta")
        _at(clock, s, timer, idle=1.0)
        assert [w["project"] for w in c.get("/api/time/auto").json()["working"]] == ["beta"]

    # Wall clock steps FORWARD 30 min (T0 + 1800); 5 min of window beats on alpha.
    for s in range(1800, 2101, 20):
        clock.now = T0 + s
        _window(c, "alpha")
        _at(clock, s, timer, idle=1.0)
        assert [w["project"] for w in c.get("/api/time/auto").json()["working"]] == ["alpha"]

    _at(clock, 2200, timer, idle=1.0)
    entries = _entries(c)
    alpha_mins = sorted(e["duration_min"] for e in entries if e["project"] == "alpha")
    beta_mins = sorted(e["duration_min"] for e in entries if e["project"] == "beta")
    assert alpha_mins == [5, 20]
    assert beta_mins == [10]

    # Backward clock step on file-change signals: stale future changed_at is ignored
    # and a new file edit on beta at the stepped-back clock wins cleanly.
    root2 = tmp_path / "data2"
    (root2 / "projects" / "alpha").mkdir(parents=True)
    app2 = create_app(data_root=root2, watch=False)
    clock2 = Clock()
    app2.state.timer = timeauto.AutoTimer(
        app2.state.store, read_idle=clock2.reading, clock=clock2, read_suspended=clock2.suspended,
    )
    dir_a, dir_b = tmp_path / "clk-a", tmp_path / "clk-b"
    _register_folders(root2, {"alpha": dir_a, "beta": dir_b})
    state = {"alpha": "v0", "beta": "v0"}

    def fake_git(folder: Path, *args: str) -> str:
        return f" M {state['alpha' if folder == dir_a else 'beta']}.py\n"

    monkeypatch.setattr(gitwork, "git", fake_git)
    with TestClient(app2) as c2:
        t2 = app2.state.timer
        for p in ("alpha", "beta"):
            c2.post("/api/time/auto/mode", json={"project": p, "mode": "auto"})
        _at(clock2, 0, t2, idle=1.0)
        for s in range(20, 141, 20):
            state["alpha"] = f"v{s}"
            _at(clock2, s, t2, idle=1.0)
        assert list(t2.spans) == ["alpha"]
        # Step clock back 30 min: alpha's future timestamp is stale; beta edits count.
        _at(clock2, -1660, t2, idle=1.0)
        assert t2.spans == {}
        for s in range(-1640, -1520, 20):
            state["beta"] = f"v{s}"
            _at(clock2, s, t2, idle=1.0)
            assert list(t2.spans) == ["beta"]
        _at(clock2, -1400, t2, idle=1.0)
        rows2 = _entries(c2)
        assert sorted((r["project"], r["duration_min"]) for r in rows2) == [("alpha", 2), ("beta", 2)]


def test_break_inside_grace_does_not_resurrect_pre_break_beat(env) -> None:
    """A break starting and ending within grace must not resurrect a pre-break beat
    with started_at < prior ended_at or count the break interval as work."""
    c, timer, clock = env
    c.post("/api/time/auto/mode", json={"project": "alpha", "mode": "auto"})
    for s in (0, 20, 40, 60):
        clock.now = T0 + s
        timer.beat("alpha", "", "window")
        _at(clock, s, timer, idle=1.0)
    clock.now = T0 + 70
    c.post("/api/time/auto/break", json={"on": True})
    assert timer.spans == {}
    clock.now = T0 + 100
    c.post("/api/time/auto/break", json={"on": False})
    # Tick at 105 with NO new beat (still within 60 s of beat at 60): must NOT reopen.
    _at(clock, 105, timer, idle=1.0)
    assert timer.spans == {}
    assert c.get("/api/time/auto").json()["working"] == []

    # Only a fresh beat AFTER break finish opens span #2, with no overlap.
    for s in (110, 140, 170):
        clock.now = T0 + s
        timer.beat("alpha", "", "window")
        _at(clock, s, timer, idle=1.0)
    _at(clock, 260, timer, idle=1.0)
    entries = sorted(_entries(c), key=lambda e: _when(e["started_at"]))
    assert len(entries) == 2
    assert _when(entries[0]["ended_at"]) == T0 + 70
    assert _when(entries[1]["started_at"]) == T0 + 110
    assert _when(entries[0]["ended_at"]) <= _when(entries[1]["started_at"])


def test_file_signal_mode_change_break_and_remind_folder_never_resurrect_older_auto_project(
    env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """File-change leader is picked across ALL registered folders before checking
    mode/break, and closing or suppressing a project never resurrects an older
    auto project's file signal with overlapping timestamps."""
    from backend import gitwork

    c, timer, clock = env
    dir_a, dir_b = tmp_path / "fs-a", tmp_path / "fs-b"
    _register_folders(timer.root, {"alpha": dir_a, "beta": dir_b})
    for p in ("alpha", "beta"):
        c.post("/api/time/auto/mode", json={"project": p, "mode": "auto"})

    state = {"alpha": "v0", "beta": "v0"}

    def fake_git(folder: Path, *args: str) -> str:
        return f" M {state['alpha' if folder == dir_a else 'beta']}.py\n"

    monkeypatch.setattr(gitwork, "git", fake_git)

    _at(clock, 0, timer, idle=1.0)
    # alpha edits 20..115
    for s in (20, 60, 100, 115):
        state["alpha"] = f"v{s}"
        _at(clock, s, timer, idle=1.0)
    # beta edits 120..160
    for s in (120, 140, 160):
        state["beta"] = f"v{s}"
        _at(clock, s, timer, idle=1.0)
    assert list(timer.spans) == ["beta"]

    # Switch beta to remind at 165: tick at 170 must NOT resurrect alpha's 115 change.
    clock.now = T0 + 165
    c.post("/api/time/auto/mode", json={"project": "beta", "mode": "remind"})
    _at(clock, 170, timer, idle=1.0)
    assert timer.spans == {}

    # Later at 610 an agent edits auto folder alpha, then at 620 the user edits
    # remind folder beta outside SP: beta wins as file leader → alpha closes and stops.
    state["alpha"] = "v610"
    _at(clock, 610, timer, idle=1.0)
    assert list(timer.spans) == ["alpha"]
    state["beta"] = "v620"
    _at(clock, 620, timer, idle=1.0)
    assert timer.spans == {}

    entries = sorted(_entries(c), key=lambda e: _when(e["started_at"]))
    assert [e["project"] for e in entries] == ["alpha", "beta"]
    assert _when(entries[0]["ended_at"]) <= _when(entries[1]["started_at"])


def test_away_with_short_idle_and_stopped_manual_timer_within_grace_do_not_resurrect_stale_beat(
    env,
) -> None:
    """(1) With idle_minutes*60 < grace_seconds, returning to the mouse outside SP
    must not resurrect a pre-away beat; (2) stopping a 100% manual timer within
    grace must not retroactively open a 100% auto span over the manual interval."""
    c, timer, clock = env
    c.post("/api/time/auto/mode", json={"project": "alpha", "mode": "auto"})
    timer._cfg = lambda: {**app_settings.defaults(), "time.idle_minutes": 2, "time.grace_seconds": 300}

    # (1) Beat at 0..120, away at 250 (idle=130 >= 120), return outside SP at 280 (idle=2, no beat).
    for s in (0, 60, 120):
        clock.now = T0 + s
        timer.beat("alpha", "", "window")
        _at(clock, s, timer, idle=1.0)
    _at(clock, 250, timer, idle=130.0)
    assert timer.spans == {}
    _at(clock, 280, timer, idle=2.0)
    assert timer.spans == {}

    # (2) Beat at 505, 100% manual timer runs 506..545 and stops BEFORE tick at 550 (no new beat).
    clock.now = T0 + 505
    timer.beat("alpha", "", "window")
    manual = c.post("/api/time/start", json={"project": "alpha", "share_pct": 100}).json()
    _patch(timer.store, manual["id"], {
        "started_at": clocktime.iso(clocktime.at(T0 + 506)),
        "ended_at": clocktime.iso(clocktime.at(T0 + 545)),
        "duration_min": "1",
    })
    _at(clock, 550, timer, idle=1.0)
    assert timer.spans == {}
    assert [e for e in _entries(c) if e.get("source") == "auto" and _when(e["started_at"]) >= T0 + 500] == []


def test_switching_tabs_preserves_leaving_projects_last_beat_between_ticks(env) -> None:
    """When project A receives a beat between 15 s ticks right before switching to B,
    closing A advances end up to min(max(span.last, beat_A), seen_B) so A's work
    is not dropped as a <1 min glance."""
    c, timer, clock = env
    for p in ("alpha", "beta"):
        c.post("/api/time/auto/mode", json={"project": p, "mode": "auto"})

    # alpha beats at 0 (tick 0, 15), 20 (tick 30 → span.last=20), and 35 (between ticks).
    clock.now = T0 + 0
    _window(c, "alpha")
    _at(clock, 0, timer, idle=1.0)
    _at(clock, 15, timer, idle=1.0)
    clock.now = T0 + 20
    _window(c, "alpha")
    _at(clock, 30, timer, idle=1.0)
    clock.now = T0 + 35
    _window(c, "alpha")
    # At 38 tab switch sends beta beat; tick runs at 45.
    clock.now = T0 + 38
    _window(c, "beta")
    _at(clock, 45, timer, idle=1.0)
    assert list(timer.spans) == ["beta"]

    # Continue beta to 120, then close past grace.
    for s in (60, 90, 120):
        clock.now = T0 + s
        _window(c, "beta")
        _at(clock, s, timer, idle=1.0)
    _at(clock, 220, timer, idle=1.0)

    entries = sorted(_entries(c), key=lambda e: _when(e["started_at"]))
    assert [e["project"] for e in entries] == ["alpha", "beta"]
    assert _when(entries[0]["ended_at"]) == T0 + 35 and entries[0]["duration_min"] == 1
    assert _when(entries[1]["started_at"]) == T0 + 38
    assert _when(entries[0]["ended_at"]) <= _when(entries[1]["started_at"])


def test_terminal_beat_does_not_wait_for_timer_disk_reads(env, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    _, timer, _ = env
    reading, release = Event(), Event()

    def slow_modes():
        reading.set()
        assert release.wait(10)
        return {}

    monkeypatch.setattr(timer, "modes", slow_modes)
    with ThreadPoolExecutor(max_workers=2) as pool:
        status = pool.submit(timer.status)
        try:
            assert reading.wait(5)
            pool.submit(timer.beat, "alpha", "task", "terminal").result(timeout=1)
        finally:
            release.set()
        status.result()
    assert timer.status()["signals"] == [
        {"project": "alpha", "source": "terminal", "task_id": "task", "sec_ago": 0}
    ]


def test_tick_does_not_suppress_a_beat_received_after_its_snapshot(env, monkeypatch):
    _, timer, clock = env
    timer.set_mode("alpha", "auto")
    modes = timer.modes

    def read_after_input():
        timer.beat("alpha", "task", "terminal")
        return modes()

    with monkeypatch.context() as patch:
        patch.setattr(timer, "modes", read_after_input)
        _at(clock, 0, timer)
    assert not timer.spans
    _at(clock, 1, timer)
    assert timer.spans["alpha"].task_id == "task"
