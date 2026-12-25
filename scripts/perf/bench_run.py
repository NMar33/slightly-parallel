"""Run the 1x / 2x / 4x bench on one checkout: which requests cost more than the data grew?

    VERIFY_NEED_MIB=10240 python3 scripts/verify.py queue --timeout 14400 -- \
      backend/.venv/bin/python scripts/perf/bench_run.py /path/to/checkout OUT [--rounds 4] [--seed 7]
    backend/.venv/bin/python scripts/perf/bench_run.py . OUT --miniature      (does it work at all, minutes)

Each round makes a new data folder of every size (bench_data), starts a scratch
server on it with live terminals (profile_sample), waits for the start-up work
and then for QUIET_S seconds in which the server writes nothing, and replays
three windows of 90 seconds: the reads alone, an ordinary and a busy one. In
all of them /api/tasks/{id}/work is asked too, and among the reads every route
of POLLS and PAGES. A captured turn also adds its line to the chat's
work.jsonl, as the capture hook does. The chat asked for has the same shape at
every size (bench_data.pinned).

The cost of a request is its median in one window of one run. growth.judge says
which costs grow faster than the data. OUT/report.json holds every number.

A full run of 4 rounds takes hours and writes 13 to 15 GB. It is started only in
a quiet window agreed beforehand. At 4x the server alone takes over 5 GB, hence
the memory asked for.

A request that timed out in any run is not judged: its time is longer than the
limit by an unknown amount, and the limit put in its place would flatten the
slope of the very cost that grows most. It is named first, with its sizes.

Nothing is deleted: the folders of a run, measured or failed, stay under OUT and
are named in the report, for the caller to dispose of.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import shutil
import sys
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

import psutil
from bench_data import DEFAULT_SHAPE, MINI_SHAPE, Shape, make_scaled, pinned, plan, resize, turn_stamper
from compare import log_rows, wait_for_warmup
from daily import write_json
from growth import GROWS, LINEAR_AT_MOST, NOT_PROVEN, judge
from profile_compare import checkout_revision, measurement_environment, require_checkout
from profile_data import SEED, SeededProfile, chatstore
from profile_fixture_runtime import DEFAULT_RUNTIME, MINI_RUNTIME, RuntimeSpec
from profile_replay import NON_HTTP, WINDOWS, Event, mini_plan, plan_reads
from profile_replay import plan as plan_window
from profile_sample import Limits, ReplayWindow, measure

from backend import app_settings, sessions

SCALES = (1, 2, 4)
ROUNDS = 4
#: Longer than the 60 s after which the server writes its catalogue to disk (disk_catalogue.QUIET_S).
QUIET_S = 90
QUIET_LIMIT_S = 900
WARMUP_LIMIT_S = 600
#: A request may take three times what it may elsewhere: a slow one is what the bench is for.
LIMITS = Limits(start_attempts=3_000, request_s=90, capture_s=60, http_s=120)
TIMED_OUT = "timed out"
WORK = "GET /api/tasks/{task}/work"
#: The routes whose work backend/tests/test_core_volume.py counts at two sizes; here they are timed. One
#: list for both once that test is in master: until then a change there is made here as well.
POLLS = tuple(f"GET /api/{path}" for path in (
    "terminal/tabs", "terminal/sessions", "terminal/sessions?fresh=true", "terminal/limit", "terminal/usage",
    "terminal/restore", "terminal/state", "terminal/services", "terminal/groups", "terminal/drafts",
    "terminal/sessions/{tab}/excerpts", "agents/{agent}/membership", "agents/ping-status", "messages/waiting",
    "sessions?agent_id={agent}", "time/running", "time/summary", "usage/limits", "health"))
PAGES = tuple(f"GET /api/{path}" for path in (
    "boards", "tasks?project={project}&limit=2000", "tasks/lanes?project={project}",
    "tasks/mentions/summary?project={project}", "tasks/status-since?project={project}",
    "tasks/notes/summary?project={project}", "tasks/evidence/summary?project={project}",
    "tasks/links?project={project}", "snapshot", "sessions?limit=100", "agents/profiles?project={project}",
    "agents/links?project={project}", "agents/groups?project={project}", "agents/{agent}/profile", "agent/{agent}",
    "project/{project}", "projects/folders", "tasks/timeline?project={project}&window=7d&limit=0",
    "tasks/mentions/by-agent?project={project}", "time-entries?project={project}&limit=1000"))
ASKS = 3
#: A median of fewer calls says little; such a cost is named, not judged.
MIN_CALLS = 3
REPORT = "report.json"
#: The server's peak at 4x (5.2 GB), its 140 live terminals and this process.
NEEDED_BYTES = 8 * 2**30
#: Log lines of the server's own writes.
WRITING = ("views rebuilt", "catalogue version written")


@dataclass(frozen=True)
class Bench:
    """What one bench runs: the shape of 1x, its terminals and how long it waits."""
    shape: Shape
    runtime: RuntimeSpec
    quiet_s: float
    miniature: bool = False


FULL = Bench(DEFAULT_SHAPE, DEFAULT_RUNTIME, QUIET_S)
MINIATURE = Bench(MINI_SHAPE, MINI_RUNTIME, 5, miniature=True)


# -- one run ------------------------------------------------------------


def runtime_at(spec: RuntimeSpec, scale: int) -> RuntimeSpec:
    """The terminals of ``scale`` such folders."""
    claude, codex, opencode = (count * scale for count in spec.client_families)
    return replace(spec, live_count=spec.live_count * scale, ended_count=spec.ended_count * scale,
                   shell_count=spec.shell_count * scale, client_families=(claude, codex, opencode))


def aimed(made: SeededProfile) -> SeededProfile:
    """The dataset with the pinned chat first: the replay asks for the first chat, writes to it and
    counts its turns, and a chat taken by its place in the list has another length at every size."""
    agent = pinned(made, 1)[0][0]
    project = made.agents[agent]
    transcript = chatstore.folder(made.data, project, agent) / "chat.md"
    gap = int(app_settings.load(made.data).get("sessions.gap_minutes", 30))
    longest = max(sessions.derive_sessions([(project, agent, transcript)], gap), key=lambda row: row.turns_n)
    return replace(made, agents={agent: project, **made.agents}, session_id=longest.id,
                   project_dirs={project: made.project_dirs[project], **made.project_dirs})


def asks(routes: Sequence[str], seconds: float, times: int) -> list[Event]:
    """Every route in its turn, ``times`` over, spread evenly over the window."""
    step = seconds / (len(routes) * times)
    offsets = [step * (index + .5) for index in range(len(routes) * times)]
    return [Event(offset, int(offset // 60), route, number=index)
            for index, (offset, route) in enumerate(zip(offsets, [*routes] * times, strict=True))]


def windows(miniature: bool = False) -> tuple[ReplayWindow, ...]:
    """The reads alone with every route asked for, then the ordinary and the busy window."""
    chosen = []
    for name, source, events, routes in (
            ("reads", "ordinary", plan_reads("ordinary"), (WORK, *POLLS, *PAGES)),
            ("ordinary", "ordinary", plan_window("ordinary"), (WORK,)), ("peak", "peak", plan_window("peak"), (WORK,))):
        seconds = float(WINDOWS[source].duration)
        if miniature:
            seconds, events = mini_plan()
        asked = asks(routes, seconds, 1 if miniature else ASKS)
        chosen.append(ReplayWindow(name, source, (seconds, [*events, *asked])))
    return tuple(chosen)


def writes(log: Path) -> int:
    """How often the server has published or written its catalogue so far."""
    return sum(str(row.get("msg", "")).startswith(WRITING) for row in log_rows(log)) if log.exists() else 0


async def settle(log: Path, *, quiet_s: float, warmup: Callable[..., Awaitable] = wait_for_warmup,
                 count: Callable[[Path], int] = writes, clock: Callable[[], float] | None = None,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
    """Return once the start-up work is done and ``quiet_s`` seconds have passed without a write."""
    clock = clock or asyncio.get_running_loop().time
    await warmup(log, timeout_s=WARMUP_LIMIT_S)
    seen, since = count(log), clock()
    for _ in range(QUIET_LIMIT_S):
        if clock() - since >= quiet_s:
            return
        await sleep(1)
        if (now := count(log)) != seen:
            seen, since = now, clock()
    raise TimeoutError(f"the scratch server had no {quiet_s:g} quiet seconds")


def meter(process: psutil.Process) -> dict[str, float]:
    """The server's processor time, and what it read where the system counts that (Linux)."""
    spent = process.cpu_times()
    row = {"cpu_s": spent.user + spent.system}
    read = getattr(process.io_counters(), "read_chars", None) if hasattr(process, "io_counters") else None
    return row if read is None else {**row, "read_mb": read / 1e6}


