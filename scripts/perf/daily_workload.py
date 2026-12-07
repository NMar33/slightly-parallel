"""Measure repeatable terminal traffic on the daily scratch fixture."""

import asyncio
import json
import math
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from datetime import datetime
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

import httpx
import websockets
from profile_support import WrongPayload, require, response_body
from terminal_poll import ROUTES, bench_chat, percentiles, until
from websockets.typing import Origin

MINUTE_SECONDS = 60
MIXED_SECONDS = 20 * MINUTE_SECONDS
RECONNECT_MINUTES = 5
OPERATION_TIMEOUT_S = 15
TASK = "/api/tasks/tk_00000000"
POLL_NAMES = ("sessions", "tabs")
OPERATIONS = (*POLL_NAMES, "chat_append", "task_edit", "pty_connect", "pty_echo")
COUNTERS = ("planned", "attempted", "completed", "errors", "missed", "payload_bytes", "payload_items")
DETAIL_LIMIT = 8
# Keep every successful poll in the normal 20-minute, 12-client profile.
RAW_POLLS_PER_ROUTE = 10_000


class TerminalSocket(Protocol):
    async def send(self, message: str, /) -> None: ...


def summarize_latency(values: list[float]) -> dict[str, float | None]:
    p50, p95, p99 = percentiles(values)
    return {"p50": p50, "p95": p95, "p99": p99, "max": round(max(values), 3) if values else None}


class Sample:
    def __init__(self):
        self.counts: dict[str, dict[str, int]] = {key: dict.fromkeys(OPERATIONS, 0) for key in COUNTERS}
        self.latencies: dict[str, list[float]] = {name: [] for name in OPERATIONS}
        self.failure_latencies: dict[str, list[float]] = {name: [] for name in OPERATIONS}
        self.violations: list[str] = []
        self.missing: list[str] = []

    def summary(self) -> dict:
        return {
            **self.counts,
            "latency_ms": {name: summarize_latency(values) for name, values in self.latencies.items()},
            "failure_latency_ms": {name: summarize_latency(values) for name, values in self.failure_latencies.items()},
            "poll_latency_ms": summarize_latency([value for name in POLL_NAMES for value in self.latencies[name]]),
        }

    async def attempt(self, name: str, action: Callable[[], Awaitable[tuple[int, int]]]) -> None:
        self.counts["attempted"][name] += 1
        clock = asyncio.get_running_loop().time
        started = clock()
        try:
            async with asyncio.timeout(OPERATION_TIMEOUT_S):
                size, items = await action()
        except Exception as error:  # noqa: BLE001 — save the failed operation and continue measuring
            self.counts["errors"][name] += 1
            self.failure_latencies[name].append((clock() - started) * 1000)
            details = self.violations if isinstance(error, WrongPayload) else self.missing
            if len(details) < DETAIL_LIMIT:
                details.append(f"{name}: {type(error).__name__}: {error}")
        else:
            self.counts["completed"][name] += 1
            self.counts["payload_bytes"][name] += size
            self.counts["payload_items"][name] += items
            self.latencies[name].append((clock() - started) * 1000)


def count_slots(duration: float, interval: float) -> int:
    return math.ceil(round(duration / interval, 9))


async def sleep_until(due: float) -> None:
    await asyncio.sleep(max(0, due - asyncio.get_running_loop().time()))


