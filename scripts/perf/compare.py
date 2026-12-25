"""Compare two local checkouts on the same scratch dashboard workload (Linux)."""

import argparse
import asyncio
import json
import math
import os
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

import httpx
from terminal_poll import bench_chat, configure, percentiles, seed, server

AGENT_COUNT = 24
TASK_COUNT = 96
TURNS = 768
TABS = 4
REBUILD_COUNT = 4
REQUEST_ROUND_COUNT = 24
PAIR_COUNT = 4
LIMIT = 1.20
ROUTES = {
    "tabs_p95_ms": "/api/terminal/tabs",
    "terminal_sessions_p95_ms": "/api/terminal/sessions",
    "sessions_p95_ms": "/api/sessions?project=bench",
    "snapshot_p95_ms": "/api/snapshot",
}
POLL_S = 0.05
WARMUP_TIMEOUT_S = 60


def scratch_env():
    # Pass neither live-root settings nor agent, terminal or Python import
    # overrides to the child. The launcher supplies its own paths and port.
    excluded = {"DATA_ROOT", "PORT", "HOST", "CODEX_HOME", "TMUX", "TMUX_PANE"}
    prefixes = ("SP_", "SCAN_", "CLAUDE_", "XDG_", "GIT_", "PYTHON", "UVICORN_")
    return {key: value for key, value in os.environ.items()
            if key not in excluded and not key.startswith(prefixes)}


def seed_load(work, today):
    data = seed(work, AGENT_COUNT, TASK_COUNT, TURNS, today=today)
    for slot in range(AGENT_COUNT):
        chat = bench_chat(data, slot) / "chat.md"
        # Task references exercise actual startup attribution on both trees.
        at = today - timedelta(seconds=60)
        with chat.open("a", encoding="utf-8") as file:
            for index in range(slot, TASK_COUNT, AGENT_COUNT):
                number = TURNS // AGENT_COUNT + index // AGENT_COUNT + 1
                file.write(f"\n## Turn {number} · {at.isoformat()}\n"
                           f"**User**: Work on tk_{index:08x}\n**Agent**: Continue\n")
    return data


def log_rows(path, offset=0):
    with path.open("rb") as file:
        file.seek(offset)
        for line in file:
            if line.endswith(b"\n"):
                yield json.loads(line)


async def wait_for_warmup(log, timeout_s=WARMUP_TIMEOUT_S):
    # Health can already serve while the analytics copy is still building.
    async with asyncio.timeout(timeout_s):
        while True:
            for row in log_rows(log):
                if row.get("msg") == "task statistics not warmed":
                    raise RuntimeError("analytics warm-up failed")
                if row.get("msg") == "task statistics warm":
                    return row["ts"]
            await asyncio.sleep(POLL_S)


async def request(api, path):
    response = await api.get(path)
    response.raise_for_status()
    if response.status_code != 200:
        raise RuntimeError(f"{path}: expected a full HTTP 200 response, got {response.status_code}")
    return response


async def rebuild_samples(api, chat, log, today):
    path = "/api/sessions?agent_id=cc-00000000"
    initial = sum(row["turns_n"] for row in (await request(api, path)).json()["sessions"])
    times = []
    for i in range(REBUILD_COUNT):
        offset = log.stat().st_size
        at = today - timedelta(seconds=REBUILD_COUNT - i)
        with chat.open("a", encoding="utf-8") as file:
            file.write(f"\n## Turn {initial + i + 1} · {at.isoformat()}\n"
                       f"**User**: Watcher change {i}\n**Agent**: Recorded\n")
        # An actual watcher publication must make the newly appended turn
        # visible. Time the rebuild in the server, excluding the debounce.
        async with asyncio.timeout(15):
            while True:
                count = sum(row["turns_n"] for row in (await request(api, path)).json()["sessions"])
                builds = [row["ms"] for row in log_rows(log, offset)
                          if row.get("msg", "").startswith("views rebuilt") and " tables=0 " not in row["msg"]]
                if count == initial + i + 1 and builds:
                    times.append(sum(builds))
                    break
                await asyncio.sleep(POLL_S)
    return times


def peak_rss_mib(pid):
    for line in Path(f"/proc/{pid}/status").read_text(encoding="utf-8").splitlines():
        if line.startswith("VmHWM:"):
            return int(line.split()[1]) / 1024
    raise RuntimeError("the scratch process did not report its Linux RSS high-water mark")


