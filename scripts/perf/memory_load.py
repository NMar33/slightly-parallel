#!/usr/bin/env python3
"""Memory and latency of the server under a browser's load.

Starts the server on a spare port over a copy of a data root (the copy is
deleted after; the source is only read), sends every GET route the API lists,
12 at a time, for a number of rounds, and prints the server's memory after
each round and the latency of the requests. Environment variables after the
data root go to the server, so two settings can be compared:

    python3 scripts/perf/memory_load.py ~/sp-data
    python3 scripts/perf/memory_load.py ~/sp-data MALLOC_ARENA_MAX=2

"""

from __future__ import annotations

import concurrent.futures as cf
import json
import os
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

HEALTH_REQUEST_TIMEOUT_S = 2
SERVER_START_POLL_S = 0.5
LOAD_REQUEST_TIMEOUT_S = 120
SERVER_EXIT_TIMEOUT_S = 30

ROOT = Path(__file__).resolve().parents[2]
ROUNDS = 6
PARALLEL = 12
SKIP = ("terminal", "download", "export")
COPY_SKIP = shutil.ignore_patterns("tour_shots", "monitor", "*.lock")


def free_port() -> int:
    """A loopback port nobody listens on now: an e2e run may hold another."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def rss_mb(pid: int) -> int:
    with open(f"/proc/{pid}/statm") as fh:
        return int(fh.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") // 1_000_000


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    source = Path(sys.argv[1]).expanduser()
    extra = dict(a.split("=", 1) for a in sys.argv[2:])
    work = Path(tempfile.mkdtemp(prefix="sp-perf-"))
    data = work / "data"
    shutil.copytree(source, data, ignore=COPY_SKIP)
    python = ROOT / "backend" / (".venv/Scripts/python.exe" if os.name == "nt" else ".venv/bin/python")
    port = free_port()
    env = {**os.environ, "SP_DATA_ROOT": str(data), "SP_PORT": str(port), "SP_SANDBOX": "1", "SP_EXAMPLES": "0", **extra}
    base = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen([str(python), "-m", "uvicorn", "backend.server:app", "--host", "127.0.0.1", "--port", str(port)],
                            cwd=ROOT / "backend", env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(120):
            try:
                urllib.request.urlopen(base + "/api/health", timeout=HEALTH_REQUEST_TIMEOUT_S)
                break
            except OSError:
                time.sleep(SERVER_START_POLL_S)
        paths = [p for p, ops in json.load(urllib.request.urlopen(base + "/openapi.json"))["paths"].items()
                 if "get" in ops and "{" not in p and not any(s in p for s in SKIP)]
        times: list[float] = []

        def hit(path: str) -> None:
            t = time.perf_counter()
            try:
                urllib.request.urlopen(f"{base}{path}?project=merkhet", timeout=LOAD_REQUEST_TIMEOUT_S).read()
            except OSError:
                pass
            times.append(time.perf_counter() - t)

        print(f"{' '.join(sys.argv[2:]) or 'default'} · {len(paths)} routes × {ROUNDS} rounds, {PARALLEL} at a time")
        print(f"  started: {rss_mb(proc.pid)} MB")
        with cf.ThreadPoolExecutor(PARALLEL) as pool:
            for n in range(1, ROUNDS + 1):
                list(pool.map(hit, paths))
                print(f"  round {n}: {rss_mb(proc.pid)} MB, {len(os.listdir(f'/proc/{proc.pid}/task'))} threads")
        times.sort()
        print(f"  latency: median {statistics.median(times) * 1000:.0f} ms, "
              f"p95 {times[int(len(times) * 0.95)] * 1000:.0f} ms")
    finally:
        proc.terminate()
        proc.wait(timeout=SERVER_EXIT_TIMEOUT_S)
        shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