async def one_run(tree: Path, folder: Path, scale: int, *, bench: Bench, seed: int, at: datetime) -> dict:
    """Make the data, start the server, wait for quiet, replay the windows."""
    load = psutil.getloadavg()[0]
    # The terminals come with the server; the folder's own sleeping tabs would only double them.
    made = aimed(make_scaled(folder, scale, seed, at=at, shape=replace(bench.shape, tabs=0)))
    agent, chat = made.agent, pinned(made, 1)[0][1:]   # its shape before the captured turns
    mux = folder / "mux"
    mux.mkdir()
    sample = await measure(
        tree, folder, made, runtime_at(bench.runtime, scale), windows=windows(bench.miniature),
        settle=partial(settle, quiet_s=bench.quiet_s), meter=meter, on_capture=turn_stamper(made, agent),
        limits=LIMITS, mux=mux)
    return {**sample, "pinned": chat, "machine_load": load}


# -- the bench ----------------------------------------------------------


def costs_of(sample: Mapping) -> dict[str, float]:
    """Every cost of one run: a request's median by window, and what the server itself spent there."""
    costs = {}
    for name, window in sample["windows"].items():
        for route, latency in window["latency_ms"].items():
            if route not in window["timed_out"] and window["counts"][route]["completed"] >= MIN_CALLS:
                costs[f"{name} {route} ms"] = latency["p50"]
        for field, value in window.get("server", {}).items():
            costs[f"{name} server {field}"] = value
    return {name: value for name, value in costs.items() if value > 0}


