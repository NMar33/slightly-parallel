"""Repeat the same bounded HTTP and terminal workload against one scratch server."""

import asyncio
import json
import math
import re
from collections import Counter
from collections.abc import Awaitable, Callable
from urllib.parse import urlsplit

import websockets
from daily_workload import WrongPayload, require, response_body, sleep_until
from terminal_poll import until
from websockets.typing import Origin

CLIENT_COUNT = 12
POLL_BURSTS = 120
REBUILD_COUNT = 12
TERMINAL_COUNT = 4
VERIFY_WAIT_S = 10
VERIFY_POLL_S = 0.15
OP_TIMEOUT_S = 20
SEARCH = "/api/search"
USAGE = "/api/usage"
STATISTICS = "/api/stats/tasks"
SESSIONS = "/api/terminal/sessions"
GROUPS = "/api/terminal/groups"
CONNECT = websockets.connect
RECEIVE_ECHO = until
MARKER = re.compile(rb"weekly-turn-[0-9]{6}")


class Evidence:
    def __init__(self):
        self.completed: Counter[str] = Counter()
        self.errors: Counter[str] = Counter()
        self.violations: list[str] = []
        self.missing: list[str] = []

    def error(self, label: str, error: Exception) -> None:
        self.errors[label] += 1
        if self.errors[label] <= 3:
            details = self.violations if isinstance(error, WrongPayload) else self.missing
            details.append(f"{label}: {type(error).__name__}: {error}")

    async def check(self, label: str, operation: Callable[[], Awaitable[None]]) -> None:
        try:
            async with asyncio.timeout(OP_TIMEOUT_S):
                await operation()
        except Exception as error:  # noqa: BLE001 — retain individual failures and finish cleanup
            self.error(label, error)
        else:
            self.completed[label] += 1


async def read_pty_readers(sample) -> int:
    """Read the actual reader-thread count from the same scratch server PID."""
    async with asyncio.timeout(OP_TIMEOUT_S):
        reader, writer = await asyncio.open_unix_connection(sample.reader_socket)
        try:
            pid, count = (await reader.readline()).split()
            if int(pid) != sample.process.pid:
                raise RuntimeError("PTY reader probe changed server PID")
            return int(count)
        finally:
            writer.close()
            await writer.wait_closed()


