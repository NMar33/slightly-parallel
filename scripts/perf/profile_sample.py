"""Generate and replay one disposable synthetic profile against a checkout (Linux)."""
import asyncio
import math
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

import psutil
from compare import peak_rss_mib, request
from profile_data import (
    DEFAULT_PROFILE,
    MINI_PROFILE,
    SEED,
    SeededProfile,
    seed_data,
    verify_published,
)
from profile_fixture_runtime import DEFAULT_RUNTIME, MINI_RUNTIME, RuntimeSpec, seed_git, terminals
from profile_replay import (
    CAPTURE_READBACK_TIMEOUT_S,
    Event,
    Targets,
    replay,
    summarize,
)
from profile_support import REBUILD_TABLES, read_records, verify_tabs
from terminal_poll import (
    HEALTH_CHECK_ATTEMPTS,
    HTTP_TIMEOUT_S,
    app_settings,
    server,
)

# isort: split
from backend import ultralog
from backend.logbook import log_files


def telemetry(directory, windows, ready_wall):
    segments = [segment.path for segment in ultralog.segments(directory)]
    errors = Counter()
    ready = {}
    rows = {name: {"http_completed": 0, "publications": 0, "tables": 0} for name in windows}
    for segment in segments:
        for row in read_records(segment, errors):
            at = row["ts"]
            message = row.get("message", "")
            if row.get("kind") == "log" and isinstance(message, str):
                if message.startswith("git logs warm:"):
                    ready.setdefault("git_ready_ms", (at - ready_wall) * 1000)
                elif message == "task statistics warm":
                    ready.setdefault("analytics_ready_ms", (at - ready_wall) * 1000)
            for name, (start, end) in windows.items():
                if start <= at < end:
                    if row.get("kind") == "request" and row.get("complete") is True:
                        rows[name]["http_completed"] += 1
                    if row.get("kind") == "log" and isinstance(message, str) and message.startswith("views rebuilt:"):
                        rows[name]["publications"] += 1
                        tables = REBUILD_TABLES.search(message)
                        if tables:
                            rows[name]["tables"] += int(tables.group(1))
    durations: dict[str, list[float]] = {name: [] for name in windows}
    regular_errors = Counter()
    # Every file of the server's log, archives included: the list every reader uses.
    for file in log_files(directory.parent / "sp.log"):
        for row in read_records(file, regular_errors):
            message, ms = row.get("msg"), row.get("ms")
            if not (isinstance(message, str) and message.startswith("views rebuilt:")
                    and isinstance(ms, (int, float)) and not isinstance(ms, bool) and math.isfinite(ms) and ms >= 0):
                continue
            for name, (start, end) in windows.items():
                if start <= row["ts"] < end:
                    durations[name].append(ms)
    published = {}
    for name, values in durations.items():
        latency = summarize(values) if values else {"p50": None, "p95": None, "max": None}
        published[name] = {
            **rows[name],
            "publication_latency_ms": {**latency, "n": len(values),
                                       "complete": bool(values) and len(values) == rows[name]["publications"]
                                       and not regular_errors and not errors},
        }
    return {"windows": published, "readiness": ready, "segments": len(segments),
            "invalid_records": sum(errors.values()), "regular_log_errors": sum(regular_errors.values())}


class ReplayWindow(NamedTuple):
    """One measured window: its name in the result, the replay window it draws
    from, and arrivals of its own when it does not follow that window's plan."""
    name: str
    source: str
    schedule: tuple[float, Sequence[Event]] | None = None


class Limits(NamedTuple):
    """How long a run waits: for the server to start, for one request (None: the
    window's own limit), for a captured turn to be published, for the HTTP client."""
    start_attempts: int = HEALTH_CHECK_ATTEMPTS
    request_s: float | None = None
    capture_s: float = CAPTURE_READBACK_TIMEOUT_S
    http_s: float = HTTP_TIMEOUT_S


SAMPLE_LIMITS = Limits()
SAMPLE_WINDOWS = tuple(ReplayWindow(name, name) for name in ("cold", "ordinary", "peak"))


