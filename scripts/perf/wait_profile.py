"""Profile a disposable backend. Build frontend/dist for the dashboard mode."""

import argparse
import asyncio
import json
import tempfile
from contextlib import AsyncExitStack
from pathlib import Path

import websockets
from websockets.asyncio.client import ClientConnection
from dashboard_load import BROWSER_TIMEOUT_S, active_client
from terminal_poll import ROOT, SESSION_POLL_INTERVAL_S, configure, seed, server, until

WORKLOAD_READY_INTERVAL_S = 0.2
ROUTE_SAMPLE_COUNT = 12
ROUTE_SAMPLE_INTERVAL_S = 0.25
LIVE_ROUND_MIN = 3
LIVE_TURN_COUNT = 60_000
LIVE_WORKLOAD_TIMEOUT_S = 90
LIVE_PING_INTERVAL_S = 2
LIVE_PING_TIMEOUT_S = 10
LIVE_DRAIN_TIMEOUT_S = 30


async def read_client(api, slot, clients, counts):
    await asyncio.sleep(SESSION_POLL_INTERVAL_S * slot / clients)
    while True:
        (await api.get("/api/terminal/sessions")).raise_for_status()
        counts["polls"] += 1
        await asyncio.sleep(SESSION_POLL_INTERVAL_S)


async def case(out, linked, clients, *, append=True):
    name = f"{linked}tabs-{clients}clients" + ("" if append else "-quiet")
    with tempfile.TemporaryDirectory(prefix="sp-wait-") as tmp:
        work = Path(tmp)
        (work / "wait-profile.marker").touch()
        data = seed(work, 24, 3000, 60000)
        async with server(work, data, wait_profile=True) as (api, base, _proc):
            await configure(api, linked, data)
            counts = {"polls": 0, "appends": 0}
            workers = [
                asyncio.create_task(
                    active_client(api, data, i, clients, 2500, counts)
                    if append
                    else read_client(api, i, clients, counts)
                )
                for i in range(clients)
            ]
            try:
                async with asyncio.timeout(100):
                    while counts["appends" if append else "polls"] < clients:
                        for task in workers:
                            if task.done():
                                task.result()
                        await asyncio.sleep(WORKLOAD_READY_INTERVAL_S)
                (await api.get("/__profile_start")).raise_for_status()
                child = await asyncio.create_subprocess_exec(
                    "node",
                    str(ROOT / "scripts/perf/dashboard_browser.cjs"),
                    base,
                    "3000",
                    stdout=asyncio.subprocess.PIPE,
                )
                try:
                    stdout, _ = await asyncio.wait_for(child.communicate(), BROWSER_TIMEOUT_S)
                finally:
                    if child.returncode is None:
                        child.kill()
                        await child.wait()
                if child.returncode:
                    raise RuntimeError(f"browser returned {child.returncode}")
                (out / (name + "-browser.json")).write_bytes(stdout)
                for _ in range(ROUTE_SAMPLE_COUNT):
                    for route in (
                        "/api/tasks?project=bench&limit=3000",
                        "/api/snapshot",
                        "/api/sessions?project=bench",
                    ):
                        (await api.get(route)).raise_for_status()
                    await asyncio.sleep(ROUTE_SAMPLE_INTERVAL_S)
                (await api.get("/__profile_stop")).raise_for_status()
                (out / (name + ".json")).write_bytes((work / "trace.json").read_bytes())
                print(name, counts, flush=True)
            finally:
                await close_workers(workers)


async def close_workers(workers):
    for task in workers:
        task.cancel()
    for result in await asyncio.gather(*workers, return_exceptions=True):
        if isinstance(result, Exception):
            raise result


async def socket_phase(api, base, token, terminals, phase, workers, client_counts):
    async with AsyncExitStack() as stack:
        sockets: list[ClientConnection | None] = [None] * len(terminals)
        cookie = "; ".join(f"{key}={value}" for key, value in api.cookies.items())

        async def attach(index, sid):
            uri = base.replace("http:", "ws:") + f"/ws/terminal/{sid}?token={token}"
            sockets[index] = await stack.enter_async_context(websockets.connect(
                uri, origin=base, additional_headers={"Cookie": cookie},
                proxy=None, ping_interval=LIVE_PING_INTERVAL_S, ping_timeout=LIVE_PING_TIMEOUT_S,
            ))

        async with asyncio.TaskGroup() as group:
            for index, sid in enumerate(terminals):
                group.create_task(attach(index, sid))

        async def check_echo(ws, index, step):
            mark = f"w02-{phase}-{step}-{index}"
            # The marker itself occurs only in the command output.
            prefix, suffix = mark.split("-", 1)
            await ws.send(json.dumps({"type": "input", "typed": True,
                                      "data": f"printf '%s-%s\\n' '{prefix}' '{suffix}'\r"}))
            await until(ws, mark.encode())
            await asyncio.wait_for(await ws.ping(), timeout=LIVE_PING_TIMEOUT_S)

        async def http(step):
            headers = {"X-Benchmark-Phase": f"{phase}-{step}"}

            async def get(route):
                (await api.get(route, headers=headers)).raise_for_status()

            async with asyncio.TaskGroup() as group:
                for route in ("/api/terminal/tabs", "/api/terminal/sessions?project=bench",
                              "/api/tasks?project=bench&limit=3000", "/api/tasks/status-since?project=bench",
                              "/api/tasks/links?project=bench", "/api/sessions?project=bench",
                              "/api/messages?project=bench"):
                    group.create_task(get(route))
                group.create_task(send_test_message(api, headers))
                if step == 0:
                    group.create_task(edit_and_read_task(api, headers))

        step = 0
        async with asyncio.timeout(LIVE_WORKLOAD_TIMEOUT_S):
            while step < LIVE_ROUND_MIN or (phase == "initial" and not all(c["appends"] for c in client_counts)):
                for worker in workers:
                    if worker.done():
                        worker.result()
                async with asyncio.TaskGroup() as group:
                    for index, ws in enumerate(sockets):
                        assert ws is not None
                        group.create_task(check_echo(ws, index, step))
                    group.create_task(http(step))
                step += 1
                await asyncio.sleep(ROUTE_SAMPLE_INTERVAL_S)


