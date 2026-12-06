"""Build frontend/dist first. Run with backend/.venv/bin/python, like terminal_poll.py."""

import argparse
import asyncio
import json
import platform
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path

from terminal_poll import ROOT, SESSION_POLL_INTERVAL_S, bench_chat, clock, configure, percentiles, seed, server


BROWSER_TIMEOUT_S = 600
WORKER_READY_INTERVAL_S = 0.1
CHAT_COUNT = 24


async def active_client(api, data, slot, active, initial_turns, counts, *, stop=None):
    # Each simulated agent owns a distinct captured chat. Capture appends are
    # ordinary files on the synthetic root, watched by the real backend.
    await asyncio.sleep(SESSION_POLL_INTERVAL_S * slot / active)
    chat = bench_chat(data, slot) / "chat.md"
    due = clock() + 10 * slot / active
    turn = initial_turns
    while stop is None or not stop.is_set():
        (await api.get("/api/terminal/sessions")).raise_for_status()
        counts["polls"] += 1
        if clock() >= due:
            turn += 1
            with chat.open("a") as f:
                f.write(
                    f"\n## Turn {turn} · {datetime.now().isoformat(timespec='seconds')}\n**User**: synthetic capture\n**Agent**: ok\n"
                )
            counts["appends"] += 1
            due += 10
        await asyncio.sleep(SESSION_POLL_INTERVAL_S)


async def run(active, tasks, messages):
    with tempfile.TemporaryDirectory(prefix="sp-dashboard-") as tmp:
        work = Path(tmp)
        turns = messages // 2
        data = seed(work, CHAT_COUNT, tasks, turns)
        counts = {"polls": 0, "appends": 0}
        async with server(work, data) as (api, base, _proc):
            await configure(api, active, data)
            workers = [
                asyncio.create_task(
                    active_client(
                        api, data, i, active, len(range(i, turns, CHAT_COUNT)), counts
                    )
                )
                for i in range(active)
            ]
            try:
                # All clients have started before measuring the first navigation.
                async with asyncio.timeout(90):
                    while counts["polls"] < active or counts["appends"] < active:
                        for worker in workers:
                            if worker.done(): worker.result()
                        await asyncio.sleep(WORKER_READY_INTERVAL_S)
                child = await asyncio.create_subprocess_exec(
                    "node",
                    str(ROOT / "scripts/perf/dashboard_browser.cjs"),
                    base,
                    str(tasks),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                try:
                    output, errors = await asyncio.wait_for(
                        child.communicate(), timeout=BROWSER_TIMEOUT_S
                    )
                finally:
                    if child.returncode is None:
                        child.kill()
                        await child.wait()
                if child.returncode:
                    raise RuntimeError(errors.decode())
                phases = json.loads(output)
            finally:
                for w in workers:
                    w.cancel()
                results = await asyncio.gather(*workers, return_exceptions=True)
                for result in results:
                    if isinstance(result, Exception):
                        raise result
        return {
            "active_clients": active,
            "tasks": tasks,
            "initial_messages": messages,
            **counts,
            "phases": phases,
        }


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", type=Path, required=True)
    parser.add_argument("--repeats", type=int, default=5)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("repeats must be positive")
    if not (ROOT / "frontend/dist/index.html").exists():
        parser.error("build the frontend first")
    report = {
        "commit": subprocess.check_output(  # noqa: ASYNC221 — provenance collected before any workers start
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip(),
        "platform": platform.platform(),
        "cases": [],
    }
    print("active tasks messages phase metric n p50_ms p95_ms p99_ms", flush=True)
    for active, tasks, messages in [
        (1, 300, 3000),
        (1, 3000, 120000),
        (24, 300, 3000),
        (24, 3000, 120000),
    ]:
        runs = []
        for _ in range(args.repeats):
            result = await run(active, tasks, messages)
            runs.append(result["phases"])
            report["cases"].append(result)
            args.json.write_text(json.dumps(report, indent=2) + "\n")
        for i, phase in enumerate(runs[0]):
            for metric in phase["milliseconds"]:
                samples = [r[i]["milliseconds"][metric] for r in runs]
                print(
                    active,
                    tasks,
                    messages,
                    phase["phase"],
                    metric,
                    len(samples),
                    *percentiles(samples),
                    flush=True,
                )


if __name__ == "__main__":
    asyncio.run(main())