async def sample(tree: Path, work: Path, *, at: datetime, miniature=False):
    shape = MINI_PROFILE if miniature else DEFAULT_PROFILE
    runtime_shape = MINI_RUNTIME if miniature else DEFAULT_RUNTIME
    dataset = seed_data(work, profile=shape, seed=SEED, at=at)
    git = seed_git(work, dataset.project_dirs, spec=runtime_shape, seed=SEED)
    return {"miniature": miniature, "seed": dataset.report, "git": git,
            **await measure(tree, work, dataset, runtime_shape, miniature=miniature)}


async def measure(tree: Path, work: Path, dataset: SeededProfile, runtime_shape: RuntimeSpec, *,
                  windows: Sequence[ReplayWindow] = SAMPLE_WINDOWS, miniature=False,
                  settle: Callable[[Path], Awaitable[None]] | None = None,
                  meter: Callable[[psutil.Process], dict[str, float]] | None = None,
                  on_capture: Callable[[int, datetime], None] | None = None,
                  limits: Limits = SAMPLE_LIMITS, mux: Path | None = None):
    """Start a scratch server with live terminals over the dataset and replay the windows.

    ``settle`` gets the server's log and returns when the first window may begin.
    ``meter`` reads the server process before and after each window; a window
    keeps the differences under ``server``. ``mux`` goes to ``terminals``.
    """
    app_settings.save(dataset.data, {
        "monitor.ultra_log": True, "backup.enabled": False, "terminal.enabled": True, "terminal.keep": "plain",
        app_settings.TERMINAL_SESSION_LIMIT: runtime_shape.live_count + runtime_shape.ended_count,
    })
    result: dict = {"windows": {}, "startup": {}}
    intervals = {}
    with terminals(work, dataset.data, dataset.project_dirs, dataset.agents, spec=runtime_shape, mux=mux) as panes:
        result["terminals"] = {"registered": len(panes.expected_links), "live": len(panes.live_ids)}
        targets = Targets(project=dataset.project, agent=dataset.agent, recipient=list(dataset.agents)[1],
                          task=dataset.task, transcript=dataset.transcript, pane=panes.live_ids[0],
                          expected_links=panes.expected_links, terminal_output=panes.terminal_output,
                          session_id=dataset.session_id, initial_turns=dataset.turns[dataset.agent], capture_at=dataset.at,
                          on_capture=on_capture)
        startup = {}
        async with server(work, dataset.data, tree=tree, inherited_env=panes.env, profile_clock=True,
                          startup=startup, start_attempts=limits.start_attempts,
                          http_timeout_s=limits.http_s) as (api, _, process):
            ready = startup["ready_monotonic"]
            wall_offset = time.time() - asyncio.get_running_loop().time()
            ready_wall = wall_offset + ready
            result["startup"] = {"app_ready_from_launch_ms": startup["app_ready_from_launch_ms"]}
            initial_turn = dataset.turns[dataset.agent]
            last_turn = initial_turn
            if settle is not None:
                await settle(work / "logs" / "sp.log")
            for name, source, schedule in windows:
                begin = ready if name == "cold" else asyncio.get_running_loop().time()
                # The source has no subscriber identities. Exercise fan-out
                # in the busiest window and report each subscriber's receipts.
                current = replace(targets, initial_turns=last_turn, subscribers=2 if name == "peak" else 1)
                before = meter(process) if meter is not None else {}
                window = await replay(api, source, targets=current, started=begin, mini=miniature, schedule=schedule,
                                      request_timeout_s=limits.request_s, capture_timeout_s=limits.capture_s)
                if meter is not None:
                    after = meter(process)
                    window["server"] = {field: after[field] - value for field, value in before.items() if field in after}
                result["windows"][name] = window
                last_turn = window["last_turn_number"]
                if name == "cold" and (first_health := window["first"].get("health")):
                    result["startup"].update(first_health_response_ms=first_health["latency_ms"],
                                             first_health_from_ready_ms=first_health["since_ready_ms"])
                intervals[name] = (wall_offset + begin, time.time())
            result["server_peak_rss_mib"] = peak_rss_mib(process.pid)
            result["readback"] = await verify_published(api, dataset, last_turn - initial_turn)
            verify_tabs((await request(api, "/api/terminal/tabs")).json()["tabs"], panes.expected_links)
    result["telemetry"] = telemetry(work / "logs" / "ultralog", intervals, ready_wall)
    return result
