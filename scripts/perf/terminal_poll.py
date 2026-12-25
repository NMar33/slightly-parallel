"""POSIX scratch-only benchmark. Run with backend/.venv/bin/python (dev dependencies)."""

import argparse
import asyncio
import csv
import json
import math
import os
import platform
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import psutil
import websockets

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))
from backend import app_settings, chatstore, msgledger, termlib

SESSION_POLL_INTERVAL_S = 2
TIMER_READ_DELAY_S = 0.2
DELIVERED_MESSAGE_COUNT = 12_000
ECHO_P95_MS = 50
MIN_ECHO_SAMPLES = 20
#: Typed one at a time. No letter here ends an escape sequence tmux draws with.
ECHO_KEYS = "eovwyzNOQVWYZ"
HTTP_TIMEOUT_S = 90
HEALTH_CHECK_ATTEMPTS = 600
HEALTH_CHECK_INTERVAL_S = 0.1
SERVER_SHUTDOWN_TIMEOUT_S = 15
TAB_LINK_ATTEMPTS = 60
TAB_LINK_INTERVAL_S = 0.25

ROUTES: dict[str, float] = {"/api/terminal/sessions": SESSION_POLL_INTERVAL_S, "/api/terminal/tabs": 5}
clock = time.perf_counter


def bench_chat(data: Path, slot: int) -> Path:
    return chatstore.folder(data, "bench", f"cc-{slot:08x}")


def seed(work, agents, tasks, messages, *, today=None):
    data = work / "data"
    project = data / "projects" / "bench"
    project.mkdir(parents=True)
    (work / "shell").mkdir()
    with (data / "integrations.csv").open("w", newline="") as f:
        csv.writer(f).writerows([["project", "path"], ["bench", work / "shell"]])
    if today is None:
        today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    for i in range(agents):
        agent = f"cc-{i:08x}"
        chat = bench_chat(data, i)
        chat.mkdir(parents=True)
        (chat / "meta.json").write_text(
            json.dumps(
                {
                    "agent_id": agent,
                    "project": "bench",
                    "agent_name": f"bench-{i}",
                    "last_active": today.isoformat(),
                    "created_date": today.strftime("%y%m-%d"),
                }
            )
        )
        count = len(range(i, messages, agents))
        with (chat / "chat.md").open("w") as f:
            f.write(f"# Chat log — {agent}\n")
            for j in range(count):
                at = today - timedelta(seconds=(count - j) * 2592000 / max(1, count))
                f.write(
                    f"\n## Turn {j + 1} · {at.isoformat(timespec='seconds')}\n**User**: "
                    + "U" * 255
                    + "\n**Agent**: "
                    + "A" * 255
                    + "\n"
                )
    with (data / "tasks.csv").open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(
            [
                "id",
                "project",
                "agent_id",
                "title",
                "status",
                "created_date",
                "created_time",
                "lane",
            ]
        )
        for i in range(tasks):
            w.writerow(
                [
                    f"tk_{i:08x}",
                    "bench",
                    f"cc-{i % agents:08x}",
                    f"Synthetic task {i}",
                    ("todo", "doing", "review", "done")[i % 4],
                    today.strftime("%y%m-%d"),
                    "00:00",
                    "Bench",
                ]
            )
    return data


def slow_timer_app():
    """Hold the real status read during simulated slow storage on the scratch server."""
    if os.environ.get("SP_SANDBOX") != "1":
        raise RuntimeError("requires a disposable server")
    from backend.server import app

    from backend import timeauto

    timer = timeauto.of(app)
    modes = timer.modes

    def delayed_modes():
        time.sleep(TIMER_READ_DELAY_S)
        return modes()

    timer.modes = delayed_modes
    return app


