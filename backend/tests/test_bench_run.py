"""The 1x / 2x / 4x bench (scripts/perf/bench_run.py) and its estimator
(scripts/perf/growth.py), on planted costs and stub servers: no test here
times anything or starts a server."""

from __future__ import annotations

import ast
import asyncio
import json
import math
import random
import selectors
import sys
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from backend import gitwork, sessions, termlib, ultramarts

PERF = Path(__file__).resolve().parents[2] / "scripts" / "perf"
sys.path[:0] = [str(PERF), str(PERF.parent / "hooks")]
import bench_run
import capture
import growth
import profile_replay
import profile_sample
import terminal_poll
from bench_data import MINI_SHAPE, make_scaled, pinned, turn_stamper, work_log
from bench_run import MINIATURE, run_bench, settle

AT = datetime(2024, 1, 15, 12)
SIZES = (1, 2, 4)


def planted(exponent: float, *, noise: float = 0.0, rng: random.Random | None = None, runs: int = 4,
            fixed: float = 0.0) -> dict[int, list[float]]:
    """c(n) = fixed + 3 * n^b, each run off by a factor of about ``noise``."""
    rng = rng or random.Random(0)
    return {size: [(fixed + 3 * size ** exponent) * math.exp(rng.gauss(0, noise) if noise else 0) for _ in range(runs)]
            for size in SIZES}


# -- the estimator -----------------------------------------------------


def test_planted_exponents_come_back_and_only_the_quadratic_cost_is_flagged() -> None:
    rng = random.Random(11)
    exact = growth.judge({f"n^{b}": planted(b) for b in (0, 1, 2)})
    noisy = growth.judge({f"n^{b}": planted(b, noise=.035, rng=rng) for b in (0, 1, 2)})
    for b in (0, 1, 2):
        for which in ("b", "b24"):
            assert exact[f"n^{b}"][which] == pytest.approx(b, abs=1e-9)
            assert noisy[f"n^{b}"][which] == pytest.approx(b, abs=.12)
    for verdicts in (exact, noisy):
        assert verdicts["n^2"]["verdict"] == growth.GROWS
        assert verdicts["n^0"]["verdict"] == growth.LINEAR_AT_MOST
        assert verdicts["n^1"]["verdict"] != growth.GROWS


def test_the_last_doubling_shows_a_quadratic_part_that_a_fixed_part_hides() -> None:
    """c = 15 + 3 n^2: over all sizes the slope is 0.90, over the last doubling 1.22."""
    row = growth.judge({"hidden": planted(2, fixed=15, noise=.02, rng=random.Random(5))})["hidden"]
    assert row["b"] < 1 < row["b24"] - 4 * row["b24_error"]
    assert row["verdict"] == growth.GROWS


def test_holm_keeps_the_chance_of_one_false_flag_in_a_report_below_the_level() -> None:
    """The hardest honest case: 20 costs that grow exactly like the data, 5 % noise, 400 reports.
    Without the correction about half of the reports would name one of them."""
    rng = random.Random(2024)
    reports, flagged, uncorrected = 400, 0, 0
    for _ in range(reports):
        rows = growth.judge({f"cost {i}": planted(1, noise=.05, rng=rng) for i in range(20)})
        flagged += any(row["verdict"] == growth.GROWS for row in rows.values())
        uncorrected += any(1 - growth.t_below((row["b"] - 1) / row["b_error"], row["freedom"]) < growth.LEVEL for row in rows.values())
    # Three standard errors of a share of 5 % in 400 reports are 3.3 %.
    assert flagged / reports <= growth.LEVEL + .033
    assert uncorrected / reports > .4


def test_flat_costs_with_noise_are_never_flagged() -> None:
    rng = random.Random(7)
    for _ in range(100):
        rows = growth.judge({f"flat {i}": planted(0, noise=.1, rng=rng) for i in range(20)})
        assert {row["verdict"] for row in rows.values()} == {growth.LINEAR_AT_MOST}