async def terminal_cycle(sample, evidence: Evidence) -> dict[str, int | None]:
    """Open four real PTYs, reconnect their views and verify resource release."""
    api, base = sample.api, sample.base
    terminals: dict[int, str] = {}
    gid = ""
    readers: dict[str, int | None] = dict.fromkeys(("before", "active", "after"))

    async def get(path, **params):
        return response_body(await api.get(path, params=params))

    async def post(path, **payload):
        return response_body(await api.post(path, json=payload))

    async def open_terminal(slot):
        row = (await post(SESSIONS, kind="shell", project=sample.project, label=f"weekly shell {slot}")).get("session", {})
        sid = row.get("id")
        if isinstance(sid, str) and sid:
            terminals[slot] = sid
        require(isinstance(sid, str) and sid and row.get("backend") == "plain", "plain terminal open lacked a valid ID")

    async def view(slot, sid):
        cookie = "; ".join(f"{key}={value}" for key, value in api.cookies.items())
        uri = f"{base.replace('http:', 'ws:')}/ws/terminal/{sid}?token={token}"
        for visit in (1, 2):
            async def prove(visit=visit):
                # Separate shell arguments ensure only the PTY output can carry the whole marker.
                prefix, suffix = "weekly", f"{slot}-{visit}"
                async with CONNECT(uri, origin=Origin(base), additional_headers={"Cookie": cookie}, proxy=None) as ws:
                    await ws.send(json.dumps({"type": "input", "typed": True,
                                              "data": f"printf '%s-%s\\n' '{prefix}' '{suffix}'\r"}))
                    await RECEIVE_ECHO(ws, f"{prefix}-{suffix}".encode())
            await evidence.check("pty_views", prove)

    async def close(sid):
        result = await post(f"{SESSIONS}/{sid}/close")
        require(result.get("closed") == sid, "terminal close acknowledged a different ID")

    async def group_tabs():
        nonlocal gid
        group = (await post(GROUPS, project=sample.project, tabs=list(terminals.values()), name="Weekly scratch")).get("group", {})
        gid = group.get("id", "")
        require(isinstance(gid, str) and gid and group.get("name") == "Weekly scratch", "terminal group was not created")
        listing = (await get(SESSIONS, fresh="true"))["sessions"]
        in_group = {row["id"] for row in listing if row.get("group") == gid}
        require(in_group == set(terminals.values()), "group view did not contain exactly the opened terminals")

    async def remove_group():
        result = await post(f"{GROUPS}/{gid}/remove")
        require(result.get("removed") == gid, "terminal group removal acknowledged a different ID")

    async def verify_closed():
        present = {row["id"] for row in (await get(SESSIONS, fresh="true"))["sessions"]}
        groups = {row["id"] for row in (await get(GROUPS))["groups"]}
        require(not present.intersection(terminals.values()) and gid not in groups,
                "closed terminal IDs or removed group persisted")
        before = readers["before"]
        if before is None:
            raise RuntimeError("missing baseline PTY reader count")
        deadline = asyncio.get_running_loop().time() + VERIFY_WAIT_S
        while True:
            after = await read_pty_readers(sample)
            readers["after"] = after
            if after <= before:
                return
            if asyncio.get_running_loop().time() >= deadline:
                raise WrongPayload(f"retained PTY readers after close: {after} versus baseline {before}")
            await asyncio.sleep(VERIFY_POLL_S)

    baseline = readers["before"] = await read_pty_readers(sample)
    token = (await get("/api/terminal/state")).get("token")
    require(isinstance(token, str) and token, "terminal did not provide a WebSocket token")
    try:
        async with asyncio.TaskGroup() as group:
            for slot in range(TERMINAL_COUNT):
                group.create_task(evidence.check("pty_open", lambda slot=slot: open_terminal(slot)))
        if len(terminals) == TERMINAL_COUNT:
            await evidence.check("group_open", group_tabs)
        async with asyncio.TaskGroup() as group:
            for slot, sid in terminals.items():
                group.create_task(view(slot, sid))
        active = readers["active"] = await read_pty_readers(sample)
        if evidence.completed["pty_views"] == TERMINAL_COUNT * 2 and active < baseline + TERMINAL_COUNT:
            evidence.missing.append("terminal thread diagnostics did not observe all four active PTY readers")
    finally:
        async with asyncio.TaskGroup() as group:
            for sid in terminals.values():
                group.create_task(evidence.check("pty_close", lambda sid=sid: close(sid)))
        if gid:
            await evidence.check("group_close", remove_group)
    await evidence.check("pty_retired", verify_closed)
    return readers