@asynccontextmanager
async def server(work, data, *, wait_profile=False, tree=ROOT, inherited_env=None, startup=None, weekly_probe=False,
                 profile_clock=False, slow_timer=False, start_attempts=HEALTH_CHECK_ATTEMPTS,
                 http_timeout_s: float = HTTP_TIMEOUT_S):
    # Pass an already-bound loopback socket so a port race cannot target a different service.
    with socket.socket() as listener, (work / "server.log").open("wb") as log:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        base = f"http://127.0.0.1:{port}"
        env = {
            **(os.environ if inherited_env is None else inherited_env),
            "HOME": str(work),
            "SHELL": "/bin/sh",
            "SP_DATA_ROOT": str(data),
            "SP_PORT": str(port),
            "SP_LOG_DIR": str(work / "logs"),
            "SP_SANDBOX": "1",
            "SP_UI_DEV": "",
            "SP_EXAMPLES": "0",
        }
        started_wall, started = time.time(), clock()
        profile_started = time.monotonic()
        app = ["backend.server:app"]
        if slow_timer:
            app = ["--app-dir", str(Path(__file__).parent), "--factory", "terminal_poll:slow_timer_app"]
        elif profile_clock:
            app = ["--app-dir", str(Path(__file__).parent), "profile_ready:app"]
        elif weekly_probe:
            app = ["--app-dir", str(Path(__file__).parent), "weekly_probe:app"]
        elif wait_profile:
            app = ["--app-dir", str(tree / "scripts/perf"), "wait_probe:app"]
        proc = subprocess.Popen(  # noqa: ASYNC220 — scratch startup precedes all polling
            [
                sys.executable,
                "-m",
                "uvicorn",
                *app,
                "--fd",
                str(listener.fileno()),
            ],
            cwd=tree / "backend",
            env=env,
            stdout=log,
            stderr=log,
            pass_fds=(listener.fileno(),),
        )
        try:
            async with httpx.AsyncClient(
                base_url=base, timeout=http_timeout_s, trust_env=False, headers={"Origin": base}
            ) as api:
                for _ in range(start_attempts):
                    if proc.poll() is not None:
                        raise RuntimeError((work / "server.log").read_text()[-2000:])
                    if profile_clock:
                        # A bootstrap HTTP request touches ViewStore and notes
                        # before the first scheduled cold request.
                        try:
                            ready = float((work / "asgi-ready").read_text(encoding="ascii"))
                        except (FileNotFoundError, ValueError):
                            pass
                        else:
                            if math.isfinite(ready) and ready >= profile_started:
                                if startup is not None:
                                    startup.update(started_wall=started_wall, ready_monotonic=ready,
                                                   app_ready_from_launch_ms=(ready - profile_started) * 1000)
                                break
                    else:
                        try:
                            requested = clock()
                            if (await api.get("/api/health", timeout=1)).is_success:
                                if startup is not None:
                                    ready = clock()
                                    startup.update(started_wall=started_wall,
                                                   cold_health_ms=(ready - started) * 1000,
                                                   cold_health_request_ms=(ready - requested) * 1000)
                                break
                        except httpx.TransportError:
                            pass
                    await asyncio.sleep(HEALTH_CHECK_INTERVAL_S)
                else:
                    raise TimeoutError("scratch server startup")
                token = (data / "operator.token").read_text().strip()
                api.cookies.set(f"sp_operator_{port}", token)
                yield api, base, psutil.Process(proc.pid)
        finally:
            proc.terminate()
            try:
                proc.wait(SERVER_SHUTDOWN_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def percentiles(samples):
    ordered = sorted(samples)
    return (
        [round(ordered[math.ceil(q * len(ordered)) - 1], 3) for q in (0.5, 0.95, 0.99)]
        if ordered
        else [None] * 3
    )


async def configure(api, n, data, *, working=False):
    """``working``: tabs as an operator has them, in tmux with an agent whose turn is open."""
    values = {"terminal.enabled": True, "terminal.keep": "tmux" if working else "plain"}
    if n > app_settings.DEFAULT_TERMINAL_SESSIONS:
        values[app_settings.TERMINAL_SESSION_LIMIT] = n
    (await api.post("/api/settings", json={"values": values})).raise_for_status()
    ids = []
    for i in range(n):
        response = await api.post(
            "/api/terminal/sessions",
            json={"kind": "shell", "project": "bench", "label": f"bench-{i}"},
        )
        response.raise_for_status()
        ids.append(response.json()["session"]["id"])
        meta = bench_chat(data, i) / "meta.json"
        saved = json.loads(meta.read_text())
        saved["terminal"] = ids[-1]
        if working:
            saved.update(tool="claude-code", pending_turn=1, pending_started=saved["last_active"])
        tmp = meta.with_suffix(".tmp")
        tmp.write_text(json.dumps(saved))
        tmp.replace(meta)
    for _ in range(TAB_LINK_ATTEMPTS):
        response = await api.get("/api/terminal/tabs")
        response.raise_for_status()
        tabs = response.json()["tabs"]
        if all(tabs.get(sid, {}).get("chat") is not None for sid in ids):
            return ids
        await asyncio.sleep(TAB_LINK_INTERVAL_S)
    raise RuntimeError("not all synthetic terminals have live chat facts")


async def until(ws, mark):
    seen = b""
    async with asyncio.timeout(15):
        while mark not in seen:
            frame = await ws.recv()
            if isinstance(frame, bytes):
                seen = (seen + frame)[-32768:]


def message_load(data):
    """Delivered history visible to the inbox but irrelevant to both live polls."""
    agent = f"cc-{0:08x}"
    token = "synthetic-stop"
    (bench_chat(data, 0) / msgledger.STOP_TOKEN_FILE).write_text(json.dumps({"token": token}))
    stamp = msgledger.now_local()
    with msgledger.transaction(data) as db:
        db.executemany(
            "INSERT INTO messages (id,project,from_agent,to_agent,text,sent_at,delivered_via,read_at,exported) "
            "VALUES (?,'bench',?,?,?,?,'terminal',?,1)",
            ((f"msg_{i:08x}", f"cc-{1:08x}", agent, "x" * 800, stamp, stamp) for i in range(DELIVERED_MESSAGE_COUNT)),
        )
    return {msgledger.STOP_PROOF_HEADER: msgledger.stop_proof(data, token)}


async def measure(api, base, process, sid, windows, seconds, *, routes=ROUTES):
    samples = {k: [] for k in [*routes, "pty_echo"]}
    lag = {k: [] for k in samples}
    token = (await api.get("/api/terminal/state")).json()["token"]
    uri = base.replace("http:", "ws:") + f"/ws/terminal/{sid}?token={token}"
    async with websockets.connect(
        uri,
        origin=base,
        proxy=None,
        additional_headers={
            "Cookie": "; ".join(f"{k}={v}" for k, v in api.cookies.items())
        },
    ) as ws:

        async def send(data):
            await ws.send(json.dumps({"type": "input", "typed": True, "data": data}))

        await send("stty -echo -icanon && printf '%s%s' READY BENCH && exec cat\r")
        await until(ws, b"READYBENCH")
        for route in routes:
            (await api.get(route)).raise_for_status()
        start = clock()
        end = start + seconds

        def cpu():
            t = process.cpu_times()
            return t.user + t.system

        before = cpu()

        async def poll(route, interval, i):
            due = start + i * interval / windows
            while due < end:
                await asyncio.sleep(max(0, due - clock()))
                t = clock()
                lag[route].append((t - due) * 1000)
                (await api.get(route)).raise_for_status()
                samples[route].append((clock() - t) * 1000)
                due = clock() + interval

        async def echo():
            i = 0
            due = start
            while due < end:
                await asyncio.sleep(max(0, due - clock()))
                key = ECHO_KEYS[i % len(ECHO_KEYS)]
                t = clock()
                lag["pty_echo"].append((t - due) * 1000)
                await send(key)
                await until(ws, key.encode())
                samples["pty_echo"].append((clock() - t) * 1000)
                due = clock() + 0.125
                i += 1

        await asyncio.gather(
            echo(), *(poll(k, v, i) for i in range(windows) for k, v in routes.items())
        )
        elapsed = clock() - start
        return {
            "windows": windows,
            "elapsed_s": elapsed,
            "server_cpu_pct": 100 * (cpu() - before) / elapsed,
            "milliseconds": samples,
            "dispatch_lag_ms": lag,
        }


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=int, default=60)
    parser.add_argument("--json", type=Path, required=True)
    parser.add_argument("--message-load", action="store_true", help="Check p95 PTY echo during Stop, inbox and slow timer polls")
    parser.add_argument("--working-agent", action="store_true",
                        help="Check p95 echo of keys typed into a tmux tab whose agent is working")
    args = parser.parse_args()
    gated = args.message_load or args.working_agent
    if args.seconds < 5:
        parser.error("use at least five seconds")
    routes = ROUTES.copy()
    if args.message_load:
        routes.update({"/api/time/auto": 2, "/api/messages/waiting": 2, f"/api/messages/terminal?agent_id=cc-{0:08x}": 0.5})
    report = {
        "platform": platform.platform(),
        "commit": subprocess.check_output(  # noqa: ASYNC221 — provenance collected before any workers start
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip(),
        "cadences_s": routes,
        "sample_s": args.seconds,
        "sessions": 24,
        "tasks": 300,
        "captured_turns": 3000,
        "condition": ("warm, staggered visible windows; linked tmux tabs, every agent's turn open" if args.working_agent
                      else "warm, staggered visible windows; linked plain PTYs with chat facts"),
        "cases": [],
    }
    if args.message_load:
        report.update(delivered_messages=DELIVERED_MESSAGE_COUNT, timer_read_delay_s=TIMER_READ_DELAY_S)
    print(
        "windows  metric                    n     p50 ms     p95 ms     p99 ms    CPU %",
        flush=True,
    )
    for n in ([5] if gated else [1, 5, 10, 20]):
        with tempfile.TemporaryDirectory(prefix="sp-poll-") as tmp:
            work = Path(tmp)
            data = seed(work, 24, 300, 3000)
            headers = message_load(data) if args.message_load else {}
            try:
                async with server(work, data, slow_timer=args.message_load) as (api, base, proc):
                    api.headers.update(headers)
                    ids = await configure(api, 24, data, working=args.working_agent)
                    case = await measure(api, base, proc, ids[0], n, args.seconds, routes=routes)
            finally:
                if args.working_agent:
                    termlib.tmux(data, "kill-server")
        report["cases"].append(case)
        for route, x in case["milliseconds"].items():
            p, q, r = percentiles(x)
            print(
                f"{n:7}  {route:23} {len(x):4} {p:10.2f} {q:10.2f} {r:10.2f} {case['server_cpu_pct']:8.2f}",
                flush=True,
            )
        args.json.write_text(json.dumps(report, indent=2) + "\n")
        if gated:
            echo = case["milliseconds"]["pty_echo"]
            if len(echo) < MIN_ECHO_SAMPLES or percentiles(echo)[1] > ECHO_P95_MS:
                raise SystemExit(f"PTY echo needs at least {MIN_ECHO_SAMPLES} samples and p95 <= {ECHO_P95_MS} ms")


if __name__ == "__main__":
    asyncio.run(main())