def test_the_estimators_statistics_match_known_values() -> None:
    # Student's t from printed tables: the value below which 95 % and 99.5 % lie.
    for freedom, share, value in ((1, .95, 6.314), (2, .95, 2.920), (3, .95, 2.353), (9, .95, 1.833), (9, .995, 3.250), (30, .95, 1.697)):
        assert growth.t_quantile(share, freedom) == pytest.approx(value, abs=6e-4)
        assert growth.t_below(value, freedom) == pytest.approx(share, abs=1e-4)
        assert growth.t_below(-value, freedom) == pytest.approx(1 - share, abs=1e-4)
    assert growth.holm({"a": .01, "b": .04, "c": .03}) == pytest.approx({"a": .03, "b": .06, "c": .06})


@pytest.mark.parametrize("costs", [{1: [1, 1], 2: [2, 2]}, {1: [1], 2: [2], 4: [4]}, {1: [1, 1], 2: [2, 0], 4: [4, 4]}])
def test_too_few_sizes_or_runs_and_impossible_costs_are_refused(costs) -> None:
    with pytest.raises(ValueError):
        growth.slopes(costs)


# -- the quiet window --------------------------------------------------


class Instant(selectors.DefaultSelector):
    """Lets a loop's sleeps pass at once: its clock moves by what it would have waited, and only so."""
    now = 0.0

    def select(self, timeout=None):
        self.now += max(0, timeout or 0)
        return super().select(0)


def run_instantly(work):
    selector = Instant()
    loop = asyncio.SelectorEventLoop(selector)
    loop.time = lambda: selector.now

    def inline(_executor, function, *args):
        """No clock passes while a thread works, so its work is done in place."""
        done = loop.create_future()
        done.set_result(function(*args))
        return done

    loop.run_in_executor = inline
    try:
        return loop.run_until_complete(work)
    finally:
        loop.close()


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps = 0

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps += 1
        self.now += seconds


async def warm(_log, timeout_s) -> None:
    assert timeout_s == bench_run.WARMUP_LIMIT_S


def test_the_quiet_window_starts_again_at_every_write_of_the_server() -> None:
    clock = FakeClock()
    writes = {1030: 1, 1100: 2}      # one after 30 s, one 20 s before the window would have ended

    def count(_log) -> int:
        return max((number for at, number in writes.items() if clock.now >= at), default=0)

    asyncio.run(settle(Path("unused"), quiet_s=90, warmup=warm, count=count, clock=clock, sleep=clock.sleep))
    assert clock.now == 1100 + 90


def test_a_server_that_never_rests_ends_the_wait() -> None:
    clock = FakeClock()
    with pytest.raises(TimeoutError):
        asyncio.run(settle(Path("unused"), quiet_s=90, warmup=warm, count=lambda _log: int(clock.now), clock=clock, sleep=clock.sleep))
    assert clock.sleeps == bench_run.QUIET_LIMIT_S


def test_the_servers_own_log_tells_its_writes(tmp_path: Path) -> None:
    log = tmp_path / "sp.log"
    assert bench_run.writes(log) == 0
    messages = ["views rebuilt: projects=1 tables=2", "task statistics warm", "catalogue version written"]
    log.write_text("".join(json.dumps({"ts": 1, "msg": message}) + "\n" for message in messages), encoding="utf-8")
    assert bench_run.writes(log) == 2


def stub_server(monkeypatch, journal: list, handler) -> None:
    """Put a stub in the place of the scratch server and its terminals; every request goes to ``handler``."""
    @asynccontextmanager
    async def server(work, _data, **options):
        journal.append(("server", options["start_attempts"], options["http_timeout_s"]))
        options["startup"].update(ready_monotonic=0.0, app_ready_from_launch_ms=5.0)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://127.0.0.1:1") as api:
            yield api, "", SimpleNamespace(pid=0)

    @contextmanager
    def terminals(_work, _data, _dirs, agents, *, spec, mux):
        async def output(*_args, **_options) -> None:
            raise AssertionError("no window here writes to a terminal")
        yield SimpleNamespace(expected_links={"tab": next(iter(agents))}, live_ids=("tab",), terminal_output=output, env={})

    async def verified(*_args) -> dict:
        return {}

    monkeypatch.setattr(profile_sample, "server", server)
    monkeypatch.setattr(profile_sample, "terminals", terminals)
    monkeypatch.setattr(profile_sample, "verify_published", verified)
    monkeypatch.setattr(profile_sample, "verify_tabs", lambda *_args: None)
    monkeypatch.setattr(profile_sample, "peak_rss_mib", lambda _pid: 1.0)