async def measure(
    api: httpx.AsyncClient,
    base: str,
    data: Path,
    terminal_ids: Sequence[str],
    *,
    expected_links: Mapping[str, str] | None = None,
    duration: float = MIXED_SECONDS,
    minute: float = MINUTE_SECONDS,
    clients: int = 12,
    connector: Callable[..., AbstractAsyncContextManager[TerminalSocket]] = websockets.connect,
    receive_echo: Callable[[TerminalSocket, bytes], Awaitable[None]] = until,
) -> dict:
    """Run paced pollers, a minute writer, and recurring PTY attachments."""
    if not math.isfinite(duration) or not math.isfinite(minute) or duration <= 0 or minute <= 0 or clients < 1:
        raise ValueError("duration, minute and clients must be positive")
    if urlsplit(base).hostname != "127.0.0.1" or str(api.base_url).rstrip("/") != base:
        raise ValueError("daily workload requires its isolated loopback client")
    if not terminal_ids or len(set(terminal_ids)) != len(terminal_ids):
        raise ValueError("daily workload requires distinct live terminal IDs")
    links = dict(expected_links) if expected_links is not None else {
        sid: f"cc-{slot:08x}" for slot, sid in enumerate(terminal_ids)
    }
    if any(links.get(sid) != f"cc-{slot:08x}" for slot, sid in enumerate(terminal_ids)):
        raise ValueError("live terminal IDs must match their bench chat slots")

    transcript = bench_chat(data, 0) / "chat.md"
    with transcript.open(encoding="utf-8") as chat_file:
        turns = sum(line.startswith("## Turn ") for line in chat_file)
    token = response_body(await api.get("/api/terminal/state"))["token"]
    slots = [Sample() for _ in range(count_slots(duration, minute))]
    clock = asyncio.get_running_loop().time
    start = clock()
    end = start + duration

    def slot(offset: float) -> Sample:
        return slots[int(round(offset / minute, 9))]

    async def poll(path: str, name: str) -> tuple[int, int]:
        response = await api.get(path)
        body = response_body(response)
        if name == "tabs":
            tabs = body.get("tabs")
            if not isinstance(tabs, dict):
                raise WrongPayload("tabs must be an object")
            require(tabs.keys() == links.keys(), "tabs did not contain the expected terminal IDs")
            for sid, agent in links.items():
                tab = tabs[sid]
                require(isinstance(tab, dict) and tab.get("agent_id") == agent
                        and (isinstance(tab.get("chat"), dict) if agent else tab.get("chat") is None),
                        f"tab link differed for {sid}")
        else:
            sessions = body.get("sessions")
            if not isinstance(sessions, list):
                raise WrongPayload("sessions must be a list of objects")
            require(all(isinstance(row, dict) and isinstance(row.get("id"), str) for row in sessions),
                    "sessions must be a list of objects")
            require(len(sessions) == len(links) and {row.get("id") for row in sessions} == links.keys(),
                    "sessions did not contain the expected terminal IDs")
        return len(response.content), len(links)

    async def poller(path: str, interval: float, client: int) -> None:
        name = path.rsplit("/", 1)[1]
        offset = interval * client / clients
        for number in range(count_slots(duration - offset, interval)):
            elapsed = offset + number * interval
            sample = slot(elapsed)
            sample.counts["planned"][name] += 1
            due = start + elapsed
            await sleep_until(due)
            if clock() >= min(end, due + interval):
                continue
            await sample.attempt(name, lambda: poll(path, name))

    async def append_chat(number: int) -> tuple[int, int]:
        mark = f"Daily synthetic capture {number}"
        at = datetime.now().isoformat(timespec="seconds")
        with transcript.open("a", encoding="utf-8") as chat_file:
            chat_file.write(f"\n## Turn {turns + number} · {at}\n**User**: {mark}\n**Agent**: ok\n")
        response = await api.get(f"/api/terminal/sessions/{terminal_ids[0]}/excerpts")
        body = response_body(response)
        latest = body.get("last")
        require(body.get("kind") == "messages" and isinstance(latest, list) and latest
                and isinstance(latest[-1], dict) and latest[-1].get("text") == mark,
                "appended turn did not appear as the latest terminal excerpt")
        return len(response.content), 1

    async def edit_task(number: int) -> tuple[int, int]:
        title = f"Daily synthetic edit {number}"
        posted = await api.post(TASK + "/update", json={"actor": "operator", "title": title})
        written = response_body(posted).get("task")
        require(isinstance(written, dict) and written.get("title") == title, "task update did not confirm its title")
        response = await api.get(TASK)
        readback = response_body(response).get("metadata")
        require(isinstance(readback, dict) and readback.get("title") == title, "updated title did not survive task readback")
        return len(posted.content) + len(response.content), 1

    async def writer() -> None:
        for index, sample in enumerate(slots):
            elapsed = minute * (index + 0.5)
            if elapsed >= duration:
                return
            sample.counts["planned"]["chat_append"] += 1
            sample.counts["planned"]["task_edit"] += 1
            await sleep_until(start + elapsed)
            if clock() < min(end, start + minute * (index + 1)):
                await sample.attempt("chat_append", lambda index=index: append_chat(index + 1))
                if clock() < min(end, start + minute * (index + 1)):
                    await sample.attempt("task_edit", lambda index=index: edit_task(index + 1))

    async def terminal(sid: str, index: int) -> None:
        cookie = "; ".join(f"{key}={value}" for key, value in api.cookies.items())
        socket: TerminalSocket | None = None
        async with AsyncExitStack() as stack:
            async def attach() -> tuple[int, int]:
                nonlocal socket
                socket = None
                await stack.aclose()
                uri = f"{base.replace('http:', 'ws:')}/ws/terminal/{sid}?token={token}"
                socket = await stack.enter_async_context(connector(
                    uri, origin=Origin(base), additional_headers={"Cookie": cookie}, proxy=None,
                ))
                return 0, 1

            async def prove(number: int) -> tuple[int, int]:
                mark = f"daily-{number}-{index}"
                prefix, suffix = mark.split("-", 1)
                if socket is None:
                    raise RuntimeError("no live PTY connection")
                # Terminal input can echo the command, but never the combined marker.
                await socket.send(json.dumps({"type": "input", "typed": True,
                                             "data": f"printf '%s-%s\\n' '{prefix}' '{suffix}'\r"}))
                await receive_echo(socket, mark.encode())
                return len(mark), 1

            for number in range(0, len(slots), RECONNECT_MINUTES):
                sample = slots[number]
                for name in ("pty_connect", "pty_echo"):
                    sample.counts["planned"][name] += 1
                await sleep_until(start + minute * number)
                if clock() < min(end, start + minute * (number + 1)):
                    await sample.attempt("pty_connect", attach)
                    if socket is not None:
                        await sample.attempt("pty_echo", lambda number=number: prove(number))
            await sleep_until(end)

    async with asyncio.TaskGroup() as group:
        for path, seconds in ROUTES.items():
            interval = seconds * minute / MINUTE_SECONDS
            for client in range(clients):
                group.create_task(poller(path, interval, client))
        group.create_task(writer())
        for index, sid in enumerate(terminal_ids):
            group.create_task(terminal(sid, index))
        await sleep_until(end)

    combined = Sample()
    minutes, violations, missing = [], [], []
    remaining = dict.fromkeys(POLL_NAMES, RAW_POLLS_PER_ROUTE)
    for number, sample in enumerate(slots, 1):
        for name in OPERATIONS:
            missed = sample.counts["planned"][name] - sample.counts["attempted"][name]
            sample.counts["missed"][name] = missed
            if missed:
                sample.missing.append(f"{name}: {missed} planned operations were not dispatched")
            for key in COUNTERS:
                combined.counts[key][name] += sample.counts[key][name]
            combined.latencies[name].extend(sample.latencies[name])
            combined.failure_latencies[name].extend(sample.failure_latencies[name])
        violations.extend(f"minute {number}: {detail}" for detail in sample.violations)
        missing.extend(f"minute {number}: {detail}" for detail in sample.missing)
        raw = {}
        for name in POLL_NAMES:
            raw[name] = [round(value, 3) for value in sample.latencies[name][:remaining[name]]]
            remaining[name] -= len(raw[name])
        minutes.append({"minute": number, **sample.summary(), "poll_samples_ms": raw,
                        "violations": sample.violations, "missing": sample.missing})

    return {
        "ok": not (violations or missing), "seconds": duration, "minute_seconds": minute,
        "clients": clients, "minutes": minutes, "totals": combined.summary(),
        "raw_poll_samples_per_route": RAW_POLLS_PER_ROUTE,
        "violations": violations, "missing": missing,
    }