async def run_cycle(sample, number: int, *, load_seconds: float, poll_bursts: int = POLL_BURSTS) -> dict:
    """Run twelve staggered clients and twelve fixed-size published changes."""
    api, base = sample.api, sample.base
    if urlsplit(base).hostname != "127.0.0.1" or str(api.base_url).rstrip("/") != base:
        raise ValueError("weekly work requires its isolated loopback client")
    if not math.isfinite(load_seconds) or load_seconds <= 0 or poll_bursts < 1 or not 1 <= number <= 83_333:
        raise ValueError("weekly work needs a positive duration, poll count and an in-range cycle")
    evidence = Evidence()
    planned = {"search": CLIENT_COUNT * poll_bursts, "usage": CLIENT_COUNT * poll_bursts,
               "statistics": CLIENT_COUNT * poll_bursts, "rebuilds": REBUILD_COUNT, "pty_open": TERMINAL_COUNT,
               "pty_views": TERMINAL_COUNT * 2, "pty_close": TERMINAL_COUNT, "pty_retired": 1,
               "group_open": 1, "group_close": 1}
    readers = {}
    loop = asyncio.get_running_loop()
    started = loop.time()
    end = started + load_seconds
    cadence = load_seconds / poll_bursts

    async def get(path, **params):
        return response_body(await api.get(path, params=params))

    async def query_work(label):
        if label == "search":
            body = await get(SEARCH, q="Synthetic weekly task 0", types="task")
            require(any(row.get("id") == sample.task and row.get("kind") == "task" for row in body["hits"]),
                    "search did not return the expected synthetic task")
        elif label == "usage":
            body = await get(USAGE, project=sample.project, range="7d")
            count = sum(project == sample.project for project in sample.agents.values()) * 4
            totals = body.get("totals", {})
            require(body.get("project") == sample.project and body.get("range") == "7d"
                    and (totals.get("turns"), totals.get("new"), totals.get("output")) == (count, 1000 * count, 20 * count),
                    "Usage differed from the fixed project and token totals")
        else:
            body = await get(STATISTICS, project=sample.project)
            require(any(row.get("id") == sample.task and row.get("project") == sample.project for row in body["tasks"]),
                    "statistics did not return the expected synthetic task")

    async def poller(client):
        for burst in range(poll_bursts):
            due = started + cadence * (burst + client / CLIENT_COUNT)
            await sleep_until(due)
            if loop.time() >= min(end, due + cadence):
                continue
            async with asyncio.TaskGroup() as group:
                for label in ("search", "usage", "statistics"):
                    group.create_task(evidence.check(label, lambda label=label: query_work(label)))

    async def publish(step, session_id):
        transcript = sample.transcript
        original = transcript.read_bytes()
        previous = MARKER.findall(original)
        require(len(previous) == 1, "synthetic transcript must carry exactly one replaceable marker")
        mark = f"weekly-turn-{(number - 1) * REBUILD_COUNT + step + 1:06}"
        changed = original.replace(previous[0], mark.encode(), 1)
        require(changed != original and len(changed) == len(original), "transcript replacement changed the fixture size")
        pending = transcript.with_suffix(".weekly-pending")
        pending.write_bytes(changed)
        pending.replace(transcript)
        deadline = loop.time() + VERIFY_WAIT_S
        while True:
            turns = (await get("/api/sessions/turns", ids=session_id))["turns"].get(session_id)
            require(isinstance(turns, list) and [row.get("n") for row in turns] == [1, 2, 3, 4],
                    "published synthetic session did not contain exactly four turns")
            current = turns[-1].get("user") or ""
            if mark in current:
                require(previous[0].decode() not in current, "published turn still exposed the marker it replaced")
                return
            if loop.time() >= deadline:
                raise TimeoutError("transcript edit did not reach the published turn view")
            await asyncio.sleep(VERIFY_POLL_S)

    async def publisher():
        try:
            matching = (await get("/api/sessions", project=sample.project, agent_id=sample.agent))["sessions"]
            require(len(matching) == 1 and matching[0].get("agent_id") == sample.agent,
                    "expected exactly one published session for the edited synthetic chat")
            session_id = matching[0]["id"]
        except Exception as error:  # noqa: BLE001 — record missing publication evidence
            evidence.error("rebuilds", error)
            return
        for step in range(REBUILD_COUNT):
            due = started + load_seconds * step / REBUILD_COUNT
            await sleep_until(due)
            if loop.time() < end:
                await evidence.check("rebuilds", lambda step=step: publish(step, session_id))

    async def terminals():
        try:
            readers.update(await terminal_cycle(sample, evidence))
        except Exception as error:  # noqa: BLE001 — preserve results of the other workloads
            evidence.error("terminal_cycle", error)

    async with asyncio.TaskGroup() as group:
        for client in range(CLIENT_COUNT):
            group.create_task(poller(client))
        group.create_task(publisher())
        group.create_task(terminals())
        await asyncio.sleep(max(0, end - loop.time()))

    completed = {name: evidence.completed[name] for name in planned}
    for name, count in planned.items():
        if completed[name] != count and not evidence.errors[name]:
            evidence.missing.append(f"{name}: completed {completed[name]} of {count} planned operations")
    return {"planned": planned, "completed": completed, "errors": dict(evidence.errors),
            "terminal_readers": readers, "load_seconds": load_seconds, "actual_seconds": loop.time() - started,
            "violations": evidence.violations, "missing": evidence.missing}