def test_nothing_is_asked_or_metered_before_the_quiet_window_has_passed(tmp_path: Path, monkeypatch) -> None:
    clock, journal, asked = FakeClock(), [], []

    def handler(request: httpx.Request) -> httpx.Response:
        journal.append(("request", clock.now))
        asked.append(request.url.path)
        return httpx.Response(200, json={"tabs": {}})

    def meter(_process) -> dict[str, float]:
        journal.append(("meter", clock.now))
        return {"cpu_s": len(journal)}

    stub_server(monkeypatch, journal, handler)
    made = bench_run.aimed(make_scaled(tmp_path / "w", 1, 7, shape=MINI_SHAPE))
    asks = profile_sample.ReplayWindow("reads", "ordinary", (1, [profile_replay.Event(0, 0, bench_run.WORK)]))
    sample = run_instantly(profile_sample.measure(
        tmp_path, tmp_path / "w", made, MINIATURE.runtime, windows=[asks], meter=meter, limits=bench_run.LIMITS,
        settle=partial(settle, quiet_s=90, warmup=warm, count=lambda _log: 0, clock=clock, sleep=clock.sleep)))
    assert journal[0] == ("server", bench_run.LIMITS.start_attempts, bench_run.LIMITS.http_s)
    assert [kind for kind, _ in journal[1:4]] == ["meter", "request", "meter"]
    assert all(at >= 1000 + 90 for _, at in journal[1:])
    assert sample["windows"]["reads"]["counts"][bench_run.WORK]["completed"] == 1
    assert asked[0] == f"/api/tasks/{made.task}/work"
    assert sample["windows"]["reads"]["server"]["cpu_s"] > 0


# -- how long a run waits ----------------------------------------------


def test_the_bench_passes_its_own_limits_down_and_the_profile_keeps_its_own(tmp_path: Path, monkeypatch) -> None:
    journal, passed = [], []

    async def replay(_api, name, **options) -> dict:
        passed.append((options["request_timeout_s"], options["capture_timeout_s"]))
        return {"last_turn_number": 1, "first": {}}

    stub_server(monkeypatch, journal, lambda _request: httpx.Response(200, json={"tabs": {}}))
    monkeypatch.setattr(profile_sample, "replay", replay)
    made = bench_run.aimed(make_scaled(tmp_path / "w", 1, 7, shape=MINI_SHAPE))
    asks = [profile_sample.ReplayWindow("reads", "ordinary")]
    for options in ({"limits": bench_run.LIMITS}, {}):
        asyncio.run(profile_sample.measure(tmp_path, tmp_path / "w", made, MINIATURE.runtime, windows=asks, **options))
    assert passed == [(90, 60), (None, 10)]
    assert journal == [("server", 3_000, 120), ("server", 600, 90)]


def test_a_requests_limit_is_the_callers_or_the_windows_own(monkeypatch) -> None:
    limits = []

    async def execute(_events, **options) -> dict:
        limits.append(options["request_timeout"])
        return {"missing": []}

    monkeypatch.setattr(profile_replay, "execute", execute)

    async def ask(name: str, **options) -> None:
        async with httpx.AsyncClient(base_url="http://127.0.0.1:1") as api:
            targets = profile_replay.Targets("", "", "", "", Path(), "", {}, None, "")
            await profile_replay.replay(api, name, targets=targets, started=0, **options)

    for name, options in (("ordinary", {}), ("peak", {}), ("cold", {}), ("ordinary", {"request_timeout_s": 90})):
        run_instantly(ask(name, **options))
    assert limits == [30, 30, 70, 90]