async def measure(tree, work, today):
    work.mkdir()
    data = seed_load(work, today)
    log = work / "logs" / "sp.log"
    started_wall = time.time()
    started = time.perf_counter()
    async with server(work, data, tree=tree, inherited_env=scratch_env()) as (api, _, process):
        cold_ms = (time.perf_counter() - started) * 1000
        warm_ms = (await wait_for_warmup(log) - started_wall) * 1000
        # Verify the startup phase built the same nonempty analytics input.
        tables = {row["name"]: row["rows"] for row in (await request(api, "/api/analytics/schema")).json()["tables"]}
        if tables.get("tasks") != TASK_COUNT or not tables.get("messages"):
            raise RuntimeError(f"unexpected scratch analytics row counts: {tables}")
        await configure(api, TABS, data)
        rebuilds = await rebuild_samples(api, bench_chat(data, 0) / "chat.md", log, today)
        times = {name: [] for name in ROUTES}
        for _ in range(REQUEST_ROUND_COUNT):
            for name, path in ROUTES.items():
                tick = time.perf_counter()
                await request(api, path)
                times[name].append((time.perf_counter() - tick) * 1000)
        return {
            "cold_health_ms": cold_ms,
            "cold_analytics_ready_ms": warm_ms,
            "rebuild_p50_ms": statistics.median(rebuilds),
            **{name: percentiles(samples)[1] for name, samples in times.items()},
            "peak_rss_mib": peak_rss_mib(process.pid),
        }


def compare(ratios):
    # Pair adjacent processes to control host drift. The maximum spread
    # around the paired median is a conservative observed noise bound, not
    # a confidence interval. Work in log space for symmetric ratios.
    logs = [math.log(value) for value in ratios]
    center = statistics.median(logs)
    noise = max(abs(value - center) for value in logs)
    ceiling = math.log(LIMIT)
    if abs(center) <= noise or abs(center - ceiling) <= noise:
        verdict = "not proven"
    elif center - noise > ceiling:
        verdict = "regression"
    else:
        verdict = "within limit"
    return math.expm1(center) * 100, verdict


def report(pairs):
    failed = False
    for metric in pairs[0][0]:
        bases = [base[metric] for base, _ in pairs]
        candidates = [candidate[metric] for _, candidate in pairs]
        if any(value <= 0 for value in [*bases, *candidates]):
            print(f"{metric}: not proven (below measurement resolution)")
            continue
        ratios = [candidate / base for base, candidate in zip(bases, candidates, strict=True)]
        delta, verdict = compare(ratios)
        spread = ", ".join(f"{(ratio - 1) * 100:+.1f}%" for ratio in ratios)
        print(f"{metric}: {statistics.median(bases):.2f} → {statistics.median(candidates):.2f}, "
              f"paired {delta:+.1f}% [{spread}] — {verdict}")
        failed |= verdict == "regression"
    return int(failed)


async def run(base, candidate):
    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    trees = (base, candidate)
    pairs = []
    with tempfile.TemporaryDirectory(prefix="sp-compare-") as directory:
        async with asyncio.timeout(270):
            for pair in range(PAIR_COUNT):
                runs = {}
                for index in ((0, 1) if pair % 2 == 0 else (1, 0)):
                    runs[index] = await measure(trees[index], Path(directory) / f"{pair}-{index}", today)
                pairs.append((runs[0], runs[1]))
                print(f"finished pair {pair + 1}/{PAIR_COUNT}", flush=True)
    return report(pairs)


def revision(tree):
    return subprocess.check_output(["git", "-C", str(tree), "rev-parse", "--short", "HEAD"], text=True).strip()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=lambda value: Path(value).resolve())
    parser.add_argument("candidate", type=lambda value: Path(value).resolve())
    parser.add_argument("--report-only", action="store_true",
                        help="report measured regressions without failing the command")
    args = parser.parse_args()
    if not sys.platform.startswith("linux"):
        parser.error("this comparison uses Linux process RSS high-water marks")
    try:
        for label, tree in (("base", args.base), ("candidate", args.candidate)):
            if not (tree / "backend" / "backend" / "server.py").is_file():
                parser.error(f"{label} is not a Slightly Parallel checkout: {tree}")
            print(f"{label} {revision(tree)} ({tree})", flush=True)
        status = asyncio.run(run(args.base, args.candidate))
        return 0 if args.report_only and status == 1 else status
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, httpx.HTTPError) as exc:
        print(f"not proven: the scratch workload did not complete ({type(exc).__name__}: {exc})", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