def timed_out(sample: Mapping) -> list[str]:
    """The costs with a request that did not end within the limit. The median of those that did is no
    measure of them either."""
    return [f"{name} {route} ms" for name, window in sample["windows"].items()
            for route in window["timed_out"] if route not in NON_HTTP]


def problems_of(sample: Mapping) -> list[str]:
    return [f"{name}: {problem}" for name, window in sample["windows"].items()
            for problem in (*window["violations"], *window["missing"])]


def order(rounds: int, scales: Sequence[int]) -> list[tuple[int, int]]:
    """Up, down, up, down: a machine that drifts during the night weighs on every size alike."""
    return [(turn, scale) for turn in range(1, rounds + 1) for scale in sorted(scales, reverse=turn % 2 == 0)]


def assess(runs: Sequence[Mapping], scales: Sequence[int]) -> dict:
    """A verdict on every cost with two measured runs of every size, whatever befell the others. With a
    problem in any run the report as a whole proves nothing."""
    problems = [f"x{run['scale']} round {run['round']}: {problem}" for run in runs for problem in run["problems"]]
    late: dict[str, set[int]] = {}
    for run in runs:
        for name in run["timed_out"]:
            late.setdefault(name, set()).add(run["scale"])
    not_judged = {name: {"reason": TIMED_OUT, "scales": sorted(sizes)} for name, sizes in sorted(late.items())}
    by_size = {}
    for name in sorted({name for run in runs for name in run["costs"]} - set(late)):
        measured = {scale: [run["costs"][name] for run in runs if run["scale"] == scale and name in run["costs"]]
                    for scale in scales}
        if short := [scale for scale, values in measured.items() if len(values) < 2]:
            not_judged[name] = {"reason": "fewer than two measured runs", "scales": short}
        else:
            by_size[name] = measured
    growth = judge(by_size)
    found = {row["verdict"] for row in growth.values()}
    verdict, reason = next((verdict for verdict in (GROWS, NOT_PROVEN) if verdict in found), LINEAR_AT_MOST), ""
    if problems:
        verdict, reason = NOT_PROVEN, "a run was incomplete or answered wrongly"
    elif not growth:
        verdict, reason = NOT_PROVEN, "needs two complete runs of every size"
    return {"verdict": verdict, "reason": reason, "problems": problems, "growth": growth, "not_judged": not_judged}