async def send_test_message(api, headers):
    payload = {"to": "cc-00000000", "text": "Synthetic benchmark message"}
    posted = (await api.post("/api/messages", json=payload, headers=headers)).raise_for_status()
    message_id = posted.json()["message"]["id"]
    readback = (await api.get("/api/messages", params={"agent_id": payload["to"]},
                              headers=headers)).raise_for_status().json()
    if not any(message["id"] == message_id for message in readback["messages"]):
        raise RuntimeError("confirmed message missing from the next GET")


async def edit_and_read_task(api, headers):
    route = "/api/tasks/tk_00000000"
    title = "Synthetic edit " + headers["X-Benchmark-Phase"]
    post = await api.post(route + "/update", json={"actor": "operator", "title": title}, headers=headers)
    post.raise_for_status()
    get = await api.get(route, headers=headers)
    get.raise_for_status()
    if post.json()["task"]["title"] != title or get.json()["metadata"]["title"] != title:
        raise RuntimeError("writer or its next GET did not see the confirmed edit")


async def drain(api, stop, workers):
    stop.set()
    async with asyncio.timeout(LIVE_DRAIN_TIMEOUT_S):
        await asyncio.gather(*workers)
        while (await api.get("/__profile_pending")).raise_for_status().json():
            await asyncio.sleep(WORKLOAD_READY_INTERVAL_S)


async def live_case(out, tabs, run):
    name = f"{tabs}tabs-live-{run}"
    counts = [{"polls": 0, "appends": 0} for _ in range(tabs)]
    failure = None
    with tempfile.TemporaryDirectory(prefix="sp-wait-") as tmp:
        work = Path(tmp)
        (work / "wait-profile.marker").touch()
        data = seed(work, tabs, 3000, LIVE_TURN_COUNT)
        async with server(work, data, wait_profile=True) as (api, base, _proc):
            terminals = await configure(api, tabs, data)
            token = (await api.get("/api/terminal/state")).json()["token"]
            (await api.get("/__profile_start")).raise_for_status()
            stop = asyncio.Event()
            workers = [
                asyncio.create_task(active_client(
                    api, data, i, tabs, len(range(i, LIVE_TURN_COUNT, tabs)), counts[i], stop=stop,
                ))
                for i in range(tabs)
            ]
            try:
                # The second phase attaches every view at once after the first
                # batch has closed, with pollers and file appends still running.
                await socket_phase(api, base, token, terminals, "initial", workers, counts)
                await socket_phase(api, base, token, terminals, "reconnect", workers, counts)
                await drain(api, stop, workers)
            except Exception as exc:  # noqa: BLE001 — write the partial trace before failing
                failure = exc
            finally:
                (await api.get("/__profile_stop")).raise_for_status()
                trace = json.loads((work / "trace.json").read_bytes())
                (out / (name + ".json")).write_text(json.dumps({
                    **trace, "counts": counts, "failure": repr(failure) if failure else None,
                }))
                if failure is not None:
                    await close_workers(workers)
            print(name, {key: sum(c[key] for c in counts) for key in ("polls", "appends")}, flush=True)
            if failure:
                raise failure


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    parser.add_argument("--live-tabs", type=int)
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    if args.repeats < 1 or (args.live_tabs is not None and not 1 <= args.live_tabs <= 128):
        parser.error("repeats must be positive and live tabs must be between 1 and 128")
    args.out.mkdir(parents=True, exist_ok=True)
    if args.live_tabs is not None:
        failures = []
        for run in range(1, args.repeats + 1):
            try:
                await live_case(args.out, args.live_tabs, run)
            except Exception as exc:  # noqa: BLE001 — retain all rounds, including failed ones
                failures.append(exc)
        if failures:
            raise ExceptionGroup("live wait-profile failures", failures)
        return
    for linked, clients in [(1, 1), (24, 24), (24, 1)]:
        await case(args.out, linked, clients)
    await case(args.out, 24, 24, append=False)


if __name__ == "__main__":
    asyncio.run(main())