def test_a_captured_turn_is_waited_for_as_long_as_the_caller_says(tmp_path: Path) -> None:
    transcript = tmp_path / "chat.md"
    transcript.write_text("", encoding="utf-8")
    seconds = []

    async def never_published(**options) -> dict:
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: httpx.Response(200, json={"sessions": []})),
                                     base_url="http://127.0.0.1:1") as api:
            targets = profile_replay.Targets("", "", "", "", transcript, "", {}, None, "", initial_turns=0, capture_at=AT)
            result = await profile_replay.replay(api, "ordinary", targets=targets, request_timeout_s=90,
                                                 schedule=(1, [profile_replay.Event(0, 0, "capture")]), **options)
            seconds.append(asyncio.get_running_loop().time())
            return result

    for options in ({}, {"capture_timeout_s": bench_run.LIMITS.capture_s}):
        assert run_instantly(never_published(**options))["timed_out"] == {"capture": 1}
    assert seconds == [pytest.approx(10, abs=.5), pytest.approx(60, abs=.5)]      # of the test's own clock


def test_the_scratch_servers_client_takes_the_limit_it_is_given(tmp_path: Path, monkeypatch) -> None:
    taken = []

    def client(**options):
        taken.append(options["timeout"])
        raise ConnectionError("far enough")

    ended = SimpleNamespace(terminate=lambda: None, wait=lambda _timeout=None: 0)
    monkeypatch.setattr(terminal_poll.subprocess, "Popen", lambda *_args, **_options: ended)
    monkeypatch.setattr(terminal_poll.httpx, "AsyncClient", client)

    async def start(**options) -> None:
        async with terminal_poll.server(tmp_path, tmp_path, **options):
            pass

    for options in ({}, {"http_timeout_s": 120}):
        with pytest.raises(ConnectionError):
            asyncio.run(start(**options))
    assert taken == [90, 120]


# -- what a run asks and writes ----------------------------------------


def test_every_window_asks_for_a_tasks_work_and_the_first_asks_every_route_and_changes_nothing() -> None:
    chosen = bench_run.windows()
    assert [window.name for window in chosen] == ["reads", "ordinary", "peak"]
    for window in chosen:
        seconds, events = window.schedule
        assert seconds == 90 and all(0 <= event.offset_s < seconds for event in events)
        assert sum(event.operation == bench_run.WORK for event in events) == bench_run.ASKS >= bench_run.MIN_CALLS
    reads, ordinary = ({event.operation for event in window.schedule[1]} for window in chosen[:2])
    assert len({*ultramarts.POLL_CALLS, *ultramarts.PAGE_CALLS} & reads) == 19 + 20
    assert not reads & set(profile_replay.WRITES)
    assert {"capture", "message_send"} <= ordinary


def test_every_captured_turn_adds_one_line_in_the_hooks_format_to_its_own_log(tmp_path: Path) -> None:
    made = bench_run.aimed(make_scaled(tmp_path / "w", 2, 7, shape=MINI_SHAPE))
    logs = {agent: work_log(made, agent) for agent in made.agents}
    before = {agent: log.read_bytes() for agent, log in logs.items() if log.exists()}
    first = made.turns[made.agent]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"sessions": [{"agent_id": made.agent, "matches": 1, "project": made.project}]})

    async def replay() -> dict:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://127.0.0.1:1") as api:
            targets = profile_replay.Targets(
                project=made.project, agent=made.agent, recipient="", task=made.task, transcript=made.transcript, pane="",
                expected_links={}, terminal_output=None, session_id=made.session_id, initial_turns=first,
                capture_at=made.at, on_capture=turn_stamper(made, made.agent))
            events = [profile_replay.Event(number, 0, "capture", number=number) for number in range(5)]
            return await profile_replay.replay(api, "ordinary", targets=targets, schedule=(5, events))

    result = run_instantly(replay())
    assert result["counts"]["capture"]["completed"] == 5
    assert result["last_turn_number"] == first + 5
    after = {agent: log.read_bytes() for agent, log in logs.items() if log.exists()}
    assert {agent for agent in after if after[agent] != before.get(agent)} == {made.agent}
    old, new = before[made.agent], after[made.agent]
    assert new.startswith(old)
    lines = [json.loads(line) for line in new[len(old):].decode().splitlines()]
    assert [line["turn"] for line in lines] == list(range(first + 1, first + 6))
    # The hook's own stamp of that repository, with a file nobody committed.
    repository = made.project_dirs[made.project]
    before = capture._dirty_baseline(str(repository))
    (repository / "new.py").write_text("one\ntwo\n", encoding="utf-8")
    real = capture.work_stamp(str(repository), before=before)
    assert real["dirty"]["files"] == 1 and real["dirty_changed"] == ["new.py"]
    for line in lines:
        assert list(line) == ["turn", "at", *real, "touched", "started", "commit_calls"]   # as _stamp_work puts it together
        assert line["head"] == real["head"] and list(line["dirty"]) == list(real["dirty"])
        assert list(real["dirty"]["paths"][0]) in [list(file) for file in line["dirty"]["paths"]]
    # And the server reads them as that turn's work.
    stamps = gitwork.read_stamps(made.transcript)
    assert [stamps[line["turn"]] for line in lines] == lines
    assert made.transcript.read_text(encoding="utf-8").count("## Turn ") == first + 5