def run_bench(tree: Path, out: Path, *, bench: Bench = FULL, scales: Sequence[int] = SCALES, rounds: int = ROUNDS,
              seed: int = SEED, at: datetime, run: Callable[..., Coroutine[Any, Any, dict]] = one_run,
              revision: str = "", say: Callable[[str], None] = partial(print, flush=True)) -> dict:
    """Every size in every round, each on a new folder. The report is saved before and after each run and
    names every folder made so far, so that a killed bench leaves none unnamed. A failed run ends it."""
    report: dict = {"revision": revision, "seed": seed, "at": at.isoformat(), "scales": list(scales), "rounds": rounds,
                    "quiet_s": bench.quiet_s, "miniature": bench.miniature, "folders": [], "error": "", "runs": [],
                    **assess([], scales)}
    for turn, scale in order(rounds, scales):
        name = f"x{scale}-r{turn}"
        report["folders"].append(name)
        write_json(out / REPORT, report)
        try:
            sample = asyncio.run(run(tree, out / name, scale, bench=bench, seed=seed, at=at))
        except (Exception, KeyboardInterrupt) as error:  # noqa: BLE001 - the report outlives a failed run and names its folder
            report.update(error=f"{name}: {type(error).__name__}: {error}", verdict=NOT_PROVEN, reason="a run failed")
            break
        report["runs"].append({"scale": scale, "round": turn, "costs": costs_of(sample), "timed_out": timed_out(sample),
                               "problems": problems_of(sample), "startup": sample["startup"], "pinned": list(sample["pinned"]),
                               "server_peak_rss_mib": sample["server_peak_rss_mib"], "machine_load": sample["machine_load"]})
        report.update(assess(report["runs"], scales))
        say(f"x{scale} round {turn}: {len(report['runs'][-1]['costs'])} costs, {len(report['runs'][-1]['problems'])} problems")
    if bench.miniature and not report["error"]:
        report.update(verdict=NOT_PROVEN, reason="a miniature checks that the bench runs, not what anything costs")
    write_json(out / REPORT, report)
    return report


def memory_short(limits: Mapping[str, str]) -> str:
    """Why this job's memory limit is too small for a full bench, or nothing. A job over its limit is
    killed at once, in the middle of a night, with its folder left unmarked."""
    limit = limits.get("memory.max", "")
    if limit.isdecimal() and int(limit) < NEEDED_BYTES:
        return f"4x needs {NEEDED_BYTES / 2**30:.0f} GiB and this job may take {int(limit) / 2**30:.1f}: set VERIFY_NEED_MIB"
    return ""


def table(report: Mapping) -> list[str]:
    lines = [f"{'cost':72} {'b':>6} {'+-':>5} {'b24':>6} {'+-':>5}  verdict"]
    others = 0
    for name, row in report["not_judged"].items():
        if row["reason"] == TIMED_OUT:
            lines.append(f"{name:72} not judged: {TIMED_OUT} at {', '.join(f'{scale}x' for scale in row['scales'])}")
        else:
            others += 1
    for name, row in sorted(report["growth"].items(), key=lambda item: -item[1]["b24"]):
        lines.append(f"{name:72} {row['b']:6.2f} {row['b_error']:5.2f} {row['b24']:6.2f} {row['b24_error']:5.2f}  {row['verdict']}")
    if others:
        lines.append(f"{others} costs not judged: fewer than two measured runs of some size")
    lines += [*report["problems"], *filter(None, [report["error"]])]
    return [*lines, f"{report['verdict']}{': ' + report['reason'] if report['reason'] else ''}"]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("tree", type=Path, help="a clean checkout; its server is measured")
    parser.add_argument("out", type=Path, help="a new folder; keep its path short, tmux sockets lie under it")
    parser.add_argument("--rounds", type=int, default=ROUNDS)
    parser.add_argument("--seed", type=int, default=SEED)
    parser.add_argument("--miniature", action="store_true", help="three chats a size: checks that the bench runs")
    args = parser.parse_args(argv)
    if sys.platform != "linux":
        parser.error("the scratch terminals need Linux")
    bench = MINIATURE if args.miniature else FULL
    if not args.miniature and not os.environ.get("VERIFY_HUB_SLOT"):
        parser.error("a full bench runs through scripts/verify.py queue")
    if not args.miniature and (short := memory_short(measurement_environment()["limits"])):
        parser.error(short)
    if args.rounds < 1:
        parser.error("--rounds must be positive")
    tree, out = args.tree.resolve(), args.out.resolve()
    if out.exists() and any(out.iterdir()):
        parser.error(f"{out} is not empty; name a new folder")
    out.mkdir(parents=True, exist_ok=True)
    needed = args.rounds * sum(plan(resize(bench.shape, **{name: count for name, count in bench.shape.parts(scale).items()
                                                          if name != "tabs"}), 0)["bytes"] for scale in SCALES)
    if shutil.disk_usage(out).free < needed * 1.2:
        parser.error(f"the runs write about {needed / 1e9:.1f} GB, more than the disk has to spare")
    sha = checkout_revision(tree)
    require_checkout(tree, sha, "measured")
    # An hour ago on the hour: inside every page's last hours, and the same for every run.
    at = datetime.now().replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
    report = run_bench(tree, out, bench=bench, rounds=args.rounds, seed=args.seed, at=at, revision=sha)
    require_checkout(tree, sha, "measured")
    print("\n".join(table(report)))
    return {GROWS: 1, NOT_PROVEN: 2}.get(report["verdict"], 0)


if __name__ == "__main__":
    raise SystemExit(main())