def test_the_chat_asked_for_has_the_same_shape_at_every_size(tmp_path: Path) -> None:
    shapes = set()
    for scale in SIZES:
        made = bench_run.aimed(make_scaled(tmp_path / f"x{scale}", scale, 7, shape=MINI_SHAPE))
        assert (made.agent, *pinned(made, 1)[0][1:]) == pinned(made, 1)[0]
        assert made.transcript.is_file() and len(made.agents) == scale * MINI_SHAPE.chats
        shapes.add((made.turns[made.agent], work_log(made, made.agent).stat().st_size))
        # The session the replay asks for is that chat's own, as the server's parser names it.
        assert made.session_id in {row.id for row in sessions.derive_sessions([(made.project, made.agent, made.transcript)], 30)}
    (_, size), = shapes
    assert size == max(MINI_SHAPE.work_bytes)


# -- the bench as a whole ----------------------------------------------


def stub_run(slow: str = "", trouble: str = "", late: dict[str, int] | None = None):
    """A run that makes a small folder and answers with planted times; ``slow`` costs four times more per
    doubling. ``late`` names a request and the size from which one of its calls outlasts the limit: the calls
    that did end are fast ones."""
    async def run(_tree, folder: Path, scale: int, *, bench, seed, at) -> dict:
        folder.mkdir()
        (folder / "data.txt").write_text(f"{scale} {seed} {at}", encoding="utf-8")
        rng = random.Random(f"{seed}-{folder.name}")
        flat = {route: {"p50": 20 * rng.gauss(1, .02)} for route in ("tabs", "sessions", "task_work")}
        if slow:
            flat[slow]["p50"] *= scale ** 2
        ended = {route: 1 for route, size in (late or {}).items() if scale >= size}
        missing = [trouble] * bool(trouble) + [f"{route}: TimeoutError: " for route in ended]
        return {"windows": {"reads": {"latency_ms": flat, "counts": {route: {"completed": 9} for route in flat}, "timed_out": ended,
                                      "server": {"cpu_s": 2.0 * scale}, "violations": [], "missing": missing}},
                "startup": {"app_ready_from_launch_ms": 100.0 * scale}, "server_peak_rss_mib": 50.0, "pinned": (4, 40_000),
                "machine_load": 1.0}
    return run


def bench(out: Path, **options) -> dict:
    out.mkdir()
    return run_bench(out, out, seed=7, at=AT, say=lambda _line: None, **options)


def test_a_planted_quadratic_request_turns_the_bench_red_and_names_it(tmp_path: Path) -> None:
    report = bench(tmp_path / "slow", run=stub_run("task_work"))
    verdicts = {name: row["verdict"] for name, row in report["growth"].items()}
    assert report["verdict"] == verdicts.pop("reads task_work ms") == growth.GROWS
    assert verdicts.pop("reads server cpu_s") != growth.GROWS      # exactly as fast as the data
    assert set(verdicts.values()) == {growth.LINEAR_AT_MOST} and len(verdicts) == 2
    assert any("task_work" in line and growth.GROWS in line for line in bench_run.table(report))
    assert bench(tmp_path / "flat", run=stub_run())["verdict"] != growth.GROWS


def test_a_run_with_a_wrong_or_missing_answer_proves_nothing_but_keeps_its_table(tmp_path: Path) -> None:
    report = bench(tmp_path / "bad", run=stub_run("task_work", trouble="tabs: WrongPayload: another tab"))
    assert report["verdict"] == growth.NOT_PROVEN and report["reason"]
    assert "x4 round 2: reads: tabs: WrongPayload: another tab" in report["problems"]
    assert report["growth"] == bench(tmp_path / "good", run=stub_run("task_work"))["growth"]
    assert report["growth"]["reads task_work ms"]["verdict"] == growth.GROWS
    for expected in (report["problems"][0], "reads task_work ms"):
        assert any(expected in line for line in bench_run.table(report))
    short = bench(tmp_path / "short", run=stub_run(), rounds=1)
    assert short["verdict"] == growth.NOT_PROVEN and not short["growth"] and len(short["not_judged"]) == 4
    assert bench(tmp_path / "mini", run=stub_run("tabs"), bench=MINIATURE)["verdict"] == growth.NOT_PROVEN


def test_a_request_that_timed_out_is_named_and_never_judged_by_its_limit(tmp_path: Path) -> None:
    """The limit in its place would read 20, 90 000 and 90 000 ms: a last doubling of slope 0."""
    whole = bench(tmp_path / "whole", run=stub_run("task_work"))
    report = bench(tmp_path / "late", run=stub_run("task_work", late={"sessions": 2}))
    # Nor does the run's own record hold a number for it, neither the limit nor the fast calls' median.
    assert {("reads sessions ms" in run["costs"], run["scale"]) for run in report["runs"]} == {(True, 1), (False, 2), (False, 4)}
    assert report["not_judged"] == {"reads sessions ms": {"reason": bench_run.TIMED_OUT, "scales": [2, 4]}}
    judged = {name: row["verdict"] for name, row in report["growth"].items()}
    assert judged == {name: row["verdict"] for name, row in whole["growth"].items() if name != "reads sessions ms"}
    assert judged["reads task_work ms"] == growth.GROWS and judged["reads tabs ms"] == growth.LINEAR_AT_MOST
    assert report["verdict"] == growth.NOT_PROVEN and len(report["problems"]) == 2 * 4
    first = bench_run.table(report)[1]
    assert first.startswith("reads sessions ms") and first.endswith("timed out at 2x, 4x")
    # A write that was not seen in time is a problem of the run, not a cost of its own.
    assert not bench(tmp_path / "capture", run=stub_run(late={"capture": 1}))["not_judged"]


def test_one_unmeasured_run_does_not_cost_a_request_its_verdict(tmp_path: Path) -> None:
    runs = bench(tmp_path / "all", run=stub_run("task_work"))["runs"]
    del runs[0]["costs"]["reads task_work ms"]            # x1 round 1: too few calls ended
    report = bench_run.assess(runs, SIZES)
    assert report["growth"]["reads task_work ms"]["verdict"] == growth.GROWS and not report["not_judged"]
    for run in runs[3:]:
        run["costs"].pop("reads tabs ms")
    assert bench_run.assess(runs, SIZES)["not_judged"] == {
        "reads tabs ms": {"reason": "fewer than two measured runs", "scales": [1, 2, 4]}}


def test_the_same_seed_and_times_give_the_same_report(tmp_path: Path) -> None:
    first, second = (bench(tmp_path / name, run=stub_run("tabs")) for name in ("one", "two"))
    assert first == second == json.loads((tmp_path / "one" / "report.json").read_text(encoding="utf-8"))
    assert (tmp_path / "one" / "report.json").read_bytes() == (tmp_path / "two" / "report.json").read_bytes()
    assert bench(tmp_path / "three", run=stub_run("tabs"), bench=bench_run.Bench(MINI_SHAPE, MINIATURE.runtime, 90))["runs"] == first["runs"]
    assert [(run["round"], run["scale"]) for run in first["runs"]][:6] == [(1, 1), (1, 2), (1, 4), (2, 4), (2, 2), (2, 1)]


# -- nothing is deleted ------------------------------------------------


def test_the_folders_of_a_run_stay_and_are_named_in_the_report(tmp_path: Path) -> None:
    out = tmp_path / "kept"
    report = bench(out, run=stub_run(), rounds=2)
    assert report["folders"] == ["x1-r1", "x2-r1", "x4-r1", "x4-r2", "x2-r2", "x1-r2"]
    assert all((out / name / "data.txt").is_file() for name in report["folders"])
    assert sorted(path.name for path in out.iterdir()) == sorted([*report["folders"], "report.json"])


@pytest.mark.parametrize("failure", [RuntimeError("the server ended"), KeyboardInterrupt()])
def test_a_failed_run_ends_the_bench_and_its_folder_is_named_too(tmp_path: Path, failure) -> None:
    measured = stub_run()

    async def fails(tree, folder: Path, scale: int, **options) -> dict:
        # The folder is on record before the run starts: a killed bench cannot name it any more.
        assert json.loads((tmp_path / "f" / "report.json").read_text(encoding="utf-8"))["folders"][-1] == folder.name
        sample = await measured(tree, folder, scale, **options)
        if scale == 2:
            raise failure
        return sample

    report = bench(tmp_path / "f", run=fails)
    assert report["folders"] == ["x1-r1", "x2-r1"] and all((tmp_path / "f" / name).is_dir() for name in report["folders"])
    assert report["verdict"] == growth.NOT_PROVEN and report["error"].startswith(f"x2-r1: {type(failure).__name__}")
    assert len(report["runs"]) == 1 and any(report["error"] in line for line in bench_run.table(report))
    assert report == json.loads((tmp_path / "f" / "report.json").read_text(encoding="utf-8"))


def deleting_calls(source: str) -> set[str]:
    """``remove`` counts on ``os`` only: a list has one too."""
    named = {ast.unparse(node) if getattr(node, "attr", "") == "remove" else getattr(node, "attr", getattr(node, "id", ""))
             for node in ast.walk(ast.parse(source))}
    return named & {"rmtree", "unlink", "os.remove", "removedirs", "rmdir", "truncate", "TemporaryDirectory", "NamedTemporaryFile"}


def test_a_run_gives_the_terminals_a_folder_that_stays_and_the_server_the_whole_wait(tmp_path: Path, monkeypatch) -> None:
    """profile_fixture_runtime removes a socket folder of its own making; the bench's lies in the run's folder."""
    given = {}

    async def measure(tree, work, dataset, runtime, **options) -> dict:
        given.update(options, tree=tree, work=work, dataset=dataset, runtime=runtime)
        options["on_capture"](99, AT)      # a turn of the run must not change the shape it reports
        return {"windows": {}}

    monkeypatch.setattr(bench_run, "measure", measure)
    sample = asyncio.run(bench_run.one_run(tmp_path, tmp_path / "x2", 2, bench=MINIATURE, seed=7, at=AT))
    assert given["mux"].is_dir() and given["mux"].parent == given["work"] == tmp_path / "x2"
    assert given["limits"] is bench_run.LIMITS and given["settle"].keywords == {"quiet_s": MINIATURE.quiet_s}
    assert not termlib.rows(given["dataset"].data)     # its tabs are the live ones that come with the server
    assert given["runtime"].live_count == 2 * MINIATURE.runtime.live_count
    turns, size = sample["pinned"]
    assert size == max(MINI_SHAPE.work_bytes) < pinned(given["dataset"], 1)[0][2] and turns == given["dataset"].turns[given["dataset"].agent]


def test_a_job_with_too_little_memory_for_the_largest_size_is_refused_before_it_starts() -> None:
    assert "VERIFY_NEED_MIB" in bench_run.memory_short({"memory.max": str(4 * 2 ** 30)})
    for enough in ({"memory.max": str(10 * 2 ** 30)}, {"memory.max": "max"}, {}):
        assert not bench_run.memory_short(enough)


def test_no_deleting_call_in_the_runner_or_in_what_it_makes_folders_with() -> None:
    for name in ("bench_run", "growth", "bench_data", "profile_sample", "profile_replay", "profile_data"):
        assert not deleting_calls((PERF / f"{name}.py").read_text(encoding="utf-8")), name
    assert deleting_calls("import os, shutil\nshutil.rmtree('x'); os.remove('y'); [].remove('z')") == {"rmtree", "os.remove"}
    assert not deleting_calls(Path(__file__).read_text(encoding="utf-8"))
